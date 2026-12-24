#!/usr/bin/env python3
"""
Analyze categorized transactions and generate keyword rule suggestions.

Two strategies:
  1. **User-corrected rules** — descriptions where the user manually set a
     category. These are high-confidence candidates for permanent YAML rules.
  2. **Uncategorized frequency** — frequently-occurring descriptions that
     remain uncategorized. The script guesses a category from tokens in the
     description.

Usage:
  python scripts/suggest_rules.py             # Print suggestions to stdout
  python scripts/suggest_rules.py --apply     # Append new rules to YAML files
  python scripts/suggest_rules.py --dry-run   # Show what --apply would do

Run this after you have generated data/categorized/all_categorized_transactions.json.
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

try:
    from src.rule_categorizer import KEYWORD_RULES, CATEGORIES
except Exception:
    KEYWORD_RULES = []
    CATEGORIES = {}

KEYWORDS_DIR = os.path.join(os.path.dirname(__file__), '..', 'src', 'keywords')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Common noise words that should never become keyword rules
NOISE_WORDS = {
    'THE', 'AND', 'FOR', 'LTD', 'LIMITED', 'PLC', 'INC', 'UK', 'CO',
    'INT', 'REF', 'FROM', 'PAYMENT', 'VISA', 'CARD', 'DEBIT', 'CREDIT',
    'DD', 'SO', 'BP', 'FP', 'CR', 'DR', 'VIS', 'PURCHASE', 'ON',
    'WWW', 'COM', 'ORG', 'NET', 'HTTP', 'HTTPS', 'GBR', 'GBP', 'USD',
}

# Gateway prefixes to strip before keyword extraction
GATEWAY_PATTERNS = [
    r'^ZETTLE_?\*', r'^ZTL\*', r'^IZ \*', r'^SUMUP\s+\*',
    r'^SQ \*', r'^PP\*', r'^CMP\*\s*', r'^CLR\*', r'^SP \*', r'^STRIPE\*',
]


def strip_gateway(desc: str) -> str:
    """Strip payment-gateway prefixes from a description."""
    for pat in GATEWAY_PATTERNS:
        stripped = re.sub(pat, '', desc, flags=re.IGNORECASE).strip()
        if stripped and stripped != desc:
            return stripped
    return desc


def extract_keyword(desc: str) -> str:
    """Extract a clean, concise keyword from a transaction description.

    Takes the first 2-3 meaningful tokens after stripping payment-method
    prefixes and gateway prefixes.
    """
    desc = strip_gateway(desc.upper().strip())

    # Strip leading payment-method codes
    for prefix in ('VIS ', 'DD ', 'BP ', 'CR ', 'FPI ', 'FPO ', 'TFR ', 'SO ', 'ATM ', 'CSH '):
        if desc.startswith(prefix):
            desc = desc[len(prefix):]
            break

    # Tokenise — keep alphanumeric words + common brand punctuation
    tokens = re.findall(r"[A-Z0-9&'.]+(?:\.[A-Z0-9]+)*", desc)
    # Filter noise
    tokens = [t for t in tokens if t not in NOISE_WORDS and len(t) > 1]

    if not tokens:
        return ''

    # Take up to 3 tokens (enough for most brands)
    keyword = ' '.join(tokens[:3])
    return keyword


def existing_patterns_set():
    """Build a set of uppercase pattern strings already in KEYWORD_RULES."""
    patterns = set()
    for rule_patterns, _, _ in KEYWORD_RULES or []:
        for p in rule_patterns:
            if hasattr(p, 'pattern'):
                # Compiled regex — extract the raw text between the
                # word-boundary assertions.
                raw = p.pattern
                # The pattern looks like: (?<!\w)ESCAPED_TEXT(?!\w)
                inner = raw.replace(r'(?<!\w)', '').replace(r'(?!\w)', '')
                # Unescape: re.escape adds backslashes before non-alnum
                inner = re.sub(r'\\(.)', r'\1', inner)
                patterns.add(inner.upper())
            elif isinstance(p, str):
                patterns.add(p.upper())
    return patterns


def pattern_already_covered(keyword: str, existing: set) -> bool:
    """Check if a keyword is already covered by an existing pattern."""
    keyword_upper = keyword.upper()
    # Direct match
    if keyword_upper in existing:
        return True
    # Check if any existing pattern is a substring of the keyword
    # (i.e., the existing rule would already match descriptions containing this keyword)
    for p in existing:
        if p in keyword_upper:
            return True
    return False


def load_user_feedback():
    """Load user_feedback.json corrections."""
    path = os.path.join('data', 'categorized', 'user_feedback.json')
    if not os.path.exists(path):
        return []
    with open(path, 'r') as f:
        return json.load(f)


def load_transactions():
    """Load all categorized transactions."""
    path = os.path.join('data', 'categorized', 'all_categorized_transactions.json')
    if not os.path.exists(path):
        return []
    with open(path, 'r') as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Strategy 1: Rules from user-corrected transactions
# ---------------------------------------------------------------------------

def suggest_from_user_corrections(existing: set):
    """Extract keyword rules from user-corrected descriptions.

    Each unique description in user_feedback.json that isn't already covered
    by a keyword rule becomes a candidate.
    """
    feedback = load_user_feedback()
    if not feedback:
        return []

    suggestions = []
    for entry in feedback:
        raw_desc = entry.get('original_description', '').strip()
        cat = entry.get('corrected_category', '')
        subcat = entry.get('corrected_subcategory', '')
        if not raw_desc or not cat or cat.lower() in ('uncategorized', 'unknown', ''):
            continue
        # Skip transfer/cash overrides — these are payment-method based, not keyword
        if cat in ('personal_transfers', 'cash_atm'):
            continue

        keyword = extract_keyword(raw_desc)
        if not keyword or len(keyword) < 3:
            continue
        if pattern_already_covered(keyword, existing):
            continue

        suggestions.append({
            'keyword': keyword,
            'category': cat,
            'subcategory': subcat or '',
            'source': 'user_feedback',
            'description': raw_desc,
            'count': 1,  # will be updated below
        })

    # Deduplicate by keyword + (cat, subcat) and count occurrences
    deduped = {}
    for s in suggestions:
        key = (s['keyword'], s['category'], s['subcategory'])
        if key in deduped:
            deduped[key]['count'] += 1
        else:
            deduped[key] = s
    return sorted(deduped.values(), key=lambda x: x['keyword'])


# ---------------------------------------------------------------------------
# Strategy 2: Frequent uncategorized descriptions
# ---------------------------------------------------------------------------

def suggest_from_uncategorized(existing: set):
    """Find frequently-occurring uncategorized descriptions and suggest rules."""
    transactions = load_transactions()
    uncategorized = [
        t for t in transactions
        if (not t.get('category'))
        or t.get('category', '').lower() in ('uncategorized', 'unknown', 'other', '')
    ]

    if not uncategorized:
        return []

    # Group by extracted keyword
    keyword_groups = defaultdict(list)
    for t in uncategorized:
        desc = (t.get('description') or '').strip()
        kw = extract_keyword(desc)
        if kw and len(kw) >= 3:
            keyword_groups[kw].append(t)

    suggestions = []
    for keyword, txns in keyword_groups.items():
        if pattern_already_covered(keyword, existing):
            continue
        # Only suggest if 2+ occurrences
        if len(txns) < 2:
            continue

        # Try to guess category from the keyword tokens
        cat, subcat = _guess_category(keyword)
        suggestions.append({
            'keyword': keyword,
            'category': cat,
            'subcategory': subcat,
            'source': 'uncategorized',
            'description': txns[0].get('description', ''),
            'count': len(txns),
        })

    return sorted(suggestions, key=lambda x: -x['count'])


def _guess_category(keyword_upper: str):
    """Simple heuristic to guess category from a keyword."""
    kw = keyword_upper.upper()

    if any(w in kw for w in ('CAFE', 'COFFEE', 'BAKERY', 'PRET', 'GREGGS')):
        return 'food_drink', 'cafes'
    if any(w in kw for w in ('RESTAURANT', 'KITCHEN', 'GRILL', 'BURGER', 'PIZZA', 'SUSHI', 'NOODLE')):
        return 'food_drink', 'restaurants'
    if any(w in kw for w in ('PUB', 'TAVERN', 'BREWERY', 'COCKTAIL')):
        return 'food_drink', 'pubs_bars'
    if any(w in kw for w in ('DELIVEROO', 'UBER EATS', 'JUST EAT')):
        return 'food_drink', 'takeaways'
    if any(w in kw for w in ('PARKING', 'CAR PARK', 'NCP', 'RINGGO')):
        return 'transport', 'parking'
    if any(w in kw for w in ('PETROL', 'FUEL', 'GARAGE')):
        return 'transport', 'fuel'
    if any(w in kw for w in ('TRAIN', 'RAIL', 'TFL')):
        return 'transport', 'public_transport'
    if any(w in kw for w in ('UBER', 'BOLT', 'TAXI', 'CAB')):
        return 'transport', 'taxi'
    if any(w in kw for w in ('COUNCIL', 'TAX')):
        return 'housing', 'council_tax'
    if any(w in kw for w in ('INSURANCE',)):
        return 'bills_utilities', 'other_bills'
    if any(w in kw for w in ('PHARMACY', 'CHEMIST')):
        return 'health_personal', 'pharmacy'
    if any(w in kw for w in ('GYM', 'FITNESS')):
        return 'subscriptions', 'gym'
    if any(w in kw for w in ('CINEMA', 'ODEON', 'VUE', 'CINEWORLD')):
        return 'entertainment', 'cinema'

    return 'uncategorized', ''


# ---------------------------------------------------------------------------
# YAML file writer
# ---------------------------------------------------------------------------

def append_to_yaml(category: str, subcategory: str, keyword: str, dry_run: bool = False):
    """Append a keyword to the relevant YAML file under the right subcategory.

    Returns True if the keyword was added (or would be in dry-run mode).
    """
    import yaml

    yaml_file = os.path.join(KEYWORDS_DIR, f'{category}.yaml')

    # If the YAML file doesn't exist, we can't safely create categories
    if not os.path.exists(yaml_file):
        return False

    with open(yaml_file, 'r') as f:
        data = yaml.safe_load(f) or {}

    # Ensure subcategory exists
    if subcategory not in data:
        data[subcategory] = []
    if data[subcategory] is None:
        data[subcategory] = []

    # Check keyword isn't already present (case-insensitive)
    existing_upper = {p.upper() for p in data[subcategory] if isinstance(p, str)}
    if keyword.upper() in existing_upper:
        return False

    if dry_run:
        return True

    data[subcategory].append(keyword.upper())

    with open(yaml_file, 'w') as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description='Suggest and generate keyword rules from categorized transactions')
    parser.add_argument('--apply', action='store_true', help='Auto-append new rules to YAML files')
    parser.add_argument('--dry-run', action='store_true', help='Show what --apply would do without writing')
    args = parser.parse_args()

    existing = existing_patterns_set()

    # Strategy 1: user corrections
    user_suggestions = suggest_from_user_corrections(existing)

    # Strategy 2: uncategorized frequency
    uncat_suggestions = suggest_from_uncategorized(existing)

    all_suggestions = user_suggestions + uncat_suggestions

    if not all_suggestions:
        print("No new rule suggestions found. Keyword rules appear comprehensive.")
        return 0

    # Print report
    print(f"{'='*70}")
    print(f"  Keyword Rule Suggestions")
    print(f"{'='*70}")
    print()

    if user_suggestions:
        print(f"--- From user corrections ({len(user_suggestions)} suggestions) ---")
        print()
        for i, s in enumerate(user_suggestions, 1):
            cat_name = CATEGORIES.get(s['category'], {}).get('name', s['category'])
            subcat_name = CATEGORIES.get(s['category'], {}).get('subcategories', {}).get(s['subcategory'], s['subcategory'])
            print(f"  {i:3}. {s['keyword']:<30s}  ->  {cat_name} / {subcat_name}")
            print(f"       Example: {s['description'][:60]}")
        print()

    if uncat_suggestions:
        print(f"--- From uncategorized transactions ({len(uncat_suggestions)} suggestions) ---")
        print()
        for i, s in enumerate(uncat_suggestions[:50], 1):
            cat_name = CATEGORIES.get(s['category'], {}).get('name', s['category'])
            subcat_name = CATEGORIES.get(s['category'], {}).get('subcategories', {}).get(s['subcategory'], s['subcategory'])
            status = f"[{s['count']:3}x]"
            guess_label = '(guessed)' if s['source'] == 'uncategorized' and s['category'] != 'uncategorized' else ''
            print(f"  {i:3}. {status} {s['keyword']:<30s}  ->  {cat_name} / {subcat_name}  {guess_label}")
        print()

    # Apply mode
    if args.apply or args.dry_run:
        mode = 'DRY RUN' if args.dry_run else 'APPLYING'
        print(f"--- {mode}: Writing rules to YAML files ---")
        print()
        applied = 0
        skipped = 0
        for s in all_suggestions:
            cat = s['category']
            subcat = s['subcategory']
            if not cat or not subcat or cat == 'uncategorized':
                skipped += 1
                continue
            added = append_to_yaml(cat, subcat, s['keyword'], dry_run=args.dry_run)
            if added:
                action = 'Would add' if args.dry_run else 'Added'
                print(f"  {action}: '{s['keyword']}' -> src/keywords/{cat}.yaml [{subcat}]")
                applied += 1
            else:
                skipped += 1

        print()
        print(f"{'Would apply' if args.dry_run else 'Applied'}: {applied} rules | Skipped: {skipped}")
    else:
        applicable = sum(1 for s in all_suggestions if s['category'] != 'uncategorized' and s['subcategory'])
        print(f"Total suggestions: {len(all_suggestions)} ({applicable} applicable to YAML files)")
        print(f"Run with --apply to auto-append rules, or --dry-run to preview.")

    return 0


if __name__ == '__main__':
    sys.exit(main())
