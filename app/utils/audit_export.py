"""Audit trail files: CSV, Excel and PDF, all built from the same rows and the same manifest.

The manifest says who exported what, with which filters, and carries a fingerprint of the
exported records so a file can be compared with the trail later.
"""
import csv
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping, Optional, Sequence
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from ..services import audit_policies

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# The first ten columns are unchanged from earlier versions; new ones follow.
HEADERS = [
    "ID", "Timestamp", "User", "Action", "Entity Type", "Entity ID", "Status", "Old Value",
    "New Value", "IP Address", "Sequence", "Timestamp (UTC)", "Name", "Role", "Module", "Category",
    "Result", "Reason", "Sensor ID", "Session", "Clock Integrity", "Field Changes", "Error",
    "Time Source", "Record Hash",
]


@dataclass
class Manifest:
    format: str
    exported_by: str
    exported_at: str
    filters: str
    selected_only: bool
    record_count: int
    omitted: int
    fingerprint: str

    def lines(self) -> List[str]:
        lines = [
            "Report: Audit Trail Report",
            f"Export format: {self.format}",
            f"Exported by: {self.exported_by}",
            f"Exported at: {self.exported_at}",
            f"Applied filters: {self.filters}",
            f"Selection: {'Selected rows' if self.selected_only else 'All filtered records'}",
            f"Record count: {self.record_count}",
        ]
        if self.omitted:
            lines.append(f"INCOMPLETE: {self.omitted} older matching records are not in this file")
        lines.append(f"Fingerprint (SHA-256): {self.fingerprint}")
        return lines


def fingerprint(rows: Iterable[Mapping[str, Any]]) -> str:
    """SHA-256 over the id, sealed hash, module and action of each exported record, in order."""
    text = "|".join(f"{r['id']}:{r['record_hash'] or ''}:{r['module'] or ''}:{r['action']}" for r in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _user(row: Mapping[str, Any]) -> Optional[str]:
    return row["performed_by_username"] or row["username"]


def field_changes(change_set: Optional[str]) -> str:
    """`limit: 5 -> 7 | unit: mV -> pH`"""
    try:
        changes = json.loads(change_set) if change_set else []
    except ValueError:
        return ""
    parts = []
    for change in changes:
        unit = f" {change['unit']}" if change.get("unit") else ""
        parts.append(f"{change.get('field')}: {change.get('old') or '-'}{unit} -> "
                     f"{change.get('new') or '-'}{unit}")
    return " | ".join(parts)


def values(row: Mapping[str, Any]) -> list:
    """One record in the order of `HEADERS`."""
    return [
        row["id"], row["timestamp"], _user(row), row["action"], row["entity_type"], row["entity_id"],
        row["status"], row["old_value"], row["new_value"], row["ip_address"],
        audit_policies.sequence_label(row["id"]), row["timestamp_utc"], row["performed_by_name"],
        row["performed_by_role"], row["module"], row["category"], row["result"], row["reason"],
        row["sensor_id"], row["session_id"], row["clock_integrity"], field_changes(row["change_set"]),
        row["error_message"], row["time_source"], row["record_hash"],
    ]


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------
def _csv_cell(value: Any) -> str:
    """Text that a spreadsheet will not run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def build_csv(rows: Sequence[Mapping[str, Any]], manifest: Manifest) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    for line in manifest.lines():
        writer.writerow([_csv_cell(line)])
    writer.writerow([])
    writer.writerow(HEADERS)
    for row in rows:
        writer.writerow([_csv_cell(value) for value in values(row)])
    return ("\ufeff" + output.getvalue()).encode("utf-8")  # BOM so Excel reads UTF-8


# ---------------------------------------------------------------------------
# Excel (a small Office Open XML workbook; needs no extra package)
# ---------------------------------------------------------------------------
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_OOXML = "http://schemas.openxmlformats.org"
_NOT_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_MAX_CELL = 32767  # Excel's limit; a longer cell makes the workbook unreadable

_XLSX_PARTS = {
    "[Content_Types].xml":
        f'{_XML}<Types xmlns="{_OOXML}/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>',
    "_rels/.rels":
        f'{_XML}<Relationships xmlns="{_OOXML}/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{_OOXML}/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>',
    "xl/workbook.xml":
        f'{_XML}<workbook xmlns="{_OOXML}/spreadsheetml/2006/main" xmlns:r="{_OOXML}/officeDocument/2006/relationships">'
        '<sheets><sheet name="Audit Trail" sheetId="1" r:id="rId1"/></sheets></workbook>',
    "xl/_rels/workbook.xml.rels":
        f'{_XML}<Relationships xmlns="{_OOXML}/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{_OOXML}/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_OOXML}/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>',
    # Style 0 is plain, style 1 is the bold column heading.
    "xl/styles.xml":
        f'{_XML}<styleSheet xmlns="{_OOXML}/spreadsheetml/2006/main">'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
        '</styleSheet>',
}


def _column(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _xlsx_row(number: int, cells: Sequence[Any], style: int = 0) -> str:
    # Every cell is inline text, so nothing in the trail can run as a formula.
    parts = []
    for index, value in enumerate(cells):
        if value is None or value == "":
            continue
        text = escape(_NOT_XML.sub("", str(value))[:_MAX_CELL])
        parts.append(f'<c r="{_column(index)}{number}" s="{style}" t="inlineStr">'
                     f'<is><t xml:space="preserve">{text}</t></is></c>')
    return f'<row r="{number}">{"".join(parts)}</row>'


def build_xlsx(rows: Sequence[Mapping[str, Any]], manifest: Manifest) -> bytes:
    lines = manifest.lines()
    heading = len(lines) + 2
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in _XLSX_PARTS.items():
            archive.writestr(name, content)
        with archive.open("xl/worksheets/sheet1.xml", "w") as sheet:
            def write(text: str) -> None:
                sheet.write(text.encode("utf-8"))

            write(f'{_XML}<worksheet xmlns="{_OOXML}/spreadsheetml/2006/main">'
                  f'<sheetFormatPr defaultRowHeight="15"/>'
                  f'<cols><col min="1" max="{len(HEADERS)}" width="20" customWidth="1"/></cols><sheetData>')
            for number, line in enumerate(lines, start=1):
                write(_xlsx_row(number, [line]))
            write(_xlsx_row(heading, HEADERS, style=1))
            for number, row in enumerate(rows, start=heading + 1):
                write(_xlsx_row(number, values(row)))
            write(f'</sheetData><autoFilter ref="A{heading}:{_column(len(HEADERS) - 1)}{heading + len(rows)}"/>'
                  '</worksheet>')
    return output.getvalue()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
_INK, _MUTED = colors.HexColor("#1E293B"), colors.HexColor("#64748B")
_LINE, _BAND, _HEAD = colors.HexColor("#E2E8F0"), colors.HexColor("#F8FAFC"), colors.HexColor("#2563EB")
_RESULT_COLORS = {
    "SUCCESS": colors.HexColor("#15803D"), "FAILED": colors.HexColor("#B91C1C"),
    "REJECTED": colors.HexColor("#B91C1C"), "DENIED": colors.HexColor("#C2410C"),
    "BLOCKED": colors.HexColor("#C2410C"), "WARNING": colors.HexColor("#B45309"),
}
_PAGE_WIDTH, _PAGE_HEIGHT = landscape(A4)
_MARGIN = 36
_ROW_HEIGHT = 22
_TABLE_BOTTOM = 44
_COLUMNS = (("Sequence", 58), ("Date and time", 88), ("Module", 104), ("Action", 122),
            ("Performed by", 98), ("Changes / Reason", 236), ("Result", 64))


def _fit(value: Any, font: str, size: float, width: float) -> str:
    """One line of `value`, shortened with an ellipsis to fit `width`."""
    # The built-in PDF fonts only have Western characters.
    text = " ".join(str(value or "").split()).encode("cp1252", "replace").decode("cp1252")
    if stringWidth(text, font, size) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if stringWidth(text[:middle] + "\u2026", font, size) <= width:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + "\u2026"


def _details(row: Mapping[str, Any]) -> tuple:
    """The two lines of the "Changes / Reason" column."""
    change = field_changes(row["change_set"])
    if not change and (row["old_value"] or row["new_value"]):
        change = f"{row['old_value'] or '-'} -> {row['new_value'] or '-'}"
    second = [f"Reason: {row['reason']}" if row["reason"] else "",
              f"Error: {row['error_message']}" if row["error_message"] else "",
              f"Record: {row['entity_id']}" if row["entity_id"] else "",
              f"Sensor: {row['sensor_id']}" if row["sensor_id"] else ""]
    return change or "-", "; ".join(part for part in second if part)


def build_pdf(rows: Sequence[Mapping[str, Any]], manifest: Manifest) -> bytes:
    """Draws fixed-height rows directly: a table layout of thousands of rows is too slow on a Pi."""
    width = _PAGE_WIDTH - 2 * _MARGIN
    scale = width / sum(weight for _, weight in _COLUMNS)
    widths = [weight * scale for _, weight in _COLUMNS]
    lefts = [_MARGIN + sum(widths[:i]) for i in range(len(widths))]

    output = io.BytesIO()
    pdf = Canvas(output, pagesize=(_PAGE_WIDTH, _PAGE_HEIGHT))
    pdf.setTitle("Audit Trail Report")

    def text(x, y, value, font="Helvetica", size=7.5, color=_INK, room=width):
        pdf.setFillColor(color)
        pdf.setFont(font, size)
        pdf.drawString(x, y, _fit(value, font, size, room))

    def table_head(top: float) -> float:
        pdf.setFillColor(_HEAD)
        pdf.rect(_MARGIN, top - 18, width, 18, stroke=0, fill=1)
        for (label, _), x, room in zip(_COLUMNS, lefts, widths):
            text(x + 4, top - 12, label, "Helvetica-Bold", 7.5, colors.white, room - 8)
        return top - 18

    def first_page() -> float:
        y = _PAGE_HEIGHT - _MARGIN - 14
        text(_MARGIN, y, "Audit Trail Report", "Helvetica-Bold", 18)
        y -= 20
        for line in manifest.lines()[1:]:
            label, _, value = line.partition(": ")
            # The filter list can be long: give it as many lines as it needs, up to three.
            color = _RESULT_COLORS["FAILED"] if label == "INCOMPLETE" else _INK
            text(_MARGIN, y, label, "Helvetica-Bold", 8, _MUTED, 120)
            words, part, printed = value.split(" "), "", 0
            for index, word in enumerate(words):
                candidate = f"{part} {word}".strip()
                if stringWidth(candidate, "Helvetica", 8) > width - 124 and part and printed < 2:
                    text(_MARGIN + 124, y, part, "Helvetica", 8, color, width - 124)
                    y -= 11
                    printed += 1
                    part = word
                else:
                    part = candidate
            text(_MARGIN + 124, y, part, "Helvetica", 8, color, width - 124)
            y -= 12
        return y

    def later_page() -> float:
        y = _PAGE_HEIGHT - _MARGIN - 8
        text(_MARGIN, y, "Audit Trail Report", "Helvetica-Bold", 10)
        text(_MARGIN + 130, y, f"{manifest.exported_at}  -  {manifest.exported_by}", size=8, color=_MUTED)
        return y - 10

    def capacity(top: float) -> int:
        return max(1, int((top - 18 - _TABLE_BOTTOM) // _ROW_HEIGHT))

    top = first_page()
    first_capacity, next_capacity = capacity(top), capacity(_PAGE_HEIGHT - _MARGIN - 18)
    pages = 1 + max(0, -(-(len(rows) - first_capacity) // next_capacity))

    done = 0
    for page in range(1, pages + 1):
        if page > 1:
            top = later_page()
        y = table_head(top)
        for index, row in enumerate(rows[done:done + (first_capacity if page == 1 else next_capacity)]):
            bottom = y - _ROW_HEIGHT
            if index % 2:
                pdf.setFillColor(_BAND)
                pdf.rect(_MARGIN, bottom, width, _ROW_HEIGHT, stroke=0, fill=1)
            pdf.setStrokeColor(_LINE)
            pdf.setLineWidth(0.5)
            pdf.line(_MARGIN, bottom, _MARGIN + width, bottom)
            result = row["result"] or (row["status"] or "").upper()
            cells = ((audit_policies.sequence_label(row["id"]), ""),
                     (str(row["timestamp"] or "")[:19].replace("T", " "), ""),
                     (row["module"] or "-", row["category"] or ""),
                     (row["action"], ""),
                     (_user(row) or "SYSTEM", row["performed_by_role"] or ""),
                     _details(row), (result, ""))
            for column, (first, second) in enumerate(cells):
                x, room = lefts[column] + 4, widths[column] - 8
                bold = column == len(cells) - 1
                text(x, y - (9 if second else 13), first, "Helvetica-Bold" if bold else "Helvetica", 7,
                     _RESULT_COLORS.get(result, _INK) if bold else _INK, room)
                if second:
                    text(x, y - 18, second, size=6.5, color=_MUTED, room=room)
            y = bottom
            done += 1
        if not rows:
            text(_MARGIN + 4, y - 14, "No audit records match the filters.")
        text(_MARGIN, 28, "Long values are shortened here; the CSV and Excel exports hold the full values.",
             size=7, color=_MUTED)
        pdf.setFillColor(_INK)
        pdf.setFont("Helvetica-Bold", 7)
        pdf.drawRightString(_MARGIN + width, 28, f"Page {page} of {pages}")
        pdf.showPage()
    pdf.save()
    return output.getvalue()
