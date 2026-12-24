"""Export the MCP tools as Python describes them to a model.

    python scripts/parity/mcp_tools.py    # writes rust/cymatix-server/src/mcp/tools.json

The Rust server shows the same names, texts and schemas, without the four
tools that have nothing behind them any more.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ["CYMATIX_MCP_FULL"] = "1"  # read when the module is imported

from cymatix_context.mcp import mcp_server  # noqa: E402

OUT = REPO / "rust" / "cymatix-server" / "src" / "mcp" / "tools.json"
GONE = {"cymatix_neighbors", "cymatix_document_neighbors", "cymatix_bridge_status", "cymatix_consolidate"}


def main() -> int:
    listed = asyncio.run(mcp_server.mcp.list_tools())
    tools = []
    for tool in listed:
        if tool.name in GONE:
            continue
        shown = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        # `exclude_none` also drops the defaults that are null.
        shown["inputSchema"] = tool.input_schema
        shown["outputSchema"] = tool.output_schema
        tools.append({
            **shown,
            "profiles": [name for name, members in (
                ("lean", mcp_server._MCP_CORE_TOOLS), ("remote-read", mcp_server._REMOTE_READ_TOOLS),
            ) if tool.name in members],
        })
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(tools, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(len(tools), "tools,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
