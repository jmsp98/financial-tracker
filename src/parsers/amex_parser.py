#!/usr/bin/env python3
"""
American Express statement parser.

AMEX statements are text-based (not column-based like HSBC). Transactions appear
as lines starting with two dates (Transaction Date + Process Date) followed by
description and amount. Credits are marked by 'CR' on a following line.

All amounts in the PDF are positive. This parser negates debits (spending) so
that the sign convention matches HSBC: negative = money out, positive = money in.

No running balance per transaction (only closing balance in account summary).
"""

import pdfplumber
import re
import hashlib
import logging
from datetime import datetime
from typing import List, Optional, Dict, Tuple

from .base_parser import BaseBankParser, Transaction

logger = logging.getLogger(__name__)

# Regex for a transaction line:
#   {MmmD(D)} {MmmD(D)} {Description} {Amount}
# e.g. "Nov3 Nov3 TESCO STORE 6880 6880TE HEADINGTON 10.96"
# Amount is always at the end, possibly with commas: "1,234.56"
_TXN_LINE_RE = re.compile(
    r'^([A-Z][a-z]{2}\d{1,2})\s+'   # Transaction date (e.g. Nov3, Nov22)
    r'([A-Z][a-z]{2}\d{1,2})\s+'    # Process date
    r'(.+?)\s+'                       # Description (greedy-minimal before amount)
    r'([\d,]+\.\d{2})$'              # Amount at end of line
)

# Matches total/section boundary lines that end transaction blocks
_SECTION_BOUNDARY_RE = re.compile(
    r'^(Total new spend transactions|Total Cash Withdrawals|Total of other account transactions|Total Debits)',
    re.IGNORECASE
)

# Matches section headers that introduce new transaction blocks
_SECTION_HEADER_RE = re.compile(
    r'^(Cash Withdrawals for|OTHER ACCOUNT TRANSACTIONS|Card Number xxxx)',
    re.IGNORECASE
)

# Statement date from header: "24/11/24" or "24/03/26"
_STATEMENT_DATE_RE = re.compile(r'xxxx-xxxxxx-\d{5}\s+(\d{2}/\d{2}/\d{2})')

# Membership number: "xxxx-xxxxxx-NNNNN"
_MEMBERSHIP_RE = re.compile(r'xxxx-xxxxxx-(\d{5})')

# Statement period: "Statement Period From 25October to24November2024"
_PERIOD_RE = re.compile(
    r'Statement\s+Period\s+From\s+'
    r'\d{1,2}\s*([A-Z][a-z]+)\s*'           # start month
    r'to\s*\d{1,2}\s*([A-Z][a-z]+)\s*'      # end month
    r'(\d{4})'                                # year
)

# Account summary validation:
# "£202.00 - £202.00 + £244.81 = £244.81"
_SUMMARY_RE = re.compile(
    r'£([\d,]+\.\d{2})\s*-\s*£([\d,]+\.\d{2})\s*\+\s*£([\d,]+\.\d{2})\s*=\s*£([\d,]+\.\d{2})'
)


class AmexParser(BaseBankParser):
    """
    American Express statement parser using text extraction.
    
    Extracts transactions from the text content of AMEX PDF statements.
    Handles multi-line transactions and CR (credit) markers.
    """
    
    def get_bank_name(self) -> str:
        return "American Express"
    
    def get_bank_patterns(self) -> List[str]:
        return [
            "American Express",
            "Statement of Account",
            "Membership Number",
        ]
    
    def parse_transactions_from_text(self, text: str) -> List[Transaction]:
        """Parse from pre-extracted text (fallback path)."""
        logger.warning("AmexParser.parse_transactions_from_text called — use parse_transactions_from_pdf for best results.")
        return []
    
    def parse_transactions_from_table(self, tables) -> List[Transaction]:
        """Not applicable for AMEX — text-based format."""
        return []
    
    def parse_transactions_from_pdf(self, pdf_path: str) -> List[Transaction]:
        """
        Parse transactions from an AMEX PDF statement.
        
        Steps:
        1. Extract account info (membership number, statement date) from page 1
        2. Find transaction section across all pages
        3. Parse each transaction line, handling multi-line continuations and CR markers
        4. Validate totals against account summary
        """
        logger.info(f"Parsing AMEX PDF: {pdf_path}")
        
        try:
            account_info = self._extract_account_info(pdf_path)
            logger.info(f"Account: {account_info['account']} (id: {account_info['account_id']})")
            
            # Extract text from all pages
            all_text = self._extract_all_text(pdf_path)
            
            # Get statement year context for date parsing
            statement_date = account_info.get('statement_date')
            
            # Parse transactions
            transactions = self._parse_transactions(all_text, statement_date)
            
            # Stamp account info
            for txn in transactions:
                txn.account = account_info['account']
                txn.account_id = account_info['account_id']
            
            # Validate against account summary
            summary = self._extract_account_summary(all_text)
            if summary:
                self._validate_against_summary(transactions, summary, pdf_path)
            
            # Sort by date
            transactions.sort(key=lambda t: t.date)
            valid = [t for t in transactions if self.validate_transaction(t)]
            
            logger.info(f"AMEX parser extracted {len(valid)} valid transactions from {pdf_path}")
            if valid:
                logger.info(f"Date range: {valid[0].date.date()} to {valid[-1].date.date()}")
            
            return valid
            
        except Exception as e:
            logger.error(f"Error parsing AMEX PDF {pdf_path}: {e}")
            import traceback
            traceback.print_exc()
            return []
    
    # -------------------------------------------------------------------------
    # Account identification
    # -------------------------------------------------------------------------
    
    def _extract_account_info(self, pdf_path: str) -> Dict[str, Optional[str]]:
        """
        Extract membership number, statement date, and derive account identifiers.
        """
        info = {
            'membership_suffix': None,
            'statement_date': None,
            'account_id': None,
            'account': None,
        }
        
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if not pdf.pages:
                    return info
                
                text = pdf.pages[0].extract_text() or ''
                
                # Membership number (last 5 digits)
                m = _MEMBERSHIP_RE.search(text)
                if m:
                    info['membership_suffix'] = m.group(1)
                    raw_id = f"amex:{m.group(1)}"
                    info['account_id'] = hashlib.sha256(raw_id.encode()).hexdigest()[:12]
                
                # Statement date from header line
                d = _STATEMENT_DATE_RE.search(text)
                if d:
                    try:
                        info['statement_date'] = datetime.strptime(d.group(1), '%d/%m/%y')
                    except ValueError:
                        pass
                
                info['account'] = 'American Express'
                
        except Exception as e:
            logger.warning(f"Failed to extract AMEX account info from {pdf_path}: {e}")
        
        return info
    
    # -------------------------------------------------------------------------
    # Text extraction
    # -------------------------------------------------------------------------
    
    def _extract_all_text(self, pdf_path: str) -> str:
        """Extract text from all pages, joined by newlines."""
        pages = []
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    pages.append(text)
        return '\n'.join(pages)
    
    # -------------------------------------------------------------------------
    # Transaction parsing
    # -------------------------------------------------------------------------
    
    def _parse_amex_date(self, date_str: str, statement_date: Optional[datetime]) -> Optional[datetime]:
        """
        Parse AMEX date format like 'Nov3', 'Nov22', 'Jan1'.
        
        Year is derived from the statement date. Handles year boundary:
        if transaction month > statement month, it's from the previous year
        (e.g., statement date is Jan 2025, transaction is Dec → Dec 2024).
        """
        match = re.match(r'^([A-Z][a-z]{2})(\d{1,2})$', date_str)
        if not match:
            return None
        
        month_str = match.group(1)
        day = int(match.group(2))
        
        # Determine year from statement date
        if statement_date:
            year = statement_date.year
        else:
            year = datetime.now().year
        
        try:
            parsed = datetime.strptime(f"{day} {month_str} {year}", "%d %b %Y")
        except ValueError:
            return None
        
        # Handle year boundary: if the transaction month is much later than statement month,
        # it likely belongs to the previous year
        if statement_date and parsed.month > statement_date.month + 1:
            parsed = parsed.replace(year=year - 1)
        
        return parsed
    
    def _parse_transactions(self, text: str, statement_date: Optional[datetime]) -> List[Transaction]:
        """
        Parse transaction lines from the full statement text.
        
        AMEX statements have up to three transaction sections:
        1. Normal spend transactions (after "Transaction Process" header)
        2. Cash Withdrawals (after "Cash Withdrawals for" header)
        3. Other Account Transactions (after "OTHER ACCOUNT TRANSACTIONS" header)
        
        Each section ends with a "Total ..." line. Transactions span across
        pages where the "Transaction Process" header repeats.
        
        Handles:
        - Normal transaction lines (date date description amount)
        - Multi-line continuations (no date prefix — appended to previous txn description)
        - CR markers (next line is 'CR' — marks previous transaction as a credit)
        - Foreign spend continuation lines (ignored — we use the GBP amount)
        """
        transactions = []
        lines = text.split('\n')
        
        # State machine
        in_transaction_section = False
        current_txn_data = None  # Dict holding parsed fields before we create the Transaction
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Detect start/restart of transaction section
            # "Transaction Process" appears at the top of each page that has transactions
            if re.search(r'Transaction\s+Process', line, re.IGNORECASE):
                in_transaction_section = True
                continue
            
            # Section headers that introduce additional transaction blocks
            if _SECTION_HEADER_RE.match(line):
                in_transaction_section = True
                continue
            
            # Skip the column header line
            if in_transaction_section and re.match(r'^Date\s+Date\s+Transaction\s+Details', line, re.IGNORECASE):
                continue
            
            if not in_transaction_section:
                continue
            
            # Check for section boundary (total lines) — finalize pending txn but stay alert
            # for the next section that may follow
            if _SECTION_BOUNDARY_RE.match(line):
                if current_txn_data:
                    txn = self._build_transaction(current_txn_data)
                    if txn:
                        transactions.append(txn)
                    current_txn_data = None
                # Don't set in_transaction_section = False — next section may follow
                continue
            
            # Check for CR marker — marks the previous transaction as a credit
            if line == 'CR':
                if current_txn_data:
                    current_txn_data['is_credit'] = True
                continue
            
            # Try to match a transaction line
            m = _TXN_LINE_RE.match(line)
            if m:
                # Finalize any pending transaction first
                if current_txn_data:
                    txn = self._build_transaction(current_txn_data)
                    if txn:
                        transactions.append(txn)
                
                txn_date_str = m.group(1)
                process_date_str = m.group(2)
                description = m.group(3).strip()
                amount_str = m.group(4)
                
                txn_date = self._parse_amex_date(txn_date_str, statement_date)
                amount = float(amount_str.replace(',', ''))
                
                current_txn_data = {
                    'date': txn_date,
                    'description': description,
                    'amount': amount,
                    'is_credit': False,
                    'raw_description': line,
                    'continuation_lines': [],
                }
                continue
            
            # If we're in the transaction section but this line doesn't match a transaction,
            # it could be a continuation line or we've left the section
            if current_txn_data:
                # Skip known non-transaction content — these indicate we've left the section
                if any(phrase in line for phrase in [
                    'How you can pay', 'You must pay', 'Direct Debit',
                    'Debit Card', 'Internet Banking', 'CHAPS payment',
                    'International payment', 'Please Note', 'All transactions',
                    'If you are unable', 'Statement of Account', 'Page ',
                    'Prepared for', 'Membership Number',
                    'Your Cashback', 'Summary Box', 'Rates of Interest',
                    'We are making changes',
                ]):
                    # We've left the transaction section — finalize
                    txn = self._build_transaction(current_txn_data)
                    if txn:
                        transactions.append(txn)
                    current_txn_data = None
                    in_transaction_section = False
                    continue
                
                # This is a continuation line — append to the current transaction's description
                current_txn_data['continuation_lines'].append(line)
                current_txn_data['raw_description'] += '\n' + line
        
        # Finalize any remaining transaction
        if current_txn_data:
            txn = self._build_transaction(current_txn_data)
            if txn:
                transactions.append(txn)
        
        return transactions
    
    def _build_transaction(self, data: dict) -> Optional[Transaction]:
        """
        Build a Transaction from parsed data.
        
        Debits (spending) are negated. Credits (payments) remain positive.
        """
        if not data.get('date'):
            return None
        
        amount = data['amount']
        is_credit = data.get('is_credit', False)
        
        if is_credit:
            transaction_type = 'credit'
            # Credits are money coming in (payments, refunds) — keep positive
        else:
            transaction_type = 'debit'
            # Debits are spending — negate to match HSBC convention
            amount = -amount
        
        description = data['description']
        
        # Extract merchant name (first part before location-like suffixes)
        merchant = self._extract_merchant(description)
        
        # Extract location from continuation lines if available
        location = None
        if data.get('continuation_lines'):
            location = ' | '.join(data['continuation_lines'])
        
        # Determine payment method
        payment_method = 'AMEX'
        if is_credit and 'PAYMENT RECEIVED' in description.upper():
            payment_method = 'DD'  # Direct debit payment
        
        return Transaction(
            date=data['date'],
            description=description,
            amount=amount,
            balance=None,  # AMEX doesn't provide per-transaction balance
            transaction_type=transaction_type,
            payment_method=payment_method,
            merchant=merchant,
            location=location,
            raw_description=data['raw_description'],
            reference=None,
        )
    
    def _extract_merchant(self, description: str) -> str:
        """
        Extract a clean merchant name from the AMEX description.
        
        AMEX descriptions often look like:
            "TESCO STORE 6292 6292TE OXFORD"
            "CO-OP AUCHTERARDER AUCHTERARDER"
            "NORTH END SERVICE STATI EAST GRINSTEAD"
            "PAYMENT RECEIVED - THANK YOU"
        """
        # Remove store number patterns like "6292 6292TE" or "2430 2430TE"
        cleaned = re.sub(r'\d{3,}\s+\d{3,}[A-Z]{0,3}\b', '', description)
        
        # Remove trailing location (typically all-caps city name at end)
        # But keep if it's part of the merchant name (e.g., "CO-OP AUCHTERARDER")
        # Simple heuristic: remove last word if it looks like a standalone city
        # and there are enough words before it
        parts = cleaned.strip().split()
        if len(parts) > 2:
            # If last word is all caps and same as second-to-last, it's a repeated location
            if len(parts) >= 2 and parts[-1] == parts[-2]:
                parts = parts[:-1]
        
        return ' '.join(parts).strip()
    
    # -------------------------------------------------------------------------
    # Validation
    # -------------------------------------------------------------------------
    
    def _extract_account_summary(self, text: str) -> Optional[Dict[str, float]]:
        """
        Extract account summary from page 1 for validation.
        
        Pattern: "£402.00 - £402.00 + £0.00 = £0.00"
                  PrevBal   Credits   Debits   ClosingBal
        """
        m = _SUMMARY_RE.search(text)
        if not m:
            return None
        
        return {
            'previous_balance': float(m.group(1).replace(',', '')),
            'credits': float(m.group(2).replace(',', '')),
            'debits': float(m.group(3).replace(',', '')),
            'closing_balance': float(m.group(4).replace(',', '')),
        }
    
    def _validate_against_summary(self, transactions: List[Transaction], 
                                   summary: Dict[str, float], pdf_path: str):
        """
        Validate extracted transactions against the account summary totals.
        
        Logs warnings if the totals don't match (doesn't reject transactions).
        """
        # Sum credits (positive amounts) and debits (negative amounts)
        total_credits = sum(t.amount for t in transactions if t.amount > 0)
        total_debits = sum(-t.amount for t in transactions if t.amount < 0)  # Back to positive for comparison
        
        expected_credits = summary['credits']
        expected_debits = summary['debits']
        
        credit_diff = abs(total_credits - expected_credits)
        debit_diff = abs(total_debits - expected_debits)
        
        if credit_diff > 0.01:
            logger.warning(
                f"AMEX credit total mismatch in {pdf_path}: "
                f"extracted={total_credits:.2f}, expected={expected_credits:.2f} "
                f"(diff={credit_diff:.2f})"
            )
        
        if debit_diff > 0.01:
            logger.warning(
                f"AMEX debit total mismatch in {pdf_path}: "
                f"extracted={total_debits:.2f}, expected={expected_debits:.2f} "
                f"(diff={debit_diff:.2f})"
            )
        
        if credit_diff <= 0.01 and debit_diff <= 0.01:
            logger.info(f"AMEX validation passed for {pdf_path}: credits={total_credits:.2f}, debits={total_debits:.2f}")
