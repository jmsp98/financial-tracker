#!/usr/bin/env python3
"""
Reset all user categorizations to start fresh with rules-only.
Deletes feedback files and cache, forcing a full reprocess.
"""

import os
import sys

def main():
    files_to_delete = [
        'data/categorized/user_feedback.json',
        'data/categorized/all_categorized_transactions.json',
        'data/categorized/.cache_meta.json',
        'training_data/user_manual_categorizations.json',
    ]
    
    deleted = []
    for file_path in files_to_delete:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                deleted.append(file_path)
                print(f"Deleted: {file_path}")
            except Exception as e:
                print(f"Failed to delete {file_path}: {e}")
        else:
            print(f"Not found (skipping): {file_path}")
    
    if deleted:
        print(f"\nDeleted {len(deleted)} file(s). Run 'python3 scripts/run_dashboard.py --reprocess' to regenerate.")
    else:
        print("\nNo files to delete. Already clean.")
    
    return 0

if __name__ == '__main__':
    sys.exit(main())
