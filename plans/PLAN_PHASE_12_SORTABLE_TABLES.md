# Phase 12: Sortable Tables

## Goal
Convert all tables in the dashboard from static `html.Table` to interactive `dash_table.DataTable` with sort-on-click functionality.

## Files Affected

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY (multiple table creation methods) |

## Tables to Convert

| Table | Method | Lines |
|-------|--------|-------|
| Transactions table | `create_transactions_table()` | 1782-1929 |
| Review Other table | `create_review_other_tab()` | 2487-2499 |
| Recurring payments table | `_create_recurring_payments_section()` | 3027-3082 |
| Income recurring table | `_create_recurring_payments_section()` | 3102-3139 |

## Implementation Steps

### Task 12.1: Convert Transactions table

Replace the `html.Table` returned by `create_transactions_table()` with a `dash_table.DataTable` that has `sort_action='native'`, `sort_mode='multi'`, pagination (`page_size=50`), and styling.

### Task 12.2: Convert Recurring Payments table

Convert recurring payments table similarly. Ensure numeric columns are treated as numeric for proper sorting.

### Task 12.3: Handle Review Other table (special case)

The Review Other table contains interactive elements (dropdowns, buttons). For now:
- Keep it as `html.Table` to preserve complex interactive widgets
- Consider a later migration to DataTable with embedded components

### Task 12.4: Add dash_table import

Add `from dash import dash_table` to `src/dashboard.py`.

## Verification Checklist

- [ ] Transactions table is sortable by column headers
- [ ] Recurring payments table is sortable by all numeric and date columns
- [ ] Amount columns show currency formatting
- [ ] Negative amounts are red, positive green
- [ ] Pagination works (50 rows/page)
- [ ] Review Other table remains interactive (no conversion yet)
