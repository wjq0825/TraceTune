"""Subprocess bridge to the official JLCEDA Pro CLI (`lceda-pro` / `easyeda-pro`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Transient Chromium / Electron process-launch failure signatures observed on Windows
# when multiple `lceda-pro` instances start concurrently or memory is momentarily fragmented.
_TRANSIENT_CRASH_SIGNATURES = (
    "virtualalloc failed",
    "format_validate_failed",
    "out of memory",
    "fatal error in",
    "failed to reserve virtual memory",
)

# Windows NTSTATUS crash codes (STATUS_BREAKPOINT / STATUS_ACCESS_VIOLATION / STATUS_STACK_BUFFER_OVERRUN)
_TRANSIENT_CRASH_EXIT_CODES = {
    2147483651,   # 0x80000003 (Chromium OOM / VirtualAlloc breakpoint)
    -2147483645,  # signed 0x80000003
    3221225477,   # 0xC0000005 (access violation)
    -1073741819,  # signed 0xC0000005
    3221226505,   # 0xC0000409 (fast fail)
    -1073740791,  # signed 0xC0000409
}


@dataclass
class CliResponse:
    ok: bool
    value: Any
    error: str | None = None
    raw_stdout: str = ""
    raw_stderr: str = ""
    returncode: int = 0


def _is_transient_crash(resp: CliResponse) -> bool:
    """Return True if a failed CLI call looks like a transient Chromium startup/OOM crash."""
    if resp.ok:
        return False
    # Never retry genuine schema validation responses that already returned structured problems
    if isinstance(resp.value, dict) and isinstance(resp.value.get("problems"), list):
        return False
    if resp.returncode in _TRANSIENT_CRASH_EXIT_CODES:
        return True
    combined = "\n".join(
        part for part in (resp.error or "", resp.raw_stdout, resp.raw_stderr) if part
    ).lower()
    return any(sig in combined for sig in _TRANSIENT_CRASH_SIGNATURES)


def discover_lceda_executable(explicit_path: str | Path | None = None) -> Path | None:
    """Locate `lceda-pro.exe` / `easyeda-pro.exe` across workspace, env, and system paths."""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p

    env_bin = os.environ.get("LCEDA_PRO_BIN") or os.environ.get("EASYEDA_PRO_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)

    for name in ("lceda-pro", "lceda-pro.exe", "easyeda-pro", "easyeda-pro.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)

    # Check workspace-local tools directory and common Windows install locations
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "tools" / "lceda-pro" / "lceda-pro.exe",
        repo_root / "tools" / "lceda-pro" / "JLCEDA-Pro" / "lceda-pro.exe",
        Path(r"C:\Program Files\JLCEDA-Pro\lceda-pro.exe"),
        Path(r"C:\Program Files\LCEDA-Pro\lceda-pro.exe"),
        Path(r"C:\Program Files\EasyEDA-Pro\easyeda-pro.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand

    # Fallback recursive search inside workspace tools/lceda-pro
    local_tools = repo_root / "tools" / "lceda-pro"
    if local_tools.is_dir():
        for exe in local_tools.rglob("lceda-pro.exe"):
            return exe
        for exe in local_tools.rglob("easyeda-pro.exe"):
            return exe

    return None


class LcedaBridge:
    """Typed wrapper around `lceda-pro` CLI commands."""

    def __init__(
        self,
        executable: str | Path | None = None,
        timeout_s: int = 60,
        max_retries: int = 2,
        retry_backoff_s: float = 0.6,
    ) -> None:
        exe = discover_lceda_executable(executable)
        if exe is None:
            raise FileNotFoundError(
                "Could not locate lceda-pro executable. Set LCEDA_PRO_BIN or install into tools/lceda-pro."
            )
        self.executable = exe
        self.timeout_s = timeout_s
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))

    def _run_once(self, args: list[str], timeout_s: int | None = None) -> CliResponse:
        cmd = [str(self.executable), *args]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s or self.timeout_s,
        )
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()
        parsed: Any = None
        if stdout:
            # CLI may emit JSON envelope on the last JSON line
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                for line in reversed(stdout.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            parsed = json.loads(line)
                            break
                        except json.JSONDecodeError:
                            continue

        if isinstance(parsed, dict) and "ok" in parsed:
            ok = bool(parsed.get("ok"))
            err_field = parsed.get("error")
            if isinstance(err_field, dict):
                err_text = json.dumps(err_field, ensure_ascii=False)
            else:
                err_text = str(err_field or parsed.get("message") or stderr)
            return CliResponse(
                ok=ok,
                value=parsed.get("value"),
                error=None if ok else err_text,
                raw_stdout=stdout,
                raw_stderr=stderr,
                returncode=proc.returncode,
            )

        return CliResponse(
            ok=proc.returncode == 0,
            value=parsed if parsed is not None else stdout,
            error=None if proc.returncode == 0 else (stderr or stdout),
            raw_stdout=stdout,
            raw_stderr=stderr,
            returncode=proc.returncode,
        )

    def _run(
        self,
        args: list[str],
        timeout_s: int | None = None,
        max_retries: int | None = None,
    ) -> CliResponse:
        retries = self.max_retries if max_retries is None else max(0, int(max_retries))
        last_resp: CliResponse | None = None
        for attempt in range(retries + 1):
            resp = self._run_once(args, timeout_s=timeout_s)
            last_resp = resp
            if resp.ok or attempt >= retries or not _is_transient_crash(resp):
                return resp
            if self.retry_backoff_s > 0.0:
                time.sleep(self.retry_backoff_s * (attempt + 1))
        assert last_resp is not None
        return last_resp

    def doctor(self) -> CliResponse:
        return self._run(["doctor"])

    def doc_format(self, class_name: str | None = None) -> CliResponse:
        args = ["doc", "format"]
        if class_name:
            args.extend(["--class-name", class_name])
        return self._run(args)

    def format_validate(self, file_path: str | Path, lenient: bool = False) -> CliResponse:
        args = ["format", "validate", "--file", str(Path(file_path).resolve())]
        if lenient:
            args.append("--lenient")
        return self._run(args)

    def open_session(self, project_path: str | Path | None = None, headless: bool = True) -> CliResponse:
        args = ["open"]
        if project_path:
            args.extend(["--path", str(Path(project_path).resolve())])
        if headless:
            args.extend(["--headless", "true"])
        return self._run(args, timeout_s=90)

    def close_session(self, session_id: str) -> CliResponse:
        return self._run(["session", "close", "--session", session_id, "--destroy"], max_retries=0)

    def invoke_js(self, session_id: str, code: str, timeout_ms: int = 30000) -> CliResponse:
        return self._run(
            ["invoke", "--session", session_id, "--code", code, "--timeout", str(timeout_ms)],
            timeout_s=max(self.timeout_s, timeout_ms // 1000 + 15),
            max_retries=1,
        )

    def run_pcb_drc(self, session_id: str) -> CliResponse:
        js = (
            "const passed = await eda.pcb_Drc.check(true, false, false);"
            "const detail = passed ? null : await eda.pcb_Drc.checkDetailed();"
            "return { passed, detail };"
        )
        return self.invoke_js(session_id, js)
