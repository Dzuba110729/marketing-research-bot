import copy
import json
import unittest

from model_context import fit_context


class ModelContextTests(unittest.TestCase):
    def test_large_cyrillic_context_fits_without_changing_provenance_or_actions(self):
        proof = {'source_id': 'S001', 'quote': 'Публичное наблюдение ' * 15}
        original = {'identity': {'properties': [{'url': f'https://fixture.ru/{n}',
                    'affiliation': 'candidate', 'evidence': [copy.deepcopy(proof) for _ in range(30)]}
                    for n in range(30)]},
                    'sources': [{'id': f'S{n:03}', 'text': 'Русский источник ' * 150,
                                 'metadata': {'role': 'external_unverified_affiliation', 'history_complete': False}}
                                for n in range(60)],
                    'candidates': [{'id': 'A1', 'task_id': 'T1'}], 'max_actions': 6}
        untouched = copy.deepcopy(original)
        compact = fit_context(original, 160000, 4000)
        self.assertLessEqual(len(json.dumps(compact, ensure_ascii=False).encode()) + 4000, 160000)
        self.assertEqual(original, untouched)
        self.assertEqual(compact['candidates'], original['candidates'])
        self.assertEqual(compact['max_actions'], 6)
        self.assertEqual(len(compact['sources']), 60)
        for source, old in zip(compact['sources'], original['sources']):
            self.assertEqual(source['id'], old['id'])
            self.assertEqual(source['metadata'], old['metadata'])
            self.assertTrue(old['text'].startswith(source['text']))
        self.assertTrue(all(len(row['evidence']) == 2 for row in compact['identity']['properties']))

    def test_unbounded_metadata_is_rejected_without_dropping_candidate_ids(self):
        value = {'sources': [], 'candidates': [{'id': 'A1', 'query': 'X' * 20000}]}
        with self.assertRaises(ValueError):
            fit_context(value, 1000)
        self.assertEqual(value['candidates'][0]['id'], 'A1')


if __name__ == '__main__':
    unittest.main()
