use std::process::Command;

#[test]
fn prints_its_version() {
    let out = Command::new(env!("CARGO_BIN_EXE_cymatix"))
        .arg("--version")
        .output()
        .unwrap();
    assert!(out.status.success());
    assert_eq!(
        String::from_utf8(out.stdout).unwrap().trim(),
        concat!("cymatix ", env!("CARGO_PKG_VERSION"))
    );
}

#[test]
fn unknown_arguments_are_refused() {
    let out = Command::new(env!("CARGO_BIN_EXE_cymatix"))
        .arg("--no-such-flag")
        .output()
        .unwrap();
    assert!(!out.status.success());
}
