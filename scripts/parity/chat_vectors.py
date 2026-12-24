"""Record how Python puts context into a chat.

    python scripts/parity/chat_vectors.py    # writes rust/cymatix-core/tests/data/
"""
from __future__ import annotations

import copy
import itertools
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.server.helpers import _munge_messages  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "chat_vectors.json"


def says(role: str, content: str, **more: object) -> dict:
    return {"role": role, "content": content, **more}


CHATS = {
    "one question": [says("user", "q")],
    "custom system prompt": [says("system", "Be brief.", name="me"), says("user", "q")],
    "blank system prompt": [says("system", " \n"), says("user", "q")],
    "system prompt later on": [says("user", "a"), says("system", "Late."), says("user", "q")],
    "two system prompts": [says("system", "One."), says("system", "Two."), says("user", "q")],
    "two turns": [says("user", "a"), says("user", "q")],
    "three turns": [says("user", "a"), says("assistant", "b"), says("user", "q")],
    "long history": [says("system", "S")] + [says("user" if n % 2 == 0 else "assistant", f"m{n}") for n in range(9)],
    "ends with a tool": [says("user", "q"), says("assistant", "calling"), says("tool", "42", tool_call_id="t")],
}


def main() -> int:
    rows = []
    for (name, chat), total in itertools.product(CHATS.items(), (9, 10)):
        changed = _munge_messages(copy.deepcopy(chat), "<context>ü</context>", "Decode.", total, 10)
        rows.append({"name": name, "messages": chat, "documents": total, "expect": changed})
    OUT.write_text("[\n" + ",\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n]\n",
                   encoding="utf-8", newline="\n")
    print(len(rows), "chats,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
