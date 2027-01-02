#!/usr/bin/env bash
# Builds the Rust engine for the apps, into common/src/main/jniLibs.
# Needs ANDROID_NDK_HOME and `cargo install cargo-ndk`.
# `./build-engine.sh x86_64` builds for the emulator instead.
# armeabi-v7a is for the watches, which are 32 bit; arm64-v8a for the phones.
set -euo pipefail
cd "$(dirname "$0")/../rust/mobile"
if [ "${1:-}" = x86_64 ]; then
  rustup target add x86_64-linux-android
  targets=(-t x86_64)
else
  rustup target add armv7-linux-androideabi aarch64-linux-android
  targets=(-t armeabi-v7a -t arm64-v8a)
fi
cargo ndk --platform 30 "${targets[@]}" \
  -o ../../android/common/src/main/jniLibs build --release --locked --lib --no-default-features
