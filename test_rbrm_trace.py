import datetime as dt, unittest
from unittest import mock
import rbrm_trace as T

def line(v, key="k", old=150, new=55, qty=1):
    return {"line_key": key, "receipt_id": "9", "decree_number": "1", "dispensing_date": "2026-07-24", "item_name": "CBC",
            "qty": qty, "old_unit": old, "new_unit": new, "verdict": v}

def item(price): return {"Item_Name": "CBC", "Quantity": "1", "Price": price, "Dispensing_Date": "24/07/2026"}

class Judge(unittest.TestCase):
    def one(self, items, app=None, verdict="NO_READING"):
        return T.judge([line(verdict)], items, app or {})[0]["verdict"]

    def test_verdicts(self):
        self.assertEqual(self.one([item(55)]), "LOCAL_REPRICED")
        self.assertEqual(self.one([item(150)]), "NOT_REPRICED")
        self.assertEqual(self.one([item(99)]), "LINE_NOT_FOUND")
        self.assertEqual(self.one([item(55)], verdict="NOT_REPRICED"), "LOCAL_REPRICED")

    def test_app_repricing_is_not_counted_as_local(self):
        self.assertEqual(self.one([item(55)], {("2026-07-24", 1.0, 150.0): 1}), "APP_REPRICED")

    def test_one_site_line_proves_only_one_plan_line(self):
        out = T.judge([line("LOCAL_REPRICED", "a"), line("NO_READING", "b")], [item(55)], {})
        self.assertEqual([(l["line_key"], l["verdict"]) for l in out], [("b", "LINE_NOT_FOUND")])

class Record(unittest.TestCase):
    def test_writes_status_and_event_once(self):
        ctx = T.Context(); ctx.on = True; ctx.prev = {"9": {"code": "A01"}}
        with mock.patch.object(T.db, "upsert") as up, mock.patch.object(T.db, "insert_many") as ins:
            T.record(None, "1", {"9": ("R1", ["x 2017"], {"value": 10})}, {"9", "8"}, ctx, "old", False)
        self.assertEqual(ins.call_args.args[1], [{"receipt_id": "9", "from_code": "A01", "to_code": "R1"}])
        row = up.call_args.args[1][0]
        self.assertEqual((row["account"], row["category"]), ("old", "List_Price_Compliance"))

    def test_unknown_account_alternates_by_day(self):
        ctx = T.Context(); ctx.watch = {"1": {"9"}}
        with mock.patch.object(T, "page", return_value=[]):
            days = {T.extra(ctx, [], dt.date(2027, 1, d))[0]["site"]["account"] for d in (2, 3)}
        self.assertEqual(days, {"new", "old"})

if __name__ == "__main__": unittest.main()
