import unittest
from rich_report import QuoteExcerpts


class QuoteExcerptTests(unittest.TestCase):
    def test_budget_is_shared_by_original_url_and_repeats_are_not_reprinted(self):
        excerpts = QuoteExcerpts(5)
        self.assertEqual(excerpts.take('https://fixture.ru/', 'one two three'), 'one two three')
        self.assertIsNone(excerpts.take('https://fixture.ru/', 'one two three'))
        self.assertEqual(excerpts.take('https://fixture.ru/', 'four five six'), 'four five…')
        self.assertIsNone(excerpts.take('https://fixture.ru/', 'seven'))
        self.assertEqual(excerpts.take('https://other.ru/', 'one two'), 'one two')


if __name__ == '__main__':
    unittest.main()
