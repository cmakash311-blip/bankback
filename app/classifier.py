"""Party name & payment channel classification engine with custom rules and merge overrides."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

# Default known business/vendor aliases (case-insensitive substring rules)
DEFAULT_KNOWN_PARTIES: list[tuple[list[str], str, str]] = [
    (["SUNLIGHT"], "SUNLIGHT AIR PRODUCTS LLP", "NEFT"),
    (["DELTA PROCESS"], "DELTA PROCESS CONTROL", "NEFT"),
    (["TECHIN GAUGES", "TECHIN"], "TECHIN GAUGES INDIA PVT LTD", "TRANSFER"),
    (["TEMPSENS"], "TEMPSENS MEASUREMENT AND CONTROL PRIVATE LIMITED", "NEFT"),
    (["MAXTECH"], "MAXTECH TECHNOLOGY", "NEFT"),
    (["DEIKTIS"], "DEIKTIS TECHNOLOGIES PVT LTD", "NEFT"),
    (["ACUTE ENGITECH"], "ACUTE ENGITECH", "NEFT"),
    (["ALIF ENGINEERING"], "ALIF ENGINEERING INSTRUMENTS", "NEFT"),
    (["SHREE HARI METAL"], "SHREE HARI METAL", "NEFT"),
    (["NICKEL ALLOY"], "NICKEL ALLOY CORPORATION", "NEFT"),
    (["DIGITAL INSTRUMENT"], "DIGITAL INSTRUMENTATION", "NEFT"),
    (["ALTOP INDUSTRIES"], "ALTOP INDUSTRIES LTD", "NEFT"),
    (["PRECISION MASS", "PRECION MASS"], "PRECISION MASS PRODUCTS PVT LTD", "TRANSFER"),
    (["AMBICA PETROLEUM"], "AMBICA PETROLEUM", "PRCR"),
    (["F M INSTRUMENT", "FM INSTRUMENT"], "F M INSTRUMENTS", "NEFT"),
    (["SSP TRADING"], "SSP TRADING", "TRANSFER"),
    (["STAR METAL", "STARMETAL"], "STAR METAL AND ENG", "IMPS"),
    (["ASHUPNEUMATIC", "ASHU PNEUMATIC"], "ASHU PNEUMATICS", "IMPS"),
]

BANK_CHARGE_KEYWORDS = [
    "CHARGES FOR PORD",
    "SMS CHARGES",
    "DCARDFEE",
    "CHARGES FOR :IMPS",
    "CHARGES FOR:",
    "MIN BAL",
    "MINIMUM BALANCE",
    "CHQ RETURN",
    "PENALTY",
    "FOLIO CHARGES",
    "DIFF 000100",
    "DIFF 235752",
    "DIFF 202954",
    "DIFF 133535",
    "DIFF 151421",
    "DIFF 183742",
    "DIFF 204720",
    "DIFF 190331",
]


def _clean_vpa(v: str) -> str:
    return re.sub(r"\s+", "", v).strip("./- ")


def _clean_bank_suffix(party: str) -> str:
    cleaned = re.sub(
        r"-(HDF|UTI|ICIC|SBI|AXI|BARB|KKBK|YESB|PUNB|CNRB|UBIN|IDFB)[A-Z0-9]*$",
        "",
        party,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned if cleaned else party


def classify_transaction(
    desc: str,
    custom_rules: list[dict[str, str]] | None = None,
) -> tuple[str, str]:
    """Return (party_name, category) for a raw bank transaction description."""
    d = (desc or "").replace("\n", " ").strip()
    d_clean = re.sub(r"\s+", " ", d)
    d_upper = d_clean.upper()

    # 1. User-defined rules take highest priority
    if custom_rules:
        for rule in custom_rules:
            kw = (rule.get("keyword") or "").strip().upper()
            target_party = (rule.get("party_name") or "").strip()
            target_cat = (rule.get("category") or "CUSTOM").strip()
            if kw and target_party and kw in d_upper:
                return target_party, target_cat

    # 2. Known business entities / frequent counterparties
    for keywords, party_name, category in DEFAULT_KNOWN_PARTIES:
        if any(k in d_upper for k in keywords):
            return party_name, category

    if "VISHWA" in d_upper and "INSTRUMENT" in d_upper:
        return "VISHWA INSTRUMENTS", "UPI"
    if "COMPETENT" in d_upper and "CALIBR" in d_upper:
        return "COMPETENT CALIBRATION", "IMPS"
    if "DELTA" in d_upper and "INSTRU" in d_upper:
        return "DELTA PROCESS CONTROL", "NEFT"

    # 3. Tax / GST / Statutory
    if any(k in d_upper for k in ["GST", "CGST", "SGST", "IGST", "INCOME TAX", "TDS CHALLAN"]):
        return "GST / TAX PAYMENT", "TAX / GST"

    # 4. Self-account transfers
    if "SHREEJI" in d_upper and ("EBANK" in d_upper or "TRANSFER" in d_upper or "SELF" in d_upper):
        return "SHREEJI INSTRUMENT (SELF DEPOSIT)", "SELF TRANSFER"

    # 5. Bank charges
    if any(k in d_upper for k in BANK_CHARGE_KEYWORDS):
        return "BANK CHARGES & ADJUSTMENTS", "BANK CHARGES"

    # 6. Cash / ATM
    if d_upper.startswith("ATM") or "CASH WDL" in d_upper or "CASH DEPOSIT" in d_upper or d_upper == "TO CASH":
        return "CASH / ATM TRANSACTION", "CASH"

    # 7. Cheque clearing
    if "MICR CLG" in d_upper or "CTS" in d_upper or d_upper.startswith("CLG/"):
        return "CHEQUE CLEARING (CTS)", "CHEQUE"

    # 8. Razorpay / Indiamart / ACH / NACH
    if "RAZORPAY" in d_upper or "CTRAZORPAY" in d_upper:
        if "INDIAMART" in d_upper:
            return "INDIAMART (Razorpay)", "ACH / ECS"
        return "RAZORPAY (ACH)", "ACH / ECS"
    if d_upper.startswith(("ACH", "NACH", "ECS")):
        parts = re.split(r"[/\-]", d_clean)
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip(), "ACH / ECS"
        return d_clean, "ACH / ECS"

    # 9. NEFT (supports NEFT-... and NEFT/...)
    if d_upper.startswith("NEFT"):
        if "-" in d_clean:
            parts = d_clean.split("-")
            if len(parts) >= 3:
                party = "-".join(parts[2:]).strip()
                return _clean_bank_suffix(party), "NEFT"
        parts = d_clean.split("/")
        if len(parts) >= 3:
            return _clean_bank_suffix(parts[2].strip()), "NEFT"
        return d_clean, "NEFT"

    # 10. RTGS
    if d_upper.startswith("RTGS"):
        if "-" in d_clean:
            parts = d_clean.split("-")
            if len(parts) >= 3:
                return _clean_bank_suffix("-".join(parts[2:]).strip()), "RTGS"
        parts = d_clean.split("/")
        if len(parts) >= 3:
            return _clean_bank_suffix(parts[2].strip()), "RTGS"
        return d_clean, "RTGS"

    # 11. IMPS
    if d_upper.startswith("IMPS"):
        parts = re.split(r"[/\-]", d_clean)
        if len(parts) >= 4 and parts[3].strip():
            return parts[3].strip(), "IMPS"
        if len(parts) >= 3 and parts[2].strip():
            return parts[2].strip(), "IMPS"
        return d_clean, "IMPS"

    # 12. PRCR / POS
    if d_upper.startswith(("PRCR", "POS")):
        parts = d_clean.split("/")
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip(), "PRCR"
        return d_clean, "PRCR"

    # 13. EBANK / INB
    if d_upper.startswith(("EBANK", "INB")):
        parts = d_clean.split("/")
        if len(parts) >= 3 and parts[2].strip():
            return parts[2].strip(), "EBANK"
        return d_clean, "EBANK"

    # 14. UPI
    if d_upper.startswith("UPI"):
        parts = d.split("/")
        if len(parts) >= 5:
            vpa = _clean_vpa(parts[4])
            if vpa.upper() in {"", "UPI", "NA"} and len(parts) >= 6:
                vpa = _clean_vpa(parts[5])
            if vpa:
                return vpa, "UPI"
        if len(parts) >= 4:
            vpa = _clean_vpa(parts[3])
            if vpa:
                return vpa, "UPI"
        return "UPI-OTHER", "UPI"

    # 15. Mobile banking
    if d_upper.startswith("MBK"):
        parts = d_clean.split("/")
        if len(parts) >= 4 and parts[3].strip():
            return parts[3].strip(), "MOBILE BANKING"
        return d_clean, "MOBILE BANKING"

    # 16. Generic internal transfers (TO TRANSFER / BY TRANSFER)
    if d_upper.startswith(("TO TRANSFER", "BY TRANSFER")):
        cleaned = re.sub(r"^(TO|BY)\s+TRANSFER[\s\-:/]*", "", d_clean, flags=re.IGNORECASE).strip()
        return (cleaned if cleaned else d_clean), "TRANSFER"

    return (d_clean if d_clean else "UNCLASSIFIED"), "OTHER"


def group_transactions_by_party(
    transactions: list[dict[str, Any]],
    custom_rules: list[dict[str, str]] | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Group transactions into normalized party buckets and compute totals."""
    alias_map = {k.strip(): v.strip() for k, v in (aliases or {}).items() if k.strip() and v.strip()}
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "party_name": "",
            "category": "",
            "categories": set(),
            "txns": [],
            "total_debit": 0.0,
            "total_credit": 0.0,
        }
    )

    enriched_txns: list[dict[str, Any]] = []
    for raw in transactions:
        base_party, category = classify_transaction(raw.get("description", ""), custom_rules=custom_rules)
        final_party = alias_map.get(base_party, base_party)

        dr = float(raw.get("debit") or 0.0)
        cr = float(raw.get("credit") or 0.0)
        clean_desc = re.sub(r"\s+", " ", (raw.get("description") or "").replace("\n", " ")).strip()

        item = {
            "party_name": final_party,
            "original_party": base_party,
            "category": category,
            "source_file": raw.get("source_file", ""),
            "page": raw.get("page", 1),
            "sr_no": raw.get("sr_no", 0),
            "txn_date": raw.get("txn_date", ""),
            "sort_date": raw.get("sort_date", ""),
            "val_date": raw.get("val_date", ""),
            "description": clean_desc,
            "cheque_no": raw.get("cheque_no", ""),
            "debit": round(dr, 2),
            "credit": round(cr, 2),
            "balance": raw.get("balance", ""),
        }
        enriched_txns.append(item)

        b = buckets[final_party]
        b["party_name"] = final_party
        b["categories"].add(category)
        if not b["category"]:
            b["category"] = category
        b["txns"].append(item)
        b["total_debit"] = round(b["total_debit"] + dr, 2)
        b["total_credit"] = round(b["total_credit"] + cr, 2)

    parties_list: list[dict[str, Any]] = []
    for b in buckets.values():
        b["txns"].sort(key=lambda x: (x.get("sort_date", ""), x.get("source_file", ""), x.get("sr_no", 0)))
        cats = sorted(b["categories"])
        parties_list.append(
            {
                "party_name": b["party_name"],
                "category": cats[0] if len(cats) == 1 else ", ".join(cats[:2]),
                "txn_count": len(b["txns"]),
                "total_debit": round(b["total_debit"], 2),
                "total_credit": round(b["total_credit"], 2),
                "net_position": round(b["total_credit"] - b["total_debit"], 2),
                "turnover": round(b["total_debit"] + b["total_credit"], 2),
                "txns": b["txns"],
            }
        )

    parties_list.sort(key=lambda x: x["turnover"], reverse=True)

    grand_debit = round(sum(p["total_debit"] for p in parties_list), 2)
    grand_credit = round(sum(p["total_credit"] for p in parties_list), 2)

    return {
        "parties": parties_list,
        "transactions": enriched_txns,
        "summary": {
            "total_parties": len(parties_list),
            "total_transactions": len(enriched_txns),
            "total_debit": grand_debit,
            "total_credit": grand_credit,
            "net_position": round(grand_credit - grand_debit, 2),
        },
    }
