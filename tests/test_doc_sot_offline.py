import json
import tempfile
from email.message import EmailMessage
from pathlib import Path
import unittest
from types import SimpleNamespace

from t2_harness import gather, web
from tests import mau_tep


gom = SimpleNamespace()
exec(gather._GATHER.partition("\njob = json.load(")[0], vars(gom))


class CsvKhongTieuDe(unittest.TestCase):
    def test_khong_tieu_de(self):
        for ma in ("NV{0:04}", "NV{0:04};PB{1}", "{0:04};Kế toán", "Trần Thị {0:c};Kế toán", "{0:c}{0:c}"):
            with self.subTest(ma):
                rows = [ma.format(i + 65, i % 5) + ";" + ("Hà Nội", "Huế")[i % 2 if ";" in ma else 0] + ";Đang làm" for i in range(250)]
                text = gom.table("\n".join(rows), "")
                self.assertIn("250 bản ghi", text)
                self.assertIn('bản ghi 1: {"(cột 1)": "' + rows[0].split(";")[0], text)

    def test_co_tieu_de(self):
        for head in ("Mã;Phòng;Trạng thái", "Quý 1;Quý 2;Quý 3", "T1;T2;T3",
                     "KV01;KV02", "Báo cáo;;\nMã;Phòng;Trạng thái", "Họ tên;Phòng;Trạng thái"):
            with self.subTest(head):
                names = head.splitlines()[-1].split(";")
                rows = [";".join(([f"NV{i:04}" if "Họ tên" not in head else "An", "Kế toán", "Đang làm"])[:len(names)]) for i in range(20)]
                text = gom.table("\n".join([head, *rows]), "")
                self.assertIn("20 bản ghi", text)
                self.assertIn('bản ghi 1: {"' + names[0] + '":', text)

    def test_chi_co_so(self):
        text = gom.table("2025;2026\n" + "10;20\n" * 20, "")
        self.assertIn("21 bản ghi", text)
        self.assertIn('bản ghi 1: {"(cột 1)": "2025", "(cột 2)": "2026"}', text)

    def test_ten_cot_gap_lai_ben_duoi(self):
        danh_dau = [f"NV{i};{'Nam;' if i % 2 else ';Nữ'};Tổ {i % 3}" for i in range(20)]  # ô đánh dấu ghi chính tên cột
        self.assertIn('bản ghi 1: {"Mã": "NV0"', gom.table("\n".join(["Mã;Nam;Nữ;Tổ", *danh_dau]), ""))
        trang = ["Mã;Tỉnh", *(f"NV{i};{('Huế', 'Vinh')[i % 2]}" for i in range(20))]  # tiêu đề in lại ở mỗi trang
        self.assertIn('bản ghi 1: {"Mã": "NV0"', gom.table("\n".join(trang * 3), ""))


class BangTenTheoTrang(unittest.TestCase):
    def doc(self, *pages):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib").mkdir()
            (root / "lib/web.json").write_text('{"goc": []}')
            w = SimpleNamespace(__name__="web", __file__=str(root / "lib/web.py"))
            exec(web._LIB, vars(w))
            path = root / "bo.json"
            lists = [dict(url=f"{src}?page={i}", goc=src, json=dict(items=[i], **extra))
                     for i, (src, extra) in enumerate(pages, 1)]
            w.bo_json(path, "", lists, [])
            return json.loads(path.read_text())

    def test_bang_ten_va_tong_hop(self):
        for a, b in ((dict(included=[dict(id=1, ten="An")]), dict(included=[dict(id=2, ten="Bình")])),
                     (dict(data=dict(nhom=[1])), dict(data=dict(nhom=[2]))),
                     (dict(tong_hop=dict(tien=5)), dict(tong_hop=dict(tien=8)))):
            with self.subTest(a):
                got = self.doc(("/a", a), ("/a", b), ("/a", a))
                self.assertEqual(got["kem_theo"], [dict(url="/a?page=1", **a), dict(url="/a?page=2", **b)])
                self.assertEqual(got["ban_ghi"], [1, 2, 3])

    def test_phan_trang(self):
        self.assertNotIn("kem_theo", self.doc(("/a", dict(total=2, page=1)), ("/a", dict(total=2, page=2))))
        pages = [("/a", dict(rule="x" * 500, quy_dinh=["y" * 500], page=i, tao_luc=f"09:{i}", previous=f"?page={i-1}", nextCursor=str(i), meta=dict(offset=i),
                             _links=dict(self=dict(href=f"?page={i}")), links=dict(self=f"?page={i}", next=f"?page={i+1}" if i < 200 else None)))
                 for i in range(1, 201)]
        self.assertEqual(self.doc(*pages)["kem_theo"], [dict(url="/a?page=1", **pages[0][1])])

    def test_hai_nguon(self):
        got = self.doc(("/a", dict(rule="A")), ("/b", dict(rule="A")))
        self.assertEqual(got["kem_theo"], [dict(url="/a?page=1", rule="A"), dict(url="/b?page=2", rule="A")])
        self.assertEqual([x["url"] for x in got["nguon"]], ["/a?page=1", "/b?page=2"])


class DongBangWordDaXoa(unittest.TestCase):
    def doc(self, pr="", text="<w:r><w:t>Bình</w:t></w:r>"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bang.docx"
            mau_tep.docx(path, f"<w:tbl><w:tr><w:trPr>{pr}</w:trPr><w:tc><w:p>{text}</w:p></w:tc>"
                               "<w:tc><w:p><w:r><w:t>300000</w:t></w:r></w:p></w:tc></w:tr></w:tbl>")
            return gom.words(path)

    def test_ca_dong(self):
        for tag, label in (("del", "ĐÃ XÓA"), ("ins", "THÊM")):
            with self.subTest(tag):
                pr = f"<w:{tag}/>"
                expected = f"[{label}: Bình | 300000]"
                self.assertEqual(self.doc(pr), expected)
                self.assertEqual(self.doc(pr, f"<w:{tag}><w:r><w:t>Bình</w:t></w:r></w:{tag}>"), expected)

    def test_chi_sua_chu(self):
        self.assertEqual(self.doc(), "Bình | 300000")
        self.assertEqual(self.doc("<w:trPrChange><w:trPr><w:del/></w:trPr></w:trPrChange>"), "Bình | 300000")
        self.assertEqual(self.doc(text="<w:r><w:t>Bình</w:t></w:r><w:del><w:r><w:delText>An</w:delText></w:r></w:del>"),
                         "Bình[ĐÃ XÓA: An] | 300000")


class ThuDinhKem(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(setattr, gom, "TMP", gom.TMP)
        gom.TMP = tmp.name

    def thu(self, name, text, subtype="plain"):
        m = EmailMessage()
        m["From"], m["Subject"] = name + "@vp.test", "Thư của " + name
        m.set_content(text, subtype=subtype)
        return m

    def test_thu_long(self):
        m = self.thu("A", "Không duyệt.")
        child = self.thu("B", "Thanh toán ngay.")
        child.add_attachment(self.thu("C", "Bản gốc"))
        m.add_attachment(child, filename="don.eml")
        m.add_attachment(self.thu("D", "Bản sao"), filename="don.eml")
        path = self.root / "ngoai.eml"
        path.write_bytes(bytes(m))
        row = gom.record(path)
        self.assertEqual(row["nội dung"], "Không duyệt.")
        a, b = map(Path, row["đính kèm"])
        self.assertNotEqual(a, b)
        self.assertEqual(a.name, "don.eml")
        self.assertIn(b"B@vp.test", a.read_bytes())
        self.assertIn(b"D@vp.test", b.read_bytes())
        self.assertEqual(len(list(self.root.rglob("*.eml"))), 4)
        for ext in ("eml", "mbox"):
            with self.subTest(ext):
                path = self.root / ("thu." + ext)
                path.write_bytes((b"From A Mon Jan  5 10:00:00 2026\n" if ext == "mbox" else b"") + bytes(m))
                text, = gom.variants(str(path))
                self.assertIn("thư đính kèm", text.lower())
                for name, body in zip("BCD", ("Thanh toán ngay.", "Bản gốc", "Bản sao")):
                    self.assertIn(name + "@vp.test", text)
                    self.assertIn("Thư của " + name, text)
                    self.assertIn(body, text)

    def test_thu_thuong(self):
        m = self.thu("A", "Trả lời\n> Trích dẫn")
        m.add_alternative("<p>HTML</p>", subtype="html")
        expected = {"từ": "A@vp.test", "tiêu đề": "Thư của A", "nội dung": "Trả lời\n> Trích dẫn"}
        self.assertEqual(gom.message(m), expected)
        m.add_attachment(b"abc", maintype="text", subtype="csv", filename="bang.csv")
        row = gom.message(m)
        path, = row.pop("đính kèm")
        self.assertEqual(Path(path).read_bytes(), b"abc")
        self.assertEqual(row, expected)
        self.assertEqual(gom.message(self.thu("A", "<p>HTML</p>", "html")), expected | {"nội dung": "HTML"})


class OChonBiKhoa(unittest.TestCase):
    def setUp(self):
        self.w = SimpleNamespace(__name__="web", __file__=__file__)
        exec(web._LIB, vars(self.w))

    def doc(self, options, attrs=""):
        p = self.w.page(f"<form><table><tr><th>Mã<th>Kho</tr><tr><td>7<td><select name=k {attrs}>"
                        f"{options}</select></tr></table></form>")
        return p["bang"][0]["dong"][0]["Kho"], p["form"][0]["truong"][0]["gia_tri"]

    def test_mac_dinh(self):
        for disabled in ("<option disabled>Chọn kho", "<optgroup disabled><option>Chọn kho</optgroup>"):
            with self.subTest(disabled):
                self.assertEqual(self.doc(disabled + "<option value=N>Nam<option>Bắc"), ("Nam", "N"))
                self.assertEqual(self.doc(disabled), ("", None))
        self.assertEqual(self.doc("<option>Nam<option>Bắc", "size=2"), ("", None))

    def test_chon_ro_va_nhieu_muc(self):
        self.assertEqual(self.doc("<option value=N>Nam<option>Bắc"), ("Nam", "N"))
        self.assertEqual(self.doc("<option disabled selected>Chọn kho<option>Nam"), ("Chọn kho", None))
        self.assertEqual(self.doc("<option>Nam<option selected>Bắc", "size=3"), ("Bắc", "Bắc"))
        self.assertEqual(self.doc("<option>Nam<option>Bắc", "multiple"), ("", []))
        self.assertEqual(self.doc("<option selected>Nam<option selected>Bắc", "multiple"), ("Nam, Bắc", ["Nam", "Bắc"]))
