"""
Parser factory for automatically detecting and creating appropriate bank parsers.
"""

import re
from typing import Optional, Type, Dict, Any
import pdfplumber
from .base_parser import BaseBankParser
from .advanced_hsbc_parser import AdvancedHSBCParser
from .amex_parser import AmexParser


class ParserFactory:
    """Factory class for creating appropriate parsers based on bank statement content."""
    
    # Registry of available parsers
    _parsers: Dict[str, Type[BaseBankParser]] = {
        'hsbc': AdvancedHSBCParser,  # Uses pdfplumber word extraction
        'amex': AmexParser,          # Text-based AMEX parser
    }
    
    # Detection patterns for each bank
    _detection_patterns = {
        'hsbc': [
            r'HSBC',                          # Catches HSBC, HSBC UK, HSBC Bank plc, etc.
            r'Payment type and details',
            r'£?\s*Paid\s+[Oo]ut',           # Handles "£Paid out", "Paid Out", "£ Paid out", etc.
            r'£?\s*Paid\s+[Ii]n',            # Handles "£Paid in", "Paid In", "£ Paid in", etc.
            r'£?\s*Balance',                  # Handles "£Balance", "Balance", "£ Balance", etc.
            r'Statement period',
        ],
        'amex': [
            r'American\s+Express',
            r'Membership\s+Number',
            r'Statement\s+of\s+Account',
            r'New\s+Debits',
            r'New\s+Credits',
            r'Closing\s+Balance',
            r'xxxx-xxxxxx-\d{5}',            # Masked membership number pattern
        ],
    }
    
    @classmethod
    def detect_bank(cls, text: str) -> Optional[str]:
        """
        Detect which bank this statement is from based on text content.
        
        Args:
            text: Raw text content from PDF
            
        Returns:
            Bank identifier string or None if not detected
        """
        text_upper = text.upper()
        
        # Check each bank's patterns
        for bank, patterns in cls._detection_patterns.items():
            matches = 0
            for pattern in patterns:
                if re.search(pattern, text_upper, re.IGNORECASE):
                    matches += 1
            
            # Require at least 3 pattern matches for confident detection
            if matches >= 3:
                return bank
        
        return None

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
    
    @classmethod
    def create_parser(cls, text: str = None, bank: Optional[str] = None, pdf_path: Optional[str] = None) -> BaseBankParser:
        """
        Create appropriate parser for the given bank statement.
        
        Args:
            text: Raw text content from PDF
            bank: Optional bank identifier (will auto-detect if not provided)
            
        Returns:
            Appropriate parser instance
            
        Raises:
            ValueError: If bank cannot be detected or is not supported
        """
        if bank is None:
            if pdf_path:
                bank = cls.detect_bank_from_pdf(pdf_path)
            elif text:
                bank = cls.detect_bank(text)
        
        if bank is None:
            raise ValueError(
                "Could not detect bank from statement content. "
                "Supported banks: " + ", ".join(cls._parsers.keys())
            )
        
        if bank not in cls._parsers:
            raise ValueError(f"Unsupported bank: {bank}")
        
        parser_class = cls._parsers[bank]
        return parser_class()
    
    @classmethod
    def get_supported_banks(cls) -> list[str]:
        """Get list of supported bank identifiers."""
        return list(cls._parsers.keys())
    
    @classmethod
    def register_parser(cls, bank: str, parser_class: Type[BaseBankParser], 
                       detection_patterns: list[str]):
        """
        Register a new parser for a bank.
        
        Args:
            bank: Bank identifier
            parser_class: Parser class that extends BaseParser
            detection_patterns: List of regex patterns to detect this bank
        """
        cls._parsers[bank] = parser_class
        cls._detection_patterns[bank] = detection_patterns
