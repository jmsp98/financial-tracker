# Phase 1: Rule-Based Categorizer

## Objective

Replace `PureMLCategorizer` with a new `RuleCategorizer` that uses:
1. User correction cache (highest priority)
2. Keyword/pattern rules
3. Heuristic defaults
4. "Uncategorized" fallback

**Time saved:** 15-40 seconds (entire ML inference loop eliminated)

## Files to Create

| File | Action |
|------|--------|
| `src/rule_categorizer.py` | CREATE - new file |

## Files Modified

None in this phase. Dashboard integration is Phase 5.

---

## Task 1.1: Create `src/rule_categorizer.py`

Create a new file at `src/rule_categorizer.py` with the following complete content:

```python
"""
Rule-based transaction categorizer.

Matches user corrections first, then keyword/pattern rules, then heuristics.
Provides the same interface as PureMLCategorizer:
  - categorize_transactions(transactions: List[Transaction]) -> List[Dict]
  - predict_category(transaction) -> Tuple[str, str, float]

This is intentionally lightweight and deterministic.
"""

import json
import os
import re
import logging
from datetime import datetime
from typing import List, Dict, Tuple, Optional, Any

from .parsers import Transaction
from .config import config

logger = logging.getLogger(__name__)


# =============================================================================
# Category Taxonomy (14 categories)
# =============================================================================

CATEGORIES = {
    'income': {
        'name': 'Income',
        'subcategories': {
            'salary': 'Salary',
            'refunds': 'Refunds',
            'interest': 'Interest',
            'other_income': 'Other Income',
        }
    },
    'housing': {
        'name': 'Housing',
        'subcategories': {
            'rent': 'Rent',
            'mortgage': 'Mortgage',
            'council_tax': 'Council Tax',
            'home_insurance': 'Home Insurance',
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
            'tfl': 'TfL',
            'rail': 'Rail',
            'fuel': 'Fuel',
            'parking': 'Parking',
            'rideshare': 'Rideshare/Taxi',
            'car_insurance': 'Car Insurance',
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
            'between_accounts': 'Between Accounts',
            'gifts': 'Gifts',
        }
    },
    'cash_atm': {
        'name': 'Cash & ATM',
        'subcategories': {
            'cash_withdrawals': 'Cash Withdrawals',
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

KEYWORD_RULES = [
    # ----- Supermarkets -----
    (['TESCO', 'TESCO STORES', 'TESCO EXPRESS'], 'supermarkets', 'tesco'),
    (['SAINSBURY', 'SAINSBURYS', "SAINSBURY'S"], 'supermarkets', 'sainsburys'),
    (['ALDI'], 'supermarkets', 'aldi'),
    (['LIDL'], 'supermarkets', 'lidl'),
    (['MORRISONS', 'WM MORRISONS'], 'supermarkets', 'morrisons'),
    (['ASDA'], 'supermarkets', 'asda'),
    (['WAITROSE'], 'supermarkets', 'waitrose'),
    (['M&S FOOD', 'MARKS SPENCER FOOD', 'M&S SIMPLY FOOD'], 'supermarkets', 'ms_food'),
    (['CO-OP', 'COOP ', 'CO OP'], 'supermarkets', 'coop'),
    (['ICELAND'], 'supermarkets', 'other_supermarket'),
    
    # ----- Food & Drink -----
    # Cafes & Coffee
    (['STARBUCKS'], 'food_drink', 'cafes'),
    (['COSTA COFFEE', 'COSTA '], 'food_drink', 'cafes'),
    (['CAFFE NERO', 'NERO '], 'food_drink', 'cafes'),
    (['PRET A MANGER', 'PRET '], 'food_drink', 'cafes'),
    (['GREGGS'], 'food_drink', 'cafes'),
    
    # Restaurants
    (['MCDONALDS', "MCDONALD'S", 'MCD '], 'food_drink', 'restaurants'),
    (['BURGER KING', 'BK '], 'food_drink', 'restaurants'),
    (['KFC'], 'food_drink', 'restaurants'),
    (['SUBWAY'], 'food_drink', 'restaurants'),
    (['NANDOS', "NANDO'S"], 'food_drink', 'restaurants'),
    (['WAGAMAMA'], 'food_drink', 'restaurants'),
    (['PIZZA HUT'], 'food_drink', 'restaurants'),
    (['DOMINOS', "DOMINO'S"], 'food_drink', 'takeaways'),
    (['PIZZA EXPRESS'], 'food_drink', 'restaurants'),
    (['ITSU'], 'food_drink', 'restaurants'),
    (['LEON '], 'food_drink', 'restaurants'),
    (['WASABI'], 'food_drink', 'restaurants'),
    (['TORTILLA'], 'food_drink', 'restaurants'),
    (['CHIPOTLE'], 'food_drink', 'restaurants'),
    (['FIVE GUYS'], 'food_drink', 'restaurants'),
    (['GBK', 'GOURMET BURGER'], 'food_drink', 'restaurants'),
    (['FRANKIE BENNY', 'FRANKIE & BENNY'], 'food_drink', 'restaurants'),
    (['WETHERSPOON', 'WETHERSPOONS', 'J D WETHERSPOON'], 'food_drink', 'pubs_bars'),
    
    # Takeaways & Delivery
    (['DELIVEROO'], 'food_drink', 'takeaways'),
    (['UBER EATS', 'UBEREATS'], 'food_drink', 'takeaways'),
    (['JUST EAT', 'JUSTEAT'], 'food_drink', 'takeaways'),
    
    # ----- Transport -----
    # TfL & Rail
    (['TFL', 'TFL.GOV', 'TRANSPORT FOR LONDON'], 'transport', 'tfl'),
    (['TRAINLINE'], 'transport', 'rail'),
    (['GWR', 'GREAT WESTERN'], 'transport', 'rail'),
    (['SOUTHERN RAIL', 'THAMESLINK', 'SOUTHEASTERN'], 'transport', 'rail'),
    (['AVANTI', 'LNER', 'CROSSCOUNTRY'], 'transport', 'rail'),
    (['NATIONAL RAIL'], 'transport', 'rail'),
    
    # Fuel
    (['BP ', 'BP GARAGE'], 'transport', 'fuel'),
    (['SHELL'], 'transport', 'fuel'),
    (['ESSO'], 'transport', 'fuel'),
    (['TEXACO'], 'transport', 'fuel'),
    (['GULF'], 'transport', 'fuel'),
    (['SAINSBURYS PETROL', 'TESCO PETROL', 'ASDA PETROL'], 'transport', 'fuel'),
    
    # Taxi
    (['UBER ', 'UBER* '], 'transport', 'taxi'),
    (['BOLT.EU', 'BOLT APP'], 'transport', 'taxi'),
    (['FREENOW', 'FREE NOW'], 'transport', 'taxi'),
    (['ADDISON LEE'], 'transport', 'taxi'),
    
    # Parking
    (['NCP ', 'NCP PARKING'], 'transport', 'parking'),
    (['RINGGO', 'RINGO'], 'transport', 'parking'),
    (['PAYBYPHONE'], 'transport', 'parking'),
    (['PARKOPEDIA'], 'transport', 'parking'),
    
    # ----- Shopping -----
    (['AMAZON', 'AMZN', 'AMZ*'], 'shopping', 'amazon'),
    (['EBAY'], 'shopping', 'general_retail'),
    (['ARGOS'], 'shopping', 'electronics'),
    (['CURRYS', 'CURRY PC'], 'shopping', 'electronics'),
    (['JOHN LEWIS'], 'shopping', 'general_retail'),
    (['PRIMARK'], 'shopping', 'clothing'),
    (['H&M', 'H & M'], 'shopping', 'clothing'),
    (['ZARA'], 'shopping', 'clothing'),
    (['NEXT '], 'shopping', 'clothing'),
    (['UNIQLO'], 'shopping', 'clothing'),
    (['ASOS'], 'shopping', 'clothing'),
    (['TKMAXX', 'TK MAXX'], 'shopping', 'clothing'),
    (['IKEA'], 'shopping', 'general_retail'),
    (['WILKO'], 'shopping', 'general_retail'),
    (['B&Q'], 'shopping', 'general_retail'),
    (['HOMEBASE'], 'shopping', 'general_retail'),
    (['SCREWFIX'], 'shopping', 'general_retail'),
    (['TOOLSTATION'], 'shopping', 'general_retail'),
    
    # ----- Bills & Utilities -----
    (['BRITISH GAS', 'CENTRICA'], 'bills_utilities', 'energy'),
    (['EDF ENERGY', 'EDF '], 'bills_utilities', 'energy'),
    (['E.ON', 'EON '], 'bills_utilities', 'energy'),
    (['SCOTTISH POWER'], 'bills_utilities', 'energy'),
    (['OCTOPUS ENERGY'], 'bills_utilities', 'energy'),
    (['BULB ENERGY'], 'bills_utilities', 'energy'),
    (['OVO ENERGY'], 'bills_utilities', 'energy'),
    (['THAMES WATER', 'SEVERN TRENT', 'UNITED UTILITIES', 'ANGLIAN WATER'], 'bills_utilities', 'water'),
    (['TV LICENCE', 'TV LICENSING'], 'bills_utilities', 'tv_licence'),
    (['EE LIMITED', 'EE LTD'], 'bills_utilities', 'phone'),
    (['VODAFONE'], 'bills_utilities', 'phone'),
    (['O2 ', 'O2-'], 'bills_utilities', 'phone'),
    (['THREE ', '3 MOBILE'], 'bills_utilities', 'phone'),
    (['GIFFGAFF'], 'bills_utilities', 'phone'),
    (['BT GROUP', 'BT DIRECT'], 'bills_utilities', 'broadband'),
    (['SKY DIGITAL', 'SKY UK'], 'bills_utilities', 'broadband'),
    (['VIRGIN MEDIA'], 'bills_utilities', 'broadband'),
    (['TALKTALK'], 'bills_utilities', 'broadband'),
    (['PLUSNET'], 'bills_utilities', 'broadband'),
    
    # ----- Subscriptions -----
    (['NETFLIX'], 'subscriptions', 'streaming'),
    (['SPOTIFY'], 'subscriptions', 'streaming'),
    (['APPLE.COM/BILL', 'APPLE COM BILL', 'ITUNES'], 'subscriptions', 'apps'),
    (['GOOGLE *', 'GOOGLE PLAY'], 'subscriptions', 'apps'),
    (['DISNEY PLUS', 'DISNEY+', 'DISNEYPLUS'], 'subscriptions', 'streaming'),
    (['AMAZON PRIME', 'PRIME VIDEO'], 'subscriptions', 'streaming'),
    (['NOW TV', 'NOWTV'], 'subscriptions', 'streaming'),
    (['YOUTUBE PREMIUM'], 'subscriptions', 'streaming'),
    (['AUDIBLE'], 'subscriptions', 'apps'),
    (['PURE GYM', 'PUREGYM'], 'subscriptions', 'gym'),
    (['THE GYM GROUP', 'GYM GROUP'], 'subscriptions', 'gym'),
    (['DAVID LLOYD'], 'subscriptions', 'gym'),
    (['NUFFIELD HEALTH'], 'subscriptions', 'gym'),
    (['VIRGIN ACTIVE'], 'subscriptions', 'gym'),
    
    # ----- Entertainment -----
    (['ODEON'], 'entertainment', 'cinema'),
    (['VUE CINEMA', 'VUE '], 'entertainment', 'cinema'),
    (['CINEWORLD'], 'entertainment', 'cinema'),
    (['PICTUREHOUSE'], 'entertainment', 'cinema'),
    (['TICKETMASTER'], 'entertainment', 'events'),
    (['EVENTBRITE'], 'entertainment', 'events'),
    (['DICE.FM', 'DICE FM'], 'entertainment', 'events'),
    (['AXS.COM'], 'entertainment', 'events'),
    
    # ----- Health & Personal -----
    (['BOOTS'], 'health_personal', 'pharmacy'),
    (['SUPERDRUG'], 'health_personal', 'pharmacy'),
    (['LLOYDS PHARMACY'], 'health_personal', 'pharmacy'),
    (['SPECSAVERS'], 'health_personal', 'optician'),
    (['VISION EXPRESS'], 'health_personal', 'optician'),
    
    # ----- Travel & Holidays -----
    (['BOOKING.COM'], 'travel_holidays', 'hotels'),
    (['HOTELS.COM'], 'travel_holidays', 'hotels'),
    (['EXPEDIA'], 'travel_holidays', 'hotels'),
    (['AIRBNB'], 'travel_holidays', 'airbnb'),
    (['RYANAIR'], 'travel_holidays', 'flights'),
    (['EASYJET'], 'travel_holidays', 'flights'),
    (['BRITISH AIRWAYS', 'BA '], 'travel_holidays', 'flights'),
    (['JET2'], 'travel_holidays', 'flights'),
    (['SKYSCANNER'], 'travel_holidays', 'flights'),
]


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
        ref = self._normalize_description(transaction.reference) if transaction.reference else ''
        combined = f"{desc} {ref}".strip()
        
        # Tier 1: User corrections cache (exact match)
        if desc in self.corrections_cache:
            category, subcategory = self.corrections_cache[desc]
            return category, subcategory, 1.0
        
        # Tier 2: Keyword rules
        for patterns, category, subcategory in KEYWORD_RULES:
            for pattern in patterns:
                if pattern.upper() in combined:
                    return category, subcategory, 1.0
        
        # Tier 3: Heuristic defaults
        # Credit transactions -> Income
        if transaction.amount > 0:
            return 'income', 'other_income', 0.5
        
        # Cash withdrawals
        payment_method = (transaction.payment_method or '').upper()
        if payment_method == 'CSH' or 'ATM' in desc:
            return 'cash_atm', 'cash_withdrawals', 0.5
        
        # Transfers
        if payment_method in ('TFR', 'FP', 'FPI', 'FPO', 'BP') or 'TRANSFER' in desc:
            return 'personal_transfers', 'bank_transfers', 0.5
        
        # Tier 4: Uncategorized
        return 'uncategorized', '', 0.0
    
    def categorize_transactions(self, transactions: List[Transaction]) -> List[Dict]:
        """
        Categorize a list of transactions.
        
        Args:
            transactions: List of Transaction objects
            
        Returns:
            List of categorized transaction dictionaries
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
            elif confidence == 0.5:
                method = 'heuristic'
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
                'category': category,
                'subcategory': subcategory,
                'ml_confidence': confidence,  # Keep field name for compatibility
                'categorization_method': method,
            }
            
            categorized.append(categorized_txn)
        
        return categorized
    
    @staticmethod
    def get_categories() -> Dict[str, Any]:
        """
        Get the category taxonomy.
        
        Returns:
            Dict mapping category keys to category info with subcategories
        """
        return CATEGORIES
    
    @staticmethod
    def get_category_list() -> List[str]:
        """Get list of category keys."""
        return list(CATEGORIES.keys())
```

---

## Task 1.2: Test the Rule Categorizer

After creating the file, test it standalone:

```bash
cd "$(git rev-parse --show-toplevel)"
python -c "
from src.rule_categorizer import RuleCategorizer
from src.parsers import Transaction
from datetime import datetime

# Create test transactions
txns = [
    Transaction(
        date=datetime.now(),
        description='TESCO STORES 1234',
        amount=-25.50,
        balance=1000.0,
        transaction_type='debit',
        payment_method='VIS',
        merchant='TESCO',
        location=None,
        raw_description='TESCO STORES 1234',
    ),
    Transaction(
        date=datetime.now(),
        description='SALARY FROM EMPLOYER',
        amount=2500.0,
        balance=3500.0,
        transaction_type='credit',
        payment_method='BACS',
        merchant='EMPLOYER',
        location=None,
        raw_description='SALARY FROM EMPLOYER',
    ),
    Transaction(
        date=datetime.now(),
        description='RANDOM MERCHANT XYZ',
        amount=-10.0,
        balance=3490.0,
        transaction_type='debit',
        payment_method='VIS',
        merchant='RANDOM',
        location=None,
        raw_description='RANDOM MERCHANT XYZ',
    ),
]

categorizer = RuleCategorizer()
results = categorizer.categorize_transactions(txns)

for r in results:
    print(f\"{r['description'][:30]:30} -> {r['category']:15} / {r['subcategory']:15} ({r['categorization_method']})\")
"
```

Expected output:
```
TESCO STORES 1234              -> supermarkets    / tesco           (rule)
SALARY FROM EMPLOYER           -> income          / other_income    (heuristic)
RANDOM MERCHANT XYZ            -> uncategorized   /                 (uncategorized)
```

---

## Verification Checklist

- [ ] File `src/rule_categorizer.py` created
- [ ] No syntax errors (Python imports successfully)
- [ ] Test transactions categorize correctly
- [ ] `RuleCategorizer.get_categories()` returns the category taxonomy
- [ ] User corrections cache loads without errors (even if files don't exist)

---

## Next Phase

Proceed to Phase 2: Eliminate Redundant PDF Opens
