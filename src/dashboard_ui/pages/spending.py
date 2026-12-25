"""Spending drill-down and all-outgoings page (issue #5).

Consumer only. ``bind_dashboard(dashboard)`` returns the ``PageSpec`` the shell
registers. Every callback closes over the dashboard. Nothing here classifies,
matches transfers, or computes totals other than summing displayed rows.

Layout, top to bottom: one status message (with collapsed diagnostics), the
headline and category summary, the filters, then a bounded page of outgoings
with an explicit "Show more" control. Filter changes reset the page to the
first ``PAGE_SIZE`` rows, so the list never shows a stale page.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from dash import Input, Output, State, ctx, dcc, html

from ... import spending as q
from ..registry import PageSpec

PAGE_ID = "spending"
PAGE_PATH = "/spending"
PAGE_TITLE = "Spending"
NAV_ORDER = 20  # after Overview (10), before Bills (30)
PAGE_SIZE = 25
CARD_PAYMENTS_PATH = "/card-payments"  # separate page; linked, not embedded

START_ID = "spending-start"
END_ID = "spending-end"
MERCHANT_ID = "spending-merchant"
ACCOUNT_ID = "spending-account"
RECURRING_WRAP_ID = "spending-recurring-wrap"
RECURRING_ID = "spending-recurring"
RECURRING_LABEL_ID = "spending-recurring-label"
RECURRING_REASON_ID = "spending-recurring-reason"
AMOUNT_MIN_ID = "spending-amount-min"
AMOUNT_MAX_ID = "spending-amount-max"
STATUS_ID = "spending-status"
SUMMARY_ID = "spending-summary"
ROWS_ID = "spending-rows"
LOAD_MORE_ID = "spending-load-more"
LIMIT_ID = "spending-limit"

RECURRING_UNAVAILABLE_LABEL = "Recurring: Not available for these transactions"
RECURRING_UNAVAILABLE_REASON = "These transactions do not have recurring labels yet. Review scheduled payments on the Bills page."
NO_MERCHANT_TEXT = "No merchant recorded"
PARTIAL_COVERAGE_TEXT = (
    "Some card statements in this period are incomplete. Card spending may be "
    "provisional or understated."
)

_CONTROL_STYLE = {
    "minHeight": "44px",
    "width": "100%",
    "boxSizing": "border-box",
    "maxWidth": "100%",
    "padding": "0.5rem",
    "fontSize": "1rem",
}
_GRID_STYLE = {
    "display": "grid",
    "gridTemplateColumns": "repeat(auto-fit, minmax(min(100%, 12rem), 1fr))",
    "gap": "0.75rem",
    "alignItems": "end",
}
_WRAP_STYLE = {
    "overflowWrap": "anywhere",
    "maxWidth": "100%",
    "boxSizing": "border-box",
}
_SUMMARY_STYLE = {
    "minHeight": "44px",
    "display": "flex",
    "alignItems": "center",
    "flexWrap": "wrap",
    "gap": "0.5rem",
    "cursor": "pointer",
}
_BUTTON_STYLE = {"minHeight": "44px", "padding": "0.5rem 1rem", "fontSize": "1rem"}


def _placeholder_layout():
    return html.Div(
        [
            html.H1(PAGE_TITLE),
            html.P("Spending data is not connected. Bind the page to a dashboard."),
        ]
    )


# Module-level descriptor for the registry. Real data is bound via
# ``bind_dashboard``; this placeholder never reads any data.
PAGE = PageSpec(
    id=PAGE_ID,
    title=PAGE_TITLE,
    path=PAGE_PATH,
    layout_fn=_placeholder_layout,
    register_callbacks_fn=None,
    nav_order=NAV_ORDER,
)


@dataclass(frozen=True)
class _View:
    status: list  # one primary message plus collapsed diagnostics
    merchant_options: list
    account_options: list
    summary: list
    rows: list
    live: bool
    start_text: str
    end_text: str


def _text(value: str) -> html.P:
    return html.P(value, style=_WRAP_STYLE)


def _empty_view(start_text, end_text, problems: list) -> _View:
    return _View(
        _status(problems),
        [],
        [],
        [_text("No results to show.")],
        [],
        False,
        start_text or "",
        end_text or "",
    )


def _build_view(
    dashboard,
    start_text: Optional[str],
    end_text: Optional[str],
    merchant: Optional[str],
    account: Optional[str],
    recurring: Optional[str],
    amount_min_text: Optional[str],
    amount_max_text: Optional[str],
    limit: int = PAGE_SIZE,
    notice: Optional[str] = None,
) -> _View:
    """Single calculation path: reconcile via the dashboard and render one page of rows.

    ``problems`` is ordered by priority. The first entry is the primary message;
    the rest go into collapsed diagnostics. ``notice`` is a higher-priority
    message supplied by the caller, such as partial coverage of the default range.
    """
    problems: list = [notice] if notice else []
    start = q.parse_iso_date(start_text)
    end = q.parse_iso_date(end_text)
    if start is None or end is None or end < start:
        problems.append(
            "Choose a valid start and end date. The end must not be before the start."
        )
        return _empty_view(start_text, end_text, problems)

    amount_min = _parse_bound(amount_min_text, "Minimum amount", problems)
    amount_max = _parse_bound(amount_max_text, "Maximum amount", problems)

    try:
        reconciled = dashboard.reconciled_period(start, end)
    except ValueError as exc:
        problems.append(str(exc))
        return _empty_view(start.isoformat(), end.isoformat(), problems)

    period = reconciled.period
    coverage = getattr(dashboard, "statement_coverage", None)
    if not notice and coverage is not None:
        month = start.replace(day=1)
        while month <= end:
            if not q.month_is_complete(coverage, month.strftime("%Y-%m")):
                problems.insert(
                    0,
                    "This range includes months without complete statements for every account. Totals reflect imported transactions only.",
                )
                break
            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    if not period.coverage_complete and not notice and not problems:
        problems.insert(0, PARTIAL_COVERAGE_TEXT)
    problems.extend(reconciled.warnings)

    live = q.recurring_live(period.transactions)
    rows = q.outgoing_rows(period.transactions)
    flt = q.OutgoingFilter(
        merchant=merchant or None,
        account_id=account or None,
        recurring=(recurring or "all") if live else "all",
        amount_min=amount_min,
        amount_max=amount_max,
    )
    visible = q.apply_filter(rows, flt)

    return _View(
        _status(problems),
        _merchant_options(rows),
        _account_options(rows),
        _summary(period, start, end, visible),
        _rows(period, visible, limit),
        live,
        start.isoformat(),
        end.isoformat(),
    )


def _parse_bound(text: Optional[str], name: str, problems: list) -> Optional[Decimal]:
    try:
        return q.parse_amount(text)
    except ValueError:
        problems.append(f"{name} is ignored because it is not a number.")
        return None


def _status(problems: list) -> list:
    """One clear message at the top; every other problem is collapsed under diagnostics."""
    if not problems:
        return []
    primary, *details = problems
    children: list = [
        html.Div([html.P(primary)], role="alert", style=_WRAP_STYLE),
    ]
    if details:
        children.append(
            html.Details(
                [
                    html.Summary(f"Diagnostics ({len(details)})", style=_SUMMARY_STYLE),
                    html.Ul([html.Li(item, style=_WRAP_STYLE) for item in details]),
                ],
                style=_WRAP_STYLE,
            )
        )
    return children


def _merchant_options(rows) -> list:
    names = sorted({row.merchant for row in rows if row.merchant})
    return [{"label": name, "value": name} for name in names]


def _account_options(rows) -> list:
    accounts = sorted({row.account_id for row in rows})
    return [{"label": acct, "value": acct} for acct in accounts]


def _confidence_text(row) -> str:
    if row.confidence == "confident":
        return "Confident"
    return f"Uncertain: {row.label}" if row.label else "Uncertain"


def _group_label(group: str, subgroup: Optional[str]) -> str:
    return f"{group} > {subgroup}" if subgroup else group


def _summary(period, start: date, end: date, visible) -> list:
    """Headline and category summary. Totals are sums of the visible rows only."""
    children: list = [
        html.P(
            f"Reconciled spending, {start.isoformat()} to {end.isoformat()}: "
            f"{q.format_money(period.spending.amount)}",
            style=_WRAP_STYLE,
        ),
        html.P(
            f"Visible total: {q.format_money(q.total(visible))} across "
            f"{len(visible)} row(s).",
            style=_WRAP_STYLE,
            **{"aria-live": "polite"},
        ),
    ]
    groups = q.group_totals(visible)
    if groups:
        children.append(
            html.Section(
                [
                    html.H2("By category"),
                    html.Ul(
                        [
                            html.Li(
                                f"{_group_label(group, subgroup)}: "
                                f"{q.format_money(amount)} ({count} row(s))",
                                style=_WRAP_STYLE,
                            )
                            for group, subgroup, amount, count in groups
                        ]
                    ),
                ]
            )
        )
    return children


def _rows(period, visible, limit: int) -> list:
    """One bounded page of outgoings, then the suspected and review sections."""
    shown = visible[:limit]
    children: list = [html.H2("All outgoings")]
    if not visible:
        children.append(_text("No outgoings match these filters."))
    else:
        children.append(
            html.P(
                f"Showing {len(shown)} of {len(visible)} outgoings, newest first.",
                style=_WRAP_STYLE,
                **{"aria-live": "polite"},
            )
        )
        children.append(html.Div([_outgoing_details(row) for row in shown]))
    children.append(_suspected_section(period))
    children.extend(_review_section(period))
    return children


def _outgoing_details(row):
    details = [
        ("Date", row.posted_on.isoformat()),
        ("Merchant", row.merchant or NO_MERCHANT_TEXT),
        ("Account", row.account_id),
        ("Category", _group_label(row.group, row.subgroup)),
        ("Amount", q.format_money(row.amount)),
        ("Source reference", row.source_ref),
        ("Confidence", _confidence_text(row)),
        (
            "Recurring",
            "Unknown" if row.recurring is None else ("Yes" if row.recurring else "No"),
        ),
    ]
    return html.Details(
        [
            html.Summary(
                f"{row.posted_on.isoformat()} {row.merchant or NO_MERCHANT_TEXT} "
                f"{q.format_money(row.amount)} {_confidence_text(row)}",
                style=_SUMMARY_STYLE,
            ),
            html.Dl(
                [
                    item
                    for name, value in details
                    for item in (html.Dt(name), html.Dd(value))
                ],
                style=_WRAP_STYLE,
            ),
        ],
        style={"minHeight": "44px", "maxWidth": "100%", "boxSizing": "border-box"},
    )


def _suspected_section(period) -> html.Section:
    items = q.suspected_transfers(period)
    children: list = [
        html.H2("Suspected transfers (not counted)"),
        _text(
            "These are suspected transfers awaiting confirmation. They are excluded "
            "from spending and from outgoings totals."
        ),
    ]
    if not items:
        children.append(_text("None in this period."))
    else:
        children.append(
            html.Ul(
                [
                    html.Li(
                        f"{q.format_money(item.amount)} {item.label}. {item.warning}",
                        style=_WRAP_STYLE,
                    )
                    for item in items
                ]
            )
        )
    return html.Section(children, **{"aria-label": "Suspected transfers"})


def _review_section(period) -> list:
    items = q.other_review_items(period)
    if not items:
        return []
    return [
        html.H2("Needs review"),
        html.Ul(
            [
                html.Li(
                    f"{item.label}: {item.warning}"
                    + (
                        f" ({q.format_money(item.amount.amount)})"
                        if item.amount
                        else ""
                    ),
                    style=_WRAP_STYLE,
                )
                for item in items
            ]
        ),
    ]


def _recurring_control(live: bool) -> html.Div:
    """Recurring filter. Disabled, with visible text and aria-disabled, until live."""
    if live:
        return html.Div(
            [
                html.Span("Recurring", id=RECURRING_LABEL_ID),
                dcc.Dropdown(
                    id=RECURRING_ID,
                    options=[
                        {"label": "All", "value": "all"},
                        {"label": "Yes", "value": "yes"},
                        {"label": "No", "value": "no"},
                    ],
                    value="all",
                    clearable=False,
                    style=_CONTROL_STYLE,
                ),
            ],
            id=RECURRING_WRAP_ID,
        )
    return html.Div(
        [
            html.Span(RECURRING_UNAVAILABLE_LABEL, id=RECURRING_LABEL_ID),
            dcc.Dropdown(
                id=RECURRING_ID,
                options=[{"label": "All", "value": "all"}],
                value="all",
                disabled=True,
                clearable=False,
                style=_CONTROL_STYLE,
            ),
            html.P(RECURRING_UNAVAILABLE_REASON, id=RECURRING_REASON_ID),
        ],
        id=RECURRING_WRAP_ID,
        **{"aria-disabled": "true", "aria-describedby": RECURRING_REASON_ID},
    )


def _field(label: str, control, label_for: Optional[str] = None) -> html.Div:
    return html.Div(
        [
            html.Label(label, htmlFor=label_for) if label_for else html.Span(label),
            control,
        ]
    )


def _filters(view: _View) -> html.Div:
    return html.Div(
        [
            _field(
                "Start date",
                dcc.Input(
                    id=START_ID,
                    type="date",
                    value=view.start_text,
                    style=_CONTROL_STYLE,
                ),
                START_ID,
            ),
            _field(
                "End date",
                dcc.Input(
                    id=END_ID,
                    type="date",
                    value=view.end_text,
                    style=_CONTROL_STYLE,
                ),
                END_ID,
            ),
            _field(
                "Merchant",
                dcc.Dropdown(
                    id=MERCHANT_ID,
                    options=view.merchant_options,
                    placeholder="All merchants",
                    style=_CONTROL_STYLE,
                ),
            ),
            _field(
                "Account",
                dcc.Dropdown(
                    id=ACCOUNT_ID,
                    options=view.account_options,
                    placeholder="All accounts",
                    style=_CONTROL_STYLE,
                ),
            ),
            _recurring_control(view.live),
            _field(
                "Minimum amount (£, absolute)",
                dcc.Input(
                    id=AMOUNT_MIN_ID,
                    type="text",
                    inputMode="decimal",
                    placeholder="e.g. 10.00",
                    style=_CONTROL_STYLE,
                ),
                AMOUNT_MIN_ID,
            ),
            _field(
                "Maximum amount (£, absolute)",
                dcc.Input(
                    id=AMOUNT_MAX_ID,
                    type="text",
                    inputMode="decimal",
                    placeholder="e.g. 100.00",
                    style=_CONTROL_STYLE,
                ),
                AMOUNT_MAX_ID,
            ),
        ],
        style=_GRID_STYLE,
        role="group",
        **{"aria-label": "Spending filters"},
    )


def _controls(view: _View) -> list:
    return [
        html.H1(PAGE_TITLE),
        html.P(
            html.A("Card payments", href=CARD_PAYMENTS_PATH),
            style=_WRAP_STYLE,
        ),
        html.Div(view.status, id=STATUS_ID),
        html.Div(view.summary, id=SUMMARY_ID, style=_WRAP_STYLE),
        _filters(view),
        html.Div(view.rows, id=ROWS_ID, style=_WRAP_STYLE),
        html.Button(
            "Show more outgoings",
            id=LOAD_MORE_ID,
            n_clicks=0,
            style=_BUTTON_STYLE,
        ),
        dcc.Store(id=LIMIT_ID, data=PAGE_SIZE),
    ]


def bind_dashboard(dashboard) -> PageSpec:
    """Return the spending ``PageSpec`` bound to one dashboard instance."""

    def layout_fn():
        default = q.default_range(
            dashboard.statement_coverage,
            q.observed_dates(dashboard.categorized_data or []),
        )
        if default is None:
            return html.Div(
                [html.H1(PAGE_TITLE), _text("No transactions are loaded yet.")]
            )
        view = _build_view(
            dashboard,
            default.start.isoformat(),
            default.end.isoformat(),
            None,
            None,
            "all",
            None,
            None,
            notice=default.warning,
        )
        return html.Div(_controls(view), className="spending-page")

    def register_callbacks_fn(app) -> None:
        outputs = [
            Output(STATUS_ID, "children"),
            Output(MERCHANT_ID, "options"),
            Output(ACCOUNT_ID, "options"),
            Output(SUMMARY_ID, "children"),
            Output(ROWS_ID, "children"),
            Output(LIMIT_ID, "data"),
        ]
        inputs = [
            Input(START_ID, "value"),
            Input(END_ID, "value"),
            Input(MERCHANT_ID, "value"),
            Input(ACCOUNT_ID, "value"),
            Input(RECURRING_ID, "value"),
            Input(AMOUNT_MIN_ID, "value"),
            Input(AMOUNT_MAX_ID, "value"),
            Input(LOAD_MORE_ID, "n_clicks"),
        ]
        state = [State(LIMIT_ID, "data")]

        @app.callback(outputs, inputs, state)
        def _update_spending(
            start, end, merchant, account, recurring, amin, amax, _more, current
        ):
            # Any filter change restarts at the first page. Only "Show more" grows it.
            if ctx.triggered_id == LOAD_MORE_ID:
                limit = (current or PAGE_SIZE) + PAGE_SIZE
            else:
                limit = PAGE_SIZE
            view = _build_view(
                dashboard,
                start,
                end,
                merchant,
                account,
                recurring,
                amin,
                amax,
                limit=limit,
            )
            return [
                view.status,
                view.merchant_options,
                view.account_options,
                view.summary,
                view.rows,
                limit,
            ]

    return PageSpec(
        id=PAGE_ID,
        title=PAGE_TITLE,
        path=PAGE_PATH,
        layout_fn=layout_fn,
        register_callbacks_fn=register_callbacks_fn,
        nav_order=NAV_ORDER,
    )
