"""Build a genuine, complete JLCEDA Pro `.eprj3` 4-layer high-speed PCB demo project.

Uses ONLY official JLCEDA Pro CLI & Extension APIs (`lceda-pro open/invoke`) to:
1. Create a real `.eprj3` folder project (reusing default Board1: Schematic1/P1 + PCB1).
2. Place 11 genuine LCSC library devices (2x 1x8 headers, 6x 33-ohm 0603, 1x 100-ohm 0603,
   2x 100nF 0603), read exact pin coordinates via `SCH_SourcePin.getGeometry()`, wire them
   cleanly, and verify 0-error Schematic DRC.
3. Configure a 4-layer stackup (L1 Top, L15 Inner1 GND plane, L16 Inner2 Signal, L2 Bottom),
   draw the board outline, run `importChanges`, place all components (including a rotated
   termination resistor `R7` and a Bottom-layer decoupling capacitor `C2`), read exact pad
   coordinates via `comp.getAllPins()`, and route all nets cleanly with:
   - Equal-length bus `HS_DATA_BUS` (`BUS_D0..BUS_D3`) with realistic skew (~180-240 mil) and
     `BUS_D3` transitioning via 2 real through-hole vias onto Inner2 (`L16`).
   - Coupled differential pair `HS_DIFF_PAIR` (`DIFF_P`, `DIFF_N`) with realistic ~42 mil
     intra-pair skew.
   - Real Inner1 (`L15`) solid GND copper pour + stitching vias and Bottom-layer (`L2`) VCC bus.
4. Register native JLCEDA differential pair & equal-length net group rules, run native PCB DRC
   (`eda.pcb_Drc.check` + `checkDetailed`), export a rendered PNG screenshot, copy the complete
   `.eprj3` project folder into `examples/case5_real_eprj3/`, and run `lceda-pro format validate`.

Always destroys any opened JLCEDA Pro CLI session in `finally`.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LCEDA_BIN = REPO_ROOT / "tools" / "lceda-pro" / "lceda-pro.exe"
TARGET_PROJECT_DIR = REPO_ROOT / "examples" / "case5_real_eprj3"
OUTPUTS_DIR = REPO_ROOT / "outputs" / "real_eprj3"

SYS_LIB_UUID = "0819f05c4eef4c71ace90d822a990e87"


def run_lceda(
    exe: Path,
    args: list[str],
    timeout_s: int = 90,
) -> dict[str, Any]:
    """Run an `lceda-pro` CLI command and parse its JSON envelope."""
    proc = subprocess.run(
        [str(exe), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if stdout:
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            for line in reversed(stdout.splitlines()):
                s = line.strip()
                if s.startswith("{") and s.endswith("}"):
                    try:
                        return json.loads(s)
                    except json.JSONDecodeError:
                        continue
    raise RuntimeError(
        f"lceda-pro {' '.join(args)} returned non-JSON (rc={proc.returncode}):\n"
        f"STDOUT: {stdout[:1000]}\nSTDERR: {stderr[:1000]}"
    )


def invoke_js(
    exe: Path,
    session_id: str,
    js_code: str,
    args_obj: dict[str, Any] | None = None,
    timeout_ms: int = 60000,
) -> Any:
    """Execute JS inside an active JLCEDA Pro session using `--code-file`."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".js", encoding="utf-8", delete=False
    ) as tf:
        tf.write(js_code)
        code_path = Path(tf.name)
    try:
        cmd = [
            "invoke",
            "--session",
            session_id,
            "--code-file",
            str(code_path),
            "--timeout",
            str(timeout_ms),
        ]
        if args_obj is not None:
            cmd.extend(["--args", json.dumps(args_obj, ensure_ascii=False)])
        resp = run_lceda(exe, cmd, timeout_s=max(90, timeout_ms // 1000 + 30))
        if not resp.get("ok"):
            raise RuntimeError(f"invoke failed: {json.dumps(resp, ensure_ascii=False)}")
        return resp.get("value")
    finally:
        code_path.unlink(missing_ok=True)


JS_STEP1_CREATE_PROJECT = r"""
const a = __CLI__.args;
// Wait until half-offline session populates local user profile (takes ~1s after `open`)
for (let i = 0; i < 20; i++) {
  const u = eda.sys_Environment.getUserInfo();
  if (u && u.uuid) break;
  await new Promise((res) => eda.sys_Timer.setTimeoutTimer('wait-user-' + i, 500, res));
}
const projectsPaths = await eda.sys_FileSystem.getProjectsPaths();
const uuid = await eda.dmt_Project.createProject(
  a.friendlyName,
  a.projectName,
  undefined,
  undefined,
  'TraceTune real 4-layer high-speed bus & differential pair demo (.eprj3)',
  undefined,
  EDMT_ProjectFileFormat.EPRJ3
);
if (!uuid) throw new Error('createProject returned undefined');
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady();

let info = await eda.dmt_Project.getCurrentProjectInfo();
// Reuse existing Board1/Schematic/PCB if createProject already created them (avoid duplicate PCB2!)
const allBoards = await eda.dmt_Board.getAllBoardsInfo().catch(() => []);
const allSchs = await eda.dmt_Schematic.getAllSchematicsInfo().catch(() => []);
const allPcbs = await eda.dmt_Pcb.getAllPcbsInfo().catch(() => []);

let boardEntry = info?.data?.[0];
if (!boardEntry && allBoards && allBoards.length > 0) {
  boardEntry = { name: allBoards[0].name, schematic: allSchs[0], pcb: allPcbs[0] };
}
if (!boardEntry || !boardEntry.schematic || !boardEntry.pcb) {
  const schUuid = (allSchs && allSchs[0]?.uuid) || await eda.dmt_Schematic.createSchematic();
  const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo().catch(() => []);
  if (!pages || pages.length === 0) {
    await eda.dmt_Schematic.createSchematicPage(schUuid);
  }
  const pcbUuid = (allPcbs && allPcbs[0]?.uuid) || await eda.dmt_Pcb.createPcb();
  if (!allBoards || allBoards.length === 0) {
    await eda.dmt_Board.createBoard(schUuid, pcbUuid);
  }
  await eda.dmt_Project.waitForReady();
  info = await eda.dmt_Project.getCurrentProjectInfo();
  boardEntry = info.data[0];
}
if (!boardEntry.schematic.page || boardEntry.schematic.page.length === 0) {
  await eda.dmt_Schematic.createSchematicPage(boardEntry.schematic.uuid);
  await eda.dmt_Project.waitForReady();
  info = await eda.dmt_Project.getCurrentProjectInfo();
  boardEntry = info.data[0];
}

return {
  projectsPaths,
  uuid: info.uuid,
  boardName: boardEntry.name,
  schematicName: boardEntry.schematic.name,
  pageName: boardEntry.schematic.page[0].name,
  pageUuid: boardEntry.schematic.page[0].uuid,
  pcbUuid: boardEntry.pcb.uuid,
  pcbName: boardEntry.pcb.name,
  boardCount: info?.data?.length || 1,
};
"""


JS_STEP2A_PLACE_SCH = r"""
const a = __CLI__.args;
const ctx = {
  projectId: a.projectId,
  schematicName: a.schematicName,
  pageName: a.pageName,
};
const LIB = a.sysLib;

const DEV_HDR8  = { libraryUuid: LIB, name: 'FG-PZ2.54-01-08P' };
const DEV_R33   = { libraryUuid: LIB, name: '0603WAF330JT5E' };
const DEV_R100  = { libraryUuid: LIB, name: '0603WAF1000T5E' };
const DEV_C100N = { libraryUuid: LIB, name: 'CC0603KRX7R9BB104' };

const placements = [
  ['J1', DEV_HDR8,  180, 500, 0,   false],
  ['R1', DEV_R33,   430, 680, 0,   false],
  ['R2', DEV_R33,   430, 610, 0,   false],
  ['R3', DEV_R33,   430, 540, 0,   false],
  ['R4', DEV_R33,   430, 470, 0,   false],
  ['R5', DEV_R33,   430, 400, 0,   false],
  ['R6', DEV_R33,   430, 330, 0,   false],
  ['R7', DEV_R100,  720, 365, 90,  false],
  ['J2', DEV_HDR8,  980, 500, 0,   false],
  ['C1', DEV_C100N, 360, 180, 90,  false],
  ['C2', DEV_C100N, 800, 180, 90,  false],
];

const placed = [];
for (const [ref, dev, x, y, rotation, mirror] of placements) {
  const r = await eda.sch_SourcePrimitiveComponent.add({
    ...ctx, ...dev, x, y, designator: ref, rotation, mirror
  });
  if (!r.ok) throw new Error('Place ' + ref + ' failed: ' + JSON.stringify(r.error));
  const pid = r.value.primitiveId;
  const geo = await eda.sch_SourcePin.getGeometry({ ...ctx, primitiveId: pid });
  if (!geo.ok) throw new Error('Pin geo ' + ref + ' failed: ' + JSON.stringify(geo.error));
  placed.push({ ref, primitiveId: pid, pins: geo.value });
}
return placed;
"""


JS_STEP2B_WIRE_SCH = r"""
const a = __CLI__.args;
const ctx = {
  projectId: a.projectId,
  schematicName: a.schematicName,
  pageName: a.pageName,
};
const placed = a.placed;

const pinNetSpec = {
  J1: { '1': 'TX_D0', '2': 'TX_D1', '3': 'TX_D2', '4': 'TX_D3', '5': 'TX_DP', '6': 'TX_DN', '7': 'VCC', '8': 'GND' },
  R1: { '1': 'TX_D0', '2': 'BUS_D0' },
  R2: { '1': 'TX_D1', '2': 'BUS_D1' },
  R3: { '1': 'TX_D2', '2': 'BUS_D2' },
  R4: { '1': 'TX_D3', '2': 'BUS_D3' },
  R5: { '1': 'TX_DP', '2': 'DIFF_P' },
  R6: { '1': 'TX_DN', '2': 'DIFF_N' },
  R7: { '1': 'DIFF_P', '2': 'DIFF_N' },
  J2: { '1': 'BUS_D0', '2': 'BUS_D1', '3': 'BUS_D2', '4': 'BUS_D3', '5': 'DIFF_P', '6': 'DIFF_N', '7': 'VCC', '8': 'GND' },
  C1: { '1': 'VCC', '2': 'GND' },
  C2: { '1': 'VCC', '2': 'GND' },
};

let wireCount = 0;
for (const comp of placed) {
  const map = pinNetSpec[comp.ref];
  for (const pin of comp.pins) {
    const net = map[String(pin.pinNumber)];
    if (!net) throw new Error('Unmapped pin ' + comp.ref + '.' + pin.pinNumber);
    const stubLen = 25;
    let ex = pin.x;
    let ey = pin.y;
    let flagRot = 0;
    if (pin.side === 'left') {
      ex = pin.x - stubLen;
    } else if (pin.side === 'right') {
      ex = pin.x + stubLen;
    } else if (pin.side === 'top') {
      ey = pin.y + stubLen;
      flagRot = net === 'VCC' ? 0 : 180;
    } else if (pin.side === 'bottom') {
      ey = pin.y - stubLen;
      flagRot = net === 'VCC' ? 180 : 0;
    } else {
      ex = pin.x + stubLen;
    }

    const wr = await eda.sch_SourcePrimitiveWire.add({
      ...ctx,
      line: [pin.x, pin.y, ex, ey]
    });
    if (!wr.ok) throw new Error('Wire ' + comp.ref + '.' + pin.pinNumber + ' failed: ' + JSON.stringify(wr.error));
    wireCount++;

    if ((net === 'VCC' || net === 'GND') && (pin.side === 'top' || pin.side === 'bottom')) {
      const fr = await eda.sch_SourcePrimitiveComponent.addNetFlag({
        ...ctx,
        type: net === 'VCC' ? 'Power' : 'Ground',
        net,
        x: ex,
        y: ey,
        rotation: flagRot,
        mirror: false
      });
      if (!fr.ok) throw new Error(net + ' flag ' + comp.ref + ' failed: ' + JSON.stringify(fr.error));
    } else {
      // For all signal nets and horizontal connector power pins (J1/J2 pins 7 & 8),
      // attach a clean NetLabel directly at the wire stub endpoint so zero dangling wires occur.
      const lr = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
        ...ctx, net, x: ex, y: ey, rotation: 0, mirror: false
      });
      if (!lr.ok) throw new Error('NetLabel ' + net + ' failed: ' + JSON.stringify(lr.error));
    }
  }
}

const ready = await eda.sch_SourceDocument.waitForPersistReady({ projectId: ctx.projectId, timeoutMs: 30000 });
if (!ready.ok) throw new Error('waitForPersistReady failed: ' + JSON.stringify(ready.error));
return { wireCount, persist: ready };
"""


JS_STEP2C_SCH_DRC = r"""
const a = __CLI__.args;
const tabId = await eda.dmt_EditorControl.openDocument(a.pageUuid);
if (!tabId) throw new Error('openDocument schematic page failed');
await eda.dmt_EditorControl.activateDocument(tabId);
const docReady = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000);
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
await eda.sch_Document.save();
const drcVerbose = await eda.sch_Drc.check(true, false, true);
const drcPassed = await eda.sch_Drc.check(true, false, false);
return {
  tabId,
  docReady,
  consistent,
  drcPassed,
  drcViolationCount: Array.isArray(drcVerbose) ? drcVerbose.length : -1,
  drcViolations: Array.isArray(drcVerbose) ? drcVerbose.slice(0, 20) : drcVerbose
};
"""


JS_STEP3_BUILD_PCB = r"""
const a = __CLI__.args;
const tabId = await eda.dmt_EditorControl.openDocument(a.pcbUuid);
if (!tabId) throw new Error('openDocument PCB failed');
await eda.dmt_EditorControl.activateDocument(tabId);
const docReady = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000);
if (!docReady) throw new Error('PCB document not ready');

// 1. Upgrade to a genuine 4-layer stackup (L1 Top, L15 Inner1, L16 Inner2, L2 Bottom)
const set4 = await eda.pcb_Layer.setTheNumberOfCopperLayers(4);
const stackup = await eda.pcb_Layer.getStackup();

// 2. Draw clean rectangular board outline: 2800 x 1600 mil (71.12 x 40.64 mm)
const outlinePoly = eda.pcb_MathPolygon.createPolygon([
  0, 0, 'L', 2800, 0, 2800, 1600, 0, 1600, 0, 0
]);
await eda.pcb_PrimitivePolyline.create('', 11, outlinePoly, 10, false);

// 3. Import all components & netlist from schematic
await eda.pcb_Document.importChanges(undefined, true);

async function readAllCompPads() {
  const comps = await eda.pcb_PrimitiveComponent.getAll();
  const map = {};
  for (const c of comps) {
    const ref = c.getState_Designator();
    const pins = await c.getAllPins();
    const pads = {};
    for (const p of pins) {
      const num = String(p.getState_PadNumber());
      pads[num] = {
        x: p.getState_X(),
        y: p.getState_Y(),
        net: p.getState_Net(),
        layer: p.getState_Layer(),
        id: p.getState_PrimitiveId()
      };
    }
    map[ref] = {
      id: c.getState_PrimitiveId(),
      x: c.getState_X(),
      y: c.getState_Y(),
      rot: c.getState_Rotation(),
      layer: c.getState_Layer(),
      pads
    };
  }
  return map;
}

const initialMap = await readAllCompPads();
const j1p1 = initialMap.J1.pads['1'];
const j1p8 = initialMap.J1.pads['8'];
const j1Horizontal = Math.abs(j1p8.x - j1p1.x) > Math.abs(j1p8.y - j1p1.y);
const hdrRot = j1Horizontal ? 90 : 0;

const r1p1 = initialMap.R1.pads['1'];
const r1p2 = initialMap.R1.pads['2'];
let rHorizRot = 0;
if (Math.abs(r1p2.x - r1p1.x) >= Math.abs(r1p2.y - r1p1.y)) {
  rHorizRot = (r1p2.x > r1p1.x) ? 0 : 180;
} else {
  rHorizRot = (r1p2.y > r1p1.y) ? 270 : 90;
}

await eda.pcb_PrimitiveComponent.modify(initialMap.J1.id, { layer: 1, x: 220, y: 800, rotation: hdrRot });
await eda.pcb_PrimitiveComponent.modify(initialMap.J2.id, { layer: 1, x: 2580, y: 800, rotation: hdrRot });

let midMap = await readAllCompPads();
const j1MinY = Math.min(...Object.values(midMap.J1.pads).map(p => p.y));
const j1MaxY = Math.max(...Object.values(midMap.J1.pads).map(p => p.y));
const yShift = 800 - 0.5 * (j1MinY + j1MaxY);
if (Math.abs(yShift) > 1) {
  await eda.pcb_PrimitiveComponent.modify(midMap.J1.id, { y: midMap.J1.y + yShift });
  await eda.pcb_PrimitiveComponent.modify(midMap.J2.id, { y: midMap.J2.y + yShift });
  midMap = await readAllCompPads();
}

// Align R1..R6 horizontally with J1 pins 1..6 at x=520
const resOrder = ['R1', 'R2', 'R3', 'R4', 'R5', 'R6'];
for (let i = 0; i < resOrder.length; i++) {
  const ref = resOrder[i];
  const pinY = midMap.J1.pads[String(i + 1)].y;
  await eda.pcb_PrimitiveComponent.modify(midMap[ref].id, {
    layer: 1, x: 520, y: pinY, rotation: rHorizRot
  });
}

// Place R7 (100-ohm diff termination) vertically near J2 between pins 5 and 6
const p5y = midMap.J2.pads['5'].y;
const p6y = midMap.J2.pads['6'].y;
const r7Rot = (rHorizRot + 90) % 360;
await eda.pcb_PrimitiveComponent.modify(midMap.R7.id, {
  layer: 1, x: 2340, y: 0.5 * (p5y + p6y), rotation: r7Rot
});

// Place C1 on Top Layer (L1) and C2 on Bottom Layer (L2, rotated 180 deg) near VCC/GND pins 7/8
const p7y = midMap.J1.pads['7'].y;
const p8y = midMap.J1.pads['8'].y;
const powerSideHigh = Math.max(p7y, p8y) > 800;
const capY = powerSideHigh ? 1400 : 200;
await eda.pcb_PrimitiveComponent.modify(midMap.C1.id, {
  layer: 1, x: 480, y: capY, rotation: rHorizRot
});
await eda.pcb_PrimitiveComponent.modify(midMap.C2.id, {
  layer: 2, x: 2320, y: capY, rotation: (rHorizRot + 180) % 360
});

let finalMap = await readAllCompPads();
const r7p1y = finalMap.R7.pads['1'].y;
const r7p2y = finalMap.R7.pads['2'].y;
if ((p5y - p6y) * (r7p1y - r7p2y) < 0) {
  await eda.pcb_PrimitiveComponent.modify(finalMap.R7.id, {
    rotation: (finalMap.R7.rot + 180) % 360
  });
  finalMap = await readAllCompPads();
}

async function routePath(net, layer, width, pts) {
  for (let i = 0; i < pts.length - 1; i++) {
    const [x1, y1] = pts[i];
    const [x2, y2] = pts[i + 1];
    if (Math.hypot(x2 - x1, y2 - y1) < 1e-4) continue;
    const ln = await eda.pcb_PrimitiveLine.create(net, layer, x1, y1, x2, y2, width, false);
    if (!ln) throw new Error('Line create failed for ' + net);
  }
}

function path45X(x0, y0, x1, y1, xStartSlope) {
  const dy = y1 - y0;
  const ady = Math.abs(dy);
  if (ady < 1e-4) return [[x0, y0], [x1, y1]];
  const dir = x1 >= x0 ? 1 : -1;
  const xs = xStartSlope;
  const xe = xs + dir * ady;
  const pts = [[x0, y0]];
  if (Math.abs(xs - x0) > 1e-4) pts.push([xs, y0]);
  pts.push([xe, y1]);
  if (Math.abs(x1 - xe) > 1e-4) pts.push([x1, y1]);
  return pts;
}

// 4. Route short TX_* nets (J1.1..6 -> R1..R6.1) on Top Layer (L1), width 8 mil
for (const [net, jPin, rRef] of [
  ['TX_D0', '1', 'R1'], ['TX_D1', '2', 'R2'], ['TX_D2', '3', 'R3'],
  ['TX_D3', '4', 'R4'], ['TX_DP', '5', 'R5'], ['TX_DN', '6', 'R6']
]) {
  const pa = finalMap.J1.pads[jPin];
  const pb = finalMap[rRef].pads['1'];
  await routePath(net, 1, 8, path45X(pa.x, pa.y, pb.x, pb.y, pa.x + 80));
}

// Determine pin ordering along Y
const yDir = finalMap.J1.pads['2'].y > finalMap.J1.pads['1'].y ? 1 : -1;

// 5. Route Equal-Length Bus HS_DATA_BUS (BUS_D0..BUS_D3), width 6 mil
const pR1 = finalMap.R1.pads['2'], pJ1 = finalMap.J2.pads['1'];
const pR2 = finalMap.R2.pads['2'], pJ2 = finalMap.J2.pads['2'];
const pR3 = finalMap.R3.pads['2'], pJ3 = finalMap.J2.pads['3'];
const pR4 = finalMap.R4.pads['2'], pJ4 = finalMap.J2.pads['4'];

const laneD0_y = yDir > 0 ? 170 : 1430;
const laneD1_y = yDir > 0 ? 400 : 1200;
const laneD2_y = yDir > 0 ? 600 : 1000;

async function routeCorridor(net, layer, width, pStart, pEnd, corrY, xFanLeft, xFanRight) {
  const dyL = Math.abs(corrY - pStart.y);
  const dyR = Math.abs(pEnd.y - corrY);
  const pts = [
    [pStart.x, pStart.y],
    [xFanLeft, pStart.y],
    [xFanLeft + dyL, corrY],
    [xFanRight - dyR, corrY],
    [xFanRight, pEnd.y],
    [pEnd.x, pEnd.y]
  ];
  await routePath(net, layer, width, pts);
}

// BUS_D0: longest reference net (~2240 mil)
await routeCorridor('BUS_D0', 1, 6, pR1, pJ1, laneD0_y, 640, 2420);
// BUS_D1: medium corridor
await routeCorridor('BUS_D1', 1, 6, pR2, pJ2, laneD1_y, 640, 2420);
// BUS_D2: straighter L1 corridor
await routeCorridor('BUS_D2', 1, 6, pR3, pJ3, laneD2_y, 640, 2420);

// BUS_D3: Multi-layer stripline route on Inner2 (L16) via 2 real through-hole vias!
const via1X = 680, via1Y = pR4.y;
const via2X = 2400, via2Y = pJ4.y;
await routePath('BUS_D3', 1, 6, [[pR4.x, pR4.y], [via1X, via1Y]]);
await eda.pcb_PrimitiveVia.create('BUS_D3', via1X, via1Y, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);
await routePath('BUS_D3', 16, 6, [[via1X, via1Y], [via2X, via2Y]]);
await eda.pcb_PrimitiveVia.create('BUS_D3', via2X, via2Y, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);
await routePath('BUS_D3', 1, 6, [[via2X, via2Y], [pJ4.x, pJ4.y]]);

// 6. Route Coupled Differential Pair HS_DIFF_PAIR (DIFF_P, DIFF_N) on L1, width 6 mil, 14 mil pitch (8 mil gap)
const pR5 = finalMap.R5.pads['2'], pR7_1 = finalMap.R7.pads['1'], pJ5 = finalMap.J2.pads['5'];
const pR6 = finalMap.R6.pads['2'], pR7_2 = finalMap.R7.pads['2'], pJ6 = finalMap.J2.pads['6'];
const diffMidY = 0.5 * (pR5.y + pR6.y);
const diffSign = pR5.y < pR6.y ? -1 : 1; // points toward DIFF_P
const dpTrunkY = diffMidY + diffSign * 7;
const dnTrunkY = diffMidY - diffSign * 7;
const jogDy = diffSign * 50; // 45-deg trapezoid bump adds ~41.4 mil to DIFF_P

const xJoin = 720;
const dyP_in = Math.abs(dpTrunkY - pR5.y);
const dyN_in = Math.abs(dnTrunkY - pR6.y);
const dyP_out = Math.abs(pR7_1.y - dpTrunkY);
const dyN_out = Math.abs(pR7_2.y - dnTrunkY);

await routePath('DIFF_P', 1, 6, [
  [pR5.x, pR5.y],
  [xJoin, pR5.y],
  [xJoin + dyP_in, dpTrunkY],
  [840, dpTrunkY],
  [890, dpTrunkY + jogDy],
  [990, dpTrunkY + jogDy],
  [1040, dpTrunkY],
  [2220 - dyP_out, dpTrunkY],
  [2220, pR7_1.y],
  [pR7_1.x, pR7_1.y],
  [pR7_1.x + 80, pR7_1.y],
  [pR7_1.x + 80 + Math.abs(pJ5.y - pR7_1.y), pJ5.y],
  [pJ5.x, pJ5.y]
]);

await routePath('DIFF_N', 1, 6, [
  [pR6.x, pR6.y],
  [xJoin, pR6.y],
  [xJoin + dyN_in, dnTrunkY],
  [2220 - dyN_out, dnTrunkY],
  [2220, pR7_2.y],
  [pR7_2.x, pR7_2.y],
  [pR7_2.x + 80, pR7_2.y],
  [pR7_2.x + 80 + Math.abs(pJ6.y - pR7_2.y), pJ6.y],
  [pJ6.x, pJ6.y]
]);

// 7. Route Power & Ground cleanly:
const pC1_vcc = finalMap.C1.pads['1'], pC1_gnd = finalMap.C1.pads['2'];
const pC2_vcc = finalMap.C2.pads['1'], pC2_gnd = finalMap.C2.pads['2'];
const pJ1_vcc = finalMap.J1.pads['7'], pJ2_vcc = finalMap.J2.pads['7'];

// Connect C1.2 (L1) & C2.2 (L2) to Inner1 (L15) solid GND plane via vias
const gndVia1X = pC1_gnd.x + 60, gndVia1Y = pC1_gnd.y;
await routePath('GND', 1, 16, [[pC1_gnd.x, pC1_gnd.y], [gndVia1X, gndVia1Y]]);
await eda.pcb_PrimitiveVia.create('GND', gndVia1X, gndVia1Y, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);

const gndVia2X = pC2_gnd.x - 60, gndVia2Y = pC2_gnd.y;
await routePath('GND', 2, 16, [[pC2_gnd.x, pC2_gnd.y], [gndVia2X, gndVia2Y]]);
await eda.pcb_PrimitiveVia.create('GND', gndVia2X, gndVia2Y, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);

// Return stitching vias near BUS_D3 layer-transition vias (clear of BUS_D2 & DIFF_P!)
await eda.pcb_PrimitiveVia.create('GND', via1X - 45, via1Y + yDir * 45, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);
await eda.pcb_PrimitiveVia.create('GND', via2X + 45, via2Y + yDir * 45, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);

// Solid GND reference plane on Inner1 (L15)
const gndPoly = eda.pcb_MathPolygon.createPolygon([40, 40, 'L', 2760, 40, 2760, 1560, 40, 1560, 40, 40]);
await eda.pcb_PrimitivePour.create('GND', 15, gndPoly, 'solid', false, 'GND_INNER1', 0, 10, false);

// VCC routed on Bottom Layer (L2)
const vccVia1X = pC1_vcc.x - 60, vccVia1Y = pC1_vcc.y;
await routePath('VCC', 1, 16, [[pC1_vcc.x, pC1_vcc.y], [vccVia1X, vccVia1Y]]);
await eda.pcb_PrimitiveVia.create('VCC', vccVia1X, vccVia1Y, 12, 24, EPCB_PrimitiveViaType.VIA, null, null, false);

const vccBusY = powerSideHigh ? 1510 : 90;
await routePath('VCC', 2, 16, [
  [pJ1_vcc.x, pJ1_vcc.y],
  [pJ1_vcc.x + 80, pJ1_vcc.y],
  [pJ1_vcc.x + 80, vccVia1Y],
  [vccVia1X, vccVia1Y],
  [vccVia1X, vccBusY],
  [pC2_vcc.x, vccBusY],
  [pC2_vcc.x, pC2_vcc.y],
  [pJ2_vcc.x - 80, pC2_vcc.y],
  [pJ2_vcc.x - 80, pJ2_vcc.y],
  [pJ2_vcc.x, pJ2_vcc.y]
]);

await eda.pcb_PrimitivePour.rebuildAllCopperRegions();

// 8. Register official JLCEDA Pro Differential Pair & Equal-Length Net Group rules
// Note: pass color=null so JLCEDA preserves full-opacity copper colors (passing alpha=1 writes #rrggbb01 = 0.4% alpha!)
const dpCreated = await eda.pcb_Drc.createDifferentialPair('HS_DIFF_PAIR', 'DIFF_P', 'DIFF_N');
const eqCreated = await eda.pcb_Drc.createEqualLengthNetGroup(
  'HS_DATA_BUS',
  ['BUS_D0', 'BUS_D1', 'BUS_D2', 'BUS_D3'],
  null
);

await eda.pcb_Document.save();
return { tabId, set4, stackup, dpCreated, eqCreated, finalPads: finalMap };
"""


JS_STEP4_DRC_AND_SHOT = r"""
const a = __CLI__.args;
const nativeLengths = {};
for (const n of ['BUS_D0', 'BUS_D1', 'BUS_D2', 'BUS_D3', 'DIFF_P', 'DIFF_N']) {
  nativeLengths[n] = await eda.pcb_Net.getNetLength(n);
}
const drcPassed = await eda.pcb_Drc.check(true, false, false);
const drcDetail = await eda.pcb_Drc.checkDetailed({ includeGroups: true });

await eda.pcb_Layer.selectLayer(1);
await eda.pcb_Document.zoomToBoardOutline();
await new Promise((res) => eda.sys_Timer.setTimeoutTimer('paint-settle', 1500, res));
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(a.tabId);
let pngB64 = '';
if (blob) {
  pngB64 = await new Promise((resolve) => {
    const fr = new FileReader();
    fr.onload = () => resolve(String(fr.result).split(',')[1] || '');
    fr.readAsDataURL(blob);
  });
}
return {
  nativeLengths,
  drcPassed,
  drcDetail,
  pngSize: blob ? blob.size : 0,
  pngB64
};
"""


def locate_created_project_dir(projects_paths: list[str], project_name: str, friendly_name: str) -> Path:
    """Locate the generated `.eprj3` project folder on disk under JLCEDA's project roots."""
    for root_str in projects_paths:
        root = Path(root_str)
        if not root.is_dir():
            continue
        for cand_name in (friendly_name, project_name):
            cand = root / cand_name
            if cand.is_dir() and list(cand.glob("*.eprj3")):
                return cand
        for eprj in root.rglob("*.eprj3"):
            if eprj.parent.name in (friendly_name, project_name) or project_name in eprj.name:
                return eprj.parent
    raise FileNotFoundError(
        f"Could not locate created .eprj3 folder for {friendly_name}/{project_name} under {projects_paths}"
    )


def build_demo(
    lceda_bin: Path = DEFAULT_LCEDA_BIN,
    target_dir: Path = TARGET_PROJECT_DIR,
    outputs_dir: Path = OUTPUTS_DIR,
    keep_source_copy: bool = False,
) -> dict[str, Any]:
    """Run full JLCEDA Pro build pipeline and export project to `target_dir`."""
    outputs_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    friendly_name = f"TraceTune_HS_Demo_{ts}"
    project_name = f"tracetune-hs-demo-{ts}"

    open_resp = run_lceda(lceda_bin, ["open", "--headless", "true"], timeout_s=90)
    if not open_resp.get("ok"):
        raise RuntimeError(f"Failed to open JLCEDA Pro session: {open_resp}")
    session_id = str(open_resp["value"]["sessionId"])
    src_proj_dir: Path | None = None

    try:
        t0 = time.perf_counter()
        print(f"[1/6] Creating genuine .eprj3 project ({friendly_name}) in session {session_id}...")
        step1 = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP1_CREATE_PROJECT,
            args_obj={"friendlyName": friendly_name, "projectName": project_name},
            timeout_ms=60000,
        )
        print(
            f"      Done in {time.perf_counter()-t0:.1f}s: Board={step1['boardName']}, "
            f"Sch={step1['schematicName']}/{step1['pageName']}, PCB={step1['pcbName']}"
        )

        t0 = time.perf_counter()
        print("[2/6] Placing 11 real LCSC devices in schematic & reading pin geometries...")
        placed = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP2A_PLACE_SCH,
            args_obj={
                "projectId": step1["uuid"],
                "schematicName": step1["schematicName"],
                "pageName": step1["pageName"],
                "sysLib": SYS_LIB_UUID,
            },
            timeout_ms=90000,
        )
        print(f"      Placed {len(placed)} real devices in {time.perf_counter()-t0:.1f}s")

        t0 = time.perf_counter()
        print("[3/6] Wiring schematic pins & attaching net labels / power flags...")
        step2b = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP2B_WIRE_SCH,
            args_obj={
                "projectId": step1["uuid"],
                "schematicName": step1["schematicName"],
                "pageName": step1["pageName"],
                "placed": placed,
            },
            timeout_ms=60000,
        )
        print(f"      Added {step2b['wireCount']} wires & persisted in {time.perf_counter()-t0:.1f}s")

        t0 = time.perf_counter()
        print("[4/6] Activating schematic tab, saving & running native Schematic DRC...")
        step2c = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP2C_SCH_DRC,
            args_obj={"pageUuid": step1["pageUuid"]},
            timeout_ms=60000,
        )
        print(
            f"      Done in {time.perf_counter()-t0:.1f}s: docReady={step2c['docReady']}, "
            f"SCH_DRC_passed={step2c['drcPassed']} (violations={step2c['drcViolationCount']})"
        )
        if not step2c["drcPassed"]:
            print("      SCH DRC details:", json.dumps(step2c["drcViolations"], ensure_ascii=False, indent=2))

        t0 = time.perf_counter()
        print("[5/6] Building 4-layer PCB (importChanges + placement + HS bus + diff pair + vias + GND plane)...")
        step3 = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP3_BUILD_PCB,
            args_obj={"pcbUuid": step1["pcbUuid"]},
            timeout_ms=120000,
        )
        print(
            f"      Done in {time.perf_counter()-t0:.1f}s: 4-layer={step3['set4']}, "
            f"DiffPair={step3['dpCreated']}, EqGroup={step3['eqCreated']}"
        )

        t0 = time.perf_counter()
        print("[6/6] Running native PCB DRC, querying native net lengths & capturing BEFORE PNG...")
        step4 = invoke_js(
            lceda_bin,
            session_id,
            JS_STEP4_DRC_AND_SHOT,
            args_obj={"tabId": step3["tabId"]},
            timeout_ms=60000,
        )
        png_b64 = step4.pop("pngB64", "")
        if png_b64:
            before_png = outputs_dir / "before_jlc_render.png"
            before_png.write_bytes(base64.b64decode(png_b64))
            print(f"      Saved BEFORE PNG -> {before_png} ({before_png.stat().st_size} bytes)")
        print(
            f"      Done in {time.perf_counter()-t0:.1f}s: PCB_DRC_passed={step4['drcPassed']}, "
            f"nativeLengths={json.dumps(step4['nativeLengths'])}"
        )
        if not step4["drcPassed"]:
            print("      PCB DRC detail:", json.dumps(step4["drcDetail"], ensure_ascii=False)[:2500])

        src_proj_dir = locate_created_project_dir(step1["projectsPaths"], project_name, friendly_name)
    finally:
        close_resp = run_lceda(lceda_bin, ["session", "close", "--session", session_id, "--destroy"])
        print(f"      Session closed: {close_resp.get('ok')}")

    # Copy full genuine .eprj3 folder to examples/case5_real_eprj3/
    if target_dir.exists():
        shutil.rmtree(target_dir)
    shutil.copytree(src_proj_dir, target_dir)

    eprj_files = sorted(target_dir.glob("*.eprj3"))
    epcb_files = sorted((target_dir / "pcb").glob("*.epcb2"))
    esch_files = sorted((target_dir / "sch").rglob("*.esch2"))

    validations: dict[str, Any] = {}
    for fp in [*esch_files, *epcb_files]:
        val = run_lceda(lceda_bin, ["format", "validate", "--file", str(fp.resolve())])
        validations[fp.name] = val.get("value")
        print(
            f"      format validate {fp.name}: ok={val.get('value', {}).get('ok')} "
            f"summary={val.get('value', {}).get('summary')}"
        )

    if src_proj_dir and src_proj_dir.exists() and not keep_source_copy:
        shutil.rmtree(src_proj_dir, ignore_errors=True)

    summary = {
        "target_dir": str(target_dir),
        "eprj3_files": [str(p) for p in eprj_files],
        "esch2_files": [str(p) for p in esch_files],
        "epcb2_files": [str(p) for p in epcb_files],
        "sch_drc_passed": step2c["drcPassed"],
        "sch_drc_violations": step2c["drcViolations"],
        "pcb_drc_passed": step4["drcPassed"],
        "pcb_drc_detail": step4["drcDetail"],
        "stackup": step3["stackup"],
        "native_lengths": step4["nativeLengths"],
        "final_pads": step3["finalPads"],
        "format_validations": validations,
    }
    meta_path = outputs_dir / "build_summary.json"
    meta_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved build summary -> {meta_path}")
    return summary


JS_LIVE_VERIFY_EPRJ3 = r"""
let info = null;
for (let k = 0; k < 24; k++) {
  info = await eda.dmt_Project.getCurrentProjectInfo();
  if (info && info.uuid && info.data && info.data.length > 0) break;
  await new Promise((res) => eda.sys_Timer.setTimeoutTimer('w-proj-' + k, 500, res));
}
if (!info || !info.uuid || !info.data || info.data.length === 0) {
  return { loaded: false, reason: 'Project info not ready after 12s' };
}
const board = info.data.find((b) => b?.pcb?.name === 'PCB1') || info.data[0];
const pcbUuid = board?.pcb?.uuid;
if (!pcbUuid) return { loaded: false, reason: 'No PCB document found' };

const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
await eda.dmt_EditorControl.activateDocument(tabId);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000);
await eda.pcb_Layer.selectLayer(1);
await eda.pcb_Document.zoomToBoardOutline();
await new Promise((res) => eda.sys_Timer.setTimeoutTimer('paint-settle', 1500, res));

const drcPassed = await eda.pcb_Drc.check(true, false, false);
const drcDetail = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
const nativeLengths = {};
for (const n of ['BUS_D0', 'BUS_D1', 'BUS_D2', 'BUS_D3', 'DIFF_P', 'DIFF_N']) {
  nativeLengths[n] = await eda.pcb_Net.getNetLength(n);
}

let pngB64 = '';
let pngSize = 0;
if (__CLI__.args && __CLI__.args.capturePng) {
  const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
  if (blob) {
    pngSize = blob.size;
    pngB64 = await new Promise((resolve) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(',')[1] || '');
      fr.readAsDataURL(blob);
    });
  }
}

return {
  loaded: true,
  ready,
  pcbName: board.pcb.name,
  drcPassed,
  totalCount: drcDetail?.totalCount ?? null,
  violations: drcDetail?.violations ?? [],
  groups: drcDetail?.groups ?? [],
  nativeLengths,
  pngSize,
  pngB64,
};
"""


def verify_eprj3_live_session(
    project_dir: Path,
    lceda_bin: Path = DEFAULT_LCEDA_BIN,
    screenshot_out: Path | None = None,
) -> dict[str, Any]:
    """Open an `.eprj3` folder project in headless JLCEDA Pro, run native DRC + net lengths, and close cleanly."""
    manifests = sorted(project_dir.glob("*.eprj3"))
    if not manifests:
        raise FileNotFoundError(f"No .eprj3 manifest found in {project_dir}")
    manifest = manifests[0]

    open_resp = run_lceda(
        lceda_bin,
        ["open", "--path", str(manifest.resolve()), "--headless", "true"],
        timeout_s=90,
    )
    if not open_resp.get("ok"):
        raise RuntimeError(f"Failed to open {manifest}: {open_resp}")
    session_id = str(open_resp["value"]["sessionId"])
    try:
        val = invoke_js(
            lceda_bin,
            session_id,
            JS_LIVE_VERIFY_EPRJ3,
            args_obj={"capturePng": screenshot_out is not None},
            timeout_ms=60000,
        )
        png_b64 = val.pop("pngB64", "") if isinstance(val, dict) else ""
        if screenshot_out is not None and png_b64:
            screenshot_out.parent.mkdir(parents=True, exist_ok=True)
            screenshot_out.write_bytes(base64.b64decode(png_b64))
            val["screenshot_path"] = str(screenshot_out)
        return val
    finally:
        run_lceda(lceda_bin, ["session", "close", "--session", session_id, "--destroy"])


def run_e2e_tune_and_verify(
    project_dir: Path = TARGET_PROJECT_DIR,
    lceda_bin: Path = DEFAULT_LCEDA_BIN,
    outputs_dir: Path = OUTPUTS_DIR,
) -> dict[str, Any]:
    """Run TraceTune against `project_dir`, validate format, and prove live JLCEDA DRC FAIL -> PASS."""
    import sys

    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    from tracetune.analyzer import analyze_board
    from tracetune.codec import find_epcb2_files, load_epcb2
    from tracetune.constraints import run_all_constraint_checks
    from tracetune.diff import compute_semantic_diff
    from tracetune.impedance import audit_board_impedance
    from tracetune.meander import MeanderConfig, tune_equal_length_group

    outputs_dir.mkdir(parents=True, exist_ok=True)
    epcb_path = find_epcb2_files(project_dir, board_name="PCB1")[0]

    before_doc = load_epcb2(epcb_path)
    before_rep = analyze_board(before_doc)
    before_viols = run_all_constraint_checks(before_doc, before_rep)
    before_imp = audit_board_impedance(before_doc)

    tuned_doc = load_epcb2(epcb_path)
    cfg = MeanderConfig(mode="length", target_group_skew_mil=5.0, target_diff_skew_mil=2.0)
    t_bus = tune_equal_length_group(tuned_doc, "HS_DATA_BUS", cfg=cfg)
    t_dp = tune_equal_length_group(tuned_doc, "HS_DIFF_PAIR", cfg=cfg)
    tuned_epcb = outputs_dir / "tuned_PCB1.epcb2"
    tuned_doc.write(tuned_epcb)

    after_doc = load_epcb2(tuned_epcb)
    after_rep = analyze_board(after_doc)
    after_viols = run_all_constraint_checks(after_doc, after_rep)
    diff_rep = compute_semantic_diff(before_doc, after_doc)

    fmt_strict = run_lceda(lceda_bin, ["format", "validate", "--file", str(tuned_epcb.resolve())])
    fmt_lenient = run_lceda(lceda_bin, ["format", "validate", "--file", str(tuned_epcb.resolve()), "--lenient"])

    before_live = verify_eprj3_live_session(
        project_dir,
        lceda_bin=lceda_bin,
        screenshot_out=outputs_dir / "before_jlc_render.png",
    )

    with tempfile.TemporaryDirectory(prefix="tracetune_e2e_tuned_") as td:
        tuned_proj = Path(td) / "case5_real_eprj3_tuned"
        shutil.copytree(project_dir, tuned_proj)
        shutil.copy2(tuned_epcb, tuned_proj / "pcb" / "PCB1.epcb2")
        after_live = verify_eprj3_live_session(
            tuned_proj,
            lceda_bin=lceda_bin,
            screenshot_out=outputs_dir / "after_jlc_render.png",
        )

    report = {
        "project_dir": str(project_dir),
        "epcb2_file": str(epcb_path),
        "tuned_epcb2_file": str(tuned_epcb),
        "tracetune_before": {
            "equal_length_groups": [g.to_dict() for g in before_rep.equal_length_groups],
            "differential_pairs": [d.to_dict() for d in before_rep.differential_pairs],
            "violation_count": len(before_viols),
            "impedance": before_imp,
        },
        "tracetune_tuning": {
            "HS_DATA_BUS": t_bus.to_dict(),
            "HS_DIFF_PAIR": t_dp.to_dict(),
        },
        "tracetune_after": {
            "equal_length_groups": [g.to_dict() for g in after_rep.equal_length_groups],
            "differential_pairs": [d.to_dict() for d in after_rep.differential_pairs],
            "violation_count": len(after_viols),
            "semantic_diff": diff_rep.to_dict(),
        },
        "format_validate": {
            "strict_summary": fmt_strict.get("value", {}).get("summary"),
            "lenient_ok": fmt_lenient.get("value", {}).get("ok"),
            "lenient_summary": fmt_lenient.get("value", {}).get("summary"),
        },
        "live_jlc_before": before_live,
        "live_jlc_after": after_live,
    }
    report_path = outputs_dir / "live_e2e_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved live E2E report -> {report_path}")
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build and/or live-verify genuine JLCEDA Pro .eprj3 demo.")
    parser.add_argument("--verify-only", action="store_true", help="Skip rebuild; run TraceTune + live JLCEDA DRC/render E2E.")
    parser.add_argument("--rebuild-and-verify", action="store_true", help="Rebuild .eprj3 from scratch and run full E2E.")
    cli_args = parser.parse_args()
    if cli_args.verify_only:
        run_e2e_tune_and_verify()
    elif cli_args.rebuild_and_verify:
        build_demo()
        run_e2e_tune_and_verify()
    else:
        build_demo()
