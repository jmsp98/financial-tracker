"""Recurring bills and income page: review candidates, confirm, edit, end.

``PAGE`` is an unbound descriptor so the module can be imported with no
dashboard. The integrator wires the real page with::

    spec = bills.bind_dashboard(dashboard)

``bind_dashboard`` closes over the dashboard, the JSON store and the clock, and
returns a ``PageSpec`` whose layout and callbacks use only that closure (no
module globals hold state).

Every callback output (``recurring-body``, ``recurring-status``) and every
callback input lives inside this page's layout, so nothing is registered against
a component that is detached when the route changes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from dash import ALL, Input, Output, State, callback_context, dcc, html, no_update
from dash.exceptions import PreventUpdate

from ... import recurring as rc
from ...config import config
from ..registry import PageSpec

PAGE_ID = "recurring"
PAGE_TITLE = "Recurring bills and income"
PAGE_PATH = "/recurring"
BODY_ID = "recurring-body"
STATUS_ID = "recurring-status"
ACTION_TYPE = "recurring-action"
FIELD_TYPE = "recurring-field"
FIELDS = ("name", "amount", "cadence", "next_due")
ACTIONS = (
    "confirm",
    "not_recurring",
    "end",
    "reactivate",
    "restore",
    "use_detected",
    "keep_override",
    "accept_amount",
    "reset",
    "save",
)

KIND_HEADINGS = {rc.KIND_BILL: "Recurring bills", rc.KIND_INCOME: "Recurring income"}
STATUS_LABELS = {
    rc.STATUS_CANDIDATE: "Candidate",
    rc.STATUS_ACTIVE: "Active",
    rc.STATUS_STALE: "Not projected",
    rc.STATUS_ENDED: "Ended",
}

PAGE_CSS = """
.recurring-page { color: var(--color-ink); }
.recurring-page h2 { font-family: var(--font-heading); font-size: var(--type-lg); font-weight: 400; margin: var(--space-5) 0 var(--space-3); }
.recurring-page h3 { font-size: var(--type-base); margin: var(--space-4) 0 var(--space-2); color: var(--color-muted); }
.recurring-page .recurring-summary { display: flex; flex-wrap: wrap; gap: var(--space-3); margin-bottom: var(--space-4); }
.recurring-page .recurring-total { background: var(--color-surface); border: 1px solid var(--color-line); border-radius: var(--radius-md); padding: var(--space-3) var(--space-4); min-width: 0; flex: 1 1 220px; overflow-wrap: anywhere; }
.recurring-page .recurring-grid { display: grid; gap: var(--space-3); grid-template-columns: repeat(auto-fill, minmax(min(100%, 300px), 1fr)); }
.recurring-page .recurring-card { background: var(--color-surface); border: 1px solid var(--color-line); border-radius: var(--radius-md); box-shadow: var(--elevation-card); padding: var(--space-4); min-width: 0; overflow-wrap: anywhere; }
.recurring-page .recurring-card h4 { font-size: var(--type-base); margin: 0 0 var(--space-2); }
.recurring-page .recurring-card dl { display: grid; grid-template-columns: auto 1fr; gap: 2px var(--space-3); margin: 0 0 var(--space-3); }
.recurring-page .recurring-card dt { color: var(--color-muted); }
.recurring-page .recurring-card dd { margin: 0; }
.recurring-page .recurring-badges { display: flex; flex-wrap: wrap; gap: var(--space-1); margin-bottom: var(--space-2); }
.recurring-page .recurring-badge { display: inline-flex; align-items: center; min-height: 28px; padding: 0 var(--space-2); border-radius: var(--radius-pill); background: var(--color-accent-soft); color: var(--color-ink); font-size: var(--type-xs); font-weight: 600; }
.recurring-page .recurring-badge.warn { background: var(--color-surface); color: var(--color-warn); border: 1px solid var(--color-warn); }
.recurring-page .recurring-note { color: var(--color-muted); font-size: var(--type-xs); margin: var(--space-1) 0; }
.recurring-page .recurring-actions { display: flex; flex-wrap: wrap; gap: var(--space-2); margin: var(--space-2) 0; }
.recurring-page button, .recurring-page input, .recurring-page select { min-height: var(--touch-min); min-width: 44px; font: inherit; padding: 0 var(--space-3); border-radius: var(--radius-sm); border: 1px solid var(--color-muted); background: var(--color-surface); color: var(--color-ink); box-sizing: border-box; max-width: 100%; }
.recurring-page button.primary { background: var(--color-accent); border-color: var(--color-accent); color: var(--color-surface); }
.recurring-page details summary { min-height: var(--touch-min); display: flex; align-items: center; cursor: pointer; color: var(--color-accent); font-weight: 600; }
.recurring-page .recurring-form { display: grid; gap: var(--space-2); grid-template-columns: minmax(0, 1fr); }
.recurring-page .recurring-form label { display: grid; gap: var(--space-1); }
.recurring-page .Select-control, .recurring-page [class*="control"] { min-height: var(--touch-min); }
.recurring-page .recurring-status { margin: var(--space-3) 0; padding: var(--space-2) var(--space-3); border-radius: var(--radius-sm); }
.recurring-page .recurring-status.ok { background: var(--color-accent-soft); }
.recurring-page .recurring-status.error { background: var(--color-surface); color: var(--color-danger); border: 1px solid var(--color-danger); }
.recurring-page .recurring-empty { color: var(--color-muted); }
@media (min-width: 768px) {
  .recurring-page .recurring-form { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 480px) {
  .recurring-page .recurring-card dl { grid-template-columns: minmax(0, 1fr); }
}
"""


# ---------------------------------------------------------------------------
# Data loading (pure over the dashboard object)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class View:
    detected: List[rc.Detected]
    items: List[rc.Item]
    warnings: Tuple[str, ...] = ()
    error: Optional[str] = None
    # Latest imported transaction date. Freshness is judged against this, not
    # against today alone, so old imports are never read as current activity.
    history_end: Optional[date] = None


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


def load_view(dashboard, store: rc.RecurringStore, today: date) -> View:
    """Reconcile the full history span once, detect candidates and merge decisions.

    Malformed history is not skipped silently: the reconciler rejects it and the
    error is shown. Fails closed on a malformed saved store: no items are shown
    (so nothing can be confirmed or forecast from it) and the file is left alone.
    """
    rows = list(getattr(dashboard, "categorized_data", None) or [])
    bounds = _history_bounds(rows)
    if bounds is None:
        return View(detected=[], items=[])
    start, end = bounds
    try:
        result = dashboard.reconciled_period(start, end)
    except (ValueError, TypeError) as exc:
        return View(
            detected=[],
            items=[],
            error=f"Recurring items unavailable: {exc}",
            history_end=end,
        )
    transactions = list(result.period.transactions)
    detected = rc.detect(transactions)
    warnings = tuple(result.warnings)
    try:
        records = store.read()
    except (OSError, ValueError) as exc:
        return View(
            detected=detected,
            items=[],
            warnings=warnings,
            history_end=end,
            error=(
                "Saved recurring decisions could not be read, so no recurring items "
                f"are shown or forecast. The file has not been changed: {exc}"
            ),
        )
    return View(
        detected=detected,
        items=rc.build_items(detected, records, today),
        warnings=warnings,
        history_end=end,
    )


# ---------------------------------------------------------------------------
# Actions (pure apart from the store write)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionResult:
    message: str
    error: bool = False
    refresh: bool = True


def _fail(message: str) -> ActionResult:
    return ActionResult(message=message, error=True, refresh=False)


def handle_action(
    dashboard,
    store: rc.RecurringStore,
    today: date,
    item_id: str,
    action: str,
    fields: Dict[str, str],
) -> ActionResult:
    """Apply one user action. Any store failure is reported and changes nothing."""
    try:
        return _apply_action(dashboard, store, today, item_id, action, fields)
    except (OSError, ValueError) as exc:
        return _fail(f"Could not save the change. The file was not changed: {exc}")


def _apply_action(
    dashboard,
    store: rc.RecurringStore,
    today: date,
    item_id: str,
    action: str,
    fields: Dict[str, str],
) -> ActionResult:
    """Validate and apply one user action. Validation errors change nothing on disk."""
    if action not in ACTIONS:
        return _fail("Unknown action.")
    view = load_view(dashboard, store, today)
    if view.error:
        return _fail(view.error)
    det = next((d for d in view.detected if d.id == item_id), None)
    records = store.read()
    rec = records.get(item_id)
    item = next((i for i in view.items if i.id == item_id), None)
    if item is None:
        return _fail("That item is no longer available. Refresh the page.")
    name = item.name

    if action == "save":
        try:
            edit = rc.parse_edit(
                rc.EditValues(
                    name=fields.get("name", ""),
                    amount=fields.get("amount", ""),
                    cadence=fields.get("cadence", ""),
                    next_due=fields.get("next_due", ""),
                )
            )
        except ValueError as exc:
            return _fail(str(exc))
        if rec is None:
            if det is None:
                return _fail("That item is no longer available. Refresh the page.")
            rec = rc.confirm(det)
        new_rec = rc.apply_edit(det, rec, edit, today)
        store.put(new_rec)
        return ActionResult(f"Saved changes to {edit['name']}.")

    if action == "confirm":
        if rec is None and det is None:
            return _fail("That item is no longer available. Refresh the page.")
        if rec is None:
            store.put(rc.confirm(det))
        elif rec.decision == rc.DECISION_ENDED:
            store.put(rc.reactivate(rec))
        else:
            store.put(rc.confirm(det, rec))
        return ActionResult(f"Confirmed {name}. It now feeds forecasts.")

    if action == "not_recurring":
        if det is not None:
            store.put(rc.mark_not_recurring(det))
        elif rec is not None:
            store.put(_replace_decision(rec, rc.DECISION_NOT_RECURRING))
        else:
            return _fail("That item is no longer available. Refresh the page.")
        return ActionResult(f"Marked {name} as not recurring.")

    if action == "restore":
        store.delete(item_id)
        return ActionResult(f"{name} is a candidate again.")

    if rec is None:
        return _fail("Confirm this item before changing it.")

    if action == "end":
        store.put(rc.end(rec))
        return ActionResult(f"Ended {name}. It is excluded from future projections.")
    if action == "reactivate":
        store.put(rc.reactivate(rec))
        return ActionResult(f"Reactivated {name}.")
    if action == "reset":
        store.put(rc.clear_overrides(rec))
        return ActionResult(f"Removed edits to {name}.")
    if det is None:
        return _fail("No detected data is available for this item yet.")
    if action == "use_detected":
        store.put(rc.use_detected_amount(det, rec))
        return ActionResult(f"Using the detected amount for {name}.")
    if action == "keep_override":
        store.put(rc.keep_override_amount(det, rec))
        return ActionResult(f"Kept the override amount for {name}.")
    if action == "accept_amount":
        store.put(rc.accept_detected_amount(det, rec))
        return ActionResult(f"Accepted the new amount for {name}.")
    return _fail("Unknown action.")  # pragma: no cover - guarded above


def _replace_decision(rec: rc.Record, decision: str) -> rc.Record:
    return replace(rec, decision=decision)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _button(label: str, item_id: str, action: str, primary: bool = False):
    return html.Button(
        label,
        id={"type": ACTION_TYPE, "item": item_id, "action": action},
        n_clicks=0,
        type="button",
        className="primary" if primary else "",
    )


SEEN_STATUS_LABEL = "Status unknown"


def _seen_in_latest(item: rc.Item, history_end: Optional[date]) -> bool:
    """Clock-stale item still recent against the latest import.

    Uses the same interval rule as ``rc.is_stale`` but measured from the latest
    imported transaction instead of today. Such items have unknown status: they
    get no next due date and never feed forecasts.
    """
    if history_end is None or item.last_seen is None:
        return False
    if item.decision == rc.DECISION_ENDED:
        return False
    clock_stale = item.stale_candidate or item.status == rc.STATUS_STALE
    if not clock_stale:
        return False
    limit = rc.NOMINAL_PERIOD_DAYS[item.cadence] + rc.STALE_GRACE_DAYS
    return (history_end - item.last_seen).days <= limit


def _bucket(item: rc.Item, history_end: Optional[date]) -> Optional[str]:
    """Which page section an item belongs to. Each item lands in at most one."""
    if item.decision == rc.DECISION_CONFIRMED and item.status == rc.STATUS_ACTIVE:
        return "active"
    if item.decision is None and not item.stale_candidate:
        return "candidate"
    if _seen_in_latest(item, history_end):
        return "seen"
    if item.decision is None:
        return "historical"
    if item.status in (rc.STATUS_STALE, rc.STATUS_ENDED):
        return "not_current"
    return None


def _badges(item: rc.Item, status_label: Optional[str] = None) -> List:
    label = status_label or STATUS_LABELS[item.status]
    badges = [html.Span(label, className="recurring-badge")]
    if item.edited:
        badges.append(html.Span("Edited", className="recurring-badge"))
    if item.amount_review:
        badges.append(html.Span("Amount review", className="recurring-badge warn"))
    if item.conflict:
        badges.append(html.Span("Conflict", className="recurring-badge warn"))
    return badges


def _edit_form(item: rc.Item, today: date) -> html.Details:
    due = rc.display_next_due(item, today)
    save_label = "Confirm with changes" if item.decision is None else "Save changes"
    return html.Details(
        [
            html.Summary(f"Edit {item.name}"),
            html.Div(
                [
                    html.Label(
                        [
                            "Name",
                            dcc.Input(
                                id={
                                    "type": FIELD_TYPE,
                                    "item": item.id,
                                    "field": "name",
                                },
                                value=item.name,
                                type="text",
                                maxLength=rc.MAX_NAME_LENGTH,
                            ),
                        ]
                    ),
                    html.Label(
                        [
                            "Amount (£)",
                            dcc.Input(
                                id={
                                    "type": FIELD_TYPE,
                                    "item": item.id,
                                    "field": "amount",
                                },
                                value=str(item.amount),
                                type="text",
                                inputMode="decimal",
                            ),
                        ]
                    ),
                    html.Label(
                        [
                            "Cadence",
                            dcc.Dropdown(
                                id={
                                    "type": FIELD_TYPE,
                                    "item": item.id,
                                    "field": "cadence",
                                },
                                options=[
                                    {"label": rc.CADENCE_LABELS[c], "value": c}
                                    for c in rc.CADENCES
                                ],
                                value=item.cadence,
                                clearable=False,
                                searchable=False,
                            ),
                        ]
                    ),
                    html.Label(
                        [
                            "Next due",
                            dcc.Input(
                                id={
                                    "type": FIELD_TYPE,
                                    "item": item.id,
                                    "field": "next_due",
                                },
                                value=due.isoformat(),
                                type="date",
                            ),
                        ]
                    ),
                ],
                className="recurring-form",
            ),
            html.Div(
                _button(save_label, item.id, "save", primary=True),
                className="recurring-actions",
            ),
        ]
    )


def _actions(item: rc.Item) -> List:
    buttons = []
    if item.decision is None:
        buttons.append(_button("Confirm", item.id, "confirm", primary=True))
        buttons.append(_button("Not recurring", item.id, "not_recurring"))
    elif item.decision == rc.DECISION_ENDED:
        buttons.append(_button("Reactivate", item.id, "reactivate", primary=True))
        buttons.append(_button("Not recurring", item.id, "not_recurring"))
    else:
        buttons.append(_button("End", item.id, "end"))
        buttons.append(_button("Not recurring", item.id, "not_recurring"))
    if item.edited:
        buttons.append(_button("Remove edits", item.id, "reset"))
    return buttons


def _review_notes(item: rc.Item) -> List:
    notes = []
    if item.conflict and item.detected_amount is not None:
        notes.append(
            html.P(
                f"Detected {rc.format_money(item.detected_amount)}, override {rc.format_money(item.amount)}. "
                "Choose which to keep.",
                className="recurring-note",
            )
        )
        notes.append(
            html.Div(
                [
                    _button(
                        f"Keep override {rc.format_money(item.amount)}",
                        item.id,
                        "keep_override",
                    ),
                    _button(
                        f"Use detected {rc.format_money(item.detected_amount)}",
                        item.id,
                        "use_detected",
                    ),
                ],
                className="recurring-actions",
            )
        )
    if item.amount_review and item.detected_amount is not None:
        notes.append(
            html.P(
                f"Detected amount changed to {rc.format_money(item.detected_amount)}. "
                f"Confirm it before it is used; still using {rc.format_money(item.amount)}.",
                className="recurring-note",
            )
        )
        notes.append(
            html.Div(
                [
                    _button(
                        f"Use new amount {rc.format_money(item.detected_amount)}",
                        item.id,
                        "accept_amount",
                        primary=True,
                    )
                ],
                className="recurring-actions",
            )
        )
    if item.decision is None and item.stale_candidate:
        notes.append(
            html.P(
                "Last seen long ago. Check before confirming.",
                className="recurring-note",
            )
        )
    if item.variable_amount:
        notes.append(
            html.P(
                "Amount varies between payments. Amount changes are not tracked for this item.",
                className="recurring-note",
            )
        )
    return notes


def _row(item: rc.Item, today: date, status_label: Optional[str] = None):
    """Compact summary row. Edit controls sit behind a native <details>."""
    due_text = item.next_due.isoformat() if item.next_due else "Not projected"
    last_seen = (
        item.last_seen.isoformat() if item.last_seen else "Not in current history"
    )
    summary = (
        f"{rc.format_money(item.amount)} {rc.CADENCE_LABELS[item.cadence].lower()}"
        f" · {rc.format_money(item.monthly)} a month"
        f" · Next due: {due_text}"
        f" · Last seen: {last_seen}"
        f" · Occurrences: {item.occurrences}"
    )
    return html.Article(
        [
            html.H4(item.name, id=f"recurring-name-{item.id}"),
            html.Div(_badges(item, status_label), className="recurring-badges"),
            html.P(summary, className="recurring-summary-line"),
            *_review_notes(item),
            html.Div(_actions(item), className="recurring-actions"),
            _edit_form(item, today),
        ],
        className="recurring-card recurring-row",
        **{"aria-labelledby": f"recurring-name-{item.id}"},
    )


def _rows(
    items: List[rc.Item],
    today: date,
    empty: str,
    status_label: Optional[str] = None,
) -> List:
    if not items:
        return [html.P(empty, className="recurring-empty")] if empty else []
    return [
        html.Div(
            [_row(i, today, status_label) for i in items], className="recurring-list"
        )
    ]


def _monthly_total(items: List[rc.Item]) -> Decimal:
    return sum((i.monthly for i in items), Decimal("0"))


def _summary(items: List[rc.Item]) -> html.Div:
    """Monthly totals from active confirmed items only. No total is shown as £0."""
    forecast = rc.forecast_items(items)

    def block(title: str, kind: str):
        of_kind = [i for i in forecast if i.kind == kind]
        value = (
            f"{rc.format_money(_monthly_total(of_kind))} a month"
            if of_kind
            else "None confirmed as active yet"
        )
        return html.Div(
            [html.H3(title), html.P(value)],
            className="recurring-total",
        )

    return html.Div(
        [
            block("Active monthly bills", rc.KIND_BILL),
            block("Active monthly income", rc.KIND_INCOME),
        ],
        className="recurring-summary",
    )


def _import_notice(warnings: Tuple[str, ...]):
    """One plain-language notice; raw reconciler messages stay in a collapsed detail."""
    if not warnings:
        return None
    return html.Div(
        [
            html.P(
                "Some imported transactions could not be fully checked, so these "
                "recurring results may be incomplete.",
                className="recurring-notice",
            ),
            html.Details(
                [
                    html.Summary("Technical details"),
                    html.Ul([html.Li(w) for w in warnings]),
                ]
            ),
        ]
    )


def _freshness(view: View, today: date):
    """Separate the last imported transaction date from today's date."""
    if view.history_end is None:
        return None
    notes = [
        html.P(
            f"Latest imported transaction: {view.history_end.isoformat()}. "
            f"Today: {today.isoformat()}.",
            className="recurring-note",
        )
    ]
    gap = (today - view.history_end).days
    if gap > rc.STALE_GRACE_DAYS + rc.NOMINAL_PERIOD_DAYS["monthly"]:
        notes.append(
            html.P(
                "No transactions have been imported since then. Items may have ended "
                "or be missing from the history, so they are not assumed to be active.",
                className="recurring-note",
            )
        )
    return html.Div(notes)


def _by_kind(items: List[rc.Item], kind_items: List[rc.Item]):
    """Yield (kind, items-of-kind) only for kinds that have something to show."""
    for kind in (rc.KIND_BILL, rc.KIND_INCOME):
        of_kind = [i for i in kind_items if i.kind == kind]
        if of_kind:
            yield kind, of_kind


def _active_section(items: List[rc.Item], today: date, history_end: Optional[date]):
    """Confirmed, currently active items. One empty line, not one per kind."""
    active = [i for i in items if _bucket(i, history_end) == "active"]
    children: List = [html.H2("Active")]
    if not active:
        children.append(
            html.P("Nothing is confirmed as active yet.", className="recurring-empty")
        )
    for kind, of_kind in _by_kind(items, active):
        children.append(html.H3(KIND_HEADINGS[kind]))
        children.extend(_rows(of_kind, today, ""))
    not_current = [i for i in items if _bucket(i, history_end) == "not_current"]
    if not_current:
        children.append(html.H3("Confirmed but not current"))
        children.append(
            html.P(
                "Not projected: the last imported payment is too old, or the item has ended.",
                className="recurring-note",
            )
        )
        children.extend(_rows(not_current, today, ""))
    return html.Section(children, **{"aria-label": "Active items"})


def _seen_section(items: List[rc.Item], today: date, history_end: Optional[date]):
    """Items seen in the latest statements. Status unknown; no due date or forecast."""
    seen = [i for i in items if _bucket(i, history_end) == "seen"]
    if not seen or history_end is None:
        return None
    children: List = [
        html.H2("Seen in latest statements"),
        html.P(
            f"Seen recently, before the latest imported transaction ({history_end.isoformat()}). "
            "Whether it is still running is unknown, so no next payment is shown "
            "and nothing feeds forecasts.",
            className="recurring-note",
        ),
    ]
    for kind, of_kind in _by_kind(items, seen):
        children.append(html.H3(KIND_HEADINGS[kind]))
        children.extend(_rows(of_kind, today, "", status_label=SEEN_STATUS_LABEL))
    return html.Section(children, **{"aria-label": "Seen in latest statements"})


def _review_section(items: List[rc.Item], today: date, history_end: Optional[date]):
    """Recent candidates to review; older candidates are collapsed as Historical."""
    children: List = [html.H2("Candidates to review")]
    children.append(
        html.P(
            "Candidates do not feed forecasts until you confirm them.",
            className="recurring-note",
        )
    )
    candidates = [i for i in items if _bucket(i, history_end) == "candidate"]
    if candidates:
        for kind, of_kind in _by_kind(items, candidates):
            children.append(html.H3(KIND_HEADINGS[kind]))
            children.extend(_rows(of_kind, today, ""))
    else:
        children.append(
            html.P(
                "No recent candidates. Items seen at least three times at a steady interval appear here.",
                className="recurring-empty",
            )
        )
    historical = [i for i in items if _bucket(i, history_end) == "historical"]
    if historical:
        children.append(
            html.Details(
                [
                    html.Summary(f"Historical ({len(historical)})"),
                    html.P(
                        "Last seen long ago. Not projected; check before confirming.",
                        className="recurring-note",
                    ),
                    *_rows(historical, today, ""),
                ],
                className="recurring-historical",
            )
        )
    return html.Section(children, **{"aria-label": "Candidates to review"})


def render_body(view: View, today: date) -> List:
    """Body content: active, then seen in latest statements, then candidates, then Historical."""
    children: List = []
    if view.error:
        children.append(
            html.P(view.error, role="alert", className="recurring-status error")
        )
    if view.history_end is None and not view.error:
        children.append(
            html.P("No transactions imported yet.", className="recurring-note")
        )
    notice = _import_notice(view.warnings)
    if notice is not None:
        children.append(notice)
    fresh = _freshness(view, today)
    if fresh is not None:
        children.append(fresh)
    children.append(_summary(view.items))
    children.append(_active_section(view.items, today, view.history_end))
    seen = _seen_section(view.items, today, view.history_end)
    if seen is not None:
        children.append(seen)
    children.append(_review_section(view.items, today, view.history_end))
    return children


def _status(message: str, error: bool = False):
    return html.P(
        message,
        className="recurring-status " + ("error" if error else "ok"),
        role="status",
        **{"aria-live": "polite"},
    )


def _page_style():
    """Page-only CSS. Dash has no ``html.Style``, so raw HTML goes through Markdown."""
    return dcc.Markdown(
        f"<style>{PAGE_CSS}</style>", dangerously_allow_html=True, id="recurring-style"
    )


def _layout_for(dashboard, store: rc.RecurringStore, today: date):
    view = load_view(dashboard, store, today)
    return html.Div(
        [
            _page_style(),
            html.H1(PAGE_TITLE),
            html.P(
                "Detected items start as candidates. Confirm, edit or end them. "
                "Changes here never alter your transactions.",
                className="recurring-note",
            ),
            html.Div(id=STATUS_ID, role="status", **{"aria-live": "polite"}),
            html.Div(render_body(view, today), id=BODY_ID),
        ],
        className="recurring-page",
    )


# ---------------------------------------------------------------------------
# Page descriptor and binding
# ---------------------------------------------------------------------------


def _unbound_layout():
    return html.Div(
        [
            html.H1(PAGE_TITLE),
            html.P("This page is not connected to a dashboard yet."),
        ],
        className="recurring-page",
    )


PAGE = PageSpec(
    id=PAGE_ID,
    title="Recurring",
    path=PAGE_PATH,
    layout_fn=_unbound_layout,
    register_callbacks_fn=None,
    nav_order=30,
)


def default_store_path() -> Path:
    return (
        Path(config.get("data.categorized", "./data/categorized")) / rc.STORE_FILENAME
    )


def bind_dashboard(
    dashboard,
    *,
    store_path: Optional[Path | str] = None,
    clock: Optional[Callable[[], date]] = None,
) -> PageSpec:
    """Return the page descriptor bound to ``dashboard``, its store and its clock."""
    store = rc.RecurringStore(
        store_path if store_path is not None else default_store_path()
    )
    now: Callable[[], date] = clock or date.today

    def layout_fn():
        return _layout_for(dashboard, store, now())

    def register_callbacks(app) -> None:
        _register(app, dashboard, store, now)

    return PageSpec(
        id=PAGE_ID,
        title="Recurring",
        path=PAGE_PATH,
        layout_fn=layout_fn,
        register_callbacks_fn=register_callbacks,
        nav_order=PAGE.nav_order,
    )


def _register(
    app, dashboard, store: rc.RecurringStore, now: Callable[[], date]
) -> None:
    @app.callback(
        Output(BODY_ID, "children"),
        Output(STATUS_ID, "children"),
        Input({"type": ACTION_TYPE, "item": ALL, "action": ALL}, "n_clicks"),
        State({"type": FIELD_TYPE, "item": ALL, "field": ALL}, "value"),
        prevent_initial_call=True,
    )
    def _on_action(_clicks, _field_values):
        ctx = callback_context
        triggered = ctx.triggered_id
        if not isinstance(triggered, dict):
            raise PreventUpdate
        # Only a real click counts: newly mounted buttons fire with n_clicks 0 or None.
        click_entries = ctx.args_grouping[0] if ctx.args_grouping else []
        if not any(e["id"] == triggered and e.get("value") for e in click_entries):
            raise PreventUpdate
        fields: Dict[Tuple[str, str], str] = {}
        # args_grouping[1] is the ALL-pattern State list: one {id, value} per field.
        state_entries = ctx.args_grouping[1] if len(ctx.args_grouping) > 1 else []
        for entry in state_entries:
            key = entry["id"]
            fields[(key["item"], key["field"])] = entry["value"]
        item_fields = {
            name: fields.get((triggered["item"], name), "") or "" for name in FIELDS
        }
        today = now()
        result = handle_action(
            dashboard, store, today, triggered["item"], triggered["action"], item_fields
        )
        status = _status(result.message, error=result.error)
        if not result.refresh:
            return no_update, status
        view = load_view(dashboard, store, today)
        return render_body(view, today), status
