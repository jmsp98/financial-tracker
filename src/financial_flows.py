"""Reconciled income, spending and savings for a period.

Pure domain logic: no I/O and no UI imports. Money is Decimal throughout and
rounding is presentation-only, so none happens here.

Inputs
- Transaction: one imported row. ``flow_hint`` is an explicit user/categorizer
  hint: "income", "refund" (positive credit offsetting its category in the
  month it posts) or "card_payment" (bank outflow settling the card named by
  ``related_account_id``). Unhinted credits are never income.
- Card coverage (``card_complete``): either a mapping of account id to an
  iterable of (year, month) pairs that are fully imported, or a predicate
  ``(account_id, year, month) -> bool``. Anything not declared complete is
  incomplete. File presence alone is not coverage.
- Correction: an append-only user decision keyed by fingerprint. Kinds:
  "category" (value = category), "ignore", "transfer_confirm" and
  "transfer_reject" (fingerprint = outflow leg, value = inflow leg fingerprint).
- Fingerprint: sha256 of account, posted date, normalised amount, normalised
  description and occurrence index within that day. Rows from the correction
  store carry a stored fingerprint; fresh fixtures get one from
  ``assign_fingerprints``.

Outputs: ``ReconciledPeriod``. Totals are the only calculation path; consumers
must not recompute them. Statuses are plain-text labels in ``label`` and
``ReviewItem.label``.

Rules applied
- Transfers only pair bank accounts: opposite equal amounts, different accounts,
  posted within TRANSFER_WINDOW_DAYS. A leg is proposed only when the pairing
  is unique in both directions; otherwise it is ambiguous and not proposed.
  Proposed pairs are "suspected" and held out of totals until confirmed.
  Rejected pairs are never proposed again.
- Card purchases and refunds in a month not declared complete are withheld
  (reported as held) only when a provisional card payment represents that
  account and month; otherwise they are counted provisionally, marked uncertain,
  and ``coverage_complete`` is False. A payment's statement month is its
  ``settled_on`` (fallback ``posted_on``), so a payment settling a complete month
  is a non-spending "card_payment" flow and the purchases are counted once.
- Card payments in a complete month are a non-spending "card_payment" flow.
  No comparison is made between payments and purchases.
- Transfer corrections on one outflow leg: the latest decision in override order
  wins (confirm or reject).
- Unknown debits are provisional spending and listed in ``uncertain``.
- Income = hinted income credits only. Savings = income - spending, and net
  equals savings here because transfers and card payments are excluded.
- Refund and reversal postings reduce spending in the category in their posting
  month; their posting month is independent of the original purchase.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional, Union

CURRENCY = "GBP"
TRANSFER_WINDOW_DAYS = 3
ACCOUNT_KINDS = frozenset({"bank", "credit_card"})
FLOW_HINTS = frozenset({"income", "refund", "card_payment", "verified_card_payment"})
CORRECTION_KINDS = frozenset(
    {"category", "transfer_confirm", "transfer_reject", "ignore"}
)
TRANSFER_KINDS = frozenset({"transfer_confirm", "transfer_reject"})

LABEL_SUSPECTED = "Suspected transfer – awaiting confirmation"
LABEL_NEEDS_REVIEW = "Needs review"
LABEL_UNCLASSIFIED_INFLOW = "Unclassified inflow – not counted as income"
LABEL_CARD_MISSING = "Card statement missing – payment provisional"
LABEL_CARD_HELD = "Card statement incomplete – purchases not counted"
LABEL_CARD_PROVISIONAL = "Card statement incomplete – purchases counted provisionally"
LABEL_AMBIGUOUS = "Ambiguous transfer match – not proposed"
LABEL_ORPHAN = "Orphaned correction"


def _require_decimal(value: object, name: str) -> None:
    if type(value) is not Decimal:
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str = CURRENCY

    def __post_init__(self) -> None:
        _require_decimal(self.amount, "amount")


@dataclass(frozen=True)
class Period:
    start: date
    end: date


@dataclass(frozen=True)
class Transaction:
    tx_id: str
    account_id: str
    account_kind: str
    posted_on: date
    amount: Decimal
    description: str
    source_ref: str
    import_batch_id: str
    merchant: Optional[str] = None
    category: Optional[str] = None
    category_confident: bool = True
    flow_hint: Optional[str] = None
    related_account_id: Optional[str] = None
    fingerprint: Optional[str] = None
    # Date the payment settles (in the period it settles). Selects the card
    # statement month a card_payment covers; falls back to posted_on when None.
    settled_on: Optional[date] = None

    def __post_init__(self) -> None:
        _require_decimal(self.amount, "amount")
        if self.account_kind not in ACCOUNT_KINDS:
            raise ValueError(f"unknown account_kind {self.account_kind!r}")
        if self.flow_hint is not None and self.flow_hint not in FLOW_HINTS:
            raise ValueError(f"unknown flow_hint {self.flow_hint!r}")


@dataclass(frozen=True)
class Correction:
    correction_id: str
    fingerprint: str
    kind: str
    value: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in CORRECTION_KINDS:
            raise ValueError(f"unknown correction kind {self.kind!r}")
        if self.kind in TRANSFER_KINDS | {"category"} and not self.value:
            raise ValueError(f"{self.kind} correction needs a value")


@dataclass(frozen=True)
class ReviewItem:
    kind: str
    label: str
    warning: str
    amount: Optional[Money] = None
    refs: tuple[str, ...] = ()
    fingerprints: tuple[str, ...] = ()
    correction_id: Optional[str] = None


@dataclass(frozen=True)
class Transfer:
    outflow_fingerprint: str
    inflow_fingerprint: str
    amount: Money
    posted_on: date
    correction_id: str


@dataclass(frozen=True)
class ReconciledTransaction:
    tx_id: str
    fingerprint: str
    account_id: str
    posted_on: date
    amount: Money
    category: Optional[str]
    confidence: str  # "confident" | "uncertain"
    source: str  # "bank" | "card" | "correction"
    flow: str
    label: Optional[str]
    source_ref: str
    merchant: Optional[str]
    correction_id: Optional[str]


@dataclass(frozen=True)
class ReconciledPeriod:
    period: Period
    income: Money
    spending: Money
    savings: Money
    net: Money
    uncertain: tuple[Money, ...]
    needs_review: tuple[ReviewItem, ...]
    transfers: tuple[Transfer, ...]
    suspected_transfer_total: Money
    suspected_transfer_count: int
    transactions: tuple[ReconciledTransaction, ...]
    category_totals: dict[str, Money] = field(default_factory=dict)
    # False when any card statement or payment in the period lacks complete coverage.
    coverage_complete: bool = True


CardComplete = Union[
    Mapping[str, Iterable[tuple[int, int]]],
    Callable[[str, int, int], bool],
    None,
]


def normalise_description(text: str) -> str:
    return " ".join(text.split()).casefold()


def base_key(tx: Transaction) -> str:
    amount = format(tx.amount.normalize(), "f")
    return "|".join(
        [
            tx.account_id,
            tx.posted_on.isoformat(),
            amount,
            normalise_description(tx.description),
        ]
    )


def make_fingerprint(base: str, occurrence: int) -> str:
    return hashlib.sha256(f"{base}#{occurrence}".encode("utf-8")).hexdigest()


def assign_fingerprints(transactions: Iterable[Transaction]) -> dict[str, str]:
    """Fingerprint each row by tx_id. Occurrence index orders same-key rows by source_ref."""
    groups: dict[str, list[Transaction]] = defaultdict(list)
    for tx in transactions:
        groups[base_key(tx)].append(tx)
    result: dict[str, str] = {}
    for base, rows in groups.items():
        for occurrence, tx in enumerate(
            sorted(rows, key=lambda r: (r.source_ref, r.tx_id))
        ):
            result[tx.tx_id] = make_fingerprint(base, occurrence)
    return result


def _coverage_predicate(card_complete: CardComplete) -> Callable[[str, int, int], bool]:
    if card_complete is None:
        return lambda _account, _year, _month: False
    if callable(card_complete):
        return card_complete
    declared = {
        account: {(y, m) for y, m in months}
        for account, months in card_complete.items()
    }
    return lambda account, year, month: (year, month) in declared.get(account, set())


def _money(amount: Decimal) -> Money:
    return Money(amount)


def reconcile_period(
    transactions: Sequence[Transaction],
    *,
    start: date,
    end: date,
    card_complete: CardComplete = None,
    overrides: Sequence[Correction] = (),
) -> ReconciledPeriod:
    """Reconcile one period. Transfer matching and orphan checks use the full input history."""
    if end < start:
        raise ValueError("end must not be before start")
    is_complete = _coverage_predicate(card_complete)

    computed = assign_fingerprints(transactions)
    ordered = sorted(transactions, key=lambda r: (r.source_ref, r.tx_id))
    by_fp: dict[str, Transaction] = {}
    for tx in ordered:
        fp = tx.fingerprint or computed[tx.tx_id]
        by_fp.setdefault(fp, tx)
    fp_by_txid = {tx.tx_id: (tx.fingerprint or computed[tx.tx_id]) for tx in ordered}

    orphans: list[ReviewItem] = []
    category_corr: dict[str, Correction] = {}
    ignore_corr: dict[str, Correction] = {}
    # Transfer decisions are keyed by outflow leg; the latest one in override
    # order wins. Re-inserting moves a leg to the end, so dict order = decision order.
    transfer_latest: dict[str, Correction] = {}
    for c in overrides:
        if c.fingerprint not in by_fp or (
            c.kind in TRANSFER_KINDS and c.value not in by_fp
        ):
            orphans.append(_orphan(c))
            continue
        if c.kind == "category":
            category_corr[c.fingerprint] = c
        elif c.kind == "ignore":
            ignore_corr[c.fingerprint] = c
        else:
            transfer_latest.pop(c.fingerprint, None)
            transfer_latest[c.fingerprint] = c
    confirm_corr: dict[str, Correction] = {}
    reject_corr: dict[tuple[str, str], Correction] = {}
    for out_fp, c in transfer_latest.items():
        if c.kind == "transfer_confirm":
            confirm_corr[out_fp] = c
        else:
            reject_corr[(out_fp, c.value)] = c

    pair_role: dict[str, tuple[str, str, str]] = {}  # leg fp -> (role, out_fp, in_fp)
    confirmed: dict[str, str] = {}
    for out_fp, c in confirm_corr.items():
        out_tx, in_tx = by_fp[out_fp], by_fp[c.value]
        if _amounts_mirror(out_tx, in_tx) and out_tx.account_id != in_tx.account_id:
            # A later confirm claiming the same inflow supersedes an earlier one.
            for prior_out in [o for o, i in confirmed.items() if i == c.value]:
                del confirmed[prior_out]
            confirmed[out_fp] = c.value
        else:
            orphans.append(_orphan(c))

    for out_fp, in_fp in confirmed.items():
        pair_role[out_fp] = ("transfer", out_fp, in_fp)
        pair_role[in_fp] = ("transfer", out_fp, in_fp)

    candidates = [
        (tx, fp)
        for fp, tx in by_fp.items()
        if tx.account_kind == "bank"
        and tx.flow_hint is None
        and fp not in ignore_corr
        and fp not in pair_role
        and tx.amount != 0
    ]
    outs = [(tx, fp) for tx, fp in candidates if tx.amount < 0]
    ins = [(tx, fp) for tx, fp in candidates if tx.amount > 0]

    def pairable(o: tuple[Transaction, str], i: tuple[Transaction, str]) -> bool:
        return (
            o[0].account_id != i[0].account_id
            and _amounts_mirror(o[0], i[0])
            and abs((o[0].posted_on - i[0].posted_on).days) <= TRANSFER_WINDOW_DAYS
            and (o[1], i[1]) not in reject_corr
        )

    out_cands = {o[1]: [i for i in ins if pairable(o, i)] for o in outs}
    in_cands = {i[1]: [o for o in outs if pairable(o, i)] for i in ins}
    ambiguous: set[str] = set()
    suspected: dict[str, str] = {}
    for o in outs:
        o_list = out_cands[o[1]]
        if not o_list:
            continue
        if len(o_list) == 1 and len(in_cands[o_list[0][1]]) == 1:
            suspected[o[1]] = o_list[0][1]
        else:
            ambiguous.add(o[1])
            ambiguous.update(i[1] for i in o_list)
    for in_fp, o_list in in_cands.items():
        if o_list and not (len(o_list) == 1 and len(out_cands[o_list[0][1]]) == 1):
            ambiguous.add(in_fp)
            ambiguous.update(o[1] for o in o_list)

    for out_fp, in_fp in suspected.items():
        pair_role[out_fp] = ("suspected", out_fp, in_fp)
        pair_role[in_fp] = ("suspected", out_fp, in_fp)

    reject_by_leg: dict[str, Correction] = {}
    for (out_fp, in_fp), c in reject_corr.items():
        reject_by_leg[out_fp] = c
        reject_by_leg[in_fp] = c

    def in_period(tx: Transaction) -> bool:
        return start <= tx.posted_on <= end

    review: list[ReviewItem] = []
    uncertain: list[Money] = []
    rows: list[ReconciledTransaction] = []
    category_totals: dict[str, Decimal] = {}
    income = Decimal("0")
    spending = Decimal("0")
    held: dict[tuple[str, int, int], list[Transaction]] = defaultdict(list)
    provisional_cards: dict[tuple[str, int, int], list[Transaction]] = defaultdict(list)
    coverage_gap = False
    transfers: list[Transfer] = []
    suspected_total = Decimal("0")
    suspected_count = 0
    emitted_pairs: set[tuple[str, str, str]] = set()

    # Card months represented by an uncovered (provisional) card payment, over
    # the full history. Only these withhold that month's purchases and refunds.
    represented: set[tuple[str, int, int]] = set()
    for fp, tx in by_fp.items():
        if (
            tx.flow_hint == "card_payment"
            and tx.amount < 0
            and tx.related_account_id is not None
            and fp not in ignore_corr
        ):
            stmt = tx.settled_on or tx.posted_on
            if not is_complete(tx.related_account_id, stmt.year, stmt.month):
                represented.add((tx.related_account_id, stmt.year, stmt.month))

    for tx in sorted(
        by_fp.values(), key=lambda r: (r.posted_on, r.source_ref, r.tx_id)
    ):
        fp = fp_by_txid[tx.tx_id]
        role = pair_role.get(fp)
        if role is not None:
            kind, out_fp, in_fp = role
            out_tx, in_tx = by_fp[out_fp], by_fp[in_fp]
            if not (in_period(out_tx) or in_period(in_tx)):
                continue
            if (kind, out_fp, in_fp) not in emitted_pairs:
                emitted_pairs.add((kind, out_fp, in_fp))
                amount = _money(-out_tx.amount)
                refs = (out_tx.source_ref, in_tx.source_ref)
                if kind == "transfer":
                    cid = confirm_corr[out_fp].correction_id
                    transfers.append(
                        Transfer(out_fp, in_fp, amount, out_tx.posted_on, cid)
                    )
                else:
                    suspected_total += amount.amount
                    suspected_count += 1
                    review.append(
                        ReviewItem(
                            kind="suspected_transfer",
                            label=LABEL_SUSPECTED,
                            warning="Excluded from totals until confirmed or rejected",
                            amount=amount,
                            refs=refs,
                            fingerprints=(out_fp, in_fp),
                        )
                    )
            if not in_period(tx):
                continue
            if kind == "transfer":
                rows.append(
                    _row(
                        tx,
                        fp,
                        "transfer",
                        "Transfer",
                        "confident",
                        "correction",
                        None,
                        confirm_corr[out_fp].correction_id,
                    )
                )
            else:
                rows.append(
                    _row(
                        tx,
                        fp,
                        "suspected_transfer",
                        None,
                        "uncertain",
                        _source(tx),
                        LABEL_SUSPECTED,
                        None,
                    )
                )
            continue

        if not in_period(tx):
            continue

        cid_reject = reject_by_leg[fp].correction_id if fp in reject_by_leg else None
        if fp in ambiguous:
            review.append(
                ReviewItem(
                    kind="ambiguous_transfer",
                    label=LABEL_AMBIGUOUS,
                    warning="Several possible partners; treated as an ordinary row",
                    amount=_money(abs(tx.amount)),
                    refs=(tx.source_ref,),
                    fingerprints=(fp,),
                )
            )

        if fp in ignore_corr:
            rows.append(
                _row(
                    tx,
                    fp,
                    "ignored",
                    None,
                    "confident",
                    "correction",
                    None,
                    ignore_corr[fp].correction_id,
                )
            )
            continue

        if tx.flow_hint in ("card_payment", "verified_card_payment") and tx.amount < 0:
            amount = -tx.amount
            stmt = tx.settled_on or tx.posted_on
            covered = tx.related_account_id is not None and is_complete(
                tx.related_account_id, stmt.year, stmt.month
            )
            if covered or tx.flow_hint == "verified_card_payment":
                if not covered:
                    coverage_gap = True
                    review.append(
                        ReviewItem(
                            kind="card_missing",
                            label=LABEL_CARD_MISSING,
                            warning="Matched repayment excluded; card spending may be incomplete",
                            amount=_money(amount),
                            refs=(tx.source_ref,),
                            fingerprints=(fp,),
                        )
                    )
                rows.append(
                    _row(
                        tx,
                        fp,
                        "card_payment",
                        "Card payment",
                        "confident",
                        _source(tx),
                        None,
                        cid_reject,
                    )
                )
                continue
            coverage_gap = True
            spending += amount
            _add_category(category_totals, "Card payment (provisional)", amount)
            uncertain.append(_money(amount))
            review.append(
                ReviewItem(
                    kind="card_missing",
                    label=LABEL_CARD_MISSING,
                    warning="Card purchases for this month are not counted until the statement is complete",
                    amount=_money(amount),
                    refs=(tx.source_ref,),
                    fingerprints=(fp,),
                )
            )
            rows.append(
                _row(
                    tx,
                    fp,
                    "spending",
                    "Card payment (provisional)",
                    "uncertain",
                    _source(tx),
                    LABEL_CARD_MISSING,
                    cid_reject,
                )
            )
            continue

        if tx.flow_hint == "income" and tx.amount > 0:
            income += tx.amount
            rows.append(
                _row(tx, fp, "income", None, "confident", _source(tx), None, cid_reject)
            )
            continue

        is_card = tx.account_kind == "credit_card"
        card_key = (tx.account_id, tx.posted_on.year, tx.posted_on.month)
        card_unverified = False
        if is_card and not is_complete(*card_key):
            coverage_gap = True
            if card_key in represented:
                held[card_key].append(tx)
                rows.append(
                    _row(
                        tx,
                        fp,
                        "held",
                        None,
                        "uncertain",
                        "card",
                        LABEL_CARD_HELD,
                        cid_reject,
                    )
                )
                continue
            # No provisional payment represents this month: count it provisionally.
            card_unverified = True

        if tx.amount > 0 and tx.flow_hint != "refund":
            review.append(
                ReviewItem(
                    kind="unclassified_inflow",
                    label=LABEL_UNCLASSIFIED_INFLOW,
                    warning="Not income until hinted as income or confirmed",
                    amount=_money(tx.amount),
                    refs=(tx.source_ref,),
                    fingerprints=(fp,),
                    correction_id=cid_reject,
                )
            )
            rows.append(
                _row(
                    tx,
                    fp,
                    "unclassified_inflow",
                    None,
                    "uncertain",
                    _source(tx),
                    LABEL_UNCLASSIFIED_INFLOW,
                    cid_reject,
                )
            )
            continue

        # Debits (unknown or hinted), and refunds in a complete month.
        is_refund = tx.amount > 0
        magnitude = tx.amount if is_refund else -tx.amount
        contribution = -magnitude if is_refund else magnitude
        category, confidence, label, source, cid = _resolve_category(
            tx, fp, category_corr, cid_reject
        )
        if card_unverified:
            provisional_cards[card_key].append(tx)
            if confidence == "confident":
                confidence = "uncertain"
            if label is None:
                label = LABEL_CARD_PROVISIONAL
        spending += contribution
        _add_category(category_totals, category, contribution)
        if confidence == "uncertain":
            uncertain.append(_money(magnitude))
            if label == LABEL_NEEDS_REVIEW:
                review.append(
                    ReviewItem(
                        kind="needs_review",
                        label=LABEL_NEEDS_REVIEW,
                        warning="Provisional spending until categorised",
                        amount=_money(magnitude),
                        refs=(tx.source_ref,),
                        fingerprints=(fp,),
                        correction_id=cid,
                    )
                )
        rows.append(
            _row(
                tx,
                fp,
                "refund" if is_refund else "spending",
                category,
                confidence,
                source,
                label,
                cid,
            )
        )

    for (account, year, month), items in sorted(held.items()):
        total = sum((t.amount for t in items), Decimal("0"))
        review.append(
            ReviewItem(
                kind="card_held",
                label=LABEL_CARD_HELD,
                warning=f"Statement for {account} {year}-{month:02d} is incomplete",
                amount=_money(total),
                refs=tuple(t.source_ref for t in items),
                fingerprints=tuple(fp_by_txid[t.tx_id] for t in items),
            )
        )

    for (account, year, month), items in sorted(provisional_cards.items()):
        total = sum((t.amount for t in items), Decimal("0"))
        review.append(
            ReviewItem(
                kind="card_provisional",
                label=LABEL_CARD_PROVISIONAL,
                warning=f"Statement for {account} {year}-{month:02d} is incomplete; no confident conclusions",
                amount=_money(total),
                refs=tuple(t.source_ref for t in items),
                fingerprints=tuple(fp_by_txid[t.tx_id] for t in items),
            )
        )

    review.extend(orphans)

    income_m = _money(income)
    spending_m = _money(spending)
    savings = income - spending
    return ReconciledPeriod(
        period=Period(start, end),
        income=income_m,
        spending=spending_m,
        savings=_money(savings),
        net=_money(savings),
        uncertain=tuple(uncertain),
        needs_review=tuple(review),
        transfers=tuple(transfers),
        suspected_transfer_total=_money(suspected_total),
        suspected_transfer_count=suspected_count,
        transactions=tuple(sorted(rows, key=lambda r: (r.posted_on, r.source_ref))),
        category_totals={k: _money(v) for k, v in sorted(category_totals.items())},
        coverage_complete=not coverage_gap,
    )


def _amounts_mirror(out_tx: Transaction, in_tx: Transaction) -> bool:
    return out_tx.amount < 0 < in_tx.amount and -out_tx.amount == in_tx.amount


def _source(tx: Transaction) -> str:
    return "card" if tx.account_kind == "credit_card" else "bank"


def _add_category(totals: dict[str, Decimal], category: str, amount: Decimal) -> None:
    totals[category] = totals.get(category, Decimal("0")) + amount


def _resolve_category(
    tx: Transaction,
    fp: str,
    category_corr: Mapping[str, Correction],
    cid_reject: Optional[str],
) -> tuple[str, str, Optional[str], str, Optional[str]]:
    corr = category_corr.get(fp)
    if corr is not None:
        return (
            corr.value or "Unclassified",
            "confident",
            None,
            "correction",
            corr.correction_id,
        )
    if tx.category is None:
        return "Unclassified", "uncertain", LABEL_NEEDS_REVIEW, _source(tx), cid_reject
    if not tx.category_confident:
        return "Needs review", "uncertain", LABEL_NEEDS_REVIEW, _source(tx), cid_reject
    return tx.category, "confident", None, _source(tx), cid_reject


def _row(
    tx: Transaction,
    fp: str,
    flow: str,
    category: Optional[str],
    confidence: str,
    source: str,
    label: Optional[str],
    correction_id: Optional[str],
) -> ReconciledTransaction:
    return ReconciledTransaction(
        tx_id=tx.tx_id,
        fingerprint=fp,
        account_id=tx.account_id,
        posted_on=tx.posted_on,
        amount=_money(tx.amount),
        category=category,
        confidence=confidence,
        source=source,
        flow=flow,
        label=label,
        source_ref=tx.source_ref,
        merchant=tx.merchant,
        correction_id=correction_id,
    )


def _orphan(c: Correction) -> ReviewItem:
    return ReviewItem(
        kind="orphaned_correction",
        label=LABEL_ORPHAN,
        warning="Correction kept; its transaction is missing from the current import",
        refs=(),
        fingerprints=(c.fingerprint,)
        + ((c.value,) if c.kind in TRANSFER_KINDS and c.value else ()),
        correction_id=c.correction_id,
    )
