#!/usr/bin/env bash
# Starts a phone emulator (emulator-5554) and a watch emulator (emulator-5556)
# for mock-chain.py, and waits until both can be used. Needs ANDROID_HOME and a
# computer with virtualization (KVM on Linux).
set -euo pipefail
tools="$ANDROID_HOME/cmdline-tools/latest/bin"
adb="$ANDROID_HOME/platform-tools/adb"
phone="system-images;android-34;aosp_atd;x86_64"
watch="system-images;android-33;android-wear;x86_64"
# The two tools do not look in the same folder where XDG_CONFIG_HOME is set.
export ANDROID_AVD_HOME="${ANDROID_AVD_HOME:-$HOME/.android/avd}"
mkdir -p "$ANDROID_AVD_HOME"
set +o pipefail # `yes` ends with a broken pipe
yes | "$tools/sdkmanager" emulator platform-tools "$phone" "$watch" >/dev/null
set -o pipefail
echo no | "$tools/avdmanager" create avd --force -n mock-phone -k "$phone" -d pixel_5
echo no | "$tools/avdmanager" create avd --force -n mock-watch -k "$watch" -d wearos_small_round
for avd in mock-phone mock-watch; do
  echo "disk.dataPartition.size=2G" >>"$ANDROID_AVD_HOME/$avd.avd/config.ini"
done

start() {
  nohup "$ANDROID_HOME/emulator/emulator" -avd "$1" -port "$2" -no-window -no-audio \
    -no-boot-anim -no-snapshot -gpu swiftshader_indirect -memory 2048 -cores 2 >"/tmp/$1.log" 2>&1 &
  sleep 5
  kill -0 $! || { cat "/tmp/$1.log"; exit 1; }
}
start mock-phone 5554
start mock-watch 5556
for port in 5554 5556; do
  for _ in $(seq 120); do
    [ "$("$adb" -s "emulator-$port" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ] && break
    sleep 5
  done
  "$adb" -s "emulator-$port" shell getprop sys.boot_completed | grep -q 1 || { echo "emulator-$port did not start"; tail /tmp/mock-*.log; exit 1; }
done
# The phone only sends over Wi-Fi.
"$adb" -s emulator-5554 root
"$adb" -s emulator-5554 wait-for-device
"$adb" -s emulator-5554 shell 'svc wifi enable; svc data disable; sleep 5; cmd wifi connect-network AndroidWifi open'
for _ in $(seq 30); do
  "$adb" -s emulator-5554 shell cmd wifi status | grep -q "is connected to" && exit 0
  sleep 2
done
echo "the phone has no Wi-Fi"
exit 1
