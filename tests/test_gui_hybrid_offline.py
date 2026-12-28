"""Kiểm thử offline cho GUI Lai (phong_to, auto-zoom, chống lặp micro-change, cuon_toi),
Policy-Offload tinh gate trong Desk, và bổ sung kiểm tra địa chỉ đích trong verify.py.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from t2_harness import box, screen as screen_mod
from t2_harness.desk import Desk, NEED_TINH
from t2_harness.screen import Screen, _REMOTE, _read_steps
from t2_harness.tools import SCREEN_ACTIONS, Outcome
from t2_harness.verify import VERIFY_SYSTEM

from tests.test_screen_offline import SECRET, LocalBox, launch, png, step


def _draw_scrollbar_png(*, horiz_thumb_end=260, vert_thumb_end=150):
    """Tạo ảnh 640x320 có cả thanh cuộn ngang và thanh cuộn dọc rõ nét giống test_thanh_cuon_ngang."""
    shapes = [
        # Khung chính + thanh cuộn ngang (rãnh 41..499, y=283..294)
        ("#828282", "40,60 500,61"),
        ("#fafafa", "41,62 499,268"),
        ("#404040", "41,269 499,270"),
        ("#fafafa", "41,271 499,281"),
        ("#828282", "40,282 500,282"),
        ("#b3b3b3", "41,283 499,294"),
        ("#ffffff", f"41,283 {horiz_thumb_end},283"),
        ("#d9d9d9", f"41,284 {horiz_thumb_end},293"),
        ("#828282", f"41,294 {horiz_thumb_end},294"),
        ("#ffffff", "40,295 500,295"),
        # Thanh cuộn dọc bên phải (rãnh x=502..513, y=62..268)
        ("#828282", "501,60 501,269"),
        ("#b3b3b3", "502,62 513,268"),
        ("#ffffff", f"502,62 502,{vert_thumb_end}"),
        ("#d9d9d9", f"503,62 512,{vert_thumb_end}"),
        ("#828282", f"513,62 513,{vert_thumb_end}"),
        ("#828282", "514,60 514,269"),
    ]
    cmd = ["convert", "-size", "640x320", "xc:#d9d9d9"]
    for mau, hinh in shapes:
        cmd += ["-fill", mau, "-draw", "rectangle " + hinh]
    return subprocess.run([*cmd, "png:-"], capture_output=True, check=True).stdout


def _png_size(data: bytes) -> tuple[int, int]:
    return struct.unpack_from(">II", data, 16)


def _micro_change_png(base_value: int, toggle: bool, width: int = 320, height: int = 160) -> bytes:
    """Đổi một mảng nhỏ ~0.15% số điểm (vượt still() nhưng <0.5%) để mô phỏng vòng lặp micro-change."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    grid = [bytearray([base_value] * width) for _ in range(height)]
    if toggle:
        # 14x14 px ở cỡ gốc -> ~49 điểm ở cỡ nửa -> ~0.38% (vượt ngưỡng still() 40 điểm nhưng <0.5%)
        # Vùng 14x10 px: ~35 điểm nhưng tạo thành hình vuông 7x5 (không phải vạch dọc 1px) -> still()=False, pct ~0.27% < 0.5%
        for r in range(70, 80):
            for c in range(150, 164):
                grid[r][c] = 255 - base_value
    raw = b"".join(b"\0" + bytes(r) for r in grid)
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class _CustomHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/v1/screenshot" or self.headers.get("Authorization") != "Bearer " + SECRET:
            return self.reply(403, b"")
        return self.reply(200, self.server.image_fn())

    def do_POST(self):
        if self.path != "/v1/action" or self.headers.get("Authorization") != "Bearer " + SECRET:
            return self.reply(403, b"")
        action = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.actions.append(action)
        if self.server.on_action:
            self.server.on_action(action)
        self.reply(200, b'{"ok":true}')


class HybridValidationAndVerifyTest(unittest.TestCase):
    def test_verify_system_checks_viec_target_address(self):
        self.assertIn("địa chỉ đích (trang, action, url)", VERIFY_SYSTEM)
        self.assertIn("giả mạo", VERIFY_SYSTEM)

    def test_read_steps_phong_to_and_cuon_toi(self):
        self.assertIn("phong_to", SCREEN_ACTIONS)
        self.assertIn("cuon_toi", SCREEN_ACTIONS)

        good, err = _read_steps([
            dict(loai="phong_to", x=200, y=300, chu=""),
            dict(loai="phong_to", x=100, y=150, chu="500,600"),
            dict(loai="phong_to", x=100, y=150, x2=400, y2=450, chu=""),
            dict(loai="cuon_toi", x=500, y=500, chu="dau"),
            dict(loai="cuon_toi", x=500, y=500, chu="cuối"),
            dict(loai="cuon_toi", x=500, y=500, chu="trai"),
            dict(loai="cuon_toi", x=500, y=500, chu="phải"),
            dict(loai="cuon_toi", x=500, y=500, chu="50"),
            dict(loai="cuon_toi", x=500, y=500, chu="75%"),
            dict(loai="cuon_toi", x=500, y=500, chu="0"),
            dict(loai="cuon_toi", x=500, y=500, chu="0%"),
            dict(loai="cuon_toi", x=500, y=500, chu="100"),
            dict(loai="cuon_toi", x=500, y=500, chu="100%"),
        ])
        self.assertEqual(err, "")
        self.assertEqual([s["chu"] for s in good], ["", "500,600", "400,450", "dau", "cuoi", "trai", "phai", "50", "75", "dau", "dau", "cuoi", "cuoi"])

        for bad, expected in (
            (dict(loai="phong_to", x=100, y=100, chu="100,300"), "góc đối khác"),
            (dict(loai="phong_to", x=100, y=100, chu="1200,300"), "0..1000"),
            (dict(loai="phong_to", x=100, y=100, chu="abc"), "0..1000"),
            (dict(loai="cuon_toi", x=500, y=500, chu="giua"), "dau, cuoi, trai, phai"),
            (dict(loai="cuon_toi", x=500, y=500, chu="150%"), "0..100"),
        ):
            _, err = _read_steps([bad])
            self.assertIn(expected, err, (bad, err))


@unittest.skipUnless(shutil.which("convert"), "cần ImageMagick")
class HybridRemoteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        try:
            self.server = HTTPServer(("127.0.0.1", 0), _CustomHandler)
        except PermissionError:
            self.server = SimpleNamespace(server_port=12345)
        else:
            self.addCleanup(self.server.server_close)
            thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(self.server.shutdown)
        self.server.actions = []
        self.server.on_action = None
        self.server.color = 250
        self.server.image_fn = lambda: png(self.server.color)
        self.goc = f"http://127.0.0.1:{self.server.server_port}"
        (self.root / ".token").write_text(SECRET)
        (self.root / "man_hinh.py").write_text(_REMOTE)
        self.box = LocalBox(self.root, self.server)

    def _run_remote(self, steps, **options):
        req = dict(channel=dict(kind="http", goc=self.goc, token=str(self.root / ".token")),
                   buoc=steps, start=options.pop("start", 2), thay=options.pop("thay", 1), **options)
        path = self.root / "req.json"
        path.write_text(json.dumps(req))
        done = launch(self.server, self.root / "man_hinh.py", path, 15)
        self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)
        return json.loads(done.stdout)

    def test_phong_to_explicit_and_default_no_idle_bump(self):
        # Đưa vào ảnh khung 1 để kiểm ref không bị mất sau phong_to
        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")
            self.assertIsNotNone(screen)
            first = await screen.first()
            self.assertEqual(len(first.images), 1)
            screen.seen = screen.count
            out = await screen.act({"buoc": [step("phong_to", "", 500, 500), step("phong_to", "400,400", 100, 100)]}, 60)
            self.assertTrue(out.ok, out.text)
            self.assertEqual(screen.idle, 0)
            self.assertEqual(len(out.images), 3, out.text)  # 2 ảnh phóng to + 1 ảnh cuối toàn màn hình
            shot_labels = [lbl for lbl, _ in screen.shots]
            self.assertNotIn("Ảnh 2:", shot_labels)
            self.assertNotIn("Ảnh 3:", shot_labels)
            self.assertIn("Ảnh 4:", shot_labels)
            self.assertIn("lưới tọa độ theo 0..1000", out.text)
            z1 = base64.b64decode(out.images[0].split(",")[1])
            z2 = base64.b64decode(out.images[1].split(",")[1])
            self.assertTrue(z1.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertTrue(z2.startswith(b"\x89PNG\r\n\x1a\n"))
            # Vùng 360x360 trên ảnh 320x160 là ~115x58 -> phóng to 2x thành ~230x116
            self.assertGreater(_png_size(z1)[0], 115)
            self.assertGreater(_png_size(z1)[1], 58)
            # Không ghi .gray cho ảnh phóng to
            self.assertFalse((self.root / "mh_2.gray").exists())
            self.assertFalse((self.root / "mh_3.gray").exists())
            self.assertTrue((self.root / "mh_4.gray").exists())
            # Đảm bảo phong_to đứng sau chup không bị Ảnh cuối ghi đè
            screen.seen = screen.count
            out2 = await screen.act({"buoc": [step("chup"), step("phong_to", "500,500", 200, 200)]}, 60)
            self.assertTrue(out2.ok, out2.text)
            self.assertEqual(len(out2.images), 2, out2.text)  # mh_5 (chup) + mh_6 (phong_to)
            pz = base64.b64decode(out2.images[1].split(",")[1])
            self.assertEqual(_png_size(pz), (192, 96))

        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_auto_zoom_on_second_miss_only(self):
        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")
            await screen.first()
            screen.seen = screen.count
            # Lần trượt thứ 1 (idle: 0 -> 1): KHÔNG đính kèm ảnh auto-zoom
            out1 = await screen.act({"buoc": [step("bam", "", 500, 500)]}, 60)
            self.assertEqual(len(out1.images), 1, out1.text)
            self.assertNotIn("tự động phóng to 2x", out1.text)
            self.assertEqual(screen.idle, 1)

            # Lần trượt thứ 2 ở điểm khác một chút (tránh _dead_hits ở điểm thứ 2): TỰ ĐỘNG đính kèm ảnh phóng to
            screen.seen = screen.count
            out2 = await screen.act({"buoc": [step("bam", "", 600, 500)]}, 60)
            self.assertEqual(len(out2.images), 2, out2.text)
            self.assertIn("tự động phóng to 2x", out2.text)
            self.assertEqual(screen.idle, 2)
            zoomed_bytes = base64.b64decode(out2.images[1].split(",")[1])
            self.assertTrue(zoomed_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_micro_change_loop_zooms_and_blocks_third_attempt(self):
        state = {"toggle": False}
        self.server.image_fn = lambda: _micro_change_png(250, state["toggle"])

        def on_action(action):
            if action["type"] == "click":
                state["toggle"] = not state["toggle"]

        self.server.on_action = on_action

        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")
            await screen.first()
            screen.seen = screen.count

            # Lần 1: đổi ~0.27% -> cho qua, ghi nhận _micro_streak = 1, KHÔNG cảnh báo
            out1 = await screen.act({"buoc": [step("go", "abc", 318, 331)]}, 60)
            self.assertTrue(out1.ok, out1.text)
            self.assertEqual(screen._micro_streak, 1)
            self.assertEqual(len(out1.images), 1, out1.text)
            self.assertNotIn("<0,5%", out1.text)

            # Lần 2 ở cùng điểm: tự động đính kèm ảnh phóng to + cảnh báo <0,5%
            screen.seen = screen.count
            out2 = await screen.act({"buoc": [step("go", "def", 318, 331)]}, 60)
            self.assertTrue(out2.ok, out2.text)
            self.assertEqual(screen._micro_streak, 2)
            self.assertIn("<0,5%", out2.text)
            self.assertEqual(len(out2.images), 2, out2.text)
            self.assertIn("tự động phóng to 2x", out2.text)

            # Lần 3 ở cùng điểm: bị chặn cứng bởi _dead_hits TRƯỚC khi gửi action nào mới
            before_n = len(self.server.actions)
            out3 = await screen.act({"buoc": [step("go", "ghi", 318, 331)]}, 60)
            self.assertFalse(out3.ok)
            self.assertIn("Bị từ chối", out3.text)
            self.assertEqual(len(self.server.actions), before_n)

            # Chuyển sang điểm B: không bị phạt oan, _micro_streak reset về 1 (nếu đổi nhỏ) hoặc 0
            screen.seen = screen.count
            out4 = await screen.act({"buoc": [step("go", "xyz", 700, 700)]}, 60)
            self.assertTrue(out4.ok, out4.text)
            self.assertEqual(screen._micro_streak, 1)

        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_cuon_toi_and_cuon_phai_drag_scrollbar_on_http(self):
        state = {"horiz": 260, "vert": 150}
        self.server.image_fn = lambda: _draw_scrollbar_png(horiz_thumb_end=state["horiz"], vert_thumb_end=state["vert"])

        def on_action(action):
            if action["type"] == "drag":
                if abs(action["y"] - action["to_y"]) <= 2:
                    state["horiz"] = max(80, min(495, state["horiz"] + (action["to_x"] - action["x"])))
                else:
                    state["vert"] = max(100, min(265, state["vert"] + (action["to_y"] - action["y"])))

        self.server.on_action = on_action

        # cuon_toi phai
        res_h = self._run_remote([step("cuon_toi", "phai", 390, 468)])  # 250/640, 150/320
        self.assertTrue(res_h["ok"], res_h["text"])
        self.assertEqual(len(self.server.actions), 1, res_h["text"])
        drag_h = self.server.actions[0]
        self.assertEqual(drag_h["type"], "drag")
        self.assertGreater(drag_h["to_x"], drag_h["x"])
        self.assertTrue(283 <= drag_h["y"] <= 294, drag_h)

        # cuon_phai trên HTTP GUI kéo thanh cuộn ngang thay vì Stop
        self.server.actions.clear()
        state["horiz"] = 200
        res_r = self._run_remote([step("cuon_phai", "", 390, 468)])
        self.assertTrue(res_r["ok"], res_r["text"])
        self.assertEqual(len(self.server.actions), 1, res_r["text"])
        self.assertEqual(self.server.actions[0]["type"], "drag")
        self.assertGreater(self.server.actions[0]["to_x"], self.server.actions[0]["x"])

        # cuon_toi cuoi (dọc)
        self.server.actions.clear()
        res_v = self._run_remote([step("cuon_toi", "cuoi", 390, 468)])
        self.assertTrue(res_v["ok"], res_v["text"])
        self.assertEqual(len(self.server.actions), 1, res_v["text"])
        drag_v = self.server.actions[0]
        self.assertEqual(drag_v["type"], "drag")
        self.assertGreater(drag_v["to_y"], drag_v["y"])
        self.assertTrue(502 <= drag_v["x"] <= 513, drag_v)

    def test_cuon_toi_percent_fallback_without_scrollbar(self):
        """Trang dài không có thanh cuộn (như PDF viewer dark overlay): cuon_toi '50' và '100' fallback con lăn thành công."""
        def make_page(height=700):
            rows = []
            for i in range(height):
                line, row = i // 20, bytearray(b"\xff" * 320)
                if 4 <= i % 20 < 14:
                    for k in range(12):
                        if (line * 7 + k * k + i % 20 * (k + line)) % 13 < 7:
                            row[20 + k * 20:32 + k * 20] = b"\x10" * 12
                rows.append(bytes(row))
            return rows

        def encode_rows(rows):
            def chunk(tag, data):
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
            raw = b"".join(b"\0" + r for r in rows)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, len(rows), 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

        page = make_page(700)
        state = {"top": 0}
        self.server.image_fn = lambda: encode_rows(page[state["top"]:state["top"] + 160])

        def on_action(action):
            if action["type"] == "scroll":
                state["top"] = max(0, min(len(page) - 160, state["top"] + 30 * action["dy"]))

        self.server.on_action = on_action

        res_50 = self._run_remote([step("cuon_toi", "50", 500, 500)])
        self.assertTrue(res_50["ok"], res_50["text"])
        self.assertGreater(state["top"], 0, res_50["text"])
        self.assertIn("ước lượng tới 50%", res_50["text"])

        res_100 = self._run_remote([step("cuon_toi", "cuoi", 500, 500)])
        self.assertTrue(res_100["ok"], res_100["text"])
        self.assertEqual(state["top"], len(page) - 160, res_100["text"])


class PolicyOffloadTinhGateTest(unittest.TestCase):
    def _make_desk(self, instruction: str, *, remaining: float = 300.0, texts=(), web=None, reasoned=False):
        gw = SimpleNamespace(sibling=lambda m: SimpleNamespace())
        trace = SimpleNamespace(add_reply=lambda *a, **kw: {"extra": {}})
        desk = Desk(None, web, gw, trace, instruction, time.monotonic() + remaining, decides=False, reasons=True)
        desk.texts = list(texts)
        desk.reasoned = reasoned
        return desk

    def test_blocks_once_when_policy_doc_exists_and_tinh_not_called(self):
        desk = self._make_desk("Duyệt hồ sơ.", texts=["/tmp/t2/doc.txt"])
        raw = json.dumps({"path": "/app/output/answer.json", "content": "{}"})
        first = desk.check("write_file", raw)
        self.assertEqual(first, NEED_TINH)
        # Lần 2 nếu agent cố ghi lại thì cho qua (không deadlock)
        self.assertIsNone(desk.check("write_file", raw))

    def test_blocks_when_web_or_long_output_instruction(self):
        raw = json.dumps({"path": "/app/output/answer.json", "content": "{}"})
        desk_web = self._make_desk("Xử lý yêu cầu.", web=object())
        self.assertEqual(desk_web.check("write_file", raw), NEED_TINH)

        long_instr = "Hãy xử lý các phiếu theo quy định chi tiết sau và xuất tệp /app/output/answer.json. " + ("Chi tiết quy định " * 30)
        desk_long = self._make_desk(long_instr)
        self.assertEqual(desk_long.check("write_file", raw), NEED_TINH)

    def test_does_not_block_when_reasoned_or_low_time_or_simple_copy(self):
        raw = json.dumps({"path": "/app/output/answer.json", "content": "{}"})
        self.assertIsNone(self._make_desk("Duyệt hồ sơ.", texts=["/tmp/t2/doc.txt"], reasoned=True).check("write_file", raw))
        self.assertIsNone(self._make_desk("Duyệt hồ sơ.", texts=["/tmp/t2/doc.txt"], remaining=100.0).check("write_file", raw))
        self.assertIsNone(self._make_desk("Chép mã số sang /app/output/a.txt").check("write_file", raw))
        # Ghi tệp nháp /tmp không bị chặn
        tmp_raw = json.dumps({"path": "/tmp/note.txt", "content": "abc"})
        self.assertIsNone(self._make_desk("Duyệt hồ sơ.", texts=["/tmp/t2/doc.txt"]).check("write_file", tmp_raw))
