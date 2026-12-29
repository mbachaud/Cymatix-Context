"""Lets a local model read every piece of a store once, over days, and survives being stopped.

    python backfill.py run FOLDER            carry on, if the job shall run and nobody does it yet; ends when paused or done
    python backfill.py resume FOLDER         the job shall run (window.py and the ten-minute task do the starting)
    python backfill.py pause FOLDER [HOURS]  stop after the piece in hand and free the GPU; with HOURS it carries on by itself
    python backfill.py status FOLDER
    python backfill.py take-over FOLDER FILE.jsonl    lines saved earlier, so that they are not written again
    python backfill.py export FOLDER OUT.jsonl

FOLDER holds job.json (see README.md) and gets job.db: which pieces there are,
the text written for them, and whether the job shall run. Each piece is saved in
one transaction as soon as it is written, so a power cut costs the piece in hand.
The store itself is only read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

import prompts

WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BEAT, SILENT = 3, 15                                      # seconds between signs of life, and without one until a run counts as gone
TODO, DONE, SHORT, FAILED, SAME = range(5)
NAMES = {TODO: "todo", DONE: "done", SHORT: "short", FAILED: "failed", SAME: "same"}
TRIES, SHORTEST = 3, 40
log = logging.getLogger("backfill")


class Stuck(Exception):
    """Something the run cannot get past by itself. The text is for the window."""


# ---------------------------------------------------------------- the job's own database

SCHEMA = """
create table if not exists kv(k text primary key, v text);
create table if not exists pieces(n integer primary key, id text not null, key blob not null, state integer not null, tries integer not null default 0);
create index if not exists pieces_next on pieces(state, tries, n);
create index if not exists pieces_key on pieces(key);
create table if not exists lines(key blob, model text, prompt text, id text, reply text, tokens_in integer, tokens_out integer, s real, why text, cut integer,
                                 whole integer, at real, took real, primary key (key, model, prompt));
create table if not exists days(day text primary key, n integer not null);
"""


def settings(folder):
    s = {"path_after": "/corpus/", "port": 11545, "gpu_free_mb": 7500, "server_env": {}}
    return s | json.loads((Path(folder) / "job.json").read_text(encoding="utf-8-sig"))


def database(folder):
    db = sqlite3.connect(Path(folder) / "job.db", timeout=30, isolation_level=None, check_same_thread=False)
    db.execute("pragma journal_mode=wal")
    db.execute("pragma synchronous=full")
    db.executescript(SCHEMA)
    return db


def put(db, **values):
    db.executemany("insert or replace into kv values (?,?)", [(k, json.dumps(v)) for k, v in values.items()])


def get(db, k, default=None):
    row = db.execute("select v from kv where k = ?", (k,)).fetchone()
    return json.loads(row[0]) if row else default


def shall_run(db):
    want = get(db, "want", {})
    return want.get("do") == "run" or bool(want.get("do") == "pause" and want.get("until") and time.time() >= want["until"])


def task(folder, switch):
    """The Windows task of install.ps1 that looks every ten minutes whether the job should run and does not."""
    name = settings(folder).get("task")
    if WINDOWS and name:
        r = subprocess.run(["schtasks", "/change", "/tn", name, switch], capture_output=True, text=True, creationflags=NO_WINDOW, timeout=60)
        if r.returncode:
            log.warning("the task %s: %s", name, (r.stderr or r.stdout).strip())
        return r.returncode == 0
    return False


def start(folder):
    """Starts a run that outlives the caller. One that is not needed ends by itself."""
    exe = Path(sys.executable).with_name("pythonw.exe") if WINDOWS else Path(sys.executable)
    subprocess.Popen([str(exe if exe.exists() else sys.executable), "-X", "utf8", str(Path(__file__).resolve()), "run", str(folder)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, start_new_session=not WINDOWS)


def resume(folder):
    db = database(folder)
    put(db, want={"do": "run", "at": time.time()})
    db.close()
    task(folder, "/enable")


def pause(folder, hours=None):
    db = database(folder)
    put(db, want={"do": "pause", "at": time.time(), "until": time.time() + 3600 * hours if hours else None})
    db.close()
    task(folder, "/enable" if hours else "/disable")


def snapshot(folder):
    """All the window shows. Cheap: the counts are kept, not counted."""
    db = database(folder)
    try:
        want, seen, counts = get(db, "want", {}), get(db, "status", {}), get(db, "counts", {})
        alive = time.time() - seen.get("at", 0) < SILENT
        if alive:
            state = seen["state"] if shall_run(db) else "pausing"
        elif want.get("do") == "done":
            state = "finished"
        elif not want:
            state = "new"
        elif not shall_run(db):
            state = "paused"
        elif seen.get("state") == "stuck" and want["at"] <= seen["ended"]:
            state = "stuck"
        else:
            state = "starting" if time.time() - want["at"] < SILENT else "stopped"
        each = db.execute("select avg(took) from (select took from lines where took is not null order by rowid desc limit 500)").fetchone()[0] or settings(folder).get("seconds_each")
        last = db.execute("select id, reply, at from lines where took is not null order by rowid desc limit 1").fetchone()
        return {"state": state, "note": seen.get("note", "") if alive or state == "stuck" else "", "resume_at": want.get("until"), "scanned": get(db, "scanned", False),
                **{name: counts.get(name, 0) for name in NAMES.values()}, "ragged": counts.get("ragged", 0), "each": each, "last": last,
                "days": db.execute("select day, n from days order by day desc limit 30").fetchall()[::-1]}
    finally:
        db.close()


# ---------------------------------------------------------------- pieces and their fingerprints

def short_path(source, after):
    return (source or "").replace("\\", "/").split(after, 1)[-1]


def key(path, text):
    return hashlib.sha256(f"{path}\n{text}".encode("utf-8", "surrogatepass")).digest()


def count(db, **change):
    counts = get(db, "counts", {})
    for name, by in change.items():
        counts[name] = counts.get(name, 0) + by
    put(db, counts=counts)


def open_store(path):
    if not Path(path).is_file():
        raise Stuck(f"The store is not there: {path}")
    c = sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    c.execute("pragma query_only=1")
    return c


def scan(db, store, job, model, go_on):
    """Notes every piece that is not noted yet. Carries on where it was stopped; later runs pick up pieces added since."""
    at = db.execute("select coalesce(max(n), 0) from pieces").fetchone()[0]
    while go_on():
        rows = store.execute("select rowid, gene_id, source_id, content from genes where rowid > ? order by rowid limit 2000", (at,)).fetchall()
        if not rows:
            put(db, scanned=True)
            return
        db.execute("begin immediate")
        new = dict.fromkeys(NAMES.values(), 0)
        for n, g, source, text in rows:
            text = text or ""
            k = key(short_path(source, job["path_after"]), text)
            if len(text.strip()) < SHORTEST:
                state = SHORT
            elif db.execute("select 1 from pieces where key = ? and state <> ?", (k, SHORT)).fetchone():
                state = SAME
            elif db.execute("select 1 from lines where key = ? and model = ? and prompt = ?", (k, model, prompts.SHA)).fetchone():
                state = DONE
            else:
                state = TODO
            db.execute("insert into pieces(n, id, key, state) values (?,?,?,?)", (n, g, k, state))
            new[NAMES[state]] += 1
        count(db, **new)
        db.execute("commit")
        at = rows[-1][0]


# ---------------------------------------------------------------- the model server

def tie_to_us(process):
    """Windows ends the model server when this process ends, however that happens."""
    import ctypes
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("flags", w.DWORD), ("c", ctypes.c_size_t), ("d", ctypes.c_size_t),
                    ("e", w.DWORD), ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("sizes", ctypes.c_size_t * 4)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    job, info = k.CreateJobObjectW(None, None), Extended()
    info.basic.flags = 0x2000                              # KILL_ON_JOB_CLOSE
    if not (job and k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) and k.AssignProcessToJobObject(job, int(process._handle))):
        log.warning("the model server is not tied to this process: error %s", ctypes.get_last_error())
    return job                                             # never closed by hand: it closes with this process


class Server:
    def __init__(self, job, folder):
        self.job, self.folder, self.process, self.said, self.ties = job, folder, None, deque(maxlen=300), []
        self.url = f"http://127.0.0.1:{job['port']}"

    def call(self, path, body=None, timeout=20):
        r = urllib.request.Request(self.url + path, json.dumps(body).encode() if body else None, {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=timeout) as a:
            return json.load(a)

    def start(self):
        self.stop()
        env = {k: v for k, v in os.environ.items() if not k.startswith("OLLAMA_")}
        env |= {"OLLAMA_HOST": self.url[7:], "OLLAMA_NOPRUNE": "1", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1", "OLLAMA_FLASH_ATTENTION": "1",
                "OLLAMA_CONTEXT_LENGTH": "6144", "OLLAMA_NO_CLOUD": "1"} | self.job["server_env"]
        try:
            with socket.socket() as s:                       # only a port that nobody holds will do, whatever would answer there
                if WINDOWS:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", self.job["port"]))
        except OSError as exc:
            raise Stuck(f"Another program already uses port {self.job['port']}.") from exc
        try:
            self.process = subprocess.Popen(self.job["server"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                            creationflags=NO_WINDOW, start_new_session=not WINDOWS)
        except OSError as exc:
            raise Stuck(f"The model server does not start: {exc}") from exc
        if WINDOWS:
            self.ties.append(tie_to_us(self.process))
        # Ollama writes about 7 KB for each piece. Only the end is worth keeping, for when something goes wrong.
        threading.Thread(target=lambda out=self.process.stdout: [self.said.append(line) for line in out], daemon=True).start()
        for _ in range(240):
            if self.process.poll() is not None:
                break
            try:
                version = self.call("/api/version", timeout=5).get("version")
            except (OSError, ValueError):
                time.sleep(.25)
                continue
            time.sleep(.5)                                   # ours ends at once if another program took the port meanwhile
            if self.process.poll() is None:
                return version
            break
        self.keep_log()
        raise Stuck("The model server does not answer. Its last words are in server.log.")

    def keep_log(self):
        (self.folder / "server.log").write_bytes(b"".join(list(self.said)))

    def digest(self):
        for m in self.call("/api/tags")["models"]:
            if m["name"] == self.job["model"]:
                return m["digest"][:12]
        raise Stuck(f"The model {self.job['model']} is not in the model folder.")

    def on_gpu(self):
        """Share of the model on the GPU, or None if the server does not say."""
        m = next(iter(self.call("/api/ps").get("models") or []), {})
        return m["size_vram"] / m["size"] if m.get("size") and "size_vram" in m else None

    def ask(self, path, text, timeout=180):
        # The same request as in the test of 2026-12-28: the same fingerprint must mean the same text.
        return self.call("/api/chat", {"model": self.job["model"], "stream": False, "think": False, "keep_alive": "30m", "truncate": False, "shift": False,
                                       "messages": [{"role": "user", "content": prompts.one(path, text)}],
                                       "options": {"temperature": 0, "seed": 0, "num_ctx": 6144, "num_predict": 300}}, timeout)

    def healthy(self):
        try:
            self.ask("check.txt", "A short text that every model can say something about: the sun rises in the east.")
            return True
        except (OSError, ValueError) as exc:
            log.warning("the check of the model server failed: %r", exc)
            return False

    def stop(self):
        p, self.process = self.process, None
        if p is None:
            return
        if p.poll() is None:
            if WINDOWS:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW, timeout=60)
            else:
                import signal
                os.killpg(p.pid, signal.SIGKILL)
        p.wait(30)


def gpu_free():
    """Free memory of the GPU in MB, or None without an NVIDIA card."""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True, creationflags=NO_WINDOW, timeout=30)
        return int(r.stdout.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------- the run

def lock(folder):
    """An open file that only one process can hold, or None. The system lets go of it when the process ends."""
    fh = open(Path(folder) / "run.lock", "a+b")
    try:
        if WINDOWS:
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


class Run:
    def __init__(self, folder):
        self.folder, self.db, self.job = Path(folder), database(folder), settings(folder)
        self.state, self.note, self.over = "starting", "", threading.Event()
        self.server = Server(self.job, self.folder)

    def beat(self):
        db = database(self.folder)
        while not self.over.wait(0 if self.state == "starting" else BEAT):
            put(db, status={"at": time.time(), "pid": os.getpid(), "state": self.state, "note": self.note})
            if self.state == "starting":
                self.over.wait(.5)
        db.close()

    def go_on(self):
        return shall_run(self.db)

    def set(self, state, note=""):
        self.state, self.note = state, note
        put(self.db, status={"at": time.time(), "pid": os.getpid(), "state": state, "note": note})

    def wait_for_gpu(self):
        need = self.job["gpu_free_mb"]
        while self.go_on():
            free = gpu_free() if need else None
            if free is None or free >= need:
                return
            self.set("gpu", f"The graphics card is busy: {free / 1024:.1f} GB free, {need / 1024:.1f} GB needed.")
            for _ in range(30):
                if self.go_on():
                    time.sleep(1)

    def load(self):
        """Server up, right model, first answer given. False if the job was paused meanwhile."""
        for turn in range(3):
            self.wait_for_gpu()
            if not self.go_on():
                return False
            self.set("loading")
            version, digest = self.server.start(), self.server.digest()
            pinned = get(self.db, "model") or digest
            if pinned != digest:
                raise Stuck(f"The model is not the one this job began with ({digest}, not {pinned}). Its text would not match the rest.")
            put(self.db, model=pinned)
            if self.server.healthy():
                share = self.server.on_gpu()
                log.info("model server up: version %s, model %s, on the GPU: %s", version, digest, share)
                self.set("writing", f"Only {share:.0%} of the model fits on the graphics card, so this is slower than usual." if share is not None and share < .99 else "")
                return True
            self.server.keep_log()
            time.sleep(1 + 2 * turn)
        raise Stuck("The model server starts but does not answer. Its last words are in server.log.")

    def failed(self, n, exc):
        """A piece counts as tried only if the server is well afterwards. Otherwise the server was the trouble."""
        log.warning("piece %s: %r", n, exc)
        if not self.server.healthy():
            self.server.keep_log()
            if not self.load():
                return False
        tries = self.db.execute("select tries from pieces where n = ?", (n,)).fetchone()[0] + 1
        self.db.execute("begin immediate")
        self.db.execute("update pieces set tries = ?, state = ? where n = ?", (tries, FAILED if tries >= TRIES else TODO, n))
        if tries >= TRIES:
            count(self.db, todo=-1, failed=1)
        self.db.execute("commit")
        return True

    def write(self, store):
        """Until there is nothing left (True) or the job is paused (False)."""
        model, since = get(self.db, "model"), time.perf_counter()
        while self.go_on():
            row = self.db.execute("select n, id, key, tries from pieces where state = ? order by tries, n limit 1", (TODO,)).fetchone()
            if not row:
                return True
            n, g, k, tries = row
            piece = store.execute("select source_id, content from genes where gene_id = ?", (g,)).fetchone()
            path, text = (short_path(piece[0], self.job["path_after"]), piece[1] or "") if piece else ("", "")
            if len(text.strip()) < SHORTEST:                # gone from the store, or emptied, since it was noted
                self.db.execute("begin immediate")
                self.db.execute("update pieces set state = ? where n = ?", (SHORT, n))
                count(self.db, todo=-1, short=1)
                self.db.execute("commit")
                continue
            k = key(path, text)
            cut = 2500 if tries == TRIES - 1 else 4000      # number tables can be too long in tokens: the last try is shorter
            t = time.perf_counter()
            try:
                a = self.server.ask(path, text[:cut])
                reply = a["message"].get("content") or ""
                if not reply:
                    raise ValueError("an empty answer")
            except (OSError, ValueError, KeyError) as exc:
                if not self.failed(n, exc):
                    return False
                since = time.perf_counter()
                continue
            now, got = time.perf_counter(), prompts.parse(reply)
            whole = got["Q"].count("\n") == 4 and got["F"].count("\n") == 1
            self.db.execute("begin immediate")
            self.db.execute("insert or replace into lines values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (k, model, prompts.SHA, g, reply, a.get("prompt_eval_count"), a.get("eval_count"), round(now - t, 3), a.get("done_reason"),
                             cut if len(text) > cut else None, whole, time.time(), now - since))
            self.db.execute("update pieces set state = ?, key = ? where n = ?", (DONE, k, n))
            self.db.execute("insert into days values (?, 1) on conflict(day) do update set n = n + 1", (time.strftime("%Y-%m-%d"),))
            count(self.db, todo=-1, done=1, ragged=int(not whole))
            self.db.execute("commit")
            since = now
        return False

    def all(self):
        if shutil.disk_usage(self.folder).free < 2 << 30:
            raise Stuck("Less than 2 GB is free on the drive this job writes to.")
        store = open_store(self.job["store"])
        self.set("scanning")
        model = get(self.db, "model")
        if model is None:                                    # the fingerprint needs the model's: ask the server, which loads nothing for that
            self.server.start()
            model = self.server.digest()
            self.server.stop()
            put(self.db, model=model)
        scan(self.db, store, self.job, model, self.go_on)
        if self.go_on() and self.db.execute("select 1 from pieces where state = ? limit 1", (TODO,)).fetchone() and not self.load():
            return
        if self.write(store):
            put(self.db, want={"do": "done", "at": time.time()})
            task(self.folder, "/disable")
            log.info("finished")

    def __call__(self):
        if WINDOWS:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)     # no sleep while this runs; the screen may go dark
            ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)
        log.info("start, pid %s", os.getpid())
        beat = threading.Thread(target=self.beat, daemon=True)
        beat.start()
        try:
            self.all()
            self.state = "ended"
        except Stuck as exc:
            self.state, self.note = "stuck", str(exc)
            log.error("%s", exc)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the window has to say it
            self.state, self.note = "stuck", f"{type(exc).__name__}: {exc}"
            log.exception("unexpected")
        finally:
            self.server.stop()
            self.over.set()
            beat.join(60)                                    # its last sign of life must not come after ours
            if self.db.in_transaction:
                self.db.execute("rollback")
            put(self.db, status={"at": 0, "ended": time.time(), "state": self.state, "note": self.note})
            log.info("end: %s %s", self.state, self.note)


def run(folder):
    db = database(folder)
    wanted = shall_run(db)
    db.close()
    if not wanted:
        return
    held = lock(folder)
    if held is None:
        return
    from logging.handlers import RotatingFileHandler
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[RotatingFileHandler(Path(folder) / "run.log", maxBytes=2 << 20, backupCount=2, encoding="utf-8")])
    try:
        Run(folder)()
    finally:
        held.close()


# ---------------------------------------------------------------- in and out

def take_over(folder, path):
    """Lines of the 2026-12-28 test's format, written with the prompt of today. Returns how many are new."""
    db, n = database(folder), 0
    if get(db, "scanned") or db.execute("select 1 from pieces limit 1").fetchone():
        raise SystemExit("Take lines over before the first start: the pieces are already noted.")
    db.execute("begin immediate")
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r["prompt"] == prompts.SHA and r["reply"]:
                n += db.execute("insert or ignore into lines values (?,?,?,?,?,?,?,?,?,?,?,?,null)",
                                (bytes.fromhex(r["key"]), r["model"], r["prompt"], r["id"], r["reply"], r.get("in"), r.get("out"), r.get("s"), r.get("why"), r.get("cut"),
                                 None, None)).rowcount
    db.execute("commit")
    db.close()
    return n


def export(folder):
    """The saved lines, one JSON text each, in the format take_over reads."""
    db = database(folder)
    for k, model, prompt, g, reply, i, o, s, why, cut in db.execute("select key, model, prompt, id, reply, tokens_in, tokens_out, s, why, cut from lines order by rowid"):
        yield json.dumps({"key": k.hex(), "id": g, "model": model, "prompt": prompt, "reply": reply, "in": i, "out": o, "s": s, "why": why, **({"cut": cut} if cut else {})},
                         ensure_ascii=False)
    db.close()


def main(argv):
    what, folder, *rest = argv
    if what == "run":
        run(folder)
    elif what == "resume":
        resume(folder)
    elif what == "pause":
        pause(folder, float(rest[0]) if rest else None)
    elif what == "status":
        print(json.dumps(snapshot(folder), indent=1))
    elif what == "take-over":
        print(take_over(folder, rest[0]), "lines taken over")
    elif what == "export":
        with open(rest[0], "x", encoding="utf-8", newline="\n") as fh:
            for line in export(folder):
                fh.write(line + "\n")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    main(sys.argv[1:])
