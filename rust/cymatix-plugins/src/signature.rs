//! Whether a plugin is as its publisher signed it (`plugins/signing.py`).
//! Nothing of the plugin runs for that.

use std::collections::BTreeMap;
use std::fmt;
use std::fs::{self, Metadata};
use std::path::{Path, PathBuf};

use ed25519_dalek::{Signature, VerifyingKey};
use sha2::{Digest, Sha256};

use crate::manifest::Manifest;

pub const MANIFEST: &str = "plugin.json";
pub const SIGNATURE: &str = "plugin.sig";

/// The public key of a publisher.
#[derive(Clone, Copy, Debug)]
pub struct Key(pub [u8; 32]);

/// Why a plugin does not run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Refused(pub String);

impl fmt::Display for Refused {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Refused {}

fn refused<T>(why: impl Into<String>) -> Result<T, Refused> {
    Err(Refused(why.into()))
}

/// A plain path below a folder, written with `/`.
pub fn is_safe(path: &str) -> bool {
    !path.contains(['\\', ':', '\0'])
        && path.split('/').all(|part| !["", ".", ".."].contains(&part))
}

/// A link, or a junction of Windows: it can lead anywhere.
pub fn is_link(about: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const REPARSE_POINT: u32 = 0x400;
        if about.file_attributes() & REPARSE_POINT != 0 {
            return true;
        }
    }
    about.file_type().is_symlink()
}

/// Whether this is the signature of this text under one of these keys.
pub fn is_signed(text: &[u8], signature: &[u8], keys: &[Key]) -> bool {
    let Ok(signature) = Signature::from_slice(signature) else {
        return false;
    };
    keys.iter().any(|key| {
        let key = VerifyingKey::from_bytes(&key.0);
        key.is_ok_and(|key| key.verify_strict(text, &signature).is_ok())
    })
}

/// Checks the signature under one of these keys, and every file.
pub fn verify(dir: &Path, keys: &[Key]) -> Result<Manifest, Refused> {
    let read = |name: &str| fs::read(dir.join(name));
    let text = read(MANIFEST).map_err(|e| Refused(format!("cannot read {MANIFEST}: {e}")))?;
    let signature = match read(SIGNATURE) {
        Ok(signature) => signature,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return refused("unsigned"),
        Err(e) => return refused(format!("cannot read {SIGNATURE}: {e}")),
    };
    if signature.len() != Signature::BYTE_SIZE {
        return refused("invalid signature (not 64 bytes)");
    }
    if !is_signed(&text, &signature, keys) {
        return refused("signature does not verify under any trusted key");
    }
    // Only now is its content of any interest.
    let manifest = Manifest::read(&text)?;
    let mut there = BTreeMap::new();
    list(dir, "", &mut there)?;
    for path in there.keys() {
        if !manifest.files.contains_key(path) {
            return refused(format!("unlisted file: {path}"));
        }
    }
    for (path, hash) in &manifest.files {
        let Some(file) = there.get(path) else {
            return refused(format!("missing file: {path}"));
        };
        let bytes = fs::read(file).map_err(|e| Refused(format!("cannot read {path}: {e}")))?;
        let is: String = Sha256::digest(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        if is != *hash {
            return refused(format!("hash mismatch: {path}"));
        }
    }
    Ok(manifest)
}

/// All files below a folder. A link or anything special is refused.
fn list(dir: &Path, prefix: &str, out: &mut BTreeMap<String, PathBuf>) -> Result<(), Refused> {
    let failed = |e: std::io::Error| Refused(format!("cannot list {prefix:?}: {e}"));
    for entry in fs::read_dir(dir).map_err(failed)? {
        let entry = entry.map_err(failed)?;
        let Ok(name) = entry.file_name().into_string() else {
            return refused(format!("a file name in {prefix:?} is no text"));
        };
        let name = format!("{prefix}{name}");
        let about = fs::symlink_metadata(entry.path()).map_err(failed)?;
        if is_link(&about) {
            return refused(format!("a link is not allowed: {name}"));
        }
        if about.is_dir() {
            list(&entry.path(), &format!("{name}/"), out)?;
        } else if !about.is_file() {
            return refused(format!("not a regular file: {name}"));
        } else if ![MANIFEST, SIGNATURE].contains(&name.as_str()) {
            out.insert(name, entry.path());
        }
    }
    Ok(())
}
