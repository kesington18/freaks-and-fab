"""Serialized QR pack generation + 40 mm x 30 mm direct-thermal label PDF.

Print the PDF at 100 % / "Actual size" (no fit-to-page) on a 40x30 mm label roll. Each PDF page
is exactly one label: QR code (vector, snapped to the 203-dpi dot grid so modules stay crisp),
item name, NGN price and the human-readable serial.
"""

import io
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

import qrcode
import qrcode.constants
from reportlab.lib.units import mm
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import MenuItem, QRBatch, QRPack, QRPackStatus, lock_row

MAX_SEQUENCE_PER_DAY = 9999


class QRGenerationError(Exception):
    """Raised for invalid batch requests (unknown item, bad quantity, serial space exhausted)."""


@dataclass(frozen=True, slots=True)
class LabelSpec:
    code: str
    item_name: str
    price_kobo: int


@dataclass(frozen=True, slots=True)
class GeneratedBatch:
    batch: QRBatch
    packs: list[QRPack]
    menu_item: MenuItem

    def labels(self) -> list[LabelSpec]:
        return [LabelSpec(p.code, self.menu_item.name, p.price_kobo) for p in self.packs]


def make_serial(item_code: str, serial_date: date, sequence: int) -> str:
    return f"{item_code}-{serial_date:%Y%m%d}-{sequence:04d}"


async def generate_qr_batch(
    db: AsyncSession,
    *,
    menu_item_id: uuid.UUID,
    quantity: int,
    created_by_id: uuid.UUID,
    serial_date: date | None = None,
) -> GeneratedBatch:
    """Create `quantity` PRINTED packs for a menu item and commit.

    The menu item row is locked FOR UPDATE so concurrent batches for the same item/day can never
    be handed overlapping sequence numbers.
    """
    settings = get_settings()
    if quantity < 1 or quantity > settings.qr_max_batch_size:
        raise QRGenerationError(f"quantity must be between 1 and {settings.qr_max_batch_size}")

    item = await lock_row(db, MenuItem, menu_item_id)
    if item is None:
        raise QRGenerationError("menu item not found")
    if not item.is_active:
        raise QRGenerationError("menu item is inactive")

    day = serial_date or datetime.now(ZoneInfo(settings.shop_timezone)).date()
    last = (
        await db.execute(
            select(func.max(QRPack.sequence)).where(QRPack.menu_item_id == item.id, QRPack.serial_date == day)
        )
    ).scalar_one()
    first_seq = (last or 0) + 1
    last_seq = first_seq + quantity - 1
    if last_seq > MAX_SEQUENCE_PER_DAY:
        raise QRGenerationError(f"serial space exhausted for {item.code} on {day} (max {MAX_SEQUENCE_PER_DAY})")

    batch = QRBatch(
        id=uuid.uuid4(),
        menu_item_id=item.id,
        created_by_id=created_by_id,
        serial_date=day,
        quantity=quantity,
        unit_price_kobo=item.price_kobo,
    )
    db.add(batch)
    await db.flush()

    packs = [
        QRPack(
            id=uuid.uuid4(),
            code=make_serial(item.code, day, seq),
            batch_id=batch.id,
            menu_item_id=item.id,
            serial_date=day,
            sequence=seq,
            price_kobo=item.price_kobo,
            status=QRPackStatus.PRINTED,
        )
        for seq in range(first_seq, last_seq + 1)
    ]
    db.add_all(packs)
    await db.flush()
    await db.commit()
    return GeneratedBatch(batch=batch, packs=packs, menu_item=item)


# --------------------------------------------------------------------------- PDF rendering
LABEL_W = 40 * mm
LABEL_H = 30 * mm
DOT_MM = 25.4 / 203  # one printhead dot on a 203-dpi thermal printer
QR_MAX_MM = 21.75
QR_X = 1.0 * mm
QR_TOP_MARGIN = 1.5 * mm
TEXT_X = 24.0 * mm
TEXT_W = LABEL_W - TEXT_X - 1.0 * mm
FONT_BOLD = "Helvetica-Bold"


def format_naira(kobo: int) -> str:
    naira, rem = divmod(kobo, 100)
    return f"{naira:,}" if rem == 0 else f"{naira:,}.{rem:02d}"


def _qr_matrix(payload: str) -> list[list[bool]]:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    return qr.get_matrix()


def _fit_font_size(text: str, font: str, max_size: float, max_width: float, min_size: float = 4.0) -> float:
    size = max_size
    while size > min_size and stringWidth(text, font, size) > max_width:
        size -= 0.25
    return size


def _draw_label(c: canvas.Canvas, label: LabelSpec) -> None:
    matrix = _qr_matrix(label.code)
    n = len(matrix)
    module = max(1, int(QR_MAX_MM / n / DOT_MM)) * DOT_MM * mm  # whole dots per module
    top = LABEL_H - QR_TOP_MARGIN

    c.setFillColorRGB(0, 0, 0)
    for r, row in enumerate(matrix):
        run_start: int | None = None
        for col, dark in enumerate([*row, False]):  # trailing sentinel closes the last run
            if dark and run_start is None:
                run_start = col
            elif not dark and run_start is not None:
                c.rect(QR_X + run_start * module, top - (r + 1) * module, (col - run_start) * module, module, stroke=0, fill=1)
                run_start = None

    # Item name: up to 3 wrapped lines, top of the right-hand column.
    name_size, leading = 7.0, 8.0
    lines = simpleSplit(label.item_name, FONT_BOLD, name_size, TEXT_W)
    if len(lines) > 3:
        lines = lines[:3]
        while lines[-1] and stringWidth(lines[-1] + "...", FONT_BOLD, name_size) > TEXT_W:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "..."
    y = LABEL_H - 3.4 * mm
    c.setFont(FONT_BOLD, name_size)
    for line in lines:
        c.drawString(TEXT_X, y, line)
        y -= leading

    # Price block: small "NGN" over a large amount.
    amount = format_naira(label.price_kobo)
    c.setFont(FONT_BOLD, 6)
    c.drawString(TEXT_X, 11.5 * mm, "NGN")
    amount_size = _fit_font_size(amount, FONT_BOLD, 12.0, TEXT_W)
    c.setFont(FONT_BOLD, amount_size)
    c.drawString(TEXT_X, 7.6 * mm, amount)

    # Serial ID, centred along the bottom edge.
    serial_size = _fit_font_size(label.code, FONT_BOLD, 7.0, LABEL_W - 2 * mm)
    c.setFont(FONT_BOLD, serial_size)
    c.drawCentredString(LABEL_W / 2, 2.2 * mm, label.code)


def render_labels_pdf(labels: Sequence[LabelSpec]) -> bytes:
    """One 40x30 mm page per label."""
    if not labels:
        raise ValueError("no labels to render")
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_W, LABEL_H), pageCompression=1)
    c.setTitle("freaks-and-fab pack labels")
    c.setAuthor("freaks-and-fab")
    for label in labels:
        _draw_label(c, label)
        c.showPage()
    c.save()
    return buf.getvalue()
