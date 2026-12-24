# Phase 2: Eliminate Redundant PDF Opens

## Objective

Each PDF is currently opened by pdfplumber **twice**:
1. `PDFExtractor.extract_text()` - just for bank detection (6 regex matches)
2. `parser.parse_transactions_from_pdf()` - actual word extraction

The first open is wasteful. We'll detect the bank type from the word extraction pass instead.

**Time saved:** 8-16 seconds (across 24 PDFs)

## Files Modified

| File | Action |
|------|--------|
| `src/dashboard.py` | MODIFY - remove extract_text call, move extractor outside loop |
| `src/parsers/parser_factory.py` | MODIFY - add detect_bank_from_path method |

---

## Current Problem (dashboard.py lines 167-199)

```python
for pdf_file in sorted(pdf_files):
    pdf_path = os.path.join(raw_path, pdf_file)
    
    try:
        # Get appropriate parser first
        extractor = PDFExtractor()                    # <-- Created INSIDE loop (minor)
        text = extractor.extract_text(pdf_path)       # <-- Opens PDF #1 (WASTEFUL)
        parser = parser_factory.create_parser(text)   # <-- Just does regex on text
        
        if parser:
            # Check if parser has direct PDF parsing method
            if hasattr(parser, 'parse_transactions_from_pdf'):
                transactions = parser.parse_transactions_from_pdf(pdf_path)  # <-- Opens PDF #2
```

The `extract_text()` call opens the PDF just to extract text for bank detection.
Then `parse_transactions_from_pdf()` opens it again for word extraction.

---

## Task 2.1: Update `src/parsers/parser_factory.py`

Add pdfplumber import and new method:

### Find line 5 in `src/parsers/parser_factory.py`:
```python
from typing import Optional, Type, Dict, Any
```

### Add after it:
```python
import pdfplumber
```

### Find this method (around line 31-55):
```python
    @classmethod
    def detect_bank(cls, text: str) -> Optional[str]:
```

### Add this new method right BEFORE it (after line 30):
```python
    @classmethod
    def detect_bank_from_pdf(cls, pdf_path: str) -> Optional[str]:
        """
        Detect which bank this statement is from by reading the first page.
        
        This avoids opening the PDF twice - once for detection and once for parsing.
        Opens the PDF, extracts text from page 1 only, then closes it.
        
        Args:
            pdf_path: Path to the PDF file
            
        Returns:
            Bank identifier string or None if not detected
        """
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if not pdf.pages:
                    return None
                # Extract text from first page only
                first_page_text = pdf.pages[0].extract_text() or ''
                return cls.detect_bank(first_page_text)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Error detecting bank from {pdf_path}: {e}")
            return None

```

### Find the `create_parser` method signature (around line 57):
```python
    @classmethod
    def create_parser(cls, text: str, bank: Optional[str] = None) -> BaseBankParser:
```

### Change it to:
```python
    @classmethod
    def create_parser(cls, text: str = None, bank: Optional[str] = None, pdf_path: Optional[str] = None) -> BaseBankParser:
```

### Find inside `create_parser` (around line 72-73):
```python
        if bank is None:
            bank = cls.detect_bank(text)
```

### Replace with:
```python
        if bank is None:
            if pdf_path:
                bank = cls.detect_bank_from_pdf(pdf_path)
            elif text:
                bank = cls.detect_bank(text)
```

---

## Task 2.2: Update `src/dashboard.py` Processing Loop

Find the section (around line 167-199) that starts with:
```python
            for pdf_file in sorted(pdf_files):
                pdf_path = os.path.join(raw_path, pdf_file)
                
                try:
                    # Get appropriate parser first
                    extractor = PDFExtractor()
                    text = extractor.extract_text(pdf_path)
                    parser = parser_factory.create_parser(text)
```

Replace with:
```python
            # Create extractor once outside the loop (stateless, reusable)
            extractor = PDFExtractor()
            
            for pdf_file in sorted(pdf_files):
                pdf_path = os.path.join(raw_path, pdf_file)
                
                try:
                    # Create parser - detects bank from PDF directly (single open)
                    parser = parser_factory.create_parser(pdf_path=pdf_path)
```

### Also update the fallback path (around line 179-181):

Find:
```python
                        else:
                            tables = extractor.extract_tables(pdf_path)
                            transactions = parser.parse_transactions(text, tables)
```

Replace with:
```python
                        else:
                            # Fallback for parsers without direct PDF method
                            text = extractor.extract_text(pdf_path)
                            tables = extractor.extract_tables(pdf_path)
                            transactions = parser.parse_transactions(text, tables)
```

---

## Complete Modified Section (lines 165-200)

Replace the entire PDF processing section with:

```python
            # Create extractor once outside the loop (stateless, reusable)
            extractor = PDFExtractor()
            
            for pdf_file in sorted(pdf_files):
                pdf_path = os.path.join(raw_path, pdf_file)
                
                try:
                    # Create parser - detects bank from PDF directly (single open)
                    parser = parser_factory.create_parser(pdf_path=pdf_path)
                    
                    if parser:
                        # Check if parser has direct PDF parsing method
                        if hasattr(parser, 'parse_transactions_from_pdf'):
                            transactions = parser.parse_transactions_from_pdf(pdf_path)
                        else:
                            # Fallback for parsers without direct PDF method
                            text = extractor.extract_text(pdf_path)
                            tables = extractor.extract_tables(pdf_path)
                            transactions = parser.parse_transactions(text, tables)
                        
                        if len(transactions) == 0:
                            print(f"  ⚠️  {pdf_file}: 0 transactions (parser: {type(parser).__name__}) - SKIPPED")
                            failed_pdfs.append(pdf_file)
                        else:
                            print(f"  ✅  {pdf_file}: {len(transactions)} transactions")
                            all_transactions.extend(transactions)
                        
                        logger.info(f"Extracted {len(transactions)} transactions from {pdf_file}")
                    else:
                        print(f"  ❌  {pdf_file}: no suitable parser found")
                        failed_pdfs.append(pdf_file)
                        logger.warning(f"No suitable parser found for {pdf_file}")
                        
                except Exception as e:
                    print(f"  ❌  {pdf_file}: error - {e}")
                    failed_pdfs.append(pdf_file)
                    logger.error(f"Error processing {pdf_file}: {e}")
                    continue
```

---

## Verification

After making these changes, test:

```bash
cd "$(git rev-parse --show-toplevel)"
time python scripts/run_dashboard.py --reprocess
```

The PDF processing step should be noticeably faster (8-16s saved).

---

## Verification Checklist

- [ ] `parser_factory.py` imports `pdfplumber`
- [ ] `parser_factory.py` has new `detect_bank_from_pdf()` method
- [ ] `parser_factory.py` `create_parser()` accepts `pdf_path` parameter
- [ ] `dashboard.py` creates `PDFExtractor()` outside the loop
- [ ] `dashboard.py` uses `create_parser(pdf_path=pdf_path)` instead of `create_parser(text)`
- [ ] `dashboard.py` only calls `extract_text()` in the fallback branch
- [ ] Dashboard runs without errors: `python scripts/run_dashboard.py`
- [ ] `--reprocess` works: `python scripts/run_dashboard.py --reprocess`

---

## Next Phase

Proceed to Phase 3: Parallelize PDF Parsing
