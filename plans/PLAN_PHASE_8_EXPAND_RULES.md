# Phase 8: Expand Keyword Rules

## Goal
1. Scan current uncategorized transactions to identify missing rules
2. Add new keyword rules to `src/rule_categorizer.py`
3. Provide a methodology for ongoing rule expansion

## Files Affected

| File | Action |
|------|--------|
| `src/rule_categorizer.py` | MODIFY (add new KEYWORD_RULES entries) |
| `scripts/suggest_rules.py` | CREATE (rule suggestion script) |

## Implementation Steps

### Task 8.1: Create rule suggestion script

Create `scripts/suggest_rules.py`:

```python
#!/usr/bin/env python3
"""
Analyze uncategorized transactions and suggest new keyword rules.
Outputs a report of frequent uncategorized descriptions that could become rules.
"""

import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src.rule_categorizer import RuleCategorizer, KEYWORD_RULES

def main():
    # Load categorized transactions
    data_file = 'data/categorized/all_categorized_transactions.json'
    if not os.path.exists(data_file):
        print(f"Error: {data_file} not found. Run the dashboard first.")
        return 1
    
    with open(data_file, 'r') as f:
        transactions = json.load(f)
    
    # Find uncategorized transactions
    uncategorized = [
        t for t in transactions 
        if t.get('category', '').lower() in ('uncategorized', 'unknown', '')
    ]
    
    print(f"Total transactions: {len(transactions)}")
    print(f"Uncategorized: {len(uncategorized)}")
    print()
    
    if not uncategorized:
        print("No uncategorized transactions found!")
        return 0
    
    # Count by description
    desc_counts = Counter(t['description'].strip() for t in uncategorized)
    
    # Get existing patterns for deduplication
    existing_patterns = set()
    for patterns, _, _ in KEYWORD_RULES:
        for p in patterns:
            existing_patterns.add(p.upper())
    
    print("=" * 70)
    print("SUGGESTED NEW RULES (sorted by frequency)")
    print("=" * 70)
    print()
    
    # Group suggestions by likely category
    suggestions = []
    for desc, count in desc_counts.most_common(50):
        desc_upper = desc.upper()
        
        # Skip if already covered by a rule
        already_matched = any(p in desc_upper for p in existing_patterns)
        if already_matched:
            continue
        
        # Suggest category based on keywords
        suggested_cat = guess_category(desc_upper)
        
        suggestions.append({
            'description': desc,
            'count': count,
            'suggested_category': suggested_cat,
        })
    
    # Print suggestions
    for i, s in enumerate(suggestions[:30], 1):
        print(f"{i:2}. [{s['count']:3}x] {s['description'][:50]}")
        print(f"      Suggested: {s['suggested_category']}")
        print()
    
    # Print as code
    print()
    print("=" * 70)
    print("COPY-PASTE CODE FOR rule_categorizer.py KEYWORD_RULES:")
    print("=" * 70)
    print()
    
    for s in suggestions[:20]:
        # Extract likely keyword (first significant word)
        keyword = extract_keyword(s['description'])
        cat, subcat = s['suggested_category']
        print(f"    (['{keyword}'], '{cat}', '{subcat}'),")
    
    return 0


def guess_category(desc_upper):
    """Guess category based on common keywords in description."""
    
    # Shopping indicators
    if any(kw in desc_upper for kw in ['SHOPPING', 'RETAIL', 'STORE', 'SHOP']):
        return ('shopping', 'general_retail')
    if any(kw in desc_upper for kw in ['M&S', 'MARKS', 'SPENCER']):
        return ('supermarkets', 'ms_food')
    if any(kw in desc_upper for kw in ['MAXX', 'TK ']):
        return ('shopping', 'clothing')
    
    # Food indicators
    if any(kw in desc_upper for kw in ['CAFE', 'COFFEE', 'BAKERY']):
        return ('food_drink', 'cafes')
    if any(kw in desc_upper for kw in ['RESTAURANT', 'KITCHEN', 'GRILL', 'BURGER']):
        return ('food_drink', 'restaurants')
    if any(kw in desc_upper for kw in ['PUB', 'BAR', 'TAVERN']):
        return ('food_drink', 'pubs_bars')
    
    # Transport
    if any(kw in desc_upper for kw in ['PARKING', 'CAR PARK']):
        return ('transport', 'parking')
    if any(kw in desc_upper for kw in ['PETROL', 'FUEL', 'GARAGE']):
        return ('transport', 'fuel')
    
    # Bills
    if any(kw in desc_upper for kw in ['COUNCIL', 'TAX']):
        return ('housing', 'council_tax')
    if any(kw in desc_upper for kw in ['INSURANCE']):
        return ('bills_utilities', 'other_bills')
    
    # Default
    return ('uncategorized', '')


def extract_keyword(desc):
    """Extract the most significant keyword from a description."""
    # Remove common prefixes
    desc = desc.upper()
    for prefix in ['VIS ', 'DD ', 'BP ', 'CR ', 'FPI ', 'FPO ', 'TFR ', 'SO ']:
        if desc.startswith(prefix):
            desc = desc[len(prefix):]
    
    # Take first 2-3 words as keyword
    words = desc.split()[:3]
    return ' '.join(words)


if __name__ == '__main__':
    sys.exit(main())
```

### Task 8.2: Add known missing rules to KEYWORD_RULES

In `src/rule_categorizer.py`, add these rules to the appropriate sections (supermarkets/shopping):

```python
# ----- Supermarkets -----
(['MARKS&SPENCER', 'MARKS & SPENCER', 'MARKS SPENCER', 'M&S ', 'M & S '], 'supermarkets', 'ms_food'),

# ----- Shopping -----
(['T K MAXX', 'TK MAXX', 'TKMAXX'], 'shopping', 'clothing'),
(['SHOPPING C', 'SHOPPING CENTRE', 'SHOPPING CENTER'], 'shopping', 'general_retail'),
```

### Task 8.3: Run suggest_rules.py and review output

```bash
python scripts/suggest_rules.py
```

Review the output and manually add high-frequency uncategorized patterns to `KEYWORD_RULES`.

### Task 8.4: Reprocess after adding rules

```bash
python scripts/run_dashboard.py --reprocess
```

## Verification Checklist

- [ ] `scripts/suggest_rules.py` runs and shows uncategorized transactions
- [ ] MARKS&SPENCER PLC now categorizes as supermarkets/ms_food
- [ ] T K MAXX now categorizes as shopping/clothing
- [ ] WATFORD SHOPPING C now categorizes as shopping/general_retail
- [ ] Running suggest_rules.py shows fewer uncategorized after adding rules
