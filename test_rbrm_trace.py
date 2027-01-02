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

class Scope(unittest.TestCase):
    def test_a_session_asks_only_for_its_own_decrees(self):
        with mock.patch.object(T.db, "select", return_value=[]) as sel:
            T.load(["1", "2"])
        asked = {c.args[0]: c.kwargs["filters"] for c in sel.call_args_list}
        for t in ("rbrm_trace", "rbrm_local_lines", "rbrm_bills"): self.assertEqual(asked[t]["decree_number"], "in.(1,2)")
        self.assertNotIn("rbrm_reprice_lines", asked)      # no plan bills here, nothing to ask

    def test_unread_decrees_come_first(self):
        ctx = T.Context(); ctx.watch = {"1": {"a"}, "2": {"b"}}; ctx.prev = {"a": {}}
        self.assertEqual(T.unread_first(ctx, ["1", "2"]), ["2", "1"])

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

class Cards(unittest.TestCase):
    def run_on(self, rows, *bills, complete=True):
        out, _, unclear = T.on_cards({r: (c, [], {"value": v}) for r, c, v in bills}, rows, complete)
        return [out[r][0] for r, _, _ in bills], unclear
    def test_bill_number_beats_value(self):
        self.assertEqual(self.run_on([["A01", 5.0, ["11111111"]]], ("11111111", "R00", 310.0))[0], ["A01"])
    def test_value_match(self):
        self.assertEqual(self.run_on([["A0", 310.0, []]], ("1", "R00", 310.0), ("2", "R00", 99.0))[0], ["A0", "M0"])
    def test_cards_drop_the_piasters(self):
        self.assertEqual(self.run_on([["A01", 1440.0, []]], ("1", "R00", 1440.88))[0], ["A01"])
        self.assertEqual(self.run_on([["A01", 1441.0, []]], ("1", "R00", 1440.88))[0], ["R00"])
    def test_on_no_card_is_accepted(self):
        self.assertEqual(self.run_on([], ("1", "R00", 310.0))[0], ["M0"])
    def test_absence_needs_both_accounts(self):
        self.assertEqual(self.run_on([], ("1", "R00", 310.0), complete=False)[0], ["R00"])
    def test_unexplained_row_blocks_acceptance(self):
        self.assertEqual(self.run_on([["R01", 250.0, []]], ("1", "R00", 310.0))[0], ["R00"])
    def test_twins_are_not_guessed(self):
        self.assertEqual(self.run_on([["A0", 310.0, []]], ("1", "R00", 310.0), ("2", "R00", 310.0)), (["R00", "R00"], 2))
    def test_unsent(self):
        self.assertEqual(self.run_on([["P", 310.0, []]], ("1", "R00", 310.0))[0], ["P"])


if __name__ == "__main__": unittest.main()
