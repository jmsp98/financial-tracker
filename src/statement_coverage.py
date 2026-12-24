"""
Statement coverage and reconciled combined balances (pure domain logic).

Coverage is derived ONLY from explicit statement period dates, never from the
latest transaction date. Money is ``decimal.Decimal`` everywhere; floats are
rejected at the boundary.

Sign convention (explicit): every balance and transaction amount here is a
*ledger* amount. Assets are positive when the bank holds money. Liabilities
(credit cards) are negative when the balance is owed. The parser adapter in
``src/parsers/statement_metadata.py`` converts printed "amount owed" figures
into this convention.

This module has no Dash imports and does not touch the parsers. It is fed by
``Account``, ``Statement`` and ``Transaction`` records.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Literal

CURRENCY = "GBP"
DEFAULT_STALE_AFTER_DAYS = 45

AccountKind = Literal["asset", "liability"]


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    account_id: str
    kind: AccountKind = "asset"


@dataclass(frozen=True)
class Statement:
    """A statement with explicit period dates. ``closing`` is the closing
    balance on ``period_end`` in ledger sign (liability negative)."""

    account_id: str
    period_start: date
    period_end: date
    opening: Decimal
    closing: Decimal

    def __post_init__(self) -> None:
        _require_decimal(self.opening, "opening")
        _require_decimal(self.closing, "closing")
        if self.period_start > self.period_end:
            raise ValueError(
                f"statement period start {self.period_start} after end {self.period_end}"
            )


@dataclass(frozen=True)
class Transaction:
    """Fixture interface for reconciliation only. Ledger sign."""

    account_id: str
    posted_on: date
    amount: Decimal

    def __post_init__(self) -> None:
        _require_decimal(self.amount, "amount")


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str = CURRENCY

    def __str__(self) -> str:  # pragma: no cover - presentation helper
        sign = "-" if self.amount < 0 else ""
        return f"{sign}£{abs(self.amount):,.2f}"


def _require_decimal(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_bounds(year: int, month: int) -> Tuple[date, date]:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def _iter_months(start: date, end: date) -> Iterable[Tuple[int, int]]:
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def _merge_intervals(intervals: Sequence[Tuple[date, date]]) -> List[Tuple[date, date]]:
    """Merge overlapping and adjacent inclusive day intervals."""
    out: List[Tuple[date, date]] = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1] + timedelta(days=1):
            prev_start, prev_end = out[-1]
            out[-1] = (prev_start, max(prev_end, end))
        else:
            out.append((start, end))
    return out


def _covered_days(merged: Sequence[Tuple[date, date]], start: date, end: date) -> int:
    total = 0
    for s, e in merged:
        lo, hi = max(s, start), min(e, end)
        if lo <= hi:
            total += (hi - lo).days + 1
    return total


def _gaps(
    merged: Sequence[Tuple[date, date]], start: date, end: date
) -> List[Tuple[date, date]]:
    """Uncovered inclusive ranges within [start, end]."""
    gaps: List[Tuple[date, date]] = []
    cursor = start
    for s, e in merged:
        if e < cursor or s > end:
            continue
        if s > cursor:
            gaps.append((cursor, min(s - timedelta(days=1), end)))
        cursor = max(cursor, e + timedelta(days=1))
        if cursor > end:
            break
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def _fmt_range(start: date, end: date) -> Dict[str, str]:
    return {"from": start.isoformat(), "to": end.isoformat()}


# ---------------------------------------------------------------------------
# Coverage model
# ---------------------------------------------------------------------------


@dataclass
class AccountCoverage:
    account_id: str
    merged: List[Tuple[date, date]]
    months: Dict[str, str]  # YYYY-MM -> "complete" | "partial" | "missing"
    window: Tuple[date, date]

    @property
    def complete_months(self) -> List[str]:
        return [m for m, s in sorted(self.months.items()) if s == "complete"]

    def missing_dates(self) -> List[Dict[str, str]]:
        return [_fmt_range(s, e) for s, e in _gaps(self.merged, *self.window)]

    def covers(self, day: date) -> bool:
        return any(s <= day <= e for s, e in self.merged)


class StatementCoverage:
    """Coverage and reconciled combined balances for a set of accounts.

    ``today`` is a fixed clock: nothing reads the system date.
    """

    def __init__(
        self,
        accounts: Sequence[Account],
        statements: Sequence[Statement] = (),
        transactions: Sequence[Transaction] = (),
        *,
        today: date,
        stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    ) -> None:
        ids = [a.account_id for a in accounts]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate account_id")
        self._accounts: Dict[str, Account] = {a.account_id: a for a in accounts}
        self._today = today
        self._stale_after = stale_after_days
        self._txns: Dict[str, List[Transaction]] = {a: [] for a in ids}
        for t in transactions:
            if t.account_id in self._txns:
                self._txns[t.account_id].append(t)

        self.diagnostics: List[Dict[str, object]] = []
        self._valid: Dict[str, List[Statement]] = {a: [] for a in ids}
        self._conflicted: Dict[str, List[Statement]] = {a: [] for a in ids}
        self._classify(statements)
        self._cov: Dict[str, AccountCoverage] = {}
        self._build_coverage()

    # -- classification ----------------------------------------------------

    def _classify(self, statements: Sequence[Statement]) -> None:
        by_account: Dict[str, List[Statement]] = {}
        for s in statements:
            if s.account_id not in self._accounts:
                continue  # not an included account
            if s.period_end > self._today:
                self.diagnostics.append(
                    {
                        "kind": "future",
                        "accountId": s.account_id,
                        **_fmt_range(s.period_start, s.period_end),
                    }
                )
                continue
            by_account.setdefault(s.account_id, []).append(s)

        for acct, items in by_account.items():
            # Exact duplicates are harmless; collapse them.
            unique: List[Statement] = []
            for s in sorted(items, key=lambda x: (x.period_start, x.period_end)):
                if s not in unique:
                    unique.append(s)
                else:
                    self.diagnostics.append(
                        {
                            "kind": "duplicate",
                            "accountId": acct,
                            **_fmt_range(s.period_start, s.period_end),
                        }
                    )
            conflicted = set()
            for i, a in enumerate(unique):
                for b in unique[i + 1 :]:
                    if (
                        b.period_start <= a.period_end
                        and a.period_start <= b.period_end
                    ):
                        conflicted.add(a)
                        conflicted.add(b)
                        self.diagnostics.append(
                            {
                                "kind": "overlap",
                                "accountId": acct,
                                "statements": [
                                    _fmt_range(a.period_start, a.period_end),
                                    _fmt_range(b.period_start, b.period_end),
                                ],
                            }
                        )
            for s in unique:
                (self._conflicted if s in conflicted else self._valid)[acct].append(s)

        for acct in self._accounts:
            valid = sorted(self._valid[acct], key=lambda x: x.period_end)
            self._valid[acct] = valid
            if valid:
                latest_end = valid[-1].period_end
                if (self._today - latest_end).days > self._stale_after:
                    self.diagnostics.append(
                        {
                            "kind": "stale",
                            "accountId": acct,
                            "latestStatementEnd": latest_end.isoformat(),
                        }
                    )

    def _build_coverage(self) -> None:
        all_valid = [s for a in self._valid.values() for s in a]
        if all_valid:
            window_start = min(s.period_start for s in all_valid)
            window_end = max(s.period_end for s in all_valid)
        else:
            window_start = window_end = self._today
        ws = month_bounds(window_start.year, window_start.month)[0]
        we = month_bounds(window_end.year, window_end.month)[1]
        for acct in self._accounts:
            merged = _merge_intervals(
                [(s.period_start, s.period_end) for s in self._valid[acct]]
            )
            months: Dict[str, str] = {}
            for y, m in _iter_months(ws, we):
                ms, me = month_bounds(y, m)
                n = _covered_days(merged, ms, me)
                total = (me - ms).days + 1
                months[f"{y:04d}-{m:02d}"] = (
                    "complete" if n == total else "missing" if n == 0 else "partial"
                )
            self._cov[acct] = AccountCoverage(acct, merged, months, (ws, we))

    # -- coverage queries --------------------------------------------------

    def coverage(self, account_id: str) -> AccountCoverage:
        return self._cov[account_id]

    def covers(self, account_id: str, day: date) -> bool:
        """Date coverage answer for other domains (e.g. card domain).

        False for unknown accounts, future days, gaps and conflicts.
        """
        if account_id not in self._cov or day > self._today:
            return False
        return self._cov[account_id].covers(day)

    def coverage_status(self, account_id: str, day: date) -> str:
        """One of: "covered", "future", "unknown_account", "conflict", "gap"."""
        if account_id not in self._accounts:
            return "unknown_account"
        if day > self._today:
            return "future"
        if self._cov[account_id].covers(day):
            return "covered"
        if any(
            s.period_start <= day <= s.period_end for s in self._conflicted[account_id]
        ):
            return "conflict"
        return "gap"

    def latest_common_month(self) -> Optional[str]:
        """Latest YYYY-MM fully covered (every day) by every included account."""
        if not self._accounts:
            return None
        candidates = None
        for cov in self._cov.values():
            complete = set(cov.complete_months)
            candidates = complete if candidates is None else candidates & complete
        if not candidates:
            return None
        return max(candidates)

    def as_of(self) -> Optional[date]:
        """Shared as-of date: end of latest common complete month."""
        key = self.latest_common_month()
        if key is None:
            return None
        y, m = (int(p) for p in key.split("-"))
        return month_bounds(y, m)[1]

    def why_no_common_month(self) -> List[Dict[str, str]]:
        """Accounts that block a common month, with reasons. Empty if one exists."""
        if self.latest_common_month() is not None:
            return []
        reasons: List[Dict[str, str]] = []
        for acct, cov in self._cov.items():
            if not cov.complete_months and not cov.merged:
                reasons.append({"accountId": acct, "reason": "no covering statements"})
            elif not cov.complete_months:
                reasons.append(
                    {
                        "accountId": acct,
                        "reason": "no complete month; missing dates: "
                        + ", ".join(
                            f"{g['from']}..{g['to']}" for g in cov.missing_dates()
                        ),
                    }
                )
        if not reasons:
            reasons.append(
                {"accountId": "*", "reason": "no month is complete for every account"}
            )
        return reasons

    def coverage_report(self) -> Dict[str, object]:
        """Per-account coverage for display, plus diagnostics. Dates only."""
        return {
            "latestCommonMonth": self.latest_common_month(),
            "asOf": (self.as_of().isoformat() if self.as_of() else None),
            "accounts": {
                acct: {
                    "completeMonths": cov.complete_months,
                    "monthStatus": dict(sorted(cov.months.items())),
                    "missingDates": cov.missing_dates(),
                }
                for acct, cov in self._cov.items()
            },
            "diagnostics": list(self.diagnostics),
        }

    # -- balances ----------------------------------------------------------

    def _balance_for(self, account_id: str, at: date) -> Tuple[Optional[Decimal], str]:
        """Return (signed balance, reason). Reason is "" when reconciled."""
        covering = [
            s for s in self._valid[account_id] if s.period_start <= at <= s.period_end
        ]
        if not covering:
            conflict = any(
                s.period_start <= at <= s.period_end
                for s in self._conflicted[account_id]
            )
            if conflict:
                return (
                    None,
                    f"Conflicting overlapping statements cover {at.isoformat()}",
                )
            return None, f"No covering statement for {at.isoformat()}"
        if len(covering) > 1:  # defensive; overlaps are already conflicts
            return None, f"Multiple statements cover {at.isoformat()}"
        s = covering[0]
        txns = self._txns[account_id]
        in_period = [
            t.amount for t in txns if s.period_start <= t.posted_on <= s.period_end
        ]
        movements = sum(in_period, Decimal("0"))
        diff = (s.opening + movements) - s.closing
        if diff != 0:
            return None, f"Reconciliation difference {Money(abs(diff))}"
        through = [t.amount for t in txns if s.period_start <= t.posted_on <= at]
        return s.opening + sum(through, Decimal("0")), ""

    def combined_balance_at(self, as_of: date) -> Dict[str, object]:
        """Combined balance at ``as_of`` from reconciled statements only.

        Returns ``{"status": "ok", "total": Money, "components": [...]}`` or
        ``{"status": "unavailable", "missing": [...]}``. Never a partial total.
        """
        components: List[Dict[str, object]] = []
        missing: List[Dict[str, str]] = []
        for acct, account in self._accounts.items():
            balance, reason = self._balance_for(acct, as_of)
            if balance is None:
                missing.append({"accountId": acct, "reason": reason})
            else:
                components.append({"accountId": acct, "balance": Money(balance)})
        if missing or not self._accounts:
            if not self._accounts:
                missing.append({"accountId": "*", "reason": "no included accounts"})
            return {"status": "unavailable", "missing": missing}
        total = sum((c["balance"].amount for c in components), Decimal("0"))
        return {"status": "ok", "total": Money(total), "components": components}

    def combined_balance_at_shared_as_of(self) -> Dict[str, object]:
        """Combined balance at the shared as-of date, or unavailable with reasons."""
        d = self.as_of()
        if d is None:
            return {"status": "unavailable", "missing": self.why_no_common_month()}
        return self.combined_balance_at(d)
