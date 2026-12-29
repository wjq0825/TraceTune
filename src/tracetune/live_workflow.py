"""End-to-end live verification workflow bridging TraceTune and JLCEDA Pro CLI."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from tracetune.codec import find_epcb2_files
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable


def find_eprj3_manifest(target: str | Path) -> Path | None:
    """Locate the actual `*.eprj3` project manifest file for `lceda-pro open --path`."""
    p = Path(target).resolve()
    if p.is_file():
        if p.suffix.lower() == ".eprj3":
            return p
        # Search parent directories (e.g. `<proj>/pcb/board.epcb2` -> `<proj>/<name>.eprj3`)
        cur = p.parent
        for _ in range(3):
            direct = sorted(cur.glob("*.eprj3"))
            if direct:
                return direct[0]
            if cur.parent == cur:
                break
            cur = cur.parent
        return None

    if p.is_dir():
        direct = sorted(p.glob("*.eprj3"))
        if direct:
            return direct[0]
        nested = sorted(p.rglob("*.eprj3"), key=lambda item: (len(item.parts), str(item)))
        if nested:
            return nested[0]

    return None


def _unwrap_invoke_payload(value: Any) -> dict[str, Any]:
    """Normalize `lceda-pro invoke` response payloads (direct dict or `{result: dict}`)."""
    if isinstance(value, dict):
        inner = value.get("result")
        if isinstance(inner, dict):
            return inner
        return value
    return {}


def _decode_data_url_to_file(data_url: str, output_path: Path) -> int:
    """Decode a `data:image/...;base64,...` string and write raw bytes to `output_path`."""
    b64_part = data_url.split(",", 1)[1] if "," in data_url else data_url
    raw_bytes = base64.b64decode(b64_part)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(raw_bytes)
    return len(raw_bytes)


def verify_live_project(
    target: str | Path,
    lceda_bin: str | Path | None = None,
    run_native_drc: bool = False,
    screenshot_out: str | Path | None = None,
    lenient: bool = False,
) -> dict[str, Any]:
    """Run official lceda-pro format validate and optional headless native PCB DRC / screenshot."""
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
        res = bridge.format_validate(fp, lenient=lenient)
        val_ok = bool(res.ok and isinstance(res.value, dict) and res.value.get("ok") is True)
        if not val_ok:
            all_format_ok = False
        format_checks.append(
            {
                "file": str(fp),
                "ok": val_ok,
                "lenient": lenient,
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

    if not run_native_drc and screenshot_out is None:
        return out

    manifest = find_eprj3_manifest(target)
    if manifest is None:
        msg = (
            f"No .eprj3 manifest file found for {target}; "
            "live headless JLCEDA Pro session requires an .eprj3 project manifest."
        )
        if run_native_drc:
            out["native_drc"] = {"ok": False, "error": msg}
        if screenshot_out is not None:
            out["screenshot"] = {"ok": False, "error": msg}
        return out

    out["project_manifest"] = str(manifest)
    sess_resp = bridge.open_session(project_path=manifest, headless=True)
    if not sess_resp.ok or not isinstance(sess_resp.value, dict):
        err_msg = sess_resp.error or "Failed to open headless JLCEDA Pro session"
        if run_native_drc:
            out["native_drc"] = {"ok": False, "error": err_msg}
        if screenshot_out is not None:
            out["screenshot"] = {"ok": False, "error": err_msg}
        return out

    session_id = str(sess_resp.value.get("sessionId") or sess_resp.value.get("id") or "")
    try:
        if run_native_drc:
            drc_js = """
const sleep = (tag, ms) => new Promise((res) => {
  if (eda.sys_Timer && typeof eda.sys_Timer.setTimeoutTimer === 'function') {
    eda.sys_Timer.setTimeoutTimer(tag, ms, res);
  } else {
    setTimeout(res, ms);
  }
});
if (eda.dmt_Project && typeof eda.dmt_Project.waitForReady === 'function') {
  await eda.dmt_Project.waitForReady();
}
let info = await eda.dmt_Project.getCurrentProjectInfo();
for (let i = 0; i < 24 && !(info?.data?.[0]?.pcb?.uuid || info?.pcb?.uuid); i++) {
  await sleep('tt-drc-wait-' + i, 500);
  info = await eda.dmt_Project.getCurrentProjectInfo();
}
const pcbUuid = info?.data?.[0]?.pcb?.uuid || info?.pcb?.uuid;
if (!pcbUuid) return { ok: false, reason: 'No PCB document in project' };
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
if (eda.dmt_EditorControl && typeof eda.dmt_EditorControl.activateDocument === 'function') {
  await eda.dmt_EditorControl.activateDocument(tabId);
}
if (eda.dmt_EditorControl && typeof eda.dmt_EditorControl.waitForDocumentReady === 'function') {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
}
const passed = await eda.pcb_Drc.check(true, false, false);
const detail = passed ? null : await eda.pcb_Drc.checkDetailed();
return { ok: true, pcbUuid, passed, detail };
"""
            drc_resp = bridge.invoke_js(session_id, drc_js, timeout_ms=60000)
            out["native_drc"] = {
                "ok": drc_resp.ok,
                "value": drc_resp.value,
                "error": drc_resp.error,
            }

        if screenshot_out is not None:
            shot_file = Path(screenshot_out).resolve()
            shot_file.parent.mkdir(parents=True, exist_ok=True)
            shot_path_js = json.dumps(str(shot_file).replace("\\", "/"))
            shot_js = f"""
const sleep = (tag, ms) => new Promise((res) => {{
  if (eda.sys_Timer && typeof eda.sys_Timer.setTimeoutTimer === 'function') {{
    eda.sys_Timer.setTimeoutTimer(tag, ms, res);
  }} else {{
    setTimeout(res, ms);
  }}
}});
if (eda.dmt_Project && typeof eda.dmt_Project.waitForReady === 'function') {{
  await eda.dmt_Project.waitForReady();
}}
let info = await eda.dmt_Project.getCurrentProjectInfo();
for (let i = 0; i < 24 && !(info?.data?.[0]?.pcb?.uuid || info?.pcb?.uuid); i++) {{
  await sleep('tt-shot-wait-' + i, 500);
  info = await eda.dmt_Project.getCurrentProjectInfo();
}}
const pcbUuid = info?.data?.[0]?.pcb?.uuid || info?.pcb?.uuid;
if (!pcbUuid) return {{ ok: false, reason: 'No PCB document in project' }};
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
if (eda.dmt_EditorControl && typeof eda.dmt_EditorControl.activateDocument === 'function') {{
  await eda.dmt_EditorControl.activateDocument(tabId);
}}
if (eda.dmt_EditorControl && typeof eda.dmt_EditorControl.waitForDocumentReady === 'function') {{
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
}}
if (eda.pcb_Layer && typeof eda.pcb_Layer.selectLayer === 'function') {{
  await eda.pcb_Layer.selectLayer(1);
}}
let img = null;
for (let attempt = 0; attempt < 4; attempt++) {{
  if (eda.pcb_Document && typeof eda.pcb_Document.zoomToBoardOutline === 'function') {{
    await eda.pcb_Document.zoomToBoardOutline();
  }}
  await sleep('tt-paint-' + attempt, 1200 + attempt * 400);
  const cand = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
  if (cand && (!img || (cand.size ?? 0) > (img.size ?? 0))) {{
    img = cand;
  }}
  if (img && (img.size ?? 0) >= 20000) {{
    break;
  }}
}}
if (!img) return {{ ok: false, reason: 'getCurrentRenderedAreaImage returned empty' }};
let savedDirect = false;
let directErr = null;
try {{
  const saveRes = await eda.sys_FileSystem.saveFileToFileSystem({shot_path_js}, img);
  savedDirect = (saveRes === true);
}} catch (err) {{
  directErr = String(err);
}}
if (savedDirect) {{
  return {{ ok: true, method: 'saveFileToFileSystem', saved: {shot_path_js}, size: img?.size ?? 0 }};
}}
const dataUrl = await new Promise((resolve, reject) => {{
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result || ''));
  reader.onerror = () => reject(new Error('FileReader.readAsDataURL failed'));
  reader.readAsDataURL(img);
}});
return {{
  ok: true,
  method: 'base64_fallback',
  saved: {shot_path_js},
  size: img?.size ?? 0,
  directErr,
  dataUrl,
}};
"""
            shot_resp = bridge.invoke_js(session_id, shot_js, timeout_ms=60000)
            payload = _unwrap_invoke_payload(shot_resp.value)
            if shot_resp.ok and payload.get("ok") is True:
                method = str(payload.get("method") or "saveFileToFileSystem")
                data_url = payload.get("dataUrl")
                bytes_written = 0
                if isinstance(data_url, str) and data_url:
                    bytes_written = _decode_data_url_to_file(data_url, shot_file)
                elif shot_file.is_file():
                    bytes_written = shot_file.stat().st_size

                if shot_file.is_file() and bytes_written > 0:
                    out["screenshot"] = {
                        "ok": True,
                        "value": {
                            "saved": str(shot_file),
                            "method": method,
                            "bytes_written": bytes_written,
                        },
                        "error": None,
                    }
                else:
                    out["screenshot"] = {
                        "ok": False,
                        "value": {
                            "saved": str(shot_file),
                            "method": method,
                            "bytes_written": bytes_written,
                        },
                        "error": "Screenshot image could not be written to destination path",
                    }
            else:
                out["screenshot"] = {
                    "ok": False,
                    "value": {k: v for k, v in payload.items() if k != "dataUrl"} if payload else shot_resp.value,
                    "error": shot_resp.error or payload.get("reason") or "Failed to capture screenshot",
                }
    finally:
        if session_id:
            bridge.close_session(session_id)

    return out
