//! The log of the launcher: on stderr and in `~/.cymatix/launcher`, where it
//! can be read after the launcher was started without a window.

use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};

use super::host_status::utc;
use super::state::now;

const LARGEST: u64 = 2 * 1024 * 1024;
/// How many older files are kept.
const KEPT: usize = 3;

/// From here on everything is logged to these places.
pub fn begin(folder: &Path, also: Option<&Path>, is_verbose: bool) {
    let opened = std::fs::create_dir_all(folder)
        .and_then(|()| Rotating::open(folder.join("launcher.log"), LARGEST));
    let problem = opened
        .as_ref()
        .err()
        .map(|e| format!("there is no launcher.log: {e}"));
    let mut files: Vec<Box<dyn Write + Send>> = vec![Box::new(io::stderr())];
    if let Ok(file) = opened {
        files.push(Box::new(file));
    }
    let also = also.map(|path| OpenOptions::new().create(true).append(true).open(path));
    let other = match also {
        Some(Ok(file)) => {
            files.push(Box::new(file));
            None
        }
        Some(Err(e)) => Some(format!("--log-file cannot be written: {e}")),
        None => None,
    };
    let usual = if is_verbose { "debug" } else { "info" };
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or(usual))
        .target(env_logger::Target::Pipe(Box::new(Several(files))))
        .format(|out, record| {
            let (at, level) = (utc(now()), record.level());
            writeln!(out, "[{at}] {} {level}: {}", record.target(), record.args())
        })
        .init();
    for problem in [problem, other].into_iter().flatten() {
        log::warn!("{problem}");
    }
}

/// Writes to all of them. One that fails does not keep the others from it.
struct Several(Vec<Box<dyn Write + Send>>);

impl Write for Several {
    fn write(&mut self, text: &[u8]) -> io::Result<usize> {
        for file in &mut self.0 {
            let _ = file.write_all(text);
        }
        Ok(text.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        for file in &mut self.0 {
            let _ = file.flush();
        }
        Ok(())
    }
}

/// A file that is set aside when it has grown too large.
struct Rotating {
    path: PathBuf,
    file: Option<File>,
    size: u64,
    largest: u64,
}

impl Rotating {
    fn open(path: PathBuf, largest: u64) -> io::Result<Self> {
        let file = OpenOptions::new().create(true).append(true).open(&path)?;
        Ok(Self {
            size: file.metadata()?.len(),
            file: Some(file),
            path,
            largest,
        })
    }

    fn numbered(&self, n: usize) -> PathBuf {
        let mut path = self.path.clone().into_os_string();
        path.push(format!(".{n}"));
        path.into()
    }

    fn rotate(&mut self) -> io::Result<()> {
        // Windows does not rename a file that is open.
        self.file = None;
        for n in (1..KEPT).rev() {
            let _ = std::fs::rename(self.numbered(n), self.numbered(n + 1));
        }
        // If another launcher has it open, it goes on growing.
        let _ = std::fs::rename(&self.path, self.numbered(1));
        *self = Self::open(self.path.clone(), self.largest)?;
        if self.size >= self.largest {
            self.largest = self.size + LARGEST;
        }
        Ok(())
    }
}

impl Write for Rotating {
    fn write(&mut self, text: &[u8]) -> io::Result<usize> {
        if self.size + text.len() as u64 > self.largest {
            self.rotate()?;
        }
        let Some(file) = &mut self.file else {
            return Ok(text.len());
        };
        let written = file.write(text)?;
        self.size += written as u64;
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.file.as_mut().map_or(Ok(()), File::flush)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_full_file_is_set_aside() {
        let folder = std::env::temp_dir().join(format!("cymatix-log-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let mut log = Rotating::open(folder.join("x.log"), 10).unwrap();
        for line in [
            "one\n",
            "two\n",
            "three\n",
            "four\n",
            "five five\n",
            "six six\n",
            "seven\n",
        ] {
            log.write_all(line.as_bytes()).unwrap();
        }
        let read = |name: &str| std::fs::read_to_string(folder.join(name)).unwrap();
        assert_eq!(read("x.log"), "seven\n");
        assert_eq!(read("x.log.1"), "six six\n");
        assert_eq!(read("x.log.2"), "five five\n");
        assert_eq!(read("x.log.3"), "four\n");
        assert!(!folder.join("x.log.4").exists());
        std::fs::remove_dir_all(folder).unwrap();
    }
}
