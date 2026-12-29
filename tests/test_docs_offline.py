"""Kiểm tra đọc tài liệu bằng PDF tự tạo và gateway giả."""
import asyncio
import base64
import json
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import openai

from t2_harness import docs
from t2_harness.box import Result

PNG = b"\x89PNG\r\n\x1a\n" + b"\0"*8 + struct.pack(">II", 320, 320)
JPEG = b"\xff\xd8\xff\xe0\0\x04xx\xff\xc0\0\x11\x08" + struct.pack(">HH", 320, 320)


def pages(texts, **extra):
    return json.dumps({"trang": [{"so": n, "noi_dung": text} for n, text in texts.items()], **extra})


class Fake:
    def __init__(self, script):
        self.script = iter(script)
        self.calls, self.replies = [], []
        self.requests = []
        self.models, self.deadlines = [], []
        self.active = self.peak = 0

    def sibling(self, name):
        assert name == "v-flash"
        self.models.append(name)
        return self

    async def chat(self, messages, tools, *, deadline, thinking, max_tokens, response_format):
        assert tools is None and thinking == "off" and 8192 <= max_tokens <= 16384
        assert response_format["json_schema"]["strict"]
        content = messages[-1]["content"]
        assert all(p["type"] == "image_url" for p in content[1::2])
        ids = [int(p["text"][6:-1]) for p in content[::2]]
        self.calls.append(ids)
        self.requests.append((messages, response_format))
        self.deadlines.append(deadline)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        item = next(self.script, ids)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, list):
            item = json.dumps({"trang": [{"so": i, "noi_dung": str(i)} for i in item]})
        reply = SimpleNamespace(content=item, finish_reason="length" if item.startswith('{"cut"') else "stop")
        self.replies.append(reply)
        return reply


class TranscribeTest(unittest.IsolatedAsyncioTestCase):
    async def check_calls(self, n, script, **kwargs):
        self.gw = Fake(script)
        logged = []
        result = await docs.transcribe(self.gw, [(i, PNG if i%2 else JPEG) for i in range(1,n+1)],
                                       time.monotonic()+30, on_reply=logged.append, **kwargs)
        self.assertEqual(logged, self.gw.replies)
        return result

    async def test_lo(self):
        for limits in (dict(batch_tokens=204), dict(batch_pages=2)):
            result = await self.check_calls(9, [], **limits)
            self.assertEqual(self.gw.calls, [[1,2],[3,4],[5,6],[7,8],[9]])
            self.assertEqual(self.gw.peak, 3)
            self.assertEqual(result, {i:str(i) for i in range(1,10)})

    async def test_doc_rieng_trang_viet_tay(self):
        zoom = AsyncMock(return_value=PNG)
        first = pages({1: "in", 2: "sai", 3: " "}, viet_tay=[2, 2, 3, 4])
        result = await self.check_calls(3, [first, pages({2: "đúng\nđủ dòng"})], zoom=zoom)
        zoom.assert_awaited_once_with(2)
        self.assertEqual(result, {1: "in", 2: "đúng\nđủ dòng", 3: " "})
        self.assertEqual(self.gw.calls, [[1, 2, 3], [2]])
        self.assertEqual(self.gw.models, [])
        self.assertEqual([(m[0]["content"], f) for m, f in self.gw.requests],
                         [(docs._FIRST, docs._FLAGGED), (docs._PROMPT, docs._FORMAT)])
        self.assertAlmostEqual(self.gw.deadlines[0] - self.gw.deadlines[1], 15, delta=.2)

    async def test_doc_lai_hong_giu_ban_dau(self):
        first = pages({1: "đầu"}, viet_tay=[1])
        for error in ("{", [], [2], [1, 1], pages({True: "sai"}), pages({1: " "}), pages({1: 3}),
                      '{"cut":true,"trang":[{"so":1,"noi_dung":"dở"}]}', TimeoutError(), RuntimeError("cổng")):
            with self.subTest(error=error):
                result = await self.check_calls(1, [first, error], zoom=AsyncMock(return_value=PNG))
                self.assertEqual(result, {1: "đầu"})
                self.assertEqual(self.gw.calls, [[1], [1]])
        self.assertEqual(await self.check_calls(1, [first], zoom=AsyncMock(side_effect=OSError())), {1: "đầu"})
        self.assertEqual(self.gw.calls, [[1]])
        with self.assertRaises(asyncio.CancelledError):
            await self.check_calls(1, [first, asyncio.CancelledError()], zoom=AsyncMock(return_value=PNG))

    async def test_doc_lai_mat_chu_hoa_giu_ban_dau(self):
        first = pages({1: "Số giấy: GN-9049K, Xưởng gỗ Mộc An"}, viet_tay=[1])
        for text, kept in (("số giấy: gn-9049k, xưởng gỗ mộc an", False), ("Số giấy: GN-9048K, Xưởng gỗ Mộc An", True)):
            result = await self.check_calls(1, [first, pages({1: text})], zoom=AsyncMock(return_value=PNG))
            self.assertEqual(result[1] == text, kept)

    async def test_khong_co_trang_viet_tay(self):
        zoom = AsyncMock()
        for extra in ({}, {"viet_tay": []}, {"viet_tay": "1"}, {"viet_tay": [True]}, {"viet_tay": [1, "2"]}):
            self.assertEqual(await self.check_calls(1, [pages({1: "in"}, **extra)], zoom=zoom), {1: "in"})
            self.assertEqual(self.gw.calls, [[1]])
        zoom.assert_not_awaited()

    async def test_doc_lai_toi_da_tam_trang(self):
        nums = list(range(1, 9))
        script = [pages(dict.fromkeys(nums, "đầu"), viet_tay=nums[::-1]), pages({9: "đầu"}, viet_tay=[9])]
        result = await self.check_calls(9, script, zoom=AsyncMock(return_value=PNG))
        self.assertEqual(self.gw.calls, [nums, [9]] + [[i] for i in nums])
        self.assertEqual(result[9], "đầu")

    async def test_soat_d_sau_khi_doc_lai(self):
        script = [pages({1: "đầu"}, viet_tay=[1]), pages({1: "HĐLĐ 4"}), pages({1: "HDLD"})]
        result = await self.check_calls(1, script, zoom=AsyncMock(return_value=PNG))
        self.assertEqual(result, {1: "HDLD 4"})
        self.assertEqual(self.gw.models, ["v-flash"])

    async def test_soat_tien(self):
        await self.check_calls(1, [pages({1: "Tổng 100 VNĐ"}), pages({1: "VNĐ"})])
        self.assertEqual(self.gw.calls, [[1]])

    async def test_doi_chieu_d_tung_trang(self):
        pro = {1: "  ~~HĐLĐ~~ | ĐVT\nĐĐH-105, HĐLĐ. HĐ01 HD02", 2: "ĐƠN HÀNG", 3: "HĐLĐ | ĐVT | ĐX"}
        flash = {3: "HDLD HĐLĐ DVT", 1: "HDLD HDLD ĐVT DDH-105 HĐXX HD02"}  # sót HĐ01, bản chép có cả hai dạng thì để nguyên
        result = await self.check_calls(3, [pages(pro), pages(flash)])
        self.assertEqual(result, {1: "  ~~HDLD~~ | ĐVT\nDDH-105, HDLD. HĐ01 HD02", 2: "ĐƠN HÀNG", 3: "HĐLĐ | DVT | ĐX"})
        self.assertEqual(self.gw.calls, [[1, 2, 3], [1, 3]])
        self.assertEqual(self.gw.models, ["v-flash"])
        self.assertLess(self.gw.deadlines[1], self.gw.deadlines[0] - 15)  # lượt soát chỉ được một phần nhỏ giờ

    async def test_khong_can_doi_chieu(self):
        pro = {1: "ĐƠN HÀNG, ĐIỀU, Điều", 2: "HDLD DDH-105 Đ ABCĐEFG"}
        self.assertEqual(await self.check_calls(2, [pages(pro)]), pro)
        self.assertEqual(self.gw.calls, [[1, 2]])

    async def test_doi_chieu_loi(self):
        pro = {1: "HĐLĐ"}
        for error in (TimeoutError(), RuntimeError(docs.NO_CHOICES), "{", pages({1: ["HDLD"]})):
            with self.subTest(error=error):
                self.assertEqual(await self.check_calls(1, [pages(pro), error]), pro)
                self.assertEqual(self.gw.calls, [[1], [1]])

    async def test_cut(self):
        cut = '{"cut":true,"trang":[{"so":1,"noi_dung":"abc'
        result = await self.check_calls(3, [cut, cut])
        self.assertEqual(self.gw.calls, [[1,2,3],[1],[2,3]])
        self.assertIn("abc", result[1])
        self.assertIn("cụt", result[1])
        self.assertEqual(result[3], "3")

    async def test_thieu(self):
        result = await self.check_calls(3, [[2], "{", [3], []])
        self.assertEqual(self.gw.calls, [[1,2,3],[1],[3],[1]])
        self.assertEqual(result, {1:None, 2:"2", 3:"3"})

    async def test_api(self):
        error = openai.APIError("lỗi", request=SimpleNamespace(headers={}), body=None)
        self.assertEqual(await self.check_calls(3, [error], batch_pages=2), {1:None,2:None,3:"3"})
        with self.assertRaises(asyncio.CancelledError):
            await self.check_calls(1, [asyncio.CancelledError()])


def pdf():
    text = b"BT /F 14 Tf 30 200 Td (Document number 1234567890) Tj ET"
    image = b"q 120 0 0 120 40 30 cm /Im Do Q"
    pages = [text, text+b" 2 w 30 120 m 36 114 l 48 130 l S",
             text+b" 1.5 w 30 204 m 100 204 l S", image, b"", image, text+image]
    kids = " ".join(f"{5+2*i} 0 R" for i in range(len(pages)))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray "
               b"/BitsPerComponent 8 /Length 4 >>\nstream\n\0\xff\xff\0\nendstream"]
    for data in pages:
        objects.extend([b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] "
                        b"/Resources << /Font << /F 3 0 R >> /XObject << /Im 4 0 R >> >> "
                        b"/Contents %d 0 R >>" % (len(objects)+2),
                        b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"])
    raw = b"%PDF-1.4\n"
    offsets = ["0000000000 65535 f "]
    for i,obj in enumerate(objects,1):
        offsets.append(f"{len(raw):010} 00000 n ")
        raw += f"{i} 0 obj\n".encode()+obj+b"\nendobj\n"
    return raw + (f"xref\n0 {len(offsets)}\n" + "\n".join(offsets) +
                  f"\ntrailer\n<< /Root 1 0 R /Size {len(offsets)} >>\nstartxref\n{len(raw)}\n%%EOF").encode()


class LocalBox:
    async def write(self, path, content):
        Path(path).write_text(content)
        return Result(0, "")

    async def run(self, command, timeout, inline):
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=timeout)
        return Result(done.returncode, done.stdout+done.stderr)

    async def fetch(self, path, max_bytes):
        return Path(path).read_bytes()


@unittest.skipUnless(all(map(shutil.which, "convert pdfinfo pdftotext pdftoppm pdfimages".split())), "Thiếu lệnh")
class RemoteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        sub = self.root / "input/nested"
        sub.mkdir(parents=True)
        self.file = sub/"doc2.pdf"
        self.file.write_bytes(pdf())
        (sub/"doc10.pdf").write_bytes(pdf())
        (sub/"other.txt").touch()

    async def test_phong_anh_viet_tay(self):
        path = self.root / "ảnh [1].png"
        subprocess.run(["convert", "-size", "200x100", "gradient:black-white", path], check=True)
        gw = Fake([pages({1: "đầu"}, viet_tay=[1]), pages({1: "sau"})])
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            out = await docs.read(LocalBox(), gw, [str(path)], "", time.monotonic()+60)
        self.assertIn("sau", Path(out.saved).read_text())
        urls = [m[1]["content"][1]["image_url"]["url"] for m, _ in gw.requests]
        self.assertEqual([docs._image(base64.b64decode(url.split(",")[1])) for url in urls],
                         [("png", 400, 200), ("png", 600, 300)])

    def test_pages(self):
        script = self.root/"doc.py"
        script.write_text(docs._REMOTE)
        request = dict(paths=[str(self.root/"input"), str(self.file.parent/"*.pdf")], pages="")
        result = subprocess.run(["python3", script], input=json.dumps(request), text=True, capture_output=True, check=True)
        got = json.loads(result.stdout.split("T2:", 1)[1])
        rows = got["trang"]
        self.assertEqual(got["bo_qua"], [str(self.file.parent/"other.txt")])
        self.assertEqual([p["n"] for p in rows], list(range(1,15)))
        self.assertEqual(rows[0]["tep"], str(self.file))
        self.assertFalse([p["loi"] for p in rows if p["loi"]], rows)
        self.assertEqual([p["loai"] for p in rows[:7]], ["chu","chu+nhin","chu+nhin","anh","trong","anh","chu+nhin"])
        self.assertEqual(rows[5]["trung_voi"], 4)
        self.assertEqual(rows[10]["trung_voi"], 4)

    async def test_read(self):
        gw = Fake([openai.APIError("lỗi", request=SimpleNamespace(headers={}), body=None)])
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            out = await docs.read(LocalBox(), gw, [str(self.file)], "1-2,4,6", time.monotonic()+60, inline=1)
        self.assertFalse(out.ok)
        self.assertIn("Toàn văn ở tệp trên", out.text)
        self.assertIn("doc2.pdf trang 2", out.text)
        full = Path(out.saved).read_text()
        self.assertEqual(full.count("Document number"), 2)
        self.assertIn("trùng với", full)
        self.assertEqual(gw.calls, [[2,3]])

    async def test_read_ok(self):
        gw = Fake([])
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            out = await docs.read(LocalBox(), gw, [str(self.file)], "2,4-6", time.monotonic()+60)
        self.assertTrue(out.ok, out.text)
        self.assertEqual(gw.calls, [[1, 2]])
        self.assertIn("trang 2/7 | chữ + ảnh\nDocument number", out.text)
        self.assertIn("con dấu:\n1", out.text)
        self.assertIn("trang 4\n2", out.text)
        self.assertTrue(out.text.endswith(Path(out.saved).read_text()))

    async def test_doc_xong_khi_flash_loi(self):
        gw = Fake([pages({1: "HĐLĐ"}), openai.APIError("lỗi", request=SimpleNamespace(headers={}), body=None)])
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            out = await docs.read(LocalBox(), gw, [str(self.file)], "4", time.monotonic()+60)
        self.assertTrue(out.ok, out.text)
        self.assertIn("HĐLĐ", Path(out.saved).read_text())
        self.assertEqual(gw.calls, [[1], [1]])

    async def test_nhieu_anh_qua_thi_van_dua_phan_chu(self):
        """Vượt số ảnh cho phép: chỉ nhìn thử trang đầu, trang quét khác được nêu tên, trang có lớp chữ vẫn đưa chữ kèm lời báo chưa nhìn ảnh."""
        gw = Fake([])
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            out = await docs.read(LocalBox(), gw, [str(self.file)], "", time.monotonic()+60, max_images=1)
        self.assertEqual(gw.calls, [[2]])
        self.assertEqual(out.unread, [str(self.file)])
        self.assertIn("CHƯA NHÌN 4 trang", out.text)
        full = Path(out.saved).read_text()
        self.assertEqual((full.count("Document number"), full.count("CHƯA NHÌN ẢNH")), (4, 2))

    def test_nhin_trang_nao_truoc(self):
        """Hàng trăm trang quét: tài liệu đề gọi tên và nhóm nhỏ được đọc ngay, nhóm lớn chỉ xem thử hai trang đầu."""
        pages = [(f"/app/kiem_tra_{i:02}.pdf", t) for i in range(1, 27) for t in range(1, 6)] + [("/app/a1.png", 1), ("/app/a2.png", 1), ("/app/chinh_sach.pdf", 1)]
        need = [dict(n=n, tep=f, trang=t) for n, (f, t) in enumerate(pages, 1)]
        look = lambda limit, task: {pages[n - 1] for n in docs._look_first(need, limit, task)}
        small = {("/app/a1.png", 1), ("/app/a2.png", 1), ("/app/chinh_sach.pdf", 1)}
        peek = {("/app/kiem_tra_01.pdf", 1), ("/app/kiem_tra_02.pdf", 1)}
        self.assertEqual(look(100, "Đọc `/app/chinh_sach.pdf`."), small | peek)
        self.assertEqual(look(1, "Đọc `/app/chinh_sach.pdf`.") & small, {("/app/chinh_sach.pdf", 1)})
        self.assertEqual(len([p for p in look(100, "Xem kiem_tra_07.pdf") if p[0] == "/app/kiem_tra_07.pdf"]), 5)

    async def test_tim(self):
        with patch.object(docs.storage, "OUT_DIR", str(self.root)):
            found, others = await docs.find(LocalBox(), [str(self.root/"input")])
            self.assertEqual(await docs.find(LocalBox(), []), ([], []))
        self.assertEqual([Path(p).name for p in found], ["doc2.pdf", "doc10.pdf"])
        self.assertEqual([Path(p).name for p in others], ["other.txt"])

    def test_images(self):
        script = self.root/"doc.py"
        script.write_text(docs._REMOTE)
        folder = self.root/"images"
        folder.mkdir()
        (folder/"1.png").write_bytes(b"bad")
        subprocess.run(["convert", "-size", "200x100", "xc:white", "-fill", "black",
                        "-draw", "rectangle 50,25 149,74", folder/"2.bmp"], check=True)
        subprocess.run(["convert", "-size", "2400x120", "gradient:black-white", folder/"3.jpg"], check=True)
        request = dict(paths=[str(folder)], pages="")
        rows = json.loads(subprocess.check_output(["python3", script], input=json.dumps(request).encode()).split(b"T2:", 1)[1])["trang"]
        self.assertTrue(rows[0]["loi"])
        self.assertEqual([(r["rong"], r["cao"]) for r in rows[1:]], [(240, 140), (2000, 100)])  # cắt lề rồi phóng đôi, ảnh to thì thu về 2000
        self.assertEqual(docs._image(Path(rows[1]["anh"]).read_bytes()), ("png", 240, 140))
