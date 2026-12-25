"""Synthetic tests for recurring bills and income. No real records are used.

Run with: venv/bin/python -m pytest tests/test_recurring.py
"""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from src import recurring as rc
from src.financial_flows import Money, ReconciledTransaction

TODAY = date(2026, 12, 24)


def tx(merchant, on, amount, flow="spending", confidence="confident", n=0):
    return ReconciledTransaction(
        tx_id=f"t{n}",
        fingerprint=f"fp{n}",
        account_id="example-bank",
        posted_on=on,
        amount=Money(Decimal(amount)),
        category="bills",
        confidence=confidence,
        source="bank",
        flow=flow,
        label=None,
        source_ref=f"ref{n}",
        merchant=merchant,
        correction_id=None,
    )


def fortnightly_power(amount="-50.00", count=6, start=date(2026, 1, 5)):
    from datetime import timedelta

    return [
        tx("Example Power Co", start + timedelta(days=14 * i), amount, n=i)
        for i in range(count)
    ]


def annual_insurance(amount="-120.00"):
    return [
        tx("Example Insurance", date(y, 3, 1), amount, n=100 + y)
        for y in (2024, 2025, 2026)
    ]


def employer(amount="2000.00"):
    from datetime import timedelta

    return [
        tx(
            "Example Employer",
            date(2026, 1, 2) + timedelta(days=14 * i),
            amount,
            flow="income",
            n=200 + i,
        )
        for i in range(3)
    ]


@pytest.fixture
def store(tmp_path: Path) -> rc.RecurringStore:
    return rc.RecurringStore(tmp_path / ".recurring.json")


def detected_by_name(detected):
    return {d.name: d for d in detected}


def item_by_name(items, name):
    return next(i for i in items if i.name == name)


# ---------------------------------------------------------------------------
# Calendar and money
# ---------------------------------------------------------------------------


def test_fortnightly_advances_exactly_14_days_across_year_boundary():
    anchor = date(2026, 12, 24)
    assert rc.occurrence(anchor, "fortnightly", 1) == date(2027, 1, 7)
    assert rc.next_occurrence(anchor, "fortnightly", date(2026, 12, 25)) == date(
        2027, 1, 7
    )


def test_example_power_calendar_has_26_occurrences_in_2026():
    anchor = date(2026, 1, 5)
    occurrences = []
    n = 0
    while True:
        day = rc.occurrence(anchor, "fortnightly", n)
        if day.year > 2026:
            break
        occurrences.append(day)
        n += 1
    assert len(occurrences) == 26
    assert occurrences[0] == date(2026, 1, 5)
    assert occurrences[-1] == date(2026, 12, 21)


def test_annual_advances_one_calendar_year_from_anchor():
    assert rc.occurrence(date(2026, 3, 1), "annual", 1) == date(2027, 3, 1)


def test_quarterly_advances_three_calendar_months_from_anchor():
    assert rc.occurrence(date(2026, 1, 15), "quarterly", 1) == date(2026, 4, 15)
    assert rc.occurrence(date(2026, 1, 15), "quarterly", 4) == date(2027, 1, 15)


def test_monthly_clamps_to_month_end_without_drift():
    anchor = date(2026, 1, 31)
    assert rc.occurrence(anchor, "monthly", 1) == date(2026, 2, 28)
    assert rc.occurrence(anchor, "monthly", 2) == date(2026, 3, 31)
    assert rc.occurrence(anchor, "monthly", 3) == date(2026, 4, 30)
    # Returns to the 31st once a long month arrives: no permanent drift.
    assert rc.occurrence(anchor, "monthly", 5) == date(2026, 6, 30)
    assert rc.occurrence(anchor, "monthly", 6) == date(2026, 7, 31)


def test_quarterly_clamp_and_leap_day_annual():
    assert rc.occurrence(date(2026, 11, 30), "quarterly", 1) == date(2027, 2, 28)
    assert rc.occurrence(date(2024, 2, 29), "annual", 1) == date(2025, 2, 28)
    assert rc.occurrence(date(2024, 2, 29), "annual", 4) == date(2028, 2, 29)


def test_next_occurrence_skips_past_dates_and_handles_today_on_occurrence():
    assert rc.next_occurrence(date(2026, 1, 5), "fortnightly", TODAY) == date(
        2027, 1, 4
    )
    assert rc.next_occurrence(
        date(2026, 1, 5), "fortnightly", date(2026, 1, 19)
    ) == date(2026, 1, 19)


def test_monthly_equivalents_match_issue_examples():
    assert rc.monthly_equivalent(Decimal("50.00"), "fortnightly") == Decimal("108.33")
    assert rc.monthly_equivalent(Decimal("120.00"), "annual") == Decimal("10.00")
    assert rc.monthly_equivalent(Decimal("10.00"), "weekly") == Decimal("43.33")
    assert rc.monthly_equivalent(Decimal("30.00"), "quarterly") == Decimal("10.00")


def test_format_money_is_pounds_with_two_decimals():
    assert rc.format_money(Decimal("1234.5")) == "£1,234.50"
    assert rc.format_money(Decimal("108.333")) == "£108.33"
    assert rc.format_money(None) == "—"


def test_stale_threshold_for_fortnightly_item():
    assert rc.is_stale(date(2026, 2, 2), "fortnightly", TODAY)
    assert not rc.is_stale(date(2026, 12, 10), "fortnightly", TODAY)
    # Exactly one period plus 7 days is still fresh; one more day is stale.
    assert not rc.is_stale(date(2026, 12, 3), "fortnightly", TODAY)
    assert rc.is_stale(date(2026, 12, 2), "fortnightly", TODAY)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def test_single_bill_is_not_detected():
    detected = rc.detect([tx("Example Once", date(2026, 5, 5), "-30.00")])
    assert detected == []


def test_three_consistent_occurrences_become_candidate_across_full_history():
    detected = rc.detect(fortnightly_power() + annual_insurance() + employer())
    by_name = detected_by_name(detected)
    power = by_name["Example Power Co"]
    assert power.cadence == "fortnightly"
    assert power.amount == Decimal("50.00")
    assert power.anchor == date(2026, 1, 5)
    assert power.last_seen == date(2026, 3, 16)
    assert by_name["Example Insurance"].cadence == "annual"
    assert by_name["Example Employer"].kind == rc.KIND_INCOME


def test_inconsistent_intervals_are_not_detected():
    rows = [
        tx("Example Shop", date(2026, 1, 1), "-9.00", n=1),
        tx("Example Shop", date(2026, 1, 10), "-9.00", n=2),
        tx("Example Shop", date(2026, 4, 3), "-9.00", n=3),
    ]
    assert rc.detect(rows) == []


def test_transfers_refunds_and_provisional_rows_are_not_eligible():
    rows = [
        tx("Example Refund", date(2026, 1, 1), "20.00", flow="refund", n=1),
        tx("Example Refund", date(2026, 1, 15), "20.00", flow="refund", n=2),
        tx("Example Refund", date(2026, 1, 29), "20.00", flow="refund", n=3),
        tx(
            "Example Provisional",
            date(2026, 1, 1),
            "-5.00",
            confidence="uncertain",
            n=4,
        ),
        tx(
            "Example Provisional",
            date(2026, 1, 15),
            "-5.00",
            confidence="uncertain",
            n=5,
        ),
        tx(
            "Example Provisional",
            date(2026, 1, 29),
            "-5.00",
            confidence="uncertain",
            n=6,
        ),
    ]
    assert rc.detect(rows) == []


def test_identifier_is_stable_when_amounts_change():
    first = rc.detect(fortnightly_power(amount="-50.00"))[0]
    second = rc.detect(fortnightly_power(amount="-52.00"))[0]
    assert first.id == second.id
    assert second.amount == Decimal("52.00")


def test_reference_numbers_do_not_split_groups():
    rows = [
        tx("EXAMPLE POWER CO 1234", date(2026, 1, 5), "-50.00", n=1),
        tx("Example Power Co 99", date(2026, 1, 19), "-50.00", n=2),
        tx("Example Power Co", date(2026, 2, 2), "-50.00", n=3),
    ]
    detected = rc.detect(rows)
    assert len(detected) == 1
    assert detected[0].occurrences == 3


# ---------------------------------------------------------------------------
# Candidates, decisions and forecasts
# ---------------------------------------------------------------------------


def test_candidate_is_not_confirmed_or_forecast_until_user_confirms(store):
    detected = rc.detect(fortnightly_power())
    items = rc.build_items(detected, store.read(), TODAY)
    assert items[0].status == rc.STATUS_CANDIDATE
    assert rc.confirmed_items(items) == []
    assert rc.forecast_items(items) == []

    store.put(rc.confirm(detected[0]))
    items = rc.build_items(detected, store.read(), TODAY)
    confirmed = rc.confirmed_items(items)
    assert [i.name for i in confirmed] == ["Example Power Co"]
    assert confirmed[0].monthly == Decimal("108.33")


def test_stale_confirmed_item_is_excluded_from_forecast(store):
    detected = rc.detect(fortnightly_power())  # last seen 2026-02-16
    store.put(rc.confirm(detected[0]))
    items = rc.build_items(detected, store.read(), TODAY)
    power = item_by_name(items, "Example Power Co")
    assert power.status == rc.STATUS_STALE
    assert power.next_due is None
    assert rc.forecast_items(items) == []
    assert power in rc.confirmed_items(items)


def test_ended_item_stays_in_history_but_leaves_forecast(store):
    recent = rc.detect(fortnightly_power(start=date(2026, 11, 6), count=3))
    store.put(rc.confirm(recent[0]))
    items = rc.build_items(recent, store.read(), TODAY)
    assert item_by_name(items, "Example Power Co").status == rc.STATUS_ACTIVE
    assert len(rc.forecast_items(items)) == 1

    store.put(rc.end(store.read()[recent[0].id]))
    items = rc.build_items(recent, store.read(), TODAY)
    ended = item_by_name(items, "Example Power Co")
    assert ended.status == rc.STATUS_ENDED
    assert rc.forecast_items(items) == []
    assert ended in rc.confirmed_items(items)


def test_not_recurring_is_hidden_and_persisted_so_detection_does_not_return_it(store):
    detected = rc.detect(fortnightly_power())
    store.put(rc.mark_not_recurring(detected[0]))
    items = rc.build_items(detected, store.read(), TODAY)
    assert items == []


def test_income_and_bills_are_separate_kinds():
    detected = rc.detect(fortnightly_power() + employer())
    items = rc.build_items(detected, {}, TODAY)
    kinds = {i.name: i.kind for i in items}
    assert kinds == {
        "Example Power Co": rc.KIND_BILL,
        "Example Employer": rc.KIND_INCOME,
    }


# ---------------------------------------------------------------------------
# Overrides, conflicts and amount review across reprocessing
# ---------------------------------------------------------------------------


def test_override_survives_reprocess_and_conflicts_only_when_detected_changes(store):
    detected = rc.detect(fortnightly_power())
    rec = rc.confirm(detected[0])
    store.put(
        rc.apply_edit(
            detected[0],
            rec,
            {
                "name": "Example Power Co",
                "amount": Decimal("55.00"),
                "cadence": "fortnightly",
                "next_due": rc.next_occurrence(date(2026, 1, 5), "fortnightly", TODAY),
            },
            TODAY,
        )
    )

    # Full reprocess with identical history: override applies, no conflict.
    store.put(store.read()[detected[0].id])  # round trip through JSON
    reprocessed = rc.detect(fortnightly_power())
    item = item_by_name(
        rc.build_items(reprocessed, store.read(), TODAY), "Example Power Co"
    )
    assert item.amount == Decimal("55.00")
    assert not item.conflict
    assert "amount" in item.edited

    # Detected amount moves to 52.00: shown as a conflict, override kept.
    changed = rc.detect(fortnightly_power(amount="-52.00"))
    item = item_by_name(
        rc.build_items(changed, store.read(), TODAY), "Example Power Co"
    )
    assert item.amount == Decimal("55.00")
    assert item.conflict
    assert item.detected_amount == Decimal("52.00")


def test_conflict_resolution_use_detected_and_keep_override(store):
    detected = rc.detect(fortnightly_power())
    base = rc.confirm(detected[0])
    with_override = rc.apply_edit(
        detected[0],
        base,
        {
            "name": "Example Power Co",
            "amount": Decimal("55.00"),
            "cadence": "fortnightly",
            "next_due": rc.next_occurrence(date(2026, 1, 5), "fortnightly", TODAY),
        },
        TODAY,
    )
    changed = rc.detect(fortnightly_power(amount="-52.00"))[0]

    kept = rc.keep_override_amount(changed, with_override)
    assert kept.override.base_amount == Decimal("52.00")
    store.put(kept)
    item = item_by_name(
        rc.build_items([changed], store.read(), TODAY), "Example Power Co"
    )
    assert item.amount == Decimal("55.00") and not item.conflict

    used = rc.use_detected_amount(changed, kept)
    assert used.override.amount is None
    assert used.accepted_amount == Decimal("52.00")
    store.put(used)
    item = item_by_name(
        rc.build_items([changed], store.read(), TODAY), "Example Power Co"
    )
    assert item.amount == Decimal("52.00")
    assert not item.conflict and "amount" not in item.edited


def test_detected_amount_change_without_override_requires_review_before_forecast(store):
    recent = date(2026, 11, 6)
    detected = rc.detect(fortnightly_power(start=recent))
    store.put(rc.confirm(detected[0]))
    changed = rc.detect(fortnightly_power(amount="-52.00", start=recent))
    items = rc.build_items(changed, store.read(), TODAY)
    item = item_by_name(items, "Example Power Co")
    assert item.amount_review
    assert item.amount == Decimal("50.00")
    assert rc.forecast_items(items) == []

    store.put(rc.accept_detected_amount(changed[0], store.read()[item.id]))
    items = rc.build_items(changed, store.read(), TODAY)
    item = item_by_name(items, "Example Power Co")
    assert not item.amount_review
    assert item.amount == Decimal("52.00")
    assert [i.name for i in rc.forecast_items(items)] == ["Example Power Co"]


def test_edit_that_matches_baseline_stores_no_override(store):
    detected = rc.detect(fortnightly_power())[0]
    rec = rc.confirm(detected)
    next_due = rc.next_occurrence(detected.anchor, "fortnightly", TODAY)
    edited = rc.apply_edit(
        detected,
        rec,
        {
            "name": detected.name,
            "amount": detected.amount,
            "cadence": "fortnightly",
            "next_due": next_due,
        },
        TODAY,
    )
    assert edited.override.is_empty()


def test_edit_next_due_and_cadence_and_name_are_recorded(store):
    detected = rc.detect(fortnightly_power(start=date(2026, 11, 6)))[0]
    rec = rc.confirm(detected)
    edited = rc.apply_edit(
        detected,
        rec,
        {
            "name": "Example Power",
            "amount": detected.amount,
            "cadence": "monthly",
            "next_due": date(2027, 1, 1),
        },
        TODAY,
    )
    store.put(edited)
    item = item_by_name(
        rc.build_items([detected], store.read(), TODAY), "Example Power"
    )
    assert item.cadence == "monthly"
    assert item.next_due == date(2027, 1, 1)
    assert set(item.edited) == {"name", "cadence", "next due"}


def test_parse_edit_validation_messages():
    ok = rc.parse_edit(rc.EditValues("Example", "£1,234.50", "monthly", "2027-01-01"))
    assert ok["amount"] == Decimal("1234.50")
    bad = [
        rc.EditValues("", "10", "monthly", "2027-01-01"),
        rc.EditValues("x" * 81, "10", "monthly", "2027-01-01"),
        rc.EditValues("A", "abc", "monthly", "2027-01-01"),
        rc.EditValues("A", "0", "monthly", "2027-01-01"),
        rc.EditValues("A", "-5", "monthly", "2027-01-01"),
        rc.EditValues("A", "1.005", "monthly", "2027-01-01"),
        rc.EditValues("A", "10", "daily", "2027-01-01"),
        rc.EditValues("A", "10", "monthly", "01/01/2027"),
        rc.EditValues("A", "NaN", "monthly", "2027-01-01"),
    ]
    for values in bad:
        with pytest.raises(ValueError):
            rc.parse_edit(values)


# ---------------------------------------------------------------------------
# JSON store
# ---------------------------------------------------------------------------


def test_store_round_trips_decisions_and_overrides(store):
    detected = rc.detect(fortnightly_power())[0]
    rec = rc.apply_edit(
        detected,
        rc.confirm(detected),
        {
            "name": "Example Power Co",
            "amount": Decimal("55.00"),
            "cadence": "fortnightly",
            "next_due": date(2027, 1, 1),
        },
        TODAY,
    )
    store.put(rec)
    loaded = store.read()[detected.id]
    assert loaded == rec
    doc = json.loads(store.path.read_text())
    assert doc["schemaVersion"] == rc.SCHEMA_VERSION
    assert list(doc["items"]) == [detected.id]


def test_store_never_persists_candidates(store):
    detected = rc.detect(fortnightly_power())
    store.write(
        {
            d.id: rc.Record(
                id=d.id, kind=d.kind, key=d.key, decision="candidate", label=d.name
            )
            for d in detected
        }
    )
    assert json.loads(store.path.read_text())["items"] == {}


def test_store_rejects_unknown_schema_version(store):
    store.path.write_text(json.dumps({"schemaVersion": 99, "items": {}}))
    with pytest.raises(rc.SchemaVersionError):
        store.read()


def test_store_write_is_atomic_and_leaves_no_temp_files(store, monkeypatch):
    detected = rc.detect(fortnightly_power())[0]
    store.put(rc.confirm(detected))
    before = store.path.read_text()

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(rc.os, "replace", boom)
    with pytest.raises(OSError):
        store.put(rc.end(store.read()[detected.id]))
    monkeypatch.undo()
    assert store.path.read_text() == before
    assert [p.name for p in store.path.parent.iterdir()] == [store.path.name]


def test_store_missing_file_reads_as_empty(tmp_path):
    assert rc.RecurringStore(tmp_path / "missing.json").read() == {}


def test_transactions_are_never_mutated():
    rows = fortnightly_power()
    snapshot = [replace(r) for r in rows]
    rc.detect(rows)
    assert rows == snapshot


# ---------------------------------------------------------------------------
# Merchant keys, variable amounts, malformed stores
# ---------------------------------------------------------------------------


def test_alphanumeric_merchant_tokens_keep_their_digits():
    assert rc.normalise_key("O2 Mobile") == "O2 MOBILE"
    assert rc.normalise_key("O2") != rc.normalise_key("O")
    # Pure-digit reference tokens are still dropped so they do not split groups.
    assert rc.normalise_key("EXAMPLE POWER CO 1234") == "EXAMPLE POWER CO"


def test_o2_and_o_do_not_merge_into_one_group():
    rows = [
        tx("O2", date(2026, 1, 5), "-20.00", n=1),
        tx("O2", date(2026, 2, 5), "-20.00", n=2),
        tx("O2", date(2026, 3, 5), "-20.00", n=3),
        tx("O", date(2026, 1, 6), "-20.00", n=4),
        tx("O", date(2026, 2, 6), "-20.00", n=5),
        tx("O", date(2026, 3, 6), "-20.00", n=6),
    ]
    detected = rc.detect(rows)
    assert sorted(d.key for d in detected) == ["O", "O2"]


def test_variable_spend_never_triggers_amount_review_or_conflict(store):
    # Confirmed at a stable 50.00.
    start = date(2026, 11, 6)
    confirmed = rc.detect(fortnightly_power(start=start))[0]
    store.put(rc.confirm(confirmed))
    # Later occurrences vary: recent amounts disagree, so nothing is compared.
    varying = [
        tx("Example Power Co", date(2026, 11, 6), "-50.00", n=1),
        tx("Example Power Co", date(2026, 11, 20), "-61.40", n=2),
        tx("Example Power Co", date(2026, 12, 4), "-47.15", n=3),
    ]
    det = rc.detect(varying)[0]
    assert det.stable_amount is None
    item = item_by_name(rc.build_items([det], store.read(), TODAY), "Example Power Co")
    assert item.variable_amount
    assert not item.amount_review
    assert not item.conflict


def test_small_increase_from_50_to_52_is_an_explicit_amount_review(store):
    start = date(2026, 11, 6)
    store.put(rc.confirm(rc.detect(fortnightly_power(start=start))[0]))
    changed = rc.detect(fortnightly_power(amount="-52.00", start=start))[0]
    assert changed.stable_amount == Decimal("52.00")
    item = item_by_name(
        rc.build_items([changed], store.read(), TODAY), "Example Power Co"
    )
    assert item.amount_review
    assert item.amount == Decimal("50.00")
    assert not item.variable_amount


def test_store_rejects_invalid_json_without_overwriting(store):
    garbage = b"{not json"
    store.path.write_bytes(garbage)
    with pytest.raises(rc.StoreError):
        store.read()
    with pytest.raises(rc.StoreError):
        store.put(rc.confirm(rc.detect(fortnightly_power())[0]))
    assert store.path.read_bytes() == garbage


def test_store_rejects_empty_file_without_overwriting(store):
    store.path.write_bytes(b"")
    with pytest.raises(rc.StoreError):
        store.put(rc.confirm(rc.detect(fortnightly_power())[0]))
    assert store.path.read_bytes() == b""


def test_store_rejects_unknown_decision_and_mismatched_id(store):
    detected = rc.detect(fortnightly_power())[0]
    good = {
        "kind": detected.kind,
        "key": detected.key,
        "decision": "confirmed",
        "label": detected.name,
        "acceptedAmount": "50.00",
        "acceptedCadence": "fortnightly",
        "acceptedAnchor": "2026-01-05",
        "override": {},
    }
    bad_decision = {
        "schemaVersion": 1,
        "items": {detected.id: {**good, "decision": "maybe"}},
    }
    store.path.write_text(json.dumps(bad_decision))
    with pytest.raises(rc.StoreError):
        store.read()

    wrong_id = {"schemaVersion": 1, "items": {"rec-0000000000000000": good}}
    store.path.write_text(json.dumps(wrong_id))
    with pytest.raises(rc.StoreError):
        store.read()


def test_stale_candidate_has_no_projected_due_date_but_fresh_one_does():
    stale = rc.build_items(rc.detect(fortnightly_power()), {}, TODAY)[0]
    assert stale.status == rc.STATUS_CANDIDATE and stale.stale_candidate
    assert stale.next_due is None
    # The edit form may still suggest a date through display_next_due.
    assert rc.display_next_due(stale, TODAY) == rc.next_occurrence(
        date(2026, 1, 5), "fortnightly", TODAY
    )

    fresh_rows = fortnightly_power(start=date(2026, 12, 10), count=3)
    fresh = rc.build_items(rc.detect(fresh_rows), {}, TODAY)[0]
    assert not fresh.stale_candidate
    assert fresh.next_due == date(2026, 12, 24)


def test_store_rejects_non_finite_and_non_numeric_amounts(store):
    detected = rc.detect(fortnightly_power())[0]
    record = {
        "kind": detected.kind,
        "key": detected.key,
        "decision": "confirmed",
        "label": detected.name,
        "acceptedAmount": "NaN",
        "override": {},
    }
    store.path.write_text(
        json.dumps({"schemaVersion": 1, "items": {detected.id: record}})
    )
    with pytest.raises(rc.StoreError):
        store.read()
    record["acceptedAmount"] = "fifty"
    store.path.write_text(
        json.dumps({"schemaVersion": 1, "items": {detected.id: record}})
    )
    with pytest.raises(rc.StoreError):
        store.read()
