from decimal import Decimal
import unittest

from service.domain import semantics
from service.domain.postings import Hit


def rule(**changes):
    row = {'alias': 'MT', 'dimension': 'weight', 'basis': 'net', 'equipment': ['reefer'], 'factor': '1000',
           'maximum': '24000', 'line_kind': 'manifest', 'citation': 'Pier circular 41'}
    return Hit('mass', 'spring', 1, semantics.clean(row | changes))


class CargoQuantityTests(unittest.TestCase):
    def setUp(self):
        self.value = {'quantity': '２，５ ＭＴ', 'decimal_mark': ',', 'dimension': 'weight', 'basis': 'net', 'equipment': 'reefer'}

    def test_fullwidth_quantity_respects_explicit_decimal_mark(self):
        actual = semantics.query(self.value)
        self.assertEqual((actual['amount'], actual['alias']), (Decimal('2.5'), 'mt'))
        with self.assertRaisesRegex(ValueError, 'decimal convention'):
            semantics.query(self.value | {'decimal_mark': '.'})

    def test_reefer_term_is_specific_to_line_source(self):
        query = semantics.query(self.value)
        self.assertEqual(semantics.terms(query), ['manifest/mt/reefer'])
        self.assertNotEqual(semantics.keys(rule(line_kind='packing-list').content), set(semantics.terms(query)))

    def test_conflicting_dimensions_remain_in_rejected_evidence(self):
        candidates = [(rule(), []), (rule(dimension='volume', factor='1', maximum='70', basis='nominal'), [])]
        actual = semantics.evaluate(candidates, semantics.query(self.value))
        self.assertEqual(actual['outcome'], semantics.CONFIRMED)
        self.assertEqual(actual['matches'][0]['converted'], '2500')
        self.assertEqual(actual['rejected'][0]['reason'], 'dimension_mismatch')

    def test_equipment_limit_rejects_even_valid_conversion(self):
        actual = semantics.evaluate([(rule(maximum='2499.99'), [])], semantics.query(self.value))
        self.assertEqual(actual['outcome'], 'measurement_inconsistent')
        self.assertEqual(actual['rejected'][0]['reason'], 'equipment_limit_exceeded')

    def test_fractional_piece_count_requires_review(self):
        query = semantics.query(self.value | {'dimension': 'count', 'basis': 'nominal'})
        counted = rule(dimension='count', basis='nominal', factor='1')
        self.assertEqual(semantics.evaluate([(counted, [])], query)['rejected'][0]['reason'], 'fractional_pieces')

    def test_net_and_gross_are_both_returned_when_ambiguous(self):
        query = semantics.query(self.value | {'basis': None})
        result = semantics.evaluate([(rule(), []), (rule(basis='gross'), [])], query)
        self.assertEqual(result['outcome'], 'multiple_manifest_meanings')
