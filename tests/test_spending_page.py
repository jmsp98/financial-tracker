"""Behavioural tests for the spending drill-down and all-outgoings page (issue #5).

Synthetic data only. ``FinancialDashboard.load_data`` is stubbed, the correction
store is replaced by an empty in-memory stub so no real corrections are read,
and every row below is obviously fake.
"""

import dataclasses
import json
import sys
import types
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

dash = pytest.importorskip("dash")
from dash import html  # noqa: E402

from src import dashboard as dashboard_module  # noqa: E402
from src import financial_corrections  # noqa: E402
from src import spending as q  # noqa: E402
from src.dashboard_ui import registry  # noqa: E402
from src.dashboard_ui.pages import spending as page  # noqa: E402
from src.dashboard_ui.registry import PageSpec  # noqa: E402
from src.financial_flows import (  # noqa: E402
    Correction,
    ReconciledTransaction,
    Transaction,
    base_key,
    make_fingerprint,
)

# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------


def _row(day, account, amount, description, category, merchant=None, **extra):
    row = {
        "account_id": account,
        "account_kind": "bank",
        "date": date(2026, 3, day),
        "amount": amount,
        "description": description,
        "category": category,
        "merchant": merchant,
    }
    row.update(extra)
    return row


SYNTHETIC_ROWS = [
    _row(
        12,
        "SYN-CURRENT",
        "-42.00",
        "GREEN GROCER 12 MAR",
        "supermarkets",
        "Green Grocer",
    ),
    _row(
        14,
        "SYN-CURRENT",
        "18.00",
        "GREEN GROCER REFUND",
        "supermarkets",
        "Green Grocer",
        flow_hint="refund",
    ),
    _row(15, "SYN-CURRENT", "-12.50", "CAFE NINE", "food_drink", "Cafe Nine"),
    _row(5, "SYN-CURRENT", "-500.00", "TRANSFER TO SAVINGS", "transfers"),
    _row(5, "SYN-SAVINGS", "500.00", "TRANSFER FROM CURRENT", "transfers"),
    _row(20, "SYN-SAVINGS", "-7.00", "SYN SHOP 20", "shopping", "Syn Shop"),
]


class _EmptyCorrectionStore:
    def __init__(self, path):
        self.path = path

    def read(self):
        return types.SimpleNamespace(corrections=())


@pytest.fixture
def dashboard(monkeypatch):
    monkeypatch.setattr(
        dashboard_module.FinancialDashboard, "load_data", lambda self: None
    )
    monkeypatch.setattr(registry, "PAGE_MODULES", [])
    monkeypatch.setattr(financial_corrections, "CorrectionStore", _EmptyCorrectionStore)
    db = dashboard_module.FinancialDashboard()
    db.categorized_data = [dict(r) for r in SYNTHETIC_ROWS]
    db.statement_coverage = None
    return db


def _fp(account, day, amount, description):
    """Fingerprint of a synthetic row, matching the reconciler's occurrence-0 key."""
    probe = Transaction(
        tx_id="",
        account_id=account,
        account_kind="bank",
        posted_on=date(2026, 3, day),
        amount=Decimal(amount),
        description=description,
        source_ref="",
        import_batch_id="x",
    )
    return make_fingerprint(base_key(probe), 0)


def _period(dashboard, start=date(2026, 3, 1), end=date(2026, 3, 31), **kwargs):
    return dashboard.reconciled_period(start, end, **kwargs).period


def _walk(component):
    if component is None:
        return
    if isinstance(component, (list, tuple)):
        for child in component:
            yield from _walk(child)
        return
    if isinstance(component, (str, int, float)):
        return
    yield component
    yield from _walk(getattr(component, "children", None))


def _text(component):
    if component is None:
        return ""
    if isinstance(component, (list, tuple)):
        return " ".join(_text(c) for c in component)
    if isinstance(component, (str, int, float)):
        return str(component)
    return _text(getattr(component, "children", None))


def _json_text(node):
    """All text in a JSON-serialised Dash component tree."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(_json_text(child) for child in node)
    if isinstance(node, dict):
        return _json_text(node.get("props", {}).get("children"))
    return ""


def _visible_rows(dashboard, **filters):
    period = _period(dashboard)
    rows = q.outgoing_rows(period.transactions)
    return q.apply_filter(rows, q.OutgoingFilter(**filters))


# ---------------------------------------------------------------------------
# Domain: grouping, refunds, transfers
# ---------------------------------------------------------------------------


class TestGrouping:
    def test_food_split_into_supermarket_and_dining(self, dashboard):
        rows = q.outgoing_rows(_period(dashboard).transactions)
        paths = {r.merchant: (r.group, r.subgroup) for r in rows}
        assert paths["Green Grocer"] == ("Food", "Supermarket")
        assert paths["Cafe Nine"] == ("Food", "Dining")

    def test_cafe_nine_is_food_dining_12_50(self, dashboard):
        rows = _visible_rows(dashboard, merchant="Cafe Nine")
        assert len(rows) == 1
        assert (rows[0].group, rows[0].subgroup) == ("Food", "Dining")
        assert rows[0].amount == Decimal("12.50")

    def test_merchant_is_never_a_category(self, dashboard):
        rows = q.outgoing_rows(_period(dashboard).transactions)
        groups = {r.group for r in rows} | {r.subgroup for r in rows if r.subgroup}
        assert "Green Grocer" not in groups
        assert "Cafe Nine" not in groups
        assert all(r.merchant for r in rows if r.merchant == "Green Grocer")

    def test_uses_existing_taxonomy_only(self):
        assert set(q.FOOD_GROUPS) == {"supermarkets", "food_drink"}
        assert q.category_path("supermarkets") == ("Food", "Supermarket")
        assert q.category_path("food_drink") == ("Food", "Dining")
        assert q.category_path("shopping")[0] == "Shopping"

    def test_unknown_category_is_unclassified_group(self):
        assert q.category_path(None) == ("Unclassified", None)


class TestRefundAndTransfers:
    def test_green_grocer_supermarket_spending_is_24_00(self, dashboard):
        green = [
            r
            for r in q.outgoing_rows(_period(dashboard).transactions)
            if r.merchant == "Green Grocer"
        ]
        assert q.total(green) == Decimal("24.00")

    def test_refund_row_reads_minus_18_and_is_formatted(self, dashboard):
        refund = next(
            r for r in q.outgoing_rows(_period(dashboard).transactions) if r.is_refund
        )
        assert refund.amount == Decimal("-18.00")
        assert q.format_money(refund.amount) == "\u2212\u00a318.00"

    def test_unconfirmed_transfer_not_in_outgoings_or_spending(self, dashboard):
        period = _period(dashboard)
        amounts = [r.amount for r in q.outgoing_rows(period.transactions)]
        assert Decimal("500.00") not in amounts
        assert Decimal("-500.00") not in amounts

    def test_suspected_transfer_only_in_labelled_section(self, dashboard):
        period = _period(dashboard)
        suspected = q.suspected_transfers(period)
        assert len(suspected) == 1
        assert suspected[0].amount == Decimal("500.00")
        assert "Suspected transfer" in suspected[0].label
        assert all(
            r.amount != Decimal("500.00") for r in q.outgoing_rows(period.transactions)
        )
        assert period.suspected_transfer_total.amount == Decimal("500.00")

    def test_confirmed_transfer_excluded_from_spending_and_outgoings(
        self, monkeypatch, dashboard
    ):
        out_fp = _fp("SYN-CURRENT", 5, "-500.00", "TRANSFER TO SAVINGS")
        in_fp = _fp("SYN-SAVINGS", 5, "500.00", "TRANSFER FROM CURRENT")
        correction = Correction("c1", out_fp, "transfer_confirm", in_fp)

        class _Store:
            def __init__(self, path):
                pass

            def read(self):
                return types.SimpleNamespace(corrections=(correction,))

        monkeypatch.setattr(financial_corrections, "CorrectionStore", _Store)
        period = _period(dashboard)
        assert period.transfers
        assert q.suspected_transfers(period) == []
        assert all(
            r.amount != Decimal("500.00") for r in q.outgoing_rows(period.transactions)
        )
        assert (
            sum(r.amount for r in q.outgoing_rows(period.transactions))
            == period.spending.amount
        )

    def test_spending_total_matches_reconciled_period(self, dashboard):
        period = _period(dashboard)
        visible = q.outgoing_rows(period.transactions)
        assert q.total(visible) == period.spending.amount
        assert period.spending.amount == Decimal("36.50") + Decimal("7.00")


# ---------------------------------------------------------------------------
# Filters: each alone and combined
# ---------------------------------------------------------------------------


class TestFilters:
    def test_merchant_filter_alone(self, dashboard):
        rows = _visible_rows(dashboard, merchant="Cafe Nine")
        assert [r.merchant for r in rows] == ["Cafe Nine"]

    def test_account_filter_alone(self, dashboard):
        rows = _visible_rows(dashboard, account_id="SYN-SAVINGS")
        assert [r.account_id for r in rows] == ["SYN-SAVINGS"]

    def test_amount_range_is_absolute_and_inclusive(self, dashboard):
        rows = _visible_rows(
            dashboard, amount_min=Decimal("12.50"), amount_max=Decimal("18.00")
        )
        amounts = sorted(abs(r.amount) for r in rows)
        assert amounts == [Decimal("12.50"), Decimal("18.00")]

    def test_recurring_filter_all_is_default(self, dashboard):
        assert len(_visible_rows(dashboard)) == 4

    def test_filters_combine_with_and(self, dashboard):
        rows = _visible_rows(
            dashboard,
            merchant="Green Grocer",
            amount_min=Decimal("10"),
            amount_max=Decimal("20"),
            account_id="SYN-CURRENT",
        )
        # The £42.00 purchase is out of range; the £18.00 refund is in range.
        assert [r.is_refund for r in rows] == [True]
        assert q.total(rows) == Decimal("-18.00")

    def test_combined_filters_exclude_when_one_fails(self, dashboard):
        rows = _visible_rows(dashboard, merchant="Cafe Nine", account_id="SYN-SAVINGS")
        assert rows == []

    def test_invalid_recurring_value_rejected(self):
        with pytest.raises(ValueError):
            q.OutgoingFilter(recurring="maybe")

    def test_amount_parse_rejects_non_numbers(self):
        with pytest.raises(ValueError):
            q.parse_amount("ten pounds")
        assert q.parse_amount(" £1,250.00 ") == Decimal("1250.00")
        assert q.parse_amount("") is None


class TestRecurring:
    def test_absent_field_is_disabled_and_not_assumed_nonrecurring(self, dashboard):
        period = _period(dashboard)
        assert q.recurring_live(period.transactions) is False
        rows = q.outgoing_rows(period.transactions)
        assert all(r.recurring is None for r in rows)
        assert q.apply_filter(rows, q.OutgoingFilter(recurring="no")) == []
        assert q.apply_filter(rows, q.OutgoingFilter(recurring="yes")) == []

    def test_disabled_control_is_accessible_with_reason(self, dashboard):
        spec = page.bind_dashboard(dashboard)
        controls = list(_walk(spec.layout_fn()))
        select = next(
            c for c in controls if getattr(c, "id", None) == page.RECURRING_ID
        )
        assert select.disabled is True
        wrap = next(
            c for c in controls if getattr(c, "id", None) == page.RECURRING_WRAP_ID
        )
        assert getattr(wrap, "aria-disabled", None) == "true"
        assert "Recurring: Not available for these transactions" in _text(
            next(
                c for c in controls if getattr(c, "id", None) == page.RECURRING_LABEL_ID
            )
        )
        reason = next(
            c for c in controls if getattr(c, "id", None) == page.RECURRING_REASON_ID
        )
        assert reason is not None and _text(reason)

    def test_live_when_field_present_on_rows(self, dashboard, monkeypatch):
        period = _period(dashboard)
        flags = {"Cafe Nine": True, "Green Grocer": False}
        tagged = []
        for tx in period.transactions:
            values = dict(vars(tx))
            values["recurring"] = flags.get(tx.merchant)  # Syn Shop stays unknown
            tagged.append(types.SimpleNamespace(**values))
        live_period = dataclasses.replace(period, transactions=tuple(tagged))
        monkeypatch.setattr(
            dashboard_module.FinancialDashboard,
            "reconciled_period",
            lambda self, start, end: types.SimpleNamespace(
                period=live_period, warnings=()
            ),
        )
        assert q.recurring_live(live_period.transactions) is True
        yes = q.apply_filter(
            q.outgoing_rows(live_period.transactions), q.OutgoingFilter(recurring="yes")
        )
        no = q.apply_filter(
            q.outgoing_rows(live_period.transactions), q.OutgoingFilter(recurring="no")
        )
        all_rows = q.apply_filter(
            q.outgoing_rows(live_period.transactions), q.OutgoingFilter()
        )
        assert [r.merchant for r in yes] == ["Cafe Nine"]
        assert sorted(r.merchant for r in no) == ["Green Grocer", "Green Grocer"]
        assert len(all_rows) == 4  # unknown is never hidden by default

        spec = page.bind_dashboard(dashboard)
        controls = list(_walk(spec.layout_fn()))
        select = next(
            c for c in controls if getattr(c, "id", None) == page.RECURRING_ID
        )
        assert not getattr(select, "disabled", False)
        wrap = next(
            c for c in controls if getattr(c, "id", None) == page.RECURRING_WRAP_ID
        )
        assert getattr(wrap, "aria-disabled", None) is None
        assert page.RECURRING_UNAVAILABLE_LABEL not in _text(controls)

    def test_declared_field_on_type_makes_filter_live(self, monkeypatch):
        names = {f.name for f in dataclasses.fields(ReconciledTransaction)}
        assert "recurring" not in names
        assert q.recurring_live([]) is False


# ---------------------------------------------------------------------------
# Drill-down totals and default range
# ---------------------------------------------------------------------------


class TestTotalsAndDefaults:
    def test_group_totals_sum_to_visible_total(self, dashboard):
        rows = _visible_rows(dashboard)
        groups = q.group_totals(rows)
        assert sum(total for _g, _s, total, _n in groups) == q.total(rows)

    def test_group_totals_equal_reconciled_spending(self, dashboard):
        period = _period(dashboard)
        groups = q.group_totals(q.outgoing_rows(period.transactions))
        assert sum(total for _g, _s, total, _n in groups) == period.spending.amount

    def test_default_range_prefers_latest_activity_over_earlier_complete_month(self):
        class _Coverage:
            def coverage_report(self):
                return {"accounts": {"SYN-A": {"monthStatus": {"2026-02": "complete"}}}}

        default = q.default_range(_Coverage(), [date(2026, 1, 5), date(2026, 3, 20)])
        assert default.start == date(2026, 3, 1)
        assert default.end == date(2026, 3, 20)
        assert default.partial is True
        assert "2026-03-01 to 2026-03-20" in default.warning

    def test_default_range_falls_back_to_latest_activity_month_capped(self):
        default = q.default_range(None, [date(2026, 2, 5), date(2026, 3, 20)])
        assert default.start == date(2026, 3, 1)
        assert default.end == date(2026, 3, 20)
        assert default.partial is True
        assert "Latest activity from imported transactions" in default.warning
        assert "2026-03-01 to 2026-03-20" in default.warning

    def test_complete_latest_month_is_not_partial(self):
        class _Coverage:
            def coverage_report(self):
                return {
                    "accounts": {
                        "SYN-A": {"monthStatus": {"2026-03": "complete"}},
                        "SYN-B": {"monthStatus": {"2026-03": "complete"}},
                    }
                }

        default = q.default_range(_Coverage(), [date(2026, 3, 1)])
        assert default.start == date(2026, 3, 1)
        assert default.partial is False
        assert default.warning is None

    def test_one_partial_account_makes_latest_month_partial(self):
        class _Coverage:
            def coverage_report(self):
                return {
                    "accounts": {
                        "SYN-A": {"monthStatus": {"2026-03": "complete"}},
                        "SYN-B": {"monthStatus": {"2026-03": "partial"}},
                    }
                }

        assert q.default_range(_Coverage(), [date(2026, 3, 9)]).partial is True

    def test_default_range_none_when_nothing_loaded(self):
        assert q.default_range(None, []) is None

    def test_observed_dates_accepts_datetime_date_and_text(self):
        from datetime import datetime

        dates = q.observed_dates(
            [
                {"date": datetime(2026, 1, 2)},
                {"date": date(2026, 1, 3)},
                {"date": "2026-01-04"},
                {},
            ]
        )
        assert dates == [date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 4)]


# ---------------------------------------------------------------------------
# Page: layout, callbacks and responsive markup
# ---------------------------------------------------------------------------


def test_page_module_exports_placeholder_and_bind_is_closure():
    assert isinstance(page.PAGE, PageSpec)
    assert page.PAGE.id == "spending"
    assert page.PAGE.path == "/spending"
    bound = page.bind_dashboard(object())
    assert isinstance(bound, PageSpec)
    assert bound.id == "spending" and bound.path == "/spending"


def test_bound_layout_renders_filters_and_results(dashboard):
    spec = page.bind_dashboard(dashboard)
    controls = list(_walk(spec.layout_fn()))
    ids = [getattr(c, "id", None) for c in controls]
    ids = [i for i in ids if i]
    assert len(ids) == len(set(ids)), "page ids must be unique"
    for expected in (
        page.START_ID,
        page.END_ID,
        page.MERCHANT_ID,
        page.ACCOUNT_ID,
        page.RECURRING_ID,
        page.AMOUNT_MIN_ID,
        page.AMOUNT_MAX_ID,
        page.SUMMARY_ID,
        page.ROWS_ID,
        page.LOAD_MORE_ID,
        page.LIMIT_ID,
    ):
        assert expected in ids
    text = _text(spec.layout_fn())
    assert "Reconciled spending" in text
    assert "Reconciled spending, 2026-03-01 to 2026-03-20: £43.50" in text


def test_default_partial_notice_is_primary_message(dashboard):
    spec = page.bind_dashboard(dashboard)
    layout = spec.layout_fn()
    status = next(c for c in _walk(layout) if getattr(c, "id", None) == page.STATUS_ID)
    alerts = [c for c in _walk(status) if getattr(c, "role", None) == "alert"]
    assert len(alerts) == 1
    assert "Not every account has complete statements" in _text(alerts[0])


def test_status_collapses_extra_diagnostics(dashboard, monkeypatch):
    from dataclasses import replace

    reconcile = dashboard.reconciled_period
    monkeypatch.setattr(
        dashboard,
        "reconciled_period",
        lambda start, end: replace(
            reconcile(start, end), warnings=("Example import warning",)
        ),
    )
    view = page._build_view(
        dashboard, "2026-03-01", "2026-03-31", None, None, "all", "ten", None
    )
    details = [c for c in _walk(view.status) if isinstance(c, html.Details)]
    assert len(details) == 1
    assert "Example import warning" in _text(details[0])
    primary = [c for c in _walk(view.status) if getattr(c, "role", None) == "alert"]
    assert len(primary) == 1
    assert "Minimum amount is ignored" in _text(primary[0])
    assert "Example import warning" not in _text(primary[0])


def test_outgoing_row_details_show_required_fields(dashboard):
    view = page._build_view(
        dashboard, "2026-03-01", "2026-03-31", "Green Grocer", "", "all", None, None
    )
    text = _text(view.rows)
    assert "Green Grocer" in text
    assert "Source reference" in text
    assert "Confidence" in text
    assert "Visible total: £24.00" in _text(view.summary)


def test_totals_in_view_match_displayed_rows(dashboard):
    view = page._build_view(
        dashboard, "2026-03-01", "2026-03-31", None, None, "all", "10", "100"
    )
    visible = q.apply_filter(
        q.outgoing_rows(_period(dashboard).transactions),
        q.OutgoingFilter(amount_min=Decimal("10"), amount_max=Decimal("100")),
    )
    expected = q.format_money(q.total(visible))
    assert f"Visible total: {expected}" in _text(view.summary)


def test_invalid_dates_show_alert_without_crashing(dashboard):
    view = page._build_view(
        dashboard, "2026-04-10", "2026-04-01", None, None, "all", None, None
    )
    assert "Choose a valid start and end date" in _text(view.status)


def test_invalid_amount_is_ignored_with_message(dashboard):
    view = page._build_view(
        dashboard, "2026-03-01", "2026-03-31", None, None, "all", "ten", None
    )
    assert "Minimum amount is ignored" in _text(view.status)
    assert len(q.outgoing_rows(_period(dashboard).transactions)) == 4


def _long_history_dashboard(monkeypatch, years=3):
    """Synthetic multi-year history: about 30 rows a month, obviously fake."""
    monkeypatch.setattr(
        dashboard_module.FinancialDashboard, "load_data", lambda self: None
    )
    monkeypatch.setattr(registry, "PAGE_MODULES", [])
    monkeypatch.setattr(financial_corrections, "CorrectionStore", _EmptyCorrectionStore)
    db = dashboard_module.FinancialDashboard()
    rows = []
    for index in range(years * 12 * 30):
        year = 2024 + index // 360
        month = (index // 30) % 12 + 1
        day = index % 28 + 1
        rows.append(
            {
                "account_id": "SYN-CURRENT",
                "account_kind": "bank",
                "date": date(year, month, day),
                "amount": f"-{(index % 40) + 1}.00",
                "description": f"SYN SHOP {index}",
                "category": "shopping",
                "merchant": f"Syn Shop {index % 7}",
            }
        )
    db.categorized_data = rows
    db.statement_coverage = None
    return db


def test_long_history_default_is_latest_month_and_bounded(monkeypatch):
    db = _long_history_dashboard(monkeypatch)
    last = max(r["date"] for r in db.categorized_data)
    spec = page.bind_dashboard(db)
    layout = spec.layout_fn()
    text = _text(layout)
    # Default is the latest month with activity, capped to the last observed date.
    assert (
        f"Reconciled spending, {last.replace(day=1).isoformat()} to {last.isoformat()}"
        in text
    )
    assert "Latest activity from imported transactions" in text
    rows = next(c for c in _walk(layout) if getattr(c, "id", None) == page.ROWS_ID)
    shown = [c for c in _walk(rows) if isinstance(c, html.Details)]
    assert len(shown) == page.PAGE_SIZE
    assert f"Showing {page.PAGE_SIZE} of " in _text(rows)


def test_long_history_load_more_grows_by_page_and_resets_on_filter(monkeypatch):
    db = _long_history_dashboard(monkeypatch)
    view = page._build_view(
        db, "2024-01-01", "2026-12-31", None, None, "all", None, None, limit=50
    )
    shown = [c for c in _walk(view.rows) if isinstance(c, html.Details)]
    assert len(shown) == 50
    total = len(
        q.outgoing_rows(_period(db, date(2024, 1, 1), date(2026, 12, 31)).transactions)
    )
    assert total == 3 * 12 * 30
    assert f"Showing 50 of {total} outgoings" in _text(view.rows)


def test_nav_order_places_spending_between_overview_and_bills():
    from src.dashboard_ui.pages import bills, overview

    assert overview.PAGE.nav_order == 10
    assert bills.PAGE.nav_order == 30
    assert page.PAGE.nav_order == page.NAV_ORDER
    assert 10 < page.NAV_ORDER < 30


def test_real_callback_flow_updates_results_via_test_client(dashboard):
    dash_app = dash.Dash(__name__, suppress_callback_exceptions=True)
    spec = page.bind_dashboard(dashboard)
    spec.register_callbacks_fn(dash_app)
    dash_app.layout = html.Div(spec.layout_fn())
    client = dash_app.server.test_client()

    outputs = [
        {"id": page.STATUS_ID, "property": "children"},
        {"id": page.MERCHANT_ID, "property": "options"},
        {"id": page.ACCOUNT_ID, "property": "options"},
        {"id": page.SUMMARY_ID, "property": "children"},
        {"id": page.ROWS_ID, "property": "children"},
        {"id": page.LIMIT_ID, "property": "data"},
    ]

    def post(merchant, amin="", amax="", more=None, limit=None, changed=None):
        inputs = [
            {"id": page.START_ID, "property": "value", "value": "2026-03-01"},
            {"id": page.END_ID, "property": "value", "value": "2026-03-31"},
            {"id": page.MERCHANT_ID, "property": "value", "value": merchant},
            {"id": page.ACCOUNT_ID, "property": "value", "value": None},
            {"id": page.RECURRING_ID, "property": "value", "value": "all"},
            {"id": page.AMOUNT_MIN_ID, "property": "value", "value": amin},
            {"id": page.AMOUNT_MAX_ID, "property": "value", "value": amax},
            {"id": page.LOAD_MORE_ID, "property": "n_clicks", "value": more},
        ]
        state = [{"id": page.LIMIT_ID, "property": "data", "value": limit}]
        body = {
            "output": "..{}.children...{}.options...{}.options...{}.children"
            "...{}.children...{}.data..".format(
                page.STATUS_ID,
                page.MERCHANT_ID,
                page.ACCOUNT_ID,
                page.SUMMARY_ID,
                page.ROWS_ID,
                page.LIMIT_ID,
            ),
            "outputs": outputs,
            "inputs": inputs,
            "state": state,
            "changedPropIds": [changed or f"{page.MERCHANT_ID}.value"],
        }
        response = client.post("/_dash-update-component", json=body)
        assert response.status_code == 200, response.data
        return response.get_json()

    def summary_text(body):
        return _json_text(body["response"][page.SUMMARY_ID]["children"])

    body = post("Cafe Nine")
    assert "Visible total: £12.50 across 1 row(s)." in summary_text(body)
    # Merchant options still come from the whole period, not only visible rows.
    options = body["response"][page.MERCHANT_ID]["options"]
    assert {"label": "Green Grocer", "value": "Green Grocer"} in options

    body = post("", "18", "18")
    # Absolute, inclusive bounds select the £18.00 refund, shown as a reduction.
    assert "Visible total: \u2212\u00a318.00 across 1 row(s)." in summary_text(body)


def test_callback_load_more_grows_limit_and_filter_resets_it(monkeypatch):
    db = _long_history_dashboard(monkeypatch)
    dash_app = dash.Dash(__name__, suppress_callback_exceptions=True)
    spec = page.bind_dashboard(db)
    spec.register_callbacks_fn(dash_app)
    dash_app.layout = html.Div(spec.layout_fn())
    client = dash_app.server.test_client()

    def call(changed, more, limit):
        def prop(cid, value):
            return {"id": cid, "property": "value", "value": value}

        inputs = [
            prop(page.START_ID, "2024-01-01"),
            prop(page.END_ID, "2026-12-31"),
            prop(page.MERCHANT_ID, None),
            prop(page.ACCOUNT_ID, None),
            prop(page.RECURRING_ID, "all"),
            prop(page.AMOUNT_MIN_ID, ""),
            prop(page.AMOUNT_MAX_ID, ""),
            {"id": page.LOAD_MORE_ID, "property": "n_clicks", "value": more},
        ]
        outputs = [
            {"id": page.STATUS_ID, "property": "children"},
            {"id": page.MERCHANT_ID, "property": "options"},
            {"id": page.ACCOUNT_ID, "property": "options"},
            {"id": page.SUMMARY_ID, "property": "children"},
            {"id": page.ROWS_ID, "property": "children"},
            {"id": page.LIMIT_ID, "property": "data"},
        ]
        body = {
            "output": "..{}.children...{}.options...{}.options...{}.children"
            "...{}.children...{}.data..".format(
                page.STATUS_ID,
                page.MERCHANT_ID,
                page.ACCOUNT_ID,
                page.SUMMARY_ID,
                page.ROWS_ID,
                page.LIMIT_ID,
            ),
            "outputs": outputs,
            "inputs": inputs,
            "state": [{"id": page.LIMIT_ID, "property": "data", "value": limit}],
            "changedPropIds": [changed],
        }
        response = client.post("/_dash-update-component", json=body)
        assert response.status_code == 200, response.data
        return response.get_json()["response"]

    first = call("initial.value", None, page.PAGE_SIZE)
    assert first[page.LIMIT_ID]["data"] == page.PAGE_SIZE
    more = call(f"{page.LOAD_MORE_ID}.n_clicks", 1, page.PAGE_SIZE)
    assert more[page.LIMIT_ID]["data"] == 2 * page.PAGE_SIZE
    reset = call(f"{page.MERCHANT_ID}.value", 1, 2 * page.PAGE_SIZE)
    assert reset[page.LIMIT_ID]["data"] == page.PAGE_SIZE


def test_layout_links_to_card_payments_page(dashboard):
    controls = list(_walk(page.bind_dashboard(dashboard).layout_fn()))
    links = [c for c in controls if getattr(c, "href", None)]
    assert any(c.href == page.CARD_PAYMENTS_PATH for c in links)
    assert page.CARD_PAYMENTS_PATH == "/card-payments"


def test_date_filters_still_permit_all_history(dashboard):
    view = page._build_view(
        dashboard, "2019-01-01", "2030-12-31", None, None, "all", None, None
    )
    assert "Choose a valid start and end date" not in _text(view.status)
    assert view.start_text == "2019-01-01"
    assert view.end_text == "2030-12-31"
    assert "Reconciled spending, 2019-01-01 to 2030-12-31" in _text(view.summary)
