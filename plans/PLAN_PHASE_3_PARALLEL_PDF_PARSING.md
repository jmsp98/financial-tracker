# Phase 3: Parallelize PDF Parsing

## Objective

PDF parsing is CPU-bound (pdfplumber word extraction is pure Python).
Currently 24 PDFs are processed sequentially, taking 16-32 seconds total.

Using `ProcessPoolExecutor` with 4 workers can process 4 PDFs simultaneously,
reducing total time to 4-8 seconds.

**Time saved:** 12-24 seconds

## Files Modified

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY - add parallel processing with ProcessPoolExecutor |

---

## Important: ProcessPoolExecutor Requirements

`ProcessPoolExecutor` requires that the function being parallelized is:
1. Defined at **module level** (not inside a class or method)
2. Importable (can be pickled)

We need to extract the per-PDF processing logic into a standalone function.

---

## Task 3.1: Add Module-Level PDF Processing Function

Add this function at the **top of `src/dashboard.py`**, after the imports but before the `FinancialDashboard` class definition.

Find the line (around line 30-40):
```python
logger = logging.getLogger(__name__)
```

Add after it (and before the `class FinancialDashboard:` line):

```python
# =============================================================================
# Module-level function for parallel PDF processing
# =============================================================================

def _process_single_pdf(args: tuple) -> tuple:
    """
    Process a single PDF file and return transactions.
    
    This function is defined at module level to enable ProcessPoolExecutor
    (which requires picklable functions).
    
    Args:
        args: Tuple of (pdf_path, pdf_filename)
        
    Returns:
        Tuple of (pdf_filename, transactions_list, error_message_or_none)
    """
    pdf_path, pdf_filename = args
    
    try:
        # Import here to avoid circular imports and ensure clean process state
        from .parsers.parser_factory import ParserFactory
        
        parser_factory = ParserFactory()
        parser = parser_factory.create_parser(pdf_path=pdf_path)
        
        if parser is None:
            return (pdf_filename, [], "no suitable parser found")
        
        if hasattr(parser, 'parse_transactions_from_pdf'):
            transactions = parser.parse_transactions_from_pdf(pdf_path)
        else:
            # Fallback - need to extract text/tables
            from .pdf_extractor import PDFExtractor
            extractor = PDFExtractor()
            text = extractor.extract_text(pdf_path)
            tables = extractor.extract_tables(pdf_path)
            transactions = parser.parse_transactions(text, tables)
        
        return (pdf_filename, transactions, None)
        
    except Exception as e:
        return (pdf_filename, [], str(e))

```

---

## Task 3.2: Update `auto_process_bank_statements()` to Use Parallel Processing

Find the section that starts with:
```python
            print(f"\n📄 Processing {len(pdf_files)} PDF statements...")
            
            # Create extractor once outside the loop (stateless, reusable)
            extractor = PDFExtractor()
            
            for pdf_file in sorted(pdf_files):
```

Replace the entire PDF processing loop (from "print" through to just before "Summary" comment) with:

```python
            print(f"\n📄 Processing {len(pdf_files)} PDF statements...")
            
            # Prepare arguments for processing
            pdf_args = [
                (os.path.join(raw_path, pdf_file), pdf_file)
                for pdf_file in sorted(pdf_files)
            ]
            
            # Try parallel processing first, fall back to sequential if it fails
            use_parallel = True
            
            if use_parallel and len(pdf_files) > 1:
                try:
                    from concurrent.futures import ProcessPoolExecutor, as_completed
                    
                    max_workers = min(4, len(pdf_files))
                    
                    with ProcessPoolExecutor(max_workers=max_workers) as executor:
                        future_to_pdf = {
                            executor.submit(_process_single_pdf, args): args[1]
                            for args in pdf_args
                        }
                        
                        for future in as_completed(future_to_pdf):
                            pdf_filename = future_to_pdf[future]
                            try:
                                filename, transactions, error = future.result()
                                
                                if error:
                                    print(f"  ❌  {filename}: {error}")
                                    failed_pdfs.append(filename)
                                elif len(transactions) == 0:
                                    print(f"  ⚠️  {filename}: 0 transactions - SKIPPED")
                                    failed_pdfs.append(filename)
                                else:
                                    print(f"  ✅  {filename}: {len(transactions)} transactions")
                                    all_transactions.extend(transactions)
                                    
                            except Exception as e:
                                print(f"  ❌  {pdf_filename}: error - {e}")
                                failed_pdfs.append(pdf_filename)
                                logger.error(f"Error processing {pdf_filename}: {e}")
                                
                except Exception as e:
                    logger.warning(f"Parallel processing failed ({e}), falling back to sequential")
                    use_parallel = False
                    all_transactions = []
                    failed_pdfs = []
            
            # Sequential fallback
            if not use_parallel or len(pdf_files) == 1:
                for args in pdf_args:
                    pdf_path, pdf_filename = args
                    filename, transactions, error = _process_single_pdf(args)
                    
                    if error:
                        print(f"  ❌  {filename}: {error}")
                        failed_pdfs.append(filename)
                    elif len(transactions) == 0:
                        print(f"  ⚠️  {filename}: 0 transactions - SKIPPED")
                        failed_pdfs.append(filename)
                    else:
                        print(f"  ✅  {filename}: {len(transactions)} transactions")
                        all_transactions.extend(transactions)
```

---

## Verification

After making these changes, test:

```bash
cd "$(git rev-parse --show-toplevel)"

# Time the full reprocess
time python scripts/run_dashboard.py --reprocess
```

With 24 PDFs and 4 workers, you should see:
- PDFs processing messages appearing in parallel (not strictly sequential)
- Total time for PDF step reduced from ~30s to ~8-10s

---

## Verification Checklist

- [ ] Module-level function `_process_single_pdf()` added to `dashboard.py`
- [ ] Function is defined BEFORE the `FinancialDashboard` class
- [ ] `auto_process_bank_statements()` uses `ProcessPoolExecutor`
- [ ] Sequential fallback works if parallel fails
- [ ] Dashboard runs without errors: `python scripts/run_dashboard.py`
- [ ] `--reprocess` works and is faster: `time python scripts/run_dashboard.py --reprocess`

---

## Troubleshooting

### Error: "Can't pickle local object"
The `_process_single_pdf` function must be at module level, not inside a class or method.

### Error: "BrokenProcessPool"  
Some IDE debuggers interfere with multiprocessing. Try running from terminal directly.

### Results out of order
This is expected with parallel processing. Transactions are collected as futures complete,
which may not match the original PDF order. They're sorted by date later anyway.

---

## Next Phase

Proceed to Phase 4: Eliminate JSON Round-Trip
