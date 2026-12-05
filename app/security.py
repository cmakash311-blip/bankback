"""Security utilities, path-boundary guards, and HTTP security middleware."""

import hmac
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from fastapi import Header, HTTPException, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger("party_statement_api")

MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))  # 25 MB per file
MAX_BATCH_FILES = int(os.getenv("MAX_BATCH_FILES", "25"))
PDF_MAGIC = b"%PDF-"


def sanitize_filename(name: str, fallback: str = "file") -> str:
    """Strip directory components and unsafe characters from user-supplied names."""
    base = os.path.basename(name or "")
    cleaned = re.sub(r"[^A-Za-z0-9._\- ]+", "_", base).strip(" ._")
    return cleaned[:100] if cleaned else fallback


def safe_path_join(base_dir: Path, *parts: str) -> Path:
    """Resolve a path inside base_dir and fail closed on traversal attempts."""
    base_resolved = base_dir.resolve()
    candidate = base_resolved.joinpath(*parts).resolve()
    if candidate != base_resolved and not candidate.is_relative_to(base_resolved):
        raise HTTPException(status_code=400, detail="Invalid file path")
    return candidate


def validate_pdf_upload(filename: str, content: bytes) -> str:
    """Validate uploaded file extension, size, and PDF magic header."""
    safe_name = sanitize_filename(filename, fallback="statement.pdf")
    if not safe_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail=f"Only PDF files are allowed: {safe_name}")
    if len(content) == 0:
        raise HTTPException(status_code=400, detail=f"Uploaded file is empty: {safe_name}")
    if len(content) > MAX_PDF_BYTES:
        mb = MAX_PDF_BYTES // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"File '{safe_name}' exceeds {mb} MB limit")
    if not content[:1024].lstrip().startswith(PDF_MAGIC):
        raise HTTPException(status_code=400, detail=f"File '{safe_name}' is not a valid PDF document")
    return safe_name


async def stream_pdf_upload_to_path(upload_file, dest_path: Path) -> str:
    """Stream an UploadFile to disk in chunks while validating extension, size, and magic header."""
    safe_name = sanitize_filename(upload_file.filename or "statement.pdf", fallback="statement.pdf")
    if not safe_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail=f"Only PDF files are allowed: {safe_name}")

    total_bytes = 0
    first_chunk_checked = False
    mb_limit = MAX_PDF_BYTES // (1024 * 1024)

    try:
        with open(dest_path, "wb") as out_f:
            while True:
                chunk = await upload_file.read(512 * 1024)
                if not chunk:
                    break
                if not first_chunk_checked:
                    first_chunk_checked = True
                    if not chunk[:1024].lstrip().startswith(PDF_MAGIC):
                        raise HTTPException(
                            status_code=400,
                            detail=f"File '{safe_name}' is not a valid PDF document",
                        )
                total_bytes += len(chunk)
                if total_bytes > MAX_PDF_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File '{safe_name}' exceeds {mb_limit} MB limit",
                    )
                out_f.write(chunk)
    except Exception:
        if dest_path.exists():
            dest_path.unlink(missing_ok=True)
        raise

    if total_bytes == 0:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Uploaded file is empty: {safe_name}")

    return safe_name


def generate_batch_token() -> str:
    """Generate a 256-bit URL-safe capability token for batch access."""
    return secrets.token_urlsafe(32)


def verify_batch_token(expected_token: str, provided_token: Optional[str]) -> None:
    """Constant-time validation of batch capability token."""
    if not provided_token or not hmac.compare_digest(expected_token, provided_token):
        raise HTTPException(status_code=403, detail="Invalid or missing batch access token")


def verify_optional_access_key(x_access_key: Optional[str] = Header(default=None)) -> None:
    """Enforce APP_ACCESS_KEY when configured for hosted deployments.

    TODO(security): Replace single shared access key with OAuth 2.0 / OIDC + per-user
    RBAC and HttpOnly session cookies before opening to multi-tenant public users.
    """
    configured_key = os.getenv("APP_ACCESS_KEY", "").strip()
    if not configured_key:
        return
    if not x_access_key or not hmac.compare_digest(configured_key, x_access_key):
        raise HTTPException(status_code=401, detail="Unauthorized: invalid access key")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach hardened security headers to every API response."""

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        return response
