"""Recurring bills and income: detection, anchored calendars, user decisions.

Pure domain logic plus one small JSON store. Money is Decimal throughout and is
rounded to pence only when a monthly equivalent is produced.

Inputs
- ``ReconciledTransaction`` rows (``financial_flows``) from the full reconciled
  history. Only confident "spending" debits and confident "income" credits are
  eligible. Transfers, refunds, card payments and provisional (uncertain) rows
  are never used.

Identity
- An item id is ``rec-`` + sha256(kind | normalised merchant key)[:16]. It does
  not depend on amounts or dates, so it is stable across reprocessing.

Lifecycle
- Detection yields *candidates*. Candidates are recomputed from history on every
  call and are never written to disk.
- User decisions are persisted (``RecurringStore``): "confirmed", "ended" or
  "not_recurring". Only confirmed/ended items feed projections, and only when
  active (see ``forecast_items``).
- Overrides (name, amount, cadence, next due) are stored beside the decision.
  Detection never overwrites them. Detected amount changes are surfaced as an
  amount review (no override) or a conflict (override present). Only a stable
  amount (the latest three occurrences agree) is compared, so variable spend
  never triggers either.
- Limitation: a merchant with two schedules of different amounts is pooled into
  one group (see ``detect``).

Calendars
- Every occurrence is computed from the anchor date by index n, never from the
  previous occurrence, so month-end clamping cannot drift. Monthly, quarterly and
  annual items clamp the day to the length of the target month.

Store
- ``<data.categorized>/.recurring.json``, schema version 1, written to a temp
  file in the same directory, fsynced, then ``os.replace``d.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import tempfile
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .financial_flows import ReconciledTransaction

CADENCES: Tuple[str, ...] = ("weekly", "fortnightly", "monthly", "quarterly", "annual")
CADENCE_LABELS: Dict[str, str] = {
    "weekly": "Weekly",
    "fortnightly": "Fortnightly",
    "monthly": "Monthly",
    "quarterly": "Quarterly",
    "annual": "Annual",
}
PERIODS_PER_YEAR: Dict[str, int] = {
    "weekly": 52,
    "fortnightly": 26,
    "monthly": 12,
    "quarterly": 4,
    "annual": 1,
}
# Nominal cadence length used only for the stale test.
NOMINAL_PERIOD_DAYS: Dict[str, int] = {
    "weekly": 7,
    "fortnightly": 14,
    "monthly": 31,
    "quarterly": 92,
    "annual": 366,
}
# Accepted gap range (days) between consecutive occurrences for each cadence.
GAP_RANGES: Dict[str, Tuple[int, int]] = {
    "weekly": (5, 9),
    "fortnightly": (12, 16),
    "monthly": (27, 35),
    "quarterly": (84, 100),
    "annual": (350, 380),
}
MONTHS_PER_CADENCE: Dict[str, int] = {"monthly": 1, "quarterly": 3, "annual": 12}
DAYS_PER_CADENCE: Dict[str, int] = {"weekly": 7, "fortnightly": 14}
MIN_OCCURRENCES = 3
MIN_GAP_CONSISTENCY = 0.75
STALE_GRACE_DAYS = 7
MAX_NAME_LENGTH = 80
MAX_AMOUNT = Decimal("1000000")
PENCE = Decimal("0.01")

KIND_BILL = "bill"
KIND_INCOME = "income"
KINDS: Tuple[str, ...] = (KIND_BILL, KIND_INCOME)

DECISION_CONFIRMED = "confirmed"
DECISION_ENDED = "ended"
DECISION_NOT_RECURRING = "not_recurring"
DECISIONS: Tuple[str, ...] = (
    DECISION_CONFIRMED,
    DECISION_ENDED,
    DECISION_NOT_RECURRING,
)

STATUS_CANDIDATE = "candidate"
STATUS_ACTIVE = "active"
STATUS_STALE = "stale"
STATUS_ENDED = "ended"

SCHEMA_VERSION = 1
STORE_FILENAME = ".recurring.json"


class StoreError(ValueError):
    """Raised when the recurring store file exists but is malformed. Nothing is written."""


class SchemaVersionError(StoreError):
    """Raised when the recurring store was written by an unknown schema version."""


# ---------------------------------------------------------------------------
# Money and calendar
# ---------------------------------------------------------------------------


def format_money(value: Optional[Decimal]) -> str:
    """Pounds with two decimal places and a single £ symbol."""
    if value is None:
        return "—"
    quantised = Decimal(value).quantize(PENCE, rounding=ROUND_HALF_UP)
    sign = "-" if quantised < 0 else ""
    return f"{sign}£{abs(quantised):,.2f}"


def monthly_equivalent(amount: Decimal, cadence: str) -> Decimal:
    """Monthly equivalent in pence: amount x periods-per-year / 12."""
    _check_cadence(cadence)
    value = Decimal(amount) * PERIODS_PER_YEAR[cadence] / Decimal(12)
    return value.quantize(PENCE, rounding=ROUND_HALF_UP)


def occurrence(anchor: date, cadence: str, n: int) -> date:
    """The n-th occurrence (n = 0 is the anchor), computed from the anchor only."""
    _check_cadence(cadence)
    if cadence in DAYS_PER_CADENCE:
        return anchor + timedelta(days=DAYS_PER_CADENCE[cadence] * n)
    months = MONTHS_PER_CADENCE[cadence] * n
    total = anchor.month - 1 + months
    year = anchor.year + total // 12
    month = total % 12 + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def next_occurrence(anchor: date, cadence: str, today: date) -> date:
    """First occurrence on or after ``today``."""
    _check_cadence(cadence)
    if today <= anchor:
        return anchor
    if cadence in DAYS_PER_CADENCE:
        step = DAYS_PER_CADENCE[cadence]
        n = -(-(today - anchor).days // step)  # ceiling division
    else:
        step = MONTHS_PER_CADENCE[cadence]
        months_between = (today.year - anchor.year) * 12 + (today.month - anchor.month)
        n = max(0, months_between // step - 1)
    while occurrence(anchor, cadence, n) < today:
        n += 1
    while n > 0 and occurrence(anchor, cadence, n - 1) >= today:
        n -= 1
    return occurrence(anchor, cadence, n)


def is_stale(last_seen: Optional[date], cadence: str, today: date) -> bool:
    """True when the last occurrence is more than one period plus grace before today."""
    if last_seen is None:
        return True
    limit = NOMINAL_PERIOD_DAYS[cadence] + STALE_GRACE_DAYS
    return (today - last_seen).days > limit


def _check_cadence(cadence: str) -> None:
    if cadence not in PERIODS_PER_YEAR:
        raise ValueError(f"unknown cadence {cadence!r}")


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Detected:
    id: str
    kind: str
    key: str
    name: str
    cadence: str
    amount: Decimal  # median of observed amounts, positive, to pence
    anchor: date  # first observed occurrence
    last_seen: date
    occurrences: int
    # Amount shared by the most recent MIN_OCCURRENCES occurrences, or None when
    # those recent amounts disagree (variable spend). Only a stable amount is
    # ever compared against an accepted or overridden amount.
    stable_amount: Optional[Decimal] = None

    @property
    def current_amount(self) -> Decimal:
        """The amount to accept: the stable recent amount, else the median."""
        return self.stable_amount if self.stable_amount is not None else self.amount


def item_id(kind: str, key: str) -> str:
    digest = hashlib.sha256(f"{kind}|{key}".encode("utf-8")).hexdigest()
    return f"rec-{digest[:16]}"


def normalise_key(name: str) -> str:
    """Upper-case alphanumeric tokens. Pure-digit tokens (reference numbers) are dropped.

    Tokens that mix letters and digits are kept whole, so ``O2`` never collapses to ``O``.
    """
    tokens = re.split(r"[^A-Za-z0-9]+", name.upper())
    return " ".join(t for t in tokens if t and not t.isdigit())


def _eligible_occurrences(
    transactions: Iterable[ReconciledTransaction],
) -> List[Tuple[str, str, str, date, Decimal]]:
    rows = []
    for tx in transactions:
        if tx.confidence != "confident" or not tx.merchant:
            continue
        amount = tx.amount.amount
        if tx.flow == "spending" and amount < 0:
            kind, magnitude = KIND_BILL, -amount
        elif tx.flow == "income" and amount > 0:
            kind, magnitude = KIND_INCOME, amount
        else:
            continue
        key = normalise_key(tx.merchant)
        if not key:
            continue
        rows.append((kind, key, tx.merchant.strip(), tx.posted_on, magnitude))
    return rows


def classify_cadence(dates: List[date]) -> Optional[str]:
    """Cadence whose gap range holds for at least MIN_GAP_CONSISTENCY of the gaps."""
    if len(dates) < MIN_OCCURRENCES:
        return None
    ordered = sorted(dates)
    gaps = [(b - a).days for a, b in zip(ordered, ordered[1:])]
    for cadence in CADENCES:
        lo, hi = GAP_RANGES[cadence]
        hits = sum(1 for g in gaps if lo <= g <= hi)
        if hits >= MIN_GAP_CONSISTENCY * len(gaps):
            return cadence
    return None


def _stable_recent_amount(
    entries: List[Tuple[date, Decimal, str]],
) -> Optional[Decimal]:
    """Amount shared by the latest MIN_OCCURRENCES entries, or None if they disagree."""
    recent = [a for _d, a, _l in sorted(entries, key=lambda e: e[0])[-MIN_OCCURRENCES:]]
    if len(recent) < MIN_OCCURRENCES or len(set(recent)) != 1:
        return None
    return Decimal(recent[0]).quantize(PENCE, rounding=ROUND_HALF_UP)


def detect(transactions: Iterable[ReconciledTransaction]) -> List[Detected]:
    """Detect candidate bills and income from every eligible reconciled row.

    Known limitation: items are keyed by kind and normalised merchant only. Two
    visibly different schedules at the same merchant (for example a monthly
    charge and an annual charge) are pooled into one group. The cadence test then
    usually fails and nothing is offered, but a pooled group can occasionally
    classify as one cadence with a median that matches neither schedule. Review
    such candidates before confirming them.
    """
    groups: Dict[Tuple[str, str], List[Tuple[date, Decimal, str]]] = defaultdict(list)
    for kind, key, label, posted_on, magnitude in _eligible_occurrences(transactions):
        groups[(kind, key)].append((posted_on, magnitude, label))

    detected: List[Detected] = []
    for (kind, key), entries in groups.items():
        dates = [d for d, _a, _l in entries]
        cadence = classify_cadence(dates)
        if cadence is None:
            continue
        amounts = sorted(a for _d, a, _l in entries)
        middle = len(amounts) // 2
        if len(amounts) % 2:
            median = amounts[middle]
        else:
            median = (amounts[middle - 1] + amounts[middle]) / 2
        labels = Counter(label for _d, _a, label in entries)
        name = sorted(labels.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        detected.append(
            Detected(
                id=item_id(kind, key),
                kind=kind,
                key=key,
                name=name,
                cadence=cadence,
                amount=Decimal(median).quantize(PENCE, rounding=ROUND_HALF_UP),
                anchor=min(dates),
                last_seen=max(dates),
                occurrences=len(dates),
                stable_amount=_stable_recent_amount(entries),
            )
        )
    detected.sort(key=lambda d: (d.kind, d.name.lower(), d.id))
    return detected


# ---------------------------------------------------------------------------
# Decisions and overrides
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Override:
    name: Optional[str] = None
    amount: Optional[Decimal] = None
    # Detected amount when the amount override was last set or kept.
    base_amount: Optional[Decimal] = None
    cadence: Optional[str] = None
    anchor: Optional[date] = None  # set from the edited next-due date

    def is_empty(self) -> bool:
        return all(
            v is None
            for v in (
                self.name,
                self.amount,
                self.base_amount,
                self.cadence,
                self.anchor,
            )
        )


@dataclass(frozen=True)
class Record:
    id: str
    kind: str
    key: str
    decision: str
    label: str
    accepted_amount: Optional[Decimal] = None
    accepted_cadence: Optional[str] = None
    accepted_anchor: Optional[date] = None
    override: Override = field(default_factory=Override)


@dataclass(frozen=True)
class Item:
    """A candidate or decided item with effective values for display and projection."""

    id: str
    kind: str
    name: str
    decision: Optional[str]  # None while a candidate
    status: str  # candidate | active | stale | ended
    amount: Decimal
    cadence: str
    anchor: date
    next_due: Optional[date]
    monthly: Decimal
    detected_amount: Optional[Decimal]
    last_seen: Optional[date]
    occurrences: int
    edited: Tuple[str, ...] = ()
    conflict: bool = False  # override present and detected amount has since changed
    amount_review: bool = False  # confirmed, no override, detected amount has changed
    stale_candidate: bool = False
    variable_amount: bool = (
        False  # recent occurrences disagree; amount changes not tracked
    )


def _changed_from(det: Optional[Detected], base: Optional[Decimal]) -> bool:
    """True only when the detected amount is stable and differs from ``base``.

    Variable spend never triggers a conflict or amount review, so unrelated
    shopping totals cannot move a confirmed bill.
    """
    return (
        det is not None
        and base is not None
        and det.stable_amount is not None
        and det.stable_amount != base
    )


def _accepted_or_detected(det: Optional[Detected], rec: Optional[Record]):
    if rec is not None and rec.decision in (DECISION_CONFIRMED, DECISION_ENDED):
        return (
            rec.accepted_amount
            if rec.accepted_amount is not None
            else (det.amount if det else None),
            rec.accepted_cadence or (det.cadence if det else None),
            rec.accepted_anchor or (det.anchor if det else None),
        )
    return (
        det.amount if det else None,
        det.cadence if det else None,
        det.anchor if det else None,
    )


def build_items(
    detected: Iterable[Detected], records: Mapping[str, Record], today: date
) -> List[Item]:
    """Combine candidates and decided records into effective items (not_recurring hidden)."""
    detected_by_id = {d.id: d for d in detected}
    items: List[Item] = []
    seen = set()
    for det in detected_by_id.values():
        seen.add(det.id)
        rec = records.get(det.id)
        if rec is not None and rec.decision == DECISION_NOT_RECURRING:
            continue
        items.append(_make_item(det, rec, today))
    for rec_id, rec in records.items():
        if rec_id in seen or rec.decision == DECISION_NOT_RECURRING:
            continue
        items.append(_make_item(None, rec, today))
    items.sort(
        key=lambda i: (i.kind, i.status == STATUS_CANDIDATE, i.name.lower(), i.id)
    )
    return items


def _make_item(det: Optional[Detected], rec: Optional[Record], today: date) -> Item:
    kind = det.kind if det else rec.kind
    override = rec.override if rec else Override()
    base_amount, base_cadence, base_anchor = _accepted_or_detected(det, rec)
    amount = override.amount if override.amount is not None else base_amount
    cadence = override.cadence or base_cadence
    anchor = override.anchor or base_anchor
    name = override.name or (rec.label if rec else det.name)
    if amount is None or cadence is None or anchor is None:
        raise ValueError(f"item {name!r} has no amount, cadence or anchor")

    edited = []
    if override.name is not None:
        edited.append("name")
    if override.amount is not None:
        edited.append("amount")
    if override.cadence is not None:
        edited.append("cadence")
    if override.anchor is not None:
        edited.append("next due")

    conflict = bool(
        rec is not None
        and override.amount is not None
        and _changed_from(det, override.base_amount)
    )
    confirmed = rec is not None and rec.decision in (DECISION_CONFIRMED, DECISION_ENDED)
    amount_review = bool(
        confirmed
        and override.amount is None
        and rec.accepted_amount is not None
        and _changed_from(det, rec.accepted_amount)
    )
    variable_amount = det is not None and det.stable_amount is None
    last_seen = det.last_seen if det else None
    occurrences = det.occurrences if det else 0
    detected_amount = det.amount if det else None

    stale = is_stale(last_seen, cadence, today)
    if rec is None:
        # A stale candidate has no evidence it still recurs: never project a due date.
        status = STATUS_CANDIDATE
        next_due = None if stale else next_occurrence(anchor, cadence, today)
    elif rec.decision == DECISION_ENDED:
        status, next_due = STATUS_ENDED, None
    elif stale:
        status, next_due = STATUS_STALE, None
    else:
        status, next_due = STATUS_ACTIVE, next_occurrence(anchor, cadence, today)

    stale_candidate = rec is None and stale
    return Item(
        id=det.id if det else rec.id,
        kind=kind,
        name=name,
        decision=rec.decision if rec else None,
        status=status,
        amount=amount,
        cadence=cadence,
        anchor=anchor,
        next_due=next_due,
        monthly=monthly_equivalent(amount, cadence),
        detected_amount=detected_amount,
        last_seen=last_seen,
        occurrences=occurrences,
        edited=tuple(edited),
        conflict=conflict,
        amount_review=amount_review,
        stale_candidate=stale_candidate,
        variable_amount=variable_amount,
    )


def confirmed_items(items: Iterable[Item]) -> List[Item]:
    """Confirmed and ended items with monthly equivalents. Candidates never appear."""
    return [i for i in items if i.decision in (DECISION_CONFIRMED, DECISION_ENDED)]


def forecast_items(items: Iterable[Item]) -> List[Item]:
    """Items that may feed forecasts: confirmed, active, and not awaiting amount review."""
    return [
        i
        for i in items
        if i.decision == DECISION_CONFIRMED
        and i.status == STATUS_ACTIVE
        and not i.amount_review
    ]


# ---------------------------------------------------------------------------
# Actions (pure: return new Record values, validated)
# ---------------------------------------------------------------------------


def _record_from_detected(det: Detected, decision: str) -> Record:
    return Record(
        id=det.id,
        kind=det.kind,
        key=det.key,
        decision=decision,
        label=det.name,
        accepted_amount=det.current_amount,
        accepted_cadence=det.cadence,
        accepted_anchor=det.anchor,
    )


def confirm(det: Detected, existing: Optional[Record] = None) -> Record:
    if existing is not None and existing.decision in (
        DECISION_CONFIRMED,
        DECISION_ENDED,
    ):
        return replace(existing, decision=DECISION_CONFIRMED)
    return _record_from_detected(det, DECISION_CONFIRMED)


def mark_not_recurring(det: Detected) -> Record:
    return Record(
        id=det.id,
        kind=det.kind,
        key=det.key,
        decision=DECISION_NOT_RECURRING,
        label=det.name,
    )


def end(rec: Record) -> Record:
    return replace(rec, decision=DECISION_ENDED)


def reactivate(rec: Record) -> Record:
    return replace(rec, decision=DECISION_CONFIRMED)


def use_detected_amount(det: Detected, rec: Record) -> Record:
    """Accept the current detected amount and drop any amount override."""
    override = replace(rec.override, amount=None, base_amount=None)
    return replace(rec, accepted_amount=det.current_amount, override=override)


def keep_override_amount(det: Detected, rec: Record) -> Record:
    """Keep the override and acknowledge the current detected amount as its base."""
    return replace(rec, override=replace(rec.override, base_amount=det.current_amount))


def accept_detected_amount(det: Detected, rec: Record) -> Record:
    """Confirm a changed detected amount that had no override."""
    return replace(rec, accepted_amount=det.current_amount)


@dataclass(frozen=True)
class EditValues:
    name: str
    amount: str
    cadence: str
    next_due: str


def parse_edit(values: EditValues) -> Dict[str, Any]:
    """Validate raw form text. Raises ValueError with a user-facing message."""
    name = (values.name or "").strip()
    if not name:
        raise ValueError("Name is required.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"Name must be {MAX_NAME_LENGTH} characters or fewer.")
    text = (values.amount or "").strip().replace("£", "").replace(",", "")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError("Amount must be a number, for example 50.00.") from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Amount must be greater than zero.")
    if amount > MAX_AMOUNT:
        raise ValueError("Amount is too large.")
    if amount.as_tuple().exponent < -2:
        raise ValueError("Amount can have at most two decimal places.")
    amount = amount.quantize(PENCE)
    if values.cadence not in PERIODS_PER_YEAR:
        raise ValueError("Choose a cadence from the list.")
    try:
        next_due = date.fromisoformat((values.next_due or "").strip())
    except ValueError:
        raise ValueError("Next due must be a valid date (YYYY-MM-DD).") from None
    return {
        "name": name,
        "amount": amount,
        "cadence": values.cadence,
        "next_due": next_due,
    }


def display_next_due(item: Item, today: date) -> date:
    """Next due shown in the edit form, even when the item is stale or ended."""
    return item.next_due or next_occurrence(item.anchor, item.cadence, today)


def apply_edit(
    det: Optional[Detected],
    rec: Record,
    edit: Mapping[str, Any],
    today: date,
) -> Record:
    """Store only differences from the item's effective values as overrides.

    An edit to a candidate confirms it, so the edited values take effect.
    """
    current = next(
        i
        for i in build_items([det] if det else [], {rec.id: rec}, today)
        if i.id == rec.id
    )
    override = rec.override

    name_override = None if edit["name"] == current.name else edit["name"]
    if edit["amount"] == current.amount:
        # Form shows the effective amount: an existing override stays as it is.
        amount_override, base_for_amount = override.amount, override.base_amount
    else:
        amount_override = edit["amount"]
        base_for_amount = det.current_amount if det else None
    cadence_override = None if edit["cadence"] == current.cadence else edit["cadence"]
    # Unchanged means equal to the next due under the edited cadence from the current anchor.
    unchanged_due = next_occurrence(current.anchor, edit["cadence"], today)
    anchor_override = None if edit["next_due"] == unchanged_due else edit["next_due"]

    new_override = Override(
        name=name_override,
        amount=amount_override,
        base_amount=base_for_amount,
        cadence=cadence_override,
        anchor=anchor_override,
    )
    if rec.decision in (DECISION_CONFIRMED, DECISION_ENDED):
        return replace(rec, override=new_override)
    return replace(rec, decision=DECISION_CONFIRMED, override=new_override)


def clear_overrides(rec: Record) -> Record:
    return replace(rec, override=Override())


# ---------------------------------------------------------------------------
# JSON store
# ---------------------------------------------------------------------------


def _dec(value: Any, field_name: str) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise StoreError(f"{field_name} must be a decimal string")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        raise StoreError(f"{field_name} is not a number") from None
    if not parsed.is_finite():
        raise StoreError(f"{field_name} is not finite")
    return parsed


def _iso_date(value: Any, field_name: str) -> Optional[date]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise StoreError(f"{field_name} must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise StoreError(f"{field_name} is not a valid date") from None


def _optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    raise StoreError(f"{field_name} must be a string")


def _optional_cadence(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if value not in PERIODS_PER_YEAR:
        raise StoreError(f"{field_name} is not a known cadence")
    return value


def _record_to_dict(rec: Record) -> Dict[str, Any]:
    o = rec.override
    return {
        "kind": rec.kind,
        "key": rec.key,
        "decision": rec.decision,
        "label": rec.label,
        "acceptedAmount": None
        if rec.accepted_amount is None
        else str(rec.accepted_amount),
        "acceptedCadence": rec.accepted_cadence,
        "acceptedAnchor": rec.accepted_anchor.isoformat()
        if rec.accepted_anchor
        else None,
        "override": {
            "name": o.name,
            "amount": None if o.amount is None else str(o.amount),
            "baseAmount": None if o.base_amount is None else str(o.base_amount),
            "cadence": o.cadence,
            "anchor": o.anchor.isoformat() if o.anchor else None,
        },
    }


def _dict_to_record(rec_id: str, data: Any) -> Record:
    """Strictly validate one stored record. Any problem raises StoreError."""
    if not isinstance(data, dict):
        raise StoreError(f"record {rec_id} is not an object")
    o = data.get("override") or {}
    if not isinstance(o, dict):
        raise StoreError(f"record {rec_id} override is not an object")
    kind = data.get("kind")
    decision = data.get("decision")
    key = data.get("key")
    label = data.get("label")
    if kind not in KINDS:
        raise StoreError(f"record {rec_id} has an unknown kind")
    if decision not in DECISIONS:
        raise StoreError(f"record {rec_id} has an unknown decision")
    if not isinstance(key, str) or not key or not isinstance(label, str) or not label:
        raise StoreError(f"record {rec_id} is missing its key or label")
    if item_id(kind, key) != rec_id:
        raise StoreError(f"record {rec_id} does not match its kind and key")
    return Record(
        id=rec_id,
        kind=kind,
        key=key,
        decision=decision,
        label=label,
        accepted_amount=_dec(data.get("acceptedAmount"), "acceptedAmount"),
        accepted_cadence=_optional_cadence(
            data.get("acceptedCadence"), "acceptedCadence"
        ),
        accepted_anchor=_iso_date(data.get("acceptedAnchor"), "acceptedAnchor"),
        override=Override(
            name=_optional_str(o.get("name"), "override.name"),
            amount=_dec(o.get("amount"), "override.amount"),
            base_amount=_dec(o.get("baseAmount"), "override.baseAmount"),
            cadence=_optional_cadence(o.get("cadence"), "override.cadence"),
            anchor=_iso_date(o.get("anchor"), "override.anchor"),
        ),
    )


class RecurringStore:
    """Versioned, atomic JSON store for user decisions on recurring items.

    Only decided records are written. Candidates are never persisted.

    Failure policy: a file that cannot be parsed or validated raises
    ``StoreError`` (or ``SchemaVersionError``) from ``read``. Writes first read and
    validate the existing file, so a malformed store is never overwritten.

    Concurrency: ``put`` and ``delete`` serialise read-modify-write within this
    process with a lock. Separate processes are not coordinated; the last
    atomic replace wins.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def read(self) -> Dict[str, Record]:
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StoreError(f"{self.path} is not valid JSON: {exc}") from None
        if not isinstance(doc, dict) or doc.get("schemaVersion") != SCHEMA_VERSION:
            raise SchemaVersionError(
                f"unsupported recurring schema in {self.path}: {doc.get('schemaVersion') if isinstance(doc, dict) else None!r}"
            )
        items = doc.get("items")
        if not isinstance(items, dict):
            raise StoreError(f"{self.path} has no valid items object")
        return {
            rec_id: _dict_to_record(rec_id, data)
            for rec_id, data in sorted(items.items())
        }

    def write(self, records: Mapping[str, Record]) -> None:
        decided = {
            rec_id: _record_to_dict(rec)
            for rec_id, rec in sorted(records.items())
            if rec.decision in DECISIONS
        }
        doc = {"schemaVersion": SCHEMA_VERSION, "items": decided}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".recurring-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(doc, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def put(self, rec: Record) -> None:
        with self._lock:
            records = self.read()
            records[rec.id] = rec
            self.write(records)

    def delete(self, rec_id: str) -> None:
        with self._lock:
            records = self.read()
            records.pop(rec_id, None)
            self.write(records)
