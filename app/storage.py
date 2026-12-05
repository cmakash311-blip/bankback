"""Isolated JSON batch storage outside any static web root."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .security import generate_batch_token, safe_path_join, verify_batch_token

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "batches"
BATCH_DATA_DIR = Path(os.getenv("BATCH_DATA_DIR", str(DEFAULT_DATA_DIR))).resolve()


def _ensure_dir() -> None:
    BATCH_DATA_DIR.mkdir(parents=True, exist_ok=True)


def validate_batch_id(batch_id: str) -> str:
    if not UUID_RE.match((batch_id or "").strip().lower()):
        raise HTTPException(status_code=400, detail="Invalid batch identifier")
    return batch_id.strip().lower()


def create_batch(
    metadata_list: list[dict[str, str]],
    raw_transactions: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    _ensure_dir()
    batch_id = str(uuid.uuid4())
    batch_token = generate_batch_token()
    batch_dir = safe_path_join(BATCH_DATA_DIR, batch_id)
    batch_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "batch_id": batch_id,
        "batch_token": batch_token,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": metadata_list,
        "warnings": warnings,
        "raw_transactions": raw_transactions,
        "custom_rules": [],
        "aliases": {},
    }
    batch_file = safe_path_join(batch_dir, "batch.json")
    batch_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def load_batch(batch_id: str, provided_token: str | None) -> dict[str, Any]:
    clean_id = validate_batch_id(batch_id)
    batch_file = safe_path_join(BATCH_DATA_DIR, clean_id, "batch.json")
    if not batch_file.exists():
        raise HTTPException(status_code=404, detail="Batch not found")

    data = json.loads(batch_file.read_text(encoding="utf-8"))
    verify_batch_token(data["batch_token"], provided_token)
    return data


def save_batch(batch_data: dict[str, Any]) -> None:
    clean_id = validate_batch_id(batch_data["batch_id"])
    batch_file = safe_path_join(BATCH_DATA_DIR, clean_id, "batch.json")
    batch_file.write_text(json.dumps(batch_data, ensure_ascii=False), encoding="utf-8")


def get_temp_upload_dir(sub_id: str) -> Path:
    clean_id = validate_batch_id(sub_id)
    tmp_dir = safe_path_join(BATCH_DATA_DIR, "_tmp", clean_id)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def create_job_record(job_id: str, job_token: str, total_files: int) -> dict[str, Any]:
    clean_id = validate_batch_id(job_id)
    jobs_dir = safe_path_join(BATCH_DATA_DIR, "_jobs")
    jobs_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "job_id": clean_id,
        "job_token": job_token,
        "status": "processing",
        "total_files": total_files,
        "files_done": 0,
        "current_file": "",
        "current_page": 0,
        "total_pages": 0,
        "message": "Queued for PDF extraction...",
        "batch_id": None,
        "error": None,
    }
    job_file = safe_path_join(jobs_dir, f"{clean_id}.json")
    job_file.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return record


def update_job_record(job_id: str, **updates: Any) -> None:
    clean_id = validate_batch_id(job_id)
    job_file = safe_path_join(BATCH_DATA_DIR, "_jobs", f"{clean_id}.json")
    if not job_file.exists():
        return
    record = json.loads(job_file.read_text(encoding="utf-8"))
    record.update(updates)
    job_file.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def load_job_record(job_id: str, provided_token: str | None) -> dict[str, Any]:
    clean_id = validate_batch_id(job_id)
    job_file = safe_path_join(BATCH_DATA_DIR, "_jobs", f"{clean_id}.json")
    if not job_file.exists():
        raise HTTPException(status_code=404, detail="Job not found")
    record = json.loads(job_file.read_text(encoding="utf-8"))
    verify_batch_token(record["job_token"], provided_token)
    return record
