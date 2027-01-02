#!/usr/bin/env bash
# Builds the Rust engine for the apps, into common/src/main/jniLibs.
# Needs ANDROID_NDK_HOME and `cargo install cargo-ndk`.
# armeabi-v7a is for the watches, which are 32 bit; arm64-v8a for the phones.
set -euo pipefail
cd "$(dirname "$0")/../rust/mobile"
rustup target add armv7-linux-androideabi aarch64-linux-android
cargo ndk --platform 30 -t armeabi-v7a -t arm64-v8a \
  -o ../../android/common/src/main/jniLibs build --release --locked --lib --no-default-features
