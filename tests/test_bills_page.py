"""Synthetic tests for the recurring bills page. No real statements or records.

Run with: venv/bin/python -m pytest tests/test_bills_page.py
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

from src import recurring as rc  # noqa: E402
from src.dashboard_ui.pages import bills  # noqa: E402
from src.dashboard_ui.registry import PageRegistry, PageSpec, register_page  # noqa: E402
from src.finance_reporting import reconcile_imported_period  # noqa: E402

TODAY = date(2026, 12, 24)
RECENT = date(2026, 11, 6)


class FakeDashboard:
    """Stands in for FinancialDashboard: rows plus the real reconciliation adapter."""

    def __init__(self, rows):
        self.categorized_data = rows
        self.calls = []

    def reconciled_period(self, start, end):
        self.calls.append((start, end))
        return reconcile_imported_period(self.categorized_data, start=start, end=end)


def row(on, amount, merchant, category="bills_utilities", n=0):
    return {
        "account_id": "example-current",
        "date": on.isoformat(),
        "amount": amount,
        "description": f"{merchant.upper()} REF{n}",
        "merchant": merchant,
        "category": category,
        "account": "Example Current Account",
    }


def power_rows(start=RECENT, count=3, amount="-50.00"):
    from datetime import timedelta

    return [
        row(start + timedelta(days=14 * i), amount, "Example Power Co", n=i)
        for i in range(count)
    ]


def employer_rows(start=date(2026, 10, 2)):
    from datetime import timedelta

    return [
        row(
            start + timedelta(days=14 * i),
            "2000.00",
            "Example Employer",
            category="salary",
            n=100 + i,
        )
        for i in range(4)
    ]


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / ".recurring.json"


def bind(rows, store_path, today=TODAY):
    dashboard = FakeDashboard(rows)
    spec = bills.bind_dashboard(dashboard, store_path=store_path, clock=lambda: today)
    return dashboard, spec


def walk(component):
    yield component
    if isinstance(component, str):
        return
    children = getattr(component, "children", None)
    if children is None:
        return
    items = children if isinstance(children, (list, tuple)) else [children]
    for child in items:
        if child is None:
            continue
        yield from walk(child)


def texts(component):
    out = []
    for node in walk(component):
        if isinstance(node, str):
            out.append(node)
    return " ".join(out)


def find_by_id(component, wanted):
    for node in walk(component):
        if getattr(node, "id", None) == wanted:
            return node
    return None


def button_ids(component):
    out = []
    for node in walk(component):
        if isinstance(node, html.Button):
            out.append(node.id)
    return out


def button_for(component, item_id, action):
    wanted = {"type": bills.ACTION_TYPE, "item": item_id, "action": action}
    for node in walk(component):
        if isinstance(node, html.Button) and node.id == wanted:
            return node
    raise AssertionError(f"no button {action} for {item_id}")


def form_fields(**values):
    return {
        "name": "Example Power Co",
        "amount": "50.00",
        "cadence": "fortnightly",
        "next_due": "2027-01-04",
        **values,
    }


# ---------------------------------------------------------------------------
# Descriptor and binding
# ---------------------------------------------------------------------------


def test_module_exports_unbound_page_and_registers_in_registry():
    assert bills.PAGE.path == "/recurring"
    reg = PageRegistry()
    register_page(reg, bills.PAGE)
    assert reg.get("recurring") is bills.PAGE
    assert bills.PAGE.register_callbacks_fn is None


def test_bind_returns_pagespec_with_closure_and_no_module_state(store_path):
    dashboard, spec = bind(power_rows(), store_path)
    assert isinstance(spec, PageSpec)
    assert spec.id == "recurring" and spec.path == "/recurring"
    assert spec.register_callbacks_fn is not None
    # Two independent bindings do not share state.
    other_path = store_path.parent / "other.json"
    _, other = bind(power_rows(), other_path)
    assert spec is not other


# ---------------------------------------------------------------------------
# Layout and rendering
# ---------------------------------------------------------------------------


def test_layout_shows_candidate_label_and_hides_income_from_forecast(store_path):
    _, spec = bind(power_rows() + employer_rows(), store_path)
    layout = spec.layout_fn()
    text = texts(layout)
    assert "Example Power Co" in text
    assert "Example Employer" in text
    assert "Candidate" in text
    assert "None confirmed as active yet" in text  # no misleading £0 total
    assert "£0.00" not in text
    assert find_by_id(layout, "recurring-body") is not None
    assert find_by_id(layout, "recurring-status") is not None


def test_layout_uses_full_history_span_and_reads_reconciled_period(store_path):
    dashboard, spec = bind(
        power_rows(start=date(2026, 1, 5)) + power_rows(), store_path
    )
    spec.layout_fn()
    assert dashboard.calls == [(date(2026, 1, 5), date(2026, 12, 4))]


def test_layout_has_no_real_data_and_labels_money_with_pound_only(store_path):
    _, spec = bind(power_rows(), store_path)
    text = texts(spec.layout_fn())
    assert "£" in text and "EUR" not in text and "GBP" not in text


def test_empty_history_renders_message_not_error(store_path):
    _, spec = bind([], store_path)
    text = texts(spec.layout_fn())
    assert "No transactions imported yet." in text


def test_reconciliation_error_is_shown_as_alert(store_path):
    class Broken:
        categorized_data = power_rows()

        def reconciled_period(self, start, end):
            raise ValueError("Reconciled reporting currently supports GBP only")

    spec = bills.bind_dashboard(Broken(), store_path=store_path, clock=lambda: TODAY)
    layout = spec.layout_fn()
    text = texts(layout)
    assert "Recurring items unavailable" in text
    assert "GBP only" in text


# ---------------------------------------------------------------------------
# Actions (pure handler, no Dash runtime)
# ---------------------------------------------------------------------------


def item_id_for(dashboard, store_path, name="Example Power Co"):
    view = bills.load_view(dashboard, rc.RecurringStore(store_path), TODAY)
    return next(d.id for d in view.detected if d.name == name)


def test_confirm_persists_decision_and_feeds_forecast(store_path):
    dashboard = FakeDashboard(power_rows(count=4))
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    result = bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    assert not result.error
    view = bills.load_view(dashboard, store, TODAY)
    forecast = rc.forecast_items(view.items)
    assert [i.name for i in forecast] == ["Example Power Co"]
    assert forecast[0].monthly == Decimal("108.33")
    assert json.loads(store_path.read_text())["items"][item]["decision"] == "confirmed"


def test_candidates_are_not_written_or_forecast_until_confirmed(store_path):
    dashboard = FakeDashboard(power_rows(count=4))
    store = rc.RecurringStore(store_path)
    view = bills.load_view(dashboard, store, TODAY)
    assert view.items and rc.forecast_items(view.items) == []
    assert not store_path.exists()


def test_invalid_edit_is_rejected_and_nothing_is_written(store_path):
    dashboard = FakeDashboard(power_rows(count=4))
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    result = bills.handle_action(
        dashboard, store, TODAY, item, "save", form_fields(amount="fifty")
    )
    assert result.error
    assert "Amount must be a number" in result.message
    assert not store_path.exists()


def test_edit_then_full_reprocess_keeps_override_and_shows_conflict_only_on_change(
    store_path,
):
    store = rc.RecurringStore(store_path)
    dashboard = FakeDashboard(power_rows(count=4))
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    saved = bills.handle_action(
        dashboard, store, TODAY, item, "save", form_fields(amount="55.00")
    )
    assert not saved.error

    # Reprocess the same synthetic history into a fresh dashboard object.
    reprocessed = FakeDashboard(power_rows(count=4))
    view = bills.load_view(reprocessed, store, TODAY)
    power = next(i for i in view.items if i.name == "Example Power Co")
    assert power.amount == Decimal("55.00")
    assert "amount" in power.edited
    assert not power.conflict

    # Detected amount changes: override stays, conflict is reported.
    changed = FakeDashboard(power_rows(count=4, amount="-52.00"))
    view = bills.load_view(changed, store, TODAY)
    power = next(i for i in view.items if i.name == "Example Power Co")
    assert power.amount == Decimal("55.00")
    assert power.conflict and power.detected_amount == Decimal("52.00")
    text = texts(html.Div(bills.render_body(view, TODAY)))
    assert "Detected £52.00, override £55.00" in text


def test_end_and_not_recurring_actions(store_path):
    store = rc.RecurringStore(store_path)
    dashboard = FakeDashboard(power_rows(count=4))
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    assert bills.handle_action(dashboard, store, TODAY, item, "end", {}).error is False
    view = bills.load_view(dashboard, store, TODAY)
    assert next(i for i in view.items if i.id == item).status == rc.STATUS_ENDED

    bills.handle_action(dashboard, store, TODAY, item, "not_recurring", {})
    assert bills.load_view(dashboard, store, TODAY).items == []


def test_unknown_action_and_missing_item_are_reported(store_path):
    store = rc.RecurringStore(store_path)
    dashboard = FakeDashboard(power_rows(count=4))
    assert bills.handle_action(
        dashboard, store, TODAY, "rec-missing", "confirm", {}
    ).error
    assert bills.handle_action(
        dashboard, store, TODAY, "rec-missing", "explode", {}
    ).error


def test_amount_review_is_shown_and_accepted_from_page(store_path):
    store = rc.RecurringStore(store_path)
    dashboard = FakeDashboard(power_rows(count=4))
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})

    changed = FakeDashboard(power_rows(count=4, amount="-52.00"))
    view = bills.load_view(changed, store, TODAY)
    body = html.Div(bills.render_body(view, TODAY))
    assert "Amount review" in texts(body)
    button_for(body, item, "accept_amount")
    bills.handle_action(changed, store, TODAY, item, "accept_amount", {})
    view = bills.load_view(changed, store, TODAY)
    assert [i.name for i in rc.forecast_items(view.items)] == ["Example Power Co"]


def test_buttons_are_keyboard_reachable_and_labelled_with_text(store_path):
    dashboard, spec = bind(power_rows(count=4), store_path)
    layout = spec.layout_fn()
    body = find_by_id(layout, "recurring-body")
    actions = {node_id["action"] for node_id in button_ids(body)}
    assert {"confirm", "not_recurring", "save"} <= actions
    assert "Confirm" in texts(body)


def test_edit_form_uses_native_details_and_labelled_inputs(store_path):
    dashboard, spec = bind(power_rows(count=4), store_path)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    detail_nodes = [n for n in walk(body) if isinstance(n, html.Details)]
    assert detail_nodes, "edit controls live in native <details>"
    labels = [n for n in walk(body) if isinstance(n, html.Label)]
    assert len(labels) >= 4


def test_register_callbacks_on_dash_app_without_detached_outputs(store_path):
    dashboard, spec = bind(power_rows(count=4), store_path)
    app = dash.Dash(__name__)
    spec.register_callbacks_fn(app)
    keys = list(app.callback_map)
    assert any("recurring-body.children" in k for k in keys)
    assert any("recurring-status.children" in k for k in keys)
    # Every output id is inside the page's own layout (no detached outputs).
    layout = spec.layout_fn()
    assert find_by_id(layout, "recurring-body") is not None
    assert find_by_id(layout, "recurring-status") is not None


def test_handler_does_not_mutate_dashboard_rows(store_path):
    rows = power_rows(count=4)
    before = json.dumps(rows, sort_keys=True)
    dashboard = FakeDashboard(rows)
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    assert json.dumps(rows, sort_keys=True) == before


def test_malformed_store_fails_closed_and_is_not_overwritten(store_path):
    garbage = b'{"schemaVersion": 1, "items": ['
    store_path.write_bytes(garbage)
    dashboard = FakeDashboard(power_rows(count=4))
    store = rc.RecurringStore(store_path)
    view = bills.load_view(dashboard, store, TODAY)
    assert view.error and "could not be read" in view.error
    assert view.items == [] and rc.forecast_items(view.items) == []
    item = item_id_for(dashboard, store_path)
    result = bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    assert result.error
    assert store_path.read_bytes() == garbage


def test_store_write_failure_is_reported_not_raised(store_path, monkeypatch):
    dashboard = FakeDashboard(power_rows(count=4))
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store, "write", boom)
    result = bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    assert result.error
    assert "not changed" in result.message
    assert not store_path.exists()


def test_malformed_history_date_is_surfaced_not_silently_dropped(store_path):
    rows = power_rows(count=4) + [
        {
            "account_id": "x",
            "date": "not-a-date",
            "amount": "-1.00",
            "description": "BROKEN",
            "merchant": "Broken",
            "category": "bills_utilities",
            "account": "Example",
        }
    ]
    _, spec = bind(rows, store_path)
    text = texts(spec.layout_fn())
    assert "Recurring items unavailable" in text
    assert "malformed date" in text


def test_variable_amount_candidate_shows_note(store_path):
    amounts = ["-50.00", "-61.40", "-47.15", "-55.02"]
    rows = [
        row(
            RECENT + __import__("datetime").timedelta(days=14 * i),
            amt,
            "Example Power Co",
            n=i,
        )
        for i, amt in enumerate(amounts)
    ]
    _, spec = bind(rows, store_path)
    text = texts(spec.layout_fn())
    assert "Amount varies between payments" in text


# ---------------------------------------------------------------------------
# Regression: active first, no misleading totals, historical collapse,
# no projected dates for stale candidates, notices and freshness
# ---------------------------------------------------------------------------

from datetime import timedelta  # noqa: E402

ACTIVE_START = date(2026, 11, 26)  # occurrences 11-26, 12-10, 12-24: active today


def _details_with(component, summary_text):
    for node in walk(component):
        if isinstance(node, html.Details):
            if any(
                isinstance(c, html.Summary) and summary_text in texts(c)
                for c in (node.children or [])
            ):
                return node
    return None


def test_active_confirmed_items_render_before_candidates(store_path):
    dashboard, spec = bind(power_rows(start=ACTIVE_START) + employer_rows(), store_path)
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})

    body = html.Div(bills.render_body(bills.load_view(dashboard, store, TODAY), TODAY))
    flat = texts(body)
    assert flat.index("Example Power Co") < flat.index("Candidates to review")
    # Totals show the active bill, and income is not counted as active.
    assert "£108.33 a month" in flat
    assert "None confirmed as active yet" in flat


def test_no_confirmed_items_shows_no_zero_totals(store_path):
    dashboard, spec = bind(power_rows(start=ACTIVE_START), store_path)
    text = texts(spec.layout_fn())
    assert "None confirmed as active yet" in text
    assert "£0.00" not in text


def test_stale_candidate_is_collapsed_under_historical_and_has_no_due_date(
    store_path,
):
    # Last seen 2026-02-16; a later unrelated import makes the latest statement
    # 2026-12-24, so the candidate is genuinely old against the import too.
    dashboard, spec = bind(
        power_rows(start=date(2026, 1, 5)) + [later_import()], store_path
    )
    body = find_by_id(spec.layout_fn(), "recurring-body")
    historical = _details_with(body, "Historical (1)")
    assert historical is not None, "older candidate is collapsed under Historical"
    historical_text = texts(historical)
    assert "Example Power Co" in historical_text
    assert "Not projected" in historical_text
    # No future due date is shown for the stale candidate outside the edit form.
    summary_lines = [
        n.children
        for n in walk(historical)
        if getattr(n, "className", None) == "recurring-summary-line"
    ]
    assert summary_lines and all(
        "Next due: Not projected" in str(s) for s in summary_lines
    )


def test_recent_candidate_is_not_historical_and_shows_next_due(store_path):
    # Occurrences 11-26, 12-10, 12-24: last seen today, so fresh and not Historical.
    dashboard, spec = bind(power_rows(start=ACTIVE_START), store_path)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    assert _details_with(body, "Historical") is None
    assert "Next due: 2026-12-24" in texts(body)


def test_edit_form_is_the_only_place_a_stale_candidate_date_is_suggested(store_path):
    dashboard, spec = bind(power_rows(start=date(2026, 1, 5)), store_path)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    # Suggested date lives in the native edit disclosure's date input.
    inputs = [n for n in walk(body) if getattr(n, "type", None) == "date"]
    assert inputs and all(i.value for i in inputs)
    assert "Next due: 2027" not in texts(body)


def test_raw_reconciliation_notices_are_collapsed_under_one_plain_notice():
    view = bills.View(
        detected=[],
        items=[],
        warnings=("row 7: malformed date", "row 9: unknown flow"),
        history_end=TODAY,
    )
    body = html.Div(bills.render_body(view, TODAY))
    text = texts(body)
    assert "Some imported transactions could not be fully checked" in text
    assert text.count("Some imported transactions could not be fully checked") == 1
    raw = _details_with(body, "Technical details")
    assert raw is not None and "row 7: malformed date" in texts(raw)


def test_freshness_separates_last_import_from_today():
    old = bills.View(detected=[], items=[], history_end=date(2026, 2, 16))
    text = texts(html.Div(bills.render_body(old, TODAY)))
    assert "Latest imported transaction: 2026-02-16" in text
    assert "Today: 2026-12-24" in text
    assert "not assumed to be active" in text

    fresh = bills.View(detected=[], items=[], history_end=TODAY)
    fresh_text = texts(html.Div(bills.render_body(fresh, TODAY)))
    assert "not assumed to be active" not in fresh_text


def test_stale_confirmed_bill_is_not_listed_as_active_or_totalled(store_path):
    rows = power_rows(start=date(2026, 1, 5)) + [later_import()]
    dashboard, spec = bind(rows, store_path)
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, TODAY, item, "confirm", {})
    body = html.Div(bills.render_body(bills.load_view(dashboard, store, TODAY), TODAY))
    flat = texts(body)
    assert "Confirmed but not current" in flat
    assert "None confirmed as active yet" in flat
    assert "£108.33" not in flat.split("Confirmed but not current")[0]


# ---------------------------------------------------------------------------
# Lagged statements: latest import may be well behind the clock. Items seen
# recently in that import are "Seen in latest statements" with unknown status.
# ---------------------------------------------------------------------------

from datetime import timedelta as _td  # noqa: E402

LAG_TODAY = date(2027, 1, 20)  # 47 days after the last power payment below
LAG_LAST_PAYMENT = date(2026, 12, 4)  # latest import ends here


def later_import(on=TODAY):
    """One unrelated single transaction so the import reaches ``on``."""
    return row(on, "-3.10", "Corner Shop", category="groceries", n=999)


def lagged_power_rows():
    return power_rows(start=date(2026, 11, 6))  # 11-06, 11-20, 12-04


def test_lagged_import_puts_recent_item_in_seen_section_not_historical(store_path):
    dashboard, spec = bind(lagged_power_rows(), store_path, today=LAG_TODAY)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    seen = _details_with(body, "Historical")
    assert seen is None
    section = next(
        n
        for n in walk(body)
        if isinstance(n, html.Section)
        and getattr(n, "aria-label", None) == "Seen in latest statements"
    )
    text = texts(section)
    assert "Example Power Co" in text
    assert "Status unknown" in text
    assert "Not projected" in text
    assert "2027-" not in text  # no next due date is shown
    assert "Not projected" in text


def test_lagged_seen_item_is_not_active_or_forecast_even_if_confirmed(store_path):
    dashboard = FakeDashboard(lagged_power_rows())
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    bills.handle_action(dashboard, store, LAG_TODAY, item, "confirm", {})
    view = bills.load_view(dashboard, store, LAG_TODAY)
    assert rc.forecast_items(view.items) == []
    body = html.Div(bills.render_body(view, LAG_TODAY))
    flat = texts(body)
    assert "Nothing is confirmed as active yet." in flat
    assert "None confirmed as active yet" in flat  # totals exclude it
    assert "Seen in latest statements" in flat
    assert "Status unknown" in flat


def test_seen_item_has_no_next_due_on_its_row(store_path):
    dashboard = FakeDashboard(lagged_power_rows())
    view = bills.load_view(dashboard, rc.RecurringStore(store_path), LAG_TODAY)
    item = next(i for i in view.items if i.name == "Example Power Co")
    assert item.next_due is None
    body = html.Div(bills.render_body(view, LAG_TODAY))
    summary_lines = [
        str(n.children)
        for n in walk(body)
        if getattr(n, "className", None) == "recurring-summary-line"
    ]
    assert summary_lines and all("Next due: Not projected" in s for s in summary_lines)


def test_lagged_import_older_than_cadence_stays_historical(store_path):
    # Import ends 2026-12-24 but the item was last seen 2026-02-16: too old even
    # against the latest import, so it stays collapsed under Historical.
    rows = power_rows(start=date(2026, 1, 5)) + [later_import()]
    dashboard, spec = bind(rows, store_path, today=LAG_TODAY)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    assert _details_with(body, "Historical (1)") is not None
    section_labels = [
        getattr(n, "aria-label", None)
        for n in walk(body)
        if isinstance(n, html.Section)
    ]
    assert "Seen in latest statements" not in section_labels


def test_no_seen_section_when_nothing_is_seen_in_latest(store_path):
    dashboard, spec = bind(power_rows(start=ACTIVE_START), store_path)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    section_labels = [
        getattr(n, "aria-label", None)
        for n in walk(body)
        if isinstance(n, html.Section)
    ]
    assert "Seen in latest statements" not in section_labels


def test_lagged_seen_item_can_be_confirmed_and_is_then_not_current(store_path):
    dashboard = FakeDashboard(lagged_power_rows())
    store = rc.RecurringStore(store_path)
    item = item_id_for(dashboard, store_path)
    result = bills.handle_action(dashboard, store, LAG_TODAY, item, "confirm", {})
    assert not result.error
    view = bills.load_view(dashboard, store, LAG_TODAY)
    body = html.Div(bills.render_body(view, LAG_TODAY))
    assert "Seen in latest statements" in texts(body)
    assert rc.forecast_items(view.items) == []


def test_empty_active_section_has_one_message_not_per_kind_panels(store_path):
    # Only candidates, no confirmed items: one active message, no per-kind headings.
    dashboard, spec = bind(power_rows(start=ACTIVE_START), store_path)
    body = find_by_id(spec.layout_fn(), "recurring-body")
    flat = texts(body)
    assert flat.count("Nothing is confirmed as active yet.") == 1
    active_section = next(
        n
        for n in walk(body)
        if isinstance(n, html.Section) and getattr(n, "aria-label", None) == "Active items"
    )
    assert not [n for n in walk(active_section) if isinstance(n, html.H3)]
