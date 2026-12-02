"""English A4 invoice PDF matching the official POSCO Group University form."""

from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from config import Config, POSCO_CI_PATH, STAMP_PATH


def _soft_fonts():
    fonts = Path(r"C:\Windows\Fonts")
    regular = fonts / "calibri.ttf"
    bold = fonts / "calibrib.ttf"
    if regular.exists() and bold.exists():
        pdfmetrics.registerFont(TTFont("SoftSans", str(regular)))
        pdfmetrics.registerFont(TTFont("SoftSans-Bold", str(bold)))
        return "SoftSans", "SoftSans-Bold"
    return "Helvetica", "Helvetica-Bold"


FONT, FONT_BOLD = _soft_fonts()

NAVY = HexColor("#001B4D")
INK = HexColor("#1A2332")
MUTED = HexColor("#7B8594")
RULE = HexColor("#E6E9EE")
BAND = HexColor("#F4F6F8")


def _as_money(value) -> Decimal:
    try:
        raw = value if isinstance(value, Decimal) else Decimal(str(value or 0))
        return raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal("0.00")


def _money(currency: str, value) -> str:
    return f"{currency} {_as_money(value):,.2f}"


def _num(value) -> str:
    return f"{_as_money(value):,.2f}"


def money_fx_amount(amount_krw, rate) -> Decimal:
    if not rate:
        return Decimal("0.00")
    val = _as_money(amount_krw) / Decimal(str(rate))
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _width(text, font, size):
    return pdfmetrics.stringWidth(str(text or ""), font, size)


def _wrap_width(text, font, size, max_w):
    raw = str(text or "").replace("\r", "").strip()
    if not raw:
        return [""]
    lines = []

    def flush_long(token):
        chunk = ""
        for ch in token:
            trial = chunk + ch
            if chunk and _width(trial, font, size) > max_w:
                lines.append(chunk)
                chunk = ch
            else:
                chunk = trial
        return chunk

    for para in raw.split("\n"):
        words = para.split()
        if not words:
            lines.append("")
            continue
        cur = ""
        for word in words:
            if _width(word, font, size) > max_w:
                if cur:
                    lines.append(cur)
                    cur = ""
                cur = flush_long(word)
                continue
            trial = (cur + " " + word).strip()
            if _width(trial, font, size) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    return lines or [""]


def _wrap_slash_or_width(text, font, size, max_w):
    raw = str(text or "").strip()
    if " / " not in raw:
        return _wrap_width(raw, font, size, max_w)
    parts = [p.strip() for p in raw.split(" / ") if p.strip()]
    lines = []
    for i, part in enumerate(parts):
        chunk = f"{part} /" if i < len(parts) - 1 else part
        lines.extend(_wrap_width(chunk, font, size, max_w))
    return lines or [""]


def _draw_posco_ci(c, x, y, height_pt):
    """Official POSCO wordmark. y is the bottom of the logo."""
    if POSCO_CI_PATH.exists():
        img = ImageReader(str(POSCO_CI_PATH))
        iw, ih = img.getSize()
        w = height_pt * (iw / ih)
        c.drawImage(str(POSCO_CI_PATH), x, y, width=w, height=height_pt, mask="auto", preserveAspectRatio=True)
        return w
    c.setFillColor(white)
    c.setFont(FONT_BOLD, 16)
    c.drawString(x, y + 1.2 * mm, "posco")
    return _width("posco", FONT_BOLD, 16)


def generate_invoice_pdf(invoice, output_path: Path, show_bank: bool = True) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    margin = 18 * mm
    content_w = width - 2 * margin
    header_h = 26 * mm

    c.setFillColor(NAVY)
    c.rect(0, height - header_h, width, header_h, fill=1, stroke=0)

    _draw_posco_ci(c, margin, height - 17.6 * mm, 12.4 * mm)
    c.setFillColor(white)
    c.setFont(FONT, 7)
    c.drawString(margin, height - 22.2 * mm, "Education Service")

    c.setFont(FONT_BOLD, 18)
    c.drawRightString(width - margin, height - 10.4 * mm, "INVOICE")
    c.setFont(FONT, 7.5)
    date_label = "Document Date"
    ref_label = "Ref. No."
    date_val = invoice.document_date.strftime("%Y-%m-%d") if invoice.document_date else ""
    label_x = width - margin - 42 * mm
    c.drawString(label_x, height - 16.2 * mm, date_label)
    c.drawString(label_x, height - 20.6 * mm, ref_label)
    c.setFont(FONT_BOLD, 8)
    c.drawRightString(width - margin, height - 16.2 * mm, date_val)
    c.drawRightString(width - margin, height - 20.6 * mm, invoice.invoice_no)

    y = height - header_h - 12 * mm
    col_gap = 10 * mm
    col_w = (content_w - col_gap) / 2
    left_x = margin
    right_x = margin + col_w + col_gap

    sub = invoice.subsidiary
    billed_name = (getattr(invoice, "billed_name", None) or "").strip() or (sub.name_en if sub else "")
    billed_address = (getattr(invoice, "billed_address", None) or "").strip() or ((sub.address_en if sub else "") or "")
    billed = [billed_name or ""]
    billed.extend(str(billed_address or "").replace("\r", "").splitlines())
    billed = [line.strip() for line in billed if str(line).strip()]

    issued = [Config.PGU_NAME]
    issued.extend(str(Config.PGU_ADDRESS or "").replace("\r", "").splitlines())
    phone = (getattr(Config, "PGU_PHONE", "") or "").strip()
    if phone:
        issued.append(f"Tel: {phone}")
    issued = [line.strip() for line in issued if str(line).strip()]

    def party_block(x, title, lines, name_first=True):
        c.setFillColor(MUTED)
        c.setFont(FONT, 7)
        c.drawString(x, y, title)
        ty = y - 5.4 * mm
        for i, line in enumerate(lines):
            wrapped = _wrap_width(line, FONT_BOLD if i == 0 and name_first else FONT, 10 if i == 0 and name_first else 8, col_w)
            for j, part in enumerate(wrapped):
                if i == 0 and j == 0 and name_first:
                    c.setFillColor(NAVY)
                    c.setFont(FONT_BOLD, 11)
                else:
                    c.setFillColor(INK)
                    c.setFont(FONT, 8)
                c.drawString(x, ty, part)
                ty -= 4.0 * mm if i == 0 and j == 0 and name_first else 3.6 * mm
        return ty

    left_bottom = party_block(left_x, "BILLED TO", billed)
    right_bottom = party_block(right_x, "ISSUED BY", issued)
    y = min(left_bottom, right_bottom) - 5 * mm

    band_h = 13 * mm
    c.setFillColor(BAND)
    c.roundRect(margin, y - band_h, content_w, band_h, 1.5, fill=1, stroke=0)
    fx_text = f"1 {invoice.currency} = {float(invoice.exchange_rate):,.2f} KRW"
    meta = [
        ("CURRENCY", invoice.currency or ""),
        ("FX RATE", fx_text),
        ("RATE DATE", invoice.rate_date.strftime("%Y-%m-%d") if invoice.rate_date else ""),
    ]
    meta_w = content_w / 3
    for i, (label, value) in enumerate(meta):
        mx = margin + i * meta_w
        if i:
            c.setStrokeColor(HexColor("#E0E4EA"))
            c.setLineWidth(0.5)
            c.line(mx, y - 2.6 * mm, mx, y - band_h + 2.6 * mm)
        c.setFillColor(MUTED)
        c.setFont(FONT, 6.5)
        c.drawString(mx + 4 * mm, y - 4.4 * mm, label)
        c.setFillColor(NAVY)
        c.setFont(FONT_BOLD, 9)
        c.drawString(mx + 4 * mm, y - 9.6 * mm, str(value))

    y = y - band_h - 7 * mm
    c.setFillColor(INK)
    c.setFont(FONT, 9)
    c.drawString(margin, y, "I request it as follows :")

    y -= 6 * mm
    cur = invoice.currency or "USD"
    col_no = 10 * mm
    col_period = 38 * mm
    col_qty = 12 * mm
    col_unit = 28 * mm
    col_amt = 26 * mm
    col_desc = content_w - (col_no + col_period + col_qty + col_unit + col_amt)
    headers = [
        ("No.", col_no, "c"),
        ("Education Service Descriptions", col_desc, "l"),
        ("Activity Period", col_period, "c"),
        ("Qty", col_qty, "c"),
        (f"Unit Price ({cur})", col_unit, "r"),
        (f"Amount ({cur})", col_amt, "r"),
    ]

    head_h = 8 * mm
    c.setFillColor(BAND)
    c.rect(margin, y - head_h, content_w, head_h, fill=1, stroke=0)
    c.setFillColor(MUTED)
    c.setFont(FONT, 7)
    x = margin
    for label, w, align in headers:
        ty = y - 5 * mm
        if align == "c":
            c.drawCentredString(x + w / 2, ty, label)
        elif align == "r":
            c.drawRightString(x + w - 1.5 * mm, ty, label)
        else:
            c.drawString(x + 2 * mm, ty, label)
        x += w

    y -= head_h
    period = ""
    if invoice.period_start and invoice.period_end:
        period = f"{invoice.period_start.strftime('%Y-%m-%d')} ~ {invoice.period_end.strftime('%Y-%m-%d')}"
    items = list(invoice.items or []) or [None]
    compact = len(items) > 5
    body_size = 7.4 if compact else 8
    for idx, it in enumerate(items):
        if it is None:
            title = invoice.education_name
            ps = invoice.period_start
            pe = invoice.period_end
            qty = invoice.qty
            amount_krw = invoice.amount_krw
        else:
            title = it.description or invoice.education_name
            ps = it.period_start or invoice.period_start
            pe = it.period_end or invoice.period_end
            qty = it.qty
            amount_krw = it.amount_krw
        line_period = (
            f"{ps.strftime('%Y-%m-%d')} ~ {pe.strftime('%Y-%m-%d')}" if ps and pe else period
        )
        line_fx = money_fx_amount(amount_krw, invoice.exchange_rate)
        unit_fx = (line_fx / Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty else Decimal("0.00")
        desc_lines = _wrap_width(title, FONT, body_size, col_desc - 4 * mm)
        row_h = max((8.5 if compact else 10) * mm, 3.4 * mm * len(desc_lines) + 4.2 * mm)
        if y - row_h < 62 * mm:
            c.showPage()
            y = height - 16 * mm
        c.setStrokeColor(RULE)
        c.setLineWidth(0.4)
        c.line(margin, y - row_h, margin + content_w, y - row_h)
        mid = y - row_h / 2 - 1.1 * mm
        c.setFillColor(INK)
        c.setFont(FONT, body_size)
        c.drawCentredString(margin + col_no / 2, mid, str(idx + 1))
        ty = y - 4.2 * mm
        for line in desc_lines:
            c.drawString(margin + col_no + 2 * mm, ty, line)
            ty -= 3.4 * mm
        px = margin + col_no + col_desc
        c.drawCentredString(px + col_period / 2, mid, line_period)
        c.drawCentredString(px + col_period + col_qty / 2, mid, str(qty))
        c.drawRightString(px + col_period + col_qty + col_unit - 2 * mm, mid, _num(unit_fx))
        c.setFont(FONT_BOLD, body_size)
        c.drawRightString(margin + content_w - 2 * mm, mid, _num(line_fx))
        y -= row_h

    y -= 7 * mm
    total_x = margin + content_w
    due_amount = _money(cur, invoice.amount_fx)
    due_label = "TOTAL AMOUNT DUE (NET)"
    amount_col_w = 48 * mm
    label_col_w = 62 * mm
    col_gap = 10 * mm
    block_left = total_x - (label_col_w + col_gap + amount_col_w)
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.7)
    c.line(block_left, y + 3.6 * mm, total_x, y + 3.6 * mm)
    c.setFillColor(NAVY)
    label_size = 9
    while label_size > 7 and _width(due_label, FONT_BOLD, label_size) > label_col_w:
        label_size -= 0.5
    c.setFont(FONT_BOLD, label_size)
    c.drawString(block_left, y, due_label)
    c.setFont(FONT_BOLD, 11)
    c.drawRightString(total_x, y, due_amount)

    y -= 10 * mm
    box_h = 22 * mm
    bank_block_h = 3.2 * mm + box_h + 10 * mm
    if show_bank:
        left_bank = [
            ("BANK", Config.BANK_NAME),
            ("BRANCH", Config.BANK_BRANCH),
            ("ACCOUNT NAME", Config.BANK_ACCOUNT_NAME),
        ]
        right_bank = [
            ("ACCOUNT NO.", Config.BANK_ACCOUNT_NO),
            ("SWIFT CODE", Config.BANK_SWIFT),
        ]
        col_w = content_w / 2
        label_col = 32 * mm
        col_pad = 4 * mm
        value_size = 8.5
        line_h = 3.5 * mm
        field_gap = 2.0 * mm
        top_pad = 5.0 * mm
        bottom_pad = 3.4 * mm
        val_w = col_w - label_col - col_pad - 2 * mm

        def pack_fields(items):
            packed = []
            for label, value in items:
                wrap = _wrap_slash_or_width if label in {"BANK", "ACCOUNT NO."} else _wrap_width
                packed.append((label, wrap(value or "", FONT_BOLD, value_size, val_w)))
            return packed

        left_packed = pack_fields(left_bank)
        right_packed = pack_fields(right_bank)

        def stack_h(packed):
            total = 0
            for i, (_, lines) in enumerate(packed):
                total += max(1, len(lines)) * line_h
                if i < len(packed) - 1:
                    total += field_gap
            return total

        box_h = max(22 * mm, stack_h(left_packed), stack_h(right_packed)) + top_pad + bottom_pad
        bank_block_h = 3.2 * mm + box_h + 10 * mm
        if y - bank_block_h - 38 * mm < 18 * mm:
            c.showPage()
            y = height - 16 * mm

        c.setFillColor(NAVY)
        c.setFont(FONT_BOLD, 8.5)
        c.drawString(margin, y, "WIRE TRANSFER PROTOCOL")
        bank_y = y - 3.2 * mm
        c.setFillColor(BAND)
        c.roundRect(margin, bank_y - box_h, content_w, box_h, 1.5, fill=1, stroke=0)

        def draw_bank_col(origin_x, packed):
            yy = bank_y - top_pad
            for label, lines in packed:
                c.setFillColor(MUTED)
                c.setFont(FONT, 6.8)
                c.drawString(origin_x + col_pad, yy, label)
                c.setFillColor(NAVY)
                c.setFont(FONT_BOLD, value_size)
                ly = yy
                for line in lines:
                    c.drawString(origin_x + label_col, ly, line)
                    ly -= line_h
                yy = ly - field_gap

        draw_bank_col(margin, left_packed)
        draw_bank_col(margin + col_w, right_packed)

    y -= bank_block_h
    sig_x = width - margin - 58 * mm
    c.setFillColor(NAVY)
    c.setFont(FONT_BOLD, 8)
    c.drawRightString(width - margin, y, "AUTHORIZED EXECUTIVE")
    stamp_y = y - 32 * mm
    if STAMP_PATH.exists():
        c.drawImage(
            str(STAMP_PATH),
            sig_x + 16 * mm,
            stamp_y,
            width=26 * mm,
            height=26 * mm,
            mask="auto",
            preserveAspectRatio=True,
        )

    c.setFillColor(NAVY)
    c.setFont(FONT_BOLD, 10)
    c.drawRightString(width - margin, stamp_y - 1.5 * mm, Config.PGU_SIGNATORY)
    c.setFillColor(MUTED)
    c.setFont(FONT, 7.5)
    c.drawRightString(width - margin, stamp_y - 5.4 * mm, Config.PGU_TITLE)

    y = min(y - 4 * mm, stamp_y - 10 * mm)
    if y < 42 * mm:
        c.showPage()
        y = height - 18 * mm
    c.setFillColor(NAVY)
    c.setFont(FONT_BOLD, 8)
    c.drawString(margin, y, "LEGAL DISCLAIMERS")
    notes = [
        "Late payment may incur interest and/or administrative fees in accordance with the applicable education service arrangement.",
        "Foreign currency amounts are converted from the KRW cost basis using the exchange rate and rate-determination date stated on this invoice.",
        f"This invoice is issued for education services provided by {Config.PGU_NAME} and is not subject to Value Added Tax (VAT 0%, exempt).",
        "Please quote the Reference No. on the wire remittance.",
        "This document constitutes an official request for payment.",
    ]
    c.setFillColor(MUTED)
    c.setFont(FONT, 6.6)
    y -= 4.2 * mm
    for i, note in enumerate(notes, 1):
        wrapped = _wrap_width(note, FONT, 6.6, content_w - 7 * mm)
        c.drawString(margin, y, f"{i}")
        for part in wrapped:
            c.drawString(margin + 4.2 * mm, y, part)
            y -= 3.15 * mm
        y -= 0.6 * mm

    c.showPage()
    c.save()
    output_path.write_bytes(buf.getvalue())
    return output_path


def merge_pdf_files(paths) -> bytes:
    """Concatenate existing invoice PDFs into one file (page order preserved)."""
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for raw in paths or []:
        path = Path(raw) if raw else None
        if not path or not path.exists():
            continue
        reader = PdfReader(str(path))
        for page in reader.pages:
            writer.add_page(page)
    if not writer.pages:
        return b""
    out = BytesIO()
    writer.write(out)
    return out.getvalue()
