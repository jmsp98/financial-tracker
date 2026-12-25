"""
Statement metadata adapter (additive; parser-side of issue 02).

Extracts explicit statement period dates and opening/closing balances from
HSBC or Amex statement text (and optional table rows). It FAILS CLOSED: if a
period or balance cannot be verified from the document, it returns
``ok=False`` with a reason. It never infers dates from transactions.

Balances are returned in ledger sign (see ``src/statement_coverage.py``):
a liability's printed "amount owed" is negated.

Pure: takes already-extracted text/tables, no pdfplumber import. The parent
wires it into ``_process_single_pdf``, e.g.::

    text = PDFExtractor().extract_text(pdf_path)
    result = extract_statement_metadata(text, account_id=..., kind="liability")
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Optional, Sequence

from ..statement_coverage import Statement

_MONEY = r"£?\s*(-?[\d,]+\.\d{2})"

# Amex: "Statement Period From 25October to24November2024"
_AMEX_PERIOD_RE = re.compile(
    r"Statement\s+Period\s+From\s+(\d{1,2})\s*([A-Za-z]+)\s*to\s*(\d{1,2})\s*([A-Za-z]+)\s*(\d{4})",
    re.IGNORECASE,
)
# Amex summary: "£202.00 - £202.00 + £244.81 = £244.81" (PrevBal - Credits + Debits = Closing)
_AMEX_SUMMARY_RE = re.compile(
    r"£([\d,]+\.\d{2})\s*-\s*£([\d,]+\.\d{2})\s*\+\s*£([\d,]+\.\d{2})\s*=\s*£([\d,]+\.\d{2})"
)

# HSBC may print the date range at the start of a header line without a label.
_HSBC_PERIOD_RE = re.compile(
    r"(?:Statement[ \t]+(?:period|date)s?:?[ \t]+|^[ \t]*)"
    r"(\d{1,2})[ \t]+([A-Za-z]{3,9})(?:[ \t]+(\d{4}))?"
    r"[ \t]*(?:to|-|–)[ \t]*(\d{1,2})[ \t]+([A-Za-z]{3,9})[ \t]+(\d{4})\b",
    re.IGNORECASE | re.MULTILINE,
)
_HSBC_OPENING_RE = re.compile(
    r"BALANCE[ \t]*BROUGHT[ \t]*FORWARD[ \t.]+" + _MONEY, re.IGNORECASE
)
_HSBC_CLOSING_RE = re.compile(
    r"BALANCE[ \t]*CARRIED[ \t]*FORWARD[ \t.]+" + _MONEY, re.IGNORECASE
)


@dataclass(frozen=True)
class StatementExtraction:
    ok: bool
    reason: Optional[str]
    bank: Optional[str]
    statement: Optional[Statement]

    @staticmethod
    def fail(reason: str, bank: Optional[str] = None) -> "StatementExtraction":
        return StatementExtraction(False, reason, bank, None)


def _money(text: str) -> Decimal:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation as exc:  # pragma: no cover - regex guarantees digits
        raise ValueError(f"bad money {text!r}") from exc


def _parse_month(name: str) -> Optional[int]:
    if name.lower() == "sept":
        return 9
    for fmt in ("%B", "%b"):
        try:
            return datetime.strptime(name.title(), fmt).month
        except ValueError:
            continue
    return None


def _rows_text(tables: Optional[Iterable[Sequence[object]]]) -> str:
    if not tables:
        return ""
    lines = []
    for table in tables:
        if table and isinstance(table[0], (list, tuple)):
            rows = table
        else:
            rows = [table]
        for row in rows:
            lines.append(" ".join(str(c) for c in row if c not in (None, "")))
    return "\n".join(lines)


def _to_ledger(printed: Decimal, kind: str) -> Decimal:
    return -printed if kind == "liability" else printed


def _extract_amex(text: str, account_id: str, kind: str) -> StatementExtraction:
    m = _AMEX_PERIOD_RE.search(text)
    if not m:
        return StatementExtraction.fail("Amex statement period not found", "amex")
    sd, sm_name, ed, em_name, ey = m.groups()
    sm, em = _parse_month(sm_name), _parse_month(em_name)
    if sm is None or em is None:
        return StatementExtraction.fail("Amex period month unreadable", "amex")
    end = date(int(ey), em, int(ed))
    start_year = int(ey) - 1 if sm > em else int(ey)
    start = date(start_year, sm, int(sd))
    s = _AMEX_SUMMARY_RE.search(text)
    if not s:
        return StatementExtraction.fail("Amex account summary not found", "amex")
    prev, credits, debits, closing = (_money(g) for g in s.groups())
    if prev - credits + debits != closing:
        return StatementExtraction.fail("Amex summary does not add up", "amex")
    try:
        stmt = Statement(
            account_id=account_id,
            period_start=start,
            period_end=end,
            opening=_to_ledger(prev, kind),
            closing=_to_ledger(closing, kind),
        )
    except ValueError as exc:
        return StatementExtraction.fail(str(exc), "amex")
    return StatementExtraction(True, None, "amex", stmt)


def _extract_hsbc(text: str, tables, account_id: str, kind: str) -> StatementExtraction:
    haystack = text + "\n" + _rows_text(tables)
    pm = _HSBC_PERIOD_RE.search(haystack)
    if not pm:
        return StatementExtraction.fail("HSBC statement period not found", "hsbc")
    sd, sm_text, sy, ed, em_text, ey = pm.groups()
    sm, em = _parse_month(sm_text), _parse_month(em_text)
    if sm is None or em is None:
        return StatementExtraction.fail("HSBC period dates unreadable", "hsbc")
    end = date(int(ey), em, int(ed))
    start = date(int(sy) if sy else int(ey) - (sm > em), sm, int(sd))
    om = _HSBC_OPENING_RE.search(text) or _HSBC_OPENING_RE.search(haystack)
    closing_matches = list(_HSBC_CLOSING_RE.finditer(text)) or list(
        _HSBC_CLOSING_RE.finditer(haystack)
    )
    cm = closing_matches[-1] if closing_matches else None
    if not om or not cm:
        return StatementExtraction.fail(
            "HSBC brought/carried forward balance not found", "hsbc"
        )
    try:
        stmt = Statement(
            account_id=account_id,
            period_start=start,
            period_end=end,
            opening=_to_ledger(_money(om.group(1)), kind),
            closing=_to_ledger(_money(cm.group(1)), kind),
        )
    except ValueError as exc:
        return StatementExtraction.fail(str(exc), "hsbc")
    return StatementExtraction(True, None, "hsbc", stmt)


def extract_statement_metadata(
    text: str,
    *,
    account_id: str,
    kind: str = "asset",
    bank: Optional[str] = None,
    tables: Optional[Iterable[Sequence[object]]] = None,
) -> StatementExtraction:
    """Extract statement period and balances. Fails closed.

    Args:
        text: page text extracted from the PDF.
        account_id: opaque id chosen by the caller (no personal data here).
        kind: "asset" or "liability" (credit card; printed owed is negated).
        bank: "amex" or "hsbc" to force a parser; auto-detected otherwise.
        tables: optional table rows (lists of cells) searched as extra text.
    """
    if kind not in ("asset", "liability"):
        raise ValueError("kind must be 'asset' or 'liability'")
    if not text and not tables:
        return StatementExtraction.fail("no text or tables supplied")

    chosen = (bank or "").lower() or None
    if chosen is None:
        if _AMEX_PERIOD_RE.search(text or "") or re.search(
            r"american\s+express|amex", text or "", re.I
        ):
            chosen = "amex"
        elif re.search(r"\bHSBC\b", (text or "") + _rows_text(tables), re.I):
            chosen = "hsbc"
        else:
            return StatementExtraction.fail("bank not recognised")

    try:
        if chosen == "amex":
            return _extract_amex(text or "", account_id, kind)
        if chosen == "hsbc":
            return _extract_hsbc(text or "", tables, account_id, kind)
    except ValueError:
        return StatementExtraction.fail("Invalid statement dates or balances", chosen)
    return StatementExtraction.fail(f"unsupported bank {chosen!r}")


def reconcile_with_parser_transactions(
    statement: Statement,
    transactions: Iterable[object],
    *,
    amount_sign: int = 1,
) -> StatementExtraction:
    """Optional cross-check against parser output (ledger sign via amount_sign).

    Parser ``Transaction`` objects expose ``date`` (datetime) and float
    ``amount``. Only transactions whose date falls inside the statement period
    are summed. Mismatch fails closed. Dates are never inferred from them.
    """
    if amount_sign not in (1, -1):
        raise ValueError("amount_sign must be 1 or -1")
    movements = Decimal("0")
    for t in transactions:
        d = getattr(t, "date", None)
        if isinstance(d, datetime):
            d = d.date()
        if not isinstance(d, date):
            continue
        if statement.period_start <= d <= statement.period_end:
            movements += amount_sign * Decimal(str(getattr(t, "amount")))
    if statement.opening + movements != statement.closing:
        return StatementExtraction.fail(
            "parser transactions do not reconcile to statement"
        )
    return StatementExtraction(True, None, None, statement)
