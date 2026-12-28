"""Kiểm thử ngoại tuyến cho gói 4 cải tiến tổng quát (từ đối chiếu opus_ref_100):
1. web.py: parse <dt>/<dd> chứa <select>/<input> trả đúng giá trị đang chọn thay vì ghép mọi option.
2. verify.py: Layer 1 phát hiện mã 'Đ' có dấu khi đề/dữ liệu dùng ASCII 'D', hiển thị viec.json rỗng, và cập nhật trục 3/5.
3. desk.py + tools.py: GUI Pre-Finish Action Guard (chặn 1 lần nếu chưa bấm thao tác sau tinh).
4. docs.py: _split_crops & transcribe(..., zoom_detail=True) đính kèm 2 nửa phóng to khi đọc lại (force=True).
"""
from __future__ import annotations

import asyncio
import io
import json
import struct
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from t2_harness import decide, desk, docs, tools, verify, web
from t2_harness.box import Result
from t2_harness.tools import Outcome


def _make_png(width: int, height: int, value: int = 240) -> bytes:
    try:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (width, height), (value, value, value)).save(buf, "PNG")
        return buf.getvalue()
    except ImportError:
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
        header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        rows = (b"\0" + bytes([value, value, value]) * width) * height
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


class WebDtDdSelectTest(unittest.TestCase):
    def test_dd_with_select_reads_selected_option_only(self):
        html = """
        <html><body>
        <dl>
          <dt>Trạng thái:</dt>
          <dd><select name="TT[DH-7100]">
            <option value="DG" selected>DG</option>
            <option value="HU">HU</option>
          </select></dd>
          <dt>Ghi chú</dt>
          <dd>Khách hàng ưu tiên</dd>
          <dt>Mã kho</dt>
          <dd><input type="text" name="kho" value="KHO-HN"></dd>
        </dl>
        </body></html>
        """
        ns: dict = {"__file__": "/tmp/web.py"}
        exec(web._LIB, ns)
        parsed = ns["page"](html)
        cap = parsed["cap"]
        self.assertEqual(cap["Trạng thái"], "DG")
        self.assertEqual(cap["Ghi chú"], "Khách hàng ưu tiên")
        self.assertEqual(cap["Mã kho"], "KHO-HN")


class _LocalStageBox:
    def __init__(self, root: Path):
        self.root = root

    async def run(self, command: str, timeout: int = 12, inline: int = 48_000) -> Result:
        import subprocess
        proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=timeout)
        return Result(proc.returncode, proc.stdout + proc.stderr)


class VerifyGeneralChecksTest(unittest.IsolatedAsyncioTestCase):
    async def test_detects_vn_d_code_mismatch_and_empty_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "ra"
            out_dir = stage / "app" / "output"
            out_dir.mkdir(parents=True)
            (out_dir / "answer.json").write_text(
                json.dumps({"hop_le": ["GPKD", "HĐTT"], "het_han": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            plan = root / "viec.json"
            plan.write_text("[]", encoding="utf-8")
            ops = root / "thao_tac.sh"
            box = _LocalStageBox(root)

            # Đề dùng mã ASCII HDTT -> phải cảnh báo HĐTT (nhưng không fatal)
            info = await verify._inspect_staged(
                box,
                stage=str(stage),
                plan=str(plan),
                ops=str(ops),
                code="print(1)",
                instruction="Phân loại các mã hồ sơ GPKD, BCTC, HDTT, CCNL.",
                data="Danh mục: HDTT",
            )
            self.assertIsNotNone(info)
            self.assertFalse(info["fatal"])
            self.assertTrue(any("HĐTT" in x and "HDTT" in x for x in info["hard_issues"]), info["hard_issues"])
            self.assertIn("VIEC.JSON (0 việc - RỖNG)", info["snapshot_text"])

            # Nếu chính đề bài dùng HĐTT -> KHÔNG báo lỗi oan
            info_ok = await verify._inspect_staged(
                box,
                stage=str(stage),
                plan=str(plan),
                ops=str(ops),
                code="print(1)",
                instruction="Phân loại các mã hồ sơ GPKD, BCTC, HĐTT, CCNL.",
                data="Danh mục: HDTT",
            )
            self.assertIsNotNone(info_ok)
            self.assertEqual(info_ok["hard_issues"], [])

    def test_verify_system_and_decide_system_contain_general_rules(self):
        self.assertIn("gãy sau dấu gạch nối", verify.VERIFY_SYSTEM)
        self.assertIn("tên sheet Excel", verify.VERIFY_SYSTEM)
        self.assertIn("thêm dòng con", verify.VERIFY_SYSTEM)
        self.assertIn("gãy mã sau dấu gạch nối", decide.SYSTEM)


class GuiFinishGuardTest(unittest.IsolatedAsyncioTestCase):
    def _make_desk(self, remaining: float = 300.0):
        gw = SimpleNamespace(sibling=lambda m: SimpleNamespace())
        trace = SimpleNamespace(add_reply=lambda *a, **kw: {"extra": {}})
        return desk.Desk(None, None, gw, trace, "Xử lý đơn trên ERP.", time.monotonic() + remaining, decides=False, reasons=True)

    async def test_blocks_finish_once_after_tinh_until_gui_action(self):
        d = self._make_desk(remaining=300.0)
        d.reasoned = True
        d.gui_acted = False
        d.gui_acted_after_tinh = False

        # Chưa bấm thao tác sau tinh -> chặn finish lần 1
        self.assertEqual(d.check("finish", "{}"), desk.GUI_FINISH_GUARD)
        # Gọi finish lần 2 (nếu thực sự không cần thao tác) -> cho qua
        self.assertIsNone(d.check("finish", "{}"))

        # Khi còn <= 60s -> không chặn
        d_late = self._make_desk(remaining=45.0)
        d_late.reasoned = True
        self.assertIsNone(d_late.check("finish", "{}"))

    async def test_execute_man_hinh_sets_gui_acted_after_tinh(self):
        d = self._make_desk(remaining=300.0)
        d.reasoned = True
        fake_screen = SimpleNamespace(
            act=mock.AsyncMock(return_value=Outcome("1 bam: đổi 5%", ok=True)),
            blocks=lambda cmd: None,
            idle=0,
        )
        raw = json.dumps({"ghi_lai": "ok", "buoc": [{"loai": "bam", "x": 100, "y": 200, "chu": ""}]})
        out = await tools.execute(None, "man_hinh", raw, 60.0, screen=fake_screen, desk=d)
        self.assertTrue(out.ok)
        self.assertTrue(d.gui_acted)
        self.assertTrue(d.gui_acted_after_tinh)
        self.assertIsNone(d.check("finish", "{}"))


class DocsZoomDetailTest(unittest.IsolatedAsyncioTestCase):
    def test_split_crops_sizes(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("cần Pillow")
        crops = docs._split_crops(_make_png(400, 600))
        self.assertEqual(len(crops), 2)
        self.assertEqual([lbl for lbl, _ in crops], ["nửa trên", "nửa dưới"])
        self.assertTrue(all(data.startswith(b"\x89PNG\r\n\x1a\n") for _, data in crops))
        self.assertEqual(docs._split_crops(_make_png(200, 200)), [])

    async def test_transcribe_zoom_detail_attaches_crops(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("cần Pillow")
        seen_counts = []

        class FakeGw:
            async def chat(self, messages, tools_arg, **kwargs):
                img_parts = [p for p in messages[1]["content"] if p.get("type") == "image_url"]
                seen_counts.append(len(img_parts))
                return SimpleNamespace(
                    content=json.dumps({"trang": [{"so": 1, "noi_dung": "ok"}]}),
                    finish_reason="stop",
                )

        img = _make_png(400, 600)
        await docs.transcribe(FakeGw(), [(1, img)], time.monotonic() + 30, zoom_detail=False)
        await docs.transcribe(FakeGw(), [(1, img)], time.monotonic() + 30, zoom_detail=True)
        self.assertEqual(seen_counts, [1, 3])
