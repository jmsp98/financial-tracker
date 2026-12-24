"""
Rule-based transaction categorizer.

Matches user corrections first, then keyword/pattern rules, then heuristics.
Provides the same interface as PureMLCategorizer:
  - categorize_transactions(transactions: List[Transaction]) -> List[Dict]
  - predict_category(transaction) -> Tuple[str, str, float]

This is intentionally lightweight and deterministic.
"""

import hashlib
import json
import os
import re
import logging
from datetime import datetime
from typing import List, Dict, Tuple, Optional, Any

from .parsers import Transaction
from .config import config

import yaml

# Keywords directory (YAML files)
KEYWORDS_DIR = os.path.join(os.path.dirname(__file__), 'keywords')

logger = logging.getLogger(__name__)


# =============================================================================
# Category Taxonomy (14 categories)
# =============================================================================

CATEGORIES = {
    'income': {
        'name': 'Income',
        'subcategories': {
            'salary': 'Salary & Employment',
            'interest': 'Interest',
            'dividends': 'Dividends & Distributions',
            'refunds': 'Refunds',
            'other_income': 'Other Income',
        }
    },
    'investments_savings': {
        'name': 'Investments & Savings',
        'subcategories': {
            'investments': 'Investments',
            'savings': 'Savings',
            'pensions': 'Pensions',
        }
    },
    'housing': {
        'name': 'Housing',
        'subcategories': {
            'rent': 'Rent',
            'mortgage': 'Mortgage',
            'council_tax': 'Council Tax',
            'home_insurance': 'Home Insurance',
            'maintenance': 'Maintenance & Repairs',
        }
    },
    'supermarkets': {
        'name': 'Supermarkets',
        'subcategories': {
            'tesco': 'Tesco',
            'sainsburys': "Sainsbury's",
            'aldi': 'Aldi',
            'lidl': 'Lidl',
            'morrisons': 'Morrisons',
            'asda': 'Asda',
            'waitrose': 'Waitrose',
            'ms_food': 'M&S Food',
            'coop': 'Co-op',
            'londis': 'Londis',
            'other_supermarket': 'Other Supermarket',
        }
    },
    'food_drink': {
        'name': 'Food & Drink',
        'subcategories': {
            'restaurants': 'Restaurants',
            'cafes': 'Cafes & Coffee',
            'takeaways': 'Takeaways',
            'pubs_bars': 'Pubs & Bars',
            'other_food': 'Other Food & Drink',
        }
    },
    'transport': {
        'name': 'Transport',
        'subcategories': {
            'public_transport': 'Public Transport',
            'fuel': 'Fuel',
            'parking': 'Parking',
            'taxi': 'Taxi',
            'bike': 'Bike',
            'rental': 'Car Rental',
            'car_insurance': 'Car Insurance',
            'tolls': 'Tolls & Road Charges',
            'other_transport': 'Other Transport',
        }
    },
    'shopping': {
        'name': 'Shopping',
        'subcategories': {
            'amazon': 'Amazon',
            'clothing': 'Clothing',
            'electronics': 'Electronics',
            'general_retail': 'General Retail',
            'other_shopping': 'Other Shopping',
        }
    },
    'bills_utilities': {
        'name': 'Bills & Utilities',
        'subcategories': {
            'energy': 'Energy',
            'water': 'Water',
            'phone': 'Phone',
            'broadband': 'Broadband',
            'tv_licence': 'TV Licence',
            'other_bills': 'Other Bills',
        }
    },
    'subscriptions': {
        'name': 'Subscriptions',
        'subcategories': {
            'streaming': 'Streaming',
            'gym': 'Gym',
            'apps': 'Apps',
            'software': 'Software',
            'other_subscriptions': 'Other Subscriptions',
        }
    },
    'entertainment': {
        'name': 'Entertainment & Leisure',
        'subcategories': {
            'cinema': 'Cinema',
            'events': 'Events',
            'sports': 'Sports',
            'hobbies': 'Hobbies',
            'other_entertainment': 'Other Entertainment',
        }
    },
    'health_personal': {
        'name': 'Health & Personal',
        'subcategories': {
            'pharmacy': 'Pharmacy',
            'dentist': 'Dentist',
            'hairdresser': 'Hairdresser',
            'optician': 'Optician',
            'other_health': 'Other Health',
        }
    },
    'travel_holidays': {
        'name': 'Travel & Holidays',
        'subcategories': {
            'hotels': 'Hotels',
            'flights': 'Flights',
            'airbnb': 'Airbnb',
            'travel_insurance': 'Travel Insurance',
            'other_travel': 'Other Travel',
        }
    },
    'personal_transfers': {
        'name': 'Personal Transfers',
        'subcategories': {
            'bank_transfers': 'Bank Transfers',
            'currency_card': 'Currency Card',
            'paypal': 'PayPal',
            'friends_family': 'Friends & Family',
        }
    },
    'bank_fees': {
        'name': 'Bank Fees & Charges',
        'subcategories': {
            'fx_fees': 'Foreign Exchange Fees',
            'interest_charges': 'Interest Charges',
            'other_fees': 'Other Bank Fees',
        }
    },
    'cash_atm': {
        'name': 'Cash & ATM',
        'subcategories': {
            'cash_withdrawals': 'Cash Withdrawals',
        }
    },
    'transfers': {
        'name': 'Inter-Account Transfers',
        'subcategories': {
            'inter_account': 'Inter-Account',
        }
    },
    'uncategorized': {
        'name': 'Uncategorized',
        'subcategories': {}
    },
}


# =============================================================================
# Keyword Rules
# =============================================================================

# Each rule: (patterns, category, subcategory)
# Patterns are matched case-insensitively against description and reference

KEYWORD_RULES = []


def _load_keyword_rules_from_yaml() -> List[Tuple[List[str], str, str]]:
    """Load keyword rules from YAML files in src/keywords/.

    Returns a list of (patterns, category, subcategory) tuples, sorted so that
    longer (more specific) patterns are checked before shorter ones. This
    ensures e.g. "SHELL ENERGY" (bills) is matched before "SHELL" (fuel).
    File iteration order is deterministic (sorted filenames).
    """
    rules = []
    if not os.path.isdir(KEYWORDS_DIR):
        logger.warning(f"Keywords directory not found: {KEYWORDS_DIR}. Using built-in rules.")
        return rules

    for fname in sorted(os.listdir(KEYWORDS_DIR)):
        if not fname.lower().endswith(('.yml', '.yaml')):
            continue
        category_key = os.path.splitext(fname)[0]
        try:
            with open(os.path.join(KEYWORDS_DIR, fname), 'r') as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"Failed to load keywords from {fname}: {e}")
            continue

        # data: mapping of subcategory -> list of patterns
        # Compile patterns to whole-word regexes to avoid substring false
        # positives (e.g. "BAR" matching inside "BARCELONA"). We use
        # negative lookbehind/lookahead for word characters to approximate
        # token boundaries while still allowing punctuation.
        for subcat, patterns in data.items():
            if not patterns:
                continue
            for p in patterns:
                if not p or not isinstance(p, str):
                    continue
                try:
                    regex = re.compile(r"(?<!\w)" + re.escape(p) + r"(?!\w)", re.IGNORECASE)
                except re.error as e:
                    logger.warning(f"Invalid keyword pattern '{p}' in {fname}: {e}")
                    continue
                # Store (regex_list, category, subcategory, pattern_length)
                # pattern_length is used for sorting only.
                rules.append(([regex], category_key, subcat, len(p)))

    # Sort by pattern length descending so longer/more-specific patterns are
    # checked first (e.g. "SHELL ENERGY" before "SHELL", "BP GARAGE" before
    # "BP"). This is critical for first-match-wins semantics.
    rules.sort(key=lambda r: r[3], reverse=True)

    # Strip the length field — callers expect (patterns, category, subcategory)
    rules = [(r[0], r[1], r[2]) for r in rules]

    logger.info(f"Loaded {len(rules)} keyword rules from {KEYWORDS_DIR}")
    return rules


# Populate KEYWORD_RULES from YAML files
KEYWORD_RULES = _load_keyword_rules_from_yaml()


# =============================================================================
# Transaction ID generation
# =============================================================================

def compute_txn_id(date_val, description: str, amount: float,
                   account_id: str = '', balance=None) -> str:
    """Return a deterministic 12-hex-char ID for a transaction.

    The hash is based on (date, description, amount, account_id, balance) so
    the same transaction always produces the same ID across reprocessing runs.
    """
    date_str = date_val.isoformat() if hasattr(date_val, 'isoformat') else str(date_val)
    parts = f"{date_str}|{description}|{amount}|{account_id}|{balance}"
    return hashlib.sha256(parts.encode()).hexdigest()[:12]


def assign_txn_ids(transactions: list) -> None:
    """Assign unique ``txn_id`` to a list of transaction dicts *in-place*.

    If two transactions hash to the same value (true duplicates or hash
    collision), a ``_N`` suffix is appended to disambiguate.
    """
    seen: dict = {}
    for txn in transactions:
        if txn.get('txn_id'):
            # Already has an ID (e.g. from a previous run)
            continue
        raw_id = compute_txn_id(
            txn.get('date', ''),
            txn.get('description', ''),
            txn.get('amount', 0),
            txn.get('account_id', ''),
            txn.get('balance'),
        )
        count = seen.get(raw_id, 0)
        seen[raw_id] = count + 1
        txn['txn_id'] = f"{raw_id}_{count}" if count > 0 else raw_id


# =============================================================================
# Transaction Override Store
# =============================================================================

class TransactionOverrideStore:
    """Manage per-transaction category overrides.

    Stored in ``data/categorized/transaction_overrides.json`` as a dict mapping
    txn_id → {category, subcategory, timestamp, original_category,
    original_subcategory}.
    """

    def __init__(self, path: str = None):
        if path is None:
            categorized_dir = config.get('data.categorized', './data/categorized')
            path = os.path.join(categorized_dir, 'transaction_overrides.json')
        self._path = path
        self._overrides: Dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------------
    def _load(self):
        if os.path.exists(self._path):
            try:
                with open(self._path, 'r') as f:
                    self._overrides = json.load(f)
                logger.info(f"Loaded {len(self._overrides)} transaction overrides")
            except Exception as e:
                logger.warning(f"Could not load transaction overrides: {e}")
                self._overrides = {}

    def save(self):
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        with open(self._path, 'w') as f:
            json.dump(self._overrides, f, indent=2)

    # ------------------------------------------------------------------
    def get(self, txn_id: str) -> Optional[dict]:
        """Return override dict for *txn_id*, or ``None``."""
        return self._overrides.get(txn_id)

    def set(self, txn_id: str, category: str, subcategory: str,
            original_category: str = '', original_subcategory: str = ''):
        """Record a per-transaction override."""
        self._overrides[txn_id] = {
            'category': category,
            'subcategory': subcategory,
            'original_category': original_category,
            'original_subcategory': original_subcategory,
            'timestamp': datetime.now().isoformat(),
        }

    def set_batch(self, overrides: list):
        """Record multiple overrides at once.

        Each item in *overrides* must be a dict with at least ``txn_id``,
        ``category``, ``subcategory``.
        """
        for ov in overrides:
            self.set(
                ov['txn_id'], ov['category'], ov['subcategory'],
                ov.get('original_category', ''),
                ov.get('original_subcategory', ''),
            )

    def apply(self, transactions: list) -> int:
        """Apply stored overrides to a list of transaction dicts *in-place*.

        Returns the number of transactions modified.
        """
        count = 0
        for txn in transactions:
            tid = txn.get('txn_id')
            if not tid:
                continue
            ov = self._overrides.get(tid)
            if ov:
                txn['category'] = ov['category']
                txn['subcategory'] = ov['subcategory']
                txn['categorization_method'] = 'user_override'
                txn['user_corrected'] = True
                count += 1
        return count

    def __len__(self):
        return len(self._overrides)


# =============================================================================
# RuleCategorizer Class
# =============================================================================

class RuleCategorizer:
    """
    Rule-based transaction categorizer.
    
    Categorization priority:
    1. User correction cache (exact description match)
    2. Keyword/pattern rules
    3. Heuristic defaults (income for credits, cash for CSH)
    4. 'Uncategorized' fallback
    """
    
    def __init__(self):
        """Initialize categorizer and load user corrections cache."""
        self.corrections_cache: Dict[str, Tuple[str, str]] = {}
        self._load_corrections_cache()
    
    def _load_corrections_cache(self):
        """
        Load user corrections from user_manual_categorizations.json and user_feedback.json.
        Build a normalized description -> (category, subcategory) lookup.
        """
        categorized_path = config.get('data.categorized', './data/categorized')
        
        # Load from user_feedback.json (Review tab corrections)
        feedback_file = os.path.join(categorized_path, 'user_feedback.json')
        if os.path.exists(feedback_file):
            try:
                with open(feedback_file, 'r') as f:
                    feedback_data = json.load(f)
                for entry in feedback_data:
                    desc = self._normalize_description(entry.get('original_description', ''))
                    if desc:
                        category = entry.get('corrected_category', '')
                        subcategory = entry.get('corrected_subcategory', '')
                        if category:
                            self.corrections_cache[desc] = (category, subcategory)
                logger.info(f"Loaded {len(self.corrections_cache)} corrections from user_feedback.json")
            except Exception as e:
                logger.warning(f"Error loading user_feedback.json: {e}")
        
        # Also check training_data/user_manual_categorizations.json
        manual_file = os.path.join('training_data', 'user_manual_categorizations.json')
        if os.path.exists(manual_file):
            try:
                with open(manual_file, 'r') as f:
                    manual_data = json.load(f)
                for entry in manual_data:
                    desc = self._normalize_description(entry.get('description', ''))
                    if desc:
                        category = entry.get('category', '')
                        subcategory = entry.get('subcategory', '')
                        if category:
                            self.corrections_cache[desc] = (category, subcategory)
                logger.info(f"Loaded additional corrections from user_manual_categorizations.json")
            except Exception as e:
                logger.warning(f"Error loading user_manual_categorizations.json: {e}")
    
    def _normalize_description(self, description: str) -> str:
        """Normalize description for matching (uppercase, strip whitespace)."""
        if not description:
            return ''
        return description.upper().strip()

    def _prefix_match_corrections(self, desc: str) -> Optional[Tuple[str, str]]:
        """Find a correction cache entry that shares a prefix with desc.

        Handles HSBC's 18-char description truncation and minor variants such
        as "HALF MOON" matching feedback "HALF MOON OXFORD".

        Rules for a valid match:
        - Shared prefix length >= 6 characters
        - Shared prefix covers >= 60% of the shorter string's length
        - Exactly one distinct (category, subcategory) pair among all matches
          (ambiguous multi-category hits are skipped to avoid false positives)

        Returns (category, subcategory) or None.
        """
        if not desc or len(desc) < 6:
            return None

        candidates = []
        for cached_desc, (cat, subcat) in self.corrections_cache.items():
            # Determine the length of the common prefix
            prefix_len = 0
            for a, b in zip(desc, cached_desc):
                if a == b:
                    prefix_len += 1
                else:
                    break

            if prefix_len < 6:
                continue

            shorter_len = min(len(desc), len(cached_desc))
            if prefix_len / shorter_len < 0.60:
                continue

            candidates.append((cat, subcat))

        if not candidates:
            return None

        # Require all candidates to agree on (category, subcategory)
        unique = set(candidates)
        if len(unique) == 1:
            return unique.pop()

        # Multiple different categories — too ambiguous, skip
        return None

    @staticmethod
    def _strip_gateway_prefix(description: str) -> str:
        """Strip known payment-gateway prefixes that obscure the vendor name.

        Many card processors prepend a prefix before the actual vendor name,
        e.g. "ZETTLE_*MEDINA KEB" or "SUMUP  *TAXI RIDE". Stripping these
        prefixes lets the vendor name flow through keyword rules and the
        corrections cache as if the transaction had been described plainly.

        The original description is never modified on the Transaction object;
        this helper is only called on the string used for matching.
        """
        import re as _re
        # Ordered from most-specific to least-specific to avoid partial strips.
        # Each pattern anchors at the start of the string and is case-insensitive.
        GATEWAY_PATTERNS = [
            r'^ZETTLE_?\*',       # ZETTLE_*VENDOR or ZETTLE*VENDOR
            r'^ZTL\*',            # ZTL*VENDOR
            r'^IZ \*',            # IZ *VENDOR  (iZettle legacy)
            r'^SUMUP\s+\*',       # SUMUP  *VENDOR
            r'^SQ \*',            # SQ *VENDOR  (Square)
            r'^PP\*',             # PP*VENDOR   (PayPal)
            r'^CMP\*\s*',         # CMP* VENDOR
            r'^CLR\*',            # CLR*VENDOR
            r'^SP \*',            # SP *VENDOR  (Stripe)
            r'^STRIPE\*',         # STRIPE*VENDOR
        ]
        for pat in GATEWAY_PATTERNS:
            stripped = _re.sub(pat, '', description, flags=_re.IGNORECASE).strip()
            if stripped and stripped != description:
                return stripped
        return description
    
    def predict_category(self, transaction: Transaction) -> Tuple[str, str, float]:
        """
        Predict category and subcategory for a transaction.
        
        Args:
            transaction: Transaction object
            
        Returns:
            Tuple of (category, subcategory, confidence)
            Confidence is 1.0 for rule matches, 0.5 for heuristics, 0.0 for uncategorized
        """
        desc = self._normalize_description(transaction.description)
        # Strip known payment-gateway prefixes (ZETTLE_*, ZTL*, IZ *, etc.)
        # so the vendor name behind the prefix can be matched by rules and cache.
        desc_for_matching = self._normalize_description(
            self._strip_gateway_prefix(transaction.description)
        )
        ref = self._normalize_description(transaction.reference) if transaction.reference else ''
        combined = f"{desc_for_matching} {ref}".strip()

        # Tier 1: User corrections cache
        # Pass 1 — exact match on original description
        if desc in self.corrections_cache:
            category, subcategory = self.corrections_cache[desc]
            return category, subcategory, 1.0
        # Pass 2 — exact match on gateway-stripped description
        if desc_for_matching != desc and desc_for_matching in self.corrections_cache:
            category, subcategory = self.corrections_cache[desc_for_matching]
            return category, subcategory, 1.0
        # Pass 3 — prefix match to handle HSBC 18-char truncation and minor
        # variants (e.g. "HALF MOON" matches feedback "HALF MOON OXFORD").
        # Rules: the shared prefix must be >= 6 chars AND cover >= 60% of the
        # shorter string. Require a unique category match to avoid false
        # positives when multiple feedback entries share the same short prefix.
        best_match = self._prefix_match_corrections(desc_for_matching)
        if best_match:
            return best_match[0], best_match[1], 0.9
        
        # Tier 2: Keyword rules (regex search against combined description)
        for patterns, category, subcategory in KEYWORD_RULES:
            for pattern in patterns:
                # pattern may be a compiled regex (preferred) or a plain string
                if hasattr(pattern, 'search'):
                    if pattern.search(combined):
                        return category, subcategory, 1.0
                else:
                    # Fallback to case-insensitive substring match for
                    # backwards compatibility with any remaining string
                    if pattern.upper() in combined:
                        return category, subcategory, 1.0

        # Tier 3: Uncategorized (credits and debits alike)
        # Credits are no longer auto-assigned to income; they go through
        # keyword rules and user corrections like everything else.
        return 'uncategorized', '', 0.0
    
    def categorize_transactions(self, transactions: List[Transaction]) -> List[Dict]:
        """
        Categorize a list of transactions.
        
        Args:
            transactions: List of Transaction objects
            
        Returns:
            List of categorized transaction dictionaries (each with a ``txn_id``)
        """
        categorized = []
        
        for transaction in transactions:
            category, subcategory, confidence = self.predict_category(transaction)
            
            # Determine categorization method based on source
            desc_normalized = self._normalize_description(transaction.description)
            if desc_normalized in self.corrections_cache:
                method = 'user_corrected'
            elif confidence == 1.0:
                method = 'rule'
            else:
                method = 'uncategorized'
            
            categorized_txn = {
                'date': transaction.date.isoformat(),
                'description': transaction.description,
                'amount': transaction.amount,
                'balance': transaction.balance,
                'transaction_type': transaction.transaction_type,
                'payment_method': transaction.payment_method,
                'reference': transaction.reference if hasattr(transaction, 'reference') else None,
                'account': getattr(transaction, 'account', None),
                'account_id': getattr(transaction, 'account_id', None),
                'category': category,
                'subcategory': subcategory,
                'ml_confidence': confidence,  # Keep field name for compatibility
                'categorization_method': method,
            }
            
            categorized.append(categorized_txn)
        
        # Assign deterministic txn_ids and apply any per-transaction overrides
        assign_txn_ids(categorized)
        override_store = TransactionOverrideStore()
        applied = override_store.apply(categorized)
        if applied:
            logger.info(f"Applied {applied} per-transaction overrides")

        return categorized
    
    @staticmethod
    def get_categories() -> Dict[str, Any]:
        """
        Get the category taxonomy, merged with user-defined categories.
        
        User categories (from user_categories.json) override/extend hardcoded CATEGORIES.
        
        Returns:
            Dict mapping category keys to category info with subcategories
        """
        # Start with hardcoded categories
        merged_categories = {}
        for key, category_data in CATEGORIES.items():
            merged_categories[key] = {
                'name': category_data.get('name'),
                'subcategories': dict(category_data.get('subcategories', {}))
            }
        
        # Load and merge user categories if they exist
        try:
            user_categories_path = os.path.join(config.get('data.categorized', './data/categorized'), 'user_categories.json')
            if os.path.exists(user_categories_path):
                with open(user_categories_path, 'r') as f:
                    user_data = json.load(f)
                
                if 'categories' in user_data:
                    for cat_key, cat_data in user_data['categories'].items():
                        if cat_key in merged_categories:
                            # Merge subcategories into existing category
                            merged_categories[cat_key]['subcategories'].update(
                                cat_data.get('subcategories', {})
                            )
                        else:
                            # Add new user-defined category
                            merged_categories[cat_key] = {
                                'name': cat_data.get('name'),
                                'subcategories': dict(cat_data.get('subcategories', {}))
                            }
        except Exception as e:
            logger.warning(f"Could not load user categories: {e}")
        
        return merged_categories
    
    @staticmethod
    def add_user_subcategory(category_key: str, subcat_key: str, subcat_label: str) -> bool:
        """
        Add a new subcategory to a category (user-defined or existing).
        
        Args:
            category_key: Category key (lowercase, e.g. 'fishing')
            subcat_key: Subcategory key (lowercase, e.g. 'tackle')
            subcat_label: Display label for subcategory (e.g. 'Tackle & Equipment')
        
        Returns:
            True if successful, False otherwise
        """
        try:
            user_categories_path = os.path.join(config.get('data.categorized', './data/categorized'), 'user_categories.json')
            
            # Create data directory if it doesn't exist
            os.makedirs(os.path.dirname(user_categories_path), exist_ok=True)
            
            # Load existing user categories or start fresh
            if os.path.exists(user_categories_path):
                with open(user_categories_path, 'r') as f:
                    user_data = json.load(f)
            else:
                user_data = {'categories': {}}
            
            # Ensure the category exists (may be system category or new user category)
            if category_key not in user_data['categories']:
                # Check if it's a system category - if so, we need to add it to user data
                if category_key in CATEGORIES:
                    system_cat = CATEGORIES[category_key]
                    user_data['categories'][category_key] = {
                        'name': system_cat.get('name'),
                        'subcategories': {}
                    }
                else:
                    # New user category without system data - create with minimal info
                    user_data['categories'][category_key] = {
                        'name': category_key.replace('_', ' ').title(),
                        'subcategories': {}
                    }
            
            # Add the subcategory
            user_data['categories'][category_key]['subcategories'][subcat_key] = subcat_label
            
            # Write back to file
            with open(user_categories_path, 'w') as f:
                json.dump(user_data, f, indent=2)
            
            logger.info(f"Added user subcategory: {category_key} → {subcat_key}")
            return True
            
        except Exception as e:
            logger.error(f"Error adding user subcategory: {e}")
            return False
    
    @staticmethod
    def add_user_category(category_key: str, category_name: str, 
                          first_subcat_key: Optional[str] = None,
                          first_subcat_label: Optional[str] = None) -> bool:
        """
        Add a new user-defined category with optional first subcategory.
        
        Args:
            category_key: Category key (lowercase, e.g. 'fishing')
            category_name: Display name (e.g. 'Fishing')
            first_subcat_key: Optional first subcategory key (e.g. 'tackle')
            first_subcat_label: Optional first subcategory label (e.g. 'Tackle & Equipment')
        
        Returns:
            True if successful, False otherwise
        """
        try:
            user_categories_path = os.path.join(config.get('data.categorized', './data/categorized'), 'user_categories.json')
            
            # Create data directory if it doesn't exist
            os.makedirs(os.path.dirname(user_categories_path), exist_ok=True)
            
            # Load existing user categories or start fresh
            if os.path.exists(user_categories_path):
                with open(user_categories_path, 'r') as f:
                    user_data = json.load(f)
            else:
                user_data = {'categories': {}}
            
            # Add the new category
            subcategories = {}
            if first_subcat_key and first_subcat_label:
                subcategories[first_subcat_key] = first_subcat_label
            
            user_data['categories'][category_key] = {
                'name': category_name,
                'subcategories': subcategories
            }
            
            # Write back to file
            with open(user_categories_path, 'w') as f:
                json.dump(user_data, f, indent=2)
            
            logger.info(f"Added user category: {category_key} ({category_name})")
            return True
            
        except Exception as e:
            logger.error(f"Error adding user category: {e}")
            return False
    
    @staticmethod
    def get_category_list() -> List[str]:
        """Get list of category keys."""
        return list(CATEGORIES.keys())
