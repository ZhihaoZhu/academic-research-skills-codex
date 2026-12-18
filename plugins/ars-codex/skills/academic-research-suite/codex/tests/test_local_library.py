import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('local_library', Path(__file__).parents[1] / 'scripts/local_library.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LocalLibraryTests(unittest.TestCase):
    def test_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'No usable'):
                module.snapshot(tmp)

    def test_metadata_notes_and_exhaustive_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Papers_metadata').mkdir()
            (root / 'Papers_metadata/v.json').write_text(json.dumps({'papers': [
                {'title': 'Paper A', 'abstract': 'method detail', 'authors': ['Real Author']},
                {'title': 'Paper B'}, {'title': 'Paper C'}]}))
            notes = root / 'Paper_summary/v'
            notes.mkdir(parents=True)
            (notes / 'a.md').write_text('---\ntitle: "Paper A"\ntags:\n  - example\n---\n## Method\nFull method')
            result = module.snapshot(root, 2)
            self.assertEqual(result['candidate_count'], 3)
            ids = [i for b in result['batches'] for i in b['candidate_ids']]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(set(ids), {r['id'] for r in result['candidates']})
            a = next(r for r in result['candidates'] if r['title'] == 'Paper A')
            self.assertEqual(len(a['variants']), 2)
            self.assertIn('Full method', a['variants'][1]['note_body'])
            self.assertNotIn('year', a['variants'][0])
            self.assertEqual(module.snapshot(root, 2), result)

    def test_yaml_titles_and_partial_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes = root / 'Paper_summary'
            notes.mkdir()
            (notes / 'a.md').write_text('---\ntitle: >-\n  Folded Paper\n---\nContent')
            (notes / 'b.md').write_text('---\ntitle: "Quoted Paper" # comment\n---\nContent')
            (root / 'paper_meta.json').write_text(json.dumps({
                'Folded Paper': {}, 'Bad': None, 'Quoted Paper': {}}))
            result = module.snapshot(root)
            self.assertEqual({r['title'] for r in result['candidates']}, {'Folded Paper', 'Quoted Paper'})
            self.assertFalse(result['complete_read'])
            self.assertEqual(len(result['errors']), 1)
            self.assertTrue(all(len(r['variants']) == 2 for r in result['candidates']))

    def test_payload_budget_and_reconciliation(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'library'
            notes = root / 'Paper_summary'
            notes.mkdir(parents=True)
            for name in ('A', 'B', 'C'):
                (notes / (name + '.md')).write_text('---\ntitle: ' + name + '\n---\n' + 'x' * 5000)
            out = Path(tmp) / 'snapshot.json'
            subprocess.run([sys.executable, module.__file__, '--root', str(root), '--out', str(out),
                            '--max-batch-bytes', '1024'], check=True, capture_output=True)
            snapshot = json.loads(out.read_bytes())
            ids = [r['id'] for r in snapshot['candidates']]
            self.assertTrue(all(Path(b['path']).stat().st_size <= 1024 for b in snapshot['batches']))
            receipt = Path(tmp) / 'receipt.json'
            report = Path(tmp) / 'coverage.json'
            command = [sys.executable, str(Path(module.__file__).with_name('reconcile_library.py')),
                       '--snapshot', str(out), '--out', str(report), str(receipt)]
            rows = [{'id': i, 'decision': 'maybe', 'reason': 'needs review'} for i in ids]
            payload = {'snapshot_sha256': hashlib.sha256(out.read_bytes()).hexdigest(), 'results': rows[:1] * 2}
            receipt.write_text(json.dumps(payload))
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 1)
            result = json.loads(report.read_bytes())
            self.assertEqual(result['duplicate_ids'], ids[:1])
            self.assertEqual(set(result['pending_ids']), set(ids))
            payload['results'] = rows
            receipt.write_text(json.dumps(payload))
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
            self.assertTrue(json.loads(report.read_bytes())['complete'])

    def test_malformed_and_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Papers_metadata').mkdir()
            (root / 'Papers_metadata/bad.json').write_text('{')
            (root / 'paper_index.json').write_text(json.dumps({'papers': [
                {'title': 'A', 'year': 2024}, {'title': 'A', 'year': 2025}]}))
            result = module.snapshot(root)
            self.assertFalse(result['complete_read'])
            self.assertEqual(len(result['errors']), 1)
            self.assertEqual(result['candidates'][0]['conflicts'], ['year'])

    def test_cli_tags_index_and_malformed_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'library'
            tags = root / 'Papers_tag_task/V2025'
            tags.mkdir(parents=True)
            (tags / 'final_result.json').write_text(json.dumps({'venue': 'V2025', 'papers': [
                {'title': 'Tags Only', 'tags': ['one'], 'task': 'task'}]}))
            (root / 'paper_index.json').write_text(json.dumps({'papers': [{'title': 'Index Only'}]}))
            (root / 'paper_meta.json').write_text('[]')
            before = {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
            out = Path(tmp) / 'run/snapshot.json'
            subprocess.run([sys.executable, module.__file__, '--root', str(root), '--out', str(out),
                            '--batch-size', '1'], check=True, capture_output=True)
            result = json.loads(out.read_text())
            self.assertEqual(result['candidate_count'], 2)
            self.assertEqual(len(result['errors']), 1)
            self.assertTrue(all('sha256' in item for item in result['inventory']))
            self.assertEqual(before, {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()})
            shards = [json.loads(Path(b['path']).read_text()) for b in result['batches']]
            self.assertEqual({r['id'] for b in shards for r in b['candidates']},
                             {r['id'] for r in result['candidates']})
            tagged = next(r for r in result['candidates'] if r['title'] == 'Tags Only')
            self.assertEqual(tagged['variants'][0]['venue'], 'V2025')
            self.assertNotIn('year', tagged['variants'][0])


if __name__ == '__main__':
    unittest.main()
