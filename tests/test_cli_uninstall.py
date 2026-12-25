"""`cymatix uninstall`: flags, prompts and output."""
from __future__ import annotations

import json

import pytest

from cymatix_context.cli import cmd_uninstall, dispatcher, output
from cymatix_context.lifecycle import processes, roots as roots_mod
from cymatix_context.lifecycle.processes import RawProc
from cymatix_context.plugins import account
from tests.lifecycle_helpers import make_roots, no_real_machine  # noqa: F401
from tests.test_lifecycle_footprint import Tokens, _env, put, put_store  # noqa: F401


@pytest.fixture
def machine(tmp_path, monkeypatch, no_real_machine, _env):  # noqa: F811
    roots = make_roots(tmp_path)
    monkeypatch.setattr(roots_mod, "real_roots", lambda: roots)
    monkeypatch.setattr(processes, "iter_processes", lambda: [])
    monkeypatch.setattr(processes, "probe_health", lambda port: None)
    monkeypatch.setattr(account, "KeyringTokenStore", Tokens)
    monkeypatch.chdir(roots.cwd)
    put(roots.cwd / "cymatix.toml", "")
    put(roots.launcher_state / "state.json", "{}")
    put(roots.state / "vault/n.md")
    put_store(roots.cwd / "genomes/main/genome.db")
    return roots


@pytest.fixture
def answers(monkeypatch):
    """Pretend to be a terminal and answer the prompts in turn."""
    def use(*replies):
        left, asked = list(replies), []

        def reply(prompt=""):
            asked.append(prompt)
            answer = left.pop(0)
            if isinstance(answer, type):
                raise answer()
            return answer
        monkeypatch.setattr(cmd_uninstall, "_interactive", lambda: True)
        monkeypatch.setattr("builtins.input", reply)
        return asked
    return use


def snapshot(roots):
    return sorted(str(p) for p in roots.home.parent.rglob("*"))


def gone(roots):
    return {n for n, p in {"state": roots.launcher_state / "state.json",
                           "store": roots.cwd / "genomes/main/genome.db",
                           "vault": roots.state / "vault"}.items() if not p.exists()}


def test_dry_run_changes_nothing(machine, capsys):
    before = snapshot(machine)
    assert cmd_uninstall.run(["--dry-run"]) == output.EXIT_OK
    assert snapshot(machine) == before
    assert "Remove" in capsys.readouterr().out


def test_without_a_terminal_or_yes(machine, monkeypatch, capsys):
    monkeypatch.setattr(cmd_uninstall, "_interactive", lambda: False)
    before = snapshot(machine)
    assert cmd_uninstall.run([]) == output.EXIT_BAD_ARGS
    got = capsys.readouterr()
    assert "Remove" in got.out and "pass --yes to go ahead" in got.err
    assert snapshot(machine) == before


@pytest.mark.parametrize("reply", ["", "n", "yep", "delete", EOFError, KeyboardInterrupt])
def test_anything_but_yes_changes_nothing(machine, answers, capsys, reply):
    asked = answers(reply)
    before = snapshot(machine)
    assert cmd_uninstall.run([]) == output.EXIT_ERROR
    assert "Nothing changed." in capsys.readouterr().out
    assert snapshot(machine) == before and asked == ["Continue? [y/N] "]


@pytest.mark.parametrize("reply", ["y", "YES", " y "])
def test_yes_removes_state_and_keeps_data(machine, answers, reply):
    answers(reply)
    assert cmd_uninstall.run([]) == output.EXIT_OK
    assert gone(machine) == {"state"}


def test_delete_data_asks_twice(machine, answers):
    asked = answers("y", "delete")
    assert cmd_uninstall.run(["--delete-data"]) == output.EXIT_OK
    assert gone(machine) == {"state", "store", "vault"}
    assert asked[1] == "Type delete to permanently delete the data listed above: "


@pytest.mark.parametrize("reply", ["yes", "", "DELETE", EOFError])
def test_wrong_delete_word_changes_nothing(machine, answers, reply):
    answers("y", reply)
    before = snapshot(machine)
    assert cmd_uninstall.run(["--delete-data"]) == output.EXIT_ERROR
    assert snapshot(machine) == before


def test_yes_alone_never_deletes_data(machine):
    assert cmd_uninstall.run(["--yes"]) == output.EXIT_OK
    assert gone(machine) == {"state"}


def test_delete_data_with_yes_asks_nothing(machine):
    assert cmd_uninstall.run(["--delete-data", "--yes"]) == output.EXIT_OK
    assert gone(machine) == {"state", "store", "vault"}


def test_second_run_has_nothing_to_do(machine, capsys):
    cmd_uninstall.run(["--yes"])
    capsys.readouterr()
    assert cmd_uninstall.run([]) == output.EXIT_OK
    assert "Nothing to remove" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["not toml [", "[server]\nport = 'x'\n"])
def test_malformed_config_blocks_delete_data(machine, capsys, text):
    put(machine.cwd / "cymatix.toml", text)
    before = snapshot(machine)
    assert cmd_uninstall.run(["--delete-data", "--yes"]) == output.EXIT_ERROR
    assert "cymatix.toml" in capsys.readouterr().err
    assert snapshot(machine) == before
    assert cmd_uninstall.run(["--yes"]) == output.EXIT_OK
    assert gone(machine) == {"state"}


def test_plan_layout(machine, monkeypatch, capsys):
    python = str(machine.prefix / "bin" / "python")
    procs = [RawProc(4120, 1, python, (python, "-m", "uvicorn", "cymatix_context._asgi:app", "--port", "11437"))]
    procs += [RawProc(n, 1, python, (python, "-m", "cymatix_context.mcp_server")) for n in (11, 12, 13)]
    # The command leaves itself out, and Windows may well give it number 4120.
    monkeypatch.setattr(processes.os, "getpid", lambda: 2)
    monkeypatch.setattr(processes, "iter_processes", lambda: procs)
    assert cmd_uninstall.run(["--dry-run"]) == output.EXIT_OK
    out = capsys.readouterr().out
    lines = out.splitlines()
    heads = [line for line in lines if line in ("Stop", "Remove", "Keep", "Do yourself")]
    assert heads == ["Stop", "Remove", "Keep", "Do yourself"]
    assert "  server       pid 4120, port 11437" in lines
    assert "  mcp          3 processes started by chat apps: pids 11, 12, 13" in lines
    assert any(line.startswith("  store        ") and "genome.db" in line and " KB" in line for line in lines)
    assert any(line.startswith("  package      ") and "pip uninstall" in line for line in lines)
    assert "Stores created from other folders are not listed." in out
    assert "second Python environment" in out


def test_other_install_is_explained(machine, capsys):
    put(machine.desktop_app_dirs[0] / "resources/engine/cymatix-engine")
    assert cmd_uninstall.run(["--dry-run"]) == output.EXIT_OK
    assert "the desktop app is installed at" in capsys.readouterr().out


def test_failure_is_reported(machine, monkeypatch, capsys):
    from cymatix_context.lifecycle import uninstall
    monkeypatch.setattr(uninstall, "remove_path", lambda p: [f"{p}: in use"])
    assert cmd_uninstall.run(["--yes"]) == output.EXIT_ERROR
    assert "in use" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["--json"], ["--json", "--delete-data"]])
def test_json_needs_dry_run_or_yes(machine, args):
    with pytest.raises(SystemExit) as exc:
        cmd_uninstall.run(args)
    assert exc.value.code == output.EXIT_BAD_ARGS


def test_json_shape(machine, capsys):
    assert cmd_uninstall.run(["--dry-run", "--json"]) == output.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"items", "other_install"}
    assert all(set(i) == {"kind", "label", "action", "paths", "size", "reason", "blocking"}
               for i in data["items"])
    assert cmd_uninstall.run(["--yes", "--json"]) == output.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["failed"] == [] and data["done"]


def test_workspace_is_passed_on(machine, tmp_path, capsys):
    entry = {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}
    config = put(tmp_path / "proj/.mcp.json", json.dumps({"mcpServers": {"cymatix-context": entry}}))
    assert cmd_uninstall.run(["--yes", "--workspace", str(tmp_path / "proj")]) == output.EXIT_OK
    assert json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_is_a_builtin_command(machine):
    assert "uninstall" in dispatcher.BUILTIN_COMMANDS
    assert dispatcher.main(["uninstall", "--dry-run"]) == output.EXIT_OK
    assert "uninstall" in dispatcher._build_parser().format_help()
