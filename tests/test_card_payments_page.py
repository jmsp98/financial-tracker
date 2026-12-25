"""Synthetic tests for the card payments page. No real statements or records.

Run with: venv/bin/python -m pytest tests/test_card_payments_page.py
"""

import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

dash = pytest.importorskip("dash")
from dash import html  # noqa: E402

from src.card_payment_review import CardPaymentReviewStore, proposal_id  # noqa: E402
from src.dashboard_ui import registry  # noqa: E402
from src.dashboard_ui.pages import card_payments as cp  # noqa: E402
from src.finance_reporting import reconcile_imported_period  # noqa: E402

BANK = "chk"
CARD = "amex"
TODAY = date(2026, 12, 24)


def row(account, on, amount, desc, **extra):
    base = {"account_id": account, "date": on, "amount": amount, "description": desc}
    base.update(extra)
    return base


def pair_rows(debit_desc="FASTPAY 4471", amount="300.00", on="2025-03-10"):
    """One unguarded bank debit and a matching card receipt, five days or fewer apart."""
    return [
        row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary"),
        row(BANK, on, f"-{amount}", debit_desc),
        row(CARD, "2025-03-11", amount, "PAYMENT RECEIVED", account_kind="credit_card"),
        row(CARD, "2025-03-04", "-120.00", "SHOP ALPHA", account_kind="credit_card"),
    ]


def one_sided_rows(count, start=date(2025, 4, 1)):
    """Card receipts with no bank debit: one-sided repayments, not proposals."""
    from datetime import timedelta

    return [
        row(
            CARD,
            (start + timedelta(days=i * 3)).isoformat(),
            f"{10 + i}.00",
            "PAYMENT RECEIVED",
            account_kind="credit_card",
        )
        for i in range(count)
    ]


class FakeDashboard:
    """Mirrors FinancialDashboard.reconciled_period, including the decisions reader."""

    def __init__(self, rows, store):
        self.categorized_data = rows
        self.card_payment_store = store
        self.reader_seen = []

    def reconciled_period(self, start, end, read_card_payment_decisions=None):
        if read_card_payment_decisions is None:
            read_card_payment_decisions = self.card_payment_store.read
        self.reader_seen.append(read_card_payment_decisions)
        return reconcile_imported_period(
            self.categorized_data,
            start=start,
            end=end,
            card_payment_decisions=read_card_payment_decisions(),
        )


@pytest.fixture
def store(tmp_path):
    return CardPaymentReviewStore(tmp_path / ".card_payment_review.json")


def bind(rows, store):
    dashboard = FakeDashboard(rows, store)
    return dashboard, cp.bind_dashboard(dashboard, store=store)


def walk(component):
    yield component
    if isinstance(component, str):
        return
    children = getattr(component, "children", None)
    if children is None:
        return
    items = children if isinstance(children, (list, tuple)) else [children]
    for child in items:
        yield from walk(child)


def texts(component):
    return " ".join(n for n in walk(component) if isinstance(n, str))


def buttons(component):
    return [
        n
        for n in walk(component)
        if isinstance(n, html.Button) or type(n).__name__ == "Button"
    ]


def button_ids(component):
    return [b.id for b in buttons(component)]


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def test_candidate_shows_money_dates_and_no_raw_ids(store):
    _, spec = bind(pair_rows(), store)
    layout = spec.layout_fn()
    text = texts(layout)
    assert "£300.00" in text
    assert "10 Mar 2025" in text and "11 Mar 2025" in text
    pid = proposal_id(*_fingerprints(pair_rows(), store))
    assert pid not in text
    assert "card-payment|" not in text


def test_proposal_buttons_carry_only_the_proposal_id(store):
    _, spec = bind(pair_rows(), store)
    ids = button_ids(spec.layout_fn())
    actions = {(i["action"], i["pid"]) for i in ids}
    pid = proposal_id(*_fingerprints(pair_rows(), store))
    assert actions == {("confirm", pid), ("reject", pid)}
    assert all(set(i) == {"type", "action", "pid"} for i in ids)


def test_reads_store_through_reconciled_period(store):
    dashboard, spec = bind(pair_rows(), store)
    spec.layout_fn()
    assert dashboard.reader_seen == [store.read]


def test_empty_history_renders_message(store):
    _, spec = bind([], store)
    assert "No transactions imported yet." in texts(spec.layout_fn())


def test_no_pending_proposals_says_so(store):
    rows = [row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary")]
    _, spec = bind(rows, store)
    assert "No possible card payments are waiting" in texts(spec.layout_fn())


def test_one_sided_repayments_listed_not_spending_with_coverage_note(store):
    rows = [row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary")]
    rows += one_sided_rows(1, start=date(2025, 3, 20))
    _, spec = bind(rows, store)
    text = texts(spec.layout_fn())
    assert "Recent one-sided repayments" in text
    assert "£10.00" in text
    assert "20 Mar 2025" in text
    assert "not counted as spending" in text
    assert "coverage" in text.lower()


def test_one_sided_repayments_capped_and_most_recent_first(store):
    rows = [row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary")]
    rows += one_sided_rows(cp.RECENT_LIMIT + 2)
    _, spec = bind(rows, store)
    layout = spec.layout_fn()
    items = [n for n in walk(layout) if type(n).__name__ == "Li" and "Card side" in texts(n)]
    assert len(items) == cp.RECENT_LIMIT
    assert f"Showing the {cp.RECENT_LIMIT} most recent of {cp.RECENT_LIMIT + 2}." in texts(layout)
    # Receipts are 3 days apart from 1 Apr 2025; the newest is index 11 (4 May 2025).
    assert "4 May 2025" in texts(items[0])
    assert "1 Apr 2025" not in texts(layout)


def test_reconciliation_error_is_alert_not_crash(store):
    class Broken:
        categorized_data = pair_rows()
        card_payment_store = store

        def reconciled_period(self, start, end, read_card_payment_decisions=None):
            raise ValueError("Reconciled reporting currently supports GBP only")

    spec = cp.bind_dashboard(Broken(), store=store)
    text = texts(spec.layout_fn())
    assert "Card payments unavailable" in text and "GBP only" in text


# ---------------------------------------------------------------------------
# Decisions (pure handler)
# ---------------------------------------------------------------------------


def _fingerprints(rows, store):
    dashboard = FakeDashboard(rows, store)
    result = dashboard.reconciled_period(date(2025, 3, 1), date(2025, 3, 31))
    p = result.card_payment_proposals[0]
    return p.outflow_fingerprint, p.inflow_fingerprint


def _pid(rows, store):
    return proposal_id(*_fingerprints(rows, store))


def test_confirm_records_server_side_fingerprints(store):
    dashboard = FakeDashboard(pair_rows(), store)
    pid = _pid(pair_rows(), store)
    result = cp.handle_decision(dashboard, store, pid, "confirm")
    assert not result.error
    assert "not counted as spending" in result.message
    (decision,) = store.read()
    assert decision.decision == "confirm"
    assert decision.proposal_id == pid


def test_reject_records_and_says_not_a_card_payment(store):
    dashboard = FakeDashboard(pair_rows(), store)
    result = cp.handle_decision(dashboard, store, _pid(pair_rows(), store), "reject")
    assert not result.error
    assert "counted as spending" in result.message
    assert store.read()[0].decision == "reject"


def test_unknown_or_stale_id_changes_nothing(store, tmp_path):
    dashboard = FakeDashboard(pair_rows(), store)
    result = cp.handle_decision(dashboard, store, "deadbeef" * 4, "confirm")
    assert result.error
    assert "no longer pending" in result.message
    assert not store.path.exists()


def test_proposal_already_decided_is_no_longer_pending(store):
    dashboard = FakeDashboard(pair_rows(), store)
    pid = _pid(pair_rows(), store)
    cp.handle_decision(dashboard, store, pid, "confirm")
    second = cp.handle_decision(dashboard, store, pid, "reject")
    assert second.error and "no longer pending" in second.message
    assert store.read()[0].decision == "confirm"


def test_unknown_action_changes_nothing(store):
    dashboard = FakeDashboard(pair_rows(), store)
    result = cp.handle_decision(dashboard, store, _pid(pair_rows(), store), "delete")
    assert result.error and not store.path.exists()


def test_save_failure_is_reported_and_not_claimed(store, monkeypatch):
    dashboard = FakeDashboard(pair_rows(), store)

    def boom(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store, "record", boom)
    result = cp.handle_decision(dashboard, store, _pid(pair_rows(), store), "confirm")
    assert result.error and "not changed" in result.message


def test_confirmed_pair_leaves_pending_and_is_not_spending(store):
    cp.handle_decision(
        FakeDashboard(pair_rows(), store), store, _pid(pair_rows(), store), "confirm"
    )
    dashboard = FakeDashboard(pair_rows(), store)
    view = cp.load_view(dashboard, store)
    assert view.proposals == ()
    result = dashboard.reconciled_period(date(2025, 3, 1), date(2025, 3, 31))
    assert result.period.spending.amount == Decimal("120.00")


# ---------------------------------------------------------------------------
# Synthetic callback integration (through Dash's real update endpoint)
# ---------------------------------------------------------------------------


def make_app(spec):
    app = dash.Dash(__name__, suppress_callback_exceptions=True)
    app.layout = spec.layout_fn()
    spec.register_callbacks_fn(app)
    return app


def post_click(app, action, pid):
    comp_id = json.dumps(
        {"action": action, "pid": pid, "type": cp.ACTION_TYPE}, sort_keys=True
    )
    status_id = cp.STATUS_ID
    body_id = cp.BODY_ID
    payload = {
        "output": f"..{status_id}.children...{body_id}.children..",
        "outputs": [
            {"id": status_id, "property": "children"},
            {"id": body_id, "property": "children"},
        ],
        "inputs": [
            [
                {
                    "id": {"type": cp.ACTION_TYPE, "action": action, "pid": pid},
                    "property": "n_clicks",
                    "value": 1,
                }
            ]
        ],
        "changedPropIds": [f"{comp_id}.n_clicks"],
        "state": [],
    }
    response = app.server.test_client().post("/_dash-update-component", json=payload)
    assert response.status_code == 200, response.data
    return response.get_json()


def response_texts(body):
    """Flatten Dash's JSON component tree to its text."""
    out = []

    def visit(node):
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            visit(node.get("props", {}).get("children"))

    visit(body)
    return " ".join(out)


def test_callback_confirm_writes_and_reports_outcome(store):
    dashboard, spec = bind(pair_rows(), store)
    app = make_app(spec)
    pid = _pid(pair_rows(), store)
    result = post_click(app, "confirm", pid)
    status, body = (
        result["response"][cp.STATUS_ID]["children"],
        result["response"][cp.BODY_ID]["children"],
    )
    assert "Confirmed" in response_texts(status)
    assert "No possible card payments" in response_texts(body)
    assert store.read()[0].decision == "confirm"


def test_callback_reject_writes_and_reports_outcome(store):
    dashboard, spec = bind(pair_rows(), store)
    app = make_app(spec)
    pid = _pid(pair_rows(), store)
    result = post_click(app, "reject", pid)
    assert "Rejected" in response_texts(result["response"][cp.STATUS_ID]["children"])
    assert store.read()[0].decision == "reject"


def test_callback_stale_click_does_not_write(store):
    _, spec = bind(pair_rows(), store)
    app = make_app(spec)
    result = post_click(app, "confirm", "0" * 32)
    status = response_texts(result["response"][cp.STATUS_ID]["children"])
    assert "no longer pending" in status
    assert not store.path.exists()


def test_callback_uses_fresh_history_not_stale_layout(store):
    """A proposal removed since the page was rendered cannot be confirmed."""
    rows = pair_rows()
    dashboard, spec = bind(rows, store)
    app = make_app(spec)
    pid = _pid(rows, store)
    dashboard.categorized_data = [
        r for r in rows if r["account_id"] != BANK or r["amount"] == "2000.00"
    ]
    result = post_click(app, "confirm", pid)
    assert "no longer pending" in response_texts(
        result["response"][cp.STATUS_ID]["children"]
    )
    assert not store.path.exists()


def test_callback_ignores_initial_and_unrelated_triggers(store):
    _, spec = bind(pair_rows(), store)
    app = make_app(spec)
    payload = {
        "output": f"..{cp.STATUS_ID}.children...{cp.BODY_ID}.children..",
        "outputs": [
            {"id": cp.STATUS_ID, "property": "children"},
            {"id": cp.BODY_ID, "property": "children"},
        ],
        "inputs": [[]],
        "changedPropIds": [],
        "state": [],
    }
    response = app.server.test_client().post("/_dash-update-component", json=payload)
    assert not store.path.exists()
    assert response.status_code in (200, 204)


# ---------------------------------------------------------------------------
# Store path and registry wiring
# ---------------------------------------------------------------------------


def test_dashboard_store_path_is_under_configured_categorized_dir(
    tmp_path, monkeypatch
):
    from src import dashboard as dashboard_module

    monkeypatch.setattr(
        dashboard_module.config,
        "get",
        lambda key, default=None: (
            str(tmp_path) if key == "data.categorized" else default
        ),
    )
    stub = dashboard_module.FinancialDashboard.__new__(
        dashboard_module.FinancialDashboard
    )
    assert stub.card_payment_store.path == tmp_path / ".card_payment_review.json"


def test_page_is_registered_with_card_payments_path():
    reg = registry.build_registry(["src.dashboard_ui.pages.card_payments"])
    spec = reg.by_path(cp.PAGE_PATH)
    assert spec is not None and spec.id == cp.PAGE_ID
