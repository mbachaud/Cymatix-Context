"""Makes the files of a release of the Rust version (``cymatix``).

    rust_release.py archive PROGRAM --version V --system linux-x64 --out DIR
    rust_release.py wheel   PROGRAM --version V --system linux-x64 --out DIR
    rust_release.py manifest DIR --version V
    rust_release.py check   DIR --version V --key PUBLIC
    rust_release.py keypair

``manifest`` lists the archives and wheels in DIR with their hashes. With the
private key in ``CYMATIX_RELEASE_SIGNING_KEY`` (64 hex digits) it is signed.
``check`` looks whether that signature fits and DIR holds every wheel as it was
signed, before they go to PyPI. ``keypair`` prints a new pair.

``cymatix update`` and the install scripts read what this writes
(rust/cymatix/src/lifecycle/release.rs, scripts/install.*).
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYSTEMS = ("windows-x64", "macos-arm64", "macos-x64", "linux-x64", "linux-arm64")
#: What pip calls them. Linux is built against glibc 2.28.
WHEEL_TAGS = {"windows-x64": "win_amd64", "macos-arm64": "macosx_11_0_arm64", "macos-x64": "macosx_10_12_x86_64",
              "linux-x64": "manylinux_2_28_x86_64", "linux-arm64": "manylinux_2_28_aarch64"}
#: Ours, and those of the libraries in the program (scripts/third_party_licenses.py).
LICENSES = ("LICENSE", "THIRD-PARTY-LICENSES.txt")
KEY = "CYMATIX_RELEASE_SIGNING_KEY"


def _program_name(system: str) -> str:
    return "cymatix.exe" if system.startswith("windows") else "cymatix"


def archive(program: Path, version: str, system: str, out: Path) -> Path:
    folder = f"cymatix-{version}-{system}"
    files = [(_program_name(system), program.read_bytes(), 0o755), *((name, (ROOT / name).read_bytes(), 0o644) for name in LICENSES)]
    out.mkdir(parents=True, exist_ok=True)
    if system.startswith("windows"):
        path = out / f"{folder}.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zipped:
            for name, data, _ in files:
                zipped.writestr(f"{folder}/{name}", data)
        return path
    path = out / f"{folder}.tar.gz"
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, data, mode in files:
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
    return path


def manifest(folder: Path, version: str) -> Path:
    lines = []
    for system in SYSTEMS:
        for end in (".zip", ".tar.gz"):
            path = folder / f"cymatix-{version}-{system}{end}"
            if path.exists():
                data = path.read_bytes()
                about = {"file": path.name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                lines.append(f"    {json.dumps(system)}: {json.dumps(about)}")
    if not lines:
        raise SystemExit(f"{folder} has no archive of {version}")
    wheels = [f"    {json.dumps(path.name)}: {json.dumps(hashlib.sha256(path.read_bytes()).hexdigest())}" for path in sorted(folder.glob("*.whl"))]
    # One archive a line: install.sh has nothing to read JSON with.
    text = '{\n  "format": 1,\n  "version": ' + json.dumps(version) + ',\n  "archives": {\n' + ",\n".join(lines) + "\n  }"
    text += (',\n  "wheels": {\n' + ",\n".join(wheels) + "\n  }" if wheels else "") + "\n}\n"
    path = folder / "manifest.json"
    path.write_bytes(text.encode())
    signature = folder / "manifest.sig"
    signature.unlink(missing_ok=True)
    key = os.environ.get(KEY, "").strip()
    if key:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        signature.write_bytes(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key)).sign(text.encode()))
    else:
        print(f"NOT SIGNED: {KEY} is not set, so no program will update to this", file=sys.stderr)
    return path


def check(folder: Path, version: str, public: str) -> list[str]:
    """The names of the wheels, if they are all there as they were signed."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    listed = (folder / "manifest.json").read_bytes()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify((folder / "manifest.sig").read_bytes(), listed)
    except InvalidSignature:
        raise SystemExit("the manifest has no good signature") from None
    about = json.loads(listed)
    if about["version"] != version:
        raise SystemExit(f"this is {about['version']}, not {version}")
    there = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in folder.glob("*.whl")}
    if len(there) != len(SYSTEMS) or there != about.get("wheels"):
        raise SystemExit("the wheels are not those that were signed")
    return sorted(there)


def _about_wheel(version: str) -> bytes:
    """What PyPI shows, and pip reads."""
    links = {"Homepage": "https://cymatix.tech", "Documentation": "https://cymatixcontext.com/wiki/",
             "Repository": "https://github.com/mbachaud/Cymatix-Context", "Issues": "https://github.com/mbachaud/Cymatix-Context/issues"}
    lines = ["Metadata-Version: 2.4", "Name: cymatix-context", f"Version: {version}",
             "Summary: Same query, same answer: deterministic RAG for agents", "Author: Michael Bachaud",
             "License-Expression: Apache-2.0", *(f"License-File: {name}" for name in LICENSES), "Keywords: llm,context,compression,retrieval,cymatics,rag,mcp",
             "Classifier: Development Status :: 4 - Beta", "Classifier: Intended Audience :: Developers",
             "Classifier: Programming Language :: Rust", "Classifier: Topic :: Scientific/Engineering :: Artificial Intelligence",
             *(f"Project-URL: {name}, {url}" for name, url in links.items()), "Description-Content-Type: text/markdown"]
    return ("\n".join(lines) + "\n\n" + (ROOT / "README.md").read_text(encoding="utf-8")).encode()


def wheel(program: Path, version: str, system: str, out: Path) -> Path:
    """A wheel that holds only the program."""
    version = version.replace("-b", "b")  # as Python writes a beta
    name, tag = "cymatix_context", f"py3-none-{WHEEL_TAGS[system]}"
    about = f"{name}-{version}.dist-info"
    files = [
        (f"{name}-{version}.data/scripts/{_program_name(system)}", program.read_bytes(), 0o755),
        (f"{about}/METADATA", _about_wheel(version), 0o644),
        (f"{about}/WHEEL", f"Wheel-Version: 1.0\nGenerator: rust_release.py\nRoot-Is-Purelib: false\nTag: {tag}\n".encode(), 0o644),
        *((f"{about}/licenses/{name}", (ROOT / name).read_bytes(), 0o644) for name in LICENSES),
    ]
    record = [f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}" for path, data, _ in files]
    files.append((f"{about}/RECORD", ("\n".join([*record, f"{about}/RECORD,,"]) + "\n").encode(), 0o644))
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}-{version}-{tag}.whl"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zipped:
        for file, data, mode in files:
            info = zipfile.ZipInfo(file, (1980, 1, 1, 0, 0, 0))
            info.external_attr, info.compress_type, info.create_system = (0o100000 | mode) << 16, zipfile.ZIP_DEFLATED, 3
            zipped.writestr(info, data)
    return path


def keypair() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(s.Encoding.Raw, s.PrivateFormat.Raw, s.NoEncryption()).hex()
    return private, key.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw).hex()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("archive", "wheel"):
        one = commands.add_parser(name)
        one.add_argument("program", type=Path)
        one.add_argument("--system", required=True, choices=SYSTEMS)
        one.add_argument("--out", required=True, type=Path)
        one.add_argument("--version", required=True)
    one = commands.add_parser("manifest")
    one.add_argument("folder", type=Path)
    one.add_argument("--version", required=True)
    one = commands.add_parser("check")
    one.add_argument("folder", type=Path)
    one.add_argument("--version", required=True)
    one.add_argument("--key", required=True)
    commands.add_parser("keypair")
    asked = parser.parse_args()
    if asked.command == "keypair":
        print("private {}\npublic {}".format(*keypair()))
        return 0
    if not re.fullmatch(r"\d[0-9A-Za-z.+-]*", asked.version):
        parser.error(f"{asked.version} is no version")
    if asked.command == "manifest":
        print(manifest(asked.folder, asked.version))
    elif asked.command == "check":
        print("\n".join(check(asked.folder, asked.version, asked.key)))
    else:
        make = archive if asked.command == "archive" else wheel
        print(make(asked.program, asked.version, asked.system, asked.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
