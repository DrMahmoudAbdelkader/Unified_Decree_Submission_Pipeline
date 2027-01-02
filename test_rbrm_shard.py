import json, os, tempfile, unittest
from unittest import mock
import rbrm_shard as R

N = ["الالتزام بااسعار الللائحة المالية للموسسة العلاجية 2017"]

class Smc:
    def __init__(self, site): self.site = site
    def card_rows(self, *a):
        ds = [f"{self.site}{i}" for i in range(30)] + ["both1", "both2"]
        return [{"decree": d, "patient_id": "P", "patient_name": "x"} for d in ds], len(ds)
    def receipt_details(self, rid): return {"items": [{"Item_Name": "CBC", "Quantity": "1", "Price": 150}]}

class T(unittest.TestCase):
    def test_split_is_balanced_and_complete(self):
        parts = R.split({str(i): 1 for i in range(103)}, 10)
        self.assertEqual(sorted(sum(parts, [])), sorted(str(i) for i in range(103)))
        self.assertLessEqual(max(map(len, parts)) - min(map(len, parts)), 1)

    def test_sessions_follow_the_work(self):
        w = lambda a, b: {"new": {"d": a}, "old": {"d": b} if b else {}}
        self.assertEqual(R.sessions_per_site(w(10322, 4223), 20), {"new": 14, "old": 6})
        self.assertEqual(R.sessions_per_site(w(1000, 1), 20), {"new": 19, "old": 1})
        self.assertEqual(R.sessions_per_site(w(5, 0), 20), {"new": 20, "old": 0})

    def test_whole_run(self):
        inserted, old = [], os.getcwd()
        def insert(t, rows):
            inserted.extend(r["receipt_id"] for r in rows)
            return [{**r, "state": "OUTSTANDING"} for r in rows]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(R.M, "login", Smc), mock.patch.object(R.M, "every", return_value=[]), \
             mock.patch.object(R.T, "load", return_value=R.T.Context()), mock.patch.object(R.T, "refresh"), \
             mock.patch.object(R.M, "catalogue", return_value=R.M.C.catalog([{"code": "1", "name": "CBC", "price_2017": 50}])), \
             mock.patch.object(R.M, "receipts", lambda s, d: {"r" + d: ("R01", N, {})}), \
             mock.patch.object(R.db, "insert_many", insert), mock.patch.object(R.db, "upsert"), mock.patch.object(R.db, "update") as upd:
            os.chdir(tmp)
            try:
                R.main(["plan", "--sessions", "20"])
                shards = json.load(open(R.PLAN))["shards"]
                self.assertEqual((len(shards["new"]), len(shards["old"])), (10, 10))
                for site, parts in shards.items():
                    for i in range(len(parts)): R.main(["shard", "--site", site, "--shard", str(i + 1), "--stagger", "0"])
                R.main(["finish"])
            finally: os.chdir(old)
        self.assertEqual(len(inserted), 62); self.assertEqual(len(set(inserted)), 62); self.assertEqual(upd.call_count, 124)      # per bill: its totals, then its state

if __name__ == "__main__": unittest.main()
