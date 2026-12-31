"""In-memory Typst PDF compiler for Weekly Driver & Medallion Statements."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.conf import settings
import typst

from apps.statements.models import StatementDelivery

TYPST_DIR = Path(__file__).resolve().parent / "typst"
FONTS_DIR = TYPST_DIR / "fonts"
PRIMARY_TEMPLATE_PATH = TYPST_DIR / "primary_statement.typ"
SECONDARY_TEMPLATE_PATH = TYPST_DIR / "secondary_statement.typ"


def render_statement_pdf(
    payload: dict[str, Any],
    role: str = StatementDelivery.RecipientRole.PRIMARY,
) -> bytes:
    """
    Compile a Primary or Secondary Weekly Statement payload into raw PDF bytes
    entirely in memory using `typst` and bundled Inter `.ttf` fonts.
    """
    norm_role = (role or payload.get("role") or StatementDelivery.RecipientRole.PRIMARY).strip().upper()
    template_path = (
        SECONDARY_TEMPLATE_PATH
        if norm_role == StatementDelivery.RecipientRole.SECONDARY
        else PRIMARY_TEMPLATE_PATH
    )
    if not template_path.exists():
        raise FileNotFoundError(f"Typst statement template not found: {template_path}")

    raw_json = json.dumps(payload, default=str, ensure_ascii=False)
    pdf_bytes = typst.compile(
        str(template_path),
        root=str(settings.BASE_DIR),
        sys_inputs={"data": raw_json},
        font_paths=[str(FONTS_DIR)],
    )
    if not isinstance(pdf_bytes, (bytes, bytearray)) or not bytes(pdf_bytes).startswith(b"%PDF-"):
        raise RuntimeError("Typst did not produce valid PDF bytes.")
    return bytes(pdf_bytes)


def statement_pdf_filename(payload: dict[str, Any], role: str) -> str:
    """Build clean deterministic PDF filename for attachment or download."""
    norm_role = (role or payload.get("role") or "PRIMARY").strip().upper()
    raw_date = (payload.get("receipt_date_display") or "").replace(",", "").replace(" ", "_")
    stmt_num = str(payload.get("statement_number") or "0").strip()
    if norm_role == "SECONDARY":
        hack = (payload.get("driver", {}).get("hack_license") or f"DRV{payload.get('driver', {}).get('driver_id', '')}").strip().upper()
        safe_hack = "".join(ch for ch in hack if ch.isalnum() or ch in ("-", "_")) or "DRIVER"
        return f"Driver_{safe_hack}_{raw_date or stmt_num}.pdf"
    med = (payload.get("medallion_no") or stmt_num).strip().upper()
    safe_med = "".join(ch for ch in med if ch.isalnum() or ch in ("-", "_")) or "MEDALLION"
    return f"Medallion_{safe_med}_{raw_date or stmt_num}.pdf"
