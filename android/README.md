# Cymatix on a watch and a phone

> **Experimental, not released.** Two test apps that run the Cymatix engine on
> the device itself. Nothing goes to a cloud.

```
watch (Wear OS)            phone (Android)              computer
heart rate, steps,         steps, air pressure,         cymatix-home
floors, energy             brightness, battery          a store of its own
   │ own store                │ own store                   ▲
   └── Wear OS data layer ───▶└── sealed, over Wi-Fi ───────┘
```

- **Readings** stay in a table on the device that took them, for 14 days.
- **Summaries** go into the store: one text for each hour and each day, such as
  "Heart rate: average 72 beats per minute, lowest 58 at 3:12 PM, highest 110 at
  3:40 PM". Search by words finds nothing in bare numbers. When readings come
  late, the text is written again and the earlier one is hidden.
- **Sync** sends only summaries, and only what the other side has not confirmed.
  The watch sends to the phone, the phone sends its own and the watch's on.
- Every 15 minutes, as far as Android allows while the device sleeps.

The logic is in [`rust/mobile`](../rust/mobile) and is tested there without a
device. The apps read the sensors and show the result.

## Limits

- "Today" and "yesterday" are searched as dates. Other arithmetic over time ("my
  highest heart rate this month") is not done: search returns texts, it does not
  compare numbers across them.
- On the watch the sampling rate of Health Services applies. This is no medical device.
- The summaries on the computer are stored unencrypted, as in any Cymatix store.

## Build

Needs JDK 17 or later, the Android SDK (platform 36), an NDK, and
`cargo install cargo-ndk`.

```bash
export ANDROID_HOME=... ANDROID_NDK_HOME=...
./build-engine.sh
./gradlew :phone:assembleDebug :watch:assembleDebug
cargo build --release --manifest-path ../rust/mobile/Cargo.toml   # cymatix-home
```

Both apps must be signed with the same key, or the watch and the phone do not
hear each other. So build them on one computer.

## Try it without devices

`start-emulators.sh` starts a phone and a watch, and `mock-chain.py` runs
made-up readings from the watch over the phone to `cymatix-home`. It also takes
away the phone, the computer and the right key. The workflow `mobile.yml` does
the same for every change.

Two emulators can only be paired with a companion app from the Play Store, which
wants a Google account. So the `mock` builds replace the Wear OS data layer by a
connection through the computer, and the readings do not come from sensors.

## Install

Phone: open the APK on it, or `adb install`. Watch: turn on Developer options
(tap Settings, About watch, Software information, Software version seven times),
then Wireless debugging, and from a computer in the same Wi-Fi:

```bash
adb pair WATCH:PAIRING_PORT      # shows under "Pair new device"
adb connect WATCH:PORT
adb -s WATCH:PORT install watch-debug.apk
```

Computer:

```bash
cymatix-home FOLDER pair         # QR code: scan it with the camera of the phone
cymatix-home FOLDER serve        # let it through the firewall for private networks
cymatix-home FOLDER ask "heart rate on Friday 1 January"
```

## Safety

- The key from the pairing code seals every message (XChaCha20-Poly1305), both
  ways. A computer at the same address in another network gets bytes it cannot
  read, and its answer is not accepted.
- The phone asks before it pairs, since any web page can open a pairing link.
- No backup by Android, and no trace of questions on the devices.
- **Never put real readings into this repository**, also not in a test or a log.
