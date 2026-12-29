"""Offline tests for hio_worker.py: the portal is replaced by a small simulation of the invoice page
(grids, the 'other service' box and the rule that the bill dates must be saved first). No network, no real data."""
import html, unittest
from unittest import mock
import hio_worker as H
from hio_worker import C, I


class FakePortal(H.Site):
    """renders the page the way the portal does (same ids and names) and reacts to the posts the worker makes.
    Like the real page, the 'other service' box exists only while the main category «اخرى» (1000) is selected."""
    TREE = {"11": {"a": ["101", "102"], "b": ["103"]}, "12": {"c": ["104"], "d": ["105"]}, "13": {"e": ["106"]}, "1000": {}}

    def __init__(self, dates_saved=True, truncate=None, refuse=(), has_other_class=True):
        self.services, self.drugs = [], []        # rows: [code, name, qty, price]
        self.dates_saved, self.truncate, self.refuse, self.has_other_class = dates_saved, truncate, set(refuse), has_other_class
        self.klass, self.cls = "11", "0"
        self.msg, self.posts, self.url = "", [], "x"
        self._render()

    def _grid(self, gid, rows):
        body = "".join(f'<tr><td><input type="button" value="حذف"></td><td><input type="submit" value="تعديل"></td>'
                       f'<td>{c}</td><td>{html.escape(n)}</td><td>{q:.2f}</td><td>{p:.2f}</td></tr>' for c, n, q, p in rows)
        return f'<table id="{I}{gid}"><tr><th></th><th></th><th>c</th><th>n</th><th>q</th><th>p</th></tr>{body}</table>'

    def _render(self):
        drug = "".join(f'<tr><td></td><td></td><td>{c}</td><td>{n}</td><td>{p:.2f}</td><td>{q:.2f}</td></tr>' for c, n, q, p in self.drugs)
        classes = list(self.TREE.get(self.klass, {}))
        masters = "".join(f'<option value="{m}" {"selected" if m == self.klass else ""}>m{m}</option>' for m in (["11", "12", "13", "1000"] if self.has_other_class else ["11", "12", "13"]))
        cls = '<option value="0">-</option>' + "".join(f'<option value="{c}">{c}</option>' for c in classes)
        svc = '<option value="0">-</option>' + "".join(f'<option value="{v}">{v}</option>' for v in self.TREE.get(self.klass, {}).get(self.cls, []))
        other = (f'<input name="{C}txtOtherserv" type="text"><input name="{C}txtotherCount" type="text"><input name="{C}txtpriceOther" type="text">'
                 f'<input type="submit" name="{C}btnOthersave" value="اضافة">') if self.klass == "1000" else ""
        self.page = H.make_soup(
            f'<form><span id="{I}lbmsg">{self.msg}</span><span id="{I}lbAlert"></span>'
            f'<select name="{C}radMasterClass">{masters}</select><select name="{C}drpClassification">{cls}</select><select name="{C}drpservice">{svc}</select>{other}'
            f'{self._grid("grdextraservice", self.services)}'
            f'<table id="{I}grdExtraDrug"><tr><th></th></tr>{drug}</table>'
            f'<table id="{I}grdInvoice"><tr><td>1</td><td>2026-12-01</td><td>2026-12-01</td></tr></table></form>')

    def post(self, target="", button=None, arg="", files=None, **ch):
        self.posts.append((target, button, arg, dict(ch)))
        self.msg = ""
        if target.endswith("radMasterClass"): self.klass, self.cls = ch["radMasterClass"], "0"
        elif target.endswith("drpClassification"): self.cls = ch["drpClassification"]
        elif button == "btnOthersave":
            if self.klass != "1000": raise RuntimeError("button btnOthersave is not on the page")
            if not self.dates_saved: self.msg = "يجب تسجيل تواريخ التنفيذ اولا"
            elif "other" in self.refuse: self.msg = "refused"
            else:
                name = ch["txtOtherserv"][:self.truncate] if self.truncate else ch["txtOtherserv"]
                self.services.append([0, name, float(ch["txtotherCount"]), float(ch["txtpriceOther"])]); self.msg = "تم الاضافة"
        elif target.endswith("grdextraservice") and arg.startswith("Delete$"): self.services.pop(int(arg[7:]))
        self._render()


def line(pid, name, qty, price, mapped=False, code=None, kind="Services"):
    return {"purchase_id": pid, "item_name": name, "quantity": qty, "unit_price": price, "mapped": mapped, "hio_list": kind if mapped else None,
            "hio_code": code, "hio_item_name": f"site {code}" if mapped else None, "category": None,
            "approval_number": "A1", "issue_date": "2026-12-01", "service_date": "2026-12-01"}


class Plan(unittest.TestCase):
    def test_refused_without_the_option(self):
        with self.assertRaises(RuntimeError): H.plan([line(1, "Drain", 1, 50)])

    def test_other_lines_are_grouped_by_name_and_price(self):
        w = H.plan([line(1, "  Gauze  pack ", 2, 10), line(2, "gauze pack", 3, 10), line(3, "gauze pack", 1, 12.5), line(4, "ECG", 1, 80, True, 77)], other=True)
        self.assertEqual(w[("O", "gauze pack", 10.0)]["qty"], 5)
        self.assertEqual(w[("O", "gauze pack", 12.5)]["price"], 12.5)
        self.assertEqual(w[("O", "gauze pack", 10.0)]["name"], "Gauze pack")      # typed as the app has it, spaces collapsed
        self.assertIn(("S", 77), w)

    def test_prices_are_rounded_to_what_the_site_shows(self):
        w = H.plan([line(1, "x", 1, 12.3456)], other=True)
        self.assertEqual(list(w), [("O", "x", 12.35)])

    def test_no_price_or_name_is_an_error_not_a_blind_post(self):
        for bad in (line(1, "x", 1, 0), line(1, "x", 0, 5), line(1, "", 1, 5), line(1, None, 1, 5)):
            with self.assertRaises(RuntimeError): H.plan([bad], other=True)


class Invoice(unittest.TestCase):
    def test_code_zero_rows_are_other_services_not_one_item(self):
        s = FakePortal(); s.services = [[0, "Cap", 1, 5], [0, "Solution", 2, 1200], [12, "ECG", 1, 80]]; s.drugs = [[900, "Drug", 3, 4.5]]; s._render()
        got = H.on_invoice(s)
        self.assertEqual(got[("O", "cap", 5.0)][0], 1); self.assertEqual(got[("O", "solution", 1200.0)][0], 2)
        self.assertEqual(got[("S", 12)][0], 1); self.assertEqual(got[("I", 900)][0], 3)
        self.assertNotIn(("S", 0), got)

    def test_same_name_other_price_stays_separate(self):
        s = FakePortal(); s.services = [[0, "Cap", 1, 5], [0, "Cap", 1, 6]]; s._render()
        self.assertEqual(len(H.on_invoice(s)), 2)

    def test_compare_marks_other_rows(self):
        want = H.plan([line(1, "Cap", 2, 5)], other=True)
        d = H.compare(want, {})[0]
        self.assertEqual((d["list"], d["code"], d["state"], d["app_qty"], d["app_price"]), ("O", 0, "missing", 2, 5.0))
        self.assertEqual(H.compare(want, {("O", "cap", 5.0): [2.0, 5.0, "Cap"]})[0]["state"], "ok")
        self.assertEqual(H.compare(want, {("O", "cap", 5.0): [1.0, 5.0, "Cap"]})[0]["state"], "qty")
        self.assertEqual(H.compare({}, {("O", "cap", 5.0): [1.0, 5.0, "Cap"]})[0]["state"], "extra")

    def test_a_shortened_name_still_matches(self):
        want = H.plan([line(1, "Antiseptic solution 1 litre", 1, 1200)], other=True)
        got = H.align(want, {("O", "antiseptic solution", 1200.0): [1.0, 1200.0, "Antiseptic solution"]})
        self.assertEqual(list(got), list(want))
        self.assertEqual(list(H.align(want, {("O", "antiseptic solution", 1300.0): [1.0, 1300.0, "x"]})), [("O", "antiseptic solution", 1300.0)])


class Adding(unittest.TestCase):
    def run_add(self, s, want, log=None):
        log = [] if log is None else log
        with mock.patch.object(H, "run_row", lambda **k: {}):
            H.add_missing(s, [k for k in want if k not in H.align(want, H.on_invoice(s))], want, {}, lambda: None, log)
        return log

    def test_adds_name_count_price_through_the_other_box(self):
        s = FakePortal(); want = H.plan([line(1, "Cap", 2, 5), line(2, "Solution", 1, 1200)], other=True)
        self.assertEqual(self.run_add(s, want), [])
        self.assertEqual(sorted(map(tuple, s.services)), [(0, "Cap", 2.0, 5.0), (0, "Solution", 1.0, 1200.0)])
        sent = [p for p in s.posts if p[1] == "btnOthersave"]
        self.assertEqual(sent[0][3], {"txtOtherserv": "Cap", "txtotherCount": "2", "txtpriceOther": "5"})

    def test_second_run_adds_nothing(self):
        s = FakePortal(); want = H.plan([line(1, "Cap", 2, 5)], other=True); self.run_add(s, want); n = len(s.posts)
        self.run_add(s, want); self.assertEqual(len(s.posts), n)

    def test_dates_not_saved_is_reported_not_silent(self):
        s = FakePortal(dates_saved=False); want = H.plan([line(1, "Cap", 2, 5)], other=True)
        log = self.run_add(s, want)
        self.assertTrue(log and log[0].startswith("NOT ADDED other service Cap")); self.assertEqual(s.services, [])
        self.assertEqual(len([p for p in s.posts if p[1] == "btnOthersave"]), 2)      # two tries, then it moves on

    def test_site_that_truncates_the_name_is_not_added_twice(self):
        s = FakePortal(truncate=10); want = H.plan([line(1, "Antiseptic solution 1 litre", 1, 1200)], other=True)
        self.assertEqual(self.run_add(s, want), []); self.assertEqual(len(s.services), 1)

    def test_one_failed_item_does_not_stop_the_others(self):
        s = FakePortal(); want = H.plan([line(1, "Cap", 1, 5), line(2, "Zinc", 1, 1)], other=True)
        real = H.add_other
        def flaky(site, name, qty, price):
            if name == "Cap": raise RuntimeError("boom")
            return real(site, name, qty, price)
        with mock.patch.object(H, "add_other", flaky): log = self.run_add(s, want)
        self.assertEqual([r[1] for r in s.services], ["Zinc"]); self.assertEqual(len([x for x in log if "NOT ADDED" in x]), 1)


class OtherCategory(unittest.TestCase):
    def test_the_box_is_missing_until_the_main_category_other_is_picked(self):
        s = FakePortal()
        self.assertIsNone(s.page.select_one(f'[name="{C}txtOtherserv"]'))          # the state your run was in
        H.add_other(s, "Cap", 2, 5)
        self.assertEqual([tuple(r) for r in s.services], [(0, "Cap", 2.0, 5.0)])
        self.assertEqual(s.posts[0][0].split("$")[-1], "radMasterClass"); self.assertEqual(s.posts[0][3], {"radMasterClass": "1000"})

    def test_already_on_the_category_it_is_not_selected_again(self):
        s = FakePortal(); s.klass = "1000"; s._render(); H.add_other(s, "Cap", 1, 5)
        self.assertEqual([p[0] for p in s.posts if p[0]], [])

    def test_site_without_that_category_is_reported_by_its_own_code(self):
        with self.assertRaises(H.Refused) as c: H.add_other(FakePortal(has_other_class=False), "Cap", 1, 5)
        self.assertEqual(c.exception.code, "OTHER_CLASS_MISSING")

    def test_other_then_a_catalogue_service_then_other_again(self):
        s = FakePortal(); H.add_other(s, "A", 1, 1); s.pick("radMasterClass", "11"); H.add_other(s, "B", 1, 2)
        self.assertEqual([r[1] for r in s.services], ["A", "B"])


class ServiceTree(unittest.TestCase):
    def test_walk_stops_as_soon_as_the_needed_codes_are_found(self):
        s, idx = FakePortal(), {}
        H.build_index(s, idx, {"102"})
        self.assertEqual(idx["102"], ("11", "a")); self.assertNotIn("*complete", idx); self.assertNotIn("106", idx)
        self.assertLess(len(s.posts), 8)

    def test_a_code_the_site_does_not_offer_reads_the_whole_tree_once(self):
        s, idx = FakePortal(), {}
        H.build_index(s, idx, {"999"})
        self.assertTrue(idx["*complete"]); self.assertEqual(sorted(k for k in idx if k != "*complete"), ["101", "102", "103", "104", "105", "106"])
        n = len(s.posts)
        with self.assertRaises(H.Refused) as c: H.add_service(s, 999, 1, 5, idx)
        self.assertEqual((c.exception.code, len(s.posts)), ("SERVICE_NOT_OFFERED", n))      # no second walk

    def test_a_later_approval_with_other_codes_walks_on_instead_of_failing(self):
        s, idx = FakePortal(), {}
        H.build_index(s, idx, {"101"})
        self.assertNotIn("106", idx)
        H.build_index(s, idx, {"106"}); self.assertIn("106", idx)

    def test_the_other_category_is_walked_last_and_only_when_needed(self):
        s, idx = FakePortal(), {}; H.build_index(s, idx, {"999"})
        picks = [p[3]["radMasterClass"] for p in s.posts if "radMasterClass" in p[3]]
        self.assertEqual(picks[-1], "1000")
        s2, idx2 = FakePortal(), {}; H.build_index(s2, idx2, {"101"})
        self.assertNotIn("1000", [p[3].get("radMasterClass") for p in s2.posts])


class PortalErrors(unittest.TestCase):
    class Resp:
        def __init__(self, status, body=b"x" * 100, url="https://x/page.aspx"): self.status_code, self.content, self.url, self.headers, self.text = status, body, url, {}, "oops"

    def test_a_server_error_is_named_with_its_step(self):
        s = H.Site(); s.last = "POST txtDrugID"
        with self.assertRaises(H.Refused) as c: s._take(self.Resp(500, b"x" * 3505))
        self.assertEqual(c.exception.code, "PORTAL_HTTP_500"); self.assertIn("txtDrugID", str(c.exception)); self.assertNotIn("https", str(c.exception))

    def test_a_server_error_is_reported_not_added_and_the_next_item_goes_on(self):
        s = FakePortal(); want = H.plan([line(1, "Cap", 1, 5), line(2, "Zinc", 1, 1)], other=True); real = H.add_other
        def boom(site, name, qty, price):
            if name == "Cap": raise H.Refused("PORTAL_HTTP_500", "x")
            return real(site, name, qty, price)
        log = []
        with mock.patch.object(H, "add_other", boom), mock.patch.object(H, "run_row", lambda **k: {}):
            H.add_missing(s, list(want), want, {}, lambda: None, log)
        self.assertEqual([r[1] for r in s.services], ["Zinc"]); self.assertTrue(any("PORTAL_HTTP_500" in x for x in log))

    def test_catalogue_codes_are_in_the_public_log_names_are_not(self):
        import io, contextlib
        s = FakePortal(); want = {("S", 101): {"qty": 1.0, "price": 5.0, "name": "Secret name", "category": None}}; buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(H, "add_service", lambda *a, **k: None), mock.patch.object(H, "run_row", lambda **k: {}):
            H.add_missing(s, list(want), want, {}, lambda: None, [])
        self.assertIn("ITEM begin type=S code=101", buf.getvalue()); self.assertNotIn("Secret", buf.getvalue())


class Deleting(unittest.TestCase):
    def test_deletes_only_the_matching_other_row(self):
        s = FakePortal(); s.services = [[0, "Cap", 1, 5], [0, "Cap", 1, 6], [0, "Solution", 1, 5], [12, "ECG", 1, 80]]; s._render()
        H.delete_code(s, "O", 0, "cap", 5.0)
        self.assertEqual([tuple(r) for r in s.services], [(0, "Cap", 1, 6), (0, "Solution", 1, 5), (12, "ECG", 1, 80)])

    def test_delete_by_code_still_works_and_never_touches_other_rows(self):
        s = FakePortal(); s.services = [[0, "Cap", 1, 5], [12, "ECG", 1, 80]]; s._render()
        H.delete_code(s, "S", 12); self.assertEqual([tuple(r) for r in s.services], [(0, "Cap", 1, 5)])


class OneApproval(unittest.TestCase):
    def setUp(self):
        self.s = FakePortal(); self.s.services = [[12, "ECG", 1, 80]]; self.s._render()
        self.lines = [line(1, "ECG", 1, 80, True, 12), line(2, "Cap", 2, 5), line(3, "Solution", 1, 1200)]
        self.p = [mock.patch.object(H, "open_pending", lambda *a, **k: True), mock.patch.object(H, "invoice_no", lambda s: "INV1"),
                  mock.patch.object(H, "bill_plan", lambda i, l: ("2026-12-01", "2026-12-01", l)), mock.patch.object(H, "period", lambda s: ("2026-12-01", "2026-12-01")),
                  mock.patch.object(H, "set_period", lambda *a: None), mock.patch.object(H, "attach", lambda *a: False), mock.patch.object(H, "run_row", lambda **k: {})]
        for x in self.p: x.start()
        self.addCleanup(lambda: [x.stop() for x in self.p])

    def test_check_shows_the_other_items_as_missing_and_changes_nothing(self):
        r = H.one(self.s, [("ap", self.lines)], False, False, {}, other=True)
        self.assertEqual(r["status"], "CHECKED"); self.assertEqual([d["state"] for d in r["diff"] if d["list"] == "O"], ["missing", "missing"])
        self.assertEqual(len(self.s.services), 1)

    def test_apply_submits_them_and_ends_with_a_matching_invoice(self):
        r = H.one(self.s, [("ap", self.lines)], True, False, {}, other=True)
        self.assertEqual(r["status"], "ITEMS_ADDED"); self.assertTrue(all(d["state"] == "ok" for d in r["diff"]))
        self.assertEqual(len(self.s.services), 3)

    def test_without_the_option_an_unmapped_line_is_refused(self):
        with self.assertRaises(RuntimeError): H.one(self.s, [("ap", self.lines)], True, False, {}, other=False)
        self.assertEqual(len(self.s.services), 1)

    def test_apply_never_deletes_without_the_delete_option(self):
        self.s.services.append([0, "Old manual", 1, 9]); self.s._render()
        r = H.one(self.s, [("ap", self.lines)], True, False, {}, other=True)
        self.assertEqual(r["status"], "PARTIAL"); self.assertIn("Old manual", [x[1] for x in self.s.services])      # the stray row is left and reported, never deleted
        self.assertTrue(any("LEFT ON THE INVOICE" in x for x in r["log"]))

    def test_replace_option_removes_a_wrong_quantity_and_adds_the_right_one(self):
        self.s.services.append([0, "Cap", 9, 5]); self.s._render()
        r = H.one(self.s, [("ap", self.lines)], True, True, {}, other=True)
        self.assertEqual(r["status"], "ITEMS_ADDED"); self.assertEqual(sorted(x[2] for x in self.s.services if x[1] == "Cap"), [2.0])


class Loading(unittest.TestCase):
    def fake_db(self, view_lines, details, approvals=()):
        def f(method, path, **kw):
            return {"v_hio_lines": view_lines, "v_hio_details": details, "v_hio_approvals": list(approvals)}[path]
        return f

    def test_off_returns_the_view_as_before(self):
        rows = [line(1, "x", 1, 1, True, 5)]
        with mock.patch.object(H, "db", self.fake_db(rows, [])): self.assertEqual(H.load_lines("a", False), rows)

    def test_names_are_filled_in_and_missing_lines_are_added(self):
        rows = [line(1, "x", 1, 1, True, 5), dict(line(2, None, 1, 7), item_name=None)]
        det = [{"purchase_id": 2, "item_name": "Drain", "mapped": False, "quantity": 1, "unit_price": 7, "service_date": "2026-12-01"},
               {"purchase_id": 3, "item_name": "Bag", "mapped": False, "quantity": 2, "unit_price": 3, "service_date": "2026-12-01"},
               {"purchase_id": 1, "item_name": "x", "mapped": True, "quantity": 1, "unit_price": 1, "service_date": "2026-12-01"}]
        with mock.patch.object(H, "db", self.fake_db(rows, det)): got = H.load_lines("a", True)
        w = H.plan(got, other=True)
        self.assertEqual(sorted(k for k in w if k[0] == "O"), [("O", "bag", 3.0), ("O", "drain", 7.0)])

    def test_approval_whose_every_line_is_unmapped_still_loads(self):
        det = [{"purchase_id": 3, "item_name": "Bag", "mapped": False, "quantity": 2, "unit_price": 3, "service_date": "2026-12-01"}]
        with mock.patch.object(H, "db", self.fake_db([], det, [{"approval_number": "A9", "issue_date": "2026-12-01"}])): got = H.load_lines("a", True)
        self.assertEqual((got[0]["approval_number"], got[0]["mapped"]), ("A9", False))


class WholeRun(unittest.TestCase):
    """main() from the queued run to the job rows, with the database and the portal replaced"""
    def go(self, lines, other, mode="apply", approvals=None):
        tables = {"hio_run": [{"id": 1, "status": "QUEUED", "mode": mode, "ids": ["ap"], "allow_extra": False, "allow_other": other, "done": 0}], "jobs": {}}
        def fake_db(method, path, **kw):
            if path == "hio_run" and method == "GET": return [dict(tables["hio_run"][0])]
            if path == "hio_run": tables["hio_run"][0].update(kw["json"]); return None
            if path == "hio_jobs": tables["jobs"][kw["json"]["approval_id"]] = kw["json"]; return None
            if path == "v_hio_lines": return [dict(l) for l in lines]
            if path == "v_hio_approvals":
                return [{"approval_id": "ap", "approval_number": "A1", "issue_date": "2026-12-01"}] if "approval_number" in kw["params"] else [{"approval_id": "ap", "approval_number": "A1", "issue_date": "2026-12-01"}]
            if path == "v_hio_details": return [{"purchase_id": l["purchase_id"], "service_date": l["service_date"], "item_name": l["item_name"], "quantity": l["quantity"], "unit_price": l["unit_price"], "mapped": l["mapped"]} for l in lines]
            if path == "hio_plan": return []
            if path == "purchases": return []
            raise AssertionError("unexpected db call " + path)
        portal = FakePortal(); portal.services = [[12, "ECG", 1, 80]]; portal._render()
        patches = [mock.patch.object(H, "db", fake_db), mock.patch.object(H, "Site", lambda: portal), mock.patch.object(H.Site, "login", lambda *a: None, create=True),
                   mock.patch.object(H, "open_pending", lambda *a, **k: True), mock.patch.object(H, "invoice_no", lambda s: "INV1"),
                   mock.patch.object(H, "period", lambda s: ("2026-12-01", "2026-12-01")), mock.patch.object(H, "set_period", lambda *a: None),
                   mock.patch.object(H, "attach", lambda *a: False), mock.patch.dict("os.environ", {"HIO_USER": "u", "HIO_PASSWORD": "p"})]
        portal.login = lambda u, p: None
        for x in patches: x.start()
        try:
            try: H.main(); out = "ok"
            except SystemExit as e: out = str(e)
        finally:
            for x in patches: x.stop()
        return tables, portal, out

    def test_unmapped_item_with_the_option_goes_in_and_the_run_is_done(self):
        t, portal, out = self.go([line(1, "ECG", 1, 80, True, 12), line(2, "Cap", 2, 5)], other=True)
        self.assertEqual(out, "ok"); self.assertEqual(t["hio_run"][0]["status"], "DONE")
        self.assertEqual(t["jobs"]["ap"]["status"], "ITEMS_ADDED")

    def test_unmapped_item_without_the_option_names_its_reason_everywhere(self):
        t, portal, out = self.go([line(1, "ECG", 1, 80, True, 12), line(2, "Cap", 2, 5)], other=False)
        self.assertEqual(t["jobs"]["ap"]["status"], "FAILED"); self.assertIn("[UNMAPPED_ITEM]", t["jobs"]["ap"]["log"][0])
        self.assertIn("not completed", out); self.assertEqual(t["hio_run"][0]["status"], "FAILED")

    def test_the_refusal_says_which_lines_and_that_the_option_was_off(self):
        t, _, _ = self.go([line(1, "ECG", 1, 80, True, 12), line(2, "Cap", 2, 5)], other=False)
        msg = t["jobs"]["ap"]["log"][0]
        self.assertIn("allow_other=false", msg); self.assertIn("Cap x2 @5", msg); self.assertIn("1 line(s)", msg)

    def test_public_log_states_the_run_options_and_counts(self):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): self.go([line(1, "ECG", 1, 80, True, 12), line(2, "Cap", 2, 5)], other=True)
        out = buf.getvalue()
        for want in ("allow_other=True", "allow_other_column=present", "LINES loaded n=2 mapped=1 unmapped=1 unmapped_named=1 unmapped_priced=1", "PLAN expected invoice rows=2", "DIFF ok=1 missing=1", "OTHER SERVICE posted; portal said ADDED", "ITEM added and verified type=O"):
            self.assertIn(want, out)
        self.assertNotIn("Cap", out)

    def test_each_refusal_has_its_own_code(self):
        for bad, code in ((line(2, "Cap", 2, 0), "UNMAPPED_NO_QTY_OR_PRICE"), (line(2, "", 2, 5), "UNMAPPED_NO_NAME")):
            t, _, _ = self.go([line(1, "ECG", 1, 80, True, 12), bad], other=True)
            self.assertIn(f"[{code}]", t["jobs"]["ap"]["log"][0])

    def test_public_log_never_carries_names(self):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): t, _, out = self.go([line(1, "Secret Name", 1, 80, True, 12), line(2, "Hidden item", 2, 5)], other=False)
        self.assertNotIn("Secret", buf.getvalue() + out); self.assertNotIn("Hidden", buf.getvalue() + out)
        self.assertIn("reason=UNMAPPED_ITEM", buf.getvalue())


class SpeedAndLimit(unittest.TestCase):
    def run_limit(self, budget, must=()):
        have, want = set(), {("I", n): {"qty": 1, "name": "x", "price": 1, "category": ""} for n in range(5)}
        with mock.patch.object(H, "run_row"), mock.patch.object(H, "on_invoice", lambda s: have), mock.patch.object(H, "align", lambda w, h: h), \
             mock.patch.object(H, "add_drug", lambda s, code, *a: have.add(("I", code))):
            site = mock.Mock(); site.text.return_value = ""
            left = H.add_missing(site, list(want), want, {}, None, [], budget, must)
        return left, have
    def test_limit_counts_added_items_and_reports_the_rest(self):
        left, have = self.run_limit([2]); self.assertEqual((left, len(have)), (3, 2))
    def test_removed_rows_are_always_put_back(self):
        left, have = self.run_limit([0], {("I", 3), ("I", 4)}); self.assertEqual((left, have), (3, {("I", 3), ("I", 4)}))
    def test_a_remembered_service_skips_the_tree_walk_and_a_stale_one_is_reread(self):
        for entry in (("12", "c"), ("11", "gone")):
            s = FakePortal(); H.add_service(s, "104", 1, 1.0, {"104": entry})
            self.assertEqual((s.posts[-1][0].split("$")[-1], s.posts[-1][3]["txtServiceID"]), ("btnAdd", "104"))
            walked = any(p[3].get("drpClassification") == "a" for p in s.posts)   # "a" is visited only by a tree walk
            self.assertEqual(walked, entry[1] == "gone")

    def test_no_limit(self):
        self.assertEqual(self.run_limit(None)[0], 0)


class NewBehaviour(unittest.TestCase):
    def test_code_the_site_does_not_offer_goes_to_the_other_box_once(self):
        s, log, idx = FakePortal(), [], {"*complete": (H.time.time(),)}
        want = H.plan([line(1, "x", 2, 15, True, 999)], other=True)
        with mock.patch.object(H, "run_row", lambda **k: {}):
            H.add_missing(s, list(want), want, idx, lambda: None, log, other=True)
        self.assertEqual(s.services, [[0, "site 999", 2.0, 15.0]])
        d = H.compare(want, H.align(want, H.on_invoice(s)))
        self.assertEqual([(r["state"], r["list"], r["code"]) for r in d], [("ok", "O", 0)])   # next run: nothing to add

    def test_no_fallback_when_the_option_is_off(self):
        s, log = FakePortal(), []
        want = H.plan([line(1, "x", 2, 15, True, 999)])
        with mock.patch.object(H, "run_row", lambda **k: {}):
            H.add_missing(s, list(want), want, {"*complete": (H.time.time(),)}, lambda: None, log)
        self.assertEqual(s.services, [])

    def test_accepted_price_is_recorded_forced_and_lets_the_item_through(self):
        calls = []
        def db(method, path, **kw):
            calls.append((method, kw.get("json"))); return []
        with mock.patch.object(H, "db", db), mock.patch.object(H, "APPROVAL", "1"):
            with mock.patch.object(H, "ACCEPT_SITE_PRICE", False): self.assertFalse(H.record_price("S", 5, "n", 10, 12))
            with mock.patch.object(H, "ACCEPT_SITE_PRICE", True): self.assertTrue(H.record_price("S", 5, "n", 10, 12))
        H.ACCEPTED.clear()
        self.assertEqual([j["status"] for m, j in calls if m == "POST"], ["OPEN", "FORCED"])

    def test_unsaved_bill_period_is_saved_then_the_item_is_sent_again(self):
        class Unsaved(FakePortal):
            def _render(self):
                super()._render()
                self.page.form.append(H.make_soup(f'<input type="submit" name="{C}btnExcute" value="x">'))
            def post(self, target="", button=None, arg="", files=None, **ch):
                if button == "btnExcute": self.dates_saved = True
                super().post(target, button, arg, files, **ch)
        s = Unsaved(dates_saved=False); H.add_other(s, "Cap", 2, 5)
        self.assertEqual([tuple(r) for r in s.services], [(0, "Cap", 2.0, 5.0)])

    def test_drug_code_that_crashes_the_portal_goes_to_the_other_box_after_a_retry(self):
        tried = []
        def crash(*a, **k):
            tried.append(1); raise H.Refused("DRUG_CODE_CRASHES", "x")
        s, log = FakePortal(), []
        want = H.plan([line(1, "x", 1, 5, True, 137, "Drugs")], other=True)
        with mock.patch.object(H, "run_row", lambda **k: {}), mock.patch.object(H, "add_drug", crash):
            H.add_missing(s, list(want), want, {}, lambda: None, log, other=True)
        self.assertEqual((len(tried), s.services), (2, [[0, "site 137", 1.0, 5.0]]))

if __name__ == "__main__": unittest.main()
