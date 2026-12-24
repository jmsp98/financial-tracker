# Phase 4: Eliminate JSON Round-Trip

## Objective

Currently `auto_process_bank_statements()`:
1. Categorizes transactions → in memory
2. Writes to `all_categorized_transactions.json` 
3. Returns `True`

Then `load_data()`:
4. Reads the same JSON file back
5. Parses ISO date strings to datetime objects

This serialize → write → read → deserialize → date-parse cycle is wasteful.
We'll return the data directly while still writing the cache file.

**Time saved:** 0.5-1 second

## Files Modified

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY - change return type and handling |

---

## Task 4.1: Modify `auto_process_bank_statements()` Return Values

### Early return on cache hit (around line 143):

Find:
```python
                        print(f"\n📄 Using cached data ({txn_count} transactions from {len(current_pdfs)} PDFs).")
                        print(f"   Use --reprocess to re-extract from PDFs.\n")
                        return True
```

Replace `return True` with:
```python
                        print(f"\n📄 Using cached data ({txn_count} transactions from {len(current_pdfs)} PDFs).")
                        print(f"   Use --reprocess to re-extract from PDFs.\n")
                        return None
```

### Failure return (around line 209):

Find:
```python
            if not all_transactions:
                logger.warning("No transactions extracted from PDF files")
                return False
```

Replace `return False` with:
```python
            if not all_transactions:
                logger.warning("No transactions extracted from PDF files")
                return None
```

### Success return at the end (around line 250-253):

Find:
```python
            # Step 3: Categorize transactions using Rule-based categorizer
            categorizer = RuleCategorizer()
            categorized_transactions = categorizer.categorize_transactions(all_transactions)
            
            # Step 4: Save categorized transactions
            categorized_file = os.path.join(categorized_path, 'all_categorized_transactions.json')
            with open(categorized_file, 'w') as f:
                json.dump(categorized_transactions, f, indent=2, default=str)
            
            logger.info(f"Auto-processing complete! Categorized {len(categorized_transactions)} transactions")
            ...
            return True
```

Replace the final `return True` with:
```python
            logger.info(f"Auto-processing complete! Categorized {len(categorized_transactions)} transactions")
            
            # Step 5: Write cache metadata
            self._write_cache_meta(pdf_files)
            
            # Return categorized data directly (avoid re-reading from JSON)
            return categorized_transactions
```

### Exception return (end of except block):

Find:
```python
        except Exception as e:
            logger.error(f"Auto-processing failed: {e}")
            return False
```

Replace `return False` with:
```python
        except Exception as e:
            logger.error(f"Auto-processing failed: {e}")
            return None
```

---

## Task 4.2: Modify `load_data()` to Use Returned Data

Find the `load_data()` method (starts around line 261) and replace the entire method with:

```python
    def load_data(self):
        """Load categorized transaction data and detect currency. Auto-process if needed."""
        categorized_path = config.get('data.categorized', './data/categorized')
        
        # First, try auto-processing any new bank statements
        # Returns: List[Dict] if processing occurred, None if using cache or failed
        processing_result = self.auto_process_bank_statements()
        
        # If we got data directly from processing, use it (skip JSON read)
        if processing_result is not None and isinstance(processing_result, list) and len(processing_result) > 0:
            logger.info(f"Using {len(processing_result)} transactions from processing (no JSON re-read)")
            data = processing_result
        else:
            # Load from cache file
            if processing_result is None:
                # Check if stale cached data exists
                target_file = os.path.join(categorized_path, 'all_categorized_transactions.json')
                if not os.path.exists(target_file):
                    print("⚠️  No cached data available. Dashboard will be empty.")
                    self.categorized_data = []
                    self.currency_symbol = '£'
                    self.currency_code = 'GBP'
                    return
            
            # Look for the most recent categorized data file
            try:
                files = [f for f in os.listdir(categorized_path) if f.endswith('.json')]
                if files:
                    if 'all_categorized_transactions.json' in files:
                        file_path = os.path.join(categorized_path, 'all_categorized_transactions.json')
                    else:
                        latest_file = max(files, key=lambda f: os.path.getctime(os.path.join(categorized_path, f)))
                        file_path = os.path.join(categorized_path, latest_file)
                    
                    with open(file_path, 'r') as f:
                        data = json.load(f)
                else:
                    logger.warning("No categorized data files found")
                    self.categorized_data = []
                    self.currency_symbol = '£'
                    self.currency_code = 'GBP'
                    return
                    
            except Exception as e:
                logger.error(f"Error loading categorized data: {e}")
                self.categorized_data = []
                self.currency_symbol = '£'
                self.currency_code = 'GBP'
                return
        
        # Handle both old format (list) and new format (dict with metadata)
        if isinstance(data, dict) and 'transactions' in data:
            transactions = data['transactions']
            if 'currency' in data:
                currency_info = data['currency']
                self.currency_symbol = currency_info.get('symbol', '£')
                self.currency_code = currency_info.get('iso_code', 'GBP')
                logger.info(f"Loaded currency: {self.currency_symbol} ({self.currency_code})")
        else:
            transactions = data
            self.currency_symbol = '£'
            self.currency_code = 'GBP'
        
        # Parse date strings to datetime objects if needed
        for txn in transactions:
            if isinstance(txn['date'], str):
                try:
                    txn['date'] = datetime.fromisoformat(txn['date'].replace('Z', '+00:00'))
                except ValueError:
                    try:
                        txn['date'] = datetime.strptime(txn['date'], '%Y-%m-%d')
                    except ValueError:
                        logger.warning(f"Could not parse date: {txn['date']}")
        
        self.categorized_data = transactions
        
        if self.categorized_data:
            logger.info(f"Loaded {len(self.categorized_data)} transactions")
```

---

## Summary of Changes

| Location | Before | After |
|----------|--------|-------|
| `auto_process_bank_statements()` return on cache hit | `return True` | `return None` |
| `auto_process_bank_statements()` return on success | `return True` | `return categorized_transactions` |
| `auto_process_bank_statements()` return on failure | `return False` | `return None` |
| `load_data()` | Always reads JSON | Uses returned list if available |

---

## Verification

```bash
cd "$(git rev-parse --show-toplevel)"
time python scripts/run_dashboard.py --reprocess
```

The total time should be ~0.5-1s faster due to avoiding the JSON round-trip.

---

## Verification Checklist

- [ ] `auto_process_bank_statements()` returns `List[Dict]` on success
- [ ] `auto_process_bank_statements()` returns `None` on cache hit or failure
- [ ] `load_data()` checks `isinstance(processing_result, list)`
- [ ] `load_data()` uses returned data directly when available
- [ ] `load_data()` falls back to JSON file when result is `None`
- [ ] Date parsing still works correctly
- [ ] Dashboard runs without errors: `python scripts/run_dashboard.py`
- [ ] `--reprocess` works: `python scripts/run_dashboard.py --reprocess`

---

## Next Phase

Proceed to Phase 5: Dashboard Integration
