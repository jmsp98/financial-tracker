# Performance & Rule Categorizer Implementation Plans

This directory contains detailed implementation plans for improving `--reprocess` 
performance from ~45-100 seconds to ~5-10 seconds.

## Problem Statement

The current `--reprocess` pipeline has these bottlenecks:

1. **Per-transaction ML inference** (15-40s): `PureMLCategorizer.categorize_transactions()` 
   calls `predict_category()` in a Python loop, one transaction at a time
2. **Redundant PDF opens** (8-16s): Each PDF is opened twice by pdfplumber
3. **Sequential PDF parsing** (16-32s): PDFs are processed one-by-one instead of in parallel
4. **JSON round-trip** (0.5-1s): Data is written to JSON then immediately re-read

## Execution Order

Execute phases in order. Each phase is self-contained and can be tested independently.

| Phase | File | Description | Time Saved |
|-------|------|-------------|------------|
| 1 | `PLAN_PHASE_1_RULE_CATEGORIZER.md` | Replace ML with rule-based categorizer | 15-40s |
| 2 | `PLAN_PHASE_2_ELIMINATE_PDF_OPENS.md` | Remove redundant pdfplumber opens | 8-16s |
| 3 | `PLAN_PHASE_3_PARALLEL_PDF_PARSING.md` | Parallelize PDF parsing with ProcessPoolExecutor | 12-24s |
| 4 | `PLAN_PHASE_4_ELIMINATE_JSON_ROUNDTRIP.md` | Return data in-memory instead of re-reading JSON | 0.5-1s |
| 5 | `PLAN_PHASE_5_DASHBOARD_INTEGRATION.md` | Wire new categorizer into dashboard | N/A |
| 6 | `PLAN_PHASE_6_CLEANUP.md` | Delete dead ML code and files | N/A |

## Setup

Create a new branch from `main`:

```bash
git checkout main
git pull origin main
git checkout -b feature/perf-and-rules
```

## Testing After Each Phase

After completing each phase, verify the dashboard still works:

```bash
# Quick test (uses cache)
python scripts/run_dashboard.py

# Full test (reprocesses everything) - time this!
time python scripts/run_dashboard.py --reprocess
```

## Expected Final Performance

| Metric | Before | After |
|--------|--------|-------|
| `--reprocess` total time | 45-100s | 5-10s |
| Categorization | 15-40s | <0.1s |
| PDF parsing (24 PDFs) | 32-64s | 8-16s |
| JSON I/O | 1-2s | 0s |

## Category Taxonomy

The new rule-based system uses this 14-category taxonomy:

| Category | Example Subcategories |
|----------|----------------------|
| Income | Salary, Refunds, Interest |
| Housing | Rent, Council Tax |
| Supermarkets | Tesco, Sainsbury's, Aldi |
| Food & Drink | Restaurants, Cafes, Takeaways |
| Transport | TfL, Rail, Fuel, Uber |
| Shopping | Amazon, Clothing, Electronics |
| Bills & Utilities | Energy, Phone, Broadband |
| Subscriptions | Streaming, Gym, Apps |
| Entertainment | Cinema, Events |
| Health & Personal | Pharmacy, Dentist |
| Travel & Holidays | Hotels, Flights |
| Personal Transfers | Bank Transfers |
| Cash & ATM | Cash Withdrawals |
| Uncategorized | *(surfaces in Review tab)* |
