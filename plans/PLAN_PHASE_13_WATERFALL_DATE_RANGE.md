# Phase 13: Waterfall Date Range Controls

## Goal
1. Change default date windows per aggregation:
   - Daily: 1 month (30 days)
   - Weekly: 6 months (180 days)
   - Monthly: 2 years (730 days)
2. Add date range preset buttons ("1M", "6M", "1Y", "2Y", "All")
3. Allow custom date range selection
4. Auto-adjust opening/closing balances for selected window

## Files Affected

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY (waterfall methods and UI) |

## Implementation Steps

### Task 13.1: Add aggregation-specific window defaults

Modify `_prepare_waterfall_data()` to use `DEFAULT_WINDOWS = {'daily': 30, 'weekly': 180, 'monthly': 730}` instead of fixed 180 days.

### Task 13.2: Add date range preset buttons to UI

Add button group near existing waterfall aggregation buttons for 1M/6M/1Y/2Y/All and add `dcc.DatePickerRange` for custom ranges.

### Task 13.3: Add callback for date range presets

Add a callback that updates the `waterfall-date-range` start/end and highlights the active preset button.

### Task 13.4: Update waterfall creation to use custom date range

Allow `create_daily_waterfall_chart()` and `_prepare_waterfall_data()` to accept `custom_start` and `custom_end` and filter accordingly. Opening balance calculation must include transactions before `custom_start` to compute opening balance.

### Task 13.5: Update main waterfall callback

Update the aggregation callback to include `waterfall-date-range` inputs and pass them down.

## Verification Checklist

- [ ] Daily view defaults to 1 month
- [ ] Weekly view defaults to 6 months
- [ ] Monthly view defaults to 2 years
- [ ] Preset buttons update the chart
- [ ] Custom date picker updates chart
- [ ] Opening/closing balances adjust for selected window
- [ ] Switching aggregation resets to that aggregation's default window
