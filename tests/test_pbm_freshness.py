import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pending_billing_matcher as M

class Rest:
    def __init__(self, rows): self.rows = rows
    def get_all(self, table, select, filters, order=None, cap=0):
        site = filters['site'][3:]
        return [r for r in self.rows if r['site'] == site]

def row(site, status, day, error=None):
    return {'site': site, 'status': status, 'error': error, 'run_at': f'2026-12-{day:02d}T21:00:00'}

class Freshness(unittest.TestCase):
    def asof(self, rows):
        a = M.ledger_freshness(Rest(rows))['asof']
        return a.day if a else None
    def test_partial_with_unreadable_receipts_counts(self):
        self.assertEqual(self.asof([row('new', 'partial', 14, '2 receipt(s) could not be read'), row('old', 'ok', 13)]), 13)
    def test_lost_sessions_do_not_count(self):
        lost = '8 of 8 parallel session(s) did not finish - ...'
        self.assertEqual(self.asof([row('new', 'partial', 14, lost), row('new', 'ok', 11), row('old', 'ok', 13)]), 11)
    def test_site_with_no_good_run_is_stale(self):
        self.assertIsNone(self.asof([row('new', 'ok', 14), row('old', 'failed', 14)]))

if __name__ == '__main__':
    unittest.main()
