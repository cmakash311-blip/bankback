"""End-to-end API, multi-bank parsing, export, and security tests."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table

from app.main import app

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
client = TestClient(app)


def _make_generic_bank_pdf() -> bytes:
    """Create a synthetic non-BoB bank statement PDF (no Sr No column, Withdrawal/Deposit headers)."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    data = [
        ["Txn Date", "Value Date", "Particulars", "Chq/Ref No", "Withdrawal", "Deposit", "Balance"],
        ["01/04/2025", "01/04/2025", "NEFT/12345/ACME CONTROLS PVT LTD", "UTR001", "12,500.00", "", "87,500.00"],
        ["02/04/2025", "02/04/2025", "UPI/99887766/vendor@okicici/Payment", "UPI002", "", "5,000.00", "92,500.00"],
        ["03/04/2025", "03/04/2025", "IMPS/5566/ACME CONTROLS", "IMP003", "2,500.00", "", "90,000.00"],
    ]
    doc.build([Table(data)])
    return buf.getvalue()


def test_health_and_security_headers() -> None:
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"


def test_upload_validation_and_token_security() -> None:
    # Reject non-PDF extension
    r1 = client.post("/api/batches/upload", files={"files": ("evil.exe", b"MZ1234", "application/octet-stream")})
    assert r1.status_code == 400

    # Reject fake PDF missing magic bytes
    r2 = client.post("/api/batches/upload", files={"files": ("fake.pdf", b"not-a-pdf", "application/pdf")})
    assert r2.status_code == 400

    # Reject path traversal batch id
    r3 = client.get("/api/batches/..%2F..%2Fetc", headers={"X-Batch-Token": "abc"})
    assert r3.status_code in (400, 404)


def test_generic_multi_bank_statement_and_exports() -> None:
    pdf_bytes = _make_generic_bank_pdf()
    res = client.post(
        "/api/batches/upload",
        files=[("files", ("generic_hdfc_style.pdf", pdf_bytes, "application/pdf"))],
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["summary"]["total_transactions"] == 3
    batch_id = payload["batch_id"]
    token = payload["batch_token"]
    headers = {"X-Batch-Token": token}

    # Verify wrong token is rejected
    bad_res = client.get(f"/api/batches/{batch_id}", headers={"X-Batch-Token": "wrong"})
    assert bad_res.status_code == 403

    # Merge ACME CONTROLS into ACME CONTROLS PVT LTD
    merge_res = client.post(
        f"/api/batches/{batch_id}/merge",
        headers=headers,
        json={"source_parties": ["ACME CONTROLS"], "target_party": "ACME CONTROLS PVT LTD"},
    )
    assert merge_res.status_code == 200
    merged = merge_res.json()
    acme = next(p for p in merged["parties"] if p["party_name"] == "ACME CONTROLS PVT LTD")
    assert acme["txn_count"] == 2
    assert acme["total_debit"] == 15000.0

    # Single party PDF export
    pdf_res = client.post(
        f"/api/batches/{batch_id}/export/party-pdf",
        headers=headers,
        json={"party_name": "ACME CONTROLS PVT LTD"},
    )
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b"%PDF-")

    # ZIP export
    zip_res = client.get(f"/api/batches/{batch_id}/export/zip", headers=headers)
    assert zip_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
        assert len(zf.namelist()) == merged["summary"]["total_parties"]

    # Excel export
    xlsx_res = client.get(f"/api/batches/{batch_id}/export/excel", headers=headers)
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    assert "Party Directory" in wb.sheetnames
    assert "All Transactions" in wb.sheetnames

    # CSV export
    csv_res = client.get(f"/api/batches/{batch_id}/export/csv", headers=headers)
    assert csv_res.status_code == 200
    assert "ACME CONTROLS PVT LTD" in csv_res.text


def test_async_upload_job_polling() -> None:
    pdf_bytes = _make_generic_bank_pdf()
    start_res = client.post(
        "/api/batches/upload-async",
        files=[("files", ("async_test.pdf", pdf_bytes, "application/pdf"))],
    )
    assert start_res.status_code == 202, start_res.text
    job = start_res.json()
    assert job["status"] == "processing"

    import time

    final = None
    for _ in range(30):
        poll = client.get(f"/api/jobs/{job['job_id']}", headers={"X-Batch-Token": job["job_token"]})
        assert poll.status_code == 200
        body = poll.json()
        if body["status"] == "done":
            final = body
            break
        assert body["status"] != "error", body.get("error")
        time.sleep(0.1)

    assert final is not None
    assert final["batch"]["summary"]["total_transactions"] == 3


def test_real_bob_statements_multi_upload() -> None:
    pdf_a = WORKSPACE_ROOT / "Account Statement for XXXXXXXXXX0003(2).pdf"
    pdf_b = WORKSPACE_ROOT / "Account Statement for XXXXXXXXXX0003(3).pdf"
    if not (pdf_a.exists() and pdf_b.exists()):
        return

    res = client.post(
        "/api/batches/upload",
        files=[
            ("files", (pdf_a.name, pdf_a.read_bytes(), "application/pdf")),
            ("files", (pdf_b.name, pdf_b.read_bytes(), "application/pdf")),
        ],
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["summary"]["total_transactions"] == 3240
    assert abs(data["summary"]["total_debit"] - 14947570.32) < 0.05
    assert abs(data["summary"]["total_credit"] - 14981588.72) < 0.05
