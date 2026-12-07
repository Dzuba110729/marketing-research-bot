import unittest
from quality import QUALIFIERS, check_attribution


class AttributionWordsTests(unittest.TestCase):
    def test_russian_price_word_is_not_misread_as_negation(self):
        quote = '3 курса по цене двух'
        self.assertFalse(QUALIFIERS.search(quote))
        claim = {'text': 'На странице заявлено предложение 3 курсов по цене двух.',
                 'attribution': {'mode': 'paraphrase', 'language': 'ru', 'qualifiers': []}}
        check_attribution(claim, [{'quote': quote}])

    def test_real_russian_negation_still_requires_projection(self):
        quote = 'Цена не включает налоги.'
        claim = {'text': 'Компания сообщает, что цена не включает налоги.',
                 'attribution': {'mode': 'paraphrase', 'language': 'ru', 'qualifiers': []}}
        with self.assertRaisesRegex(ValueError, 'оговорка'):
            check_attribution(claim, [{'quote': quote}])
        claim['attribution']['qualifiers'] = [{'quote': 'не', 'rendering': 'не'}]
        check_attribution(claim, [{'quote': quote}])


if __name__ == '__main__':
    unittest.main()
