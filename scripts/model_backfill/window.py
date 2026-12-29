"""The small window behind the desktop icon: how far the backfill is, Pause and Resume. Needs nothing but Python.

    pythonw window.py FOLDER
"""
from __future__ import annotations

import os
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import backfill
import prompts

BACK, PANEL, TEXT, DIM, LINE = "#14181d", "#1d232a", "#e8ecf0", "#93a0ad", "#2c353f"
GREEN, AMBER, RED, BLUE = "#3fb77a", "#e0a23b", "#e0605a", "#4c97e8"
PAUSE_HOURS = 3
LOOKS = {                                                  # state: colour, headline
    "new": (DIM, "Not started yet"),
    "starting": (BLUE, "Starting"),
    "scanning": (BLUE, "Listing the pieces"),
    "gpu": (AMBER, "Waiting for the graphics card"),
    "loading": (BLUE, "Loading the model"),
    "writing": (GREEN, "Running"),
    "pausing": (AMBER, "Pausing after this piece"),
    "paused": (AMBER, "Paused"),
    "stopped": (AMBER, "Stopped"),
    "stuck": (RED, "Something is wrong"),
    "finished": (GREEN, "Finished"),
}


def span(seconds):
    if seconds >= 2 * 86400:
        return f"{seconds / 86400:.1f} days"
    if seconds >= 2 * 3600:
        return f"{seconds / 3600:.1f} hours"
    return f"{max(1, round(seconds / 60))} min"


def moment(t):
    day, today = time.localtime(t), time.localtime()
    clock = time.strftime("%I:%M %p", day).lstrip("0")
    return clock if day[:3] == today[:3] else f"{time.strftime('%a %b', day)} {day.tm_mday}, {clock}"


def explain(s, watched=True):
    """The line under the headline."""
    state = s["state"]
    if state == "stopped":
        return "It ended without being paused, such as by a restart. " + ("It carries on by itself within 10 minutes, or press Resume." if watched else "Press Resume to carry on.")
    if state == "stuck":
        return s["note"] + (" It tries again every 10 minutes." if watched else "")
    if state == "paused":
        return f"Carries on by itself at about {moment(s['resume_at'])}." if s["resume_at"] else "The graphics card is free. Press Resume when you want it to carry on."
    if state == "new":
        return "Press Start when you want it to begin."
    if state == "finished":
        return "Every piece has been read."
    return s["note"] or ("Keeps going when you close this window." if state == "writing" else "")


def figures(s):
    """(label, value) pairs for the four boxes."""
    each = s["each"]
    today = dict(s["days"]).get(time.strftime("%Y-%m-%d"), 0)
    left = "–" if not s["scanned"] else "none" if not s["todo"] else span(s["todo"] * each) if each else "–"
    end = moment(time.time() + s["todo"] * each).split(",")[0] if each and s["todo"] and s["scanned"] and s["state"] in ("writing", "gpu", "loading") else "–"
    return [("Time left", left), ("Done around", end), ("Per piece", f"{each:.2f} s" if each else "–"), ("Written today", f"{today:,}")]


class Window(tk.Tk):
    def __init__(self, folder):
        super().__init__()
        self.folder, self.job = Path(folder), backfill.settings(folder)
        self.watched = bool(self.job.get("task"))
        self.title(f"Backfill: {self.job['name']}")
        self.configure(bg=BACK, padx=22, pady=18)
        self.resizable(False, False)
        k = self.winfo_fpixels("1i") / 96                    # Windows scaling
        self.k, self.wide = k, round(520 * k)
        icon = Path(__file__).with_name("icon.ico")
        if icon.exists() and backfill.WINDOWS:
            self.iconbitmap(default=str(icon))
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("B.Horizontal.TProgressbar", troughcolor=PANEL, background=GREEN, bordercolor=PANEL, lightcolor=GREEN, darkcolor=GREEN, thickness=round(16 * k))
        for name, colour, fore in (("Main.TButton", BLUE, "#ffffff"), ("Side.TButton", PANEL, TEXT)):
            style.configure(name, background=colour, foreground=fore, borderwidth=0, focuscolor=TEXT, font=("Segoe UI Semibold", 10), padding=(round(16 * k), round(8 * k)))
            style.map(name, background=[("disabled", PANEL), ("active", LINE if colour == PANEL else "#5fa5ee")], foreground=[("disabled", "#5d6874")])

        def label(parent, size, colour=TEXT, bold=False, **more):
            return tk.Label(parent, bg=parent["bg"], fg=colour, font=("Segoe UI Semibold" if bold else "Segoe UI", size), anchor="w", justify="left", **more)
        self.name = label(self, 10, DIM, text=self.job["name"])
        self.name.pack(fill="x")
        self.head = label(self, 18, bold=True)
        self.head.pack(fill="x")
        self.line = label(self, 10, DIM, wraplength=self.wide)
        self.line.pack(fill="x", pady=(0, round(14 * k)))
        self.bar = ttk.Progressbar(self, style="B.Horizontal.TProgressbar", length=self.wide, maximum=1000)
        self.bar.pack(fill="x")
        self.far = label(self, 11)
        self.far.pack(fill="x", pady=(round(6 * k), round(14 * k)))
        row = tk.Frame(self, bg=BACK)
        row.pack(fill="x")
        self.boxes = []
        for i in range(4):
            box = tk.Frame(row, bg=PANEL, padx=round(12 * k), pady=round(8 * k))
            box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else round(8 * k), 0))
            row.columnconfigure(i, weight=1, uniform="box")
            pair = label(box, 9, DIM), label(box, 13, bold=True)
            for l in pair:
                l.pack(fill="x")
            self.boxes.append(pair)
        self.days_label = label(self, 9, DIM, text="Pieces per day")
        self.days_label.pack(fill="x", pady=(round(14 * k), round(4 * k)))
        self.days = tk.Canvas(self, width=self.wide, height=round(74 * k), bg=PANEL, highlightthickness=0)
        self.days.pack(fill="x")
        self.last = label(self, 9, DIM, wraplength=self.wide, height=3)
        self.last.configure(anchor="nw")
        self.last.pack(fill="x", pady=(round(12 * k), round(10 * k)))
        row = tk.Frame(self, bg=BACK)
        row.pack(fill="x")
        self.main = ttk.Button(row, style="Main.TButton", command=self.press)
        self.main.pack(side="left")
        self.short = ttk.Button(row, style="Side.TButton", text=f"Pause for {PAUSE_HOURS} hours", command=lambda: self.act(backfill.pause, PAUSE_HOURS))
        self.short.pack(side="left", padx=round(8 * k))
        ttk.Button(row, style="Side.TButton", text="Open folder", command=lambda: os.startfile(self.folder) if backfill.WINDOWS else None).pack(side="right")
        self.state_now = None
        self.show()

    def show(self):
        try:
            self.draw(backfill.snapshot(self.folder))
        except Exception as exc:  # noqa: BLE001 - a busy file must not end the window
            self.line.configure(text=f"Could not read the progress just now: {exc}")
        self.after(2000, self.show)

    def draw(self, s):
        self.state_now = state = s["state"]
        colour, head = LOOKS[state]
        self.head.configure(text=head, fg=colour)
        self.line.configure(text=explain(s, self.watched))
        done, whole = s["done"], s["done"] + s["todo"] + s["failed"]
        ttk.Style(self).configure("B.Horizontal.TProgressbar", background=colour, lightcolor=colour, darkcolor=colour)
        self.bar["value"] = 1000 * done / whole if whole and s["scanned"] else 0
        if not whole:
            far = "The pieces are listed first. That takes a few minutes."
        elif not s["scanned"]:
            far = f"{whole + s['short'] + s['same']:,} pieces listed so far"
        else:
            far = f"{done:,} of {whole:,} pieces ({100 * done / whole:.1f}%)" + (f", {s['failed']:,} set aside" if s["failed"] else "")
        self.far.configure(text=far)
        for (a, b), (name, value) in zip(self.boxes, figures(s)):
            a.configure(text=name)
            b.configure(text=value)
        self.draw_days(s["days"], colour)
        if s["last"]:
            about = prompts.parse(s["last"][1])["F"].split("\n")[0]
            self.last.configure(text=f"Last piece, {moment(s['last'][2])}: {about[:260]}")
        running = state in ("starting", "scanning", "gpu", "loading", "writing")
        self.main.configure(text="Start" if state == "new" else "Pause" if running else "Pausing" if state == "pausing" else "Look for new pieces" if state == "finished" else "Resume")
        self.main.state(["disabled" if state == "pausing" else "!disabled"])
        self.short.state(["!disabled" if running else "disabled"])

    def draw_days(self, days, colour):
        c, k = self.days, self.k
        c.delete("all")
        high, wide, most = round(74 * k), self.wide, max((n for _, n in days), default=0)
        if not most:
            c.create_text(wide / 2, high / 2, text="Shows a bar for each day once it has started", fill=DIM, font=("Segoe UI", 9))
            return
        step = min(wide / len(days), 40 * k)
        for i, (day, n) in enumerate(days):
            x, top = i * step + 5 * k, high - 18 * k - (high - 34 * k) * n / most
            c.create_rectangle(x, top, x + step - 8 * k, high - 18 * k, fill=BLUE, width=0)
            if step >= 26 * k or i % 3 == 0:
                c.create_text(x + (step - 8 * k) / 2, high - 9 * k, text=str(int(day[8:])), fill=DIM, font=("Segoe UI", 8))
            if n == most:
                c.create_text(max(x + (step - 8 * k) / 2, 20 * k), top - 7 * k, text=f"{n:,}", fill=TEXT, font=("Segoe UI", 8))

    def press(self):
        if self.state_now in ("starting", "scanning", "gpu", "loading", "writing"):
            return self.act(backfill.pause)
        if self.state_now == "new" and not messagebox.askokcancel(
                "Start the backfill?", self.job.get("before_start", "The model uses the graphics card until it is done or you press Pause."), parent=self):
            return
        self.act(backfill.resume)
        backfill.start(self.folder)

    def act(self, what, *rest):
        try:
            what(self.folder, *rest)
            self.draw(backfill.snapshot(self.folder))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("That did not work", str(exc), parent=self)


def main():
    if backfill.WINDOWS:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except OSError:
            pass
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("cymatix.backfill")
    Window(sys.argv[1]).mainloop()


if __name__ == "__main__":
    main()
