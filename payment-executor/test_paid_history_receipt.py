"""Receipt evidence derived ONLY from the site's own 欠費已繳紀錄 rows.

The result page carries no transaction serial. The receipt value is therefore
'history:' + sha256 of the canonical OBSERVED paid-history rows. It is a
derived-from-observed value, never a bill-id-only / time-only / result-token
stand-in, and it changes whenever the observed rows differ.
"""
import hashlib, json, re, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import chrome_worker as cw

TODAY = '2026/11/24'
A, B, C = '0000000003N', '0000000004N', '0000000002N'
SCOPE = [A, B]


def row(bill, amount, date=TODAY, method='信用卡'):
    return [date, '%d元' % amount, bill, method, '']


def derive(rows, refs=None, total=17, today=TODAY):
    return cw.derive_history_receipt(rows, refs or SCOPE, total, today)


class DeriveHistoryReceiptTests(unittest.TestCase):
    def fails(self, rows, code, **kw):
        with self.assertRaises(cw.WorkerError) as ctx:
            derive(rows, **kw)
        self.assertEqual(str(ctx.exception), code)

    def test_per_bill_rows_and_combined_row_are_both_accepted_with_consistent_totals(self):
        per_bill, evidence = derive([row(A, 4), row(B, 13)])
        self.assertEqual(evidence['shape'], 'per_bill')
        combined, evidence2 = derive([row(A + ',' + B, 17)])
        self.assertEqual(evidence2['shape'], 'combined')
        for receipt in (per_bill, combined):
            self.assertRegex(receipt, r'^history:[0-9a-f]{64}$')
            self.assertTrue(cw.REFERENCE_PATTERN.fullmatch(receipt))
        self.assertNotEqual(per_bill, combined)  # different observed rows, different value
        for delimiter in (',', '、', ' ', '\n', '，', '/'):
            with self.subTest(delimiter=delimiter):
                self.assertEqual(derive([row(B + delimiter + A, 17)])[1]['shape'], 'combined')

    def test_singleton_uses_the_same_rules(self):
        receipt, evidence = derive([row(C, 21, method='信用卡(9折優惠)')], refs=[C], total=21)
        self.assertEqual(evidence['shape'], 'per_bill')
        self.assertRegex(receipt, r'^history:[0-9a-f]{64}$')
        self.fails([row(C, 20)], 'receipt_amount_mismatch', refs=[C], total=21)
        self.fails([row(C, 21, date='2026/11/23')], 'receipt_date_mismatch', refs=[C], total=21)
        self.fails([], 'receipt_missing', refs=[C], total=21)

    def test_missing_one_bill_is_receipt_missing(self):
        self.fails([row(A, 4)], 'receipt_missing')
        self.fails([row(A, 17)], 'receipt_missing')
        self.fails([], 'receipt_missing')

    def test_yesterday_wrong_method_and_unreadable_amount_are_rejected(self):
        self.fails([row(A, 4, date='2026/11/23'), row(B, 13)], 'receipt_date_mismatch')
        self.fails([row(A + ',' + B, 17, date='2026/11/23')], 'receipt_date_mismatch')
        self.fails([row(A, 4), row(B, 13, method='現金')], 'receipt_method_mismatch')
        self.fails([row(A, 4), row(B, 13, method='')], 'receipt_method_mismatch')
        for bad in ('13', '13 元', '十三元', '-13元', '13.5元', '0元', '１３元', ''):
            with self.subTest(amount=bad):
                self.fails([row(A, 4), [TODAY, bad, B, '信用卡', '']], 'receipt_amount_mismatch')

    def test_extra_bill_in_combined_row_or_partial_overlap_is_rejected_but_unrelated_rows_are_ignored(self):
        self.fails([row(A + ',' + B + ',' + C, 38)], 'receipt_membership_mismatch', total=38)
        self.fails([row(A + ',' + C, 17)], 'receipt_membership_mismatch')
        base = derive([row(A, 4), row(B, 13)])
        with_unrelated = derive([row(C, 21), row(A, 4), [TODAY, '3元', 'OTHER', '信用卡', ''], row(B, 13)])
        self.assertEqual(base[0], with_unrelated[0])  # unrelated same-day rows are not counted
        self.assertEqual(base[1]['rows'], with_unrelated[1]['rows'])

    def test_amount_mismatch_between_rows_and_approved_total(self):
        self.fails([row(A, 4), row(B, 14)], 'receipt_amount_mismatch')
        self.fails([row(A, 4), row(B, 12)], 'receipt_amount_mismatch')
        self.fails([row(A + ',' + B, 18)], 'receipt_amount_mismatch')
        self.fails([row(A, 17), row(B, 17)], 'receipt_amount_mismatch')

    def test_ambiguous_shape_or_duplicate_history_rows_fail_closed(self):
        self.fails([row(A, 4), row(A + ',' + B, 17)], 'receipt_shape_ambiguous')
        self.fails([row(A + ',' + B, 17), row(B, 13)], 'receipt_shape_ambiguous')
        self.fails([row(A + ',' + B, 17), row(A + ',' + B, 17)], 'receipt_duplicate_rows')
        self.fails([row(A, 4), row(A, 4), row(B, 13)], 'receipt_duplicate_rows')
        self.fails([row(A, 4), row(B, 13), row(B, 13)], 'receipt_duplicate_rows')
        self.fails([row(A + ',' + A, 17)], 'receipt_duplicate_rows')
        self.fails([row(A + ';' + B + '#', 17)], 'receipt_shape_ambiguous')

    def test_unreadable_rows_input_is_rejected(self):
        for bad in (None, 'x', {}, 3):
            with self.subTest(rows=bad):
                self.fails(bad, 'receipt_rows_unreadable')

    def test_receipt_is_deterministic_and_changes_with_any_observed_difference(self):
        rows = [row(A, 4), row(B, 13)]
        first = derive(rows)[0]
        self.assertEqual(first, derive(list(reversed(rows)))[0])  # page order does not matter
        self.assertEqual(first, derive([list(r) for r in rows])[0])
        canonical = json.dumps({'v': 1, 'rows': sorted([r[:4] for r in rows], key=lambda r: (r[2], r[0], r[1], r[3]))},
                               ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        self.assertEqual(first, 'history:' + hashlib.sha256(canonical.encode()).hexdigest())
        variants = {
            'method': [row(A, 4, method='信用卡(9折優惠)'), row(B, 13)],
            'split': [row(A, 5), row(B, 12)],
            'combined': [row(A + ',' + B, 17)],
        }
        seen = {first}
        for name, variant in variants.items():
            with self.subTest(name=name):
                value = derive(variant)[0]
                self.assertNotIn(value, seen)
                seen.add(value)
        other_day = derive([row(A, 4, date='2026/11/25'), row(B, 13, date='2026/11/25')], today='2026/11/25')[0]
        self.assertNotIn(other_day, seen)

    def test_receipt_never_depends_on_bill_ids_time_or_tokens_alone(self):
        receipt = derive([row(A, 4), row(B, 13)])[0]
        for forbidden in (A, B, 'paid-', 'fetc-result-', 'push-', 'nccc-'):
            self.assertNotIn(forbidden, receipt)
        self.assertIsNone(re.search(r'[0-9]{4}/[0-9]{2}', receipt))
        self.assertNotEqual(receipt, derive([row(A, 4), row(B, 13, method='信用卡(9折優惠)')])[0])


if __name__ == '__main__':
    unittest.main()
