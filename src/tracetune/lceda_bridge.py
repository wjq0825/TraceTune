"""Subprocess bridge to the official JLCEDA Pro CLI (`lceda-pro` / `easyeda-pro`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class CliResponse:
    ok: bool
    value: Any
    error: str | None = None
    raw_stdout: str = ""
    raw_stderr: str = ""
    returncode: int = 0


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

    def __init__(self, executable: str | Path | None = None, timeout_s: int = 60) -> None:
        exe = discover_lceda_executable(executable)
        if exe is None:
            raise FileNotFoundError(
                "Could not locate lceda-pro executable. Set LCEDA_PRO_BIN or install into tools/lceda-pro."
            )
        self.executable = exe
        self.timeout_s = timeout_s

    def _run(self, args: list[str], timeout_s: int | None = None) -> CliResponse:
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
            return CliResponse(
                ok=ok,
                value=parsed.get("value"),
                error=None if ok else str(parsed.get("error") or parsed.get("message") or stderr),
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
        return self._run(["session", "close", "--session", session_id, "--destroy"])

    def invoke_js(self, session_id: str, code: str, timeout_ms: int = 30000) -> CliResponse:
        return self._run(
            ["invoke", "--session", session_id, "--code", code, "--timeout", str(timeout_ms)],
            timeout_s=max(self.timeout_s, timeout_ms // 1000 + 15),
        )

    def run_pcb_drc(self, session_id: str) -> CliResponse:
        js = (
            "const passed = await eda.pcb_Drc.check(true, false, false);"
            "const detail = passed ? null : await eda.pcb_Drc.checkDetailed();"
            "return { passed, detail };"
        )
        return self.invoke_js(session_id, js)
