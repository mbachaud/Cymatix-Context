//! The program is called `cymatix`, as the command of the Python version was.
//! Somebody can have both.

mod place;

use std::path::Path;

use cymatix::lifecycle::python;
use place::Place;
use serde_json::{json, Value};

/// What pip writes for a command.
const SCRIPT: &str = "#!/v/bin/python3\nfrom cymatix_context.cli import main\nmain()\n";
const EXE: &str = std::env::consts::EXE_SUFFIX;

fn free_port() -> u16 {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap().port()
}

fn status(place: &Place, path: &str) -> (Value, String) {
    let run = |args: &[&str]| {
        let done = place.command(args).env("PATH", path).output().unwrap();
        String::from_utf8(done.stdout).unwrap()
    };
    let json = run(&["status", "--no-network", "--json"]);
    let json = serde_json::from_str(&json).unwrap();
    (json, run(&["status", "--no-network"]))
}

#[test]
fn serve_takes_the_port_of_the_settings_unless_one_is_named() {
    let (set, named) = (free_port(), free_port());
    let place = Place::new(&format!("[server]\nport = {set}\n"));
    for (args, port) in [
        (vec!["serve"], set),
        (vec!["serve", "--port", &named.to_string()], named),
    ] {
        let mut child = place.command(&args).spawn().unwrap();
        let url = format!("http://127.0.0.1:{port}/health");
        let http = reqwest::blocking::Client::builder().no_proxy().build();
        let http = http.unwrap();
        let answer = (0..200).find_map(|_| {
            std::thread::sleep(std::time::Duration::from_millis(50));
            let answer = http.get(&url).send().ok()?;
            serde_json::from_slice::<Value>(&answer.bytes().ok()?).ok()
        });
        let _ = child.kill();
        let _ = child.wait();
        let answer = answer.unwrap_or_else(|| panic!("{args:?}: nobody answers"));
        assert_eq!(answer["engine"]["name"], "cymatix");
    }
}

#[test]
fn the_command_of_the_python_version_is_known_by_what_is_in_it() {
    let place = Place::new("");
    let put = |name: &str, data: &[u8]| {
        let path = place.dir.join(name);
        std::fs::write(&path, data).unwrap();
        path
    };
    assert!(python::is_command(&put("script", SCRIPT.as_bytes())));
    // On Windows: a small program with the script behind it.
    let mut stub = b"MZ\x90\x00".repeat(20_000);
    stub.extend_from_slice(b"#!C:\\v\\Scripts\\python.exe\r\nPK\x05\x06");
    assert!(python::is_command(&put("stub.exe", &stub)));
    assert!(!python::is_command(&put(
        "other",
        b"\x7fELF something else"
    )));
    assert!(!python::is_command(Path::new(env!(
        "CARGO_BIN_EXE_cymatix"
    ))));
    assert!(!python::is_command(&place.dir.join("nowhere")));
    // The same file by a path that a project could use to reach another computer.
    #[cfg(windows)]
    {
        let script = place.dir.join("script").display().to_string();
        let share = script.replacen(':', "$", 1);
        for path in [
            format!(r"\\localhost\{share}"),
            format!("//localhost/{}", share.replace('\\', "/")),
            format!(r"\\?\{script}"),
            format!(r"\\.\{script}"),
        ] {
            assert!(std::fs::metadata(&path).is_ok(), "{path} can be read");
            assert!(!python::is_command(Path::new(&path)), "{path}");
        }
    }
}

#[test]
fn status_names_a_python_version_that_comes_first_on_the_path() {
    let place = Place::new("");
    let (python, own) = (place.dir.join("python"), place.dir.join("own"));
    for folder in [&python, &own] {
        std::fs::create_dir_all(folder).unwrap();
    }
    let script = python.join(format!("cymatix{EXE}"));
    std::fs::write(&script, SCRIPT).unwrap();
    let copy = own.join(format!("cymatix{EXE}"));
    std::fs::copy(env!("CARGO_BIN_EXE_cymatix"), &copy).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let path = |folders: [&Path; 2]| std::env::join_paths(folders).unwrap();

    let first = path([&python, &own]).into_string().unwrap();
    let (json, text) = status(&place, &first);
    let shown = script.display().to_string();
    assert_eq!(json["python_version"]["command"], json!(shown));
    assert!(text.contains(&shown), "{text}");
    assert!(text.contains("pip uninstall cymatix-context"), "{text}");

    let second = path([&own, &python]).into_string().unwrap();
    let (json, text) = status(&place, &second);
    assert_eq!(json.get("python_version"), None);
    assert!(!text.contains("Python"), "{text}");
}

#[test]
fn status_lists_the_chats_that_start_the_python_version() {
    let place = Place::new("");
    let entry = |command: &str, args: &[&str]| json!({"command": command, "args": args, "env": {"CYMATIX_MCP_URL": "http://127.0.0.1:11437"}});
    let servers = |entry: Value| json!({"mcpServers": {"cymatix-context": entry}}).to_string();
    let module = ["-m", "cymatix_context.mcp_server"];
    std::fs::write(
        place.home.join(".claude.json"),
        servers(entry("python", &module)),
    )
    .unwrap();
    std::fs::create_dir_all(place.home.join(".cursor")).unwrap();
    let new = entry("/x/cymatix", &["mcp", "serve"]);
    std::fs::write(place.home.join(".cursor/mcp.json"), servers(new)).unwrap();
    let (json, text) = status(&place, "");
    let chats = json["python_version"]["chats"].as_array().unwrap();
    assert_eq!(chats.len(), 1, "{chats:?}");
    assert_eq!(chats[0]["host"], "claude-code");
    let command = "cymatix mcp install --host claude-code --scope user";
    assert_eq!(chats[0]["next_action"], command);
    assert!(text.contains(command), "{text}");
    assert!(!text.contains("cursor"), "{text}");
}
