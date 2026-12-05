"""FastAPI application for multi-PDF bank statement parsing and party-wise separation."""

import logging
import os
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from .classifier import group_transactions_by_party
from .exporters import (
    build_all_parties_zip_bytes,
    build_csv_summary_bytes,
    build_excel_workbook_bytes,
    build_party_pdf_bytes,
)
from .parser import parse_pdf_statement
from .security import (
    MAX_BATCH_FILES,
    SecurityHeadersMiddleware,
    generate_batch_token,
    safe_path_join,
    sanitize_filename,
    stream_pdf_upload_to_path,
    verify_optional_access_key,
)
from .storage import (
    BATCH_DATA_DIR,
    create_batch,
    create_job_record,
    get_temp_upload_dir,
    load_batch,
    load_job_record,
    save_batch,
    update_job_record,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("party_statement_api")

limiter = Limiter(key_func=get_remote_address)
# Keep PDF parsing single-worker by default to stay well within Render Free Tier 512MB RAM
pdf_executor = ThreadPoolExecutor(max_workers=int(os.getenv("PDF_WORKERS", "1")))

app = FastAPI(
    title="Party-Wise Bank Statement Separator API",
    version="1.0.0",
    docs_url="/api/docs" if os.getenv("ENABLE_DOCS", "true").lower() == "true" else None,
    redoc_url=None,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Security headers middleware
app.add_middleware(SecurityHeadersMiddleware)

# Strict CORS allow-list (local dev + configured Vercel origin)
raw_origins = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000",
)
allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Batch-Token", "X-Access-Key"],
    expose_headers=["Content-Disposition"],
)


class CustomRuleItem(BaseModel):
    keyword: str = Field(..., min_length=1, max_length=100)
    party_name: str = Field(..., min_length=1, max_length=120)
    category: str = Field(default="CUSTOM", min_length=1, max_length=40)


class UpdateGroupingRequest(BaseModel):
    custom_rules: list[CustomRuleItem] = Field(default_factory=list, max_length=200)
    aliases: dict[str, str] = Field(default_factory=dict)


class MergePartiesRequest(BaseModel):
    source_parties: list[str] = Field(..., min_length=1, max_length=100)
    target_party: str = Field(..., min_length=1, max_length=120)


class PartyPdfRequest(BaseModel):
    party_name: str = Field(..., min_length=1, max_length=200)


def _serialize_batch_response(batch_data: dict[str, Any], include_token: bool = False) -> dict[str, Any]:
    grouped = group_transactions_by_party(
        batch_data["raw_transactions"],
        custom_rules=batch_data.get("custom_rules", []),
        aliases=batch_data.get("aliases", {}),
    )
    # Strip full txn arrays from summary list to keep payload fast; expose via party detail endpoint
    party_summaries = [
        {
            "party_name": p["party_name"],
            "category": p["category"],
            "txn_count": p["txn_count"],
            "total_debit": p["total_debit"],
            "total_credit": p["total_credit"],
            "net_position": p["net_position"],
            "turnover": p["turnover"],
        }
        for p in grouped["parties"]
    ]
    res: dict[str, Any] = {
        "batch_id": batch_data["batch_id"],
        "created_at": batch_data["created_at"],
        "files": batch_data["files"],
        "warnings": batch_data["warnings"],
        "summary": grouped["summary"],
        "parties": party_summaries,
        "custom_rules": batch_data.get("custom_rules", []),
        "aliases": batch_data.get("aliases", {}),
    }
    if include_token:
        res["batch_token"] = batch_data["batch_token"]
    return res


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error while processing request"})


@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


def _process_upload_job(
    job_id: str,
    staged_files: list[tuple[str, Path]],
    tmp_dir: Path,
    existing_batch_id: Optional[str] = None,
    existing_batch_token: Optional[str] = None,
) -> None:
    try:
        metadata_list: list[dict[str, str]] = []
        all_txns: list[dict[str, Any]] = []
        all_warnings: list[str] = []
        total_files = len(staged_files)

        for f_idx, (safe_name, pdf_path) in enumerate(staged_files, 1):
            def on_page(page_num: int, total_pages: int, fname: str = safe_name, idx: int = f_idx) -> None:
                if page_num == 1 or page_num % 3 == 0 or page_num == total_pages:
                    update_job_record(
                        job_id,
                        files_done=idx - 1,
                        current_file=fname,
                        current_page=page_num,
                        total_pages=total_pages,
                        message=f"Extracting {fname} ({idx}/{total_files}) — page {page_num} of {total_pages}",
                    )

            try:
                parsed = parse_pdf_statement(filename=safe_name, pdf_path=pdf_path, progress_cb=on_page)
            except ValueError:
                update_job_record(
                    job_id,
                    status="error",
                    error=f"Could not parse PDF '{safe_name}'. Ensure it is a valid tabular statement.",
                )
                return

            metadata_list.append(parsed["metadata"])
            all_txns.extend(parsed["transactions"])
            all_warnings.extend(parsed["warnings"])

        if not all_txns:
            update_job_record(
                job_id,
                status="error",
                error="No tabular transactions were detected in the uploaded PDF(s). Please check that the PDF contains selectable text tables (not scanned images).",
            )
            return

        if existing_batch_id:
            batch = load_batch(existing_batch_id, existing_batch_token)
            batch["files"].extend(metadata_list)
            batch["raw_transactions"].extend(all_txns)
            batch["warnings"].extend(all_warnings)
            save_batch(batch)
            target_batch_id = batch["batch_id"]
        else:
            batch = create_batch(metadata_list, all_txns, all_warnings)
            target_batch_id = batch["batch_id"]

        update_job_record(
            job_id,
            status="done",
            files_done=total_files,
            batch_id=target_batch_id,
            message=f"Completed {len(all_txns)} transactions",
        )
    except Exception:
        logger.exception("Background PDF job %s failed", job_id)
        update_job_record(job_id, status="error", error="Failed while processing uploaded PDF(s)")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/batches/upload", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("20/minute")
async def upload_statements(
    request: Request,
    files: list[UploadFile] = File(...),
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one PDF statement")
    if len(files) > MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_BATCH_FILES} PDF files per upload")

    stage_id = str(uuid.uuid4())
    tmp_dir = get_temp_upload_dir(stage_id)
    metadata_list: list[dict[str, str]] = []
    all_txns: list[dict[str, Any]] = []
    all_warnings: list[str] = []

    try:
        for idx, upload in enumerate(files):
            dest_path = safe_path_join(tmp_dir, f"{idx}.pdf")
            safe_name = await stream_pdf_upload_to_path(upload, dest_path)
            try:
                parsed = parse_pdf_statement(filename=safe_name, pdf_path=dest_path)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not parse PDF '{safe_name}'. Ensure it is a valid tabular statement.",
                )
            except Exception:
                logger.exception("Unexpected error parsing PDF")
                raise HTTPException(status_code=500, detail=f"Failed while reading '{safe_name}'")

            metadata_list.append(parsed["metadata"])
            all_txns.extend(parsed["transactions"])
            all_warnings.extend(parsed["warnings"])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not all_txns:
        raise HTTPException(
            status_code=422,
            detail="No tabular transactions were detected in the uploaded PDF(s). Please check that the PDF contains selectable text tables (not scanned images).",
        )

    batch = create_batch(metadata_list, all_txns, all_warnings)
    return _serialize_batch_response(batch, include_token=True)


@app.post("/api/batches/upload-async", status_code=202, dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("20/minute")
async def upload_statements_async(
    request: Request,
    files: list[UploadFile] = File(...),
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one PDF statement")
    if len(files) > MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_BATCH_FILES} PDF files per upload")

    job_id = str(uuid.uuid4())
    job_token = generate_batch_token()
    tmp_dir = get_temp_upload_dir(job_id)
    staged: list[tuple[str, Path]] = []

    try:
        for idx, upload in enumerate(files):
            dest_path = safe_path_join(tmp_dir, f"{idx}.pdf")
            safe_name = await stream_pdf_upload_to_path(upload, dest_path)
            staged.append((safe_name, dest_path))
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    create_job_record(job_id, job_token, total_files=len(staged))
    pdf_executor.submit(_process_upload_job, job_id, staged, tmp_dir)
    return {
        "job_id": job_id,
        "job_token": job_token,
        "status": "processing",
        "total_files": len(staged),
    }


@app.post("/api/batches/{batch_id}/append-async", status_code=202, dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("20/minute")
async def append_statements_async(
    request: Request,
    batch_id: str,
    files: list[UploadFile] = File(...),
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one PDF statement")
    if len(batch["files"]) + len(files) > MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Batch cannot exceed {MAX_BATCH_FILES} PDF files")

    job_id = str(uuid.uuid4())
    job_token = generate_batch_token()
    tmp_dir = get_temp_upload_dir(job_id)
    staged: list[tuple[str, Path]] = []

    try:
        for idx, upload in enumerate(files):
            dest_path = safe_path_join(tmp_dir, f"{idx}.pdf")
            safe_name = await stream_pdf_upload_to_path(upload, dest_path)
            staged.append((safe_name, dest_path))
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    create_job_record(job_id, job_token, total_files=len(staged))
    pdf_executor.submit(_process_upload_job, job_id, staged, tmp_dir, batch["batch_id"], batch["batch_token"])
    return {
        "job_id": job_id,
        "job_token": job_token,
        "status": "processing",
        "total_files": len(staged),
    }


@app.get("/api/jobs/{job_id}", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("120/minute")
def get_job_status(
    request: Request,
    job_id: str,
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    job = load_job_record(job_id, x_batch_token)
    res: dict[str, Any] = {
        "job_id": job["job_id"],
        "status": job["status"],
        "total_files": job["total_files"],
        "files_done": job["files_done"],
        "current_file": job["current_file"],
        "current_page": job["current_page"],
        "total_pages": job["total_pages"],
        "message": job["message"],
        "error": job["error"],
    }
    if job["status"] == "done" and job.get("batch_id"):
        batch_file = safe_path_join(BATCH_DATA_DIR, job["batch_id"], "batch.json")
        if batch_file.exists():
            import json as _json

            batch_data = _json.loads(batch_file.read_text(encoding="utf-8"))
            res["batch"] = _serialize_batch_response(batch_data, include_token=True)
    return res


@app.post("/api/batches/{batch_id}/append", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("20/minute")
async def append_statements(
    request: Request,
    batch_id: str,
    files: list[UploadFile] = File(...),
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one PDF statement")
    if len(batch["files"]) + len(files) > MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Batch cannot exceed {MAX_BATCH_FILES} PDF files")

    stage_id = str(uuid.uuid4())
    tmp_dir = get_temp_upload_dir(stage_id)
    try:
        for idx, upload in enumerate(files):
            dest_path = safe_path_join(tmp_dir, f"{idx}.pdf")
            safe_name = await stream_pdf_upload_to_path(upload, dest_path)
            try:
                parsed = parse_pdf_statement(filename=safe_name, pdf_path=dest_path)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Could not parse PDF '{safe_name}'.")
            except Exception:
                logger.exception("Unexpected error appending PDF")
                raise HTTPException(status_code=500, detail=f"Failed while reading '{safe_name}'")

            batch["files"].append(parsed["metadata"])
            batch["raw_transactions"].extend(parsed["transactions"])
            batch["warnings"].extend(parsed["warnings"])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    save_batch(batch)
    return _serialize_batch_response(batch, include_token=False)


@app.get("/api/batches/{batch_id}", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("60/minute")
def get_batch(
    request: Request,
    batch_id: str,
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    return _serialize_batch_response(batch, include_token=False)


@app.get("/api/batches/{batch_id}/party", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("60/minute")
def get_party_transactions(
    request: Request,
    batch_id: str,
    name: str = Query(..., min_length=1, max_length=200),
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=batch.get("aliases", {}),
    )
    match = next((p for p in grouped["parties"] if p["party_name"] == name), None)
    if not match:
        raise HTTPException(status_code=404, detail="Party not found in this batch")
    return match


@app.post("/api/batches/{batch_id}/rules", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("30/minute")
def update_grouping_rules(
    request: Request,
    batch_id: str,
    body: UpdateGroupingRequest,
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    batch["custom_rules"] = [r.model_dump() for r in body.custom_rules]
    batch["aliases"] = {k.strip(): v.strip() for k, v in body.aliases.items() if k.strip() and v.strip()}
    save_batch(batch)
    return _serialize_batch_response(batch, include_token=False)


@app.post("/api/batches/{batch_id}/merge", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("30/minute")
def merge_parties(
    request: Request,
    batch_id: str,
    body: MergePartiesRequest,
    x_batch_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    batch = load_batch(batch_id, x_batch_token)
    aliases: dict[str, str] = dict(batch.get("aliases", {}))
    target = body.target_party.strip()
    sources = {s.strip() for s in body.source_parties if s.strip()}

    # Update existing aliases pointing to any source party so chains flatten cleanly
    for old_k, old_v in list(aliases.items()):
        if old_v in sources:
            aliases[old_k] = target

    # Map original party names from current grouping to target
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=aliases,
    )
    for p in grouped["parties"]:
        if p["party_name"] in sources:
            for tx in p["txns"]:
                aliases[tx["original_party"]] = target

    batch["aliases"] = aliases
    save_batch(batch)
    return _serialize_batch_response(batch, include_token=False)


@app.post("/api/batches/{batch_id}/export/party-pdf", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("30/minute")
def export_single_party_pdf(
    request: Request,
    batch_id: str,
    body: PartyPdfRequest,
    x_batch_token: Optional[str] = Header(default=None),
) -> Response:
    batch = load_batch(batch_id, x_batch_token)
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=batch.get("aliases", {}),
    )
    party_obj = next((p for p in grouped["parties"] if p["party_name"] == body.party_name), None)
    if not party_obj:
        raise HTTPException(status_code=404, detail="Party not found")

    pdf_bytes = build_party_pdf_bytes(party_obj, batch["files"])
    fname = sanitize_filename(f"{party_obj['party_name']}_Statement.pdf", fallback="Party_Statement.pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/batches/{batch_id}/export/zip", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("10/minute")
def export_all_parties_zip(
    request: Request,
    batch_id: str,
    min_txns: int = Query(default=1, ge=1, le=50),
    x_batch_token: Optional[str] = Header(default=None),
) -> Response:
    batch = load_batch(batch_id, x_batch_token)
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=batch.get("aliases", {}),
    )
    zip_bytes = build_all_parties_zip_bytes(grouped["parties"], batch["files"], min_txns=min_txns)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="Party_Wise_PDF_Statements.zip"'},
    )


@app.get("/api/batches/{batch_id}/export/excel", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("15/minute")
def export_excel(
    request: Request,
    batch_id: str,
    x_batch_token: Optional[str] = Header(default=None),
) -> Response:
    batch = load_batch(batch_id, x_batch_token)
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=batch.get("aliases", {}),
    )
    xlsx_bytes = build_excel_workbook_bytes(grouped["parties"], grouped["transactions"], batch["files"])
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Party_Wise_Statements.xlsx"'},
    )


@app.get("/api/batches/{batch_id}/export/csv", dependencies=[Depends(verify_optional_access_key)])
@limiter.limit("30/minute")
def export_csv(
    request: Request,
    batch_id: str,
    x_batch_token: Optional[str] = Header(default=None),
) -> Response:
    batch = load_batch(batch_id, x_batch_token)
    grouped = group_transactions_by_party(
        batch["raw_transactions"],
        custom_rules=batch.get("custom_rules", []),
        aliases=batch.get("aliases", {}),
    )
    csv_bytes = build_csv_summary_bytes(grouped["parties"])
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="Party_Summary_Totals.csv"'},
    )
