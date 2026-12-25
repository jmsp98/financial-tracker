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
- Identified card receipts (card account, "PAYMENT RECEIVED") are never income and
  never generic review. They are always ignored for totals, whether matched or not.
- Card payments from evidence only. Let a receipt's candidates be the unhinted bank
  debits of the same amount within PAYMENT_MATCH_WINDOW_DAYS. A receipt with exactly
  one candidate, where that candidate has exactly one receipt, is unique in both
  directions:
    * the debit names the card: verified card movement (non-spending, not a purchase);
    * the debit does not name the card: a PROPOSAL only. It is never deducted
      automatically. The user confirms or rejects it via ``card_payment_review``.
  Anything else produces a warning and no payment.
- A card-named bank debit with no matching receipt in the history is a card
  movement with a missing card side. It is non-spending and makes card coverage
  incomplete for the period that contains it.
- Warnings and review items are emitted only for rows posted inside the selected
  period, so history from other periods never leaks into this one.
- Card completeness comes from ``coverage.coverage_report()`` completeMonths.
  Without coverage no card month is complete.
- Duplicates: identical rows are kept. Each gets a content hash plus occurrence
  index in input order. Refs and fingerprints are deterministic for the same import.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .card_payment_review import (
    CardPaymentDecision,
    CardPaymentProposal,
    proposal_id,
)
from .financial_flows import (
    FLOW_HINTS,
    Correction,
    Money,
    ReconciledPeriod,
    ReconciledTransaction,
    ReviewItem,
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

LABEL_RECEIPT = "Card payment received – not income"
LABEL_CARD_SIDE_MISSING = "Card payment – card statement side not imported"
LABEL_PROPOSED = "Possible card payment – awaiting confirmation"
KIND_PROPOSED = "card_payment_proposed"
KIND_CARD_SIDE_MISSING = "card_side_missing"
RECEIPT_CORRECTION_PREFIX = "derived-card-receipt:"
MISSING_SIDE_CORRECTION_PREFIX = "derived-card-side-missing:"


@dataclass(frozen=True)
class ImportedReconciliation:
    period: ReconciledPeriod
    # Human-readable notes, scoped to the selected period.
    warnings: tuple[str, ...]
    # Pending proposals with a leg in the period. Confirm or reject them in
    # ``card_payment_review.CardPaymentReviewStore``, then pass decisions back in.
    card_payment_proposals: tuple[CardPaymentProposal, ...] = ()
    # proposal ids of decisions that no longer match an eligible pair. Not applied.
    stale_card_payment_decisions: tuple[str, ...] = ()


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


@dataclass(frozen=True)
class _CardPlan:
    # debit index -> card account id, for verified card movements
    verified: dict[int, str]
    # identified card receipt indexes, always ignored for totals
    receipts: frozenset[int]
    # card-named debit indexes with no card-side receipt in the history
    missing_side: frozenset[int]
    # (debit, receipt, proposal id) for pending proposals, over full history
    proposals: tuple[tuple[_Row, _Row, str], ...]
    stale: tuple[str, ...]


def reconcile_imported_period(
    rows: Iterable[Mapping[str, Any]],
    *,
    start: date,
    end: date,
    coverage: Any = None,
    overrides: Sequence[Correction] = (),
    card_payment_decisions: Sequence[CardPaymentDecision] = (),
) -> ImportedReconciliation:
    """Reconcile one period from legacy rows, using the full row history.

    ``coverage`` is an optional ``StatementCoverage``. Its completeMonths decide
    which card months are complete. ``overrides`` are user corrections.
    ``card_payment_decisions`` are the manual confirm/reject decisions from
    ``CardPaymentReviewStore.read()``. Raises ValueError or TypeError on malformed input.
    """
    if not isinstance(start, date) or not isinstance(end, date):
        raise TypeError("start and end must be date objects")
    if end < start:
        raise ValueError("end must not be before start")
    if isinstance(rows, (str, bytes, Mapping)):
        raise TypeError("rows must be an iterable of mappings")

    warnings: list[str] = []
    parsed = [_parse_row(i, row) for i, row in enumerate(rows)]
    refs, fps = _identities(parsed)
    decisions = {d.proposal_id: d for d in card_payment_decisions}
    plan = _plan_card_payments(parsed, fps, decisions, start, end, warnings)

    if coverage is None and any(r.is_card and _in(r, start, end) for r in parsed):
        warnings.append(
            "No statement coverage supplied; card purchases are counted provisionally."
        )

    txs: list[Transaction] = []
    for r in parsed:
        hint, related, settled = r.flow_hint, r.related_account_id, r.settled_on
        if r.index in plan.verified:
            related = plan.verified[r.index]
            hint = "verified_card_payment"
        txs.append(
            Transaction(
                tx_id=refs[r.index],
                account_id=r.account_id,
                account_kind="credit_card" if r.is_card else "bank",
                posted_on=r.posted_on,
                amount=r.amount,
                description=r.description,
                source_ref=refs[r.index],
                import_batch_id="legacy-import",
                flow_hint=hint,
                related_account_id=related,
                settled_on=settled,
                category=r.category,
                merchant=r.merchant,
                fingerprint=fps[r.index],
            )
        )

    derived_overrides = tuple(
        Correction(
            correction_id=f"{RECEIPT_CORRECTION_PREFIX}{fps[i]}",
            fingerprint=fps[i],
            kind="ignore",
        )
        for i in sorted(plan.receipts)
    ) + tuple(
        Correction(
            correction_id=f"{MISSING_SIDE_CORRECTION_PREFIX}{fps[i]}",
            fingerprint=fps[i],
            kind="ignore",
        )
        for i in sorted(plan.missing_side)
    )

    period = reconcile_period(
        txs,
        start=start,
        end=end,
        card_complete=_complete_months(coverage),
        overrides=(*derived_overrides, *overrides),
    )
    period = _annotate_period(period, parsed, plan, refs, fps, start, end)
    return ImportedReconciliation(
        period=period,
        warnings=tuple(warnings),
        card_payment_proposals=tuple(
            _proposal(d, p, pid, refs, fps)
            for d, p, pid in plan.proposals
            if _in(d, start, end) or _in(p, start, end)
        ),
        stale_card_payment_decisions=plan.stale,
    )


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
        merchant=row.get("merchant") or description,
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


def _in(r: _Row, start: date, end: date) -> bool:
    return start <= r.posted_on <= end


def _probe(r: _Row) -> Transaction:
    """Hint-free transaction. Its base key and ref do not depend on hints."""
    return Transaction(
        tx_id="",
        account_id=r.account_id,
        account_kind="credit_card" if r.is_card else "bank",
        posted_on=r.posted_on,
        amount=r.amount,
        description=r.description,
        source_ref="",
        import_batch_id="legacy-import",
        settled_on=r.settled_on,
        category=r.category,
        merchant=r.merchant,
    )


def _identities(parsed: Sequence[_Row]) -> tuple[dict[int, str], dict[int, str]]:
    """Return (row index -> ref, row index -> fingerprint). Both hint-independent."""
    occurrences: Counter[str] = Counter()
    probes: dict[int, Transaction] = {}
    for r in parsed:
        probe = _probe(r)
        base = base_key(probe)
        ref = make_fingerprint(base, occurrences[base])
        occurrences[base] += 1
        probes[r.index] = replace(probe, tx_id=ref, source_ref=ref)
    fps = assign_fingerprints(probes.values())
    refs = {i: t.tx_id for i, t in probes.items()}
    return refs, {i: fps[t.tx_id] for i, t in probes.items()}


# --- Card payment planning --------------------------------------------------


def _plan_card_payments(
    parsed: Sequence[_Row],
    fps: Mapping[int, str],
    decisions: Mapping[str, CardPaymentDecision],
    start: date,
    end: date,
    warnings: list[str],
) -> _CardPlan:
    receipts = [
        r
        for r in parsed
        if r.is_card
        and r.amount > 0
        and r.flow_hint is None
        and PAYMENT_RECEIVED in r.description.upper()
    ]
    debits = [
        r for r in parsed if not r.is_card and r.amount < 0 and r.flow_hint is None
    ]

    def fits(p: _Row, d: _Row) -> bool:
        return (
            d.amount == -p.amount
            and abs((d.posted_on - p.posted_on).days) <= PAYMENT_MATCH_WINDOW_DAYS
        )

    def scoped(p: _Row) -> bool:
        return _in(p, start, end)

    candidates = {p.index: [d for d in debits if fits(p, d)] for p in receipts}
    claims: Counter[int] = Counter(d.index for ds in candidates.values() for d in ds)
    verified: dict[int, str] = {}
    eligible: dict[str, tuple[_Row, _Row]] = {}  # pid -> (debit, receipt), unguarded
    for p in receipts:
        found = candidates[p.index]
        label = f"{p.account_id} {p.posted_on.isoformat()} {p.amount}"
        if not found:
            if scoped(p):
                warnings.append(
                    f"Card payment received ({label}) has no matching bank debit; not counted as a payment."
                )
            continue
        if len(found) > 1 or claims[found[0].index] > 1:
            if scoped(p):
                warnings.append(
                    f"Ambiguous bank-to-card timing for card payment ({label}); not counted as a payment."
                )
            continue
        d = found[0]
        if _names_card(d.description):
            verified[d.index] = p.account_id
        else:
            pid = proposal_id(fps[d.index], fps[p.index])
            eligible[pid] = (d, p)

    proposals: list[tuple[_Row, _Row, str]] = []
    for pid, (d, p) in sorted(eligible.items()):
        decision = decisions.get(pid)
        if decision is None:
            proposals.append((d, p, pid))
        elif decision.decision == "confirm":
            verified[d.index] = p.account_id
        # "reject": never proposed again and never applied.

    stale = tuple(sorted(pid for pid in decisions if pid not in eligible))

    missing = [
        d.index
        for d in debits
        if _names_card(d.description) and not any(fits(p, d) for p in receipts)
    ]
    by_index = {r.index: r for r in parsed}
    for i in missing:
        d = by_index[i]
        if _in(d, start, end):
            warnings.append(
                f"Card-named payment from {d.account_id} on {d.posted_on.isoformat()} has no "
                "card-side import; not counted as spending, but card coverage for this period is incomplete."
            )

    return _CardPlan(
        verified=verified,
        receipts=frozenset(r.index for r in receipts),
        missing_side=frozenset(missing),
        proposals=tuple(proposals),
        stale=stale,
    )


def _proposal(
    d: _Row,
    p: _Row,
    pid: str,
    refs: Mapping[int, str],
    fps: Mapping[int, str],
) -> CardPaymentProposal:
    return CardPaymentProposal(
        proposal_id=pid,
        outflow_fingerprint=fps[d.index],
        inflow_fingerprint=fps[p.index],
        amount=abs(d.amount),
        outflow_on=d.posted_on,
        inflow_on=p.posted_on,
        outflow_source_ref=refs[d.index],
        inflow_source_ref=refs[p.index],
        card_account_id=p.account_id,
        outflow_description=d.description,
        inflow_description=p.description,
    )


def _annotate_period(
    period: ReconciledPeriod,
    parsed: Sequence[_Row],
    plan: _CardPlan,
    refs: Mapping[int, str],
    fps: Mapping[int, str],
    start: date,
    end: date,
) -> ReconciledPeriod:
    """Label receipts and card-side-missing rows, and add period-scoped review items."""
    receipt_fps = {fps[i] for i in plan.receipts}
    missing_fps = {fps[i] for i in plan.missing_side}
    by_index = {r.index: r for r in parsed}
    rows: list[ReconciledTransaction] = []
    for row in period.transactions:
        if (
            row.fingerprint in receipt_fps
            and row.correction_id == f"{RECEIPT_CORRECTION_PREFIX}{row.fingerprint}"
        ):
            row = replace(row, label=LABEL_RECEIPT)
        elif (
            row.fingerprint in missing_fps
            and row.correction_id
            == f"{MISSING_SIDE_CORRECTION_PREFIX}{row.fingerprint}"
        ):
            row = replace(
                row,
                flow="card_payment",
                confidence="uncertain",
                category=None,
                label=LABEL_CARD_SIDE_MISSING,
            )
        rows.append(row)

    extra: list[ReviewItem] = []
    side_missing_in_period = False
    for i in sorted(plan.missing_side):
        d = by_index[i]
        if not _in(d, start, end):
            continue
        side_missing_in_period = True
        extra.append(
            ReviewItem(
                kind=KIND_CARD_SIDE_MISSING,
                label=LABEL_CARD_SIDE_MISSING,
                warning="Not counted as spending; card coverage for this period is incomplete",
                amount=Money(abs(d.amount)),
                refs=(refs[i],),
                fingerprints=(fps[i],),
                correction_id=f"{MISSING_SIDE_CORRECTION_PREFIX}{fps[i]}",
            )
        )
    for d, p, _pid in plan.proposals:
        if not (_in(d, start, end) or _in(p, start, end)):
            continue
        extra.append(
            ReviewItem(
                kind=KIND_PROPOSED,
                label=LABEL_PROPOSED,
                warning="Not treated as a card payment until confirmed; remains an ordinary outflow",
                amount=Money(abs(d.amount)),
                refs=(refs[d.index], refs[p.index]),
                fingerprints=(fps[d.index], fps[p.index]),
            )
        )

    updated = replace(
        period,
        transactions=tuple(rows),
        needs_review=(*period.needs_review, *extra),
        coverage_complete=period.coverage_complete and not side_missing_in_period,
    )
    return updated


# --- Coverage --------------------------------------------------------------


def _complete_months(coverage: Any) -> Optional[dict[str, list[tuple[int, int]]]]:
    if coverage is None:
        return None
    accounts = coverage.coverage_report()["accounts"]
    return {
        account: [(int(m[:4]), int(m[5:7])) for m in info["completeMonths"]]
        for account, info in accounts.items()
    }
