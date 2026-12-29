"""Lossless parser and writer for JLCEDA Pro .epcb2 / .eprj3 record streams.

Official format contract (from prodocs.lceda.cn/docs/cli-for-ai.md):
- Each line is one record: `<header_json>||<body_json>|` terminated with LF (`\\n`).
- Multi-document file: each embedded document starts with a `DOCHEAD` record
  (e.g. SYMBOL, FOOTPRINT, DEVICE, BLOB, PCB).
- Untouched records retain their exact original serialized text so round-trip
  serialization produces zero unintended diffs.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class EpcbRecord:
    """Single line record in an .epcb2 file."""

    type: str
    ticket: int
    id: str
    body: dict[str, Any]
    raw_line: str | None = None
    dirty: bool = False

    def to_line(self) -> str:
        if not self.dirty and self.raw_line is not None:
            return self.raw_line
        hdr: dict[str, Any] = {"type": self.type, "ticket": self.ticket}
        if self.id or self.type.upper() != "DOCHEAD":
            hdr["id"] = self.id
        header = json.dumps(
            hdr,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        payload = json.dumps(
            self.body,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return f"{header}||{payload}|"


@dataclass
class EpcbSection:
    """One embedded document section starting with DOCHEAD."""

    doc_type: str
    uuid: str
    records: list[EpcbRecord] = field(default_factory=list)


@dataclass
class EpcbDocument:
    """Full parsed .epcb2 file with lossless round-trip support."""

    sections: list[EpcbSection] = field(default_factory=list)
    source_path: Path | None = None

    @property
    def pcb_section(self) -> EpcbSection:
        for sec in self.sections:
            if sec.doc_type.upper() == "PCB":
                return sec
        raise ValueError("No PCB document section found in .epcb2 file")

    def existing_ids(self, section: EpcbSection | None = None) -> set[str]:
        sec = section or self.pcb_section
        return {r.id for r in sec.records}

    def next_ticket(self, section: EpcbSection | None = None) -> int:
        sec = section or self.pcb_section
        if not sec.records:
            return 1
        return max(r.ticket for r in sec.records) + 1

    def generate_id(self, section: EpcbSection | None = None) -> str:
        used = self.existing_ids(section)
        while True:
            candidate = secrets.token_hex(8)  # 16-char lowercase hex
            if candidate not in used:
                return candidate

    def iter_pcb_records(self, *types: str) -> list[EpcbRecord]:
        sec = self.pcb_section
        if not types:
            return list(sec.records)
        wanted = {t.upper() for t in types}
        return [r for r in sec.records if r.type.upper() in wanted]

    def replace_pcb_record(self, target_id: str, new_records: list[EpcbRecord]) -> bool:
        """Replace a record in the PCB section with one or more new records."""
        sec = self.pcb_section
        for idx, rec in enumerate(sec.records):
            if rec.id == target_id:
                for nr in new_records:
                    nr.dirty = True
                sec.records[idx : idx + 1] = new_records
                return True
        return False

    def to_text(self) -> str:
        lines: list[str] = []
        for sec in self.sections:
            for rec in sec.records:
                lines.append(rec.to_line())
        return "\n".join(lines) + ("\n" if lines else "")

    def write(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        # Official spec mandates LF line endings (not CRLF).
        with out.open("w", encoding="utf-8", newline="\n") as f:
            f.write(self.to_text())
        return out


def parse_record_line(line: str, line_no: int = 0) -> EpcbRecord:
    """Parse a single `header||payload|` line (compatible with real JLCEDA Pro v4.1+ exports).

    Handles:
    - `DOCHEAD` records omitting `id` in header
    - Empty-payload tombstones (`header|||`)
    - Final line omitting trailing `|`
    """
    stripped = line.rstrip("\r\n")
    content = stripped[:-1] if stripped.endswith("|") else stripped
    sep_idx = content.find("||")
    if sep_idx < 0:
        raise ValueError(f"Line {line_no}: missing '||' separator")
    header_str = content[:sep_idx]
    body_str = content[sep_idx + 2 :]
    try:
        header = json.loads(header_str)
        body = {} if not body_str.strip() else json.loads(body_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Line {line_no}: invalid JSON: {exc}") from exc

    if not isinstance(header, dict) or not isinstance(body, dict):
        raise ValueError(f"Line {line_no}: header and payload must be JSON objects")

    for req in ("type", "ticket"):
        if req not in header:
            raise ValueError(f"Line {line_no}: header missing required key '{req}'")

    return EpcbRecord(
        type=str(header["type"]),
        ticket=int(header["ticket"]),
        id=str(header.get("id", "")),
        body=body,
        raw_line=stripped,
        dirty=False,
    )


def load_epcb2(path: str | Path) -> EpcbDocument:
    """Load an .epcb2 file into an EpcbDocument (UTF-8 BOM-safe)."""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    sections: list[EpcbSection] = []
    current: EpcbSection | None = None

    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        rec = parse_record_line(raw, line_no=line_no)
        if rec.type.upper() == "DOCHEAD":
            doc_type = str(rec.body.get("docType", rec.body.get("type", "UNKNOWN")))
            doc_uuid = str(rec.body.get("uuid", rec.id))
            current = EpcbSection(doc_type=doc_type, uuid=doc_uuid, records=[rec])
            sections.append(current)
        else:
            if current is None:
                current = EpcbSection(doc_type="PCB", uuid="", records=[])
                sections.append(current)
            current.records.append(rec)

    return EpcbDocument(sections=sections, source_path=p)


def find_epcb2_files(
    project_or_file: str | Path,
    board_name: str | None = None,
) -> list[Path]:
    """Locate .epcb2 file(s) from either a direct file path or an .eprj3 folder.

    When `board_name` is provided and multiple `.epcb2` boards exist in a project,
    filters matches by exact filename, stem, or case-insensitive substring.
    """
    p = Path(project_or_file)
    if p.is_file():
        if p.suffix.lower() == ".epcb2":
            return [p]
        if p.suffix.lower() == ".eprj3":
            p = p.parent
    pcb_dir = p / "pcb"
    if pcb_dir.is_dir():
        found = sorted(pcb_dir.glob("*.epcb2"))
    else:
        found = []
    if not found:
        found = sorted(p.rglob("*.epcb2"))
    if board_name and found:
        needle = board_name.strip().lower()
        exact = [f for f in found if f.name.lower() == needle or f.stem.lower() == needle]
        if exact:
            return exact
        partial = [f for f in found if needle in f.name.lower()]
        if partial:
            return partial
    return found
