"""A small server with fixed answers, and the settings of a chat program that asks it."""
from __future__ import annotations

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any, Dict, Iterator, List

Answers = Dict[str, List[Any]]
CODEX, CODEX_SKILL = "HOME/.codex/config.toml", "HOME/.agents/skills/cymatix-context/SKILL.md"


@contextmanager
def server(answers: Answers) -> Iterator[str]:
    """Answers each path with a status and JSON, or with a text as it is."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, body = answers.get(self.path, [404, {"detail": "Not Found"}])
            data = (body if isinstance(body, str) else json.dumps(body)).replace("LONG", "x" * 70_000).encode()
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "/health2")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def codex(more: str = "", skills: str = "", url: str = "SERVER") -> str:
    return (f"{skills if skills.startswith('skills') else ''}\n[mcp_servers.cymatix-context]\ncommand = 'python'\n"
            f"args = ['-m', 'cymatix_context.mcp_server']\n{more}\n[mcp_servers.cymatix-context.env]\n"
            f"CYMATIX_MCP_URL = '{url}'\nCYMATIX_MCP_HANDLE = 'me'\nCYMATIX_MCP_HOST = 'codex'\n"
            f"{'' if skills.startswith('skills') else skills}")
