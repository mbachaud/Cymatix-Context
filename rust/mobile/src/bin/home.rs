//! `cymatix-home`: gets the summaries of a phone and a watch into a store of
//! their own on this computer.

use std::io::Write as _;
use std::net::{TcpListener, UdpSocket};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use cymatix_core::clock::SystemClock;
use cymatix_mobile::home::{serve, Pairing, PORT};
use cymatix_mobile::Node;
use qrcode::render::unicode;
use qrcode::QrCode;

const USAGE: &str = "\
cymatix-home FOLDER pair [ADDRESS]   make a new key and show it as a QR code for the phone
cymatix-home FOLDER serve            receive from the phone until stopped
cymatix-home FOLDER ask QUESTION     search what has arrived
cymatix-home FOLDER status

FOLDER holds the store (genomes/main/genome.db), so `cymatix serve` and
`cymatix query` work in it too. ADDRESS is where the phone finds this computer,
such as 192.168.1.20 or 192.168.1.20:11460; without it, it is found out.";

fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}

type Failed = Box<dyn std::error::Error>;

fn run() -> Result<(), Failed> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let [folder, command, rest @ ..] = args.as_slice() else {
        return Err(USAGE.into());
    };
    let folder = PathBuf::from(folder);
    let node = || Node::open(&folder, "home", Arc::new(SystemClock));
    match (*command, rest) {
        ("pair", []) => pair(&folder, &own_address()?),
        ("pair", [address]) => pair(&folder, address),
        ("serve", []) => {
            let link = std::fs::read_to_string(key_file(&folder))
                .map_err(|_| "no key yet: run `pair` first")?;
            let pairing = Pairing::read(&link)?;
            let port = pairing.address.rsplit(':').next().unwrap_or_default();
            let listener = TcpListener::bind(("0.0.0.0", port.parse::<u16>()?))?;
            println!("receiving at {}", pairing.address);
            serve(Arc::new(node()?), pairing, &listener, |what| {
                println!("{what}")
            });
            Ok(())
        }
        ("ask", [_, ..]) => {
            // This program does not know the time zone; name the date instead.
            println!("{:#}", node()?.ask(&rest.join(" "), 0)?);
            Ok(())
        }
        ("status", []) => {
            println!("{:#}", node()?.status()?);
            Ok(())
        }
        _ => Err(USAGE.into()),
    }
}

fn key_file(folder: &Path) -> PathBuf {
    folder.join("pairing-key")
}

fn pair(folder: &Path, address: &str) -> Result<(), Failed> {
    let address = match address.contains(':') {
        true => address.to_string(),
        false => format!("{address}:{PORT}"),
    };
    let link = Pairing::new(address)?.link();
    // It is written and read back in the same form, so a typo shows here.
    Pairing::read(&link)?;
    std::fs::create_dir_all(folder)?;
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    options.open(key_file(folder))?.write_all(link.as_bytes())?;
    let picture = QrCode::new(&link)?.render::<unicode::Dense1x2>().build();
    println!(
        "{picture}\n\nScan this with the camera of the phone, or paste it in the app:\n{link}"
    );
    println!(
        "\nWhoever has this code can send texts to this computer. An earlier code no longer works."
    );
    Ok(())
}

/// The address other computers see. Nothing is sent: connecting a UDP socket
/// only picks the network card.
fn own_address() -> Result<String, Failed> {
    let socket = UdpSocket::bind("0.0.0.0:0")?;
    socket.connect("192.0.2.1:9")?;
    Ok(socket.local_addr()?.ip().to_string())
}
