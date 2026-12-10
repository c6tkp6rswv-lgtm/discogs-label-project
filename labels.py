"""
labels.py — QR code generation and label PDF rendering.

Each PDF page is one label at the exact physical NIIMBOT paper size.
Layout zones (top→bottom):
  A  30% — Title (bold) + Artist (+ year, if enabled)
  BC 57% — Zone B: Price (dominant) + grade + record label + Genre  |  Zone C: QR code + "DISCOGS"
  D  13% — Notes (free text)

Zone B|C split: B 55% width, C 45% width.
"""

import io
import json
import math
from decimal import Decimal, ROUND_HALF_UP

import qrcode
import qrcode.constants
from PIL import Image
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader

from config import Config

# Zone proportions
_ZONE_A  = 0.30
_ZONE_BC = 0.57
_ZONE_D  = 0.13
_ZONE_B_W = 0.55   # fraction of page width
_PAD = 2 * mm       # inner padding on all sides


# ── Public helpers ────────────────────────────────────────────────────────────

def whole_price(value) -> int | None:
    """
    Round a price to whole units the way the browser preview does
    (JS Math.round: halves go up, so 12.50 → 13). Python's own round() and
    '%.0f' round halves to even (12.50 → 12), which made the printed label
    disagree with the preview. Returns None for anything that isn't a
    finite, non-negative number, so one bad value can't break an export.
    """
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return int(Decimal(str(num)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_price(value) -> str:
    """Label price text, e.g. '$13' / '¥3000'; '' when there's no valid price."""
    whole = whole_price(value)
    return "" if whole is None else f"{Config.currency_symbol()}{whole}"


def generate_qr_png(url: str) -> bytes:
    """Return a QR code as PNG bytes for the browser preview endpoint."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_labels_pdf(items: list[dict]) -> bytes:
    """
    Render a list of label items to a PDF.

    Each item must have:
      title, artist, genres (JSON str), user_price (float|None),
      user_notes (str), discogs_url (str),
      config (dict with show_* flags and label_width_mm/label_height_mm)

    Returns raw PDF bytes. Each page = one 50×50mm (or configured size) label.
    """
    buf = io.BytesIO()
    c = pdf_canvas.Canvas(buf)

    for item in items:
        cfg = item.get("config") or {}
        w_pt = cfg.get("label_width_mm", 50) * mm
        h_pt = cfg.get("label_height_mm", 50) * mm
        c.setPageSize((w_pt, h_pt))
        _render_page(c, item, w_pt, h_pt)
        c.showPage()

    c.save()
    return buf.getvalue()


# ── Internal rendering ────────────────────────────────────────────────────────

def _qr_image_reader(url: str) -> ImageReader:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=1,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


def _fitted_text(c, text: str, x: float, y: float, max_w: float,
                 font: str, size: float):
    """Draw text, shrinking size until it fits within max_w."""
    while size > 4.5 and c.stringWidth(text, font, size) > max_w:
        size -= 0.5
    c.setFont(font, size)
    c.drawString(x, y, text)


def _wrap_lines(c, text: str, max_w: float, font: str, size: float) -> list[str]:
    """Return word-wrapped lines without drawing."""
    c.setFont(font, size)
    words = text.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        candidate = (cur + " " + word).strip()
        if c.stringWidth(candidate, font, size) <= max_w:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _wrapped_text(c, text: str, x: float, y_top: float, max_w: float,
                  font: str, size: float, max_h: float):
    """Draw word-wrapped text downward from y_top."""
    lines = _wrap_lines(c, text, max_w, font, size)
    c.setFont(font, size)
    line_h = size * 1.35
    for i, line in enumerate(lines):
        y = y_top - i * line_h
        if y < 0 or (y_top - y) > max_h:
            break
        c.drawString(x, y, line)


def _render_page(c, item: dict, w: float, h: float):
    """Draw one label onto the current canvas page (origin = bottom-left)."""
    cfg = item.get("config") or {}

    # Zone boundaries (bottom-to-top)
    zone_d_h  = h * _ZONE_D
    zone_bc_h = h * _ZONE_BC
    zone_a_h  = h * _ZONE_A

    zone_d_y  = 0
    zone_bc_y = zone_d_h
    zone_a_y  = zone_d_h + zone_bc_h

    zone_b_w = w * _ZONE_B_W
    zone_c_x = zone_b_w

    # White background
    c.setFillColorRGB(1, 1, 1)
    c.rect(0, 0, w, h, fill=1, stroke=0)

    # ── Zone A: Title + Artist ────────────────────────────────────────────────
    title  = (item.get("title") or "").upper()
    artist = item.get("artist") or ""
    if cfg.get("show_year") and item.get("year"):
        artist = f"{artist} · {item['year']}" if artist else str(item["year"])

    c.setFillColorRGB(0, 0, 0)
    title_font = 12
    title_line_h = title_font * 1.35
    title_y = zone_a_y + zone_a_h - _PAD - title_font
    title_lines = _wrap_lines(c, title, w - 2 * _PAD, "Helvetica-Bold", title_font)
    max_title_lines = max(1, int((zone_a_h - 2 * _PAD - 10) / title_line_h))
    title_lines = title_lines[:max_title_lines]

    c.setFont("Helvetica-Bold", title_font)
    for i, line in enumerate(title_lines):
        c.drawString(_PAD, title_y - i * title_line_h, line)

    last_title_y = title_y - (len(title_lines) - 1) * title_line_h
    artist_y = max(zone_a_y + _PAD + 4.5, last_title_y - 4 - 6.5)
    _fitted_text(c, artist, _PAD, artist_y, w - 2 * _PAD, "Helvetica", 6.5)

    # ── Zone B: Price + Grade + Genre ─────────────────────────────────────────
    if cfg.get("show_price", True):
        price_str = format_price(item.get("user_price"))
        if price_str:
            c.setFillColorRGB(0, 0, 0)
            _fitted_text(c, price_str, _PAD,
                         zone_bc_y + zone_bc_h * 0.52,
                         zone_b_w - _PAD, "Helvetica-Bold", 17)

    if cfg.get("show_grade"):
        grade = item.get("media_condition")
        if grade:
            c.setFillColorRGB(0, 0, 0)
            _fitted_text(c, grade, _PAD,
                         zone_bc_y + zone_bc_h * 0.52 - 11,
                         zone_b_w - 2 * _PAD, "Helvetica-Bold", 7)

    if cfg.get("show_label"):
        label_str = " · ".join(
            p for p in (item.get("label"), item.get("catalog_number")) if p
        )
        if label_str:
            c.setFillColorRGB(0.25, 0.25, 0.25)
            _fitted_text(c, label_str, _PAD, zone_bc_y + _PAD + 13,
                         zone_b_w - 2 * _PAD, "Helvetica", 6)

    if cfg.get("show_genre", True):
        genres_raw = item.get("genres") or "[]"
        try:
            genres = json.loads(genres_raw) if isinstance(genres_raw, str) else []
        except (json.JSONDecodeError, TypeError):
            genres = []
        genre_str = " · ".join(genres[:2])
        if genre_str:
            c.setFillColorRGB(0.25, 0.25, 0.25)
            _fitted_text(c, genre_str, _PAD, zone_bc_y + _PAD + 4,
                         zone_b_w - 2 * _PAD, "Helvetica", 6)

    # ── Zone C: QR + "DISCOGS" ────────────────────────────────────────────────
    if cfg.get("show_qr", True):
        url = item.get("discogs_url") or ""
        if url:
            qr_margin = 1.5 * mm
            available_w = w - zone_c_x - qr_margin
            available_h = zone_bc_h - 6 * mm   # leave room for "DISCOGS" label
            qr_size = min(available_w, available_h) * 0.90
            qr_x = zone_c_x + (available_w - qr_size) / 2 + qr_margin / 2
            qr_y = zone_bc_y + 5 * mm + (available_h - qr_size) / 2

            try:
                c.drawImage(_qr_image_reader(url), qr_x, qr_y,
                            width=qr_size, height=qr_size, mask="auto")
            except Exception:
                pass  # skip QR if generation fails

            c.setFont("Helvetica", 4.5)
            c.setFillColorRGB(0.35, 0.35, 0.35)
            c.drawCentredString(zone_c_x + (w - zone_c_x) / 2,
                                zone_bc_y + 1.5 * mm, "DISCOGS")

    # ── Zone D: Notes ─────────────────────────────────────────────────────────
    if cfg.get("show_notes", True):
        notes = item.get("user_notes") or ""
        if notes:
            c.setFillColorRGB(0.2, 0.2, 0.2)
            _wrapped_text(c, notes,
                          _PAD,
                          zone_d_y + zone_d_h - _PAD - 6,
                          w - 2 * _PAD,
                          "Helvetica-Oblique", 6.5,
                          zone_d_h - 2 * _PAD)

    # ── Dividers + border ─────────────────────────────────────────────────────
    c.setStrokeColorRGB(0.88, 0.88, 0.88)
    c.setLineWidth(0.4)
    # Horizontal zone dividers
    c.line(_PAD, zone_bc_y + zone_bc_h, w - _PAD, zone_bc_y + zone_bc_h)
    c.line(_PAD, zone_bc_y,             w - _PAD, zone_bc_y)
    # Vertical B|C divider
    c.line(zone_b_w, zone_bc_y + _PAD, zone_b_w, zone_bc_y + zone_bc_h - _PAD)
    # Outer border
    c.setLineWidth(0.5)
    c.rect(0, 0, w, h, fill=0, stroke=1)
