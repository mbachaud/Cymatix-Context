#!/bin/sh
# Installs the Rust version of Cymatix (cymatix-rs) for this user.
#
#   sh install.sh [--version X.Y.Z] [--dir FOLDER] [--no-link]
#
# It downloads the program, checks its hash, and puts it into
# ~/.local/share/cymatix/bin with a link in ~/.local/bin. It never asks for
# admin rights and changes no shell settings. `cymatix-rs update` updates it.
set -eu

say() { printf '%s\n' "$*"; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

get() { # URL FILE
  case "$1" in
    https://* | http://127.0.0.1:* | http://localhost:*) ;;
    *) fail "$1 is not a safe address" ;;
  esac
  if command -v curl >/dev/null 2>&1; then
    curl --fail --silent --show-error --location --connect-timeout 15 --max-time 1200 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -T 60 -O "$2" "$1"
  else
    fail "curl or wget is needed"
  fi || fail "$1 could not be downloaded"
}

hash_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d ' ' -f 1
  else
    shasum -a 256 "$1" | cut -d ' ' -f 1
  fi
}

# Everything is in a function, so that half a download does nothing.
main() {
  version="" dir="${XDG_DATA_HOME:-$HOME/.local/share}/cymatix/bin" links=1
  while [ $# -gt 0 ]; do
    case "$1" in
      --version) [ $# -gt 1 ] || fail "--version needs a version"; version="$2"; shift 2 ;;
      --dir) [ $# -gt 1 ] || fail "--dir needs a folder"; dir="$2"; shift 2 ;;
      --no-link) links=0; shift ;;
      *) fail "unknown option $1; there are --version, --dir and --no-link" ;;
    esac
  done
  case "$version" in *[!0-9A-Za-z.+-]*) fail "$version is no version" ;; esac

  case "$(uname -s)" in
    Linux) system=linux ;;
    Darwin) system=macos ;;
    *) fail "there is no program for $(uname -s) here; for Windows there is install.ps1" ;;
  esac
  case "$(uname -m)" in
    x86_64 | amd64) system="$system-x64" ;;
    arm64 | aarch64) system="$system-arm64" ;;
    *) fail "there is no program for $(uname -m)" ;;
  esac

  base="${CYMATIX_RELEASES_URL:-https://github.com/mbachaud/Cymatix-Context/releases}"
  if [ -n "$version" ]; then from="$base/download/v$version"; else from="$base/latest/download"; fi

  mkdir -p "$dir"
  dir="$(cd "$dir" && pwd)"
  # On the same disk, so that the last step is only a new name.
  work="$(mktemp -d "$dir/.install.XXXXXX")"
  trap 'rm -rf "$work"' EXIT
  trap 'exit 1' HUP INT TERM

  get "$from/manifest.json" "$work/manifest.json"
  # The release tool writes one archive a line.
  line="$(grep "^ *\"$system\": " "$work/manifest.json" || true)"
  file="$(printf '%s' "$line" | sed -n 's/.*"file": "\([0-9A-Za-z.+-]*\)".*/\1/p')"
  wanted="$(printf '%s' "$line" | sed -n 's/.*"sha256": "\([0-9a-f]*\)".*/\1/p')"
  { [ -n "$file" ] && [ "${#wanted}" = 64 ]; } || fail "this release has no program for $system"

  say "Downloading $file"
  get "$from/$file" "$work/$file"
  [ "$(hash_of "$work/$file")" = "$wanted" ] || fail "$file has another hash than the release says"
  tar -xzf "$work/$file" -C "$work"
  new="$work/${file%.tar.gz}/cymatix-rs"
  chmod 755 "$new"
  is="$("$new" --version)" || fail "the program does not run on this computer"

  mv -f "$new" "$dir/cymatix-rs"
  printf '{"installed_by": "install.sh"}\n' > "$dir/.cymatix-rs-install.json"
  say "Installed $is in $dir"

  [ "$links" = 1 ] || return 0
  link="$HOME/.local/bin/cymatix-rs"
  mkdir -p "$HOME/.local/bin"
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    say "$link is another program and stays. Start this one as $dir/cymatix-rs"
    return 0
  fi
  ln -sf "$dir/cymatix-rs" "$link"
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) say "Start it with: cymatix-rs launcher" ;;
    *)
      say "Add this line to the settings of your shell, such as ~/.profile, and open a new terminal:"
      say "  export PATH=\"\$HOME/.local/bin:\$PATH\""
      ;;
  esac
}

main "$@"
