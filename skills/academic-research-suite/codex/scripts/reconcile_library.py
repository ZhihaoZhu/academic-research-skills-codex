#!/usr/bin/env python3
"""Reconcile local metadata assessment receipts against a frozen snapshot."""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from local_library import atomic_json


def reconcile(snapshot_path, result_paths, phase="metadata"):
    raw = Path(snapshot_path).read_bytes()
    snapshot = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()
    expected = {record['id'] for record in snapshot['candidates']}
    decisions = ('include', 'exclude', 'maybe') if phase == 'metadata' else ('reviewed', 'metadata-only', 'unavailable')
    counts = Counter()
    accepted, errors = {}, []
    for path in result_paths:
        try:
            receipt = json.loads(Path(path).read_bytes())
            if not isinstance(receipt, dict) or receipt.get('snapshot_sha256') != digest:
                raise ValueError('snapshot hash mismatch')
            rows = receipt.get('results')
            if not isinstance(rows, list):
                raise ValueError('results must be a list')
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                    errors.append({'path': str(path), 'error': 'invalid result row'})
                    continue
                candidate = row['id']
                counts[candidate] += 1
                if candidate not in expected:
                    errors.append({'path': str(path), 'error': 'unexpected ID', 'id': candidate})
                elif row.get('decision') not in decisions or not isinstance(row.get('reason'), str) or not row['reason'].strip():
                    errors.append({'path': str(path), 'error': 'invalid decision or reason', 'id': candidate})
                else:
                    accepted[candidate] = {'path': str(path), 'result': row}
        except (OSError, ValueError, TypeError) as exc:
            errors.append({'path': str(path), 'error': str(exc)})
    duplicates = sorted(candidate for candidate, count in counts.items() if count > 1)
    for candidate in duplicates:
        accepted.pop(candidate, None)
    pending = sorted(expected - accepted.keys())
    return {'snapshot_sha256': digest, 'phase': phase, 'expected_count': len(expected),
            'completed': accepted, 'pending_ids': pending, 'duplicate_ids': duplicates,
            'errors': errors, 'complete': not (pending or duplicates or errors)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--phase', choices=('metadata', 'source'), default='metadata')
    parser.add_argument('results', nargs='*')
    args = parser.parse_args()
    out = Path(args.out).resolve()
    snapshot = Path(args.snapshot).resolve()
    root = Path(json.loads(snapshot.read_bytes())['root']).resolve()
    if out == root or root in out.parents or out in {snapshot, *(Path(p).resolve() for p in args.results)}:
        parser.error('output must be separate from the library and inputs')
    report = reconcile(snapshot, args.results, args.phase)
    atomic_json(out, report)
    print(json.dumps({'complete': report['complete'], 'pending': len(report['pending_ids']),
                      'errors': len(report['errors']), 'duplicates': len(report['duplicate_ids'])}))
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
