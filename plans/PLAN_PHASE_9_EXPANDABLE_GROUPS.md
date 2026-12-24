# Phase 9: Review Tab - Expandable Grouped Transactions

## Goal
Add a collapsible/expandable view to each transaction group in the Review tab, allowing users to:
1. See all individual transactions in a group
2. Exclude specific transactions from bulk categorization

## Files Affected

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY (update `create_review_other_tab` method) |

## Implementation Steps

### Task 9.1: Add Collapse component for each group

Modify `create_review_other_tab()` to include an expand/collapse button and detail rows for each transaction in a group. The summary row remains visible and detail rows are hidden by default. Each detail row includes a checkbox to include/exclude that transaction.

Key implementation notes:
- Use `dbc.Button` as a small toggle (▶/▼) with an `id` of pattern `{'type': 'expand-btn', 'index': idx}`.
- Create detail rows with ids `{'type': 'txn-detail-row', 'group': idx, 'txn': txn_idx}` and initial style `{'display': 'none'}`.

### Task 9.2: Add callback to toggle expansion

Add a callback in `setup_review_callbacks()` that listens for clicks on `expand-btn` and toggles display style for `txn-detail-row` entries in the same group. Use pattern-matching callbacks for dynamic ids.

### Task 9.3: Modify apply logic to respect exclusions

Update `_apply_categorization()` to accept an optional list of excluded transaction indices (those unchecked) and skip them when applying the category.

### Task 9.4: Update apply callback to pass exclusions

Collect checkbox values from the expanded detail rows and pass excluded indices to `_apply_categorization()`.

## Verification Checklist

- [ ] Each transaction group has an expand/collapse button (▶/▼)
- [ ] Clicking expand shows all transactions in the group with checkboxes
- [ ] Unchecking a transaction excludes it from bulk categorization
- [ ] Apply button respects exclusions
- [ ] Collapsed state is default on page load
