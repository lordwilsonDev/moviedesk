# Optional MCP companion (source only)

This folder carries the 10-tool `moviedesk_mcp.py` server from the MovieDesk
headless v2 work. It is an optional companion for AI-agent users. It is **not**
wired into the `moviedesk` Rust binary, and it is **not tested** by the v0.2.0
release gates.

The server needs Python 3.12, `fastmcp`, and an external FFmpeg/ffprobe with the
codecs required by its tools. Install the Python dependency separately:

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r mcp/requirements.txt
python3 mcp/moviedesk_mcp.py
```

The server speaks MCP over stdio by default. Set `MDH_HOME` to choose the project
store. Its import path expects the Python modules in `mcp/ingest_and_index/`,
which is why they live there rather than next to the Rust source.

This source comes from the earlier headless work. Treat its measurements as
historical evidence, not as v0.2.0 CLI results.
