//! Releases: what there is, whether it is ours, and getting it.
//!
//! A release has one archive for each system, `manifest.json` with their
//! hashes, and `manifest.sig`, its Ed25519 signature. Nothing in the manifest
//! is believed before that fits.

use std::io::{Cursor, Read, Write};
use std::path::Path;
use std::time::Duration;

use cymatix_plugins::{is_signed, system, Key};
use reqwest::blocking::{Client, Response};
use reqwest::redirect::Policy;
use reqwest::Url;
use serde_json::Value;
use sha2::{Digest, Sha256};

pub const MANIFEST: &str = "manifest.json";
pub const SIGNATURE: &str = "manifest.sig";
const FORMAT: u64 = 1;
const RELEASES: &str = "https://github.com/mbachaud/Cymatix-Context/releases";
/// For testing the whole way: another place to get releases from. They need
/// the same signature.
const VARIABLE: &str = "CYMATIX_RELEASES_URL";
/// The key that releases are signed with, in hex. It is a part of the program,
/// and nothing changes it later. Without one there are no updates.
const KEY: Option<&str> = option_env!("CYMATIX_RELEASE_KEY");
/// What is built to be given to people must know it. This is set there.
const _: () = {
    let is_release = matches!(option_env!("CYMATIX_RELEASE_BUILD"), Some(set) if !set.is_empty());
    let has_key = matches!(KEY, Some(key) if key.len() == 64);
    assert!(
        has_key || !is_release,
        "a release needs CYMATIX_RELEASE_KEY, the public half of its key"
    );
};
const LARGEST_ARCHIVE: u64 = 200 * 1024 * 1024;
const LARGEST_PROGRAM: u64 = 400 * 1024 * 1024;
const LARGEST_TEXT: u64 = 1024 * 1024;

/// Where releases come from, and who has to have signed them.
pub struct Source {
    pub base: String,
    pub keys: Vec<Key>,
}

#[derive(Clone, Debug)]
pub struct Release {
    pub version: String,
    file: String,
    sha256: String,
    pub size: u64,
    /// The folder with its files.
    url: String,
}

/// `1.2.3` and the like, which can be a part of an address or of a name.
pub fn is_version(text: &str) -> bool {
    let is_plain = |b: u8| b.is_ascii_alphanumeric() || b".-+".contains(&b);
    text.len() <= 64
        && text.starts_with(|c: char| c.is_ascii_digit())
        && text.bytes().all(is_plain)
        && !text.contains("..")
}

fn is_here(url: &Url) -> bool {
    let host = url.host_str().unwrap_or_default();
    url.scheme() == "http" && ["127.0.0.1", "localhost", "[::1]"].contains(&host)
}

impl Source {
    pub fn real(env: &dyn Fn(&str) -> Option<String>) -> Result<Self, String> {
        let base = env(VARIABLE).filter(|url| !url.is_empty());
        let base = base.unwrap_or_else(|| RELEASES.into());
        let url = Url::parse(&base).map_err(|e| format!("{VARIABLE} is no address: {e}"))?;
        if url.scheme() != "https" && !is_here(&url) {
            return Err(format!("{VARIABLE} must use https"));
        }
        let keys = match KEY.filter(|key| !key.is_empty()) {
            None => Vec::new(),
            Some(key) => vec![read_key(key).ok_or("this program was built with a bad key")?],
        };
        Ok(Self {
            base: base.trim_end_matches('/').into(),
            keys,
        })
    }

    fn client(&self) -> Result<Client, String> {
        let is_local = Url::parse(&self.base).is_ok_and(|url| is_here(&url));
        let client = Client::builder()
            .connect_timeout(Duration::from_secs(15))
            .timeout(Duration::from_secs(20 * 60))
            .redirect(Policy::custom(move |attempt| {
                // The files lie on another server, but never an open one.
                let is_safe = attempt.url().scheme() == "https" || is_local;
                match is_safe && attempt.previous().len() < 6 {
                    true => attempt.follow(),
                    false => attempt.error("led to an unsafe place"),
                }
            }));
        if is_local {
            let client = client.no_proxy().tls_certs_only([]).build();
            return client.map_err(|e| e.to_string());
        }
        let none = "this system has no root certificates to check the server with. \
                    Many call the package for them ca-certificates";
        client.build().map_err(|_| none.into())
    }

    fn get(&self, client: &Client, url: &str) -> Result<Response, String> {
        let answer = client.get(url).send();
        let answer = answer.map_err(|e| format!("{url}: {}", in_words(&e)))?;
        let status = answer.status();
        match status.is_success() {
            true => Ok(answer),
            false => Err(format!("{url} answers {}", status.as_u16())),
        }
    }

    /// The newest release, or the one with this version.
    pub fn latest(&self, version: Option<&str>) -> Result<Release, String> {
        if self.keys.is_empty() {
            return Err(
                "this program knows no key to check releases with, so it cannot update itself. \
                 Install the new version as you installed this one."
                    .into(),
            );
        }
        let folder = match version {
            None => format!("{}/latest/download", self.base),
            Some(version) if is_version(version) => format!("{}/download/v{version}", self.base),
            Some(version) => return Err(format!("{version:?} is no version")),
        };
        let client = self.client()?;
        let read = |name: &str| -> Result<Vec<u8>, String> {
            let url = format!("{folder}/{name}");
            let answer = self.get(&client, &url)?;
            let mut text = Vec::new();
            let read = answer.take(LARGEST_TEXT).read_to_end(&mut text);
            read.map_err(|_| format!("{url}: the connection broke off"))?;
            Ok(text)
        };
        let (manifest, signature) = (read(MANIFEST)?, read(SIGNATURE)?);
        if !is_signed(&manifest, &signature, &self.keys) {
            return Err("the release has no good signature, so it is not used".into());
        }
        let release = Release::read(&manifest, folder.clone())
            .map_err(|why| format!("the release cannot be used: {why}"))?;
        match version.filter(|version| *version != release.version) {
            None => Ok(release),
            Some(version) => {
                let is = release.version;
                Err(format!(
                    "version {version} was asked for, and {is} was sent"
                ))
            }
        }
    }

    /// Writes the program of a release to `to`, which must not exist.
    pub fn fetch(&self, release: &Release, to: &Path) -> Result<(), String> {
        let url = format!("{}/{}", release.url, release.file);
        let answer = self.get(&self.client()?, &url)?;
        let mut archive = Vec::new();
        let read = answer.take(release.size + 1).read_to_end(&mut archive);
        read.map_err(|_| format!("{url}: the connection broke off"))?;
        if archive.len() as u64 != release.size {
            return Err(format!(
                "{url}: the connection broke off or it has another size"
            ));
        }
        let hash: String = Sha256::digest(&archive)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        if hash != release.sha256 {
            return Err(format!("{url} has another hash than the release says"));
        }
        let program = release.program(&archive)?;
        let failed = |e: std::io::Error| format!("{} cannot be written: {e}", to.display());
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o755);
        let mut file = options.open(to).map_err(failed)?;
        file.write_all(&program).map_err(failed)?;
        // It must be on the disk before it takes the place of the old one.
        file.sync_all().map_err(failed)
    }
}

fn read_key(hex: &str) -> Option<Key> {
    let is_hex = hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit());
    let mut key = [0u8; 32];
    for (at, byte) in key.iter_mut().enumerate() {
        *byte = u8::from_str_radix(is_hex.then(|| &hex[at * 2..at * 2 + 2])?, 16).ok()?;
    }
    Some(Key(key))
}

fn in_words(e: &reqwest::Error) -> &'static str {
    match e {
        e if e.is_timeout() => "it took too long",
        e if e.is_connect() => "no connection",
        e if e.is_redirect() => "it leads to an unsafe place",
        _ => "the connection broke off",
    }
}

impl Release {
    fn read(manifest: &[u8], url: String) -> Result<Self, String> {
        let manifest: Value =
            serde_json::from_slice(manifest).map_err(|e| format!("it is no JSON: {e}"))?;
        if manifest["format"].as_u64() != Some(FORMAT) {
            return Err("its format needs a newer Cymatix".into());
        }
        let version = manifest["version"].as_str().filter(|v| is_version(v));
        let version = version.ok_or("its version makes no sense")?;
        let one = &manifest["archives"][system()];
        if one.is_null() {
            return Err(format!("it has no program for {}", system()));
        }
        let name = format!("cymatix-{version}-{}", system());
        let file = one["file"].as_str();
        let file = file.filter(|file| {
            file.strip_prefix(&name)
                .is_some_and(|end| [".zip", ".tar.gz"].contains(&end))
        });
        let is_hash = |hash: &&str| hash.len() == 64 && hash.bytes().all(|b| b.is_ascii_hexdigit());
        let size = one["size"].as_u64();
        Ok(Self {
            version: version.into(),
            file: file.ok_or("its file has an odd name")?.into(),
            sha256: one["sha256"]
                .as_str()
                .filter(is_hash)
                .ok_or("it has no hash")?
                .to_lowercase(),
            size: size
                .filter(|size| (1..=LARGEST_ARCHIVE).contains(size))
                .ok_or("its size makes no sense")?,
            url,
        })
    }

    /// The program in the archive.
    fn program(&self, archive: &[u8]) -> Result<Vec<u8>, String> {
        let bad = |why: String| format!("{} is damaged: {why}", self.file);
        let suffix = std::env::consts::EXE_SUFFIX;
        let wanted = format!("cymatix-{}-{}/cymatix{suffix}", self.version, system());
        let mut program = Vec::new();
        if self.file.ends_with(".zip") {
            let mut zip = zip::ZipArchive::new(Cursor::new(archive));
            let zip = zip.as_mut().map_err(|e| bad(e.to_string()))?;
            let file = zip.by_name(&wanted).map_err(|e| bad(e.to_string()))?;
            let read = file.take(LARGEST_PROGRAM).read_to_end(&mut program);
            read.map_err(|e| bad(e.to_string()))?;
            return Ok(program);
        }
        let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(archive));
        for file in tar.entries().map_err(|e| bad(e.to_string()))? {
            let file = file.map_err(|e| bad(e.to_string()))?;
            let is_it = file.path().is_ok_and(|path| path == Path::new(&wanted));
            if is_it && file.header().entry_type().is_file() {
                let read = file.take(LARGEST_PROGRAM).read_to_end(&mut program);
                read.map_err(|e| bad(e.to_string()))?;
                return Ok(program);
            }
        }
        Err(bad(format!("it has no {wanted}")))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_version_can_be_a_part_of_an_address() {
        for good in ["1", "0.16.0", "1.0.0-rc.1", "1.0+b5"] {
            assert!(is_version(good), "{good}");
        }
        for bad in ["", "v1", "1/2", "1..2", "1 2", "latest", "1%2f"] {
            assert!(!is_version(bad), "{bad}");
        }
    }

    #[test]
    fn only_a_safe_place_has_releases() {
        let from = |url: &'static str| Source::real(&move |_| Some(url.into()));
        assert_eq!(from("").unwrap().base, RELEASES);
        assert!(from("http://127.0.0.1:5/x/").unwrap().base.ends_with("/x"));
        for bad in ["http://example.com", "file:///x", "x"] {
            assert!(from(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_key_is_64_digits() {
        assert_eq!(read_key(&"0a".repeat(32)).unwrap().0, [10; 32]);
        for bad in ["", "0a", &"0g".repeat(32), &"é".repeat(32)] {
            assert!(read_key(bad).is_none());
        }
    }
}
