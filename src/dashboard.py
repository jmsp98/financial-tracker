"""
Interactive Dash dashboard for financial data visualization.
"""

try:
    import dash
    from dash import dcc, html, Input, Output, callback, State, clientside_callback, ALL, MATCH
    import dash_bootstrap_components as dbc
    import plotly.graph_objects as go
    HAS_DASH = True
except ImportError:
    HAS_DASH = False

import json
import os
from datetime import datetime, timedelta
from typing import List, Dict, Any
import logging

from .analyzer import analyzer
from .config import config

logger = logging.getLogger(__name__)


# =============================================================================
# Module-level function for parallel PDF processing
# =============================================================================

_STATEMENT_METADATA_FILENAME = ".statement_metadata.json"
_STATEMENT_METADATA_SCHEMA_VERSION = 1


def _blank_metadata_record(pdf_filename: str, reason=None) -> dict:
    """Metadata record for a PDF whose statement metadata could not be read."""
    return {
        "source_pdf": pdf_filename,
        "account_id": None,
        "bank": None,
        "kind": None,
        "status": "unavailable",
        "reason": reason,
        "period_start": None,
        "period_end": None,
        "opening": None,
        "closing": None,
    }


def _stable_parser_account_id(parser, pdf_path: str, transactions) -> Any:
    """Parser account id, identical to the one on parsed transactions.

    Prefers the id stamped on parsed transactions. When there are none (e.g. a
    statement with zero rows), falls back to the parser's own account-info
    lookup, which derives the id the same way. Returns None if neither works.
    """
    for txn in transactions or []:
        account_id = getattr(txn, "account_id", None)
        if account_id:
            return account_id
    info_fn = getattr(parser, "_extract_account_info", None)
    if callable(info_fn):
        try:
            return (info_fn(pdf_path) or {}).get("account_id") or None
        except Exception:
            return None
    return None


def _parser_bank_and_kind(parser):
    """Return (bank, ledger_kind) for a known parser; (None, None) otherwise.

    Amex is a credit card (liability: printed amount owed is negated).
    HSBC is a bank account (asset). Unknown parsers get no kind, so their
    statements can never feed a balance.
    """
    from .parsers.amex_parser import AmexParser
    from .parsers.advanced_hsbc_parser import AdvancedHSBCParser

    if isinstance(parser, AmexParser):
        return "amex", "liability"
    if isinstance(parser, AdvancedHSBCParser):
        return "hsbc", "asset"
    return None, None


def _statement_metadata_record(
    parser, pdf_path: str, pdf_filename: str, transactions
) -> dict:
    """Extract explicit statement period and balances for one PDF.

    Never raises and never touches the transactions: any failure is recorded
    in the returned record as status 'unavailable' with a reason.
    """
    record = _blank_metadata_record(pdf_filename)
    try:
        bank, kind = _parser_bank_and_kind(parser)
        record["bank"] = bank
        record["kind"] = kind
        if kind is None:
            record["reason"] = "unknown statement account kind"
            return record

        account_id = _stable_parser_account_id(parser, pdf_path, transactions)
        record["account_id"] = account_id
        if not account_id:
            record["reason"] = "parser account id unavailable"
            return record

        from .pdf_extractor import PDFExtractor
        from .parsers.statement_metadata import extract_statement_metadata

        text = PDFExtractor().extract_text(pdf_path)
        result = extract_statement_metadata(
            text, account_id=account_id, kind=kind, bank=bank
        )
        if not result.ok or result.statement is None:
            record["reason"] = result.reason or "statement metadata not found"
            return record

        statement = result.statement
        record.update(
            status="ok",
            reason=None,
            bank=result.bank or bank,
            period_start=statement.period_start.isoformat(),
            period_end=statement.period_end.isoformat(),
            opening=str(statement.opening),
            closing=str(statement.closing),
        )
        return record
    except Exception as e:
        record["reason"] = f"metadata extraction error: {e}"
        return record


def _process_single_pdf(args: tuple) -> tuple:
    """
    Process a single PDF file and return transactions and statement metadata.

    This function is defined at module level to enable ProcessPoolExecutor
    (which requires picklable functions).

    Args:
        args: Tuple of (pdf_path, pdf_filename)

    Returns:
        Tuple of (pdf_filename, transactions_list, error_message_or_none,
        metadata_record). The metadata record is always a dict (see
        _blank_metadata_record for the shape); a metadata failure never
        empties transactions_list.
    """
    pdf_path, pdf_filename = args

    try:
        # Import here to avoid circular imports and ensure clean process state
        from .parsers.parser_factory import ParserFactory

        parser_factory = ParserFactory()
        parser = parser_factory.create_parser(pdf_path=pdf_path)

        if parser is None:
            return (
                pdf_filename,
                [],
                "no suitable parser found",
                _blank_metadata_record(pdf_filename, "no suitable parser found"),
            )

        if hasattr(parser, "parse_transactions_from_pdf"):
            transactions = parser.parse_transactions_from_pdf(pdf_path)
        else:
            # Fallback - need to extract text/tables
            from .pdf_extractor import PDFExtractor

            extractor = PDFExtractor()
            text = extractor.extract_text(pdf_path)
            tables = extractor.extract_tables(pdf_path)
            transactions = parser.parse_transactions(text, tables)

        metadata = _statement_metadata_record(
            parser, pdf_path, pdf_filename, transactions
        )
        return (pdf_filename, transactions, None, metadata)

    except Exception as e:
        return (pdf_filename, [], str(e), _blank_metadata_record(pdf_filename, str(e)))


def _build_statement_metadata_payload(records) -> dict:
    """Assemble the on-disk statement metadata payload from per-PDF records.

    Money is kept as Decimal strings and dates as ISO strings (no floats).
    'accounts' holds per-account diagnostics derived from 'records'.
    """
    records = [dict(r) for r in records]
    accounts = {}
    for record in records:
        account_id = record.get("account_id")
        if not account_id:
            continue
        entry = accounts.setdefault(
            account_id,
            {
                "kind": record.get("kind"),
                "bank": record.get("bank"),
                "ok_statements": 0,
                "unavailable_statements": 0,
                "reasons": [],
            },
        )
        if record.get("status") == "ok":
            entry["ok_statements"] += 1
        else:
            entry["unavailable_statements"] += 1
            reason = record.get("reason")
            if reason and reason not in entry["reasons"]:
                entry["reasons"].append(reason)
    return {
        "schema_version": _STATEMENT_METADATA_SCHEMA_VERSION,
        "records": records,
        "accounts": accounts,
    }


def _coerce_date(value):
    """Return a date from a datetime, date or ISO string; None if unreadable."""
    from datetime import date as _date

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        try:
            return _date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _detect_inter_account_transfers(transactions: list, date_tolerance_days: int = 3) -> int:
    """
    Detect and mark inter-account transfers in categorized transactions.
    
    A transfer pair is two transactions across different accounts where:
    - Dates are within `date_tolerance_days` of each other
    - Amounts are opposite in sign and equal in absolute value
    - At least one side has a transfer-like description (sort code, account number,
      AMERICAN EXPRESS, PAYMENT RECEIVED, etc.)
    
    Matched transactions get:
        category = 'transfers'
        subcategory = 'inter_account'
        transfer_pair_account = the other account's friendly name
    
    Returns the number of pairs detected.
    """
    from datetime import timedelta
    
    # Index transactions by account for efficient matching
    by_account = {}
    for i, t in enumerate(transactions):
        acct = t.get('account')
        if acct:
            by_account.setdefault(acct, []).append((i, t))
    
    accounts = list(by_account.keys())
    if len(accounts) < 2:
        return 0
    
    # Track which indices have been matched (avoid double-matching)
    matched = set()
    pairs_found = 0
    
    for a_idx in range(len(accounts)):
        for b_idx in range(a_idx + 1, len(accounts)):
            acct_a = accounts[a_idx]
            acct_b = accounts[b_idx]
            
            txns_a = by_account[acct_a]
            txns_b = by_account[acct_b]
            
            for idx_a, ta in txns_a:
                if idx_a in matched:
                    continue
                
                amt_a = ta.get('amount', 0)
                if amt_a == 0:
                    continue
                
                date_a = ta.get('date')
                if isinstance(date_a, str):
                    from datetime import datetime as dt
                    date_a = dt.fromisoformat(date_a.replace('Z', '+00:00'))
                
                for idx_b, tb in txns_b:
                    if idx_b in matched:
                        continue
                    
                    amt_b = tb.get('amount', 0)
                    
                    # Must be opposite sign and equal absolute value
                    if abs(amt_a + amt_b) > 0.005:
                        continue
                    
                    date_b = tb.get('date')
                    if isinstance(date_b, str):
                        from datetime import datetime as dt
                        date_b = dt.fromisoformat(date_b.replace('Z', '+00:00'))
                    
                    # Check date proximity
                    if abs((date_a - date_b).days) > date_tolerance_days:
                        continue
                    
                    # Check for transfer-like description on at least one side
                    desc_a = (ta.get('description') or '').upper()
                    desc_b = (tb.get('description') or '').upper()
                    pm_a = (ta.get('payment_method') or '').upper()
                    pm_b = (tb.get('payment_method') or '').upper()
                    
                    transfer_hints = [
                        'TFR', 'TRANSFER', 'AMERICAN EXPRESS', 'PAYMENT RECEIVED',
                        '400109',  # HSBC sort code prefix in descriptions
                    ]
                    
                    has_hint = (
                        any(h in desc_a for h in transfer_hints) or
                        any(h in desc_b for h in transfer_hints) or
                        pm_a in ('TFR', 'FP') or
                        pm_b in ('TFR', 'FP')
                    )
                    
                    if not has_hint:
                        continue
                    
                    # Match found — mark both transactions
                    matched.add(idx_a)
                    matched.add(idx_b)
                    
                    transactions[idx_a]['category'] = 'transfers'
                    transactions[idx_a]['subcategory'] = 'inter_account'
                    transactions[idx_a]['transfer_pair_account'] = acct_b
                    transactions[idx_a]['categorization_method'] = 'transfer_detection'
                    
                    transactions[idx_b]['category'] = 'transfers'
                    transactions[idx_b]['subcategory'] = 'inter_account'
                    transactions[idx_b]['transfer_pair_account'] = acct_a
                    transactions[idx_b]['categorization_method'] = 'transfer_detection'
                    
                    pairs_found += 1
                    break  # Move to next txn in account A
    
    return pairs_found


class FinancialDashboard:
    """Interactive dashboard for financial data analysis."""
    
    def __init__(self, force_reprocess: bool = False):
        if not HAS_DASH:
            raise ImportError("Dash dependencies not found. Install with: pip install dash plotly dash-bootstrap-components")
        
        self.force_reprocess = force_reprocess
        self.app = dash.Dash(
            __name__,
            external_stylesheets=[dbc.themes.BOOTSTRAP],
            suppress_callback_exceptions=True
        )
        
        self.categorized_data = []
        self.statement_coverage = (
            None  # StatementCoverage or None (see build_statement_coverage)
        )
        self.statement_coverage_notes: List[str] = []
        self.currency_symbol = '£'  # Default currency symbol
        self.currency_code = 'GBP'  # Default currency code
        self.load_data()
        self.setup_layout()
        self.setup_callbacks()
    
    def _fmt_signed(self, value, decimals=2, commas=True):
        """Format a monetary value with sign before the currency symbol.
        
        Returns e.g. '+£1,234.56', '-£500.00', or '£0.00'.
        """
        if commas:
            formatted = f"{abs(value):,.{decimals}f}"
        else:
            formatted = f"{abs(value):.{decimals}f}"
        if value > 0:
            return f"+{self.currency_symbol}{formatted}"
        elif value < 0:
            return f"-{self.currency_symbol}{formatted}"
        return f"{self.currency_symbol}{formatted}"

    @staticmethod
    def _ordinal(day):
        """Return day with ordinal suffix: 1st, 2nd, 3rd, 4th, ..."""
        if 11 <= day <= 13:
            return f"{day}th"
        return f"{day}{['th','st','nd','rd','th','th','th','th','th','th'][day % 10]}"

    def _fmt_hover_date(self, dt, aggregation):
        """Format a date for hover popup headers.
        
        Monthly:      'January 2025'
        Weekly/Daily: 'October 1st 2025'
        """
        if aggregation == 'monthly':
            return dt.strftime('%B %Y')
        return f"{dt.strftime('%B')} {self._ordinal(dt.day)} {dt.year}"

    def _get_cache_meta_path(self):
        """Return the path to the cache metadata file."""
        categorized_path = config.get('data.categorized', './data/categorized')
        return os.path.join(categorized_path, '.cache_meta.json')
    
    def _get_cached_pdf_set(self):
        """Read the set of PDF filenames from cache metadata. Returns None if no cache."""
        meta_path = self._get_cache_meta_path()
        if not os.path.exists(meta_path):
            return None
        try:
            with open(meta_path, 'r') as f:
                meta = json.load(f)
            return set(meta.get('source_pdfs', []))
        except Exception:
            return None
    
    def _write_cache_meta(self, pdf_filenames):
        """Write cache metadata after successful processing."""
        meta_path = self._get_cache_meta_path()
        os.makedirs(os.path.dirname(meta_path), exist_ok=True)
        with open(meta_path, 'w') as f:
            json.dump({'source_pdfs': sorted(pdf_filenames)}, f, indent=2)
    
    def _get_statement_metadata_path(self):
        """Return the path to the hidden statement metadata file."""
        categorized_path = config.get("data.categorized", "./data/categorized")
        return os.path.join(categorized_path, _STATEMENT_METADATA_FILENAME)

    def _read_statement_metadata(self):
        """Read the statement metadata payload. None if absent or unreadable."""
        path = self._get_statement_metadata_path()
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _write_statement_metadata(self, records):
        """Persist per-PDF statement metadata separately from transactions."""
        path = self._get_statement_metadata_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(_build_statement_metadata_payload(records), f, indent=2)

    def _prune_statement_metadata(self, current_pdfs):
        """Drop metadata for PDFs no longer in raw/. Transactions are kept."""
        payload = self._read_statement_metadata() or {}
        records = [
            r
            for r in payload.get("records", [])
            if isinstance(r, dict) and r.get("source_pdf") in current_pdfs
        ]
        self._write_statement_metadata(records)

    def build_statement_coverage(self, transactions=None, today=None):
        """Build StatementCoverage from statement metadata and classified rows.

        Args:
            transactions: classified rows (dicts with date, amount, account_id).
                Defaults to self.categorized_data.
            today: fixed clock for the coverage domain. Defaults to date.today().

        Returns:
            (coverage, notes). coverage is None when it cannot be built. Notes
            describe gaps (e.g. accounts without statement metadata). Legacy
            float amounts are converted with Decimal(str(...)).
        """
        from datetime import date as _date
        from decimal import Decimal, InvalidOperation
        from .statement_coverage import (
            Account as CovAccount,
            Statement as CovStatement,
            StatementCoverage,
            Transaction as CovTransaction,
        )

        notes: List[str] = []
        today = today or _date.today()
        rows = self.categorized_data if transactions is None else transactions

        payload = self._read_statement_metadata()
        if payload is None:
            notes.append(
                "Statement metadata missing; it is rebuilt on the next processing run."
            )
            payload = {}
        records = [r for r in payload.get("records", []) if isinstance(r, dict)]

        kinds = {}
        statements = []
        unreadable = 0
        for record in records:
            account_id = record.get("account_id")
            if not account_id:
                continue
            if record.get("kind") in ("asset", "liability"):
                kinds.setdefault(account_id, record["kind"])
            if record.get("status") != "ok":
                continue
            try:
                statements.append(
                    CovStatement(
                        account_id=account_id,
                        period_start=_date.fromisoformat(record["period_start"]),
                        period_end=_date.fromisoformat(record["period_end"]),
                        opening=Decimal(record["opening"]),
                        closing=Decimal(record["closing"]),
                    )
                )
            except (KeyError, TypeError, ValueError, InvalidOperation):
                unreadable += 1
        if unreadable:
            notes.append(
                f"{unreadable} statement metadata record(s) unreadable and skipped."
            )

        txns = []
        unlinked = bad_rows = 0
        for row in rows:
            account_id = row.get("account_id")
            if not account_id:
                unlinked += 1
                continue
            posted_on = _coerce_date(row.get("date"))
            try:
                amount = Decimal(str(row.get("amount")))
            except (InvalidOperation, TypeError, ValueError):
                amount = None
            if posted_on is None or amount is None or not amount.is_finite():
                bad_rows += 1
                continue
            txns.append(
                CovTransaction(
                    account_id=account_id, posted_on=posted_on, amount=amount
                )
            )
        if unlinked:
            notes.append(
                f"{unlinked} transaction(s) have no account id and are excluded from reconciliation."
            )
        if bad_rows:
            notes.append(
                f"{bad_rows} transaction(s) with unreadable date or amount are excluded from reconciliation."
            )

        account_ids = sorted(set(kinds) | {t.account_id for t in txns})
        if not account_ids:
            notes.append("No imported accounts; statement coverage unavailable.")
            return None, notes
        accounts = []
        for account_id in account_ids:
            kind = kinds.get(account_id)
            if kind is None:
                # Unknown account: it has no statement metadata, so it has no
                # coverage and blocks the common month. It never feeds a total.
                notes.append(
                    f"Account {account_id} has no statement metadata and is unavailable."
                )
                kind = "asset"
            accounts.append(CovAccount(account_id, kind))

        try:
            coverage = StatementCoverage(accounts, statements, txns, today=today)
        except ValueError as e:
            notes.append(f"Statement coverage unavailable: {e}")
            return None, notes
        return coverage, notes

    def _refresh_statement_coverage(self, transactions):
        """Set self.statement_coverage and self.statement_coverage_notes."""
        try:
            self.statement_coverage, self.statement_coverage_notes = (
                self.build_statement_coverage(transactions)
            )
        except Exception as e:
            logger.error(f"Statement coverage build failed: {e}")
            self.statement_coverage = None
            self.statement_coverage_notes = [f"Statement coverage unavailable: {e}"]

    def auto_process_bank_statements(self):
        """Automatically process any new bank statements in data/raw/"""
        try:
            raw_path = config.get("data.raw", "./data/raw")
            processed_path = config.get("data.processed", "./data/processed")
            categorized_path = config.get("data.categorized", "./data/categorized")

            # Recursively discover PDF files in raw directory and subdirectories
            pdf_files = []
            for dirpath, _dirnames, filenames in os.walk(raw_path):
                for fname in filenames:
                    if fname.lower().endswith(".pdf"):
                        # Store as relative path from raw_path (e.g. "HSBC Savings/2025-12-04_Statement.pdf")
                        rel_path = os.path.relpath(
                            os.path.join(dirpath, fname), raw_path
                        )
                        pdf_files.append(rel_path)

            if not pdf_files:
                logger.info("No PDF bank statements found in data/raw/")
                return False

            # --- Cache check ---
            if not self.force_reprocess:
                cached_file = os.path.join(
                    categorized_path, "all_categorized_transactions.json"
                )
                cached_pdfs = self._get_cached_pdf_set()
                current_pdfs = set(pdf_files)

                if cached_pdfs is not None and os.path.exists(cached_file):
                    new_pdfs = current_pdfs - cached_pdfs
                    removed_pdfs = cached_pdfs - current_pdfs
                    if not new_pdfs and self._read_statement_metadata() is None:
                        # Existing install: transactions are cached but statement
                        # metadata was never written. Rebuild once from the PDFs.
                        print(
                            "\n📄 Statement metadata missing. Re-processing once to build it..."
                        )
                    elif not new_pdfs:
                        if removed_pdfs:
                            # Removed PDFs only drop their statement metadata.
                            # Cached transactions are kept (never silently deleted).
                            self._prune_statement_metadata(current_pdfs)
                        # Cache is up to date — skip processing
                        # Count transactions from the cached file for the message
                        try:
                            with open(cached_file, "r") as f:
                                cached_data = json.load(f)
                            if isinstance(cached_data, list):
                                txn_count = len(cached_data)
                            elif (
                                isinstance(cached_data, dict)
                                and "transactions" in cached_data
                            ):
                                txn_count = len(cached_data["transactions"])
                            else:
                                txn_count = "?"
                        except Exception:
                            txn_count = "?"

                        print(
                            f"\n📄 Using cached data ({txn_count} transactions from {len(current_pdfs)} PDFs)."
                        )
                        print(f"   Use --reprocess to re-extract from PDFs.\n")
                        return None
                    else:
                        print(
                            f"\n📄 New PDF(s) detected: {', '.join(sorted(new_pdfs))}. Re-processing all statements..."
                        )
            else:
                print(f"\n📄 --reprocess flag set. Re-processing all statements...")

            logger.info(
                f"Found {len(pdf_files)} PDF bank statements. Auto-processing..."
            )

            # Import processing modules
            from .pdf_extractor import PDFExtractor
            from .parsers.parser_factory import ParserFactory
            from .rule_categorizer import RuleCategorizer

            # Create directories
            os.makedirs(processed_path, exist_ok=True)
            os.makedirs(categorized_path, exist_ok=True)

            # Step 1: Extract and parse transactions from PDFs
            parser_factory = ParserFactory()
            all_transactions = []
            failed_pdfs = []
            metadata_records = []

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
                                filename, transactions, error, metadata = (
                                    future.result()
                                )
                                metadata_records.append(metadata)

                                if error:
                                    print(f"  ❌  {filename}: {error}")
                                    failed_pdfs.append(filename)
                                elif len(transactions) == 0:
                                    print(f"  ⚠️  {filename}: 0 transactions - SKIPPED")
                                    failed_pdfs.append(filename)
                                else:
                                    print(
                                        f"  ✅  {filename}: {len(transactions)} transactions"
                                    )
                                    all_transactions.extend(transactions)

                            except Exception as e:
                                print(f"  ❌  {pdf_filename}: error - {e}")
                                failed_pdfs.append(pdf_filename)
                                metadata_records.append(
                                    _blank_metadata_record(pdf_filename, str(e))
                                )
                                logger.error(f"Error processing {pdf_filename}: {e}")

                except Exception as e:
                    logger.warning(
                        f"Parallel processing failed ({e}), falling back to sequential"
                    )
                    use_parallel = False
                    all_transactions = []
                    failed_pdfs = []
                    metadata_records = []

            # Sequential fallback
            if not use_parallel or len(pdf_files) == 1:
                for args in pdf_args:
                    pdf_path, pdf_filename = args
                    filename, transactions, error, metadata = _process_single_pdf(args)
                    metadata_records.append(metadata)

                    if error:
                        print(f"  ❌  {filename}: {error}")
                        failed_pdfs.append(filename)
                    elif len(transactions) == 0:
                        print(f"  ⚠️  {filename}: 0 transactions - SKIPPED")
                        failed_pdfs.append(filename)
                    else:
                        print(f"  ✅  {filename}: {len(transactions)} transactions")
                        all_transactions.extend(transactions)

            # Summary
            success_count = len(pdf_files) - len(failed_pdfs)
            print(
                f"\n📊 Processed {success_count}/{len(pdf_files)} PDFs: {len(all_transactions)} total transactions"
            )
            if failed_pdfs:
                print(f"⚠️  Failed: {', '.join(failed_pdfs)}")

            # Statement metadata is kept in its own hidden file, separate from
            # transactions, so it is written even when no transactions parse.
            self._write_statement_metadata(metadata_records)

            if not all_transactions:
                logger.warning("No transactions extracted from PDF files")
                return None

            # Step 2: Save processed transactions
            processed_data = []
            for txn in all_transactions:
                processed_data.append(
                    {
                        "date": txn.date.isoformat(),
                        "description": txn.description,
                        "amount": txn.amount,
                        "balance": txn.balance,
                        "transaction_type": txn.transaction_type,
                        "payment_method": txn.payment_method,
                        "raw_description": txn.raw_description,
                        "reference": txn.reference,
                        "account": txn.account,
                        "account_id": txn.account_id,
                    }
                )

            processed_file = os.path.join(processed_path, "all_transactions.json")
            with open(processed_file, "w") as f:
                json.dump(processed_data, f, indent=2, default=str)

            logger.info(f"Saved {len(processed_data)} processed transactions")

            # Step 3: Categorize transactions using RuleCategorizer
            categorizer = RuleCategorizer()
            categorized_transactions = categorizer.categorize_transactions(
                all_transactions
            )

            # Step 3b: Detect inter-account transfers
            transfer_pairs = _detect_inter_account_transfers(categorized_transactions)
            if transfer_pairs:
                print(f"🔄 Detected {transfer_pairs} inter-account transfer pairs")

            # Step 4: Save categorized transactions (cache)
            categorized_file = os.path.join(
                categorized_path, "all_categorized_transactions.json"
            )
            with open(categorized_file, "w") as f:
                json.dump(categorized_transactions, f, indent=2, default=str)

            logger.info(
                f"Auto-processing complete! Categorized {len(categorized_transactions)} transactions"
            )

            # Step 5: Write cache metadata so next startup can skip re-processing
            self._write_cache_meta(pdf_files)

            # Count ML vs unknown predictions
            ml_predictions = sum(
                1 for t in categorized_transactions if t.get("category") != "unknown"
            )
            unknown_predictions = len(categorized_transactions) - ml_predictions
            logger.info(
                f"ML categorized: {ml_predictions}, Unknown: {unknown_predictions}"
            )

            if hasattr(categorizer, "is_trained") and not getattr(
                categorizer, "is_trained"
            ):
                logger.info("💡 ML model not trained (rule-based categorizer in use)")

            # Return categorized transactions directly to avoid JSON round-trip
            return categorized_transactions

        except Exception as e:
            logger.error(f"Auto-processing failed: {e}")
            return None

    def load_data(self):
        """Load categorized transaction data and detect currency. Auto-process if needed."""
        categorized_path = config.get("data.categorized", "./data/categorized")
        # First, try auto-processing any new bank statements
        processing_result = self.auto_process_bank_statements()

        # If we got data directly from processing, use it (skip JSON read)
        if (
            processing_result is not None
            and isinstance(processing_result, list)
            and len(processing_result) > 0
        ):
            logger.info(
                f"Using {len(processing_result)} transactions from processing (no JSON re-read)"
            )
            data = processing_result
        else:
            if processing_result is None:
                # Check if stale cached data exists
                target_file = os.path.join(
                    categorized_path, "all_categorized_transactions.json"
                )
                if not os.path.exists(target_file):
                    print("⚠️  No cached data available. Dashboard will be empty.")
                    self.categorized_data = []
                    self.currency_symbol = "£"
                    self.currency_code = "GBP"
                    self._refresh_statement_coverage([])
                    return

            # Look for the most recent categorized data file
            try:
                files = [
                    f
                    for f in os.listdir(categorized_path)
                    if f.endswith(".json") and not f.startswith(".")
                ]
                if files:
                    # Try to find the combined file first
                    if "all_categorized_transactions.json" in files:
                        file_path = os.path.join(
                            categorized_path, "all_categorized_transactions.json"
                        )
                    else:
                        latest_file = max(
                            files,
                            key=lambda f: os.path.getctime(
                                os.path.join(categorized_path, f)
                            ),
                        )
                        file_path = os.path.join(categorized_path, latest_file)

                    with open(file_path, "r") as f:
                        data = json.load(f)
                else:
                    logger.warning(
                        "No categorized data files found. Run processing and categorization first."
                    )
                    self.categorized_data = []
                    self.currency_symbol = "£"
                    self.currency_code = "GBP"
                    self._refresh_statement_coverage([])
                    return
            except Exception as e:
                logger.error(f"Error loading data: {e}")
                import traceback

                traceback.print_exc()

        # Handle both old format (list of transactions) and new format (dict with metadata)
        if isinstance(data, dict) and "transactions" in data:
            transactions = data["transactions"]
            if "currency" in data:
                currency_info = data["currency"]
                self.currency_symbol = currency_info.get("symbol", "£")
                self.currency_code = currency_info.get("iso_code", "GBP")
                logger.info(
                    f"Loaded currency: {self.currency_symbol} ({self.currency_code})"
                )
        else:
            transactions = data
            self.currency_symbol = "£"
            self.currency_code = "GBP"

        # Parse date strings to datetime objects if needed
        for txn in transactions:
            if isinstance(txn["date"], str):
                try:
                    txn["date"] = datetime.fromisoformat(
                        txn["date"].replace("Z", "+00:00")
                    )
                except ValueError:
                    try:
                        txn["date"] = datetime.strptime(txn["date"], "%Y-%m-%d")
                    except ValueError:
                        logger.warning(f"Could not parse date: {txn['date']}")

        self.categorized_data = transactions

        # Ensure every transaction has a txn_id (may be absent in older caches)
        from .rule_categorizer import assign_txn_ids, TransactionOverrideStore

        assign_txn_ids(self.categorized_data)

        # Apply any per-transaction overrides saved by the user
        self._override_store = TransactionOverrideStore()
        applied = self._override_store.apply(self.categorized_data)
        if applied:
            logger.info(f"Applied {applied} per-transaction overrides from store")

        # Statement coverage is built from statement metadata plus these rows
        self._refresh_statement_coverage(self.categorized_data)

        if self.categorized_data:
            logger.info(f"Loaded {len(self.categorized_data)} transactions")

    @property
    def card_payment_store(self):
        """Local card payment confirm/reject store, under data.categorized."""
        from pathlib import Path
        from .card_payment_review import CardPaymentReviewStore

        settings_path = Path(config.get("data.categorized", "./data/categorized"))
        return CardPaymentReviewStore(settings_path / ".card_payment_review.json")

    def reconciled_period(self, start, end, read_card_payment_decisions=None):
        """Report inputs for new pages; the legacy visualisations stay unchanged.

        ``read_card_payment_decisions`` is a zero-argument callable returning the
        decisions to apply (e.g. ``store.read``). Defaults to ``card_payment_store``.
        """
        from pathlib import Path
        from .finance_reporting import reconcile_imported_period
        from .financial_corrections import CorrectionStore

        if self.currency_code != "GBP":
            raise ValueError("Reconciled reporting currently supports GBP only")
        settings_path = Path(config.get("data.categorized", "./data/categorized"))
        corrections = CorrectionStore(settings_path / ".financial_corrections.json")
        if read_card_payment_decisions is None:
            read_card_payment_decisions = self.card_payment_store.read
        return reconcile_imported_period(
            self.categorized_data,
            start=start,
            end=end,
            coverage=self.statement_coverage,
            overrides=corrections.read().corrections,
            card_payment_decisions=read_card_payment_decisions(),
        )

    def _get_account_filter_options(self):
        """Build account dropdown options from loaded transaction data."""
        options = [{'label': 'All Accounts', 'value': 'all'}]
        if self.categorized_data:
            accounts = sorted(set(
                t.get('account') for t in self.categorized_data
                if t.get('account')
            ))
            for account in accounts:
                count = sum(1 for t in self.categorized_data if t.get('account') == account)
                options.append({'label': f'{account} ({count})', 'value': account})
        return options
    
    def _filter_by_account(self, data, account_value):
        """Filter transaction list by account dropdown value."""
        if not account_value or account_value == 'all':
            return data
        return [t for t in data if t.get('account') == account_value]

    def _apply_filters(self, account_value, start_date, end_date):
        """Apply the full filter pipeline in the correct order.

        Pipeline:
        1. If "All Accounts" → strip inter-account transfers (category='transfers')
           Else → filter to the selected account (transfers remain visible)
        2. Apply date range filter

        This ensures transfers are removed *before* date windowing so that
        cross-date-boundary pairs are never partially visible.
        """
        data = self.categorized_data

        if not account_value or account_value == 'all':
            # Strip inter-account transfers in aggregate view
            data = [t for t in data if t.get('category') != 'transfers']
        else:
            # Single-account view: keep transfers so user sees money moving
            data = [t for t in data if t.get('account') == account_value]

        # Date filter is always last
        data = analyzer.filter_transactions_by_date_range(data, start_date, end_date)
        return data

    def _cat_name(self, key):
        """Look up the display name for a category key.

        Falls back to the key with underscores replaced by spaces and
        title-cased if the key is not in the taxonomy (e.g. user-created).
        """
        from .rule_categorizer import CATEGORIES
        entry = CATEGORIES.get(key)
        if entry:
            return entry['name']
        return key.replace('_', ' ').title() if key else 'Unknown'

    def _subcat_name(self, cat_key, subcat_key):
        """Look up the display name for a subcategory key.

        Falls back to the key with underscores replaced by spaces and
        title-cased if not found.
        """
        from .rule_categorizer import CATEGORIES
        cat = CATEGORIES.get(cat_key)
        if cat and subcat_key in cat.get('subcategories', {}):
            return cat['subcategories'][subcat_key]
        return subcat_key.replace('_', ' ').title() if subcat_key else 'General'

    def setup_layout(self):
        """Install the shell (header, nav, main, routing) around the legacy page."""
        from .dashboard_ui.registry import build_registry
        from .dashboard_ui.shell import install_shell

        install_shell(
            self.app, build_registry(dashboard=self), self._legacy_layout()
        )

    def _legacy_layout(self):
        """Layout for the legacy analytics page, mounted inside the shell at '/'."""
        return dbc.Container([
            html.H1("Dashboard", className="mb-3"),
            # Enhanced Balance Flow Summary cards
            dbc.Row([
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Starting Balance", className="card-title"),
                            html.H3(id="starting-balance", className="text-info")
                        ])
                    ])
                ], width=2),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Total Income", className="card-title"),
                            html.H3(id="total-income", className="text-success")
                        ])
                    ])
                ], width=2),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Total Expenses", className="card-title"),
                            html.H3(id="total-expenses", className="text-danger")
                        ])
                    ])
                ], width=2),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Net Flow", className="card-title"),
                            html.H3(id="net-income")
                        ])
                    ])
                ], width=2),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Ending Balance", className="card-title"),
                            html.H3(id="ending-balance", className="text-info")
                        ])
                    ])
                ], width=2),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H6("Transactions", className="card-title"),
                            html.H3(id="total-transactions")
                        ])
                    ])
                ], width=2),
            ], className="mb-4"),
            
            # Date range selector and account filter
            dbc.Row([
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H5("Date Range"),
                            dcc.DatePickerRange(
                                id='date-range-picker',
                                start_date=datetime.now() - timedelta(days=365),
                                end_date=datetime.now(),
                                display_format='YYYY-MM-DD'
                            )
                        ])
                    ])
                ], width=8),
                dbc.Col([
                    dbc.Card([
                        dbc.CardBody([
                            html.H5("Account"),
                            dcc.Dropdown(
                                id='account-filter',
                                options=self._get_account_filter_options(),
                                value='all',
                                clearable=False,
                                style={'fontSize': '0.9em'}
                            )
                        ])
                    ])
                ], width=4),
            ], className="mb-4"),
            
            # Tabs for different views
            dbc.Tabs([
                dbc.Tab(label="📊 Analytics", tab_id="analytics"),
                dbc.Tab(label="📂 Categories", tab_id="categories"),
                dbc.Tab(label="🔄 Recurring & Vendors", tab_id="recurring-vendors"),
                dbc.Tab(label="🔍 Review Uncategorized", tab_id="review-other"),
            ], id="main-tabs", active_tab="analytics"),
            
            html.Div(id="tab-content", className="mt-4"),
            
            # Global modal for creating new subcategory
            dbc.Modal([
                dbc.ModalHeader(dbc.ModalTitle("Create New Subcategory")),
                dbc.ModalBody([
                    html.Div([
                        html.Label("Category:"),
                        html.Div(id="new-subcat-category-name", style={'fontWeight': 'bold'})
                    ], className="mb-3"),
                    html.Div([
                        html.Label("Subcategory Name:"),
                        dbc.Input(
                            id="new-subcat-name-input",
                            placeholder="Enter subcategory name (e.g., Tackle & Equipment)",
                            type="text"
                        )
                    ], className="mb-3"),
                    html.Div(id="new-subcat-error-msg", style={'color': 'red'})
                ]),
                dbc.ModalFooter([
                    dbc.Button("Cancel", id="new-subcat-cancel-btn", color="secondary"),
                    dbc.Button("Create", id="new-subcat-create-btn", color="primary")
                ])
            ], id="new-subcat-modal", is_open=False),
            
            # Global modal for creating new category
            dbc.Modal([
                dbc.ModalHeader(dbc.ModalTitle("Create New Category")),
                dbc.ModalBody([
                    html.Div([
                        html.Label("Category Name:"),
                        dbc.Input(
                            id="new-cat-name-input",
                            placeholder="Enter category name (e.g., Fishing)",
                            type="text"
                        )
                    ], className="mb-3"),
                    html.Div([
                        html.Label("First Subcategory (optional):"),
                        dbc.Input(
                            id="new-cat-subcat-input",
                            placeholder="Enter first subcategory name (optional)",
                            type="text"
                        )
                    ], className="mb-3"),
                    html.Div(id="new-cat-error-msg", style={'color': 'red'})
                ]),
                dbc.ModalFooter([
                    dbc.Button("Cancel", id="new-cat-cancel-btn", color="secondary"),
                    dbc.Button("Create", id="new-cat-create-btn", color="primary")
                ])
            ], id="new-cat-modal", is_open=False),

            # Global modal for re-categorizing any transaction
            dbc.Modal([
                dbc.ModalHeader(dbc.ModalTitle("Re-categorize Transaction")),
                dbc.ModalBody([
                    html.Div(id="recat-txn-info", className="mb-3"),
                    html.Div([
                        html.Label("Category:", className="fw-bold"),
                        dcc.Dropdown(id="recat-category-dropdown", placeholder="Select category..."),
                    ], className="mb-3"),
                    html.Div([
                        html.Label("Subcategory:", className="fw-bold"),
                        dcc.Dropdown(id="recat-subcategory-dropdown", placeholder="Select subcategory...", disabled=True),
                    ], className="mb-3"),
                ]),
                dbc.ModalFooter([
                    dbc.Button("Cancel", id="recat-cancel-btn", color="secondary"),
                    dbc.Button("Apply", id="recat-apply-btn", color="primary"),
                ]),
            ], id="recat-modal", is_open=False),
            dcc.Store(id="recat-txn-id-store", data=None),

            # Global feedback area for re-categorization
            html.Div(id="global-recat-feedback", style={'position': 'fixed', 'top': '10px', 'right': '10px', 'zIndex': 9999, 'width': '400px'}),
            
            # Store for tracking which category triggered CREATE_NEW_SUBCATEGORY
            dcc.Store(id="pending-subcategory-context", data={}),
            
            # Store for user categories (triggers refresh in dropdowns)
            dcc.Store(id="user-categories-store", data={})
            
        ], fluid=True)
    
    def setup_callbacks(self):
        """Setup dashboard callbacks."""
        import dash
        from dash import Input, Output, State, MATCH, ALL, callback
        from .rule_categorizer import RuleCategorizer
        
        # Helper function for calculating preset date ranges
        def _calculate_preset_date_range(latest_txn_date, preset_name, aggregation):
            """
            Calculate date range for a given preset and aggregation level.
            
            Args:
                latest_txn_date: Latest transaction date in filtered data (datetime)
                preset_name: '1w', '1m', '3m', '6m', '1y', '2y', 'all'
                aggregation: 'daily', 'weekly', or 'monthly'
            
            Returns:
                (start_date, end_date) tuple as datetime objects
                or (None, None) for 'all' to indicate full range
            """
            if preset_name == 'all':
                return (None, None)
            
            # Days mapping for each preset
            mapping = {
                'daily': {
                    '1w': 7,
                    '1m': 30,
                    '3m': 90,
                },
                'weekly': {
                    '3m': 90,
                    '6m': 180,
                    '1y': 365,
                },
                'monthly': {
                    '6m': 180,
                    '1y': 365,
                    '2y': 730,
                    'all': None,
                }
            }
            
            days = mapping.get(aggregation, {}).get(preset_name)
            if days:
                start = latest_txn_date - timedelta(days=days)
                return (start, latest_txn_date)
            return (None, None)
        
        # Store reference to helper for use in callbacks
        self._calculate_preset_date_range = _calculate_preset_date_range
        
        # Callback for rendering dynamic preset buttons based on aggregation
        @self.app.callback(
            Output('waterfall-preset-buttons', 'children'),
            [Input('waterfall-agg-store', 'data')],
            prevent_initial_call=False
        )
        def render_waterfall_preset_buttons(aggregation):
            """Render appropriate preset buttons based on current aggregation."""
            aggregation = aggregation or 'daily'
            
            if aggregation == 'daily':
                # Daily: 1W, 1M, 3M (no All)
                buttons = dbc.ButtonGroup([
                    dbc.Button("1W", id={'type': 'waterfall-preset-btn', 'index': '1w'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("1M", id={'type': 'waterfall-preset-btn', 'index': '1m'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("3M", id={'type': 'waterfall-preset-btn', 'index': '3m'}, color="outline-secondary", size="sm", n_clicks=0),
                ], size="sm")
            elif aggregation == 'weekly':
                # Weekly: 3M, 6M, 1Y (no All)
                buttons = dbc.ButtonGroup([
                    dbc.Button("3M", id={'type': 'waterfall-preset-btn', 'index': '3m'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("6M", id={'type': 'waterfall-preset-btn', 'index': '6m'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("1Y", id={'type': 'waterfall-preset-btn', 'index': '1y'}, color="outline-secondary", size="sm", n_clicks=0),
                ], size="sm")
            else:  # monthly
                # Monthly: 6M, 1Y, 2Y, All
                buttons = dbc.ButtonGroup([
                    dbc.Button("6M", id={'type': 'waterfall-preset-btn', 'index': '6m'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("1Y", id={'type': 'waterfall-preset-btn', 'index': '1y'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("2Y", id={'type': 'waterfall-preset-btn', 'index': '2y'}, color="outline-secondary", size="sm", n_clicks=0),
                    dbc.Button("All", id={'type': 'waterfall-preset-btn', 'index': 'all'}, color="outline-secondary", size="sm", n_clicks=0),
                ], size="sm")
            
            return buttons
        
        # Callback for updating enhanced balance flow summary cards
        @self.app.callback(
            [Output('starting-balance', 'children'),
             Output('total-income', 'children'),
             Output('total-expenses', 'children'), 
             Output('net-income', 'children'),
             Output('ending-balance', 'children'),
             Output('total-transactions', 'children')],
            [Input('date-range-picker', 'start_date'),
             Input('date-range-picker', 'end_date'),
             Input('account-filter', 'value')]
        )
        def update_summary_cards(start_date, end_date, account_value):
            if start_date:
                start_date = datetime.fromisoformat(start_date)
            if end_date:
                end_date = datetime.fromisoformat(end_date)
            
            filtered_data = self._apply_filters(account_value, start_date, end_date)
            
            if not filtered_data:
                return (
                    f"{self.currency_symbol}0.00",
                    f"{self.currency_symbol}0.00", 
                    f"{self.currency_symbol}0.00",
                    f"{self.currency_symbol}0.00",
                    f"{self.currency_symbol}0.00",
                    "0",
                )
            
            # Sort transactions by date to get chronological order
            sorted_data = sorted(filtered_data, key=lambda x: x['date'])
            
            # Find transactions with actual balance data (not None and not 0.0)
            balance_transactions = [t for t in sorted_data 
                                  if t.get('balance') is not None and t.get('balance') != 0.0]
            
            if not balance_transactions:
                # No balance data available, just show totals from all transactions
                total_income = sum(t['amount'] for t in filtered_data if t['amount'] > 0)
                total_expenses = sum(abs(t['amount']) for t in filtered_data if t['amount'] < 0)
                net_flow = total_income - total_expenses
                
                return (
                    "N/A",
                    f"+{self.currency_symbol}{total_income:,.2f}", 
                    f"{self.currency_symbol}{total_expenses:,.2f}",
                    html.Span(self._fmt_signed(net_flow), 
                             className="text-success" if net_flow >= 0 else "text-danger"),
                    "N/A",
                    f"{len(filtered_data):,}",
                )
            
            # Get starting and ending balances from available balance data
            first_balance_txn = balance_transactions[0]
            last_balance_txn = balance_transactions[-1]
            
            # Calculate the true opening balance: the balance field is an end-of-day
            # value, so we must subtract ALL transactions up to and including that
            # transaction, not just its own amount.
            idx = sorted_data.index(first_balance_txn)
            cumulative = sum(t['amount'] for t in sorted_data[:idx + 1])
            opening_balance = first_balance_txn['balance'] - cumulative
            
            starting_balance = opening_balance
            ending_balance = last_balance_txn['balance']
            
            # Calculate total income and expenses from ALL transactions
            total_income = sum(t['amount'] for t in filtered_data if t['amount'] > 0)
            total_expenses = sum(abs(t['amount']) for t in filtered_data if t['amount'] < 0)
            net_flow = total_income - total_expenses
            
            # Format values
            starting_str = f"{self.currency_symbol}{starting_balance:,.2f}"
            income_str = f"+{self.currency_symbol}{total_income:,.2f}"
            expenses_str = f"{self.currency_symbol}{total_expenses:,.2f}"
            net_str = self._fmt_signed(net_flow)
            ending_str = f"{self.currency_symbol}{ending_balance:,.2f}"
            net_color = "text-success" if net_flow >= 0 else "text-danger"
            
            return (
                starting_str,
                income_str,
                expenses_str, 
                html.Span(net_str, className=net_color),
                ending_str,
                f"{len(filtered_data):,}"
            )
        
        # Callback for tab content
        @self.app.callback(
            Output('tab-content', 'children'),
            [Input('main-tabs', 'active_tab'),
             Input('date-range-picker', 'start_date'),
             Input('date-range-picker', 'end_date'),
             Input('user-categories-store', 'data'),
             Input('account-filter', 'value')]
        )
        def update_tab_content(active_tab, start_date, end_date, user_categories_update, account_value):
            if start_date:
                start_date = datetime.fromisoformat(start_date)
            if end_date:
                end_date = datetime.fromisoformat(end_date)
            
            filtered_data = self._apply_filters(account_value, start_date, end_date)
            
            if active_tab == "analytics":
                return self.create_analytics_tab(filtered_data)
            elif active_tab == "categories":
                return self.create_categories_tab(filtered_data)
            elif active_tab == "recurring-vendors":
                return self.create_recurring_vendors_tab(filtered_data)
            elif active_tab == "review-other":
                return self.create_review_uncategorized_tab(filtered_data)
            
            return html.Div("Select a tab")
        
        # Waterfall aggregation button callback - handles aggregation level changes
        @self.app.callback(
            [Output('daily-waterfall-chart', 'figure'),
             Output('waterfall-daily-btn', 'color'),
             Output('waterfall-weekly-btn', 'color'),
             Output('waterfall-monthly-btn', 'color'),
             Output('waterfall-agg-store', 'data'),
             Output('waterfall-date-range-store', 'data'),
             Output('waterfall-date-range', 'start_date'),
             Output('waterfall-date-range', 'end_date')],
            [Input('waterfall-daily-btn', 'n_clicks'),
             Input('waterfall-weekly-btn', 'n_clicks'),
             Input('waterfall-monthly-btn', 'n_clicks'),
             Input('date-range-picker', 'start_date'),
             Input('date-range-picker', 'end_date'),
             Input('waterfall-date-range', 'start_date'),
             Input('waterfall-date-range', 'end_date'),
             Input('waterfall-date-range-store', 'data'),
             Input('account-filter', 'value')],
            [State('waterfall-agg-store', 'data')],
            prevent_initial_call=False
        )
        def update_waterfall_aggregation(daily_clicks, weekly_clicks, monthly_clicks,
                                        main_start_date, main_end_date,
                                        custom_start, custom_end,
                                        stored_range, account_value, stored_agg):
            """Consolidated callback handling aggregation buttons, main date range, and custom date picker.
            
            This single callback eliminates race conditions by:
            1. Consolidating all chart updates in one place
            2. Ensuring aggregation state is always consistent
            3. Preventing partial renders from incomplete date selections
            """
            ctx = dash.callback_context
            
            # Filter data by main date range
            if main_start_date:
                main_start_date = datetime.fromisoformat(main_start_date)
            if main_end_date:
                main_end_date = datetime.fromisoformat(main_end_date)
            
            filtered_data = self._apply_filters(account_value, main_start_date, main_end_date)
            
            if not filtered_data:
                # Return defaults with empty figure
                return (self._create_empty_chart("No data available"), 
                       "primary", "outline-primary", "outline-primary",
                       stored_agg or 'daily', {}, None, None)
            
            # Determine what triggered this callback
            aggregation = stored_agg or 'daily'
            aggregation_changed = False
            custom_dates_changed = False
            
            if ctx.triggered:
                triggered_id = ctx.triggered[0]['prop_id'].split('.')[0]
                
                # Check if aggregation button was clicked
                if triggered_id == 'waterfall-daily-btn':
                    aggregation = 'daily'
                    aggregation_changed = True
                elif triggered_id == 'waterfall-weekly-btn':
                    aggregation = 'weekly'
                    aggregation_changed = True
                elif triggered_id == 'waterfall-monthly-btn':
                    aggregation = 'monthly'
                    aggregation_changed = True
                # Check if custom date picker was changed
                elif triggered_id in ['waterfall-date-range', 'waterfall-date-range-store']:
                    custom_dates_changed = True
                # Otherwise it's main date range or initial load
            
            # Determine which dates to use for the chart
            actual_custom_start = None
            actual_custom_end = None
            date_range_to_store = {}
            date_picker_start = None
            date_picker_end = None
            
            if aggregation_changed:
                # When aggregation changes, calculate and set default date range for that aggregation
                latest_txn_date = max([t['date'] for t in filtered_data], default=None)
                if latest_txn_date:
                    # Map aggregation to default preset
                    preset_map = {
                        'daily': '1m',      # 1 month for daily
                        'weekly': '6m',     # 6 months for weekly
                        'monthly': '2y'     # 2 years for monthly
                    }
                    default_preset = preset_map.get(aggregation, '1m')
                    calc_start, calc_end = self._calculate_preset_date_range(latest_txn_date, default_preset, aggregation)
                    
                    if calc_start and calc_end:
                        actual_custom_start = calc_start
                        actual_custom_end = calc_end
                        date_range_to_store = {
                            'start': calc_start.isoformat(),
                            'end': calc_end.isoformat()
                        }
                        date_picker_start = calc_start.strftime('%Y-%m-%d')
                        date_picker_end = calc_end.strftime('%Y-%m-%d')
            elif custom_dates_changed:
                # Only render if both start and end dates are set (complete selection)
                if custom_start and custom_end:
                    actual_custom_start = datetime.fromisoformat(custom_start) if isinstance(custom_start, str) else custom_start
                    actual_custom_end = datetime.fromisoformat(custom_end) if isinstance(custom_end, str) else custom_end
                    date_range_to_store = {
                        'start': actual_custom_start.isoformat(),
                        'end': actual_custom_end.isoformat()
                    }
                    date_picker_start = custom_start.split('T')[0] if isinstance(custom_start, str) else custom_start
                    date_picker_end = custom_end.split('T')[0] if isinstance(custom_end, str) else custom_end
                else:
                    # Incomplete selection — don't render, just prevent update
                    raise dash.exceptions.PreventUpdate
            elif stored_range and 'start' in stored_range:
                # Use stored custom date range if available (from preset buttons or previous selection)
                actual_custom_start = datetime.fromisoformat(stored_range['start'])
                actual_custom_end = datetime.fromisoformat(stored_range['end'])
                date_range_to_store = stored_range
                date_picker_start = stored_range['start'].split('T')[0]
                date_picker_end = stored_range['end'].split('T')[0]
            
            # Create the waterfall chart
            try:
                waterfall_fig = self.create_waterfall_chart_with_aggregation(
                    filtered_data, aggregation, actual_custom_start, actual_custom_end
                )
            except Exception as e:
                waterfall_fig = self._create_empty_chart(f"Error: {str(e)}")
            
            # Update button colors for active aggregation
            daily_color = "primary" if aggregation == 'daily' else "outline-primary"
            weekly_color = "primary" if aggregation == 'weekly' else "outline-primary"
            monthly_color = "primary" if aggregation == 'monthly' else "outline-primary"
            
            return (waterfall_fig, daily_color, weekly_color, monthly_color, aggregation,
                   date_range_to_store, date_picker_start, date_picker_end)
        
        # Pattern-matching callback for preset button clicks
        @self.app.callback(
            [Output('waterfall-date-range-store', 'data'),
             Output('waterfall-date-range', 'start_date'),
             Output('waterfall-date-range', 'end_date')],
            [Input({'type': 'waterfall-preset-btn', 'index': ALL}, 'n_clicks')],
            [State('waterfall-agg-store', 'data'),
             State('date-range-picker', 'start_date'),
             State('date-range-picker', 'end_date'),
             State('account-filter', 'value')],
            prevent_initial_call=True
        )
        def handle_preset_button_click(n_clicks, aggregation, main_start_date, main_end_date, account_value):
            """Handle preset button clicks and update date range."""
            ctx = dash.callback_context
            
            if not ctx.triggered or not ctx.triggered_id:
                raise dash.exceptions.PreventUpdate
            
            button_index = ctx.triggered_id['index']
            aggregation = aggregation or 'daily'
            
            if main_start_date:
                main_start_date = datetime.fromisoformat(main_start_date)
            if main_end_date:
                main_end_date = datetime.fromisoformat(main_end_date)
            
            filtered_data = self._apply_filters(account_value, main_start_date, main_end_date)
            
            if not filtered_data:
                raise dash.exceptions.PreventUpdate
            
            latest_txn = max([t['date'] if isinstance(t['date'], datetime) else datetime.fromisoformat(t['date']) 
                            for t in filtered_data])
            
            # Calculate date range based on button index (preset name)
            start_date, end_date = self._calculate_preset_date_range(latest_txn, button_index, aggregation)
            
            if start_date and end_date:
                custom_range = {'start': start_date.isoformat(), 'end': end_date.isoformat()}
                return (custom_range, start_date.strftime('%Y-%m-%d'), end_date.strftime('%Y-%m-%d'))
            else:
                # 'all' preset
                return ({}, None, None)
        
         # Income & Expenses aggregation callback
        @self.app.callback(
            [Output('income-expenses-chart', 'figure'),
             Output('income-exp-weekly-btn', 'color'),
             Output('income-exp-monthly-btn', 'color')],
            [Input('income-exp-weekly-btn', 'n_clicks'),
             Input('income-exp-monthly-btn', 'n_clicks'),
             Input('date-range-picker', 'start_date'),
             Input('date-range-picker', 'end_date'),
             Input('account-filter', 'value')],
            prevent_initial_call=False
        )
        def update_income_expenses_chart(weekly_clicks, monthly_clicks, start_date, end_date, account_value):
            """Handle income/expenses aggregation toggle and date range changes."""
            ctx = dash.callback_context
            
            if start_date:
                start_date = datetime.fromisoformat(start_date)
            if end_date:
                end_date = datetime.fromisoformat(end_date)
            
            # Determine aggregation — default to monthly
            aggregation = 'monthly'
            if ctx.triggered:
                button_id = ctx.triggered[0]['prop_id'].split('.')[0]
                if button_id == 'income-exp-weekly-btn':
                    aggregation = 'weekly'
            
            # Snap start date to 1st of the month (monthly) or Monday (weekly)
            # so we always show complete periods. Without this, a date range
            # starting mid-month would show a partial first period whose
            # values change depending on the filter.
            snapped_start = start_date
            if start_date:
                if aggregation == 'monthly':
                    snapped_start = start_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                else:  # weekly
                    snapped_start = start_date - timedelta(days=start_date.weekday())
                    snapped_start = snapped_start.replace(hour=0, minute=0, second=0, microsecond=0)
            
            filtered_data = self._apply_filters(account_value, snapped_start, end_date)
            
            # For the running balance line we need the account-filtered
            # (but NOT date-filtered) data so we can derive the correct
            # opening balance at the start of the visible window.
            account_data = self._apply_filters(account_value, None, None)
            
            fig = self.create_income_expenses_chart(filtered_data, aggregation, account_data)
            
            weekly_color = "primary" if aggregation == 'weekly' else "outline-primary"
            monthly_color = "primary" if aggregation == 'monthly' else "outline-primary"
            
            return fig, weekly_color, monthly_color
        
        # Callbacks for Review Uncategorized tab hierarchical categorization
        # We'll add these dynamically since we don't know how many transactions there will be
        self.setup_review_callbacks()
    
    def setup_review_callbacks(self):
        """Setup callbacks for the enhanced Review Uncategorized functionality."""
        from .rule_categorizer import RuleCategorizer

        # Pattern-matching callback for dropdown dependencies  
        @self.app.callback(
            Output({'type': 'group-subcategory-dropdown', 'index': MATCH}, 'options'),
            Output({'type': 'group-subcategory-dropdown', 'index': MATCH}, 'disabled'),
            Output({'type': 'group-subcategory-dropdown', 'index': MATCH}, 'value'),
            Output({'type': 'group-add-subcat-btn', 'index': MATCH}, 'disabled'),
            [Input({'type': 'group-category-dropdown', 'index': MATCH}, 'value'),
             Input('subcategory-lookup-data', 'children')],
            prevent_initial_call=True
        )
        def update_subcategory_dropdown(category_value, subcategory_data_json):
            """Update a specific subcategory dropdown based on its category selection."""
            if not subcategory_data_json:
                return [], True, None, True

            try:
                subcategory_data = json.loads(subcategory_data_json)
            except Exception:
                return [], True, None, True

            if category_value and category_value in subcategory_data:
                options = subcategory_data[category_value]
                return options, False, None, False
            else:
                return [], True, None, True

        # ----- Expand / collapse individual transactions within a group -----
        @self.app.callback(
            Output({'type': 'group-detail-collapse', 'index': MATCH}, 'is_open'),
            Output({'type': 'group-expand-btn', 'index': MATCH}, 'children'),
            Input({'type': 'group-expand-btn', 'index': MATCH}, 'n_clicks'),
            State({'type': 'group-detail-collapse', 'index': MATCH}, 'is_open'),
            prevent_initial_call=True
        )
        def toggle_group_detail(n_clicks, is_open):
            if n_clicks:
                new_state = not is_open
                label = "▼ Hide" if new_state else "▶ Show"
                return new_state, label
            return is_open, "▶ Show"

        # ----- Sync checklist selections → dcc.Store -----
        @self.app.callback(
            Output('selected-txns-store', 'data'),
            Input({'type': 'group-checklist', 'index': ALL}, 'value'),
            State({'type': 'group-checklist', 'index': ALL}, 'id'),
            prevent_initial_call=True
        )
        def sync_checklists_to_store(values_list, ids_list):
            result = {}
            for comp_id, vals in zip(ids_list, values_list):
                result[str(comp_id['index'])] = vals or []
            return result

        # ----- Select-all toggle per group -----
        @self.app.callback(
            Output({'type': 'group-checklist', 'index': MATCH}, 'value'),
            Input({'type': 'group-select-all', 'index': MATCH}, 'value'),
            State({'type': 'group-checklist', 'index': MATCH}, 'options'),
            prevent_initial_call=True
        )
        def toggle_select_all(select_all, options):
            if select_all and 'all' in select_all:
                return [o['value'] for o in options]
            return []

        # Callback for individual apply buttons
        @self.app.callback(
            [Output('review-feedback-messages', 'children'),
             Output('tab-content', 'children', allow_duplicate=True)],
            [Input({'type': 'group-apply-btn', 'index': ALL}, 'n_clicks')],
            [State({'type': 'group-category-dropdown', 'index': ALL}, 'id'),
             State({'type': 'group-category-dropdown', 'index': ALL}, 'value'),
             State({'type': 'group-subcategory-dropdown', 'index': ALL}, 'value'),
             State('group-description-store', 'data'),
             State('group-txnids-store', 'data'),
             State('selected-txns-store', 'data'),
             State('main-tabs', 'active_tab'),
             State('date-range-picker', 'start_date'),
             State('date-range-picker', 'end_date'),
             State('account-filter', 'value')],
            prevent_initial_call=True
        )
        def handle_apply_button_clicks(n_clicks_list, dropdown_ids, category_values, 
                                     subcategory_values, group_descriptions,
                                     group_txnids, selected_txns_store,
                                     active_tab, start_date, end_date, account_value):
            """Handle apply button clicks for individual transaction groups."""
            import dash
            from dash import no_update
            
            if not any(n_clicks_list) or not category_values:
                return "", dash.no_update
            
            ctx = dash.callback_context
            if not ctx.triggered:
                return "", no_update
            
            # Extract the clicked button's index
            try:
                triggered_component = json.loads(ctx.triggered[0]['prop_id'].split('.')[0])
                clicked_index = triggered_component.get('index')
                
                if clicked_index is None:
                    return dbc.Alert("Error: Could not identify transaction group.", color="danger", duration=3000), no_update
            except Exception as e:
                logger.error(f"Error parsing triggered component: {e}")
                return dbc.Alert("Error: Could not parse button click.", color="danger", duration=3000), no_update
            
            # Find the corresponding category and subcategory
            clicked_category = None
            clicked_subcategory = None
            
            for dropdown_id, cat, subcat in zip(dropdown_ids, category_values, subcategory_values):
                if dropdown_id.get('index') == clicked_index:
                    clicked_category = cat
                    clicked_subcategory = subcat
                    break
            
            if not clicked_category:
                return dbc.Alert("Please select a category first.", color="warning", duration=3000), no_update

            # Determine which txn_ids to apply to:
            # 1. If user has selected specific transactions via checkboxes, use those
            # 2. Otherwise, apply to all transactions in the group
            selected = (selected_txns_store or {}).get(str(clicked_index), [])
            all_txn_ids = (group_txnids or {}).get(str(clicked_index), [])
            target_ids = selected if selected else all_txn_ids

            if target_ids:
                success_result = self._apply_categorization_to_txns(
                    txn_ids=target_ids,
                    normalized_key=None,
                    category=clicked_category,
                    subcategory=clicked_subcategory,
                )
            else:
                # Fallback: use description-based matching (legacy path)
                clicked_description = (group_descriptions or {}).get(str(clicked_index))
                if not clicked_description:
                    return dbc.Alert("Error: Could not find transaction data.", color="danger", duration=3000), no_update
                success_result = self._apply_categorization(clicked_description, clicked_category, clicked_subcategory)
            
            if success_result['success']:
                if start_date:
                    start_date = datetime.fromisoformat(start_date)
                if end_date:
                    end_date = datetime.fromisoformat(end_date)
                
                filtered_data = self._apply_filters(account_value, start_date, end_date)
                new_tab_content = self.create_review_uncategorized_tab(filtered_data)
                
                category_display = self._cat_name(clicked_category)
                subcategory_display = self._subcat_name(clicked_category, clicked_subcategory)
                count = success_result['count']
                scope = "selected" if selected else "all"
                
                feedback = dbc.Alert([
                    html.Strong("Applied! "), 
                    f"Categorized {count} {scope} transactions as {category_display} > {subcategory_display}."
                ], color="success", duration=4000)
                
                return feedback, new_tab_content
            else:
                return dbc.Alert([
                    html.Strong("Error: "), 
                    f"{success_result['error']}"
                ], color="danger", duration=5000), no_update
        
        # NOTE: Retrain ML model callback removed — rule-based categorizer in use
        
        # Add transaction filtering and sorting callback
        @self.app.callback(
            Output('filtered-transactions-table', 'children'),
            [Input('transaction-search', 'value'),
             Input('transaction-category-filter', 'value'),
             Input('sort-column-store', 'data'),
             Input('sort-direction-store', 'data')],
            [State('tab-content', 'children')],
            prevent_initial_call=True
        )
        def update_transaction_table(search_value, category_filter, sort_column, sort_direction, tab_content):
            """Update transaction table based on filters and sorting."""
            # Get the current filtered data from the active tab
            if not hasattr(self, '_current_filtered_data'):
                return "No data available"
            
            filtered_data = self._current_filtered_data
            
            # Apply search filter
            if search_value and search_value.strip():
                search_lower = search_value.lower()
                filtered_data = [
                    t for t in filtered_data 
                    if search_lower in t['description'].lower() or
                       search_lower in self.get_payment_method_display(t).lower()
                ]
            
            # Apply category filter
            if category_filter and category_filter != 'all':
                if category_filter == 'income':
                    filtered_data = [t for t in filtered_data if t['amount'] > 0]
                elif category_filter == 'expenses':
                    filtered_data = [t for t in filtered_data if t['amount'] < 0]
                else:
                    filtered_data = [t for t in filtered_data if t.get('category', '').lower() == category_filter.lower()]
            
            # Apply sorting
            if sort_column:
                reverse = (sort_direction == 'desc')
                
                if sort_column == 'date':
                    # Ensure dates are datetime objects for sorting
                    for txn in filtered_data:
                        if isinstance(txn['date'], str):
                            try:
                                txn['date'] = datetime.fromisoformat(txn['date'])
                            except:
                                txn['date'] = datetime.strptime(txn['date'], '%Y-%m-%d %H:%M:%S')
                    filtered_data.sort(key=lambda x: x['date'], reverse=reverse)
                elif sort_column == 'amount':
                    filtered_data.sort(key=lambda x: x['amount'], reverse=reverse)
                elif sort_column == 'description':
                    filtered_data.sort(key=lambda x: x['description'].lower(), reverse=reverse)
                elif sort_column == 'payment_method':
                    filtered_data.sort(key=lambda x: self.get_payment_method_display(x).lower(), reverse=reverse)
                elif sort_column == 'category':
                    filtered_data.sort(key=lambda x: (x.get('category', ''), x.get('subcategory', '')), reverse=reverse)
            
            # Return updated table
            return self.create_transactions_table(filtered_data[:50], sort_by_date=False)
        
        # Add column header click callback for sorting
        @self.app.callback(
            [Output('sort-column-store', 'data'),
             Output('sort-direction-store', 'data')],
             [Input('sort-date-btn', 'n_clicks'),
              Input('sort-payment-method-btn', 'n_clicks'),
              Input('sort-description-btn', 'n_clicks'),
              Input('sort-category-btn', 'n_clicks'),
              Input('sort-amount-btn', 'n_clicks')],
            [State('sort-column-store', 'data'),
             State('sort-direction-store', 'data')],
            prevent_initial_call=True
        )
        def handle_column_sorting(date_clicks, payment_method_clicks, desc_clicks, cat_clicks, amount_clicks, 
                                current_column, current_direction):
            """Handle column header clicks for sorting."""
            ctx = dash.callback_context
            if not ctx.triggered:
                return current_column, current_direction
            
            button_id = ctx.triggered[0]['prop_id'].split('.')[0]
            
            # Determine which column was clicked
            if button_id == 'sort-date-btn':
                new_column = 'date'
            elif button_id == 'sort-payment-method-btn':
                new_column = 'payment_method'
            elif button_id == 'sort-description-btn':
                new_column = 'description'
            elif button_id == 'sort-category-btn':
                new_column = 'category'
            elif button_id == 'sort-amount-btn':
                new_column = 'amount'
            else:
                return current_column, current_direction
            
            # Toggle direction if same column, otherwise default to descending
            if current_column == new_column:
                new_direction = 'asc' if current_direction == 'desc' else 'desc'
            else:
                new_direction = 'desc'  # Default to descending for new columns
            
            return new_column, new_direction
        
        # =====================================================================
        # Callbacks for Create New Category/Subcategory modals
        # Triggered by the + buttons beside the dropdowns, not sentinel values
        # =====================================================================

        @self.app.callback(
            Output('new-cat-modal', 'is_open'),
            Output('new-cat-name-input', 'value'),
            Output('new-cat-subcat-input', 'value'),
            Input({'type': 'group-add-cat-btn', 'index': ALL}, 'n_clicks'),
            prevent_initial_call=True
        )
        def open_create_category_modal(n_clicks):
            """Open the Create Category modal when any + button is clicked."""
            if not any(n_clicks):
                return False, "", ""
            return True, "", ""

        @self.app.callback(
            Output('new-subcat-modal', 'is_open'),
            Output('pending-subcategory-context', 'data'),
            Output('new-subcat-category-name', 'children'),
            Input({'type': 'group-add-subcat-btn', 'index': ALL}, 'n_clicks'),
            State('group-category-store', 'data'),
            prevent_initial_call=True
        )
        def open_create_subcategory_modal(n_clicks, group_category_data):
            """Open the Create Subcategory modal when any + button is clicked."""
            if not any(n_clicks):
                return False, {}, ""

            ctx = dash.callback_context
            if not ctx.triggered:
                return False, {}, ""

            triggered_id = ctx.triggered[0]['prop_id']
            try:
                triggered_index = json.loads(triggered_id.split('.')[0])['index']
            except Exception:
                return False, {}, ""

            cat_val = (group_category_data or {}).get(str(triggered_index))
            if not cat_val:
                return False, {}, ""

            categories = RuleCategorizer.get_categories()
            cat_display = self._cat_name(cat_val)
            return True, {'category_key': cat_val}, f"Add to: {cat_display}"

        @self.app.callback(
            Output('group-category-store', 'data'),
            Input({'type': 'group-category-dropdown', 'index': ALL}, 'value'),
            State({'type': 'group-category-dropdown', 'index': ALL}, 'id'),
            State('group-category-store', 'data'),
            prevent_initial_call=True
        )
        def sync_group_category_store(cat_values, cat_ids, existing_data):
            """Keep group-category-store in sync as the user changes category dropdowns."""
            data = dict(existing_data or {})
            for cat_id, cat_val in zip(cat_ids, cat_values):
                data[str(cat_id['index'])] = cat_val
            return data

        @self.app.callback(
            [Output('new-subcat-modal', 'is_open', allow_duplicate=True),
             Output('new-subcat-error-msg', 'children'),
             Output('new-subcat-name-input', 'value'),
             Output('user-categories-store', 'data', allow_duplicate=True)],
            [Input('new-subcat-create-btn', 'n_clicks'),
             Input('new-subcat-cancel-btn', 'n_clicks')],
            [State('new-subcat-modal', 'is_open'),
             State('new-subcat-name-input', 'value'),
             State('pending-subcategory-context', 'data')],
            prevent_initial_call=True
        )
        def handle_create_subcategory_modal(create_clicks, cancel_clicks, modal_open, 
                                          subcat_name, context_data):
            """Handle creating a new subcategory."""
            ctx = dash.callback_context
            if not ctx.triggered:
                return modal_open, "", "", {}
            
            button_id = ctx.triggered[0]['prop_id'].split('.')[0]
            
            # Handle cancel
            if button_id == 'new-subcat-cancel-btn':
                return False, "", "", {}
            
            # Handle create
            if button_id == 'new-subcat-create-btn':
                if not subcat_name or not subcat_name.strip():
                    return True, "Please enter a subcategory name", "", {}
                
                category_key = context_data.get('category_key')
                if not category_key:
                    return True, "Error: Category not found", "", {}
                
                # Convert name to key (lowercase, underscores)
                subcat_key = subcat_name.strip().lower().replace(' ', '_')
                subcat_label = subcat_name.strip()
                
                # Add to user categories
                success = RuleCategorizer.add_user_subcategory(category_key, subcat_key, subcat_label)
                
                if success:
                    # Trigger refresh by updating the store
                    return False, "", "", {'timestamp': datetime.now().isoformat()}
                else:
                    return True, "Error creating subcategory. Please try again.", "", {}
            
            return modal_open, "", "", {}
        
        @self.app.callback(
            [Output('new-cat-modal', 'is_open', allow_duplicate=True),
             Output('new-cat-error-msg', 'children'),
             Output('new-cat-name-input', 'value', allow_duplicate=True),
             Output('new-cat-subcat-input', 'value', allow_duplicate=True),
             Output('user-categories-store', 'data', allow_duplicate=True)],
            [Input('new-cat-create-btn', 'n_clicks'),
             Input('new-cat-cancel-btn', 'n_clicks')],
            [State('new-cat-modal', 'is_open'),
             State('new-cat-name-input', 'value'),
             State('new-cat-subcat-input', 'value')],
            prevent_initial_call=True
        )
        def handle_create_category_modal(create_clicks, cancel_clicks, modal_open, 
                                        cat_name, subcat_name):
            """Handle creating a new category."""
            ctx = dash.callback_context
            if not ctx.triggered:
                return modal_open, "", "", "", {}
            
            button_id = ctx.triggered[0]['prop_id'].split('.')[0]
            
            # Handle cancel
            if button_id == 'new-cat-cancel-btn':
                return False, "", "", "", {}
            
            # Handle create
            if button_id == 'new-cat-create-btn':
                if not cat_name or not cat_name.strip():
                    return True, "Please enter a category name", "", subcat_name, {}
                
                # Convert name to key (lowercase, underscores)
                cat_key = cat_name.strip().lower().replace(' ', '_')
                cat_label = cat_name.strip()
                
                # Optional subcategory
                subcat_key = None
                subcat_label = None
                if subcat_name and subcat_name.strip():
                    subcat_key = subcat_name.strip().lower().replace(' ', '_')
                    subcat_label = subcat_name.strip()
                
                # Add to user categories
                success = RuleCategorizer.add_user_category(cat_key, cat_label, subcat_key, subcat_label)
                
                if success:
                    # Trigger refresh by updating the store
                    return False, "", "", "", {'timestamp': datetime.now().isoformat()}
                else:
                    return True, "Error creating category. Please try again.", "", subcat_name, {}
            
            return modal_open, "", "", "", {}

        # =====================================================================
        # Callbacks for Re-categorize Modal (edit from transaction table)
        # =====================================================================

        @self.app.callback(
            Output('recat-modal', 'is_open'),
            Output('recat-txn-id-store', 'data'),
            Output('recat-txn-info', 'children'),
            Output('recat-category-dropdown', 'options'),
            Output('recat-category-dropdown', 'value'),
            Output('recat-subcategory-dropdown', 'options'),
            Output('recat-subcategory-dropdown', 'value'),
            Output('recat-subcategory-dropdown', 'disabled'),
            Input({'type': 'txn-edit-btn', 'index': ALL}, 'n_clicks'),
            Input('recat-cancel-btn', 'n_clicks'),
            prevent_initial_call=True,
        )
        def open_recat_modal(edit_clicks, cancel_clicks):
            ctx = dash.callback_context
            if not ctx.triggered:
                raise dash.exceptions.PreventUpdate

            prop_id = ctx.triggered[0]['prop_id']

            # Cancel button
            if 'recat-cancel-btn' in prop_id:
                return False, None, "", [], None, [], None, True

            # Edit button click
            if not any(edit_clicks):
                raise dash.exceptions.PreventUpdate

            try:
                comp = json.loads(prop_id.split('.')[0])
                txn_id = comp['index']
            except Exception:
                raise dash.exceptions.PreventUpdate

            # Find the transaction
            txn = next((t for t in self.categorized_data if t.get('txn_id') == txn_id), None)
            if not txn:
                raise dash.exceptions.PreventUpdate

            # Build category options
            categories = RuleCategorizer.get_categories()
            cat_options = sorted(
                [{'label': self._cat_name(k), 'value': k} for k in categories if k != 'other'],
                key=lambda x: x['label'],
            )
            cur_cat = txn.get('category', '')
            cur_subcat = txn.get('subcategory', '')

            subcat_options = []
            if cur_cat and cur_cat in categories and 'subcategories' in categories[cur_cat]:
                subcat_options = [
                    {'label': self._subcat_name(cur_cat, sk), 'value': sk}
                    for sk in categories[cur_cat]['subcategories']
                ]

            # Transaction info display
            d = txn.get('date', '')
            date_str = d.strftime('%Y-%m-%d') if hasattr(d, 'strftime') else str(d)[:10]
            amt = txn.get('amount', 0)
            info = html.Div([
                html.P([html.Strong("Date: "), date_str], className="mb-1"),
                html.P([html.Strong("Description: "), txn.get('description', '')], className="mb-1"),
                html.P([html.Strong("Amount: "),
                        html.Span(f"{self.currency_symbol}{abs(amt):,.2f}",
                                  className="text-success" if amt > 0 else "text-danger")],
                       className="mb-1"),
                html.P([html.Strong("Current: "),
                        f"{self._cat_name(cur_cat)} > {self._subcat_name(cur_cat, cur_subcat)}"],
                       className="mb-0 text-muted"),
            ])

            return (True, txn_id, info, cat_options, cur_cat,
                    subcat_options, cur_subcat, not bool(subcat_options))

        @self.app.callback(
            Output('recat-subcategory-dropdown', 'options', allow_duplicate=True),
            Output('recat-subcategory-dropdown', 'value', allow_duplicate=True),
            Output('recat-subcategory-dropdown', 'disabled', allow_duplicate=True),
            Input('recat-category-dropdown', 'value'),
            prevent_initial_call=True,
        )
        def update_recat_subcategory(cat_value):
            if not cat_value:
                return [], None, True
            categories = RuleCategorizer.get_categories()
            cat_data = categories.get(cat_value, {})
            if 'subcategories' in cat_data:
                opts = [
                    {'label': self._subcat_name(cat_value, sk), 'value': sk}
                    for sk in cat_data['subcategories']
                ]
                return opts, None, False
            return [], None, True

        @self.app.callback(
            Output('recat-modal', 'is_open', allow_duplicate=True),
            Output('global-recat-feedback', 'children'),
            Output('tab-content', 'children', allow_duplicate=True),
            Input('recat-apply-btn', 'n_clicks'),
            State('recat-txn-id-store', 'data'),
            State('recat-category-dropdown', 'value'),
            State('recat-subcategory-dropdown', 'value'),
            State('main-tabs', 'active_tab'),
            State('date-range-picker', 'start_date'),
            State('date-range-picker', 'end_date'),
            State('account-filter', 'value'),
            prevent_initial_call=True,
        )
        def apply_recat(n_clicks, txn_id, category, subcategory,
                        active_tab, start_date, end_date, account_value):
            if not n_clicks or not txn_id or not category:
                raise dash.exceptions.PreventUpdate

            result = self._apply_categorization_to_txns(
                txn_ids=[txn_id],
                normalized_key=None,
                category=category,
                subcategory=subcategory,
            )

            if result['success']:
                if start_date:
                    start_date = datetime.fromisoformat(start_date)
                if end_date:
                    end_date = datetime.fromisoformat(end_date)
                filtered = self._apply_filters(account_value, start_date, end_date)

                # Re-render whichever tab is active
                if active_tab == "analytics":
                    content = self.create_analytics_tab(filtered)
                else:
                    content = dash.no_update

                cat_disp = self._cat_name(category)
                sub_disp = self._subcat_name(category, subcategory)
                feedback = dbc.Alert(
                    f"Re-categorized as {cat_disp} > {sub_disp}.",
                    color="success", duration=3000,
                )
                return False, feedback, content
            else:
                feedback = dbc.Alert(
                    f"Error: {result['error']}", color="danger", duration=5000,
                )
                return True, feedback, dash.no_update
            
            button_id = ctx.triggered[0]['prop_id'].split('.')[0]
            
            # Handle cancel
            if button_id == 'new-cat-cancel-btn':
                return False, "", "", "", {}
            
            # Handle create
            if button_id == 'new-cat-create-btn':
                if not cat_name or not cat_name.strip():
                    return True, "Please enter a category name", "", subcat_name, {}
                
                # Convert name to key (lowercase, underscores)
                cat_key = cat_name.strip().lower().replace(' ', '_')
                cat_label = cat_name.strip()
                
                # Optional subcategory
                subcat_key = None
                subcat_label = None
                if subcat_name and subcat_name.strip():
                    subcat_key = subcat_name.strip().lower().replace(' ', '_')
                    subcat_label = subcat_name.strip()
                
                # Add to user categories
                success = RuleCategorizer.add_user_category(cat_key, cat_label, subcat_key, subcat_label)
                
                if success:
                    # Trigger refresh by updating the store
                    return False, "", "", "", {'timestamp': datetime.now().isoformat()}
                else:
                    return True, "Error creating category. Please try again.", "", subcat_name, {}
            
            return modal_open, "", "", "", {}

    
    def create_category_trends_chart(self, transactions: List[Dict]) -> go.Figure:
        """Create category spending trends over time."""
        monthly_data = analyzer.calculate_monthly_summary(transactions)
        
        if not monthly_data:
            fig = go.Figure()
            fig.add_annotation(
                text="No data available",
                xref="paper", yref="paper",
                x=0.5, y=0.5, xanchor='center', yanchor='middle',
                showarrow=False, font=dict(size=16)
            )
            return fig
        
        # Get all categories (excluding income)
        all_categories = set()
        for month_data in monthly_data.values():
            all_categories.update(month_data['categories'].keys())
        all_categories.discard('income')  # Remove income from expenses chart
        
        fig = go.Figure()
        
        months = sorted(monthly_data.keys())
        
        for category in sorted(all_categories):
            values = []
            for month in months:
                category_amount = monthly_data[month]['categories'].get(category, 0)
                # Take absolute value for expenses
                values.append(abs(category_amount) if category_amount < 0 else 0)
            
            if any(v > 0 for v in values):  # Only show categories with data
                fig.add_trace(go.Bar(
                    x=months,
                    y=values,
                    name=self._cat_name(category),
                ))
        
        fig.update_layout(
            title="Monthly Spending by Category",
            xaxis_title="Month",
            yaxis_title=f"Amount ({self.currency_symbol})",
            barmode='stack',
            hovermode='x unified',
            template='plotly_white'
        )
        
        return fig
    
    def create_income_expenses_chart(self, filtered_data: List[Dict], aggregation: str = 'monthly', all_account_data: List[Dict] = None) -> go.Figure:
        """Create income/expenses bar chart with running balance line.
        
        Args:
            filtered_data: List of transaction dicts (date-filtered)
            aggregation: 'weekly' or 'monthly'
            all_account_data: All transactions for the selected account(s),
                without date filtering. Used to calculate the correct opening
                balance for the running balance line. If None, falls back to
                using filtered_data only.
        """
        if not filtered_data:
            fig = go.Figure()
            fig.add_annotation(
                text="No data available",
                xref="paper", yref="paper",
                x=0.5, y=0.5, xanchor='center', yanchor='middle',
                showarrow=False, font=dict(size=16)
            )
            return fig
        
        # Ensure dates are datetime objects
        for txn in filtered_data:
            if isinstance(txn['date'], str):
                txn['date'] = datetime.fromisoformat(txn['date'])
        
        sorted_txns = sorted(filtered_data, key=lambda x: x['date'])
        first_date = sorted_txns[0]['date']
        last_date = sorted_txns[-1]['date']
        
        # Build complete sequence of period datetime keys (no gaps)
        period_dates = []  # list of datetime (Monday for weekly, 1st of month for monthly)
        if aggregation == 'weekly':
            cursor = first_date - timedelta(days=first_date.weekday())  # Monday of first week
            end = last_date - timedelta(days=last_date.weekday())       # Monday of last week
            while cursor <= end:
                period_dates.append(cursor)
                cursor += timedelta(weeks=1)
        else:
            cursor = first_date.replace(day=1)
            end = last_date.replace(day=1)
            while cursor <= end:
                period_dates.append(cursor)
                # Advance one month
                if cursor.month == 12:
                    cursor = cursor.replace(year=cursor.year + 1, month=1)
                else:
                    cursor = cursor.replace(month=cursor.month + 1)
        
        # Map each period datetime -> aggregated values
        period_map = {d: {'income': 0.0, 'expenses': 0.0, 'net': 0.0} for d in period_dates}
        
        for txn in sorted_txns:
            d = txn['date']
            if aggregation == 'weekly':
                key = d - timedelta(days=d.weekday())
            else:
                key = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            
            if key not in period_map:
                period_map[key] = {'income': 0.0, 'expenses': 0.0, 'net': 0.0}
            
            if txn['amount'] > 0:
                period_map[key]['income'] += txn['amount']
            else:
                period_map[key]['expenses'] += txn['amount']  # keep negative
            period_map[key]['net'] += txn['amount']
        
        x_dates    = period_dates
        income_vals  = [period_map[d]['income']   for d in x_dates]
        expense_vals = [period_map[d]['expenses'] for d in x_dates]
        
        # Calculate running balance using the full (non-date-filtered) dataset
        # so the balance line is consistent regardless of the visible date window.
        ref_data = all_account_data if all_account_data else sorted_txns
        ref_sorted = sorted(ref_data, key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
        
        # Find a transaction with a known bank balance to anchor the line
        balance_txns = [t for t in ref_sorted if t.get('balance') is not None and t.get('balance') != 0.0]
        if balance_txns:
            anchor = balance_txns[0]
            # Sum all amounts from the start of ref_sorted up to and including the anchor
            anchor_idx = ref_sorted.index(anchor)
            cumulative_to_anchor = sum(t['amount'] for t in ref_sorted[:anchor_idx + 1])
            account_opening = anchor['balance'] - cumulative_to_anchor
        else:
            account_opening = 0.0
        
        # Sum all transactions before the first visible period to get the
        # balance at the start of the chart window.
        first_period = period_dates[0] if period_dates else None
        pre_window_sum = 0.0
        if first_period:
            for t in ref_sorted:
                td = t['date'] if isinstance(t['date'], datetime) else datetime.fromisoformat(t['date'])
                if td < first_period:
                    pre_window_sum += t['amount']
                else:
                    break
        
        opening_balance = account_opening + pre_window_sum
        
        running_balance = []
        cumulative = opening_balance
        for d in x_dates:
            cumulative += period_map[d]['net']
            running_balance.append(cumulative)
        
        # y-axis range for balance: always include 0 as lower bound
        balance_min = min(running_balance)
        balance_max = max(running_balance)
        y2_min = min(0.0, balance_min * 1.05)
        y2_max = balance_max * 1.05
        
        # x-axis hover format (tick spacing handled automatically by Plotly)
        blue = 'rgba(31, 119, 180, 0.9)'
        if aggregation == 'weekly':
            hover_format = '%B %-d, %Y'
        else:
            hover_format = '%B %Y'
        
        # Build figure with secondary y-axis
        fig = go.Figure()
        
        # Pre-format hover text with sign before currency symbol
        income_hover = [self._fmt_signed(v) for v in income_vals]
        expense_hover = [self._fmt_signed(v) for v in expense_vals]
        balance_hover = [f"{self.currency_symbol}{v:,.2f}" for v in running_balance]
        
        # Income bars (green, above zero)
        fig.add_trace(go.Bar(
            x=x_dates,
            y=income_vals,
            name='Income',
            marker_color='rgba(44, 160, 44, 0.75)',
            customdata=income_hover,
            hovertemplate='%{customdata}<extra>Income</extra>'
        ))
        
        # Expense bars (red, below zero)
        fig.add_trace(go.Bar(
            x=x_dates,
            y=expense_vals,
            name='Expenses',
            marker_color='rgba(214, 39, 40, 0.75)',
            customdata=expense_hover,
            hovertemplate='%{customdata}<extra>Expenses</extra>'
        ))
        
        # Running balance line on secondary y-axis
        fig.add_trace(go.Scatter(
            x=x_dates,
            y=running_balance,
            name='Balance',
            mode='lines+markers',
            line=dict(color=blue, width=2.5),
            marker=dict(size=5),
            yaxis='y2',
            customdata=balance_hover,
            hovertemplate='%{customdata}<extra>Balance</extra>'
        ))
        
        fig.update_layout(
            template='plotly_white',
            hovermode='x unified',
            barmode='relative',
            legend=dict(
                orientation="h",
                yanchor="bottom",
                y=1.02,
                xanchor="right",
                x=1
            ),
            xaxis=dict(
                type='date',
                tickangle=0,
                hoverformat=hover_format,
            ),
            yaxis=dict(
                tickprefix=self.currency_symbol,
                zeroline=True,
                zerolinecolor='rgba(128, 128, 128, 0.4)',
                zerolinewidth=1,
            ),
            yaxis2=dict(
                tickprefix=self.currency_symbol,
                overlaying='y',
                side='right',
                showgrid=False,
                range=[y2_min, y2_max],
                tickfont=dict(color=blue),
            ),
            margin=dict(t=30, b=60),
        )
        
        return fig
    
    def create_daily_waterfall_chart(self, filtered_data: List[Dict], aggregation='daily', custom_start=None, custom_end=None) -> go.Figure:
        """Create traditional waterfall chart with aggregated net flows and connecting lines.
        
        Args:
            filtered_data: List of transactions
            aggregation: 'daily', 'weekly', or 'monthly'
            custom_start: Optional custom start date for the window
            custom_end: Optional custom end date for the window
        """
        try:
            if not filtered_data:
                return self._create_empty_chart("No transaction data available")
            
            # Get window and prepare data
            windowed_data, opening_balance = self._prepare_waterfall_data(filtered_data, aggregation, custom_start, custom_end)
            
            if not windowed_data:
                return self._create_empty_chart("No transactions in the selected time window")
            
            # Create aggregated waterfall data
            waterfall_data = self._create_aggregated_waterfall_data(windowed_data, opening_balance, aggregation)
            
            # Build traditional waterfall visualization
            fig = self._build_traditional_waterfall(waterfall_data, aggregation)

            return fig
            
        except Exception as e:
            logger.error(f"Error creating waterfall chart: {e}")
            return self._create_empty_chart(f"Error processing data: {str(e)}")
    
    def create_waterfall_chart_with_aggregation(self, filtered_data: List[Dict], aggregation='daily', custom_start=None, custom_end=None) -> go.Figure:
        """Wrapper method for callback compatibility."""
        return self.create_daily_waterfall_chart(filtered_data, aggregation, custom_start, custom_end)
    
    def _prepare_waterfall_data(self, filtered_data, aggregation='daily', custom_start=None, custom_end=None):
        """Prepare data window and calculate opening balance.
        
        Args:
            filtered_data: List of transactions
            aggregation: 'daily', 'weekly', or 'monthly'
            custom_start: Optional custom start date (datetime or string)
            custom_end: Optional custom end date (datetime or string)
        """
        # Default windows per aggregation (in days)
        DEFAULT_WINDOWS = {
            'daily': 30,
            'weekly': 180,
            'monthly': 730
        }
        
        # Convert string dates to datetime if needed
        if isinstance(custom_start, str):
            custom_start = datetime.fromisoformat(custom_start)
        if isinstance(custom_end, str):
            custom_end = datetime.fromisoformat(custom_end)
        
        # Get date range
        dates = []
        for txn in filtered_data:
            if isinstance(txn['date'], str):
                dates.append(datetime.fromisoformat(txn['date']))
            else:
                dates.append(txn['date'])
        
        if not dates:
            raise ValueError("No transaction dates available")
        
        latest_date = max(dates)
        earliest_date = min(dates)
        
        # Determine window start
        if custom_start:
            window_start = custom_start
        else:
            window_days = DEFAULT_WINDOWS.get(aggregation, 180)
            window_start = max(latest_date - timedelta(days=window_days), earliest_date)
        
        # Determine window end
        if custom_end:
            window_end = custom_end
        else:
            window_end = latest_date
        
        # Filter to window
        windowed_data = []
        for txn in filtered_data:
            txn_date = txn['date'] if isinstance(txn['date'], datetime) else datetime.fromisoformat(txn['date'])
            if window_start <= txn_date <= window_end:
                windowed_data.append(txn)
        
        # Calculate opening balance using existing dashboard logic.
        # In multi-account mode, balance fields are from different accounts
        # and cannot be meaningfully compared, so we skip balance anchoring.
        accounts = set(t.get('account', '') for t in filtered_data)
        multi_account = len(accounts) > 1
        
        if multi_account:
            # Multi-account: compute opening balance per-account, then sum.
            # Each account has its own balance field; we derive each account's
            # opening balance independently using the same anchor logic.
            from collections import defaultdict as _dd
            acct_txns = _dd(list)
            for t in filtered_data:
                acct_txns[t.get('account', '')].append(t)
            
            base_opening_balance = 0.0
            for acct, txns in acct_txns.items():
                acct_balance_txns = [t for t in txns if t.get('balance') is not None]
                if not acct_balance_txns:
                    continue  # no balance data for this account — contributes 0
                acct_sorted = sorted(txns, key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
                acct_balance_txns.sort(key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
                first_bal_txn = acct_balance_txns[0]
                idx = acct_sorted.index(first_bal_txn)
                cumulative = sum(t['amount'] for t in acct_sorted[:idx + 1])
                acct_opening = first_bal_txn['balance'] - cumulative
                base_opening_balance += acct_opening
                logger.debug(f"Waterfall opening for {acct}: {acct_opening:.2f} (anchor balance={first_bal_txn['balance']}, cumulative={cumulative:.2f})")
        else:
            balance_transactions = [t for t in filtered_data if t.get('balance') is not None]
            balance_transactions.sort(key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
            
            if not balance_transactions:
                base_opening_balance = 0.0
            else:
                # Calculate opening balance: the balance field is an end-of-day value,
                # so we must subtract ALL transactions up to and including the first
                # balance transaction, not just its own amount.
                sorted_all = sorted(filtered_data, key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
                first_balance_txn = balance_transactions[0]
                idx = sorted_all.index(first_balance_txn)
                cumulative = sum(t['amount'] for t in sorted_all[:idx + 1])
                base_opening_balance = first_balance_txn['balance'] - cumulative
        
        # Adjust for transactions before window
        transactions_before = []
        for t in filtered_data:
            txn_date = t['date'] if isinstance(t['date'], datetime) else datetime.fromisoformat(t['date'])
            if txn_date < window_start:
                transactions_before.append(t)
        
        total_before = sum(t['amount'] for t in transactions_before)
        opening_balance = base_opening_balance + total_before
        
        return windowed_data, opening_balance
    
    def _create_aggregated_waterfall_data(self, transactions, opening_balance, aggregation='daily'):
        """Create aggregated waterfall data for specified period type."""
        from collections import defaultdict

        # Ensure dates are datetime objects and find first/last transaction dates
        all_txn_dates = []
        for txn in transactions:
            if isinstance(txn['date'], str):
                txn['date'] = datetime.fromisoformat(txn['date'])
            all_txn_dates.append(txn['date'])
        first_txn_date = min(all_txn_dates)
        last_txn_date = max(all_txn_dates)

        # Group transactions by period
        periods = defaultdict(lambda: {'income': [], 'expenses': [], 'net_flow': 0})

        for txn in transactions:
            txn_date = txn['date']

            if aggregation == 'daily':
                period_key = txn_date.strftime('%Y-%m-%d')
                canonical_date = txn_date.replace(hour=0, minute=0, second=0, microsecond=0)
            elif aggregation == 'weekly':
                week_start = txn_date - timedelta(days=txn_date.weekday())
                period_key = week_start.strftime('%Y-W%U')
                canonical_date = week_start.replace(hour=0, minute=0, second=0, microsecond=0)
            else:  # monthly — use 1st-of-month as canonical x position
                period_key = txn_date.strftime('%Y-%m')
                canonical_date = txn_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

            if txn['amount'] > 0:
                periods[period_key]['income'].append(txn)
            else:
                periods[period_key]['expenses'].append(txn)

            periods[period_key]['net_flow'] += txn['amount']
            periods[period_key]['period_date'] = canonical_date

        # Generate period labels using _fmt_hover_date
        for period_key, period_data in periods.items():
            period_data['period_label'] = self._fmt_hover_date(period_data['period_date'], aggregation)

        # Sort periods chronologically
        sorted_periods = sorted(periods.items(), key=lambda x: x[1]['period_date'])

        # For the first period, use the actual first transaction date as the hover label
        # (e.g. weekly: show "September 5th 2025" not the Monday "September 1st 2025")
        sorted_periods[0][1]['period_label'] = self._fmt_hover_date(first_txn_date, aggregation)

        # Compute Opening/Closing x positions just outside the data range
        first_date = sorted_periods[0][1]['period_date']
        last_date = sorted_periods[-1][1]['period_date']
        if aggregation == 'daily':
            opening_x = first_date - timedelta(days=1)
            closing_x = last_date + timedelta(days=1)
        elif aggregation == 'weekly':
            opening_x = first_date - timedelta(weeks=1)
            closing_x = last_date + timedelta(weeks=1)
        else:
            # One month before/after (1st-of-month positions)
            opening_x = (first_date.replace(day=1) - timedelta(days=1)).replace(day=1)
            closing_x = (last_date.replace(day=28) + timedelta(days=4)).replace(day=1)

        # Format opening/closing date labels using actual first/last transaction dates
        opening_date_label = self._fmt_hover_date(first_txn_date, aggregation)
        closing_date_label = self._fmt_hover_date(last_txn_date, aggregation)

        waterfall_data = {
            'x': [],
            'y': [],
            'measure': [],
            'text': [],
            'hover_data': [],
            'hover_colors': [],
            'opening_balance': opening_balance,
            'connector': {"line": {"color": "rgb(63, 63, 63)"}},
            'increasing': {"marker": {"color": "rgba(44, 160, 44, 0.75)"}},
            'decreasing': {"marker": {"color": "rgba(214, 39, 40, 0.75)"}},
            'totals': {"marker": {"color": "rgba(31, 119, 180, 0.75)"}}
        }

        _blue  = 'rgba(31, 119, 180, 0.6)'
        _green = 'rgba(44, 160, 44, 0.6)'
        _red   = 'rgba(214, 39, 40, 0.6)'

        # Opening balance bar
        waterfall_data['x'].append(opening_x)
        waterfall_data['y'].append(opening_balance)
        waterfall_data['measure'].append('absolute')
        waterfall_data['text'].append(f"{self.currency_symbol}{opening_balance:,.2f}")
        waterfall_data['hover_data'].append(f"<b>{opening_date_label}</b><br>Opening Balance: {self.currency_symbol}{opening_balance:,.2f}")
        waterfall_data['hover_colors'].append(_blue)

        # Period bars
        running_balance = opening_balance
        for period_key, period_data in sorted_periods:
            if period_data['net_flow'] == 0:
                continue

            waterfall_data['x'].append(period_data['period_date'])
            waterfall_data['y'].append(period_data['net_flow'])
            waterfall_data['measure'].append('relative')

            net_flow = period_data['net_flow']
            running_balance += net_flow
            waterfall_data['text'].append(self._fmt_signed(net_flow))

            income_count = len(period_data['income'])
            expense_count = len(period_data['expenses'])
            income_total = sum(t['amount'] for t in period_data['income'])
            expense_total = sum(abs(t['amount']) for t in period_data['expenses'])
            income_txn_word = 'transaction' if income_count == 1 else 'transactions'
            expense_txn_word = 'transaction' if expense_count == 1 else 'transactions'

            hover_info = (
                f"<b>{period_data['period_label']}</b><br>"
                f"Balance: {self.currency_symbol}{running_balance:,.2f}<br>"
                f"Net Flow: {self._fmt_signed(net_flow)}<br>"
                f"Income: {income_count} {income_txn_word} ({self.currency_symbol}{income_total:,.2f})<br>"
                f"Expenses: {expense_count} {expense_txn_word} ({self.currency_symbol}{expense_total:,.2f})"
            )

            all_period_txns = period_data['income'] + period_data['expenses']
            top_txns = sorted(all_period_txns, key=lambda x: abs(x['amount']), reverse=True)[:3]
            if top_txns:
                hover_info += "<br><br>Top Transactions:"
                for txn in top_txns:
                    hover_info += f"<br>{self._fmt_signed(txn['amount'], commas=False)}: {txn['description']}"

            waterfall_data['hover_data'].append(hover_info)
            waterfall_data['hover_colors'].append(_green if net_flow > 0 else _red)
        total_net_flow = sum(pd['net_flow'] for _, pd in sorted_periods if pd['net_flow'] != 0)
        closing_balance = opening_balance + total_net_flow
        waterfall_data['closing_balance'] = closing_balance

        # Validate closing balance against latest known balance (single-account only).
        # In multi-account mode, balance fields come from different accounts so
        # validation is not meaningful.
        accounts = set(t.get('account', '') for t in transactions)
        multi_account = len(accounts) > 1

        latest_balance = None
        if not multi_account and transactions:
            sorted_txns = sorted(transactions, key=lambda x: x['date'] if isinstance(x['date'], datetime) else datetime.fromisoformat(x['date']))
            for txn in reversed(sorted_txns):
                if txn.get('balance') is not None and txn.get('balance') != 0:
                    latest_balance = txn['balance']
                    break

        waterfall_data['x'].append(closing_x)
        waterfall_data['y'].append(closing_balance)
        waterfall_data['measure'].append('total')
        waterfall_data['text'].append(f"{self.currency_symbol}{closing_balance:,.2f}")

        hover_info = f"<b>{closing_date_label}</b><br>Closing Balance: {self.currency_symbol}{closing_balance:,.2f}<br>Net Change: {self._fmt_signed(total_net_flow)}"
        if latest_balance is not None:
            balance_diff = abs(closing_balance - latest_balance)
            if balance_diff < 0.01:
                hover_info += "<br>✅ Validated against latest transaction balance"
            else:
                hover_info += f"<br>⚠️ Differs from latest balance: {self.currency_symbol}{latest_balance:,.2f}"
        waterfall_data['hover_data'].append(hover_info)
        waterfall_data['hover_colors'].append(_blue)

        return waterfall_data
    
    def _build_traditional_waterfall(self, waterfall_data, aggregation='daily'):
        """Build the traditional waterfall chart with plotly."""
        fig = go.Figure()

        fig.add_trace(go.Waterfall(
            name="Balance Flow",
            orientation="v",
            measure=waterfall_data['measure'],
            x=waterfall_data['x'],
            y=waterfall_data['y'],
            text=waterfall_data['text'],
            textposition="auto",
            connector=waterfall_data['connector'],
            increasing=waterfall_data['increasing'],
            decreasing=waterfall_data['decreasing'],
            totals=waterfall_data['totals'],
            hovertemplate="%{customdata}<extra></extra>",
            customdata=waterfall_data['hover_data'],
            hoverlabel=dict(
                bgcolor=waterfall_data['hover_colors'],
                font=dict(color='#333'),
            ),
        ))

        fig.update_layout(
            template='plotly_white',
            hovermode='closest',
            height=600,
            legend=dict(
                orientation="h",
                yanchor="bottom",
                y=1.02,
                xanchor="right",
                x=1
            ),
            xaxis=dict(
                type='date',
                tickangle=0,
            ),
            yaxis=dict(
                tickprefix=self.currency_symbol,
            ),
            margin=dict(l=60, r=60, t=30, b=60)
        )

        return fig
    
    def _create_empty_chart(self, message):
        """Create empty chart with message."""
        fig = go.Figure()
        fig.add_annotation(
            text=message,
            xref="paper", yref="paper",
            x=0.5, y=0.5, xanchor='center', yanchor='middle',
            showarrow=False, font=dict(size=16)
        )
        fig.update_layout(
            template='plotly_white',
            height=400
        )
        return fig
    
    def _normalize_for_grouping(self, description: str) -> str:
        """
        Normalize a transaction description for grouping.
        
        Removes case sensitivity and punctuation differences, allowing
        'VINCENT'S CLUB' and 'Vincents Club' to be treated as the same
        group while keeping 'VOI UK' and 'VOI TECHNOLOGY UK' separate.
        
        Args:
            description: Raw transaction description
            
        Returns:
            Normalized key (lowercase, no punctuation, collapsed whitespace)
        """
        import re
        desc = description.lower().strip()
        # Remove all non-alphanumeric characters except spaces
        desc = re.sub(r"[^\w\s]", "", desc)
        # Collapse multiple spaces into single space
        desc = re.sub(r"\s+", " ", desc).strip()
        return desc
    
    def _get_smart_category_suggestions(self, description_lower):
        """Smart category suggestions based on keywords and patterns.

        Returns (category_key, subcategory_key) tuples that match the real
        taxonomy defined in rule_categorizer.py CATEGORIES, or None if no
        confident match is found.
        """
        d = description_lower

        # --- Supermarkets (check before food_drink to avoid misclassifying) ---
        if any(k in d for k in ['tesco', 'sainsbury', 'asda', 'morrisons', 'aldi',
                                  'lidl', 'waitrose', 'marks spencer', 'm&s food',
                                  'co-op', 'coop', 'iceland', 'londis']):
            if 'tesco' in d:             return 'supermarkets', 'tesco'
            if 'sainsbury' in d:         return 'supermarkets', 'sainsburys'
            if 'aldi' in d:              return 'supermarkets', 'aldi'
            if 'lidl' in d:              return 'supermarkets', 'lidl'
            if 'morrisons' in d:         return 'supermarkets', 'morrisons'
            if 'asda' in d:              return 'supermarkets', 'asda'
            if 'waitrose' in d:          return 'supermarkets', 'waitrose'
            if 'marks spencer' in d or 'm&s' in d: return 'supermarkets', 'ms_food'
            if 'co-op' in d or 'coop' in d:        return 'supermarkets', 'coop'
            if 'londis' in d:            return 'supermarkets', 'londis'
            return 'supermarkets', 'other_supermarket'

        # --- Food & Drink ---
        cafe_kw     = ['cafe', 'coffee', 'starbucks', 'costa', 'pret', 'nero',
                       'knoops', 'horsebox']
        pub_kw      = ['pub', 'bar', 'inn', 'tavern', 'brewery', 'ale', 'beer',
                       'wetherspoon', 'arms', 'the swan', 'the anchor', 'the bull',
                       'the red lion', 'the white hart']
        takeaway_kw = ['deliveroo', 'just eat', 'uber eats', 'takeaway',
                       'dominos', 'pizza hut', 'kebab', 'chippy']
        restaurant_kw = ['restaurant', 'dining', 'nandos', 'wagamama', 'burger',
                         'mcdonald', 'kfc', 'subway', 'pizza', 'sushi', 'thai',
                         'indian', 'chinese', 'curry', 'shawarma', 'wasabi',
                         'franco manca', 'honest burger', 'itsu']

        if any(k in d for k in cafe_kw):
            return 'food_drink', 'cafes'
        if any(k in d for k in pub_kw):
            return 'food_drink', 'pubs_bars'
        if any(k in d for k in takeaway_kw):
            return 'food_drink', 'takeaways'
        if any(k in d for k in restaurant_kw):
            return 'food_drink', 'restaurants'
        if any(k in d for k in ['food', 'lunch', 'dinner', 'breakfast', 'meal',
                                  'sandwich', 'bakery', 'deli', 'eatery', 'snack']):
            return 'food_drink', 'other_food'

        # --- Transport ---
        if any(k in d for k in ['petrol', 'fuel', 'diesel', 'shell', 'esso',
                                  'texaco', 'gulf', 'bp ']):
            return 'transport', 'fuel'
        if any(k in d for k in ['uber', 'bolt', 'freenow', 'addison lee',
                                  'taxi', 'cab ']):
            return 'transport', 'taxi'
        if any(k in d for k in ['tfl', 'transport for london', 'trainline',
                                  'railway', 'gwr', 'lner', 'avanti', 'southeastern',
                                  'southern rail', 'rail', 'train']):
            return 'transport', 'train'
        if any(k in d for k in ['parking', 'ncp', 'ringgo', 'ringo']):
            return 'transport', 'parking'
        if any(k in d for k in ['bike', 'bicycle', 'cycle']):
            return 'transport', 'bike'
        if any(k in d for k in ['hertz', 'avis', 'enterprise', 'rent a car']):
            return 'transport', 'rental'

        # --- Shopping ---
        if 'amazon' in d or 'amzn' in d:
            return 'shopping', 'amazon'
        if any(k in d for k in ['primark', 'h&m', 'zara', 'next ', 'tkmaxx',
                                  'tk maxx', 'gap ', 'uniqlo']):
            return 'shopping', 'clothing'
        if any(k in d for k in ['currys', 'pc world', 'apple store', 'apple.com']):
            return 'shopping', 'electronics'
        if any(k in d for k in ['argos', 'john lewis', 'ikea', 'wilko',
                                  'home bargains', 'b&m']):
            return 'shopping', 'general_retail'

        # --- Bills & Utilities ---
        if any(k in d for k in ['british gas', 'edf', 'octopus', 'eon ',
                                  'bulb', 'utilita', 'energy']):
            return 'bills_utilities', 'energy'
        if any(k in d for k in ['thames water', 'severn trent', 'anglian water',
                                  'united utilities', 'water']):
            return 'bills_utilities', 'water'
        if any(k in d for k in ['vodafone', 'ee limited', 'o2 ', 'three ',
                                  'giffgaff', 'virgin mobile']):
            return 'bills_utilities', 'phone'
        if any(k in d for k in ['broadband', 'bt ', 'sky ', 'virgin media',
                                  'talktalk', 'plusnet']):
            return 'bills_utilities', 'broadband'
        if 'tv licence' in d or 'tvlicence' in d:
            return 'bills_utilities', 'tv_licence'
        if 'council tax' in d:
            return 'housing', 'council_tax'

        # --- Subscriptions ---
        if any(k in d for k in ['netflix', 'spotify', 'disney', 'apple tv',
                                  'amazon prime', 'now tv', 'youtube premium']):
            return 'subscriptions', 'streaming'
        if any(k in d for k in ['pure gym', 'david lloyd', 'gym', 'fitness']):
            return 'subscriptions', 'gym'
        if any(k in d for k in ['google play', 'apple.com/bill', 'app store']):
            return 'subscriptions', 'apps'

        # --- Health & Personal ---
        if any(k in d for k in ['pharmacy', 'chemist', 'boots', 'lloyds pharmacy',
                                  'superdrug', 'prescription']):
            return 'health_personal', 'pharmacy'
        if any(k in d for k in ['dentist', 'dental', 'bupa dental']):
            return 'health_personal', 'dentist'
        if any(k in d for k in ['optician', 'specsavers', 'vision express']):
            return 'health_personal', 'optician'
        if any(k in d for k in ['barber', 'hairdress', 'salon', 'haircut']):
            return 'health_personal', 'hairdresser'
        if any(k in d for k in ['doctor', 'hospital', 'nhs', 'medical', 'clinic',
                                  'physio', 'nuffield']):
            return 'health_personal', 'other_health'

        # --- Entertainment ---
        if any(k in d for k in ['odeon', 'vue', 'cineworld', 'cinema', 'picturehouse']):
            return 'entertainment', 'cinema'
        if any(k in d for k in ['ticketmaster', 'eventbrite', 'skiddle', 'seetickets']):
            return 'entertainment', 'events'
        if any(k in d for k in ['golf', 'tennis', 'squash', 'football', 'cricket',
                                  'rugby', 'swimming', 'sport']):
            return 'entertainment', 'sports'

        # --- Travel ---
        if any(k in d for k in ['hotel', 'airbnb', 'booking.com', 'hotels.com']):
            return 'travel_holidays', 'hotels'
        if any(k in d for k in ['ryanair', 'easyjet', 'british airways', 'flight',
                                  'heathrow', 'gatwick', 'stansted']):
            return 'travel_holidays', 'flights'

        return None
    
    def _apply_categorization(self, normalized_key, category, subcategory):
        """Apply categorization to all transactions matching the normalised description.
        
        Args:
            normalized_key: The normalised description key to match on
            category: New category to apply
            subcategory: New subcategory to apply
        """
        return self._apply_categorization_to_txns(
            txn_ids=None,
            normalized_key=normalized_key,
            category=category,
            subcategory=subcategory,
            only_uncategorized=True,
        )

    def _apply_categorization_to_txns(self, txn_ids, normalized_key, category,
                                       subcategory, only_uncategorized=False):
        """Apply categorization to specific transactions or a description group.

        Two modes:
        * **By txn_ids** (when *txn_ids* is a non-empty list): override the
          exact transactions listed, regardless of their current category.
        * **By normalised description** (when *txn_ids* is ``None``/empty):
          match on ``_normalize_for_grouping(description) == normalized_key``
          and optionally restrict to uncategorized transactions.

        Both modes persist:
        1. Per-transaction overrides (survive reprocessing, highest priority)
        2. Description-level corrections in ``user_feedback.json`` (auto-
           categorise future transactions with the same description)
        3. Updated ``all_categorized_transactions.json``
        """
        try:
            targets = []
            raw_descriptions_seen = set()

            if txn_ids:
                id_set = set(txn_ids)
                for t in self.categorized_data:
                    if t.get('txn_id') in id_set:
                        targets.append(t)
                        raw_descriptions_seen.add(t.get('description', '').strip())
            else:
                for t in self.categorized_data:
                    if only_uncategorized and t.get('category', '').lower() not in ('other', 'uncategorized'):
                        continue
                    raw_desc = t.get('description', '').strip()
                    if self._normalize_for_grouping(raw_desc) == normalized_key:
                        targets.append(t)
                        raw_descriptions_seen.add(raw_desc)

            if not targets:
                return {'success': False, 'error': 'No matching transactions found'}

            # ------ mutate in-memory + build override batch ------
            override_batch = []
            corrections_to_save = []
            saved_raw_descriptions = set()

            for txn in targets:
                orig_cat = txn.get('category', 'other')
                orig_subcat = txn.get('subcategory', 'unknown')

                txn['category'] = category
                txn['subcategory'] = subcategory or 'unknown'
                txn['categorization_method'] = 'user_override'
                txn['user_corrected'] = True
                txn['correction_timestamp'] = datetime.now().isoformat()

                # Per-transaction override
                if txn.get('txn_id'):
                    override_batch.append({
                        'txn_id': txn['txn_id'],
                        'category': category,
                        'subcategory': subcategory or 'unknown',
                        'original_category': str(orig_cat),
                        'original_subcategory': str(orig_subcat),
                    })

                # Description-level correction (one per distinct raw description)
                raw_desc = txn.get('description', '').strip()
                if raw_desc not in saved_raw_descriptions:
                    txn_date = txn.get('date', '')
                    txn_date_str = txn_date.isoformat() if isinstance(txn_date, datetime) else str(txn_date or '')
                    corrections_to_save.append({
                        'description': raw_desc,
                        'original_category': str(orig_cat),
                        'original_subcategory': str(orig_subcat),
                        'new_category': str(category),
                        'new_subcategory': str(subcategory or 'unknown'),
                        'date': txn_date_str,
                        'amount': txn.get('amount', 0),
                    })
                    saved_raw_descriptions.add(raw_desc)

            # ------ persist ------
            self._save_categorized_data()

            # Per-transaction overrides
            if override_batch and hasattr(self, '_override_store'):
                self._override_store.set_batch(override_batch)
                self._override_store.save()

            # Description-level corrections (user_feedback.json)
            try:
                from .user_feedback import UserFeedbackManager
                feedback_manager = UserFeedbackManager()
                feedback_manager.save_user_corrections(corrections_to_save)
            except Exception as e:
                logger.warning(f"Could not persist description-level corrections: {e}")

            return {'success': True, 'count': len(targets)}

        except Exception as e:
            logger.error(f"Error applying categorization: {e}")
            return {'success': False, 'error': f'Error: {str(e)}'}
    
    def _save_categorized_data(self):
        """Save the updated categorized data back to the file."""
        try:
            categorized_path = config.get('data.categorized', './data/categorized')
            file_path = os.path.join(categorized_path, 'all_categorized_transactions.json')
            
            # Convert datetime objects to ISO strings for JSON serialization
            data_to_save = []
            for txn in self.categorized_data:
                txn_copy = txn.copy()
                if isinstance(txn_copy['date'], datetime):
                    txn_copy['date'] = txn_copy['date'].isoformat()
                data_to_save.append(txn_copy)
            
            with open(file_path, 'w') as f:
                json.dump(data_to_save, f, indent=2)
                
            logger.info(f"Saved {len(data_to_save)} transactions to {file_path}")
            return True
            
        except Exception as e:
            logger.error(f"Error saving categorized data: {e}")
            return False
    
    def create_transactions_table(self, transactions: List[Dict], sort_by_date: bool = True) -> html.Table:
        """Create transactions table."""
        if not transactions:
            return html.P("No transactions to display")
        
        if sort_by_date:
            # Ensure dates are datetime objects and sort by date (most recent first)
            for txn in transactions:
                if isinstance(txn['date'], str):
                    try:
                        txn['date'] = datetime.fromisoformat(txn['date'])
                    except:
                        # Fallback for any problematic date strings
                        txn['date'] = datetime.strptime(txn['date'], '%Y-%m-%d %H:%M:%S')
            
            sorted_transactions = sorted(transactions, key=lambda x: x['date'], reverse=True)
        else:
            # Use transactions as-is (assume already sorted)
            sorted_transactions = transactions
        
        header = html.Thead([
            html.Tr([
                html.Th([
                    dbc.Button([
                        html.I(className="fas fa-calendar-alt me-1"),
                        "Date",
                        html.I(className="fas fa-sort ms-1", style={"opacity": "0.6"})
                    ], 
                    id="sort-date-btn",
                    color="link", 
                    className="text-decoration-none p-0 text-dark fw-bold",
                     style={"border": "none", "background": "none"}
                     )
                 ]),
                 html.Th([
                     dbc.Button([
                         html.I(className="fas fa-credit-card me-1"),
                         "Payment Method",
                         html.I(className="fas fa-sort ms-1", style={"opacity": "0.6"})
                     ], 
                     id="sort-payment-method-btn",
                     color="link", 
                     className="text-decoration-none p-0 text-dark fw-bold",
                     style={"border": "none", "background": "none"}
                     )
                 ]),
                 html.Th([
                     dbc.Button([
                         html.I(className="fas fa-align-left me-1"),
                        "Description",
                        html.I(className="fas fa-sort ms-1", style={"opacity": "0.6"})
                    ], 
                    id="sort-description-btn",
                    color="link", 
                    className="text-decoration-none p-0 text-dark fw-bold",
                    style={"border": "none", "background": "none"}
                    )
                ]),
                html.Th([
                    dbc.Button([
                        html.I(className="fas fa-tags me-1"),
                        "Category",
                        html.I(className="fas fa-sort ms-1", style={"opacity": "0.6"})
                    ], 
                    id="sort-category-btn",
                    color="link", 
                    className="text-decoration-none p-0 text-dark fw-bold",
                    style={"border": "none", "background": "none"}
                    )
                ]),
                html.Th([
                    dbc.Button([
                        html.I(className="fas fa-pound-sign me-1"),
                        "Amount",
                        html.I(className="fas fa-sort ms-1", style={"opacity": "0.6"})
                    ], 
                    id="sort-amount-btn",
                    color="link", 
                    className="text-decoration-none p-0 text-dark fw-bold",
                    style={"border": "none", "background": "none"}
                    )
                ], className="text-end")
            ])
        ])
        
        rows = []
        for transaction in sorted_transactions:
            amount = transaction['amount']
            amount_class = "text-success fw-bold" if amount > 0 else "text-danger fw-bold"
            amount_str = f"{self.currency_symbol}{abs(amount):,.2f}"
            
            # Enhanced category display with subcategory
            cat_key = transaction.get('category', 'unknown')
            subcat_key = transaction.get('subcategory', '')
            category = self._cat_name(cat_key)
            
            if subcat_key and subcat_key.lower() != 'unknown':
                category_display = html.Div([
                    html.Strong(category),
                    html.Br(),
                    html.Small(self._subcat_name(cat_key, subcat_key), className="text-muted")
                ])
            else:
                category_display = html.Strong(category)
            
            # Truncate long descriptions with tooltip (reduced to 50 chars to accommodate payment method column)
            description = transaction['description']
            reference = transaction.get('reference', None)
            
            # Build full text for tooltip
            full_tooltip = description
            if reference:
                full_tooltip = f"{description} | {reference}"
            
            # Main description (truncate if needed)
            if len(description) > 50:
                desc_element = html.Span(
                    description[:50] + "...",
                    title=full_tooltip
                )
            else:
                desc_element = html.Span(description, title=full_tooltip)
            
            # Build description display with reference underneath
            if reference:
                description_display = html.Div([
                    desc_element,
                    html.Br(),
                    html.Small(reference, className="text-muted")
                ])
            else:
                description_display = desc_element
            
            # Get payment method display
            payment_method_display = self.get_payment_method_display(transaction)

            # Edit button for re-categorization (only if txn_id exists)
            txn_id = transaction.get('txn_id', '')
            if txn_id:
                edit_btn = dbc.Button(
                    "edit",
                    id={'type': 'txn-edit-btn', 'index': txn_id},
                    size="sm", color="link", className="p-0 ms-1",
                    style={'fontSize': '0.75em'},
                )
                cat_cell = html.Div([category_display, edit_btn],
                                    className="d-flex align-items-start justify-content-between")
            else:
                cat_cell = category_display

            row = html.Tr([
                html.Td(
                    transaction['date'].strftime('%b %d, %Y'),
                    className="text-nowrap"
                ),
                html.Td(payment_method_display, className="text-nowrap"),
                html.Td(description_display),
                html.Td(cat_cell),
                html.Td(amount_str, className=f"{amount_class} text-end text-nowrap")
            ])
            rows.append(row)
        
        body = html.Tbody(rows)
        
        return dbc.Table([header, body], striped=True, bordered=True, hover=True, size="sm")
    
    def get_payment_method_display(self, transaction) -> str:
        """Convert payment method code to human-readable format."""
        # Payment method mappings (from HSBC parser)
        PAYMENT_METHOD_MEANINGS = {
            # Payments & transfers
            'FP': 'Faster Payment', 'FPS': 'Faster Payment Service', 'FPI': 'Faster Payment In',
            'FPO': 'Faster Payment Out', 'TRF': 'Transfer', 'TFR': 'Transfer', 'BP': 'Bill Payment',
            'OBP': 'Open Banking Payment', 'IBP': 'Inter-branch Payment', 'ITL': 'International Transfer',
            'CHAPS': 'Same-day Large Transfer', 'CHP': 'Same-day Large Transfer',
            
            # Regular payments
            'DD': 'Direct Debit', 'DDR': 'Direct Debit Return', 'SO': 'Standing Order', 
            'STO': 'Standing Order', 'BACS': 'Salary or Business Payment',
            
            # Card & retail
            'POS': 'Card Payment at Shop', 'VIS': 'Visa Transaction', 'MC': 'Mastercard Transaction',
            ')))': 'Contactless Payment', 'CSH': 'Cash',
            
            # Banking operations  
            'CR': 'Credit', 'DR': 'Debit', 'CHG': 'Charge', 'INT': 'Interest',
            'ATM': 'Cash Machine', 'DEP': 'Deposit', 'CHQ': 'Cheque'
        }
        
        # Handle both transaction dict and direct payment_method string (backward compatibility)
        if isinstance(transaction, dict):
            payment_method = transaction.get('payment_method')
            description = transaction.get('description', '')
        else:
            # If just a string is passed (backward compatibility)
            payment_method = transaction
            description = ''
        
        # If payment_method is available and not null, use it
        if payment_method:
            return PAYMENT_METHOD_MEANINGS.get(payment_method, payment_method)
        
        # If payment_method is null/empty, try to extract from description
        if description:
            # Split by newlines and check first part for payment method codes
            desc_parts = description.split('\n')
            if len(desc_parts) > 1:
                first_part = desc_parts[0].strip()
                if first_part in PAYMENT_METHOD_MEANINGS:
                    return PAYMENT_METHOD_MEANINGS[first_part]
        
        return "Unknown"
    
    def create_analytics_tab(self, filtered_data):
        """Create the analytics tab content."""
        # Store filtered data for callback access
        self._current_filtered_data = filtered_data
        
        # Income & Expenses chart (callback-driven with weekly/monthly toggle)
        income_expenses_fig = self.create_income_expenses_chart(filtered_data, 'monthly')
        
        # Category trends chart
        category_trends_fig = self.create_category_trends_chart(filtered_data)
        
        # Daily waterfall chart
        daily_waterfall_fig = self.create_daily_waterfall_chart(filtered_data)
        
        # Transactions table - sort first, then take top 50 most recent
        # Ensure dates are datetime objects for proper sorting
        for txn in filtered_data:
            if isinstance(txn['date'], str):
                try:
                    txn['date'] = datetime.fromisoformat(txn['date'])
                except:
                    # Fallback for any problematic date strings
                    txn['date'] = datetime.strptime(txn['date'], '%Y-%m-%d %H:%M:%S')
        
        sorted_filtered_data = sorted(filtered_data, key=lambda x: x['date'], reverse=True)
        transactions_table = self.create_transactions_table(sorted_filtered_data[:50], sort_by_date=False)  # Show 50 most recent
        
        return html.Div([
            # Charts
            dbc.Row([
                dbc.Col([
                    dbc.Card([
                        dbc.CardHeader([
                            dbc.Row([
                                dbc.Col(html.H5("Income & Expenses", className="mb-0"), width=8),
                                dbc.Col(dbc.ButtonGroup([
                                    dbc.Button("Weekly", id="income-exp-weekly-btn", color="outline-primary", size="sm", n_clicks=0),
                                    dbc.Button("Monthly", id="income-exp-monthly-btn", color="primary", size="sm", n_clicks=0),
                                ], size="sm", className="float-end"), width=4)
                            ], align="center")
                        ]),
                        dbc.CardBody([
                            dcc.Graph(id="income-expenses-chart", figure=income_expenses_fig)
                        ])
                    ])
                ], width=12),
            ], className="mb-4"),
            
            dbc.Row([
                dbc.Col([
                    dbc.Card([
                        dbc.CardHeader("Monthly Category Breakdown"),
                        dbc.CardBody([
                            dcc.Graph(figure=category_trends_fig)
                        ])
                    ])
                ], width=12),
            ], className="mb-4"),
            
            # Daily waterfall chart - full width
             dbc.Row([
                 dbc.Col([
                     dbc.Card([
                         dbc.CardHeader([
                             dbc.Row([
                                 dbc.Col([
                                     html.H5("Transaction Waterfall", className="mb-0")
                                 ], width=8),
                                 dbc.Col([
                                     dbc.ButtonGroup([
                                         dbc.Button("Daily", id="waterfall-daily-btn", color="primary", size="sm", n_clicks=0),
                                         dbc.Button("Weekly", id="waterfall-weekly-btn", color="outline-primary", size="sm", n_clicks=0), 
                                         dbc.Button("Monthly", id="waterfall-monthly-btn", color="outline-primary", size="sm", n_clicks=0)
                                     ], size="sm", className="float-end")
                                 ], width=4)
                             ])
                         ]),
                          dbc.CardBody([
                              # Date range preset buttons - Dynamic based on aggregation
                              dbc.Row([
                                  dbc.Col([
                                      html.Label("Quick Range:", className="fw-bold"),
                                      html.Div(id='waterfall-preset-buttons')
                                  ], width=8),
                                  dbc.Col([], width=4)  # Spacer for alignment
                              ], className="mb-3"),
                              
                              # Custom date range picker
                              dbc.Row([
                                  dbc.Col([
                                      html.Label("Custom Range:", className="fw-bold"),
                                      dcc.DatePickerRange(
                                          id='waterfall-date-range',
                                          display_format='YYYY-MM-DD',
                                          style={'marginLeft': '8px'}
                                      )
                                  ], width=12),
                              ], className="mb-3"),
                              
                              dcc.Graph(id="daily-waterfall-chart", figure=daily_waterfall_fig),
                              
                              # Store for current aggregation type and date range
                              dcc.Store(id='waterfall-agg-store', data='daily'),
                              dcc.Store(id='waterfall-date-range-store', data={})
                          ])
                     ])
                 ], width=12),
             ], className="mb-4"),
            
            # Transaction table with search functionality
            dbc.Row([
                dbc.Col([
                    dbc.Card([
                        dbc.CardHeader([
                            "📋 Recent Transactions",
                            html.Small(f" ({min(50, len(filtered_data))}/{len(filtered_data)} shown)", className="text-muted ms-2")
                        ]),
                        dbc.CardBody([
                            # Search/filter controls
                            dbc.Row([
                                dbc.Col([
                                    dbc.InputGroup([
                                        dbc.InputGroupText([
                                            html.I(className="fas fa-search")
                                        ]),
                                        dbc.Input(
                                            id="transaction-search",
                                            placeholder="Search transactions by description...",
                                            type="text",
                                            style={'fontSize': '0.9em'}
                                        )
                                    ], size="sm")
                                ], width=6),
                                dbc.Col([
                                    dbc.Select(
                                        id="transaction-category-filter",
                                        options=[
                                            {"label": "All Categories", "value": "all"},
                                            {"label": "Income Only", "value": "income"},
                                            {"label": "Expenses Only", "value": "expenses"}
                                        ] + [
                                            {"label": self._cat_name(cat), "value": cat} 
                                            for cat in sorted(set(t.get('category', 'unknown') for t in filtered_data))
                                        ],
                                        value="all",
                                        size="sm",
                                        style={'fontSize': '0.9em'}
                                    )
                                ], width=4),
                                dbc.Col([
                                    html.Small([
                                        "💡 Tip: Hover over truncated descriptions for full text"
                                    ], className="text-muted")
                                ], width=2)
                            ], className="mb-3"),
                            
                            # Enhanced table with better styling - dynamic filtering
                            html.Div(id='filtered-transactions-table', children=[
                                transactions_table
                            ], style={
                                'maxHeight': '500px',
                                'overflowY': 'auto',
                                'border': '1px solid #dee2e6',
                                'borderRadius': '0.375rem'
                            }),
                            
                            # Hidden data stores for sorting state
                            dcc.Store(id='sort-column-store', data=None),
                            dcc.Store(id='sort-direction-store', data='desc')
                        ])
                    ])
                ], width=12)
            ])
        ])
    
    def create_categories_tab(self, filtered_data):
        """Create the Categories tab with monthly stacked bar charts.

        Shows spending AND income broken down by category per month.
        Each category is a separate trace that can be toggled via the Plotly legend.
        Below the main chart, individual subcategory charts per category are shown.
        """
        from collections import defaultdict

        if not filtered_data:
            return dbc.Alert("No transaction data available for the selected period.", color="info")

        # ----- aggregate by (month, category) for both income and expenses -----
        monthly_expense_cat = defaultdict(lambda: defaultdict(float))
        monthly_income_cat = defaultdict(lambda: defaultdict(float))
        monthly_expense_subcat = defaultdict(lambda: defaultdict(float))
        monthly_income_subcat = defaultdict(lambda: defaultdict(float))
        expense_cat_totals = defaultdict(float)
        income_cat_totals = defaultdict(float)

        for t in filtered_data:
            d = t.get('date', '')
            month_key = d.strftime('%Y-%m') if hasattr(d, 'strftime') else str(d)[:7]
            cat = t.get('category', 'uncategorized')
            subcat = t.get('subcategory', 'unknown')
            amt = t['amount']
            if amt < 0:
                monthly_expense_cat[month_key][cat] += abs(amt)
                monthly_expense_subcat[month_key][f"{cat}|{subcat}"] += abs(amt)
                expense_cat_totals[cat] += abs(amt)
            else:
                monthly_income_cat[month_key][cat] += amt
                monthly_income_subcat[month_key][f"{cat}|{subcat}"] += amt
                income_cat_totals[cat] += amt

        all_months = sorted(set(list(monthly_expense_cat.keys()) + list(monthly_income_cat.keys())))

        # ----- MAIN: combined monthly spending + income stacked bar chart -----
        # Spending is positive (stacked upwards), income is negative (stacked downwards)
        top_expense_cats = [c for c, _ in sorted(expense_cat_totals.items(), key=lambda x: x[1], reverse=True)]
        top_income_cats = [c for c, _ in sorted(income_cat_totals.items(), key=lambda x: x[1], reverse=True)]

        main_fig = go.Figure()

        # Expense traces (positive)
        for cat in top_expense_cats:
            values = [monthly_expense_cat[m].get(cat, 0) for m in all_months]
            main_fig.add_trace(go.Bar(
                x=all_months, y=values,
                name=self._cat_name(cat),
                hovertemplate=(
                    f"<b>{self._cat_name(cat)}</b><br>"
                    "Month: %{x}<br>"
                    f"Spent: {self.currency_symbol}%{{y:,.2f}}<extra></extra>"
                ),
            ))

        # Income traces (negative direction)
        for cat in top_income_cats:
            raw_values = [monthly_income_cat[m].get(cat, 0) for m in all_months]
            neg_values = [-v for v in raw_values]
            main_fig.add_trace(go.Bar(
                x=all_months, y=neg_values,
                name=f"{self._cat_name(cat)} (income)",
                marker_pattern_shape="/",
                hovertemplate=(
                    f"<b>{self._cat_name(cat)} (income)</b><br>"
                    "Month: %{x}<br>"
                    f"Received: {self.currency_symbol}%{{customdata:,.2f}}<extra></extra>"
                ),
                customdata=raw_values,
            ))

        main_fig.update_layout(
            barmode='relative',
            xaxis_title='Month',
            yaxis_title=f'Amount ({self.currency_symbol})',
            yaxis_tickformat=f'{self.currency_symbol},.0f',
            template='plotly_white',
            height=550,
            legend=dict(orientation='h', yanchor='bottom', y=1.02, xanchor='right', x=1),
        )

        # ----- PER-CATEGORY subcategory charts (half-width, two per row) -----
        subcat_cards = []
        # Combine expense + income categories, ordered by total magnitude
        all_cats_magnitude = defaultdict(float)
        for cat, total in expense_cat_totals.items():
            all_cats_magnitude[cat] += total
        for cat, total in income_cat_totals.items():
            all_cats_magnitude[cat] += total
        ordered_cats = [c for c, _ in sorted(all_cats_magnitude.items(), key=lambda x: x[1], reverse=True)]

        for cat in ordered_cats:
            # Gather subcategory data for this category (both expense and income)
            sub_keys_expense = sorted(set(
                k for m in all_months for k in monthly_expense_subcat[m]
                if k.startswith(f"{cat}|")
            ))
            sub_keys_income = sorted(set(
                k for m in all_months for k in monthly_income_subcat[m]
                if k.startswith(f"{cat}|")
            ))

            if not sub_keys_expense and not sub_keys_income:
                continue

            cat_fig = go.Figure()

            # Expense subcategories (positive bars, shown as spending)
            for sk in sub_keys_expense:
                _, sc = sk.split('|', 1)
                values = [monthly_expense_subcat[m].get(sk, 0) for m in all_months]
                if sum(values) == 0:
                    continue
                cat_fig.add_trace(go.Bar(
                    x=all_months, y=values,
                    name=self._subcat_name(cat, sc),
                    hovertemplate=(
                        f"<b>{self._subcat_name(cat, sc)}</b><br>"
                        "Month: %{x}<br>"
                        f"Spent: {self.currency_symbol}%{{y:,.2f}}<extra></extra>"
                    ),
                ))

            # Income subcategories (negative direction to distinguish)
            for sk in sub_keys_income:
                _, sc = sk.split('|', 1)
                values = [monthly_income_subcat[m].get(sk, 0) for m in all_months]
                if sum(values) == 0:
                    continue
                cat_fig.add_trace(go.Bar(
                    x=all_months, y=[-v for v in values],
                    name=f"{self._subcat_name(cat, sc)} (income)",
                    marker_pattern_shape="/",
                    hovertemplate=(
                        f"<b>{self._subcat_name(cat, sc)} (income)</b><br>"
                        "Month: %{x}<br>"
                        f"Received: {self.currency_symbol}%{{customdata:,.2f}}<extra></extra>"
                    ),
                    customdata=values,
                ))

            cat_fig.update_layout(
                barmode='relative',
                xaxis_title='',
                yaxis_title=f'{self.currency_symbol}',
                yaxis_tickformat=f'{self.currency_symbol},.0f',
                template='plotly_white',
                height=350,
                margin=dict(l=50, r=20, t=30, b=40),
                legend=dict(orientation='h', yanchor='bottom', y=1.02, xanchor='right', x=1),
                showlegend=True,
            )

            subcat_cards.append(
                dbc.Col([
                    dbc.Card([
                        dbc.CardHeader(html.Strong(self._cat_name(cat))),
                        dbc.CardBody([dcc.Graph(figure=cat_fig, config={'displayModeBar': False})], className="p-2"),
                    ], className="mb-3"),
                ], md=6)
            )

        # ----- assemble layout -----
        children = [
            html.H5("Monthly Spending & Income by Category", className="mb-2"),
            dbc.Card([
                dbc.CardBody([dcc.Graph(figure=main_fig)])
            ], className="mb-4"),
        ]

        if subcat_cards:
            children.append(html.H5("Subcategory Breakdown", className="mb-2"))
            # Arrange cards in rows of 2
            for i in range(0, len(subcat_cards), 2):
                row_cards = subcat_cards[i:i+2]
                children.append(dbc.Row(row_cards, className="gx-3"))

        return html.Div(children)
    
    def create_review_uncategorized_tab(self, filtered_data):
        """Create the review uncategorized transactions tab.

        Groups uncategorized transactions by normalized description.  Each group
        shows a compact header row with category/subcategory selectors and an
        expand button that reveals individual transactions with checkboxes for
        per-transaction override.
        """
        other_transactions = [t for t in filtered_data
                              if t.get('category', '').lower() in ('other', 'uncategorized')]

        if not other_transactions:
            return dbc.Alert("No uncategorized transactions. Your rules are working well.", color="success")

        # ----- group by normalised description -----
        from collections import defaultdict
        normalized_groups = defaultdict(list)
        raw_desc_counts = defaultdict(lambda: defaultdict(int))

        for txn in other_transactions:
            raw_desc = txn['description'].strip()
            norm = self._normalize_for_grouping(raw_desc)
            normalized_groups[norm].append(txn)
            raw_desc_counts[norm][raw_desc] += 1

        # pick most frequent raw description as the display label per group
        group_display_labels = {}
        for norm_desc, raw_counts in raw_desc_counts.items():
            group_display_labels[norm_desc] = max(raw_counts.items(), key=lambda x: x[1])[0]

        # ----- category taxonomy for dropdowns -----
        from .rule_categorizer import RuleCategorizer
        categories = RuleCategorizer.get_categories()

        category_options = []
        subcategory_lookup = {}

        for cat_key, cat_data in categories.items():
            if cat_key.lower() == 'other':
                continue
            category_options.append({'label': self._cat_name(cat_key), 'value': cat_key})
            if 'subcategories' in cat_data:
                subcategory_lookup[cat_key] = [
                    {'label': self._subcat_name(cat_key, sk), 'value': sk}
                    for sk in cat_data['subcategories']
                ]
        category_options.sort(key=lambda x: x['label'])

        # ----- suggestion helper -----
        # Build lookup dicts ONCE so suggestions are O(1) per group instead
        # of O(N) per group (which caused O(G*N) total).
        _categorized_by_desc = {}   # exact match: normalized desc -> (cat, subcat)
        _categorized_by_substr = {} # for substring fallback
        for txn in filtered_data:
            cat = txn.get('category', '').lower()
            if cat in ('other', 'uncategorized'):
                continue
            norm = txn['description'].lower().strip()
            if norm not in _categorized_by_desc:
                _categorized_by_desc[norm] = (txn.get('category'), txn.get('subcategory'))
            if len(norm) > 5 and norm not in _categorized_by_substr:
                _categorized_by_substr[norm] = (txn.get('category'), txn.get('subcategory'))

        def get_suggested_categorization(description):
            desc_lower = description.lower().strip()
            # Pass 1 — exact match
            if desc_lower in _categorized_by_desc:
                return _categorized_by_desc[desc_lower]
            # Pass 2 — keyword-rule match
            smart = self._get_smart_category_suggestions(desc_lower)
            if smart:
                return smart
            # Pass 3 — substring match (using prebuilt dict)
            if len(desc_lower) > 5:
                for known_desc, result in _categorized_by_substr.items():
                    if desc_lower in known_desc or known_desc in desc_lower:
                        return result
            return None, None

        # ----- build group cards -----
        group_cards = []
        group_descriptions = {}
        group_txnids = {}
        group_category_data = {}
        group_id = 0

        # Sort by largest total magnitude of amounts (not by count)
        sorted_groups = sorted(normalized_groups.items(),
                               key=lambda x: sum(abs(t['amount']) for t in x[1]),
                               reverse=True)

        # Cap the number of rendered groups to avoid DOM overload.
        MAX_GROUPS = 100
        displayed_groups = sorted_groups[:MAX_GROUPS]
        hidden_count = max(0, len(sorted_groups) - MAX_GROUPS)

        for normalized_desc, txn_group in displayed_groups:
            group_id += 1
            group_descriptions[group_id] = normalized_desc
            group_txnids[str(group_id)] = [t.get('txn_id') for t in txn_group if t.get('txn_id')]

            count = len(txn_group)
            total_amount = sum(t['amount'] for t in txn_group)
            display_description = group_display_labels[normalized_desc]
            suggested_cat, suggested_subcat = get_suggested_categorization(display_description)
            group_category_data[str(group_id)] = suggested_cat

            total_magnitude = sum(abs(t['amount']) for t in txn_group)
            amount_str = f"{self.currency_symbol}{abs(total_amount):,.2f}"
            amount_prefix = "-" if total_amount < 0 else "+"
            amount_color = "text-danger" if total_amount < 0 else "text-success"
            desc_display = display_description[:50] + "..." if len(display_description) > 50 else display_description

            # Collect unique references and accounts for context
            refs = set()
            accts = set()
            pmethods = set()
            for t in txn_group:
                if t.get('reference'):
                    refs.add(t['reference'].strip())
                if t.get('account'):
                    accts.add(t['account'])
                if t.get('payment_method'):
                    pmethods.add(t['payment_method'])
            ref_str = " / ".join(sorted(refs)[:3]) if refs else None
            acct_str = ", ".join(sorted(accts))
            pmethod_str = ", ".join(sorted(pmethods))

            # suggestion badge
            if suggested_cat:
                sug_label = f"{self._cat_name(suggested_cat)} > {self._subcat_name(suggested_cat, suggested_subcat)}"
                sug_badge = dbc.Badge(sug_label, color="success", className="ms-2", pill=True)
            else:
                sug_badge = dbc.Badge("No suggestion", color="secondary", className="ms-2", pill=True)

            # ----- individual transaction checklist options -----
            checklist_options = []
            for txn in sorted(txn_group, key=lambda t: t.get('date', '')):
                tid = txn.get('txn_id', '')
                d = txn.get('date', '')
                date_str = d.strftime('%Y-%m-%d') if hasattr(d, 'strftime') else str(d)[:10]
                amt = txn.get('amount', 0)
                amt_sign = "+" if amt > 0 else "-"
                ref = txn.get('reference', '') or ''
                desc = txn.get('description', '')
                acct = txn.get('account', '')
                # Format: date | account | ref | description | amount
                parts = [date_str]
                if acct:
                    parts.append(f"[{acct[:10]}]")
                if ref:
                    parts.append(f"ref:{ref[:20]}")
                parts.append(desc[:40])
                parts.append(f"{amt_sign}{self.currency_symbol}{abs(amt):,.2f}")
                label = "   ".join(parts)
                if tid:
                    checklist_options.append({'label': label, 'value': tid})

            detail_section = dbc.Collapse(
                dbc.Card([
                    dbc.CardBody([
                        dcc.Checklist(
                            id={'type': 'group-select-all', 'index': group_id},
                            options=[{'label': 'Select all', 'value': 'all'}],
                            value=[],
                            style={'fontWeight': 'bold', 'marginBottom': '6px'},
                        ),
                        dcc.Checklist(
                            id={'type': 'group-checklist', 'index': group_id},
                            options=checklist_options,
                            value=[],
                            style={'fontFamily': 'monospace', 'fontSize': '0.85em'},
                            labelStyle={'display': 'block', 'padding': '2px 0'},
                        ),
                    ])
                ], className="border-0"),
                id={'type': 'group-detail-collapse', 'index': group_id},
                is_open=False,
            )

            card = dbc.Card([
                dbc.CardBody([
                    dbc.Row([
                        # Description + ref + count + expand
                        dbc.Col([
                            html.Div([
                                dbc.Button(
                                    "Show",
                                    id={'type': 'group-expand-btn', 'index': group_id},
                                    size="sm", color="link", className="p-0 me-2",
                                ),
                                html.Strong(desc_display, title=display_description),
                                html.Span(f"  ({count})", className="text-muted"),
                                sug_badge,
                            ], className="d-flex align-items-center flex-wrap"),
                            # Second line: reference, account, payment method
                            html.Div([
                                html.Small(
                                    " | ".join(filter(None, [
                                        f"Ref: {ref_str}" if ref_str else None,
                                        acct_str,
                                        f"({pmethod_str})" if pmethod_str else None,
                                    ])),
                                    className="text-muted",
                                ),
                            ], className="mt-1") if (ref_str or acct_str) else None,
                        ], md=4),
                        # Amount + income/expense indicator
                        dbc.Col([
                            html.Div([
                                html.Span(f"{amount_prefix}{amount_str}", className=amount_color + " fw-bold"),
                                html.Br(),
                                html.Small(
                                    "Income" if total_amount > 0 else "Expense",
                                    className="text-muted",
                                ),
                            ]),
                        ], md=1, className="text-end"),
                        # Category dropdown + add button
                        dbc.Col([
                            html.Div([
                                dcc.Dropdown(
                                    id={'type': 'group-category-dropdown', 'index': group_id},
                                    options=category_options,
                                    value=suggested_cat,
                                    placeholder="Category...",
                                    style={'flex': '1', 'fontSize': '0.85em'},
                                ),
                                dbc.Button(
                                    "+",
                                    id={'type': 'group-add-cat-btn', 'index': group_id},
                                    size="sm", color="secondary", outline=True,
                                    style={'marginLeft': '4px', 'padding': '2px 7px', 'flexShrink': '0'},
                                    title="Create new category",
                                ),
                            ], style={'display': 'flex', 'alignItems': 'center'}),
                        ], md=3),
                        # Subcategory dropdown + add button
                        dbc.Col([
                            html.Div([
                                dcc.Dropdown(
                                    id={'type': 'group-subcategory-dropdown', 'index': group_id},
                                    options=subcategory_lookup.get(suggested_cat, []) if suggested_cat else [],
                                    value=suggested_subcat if suggested_cat else None,
                                    placeholder="Subcategory...",
                                    disabled=not suggested_cat,
                                    style={'flex': '1', 'fontSize': '0.85em'},
                                ),
                                dbc.Button(
                                    "+",
                                    id={'type': 'group-add-subcat-btn', 'index': group_id},
                                    size="sm", color="secondary", outline=True,
                                    disabled=not suggested_cat,
                                    style={'marginLeft': '4px', 'padding': '2px 7px', 'flexShrink': '0'},
                                    title="Create new subcategory",
                                ),
                            ], style={'display': 'flex', 'alignItems': 'center'}),
                        ], md=2),
                        # Apply button
                        dbc.Col([
                            dbc.Button(
                                f"Apply ({count})",
                                id={'type': 'group-apply-btn', 'index': group_id},
                                size="sm", color="primary",
                                title=f"Apply to all {count} transactions (or selected if expanded)",
                            ),
                        ], md=2, className="text-end"),
                    ], align="center", className="gx-2"),
                    detail_section,
                ], className="py-2"),
            ], className="mb-2")

            group_cards.append(card)

        # ----- hidden data stores -----
        subcategory_data = html.Div(
            json.dumps(subcategory_lookup),
            id='subcategory-lookup-data',
            style={'display': 'none'},
        )

        total_count = len(other_transactions)
        group_count = len(normalized_groups)

        return html.Div([
            dbc.Alert([
                html.H5("Review Uncategorized Transactions", className="alert-heading mb-1"),
                html.P([
                    f"{total_count} transactions in {group_count} groups (ordered by largest total amount). ",
                    "Expand a group to select individual transactions, or apply to all at once."
                ], className="mb-0"),
            ], color="info"),

            subcategory_data,
            dcc.Store(id='group-description-store', data=group_descriptions),
            dcc.Store(id='group-txnids-store', data=group_txnids),
            dcc.Store(id='group-category-store', data=group_category_data),
            dcc.Store(id='selected-txns-store', data={}),

            html.Div(group_cards),

            # Show a message if groups were truncated
            dbc.Alert(
                f"{hidden_count} additional groups not shown. Categorize the visible groups first, "
                "then refresh to see the remaining ones.",
                color="warning", className="mt-3",
            ) if hidden_count > 0 else html.Div(),

            html.Div(id='review-feedback-messages', className='mt-3'),
        ])
    
    def apply_recategorizations(self, table_data):
        """Apply user recategorizations and retrain the ML model."""
        try:
            from .user_feedback import UserFeedbackManager
            
            # Filter for rows with new categories
            corrections = []
            for row in table_data:
                if row.get('new_category'):
                    corrections.append({
                        'description': row.get('description', ''),
                        'original_category': row.get('current_category', 'other'),
                        'new_category': row.get('new_category', ''),
                        'date': row.get('date', ''),
                        'amount': row.get('amount', '')
                    })
            
            if not corrections:
                return dbc.Alert("No changes to apply.", color="warning")
            
            # Apply corrections using the feedback manager
            feedback_manager = UserFeedbackManager()
            
            # Save user feedback
            if not feedback_manager.save_user_corrections(corrections):
                return dbc.Alert("Error saving user corrections.", color="danger")
            
            # Apply corrections to dataset
            if not feedback_manager.apply_corrections_to_dataset(corrections):
                return dbc.Alert("Error applying corrections to dataset.", color="danger")
            
            # Note: Rule-based categorizer doesn't need retraining
            # User corrections are automatically loaded on next categorization
            training_results = feedback_manager.retrain_ml_model()  # No-op, returns success
            
            # Success message
            return dbc.Alert([
                html.H5("✅ Changes Applied Successfully!"),
                html.P(f"Updated {len(corrections)} transactions."),
                html.P("Corrections will be applied automatically on future categorizations."),
                html.Hr(),
                html.P([
                    "🔄 ",
                    dbc.Button("Refresh Dashboard", href="/", color="primary", size="sm"),
                    " to see the updated categorization."
                ], className="mb-0")
            ], color="success")
            
        except Exception as e:
            logger.error(f"Error in apply_recategorizations: {e}")
            return dbc.Alert(f"Error applying changes: {str(e)}", color="danger")
    
    def run(self, host='127.0.0.1', port=8050, debug=False):
        """Run the dashboard."""
        dashboard_config = config.get_dashboard_config()
        
        host = dashboard_config.get('host', host)
        port = dashboard_config.get('port', port) 
        debug = dashboard_config.get('debug', debug)
        
        logger.info(f"Starting dashboard at http://{host}:{port}")
        self.app.run(host=host, port=port, debug=debug)
    
    def _create_empty_chart(self, message):
        """Create empty chart with message."""
        fig = go.Figure()
        fig.add_annotation(
            text=message,
            xref="paper", yref="paper",
            x=0.5, y=0.5, xanchor='center', yanchor='middle',
            showarrow=False, font=dict(size=16)
        )
        fig.update_layout(
            title="Daily Transaction Waterfall",
            template='plotly_white',
            height=400
        )
        return fig

    # -------------------------------------------------------------------------
    # Recurring & Vendors tab
    # -------------------------------------------------------------------------

    def _get_display_amount(self, amounts_with_dates):
        """
        Get the amount to display for recurring payments.
        
        Returns the last amount if the last 2+ payments are equal (within 1p),
        otherwise returns the median amount.
        
        Args:
            amounts_with_dates: List of tuples (amount, date)
        
        Returns:
            float: The amount to display
        """
        import statistics
        
        if not amounts_with_dates:
            return 0.0
        
        # Sort by date
        sorted_amounts = sorted(amounts_with_dates, key=lambda x: x[1])
        amounts = [amt for amt, _ in sorted_amounts]
        
        # Check if last 2+ amounts are the same (within 1p)
        if len(amounts) >= 2:
            last_amt = amounts[-1]
            # Check backwards until we find a different amount
            same_count = 1
            for i in range(len(amounts) - 2, -1, -1):
                if abs(amounts[i] - last_amt) <= 0.01:  # Within 1p
                    same_count += 1
                else:
                    break
            
            if same_count >= 2:
                return round(last_amt, 2)
        
        # Fall back to median
        return round(statistics.median(amounts), 2)
    
    def _detect_recurring_payments(self, filtered_data: List[Dict]) -> Dict[str, Any]:
        """
        Detect genuinely recurring payments (bills, subscriptions, salary).

        Algorithm overview:
        1. Exclude contactless (payment_method ')))') — habitual purchases, not
           contractual obligations.
        2. Group by description, then split each group by sign (income vs expense).
        3. Within each sign group, **cluster by amount** (15 % tolerance, min £2
           gap).  Each cluster is evaluated independently so one vendor can produce
           multiple recurring line-items (e.g. EE LIMITED £15/month and £30/month).
        4. **Date-anchored expansion**: after an initial cluster establishes a
           recurring interval, any remaining same-sign transaction whose date
           falls within ±7 days of an expected occurrence AND whose amount is
           within 40 % of the cluster median is absorbed.  This catches occasional
           partial / adjusted payments (e.g. A Vitos £490 on a £650 cycle).
        5. Qualification thresholds are tiered by payment method:
             DD / SO : 2+ occ, amount CV ≤ 0.35, interval CV ≤ 0.50
             BP / CR : 3+ occ, interval CV ≤ 0.45, amount CV ≤ 0.25
             VIS     : 3+ occ, interval CV ≤ 0.30, amount CV ≤ 0.15
             other   : 3+ occ, interval CV ≤ 0.45, amount CV ≤ 0.25
        6. Frequency must fit a known band (median interval):
             Weekly 5–9 d, Bi-weekly 10–18 d, Monthly 19–40 d,
             Quarterly 75–105 d, Annual 340–400 d.
           Items outside all bands are rejected (DD/SO default to Monthly).

        Returns dict with keys 'expenses' and 'income', each a list of dicts:
            vendor, payment_method, median_amount, count, median_interval_days,
            frequency, monthly_cost, annual_cost, first_date, last_date
        """
        import statistics

        # ── helpers ──────────────────────────────────────────────────────────

        def _to_date(val):
            if isinstance(val, str):
                return datetime.fromisoformat(val)
            return val

        def _cv(values):
            """Coefficient of variation (std / mean).  Returns 0 for < 2 values."""
            if len(values) < 2:
                return 0.0
            m = statistics.mean(values)
            if m == 0:
                return 0.0
            return statistics.stdev(values) / abs(m)

        def _classify_frequency(median_interval):
            """Return frequency label or None if no band matches."""
            if 5 <= median_interval <= 9:
                return 'Weekly'
            if 10 <= median_interval <= 18:
                return 'Bi-weekly'
            if 19 <= median_interval <= 40:
                return 'Monthly'
            if 75 <= median_interval <= 105:
                return 'Quarterly'
            if 340 <= median_interval <= 400:
                return 'Annual'
            return None

        def _monthly_cost(median_amount, frequency):
            return {
                'Weekly':     abs(median_amount) * (30.44 / 7),
                'Bi-weekly':  abs(median_amount) * 2,
                'Monthly':    abs(median_amount),
                'Quarterly':  abs(median_amount) / 3,
                'Annual':     abs(median_amount) / 12,
            }[frequency]

        def _cluster_amounts(txns_sorted):
            """
            Cluster transactions by amount similarity.

            Walk through transactions sorted by absolute amount.  Start a new
            cluster when the gap from the running cluster median exceeds 15 %
            (with a minimum absolute gap of £2).

            Returns list of clusters, each a list of transaction dicts.
            """
            if not txns_sorted:
                return []
            by_abs = sorted(txns_sorted, key=lambda t: abs(t['amount']))
            clusters: list = [[by_abs[0]]]
            for t in by_abs[1:]:
                cur_median = abs(statistics.median(
                    [x['amount'] for x in clusters[-1]]
                ))
                gap = abs(abs(t['amount']) - cur_median)
                threshold = max(cur_median * 0.15, 2.0)
                if gap <= threshold:
                    clusters[-1].append(t)
                else:
                    clusters.append([t])
            return clusters

        def _expand_cluster_by_date(cluster_txns, remaining_txns, frequency):
            """
            Date-anchored expansion: absorb remaining transactions that land
            on an expected recurrence date (±7 days) and whose amount is within
            40 % of the cluster median.
            """
            if not cluster_txns or not remaining_txns:
                return cluster_txns

            freq_days = {
                'Weekly': 7, 'Bi-weekly': 14, 'Monthly': 30,
                'Quarterly': 91, 'Annual': 365,
            }
            interval = freq_days.get(frequency)
            if interval is None:
                return cluster_txns

            cluster_dates = sorted(_to_date(t['date']) for t in cluster_txns)
            median_amt = abs(statistics.median([t['amount'] for t in cluster_txns]))
            amount_tolerance = max(median_amt * 0.40, 50.0)

            # Build set of expected dates from first cluster date
            first = cluster_dates[0]
            last = cluster_dates[-1]
            expected = set()
            d = first
            while d <= last + timedelta(days=interval):
                expected.add(d)
                d += timedelta(days=interval)

            absorbed = []
            for t in remaining_txns:
                td = _to_date(t['date'])
                amt_gap = abs(abs(t['amount']) - median_amt)
                if amt_gap > amount_tolerance:
                    continue
                # Skip if a cluster member already covers this date (±1 day)
                if any(abs((td - cd).days) <= 1 for cd in cluster_dates):
                    continue
                # Check if this date is within ±7 days of any expected date
                for ed in expected:
                    if abs((td - ed).days) <= 7:
                        absorbed.append(t)
                        break

            return cluster_txns + absorbed

        # ── group by description (exclude contactless) ───────────────────────

        groups: Dict[str, list] = {}
        for t in filtered_data:
            if t.get('payment_method') == ')))':
                continue
            groups.setdefault(t['description'], []).append(t)

        results: Dict[str, list] = {'expenses': [], 'income': []}

        for desc, txns in groups.items():
            # Dominant payment method
            methods = [t.get('payment_method', '') for t in txns]
            payment_method = max(set(methods), key=methods.count) if methods else ''

            # Tiered thresholds
            is_auto = payment_method in ('DD', 'SO')
            min_count       = 2 if is_auto else 3
            max_amount_cv   = 0.35 if is_auto else (0.15 if payment_method == 'VIS' else 0.25)
            max_interval_cv = 0.50 if is_auto else (0.30 if payment_method == 'VIS' else 0.45)

            # Split by sign: negative = expense, positive = income
            neg = [t for t in txns if t['amount'] < 0]
            pos = [t for t in txns if t['amount'] > 0]

            for sign_txns, is_expense in [(neg, True), (pos, False)]:
                if len(sign_txns) < min_count:
                    continue

                # Cluster by amount similarity
                clusters = _cluster_amounts(sign_txns)

                for cluster in clusters:
                    if len(cluster) < min_count:
                        # Not enough in the tight cluster yet — may expand below
                        pass

                    # Sort cluster by date, compute intervals
                    cluster = sorted(cluster, key=lambda x: _to_date(x['date']))
                    dates = [_to_date(t['date']) for t in cluster]
                    intervals = [
                        (dates[i] - dates[i - 1]).days
                        for i in range(1, len(dates))
                        if (dates[i] - dates[i - 1]).days > 0
                    ]
                    
                    # Collect amounts with dates for display amount calculation
                    amounts_with_dates = [(t['amount'], _to_date(t['date'])) for t in cluster]

                    if not intervals:
                        continue

                    # Preliminary frequency for date-anchored expansion
                    median_interval = statistics.median(intervals)
                    frequency = _classify_frequency(median_interval)

                    # Date-anchored expansion: pull in on-schedule outliers
                    if frequency:
                        remaining = [t for t in sign_txns if t not in cluster]
                        cluster = _expand_cluster_by_date(
                            cluster, remaining, frequency
                        )
                        # Re-sort and recompute after expansion
                        cluster = sorted(
                            cluster, key=lambda x: _to_date(x['date'])
                        )
                        dates = [_to_date(t['date']) for t in cluster]
                        intervals = [
                            (dates[i] - dates[i - 1]).days
                            for i in range(1, len(dates))
                            if (dates[i] - dates[i - 1]).days > 0
                        ]

                    if len(cluster) < min_count:
                        continue
                    if not intervals:
                        continue

                    # Amount consistency
                    amounts = [t['amount'] for t in cluster]
                    if _cv(amounts) > max_amount_cv:
                        continue

                    # Interval consistency + frequency classification
                    median_interval = statistics.median(intervals)
                    interval_cv = _cv(intervals)
                    if interval_cv > max_interval_cv:
                        continue
                    frequency = _classify_frequency(median_interval)
                    if frequency is None:
                        continue

                    median_amount = statistics.median(amounts)
                    display_amount = self._get_display_amount(amounts_with_dates)
                    mc = _monthly_cost(median_amount, frequency)

                    entry = {
                        'vendor': desc,
                        'payment_method': payment_method,
                        'median_amount': round(median_amount, 2),
                        'display_amount': display_amount,  # Last amount if stable, else median
                        'count': len(cluster),
                        'median_interval_days': round(median_interval, 1),
                        'frequency': frequency,
                        'monthly_cost': round(mc, 2),
                        'annual_cost': round(mc * 12, 2),
                        'first_date': dates[0],
                        'last_date': dates[-1],
                    }

                    if is_expense:
                        results['expenses'].append(entry)
                    else:
                        results['income'].append(entry)

        # Sort by annual cost descending
        results['expenses'].sort(key=lambda x: x['annual_cost'], reverse=True)
        results['income'].sort(key=lambda x: x['annual_cost'], reverse=True)

        return results

    def _build_vendor_summary(self, filtered_data: List[Dict]) -> List[Dict]:
        """
        Build a summary of all vendors with 2+ transactions.

        Returns list of dicts sorted by count descending:
            vendor, count, total, average, first_date, last_date, is_income
        """
        vendors: Dict[str, list] = {}
        for t in filtered_data:
            desc = t['description']
            vendors.setdefault(desc, []).append(t)

        summary = []
        for desc, txns in vendors.items():
            if len(txns) < 2:
                continue

            amounts = [t['amount'] for t in txns]
            total = sum(amounts)

            dates = []
            for t in txns:
                d = t['date']
                if isinstance(d, str):
                    d = datetime.fromisoformat(d)
                dates.append(d)
            dates.sort()

            summary.append({
                'vendor': desc,
                'count': len(txns),
                'total': round(total, 2),
                'average': round(total / len(txns), 2),
                'first_date': dates[0],
                'last_date': dates[-1],
                'is_income': total > 0,
            })

        summary.sort(key=lambda x: x['count'], reverse=True)
        return summary

    def _create_recurring_payments_section(self, recurring_data: Dict[str, Any]) -> html.Div:
        """Render the recurring payments detection section.

        Splits entries into four groups: Active Expenses, Inactive Expenses,
        Active Income, Inactive Income.  "Inactive" means the last payment
        is 2+ expected intervals behind the dataset end date.
        """
        sections = []

        # ── Determine dataset end and classify active / inactive ─────────
        all_entries = recurring_data['expenses'] + recurring_data['income']
        dataset_end = max(e['last_date'] for e in all_entries) if all_entries else datetime.now()

        def _is_inactive(entry):
            return (dataset_end - entry['last_date']).days >= 2 * entry['median_interval_days']

        active_expenses   = [e for e in recurring_data['expenses'] if not _is_inactive(e)]
        inactive_expenses = [e for e in recurring_data['expenses'] if _is_inactive(e)]
        active_income     = [e for e in recurring_data['income'] if not _is_inactive(e)]
        inactive_income   = [e for e in recurring_data['income'] if _is_inactive(e)]

        # ── Summary cards (active only for headline figures) ─────────────
        active_monthly_exp = sum(e['monthly_cost'] for e in active_expenses)
        active_monthly_inc = sum(e['monthly_cost'] for e in active_income)
        active_annual_exp  = sum(e['annual_cost'] for e in active_expenses)
        active_annual_inc  = sum(e['annual_cost'] for e in active_income)

        summary_cards = dbc.Row([
            dbc.Col(dbc.Card(dbc.CardBody([
                html.H6("Active Monthly Expenses", className="text-muted mb-1"),
                html.H4(f"{self.currency_symbol}{active_monthly_exp:,.2f}", className="text-danger fw-bold"),
                html.Small(f"{self.currency_symbol}{active_annual_exp:,.2f} / year", className="text-muted"),
            ]), className="shadow-sm"), width=3),
            dbc.Col(dbc.Card(dbc.CardBody([
                html.H6("Active Monthly Income", className="text-muted mb-1"),
                html.H4(f"{self.currency_symbol}{active_monthly_inc:,.2f}", className="text-success fw-bold"),
                html.Small(f"{self.currency_symbol}{active_annual_inc:,.2f} / year", className="text-muted"),
            ]), className="shadow-sm"), width=3),
            dbc.Col(dbc.Card(dbc.CardBody([
                html.H6("Active Items", className="text-muted mb-1"),
                html.H4(f"{len(active_expenses) + len(active_income)}", className="fw-bold"),
                html.Small(f"{len(active_expenses)} expenses, {len(active_income)} income", className="text-muted"),
            ]), className="shadow-sm"), width=3),
            dbc.Col(dbc.Card(dbc.CardBody([
                html.H6("Inactive Items", className="text-muted mb-1"),
                html.H4(f"{len(inactive_expenses) + len(inactive_income)}", className="fw-bold text-muted"),
                html.Small(f"{len(inactive_expenses)} expenses, {len(inactive_income)} income", className="text-muted"),
            ]), className="shadow-sm"), width=3),
        ], className="mb-4")
        sections.append(summary_cards)

        # ── Frequency badge colours ──────────────────────────────────────
        freq_colors = {
            'Weekly':     'warning',
            'Bi-weekly':  'info',
            'Monthly':    'primary',
            'Quarterly':  'purple',
            'Annual':     'dark',
        }

        # ── Helper: build a recurring-payments table ─────────────────────
        def _build_table(entries, color_class, show_last_paid=True):
            header_cols = [
                html.Th("Vendor"),
                html.Th("Method", className="text-center"),
                html.Th("Amount", className="text-end"),
                html.Th("Frequency"),
                html.Th("Occurrences", className="text-center"),
                html.Th("Monthly Cost", className="text-end"),
                html.Th("Annual Cost", className="text-end"),
                html.Th("Last Paid"),
            ]
            header = html.Thead(html.Tr(header_cols))

            rows = []
            for e in entries:
                freq_badge = dbc.Badge(
                    e['frequency'],
                    color=freq_colors.get(e['frequency'], 'secondary'),
                    className="px-2 py-1",
                )
                method = e.get('payment_method', '')
                method_label = self.get_payment_method_display(method) if method else '\u2014'
                method_badge = dbc.Badge(
                    method_label, color='light', text_color='dark',
                    className="px-2 py-1",
                )
                rows.append(html.Tr([
                    html.Td(e['vendor']),
                    html.Td(method_badge, className="text-center"),
                    html.Td(
                        f"{self.currency_symbol}{abs(e.get('display_amount', e['median_amount'])):,.2f}",
                        className=f"{color_class} fw-bold text-end",
                    ),
                    html.Td(freq_badge),
                    html.Td(str(e['count']), className="text-center"),
                    html.Td(f"{self.currency_symbol}{e['monthly_cost']:,.2f}", className="text-end"),
                    html.Td(f"{self.currency_symbol}{e['annual_cost']:,.2f}", className="text-end fw-bold"),
                    html.Td(e['last_date'].strftime('%b %d, %Y'), className="text-nowrap"),
                ]))

            return dbc.Table(
                [header, html.Tbody(rows)],
                striped=True, bordered=True, hover=True, size="sm",
                className="mb-4",
            )

        # ── Render the four sections ─────────────────────────────────────
        section_defs = [
            ("Active Expenses",   active_expenses,   "text-danger",  "success"),
            ("Inactive Expenses", inactive_expenses,  "text-danger",  "secondary"),
            ("Active Income",     active_income,      "text-success", "success"),
            ("Inactive Income",   inactive_income,    "text-success", "secondary"),
        ]

        for title, entries, color_class, badge_color in section_defs:
            if not entries:
                continue

            heading = html.H5([
                title,
                dbc.Badge(
                    f"{len(entries)} items",
                    color=badge_color,
                    className="ms-2",
                ),
            ], className="mt-4 mb-3 fw-bold")
            sections.append(heading)
            sections.append(_build_table(entries, color_class))

        if not all_entries:
            sections.append(html.P(
                "No recurring payments detected. Qualifying payments need consistent intervals "
                "and amounts (DD/SO: 2+ occurrences; other methods: 3+ occurrences).",
                className="text-muted",
            ))

        return html.Div(sections)

    def _create_vendor_summary_section(self, vendor_data: List[Dict]) -> html.Div:
        """Render the top vendors summary table."""
        if not vendor_data:
            return html.P("No vendors with 2+ transactions found.", className="text-muted")

        header = html.Thead(html.Tr([
            html.Th("#", className="text-center"),
            html.Th("Vendor"),
            html.Th("Transactions", className="text-center"),
            html.Th("Total", className="text-end"),
            html.Th("Average", className="text-end"),
            html.Th("First Seen"),
            html.Th("Last Seen"),
        ]))

        rows = []
        for rank, v in enumerate(vendor_data, 1):
            color_class = "text-success" if v['is_income'] else "text-danger"

            rows.append(html.Tr([
                html.Td(str(rank), className="text-center text-muted"),
                html.Td(v['vendor'], className="fw-bold"),
                html.Td(str(v['count']), className="text-center"),
                html.Td(
                    f"{self.currency_symbol}{abs(v['total']):,.2f}",
                    className=f"{color_class} fw-bold text-end"
                ),
                html.Td(
                    f"{self.currency_symbol}{abs(v['average']):,.2f}",
                    className=f"{color_class} text-end"
                ),
                html.Td(
                    v['first_date'].strftime('%b %d, %Y'),
                    className="text-nowrap"
                ),
                html.Td(
                    v['last_date'].strftime('%b %d, %Y'),
                    className="text-nowrap"
                ),
            ]))

        table = dbc.Table(
            [header, html.Tbody(rows)],
            striped=True, bordered=True, hover=True, size="sm"
        )

        return html.Div([
            html.Div(
                table,
                style={"maxHeight": "600px", "overflowY": "auto"}
            )
        ])

    def create_recurring_vendors_tab(self, filtered_data: List[Dict]) -> html.Div:
        """Create the Recurring & Vendors tab content."""
        if not filtered_data:
            return html.Div(html.P("No transaction data available."))

        # Compute data
        recurring_data = self._detect_recurring_payments(filtered_data)
        vendor_data = self._build_vendor_summary(filtered_data)

        # Build layout
        return html.Div([
            # Section 1: Recurring Payments
            dbc.Card([
                dbc.CardHeader(html.H5(
                    "Recurring Payments",
                    className="mb-0 fw-bold"
                )),
                dbc.CardBody(
                    self._create_recurring_payments_section(recurring_data)
                ),
            ], className="shadow-sm mb-4"),

            # Section 2: Top Vendors
            dbc.Card([
                dbc.CardHeader(html.H5(
                    [
                        "Top Vendors",
                        dbc.Badge(
                            f"{len(vendor_data)} vendors",
                            color="secondary",
                            className="ms-2"
                        ),
                    ],
                    className="mb-0 fw-bold"
                )),
                dbc.CardBody(
                    self._create_vendor_summary_section(vendor_data)
                ),
            ], className="shadow-sm mb-4"),
        ])


# Note: Dashboard is now instantiated in scripts/run_dashboard.py with
# the force_reprocess flag. No global instance is created on import.
