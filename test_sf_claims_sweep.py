import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sf_receipt_sync as S
import sf_claims_sweep as W

class Parsers(unittest.TestCase):
    def test_list_and_printout(self):
        lst = '<table><tr><td>9608</td><td>a</td><td>b</td><td>x</td><td>c</td><td>d</td><td>e</td><td>f</td><td>2</td><td><a href="/smc/Claims/PrintClaim/9608">p</a></td></tr></table>'
        self.assertEqual(W.parse_claims(lst), [{'claim_id': '9608', 'status': 'x', 'invoices': 2}])
        head = ['م', 'الأسم رباعي', 'الرقم القومي', 'رقم القرار', 'رقم الفاتورة', 'جهة العلاج', 'القسم', 'المستحق نفقة الدولة', 'إجمالي قيمة العلاج']
        row = ['١', 'n', '٢٦٩٠٧٢٤١٦٠٠٣٠٤', '٢٠٢٥٣٧٦٨٢٩٩٦', '١٩٩٦٩٢٦٥', 'h', 'd', '٣٠٠٠', '٢٩٩١.١٠']
        html = '<table><tr>' + ''.join(f'<th>{h}</th>' for h in head) + '</tr><tr>' + ''.join(f'<td>{v}</td>' for v in row) + '</tr></table>'
        self.assertEqual(W.parse_print(html), [{'receipt_id': '19969265', 'patient_id': '26907241600304', 'decree_number': '202537682996', 'value_due': 3000.0, 'value_total': 2991.1}])

class Quantity(unittest.TestCase):
    def test_reading_a_receipt_fills_an_empty_quantity(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = S.parse_args(['--store', 'local', '--state-dir', tmp]); st = S.L.MemoryStore(tmp)
            df = S.pd.DataFrame([{'ID_Number': '1', 'Decree_Number': '2', 'Receipt_ID': '3', 'Item_Name': 'X', 'Quantity': 4, 'Unit': 'tab', 'Price': 10.0, 'Dispensing_Date': '2026-12-01', 'Notes': None, 'Date_Raw': None}], columns=S.ROW_COLS)
            S.apply_lines(st, df, ['3'], [], S.new_ctx(a), {})
            st.lines['quantity'] = None
            S.apply_lines(st, df, ['3'], [], S.new_ctx(a), {})
            self.assertEqual((len(st.lines), float(st.lines.quantity.iloc[0])), (1, 4.0))

if __name__ == '__main__':
    unittest.main()
