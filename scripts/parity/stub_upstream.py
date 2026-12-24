"""A small model server that records what it receives and plays back prepared replies.

``with StubUpstream() as stub:`` listens on ``stub.url``. The reply depends on
the last user message only, so two engines that forward the same question get
the same reply. A message may contain one of these words:

    [status 503]   answer with that HTTP status and an error body
    [no usage]     leave the token counts out
    [cut]          drop the connection halfway through
    [slow]         wait for ``stub.release`` before the last chunk
"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

WORDS = ["The ", "answer ", "for ", "“", "”", " is ", "forty-two", " – naïve café ", "日本語", "."]


def reply_words(question: str) -> List[str]:
    short = re.sub(r"[ \t\r\n]+", " ", question).strip(" ")[:80]
    return [*WORDS[:4], short, *WORDS[4:]]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "_Server"

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw)
        self.server.stub.received.append({"path": self.path, "body": body})
        question = next((m.get("content") or "" for m in reversed(body.get("messages") or [])
                         if m.get("role") == "user"), "")
        status = re.search(r"\[status (\d+)\]", question)
        if status:
            self._send(int(status[1]), {"error": {"message": "the stub refuses", "type": "stub"}})
        elif body.get("stream"):
            self._stream(body, question)
        else:
            self._whole(body, question)

    def _usage(self, question: str) -> Dict[str, Any]:
        if "[no usage]" in question:
            return {}
        return {"usage": {"prompt_tokens": 100 + len(question), "completion_tokens": 11,
                          "total_tokens": 111 + len(question)}}

    def _send(self, status: int, body: Dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _whole(self, body: Dict[str, Any], question: str) -> None:
        if "[cut]" in question:
            self.close_connection = True
            return
        self._send(200, {
            "id": "chatcmpl-stub", "object": "chat.completion", "created": 1798000000, "model": body.get("model"),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "".join(reply_words(question))}}],
            **self._usage(question)})

    def _stream(self, body: Dict[str, Any], question: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def event(text: str) -> None:
            data = text.encode("utf-8")
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        def chunk(**fields: Any) -> str:
            return "data: " + json.dumps({"id": "chatcmpl-stub", "object": "chat.completion.chunk",
                                          "model": body.get("model"), **fields}, ensure_ascii=False) + "\r\n\r\n"

        words = reply_words(question)
        event(": a comment line\n\n")
        for n, word in enumerate(words):
            if "[cut]" in question and n == len(words) // 2:
                self.close_connection = True
                return
            if "[slow]" in question and n == len(words) - 1:
                self.server.stub.release.wait(30)
            event(chunk(choices=[{"index": 0, "delta": {"content": word}, "finish_reason": None}]))
        event(chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}], **self._usage(question)))
        event("data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    stub: "StubUpstream"

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a client that hangs up is part of the tests


class StubUpstream:
    def __init__(self) -> None:
        self.received: List[Dict[str, Any]] = []
        self.release = threading.Event()
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.stub = self
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "StubUpstream":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
