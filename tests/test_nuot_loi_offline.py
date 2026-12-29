import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from t2_harness import desk, docs, web
from t2_harness.tools import execute


class NuotLoi(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.d = desk.Desk(None, web.Web(None), SimpleNamespace(sibling=lambda _: None),
                           None, "", time.monotonic() + 30)

    async def test_finish_giao_lai(self):
        for seconds, done in [(30, True), (90, False), (6, True)]:
            self.d.deadline = time.monotonic() + seconds
            self.d.done, self.d.refused, self.d.todo = done, False, ["Nộp tệp"]
            first = await execute(None, "finish", "{}", seconds, desk=self.d)
            self.assertFalse(first.finished)
            self.assertIn("Nộp tệp", first.text)
            self.assertTrue((await execute(None, "finish", "{}", seconds, desk=self.d)).finished)
        self.assertLess(desk.WRAP_UP.index("giao lại"), desk.WRAP_UP.index("quyet"))

    async def test_chua_doc_ma_nghi_bi_tu_choi(self):
        self.d.deadline = time.monotonic() + 90
        for ngo, nhac in (("", False), ("Không đủ hạn mức", True)):
            self.d.refused, self.d.owed = False, [dict(ma="A", trang_thai="DA_GUI", chua_doc=True, ngo=ngo)]
            self.assertEqual(self.d.check("finish", "{}") is not None, nhac)

    async def test_tinh_man_hinh_khong_hen_tep(self):
        for blocks, nhac in ((None, False), (lambda text: None, True)):
            last = desk.decide_mod._Run(ok=True, told={})
            until = time.monotonic() + 100
            with patch.object(desk.decide_mod, "_commit", AsyncMock(return_value=desk.decide_mod.Verdict("Đã chốt."))):
                text, _ = await desk.decide_mod._execute(None, None, dict(name="chot", arguments=json.dumps(dict(viec_con_lai=["ghi chi.csv"]))), last,
                                                         "Nhập phiếu rồi ghi /app/output/chi.csv", until, until, None, None, blocks=blocks)
            self.assertEqual("chưa sinh tệp này" in text, nhac)

    async def test_finish_khong_can_nhac(self):
        self.assertIsNone(self.d.check("finish", "{}"))
        self.d.done, self.d.todo = True, ["Nộp tệp"]
        self.d.deadline = time.monotonic() + 4
        self.assertIsNone(self.d.check("finish", "{}"))

    async def doc(self, urls, rows):
        self.d.web._data = AsyncMock(return_value=rows)
        with patch.object(docs, "read", return_value=docs.Reading("Phần A", True, "a.txt")) as read:
            out = await self.d.execute("doc_tai_lieu", dict(paths=urls))
        self.assertEqual(read.await_args.args[2], ["a.pdf"])
        return out

    async def test_tai_thieu(self):
        a, b = "https://example.invalid/a.pdf", "https://example.invalid/b.pdf"
        out = await self.doc([a, b], [dict(url=a, tep="a.pdf"), dict(url=b, loi="HTTP 503")])
        self.assertTrue(out.ok)
        self.assertIn("Phần A", out.text)
        self.assertIn("a.txt", self.d.texts)
        self.assertIn("b.pdf", out.text)
        self.assertIn("503", out.text)
        self.assertIn("503", self.d.gaps[b])
        self.assertIn(a, self.d.known)
        self.assertNotIn(b, self.d.known)
        await self.doc([b], [dict(url=b, tep="a.pdf")])
        self.assertNotIn(b, self.d.gaps)

    async def test_tai_trung_va_html(self):
        a, h = "https://example.invalid/a.pdf", "https://example.invalid/index"
        out = await self.doc([a, a, h], [dict(url=a, tep="a.pdf"), dict(url=h, tep_html="index.html")])
        self.assertFalse(self.d.gaps)
        self.assertEqual(out.text, "Phần A")
        self.assertNotIn(h, self.d.known)

    async def test_loi_chung_ca_lo_chi_bao_mot_lan(self):
        urls = [f"https://example.invalid/{i}" for i in range(60)]
        error = "TimeoutError " + "x" * 300
        self.d.web._data = AsyncMock(return_value=error)
        out = await self.d.execute("doc_tai_lieu", dict(paths=urls))
        self.assertFalse(out.ok)
        self.assertEqual(out.text.count("TimeoutError"), 1)
        self.assertEqual(set(self.d.gaps), set(urls))

    def gom(self, data, *trang):
        path = Path(self.enterContext(TemporaryDirectory())) / "ds.json"
        lib = dict(__file__=str(path.parent / "lib/web.py"), __name__="web")
        exec(web._LIB, lib)
        lib["config"] = lambda: {"goc": ["https://example.invalid"]}
        text = lib["bo_json"](path, "", [dict(url="/ds", json=data), *trang], [])
        saved = json.loads(path.read_text())
        self.assertEqual("kem_theo" in text, "kem_theo" in saved)
        return saved

    def test_json_trang_loi_va_trang_khac_dang(self):
        # Trang lỗi và trang đầu chưa có mảng vẫn được gán đường khóa của trang khác cùng danh sách.
        khoa = ("ds", "dong")
        got = self.gom(dict(items=[{"id": 1}]), dict(url="/b", khoa=khoa, loi="HTTP 500"), dict(url="/c", khoa=khoa, json=dict(ngay="1")),
                       dict(url="/d", khoa=khoa, json=dict(ds=dict(dong=[{"id": 2}]))))
        self.assertEqual(got["ban_ghi"], [{"id": 1}, {"id": 2}])
        self.assertEqual(got["kem_theo"], [dict(url="/c", ngay="1")])

    def test_json_nhieu_danh_sach(self):
        """Kho chỉ nằm trong địa chỉ: vẫn phải biết bản ghi nào của kho nào."""
        got = self.gom(dict(data=dict(items=[1, 2])), dict(url="/ds?page=2", goc="/ds", json=dict(data=dict(items=[3]))),
                       dict(url="/hcm", json=dict(data=dict(items=[4]))))
        self.assertEqual(got["nguon"], [dict(url="/ds", ban_ghi_tu=0, ban_ghi_den=2), dict(url="/hcm", ban_ghi_tu=3, ban_ghi_den=3)])
        self.assertNotIn("nguon", self.gom(dict(items=[1])))
        trong = self.gom(dict(data=dict(items=[])), dict(url="/hcm", json=dict(data=dict(items=[4]))))
        self.assertEqual(trong["nguon"], [dict(url="/hcm", ban_ghi_tu=0, ban_ghi_den=0)])

    def test_json_truong_ngan(self):
        fields = dict(don_vi="nghìn đồng", duoc_gui=False, muc=0)
        got = self.gom(dict(items=[{"id": 1}], **fields))
        self.assertEqual(got["ban_ghi"], [{"id": 1}])
        self.assertEqual(got.get("kem_theo"), [dict(url="/ds", **fields)])
        for meta in (dict(page=1, **fields), dict(page=1, tong_cong=780000, limit=900000)):  # có trường lạ hay không cũng giữ nguyên phần đi kèm
            self.assertEqual(self.gom(dict(data=dict(items=[1], meta=meta)))["kem_theo"], [dict(url="/ds", data=dict(meta=meta))])

    def test_json_chi_phan_trang(self):
        self.assertNotIn("kem_theo", self.gom(dict(items=[1], page=1, total_pages=1, per_page=20, total=1, next=None)))

    def test_json_phan_trang_co_dang_chuoi(self):
        self.assertEqual(self.gom(dict(items=[1], total="1", limit=20, has_more="false")), self.gom(dict(items=[1])))

    def test_json_so_di_cung_du_lieu(self):
        for extra in (dict(bang=[{"id": 2}]), dict(ghi_chu="x" * 41), dict(don_vi="kg")):
            fields = dict(total=215, limit=300, **extra)
            got = self.gom(dict(items=[{"id": 1}], **fields))
            self.assertEqual(got.get("kem_theo"), [dict(url="/ds", **fields)])
        got = self.gom(dict(data=dict(items=[1], meta=dict(total=215, limit=300)), bang={"a": 1}))
        self.assertEqual(got["kem_theo"], [dict(url="/ds", data=dict(meta=dict(total=215, limit=300)), bang={"a": 1})])

    def kiem_nut(self, html, **job):
        lib = dict(__file__=__file__, __name__="web")
        exec(web._LIB, lib)
        lib["config"] = lambda: {"goc": ["https://example.invalid"]}
        lib["request"] = lambda url, **kw: dict(lib["page"](html), url=url)
        return lib["chuan_bi"](dict(ma="a", trang="/", **job))[1]

    def test_pha_hoa(self):
        html = '<form method=post><button>Lưu</button></form><form method=post>Đồng ý<button value="cancel">Hủy</button></form>'
        self.assertTrue(self.kiem_nut(html))
        self.assertFalse(self.kiem_nut(html, nut="Hủy"))
        self.assertTrue(self.kiem_nut(html, nut="Đồng ý"))
        self.assertTrue(self.kiem_nut(html, nut="cancel"))
        self.assertFalse(self.kiem_nut(html.split("</form>")[1]+"</form>", nut="cancel"))
        self.assertFalse(self.kiem_nut(html.replace("<button>Lưu</button>", "<input type=submit value=Lưu>"), nut="Lưu"))

    def test_nut_bi_khoa(self):
        for nut in ("", "<button disabled>Lưu</button>"):
            self.assertTrue(self.kiem_nut(f"<form method=post>{nut}</form>", nut="Lưu"))
        self.assertFalse(self.kiem_nut('<form method=post><button type=button onclick="this.form.submit()">Lưu</button></form>', nut="Lưu"))

    def test_phieu_vua_bi_duyet_mat(self):
        phieu = lambda ma, khoa="": f'<form method=post action="/duyet"><input name=ma value={ma} readonly><button {khoa}>Duyệt</button></form>'
        self.assertFalse(self.kiem_nut(phieu("P17"), action="/duyet", nut="Duyệt"))
        for cu in (phieu("P17", "disabled"), phieu("P17", "disabled").replace(">Duyệt<", ">Đã duyệt<")):
            self.assertTrue(self.kiem_nut(cu + phieu("P18"), action="/duyet", nut="Duyệt"))
        self.assertFalse(self.kiem_nut(phieu("P17") + phieu("P18"), action="/duyet", nut="Duyệt", truong=dict(ma="P18")))

    def test_nut_mo_khi_dien_du(self):
        self.assertFalse(self.kiem_nut('<form method=post><input name=nv required><button disabled>Đăng ký</button></form>', nut="Đăng ký", truong=dict(nv="NV07")))

    def test_json_so_phieu(self):
        for k in ("number", "count", "limit", "total", "offset", "next", "cursor"):
            got = self.gom(dict(data={k: "001283", "items": [1]}))
            self.assertEqual(got.get("kem_theo"), [dict(url="/ds", data={k: "001283"})])

    async def test_bo_sung_tep(self):
        self.d.done = self.d.settled = True
        self.d.last.saved = [desk.decide_mod.STAGE + "/app/output/a.csv"]
        for name, blocked in (("a.csv", True), ("b.csv", False)):
            self.assertEqual(bool(self.d.check("write_file", json.dumps(dict(path="/app/output/x/../"+name)))), blocked)
            self.assertEqual(bool(self.d.check("run", json.dumps(dict(command="echo x > output/"+name)))), blocked)
        self.assertIn("bổ sung", (await self.d.execute("quyet", {})).text)
        self.d.owed = [dict(ma="B", trang_thai="TU_CHOI")]  # tệp đã chốt còn nêu việc bị từ chối: sát giờ thì phải sửa tay được
        self.assertIsNone(self.d.check("write_file", json.dumps(dict(path="/app/output/a.csv"))))
        self.d.owed = []
        self.d.deadline += 100
        self.assertEqual(self.d.check("write_file", json.dumps(dict(path="/app/output/b.csv"))), desk.TOO_EARLY)
