# Phase 6: Cleanup and Finalization

## Objective

Remove all ML-related dead code and data files:
1. Delete old training scripts that created synthetic data
2. Delete trained model pickle file
3. Delete synthetic training data
4. Remove stale comments and imports
5. Run full test suite to ensure no regressions

## Files Modified / Deleted

| File | Action |
|------|--------|
| `scripts/train_ml_model.py` | DELETE |
| `scripts/create_training_data.py` | DELETE |
| `scripts/demo_pure_ml.py` | DELETE |
| `src/pure_ml_categorizer.py` | DELETE |
| `training_data/comprehensive_training_data.json` | DELETE |
| `data/models/pure_ml_categorizer.pkl` | DELETE |

**PRESERVE (do not delete):**
- `training_data/user_manual_categorizations.json` - Real user corrections
- `data/categorized/user_feedback.json` - Review tab corrections

---

## Task 6.1: Verify User Data Before Deletion

Before deleting anything, verify that user corrections are properly saved.

Run:
```bash
cd "$(git rev-parse --show-toplevel)"

# Check user manual categorizations exist and have content
wc -l training_data/user_manual_categorizations.json
head -20 training_data/user_manual_categorizations.json

# Check user feedback exists and has content
wc -l data/categorized/user_feedback.json
head -20 data/categorized/user_feedback.json
```

Expected output:
- Both files should exist and have content (more than just `{}` or `[]`)
- If either file is missing or empty, STOP and do NOT proceed with deletion

---

## Task 6.2: Delete Synthetic Training Data

Delete the synthetic training dataset:

```bash
rm -f training_data/comprehensive_training_data.json
```

Verify deletion:
```bash
ls training_data/
```

Expected output: Should NOT show `comprehensive_training_data.json`

---

## Task 6.3: Delete Trained Model File

Delete the old trained ML model:

```bash
rm -f data/models/pure_ml_categorizer.pkl
```

Verify deletion:
```bash
ls data/models/
```

Expected output: Should NOT show `pure_ml_categorizer.pkl`

---

## Task 6.4: Delete Training Scripts

Delete all scripts related to ML model training:

```bash
rm -f scripts/train_ml_model.py
rm -f scripts/create_training_data.py
rm -f scripts/demo_pure_ml.py
```

Verify deletion:
```bash
ls scripts/*.py | grep -E "(train|demo|create)" || echo "All ML scripts deleted"
```

Expected output: Should print "All ML scripts deleted" (nothing matching those patterns)

---

## Task 6.5: Delete Old Categorizer Implementation

Delete the old ML-based categorizer:

```bash
rm -f src/pure_ml_categorizer.py
```

Verify deletion:
```bash
ls src/pure_ml_categorizer.py 2>/dev/null && echo "File still exists" || echo "File deleted successfully"
```

Expected output: "File deleted successfully"

---

## Task 6.6: Search for Any Remaining ML Imports

Search for any remaining imports of the old ML categorizer that might have been missed:

```bash
cd "$(git rev-parse --show-toplevel)"
grep -r "from.*pure_ml_categorizer import\|import.*pure_ml_categorizer" --include="*.py" src/ scripts/ || echo "No remaining imports found"
```

Expected output: "No remaining imports found"

If there are any matches:
1. Record the files listed
2. Go to those files
3. Remove the import line
4. Re-run the grep to confirm removal

---

## Task 6.7: Search for References to Deleted Files

Check for any imports or references to deleted scripts:

```bash
cd "$(git rev-parse --show-toplevel)"
grep -r "train_ml_model\|create_training_data\|demo_pure_ml" --include="*.py" . || echo "No references found"
```

Expected output: "No references found"

If there are any matches:
1. Record the files and line numbers
2. Remove the references
3. Re-run the grep to confirm removal

---

## Task 6.8: Verify No Import Errors

Run the dashboard to ensure no import errors from deleted files:

```bash
cd "$(git rev-parse --show-toplevel)"
python -c "from src.dashboard import Dashboard; print('✅ Dashboard imports successfully')"
```

Expected output: `✅ Dashboard imports successfully`

If you get an ImportError, there's still a reference to deleted code that needs to be removed.

---

## Task 6.9: Run Test Suite

Run the full test suite to ensure no regressions from the removal of ML code:

```bash
cd "$(git rev-parse --show-toplevel)"
python -m pytest tests/ -v --tb=short
```

Expected outcome:
- All existing tests should pass
- If any tests reference the old ML categorizer or deleted scripts, they should be skipped or removed

If tests fail:
1. Review the error messages
2. Check if the test is testing old ML functionality that's no longer relevant
3. Update or remove the test as appropriate
4. Re-run until all tests pass

---

## Task 6.10: Clean Git Tracking

Remove deleted files from git tracking:

```bash
cd "$(git rev-parse --show-toplevel)"
git add -A
git status
```

This will show the deleted files ready to be committed.

---

## Verification Checklist

- [ ] User data files verified as non-empty before deletion
- [ ] `comprehensive_training_data.json` deleted
- [ ] `pure_ml_categorizer.pkl` deleted
- [ ] `train_ml_model.py` deleted
- [ ] `create_training_data.py` deleted
- [ ] `demo_pure_ml.py` deleted
- [ ] `pure_ml_categorizer.py` deleted
- [ ] No remaining imports of `pure_ml_categorizer`
- [ ] No remaining references to deleted scripts
- [ ] Dashboard imports without errors
- [ ] All tests pass
- [ ] Git status shows only the expected deletions

---

## Performance Summary

After all 6 phases are complete, you should see:

| Metric | Before | After | Improvement |
|--------|--------|-------|-------------|
| `--reprocess` time | 45-100s | 5-10s | 80-90% faster |
| Per-transaction inference | 15-40s | <0.1s | Eliminates ML loop |
| PDF opens per file | 2x | 1x | 50% fewer opens |
| PDF parsing | Sequential | Parallel | 3-4x faster (with 8 CPUs) |
| JSON round-trip | Yes | No | 0.5-1s saved |
| Code maintainability | Low | High | Rules > ML black box |
| User corrections | ML retraining | Automatic | Immediate application |

---

## Next Steps

After Phase 6 is complete:

1. **Run final integration test:**
   ```bash
   python scripts/run_dashboard.py --reprocess --sample 5
   ```
   Time the execution and verify it's in the 5-10s range.

2. **Run dashboard with Review tab:**
   - Load the dashboard
   - Verify all transactions are categorized
   - Test applying corrections
   - Verify corrections are saved and applied on next `--reprocess`

3. **Create commit and push:**
   ```bash
   git add -A
   git commit -m "perf: complete 6-phase optimization (45-100s → 5-10s)"
   git push origin feature/perf-and-rules
   ```

4. **Create pull request** with:
   - Summary of all 6 phases
   - Performance metrics (before/after)
   - Testing notes
   - Link to phase plans in `plans/` directory

---

## Rollback Plan

If issues arise after Phase 6:

1. The old `pure_ml_categorizer.py` can be restored from git history
2. The old pickle file can be regenerated by:
   ```bash
   git checkout HEAD~1 scripts/train_ml_model.py
   python scripts/train_ml_model.py
   ```
3. User corrections are preserved in `training_data/user_manual_categorizations.json`

However, once Phase 6 is committed, the changes are expected to be permanent as the rule-based system is superior.
