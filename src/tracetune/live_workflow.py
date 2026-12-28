"""End-to-end live verification workflow bridging TraceTune and JLCEDA Pro CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tracetune.codec import find_epcb2_files
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable


def verify_live_project(
    target: str | Path,
    lceda_bin: str | Path | None = None,
    run_native_drc: bool = False,
    screenshot_out: str | Path | None = None,
) -> dict[str, Any]:
    """Run official lceda-pro format validate and optional headless native PCB DRC."""
    exe = discover_lceda_executable(lceda_bin)
    if exe is None:
        return {"available": False, "error": "lceda-pro executable not found"}

    bridge = LcedaBridge(executable=exe)
    doc_status = bridge.doctor()
    files = find_epcb2_files(target)
    if not files:
        return {"available": True, "error": f"No .epcb2 file found under {target}"}

    format_checks: list[dict[str, Any]] = []
    all_format_ok = True
    for fp in files:
        res = bridge.format_validate(fp)
        val_ok = bool(res.ok and isinstance(res.value, dict) and res.value.get("ok"))
        if not val_ok:
            all_format_ok = False
        format_checks.append(
            {
                "file": str(fp),
                "ok": val_ok,
                "summary": res.value.get("summary") if isinstance(res.value, dict) else res.error,
            }
        )

    out: dict[str, Any] = {
        "available": True,
        "executable": str(exe),
        "doctor": doc_status.value,
        "all_format_valid": all_format_ok,
        "format_checks": format_checks,
        "native_drc": None,
    }

    if not run_native_drc:
        return out

    # Live headless session for native eda.pcb_Drc.checkDetailed()
    p = Path(target).resolve()
    project_path = p if p.is_dir() else p.parent
    sess_resp = bridge.open_session(project_path=project_path, headless=True)
    if not sess_resp.ok or not isinstance(sess_resp.value, dict):
        out["native_drc"] = {"ok": False, "error": sess_resp.error or "Failed to open session"}
        return out

    session_id = str(sess_resp.value.get("sessionId") or sess_resp.value.get("id") or "")
    try:
        js = """
const info = await eda.dmt_Project.getCurrentProjectInfo();
const pcbUuid = info?.data?.[0]?.pcb?.uuid;
if (!pcbUuid) return { ok: false, reason: 'No PCB document in project' };
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
await eda.dmt_EditorControl.waitForDocumentReady(tabId);
const passed = await eda.pcb_Drc.check(true, false, false);
const detail = passed ? null : await eda.pcb_Drc.checkDetailed();
return { ok: true, pcbUuid, passed, detail };
"""
        drc_resp = bridge.invoke_js(session_id, js, timeout_ms=45000)
        out["native_drc"] = {"ok": drc_resp.ok, "value": drc_resp.value, "error": drc_resp.error}

        if screenshot_out:
            shot_path = str(Path(screenshot_out).resolve()).replace("\\", "/")
            shot_js = f"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
const pcbUuid = info?.data?.[0]?.pcb?.uuid;
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await eda.pcb_Document.zoomToBoardOutline();
const img = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
await eda.sys_FileSystem.saveFileToFileSystem({shot_path!r}, img);
return {{ saved: {shot_path!r}, size: img?.size ?? 0 }};
"""
            shot_resp = bridge.invoke_js(session_id, shot_js, timeout_ms=45000)
            out["screenshot"] = {"ok": shot_resp.ok, "value": shot_resp.value, "error": shot_resp.error}
    finally:
        if session_id:
            bridge.close_session(session_id)

    return out
