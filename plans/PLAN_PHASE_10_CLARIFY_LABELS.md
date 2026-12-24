# Phase 10: Review Tab - Clarify Labels

## Goal
Make the Review tab UI clearer by:
1. Relabeling "Uncategorized → Unknown" to "Current: Uncategorized"
2. Making suggestions more prominent
3. Improving the visual hierarchy

## Files Affected

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY (update `create_review_other_tab` display logic) |

## Implementation Steps

### Task 10.1: Update current category display

Replace the inline text like `"Uncategorized → Unknown"` with a small label `Current:` and a badge showing the current category. This removes ambiguity between current state and suggestion.

### Task 10.2: Make suggestions more prominent

Render suggestions as a `Suggested:` label plus a green badge. If no suggestion exists, show muted italic `No suggestion`.

### Task 10.3: Add column header clarification

Update the table header for the column that contains current and suggested categories to include a small sublabel `(Current / Suggested)`.

## Verification Checklist

- [ ] "Uncategorized → Unknown" no longer appears
- [ ] Current category shows as "Current: [badge]"
- [ ] Suggestions show as "Suggested: [green badge]" when available
- [ ] "No suggestion" appears in muted italic when no match found
- [ ] Column header is clarified
