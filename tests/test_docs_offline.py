"""Kiểm tra đọc tài liệu bằng PDF tự tạo và gateway giả."""
import asyncio
import json
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openai

from t2_harness import docs
from t2_harness.box import Result

PNG = b"\x89PNG\r\n\x1a\n" + b"\0"*8 + struct.pack(">II", 320, 320)
JPEG = b"\xff\xd8\xff\xe0\0\x04xx\xff\xc0\0\x11\x08" + struct.pack(">HH", 320, 320)


class Fake:
    def __init__(self, script):
        self.script = iter(script)
        self.calls, self.replies = [], []
        self.active = self.peak = 0

    def sibling(self, name):
        assert name == "v-flash"
        return self

    async def chat(self, messages, tools, *, deadline, thinking, max_tokens, response_format):
        assert tools is None and thinking == "off" and 8192 <= max_tokens <= 16384
        assert response_format["json_schema"]["strict"]
        content = messages[-1]["content"]
        assert all(p["type"] == "image_url" for p in content[1::2])
        ids = [int(p["text"][6:-1]) for p in content[::2]]
        self.calls.append(ids)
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

    async def test_zoom_detail_caps_batch_pages_2_and_triples_cost(self):
        result = await self.check_calls(5, [], batch_pages=8, batch_tokens=20000, zoom_detail=True)
        self.assertEqual(self.gw.calls, [[1, 2], [3, 4], [5]])
        self.assertEqual(result, {i: str(i) for i in range(1, 6)})

    def test_prompt_has_ascii_diacritic_rule(self):
        self.assertIn("không tự thêm hay bỏ dấu tiếng Việt vào mã", docs._PROMPT)
        self.assertIn("HOÀN TOÀN ĐỘC LẬP", docs._PROMPT)
        self.assertIn("phụ âm cuối", docs._PROMPT)

    async def test_transcribe_duplicate_so_does_not_blank_overwrite(self):
        """Zoom trả nhiều mục trùng `so` kèm mục rỗng (nửa dưới trống) không được ghi đè mất chữ đã đọc."""
        script = [
            json.dumps({"trang": [
                {"so": 1, "noi_dung": "POOL_SIZE=14"},
                {"so": 1, "noi_dung": "POOL_SIZE=14"},
                {"so": 1, "noi_dung": ""},
                {"so": 2, "noi_dung": ""},
                {"so": 2, "noi_dung": "Dòng nửa trên"},
                {"so": 2, "noi_dung": "Dòng nửa dưới"},
            ]})
        ]
        result = await self.check_calls(2, script)
        self.assertEqual(result[1], "POOL_SIZE=14")
        self.assertEqual(result[2], "Dòng nửa trên\nDòng nửa dưới")

    async def test_transcribe_passes_low_temperature_when_supported(self):
        """transcribe truyền temperature<=0.2 khi gateway hỗ trợ và không lỗi với mock không nhận temperature."""
        seen_temps = []

        class TempGateway:
            async def chat(self, messages, tools, *, deadline, thinking, max_tokens, response_format, temperature=None):
                seen_temps.append(temperature)
                return SimpleNamespace(content=json.dumps({"trang": [{"so": 1, "noi_dung": "OK"}]}), finish_reason="stop")

        res = await docs.transcribe(TempGateway(), [(1, PNG)], time.monotonic() + 30)
        self.assertEqual(res, {1: "OK"})
        self.assertEqual(seen_temps, [0.1])

    def test_split_crops_scale_cap_2000(self):
        """_split_crops nâng trần phóng từ 1400 lên 2000px để không thu nhỏ ảnh 2000px và phóng đủ ảnh 1000px."""
        try:
            import io
            from PIL import Image
        except ImportError:
            self.skipTest("máy này không có PIL")
        for w, h, expected_w in ((1000, 680, 1500), (2000, 1360, 2000)):
            buf = io.BytesIO()
            Image.new("RGB", (w, h), "white").save(buf, "PNG")
            crops = docs._split_crops(buf.getvalue())
            self.assertEqual(len(crops), 2)
            for _, cbytes in crops:
                kind, cw, ch = docs._image(cbytes)
                self.assertEqual(kind, "png")
                self.assertEqual(cw, expected_w)
                self.assertGreater(ch, 300)

    async def test_targeted_vflash_d_code_verification_and_guard(self):
        """Chỉ gọi v-flash soi mã chứa Đ theo schema per-code `kiem`, kèm ngữ cảnh, xử lý bọc cụm từ và chặn sửa ngoài Đ -> D."""
        calls = []

        class SplitGateway:
            def __init__(self, model="vnptai-hackathon-2026/v-pro"):
                self.model = model

            def sibling(self, name):
                assert name == "v-flash"
                return SplitGateway("vnptai-hackathon-2026/v-flash")

            async def chat(self, messages, tools, *, deadline, thinking, max_tokens, response_format):
                calls.append((self.model, messages[-1]["content"], response_format))
                if self.model.endswith("v-pro"):
                    body = {"trang": [
                        {"so": 1, "noi_dung": "Mã HĐLĐ-01 | Hợp đồng tương tự (HĐTT) | NĐ-CP và ĐN-99 tổng 50000"},
                        {"so": 2, "noi_dung": "Không có mã có dấu: HD-02"},
                    ]}
                else:
                    body = {"trang": [{"so": 1, "kiem": [
                        {"ma": "HĐLĐ-01", "tren_anh": "HDLD-01"},
                        {"ma": "HĐTT", "tren_anh": "Hợp đồng tương tự (HDTT)"},
                        {"ma": "NĐ-CP", "tren_anh": "NĐ-CP"},
                        {"ma": "ĐN-99", "tren_anh": "HACKED"},
                        {"ma": "50000", "tren_anh": "99999"},
                    ]}]}
                return SimpleNamespace(content=json.dumps(body), finish_reason="stop")

        res = await docs.transcribe(SplitGateway(), [(1, PNG), (2, JPEG)], time.monotonic() + 30)
        self.assertEqual(res[1], "Mã HDLD-01 | Hợp đồng tương tự (HDTT) | NĐ-CP và ĐN-99 tổng 50000")
        self.assertEqual(res[2], "Không có mã có dấu: HD-02")
        flash_calls = [(c, fmt) for m, c, fmt in calls if m.endswith("v-flash")]
        self.assertEqual(len(flash_calls), 1)
        self.assertEqual(len(flash_calls[0][0]), 2)  # chỉ 1 trang có Đ được gửi cho v-flash (1 text + 1 image)
        self.assertIn("ngữ cảnh:", flash_calls[0][0][0]["text"])
        self.assertIn("kiem", flash_calls[0][1]["json_schema"]["schema"]["properties"]["trang"]["items"]["properties"])

    async def test_daily_429_falls_back_to_vswift_and_marks_exhausted_when_all_dead(self):
        """v-pro dính daily 429 -> docs.transcribe chuyển ngay sang v-swift (thinking=off); cả hai hết quota -> state['exhausted']=True."""
        from tests.test_t2_offline import Clock, KEY, URL, ok, streamed
        from t2_harness import gateway as gw
        try:
            import httpx2 as httpx
        except ImportError:
            import httpx

        gw._PACERS.clear()
        clock = Clock()
        fake_time = SimpleNamespace(time=clock.time, monotonic=clock.monotonic)
        fake_asyncio = SimpleNamespace(sleep=clock.sleep)
        daily_429 = httpx.Response(429, json={"error": {"message": "Daily quota exceeded", "code": "429"}})
        ok_ocr = ok(json.dumps({"trang": [{"so": 1, "noi_dung": "ND-1"}]}))

        reqs = []

        def make_client(script):
            items = list(script)
            def handle(request):
                reqs.append(json.loads(request.content))
                item = items.pop(0) if len(items) > 1 else items[0]
                return streamed(item)
            return httpx.AsyncClient(transport=httpx.MockTransport(handle))

        env = {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-pro,vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash"}
        with patch.dict("os.environ", env), patch.object(gw, "time", fake_time), patch.object(gw, "asyncio", fake_asyncio):
            # Case 1: v-pro daily 429 -> v-swift succeeds with thinking="off"
            g1 = gw.Gateway(URL, KEY, "vnptai-hackathon-2026/v-pro", http_client=make_client([daily_429, ok_ocr]))
            st1 = {}
            out1 = await docs.transcribe(g1, [(1, PNG)], clock.monotonic() + 60, state=st1)
            self.assertEqual(out1, {1: "ND-1"})
            self.assertFalse(st1.get("exhausted", False))
            self.assertEqual(reqs[-1]["model"], "vnptai-hackathon-2026/v-swift")
            self.assertEqual(reqs[-1]["temperature"], 0.1)
            await g1.close()

            # Case 2: cả v-pro lẫn v-swift đều daily 429 -> state["exhausted"]=True tức thì (0 sleep)
            gw._PACERS.clear()
            clock.sleeps.clear()
            g2 = gw.Gateway(URL, KEY, "vnptai-hackathon-2026/v-pro", http_client=make_client([daily_429, daily_429]))
            st2 = {}
            out2 = await docs.transcribe(g2, [(1, PNG)], clock.monotonic() + 60, state=st2)
            self.assertEqual(out2, {1: None})
            self.assertTrue(st2.get("exhausted"))
            self.assertEqual(clock.sleeps, [])
            await g2.close()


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
        """Hàng trăm trang quét: tài liệu đề gọi tên và nhóm nhỏ được đọc ngay, nhóm lớn lấy vòng tròn đủ hạn mức còn lại (không tụt xuống 2 trang)."""
        pages = [(f"/app/kiem_tra_{i:02}.pdf", t) for i in range(1, 27) for t in range(1, 6)] + [("/app/a1.png", 1), ("/app/a2.png", 1), ("/app/chinh_sach.pdf", 1)]
        need = [dict(n=n, tep=f, trang=t) for n, (f, t) in enumerate(pages, 1)]
        look = lambda limit, task: {pages[n - 1] for n in docs._look_first(need, limit, task)}
        small = {("/app/a1.png", 1), ("/app/a2.png", 1), ("/app/chinh_sach.pdf", 1)}
        got100 = look(100, "Đọc `/app/chinh_sach.pdf`.")
        self.assertEqual(len(got100), 100)
        self.assertTrue(small <= got100)
        # Vòng tròn qua toàn bộ 26 tệp (mỗi tệp đều có ít nhất 3 trang được đọc thay vì chỉ 2 trang cho cả 26 tệp)
        per_file = {f: sum(1 for fp, _ in got100 if fp == f) for f in {f"/app/kiem_tra_{i:02}.pdf" for i in range(1, 27)}}
        self.assertTrue(all(cnt >= 3 for cnt in per_file.values()), per_file)
        self.assertEqual(look(1, "Đọc `/app/chinh_sach.pdf`.") & small, {("/app/chinh_sach.pdf", 1)})
        self.assertEqual(len([p for p in look(100, "Xem kiem_tra_07.pdf") if p[0] == "/app/kiem_tra_07.pdf"]), 5)
        # Nhóm 6 tệp x 4 trang với limit=8 -> dùng trọn 8 trang vòng tròn qua đủ 6 tệp (không tụt về 2)
        sub_pages = [(f"/app/kiem_tra_{i:02}.pdf", t) for i in range(13, 19) for t in range(2, 6)]
        sub_need = [dict(n=n, tep=f, trang=t) for n, (f, t) in enumerate(sub_pages, 1)]
        got8 = {sub_pages[n - 1] for n in docs._look_first(sub_need, 8, "")}
        self.assertEqual(len(got8), 8)
        self.assertEqual({f for f, _ in got8}, {f"/app/kiem_tra_{i:02}.pdf" for i in range(13, 19)})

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
        self.assertEqual([(r["rong"], r["cao"]) for r in rows[1:]], [(216, 126), (2000, 100)])  # cắt lề rồi phóng 1.8x (<600px), ảnh to thì thu về 2000
        self.assertEqual(docs._image(Path(rows[1]["anh"]).read_bytes()), ("png", 216, 126))

    def test_remote_ocr_resolution_cap_zero_mediabox_and_no_upscale_medium_scan(self):
        """Ngăn hồi quy token OCR: render_dpi mặc định <=1600px, ảnh 840x380 (>=600px) KHÔNG phóng to, ảnh 400x250 (<600px) phóng <=1000px ra PNG, force=True vẫn phóng <=2000px."""
        ns = {}
        exec(compile(docs._REMOTE, "<docs_remote>", "exec"), ns)
        # Zero MediaBox không gây ZeroDivisionError
        self.assertGreater(ns["render_dpi"]("anh", 300, (0, 0)), 0)
        # A4 (595x842): mặc định (force=False) diện tích <= 1600x1150 (~136 DPI), giảm >60% pixel so với force=True (222 DPI)
        d_def = ns["render_dpi"]("anh", 300, (595.0, 842.0), force=False)
        d_force = ns["render_dpi"]("anh", 300, (595.0, 842.0), force=True)
        self.assertLessEqual(d_def, 150)
        self.assertGreater(d_force, 200)
        self.assertLessEqual(ns["render_dpi"]("chu+nhin", 300, (595.0, 842.0), force=False), 160)
        # Worker cap luôn <= 2
        self.assertLessEqual(ns["_cpu_workers"](), 2)
        self.assertGreaterEqual(ns["_cpu_workers"](), 1)

        # Kiểm tra picture(): 840x380 (forced=False) không phóng to; 400x250 (<600px) phóng <=1000px ra PNG; forced=True phóng <=2000px
        script = self.root / "doc_res.py"
        script.write_text(docs._REMOTE)
        folder = self.root / "res_imgs"
        folder.mkdir()
        subprocess.run(["convert", "-size", "840x380", "xc:white", "-fill", "black",
                        "-draw", "rectangle 10,10 830,370", folder / "1_card.png"], check=True)
        subprocess.run(["convert", "-size", "400x250", "xc:white", "-fill", "black",
                        "-draw", "rectangle 10,10 390,240", folder / "2_tiny.jpg"], check=True)
        rows = json.loads(subprocess.check_output(["python3", script], input=json.dumps(dict(paths=[str(folder)], pages="", force=False)).encode()).split(b"T2:", 1)[1])["trang"]
        self.assertLessEqual(max(rows[0]["rong"], rows[0]["cao"]), 850)  # 840x380 giữ nguyên không phóng to
        self.assertGreater(rows[1]["rong"], 400)                         # 400x250 (<600px) được phóng to
        self.assertLessEqual(max(rows[1]["rong"], rows[1]["cao"]), 1000)
        self.assertTrue(rows[1]["anh"].endswith(".to.png"))

        rows_forced = json.loads(subprocess.check_output(["python3", script], input=json.dumps(dict(paths=[str(folder / "1_card.png")], pages="", force=True)).encode()).split(b"T2:", 1)[1])["trang"]
        self.assertGreater(rows_forced[0]["rong"], 1400)
        self.assertLessEqual(max(rows_forced[0]["rong"], rows_forced[0]["cao"]), 2000)
        self.assertTrue(rows_forced[0]["anh"].endswith(".to.png"))

    def test_remote_marks_iterative_union_find_and_pdfimages_dash_guard(self):
        """Raster.marks() không dính RecursionError trên chuỗi dài và pdf() bỏ qua dòng pdfimages có dấu '-'."""
        ns = {}
        exec(compile(docs._REMOTE, "<docs_remote>", "exec"), ns)
        # Dựng Raster nhân tạo 40x2400 có 1200 vạch nối chéo -> trước đây đệ quy vượt RecursionError
        r = object.__new__(ns["Raster"])
        r.w, r.h, r.scale, r.words = 40, 2400, 1.0, []
        buf = bytearray(b"\xff" * (r.w * r.h))
        for y in range(0, 2390, 2):
            x = (y // 2) % 30 + 2
            buf[y * r.w + x:y * r.w + x + 3] = b"\x00\x00\x00"
            buf[(y + 1) * r.w + x + 1:(y + 1) * r.w + x + 4] = b"\x00\x00\x00"
        r.dark = bytes(buf)
        marks = r.marks()
        self.assertIsInstance(marks, list)

        # pdfimages trả dòng có '-' ở x-ppi/y-ppi không làm lỗi pdf()
        orig_run = ns["run"]
        def fake_run(*args, **kwargs):
            if args and args[0] == "pdfimages":
                return b"page num type width height color comp bpc enc interp object ID x-ppi y-ppi size ratio\n---\n1 0 smask 100 100 gray 1 8 image no 10 0 - - 1K 1%\n"
            return orig_run(*args, **kwargs)
        ns["run"] = fake_run
        page = dict(n=1, tep=str(self.file), trang=1, tong_trang=7, loai="anh", anh=None, rong=0, cao=0, trung_voi=None, chu=None, loi=None, kieu="pdf", ghi=[], nhin=False)
        img, _ = ns["pdf"](page, str(self.file), self.root / "p1")
        self.assertIsNone(img)
        self.assertEqual(page["loai"], "chu")
