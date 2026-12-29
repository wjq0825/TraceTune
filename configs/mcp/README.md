# TraceTune MCP Client Configurations

Ready-to-copy **Model Context Protocol (MCP) JSON-RPC 2.0 `stdio`** configurations for TraceTune (zero third-party Python dependencies required; Python `>= 3.11`).

## Exposed MCP Tools (8 Tools)

- `tracetune_analyze_pcb` — Net length, ToF, group/diff skew, 3W crosstalk, sharp corners, split-plane & stub analysis
- `tracetune_tune_length` — Obstacle-avoiding 45-degree meander length/delay matching (single group or `all: true`, lossless `.epcb2` write-back)
- `tracetune_tune_coupled_diff_pair` — Synchronized concentric-offset coupled differential-pair length matching preserving constant P/N spacing
- `tracetune_validate_format` — Official JLCEDA Pro CLI `format validate`
- `tracetune_verify_live` — Official JLCEDA Pro format validation + optional headless native `eda.pcb_Drc` & screenshot export
- `tracetune_render_svg` — Render PCB traces, arcs, pads, planes, outline & violation markers to SVG
- `tracetune_semantic_diff` — Semantic net/length/lossless diff between before/after `.epcb2` files
- `tracetune_check_impedance` — IPC-2141 Z0/Zdiff, dielectric loss & DDR UI timing margin from `LAYER_PHYS`

## Client Setup Matrix

| Client | Config Template | Target Location | Notes |
| :--- | :--- | :--- | :--- |
| **Claude Code** | [`claude-code.mcp.json`](./claude-code.mcp.json) | `<repo>/.mcp.json` | Project-scoped stdio config; or run `claude mcp add tracetune -- python -m tracetune.cli serve-mcp` |
| **Cursor** | [`cursor.mcp.json`](./cursor.mcp.json) | `<repo>/.cursor/mcp.json` | Uses `${workspaceFolder}/src` automatically |
| **Trae** | [`trae.mcp.json`](./trae.mcp.json) | `<repo>/.trae/mcp.json` or Settings → MCP → Add Manually | Supports `${workspaceFolder}/src` |
| **Antigravity** | [`antigravity.mcp.json`](./antigravity.mcp.json) | `~/.gemini/antigravity/mcp_config.json` | Replace `/ABSOLUTE/PATH/TO/tracetune/src` with your local path |
| **QoderWork** | [`qoderwork.mcp.json`](./qoderwork.mcp.json) | QoderWork Settings → MCP Servers (JSON) | Replace `/ABSOLUTE/PATH/TO/tracetune/src` with your local path |

## Tips

1. **Windows Python launcher:** If `python` is not on `PATH` on Windows, replace `"command": "python"` with `"command": "py"` (or the full path to `python.exe`). Keep `"PYTHONUTF8": "1"` so non-ASCII Chinese project paths work reliably on Python 3.11–3.14.
2. **Editable install (no `PYTHONPATH` needed):** After `pip install -e .`, you can omit `PYTHONPATH` or set `"command": "tracetune"` with `"args": ["serve-mcp"]`.
3. **Optional JLCEDA Pro CLI (`tracetune_validate_format`):** Add `"LCEDA_PRO_BIN": "C:/Path/To/lceda-pro.exe"` under `"env"` if `lceda-pro` is not installed in a default location or `tools/lceda-pro/`.
4. **Verify E2E protocol:**
   ```bash
   PYTHONPATH=src python -m unittest tests/test_mcp_e2e_protocol.py -v
   ```
