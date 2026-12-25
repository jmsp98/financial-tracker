"""Card payments page: confirm or reject possible card payments, and list one-sided repayments.

Secondary page, reached from the Spending page's "Card payments" link. ``PAGE`` is
an unbound descriptor; the integrator wires the real page with::

    spec = card_payments.bind_dashboard(dashboard)

Consumer only. Pairing, eligibility and totals come from
``finance_reporting.reconcile_imported_period``; this page only records a user
decision through ``card_payment_review.CardPaymentReviewStore``.

Writes are guarded. A confirm or reject click carries only a proposal id. Before
any write the handler reloads the full history, reconciles it again, and writes
only if that id is still a pending proposal. The fingerprints written come from
the fresh proposal, never from the browser.

Nothing here shows raw ids in primary labels. Candidate pairs show dates, money and
descriptions. One-sided repayments are capped at ``RECENT_LIMIT`` rows and are
stated as not counted as spending.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Optional, Sequence, Tuple

from dash import ALL, Input, Output, ctx, html
from dash.exceptions import PreventUpdate

from ...card_payment_review import CardPaymentProposal, proposal_id
from ...finance_reporting import LABEL_CARD_SIDE_MISSING, LABEL_RECEIPT
from ..registry import PageSpec

PAGE_ID = "card-payments"
PAGE_PATH = "/card-payments"
PAGE_TITLE = "Card payments"
NAV_ORDER = 40  # after Bills (30); secondary, reached from Spending
RECENT_LIMIT = 10
ACTION_TYPE = "card-payments-action"  # pattern-matching id type for buttons
STATUS_ID = "card-payments-status"
BODY_ID = "card-payments-body"
ACTIONS = frozenset({"confirm", "reject"})

NO_HISTORY_TEXT = "No transactions imported yet."
NO_PROPOSALS_TEXT = "No possible card payments are waiting for your review."
ONE_SIDED_EMPTY_TEXT = "No recent one-sided card repayments."
NOT_SPENDING_TEXT = (
    "One-sided repayments are not counted as spending. Each one is a card payment "
    "with only one side imported."
)
COVERAGE_PARTIAL_TEXT = (
    "Some card statements in this history are incomplete, so card payments may be "
    "understated."
)
COVERAGE_COMPLETE_TEXT = "Card statement coverage is complete for this history."

_CARD_STYLE = {
    "border": "1px solid #ddd",
    "borderRadius": "6px",
    "padding": "0.75rem",
    "marginBottom": "0.75rem",
    "overflowWrap": "anywhere",
}
_BUTTON_STYLE = {"minHeight": "44px", "marginRight": "0.5rem", "padding": "0.5rem 1rem"}


# ---------------------------------------------------------------------------
# Data loading (pure over the dashboard object)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class View:
    proposals: Tuple[CardPaymentProposal, ...] = ()
    one_sided: Tuple[object, ...] = ()  # most recent first, capped at RECENT_LIMIT
    one_sided_total: int = 0
    stale_count: int = 0
    coverage_complete: bool = True
    warnings: Tuple[str, ...] = field(default_factory=tuple)
    has_history: bool = False
    error: Optional[str] = None


def _row_date(value: object) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def _history_bounds(rows: Sequence[dict]) -> Optional[Tuple[date, date]]:
    dates = [d for d in (_row_date(r.get("date")) for r in rows) if d is not None]
    if not dates:
        return None
    return min(dates), max(dates)


def _is_one_sided(tx) -> bool:
    return tx.label in (LABEL_RECEIPT, LABEL_CARD_SIDE_MISSING)


def load_view(dashboard, store) -> View:
    """Reconcile the full history once and split out pending proposals and one-sided legs.

    A malformed history or store is reported as an error. Nothing is written.
    """
    rows = list(getattr(dashboard, "categorized_data", None) or [])
    bounds = _history_bounds(rows)
    if bounds is None:
        return View()
    start, end = bounds
    try:
        result = dashboard.reconciled_period(
            start, end, read_card_payment_decisions=store.read
        )
    except (ValueError, TypeError) as exc:
        return View(has_history=True, error=f"Card payments unavailable: {exc}")
    one_sided = sorted(
        (tx for tx in result.period.transactions if _is_one_sided(tx)),
        key=lambda tx: tx.posted_on,
        reverse=True,
    )
    return View(
        proposals=tuple(result.card_payment_proposals),
        one_sided=tuple(one_sided[:RECENT_LIMIT]),
        one_sided_total=len(one_sided),
        stale_count=len(result.stale_card_payment_decisions),
        coverage_complete=bool(result.period.coverage_complete),
        warnings=tuple(result.warnings),
        has_history=True,
    )


# ---------------------------------------------------------------------------
# Decisions (revalidated on every write)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionResult:
    message: str
    error: bool = False


def _fail(message: str) -> ActionResult:
    return ActionResult(message=message, error=True)


def handle_decision(dashboard, store, pid: str, action: str) -> ActionResult:
    """Confirm or reject one pending proposal. Revalidates before any write."""
    if action not in ACTIONS:
        return _fail("Unknown action.")
    view = load_view(dashboard, store)
    if view.error:
        return _fail(f"Nothing was changed. {view.error}")
    proposal = next((p for p in view.proposals if p.proposal_id == pid), None)
    if proposal is None:
        return _fail(
            "That possible card payment is no longer pending, so nothing was changed. "
            "Refresh the page to see the current list."
        )
    if proposal_id(proposal.outflow_fingerprint, proposal.inflow_fingerprint) != pid:
        return _fail(
            "Nothing was changed: the proposal did not match. Refresh the page."
        )
    try:
        store.record(
            outflow_fingerprint=proposal.outflow_fingerprint,
            inflow_fingerprint=proposal.inflow_fingerprint,
            decision=action,
        )
    except (OSError, ValueError) as exc:
        return _fail(f"Could not save the decision. The file was not changed: {exc}")
    amount = money(proposal.amount)
    when = _date_text(proposal.outflow_on)
    if action == "confirm":
        return ActionResult(
            f"Confirmed: {amount} paid on {when} is a card payment. It is not counted as "
            "spending. Totals update on the next page load."
        )
    return ActionResult(
        f"Rejected: {amount} on {when} will not be treated as a card payment. "
        "It is counted as spending and will not be proposed again."
    )


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def money(amount: Decimal) -> str:
    sign = "\u2212" if amount < 0 else ""
    return f"{sign}£{abs(amount):,.2f}"


def _date_text(value: date) -> str:
    return f"{value.day} {value:%b %Y}"


def _description(value: object, fallback: str) -> str:
    text = str(value).strip() if value else ""
    return text or fallback


def _proposal_card(p: CardPaymentProposal):
    outflow_text = _description(getattr(p, "outflow_description", None), "Bank debit")
    inflow_text = _description(
        getattr(p, "inflow_description", None), "Card payment received"
    )
    return html.Div(
        [
            html.H3(f"Possible card payment: {money(p.amount)}"),
            html.P(f"Bank: {_date_text(p.outflow_on)} · {outflow_text}"),
            html.P(f"Card: {_date_text(p.inflow_on)} · {inflow_text}"),
            html.Div(
                [
                    html.Button(
                        "Confirm card payment",
                        id={
                            "type": ACTION_TYPE,
                            "action": "confirm",
                            "pid": p.proposal_id,
                        },
                        n_clicks=0,
                        style=_BUTTON_STYLE,
                    ),
                    html.Button(
                        "Not a card payment",
                        id={
                            "type": ACTION_TYPE,
                            "action": "reject",
                            "pid": p.proposal_id,
                        },
                        n_clicks=0,
                        style=_BUTTON_STYLE,
                    ),
                ]
            ),
        ],
        style=_CARD_STYLE,
    )


def _one_sided_row(tx):
    label = (
        "Card side received" if tx.label == LABEL_RECEIPT else "Card side not imported"
    )
    desc = _description(tx.merchant, label)
    return html.Li(
        f"{_date_text(tx.posted_on)} · {desc} · {money(abs(tx.amount.amount))} · {label}"
    )


def _body(view: View):
    if view.error:
        return [html.Div(view.error, role="alert", className="alert alert-danger")]
    if not view.has_history:
        return [html.P(NO_HISTORY_TEXT)]
    children = [html.H2("Possible card payments")]
    if view.proposals:
        children.extend(_proposal_card(p) for p in view.proposals)
    else:
        children.append(html.P(NO_PROPOSALS_TEXT))
    if view.stale_count:
        children.append(
            html.P(
                f"{view.stale_count} saved decision(s) no longer match a transaction "
                "pair and were not applied."
            )
        )
    children.append(html.H2("Recent one-sided repayments"))
    if view.one_sided:
        children.append(html.Ul([_one_sided_row(tx) for tx in view.one_sided]))
        if view.one_sided_total > len(view.one_sided):
            children.append(
                html.P(
                    f"Showing the {len(view.one_sided)} most recent of "
                    f"{view.one_sided_total}."
                )
            )
    else:
        children.append(html.P(ONE_SIDED_EMPTY_TEXT))
    children.append(html.P(NOT_SPENDING_TEXT))
    children.append(
        html.P(
            COVERAGE_COMPLETE_TEXT if view.coverage_complete else COVERAGE_PARTIAL_TEXT
        )
    )
    if view.warnings:
        children.append(
            html.Details(
                [
                    html.Summary("Import notes"),
                    html.Ul([html.Li(w) for w in view.warnings]),
                ]
            )
        )
    return children


def _layout_for(dashboard, store):
    return html.Div(
        [
            html.Div(id=STATUS_ID, role="status"),
            html.Div(_body(load_view(dashboard, store)), id=BODY_ID),
        ],
        className="card-payments-page",
    )


def _unbound_layout():
    return html.Div(
        [
            html.H1(PAGE_TITLE),
            html.P("This page is not connected to a dashboard yet."),
        ],
        className="card-payments-page",
    )


# ---------------------------------------------------------------------------
# Callbacks and binding
# ---------------------------------------------------------------------------


def _register(app, dashboard, store) -> None:
    @app.callback(
        Output(STATUS_ID, "children"),
        Output(BODY_ID, "children"),
        Input({"type": ACTION_TYPE, "action": ALL, "pid": ALL}, "n_clicks"),
        prevent_initial_call=True,
    )
    def on_decision(clicks):
        triggered = ctx.triggered_id
        if not isinstance(triggered, dict) or triggered.get("type") != ACTION_TYPE:
            raise PreventUpdate
        if not any(clicks or []):  # initial render or re-render: no click yet
            raise PreventUpdate
        result = handle_decision(
            dashboard, store, triggered.get("pid", ""), triggered.get("action", "")
        )
        status = html.P(result.message, role="alert" if result.error else "status")
        return status, _body(load_view(dashboard, store))


def bind_dashboard(
    dashboard,
    *,
    store=None,
) -> PageSpec:
    """Return the page descriptor bound to ``dashboard`` and its review store.

    ``store`` defaults to ``dashboard.card_payment_store``, so the page and
    ``reconciled_period`` read and write the same file.
    """
    review = store if store is not None else dashboard.card_payment_store

    def layout_fn():
        return _layout_for(dashboard, review)

    def register_callbacks(app) -> None:
        _register(app, dashboard, review)

    return PageSpec(
        id=PAGE_ID,
        title=PAGE_TITLE,
        path=PAGE_PATH,
        layout_fn=layout_fn,
        register_callbacks_fn=register_callbacks,
        nav_order=NAV_ORDER,
    )


PAGE = PageSpec(
    id=PAGE_ID,
    title=PAGE_TITLE,
    path=PAGE_PATH,
    layout_fn=_unbound_layout,
    register_callbacks_fn=None,
    nav_order=NAV_ORDER,
)
