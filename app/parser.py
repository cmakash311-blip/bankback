"""Multi-bank Indian bank statement PDF parser using PyMuPDF with pdfplumber fallback."""

from __future__ import annotations

import gc
import io
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pymupdf as fitz
import pdfplumber

DATE_PATTERN = re.compile(
    r"^(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2})$"
)
AMOUNT_PATTERN = re.compile(r"[-+]?\s*(?:Rs\.?|INR|₹)?\s*[\d,]+(?:\.\d{1,2})?", re.IGNORECASE)


def parse_amount(raw: Any) -> float:
    """Parse an Indian/standard formatted currency value into a float."""
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s or s in {"-", "--", "NA", "N/A", "nil", "NIL"}:
        return 0.0
    # Strip currency tokens and whitespace
    s = re.sub(r"(?i)(rs\.?|inr|₹|\bcr\b|\bdr\b)", "", s)
    s = s.replace(",", "").strip()
    if not s or s in {"-", "."}:
        return 0.0
    try:
        return abs(float(s))
    except ValueError:
        return 0.0


def parse_signed_amount(raw: Any) -> tuple[float, str | None]:
    """Return (magnitude, 'DR'|'CR'|None) for single-column amount cells."""
    if raw is None:
        return 0.0, None
    s = str(raw).strip()
    upper = s.upper()
    direction = None
    if re.search(r"\bDR\b", upper) or s.startswith("-"):
        direction = "DR"
    elif re.search(r"\bCR\b", upper) or s.startswith("+"):
        direction = "CR"
    return parse_amount(s), direction


def normalize_date_for_sort(date_str: str) -> str:
    """Convert common Indian statement date strings to YYYY-MM-DD for chronological sorting."""
    s = (date_str or "").strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y", "%d %b %Y", "%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _looks_like_date(val: str) -> bool:
    s = re.sub(r"\s+", " ", (val or "").strip())
    if not s:
        return False
    if DATE_PATTERN.match(s):
        return True
    return bool(re.match(r"^\d{1,2}[-/][A-Za-z]{3}[-/]\d{2,4}$", s))


def _map_headers(cells: list[str]) -> dict[str, int] | None:
    """Detect column indices from a table header row across Indian bank statement formats."""
    normalized = [re.sub(r"\s+", " ", c.replace("\n", " ")).strip().lower() for c in cells]
    joined = " | ".join(normalized)

    # Require at least a date-like column and a description/amount-like column
    has_date_col = any(
        k in joined for k in ["date", "txn dt", "tran dt", "value dt", "posting"]
    )
    has_desc_or_amt = any(
        k in joined
        for k in [
            "particular",
            "description",
            "narration",
            "remark",
            "detail",
            "debit",
            "credit",
            "withdrawal",
            "deposit",
            "amount",
            "balance",
        ]
    )
    if not (has_date_col and has_desc_or_amt):
        return None

    hmap: dict[str, int] = {}
    for idx, txt in enumerate(normalized):
        compact = txt.replace(" ", "").replace(".", "")
        if ("srno" in compact or "slno" in compact or compact in {"sr", "sno", "sl"}) and "sr_no" not in hmap:
            hmap["sr_no"] = idx
        elif ("value" in txt or "val" in txt) and ("date" in txt or "dt" in txt) and "val_date" not in hmap:
            hmap["val_date"] = idx
        elif (
            "transaction" in txt
            or "txn" in txt
            or "tran" in txt
            or "posting" in txt
            or txt in {"date", "dt"}
            or ("date" in txt and "value" not in txt)
        ) and "txn_date" not in hmap:
            hmap["txn_date"] = idx
        elif any(k in txt for k in ["description", "particular", "narration", "remark", "detail"]) and "desc" not in hmap:
            hmap["desc"] = idx
        elif any(k in txt for k in ["cheque", "chq", "ref", "utr", "instrument"]) and "chq_no" not in hmap:
            hmap["chq_no"] = idx
        elif any(k in txt for k in ["debit", "withdrawal", "withdraw", "dr amt"]) or compact in {"dr", "debit(rs)"}:
            if "debit" not in hmap:
                hmap["debit"] = idx
        elif any(k in txt for k in ["credit", "deposit", "cr amt"]) or compact in {"cr", "credit(rs)"}:
            if "credit" not in hmap:
                hmap["credit"] = idx
        elif compact in {"drcr", "dr/cr", "type", "txntype"} and "dr_cr" not in hmap:
            hmap["dr_cr"] = idx
        elif "amount" in txt and "debit" not in hmap and "credit" not in hmap and "amount" not in hmap:
            hmap["amount"] = idx
        elif any(k in txt for k in ["balance", "bal"]) and "balance" not in hmap:
            hmap["balance"] = idx

    if "txn_date" not in hmap and "val_date" in hmap:
        hmap["txn_date"] = hmap["val_date"]

    if "desc" not in hmap and ("debit" not in hmap and "credit" not in hmap and "amount" not in hmap):
        return None
    return hmap


def extract_statement_metadata(first_page_text: str, filename: str) -> dict[str, str]:
    """Best-effort extraction of bank name, account number, IFSC, and holder from page 1."""
    text = first_page_text or ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    joined = "\n".join(lines)

    bank_name = "Bank Statement"
    known_banks = [
        "Bank of Baroda",
        "State Bank of India",
        "HDFC Bank",
        "ICICI Bank",
        "Axis Bank",
        "Kotak Mahindra Bank",
        "Punjab National Bank",
        "Yes Bank",
        "Canara Bank",
        "Union Bank of India",
        "IndusInd Bank",
        "IDFC First Bank",
        "Federal Bank",
        "Indian Bank",
        "Bank of India",
    ]
    for b in known_banks:
        if b.lower() in joined.lower():
            bank_name = b
            break

    ifsc_match = re.search(r"\b([A-Z]{4}0[A-Z0-9]{6})\b", joined)
    ifsc = ifsc_match.group(1) if ifsc_match else ""

    acct_match = re.search(
        r"(?i)(?:account\s*(?:no|number|#)|a/c\s*(?:no|number)?)\s*[:\-]?\s*([X*\d]{6,20})",
        joined,
    )
    account_no = acct_match.group(1) if acct_match else ""

    holder = ""
    holder_match = re.search(
        r"(?i)(?:account\s*holder\s*name|customer\s*name|account\s*name|name)\s*[:\-]\s*([A-Z0-9 &.,()\-]{3,60})",
        joined,
    )
    if holder_match:
        holder = holder_match.group(1).strip()
    elif "SHREEJI INSTRUMENT" in joined.upper():
        holder = "SHREEJI INSTRUMENT"

    period_match = re.search(
        r"(?i)(?:statement\s*period|from)\s*[:\-]?\s*(\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\s*(?:to|-)\s*\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
        joined,
    )
    period = period_match.group(1).strip() if period_match else ""

    return {
        "file_name": filename,
        "bank_name": bank_name,
        "account_holder": holder,
        "account_number": account_no,
        "ifsc": ifsc,
        "period": period,
    }


def _extract_tables_from_page_fitz(page: fitz.Page) -> list[list[list[Any]]]:
    tabs = page.find_tables()
    if not tabs or not tabs.tables:
        return []
    return [t.extract() for t in tabs.tables]


def _extract_tables_from_page_plumber(pdf_bytes: bytes, page_index: int) -> list[list[list[Any]]]:
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        if page_index >= len(pdf.pages):
            return []
        tables = pdf.pages[page_index].extract_tables() or []
        return tables


def _row_to_transaction(
    cells: list[str],
    hmap: dict[str, int],
    filename: str,
    page_num: int,
    auto_seq: int,
) -> dict[str, Any] | None:
    def get_cell(key: str) -> str:
        idx = hmap.get(key)
        if idx is not None and idx < len(cells):
            return cells[idx]
        return ""

    sr_raw = get_cell("sr_no")
    txn_date = get_cell("txn_date").replace("\n", " ").strip()
    val_date = get_cell("val_date").replace("\n", " ").strip() or txn_date
    desc = get_cell("desc").strip()
    chq_no = get_cell("chq_no").replace("\n", " ").strip()
    balance = get_cell("balance").replace("\n", " ").strip()

    has_sr_col = "sr_no" in hmap
    if has_sr_col:
        if not sr_raw.isdigit():
            return None
        sr_no = int(sr_raw)
    else:
        if not _looks_like_date(txn_date):
            return None
        sr_no = auto_seq

    debit = 0.0
    credit = 0.0
    if "debit" in hmap or "credit" in hmap:
        debit = parse_amount(get_cell("debit"))
        credit = parse_amount(get_cell("credit"))
    elif "amount" in hmap:
        amt, sign_dir = parse_signed_amount(get_cell("amount"))
        drcr_cell = get_cell("dr_cr").upper()
        if "CR" in drcr_cell or sign_dir == "CR":
            credit = amt
        elif "DR" in drcr_cell or sign_dir == "DR":
            debit = amt
        else:
            debit = amt

    # Skip summary/opening/closing non-transaction lines if no amounts & no date
    if not txn_date and debit == 0.0 and credit == 0.0:
        return None

    return {
        "source_file": filename,
        "page": page_num,
        "sr_no": sr_no,
        "txn_date": txn_date,
        "sort_date": normalize_date_for_sort(txn_date),
        "val_date": val_date,
        "description": desc,
        "cheque_no": chq_no,
        "debit": round(debit, 2),
        "credit": round(credit, 2),
        "balance": balance,
    }


def parse_pdf_statement(
    pdf_bytes: bytes | None = None,
    filename: str = "statement.pdf",
    pdf_path: Path | str | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Parse all transaction rows and metadata from an uploaded Indian bank statement PDF."""
    try:
        if pdf_path is not None:
            doc = fitz.open(str(pdf_path))
        elif pdf_bytes is not None:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        else:
            raise ValueError("No PDF input provided")
    except Exception as exc:
        raise ValueError(f"Unable to open PDF '{filename}'") from exc

    total_pages = len(doc)
    if total_pages == 0:
        doc.close()
        raise ValueError(f"PDF '{filename}' has 0 pages")

    first_text = doc[0].get_text("text")
    metadata = extract_statement_metadata(first_text, filename)

    transactions: list[dict[str, Any]] = []
    warnings: list[str] = []
    last_hmap: dict[str, int] | None = None
    auto_seq = 1
    plumber_doc = None

    try:
        for p_idx in range(total_pages):
            if progress_cb is not None:
                progress_cb(p_idx + 1, total_pages)
            page = doc[p_idx]
            raw_tables = _extract_tables_from_page_fitz(page)
            if not raw_tables:
                if plumber_doc is None:
                    if pdf_path is not None:
                        plumber_doc = pdfplumber.open(str(pdf_path))
                    elif pdf_bytes is not None:
                        plumber_doc = pdfplumber.open(io.BytesIO(pdf_bytes))
                if plumber_doc is not None and p_idx < len(plumber_doc.pages):
                    p_page = plumber_doc.pages[p_idx]
                    raw_tables = p_page.extract_tables() or []
                    if not raw_tables:
                        raw_tables = (
                            p_page.extract_tables(
                                {
                                    "vertical_strategy": "text",
                                    "horizontal_strategy": "text",
                                    "snap_tolerance": 4,
                                    "join_tolerance": 4,
                                    "intersection_tolerance": 4,
                                }
                            )
                            or []
                        )
                    # Clear pdfplumber per-page cache to keep memory low on 512MB hosts
                    p_page.flush_cache()
            if not raw_tables:
                warnings.append(f"No table detected on page {p_idx + 1} of {filename}")
                continue

            for table in raw_tables:
                current_hmap: dict[str, int] | None = None
                for row in table:
                    cells = [str(c).strip() if c is not None else "" for c in row]
                    if not any(cells):
                        continue

                    detected = _map_headers(cells)
                    if detected:
                        current_hmap = detected
                        last_hmap = detected
                        continue

                    active_hmap = current_hmap or last_hmap
                    if not active_hmap:
                        continue

                    txn = _row_to_transaction(cells, active_hmap, filename, p_idx + 1, auto_seq)
                    if txn is not None:
                        transactions.append(txn)
                        auto_seq += 1
                    elif transactions and "sr_no" not in active_hmap:
                        # Handle multi-line description continuation in banks without Sr No
                        desc_idx = active_hmap.get("desc")
                        if desc_idx is not None and desc_idx < len(cells) and cells[desc_idx]:
                            prev = transactions[-1]
                            if prev["page"] == p_idx + 1 or prev["page"] == p_idx:
                                prev["description"] = f"{prev['description']} {cells[desc_idx]}".strip()

            # Periodically shrink MuPDF internal store to keep RAM low on Render Free Tier
            if (p_idx + 1) % 5 == 0:
                fitz.TOOLS.store_shrink(100)
            if (p_idx + 1) % 20 == 0:
                gc.collect()
    finally:
        if plumber_doc is not None:
            plumber_doc.close()
        doc.close()
        fitz.TOOLS.store_shrink(100)
        gc.collect()

    # Check sequential integrity when source PDF had Sr No
    if transactions and last_hmap and "sr_no" in last_hmap:
        sr_list = [t["sr_no"] for t in transactions]
        expected = set(range(min(sr_list), max(sr_list) + 1))
        missing = sorted(expected - set(sr_list))
        if missing:
            warnings.append(f"{filename}: {len(missing)} missing Sr No(s), e.g. {missing[:10]}")

    metadata["total_pages"] = str(total_pages)
    metadata["transaction_count"] = str(len(transactions))

    return {
        "metadata": metadata,
        "transactions": transactions,
        "warnings": warnings,
    }
