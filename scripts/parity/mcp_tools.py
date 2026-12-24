"""Export the MCP tools as Python describes them to a model.

    python scripts/parity/mcp_tools.py    # writes rust/cymatix-server/src/mcp/tools.json

The Rust server shows the same names, texts and schemas, without the four
tools that have nothing behind them any more. Version 2.4 of the ``mcp``
library writes the schemas without titles and the results compact and without
a wrapper;
the export has that form whatever version is installed.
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

OUT = REPO / "rust" / "cymatix-server" / "src" / "mcp" / "tools.json"
GONE = {"cymatix_neighbors", "cymatix_document_neighbors", "cymatix_bridge_status", "cymatix_consolidate"}


def untitled(schema):
    if isinstance(schema, dict):
        return {k: untitled(v) for k, v in schema.items() if not (k == "title" and isinstance(v, str))}
    return [untitled(v) for v in schema] if isinstance(schema, list) else schema


def dedented(text: str) -> str:
    """A docstring as Python 3.13 and later keep it, without its indentation."""
    first, *rest = text.split("\n")
    margin = min((len(line) - len(line.lstrip(" ")) for line in rest if line.strip()), default=0)
    return "\n".join([first.lstrip(" "), *(line[margin:] for line in rest)])


def plain_tool(tool: dict) -> dict:
    """A listed tool in the form of ``mcp`` 2.4 and Python 3.13."""
    output = untitled(tool["outputSchema"])
    if list(output.get("properties", ())) == ["result"]:
        output = output["properties"]["result"]
    return {**tool, "description": dedented(tool["description"]), "inputSchema": untitled(tool["inputSchema"]),
            "outputSchema": output}


def plain_result(result: dict) -> dict:
    """The result of a tool in the form of ``mcp`` 2.4."""
    inner = result.get("structuredContent")
    if inner is None:
        return result
    if list(inner) == ["result"]:
        inner = inner["result"]
    text = json.dumps(json.loads(result["content"][0]["text"]), ensure_ascii=False, separators=(",", ":"))
    return {**result, "structuredContent": inner, "content": [{"type": "text", "text": text}]}


def main() -> int:
    os.environ["CYMATIX_MCP_FULL"] = "1"  # read when the module is imported
    from cymatix_context.mcp import mcp_server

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
            **plain_tool(shown),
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
