# Phase 5: Dashboard Integration

## Objective

Wire the new `RuleCategorizer` into the dashboard:
1. Replace `PureMLCategorizer` import and instantiation
2. Update Review tab to show "Uncategorized" transactions
3. Remove "Retrain ML Model" button
4. Use `RuleCategorizer.get_categories()` for category list

## Files Modified

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY - multiple changes |
| `src/user_feedback.py` | MODIFY - remove ML retraining |

---

## Task 5.1: Replace Categorizer Import

In `src/dashboard.py`, find line 154 (inside `auto_process_bank_statements()`):

```python
            from .pure_ml_categorizer import PureMLCategorizer
```

Replace with:

```python
            from .rule_categorizer import RuleCategorizer
```

---

## Task 5.2: Replace Categorizer Instantiation

In `src/dashboard.py`, find around line 232-234:

```python
            # Step 3: Categorize transactions using Pure ML
            categorizer = PureMLCategorizer()
            categorized_transactions = categorizer.categorize_transactions(all_transactions)
```

Replace with:

```python
            # Step 3: Categorize transactions using Rule-based categorizer
            categorizer = RuleCategorizer()
            categorized_transactions = categorizer.categorize_transactions(all_transactions)
```

---

## Task 5.3: Update Review Tab Filter

In `src/dashboard.py`, find around line 2205 in the `create_review_other_tab()` method:

```python
        # Filter for 'other' category transactions
        other_transactions = [t for t in filtered_data if t.get('category', '').lower() == 'other']
```

Replace with:

```python
        # Filter for 'other' or 'uncategorized' transactions
        other_transactions = [
            t for t in filtered_data 
            if t.get('category', '').lower() in ('other', 'uncategorized')
        ]
```

---

## Task 5.4: Update Category Dropdown Options

In `src/dashboard.py`, find around line 2217-2218:

```python
        # Get available categories and subcategories from config
        categories = config.get_categories()
```

Replace with:

```python
        # Get available categories and subcategories from RuleCategorizer
        from .rule_categorizer import RuleCategorizer
        categories = RuleCategorizer.get_categories()
```

---

## Task 5.5: Update Success Message

In `src/dashboard.py`, find around line 2207-2208:

```python
        if not other_transactions:
            return dbc.Alert("🎉 Great! No transactions are categorized as 'Other'. Your categorization system is working well!", color="success")
```

Replace with:

```python
        if not other_transactions:
            return dbc.Alert("🎉 Great! No uncategorized transactions! Your rules are working well.", color="success")
```

---

## Task 5.6: Remove "Retrain ML Model" Button

In `src/dashboard.py`, find around line 2474-2479:

```python
                    dbc.Button(
                        "🔄 Retrain ML Model", 
                        id='retrain-model-btn', 
                        color="warning", 
                        outline=True
                    ),
```

Remove these 6 lines entirely.

---

## Task 5.7: Update User Feedback Manager - Remove ML Import

In `src/user_feedback.py`, find line 12:

```python
from .pure_ml_categorizer import PureMLCategorizer
```

Delete this line entirely.

---

## Task 5.8: Update User Feedback Manager - Replace retrain_ml_model Method

In `src/user_feedback.py`, find the `retrain_ml_model` method (lines 116-197) and replace the entire method with:

```python
    def retrain_ml_model(self) -> Dict[str, Any]:
        """
        Placeholder for backwards compatibility.
        
        With the rule-based categorizer, retraining is not needed.
        User corrections are automatically used on next categorization.
        
        Returns:
            Dict indicating no retraining needed
        """
        logger.info("Rule-based categorizer does not require retraining.")
        return {
            'status': 'not_needed',
            'message': 'Rule-based categorizer uses corrections automatically'
        }
```

---

## Task 5.9: Update `apply_recategorizations` Success Message

In `src/dashboard.py`, find around line 2540-2558 in the `apply_recategorizations` method:

Find:
```python
            # Retrain ML model
            training_results = feedback_manager.retrain_ml_model()
            
            if 'error' in training_results:
                return dbc.Alert(f"Error retraining model: {training_results['error']}", color="danger")
            
            # Success message with training stats
            accuracy = training_results.get('test_accuracy', 0)
            return dbc.Alert([
                html.H5("✅ Changes Applied Successfully!"),
                html.P(f"Updated {len(corrections)} transactions and retrained the ML model."),
                html.P(f"New model accuracy: {accuracy:.1%}"),
```

Replace with:
```python
            # Note: Rule-based categorizer doesn't need retraining
            # User corrections are automatically loaded on next categorization
            training_results = feedback_manager.retrain_ml_model()  # No-op, returns success
            
            # Success message
            return dbc.Alert([
                html.H5("✅ Changes Applied Successfully!"),
                html.P(f"Updated {len(corrections)} transactions."),
                html.P("Corrections will be applied automatically on future categorizations."),
```

---

## Verification

```bash
cd "$(git rev-parse --show-toplevel)"
python scripts/run_dashboard.py --reprocess
```

Then in the browser:
1. Check that the Review tab shows "Uncategorized" transactions
2. Verify category dropdowns have all 14 categories
3. Verify there's no "Retrain ML Model" button
4. Test applying a correction to a transaction

---

## Verification Checklist

- [ ] `RuleCategorizer` imported instead of `PureMLCategorizer` in dashboard.py
- [ ] `RuleCategorizer()` instantiated instead of `PureMLCategorizer()`
- [ ] Review tab filters for both 'other' and 'uncategorized'
- [ ] Category dropdown uses `RuleCategorizer.get_categories()`
- [ ] "Retrain ML Model" button removed
- [ ] `user_feedback.py` no longer imports `PureMLCategorizer`
- [ ] `retrain_ml_model()` is a no-op that returns success
- [ ] Dashboard loads without errors
- [ ] User corrections can be applied in Review tab

---

## Next Phase

Proceed to Phase 6: Cleanup
