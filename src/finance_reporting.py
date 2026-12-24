"""Adapter from legacy dashboard rows to ``financial_flows.reconcile_period``.

Only this module converts untyped dashboard dicts. Amounts use ``Decimal(str(x))``
here and nowhere else. Malformed or missing input raises ``ValueError`` naming the
row index and field; it is never silently dropped.

Row keys (dashboard shape): ``account_id``, ``date``, ``amount`` and
``description`` are required. Optional: ``category``, ``payment_method``,
``account``, ``account_kind`` ("credit_card" or "liability"), ``flow_hint``,
``related_account_id``, ``settled_on``.

Rules
- Card accounts: ``account_kind`` in {"credit_card", "liability"}, or the
  payment_method/account text names American Express (AMEX). StatementCoverage
  exposes no public account kind, so row fields are the only card evidence.
- Income: a positive bank row whose category or subcategory is salary/dividends/interest/
  other_income gets flow_hint "income". A positive row in category refunds/refund
  gets "refund" (card or bank). Other positive rows stay unhinted.
- Card payments are derived only from evidence: an Amex "PAYMENT RECEIVED" credit
  on a card account, plus exactly one unhinted bank debit of the same amount that
  names the card, within PAYMENT_MATCH_WINDOW_DAYS, unique in both directions.
  Then the debit becomes a verified card movement and the card credit is ignored.
  This match does not infer which statement the payment settles. Anything else produces a
  warning and no derived payment. An explicit row flow_hint is used as given.
- Card completeness comes from ``coverage.coverage_report()`` completeMonths.
  Without coverage no card month is complete.
- Duplicates: identical rows are kept. Each gets a content hash plus occurrence
  index in input order, so the ref is stable for the same import.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .financial_flows import (
    FLOW_HINTS,
    Correction,
    ReconciledPeriod,
    Transaction,
    assign_fingerprints,
    base_key,
    make_fingerprint,
    reconcile_period,
)

PAYMENT_MATCH_WINDOW_DAYS = 5
PAYMENT_RECEIVED = "PAYMENT RECEIVED"
CARD_MARKERS = ("AMEX", "AMERICAN EXPRESS")
CARD_ACCOUNT_KINDS = frozenset({"credit_card", "liability"})
INCOME_CATEGORIES = frozenset({"salary", "dividends", "interest", "other_income"})
REFUND_CATEGORIES = frozenset({"refunds", "refund"})


@dataclass(frozen=True)
class ImportedReconciliation:
    period: ReconciledPeriod
    # Human-readable notes: ambiguous or unmatched card payments, missing coverage.
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _Row:
    index: int
    account_id: str
    is_card: bool
    posted_on: date
    amount: Decimal
    description: str
    flow_hint: Optional[str]
    related_account_id: Optional[str]
    settled_on: Optional[date]
    category: Optional[str]
    merchant: Optional[str]


def reconcile_imported_period(
    rows: Iterable[Mapping[str, Any]],
    *,
    start: date,
    end: date,
    coverage: Any = None,
    overrides: Sequence[Correction] = (),
) -> ImportedReconciliation:
    """Reconcile one period from legacy rows, using the full row history.

    ``coverage`` is an optional ``StatementCoverage``. Its completeMonths decide
    which card months are complete. ``overrides`` are user corrections.
    Raises ValueError or TypeError on malformed input.
    """
    if not isinstance(start, date) or not isinstance(end, date):
        raise TypeError("start and end must be date objects")
    if end < start:
        raise ValueError("end must not be before start")
    if isinstance(rows, (str, bytes, Mapping)):
        raise TypeError("rows must be an iterable of mappings")

    warnings: list[str] = []
    parsed = [_parse_row(i, row) for i, row in enumerate(rows)]
    derived, ignored = _derive_card_payments(parsed, warnings)

    txs: list[Transaction] = []
    occurrences: Counter[str] = Counter()
    index_to_txid: dict[int, str] = {}
    for r in parsed:
        hint, related, settled = r.flow_hint, r.related_account_id, r.settled_on
        if r.index in derived:
            related = derived[r.index]
            hint = "verified_card_payment"
        probe = Transaction(
            tx_id="",
            account_id=r.account_id,
            account_kind="credit_card" if r.is_card else "bank",
            posted_on=r.posted_on,
            amount=r.amount,
            description=r.description,
            source_ref="",
            import_batch_id="legacy-import",
            flow_hint=hint,
            related_account_id=related,
            settled_on=settled,
            category=r.category,
            merchant=r.merchant,
        )
        base = base_key(probe)
        ref = make_fingerprint(base, occurrences[base])
        occurrences[base] += 1
        tx = replace(probe, tx_id=ref, source_ref=ref)
        txs.append(tx)
        index_to_txid[r.index] = ref

    fps = assign_fingerprints(txs)
    derived_overrides = tuple(
        Correction(
            correction_id=f"derived-card-payment:{fps[index_to_txid[i]]}",
            fingerprint=fps[index_to_txid[i]],
            kind="ignore",
        )
        for i in sorted(ignored)
    )

    if coverage is None:
        warnings.append(
            "No statement coverage supplied; card purchases are counted provisionally."
        )
    period = reconcile_period(
        txs,
        start=start,
        end=end,
        card_complete=_complete_months(coverage),
        overrides=(*derived_overrides, *overrides),
    )
    return ImportedReconciliation(period=period, warnings=tuple(warnings))


# --- Adapter ---------------------------------------------------------------


def _parse_row(index: int, row: object) -> _Row:
    if not isinstance(row, Mapping):
        raise ValueError(f"row {index}: expected a mapping, got {type(row).__name__}")
    account_id = _required_text(row, index, "account_id")
    posted_on = _parse_date(_required(row, index, "date"), index, "date")
    amount = _parse_amount(_required(row, index, "amount"), index)
    description = _required_text(row, index, "description")
    settled_on = row.get("settled_on")
    if settled_on is not None:
        settled_on = _parse_date(settled_on, index, "settled_on")
    is_card = _is_card(row)
    flow_hint = _explicit_hint(row, index)
    related = row.get("related_account_id")
    category = row.get("category")
    if category in ("unknown", "uncategorized", "transfers") or not isinstance(
        category, str
    ):
        category = None
    if flow_hint is None:
        flow_hint = _category_hint(row.get("subcategory") or category, amount, is_card)
    if flow_hint == "card_payment" and not related:
        raise ValueError(f"row {index}: card_payment needs related_account_id")
    return _Row(
        index=index,
        account_id=account_id,
        is_card=is_card,
        posted_on=posted_on,
        amount=amount,
        description=description,
        flow_hint=flow_hint,
        related_account_id=str(related) if related else None,
        settled_on=settled_on,
        category=category,
        merchant=row.get("merchant"),
    )


def _required(row: Mapping[str, Any], index: int, key: str) -> Any:
    value = row.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"row {index}: missing {key}")
    return value


def _required_text(row: Mapping[str, Any], index: int, key: str) -> str:
    value = _required(row, index, key)
    if not isinstance(value, str):
        raise ValueError(f"row {index}: {key} must be text, got {type(value).__name__}")
    return value.strip() if key == "account_id" else value


def _parse_date(value: object, index: int, key: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).date()
        except ValueError:
            pass
    raise ValueError(f"row {index}: malformed {key} {value!r}")


def _parse_amount(value: object, index: int) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"row {index}: malformed amount {value!r}")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"row {index}: malformed amount {value!r}") from None
    if not amount.is_finite():
        raise ValueError(f"row {index}: non-finite amount {value!r}")
    return amount


def _is_card(row: Mapping[str, Any]) -> bool:
    kind = row.get("account_kind")
    if isinstance(kind, str) and kind.strip().lower() in CARD_ACCOUNT_KINDS:
        return True
    text = f"{row.get('payment_method') or ''} {row.get('account') or ''}"
    return _names_card(text)


def _names_card(text: str) -> bool:
    upper = text.upper()
    return any(marker in upper for marker in CARD_MARKERS)


def _explicit_hint(row: Mapping[str, Any], index: int) -> Optional[str]:
    hint = row.get("flow_hint")
    if hint is None:
        return None
    if hint not in FLOW_HINTS:
        raise ValueError(f"row {index}: unknown flow_hint {hint!r}")
    return hint


def _category_hint(category: object, amount: Decimal, is_card: bool) -> Optional[str]:
    if amount <= 0 or not isinstance(category, str):
        return None
    key = category.strip().lower()
    if key in REFUND_CATEGORIES:
        return "refund"
    if key in INCOME_CATEGORIES and not is_card:
        return "income"
    return None


# --- Card payment derivation ----------------------------------------------


def _derive_card_payments(
    rows: Sequence[_Row], warnings: list[str]
) -> tuple[dict[int, str], set[int]]:
    """Return (debit index -> card account, ignored credit indexes)."""
    received = [
        r
        for r in rows
        if r.is_card
        and r.amount > 0
        and r.flow_hint is None
        and PAYMENT_RECEIVED in r.description.upper()
    ]
    debits = [
        r
        for r in rows
        if not r.is_card
        and r.amount < 0
        and r.flow_hint is None
        and _names_card(r.description)
    ]

    def fits(p: _Row, d: _Row) -> bool:
        return (
            d.amount == -p.amount
            and abs((d.posted_on - p.posted_on).days) <= PAYMENT_MATCH_WINDOW_DAYS
        )

    candidates = {p.index: [d for d in debits if fits(p, d)] for p in received}
    debit_claims: Counter[int] = Counter(
        d.index for ds in candidates.values() for d in ds
    )
    derived: dict[int, str] = {}
    ignored: set[int] = set()
    for p in received:
        found = candidates[p.index]
        label = f"{p.account_id} {p.posted_on.isoformat()} {p.amount}"
        if not found:
            warnings.append(
                f"Card payment received ({label}) has no matching bank debit; not counted as a payment."
            )
        elif len(found) > 1 or debit_claims[found[0].index] > 1:
            warnings.append(
                f"Ambiguous bank-to-card timing for card payment ({label}); not counted as a payment."
            )
        else:
            d = found[0]
            derived[d.index] = p.account_id
            ignored.add(p.index)
    return derived, ignored


# --- Coverage --------------------------------------------------------------


def _complete_months(coverage: Any) -> Optional[dict[str, list[tuple[int, int]]]]:
    if coverage is None:
        return None
    accounts = coverage.coverage_report()["accounts"]
    return {
        account: [(int(m[:4]), int(m[5:7])) for m in info["completeMonths"]]
        for account, info in accounts.items()
    }
