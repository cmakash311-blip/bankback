"""Deliverable generators: per-party PDF, all-parties ZIP, multi-sheet Excel, and CSV summary."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _safe_pdf_filename(party_name: str, used: set[str], idx: int) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", party_name).strip("_")[:55]
    if not safe:
        safe = f"Party_{idx}"
    base = safe
    counter = 1
    while safe.lower() in used:
        safe = f"{base}_{counter}"
        counter += 1
    used.add(safe.lower())
    return f"{safe}.pdf"


def _safe_sheet_name(party_name: str, used: set[str], idx: int) -> str:
    cleaned = re.sub(r"[\[\]\*\?\/\\\:]", "_", party_name).strip()[:28]
    if not cleaned:
        cleaned = f"Party_{idx}"
    base = cleaned
    counter = 1
    while cleaned.lower() in used:
        suffix = f"_{counter}"
        cleaned = f"{base[: 31 - len(suffix)]}{suffix}"
        counter += 1
    used.add(cleaned.lower())
    return cleaned


def _format_header_subtitle(metadata_list: list[dict[str, str]]) -> str:
    if not metadata_list:
        return "Combined Bank Statement"
    banks = sorted({m.get("bank_name", "") for m in metadata_list if m.get("bank_name")})
    accts = sorted({m.get("account_number", "") for m in metadata_list if m.get("account_number")})
    ifscs = sorted({m.get("ifsc", "") for m in metadata_list if m.get("ifsc")})
    parts = []
    if banks:
        parts.append(" / ".join(banks))
    if accts:
        parts.append(f"Account: {', '.join(accts)}")
    if ifscs:
        parts.append(f"IFSC: {', '.join(ifscs)}")
    parts.append(f"Combined from {len(metadata_list)} PDF(s)")
    return " | ".join(parts)


def _format_header_title(metadata_list: list[dict[str, str]]) -> str:
    holders = sorted({m.get("account_holder", "") for m in metadata_list if m.get("account_holder")})
    if holders:
        return holders[0]
    return "PARTY-WISE BANK STATEMENT"


def build_party_pdf_bytes(party_obj: dict[str, Any], metadata_list: list[dict[str, str]]) -> bytes:
    """Render a clean landscape A4 PDF statement for a single party."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=20,
        bottomMargin=20,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleStyle", parent=styles["Heading1"], fontSize=15, leading=18, textColor=colors.HexColor("#0f172a"), alignment=1
    )
    sub_style = ParagraphStyle(
        "SubStyle", parent=styles["Normal"], fontSize=9, leading=13, textColor=colors.HexColor("#475569"), alignment=1
    )
    party_style = ParagraphStyle(
        "PartyHead", parent=styles["Heading2"], fontSize=12, leading=15, textColor=colors.HexColor("#1e3a8a"), alignment=1
    )
    cell_style = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#1e293b"))
    cell_bold = ParagraphStyle(
        "CellBold", parent=styles["Normal"], fontSize=8, leading=10, fontName="Helvetica-Bold", textColor=colors.HexColor("#0f172a")
    )
    cell_right = ParagraphStyle(
        "CellRight", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#1e293b"), alignment=2
    )
    cell_right_bold = ParagraphStyle(
        "CellRightBold",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        fontName="Helvetica-Bold",
        textColor=colors.HexColor("#0f172a"),
        alignment=2,
    )
    header_style = ParagraphStyle(
        "HeaderStyle", parent=styles["Normal"], fontSize=8, leading=10, fontName="Helvetica-Bold", textColor=colors.white
    )
    header_right = ParagraphStyle(
        "HeaderRight",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        fontName="Helvetica-Bold",
        textColor=colors.white,
        alignment=2,
    )

    pname = party_obj["party_name"]
    cat = party_obj["category"]
    txns = party_obj["txns"]

    elements = [
        Paragraph(f"<b>{escape(_format_header_title(metadata_list))}</b>", title_style),
        Paragraph(escape(_format_header_subtitle(metadata_list)), sub_style),
        Spacer(1, 4),
        Paragraph(f"<b>PARTY STATEMENT: {escape(pname.upper())}</b>", party_style),
        Paragraph(f"Channel / Category: {escape(cat)} | Total: {len(txns)} Transactions", sub_style),
        Spacer(1, 8),
    ]

    table_data = [
        [
            Paragraph("Sr", header_style),
            Paragraph("Txn Date", header_style),
            Paragraph("Val Date", header_style),
            Paragraph("Source PDF / Sr", header_style),
            Paragraph("Description (Original Bank Particulars)", header_style),
            Paragraph("Cheque / Ref", header_style),
            Paragraph("Debit (Rs.)", header_right),
            Paragraph("Credit (Rs.)", header_right),
            Paragraph("Balance", header_right),
        ]
    ]

    tot_dr = sum(t["debit"] for t in txns)
    tot_cr = sum(t["credit"] for t in txns)

    for idx, t in enumerate(txns, 1):
        dr_str = f"{t['debit']:,.2f}" if t["debit"] > 0 else "-"
        cr_str = f"{t['credit']:,.2f}" if t["credit"] > 0 else "-"
        src_label = f"{t.get('source_file', '')[:16]} #{t.get('sr_no', '')}"

        table_data.append(
            [
                Paragraph(str(idx), cell_style),
                Paragraph(escape(str(t.get("txn_date", ""))), cell_style),
                Paragraph(escape(str(t.get("val_date", ""))), cell_style),
                Paragraph(escape(src_label), cell_style),
                Paragraph(escape(str(t.get("description", ""))), cell_style),
                Paragraph(escape(str(t.get("cheque_no") or "-")), cell_style),
                Paragraph(dr_str, cell_right),
                Paragraph(cr_str, cell_right_bold if t["credit"] > 0 else cell_right),
                Paragraph(escape(str(t.get("balance", ""))), cell_right),
            ]
        )

    net_val = tot_cr - tot_dr
    net_str = f"Net: Rs. {abs(net_val):,.2f} {'CR' if net_val >= 0 else 'DR'}"

    table_data.append(
        [
            Paragraph("", cell_bold),
            Paragraph("<b>TOTAL</b>", cell_bold),
            Paragraph("", cell_bold),
            Paragraph("", cell_bold),
            Paragraph(f"<b>Total: {len(txns)} Transactions</b>", cell_bold),
            Paragraph("", cell_bold),
            Paragraph(f"<b>Rs. {tot_dr:,.2f}</b>", cell_right_bold),
            Paragraph(f"<b>Rs. {tot_cr:,.2f}</b>", cell_right_bold),
            Paragraph(f"<b>{net_str}</b>", cell_right_bold),
        ]
    )

    col_widths = [25, 60, 60, 82, 263, 55, 80, 85, 92]
    table_obj = Table(table_data, colWidths=col_widths, repeatRows=1)
    table_obj.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
                ("ALIGN", (0, 0), (-1, -1), "LEFT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fef08a")),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
        )
    )

    elements.append(table_obj)
    doc.build(elements)
    return buf.getvalue()


def build_all_parties_zip_bytes(
    parties: list[dict[str, Any]],
    metadata_list: list[dict[str, str]],
    min_txns: int = 1,
) -> bytes:
    """Create a ZIP archive containing one PDF statement per party."""
    buf = io.BytesIO()
    used_names: set[str] = set()
    filtered = [p for p in parties if p["txn_count"] >= min_txns]

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, p in enumerate(filtered, 1):
            fname = _safe_pdf_filename(p["party_name"], used_names, idx)
            pdf_bytes = build_party_pdf_bytes(p, metadata_list)
            zf.writestr(fname, pdf_bytes)
    return buf.getvalue()


def build_excel_workbook_bytes(
    parties: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    metadata_list: list[dict[str, str]],
    max_individual_sheets: int = 250,
) -> bytes:
    """Generate a multi-sheet Excel workbook with Party Directory, All Transactions, and party tabs."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    navy_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    banner_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    yellow_fill = PatternFill(start_color="FEF08A", end_color="FEF08A", fill_type="solid")

    header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    bold_font = Font(name="Segoe UI", size=11, bold=True)
    regular_font = Font(name="Segoe UI", size=10)
    link_font = Font(name="Segoe UI", size=10, color="1D4ED8", underline="single")

    thin_side = Side(border_style="thin", color="CBD5E1")
    thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    thick_top_double_bottom = Border(
        top=Side(border_style="medium", color="0F172A"),
        bottom=Side(border_style="double", color="0F172A"),
        left=thin_side,
        right=thin_side,
    )

    # 1. Party Directory index sheet
    ws_idx = wb.create_sheet(title="Party Directory")
    ws_idx.merge_cells("A1:H1")
    ws_idx["A1"] = f"{_format_header_title(metadata_list)} — PARTY-WISE DIRECTORY"
    ws_idx["A1"].font = Font(name="Segoe UI", size=14, bold=True, color="FFFFFF")
    ws_idx["A1"].fill = banner_fill
    ws_idx["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws_idx.row_dimensions[1].height = 34

    ws_idx.merge_cells("A2:H2")
    ws_idx["A2"] = _format_header_subtitle(metadata_list)
    ws_idx["A2"].font = Font(name="Segoe UI", size=10, italic=True, color="475569")
    ws_idx["A2"].alignment = Alignment(horizontal="center", vertical="center")
    ws_idx.row_dimensions[2].height = 22

    idx_headers = [
        "Sr",
        "Party / Counterparty Name",
        "Category",
        "Txns",
        "Total Debit (Rs.)",
        "Total Credit (Rs.)",
        "Net (Cr - Dr)",
        "Sheet Link",
    ]
    ws_idx.append(idx_headers)
    ws_idx.row_dimensions[3].height = 24
    for c_i in range(1, 9):
        cell = ws_idx.cell(row=3, column=c_i)
        cell.font = header_font
        cell.fill = navy_fill
        cell.alignment = Alignment(horizontal="center" if c_i in {1, 3, 4, 8} else ("right" if c_i >= 5 else "left"), vertical="center")

    used_sheets = {"party directory", "all transactions"}
    sheet_map: dict[str, str] = {}
    sheet_parties = parties[:max_individual_sheets]
    for idx, p in enumerate(sheet_parties, 1):
        sheet_map[p["party_name"]] = _safe_sheet_name(p["party_name"], used_sheets, idx)

    for idx, p in enumerate(parties, 1):
        r = idx + 3
        ws_idx.cell(row=r, column=1, value=idx).alignment = Alignment(horizontal="center")
        ws_idx.cell(row=r, column=2, value=p["party_name"]).alignment = Alignment(horizontal="left")
        ws_idx.cell(row=r, column=3, value=p["category"]).alignment = Alignment(horizontal="center")
        ws_idx.cell(row=r, column=4, value=p["txn_count"]).alignment = Alignment(horizontal="center")

        c_dr = ws_idx.cell(row=r, column=5, value=p["total_debit"])
        c_dr.number_format = "#,##0.00"
        c_dr.alignment = Alignment(horizontal="right")

        c_cr = ws_idx.cell(row=r, column=6, value=p["total_credit"])
        c_cr.number_format = "#,##0.00"
        c_cr.alignment = Alignment(horizontal="right")

        c_net = ws_idx.cell(row=r, column=7, value=f"=F{r}-E{r}")
        c_net.number_format = "#,##0.00"
        c_net.alignment = Alignment(horizontal="right")

        sname = sheet_map.get(p["party_name"])
        if sname:
            c_lnk = ws_idx.cell(row=r, column=8, value=f'=HYPERLINK("#\'{sname}\'!A1", "Open Statement")')
            c_lnk.font = link_font
        else:
            c_lnk = ws_idx.cell(row=r, column=8, value="-")
            c_lnk.font = regular_font
        c_lnk.alignment = Alignment(horizontal="center")

        for c_i in range(1, 9):
            if c_i != 8 or not sname:
                ws_idx.cell(row=r, column=c_i).font = regular_font
            ws_idx.cell(row=r, column=c_i).border = thin_border

    tot_row = len(parties) + 4
    ws_idx.cell(row=tot_row, column=2, value="GRAND TOTAL").font = bold_font
    ws_idx.cell(row=tot_row, column=4, value=f"=SUM(D4:D{tot_row-1})").font = bold_font
    ws_idx.cell(row=tot_row, column=4).alignment = Alignment(horizontal="center")
    for col_idx, col_let in [(5, "E"), (6, "F"), (7, "G")]:
        c = ws_idx.cell(row=tot_row, column=col_idx, value=f"=SUM({col_let}4:{col_let}{tot_row-1})")
        c.font = bold_font
        c.number_format = "#,##0.00"
        c.alignment = Alignment(horizontal="right")
    for c_i in range(1, 9):
        ws_idx.cell(row=tot_row, column=c_i).border = thick_top_double_bottom
        ws_idx.cell(row=tot_row, column=c_i).fill = yellow_fill
    ws_idx.freeze_panes = "A4"

    for col_num, width in {1: 7, 2: 40, 3: 18, 4: 10, 5: 20, 6: 20, 7: 20, 8: 16}.items():
        ws_idx.column_dimensions[get_column_letter(col_num)].width = width

    # 2. All Transactions master sheet
    ws_all = wb.create_sheet(title="All Transactions")
    all_headers = [
        "Sr",
        "Party Name",
        "Category",
        "Txn Date",
        "Val Date",
        "Source PDF",
        "Stmt Sr",
        "Description",
        "Cheque / Ref",
        "Debit (Rs.)",
        "Credit (Rs.)",
        "Balance",
    ]
    ws_all.append(all_headers)
    for c_i in range(1, 13):
        c = ws_all.cell(row=1, column=c_i)
        c.font = header_font
        c.fill = navy_fill
    for idx, t in enumerate(transactions, 1):
        ws_all.append(
            [
                idx,
                t["party_name"],
                t["category"],
                t["txn_date"],
                t["val_date"],
                t["source_file"],
                t["sr_no"],
                t["description"],
                t["cheque_no"] or "-",
                t["debit"] if t["debit"] > 0 else "",
                t["credit"] if t["credit"] > 0 else "",
                t["balance"],
            ]
        )
    ws_all.freeze_panes = "A2"
    for col_num, width in {1: 7, 2: 34, 3: 16, 4: 14, 5: 14, 6: 24, 7: 10, 8: 55, 9: 15, 10: 16, 11: 16, 12: 18}.items():
        ws_all.column_dimensions[get_column_letter(col_num)].width = width

    # 3. Individual Party Sheets (top N parties to keep Excel fast & clean)
    party_headers = ["Sr", "Txn Date", "Val Date", "Source PDF / Sr", "Description", "Cheque / Ref", "Debit (Rs.)", "Credit (Rs.)", "Balance"]
    for p in sheet_parties:
        sname = sheet_map[p["party_name"]]
        ws_p = wb.create_sheet(title=sname)
        ws_p.merge_cells("A1:I1")
        ws_p["A1"] = f"PARTY STATEMENT: {p['party_name'].upper()}"
        ws_p["A1"].font = Font(name="Segoe UI", size=13, bold=True, color="FFFFFF")
        ws_p["A1"].fill = banner_fill
        ws_p["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws_p.row_dimensions[1].height = 30

        ws_p.merge_cells("A2:G2")
        ws_p["A2"] = f"Category: {p['category']} | Total: {p['txn_count']} Txns"
        ws_p["A2"].font = Font(name="Segoe UI", size=10, italic=True, color="475569")

        ws_p.merge_cells("H2:I2")
        ws_p["H2"] = '=HYPERLINK("#\'Party Directory\'!A1", "Back to Directory")'
        ws_p["H2"].font = link_font
        ws_p["H2"].alignment = Alignment(horizontal="right", vertical="center")

        ws_p.append([])
        ws_p.append(party_headers)
        for c_i in range(1, 10):
            c = ws_p.cell(row=4, column=c_i)
            c.font = header_font
            c.fill = navy_fill

        cur_r = 5
        for idx, tx in enumerate(p["txns"], 1):
            ws_p.cell(row=cur_r, column=1, value=idx).alignment = Alignment(horizontal="center")
            ws_p.cell(row=cur_r, column=2, value=tx["txn_date"]).alignment = Alignment(horizontal="center")
            ws_p.cell(row=cur_r, column=3, value=tx["val_date"]).alignment = Alignment(horizontal="center")
            ws_p.cell(row=cur_r, column=4, value=f"{tx['source_file'][:16]} #{tx['sr_no']}").alignment = Alignment(horizontal="center")
            ws_p.cell(row=cur_r, column=5, value=tx["description"])
            ws_p.cell(row=cur_r, column=6, value=tx["cheque_no"] or "-").alignment = Alignment(horizontal="center")

            c_dr = ws_p.cell(row=cur_r, column=7, value=tx["debit"] if tx["debit"] > 0 else "")
            if tx["debit"] > 0:
                c_dr.number_format = "#,##0.00"
            c_dr.alignment = Alignment(horizontal="right")

            c_cr = ws_p.cell(row=cur_r, column=8, value=tx["credit"] if tx["credit"] > 0 else "")
            if tx["credit"] > 0:
                c_cr.number_format = "#,##0.00"
            c_cr.alignment = Alignment(horizontal="right")

            ws_p.cell(row=cur_r, column=9, value=tx["balance"]).alignment = Alignment(horizontal="right")
            for c_i in range(1, 10):
                ws_p.cell(row=cur_r, column=c_i).font = regular_font
                ws_p.cell(row=cur_r, column=c_i).border = thin_border
            cur_r += 1

        ws_p.cell(row=cur_r, column=2, value="PARTY TOTAL").font = bold_font
        for col_idx, formula in [(7, f"=SUM(G5:G{cur_r-1})"), (8, f"=SUM(H5:H{cur_r-1})"), (9, f"=H{cur_r}-G{cur_r}")]:
            c = ws_p.cell(row=cur_r, column=col_idx, value=formula)
            c.font = bold_font
            c.number_format = "#,##0.00"
            c.alignment = Alignment(horizontal="right")
        for c_i in range(1, 10):
            ws_p.cell(row=cur_r, column=c_i).border = thick_top_double_bottom
            ws_p.cell(row=cur_r, column=c_i).fill = yellow_fill
        ws_p.freeze_panes = "A5"
        for col_num, width in {1: 7, 2: 15, 3: 15, 4: 22, 5: 55, 6: 14, 7: 18, 8: 18, 9: 20}.items():
            ws_p.column_dimensions[get_column_letter(col_num)].width = width

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_csv_summary_bytes(parties: list[dict[str, Any]]) -> bytes:
    """Create UTF-8 CSV summary of all parties with grand totals."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Sr No", "Party Name", "Category", "Txn Count", "Total Debit (Rs)", "Total Credit (Rs)", "Net Position (Cr - Dr)"])
    for idx, p in enumerate(parties, 1):
        writer.writerow(
            [
                idx,
                p["party_name"],
                p["category"],
                p["txn_count"],
                f"{p['total_debit']:.2f}",
                f"{p['total_credit']:.2f}",
                f"{p['net_position']:.2f}",
            ]
        )
    tot_dr = sum(p["total_debit"] for p in parties)
    tot_cr = sum(p["total_credit"] for p in parties)
    tot_cnt = sum(p["txn_count"] for p in parties)
    writer.writerow(["", "GRAND TOTAL", f"{len(parties)} Parties", tot_cnt, f"{tot_dr:.2f}", f"{tot_cr:.2f}", f"{(tot_cr - tot_dr):.2f}"])
    return buf.getvalue().encode("utf-8-sig")
