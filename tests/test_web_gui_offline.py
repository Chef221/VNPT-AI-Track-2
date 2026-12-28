"""Phần gửi của thư viện web trên các ứng dụng nhỏ chạy thật ở loopback: không gửi nhầm đối tượng, không gửi thiếu, không coi từ chối là xong."""
import json
import unittest
from urllib.parse import parse_qs

from tests.test_t2_offline import Clock
from tests.web_gia import WebCase, web


def form(inner, action="/luu", button="<button>Lưu</button>"):
    return f"<form method=post action='{action}'>{inner}{button}</form>"


class Sending(WebCase):
    def test_gioi_han_doc_lai(self):
        ns = dict(__file__=str(self.root / "lib/web.py"), __name__="web")
        exec(web._LIB, ns)
        clock, calls = Clock(), []

        def request(url, method="GET", *args, **kwargs):
            calls.append(method)
            clock.offset += 5 if method == "GET" else 1
            return dict(url=url, ma=200, json=dict(id=123, success=True))

        ns.update(config=lambda: {"goc": ["http://app"]}, time=clock, request=request)
        for start in (0, 30):
            calls.clear()
            jobs = [dict(ma=str(i), method="POST", url="/save", json=dict(i=i)) for i in range(start, start + 30)]
            rows = ns["gui"](jobs)
            self.assertEqual((calls.count("POST"), calls.count("GET")), (30, 3))
            self.assertTrue(all(r["trang_thai"] == "DA_GUI" for r in rows))

    def check(self, trang="/", **job):
        return self.w.thu([dict(dict(ma="a", trang=trang), **job)])[0]

    def posts(self):
        return [(path, body.decode()) for method, path, _, body in self.http.seen if method != "GET"]

    def states(self, jobs, **more):
        return [r["trang_thai"] for r in self.w.gui(jobs, **more)]

    # ---- đối chiếu biểu mẫu ----

    def test_lua_chon_chua_chon(self):
        """'-- Chọn --' đang được chọn mà bị khóa: trình duyệt không gửi gì, harness không được tự lấy lựa chọn đầu tiên."""
        self.lib({"/": form("<select name=kho required><option disabled selected>-- Chọn --<option value=K1>Kho 1<option value=K2>Kho 2</select>")})
        got = self.check(truong={})
        self.assertFalse(got["ok"])
        self.assertIn("K2", got["loi"][0])
        self.assertEqual(json.loads(self.check(truong=dict(kho="Kho 2"))["than"]), {"kho": "K2"})

    def test_gia_tri_tu_python(self):
        """Số thực tròn, đúng sai, danh sách từ chương trình tính phải thành chữ mà biểu mẫu hiểu."""
        self.lib({"/": form("<input name=tien><input type=checkbox name=gap value=1><input type=hidden name=an value=0><input type=checkbox name=an value=1 checked>"
                            "<select name=ma multiple><option>A<option>B</select><input name=ngay maxlength=''>")})
        go = lambda **t: json.loads(self.check(truong=t)["than"])
        self.assertEqual((go(tien=1200000.0)["tien"], go(gap=True)["gap"], go(an=False)["an"], go(an="0")["an"]), ("1200000", "1", "0", "0"))
        self.assertNotIn("gap", go(gap=False))
        self.assertEqual(go(ma=("A", "B"))["ma"], ["A", "B"])

    def test_dong_them_va_truong_do_javascript(self):
        self.lib({"/": form("<input name='dong[0][ma]'><input name='tag[]'><select name=kho><option value=''>--</select><input type=hidden name=khach_id value=KH-001>")})
        got = json.loads(self.check(truong={"dong[0][ma]": "A", "dong[1][ma]": "B", "tag[]": ["x", "y"]})["than"])
        self.assertEqual((got["dong[1][ma]"], got["tag[]"]), ("B", ["x", "y"]))
        self.assertIn("truong_dong", self.check(truong=dict(la="1"))["loi"][0])
        self.assertIn("truong_dong", self.check(truong=dict(kho="K9"))["loi"][0])
        self.assertIn("truong_dong", self.check(truong=dict(khach_id="KH-002"))["loi"][0])
        self.assertTrue(self.check(truong=dict(la="1", kho="K9", khach_id="KH-002"), truong_dong=["la", "kho", "khach_id"])["ok"])

    def test_nhieu_bieu_mau_mot_dich(self):
        """Biểu mẫu ở từng dòng phân biệt bằng trường ẩn hay ô chỉ đọc. Cùng đích mà khác tập trường thì theo tập trường."""
        self.lib({"/": "".join(form(f"<input name=ma value={m} readonly><input name=gia>") for m in "AB") + form("<input name=tt>")})
        self.assertEqual(json.loads(self.check(action="/luu", truong=dict(ma="B", gia="5"))["than"]), {"ma": "B", "gia": "5"})
        self.assertEqual(json.loads(self.check(action="/luu", truong=dict(tt="x"))["than"]), {"tt": "x"})
        self.assertFalse(self.check(action="/luu", truong=dict(gia="5"))["ok"])

    def test_nhieu_nut(self):
        self.lib({"/": form("<input name=x>", button="<button name=op value=nhap>Lưu nháp</button><button name=op value=gui>Gửi duyệt</button>")})
        self.assertIn("Gửi duyệt", self.check(truong=dict(x="1"))["loi"][0])
        self.assertIn("Gửi duyệt", self.check(truong=dict(x="1"), nut="Nộp")["loi"][0])
        for more in (dict(nut="gửi duyệt"), dict(truong=dict(x="1", op="gui"))):
            self.assertEqual(json.loads(self.check(**dict(dict(truong=dict(x="1")), **more))["than"])["op"], "gui")

    def test_khoa_viec(self):
        """Khóa lạ thì báo ngay thay vì gửi thiếu. Tệp nhận một hay nhiều đường dẫn. Header riêng được gửi kèm."""
        self.lib({"/": form("<input type=file name=f multiple>"), "/luu": "<p>Đã nhận</p>", "/api": {"ok": True}})
        self.assertIn("du_lieu", self.check(du_lieu={"x": 1})["loi"][0])
        for name in "ab":
            (self.root / f"{name}.pdf").write_text(name)
        self.assertEqual(self.states([dict(ma="1", trang="/", tep=dict(f=[str(self.root / "a.pdf"), str(self.root / "b.pdf")])),
                                      dict(ma="2", method="DELETE", url="/api", headers={"X-Ly-Do": "sai", "Host": "la"})]), ["DA_GUI"] * 2)
        first, last = [x for x in self.http.seen if x[0] != "GET"]
        self.assertEqual((first[3].count(b"Content-Type: application/pdf"), last[0], last[2].get("X-Ly-Do"), last[3]), (2, "DELETE", "sai", b""))
        self.assertNotEqual(last[2]["Host"], "la")

    # ---- không gửi trùng, không gửi nhầm ----

    def test_hai_lan_giong_het(self):
        self.lib({"/api": {"ok": True}})
        job = dict(url="/api", json={"v": 1})
        rows = self.w.thu([dict(job, ma="1"), dict(job, ma="2")])
        self.assertEqual([r["ok"] for r in rows], [True, False])
        self.assertIn("lap_lai", rows[1]["loi"][0])
        two = [dict(job, ma="1", lap_lai=True), dict(job, ma="2", lap_lai=True)]
        self.assertEqual((self.states(two), self.states(two), len(self.posts())), (["DA_GUI"] * 2, ["TRUNG"] * 2, 2))

    def test_hang_cho_doi_doi_tuong(self):
        """Trang duyệt kiểu hàng chờ: cùng địa chỉ, mỗi lần mở là phiếu kế tiếp. Lời khai giống nhau mà phiếu khác nhau là hai việc."""
        queue = ["P1", "P2"]
        def app(path, q, h):
            if h.command == "POST":
                queue.pop(0)
                return "<p>Đã duyệt</p>"
            return form(f"<input type=hidden name=phieu_id value={queue[0]}>") if queue else "<p>Hết</p>"
        self.lib(app)
        job = lambda ma: dict(ma=ma, trang="/", action="/luu", truong={})
        for ma in ("duyet P1", "duyet P2"):
            self.assertTrue(self.w.thu([job(ma)])[0]["ok"])
            self.assertEqual(self.states([job(ma)]), ["DA_GUI"])
        self.assertEqual([b for _, b in self.posts()], ["phieu_id=P1", "phieu_id=P2"])
        self.assertFalse(self.w.thu([job("duyet P1")])[0]["ok"])  # hết phiếu, chạy lại không được gửi nữa

    # ---- dừng và đi tiếp ----

    def refuse(self, *bad, how=None):
        def app(path, q, h):
            body = json.loads(self.http.seen[-1][3] or b"{}")
            return (how or {"ok": False, "message": "sai"}) if body.get("v") in bad else {"ok": True}
        self.lib(app)

    def test_bi_tu_choi_thi_viec_cung_kieu_van_gui(self):
        self.refuse(2)
        jobs = [dict(ma=str(v), url="/api/sua", json={"v": v}) for v in (1, 2, 3)] + [dict(ma="chot", url="/api/chot-so", json={"v": 9})]
        rows = self.w.gui(jobs)
        self.assertEqual([r["trang_thai"] for r in rows], ["DA_GUI", "TU_CHOI", "DA_GUI", "CHUA_GUI"])
        self.assertIn("2 bị từ chối", rows[-1]["loi"])  # chốt sổ có thể dựa vào việc chưa thành
        self.refuse(1, 2, 3, 4)
        self.assertEqual(self.states([dict(ma=str(v), url="/b", json={"v": v}) for v in range(1, 6)]), ["TU_CHOI"] * 3 + ["CHUA_GUI"] * 2)

    def test_phien_hong_thi_dung_ngay(self):
        login = "<title>Đăng nhập</title><form method=post><input name=u><input type=password name=p><button>Đăng nhập</button></form>"
        jobs = [dict(ma=str(v), url="/api", json={"v": v}) for v in (1, 2)]
        for how, state in ((login, "TU_CHOI"), (("Hết phiên", 401), "HONG"), (("Hỏng", 500), "KHONG_RO")):
            self.refuse(1, how=how)
            self.w.SO.unlink(missing_ok=True)
            self.assertEqual(self.states(jobs), [state, "CHUA_GUI"])

    def test_cho_doc_cau_tra_loi(self):
        """Câu trả lời đáng ngờ: việc khác kiểu chờ người đọc xem. Người đọc xác nhận vô hại thì gửi nốt."""
        self.refuse(1, how="<p>Vui lòng giữ biên nhận số 15</p>")
        jobs = [dict(ma="1", url="/api/sua", json={"v": 1}), dict(ma="chot", url="/api/chot-so", json={"v": 9})]
        rows = self.w.gui(jobs)
        self.assertEqual(([r["trang_thai"] for r in rows], rows[1]["loi"]), (["DA_GUI", "CHUA_GUI"], self.w.CHO_DOC))
        self.assertTrue(rows[1]["url"].endswith("/api/chot-so"))
        self.assertEqual(self.states(jobs, tin=[self.w.gon(rows[0]["ngo"])]), ["TRUNG", "DA_GUI"])

    def test_xac_nhan_can_nguoi_xem(self):
        """Trang trả về là bước xác nhận mang đủ dữ liệu vừa gửi nhưng harness không tự bấm: đánh dấu để không bị coi là xong."""
        confirm = "<p>Kiểm tra lại</p>" + form("<input type=hidden name=ma value=P1>", action="/buoc-hai", button="<button>Hoàn tất</button>")
        self.lib(lambda path, q, h: confirm if h.command == "POST" else form("<input name=ma>"))
        row, = self.w.gui([dict(ma="a", trang="/", truong=dict(ma="P1"))])
        self.assertEqual((row["trang_thai"], row["cung"], "Hoàn tất" in row["ngo"]), ("DA_GUI", 1, True))

    def test_loi_nam_trong_json(self):
        self.lib({})
        for data in (dict(status="error", message="Hết hạn mức"), dict(data=dict(success=False)), dict(success="false"), dict(error="x")):
            self.assertTrue(self.w.tu_choi(data), data)
        for data in (dict(ok=True, error=None), dict(ok=True, warnings=["a"]), dict(id=1, errors=[]), dict(status="success"), [1], dict(ok=True, item=dict(valid=False))):
            self.assertEqual(self.w.tu_choi(data), "", data)
        self.assertEqual(self.w.tu_choi(dict(status="error"), "ghi nhận trạng thái error"), "")  # chính việc vừa gửi đặt trạng thái đó

    # ---- POST chỉ để đọc ----

    def test_hoi(self):
        def app(path, q, h):
            body = self.http.seen[-1][3].decode()
            if path == "/login":
                if h.command == "GET":
                    return form("<input type=hidden name=csrf value=k1><input name=user><input type=password name=pass>", action="/login", button="<button>Vào</button>")
                ok = parse_qs(body) == {"csrf": ["k1"], "user": ["an"], "pass": ["thu"]}
                return "<p>Xin chào An</p>" if ok else "<p>Sai</p>", 200, "text/html", ("Set-Cookie", "sid=moi-dang-nhap")
            return {"rows": json.loads(body)["q"], "phien": h.headers.get("Cookie")}
        self.lib(app)
        self.assertIn("Xin chào", self.w.hoi("/login", user="an", **{"pass": "thu"})["chu"])
        self.assertEqual(self.w.hoi("/api/search", dict(q="don"))["json"], {"rows": "don", "phien": "sid=moi-dang-nhap"})
        for bad in (("/api/duyet", dict(id=1)), ("/graphql", dict(query="mutation { duyet }"))):
            with self.assertRaises(ValueError):
                self.w.hoi(*bad)

    def test_ledger_distinct_headers_and_numeric_or_readonly_queue(self):
        """Hai lệnh khác headers không trùng khóa; hàng chờ dùng hidden số thuần (pk) hoặc readonly không bị TRUNG oan."""
        self.lib({"/api": {"ok": True}})
        jobs = [
            dict(ma="t1", url="/api", json={"v": 1}, headers={"X-Tenant": "A"}),
            dict(ma="t2", url="/api", json={"v": 1}, headers={"X-Tenant": "B"}),
        ]
        self.assertEqual(self.states(jobs), ["DA_GUI", "DA_GUI"])
        self.assertEqual(self.states(jobs), ["TRUNG", "TRUNG"])

        for field_html in (
            lambda v: f"<input type=hidden name=pk value={v}><input name=ok value=1>",
            lambda v: f"<input name=pk readonly value={v}><input name=ok value=1>",
        ):
            queue = ["41", "42"]

            def app(path, q, h):
                if h.command == "POST":
                    queue.pop(0)
                    return "<p>Đã xử lý</p>"
                return form(field_html(queue[0])) if queue else "<p>Hết</p>"

            self.lib(app)
            self.w.SO.unlink(missing_ok=True)
            for ma in ("q1", "q2"):
                self.assertEqual(self.states([dict(ma=ma, trang="/", action="/luu", truong={"ok": "1"})]), ["DA_GUI"])
            self.assertEqual(len(self.posts()), 2)

    def test_nested_partial_batch_rejection_and_empty_action_urldefrag(self):
        """dang_ngo bắt lỗi lô lồng nhiều tầng (data.results); prepare_form khớp action='' trên URL có query và #fragment."""
        self.lib({"/items": form("<input name=x value=1>", action="")})
        nested = dict(json={"data": {"results": [{"id": 1, "ok": True}, {"id": 2, "ok": False, "status": "skipped"}]}})
        self.assertTrue(self.w.dang_ngo(nested, ""))
        self.assertTrue(self.check(trang="/items?tab=open", action="/items", truong={"x": "2"})["ok"])
        self.assertTrue(self.check(trang="/items?tab=open", action="/items#sec", truong={"x": "2"})["ok"])


if __name__ == "__main__":
    unittest.main()
