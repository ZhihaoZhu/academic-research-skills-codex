#!/usr/bin/env python3
"""Snapshot a curated paper library without modifying it or applying a top-k cutoff."""
import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
import re


def snapshot(root, batch_size=40, max_batch_bytes=96000):
    root = Path(root).resolve()
    if batch_size < 1 or max_batch_bytes < 1024:
        raise ValueError('batch size must be positive and byte limit at least 1024')
    records, errors, inventory = {}, [], []

    def add(item, path):
        title = item.get('title')
        if not isinstance(title, str) or not title.strip():
            errors.append({'path': str(path), 'error': 'missing title'})
            return
        # Conservative title equivalence: case and whitespace only, not punctuation.
        key = ' '.join(title.casefold().split())
        record = records.setdefault(key, {'id': 'local_' + hashlib.sha256(key.encode()).hexdigest()[:16],
                                          'title': title, 'sources': [], 'variants': [], 'conflicts': []})
        record['sources'].append(str(path))
        record['variants'].append(item)
        for field in ('authors', 'year', 'doi', 'venue'):
            values = [v[field] for v in record['variants'] if v.get(field)]
            if values and any(v != values[0] for v in values[1:]) and field not in record['conflicts']:
                record['conflicts'].append(field)
        # Variants retain all fields and avoid guessing a winner when metadata conflicts.

    paths = sorted(set(root.glob('Papers_metadata/*.json')) |
                   set(root.glob('Papers_tag_task/*/final_result.json')) |
                   {p for p in (root / 'paper_index.json', root / 'paper_meta.json') if p.exists()})
    for path in paths:
        try:
            raw = path.read_bytes()
            inventory.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('top level must be an object')
            if path.name == 'paper_meta.json':
                rows = []
                for title, value in data.items():
                    if not isinstance(value, dict):
                        errors.append({'path': str(path), 'error': 'record is not an object', 'title': title})
                        continue
                    rows.append(dict(value, title=title))
            else:
                rows = data['papers']
            if not isinstance(rows, list):
                raise ValueError('papers must be a list')
            inventory[-1]['records'] = len(rows)
            for row in rows:
                if not isinstance(row, dict):
                    errors.append({'path': str(path), 'error': 'record is not an object'})
                    continue
                row = dict(row)
                if data.get('venue') and not row.get('venue'):
                    row['venue'] = data['venue']
                add(row, path)
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OSError) as exc:
            errors.append({'path': str(path), 'error': str(exc)})
    for path in sorted(root.glob('Paper_summary/**/*.md')):
        try:
            raw = path.read_bytes()
            inventory.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()})
            text = raw.decode('utf-8-sig').replace('\r\n', '\n')
            front = re.match(r'\A---[ \t]*\n(.*?)\n---(?:\n|$)', text, re.S)
            if not front:
                raise ValueError('note has no readable frontmatter')
            try:
                import yaml
            except ImportError as exc:
                raise ValueError('PyYAML is required to parse note frontmatter') from exc
            try:
                metadata = yaml.safe_load(front.group(1))
            except yaml.YAMLError as exc:
                raise ValueError('invalid YAML frontmatter') from exc
            if not isinstance(metadata, dict) or not isinstance(metadata.get('title'), str) or not metadata['title'].strip():
                raise ValueError('note has no readable title')
            item = {'title': metadata['title'], 'summary_path': str(path),
                    'raw_frontmatter': front.group(1), 'note_body': text[front.end():]}
            add(item, path)
            inventory[-1]['records'] = 1
        except (ValueError, UnicodeError, OSError) as exc:
            errors.append({'path': str(path), 'error': str(exc)})
    candidates = sorted(records.values(), key=lambda r: r['id'])
    if not candidates:
        raise ValueError('No usable local papers found: ' + json.dumps(errors))
    batches = []
    current, size = [], 128
    for record in candidates:
        payload = batch_record(record, max_batch_bytes)
        cost = len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) + 2
        if current and (len(current) == batch_size or size + cost > max_batch_bytes):
            batches.append(current)
            current, size = [], 128
        current.append(record['id'])
        size += cost
    if current:
        batches.append(current)
    return {'root': str(root), 'candidate_count': len(candidates), 'inventory': inventory,
            'errors': errors, 'complete_read': not errors, 'candidates': candidates,
            'max_batch_bytes': max_batch_bytes,
            'batches': [{'batch_id': i, 'candidate_ids': ids} for i, ids in enumerate(batches)]}


def batch_record(record, max_bytes):
    if len(json.dumps(record, ensure_ascii=False).encode('utf-8')) <= max_bytes - 130:
        return record
    # Keep the full record in the snapshot and give workers source locators.
    reduced = {k: record[k] for k in ('id', 'title', 'sources', 'conflicts')}
    reduced['read_sources_for_variants'] = True
    if len(json.dumps(reduced, ensure_ascii=False).encode('utf-8')) > max_bytes - 130:
        reduced = {'id': record['id'], 'read_snapshot_record': True}
    return reduced


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    try:
        with handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.write('\n')
        os.replace(handle.name, path)
    finally:
        Path(handle.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--batch-size', type=int, default=40)
    parser.add_argument('--max-batch-bytes', type=int, default=96000)
    args = parser.parse_args()
    result = snapshot(args.root, args.batch_size, args.max_batch_bytes)
    out = Path(args.out).resolve()
    root = Path(args.root).resolve()
    if out == root or root in out.parents:
        parser.error('--out must be outside the read-only library root')
    batch_dir = out.parent / (out.stem + '-batches')
    if root == batch_dir.resolve() or root in batch_dir.resolve().parents:
        parser.error('batch directory must be outside the library root')
    by_id = {r['id']: r for r in result['candidates']}
    for batch in result['batches']:
        path = batch_dir / ('batch_%04d.json' % batch['batch_id'])
        batch['path'] = str(path)
        atomic_json(path, {'batch_id': batch['batch_id'], 'candidates': [batch_record(by_id[i], args.max_batch_bytes) for i in batch['candidate_ids']]})
    atomic_json(out, result)
    print(json.dumps({'candidates': result['candidate_count'], 'batches': len(result['batches']),
                      'errors': len(result['errors']), 'out': str(out)}))


if __name__ == '__main__':
    main()
