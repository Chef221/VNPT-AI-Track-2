"""Đọc PDF, ảnh và gom tệp trên các tệp mẫu tự tạo: thứ gì có trong tệp thì phải thấy, thứ gì chưa đọc thì phải được báo."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path

try:
    from tests import mau_tep as mau
except ImportError:
    import mau_tep as mau
from t2_harness import docs, gather


class Nen(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t2trich_"))
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "de").mkdir()
        (self.root / "ma").mkdir()

    def ghi(self, name, data):
        path = self.root / "de" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return str(path)


@unittest.skipUnless(shutil.which("pdftotext") and shutil.which("convert"), "cần poppler và ImageMagick")
class TaiLieuTest(Nen):
    def doc(self, *paths, **request):
        script = self.root / "ma" / "doc.py"
        script.write_text(docs._REMOTE)
        done = subprocess.run([os.environ.get("PY", "python3"), script], input=json.dumps(dict(paths=list(paths), pages="") | request).encode(), capture_output=True, check=True)
        return json.loads(done.stdout.decode().split("\nT2:", 1)[1])

    def trang(self, *pages, **options):
        return self.doc(self.ghi("x.pdf", mau.pdf(list(pages), **options)))["trang"]

    def test_trang_nao_can_nhin_anh(self):
        """Dấu, chữ ký, nét gạch thì phải nhìn ảnh. Bảng thường, trang xoay, nền tiêu đề đậm thì không."""
        cheo = b"0.8 0 0 RG 2 w 50 500 m 545 740 l S\n"
        xien = b"0 0 0 RG 1 w 98 642 m 180 650 l S\n"
        gach_so = mau.bang(5) + mau.chu(100, 500, "So luong") + mau.chu(200, 500, "5") + b"0 0 0 RG 1 w 196 504 m 210 504 l S\n"
        for name, page, want in (("bảng", mau.bang(), "chu"), ("sọc", mau.bang(soc=True), "chu"), ("không kẻ", mau.bang(ke=False), "chu"),
                                 ("gạch", mau.bang(gach=(6,)), "chu+nhin"), ("ký", mau.bang(6) + mau.CHU_KY, "chu+nhin"), ("gạch chéo", mau.bang() + cheo, "chu+nhin"),
                                 ("gạch xiên", mau.bang() + xien, "chu+nhin"), ("gạch một chữ số", gach_so, "chu+nhin")):
            with self.subTest(name):
                self.assertEqual([p["loai"] for p in self.trang(page)], [want])
        self.assertEqual([p["loai"] for p in self.trang(mau.bang(), rotate=90)], ["chu"])
        self.assertEqual([p["loai"] for p in self.trang(mau.bang(gach=(6,)), rotate=90)], ["chu+nhin"])

    def test_mau_chu_va_nen(self):
        text = self.trang(mau.bang(do=(5, 9), nen=(7,)))[0]["chu"]
        self.assertIn("[chữ màu đỏ: 5 HD-005 Cong ty so 5 6,250,000 | 9 HD-009", text)
        self.assertIn("[nền vàng: 7 HD-007", text)
        self.assertNotIn("[", self.trang(mau.bang(soc=True))[0]["chu"])

    def test_bieu_trung_lap_chi_nhin_mot_lan(self):
        """Hình ở mép trang giống hệt trang trước thì thôi, nhưng trang có thêm dấu ở thân thì vẫn phải nhìn."""
        page = mau.BIEU_TRUNG + mau.bang(8)
        got = self.trang(page, page, page + b"0 0.5 0 RG 2 w 520 700 m 525 694 l 535 708 l S\n", mau.bang(6) + mau.CHU_KY, mau.bang(6) + mau.CHU_KY)
        self.assertEqual([p["loai"] for p in got], ["chu+nhin", "chu", "chu+nhin", "chu+nhin", "chu+nhin"])
        self.assertIn("giống hệt", got[1]["chu"])

    def test_ep_nhin_anh(self):
        path = self.ghi("x.pdf", mau.pdf([mau.bang(), mau.bang(5)]))
        got = self.doc(path, pages="2", force=True)["trang"]
        self.assertEqual([(p["trang"], p["loai"]) for p in got], [(2, "chu+nhin")])
        self.assertTrue(Path(got[0]["anh"]).is_file())
        self.assertIn("HD-004", got[0]["chu"])

    def test_loai_theo_noi_dung(self):
        """Nhận tài liệu theo byte đầu. Tệp hỏng vẫn được báo lỗi, tệp dữ liệu không bị nhận nhầm."""
        self.ghi("khong_duoi", mau.pdf([mau.bang()]))
        self.ghi("sai duoi [1].csv", mau.PNG_1X1)
        self.ghi("hong.png", "không phải ảnh")
        self.ghi("BMW.txt", "BM là chữ")
        self.ghi("du_lieu.csv", "a,b\n1,2")
        (self.root / "de" / "vong").symlink_to(self.root / "de")
        got = self.doc(str(self.root / "de"))
        self.assertEqual({Path(p["tep"]).name: p["loai"] for p in got["trang"]}, {"khong_duoi": "chu", "sai duoi [1].csv": "anh", "hong.png": "anh"})
        self.assertTrue(next(p for p in got["trang"] if p["tep"].endswith("hong.png"))["loi"])
        self.assertEqual({Path(p).name for p in got["bo_qua"]}, {"BMW.txt", "du_lieu.csv"})
        found = self.doc(tim=[str(self.root / "de")], bo=str(self.root / "de" / "output"))
        self.assertEqual({Path(p).name for p in found["khac"]}, {"BMW.txt", "du_lieu.csv"})
        self.assertEqual(len(found["tai_lieu"]), 3)

    def test_anh_nhieu_trang_va_ten_la(self):
        mau.anh(self.root / "de" / "quet.tiff", "TRANG MOT", "TRANG HAI", "TRANG BA")
        mau.anh(self.root / "de" / "ty le 100% [a]:1.png", "MOT")
        got = self.doc(str(self.root / "de"))["trang"]
        self.assertEqual(sorted((Path(p["tep"]).name, p["trang"], p["tong_trang"], p["loi"]) for p in got),
                         [("quet.tiff", 1, 3, None), ("quet.tiff", 2, 3, None), ("quet.tiff", 3, 3, None), ("ty le 100% [a]:1.png", 1, 1, None)])
        self.assertTrue(all(Path(p["anh"]).read_bytes()[:4] == b"\x89PNG" for p in got))

    def test_tep_dinh_kem_trong_pdf(self):
        got = self.doc(self.ghi("x.pdf", mau.pdf([mau.bang()], attach=("dieu_chinh.csv", b"ma,tien\nHD-001,5\n"))))
        self.assertEqual([Path(p).name for p in got["kem"]], ["dieu_chinh.csv"])
        self.assertIn("dieu_chinh.csv", got["trang"][0]["chu"])
        self.assertIn("HD-001,5", Path(got["kem"][0]).read_text())

    def test_chu_thich_va_o_dien(self):
        """Chú thích và ô điền của PDF không nằm trong lớp chữ."""
        if subprocess.run([os.environ.get("PY", "python3"), "-c", "import pypdf"], capture_output=True).returncode:
            self.skipTest("máy này không có pypdf")
        annots = (b"<< /Type /Annot /Subtype /Text /Rect [500 780 520 800] /Contents (xem lai so nay) >> "
                  b"<< /Type /Annot /Subtype /StrikeOut /Rect [195 636 300 652] /QuadPoints [195 652 300 652 195 636 300 636] /Contents (bo) >> "
                  b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (ho_ten) /V (Nguyen An) /Rect [50 100 200 120] >> "
                  b"<< /Type /Annot /Subtype /Widget /FT /Btn /T (dong_y) /AS /Off /Rect [50 80 60 90] >>")
        text = self.trang(mau.bang(), annots=annots)[0]["chu"]
        for part in ("[chú thích: xem lai so nay]", "[gạch bỏ: 'bo' tại chữ 'Cong ty so 5'", "ho_ten = Nguyen An; dong_y = để trống"):
            with self.subTest(part):
                self.assertIn(part, text)

    def test_lop_chu_hong(self):
        module = types.ModuleType("doc")
        exec(compile(docs._REMOTE, "doc", "exec"), module.__dict__)
        for text, want in (("Cộng hòa xã hội chủ nghĩa Việt Nam, số tiền 1.250.000 đồng", False), ("Total amount 15,000,000 VND iPhone eBay", False),
                           ("Céng hßa x· héi chñ nghÜa ViÖt Nam ®ång", True), ("\ufffd\ufffd HD \ufffd\ufffd\ufffd 12", True), ("iNVOICE nUMBER tOTAL aMOUNT vND cUSTOMER", True),
                           ("Bảng kê ✓ đã nhận ☐ chưa nhận", False)):
            with self.subTest(text):
                self.assertEqual(bool(module.broken(text)), want)


class GomTest(Nen):
    def gom(self, *paths, tran=60_000, tai_lieu=(), goc=""):
        script, job = self.root / "ma" / "gom.py", self.root / "ma" / "gom.json"
        script.write_text(gather._GATHER)
        job.write_text(json.dumps(dict(tai_lieu=list(tai_lieu), du_lieu=[dict(tep=str(p), mo_ta="") for p in paths], tran=tran, goc=goc)))
        done = subprocess.run([os.environ.get("PY", "python3"), script, job], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.decode()[-2000:])
        text = done.stdout.decode()
        self.assertLessEqual(len(text), tran)
        return text

    def co(self, text, *parts):
        for part in parts:
            with self.subTest(part):
                self.assertIn(part, text)

    def test_csv(self):
        rows = "".join(f"HD-{i:04};0{i % 9 + 1}/01/2026;{i * 1000};Tốt\n" for i in range(600))
        text = self.gom(self.ghi("a.csv", "\ufeffBÁO CÁO THÁNG 1;;;\nMã;Ngày;Tiền;Tiền\n" + rows + "HD-0003;5/1/26;1.500.000;Hủy;thừa\n"))
        self.co(text, "utf-8-sig", "dấu cách cột ';'", "1 dòng mở đầu", "BÁO CÁO THÁNG 1", "CÓ CỘT TRÙNG TÊN: Tiền", "1 dòng có số cột khác tiêu đề", "bị trùng: HD-0003 ×2", "các kiểu viết", "Hủy")
        text = self.gom(self.ghi("b.csv", "Mã,Tên\nA1,Đào\n".encode("utf-16")), self.ghi("c.txt", "Cộng hòa".encode("cp1258", "replace") + b" \xd0\xe0 N\xe0ng \xfd ki\xebn"))
        self.co(text, "mã hóa utf-16", "A1,Đào", "cp1258")

    def test_khoang_gia_tri_tinh_tren_moi_dong(self):
        """Giá trị lớn nhất nằm sau 20.000 giá trị đầu vẫn phải thấy."""
        text = self.gom(self.ghi("a.csv", "ma,tien\n" + "".join(f"M{i},{i}\n" for i in range(30_000)) + "CUOI,987654321\n"))
        self.co(text, "số từ 0 tới 987654321", "CUOI")

    def test_het_cho_thi_noi_ro(self):
        """Nhiều tệp, ít chỗ: quy định được ưu tiên, tệp nào không đủ chỗ phải được nêu tên."""
        rule = self.ghi("quy_dinh.txt", "Điều 1. Nội dung phải theo.\n" * 100)
        paths = [self.ghi(f"t{i:02}.txt", f"tệp {i} " + "chữ dài dòng " * 300) for i in range(40)]
        for room, want in ((9000, False), (6500, True)):
            text = self.gom(*paths, tran=room, tai_lieu=[rule])
            self.assertGreaterEqual(text.count("Điều 1."), 90 if room == 9000 else 60)
            self.assertEqual([p for p in paths if p not in text], [])
            self.assertEqual("HẾT CHỖ, CHƯA GOM" in text, want)
        self.co(self.gom(self.ghi("co.txt", "abc"), str(self.root / "mat.txt")), "KHÔNG CÓ TỆP NÀY", "abc")

    def test_docx(self):
        r = lambda t, style="": f"<w:r><w:rPr>{style}</w:rPr><w:t>{t}</w:t></w:r>"
        path = self.root / "de" / "a.docx"
        cell = lambda t, pr="": f"<w:tc><w:tcPr>{pr}</w:tcPr><w:p>{r(t)}</w:p></w:tc>"
        mau.docx(path, f"<w:p>{r('Mức phạt là ')}{r('5%', '<w:strike/>')}{r(' 8%')}</w:p><w:p><w:del>{r('câu cũ').replace('w:t>', 'w:delText>')}</w:del><w:ins>{r('câu mới')}</w:ins><w:r><w:footnoteReference w:id=\"2\"/></w:r></w:p>"
                 f"<w:p>{r('Phần thân dài để màu là số ít. ' * 6)}{r('chờ duyệt', '<w:color w:val=&quot;FF0000&quot;/>'.replace('&quot;', chr(34)))}</w:p>"
                 f"<w:tbl><w:tr>{cell('Gộp', '<w:gridSpan w:val=' + chr(34) + '2' + chr(34) + '/>')}{cell('C')}</w:tr></w:tbl>",
                 header1=f"<w:p>{r('CÔNG TY MẪU')}</w:p>", footnotes=f"<w:footnote w:id=\"2\"><w:p>{r('trừ khách lẻ')}</w:p></w:footnote>",
                 comments=f"<w:comment w:id=\"0\" w:author=\"Giám đốc\"><w:p>{r('đổi lại 7%')}</w:p></w:comment>")
        self.co(self.gom(path), "Mức phạt là ~~5%~~ 8%", "[ĐÃ XÓA: câu cũ]", "[THÊM: câu mới]", "[Chú thích 2: trừ khách lẻ]", "Giám đốc: đổi lại 7%", "[Đầu trang: CÔNG TY MẪU]", "[chữ màu FF0000: chờ duyệt]", "Gộp | ← | C")

    def test_thu_nen_va_co_so_du_lieu(self):
        letter = mau.thu("Xin nghỉ phép", "Em xin nghỉ ngày 06/01.", ("don.csv", b"ten,ngay\nAn,06/01\n"))
        mau.sqlite(self.root / "de" / "kho.db")
        import io, zipfile
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            z.writestr("ben_trong/ghi_chu.txt", "nội dung nằm trong gói")
        text = self.gom(self.ghi("thu.eml", letter), str(self.root / "de" / "kho.db"), self.ghi("goi.zip", packed.getvalue()),
                        self.ghi("trang.html", "<table><tr><th>Mã</th><td>A1</td></tr></table><p>Giá <del>5</del> 7</p><script>x()</script>"))
        self.co(text, "tiêu đề: Xin nghỉ phép", "Em xin nghỉ", "don.csv", "bảng kho: 40 dòng", "hàng mẫu", "nội dung nằm trong gói", "Mã | A1", "~~5~~")
        self.assertNotIn("x()", text)

    def test_thu_muc_nhieu_tep_cung_loai(self):
        for i in range(30):
            self.ghi(f"phieu [{i % 2}]/p{i:02}.json", json.dumps({"so": f"P{i:02}", "trang_thai": "chờ" if i % 3 else "duyệt"}, ensure_ascii=False))
        self.ghi(".env", "API_TOKEN=abcdefghijklmnop\nMUC=5\n")
        text = self.gom(str(self.root / "de"), goc=str(self.root / "de"))
        self.co(text, "gộp 30/30 tệp .json", "trang_thai: str, trống 0, 2 giá trị: duyệt ×10 | chờ ×20", "31 tệp")
        self.assertNotIn("abcdefghijklmnop", self.gom(str(self.root / "de" / ".env")))

    def test_nhat_ky_dai(self):
        lines = [f"2026-01-05 08:{i // 60 % 60:02}:{i % 60:02} INFO xử lý đơn {i} xong" for i in range(4000)]
        lines[2500] = "2026-01-05 09:00:00 ERROR kho từ chối đơn 2500"
        self.co(self.gom(self.ghi("a.log", "\n".join(lines))), "ERROR kho từ chối đơn 2500", "2 mẫu dòng", "đơn 3999 xong")

    def test_so_tinh_dinh_dang(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("máy này không có openpyxl")
        os.environ.setdefault("PY", __import__("sys").executable)
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(["Mã", "Tiền", "Ghi chú"])
        for i in range(8):
            sheet.append([f"M{i}", i * 1000, "ổn"])
        sheet["A4"].font = openpyxl.styles.Font(strike=True)
        for c in sheet[6]:
            c.fill = openpyxl.styles.PatternFill("solid", fgColor="FFFF00")
        sheet["B3"].comment = openpyxl.comments.Comment("số này sai", "An")
        sheet.column_dimensions["C"].hidden = True
        book.create_sheet("Ẩn").sheet_state = "hidden"
        book.save(self.root / "de" / "so.xlsx")
        shutil.copy(self.root / "de" / "so.xlsx", self.root / "de" / "sai_duoi.csv")
        text = self.gom(self.root / "de" / "so.xlsx")
        self.co(text, "gạch ngang: A4", "nền FFFF00: dòng 6", "ghi chú ô B3: số này sai", "cột C", "ĐANG ẨN", "M7")
        self.co(self.gom(self.root / "de" / "sai_duoi.csv"), "M7", "gạch ngang: A4")

    def test_json_gia_tri_le(self):
        rows = [dict(gia={"vnd": i}, hang=[{"ma": i}], ghi_chu="a" * 250) for i in range(101)]
        rows[11].update(gia="MIỄN_PHÍ", hang="HẾT_HÀNG")
        rows[12].update(gia=-777, hang="ĐẶT_TRƯỚC")
        text = self.gom(self.ghi("gia.json", json.dumps(rows, ensure_ascii=False)))
        self.co(text, "MIỄN_PHÍ", "-777", "HẾT_HÀNG", "ĐẶT_TRƯỚC")

    def test_json_web_tai_mo_ta_theo_cot(self):
        """Tệp JSON từ web_tai: cột trong bang[].dong, nhãn trong thong_tin và dict con phải hiện giá trị hiếm, không lặp chu, và có trần khi lớn."""
        phieu = {
            "trang": [{
                "url": f"http://a/ds?p={p}", "tieu_de": "DS", "chu": f"Trang {p}", "thong_tin": {},
                "bang": [{"cot": ["Mã", "Trạng thái"], "dong": [
                    {"Mã": f"P{p * 20 + i:02d}", "Trạng thái": "TẠM GIỮ" if p == 2 and i == 7 else "Chờ duyệt"} for i in range(20)
                ]}], "link": [],
            } for p in range(3)],
            "chi_tiet": [{
                "url": f"http://a/ct/{i}", "tieu_de": f"P{i}",
                "chu": f"Mã: P{i:02d}\nGhi chú: {'KHÔNG TÍNH' if i == 42 else 'Bình thường'}\n{'Lưu ý ngoài khung' if i == 15 else ''}".strip(),
                "thong_tin": {"Mã": f"P{i:02d}", "Ghi chú": "KHÔNG TÍNH" if i == 42 else "Bình thường"},
                "bang": [
                    {"cot": ["Hàng", "SL"], "dong": [{"Hàng": "Bút", "SL": "2"}]},
                    {"cot": ["Người duyệt", "Kết quả"], "dong": [{"Người duyệt": "An", "Kết quả": "BẢO LƯU" if i == 31 else "Đồng ý"}]},
                ], "link": [],
            } for i in range(60)],
        }
        text = self.gom(self.ghi("web.json", json.dumps(phieu, ensure_ascii=False)))
        self.co(text, "TẠM GIỮ", "KHÔNG TÍNH", "BẢO LƯU", "Lưu ý ngoài khung", "Trạng thái: str, trống 0, 2 giá trị", "Ghi chú: str, trống 0, 2 giá trị")
        self.assertLess(len(text), 9000)
        api = {
            "ban_ghi": [{"id": f"T{i}", "status": "HOLD" if i == 35 else "OPEN"} for i in range(50)],
            "chi_tiet": [{"id": f"T{i}", "owner": {"role": "VIP" if i == 40 else "Staff"}, "items": [{"flag": "LỖI" if i == 45 else "OK"}]} for i in range(50)],
        }
        self.co(self.gom(self.ghi("api.json", json.dumps(api, ensure_ascii=False))), "HOLD", "VIP", "LỖI")
        big = {"ban_ghi": [{f"c{k}": f"ghi chú ngắn dòng {i} cột {k} khác nhau " + chr(65 + i % 26) * 15 for k in range(25)} for i in range(25)], "tong": "CUỐI TỆP"}
        got_big = self.gom(self.ghi("big.json", json.dumps(big, ensure_ascii=False)), tran=60_000)
        self.assertLessEqual(len(got_big), 20_500)
        self.co(got_big, "ký tự ở giữa", "CUỐI TỆP")
        la = [{"cot": ["Mã"], "dong": [{"Mã": i} for i in range(1000)], "chi_nhanh": "Bắc", "cuoi": 1000}]  # tệp của đề trùng tên khóa với bảng web
        self.co(self.gom(self.ghi("la.json", json.dumps(la, ensure_ascii=False))), "Bắc", "cuoi: int")
        don = "".join(f"<don><so>{i}</so><hang><ten>{'HÀNG LẺ' if i == 7 else 'Bút'}</ten></hang>{'' if i == 7 else '<hang><ten>Vở</ten></hang>'}</don>" for i in range(300))
        self.co(self.gom(self.ghi("don.xml", f"<ds>{don}</ds>")), "HÀNG LẺ")  # XML một dòng hàng là object, nhiều dòng là danh sách
        t0 = time.monotonic()
        self.gom(self.ghi("trang.json", json.dumps([{"chu": "x" + " " * 60_000 + "y", "thong_tin": {"Mã": "1"}}] * 3)))
        self.assertLess(time.monotonic() - t0, 5)

    def test_tai_lieu_dai_khong_cat_danh_sach_goc(self):
        """Tài liệu dài hơn phần trống: danh sách tệp gốc và tệp dữ liệu nhỏ không bị trừ chỗ hai lần rồi cắt mất."""
        rule = self.ghi("luat.txt", "Điều 1. Nội dung quy định dài dòng.\n" * 400)
        for i in range(15):
            self.ghi(f"goc_{i:02d}.txt", f"nội dung {i}")
        small = self.ghi("nho.txt", "DỮ LIỆU QUAN TRỌNG CUỐI")
        text = self.gom(small, tran=6000, tai_lieu=[rule], goc=str(self.root / "de"))
        self.co(text, "goc_14.txt", "Không có hai tệp nào giống nhau từng byte.", "DỮ LIỆU QUAN TRỌNG CUỐI")

    def test_xlsx_leading_zero_autofilter_va_cong_thuc_mot_luot(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("máy này không có openpyxl")
        os.environ.setdefault("PY", __import__("sys").executable)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["CCCD", "Tiền", "Khu vực"])
        ws.append([42, 100, "Bắc"])
        ws.append([7, 200, "Nam"])
        ws["A2"].number_format = "000000"
        ws["A3"].number_format = "000000"
        ws["B4"] = "=SUM(B2:B3)"
        ws.auto_filter.ref = "A1:C3"
        ws.auto_filter.add_filter_column(2, ["Bắc"])
        ws.column_dimensions["AA"].hidden = True  # cột ẩn > 26 (trống) không gây ồn
        p = self.root / "de" / "lz.xlsx"
        wb.save(p)
        wb.close()
        text = self.gom(p)
        self.co(text, "giữ số 0 đầu '000000'", "đang lọc A1:C3", "cột C=Bắc", "=SUM(B2:B3)")
        self.assertNotIn("cột AA", text)

    def test_docx_basedon_lvloverride_va_xoa_doan_so(self):
        r = lambda t: f"<w:r><w:t>{t}</w:t></w:r>"
        styles_xml = (
            '<w:style w:type="paragraph" w:styleId="BaseClause"><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
            '<w:style w:type="paragraph" w:styleId="ChildClause"><w:basedOn w:val="BaseClause"/></w:style>'
        )
        numbering_xml = (
            '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="Điều %1."/></w:lvl></w:abstractNum>'
            '<w:num w:numId="1"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="10"/></w:lvlOverride></w:num>'
        )
        body = (
            f'<w:p><w:pPr><w:pStyle w:val="ChildClause"/></w:pPr>{r("Phạm vi")}</w:p>'
            f'<w:p><w:pPr><w:pStyle w:val="ChildClause"/><w:rPr><w:del/></w:rPr></w:pPr><w:del><w:r><w:delText>Bỏ qua</w:delText></w:r></w:del></w:p>'
            f'<w:p><w:pPr><w:pStyle w:val="ChildClause"/></w:pPr>{r("Hiệu lực")}</w:p>'
            f'<w:tbl><w:tr><w:tc><w:p>{r("A")}</w:p></w:tc><w:ins><w:tc><w:p>{r("Ô mới")}</w:p></w:tc></w:ins></w:tr></w:tbl>'
        )
        import zipfile
        path = self.root / "de" / "track.docx"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("word/document.xml", f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
            z.writestr("word/styles.xml", f'<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">{styles_xml}</w:styles>')
            z.writestr("word/numbering.xml", f'<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">{numbering_xml}</w:numbering>')
        text = self.gom(path)
        self.co(text, "Điều 10. Phạm vi", "[ĐÃ XÓA: Bỏ qua]", "Điều 11. Hiệu lực", "[THÊM: Ô mới]")
        self.assertNotIn("Điều 12.", text)

    def test_csv_unrounded_sep_va_nested_zip_va_listing_oserror(self):
        # CSV >6KB phân tách ';' nhưng có nhiều dấu ',' trong địa chỉ -> không bị làm tròn tỉ lệ gây chọn nhầm ','
        rows = "".join(f"NV{i};Số 1, Đường 2, Phường 3, Quận 4;{i * 100}\n" for i in range(200))
        csv_text = self.gom(self.ghi("diachi.csv", "Ma;DiaChi;Tien\n" + rows))
        self.co(csv_text, "dấu cách cột ';'")

        # Nested zip 4 cấp phải dừng sạch theo giới hạn depth
        import io, zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("leaf.txt", "cuối")
        raw = buf.getvalue()
        for lv in range(4):
            b2 = io.BytesIO()
            with zipfile.ZipFile(b2, "w") as z:
                z.writestr(f"inner_{lv}.zip", raw)
            raw = b2.getvalue()
        zip_text = self.gom(self.ghi("nested.zip", raw))
        self.co(zip_text, "Gói nén lồng quá sâu")

        # Broken symlink trong thư mục gốc không làm sập gather
        (self.root / "de" / "hong_link").symlink_to(self.root / "khong_ton_tai")
        ok_text = self.gom(self.ghi("ok.txt", "van chay tot"), goc=str(self.root / "de"))
        self.co(ok_text, "van chay tot")

    def test_gather_sqlite_ro_uri_big_json_va_share_empty(self):
        # SQLite mở read-only URI trực tiếp không cần chép (khi không có WAL)
        mau.sqlite(self.root / "de" / "ro.db")
        db_text = self.gom(str(self.root / "de" / "ro.db"))
        self.co(db_text, "bảng kho: 40 dòng")

        # share() không lãng phí chỗ cho chuỗi rỗng
        script, job = self.root / "ma" / "gom2.py", self.root / "ma" / "gom2.json"
        script.write_text(gather._GATHER)
        r1 = self.ghi("empty1.txt", "")
        r2 = self.ghi("empty2.txt", "")
        r3 = self.ghi("full.txt", "A" * 2000)
        job.write_text(json.dumps(dict(tai_lieu=[r1, r2, r3], du_lieu=[], tran=2600, goc="")))
        done = subprocess.run([os.environ.get("PY", "python3"), script, job], capture_output=True, check=True)
        self.assertIn("A" * 1800, done.stdout.decode())

        # big JSON không báo sai "KHÔNG ĐÚNG ĐỊNH DẠNG json"
        ns = {"job": {"goc": ""}}
        exec(compile(gather._GATHER.split("\njob = json.load(", 1)[0], "gom", "exec"), ns)
        ns["TMP"] = str(self.root / "gom")
        p_json = Path(self.ghi("big_arr.json", "[\n" + '{"a": 1},\n' * 100 + '{"a": 2}\n]'))
        real_big = ns["BIG"]
        ns["BIG"] = 100
        try:
            out = ns["variants"](str(p_json))
        finally:
            ns["BIG"] = real_big
        self.assertIn("Tệp JSON lớn", out[0])
        self.assertNotIn("KHÔNG ĐÚNG ĐỊNH DẠNG", out[0])

        # UTF-16 > BIG cắt ở biên 2 byte không bị vỡ ký tự tiếng Việt ở tail
        p_u16 = Path(self.ghi("u16.txt", ("Dòng đầu tiếng Việt\n" * 40 + "Dòng cuối ĐẶC BIỆT\n").encode("utf-16-le")))
        p_u16.write_bytes(b"\xff\xfe" + p_u16.read_bytes())
        ns["BIG"] = 100
        try:
            text, note, tail, big = ns["load"](str(p_u16))
        finally:
            ns["BIG"] = real_big
        self.assertIn("utf-16", note)
        self.assertIn("ĐẶC BIỆT", tail)
        self.assertNotIn("\ufffd", tail)

        # Py3.10-safe tarfile extraction bỏ qua đường dẫn nguy hiểm ../
        import io, tarfile
        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w") as tf:
            for name, data in (("safe.txt", b"an toan"), ("../evil.txt", b"xau")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        tp = self.ghi("arc.tar", tbuf.getvalue())
        t_out = ns["unpack"](tp, "tar")
        self.assertIn("safe.txt", t_out)
        self.assertNotIn("evil.txt", t_out)

    def test_xlsx_cached_formulas_va_filter_desc_khong_can_openpyxl(self):
        import types, zipfile
        ns = {"job": {"goc": ""}}
        exec(compile(gather._GATHER.split("\njob = json.load(", 1)[0], "gom", "exec"), ns)
        ns["TMP"] = str(self.root / "gom")
        p = self.root / "de" / "formula_only.xlsx"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>OK_STR</t></si></sst>')
            z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><f>SUM(1,2)</f><v>3</v></c><c r="B1" t="b"><f>1=1</f><v>1</v></c><c r="C1" t="s"><f>INDEX()</f><v>0</v></c></row></sheetData></worksheet>')
        self.assertEqual(ns["_cached_formulas"](str(p)), {"S1": {"A1": "3", "B1": True, "C1": "OK_STR"}})
        fc = types.SimpleNamespace(colId=2, filters=types.SimpleNamespace(filter=["Bac"], blank=True), customFilters=None)
        af = types.SimpleNamespace(ref="A1:C10", filterColumn=[fc])
        self.assertEqual(ns["_filter_desc"](af, lambda i: chr(64 + i)), ", đang lọc A1:C10 (cột C=Bac,(trống))")


if __name__ == "__main__":
    unittest.main()
