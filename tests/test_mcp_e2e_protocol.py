"""End-to-end MCP JSON-RPC 2.0 stdio protocol tests for TraceTune.

Spawns the real `python -m tracetune.cli serve-mcp` subprocess over stdin/stdout
pipes and strictly asserts full MCP JSON-RPC 2.0 compliance:
  initialize (protocolVersion negotiation) -> ping -> notifications/* ->
  tools/list (all 8 tools) -> tools/call (ALL 8 exposed tools)
plus strict JSON-RPC error codes (-32700/-32600/-32601/-32602), MCP runtime
`isError: True` tool results, UTF-8 CJK paths without PYTHONUTF8, JSON-RPC ID
edge cases, and validation of `configs/mcp/*.mcp.json` templates.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tracetune import __version__
from tracetune.lceda_bridge import discover_lceda_executable

EXPECTED_TOOLS = {
    "tracetune_analyze_pcb",
    "tracetune_tune_length",
    "tracetune_tune_coupled_diff_pair",
    "tracetune_validate_format",
    "tracetune_verify_live",
    "tracetune_render_svg",
    "tracetune_semantic_diff",
    "tracetune_check_impedance",
}


class _McpSubprocessClient:
    """Real stdin/stdout pipe driver for `python -m tracetune.cli serve-mcp`."""

    def __init__(self, *, force_pythonutf8: bool = True) -> None:
        self.force_pythonutf8 = force_pythonutf8
        self.proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def __enter__(self) -> _McpSubprocessClient:
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_DIR)
        if self.force_pythonutf8:
            env["PYTHONUTF8"] = "1"
        else:
            env.pop("PYTHONUTF8", None)
        env["PYTHONUNBUFFERED"] = "1"

        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tracetune.cli", "serve-mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            cwd=str(REPO_ROOT),
        )

        def _pump_stdout() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            try:
                for line in self.proc.stdout:
                    self._stdout_q.put(line)
            finally:
                self._stdout_q.put(None)

        def _pump_stderr() -> None:
            assert self.proc is not None and self.proc.stderr is not None
            for line in self.proc.stderr:
                self._stderr_lines.append(line)

        self._stdout_thread = threading.Thread(target=_pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=_pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        return self

    def send_raw(self, raw_text: str) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(raw_text)
        self.proc.stdin.flush()

    def send_json(self, msg: dict[str, Any]) -> None:
        self.send_raw(json.dumps(msg, ensure_ascii=False) + "\n")

    def recv_json(self, timeout: float = 15.0) -> dict[str, Any]:
        try:
            line = self._stdout_q.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"Timed out waiting for MCP stdout response (stderr={self.stderr_text!r})"
            ) from exc
        if line is None:
            raise EOFError(
                f"MCP server closed stdout unexpectedly (stderr={self.stderr_text!r})"
            )
        return json.loads(line)

    def request(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_json(payload)
        return self.recv_json(timeout=timeout)

    def close_and_wait(self, timeout: float = 10.0) -> int:
        assert self.proc is not None
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        rc = self.proc.wait(timeout=timeout)
        if self._stdout_thread:
            self._stdout_thread.join(timeout=2.0)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=2.0)
        return rc

    @property
    def stderr_text(self) -> str:
        return "".join(self._stderr_lines)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=2.0)
        finally:
            if self.proc.stdout and not self.proc.stdout.closed:
                self.proc.stdout.close()
            if self.proc.stderr and not self.proc.stderr.closed:
                self.proc.stderr.close()


def _parse_tool_text_payload(resp: dict[str, Any], *, expect_error: bool = False) -> dict[str, Any]:
    assert "result" in resp, f"Expected JSON-RPC result, got: {resp}"
    result = resp["result"]
    assert result.get("isError") is expect_error, (
        f"Expected isError={expect_error}, got: {result}"
    )
    content = result["content"]
    assert isinstance(content, list) and len(content) >= 1
    assert content[0]["type"] == "text"
    return json.loads(content[0]["text"])


class TestMcpE2eProtocol(unittest.TestCase):
    """Real subprocess E2E tests for TraceTune's 8-tool MCP JSON-RPC 2.0 stdio server."""

    def test_full_mcp_lifecycle_every_exposed_tool(self) -> None:
        case1_src = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        case2_src = REPO_ROOT / "examples" / "case2_diff_pair_si" / "mipi_diff.epcb2"
        with tempfile.TemporaryDirectory() as td, _McpSubprocessClient() as client:
            work = Path(td)
            board_copy = work / "ddr_byte0.epcb2"
            tuned_out = work / "ddr_byte0_tuned.epcb2"
            case2_copy = work / "mipi_diff.epcb2"
            coupled_out = work / "mipi_diff_coupled.epcb2"
            svg_out = work / "ddr_byte0_tuned.svg"
            shutil.copy2(case1_src, board_copy)
            shutil.copy2(case2_src, case2_copy)

            # 1. initialize with protocolVersion negotiation (2025-03-26)
            init_resp = client.request(
                1,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "tracetune-e2e-suite", "version": "1.0.0"},
                },
            )
            self.assertEqual(init_resp.get("jsonrpc"), "2.0")
            self.assertEqual(init_resp.get("id"), 1)
            self.assertIn("result", init_resp)
            init_res = init_resp["result"]
            self.assertEqual(init_res["protocolVersion"], "2025-03-26")
            self.assertIn("tools", init_res.get("capabilities", {}))
            self.assertEqual(init_res["serverInfo"]["name"], "tracetune")
            self.assertEqual(init_res["serverInfo"]["version"], __version__)

            # 2. notifications/* (MUST NOT emit any response)
            client.send_json({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            client.send_json(
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 999}}
            )

            # 3. ping -> strictly returns {} result (proves notifications emitted nothing)
            ping_resp = client.request(2, "ping", {})
            self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

            # 4. tools/list -> strictly matches all 8 exposed tools & valid JSON Schemas
            list_resp = client.request(3, "tools/list", {})
            self.assertEqual(list_resp.get("jsonrpc"), "2.0")
            self.assertEqual(list_resp.get("id"), 3)
            tools = list_resp["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            self.assertEqual(tool_names, EXPECTED_TOOLS)

            for tool in tools:
                self.assertTrue(tool["description"].strip())
                schema = tool["inputSchema"]
                self.assertEqual(schema.get("type"), "object")
                props = schema.get("properties", {})
                self.assertIsInstance(props, dict)
                for req_key in schema.get("required", []):
                    self.assertIn(req_key, props)

            # 5a. tools/call -> tracetune_analyze_pcb
            resp_analyze = client.request(
                4,
                "tools/call",
                {
                    "name": "tracetune_analyze_pcb",
                    "arguments": {
                        "target": str(board_copy),
                        "max_group_skew_mil": 5.0,
                        "max_diff_skew_mil": 2.0,
                    },
                },
            )
            self.assertEqual(resp_analyze["id"], 4)
            analyze_data = _parse_tool_text_payload(resp_analyze)
            self.assertEqual(analyze_data["total_nets"], 7)
            self.assertEqual(len(analyze_data["equal_length_groups"]), 1)
            self.assertEqual(len(analyze_data["differential_pairs"]), 1)
            v_rules = {v["rule"] for v in analyze_data["violations"]}
            self.assertIn("EXCESS_SKEW", v_rules)
            self.assertIn("DIFF_PAIR_SKEW", v_rules)

            # 5b. tools/call -> tracetune_tune_length (including new schema args)
            resp_tune = client.request(
                5,
                "tools/call",
                {
                    "name": "tracetune_tune_length",
                    "arguments": {
                        "target": str(board_copy),
                        "group": "DDR_BYTE0",
                        "mode": "length",
                        "output": str(tuned_out),
                        "max_group_skew_mil": 5.0,
                        "max_diff_skew_mil": 2.0,
                        "clearance_mil": 6.0,
                        "max_amplitude_mil": 80.0,
                    },
                },
            )
            self.assertEqual(resp_tune["id"], 5)
            tune_data = _parse_tool_text_payload(resp_tune)
            self.assertEqual(tune_data["group_name"], "DDR_BYTE0")
            self.assertLessEqual(tune_data["after_skew_mil"], 5.0)
            self.assertTrue(tuned_out.is_file())
            self.assertNotIn(b"\r\n", tuned_out.read_bytes())

            # 5c. tools/call -> tracetune_tune_coupled_diff_pair
            resp_coupled = client.request(
                6,
                "tools/call",
                {
                    "name": "tracetune_tune_coupled_diff_pair",
                    "arguments": {
                        "target": str(case2_copy),
                        "diff_pair": "MIPI_CLK",
                        "target_length_mil": 1020.0,
                        "output": str(coupled_out),
                        "clearance_mil": 6.0,
                        "max_amplitude_mil": 80.0,
                    },
                },
            )
            self.assertEqual(resp_coupled["id"], 6)
            coupled_data = _parse_tool_text_payload(resp_coupled)
            self.assertEqual(coupled_data["diff_pair"], "MIPI_CLK")
            self.assertTrue(coupled_out.is_file())
            self.assertNotIn(b"\r\n", coupled_out.read_bytes())

            # 5d. tools/call -> tracetune_semantic_diff
            resp_diff = client.request(
                7,
                "tools/call",
                {
                    "name": "tracetune_semantic_diff",
                    "arguments": {
                        "before": str(board_copy),
                        "after": str(tuned_out),
                    },
                },
            )
            self.assertEqual(resp_diff["id"], 7)
            diff_data = _parse_tool_text_payload(resp_diff)
            self.assertTrue(diff_data["non_line_records_identical"])
            self.assertGreater(len(diff_data["modified_nets"]), 0)

            # 5e. tools/call -> tracetune_render_svg
            resp_svg = client.request(
                8,
                "tools/call",
                {
                    "name": "tracetune_render_svg",
                    "arguments": {
                        "target": str(tuned_out),
                        "output_svg": str(svg_out),
                    },
                },
            )
            self.assertEqual(resp_svg["id"], 8)
            svg_data = _parse_tool_text_payload(resp_svg)
            self.assertTrue(svg_out.is_file())
            self.assertIn("<svg", svg_out.read_text(encoding="utf-8"))
            self.assertEqual(Path(svg_data["svg_path"]).resolve(), svg_out.resolve())

            # 5f. tools/call -> tracetune_check_impedance (with target_zdiff_ohm & tolerance_pct)
            resp_imp = client.request(
                9,
                "tools/call",
                {
                    "name": "tracetune_check_impedance",
                    "arguments": {
                        "target": str(tuned_out),
                        "target_z0_ohm": 55.0,
                        "target_zdiff_ohm": 100.0,
                        "tolerance_pct": 10.0,
                        "freq_ghz": 1.6,
                        "data_rate_mtps": 1600.0,
                    },
                },
            )
            self.assertEqual(resp_imp["id"], 9)
            imp_data = _parse_tool_text_payload(resp_imp)
            self.assertGreaterEqual(len(imp_data["impedances"]), 6)
            self.assertEqual(imp_data["target_zdiff_ohm"], 100.0)
            self.assertEqual(imp_data["tolerance_pct"], 10.0)
            self.assertEqual(len(imp_data["timing_budgets"]), 1)
            self.assertTrue(imp_data["timing_budgets"][0]["timing_pass"])

            # 5g. tools/call -> tracetune_validate_format
            resp_val = client.request(
                10,
                "tools/call",
                {
                    "name": "tracetune_validate_format",
                    "arguments": {
                        "file_path": str(tuned_out),
                        "lenient": False,
                    },
                },
                timeout=30.0,
            )
            self.assertEqual(resp_val["id"], 10)
            has_lceda = discover_lceda_executable() is not None
            if has_lceda:
                val_data = _parse_tool_text_payload(resp_val, expect_error=False)
                self.assertTrue(val_data["ok"])
                self.assertTrue(val_data["cli_ok"])
                self.assertTrue(val_data["value"]["ok"])
                self.assertEqual(val_data["value"]["summary"]["error"], 0)
            else:
                err_data = _parse_tool_text_payload(resp_val, expect_error=True)
                self.assertEqual(err_data["error_type"], "FileNotFoundError")

            # 5h. tools/call -> tracetune_verify_live (format check only, fast & deterministic)
            resp_live = client.request(
                11,
                "tools/call",
                {
                    "name": "tracetune_verify_live",
                    "arguments": {
                        "target": str(tuned_out),
                        "run_native_drc": False,
                        "lenient": False,
                    },
                },
                timeout=30.0,
            )
            self.assertEqual(resp_live["id"], 11)
            live_data = _parse_tool_text_payload(resp_live, expect_error=False)
            if has_lceda:
                self.assertTrue(live_data["available"])
                self.assertTrue(live_data["all_format_valid"])
            else:
                self.assertFalse(live_data["available"])

            # 6. Clean EOF shutdown
            rc = client.close_and_wait()
            self.assertEqual(rc, 0, f"Non-zero exit code with stderr: {client.stderr_text}")
            self.assertEqual(client.stderr_text.strip(), "")

    def test_unicode_chinese_paths_without_pythonutf8(self) -> None:
        case4_src = REPO_ROOT / "examples" / "case4_multilayer_ddr4_stackup" / "ddr4_4layer.epcb2"
        with (
            tempfile.TemporaryDirectory() as td,
            _McpSubprocessClient(force_pythonutf8=False) as client,
        ):
            cn_dir = Path(td) / "嘉立创_DDR4测试"
            cn_dir.mkdir(parents=True, exist_ok=True)
            cn_board = cn_dir / "四层板卡.epcb2"
            shutil.copy2(case4_src, cn_board)

            init = client.request(1, "initialize", {"protocolVersion": "1999-01-01"})
            # Unsupported client version negotiates cleanly to default supported version
            self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
            client.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})

            resp = client.request(
                2,
                "tools/call",
                {
                    "name": "tracetune_analyze_pcb",
                    "arguments": {"target": str(cn_board)},
                },
            )
            data = _parse_tool_text_payload(resp)
            self.assertEqual(data["total_nets"], 4)
            self.assertTrue(any(v["rule"] == "SPLIT_PLANE_CROSSING" for v in data["violations"]))
            self.assertEqual(client.close_and_wait(), 0)

    def test_strict_jsonrpc_error_codes_and_mcp_tool_is_error(self) -> None:
        with _McpSubprocessClient() as client:
            init_resp = client.request(1, "initialize", {"protocolVersion": "2024-11-05"})
            self.assertIn("result", init_resp)
            client.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 1. Malformed JSON -> strictly -32700 Parse error with id=null
            client.send_raw("{this is malformed json\n")
            resp_parse = client.recv_json()
            self.assertEqual(resp_parse["jsonrpc"], "2.0")
            self.assertIsNone(resp_parse["id"])
            self.assertEqual(resp_parse["error"]["code"], -32700)

            # 2. Non-object JSON -> strictly -32600 Invalid Request with id=null
            client.send_raw("[1, 2, 3]\n")
            resp_non_obj = client.recv_json()
            self.assertEqual(resp_non_obj["jsonrpc"], "2.0")
            self.assertIsNone(resp_non_obj["id"])
            self.assertEqual(resp_non_obj["error"]["code"], -32600)

            # 3. Missing 'method' -> strictly -32600 Invalid Request with matching id
            client.send_json({"jsonrpc": "2.0", "id": 10})
            resp_no_method = client.recv_json()
            self.assertEqual(resp_no_method["id"], 10)
            self.assertEqual(resp_no_method["error"]["code"], -32600)

            # 4. Unknown MCP method -> strictly -32601 Method not found
            resp_bad_method = client.request(11, "tracetune/unsupported_method", {})
            self.assertEqual(resp_bad_method["id"], 11)
            self.assertEqual(resp_bad_method["error"]["code"], -32601)

            # 5. Non-dict params -> strictly -32602 Invalid params
            resp_bad_params = client.request(12, "tools/list", [1, 2, 3])
            self.assertEqual(resp_bad_params["id"], 12)
            self.assertEqual(resp_bad_params["error"]["code"], -32602)

            # 6. Unknown tool name -> strictly -32602 Invalid params
            resp_unknown = client.request(
                13,
                "tools/call",
                {"name": "tracetune_nonexistent_tool", "arguments": {}},
            )
            self.assertEqual(resp_unknown["id"], 13)
            self.assertEqual(resp_unknown["error"]["code"], -32602)
            self.assertIn("Unknown tool", resp_unknown["error"]["message"])

            # 7. Missing required argument -> strictly -32602 Invalid params
            resp_missing_arg = client.request(
                14,
                "tools/call",
                {"name": "tracetune_analyze_pcb", "arguments": {}},
            )
            self.assertEqual(resp_missing_arg["id"], 14)
            self.assertEqual(resp_missing_arg["error"]["code"], -32602)

            # 8. Wrong argument type -> strictly -32602 Invalid params
            resp_bad_type = client.request(
                15,
                "tools/call",
                {
                    "name": "tracetune_analyze_pcb",
                    "arguments": {"target": "board.epcb2", "max_group_skew_mil": "five"},
                },
            )
            self.assertEqual(resp_bad_type["id"], 15)
            self.assertEqual(resp_bad_type["error"]["code"], -32602)

            # 9. Runtime tool failure (missing file) -> MCP result with isError=True (NOT JSON-RPC error)
            resp_missing_file = client.request(
                16,
                "tools/call",
                {
                    "name": "tracetune_analyze_pcb",
                    "arguments": {"target": str(REPO_ROOT / "does_not_exist_99999.epcb2")},
                },
            )
            self.assertEqual(resp_missing_file["id"], 16)
            self.assertNotIn("error", resp_missing_file)
            err_payload = _parse_tool_text_payload(resp_missing_file, expect_error=True)
            self.assertEqual(err_payload["error_type"], "FileNotFoundError")
            self.assertIn("No .epcb2 found", err_payload["error"])

            # 10. Blank lines + falsy integer id=0 + string id="req-str-1"
            client.send_raw("\n\n")
            resp_zero = client.request(0, "ping", {})
            self.assertEqual(resp_zero, {"jsonrpc": "2.0", "id": 0, "result": {}})

            resp_str = client.request("req-str-1", "tools/list", {})
            self.assertEqual(resp_str.get("id"), "req-str-1")
            self.assertEqual({t["name"] for t in resp_str["result"]["tools"]}, EXPECTED_TOOLS)

            self.assertEqual(client.close_and_wait(), 0)

    def test_mcp_client_config_templates_valid(self) -> None:
        cfg_dir = REPO_ROOT / "configs" / "mcp"
        expected_files = [
            "claude-code.mcp.json",
            "cursor.mcp.json",
            "trae.mcp.json",
            "antigravity.mcp.json",
            "qoderwork.mcp.json",
        ]
        for fname in expected_files:
            fpath = cfg_dir / fname
            self.assertTrue(fpath.is_file(), f"Missing MCP config template: {fpath}")
            data = json.loads(fpath.read_text(encoding="utf-8"))
            self.assertIn("mcpServers", data)
            self.assertIn("tracetune", data["mcpServers"])
            entry = data["mcpServers"]["tracetune"]
            self.assertTrue(entry.get("command"))
            self.assertIn("serve-mcp", entry.get("args", []))
            self.assertEqual(entry.get("env", {}).get("PYTHONUTF8"), "1")


if __name__ == "__main__":
    unittest.main()
