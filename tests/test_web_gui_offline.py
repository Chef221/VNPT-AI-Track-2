"""Phần gửi của thư viện web trên các ứng dụng nhỏ chạy thật ở loopback: không gửi nhầm đối tượng, không gửi thiếu, không coi từ chối là xong."""
import json
import unittest
from urllib.parse import parse_qs

from tests.test_t2_offline import Clock
from tests.web_gia import WebCase, web


def form(inner, action="/luu", button="<button>Lưu</button>"):
    return f"<form method=post action='{action}'>{inner}{button}</form>"


class Sending(WebCase):
    def test_nhom_khoa_khong_gui(self):
        """Trình duyệt không gửi ô trong fieldset bị khóa hay trong template. Việc nêu đích danh thì JavaScript đã mở nhóm đó."""
        w = self.trang_luu(form("<input name=ten><fieldset disabled><legend><input name=ly value=L></legend><input name=thuong value=0 required><select name=kho><option>K1</select></fieldset>"
                                "<fieldset><input name=ca value=S></fieldset><template><input name='dong[]' required></template>"))
        sent = lambda **o: (lambda r: (r[0]["truong"], r[1]))(w["chuan_bi"](dict(ma="a", trang="/", truong=o)))
        self.assertEqual(sent(ten="An"), (dict(ten="An", ly="L", ca="S"), []))
        self.assertEqual(sent(ten="An", thuong="5"), (dict(ten="An", ly="L", ca="S", thuong="5", kho="K1"), []))
        self.assertEqual(sent(ten="An", **{"dong[]": "x"})[1], [])

    def test_cau_loi_dang_an_moi_hien(self):
        cau = "<p {}>Không đủ tồn kho.</p>"
        for an in ("hidden", "style='display: none'"):
            for truoc, sau, thay in ((an, "", True), (an, an, False), ("", "", False), (None, an, True)):
                trang = lambda x: form("<input name=ma>") + ("" if x is None else cau.format(x))
                w = self.trang_luu(trang(truoc))
                mo = w["request"]
                w["request"] = lambda url, method="GET", *a, **kw: mo(url) if method == "GET" else dict(w["page"](trang(sau), True), url=url, ma=200)
                so = f"P-{an}-{truoc}-{sau}"
                row = w["gui"]([dict(ma=so, trang="/", truong=dict(ma=so))])[0]
                self.assertEqual(row["trang_thai"], "DA_GUI")
                self.assertEqual("tồn kho" in row["moi"], thay, (truoc, sau))

    def test_lo_boc_mot_lop(self):
        """Phản hồi báo thành công nhưng trong lô có dòng lỗi: việc khác kiểu như chốt sổ phải chờ."""
        w = self.trang_luu("")
        dong = [dict(ma="P17", ok=True), dict(ma="P18", ok=False)]
        ngo = lambda data: w["dang_ngo"](dict(json=data), "")
        for data in (dict(results=dong), dict(data=dict(results=dong)), dict(ket_qua=dict(items=dong)), dict(data=dict(errors=["P18"])), dict(data=dong)):
            self.assertTrue(ngo(dict(success=True, **data)), data)
        for data in (dict(data=dict(results=dong[:1])), dict(data=dict(errors=[])), dict(data=dict(id=5, tags=["a"])), dict(lich_su=dict(items=dong))):
            self.assertFalse(ngo(dict(success=True, **data)), data)

    def trang_luu(self, html):
        ns = dict(__file__=str(self.root / "lib/web.py"), __name__="web")
        exec(web._LIB, ns)
        page = dict(ns["page"](html, True), url="http://app/don/17", ma=200)
        ns.update(config=lambda: {"goc": ["http://app"]}, trang_ve=lambda path: page if path.endswith(".html") else None,
                  request=lambda url, method="GET", *a, **kw: page if method == "GET" else dict(url=url, ma=200, chu="Đã lưu"))
        return ns

    def test_soat_danh_sach(self):
        w = self.trang_luu("".join(form(f"<input type=hidden name=id value={i}>", f"/ky/{i}") for i in (1, 2)))
        jobs = [dict(ma="B", trang="a.html", action="/ky/2", truong=dict(id="2"))]
        for row in (w["thu"](jobs)[0], w["gui"](jobs)[0]):
            self.assertTrue(row.get("ok") or row.get("trang_thai") == "DA_GUI", row)
            self.assertFalse(row.get("tu_trang"))

    def test_soat_hai_nguon(self):
        w = self.trang_luu(form("<input type=hidden name=id value=17><input name=sl>"))
        job = dict(ma="A", trang="a.html", truong=dict(sl=2))
        send = lambda **kw: w["gui"]([dict(job, **kw)])[0]["trang_thai"]
        self.assertEqual(send(), "DA_GUI")
        job["trang"] = "http://app/don/17"
        self.assertEqual(send(), "TRUNG")
        self.assertEqual(send(gui_lai="Đã kiểm tra"), "DA_GUI")
        w = self.trang_luu(form("<input type=hidden name=token value=A>"))
        self.assertEqual(send(ma="B", trang="b.html", truong={}), "DA_GUI")
        w = self.trang_luu(form("<input type=hidden name=token value=B>"))
        self.assertEqual(send(ma="C", trang="c.html", truong={}), "DA_GUI")

    def test_hai_trang_dan_ve_mot(self):
        """Chọn kho A, kho B rồi cùng về /nhap, kho do trang điền sẵn: cùng mã hàng vẫn là hai việc."""
        w = self.trang_luu(form("<input name=kho readonly value=A><input name=sku>"))
        jobs = [dict(ma=k, trang=f"http://app/kho/{k}", truong=dict(sku="SP01")) for k in "AB"]
        goc = w["request"]
        w["request"] = lambda url, method="GET", *a, **kw: (dict(w["page"](form(f"<input name=kho readonly value={url[-1]}><input name=sku>"), True), url="http://app/nhap", ma=200)
                                                            if method == "GET" else goc(url, method, *a, **kw))
        self.assertEqual([r["trang_thai"] for j in jobs for r in w["gui"]([j])], ["DA_GUI", "DA_GUI"])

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
        for data in (dict(ok=True, error=None), dict(ok=True, warnings=["a"]), dict(id=1, errors=[]), dict(ok=True, errors=[None, None]), dict(status="success"), [1], dict(ok=True, item=dict(valid=False))):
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


if __name__ == "__main__":
    unittest.main()
