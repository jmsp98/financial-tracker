"""Overview page: last complete month and annual savings windows.

This page is a consumer. Income, spending and savings come from
``ReconciledPeriod`` (via ``dashboard.reconciled_period(...).period``); complete
months and the shared as-of month come from ``StatementCoverage``. The page
never reclassifies transfers and never sums a month that is not complete.

Export contract:
  ``PAGE``                 unbound descriptor (placeholder layout) for the registry.
  ``bind_dashboard(d)``    returns a ``PageSpec`` whose layout reads ``d`` at render time.

Pure view-model builders (``build_overview_model``) take a coverage object and a
``reconcile(start, end)`` callable, so they can be tested without Dash.
"""

from __future__ import annotations

import calendar
import dataclasses
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from dash import html

from ...spending import month_is_complete, observed_dates
from ...statement_coverage import month_bounds
from ..registry import PageSpec

PAGE_ID = "overview"
PAGE_PATH = "/overview"
PAGE_TITLE = "Overview"

NOT_AVAILABLE = "Not available"
NO_MONTH_REASON = "No month with complete statements for all accounts."
NO_ACTIVITY_REASON = "No account activity found yet."
ACTIVITY_NOTICE = (
    "Partial month, coverage not verified. Statements do not yet cover every "
    "account for this month, so these totals may be incomplete. No combined "
    "balance or annual comparison is shown."
)
TRAILING_MONTHS = 12

_CENT = Decimal("0.01")
_TENTH = Decimal("0.1")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")

# Local styles: colours and type come from the shell tokens (CSS variables).
_CARD_STYLE = {"height": "100%"}
_LABEL_STYLE = {
    "color": "var(--color-muted)",
    "fontSize": "var(--type-xs)",
    "fontWeight": "600",
    "letterSpacing": "0.04em",
    "textTransform": "uppercase",
    "marginBottom": "var(--space-1)",
}
_VALUE_STYLE = {
    "fontFamily": "var(--font-heading)",
    "fontSize": "var(--type-lg)",
    "color": "var(--color-ink)",
    "overflowWrap": "anywhere",
}
_NA_STYLE = {
    "fontSize": "var(--type-lg)",
    "fontWeight": "600",
    "color": "var(--color-warn)",
    "overflowWrap": "anywhere",
}
_REASON_STYLE = {
    "color": "var(--color-muted)",
    "fontSize": "var(--type-xs)",
    "marginTop": "var(--space-1)",
    "marginBottom": "0",
    "overflowWrap": "anywhere",
}
_WARN_STYLE = {"color": "var(--color-warn)", "fontSize": "var(--type-xs)"}
_SECTION_STYLE = {"marginTop": "var(--space-6)"}
_LIST_STYLE = {"paddingLeft": "var(--space-4)", "margin": "var(--space-2) 0 0"}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def money(amount: Decimal) -> str:
    """Pounds with two decimals. Negative values use a true minus sign."""
    sign = "\u2212" if amount < 0 else ""
    return f"{sign}£{abs(amount):,.2f}"


def signed_money(amount: Decimal) -> str:
    if amount > 0:
        return f"+£{amount:,.2f}"
    return money(amount)


def month_label(key: str) -> str:
    """'2026-08' -> 'Aug 2026' (used in gap/partial labels)."""
    y, m = _parse_key(key)
    return f"{calendar.month_abbr[m]} {y}"


def _long_month_label(key: str) -> str:
    y, m = _parse_key(key)
    return f"{calendar.month_name[m]} {y}"


def _parse_key(key: str) -> Tuple[int, int]:
    y, m = key.split("-")
    return int(y), int(m)


def _shift_key(key: str, months: int) -> str:
    y, m = _parse_key(key)
    idx = y * 12 + (m - 1) + months
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def _rate(savings: Decimal, income: Decimal, reason: str) -> "Figure":
    if income == 0:
        return Figure(None, reason)
    pct = (savings / income * _HUNDRED).quantize(_TENTH, rounding=ROUND_HALF_UP)
    return Figure(f"{pct}%")


# ---------------------------------------------------------------------------
# View-model types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Figure:
    """A display value. ``text`` is None when the value is Not available."""

    text: Optional[str]
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.text is not None

    def display(self) -> str:
        return self.text if self.text is not None else NOT_AVAILABLE


@dataclass(frozen=True)
class MonthFigures:
    key: str
    label: str
    income: Decimal
    spending: Decimal
    savings: Decimal
    rate: Figure
    warnings: Tuple[str, ...]
    coverage_complete: bool


@dataclass(frozen=True)
class WindowView:
    title: str
    label: str  # e.g. "Jan–Aug 2026"
    complete_count: int
    window_length: int
    count_label: str  # e.g. "7 of 8 months"
    partial: bool
    gaps: Tuple[str, ...]  # "gap: Jun 2026" / "partial: Aug 2026"
    income: Figure
    spending: Figure
    savings: Figure
    average_savings: Figure
    savings_rate: Figure
    warnings: Tuple[str, ...]


@dataclass(frozen=True)
class DeltaView:
    prior_label: str
    income: Figure
    spending: Figure
    savings: Figure


@dataclass(frozen=True)
class ActivityView:
    """Latest imported-transaction month, from its first day to the latest posting.

    Always shown by default. ``partial`` is True unless the month is complete for
    every account. Only income, spending and net are shown here; verified balances
    and annual totals live in their own sections.
    """

    key: str
    label: str
    range_label: str  # e.g. "1 Aug 2026 to 20 Aug 2026", from imported transactions
    partial: bool
    income: Decimal
    spending: Decimal
    savings: Decimal
    warnings: Tuple[str, ...]


@dataclass(frozen=True)
class CoverageDiagnostic:
    """Readable per-account coverage gaps. Accounts are numbered, never named by id."""

    total_accounts: int
    missing: Tuple[str, ...]  # e.g. "Account 2: no statements for Aug 2026"
    note: Optional[str] = None


@dataclass(frozen=True)
class OverviewModel:
    as_of_key: Optional[str]
    unavailable: Figure  # set when no overview month exists
    month: Optional[MonthFigures]
    delta: Optional[DeltaView]
    balance: Figure
    balance_date: Optional[str]
    balance_reasons: Tuple[str, ...]
    windows: Tuple[WindowView, ...] = field(default_factory=tuple)
    activity: Optional[ActivityView] = None
    coverage: Optional[CoverageDiagnostic] = None


# ---------------------------------------------------------------------------
# Month access (reads coverage and ReconciledPeriod only)
# ---------------------------------------------------------------------------


class _Months:
    """Caches per-month reconciliation for complete months only."""

    def __init__(self, coverage: Any, reconcile: Callable[[date, date], Any]):
        self._reconcile = reconcile
        self._accounts: Dict[str, Any] = coverage.coverage_report()["accounts"]
        self._cache: Dict[str, MonthFigures] = {}

    def status(self, key: str) -> str:
        """'complete' only if every included account is complete for the month."""
        statuses = [
            acct["monthStatus"].get(key, "missing") for acct in self._accounts.values()
        ]
        if statuses and all(s == "complete" for s in statuses):
            return "complete"
        if any(s == "partial" for s in statuses):
            return "partial"
        return "gap"

    def gap_label(self, key: str) -> str:
        status = self.status(key)
        if status == "complete":
            raise ValueError("complete months have no gap label")
        return f"{status if status == 'partial' else 'gap'}: {month_label(key)}"

    def figures(self, key: str) -> MonthFigures:
        if self.status(key) != "complete":
            raise ValueError(f"month {key} is not complete")
        if key not in self._cache:
            start, end = month_bounds(*_parse_key(key))
            result = self._reconcile(start, end)
            period = result.period
            income = period.income.amount
            spending = period.spending.amount
            savings = period.savings.amount
            reason = (
                f"No income recorded for {_long_month_label(key)}, "
                "so savings rate has no denominator."
            )
            self._cache[key] = MonthFigures(
                key=key,
                label=_long_month_label(key),
                income=income,
                spending=spending,
                savings=savings,
                rate=_rate(savings, income, reason),
                warnings=tuple(getattr(result, "warnings", ()) or ()),
                coverage_complete=bool(period.coverage_complete),
            )
        return self._cache[key]


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _window_keys(as_of: str, kind: str) -> List[str]:
    y, m = _parse_key(as_of)
    if kind == "ytd":
        return [f"{y:04d}-{i:02d}" for i in range(1, m + 1)]
    return [_shift_key(as_of, -i) for i in range(TRAILING_MONTHS - 1, -1, -1)]


def _window(months: _Months, title: str, keys: List[str], label: str) -> WindowView:
    complete = [k for k in keys if months.status(k) == "complete"]
    figures = [months.figures(k) for k in complete]
    n = len(complete)
    length = len(keys)
    income = sum((f.income for f in figures), _ZERO)
    spending = sum((f.spending for f in figures), _ZERO)
    savings = sum((f.savings for f in figures), _ZERO)
    no_income = f"No income recorded for {label}."

    if n == 0:
        total_income = total_spending = total_savings = Figure(
            None, f"No complete months in {label}."
        )
        average = Figure(None, f"No complete months in {label}.")
        rate = Figure(None, f"No complete months in {label}.")
    else:
        total_income = Figure(money(income))
        total_spending = Figure(money(spending))
        total_savings = Figure(money(savings))
        average = Figure(money((savings / n).quantize(_CENT, rounding=ROUND_HALF_UP)))
        rate = _rate(savings, income, no_income)

    gaps = tuple(months.gap_label(k) for k in keys if k not in complete)
    warnings: List[str] = []
    for f in figures:
        for w in f.warnings:
            if w not in warnings:
                warnings.append(w)
    return WindowView(
        title=title,
        label=label,
        complete_count=n,
        window_length=length,
        count_label=f"{n} of {length} months",
        partial=n < length,
        gaps=gaps,
        income=total_income,
        spending=total_spending,
        savings=total_savings,
        average_savings=average,
        savings_rate=rate,
        warnings=tuple(warnings),
    )


def _window_label(keys: List[str]) -> str:
    first, last = keys[0], keys[-1]
    if _parse_key(first)[0] == _parse_key(last)[0]:
        y = _parse_key(last)[0]
        return f"{calendar.month_abbr[_parse_key(first)[1]]}–{calendar.month_abbr[_parse_key(last)[1]]} {y}"
    return f"{month_label(first)}–{month_label(last)}"


def _balance(coverage: Any) -> Tuple[Figure, Optional[str], Tuple[str, ...]]:
    result = coverage.combined_balance_at_shared_as_of()
    as_of = coverage.as_of()
    date_text = as_of.strftime("%d %b %Y") if as_of else None
    if result.get("status") == "ok":
        return Figure(money(result["total"].amount)), date_text, ()
    reasons = tuple(
        str(m.get("reason", "")) for m in result.get("missing", []) if m.get("reason")
    )
    return Figure(None, "; ".join(reasons) or NO_MONTH_REASON), date_text, reasons


def _fmt_day(day: date) -> str:
    return f"{day.day} {day.strftime('%b %Y')}"


def _readable_reason(reason: str) -> str:
    """Turn a StatementCoverage blocker reason into plain words with readable dates."""
    if reason.startswith("no covering statements"):
        return "no statements yet"
    _, _, dates = reason.partition("missing dates: ")
    if not dates:
        return "no complete month yet"
    spans = []
    for part in dates.split(", "):
        first, sep, last = part.partition("..")
        if not sep:
            continue
        try:
            spans.append(
                f"{_fmt_day(date.fromisoformat(first))} to {_fmt_day(date.fromisoformat(last))}"
            )
        except ValueError:
            continue
    if not spans:
        return "no complete month yet"
    return f"no complete month yet; statements missing {', '.join(spans)}"


def _account_labels(accounts: Dict[str, Any]) -> Dict[str, str]:
    """Stable, readable names for accounts. Raw account ids never reach the page."""
    return {acct: f"Account {i}" for i, acct in enumerate(sorted(accounts), start=1)}


def _coverage_diagnostic(
    coverage: Any, key: Optional[str]
) -> Optional[CoverageDiagnostic]:
    """Readable coverage gaps.

    With ``key`` (a month), lists accounts without a complete statement for that
    month. Without it, lists why no month is complete for every account.
    """
    if coverage is None:
        return None
    accounts = coverage.coverage_report()["accounts"]
    labels = _account_labels(accounts)
    missing: List[str] = []
    note: Optional[str] = None
    if key is not None:
        for acct, info in sorted(accounts.items()):
            status = info["monthStatus"].get(key, "missing")
            if status == "complete":
                continue
            what = (
                "statements cover only part of "
                if status == "partial"
                else "no statements for "
            )

            missing.append(f"{labels[acct]}: {what}{_long_month_label(key)}")
    else:
        for why in coverage.why_no_common_month():
            if why.get("accountId") == "*":
                note = "No month is complete for every account."
                continue
            name = labels.get(str(why.get("accountId")), "Account")
            missing.append(f"{name}: {_readable_reason(str(why.get('reason', '')))}")
    return CoverageDiagnostic(
        total_accounts=len(accounts), missing=tuple(missing), note=note
    )


def _latest_activity(
    coverage: Any,
    latest_activity_date: Optional[date],
    reconcile: Callable[[date, date], Any],
) -> Optional[ActivityView]:
    """Activity for the month containing the latest transaction date.

    Reconciles from the first of that month through ``latest_activity_date``
    (never past it). Shown even when income and spending are zero. Derived from
    transaction dates; the month is only unlabelled as partial when every account
    has a complete statement for it.
    """
    if latest_activity_date is None:
        return None
    key = f"{latest_activity_date.year:04d}-{latest_activity_date.month:02d}"
    start, month_end = month_bounds(
        latest_activity_date.year, latest_activity_date.month
    )
    end = min(month_end, latest_activity_date)
    result = reconcile(start, end)
    period = result.period
    return ActivityView(
        key=key,
        label=_long_month_label(key),
        range_label=f"{_fmt_day(start)} to {_fmt_day(end)}",
        partial=not month_is_complete(coverage, key),
        income=period.income.amount,
        spending=period.spending.amount,
        savings=period.savings.amount,
        warnings=tuple(getattr(result, "warnings", ()) or ()),
    )


UNAVAILABLE_CURRENCY = "Reconciled reporting currently supports GBP only."
UNAVAILABLE_IO = (
    "Local statement or correction data could not be read; figures are withheld."
)
UNAVAILABLE_FORMAT = "Local data has an unexpected format; figures are withheld."
UNAVAILABLE_GENERIC = (
    "Figures could not be reconciled from local data; figures are withheld."
)


def _unavailable_model(reason: str) -> OverviewModel:
    """A model with no month, no windows and no balance, carrying a fixed reason.

    Only constant strings are used so no exception text (paths, amounts) reaches
    the page.
    """
    return OverviewModel(
        as_of_key=None,
        unavailable=Figure(None, reason),
        month=None,
        delta=None,
        balance=Figure(None, reason),
        balance_date=None,
        balance_reasons=(),
    )


def _error_reason(exc: Exception) -> str:
    if isinstance(exc, OSError):
        return UNAVAILABLE_IO
    if isinstance(exc, TypeError):
        return UNAVAILABLE_FORMAT
    if "GBP" in str(exc) or "currency" in str(exc).lower():
        return UNAVAILABLE_CURRENCY
    return UNAVAILABLE_GENERIC


def build_overview_model(
    coverage: Any,
    reconcile: Callable[[date, date], Any],
    *,
    latest_activity_date: Optional[date] = None,
) -> OverviewModel:
    """Build the page model from a StatementCoverage and a reconcile callable.

    ``reconcile(start, end)`` must return an object with ``.period`` (a
    ``ReconciledPeriod``) and optionally ``.warnings``. Only complete months are
    reconciled and summed. ``latest_activity_date`` is the latest transaction
    date seen in the ledger (may be None); it drives the partial activity view
    and is independent of statement metadata. Errors (ValueError, TypeError,
    OSError) from the reconciled report, store or currency check become an
    unavailable model with a fixed, non-private reason instead of raising.
    """
    try:
        return _build_model(coverage, reconcile, latest_activity_date)
    except (ValueError, TypeError, OSError) as exc:
        return _unavailable_model(_error_reason(exc))


def _no_complete_month_model(
    coverage: Any,
    activity: Optional[ActivityView],
    empty_reason: Optional[str],
) -> OverviewModel:
    """No complete common month: show latest activity or the empty state.

    No balance, deltas or annual windows are inferred here.
    """
    if activity is not None:
        reason = NO_MONTH_REASON
    else:
        reason = empty_reason or NO_ACTIVITY_REASON
    return OverviewModel(
        as_of_key=None,
        unavailable=Figure(None, reason),
        month=None,
        delta=None,
        balance=Figure(None, reason),
        balance_date=None,
        balance_reasons=(),
        activity=activity,
        coverage=_coverage_diagnostic(coverage, None),
    )


def _build_model(
    coverage: Any,
    reconcile: Callable[[date, date], Any],
    latest_activity_date: Optional[date],
) -> OverviewModel:
    activity = _latest_activity(coverage, latest_activity_date, reconcile)
    if coverage is None:
        return _no_complete_month_model(None, activity, NO_ACTIVITY_REASON)
    as_of_key = coverage.latest_common_month()
    if as_of_key is None:
        return _no_complete_month_model(coverage, activity, None)

    months = _Months(coverage, reconcile)
    month = months.figures(as_of_key)
    # Diagnostics are only shown when the default activity month is not verified.
    activity_diag = (
        _coverage_diagnostic(coverage, activity.key)
        if activity is not None and activity.partial
        else None
    )

    prior_key = _shift_key(as_of_key, -1)
    if months.status(prior_key) == "complete":
        prior = months.figures(prior_key)
        delta = DeltaView(
            prior_label=_long_month_label(prior_key),
            income=Figure(signed_money(month.income - prior.income)),
            spending=Figure(signed_money(month.spending - prior.spending)),
            savings=Figure(signed_money(month.savings - prior.savings)),
        )
    else:
        unavailable = Figure(
            None,
            f"{_long_month_label(prior_key)} is not complete, so no comparison is shown.",
        )
        delta = DeltaView(
            prior_label=_long_month_label(prior_key),
            income=unavailable,
            spending=unavailable,
            savings=unavailable,
        )

    ytd_keys = _window_keys(as_of_key, "ytd")
    trailing_keys = _window_keys(as_of_key, "trailing")
    windows = (
        _window(
            months,
            "Current year to date",
            ytd_keys,
            _window_label(ytd_keys),
        ),
        _window(
            months,
            "Trailing 12 months",
            trailing_keys,
            _window_label(trailing_keys),
        ),
    )
    balance, balance_date, reasons = _balance(coverage)
    return OverviewModel(
        as_of_key=as_of_key,
        unavailable=Figure(None),
        month=month,
        delta=delta,
        balance=balance,
        balance_date=balance_date,
        balance_reasons=reasons,
        windows=windows,
        activity=activity,
        coverage=activity_diag,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _metric(label: str, figure: Figure) -> html.Div:
    children: List[Any] = [
        html.Div(label, style=_LABEL_STYLE),
        html.Div(
            figure.display(),
            style=_VALUE_STYLE if figure.available else _NA_STYLE,
        ),
    ]
    if not figure.available and figure.reason:
        children.append(html.P(figure.reason, style=_REASON_STYLE))
    return html.Div(
        html.Div(children, className="card-body p-3 p-md-4", style=_CARD_STYLE),
        className="col-12 col-sm-6 col-lg-3",
    )


def _card(children: Any, className: str = "col-12") -> html.Div:
    return html.Div(
        html.Div(children, className="card-body p-3 p-md-4", style=_CARD_STYLE),
        className=f"{className} mb-3",
    )


def _warnings(items: Sequence[str]) -> List[Any]:
    """Raw warnings are collapsed so they do not crowd the savings-first view."""
    if not items:
        return []
    return [
        html.Details(
            [
                html.Summary(
                    f"Raw warnings ({len(items)})",
                    style={"fontSize": "var(--type-xs)", "color": "var(--color-muted)"},
                ),
                html.Ul(
                    [html.Li(w, style=_WARN_STYLE) for w in items], style=_LIST_STYLE
                ),
            ],
            style={"marginTop": "var(--space-2)"},
        )
    ]


def _coverage_block(diag: Optional[CoverageDiagnostic]) -> List[Any]:
    """Plain-language coverage notice; the account list is collapsed."""
    if diag is None:
        return []
    if diag.missing:
        plural = "account" if len(diag.missing) == 1 else "accounts"
        summary = (
            f"Statements are incomplete for {len(diag.missing)} of "
            f"{diag.total_accounts} {plural}."
        )
    else:
        summary = diag.note or "All accounts have statements for this period."
    items = [html.Li(line, style=_WARN_STYLE) for line in diag.missing]
    if diag.note and diag.missing:
        items.insert(0, html.Li(diag.note, style=_WARN_STYLE))
    if not items:
        return [html.P(summary, style=_REASON_STYLE)]
    details = html.Details(
        [
            html.Summary(
                "Coverage details",
                style={"fontSize": "var(--type-xs)", "color": "var(--color-muted)"},
            ),
            html.Ul(items, style=_LIST_STYLE),
        ],
        style={"marginTop": "var(--space-2)"},
    )
    return [html.P(summary, style=_REASON_STYLE), details]


def _hero(label: str, value: str, *, muted: bool = False) -> html.Div:
    return html.Div(
        html.Div(
            [
                html.Div(label, style=_LABEL_STYLE),
                html.Div(
                    value,
                    style={
                        **_VALUE_STYLE,
                        "fontSize": "var(--type-xl, var(--type-lg))",
                        "fontWeight": "600",
                        "color": "var(--color-muted)"
                        if muted
                        else "var(--color-accent, var(--color-ink))",
                    },
                ),
            ],
            className="card-body p-3 p-md-4",
            style=_CARD_STYLE,
        ),
        className="col-12 mb-1",
    )


def _activity_section(model: OverviewModel) -> html.Section:
    a = model.activity
    if a.partial:
        heading = f"Latest activity: {a.label} (partial)"
        saved_label = f"Saved in {a.label} (not verified)"
    else:
        heading = f"Latest activity: {a.label}"
        saved_label = f"Saved in {a.label}"
    notice = (
        html.Div(
            ACTIVITY_NOTICE,
            className="card",
            style={
                "padding": "var(--space-3)",
                "color": "var(--color-warn)",
                "fontSize": "var(--type-sm, var(--type-xs))",
            },
        )
        if a.partial
        else html.Div()
    )
    cards = html.Div(
        [
            _hero(saved_label, money(a.savings), muted=a.partial),
            _metric("Income", Figure(money(a.income))),
            _metric("Spending", Figure(money(a.spending))),
        ],
        className="row g-3",
    )
    return html.Section(
        [
            html.H2(
                heading,
                style={"fontSize": "var(--type-lg)", "marginBottom": "var(--space-1)"},
            ),
            html.P(
                f"Imported transactions, {a.range_label}.",
                style=_REASON_STYLE,
            ),
            notice,
            cards,
            *_coverage_block(model.coverage),
            *_warnings(list(a.warnings)),
        ],
        style=_SECTION_STYLE,
    )


def _empty_section(model: OverviewModel) -> html.Div:
    return html.Div(
        [
            html.Section(
                [
                    html.H2("Overview", style={"fontSize": "var(--type-lg)"}),
                    html.Div(NOT_AVAILABLE, style=_NA_STYLE),
                    html.P(model.unavailable.reason, style=_REASON_STYLE),
                    *_coverage_block(model.coverage),
                ],
                className="card",
                style={"padding": "var(--space-4)"},
            )
        ],
        className="overview-page",
    )


def _month_section(model: OverviewModel) -> html.Section:
    heading = html.H2(
        f"Last complete month: {model.month.label}",
        style={"fontSize": "var(--type-lg)", "marginBottom": "var(--space-3)"},
    )
    m = model.month
    savings_hero = html.Div(
        html.Div(
            [
                html.Div(f"Saved in {m.label}", style=_LABEL_STYLE),
                html.Div(
                    money(m.savings),
                    style={
                        **_VALUE_STYLE,
                        "fontSize": "var(--type-xl, var(--type-lg))",
                        "fontWeight": "600",
                        "color": "var(--color-accent, var(--color-ink))",
                    },
                ),
            ],
            className="card-body p-3 p-md-4",
            style=_CARD_STYLE,
        ),
        className="col-12 mb-1",
    )
    cards = html.Div(
        [
            savings_hero,
            _metric("Savings rate", m.rate),
            _metric("Income", Figure(money(m.income))),
            _metric("Spending", Figure(money(m.spending))),
        ],
        className="row g-3",
    )
    delta = model.delta
    delta_rows = html.Div(
        [
            _metric(f"Income vs {delta.prior_label}", delta.income),
            _metric(f"Spending vs {delta.prior_label}", delta.spending),
            _metric(f"Savings vs {delta.prior_label}", delta.savings),
        ],
        className="row g-3 mt-1",
    )
    balance_text = html.Div(
        [
            html.Div(
                f"Verified combined balance at {model.balance_date}"
                if model.balance_date
                else "Verified combined balance",
                style=_LABEL_STYLE,
            ),
            html.Div(
                model.balance.display(),
                style=_VALUE_STYLE if model.balance.available else _NA_STYLE,
            ),
            *(
                [html.P(model.balance.reason, style=_REASON_STYLE)]
                if not model.balance.available
                else []
            ),
        ]
    )
    notes: List[str] = list(m.warnings)
    if not m.coverage_complete:
        notes.append("Card statements for this month are not fully covered.")
    return html.Section(
        [
            heading,
            cards,
            html.H3(
                f"Change from {delta.prior_label}" if delta else "Change",
                style={"fontSize": "var(--type-base)", "marginTop": "var(--space-4)"},
            ),
            delta_rows,
            html.Div(
                balance_text, className="card mt-3", style={"padding": "var(--space-3)"}
            ),
            *_warnings(notes),
        ],
        style=_SECTION_STYLE,
    )


def _window_card(window: WindowView) -> html.Div:
    total_label = "Total savings (partial)" if window.partial else "Total savings"
    count_text = window.count_label + (" (partial)" if window.partial else "")
    gap_items = (
        [
            html.Ul(
                [html.Li(g, style=_WARN_STYLE) for g in window.gaps], style=_LIST_STYLE
            )
        ]
        if window.gaps
        else [html.P("No gaps or partial months.", style=_REASON_STYLE)]
    )
    body = [
        html.H3(
            window.title,
            style={"fontSize": "var(--type-base)", "marginBottom": "var(--space-1)"},
        ),
        html.P(window.label, style=_REASON_STYLE),
        html.Div(count_text, style={**_VALUE_STYLE, "marginTop": "var(--space-2)"}),
        html.Div(total_label, style={**_LABEL_STYLE, "marginTop": "var(--space-3)"}),
        html.Div(
            window.savings.display(),
            style=_VALUE_STYLE if window.savings.available else _NA_STYLE,
        ),
        *(
            [html.P(window.savings.reason, style=_REASON_STYLE)]
            if not window.savings.available
            else []
        ),
        _metric_inline("Average monthly savings", window.average_savings),
        _metric_inline("Savings rate", window.savings_rate),
        _metric_inline("Income (total)", window.income),
        _metric_inline("Spending (total)", window.spending),
        html.Div(
            "Gaps and partial months",
            style={**_LABEL_STYLE, "marginTop": "var(--space-3)"},
        ),
        *gap_items,
        *_warnings(list(window.warnings)),
    ]
    return html.Div(
        html.Div(body, className="card-body p-3 p-md-4", style=_CARD_STYLE),
        className="col-12 col-lg-6 mb-3",
        style={"display": "flex"},
    )


def _metric_inline(label: str, figure: Figure) -> html.Div:
    children: List[Any] = [
        html.Div(label, style={**_LABEL_STYLE, "marginTop": "var(--space-3)"}),
        html.Div(
            figure.display(),
            style=_VALUE_STYLE if figure.available else _NA_STYLE,
        ),
    ]
    if not figure.available and figure.reason:
        children.append(html.P(figure.reason, style=_REASON_STYLE))
    return html.Div(children)


def render_overview(model: OverviewModel) -> html.Div:
    """Latest activity first; verified month, balance and annual sections below.

    Each section is independent: partial activity never feeds a verified total.
    """
    sections: List[Any] = []
    if model.activity is not None:
        sections.append(_activity_section(model))
    if model.as_of_key is not None and model.month is not None:
        annual = html.Section(
            [
                html.H2(
                    "Annual savings (verified months only)",
                    style={"fontSize": "var(--type-lg)"},
                ),
                html.Div([_window_card(w) for w in model.windows], className="row g-3"),
            ],
            style=_SECTION_STYLE,
        )
        sections.append(_month_section(model))
        sections.append(annual)
    if not sections:
        return _empty_section(model)
    return html.Div(sections, className="overview-page")


def bind_dashboard(dashboard: Any) -> PageSpec:
    """Return the page spec bound to a dashboard.

    The layout reads ``dashboard.statement_coverage`` and calls
    ``dashboard.reconciled_period`` when rendered, so it always sees current data.
    """

    def layout() -> html.Div:
        rows = getattr(dashboard, "categorized_data", None) or []
        dates = observed_dates(rows)
        model = build_overview_model(
            dashboard.statement_coverage,
            lambda start, end: dashboard.reconciled_period(start, end),
            latest_activity_date=max(dates) if dates else None,
        )
        return render_overview(model)

    return dataclasses.replace(PAGE, layout_fn=layout)


def _placeholder_layout() -> html.Div:
    return html.Div(
        [
            html.Section(
                [
                    html.H2(
                        "Last complete month", style={"fontSize": "var(--type-lg)"}
                    ),
                    html.Div(NOT_AVAILABLE, style=_NA_STYLE),
                    html.P(
                        "Overview is not connected to a dashboard.", style=_REASON_STYLE
                    ),
                ],
                className="card",
                style={"padding": "var(--space-4)"},
            )
        ],
        className="overview-page",
    )


PAGE = PageSpec(
    id=PAGE_ID,
    title=PAGE_TITLE,
    path=PAGE_PATH,
    layout_fn=_placeholder_layout,
    register_callbacks_fn=None,
    nav_order=10,
)
