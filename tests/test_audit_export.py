"""Audit trail filters, tab counts and the CSV / Excel / PDF / print exports (over HTTP)."""
import asyncio
import csv
import io
import zipfile
from urllib.parse import urlencode
from xml.etree import ElementTree

import aiosqlite
import pytest
from fastapi import FastAPI

from app import deps
from app.api.routes import audit_routes
from app.infrastructure import database as database_module
from app.infrastructure.database import Database
from app.services.audit_service import AuditService
from app.utils import audit_export
from tests.asgi_client import AsgiClient

EVENTS = [
    dict(action="user_created", entity_type="user", entity_id="12", new_value="username=asha"),
    dict(action="calibration_started", entity_type="calibration", entity_id="CAL-1", sensor_id="PH-001",
         new_value="probe_id=PRB-0001; mode=3_point"),
    dict(action="calibration_started", entity_type="calibration", entity_id="CAL-10", sensor_id="PH-002",
         new_value="probe_id=PRB-00010"),
    dict(action="probe_updated", entity_type="probe", entity_id="PRB-0001", old_value="name=Old",
         new_value="name==cmd()", reason="Corrected the probe name"),
    dict(action="login_failed", entity_type="user", entity_id="ghost", status="failed",
         error_message="Bad \x01 <password>"),
]


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "db" / "audit.db"
    asyncio.run(Database(db_path=path).init_database())

    async def seed():
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        for event in EVENTS:
            await AuditService.log_action(db=db, user_id=1, **event)
        await db.commit()
        await db.close()
    asyncio.run(seed())

    async def get_db():
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            yield db
        finally:
            await db.close()

    async def current_user():
        return {"id": 1, "username": "admin", "full_name": "Admin", "role": "admin"}

    app = FastAPI()
    app.include_router(audit_routes.get_router())
    app.dependency_overrides[database_module.get_db] = get_db
    app.dependency_overrides[deps.get_current_user] = current_user
    return AsgiClient(app, headers={"authorization": "Bearer test"})


def _get(client, path, **query):
    return client.get(f"/audit/{path}?{urlencode(query)}")


def _records(client, **query):
    response = _get(client, "all", **query)
    assert response.status_code == 200, response.text
    return {row["entity_id"] for row in response.json()["logs"]}


def _sheet(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.testzip() is None
        for name in archive.namelist():
            ElementTree.fromstring(archive.read(name))  # every part is well-formed
        root = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    space = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    return [["".join(t.text or "" for t in cell.iter(f"{space}t")) for cell in row]
            for row in root.iter(f"{space}row")]


def test_filters_narrow_the_list(client):
    assert _records(client, category="CALIBRATION") == {"CAL-1", "CAL-10"}
    assert _records(client, category="DEVICE,PROBE,MACHINE") == {"PRB-0001"}
    assert _records(client, record_id="cal-1") == {"CAL-1", "CAL-10"}
    assert _records(client, record_id="cal-1", record_exact="true") == {"CAL-1"}
    assert _records(client, sensor_id="PH-001") == {"CAL-1"}
    # The probe's own events and what was done with it, but not PRB-00010.
    assert _records(client, probe_id="PRB-0001") == {"PRB-0001", "CAL-1"}
    assert _records(client, role="nobody") == set()
    # A wildcard is ordinary text.
    assert _records(client, record_id="%") == set()


def test_sequence_filter_and_sort(client):
    ascending = [r["id"] for r in _get(client, "all", sort="sequence_asc").json()["logs"]]
    assert ascending == sorted(ascending)
    descending = [r["id"] for r in _get(client, "all", sort="sequence_desc").json()["logs"]]
    assert descending == ascending[::-1]
    only = _get(client, "all", sequence=ascending[1]).json()
    assert only["total"] == 1 and only["logs"][0]["id"] == ascending[1]
    assert _get(client, "all", sort="id; DROP TABLE users").status_code == 422


def test_tab_counts_ignore_the_chosen_tab(client):
    page = _get(client, "all", category="CALIBRATION").json()
    assert page["total"] == 2
    assert page["category_counts"]["CALIBRATION"] == 2
    assert page["category_counts"]["PROBE"] == 1
    assert _get(client, "all", sensor_id="PH-001").json()["category_counts"] == {"CALIBRATION": 1}


def test_filter_choices(client):
    choices = client.get("/audit/filters").json()
    assert {"PH-001", "PH-002"} <= set(choices["sensors"])
    assert "PRB-0001" in choices["probes"]
    assert choices["users"][0]["id"] == 1
    assert choices["roles"]


def test_csv_has_manifest_full_values_and_no_formulas(client):
    response = _get(client, "export", probe_id="PRB-0001")
    assert response.status_code == 200
    lines = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    head = lines.index(audit_export.HEADERS)
    manifest = [line[0] for line in lines[:head] if line]
    assert "Record count: 2" in manifest
    assert "Applied filters: probe_id=PRB-0001" in manifest
    assert any(line.startswith("Fingerprint (SHA-256): ") for line in manifest)
    assert len(lines) - head - 1 == 2
    assert all(cell[:1] not in "=+-@" for line in lines for cell in line if cell)


def test_xlsx_is_a_readable_workbook(client):
    response = client.get("/audit/export-xlsx")
    assert response.status_code == 200
    assert response.headers["content-type"] == audit_export.XLSX_MEDIA_TYPE
    rows = _sheet(response.content)
    head = rows.index(audit_export.HEADERS)
    assert len(rows) - head - 1 == int(response.headers["x-record-count"]) >= len(EVENTS)
    assert any("Bad  <password>" in cell for row in rows for cell in row)  # control character removed


def test_selected_rows_only(client):
    ids = [r["id"] for r in _get(client, "all").json()["logs"]][:2]
    rows = _sheet(_get(client, "export-xlsx", ids=",".join(map(str, ids))).content)
    assert rows[rows.index(audit_export.HEADERS) + 1:][0][0] == str(ids[0])
    assert ["Selection: Selected rows"] in rows and ["Record count: 2"] in rows
    assert _get(client, "export", ids="1 OR 1=1").status_code == 422
    assert _get(client, "export", ids=",".join(["1"] * 501)).status_code == 422


def test_pdf_and_print_are_recorded_and_say_when_incomplete(client):
    pdf = _get(client, "export-pdf", max_rows=2)
    assert pdf.content.startswith(b"%PDF")
    assert pdf.headers["x-record-count"] == "2" and int(pdf.headers["x-omitted-count"]) >= 3
    assert client.get("/audit/print").content.startswith(b"%PDF")
    actions = {r["action"]: r for r in _get(client, "all").json()["logs"]}
    assert actions["audit_printed"]["category"] == "REPORT_PRINT_EXPORT"
    assert "omitted=" in actions["audit_export_pdf"]["new_value"]
    assert client.get("/audit/verify").json()["valid"] is True


def test_nothing_to_export(client):
    for path in ("export", "export-xlsx", "export-pdf", "print"):
        assert _get(client, path, search="no such thing").status_code == 404


def test_other_roles_are_refused(client):
    for path in ("export", "export-xlsx", "export-pdf", "print"):
        assert client.get(f"/audit/{path}").status_code == 200
    client.app.dependency_overrides[deps.get_current_user] = lambda: {
        "id": 2, "username": "tech", "role": "technician"}
    for path in ("all", "export", "export-xlsx", "export-pdf", "print"):
        assert client.get(f"/audit/{path}").status_code == 403
