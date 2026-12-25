"""Query logic for the spending drill-down and all-outgoings list (issue #5).

Pure domain logic: no I/O and no UI imports. This module only reads a
``ReconciledPeriod`` (see ``financial_flows``). It never classifies rows, matches
transfers, or computes a total independently of the rows it displays.

Rules
- Spending rows are the reconciled rows with flow "spending" (debits) and
  "refund" (credits that reduce spending). Their display amount is the
  contribution to spending: a debit is positive, a refund is negative. Summing
  the display amounts of all spending rows equals ``period.spending``.
- Transfers, card payments, income, held and ignored rows are not outgoings.
  Suspected transfers are listed separately and never count towards totals.
- Food is grouped with the existing taxonomy: ``supermarkets`` becomes
  Food > Supermarket and ``food_drink`` becomes Food > Dining. Other categories
  keep their taxonomy name. Merchant is a filter and a row field, never a
  category.
- ``recurring`` is optional. It is live only when the reconciled row type or a
  row carries the field. A row whose value is None is unknown, never
  non-recurring.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .financial_flows import ReconciledPeriod, ReconciledTransaction, ReviewItem
from .rule_categorizer import CATEGORIES

SPENDING_FLOWS = frozenset({"spending", "refund"})
SUSPECTED_KIND = "suspected_transfer"
RECURRING_CHOICES = ("all", "yes", "no")

# Existing taxonomy keys that form the Food group. Display grouping only.
FOOD_GROUPS: dict[str, tuple[str, str]] = {
    "supermarkets": ("Food", "Supermarket"),
    "food_drink": ("Food", "Dining"),
}
UNCLASSIFIED_GROUP = "Unclassified"


@dataclass(frozen=True)
class OutgoingRow:
    tx_id: str
    posted_on: date
    merchant: Optional[str]
    account_id: str
    group: str
    subgroup: Optional[str]
    # Contribution to spending: positive for a debit, negative for a refund.
    amount: Decimal
    confidence: str
    label: Optional[str]
    source_ref: str
    recurring: Optional[bool]
    is_refund: bool


@dataclass(frozen=True)
class OutgoingFilter:
    merchant: Optional[str] = None
    account_id: Optional[str] = None
    recurring: str = "all"  # "all" | "yes" | "no"; unknown is excluded from yes and no
    amount_min: Optional[Decimal] = None  # inclusive, on the absolute amount
    amount_max: Optional[Decimal] = None  # inclusive, on the absolute amount

    def __post_init__(self) -> None:
        if self.recurring not in RECURRING_CHOICES:
            raise ValueError(f"unknown recurring filter {self.recurring!r}")

    def matches(self, row: OutgoingRow) -> bool:
        if self.merchant is not None and row.merchant != self.merchant:
            return False
        if self.account_id is not None and row.account_id != self.account_id:
            return False
        if self.recurring == "yes" and row.recurring is not True:
            return False
        if self.recurring == "no" and row.recurring is not False:
            return False
        magnitude = abs(row.amount)
        if self.amount_min is not None and magnitude < self.amount_min:
            return False
        if self.amount_max is not None and magnitude > self.amount_max:
            return False
        return True


@dataclass(frozen=True)
class SuspectedTransfer:
    amount: Decimal
    label: str
    warning: str
    refs: tuple[str, ...]


@dataclass(frozen=True)
class DefaultRange:
    start: date
    end: date
    # True when the range is not backed by a month complete for every account.
    partial: bool
    # Plain-language explanation of partial coverage, None when complete.
    warning: Optional[str]


def category_path(category: Optional[str]) -> tuple[str, Optional[str]]:
    """Return (group, subgroup) for a reconciled category key. Presentation only."""
    if category is None:
        return UNCLASSIFIED_GROUP, None
    if category in FOOD_GROUPS:
        return FOOD_GROUPS[category]
    name = CATEGORIES.get(category, {}).get("name", category)
    return str(name), None


def recurring_live(transactions: Iterable[ReconciledTransaction]) -> bool:
    """True when the optional ``recurring`` field is declared or present on rows."""
    declared = "recurring" in {
        f.name for f in dataclasses.fields(ReconciledTransaction)
    }
    if declared:
        return True
    return any(hasattr(tx, "recurring") for tx in transactions)


def outgoing_rows(transactions: Iterable[ReconciledTransaction]) -> list[OutgoingRow]:
    """Spending and refund rows, newest first, as displayed in the outgoings list."""
    rows: list[OutgoingRow] = []
    for tx in transactions:
        if tx.flow not in SPENDING_FLOWS:
            continue
        group, subgroup = category_path(tx.category)
        recurring = getattr(tx, "recurring", None)
        rows.append(
            OutgoingRow(
                tx_id=tx.tx_id,
                posted_on=tx.posted_on,
                merchant=tx.merchant,
                account_id=tx.account_id,
                group=group,
                subgroup=subgroup,
                amount=-tx.amount.amount,
                confidence=tx.confidence,
                label=tx.label,
                source_ref=tx.source_ref,
                recurring=recurring if isinstance(recurring, bool) else None,
                is_refund=tx.flow == "refund",
            )
        )
    rows.sort(key=lambda r: (r.posted_on, r.source_ref, r.tx_id), reverse=True)
    return rows


def apply_filter(rows: Iterable[OutgoingRow], flt: OutgoingFilter) -> list[OutgoingRow]:
    return [row for row in rows if flt.matches(row)]


def total(rows: Iterable[OutgoingRow]) -> Decimal:
    """Sum of the displayed amounts. This is the only total the page shows."""
    return sum((row.amount for row in rows), Decimal("0"))


def group_totals(
    rows: Iterable[OutgoingRow],
) -> list[tuple[str, Optional[str], Decimal, int]]:
    """(group, subgroup, total, row count) for the visible rows, sorted by name."""
    buckets: dict[tuple[str, Optional[str]], list[Decimal]] = {}
    for row in rows:
        buckets.setdefault((row.group, row.subgroup), []).append(row.amount)
    return [
        (group, subgroup, sum(amounts, Decimal("0")), len(amounts))
        for (group, subgroup), amounts in sorted(
            buckets.items(), key=lambda item: (item[0][0], item[0][1] or "")
        )
    ]


def suspected_transfers(period: ReconciledPeriod) -> list[SuspectedTransfer]:
    """Suspected transfers from ``needs_review``. Excluded from every total."""
    found: list[SuspectedTransfer] = []
    for item in period.needs_review:
        if item.kind != SUSPECTED_KIND:
            continue
        found.append(_suspected(item))
    return found


def _suspected(item: ReviewItem) -> SuspectedTransfer:
    amount = item.amount.amount if item.amount is not None else Decimal("0")
    return SuspectedTransfer(
        amount=amount,
        label=item.label,
        warning=item.warning,
        refs=tuple(item.refs),
    )


def other_review_items(period: ReconciledPeriod) -> list[ReviewItem]:
    return [item for item in period.needs_review if item.kind != SUSPECTED_KIND]


def observed_dates(rows: Iterable[Mapping[str, Any]]) -> list[date]:
    """Dates from legacy dashboard rows (datetime, date or ISO text)."""
    found: list[date] = []
    for row in rows:
        value = row.get("date")
        if isinstance(value, datetime):
            found.append(value.date())
        elif isinstance(value, date):
            found.append(value)
        elif isinstance(value, str):
            parsed = parse_iso_date(value)
            if parsed is not None:
                found.append(parsed)
    return found


def month_is_complete(coverage: Any, key: str) -> bool:
    """True only when every included account has a complete statement for ``key``."""
    if coverage is None:
        return False
    accounts = coverage.coverage_report()["accounts"]
    statuses = [
        acct.get("monthStatus", {}).get(key, "missing") for acct in accounts.values()
    ]
    return bool(statuses) and all(status == "complete" for status in statuses)


def default_range(coverage: Any, dates: Sequence[date]) -> Optional[DefaultRange]:
    """Default range: the latest month with imported activity, through the last date.

    This is the default even when an earlier shared complete month exists. The
    range is marked partial unless that month is complete for every account.
    Date filters can still select any range, including all history.
    """
    if not dates:
        return None
    last = max(dates)
    start = date(last.year, last.month, 1)
    key = f"{last.year:04d}-{last.month:02d}"
    if month_is_complete(coverage, key):
        return DefaultRange(start, last, partial=False, warning=None)
    warning = (
        "Latest activity from imported transactions: "
        f"{start.isoformat()} to {last.isoformat()}. Not every account has complete "
        "statements for this month, so card spending may be partial."
    )
    return DefaultRange(start, last, partial=True, warning=warning)


def parse_iso_date(text: Optional[str]) -> Optional[date]:
    if not text or not text.strip():
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def parse_amount(text: Optional[str]) -> Optional[Decimal]:
    """Parse a typed amount. Blank means no bound. Raises ValueError when invalid."""
    if text is None or not text.strip():
        return None
    cleaned = text.strip().replace(",", "").replace("£", "")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise ValueError(f"not a number: {text!r}") from None
    if not value.is_finite():
        raise ValueError(f"not a finite number: {text!r}")
    return abs(value)


def format_money(amount: Decimal) -> str:
    """Presentation rounding only. Negative values use a minus sign before the pound sign."""
    rounded = amount.quantize(Decimal("0.01"))
    sign = "\u2212" if rounded < 0 else ""
    return f"{sign}\u00a3{abs(rounded):,.2f}"
