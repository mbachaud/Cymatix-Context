#!/usr/bin/env python3
"""The whole chain with made-up readings: a watch emulator, a phone emulator and
cymatix-home on this computer.

    ./build-engine.sh x86_64 && ./gradlew :phone:assembleMock :watch:assembleMock
    cargo build --manifest-path ../rust/mobile/Cargo.toml
    python mock-chain.py --watch emulator-5556 --phone emulator-5554 \
        --home ../rust/mobile/target/debug/cymatix-home

Two emulators can only be paired with a companion app from the Play Store, which
wants a Google account. So the mock builds replace the Wear OS data layer by a
connection through this computer. Everything else is what the real apps run.
"""

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).parent
APP = "com.cymatixcontext.sensors.mock"
LINK = "tcp:11470"


def run(*command, check=True, timeout=600):
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise SystemExit(f"{command}: {done.stdout}{done.stderr}")
    return done.stdout


class Device:
    def __init__(self, serial, name):
        self.serial, self.name = serial, name

    def adb(self, *args, check=True):
        return run("adb", "-s", self.serial, *args, check=check)

    def install(self, permissions):
        self.adb("uninstall", APP, check=False)
        apk = HERE / self.name / "build/outputs/apk/mock" / f"{self.name}-mock.apk"
        self.adb("install", str(apk))
        for permission in permissions:
            self.adb("shell", "pm", "grant", APP, f"android.permission.{permission}")

    def do(self, what, text=""):
        uri = f"content://{APP}.{self.name}"
        command = f"content call --uri {uri} --method {what}" + (f" --arg '{text}'" if text else "")
        # A slow emulator may give up waiting for the app to start; then
        # nothing was done yet.
        for _ in range(10):
            out = self.adb("shell", command + " 2>&1")
            if "Could not find provider" not in out:
                break
        found = re.search(r"answer=(.*)}\]?\s*$", out, re.S)
        if not found:
            raise SystemExit(f"{self.name} {what}: {out}")
        return found.group(1)

    def status(self):
        return json.loads(self.do("status"))


class Home:
    def __init__(self, program, folder):
        self.program, self.folder, self.server = program, folder, None

    def call(self, *args):
        return run(self.program, str(self.folder), *args)

    def pair(self):
        link = re.search(r"^cymatix://.*$", self.call("pair", "10.0.2.2"), re.M)
        return link.group(0)

    def start(self):
        command = [self.program, str(self.folder), "serve"]
        self.server = subprocess.Popen(command, stdout=subprocess.PIPE)
        self.server.stdout.readline()

    def stop(self):
        if self.server:
            self.server.kill()
            self.server.wait()
            self.server = None

    def texts(self):
        return json.loads(self.call("status"))["texts"]


def until(what, holds, seconds=90):
    end = time.monotonic() + seconds
    while not holds():
        if time.monotonic() > end:
            raise SystemExit(f"FAILED: {what}")
        time.sleep(1)
    print(f"ok: {what}", flush=True)


def expect(what, holds):
    until(what, lambda: holds, seconds=0)


def main():
    parser = argparse.ArgumentParser()
    for name in ("watch", "phone", "home"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args()
    watch, phone = Device(args.watch, "watch"), Device(args.phone, "phone")
    folder = Path(tempfile.mkdtemp(prefix="cymatix-home-"))
    home = Home(str(Path(args.home).resolve()), folder)
    try:
        chain(watch, phone, home)
    finally:
        home.stop()
        phone.adb("forward", "--remove", LINK, check=False)
        shutil.rmtree(folder)
    print("the whole chain works")


def chain(watch, phone, home):
    phone.adb("forward", "--remove", LINK, check=False)
    watch.install(["BODY_SENSORS", "ACTIVITY_RECOGNITION"])
    phone.install(["ACTIVITY_RECOGNITION"])

    def waiting():
        status = watch.status()
        return status["waiting"].get("phone", status["texts"])

    def confirmed():
        # Android freezes an app nobody uses. Play services wakes the real one
        # for a message; here the question does.
        phone.status()
        return waiting() == 0

    # A heart that beats faster 30 minutes ago, and 600 steps.
    heart = [f"heart_rate,{131 if m == 30 else 64 + m % 5},{m}" for m in range(1, 60)]
    steps = [f"steps,100,{m}" for m in range(5, 60, 10)]
    new = watch.do("readings", ";".join(heart + steps))
    expect("the watch keeps 65 readings", new == str(len(heart) + len(steps)))
    watch.do("summarize")
    expect("the watch finds its fastest heartbeat", "131" in watch.do("ask", "highest heart rate today"))

    watch.do("send")
    made = watch.status()["texts"]
    expect("without the phone everything waits on the watch", waiting() == made > 0)

    phone.adb("forward", LINK, LINK)
    phone.status()
    phone.do("lose_answer")
    watch.do("send")
    until("the phone gets what the watch sends", lambda: phone.status()["texts"] == made)
    expect("a lost confirmation leaves it waiting", waiting() == made)
    phone.status()
    watch.do("send")
    until("sent again, it is confirmed", confirmed)
    expect("and stored only once", phone.status()["texts"] == made)
    expect("the phone finds it", "131" in phone.do("ask", "highest heart rate today"))

    phone.do("collect")
    phone.do("summarize")
    of_both = phone.status()["texts"]
    expect("the phone adds summaries of its own", of_both > made)

    old_code = home.pair()
    phone.do("pair", old_code)
    said = phone.do("send_home")
    expect(f"with the computer off, the phone keeps it ({said})", said.startswith("not reached"))
    phone.do("pair", home.pair().replace("&key=", "&key=AAAA")[: len(old_code)])
    home.start()
    said = phone.do("send_home")
    expect(f"with a wrong key, nothing arrives ({said})", said.startswith("not reached") and home.texts() == 0)
    code = (home.folder / "pairing-key").read_text()
    phone.do("pair", code)
    said = phone.do("send_home")
    expect(f"with the right key, it arrives ({said})", said.startswith(f"sent {of_both} ") and home.texts() == of_both)
    expect("the computer finds the heartbeat of the watch", "131" in home.call("ask", "highest heart rate"))

    for device in (watch, phone):
        device.adb("shell", "am", "force-stop", APP)
    watch.do("readings", "steps,11,0")
    watch.do("summarize")
    phone.status()
    watch.do("send")
    until("after both apps were stopped, news still arrive", confirmed)
    said = phone.do("send_home")
    expect(f"and go on to the computer ({said})", re.match(r"sent [1-9]", said))
    every = phone.do("ask", "steps in the whole day today")
    expect("the new total replaces the old one", "611 steps" in every and " 600 steps" not in every)


if __name__ == "__main__":
    main()
