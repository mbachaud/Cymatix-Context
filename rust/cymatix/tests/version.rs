use std::process::Command;

#[test]
fn prints_its_version() {
    let out = Command::new(env!("CARGO_BIN_EXE_cymatix-rs"))
        .arg("--version")
        .output()
        .unwrap();
    assert!(out.status.success());
    assert_eq!(
        String::from_utf8(out.stdout).unwrap().trim(),
        concat!("cymatix-rs ", env!("CARGO_PKG_VERSION"))
    );
}

#[test]
fn unknown_arguments_are_refused() {
    let out = Command::new(env!("CARGO_BIN_EXE_cymatix-rs"))
        .arg("--no-such-flag")
        .output()
        .unwrap();
    assert!(!out.status.success());
}
