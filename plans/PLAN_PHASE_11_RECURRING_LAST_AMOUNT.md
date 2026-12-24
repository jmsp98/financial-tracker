# Phase 11: Recurring Vendors - Use Last Amount

## Goal
Change the amount displayed for recurring payments from **median** to **last amount** (if the last 2+ payments have the same amount).

## Files Affected

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY (`_detect_recurring_payments` method) |

## Implementation Steps

### Task 11.1: Create helper function for "stable last amount"

Add `_get_display_amount(self, amounts_with_dates)` to return last amount if the last 2+ are equal (within 1p), otherwise median.

### Task 11.2: Collect amounts with dates during detection

Modify `_detect_recurring_payments()` to build `amounts_with_dates = [(amount, date), ...]` for the cluster and pass to `_get_display_amount()`.

### Task 11.3: Use display_amount in entry

Include both `display_amount` (what user sees) and `median_amount` (for internal calcs) in recurring entry objects.

### Task 11.4: Update table display to use display_amount

Change UI code in `_create_recurring_payments_section()` to display `display_amount`.

## Verification Checklist

- [ ] Last stable amount is used when last 2+ payments are identical
- [ ] Varying amounts still use median for display
- [ ] Monthly/annual cost calculations continue to use median
- [ ] No regression in recurring payment detection
