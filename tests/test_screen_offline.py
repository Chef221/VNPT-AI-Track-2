"""Chạy script thật trong thư mục tạm, chỉ dùng HTTP trên loopback."""
import asyncio
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from t2_harness import box, screen as screen_mod
from t2_harness.history import History, _image_tokens
from t2_harness.screen import Screen, _REMOTE
from t2_harness.tools import Outcome, SCREEN_TOOLS, execute


def png(value, width=320, height=160):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = (b"\0" + bytes([value]) * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def picture(rows):
    """Ảnh xám từ các hàng điểm ảnh rộng 320."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, len(rows), 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + r for r in rows))) + chunk(b"IEND", b""))


def step(loai, chu="", x=0, y=0):
    return dict(loai=loai, x=x, y=y, chu=chu)


SECRET = "gia-lap-bi-mat"


class Handler(BaseHTTPRequestHandler):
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
        if self.server.page:
            return self.reply(200, picture(self.server.page[self.server.top:self.server.top + 160]))
        self.reply(200, png(self.server.color))

    def do_POST(self):
        if self.path != "/v1/action" or self.headers.get("Authorization") != "Bearer " + SECRET:
            return self.reply(403, b"")
        action = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.actions.append(action)
        if action["type"] == "double_click":
            self.server.color = 128
        elif action["type"] == "scroll" and self.server.page:
            height, view = len(self.server.page), 160
            self.server.top = max(0, min(height - view, self.server.top + self.server.notch * action["dy"]))
        elif action["type"] != "scroll" and not getattr(self.server, "still", False):
            self.server.color = 255 - self.server.color
        if self.server.fail:
            return self.reply(500, SECRET.encode())
        self.reply(200, b'{"ok":true}')


# Sandbox cấm TCP. Giữ nguyên cả HTTPConnection và BaseHTTPRequestHandler, truyền byte qua hai pipe.
_PIPE_CLIENT = """
import os, runpy, socket, sys
class Stream:
    def makefile(self, *args):
        return os.fdopen(os.dup(int(os.environ["READ"])), "rb")
    def sendall(self, data):
        os.write(int(os.environ["WRITE"]), data)
    def setsockopt(self, *args):
        pass
    def close(self):
        pass
def connect(addr, *args):
    assert addr == ("127.0.0.1", 12345)
    return Stream()
socket.create_connection = connect
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def launch(server, script, path, timeout, env=None):
    cmd = [sys.executable, "-B", str(script), str(path)]
    opts = dict(capture_output=True, text=True, timeout=timeout, check=True)
    if isinstance(server, HTTPServer):
        return subprocess.run(cmd, env=env, **opts)
    request, send = os.pipe()
    receive, reply = os.pipe()
    stream = SimpleNamespace(makefile=lambda *args: os.fdopen(os.dup(request), "rb"),
                             sendall=lambda data: os.write(reply, data))

    def serve():
        while True:
            handler = Handler(stream, ("127.0.0.1", 0), server)
            if not handler.raw_requestline:
                return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        env = dict(env or os.environ, READ=str(receive), WRITE=str(send))
        return subprocess.run([*cmd[:2], "-c", _PIPE_CLIENT, *cmd[2:]], env=env,
                              pass_fds=(receive, send), **opts)
    finally:
        os.close(send)
        os.close(receive)
        thread.join()
        os.close(request)
        os.close(reply)


class LocalBox:
    def __init__(self, root, server=None):
        self.root = root
        self.server = server
        self.outputs = []

    async def write(self, path, content):
        if path.endswith(".json"):
            content = content.replace("/app/.token", str(self.root / ".token"))
        Path(path).write_text(content)
        return box.Result(0, "")

    async def run(self, cmd, timeout, inline=0):
        if cmd.startswith("for p "):
            return box.Result(0, "/app/.token\n")
        if cmd.startswith("cd "):
            return box.Result(subprocess.run(["bash", "-c", cmd]).returncode, "")
        done = launch(self.server, self.root / "man_hinh.py", self.root / "man_hinh.json", timeout)
        self.outputs.append(done.stdout + done.stderr)
        return box.Result(done.returncode, done.stdout.replace(str(self.root / ".token"), "/app/.token"))

    async def fetch(self, path, max_bytes):
        return Path(path).read_bytes()


@unittest.skipUnless(shutil.which("convert"), "cần ImageMagick")
class RemoteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        try:
            self.server = HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.server = SimpleNamespace(server_port=12345)
        else:
            self.addCleanup(self.server.server_close)
            thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(self.server.shutdown)
        self.server.actions, self.server.color, self.server.fail = [], 0, False
        self.server.page, self.server.top, self.server.notch = [], 0, 30
        self.goc = "http://127.0.0.1:%d" % self.server.server_port
        self.actions = self.server.actions
        self.box = LocalBox(self.root, self.server)
        (self.root / ".token").write_text(SECRET)
        (self.root / "ref.png").write_bytes(png(0))
        (self.root / "man_hinh.py").write_text(_REMOTE)
        self.shown(1, 0)

    def shown(self, number, value):
        """Ảnh model đã xem: chỉ bản xám cỡ nửa và cỡ gốc được dùng để so."""
        (self.root / f"mh_{number}.gray").write_bytes(struct.pack(">IIii", 320, 160, -1, -1) + zlib.compress(bytes([value]) * (160 * 80 + 320 * 160)))

    def invoke(self, *steps, **options):
        req = dict(channel=dict(kind="http", goc=self.goc, token=str(self.root / ".token")),
                   buoc=steps, thay=1, start=2, **options)
        path = self.root / "req.json"
        path.write_text(json.dumps(req))
        env = dict(os.environ, http_proxy="http://127.0.0.1:1", no_proxy="")
        done = launch(self.server, self.root / "man_hinh.py", path, 15, env)
        self.assertNotIn(SECRET, done.stdout + done.stderr)
        self.assertEqual(len(done.stdout.splitlines()), 1)
        return json.loads(done.stdout)

    def test_x11_dan_va_lat_trang(self):
        for name, cmd in (("import", 'cat "$ROOT/ref.png"'), ("xdotool", 'echo "$*" >> "$ROOT/keys"'),
                          ("xclip", 'test "$*" = "-selection clipboard" && cat > "$ROOT/clip"')):
            tool = self.root / name
            tool.write_text('#!/bin/sh\ntest "$DISPLAY" = :93 || exit 1\n' + cmd + "\n")
            tool.chmod(0o755)
        path = self.root / "req.json"
        path.write_text(json.dumps(dict(channel=dict(kind="x11", display=":93"), start=1,
                                        buoc=[step("go", "a\u0301\nở", 500, 500), step("phim", "Page_Down")])))
        env = dict(os.environ, ROOT=str(self.root), PATH=f"{self.root}:{os.environ['PATH']}")
        done = subprocess.run([sys.executable, "-B", self.root / "man_hinh.py", path], capture_output=True,
                              env=env, text=True, timeout=12, check=True)
        self.assertTrue(json.loads(done.stdout)["ok"], done.stdout)
        self.assertEqual((self.root / "clip").read_text(), "á\nở")
        self.assertEqual((self.root / "keys").read_text().splitlines(), [
            "mousemove 160 80 click 1", "key ctrl+End", "key ctrl+shift+Home", "key BackSpace", "key ctrl+v", "key Next"])

    def test_het_gio(self):
        result = self.invoke(step("bam"), step("bam"), limit=0)
        self.assertIn("1: DỪNG, hết giờ", result["text"])
        self.assertEqual(result["xong"], 0)
        self.assertFalse(self.actions)

    def test_go_va_phim(self):
        result = self.invoke(step("go", "a\u0301\nớ", 250, 1000), step("phim", "Page_Down", 444, 333))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.actions, [
            dict(type="click", x=80, y=159), dict(type="key", keys=["ctrl", "a"]),
            dict(type="key", keys=["BackSpace"]), dict(type="type", text="á\nớ"),
            dict(type="key", keys=["PageDown"])])

    def test_dung_truoc_khi_bam(self):
        result = self.invoke(step("bam"), step("bam_dup", x=800), step("go"))
        self.assertFalse(result["ok"])
        self.assertIn("2 bam_dup (800,0): DỪNG, chưa bấm", result["text"])
        self.assertEqual(result["xong"], 1)
        self.assertEqual(self.actions, [dict(type="click", x=0, y=0)])
        self.assertEqual(Path(result["paths"][-1]).read_bytes(), png(255))

    def test_lat_cung_nut_va_bo_anh_trung(self):
        click = step("bam", x=750, y=500)
        result = self.invoke(click, step("chup"), step("chup"), click, step("chup"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.actions), 2)
        self.assertIn("3 chup: như ảnh 2", result["text"])
        self.assertIn("ảnh 3, giống hệt ảnh 1 đã xem", result["text"])
        self.assertEqual([Path(p).read_bytes() for p in result["paths"]], [png(255), png(0)])

    def test_toi_da_tam_anh_van_co_anh_cuoi(self):
        steps = [step("bam"), step("chup")] * 8
        result = self.invoke(*steps, step("bam_dup"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["paths"]), 8)
        self.assertEqual(Path(result["paths"][-1]).read_bytes(), png(128))

    def test_khong_cuon_duoc(self):
        """Cuộn không ăn thì bỏ các bước cuộn cùng chỗ cùng chiều, vẫn làm bước cuộn ở chỗ khác."""
        result = self.invoke(step("cuon_xuong", "22"), step("chup"), step("cuon_xuong", "5"), step("chup"),
                             step("cuon_xuong", "3", 900, 900), step("cuon_len", "1"))
        self.assertIn("bỏ bước 2–3 vì không cuộn thêm được", result["text"])
        self.assertEqual([a["dy"] for a in self.actions], [10, 10, 2, 3, -1])
        self.assertIn("Không cuộn thêm được ở đây: đã tới cuối, hoặc", result["text"])
        self.assertFalse(result["doi"])

    def long_page(self, height):
        """Trang dài: mỗi 20 điểm một dòng chữ khác nhau."""
        rows = []
        for i in range(height):
            line, row = i // 20, bytearray(b"\xff" * 320)
            if 4 <= i % 20 < 14:
                for k in range(12):
                    if (line * 7 + k * k + i % 20 * (k + line)) % 5 < 3:  # các hàng của một dòng chữ khác nhau như chữ thật
                        row[20 + k * 20:32 + k * 20] = b"\x10" * 12
                row[270:270 + line % 40] = b"\x10" * (line % 40)
            rows.append(bytes(row))
        self.server.page = rows

    def test_doc_het(self):
        self.long_page(700)
        result = self.invoke(step("doc_het", x=500, y=500))
        self.assertTrue(result["ok"], result)
        self.assertIn("đã tới cuối", result["text"])
        self.assertEqual(self.server.top, 540)
        kept = [t for t in range(0, 541, 30) if any(Path(p).read_bytes() == picture(self.server.page[t:t + 160]) for p in result["paths"])]
        self.assertEqual((kept[0], kept[-1]), (0, 540))
        again = self.invoke(step("doc_het", x=500, y=500))  # đang ở cuối thì vẫn đọc từ đầu
        self.assertEqual(Path(again["paths"][0]).read_bytes(), picture(self.server.page[:160]))
        self.assertEqual(len(again["paths"]), len(result["paths"]))
        self.assertTrue(all(b - a <= 150 for a, b in zip(kept, kept[1:])), kept)  # hai ảnh liền nhau luôn có phần chung
        self.server.top = 535  # nấc dò sát cuối chỉ trôi được một phần
        near = self.invoke(step("doc_het", x=500, y=500))
        kept = [t for t in range(0, 541, 30) if any(Path(p).read_bytes() == picture(self.server.page[t:t + 160]) for p in near["paths"])]
        self.assertTrue(kept[0] == 0 and all(b - a <= 150 for a, b in zip(kept, kept[1:])), kept)
        # Tài liệu chỉ dài hơn khung một chút, rồi còn bước sau: đoạn cuối vẫn phải có ảnh. Hết chỗ chứa ảnh thì dừng ở đoạn kế, không nhảy qua.
        for height, notch, room, want in ((180, 30, 8, [0, 20]), (700, 90, 2, [0, 90]), (700, 30, 1, [0])):
            self.long_page(height)
            self.server.top, self.server.notch = 5, notch
            steps = [step("doc_het", x=500, y=500)] + [step("cuon_len", "1", 500, 500)] * (room == 8)
            paths = self.invoke(*steps, cho=room)["paths"]
            self.assertEqual([t for t in range(height - 159) if any(Path(p).read_bytes() == picture(self.server.page[t:t + 160]) for p in paths)], want)

    def test_cuon_khong_ghi_so_nac(self):
        """Không ghi số nấc thì trôi gần một khung, vẫn còn phần chung với khung trước."""
        self.long_page(700)
        result = self.invoke(step("cuon_xuong", x=500, y=500))
        self.assertTrue(80 < self.server.top < 150, self.server.top)
        self.assertNotIn("nhảy qua", result["text"])
        self.assertEqual([a["dy"] for a in self.actions][0], 1)

    def test_doc_het_chua_het(self):
        self.long_page(4000)
        result = self.invoke(step("doc_het", x=500, y=500))
        self.assertEqual(len(result["paths"]), 8)
        self.assertIn("CHƯA tới cuối", result["text"])
        top = self.server.top
        onward = self.invoke(step("doc_het", "tiep", 500, 500))
        self.assertGreater(self.server.top, top)
        first = [t for t in range(top + 30, top + 160, 30) if Path(onward["paths"][0]).read_bytes() == picture(self.server.page[t:t + 160])]
        self.assertTrue(first, "ảnh đầu của lần đọc tiếp phải nối vào ảnh cuối đã xem")
        self.server.top = 0
        self.assertIn("có thể đã nhảy qua một đoạn", self.invoke(step("cuon_xuong", "9", 500, 500))["text"])

    def test_con_tro_chuot_khong_tinh_la_doi(self):
        """Kênh HTTP vẽ con trỏ chuột vào ảnh: bấm trượt chỉ dời con trỏ thì vẫn là không đổi."""
        remote = {"__file__": str(self.root / "man_hinh.py"), "__name__": "thu"}
        with patch.object(sys, "argv", ["x", str(self.root / "rong.json")]):
            (self.root / "rong.json").write_text("{}")
            exec(_REMOTE.rsplit("\ntry:\n", 1)[0], remote)
        blank = [bytes(b"\xff" * 320) for _ in range(160)]
        def frame(x, y):
            rows = [bytearray(r) for r in blank]
            for i in range(16):
                rows[y + i][x - 2:x + 12] = b"\0" * 14
            return remote["Frame"](picture(list(map(bytes, rows))), (x, y))
        a, b = frame(100, 60), frame(200, 90)
        self.assertEqual(b.spots(a), [])
        self.assertFalse(remote["moved"](b, a, (100, 60)))
        b.tip = a.tip = None
        self.assertGreater(len(b.spots(a)), 50)

    def test_phim(self):
        for keys, sent in (("ctrl+-", ["ctrl", "-"]), ("ctrl++", ["ctrl", "="]), ("f5", ["F5"]), ("Control + Shift+end", ["ctrl", "Shift", "End"]), ("Next", ["PageDown"])):
            self.actions.clear()
            self.assertTrue(self.invoke(step("phim", keys))["ok"])
            self.assertEqual(self.actions, [dict(type="key", keys=sent)])
        self.assertIn("không hiểu phím", self.invoke(step("phim", "xin chào"))["text"])

    def test_loi_khong_gui_lai(self):
        self.server.fail = True
        result = self.invoke(step("keo", "1000,250", 500, 500), step("bam"))
        self.assertFalse(result["ok"])
        self.assertIn("1: đã gửi 1 lệnh, chưa rõ kết quả (HTTP 500)", result["text"])
        self.assertEqual(result["xong"], 1)
        self.assertEqual(self.actions, [dict(type="drag", x=160, y=80, to_x=319, to_y=40)])
        self.assertEqual(Path(result["paths"][-1]).read_bytes(), png(255))

    def test_do_va_giu_anh_tham_chieu(self):
        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")
            self.assertIsNotNone(screen)
            first = await screen.first()
            self.assertEqual((len(first.images), first.labels), (1, ["Ảnh 1:"]))
            screen.seen = screen.count
            self.server.color = 255
            result = await screen.act({"buoc": [step("bam")]}, 60)
            self.assertFalse(result.ok)
            self.assertFalse(self.actions)
            self.assertNotEqual(first.images, result.images)
            self.assertEqual(result.labels, ["Ảnh 2:"])
            self.assertIn("Chưa gửi bước 1", result.text)
            # kiem: đúng thì đi tiếp, sai thì dừng trước bước không hoàn tác được. Màn hình model vừa xem thì không hỏi lại.
            screen.seen, asked = screen.count, []
            async def look(image, claim):
                asked.append((image, claim))
                return "" if len(asked) == 1 else "đang là phiếu PC-09"
            screen.look = look
            steps = [step("kiem", "danh sách"), step("bam"), step("kiem", "phiếu PC-07"), step("bam"), step("chup"), step("kiem", "phiếu PC-08"), step("bam_dup")]
            result = await screen.act({"buoc": steps}, 60)
            self.assertFalse(result.ok)
            self.assertEqual(asked, [(png(0), "phiếu PC-07"), (png(255), "phiếu PC-08")])
            self.assertEqual([a["type"] for a in self.actions], ["click", "click"])
            for text in ("1 kiem: bỏ qua", "3 kiem: đúng", "6 kiem: DỪNG. đang là phiếu PC-09", "Ảnh cuối: như ảnh 3", "Dấu cộng đỏ", "Chưa gửi bước 7"):
                self.assertIn(text, result.text)
            self.assertEqual(result.labels, ["Ảnh 3:"])
            self.assertNotEqual(base64.b64decode(result.images[0].split(",")[1]), png(255))  # có dấu ở chỗ vừa bấm
            # Màn hình tự đổi sau khi model xem thì vẫn phải kiểm. Lần gọi sau trong cùng phản hồi vẫn trả ảnh có dấu của chính nó.
            screen.seen, self.server.color, asked[:] = screen.count, 128, [0]
            result = await screen.act({"buoc": [step("kiem", "phiếu PC-07"), step("phim", "Return")]}, 60)
            self.assertEqual((len(asked), len(self.actions)), (2, 2), result.text)
            screen.seen = screen.count
            await screen.act({"buoc": [step("chup")]}, 60)
            with patch.object(self.server, "still", True, create=True):
                result = await screen.act({"buoc": [step("bam"), step("kiem", "phiếu PC-07")]}, 60)
            self.assertIn("Dấu cộng đỏ", result.text)
            self.assertEqual(len(result.images), 1, result.text)
            del self.actions[2:]
            screen.look = None  # model chưa thấy ảnh cuối, và không gọi được model kiểm thì không được bấm tiếp
            self.assertIn("không kiểm được ảnh", (await screen.act({"buoc": [step("kiem", "a"), step("bam")]}, 60)).text)
            self.assertEqual(len(self.actions), 2)
            self.assertNotIn(SECRET, "".join(self.box.outputs))
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())


@unittest.skipUnless(shutil.which("convert"), "cần ImageMagick")
class FrameTest(unittest.TestCase):
    """So khung trên ảnh có chữ thật."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        (Path(folder.name) / "yc.json").write_text('{"limit": 60}')
        cls.mod = {"__file__": folder.name + "/man_hinh.py", "__name__": "man_hinh"}
        with patch.object(sys, "argv", ["man_hinh.py", folder.name + "/yc.json"]):
            exec(_REMOTE.rsplit("\ntry:\n    print(json.dumps(main()", 1)[0], cls.mod)
        cls.mod["http_mode"] = False

    def draw(self, *shapes, size="640x320"):
        """shapes: (x, y, chữ) hoặc (x, y, chữ, màu chữ, màu nền của dòng), hoặc chuỗi lệnh vẽ của ImageMagick."""
        cmd = ["convert", "-size", size, "xc:white", "-pointsize", "13"]
        for shape in shapes:
            if isinstance(shape, str):
                cmd += ["-fill", "none", "-stroke", "black", "-draw", shape, "-stroke", "none"]
                continue
            x, y, text, *color = shape
            if color:
                cmd += ["-fill", color[1], "-draw", f"rectangle 0,{y - 12} 400,{y + 11}"]
            cmd += ["-fill", color[0] if color else "black", "-annotate", f"+{x}+{y + 5}", text]
        return self.mod["Frame"](subprocess.run([*cmd, "png:-"], capture_output=True, check=True).stdout)

    def test_dong_khac_mot_chu_so(self):
        moved = self.mod["moved"]
        rows = lambda codes, chosen="": self.draw(*((20, 40 + 24 * i, c, *(("white", "#4a6984") if c == chosen else ())) for i, c in enumerate(codes)))
        codes = [f"PC-2026-00{n}" for n in range(11, 20)]
        old, shifted = rows(codes), rows(codes[:2] + codes[3:])
        for x in (30, 60, 100):  # bấm đầu mã hay cuối mã cũng phải nhận ra
            for i in range(8):
                self.assertEqual(moved(shifted, old, (x, 40 + 24 * i)), i >= 2, (x, i))
        for code in codes[::4]:  # dòng được tô chọn vẫn là dòng đó, bấm lệch vài điểm cũng vậy
            for off in (-7, 0, 7):
                self.assertFalse(moved(rows(codes, code), old, (60, 40 + off + 24 * codes.index(code))), (code, off))

    def test_nut_lap_lai_moi_dong(self):
        """Nút Xem ở dòng nào cũng như nhau, nên phải nhìn chữ bên trái của dòng."""
        moved = self.mod["moved"]
        names = ["Văn phòng phẩm", "Tiếp khách", "Thuê xe", "Sửa máy in", "Vé tàu"]
        def table(order, done="", chosen=""):
            cells = []
            for i, n in enumerate(order):
                color = ("white", "#4a6984") if n == chosen else ()
                cells += [(20, 40 + 30 * i, f"PC-0{n}", *color)] + [(x, 40 + 30 * i, t, *color[:1]) if not color else (x, 40 + 30 * i, t) for x, t in ((110, names[n % 5]), (260, "Đã duyệt" if n == done else "Chờ duyệt"), (380, "Xem"))]
            return self.draw(*cells)
        old = table([11, 12, 13, 14, 15, 16])
        for i in range(5):
            self.assertFalse(moved(table([11, 12, 13, 14, 15, 16], done=11 + i), old, (390, 40 + 30 * i)), i)  # trạng thái đổi tại chỗ
            self.assertEqual(moved(table([11, 13, 14, 15, 16]), old, (390, 40 + 30 * i)), i >= 1, i)

    def test_thanh_cuon_ngang(self):
        """Giữa mép tài liệu và thanh cuộn có một dải trống trông như thanh cuộn. Tay kéo ngắn hơn rãnh thì khung còn phần khuất."""
        def khung(tay_keo):
            to = [("#828282", "40,60 500,61"), ("#fafafa", "41,62 499,268"), ("#404040", "41,269 499,270"), ("#fafafa", "41,271 499,281"), ("#828282", "40,282 500,282"),
                  ("#b3b3b3", "41,283 499,294"), ("#ffffff", f"41,283 {tay_keo},283"), ("#d9d9d9", f"41,284 {tay_keo},293"), ("#828282", f"41,294 {tay_keo},294"), ("#ffffff", "40,295 500,295")]
            cmd = ["convert", "-size", "640x320", "xc:#d9d9d9"]
            for mau, hinh in to:
                cmd += ["-fill", mau, "-draw", "rectangle " + hinh]
            return self.mod["Frame"](subprocess.run([*cmd, "png:-"], capture_output=True, check=True).stdout)
        spots = [y for _, y in self.mod["bar"](khung(260), 250, 150, True)]
        self.assertEqual((len(spots), 284 <= spots[1] <= 293), (2, True), spots)
        self.assertEqual([self.mod["wider"](khung(260), x, 150) for x in (150, 255, 400)], [True] * 3)
        self.assertFalse(self.mod["wider"](khung(499), 250, 150))

    def test_sua_ngay_tren_dong(self):
        """Bảng có ô chọn và ô nhập trên từng dòng: vừa đổi ô chọn của dòng thì vẫn là dòng đó, còn danh sách dồn dòng thì phải biết."""
        moved = self.mod["moved"]
        def grid(rows, state={}, code={}):
            cells = []
            for i, (ma, ten, ngay) in enumerate(rows):
                y = 40 + 34 * i
                cells += [(12, y, ma), (80, y, ten), (200, y, ngay), (290, y, "Phép năm"), (372, y, state.get(ma, "CD")), f"rectangle 366,{y - 11} 402,{y + 11}",
                          f"rectangle 420,{y - 11} 520,{y + 11}", *([(424, y, code[ma])] if ma in code else [])]
            return self.draw(*cells)
        a, b, c, d = ("NP-11", "Hồ Uyên", "25/08"), ("NP-12", "Mỹ Ngọc", "09/09"), ("NP-13", "Bảo Quyên", "07/09"), ("NP-14", "Thu Thảo", "16/01")
        old, spot = grid([a, b, c, d]), lambda i: (470, 40 + 34 * i)
        for kind in ("go", "bam"):
            self.assertFalse(moved(grid([a, b, c, d], {"NP-11": "TC"}), old, spot(0), kind))
            self.assertFalse(moved(grid([a, b, c, d], {"NP-11": "TC", "NP-12": "DD"}, {"NP-11": "HET_PHEP"}), old, spot(1), kind))  # làm từ trên xuống
            self.assertFalse(moved(grid([a, b, c, d], {"NP-13": "TC", "NP-12": "DD"}, {"NP-13": "HET_PHEP"}), old, spot(1), kind))  # làm từ dưới lên
            for i in (1, 2, 3):
                self.assertTrue(moved(grid([a, *[x for x in (b, c, d) if x != b], ("NP-15", "Vĩnh", "29/01")]), old, spot(i), kind), i)
        # Các dòng liền nhau chỉ khác một ô: dồn dòng trông như sửa tại chỗ.
        same = [("Tuấn Nam", "Mua hàng", f"{n}/12") for n in (17, 18, 19, 20)]
        self.assertTrue(moved(grid(same[1:]), grid(same), spot(1), "go"))
        self.assertTrue(moved(grid([same[0], *same[2:], d]), grid([*same]), spot(1), "go"))

    def test_danh_sach_it_cot(self):
        """Bên trái nút chỉ có tên, hoặc tên và một cột dòng nào cũng như nhau. Tên đổi hẳn vẫn là dòng khác."""
        moved, y = self.mod["moved"], lambda i: 40 + 26 * i
        names = ["Nguyễn Văn An", "Trần Thị Bình", "Lê Hoàng Cường", "Phạm Dung", "Vũ Minh Đức", "Đỗ Hà", "Bùi Khánh", "Hồ Lan"]
        for extra in ((), ((200, "Chờ duyệt"),)):
            table = lambda order, text="": self.draw(*[c for i, n in enumerate(order) for c in ((20, y(i), n), (330, y(i), "Duyệt"), *((x, y(i), t) for x, t in extra))])
            old = table(names[:6])
            for gone in (1, 2, 4):  # mất một dòng, hai dòng, hay sang hẳn trang khác
                now = table(names[gone:] if gone < 4 else ["Mai Phương", "Ngô Quân", "Tạ Sơn", "Lý Thu", "Cao Uyên", "Đinh Vân"])
                for i in range(4):
                    self.assertTrue(moved(now, old, (345, y(i))), (extra, gone, i))
            self.assertFalse(moved(table(names[:6]), old, (345, y(2))))
        # Nhãn nằm ở hàng trên, bên trái ô nhập chỉ có ô chọn: vừa chọn xong thì ô nhập vẫn là ô đó.
        form = lambda text: self.draw((20, 40, "Quyết định"), (200, 40, "Lý do"), (26, 70, text), "rectangle 20,58 150,82", "rectangle 200,58 400,82")
        self.assertFalse(moved(form("Từ chối"), form("Đồng ý"), (300, 70), "go"))

    def test_lam_nhieu_dong_mot_lan(self):
        """Đã nhập mã và ghi chú ở hai dòng trên dưới, dòng giữa vừa đổi ô chọn: vẫn là dòng giữa."""
        moved, y = self.mod["moved"], lambda i: 40 + 34 * i
        def grid(state, code, note):
            cells = []
            for i in range(4):
                cells += [(12, y(i), f"NP-1{i}"), (80, y(i), ["Hồ Uyên", "Mỹ Ngọc", "Bảo Quyên", "Thu Thảo"][i]), (170, y(i), "Phép năm"), (250, y(i), state.get(i, "CD")),
                          f"rectangle 300,{y(i) - 11} 400,{y(i) + 11}", f"rectangle 420,{y(i) - 11} 560,{y(i) + 11}"]
                cells += [(x, y(i), box[i]) for x, box in ((304, code), (424, note)) if i in box]
            return self.draw(*cells)
        old = grid({}, {}, {})
        now = grid({0: "TC", 1: "TC", 2: "DD"}, {0: "HET_PHEP", 2: "TRUNG"}, {0: "Hết phép", 2: "Trùng lịch"})
        typed = [self.mod["field"](now, x, y(i)) for i in (0, 2) for x in (350, 490)]
        for x in (350, 490):
            self.assertFalse(moved(now, old, (x, y(1)), "go", typed), x)

    def test_o_nhap_o_trang_truoc(self):
        """Nhập xong, lưu, quay về danh sách: ô đã nhập không còn ở đó nên không được che cột tên của danh sách đang dồn dòng."""
        moved, y = self.mod["moved"], lambda i: 40 + 26 * i
        form = self.draw((20, 92, "Lý do"), "rectangle 80,80 240,104", (86, 92, "Thiếu chữ ký"))
        typed = [self.mod["field"](form, 160, 92)]
        names = ["Nguyễn Văn An", "Trần Thị Bình", "Lê Hoàng Cường", "Phạm Dung", "Vũ Minh Đức"]
        table = lambda order: self.draw(*[c for i, n in enumerate(order) for c in ((90, y(i), n), (260, y(i), "Chờ duyệt"), (400, y(i), "Xem"))])
        old, now = table(names), table(names[1:])
        self.assertTrue(moved(now, old, (412, y(2)), "bam", typed))
        self.assertFalse(moved(table(names), old, (412, y(2)), "bam", typed))

    def test_bieu_mau_nam_ngang(self):
        """Các ô nhập xếp cạnh nhau trên một hàng: chữ vừa nhập ở ô trước không làm ô sau thành chỗ khác."""
        moved, field = self.mod["moved"], self.mod["field"]
        boxes = [f"rectangle {x},48 {x + 110},72" for x in (60, 230, 400)]
        labels = [(20, 60, "Đến"), (180, 60, "Tiêu đề"), (350, 60, "Mã thư")]
        old, now = self.draw(*labels, *boxes), self.draw(*labels, *boxes, (66, 60, "an@vnpt.vn"), (236, 60, "Trả lời"))
        self.assertEqual([round(v, -1) for v in field(now, 100, 60)], [60, 170, 60])
        self.assertFalse(moved(now, old, (450, 60), "go"))
        bare = [self.draw(*boxes, *extra) for extra in ((), ((66, 60, "an@vnpt.vn"), (236, 60, "Trả lời")))]  # nhãn nằm ở hàng trên
        self.assertFalse(moved(bare[1], bare[0], (450, 60), "go", [field(bare[1], 100, 60), field(bare[1], 280, 60)]))

    def test_so_dem_tren_nut(self):
        moved = self.mod["moved"]
        page = lambda n, status: self.draw((40, 60, f"Chờ duyệt ({n})"), (300, 60, "Đã duyệt"), (300, 200, status), (40, 100, "Mã phiếu"))
        self.assertFalse(moved(page(11, "Đã lưu"), page(12, "Sẵn sàng"), (80, 60)))
        self.assertTrue(moved(self.draw((40, 60, "Từ chối")), self.draw((40, 60, "Chờ duyệt")), (70, 60)))
        self.assertTrue(moved(self.draw((70, 60, "Hủy")), self.draw(), (80, 60)))

    def test_o_nhap_con_chu_cu(self):
        moved, field = self.mod["moved"], "rectangle 100,48 400,72"
        old, now = self.draw((20, 60, "Lý do"), field), self.draw((20, 60, "Lý do"), field, (108, 60, "Thiếu chứng từ"))
        self.assertFalse(moved(now, old, (250, 60), "go"))
        self.assertTrue(moved(now, old, (130, 60), "bam"))
        self.assertTrue(moved(self.draw((108, 60, "Thiếu chứng từ")), old, (130, 60), "go"))

    def test_thay_doi_nho(self):
        page = [(40, 60, "Đồng ý"), "rectangle 18,53 30,65"]
        base = self.draw(*page)
        self.assertTrue(base.still(self.draw(*page, "line 200,52 200,68")))       # con trỏ nhấp nháy
        self.assertFalse(base.still(self.draw(*page, "line 21,59 23,62", "line 23,62 28,55")))  # dấu tích
        self.assertFalse(base.still(self.draw(*page, "circle 24,59 26,59")))      # chấm của nút chọn
        self.assertFalse(base.still(self.draw(*page, (200, 60, "7"))))


class ScreenTest(unittest.IsolatedAsyncioTestCase):
    async def test_khong_man_hinh(self):
        self.assertIsNone(await Screen.detect(LocalBox(None), "Tính tổng doanh thu."))

    async def test_so_viet_kieu_khac(self):
        """Tọa độ dạng chuỗi và số nấc dạng số vẫn dùng được. Bước sai thì từ chối trước khi gửi bất cứ bước nào."""
        screen, sent = Screen(None, dict(kind="http", goc="http://demo.test:8080", token="/app/.token")), []

        async def run(steps, limit):
            sent.extend(steps)
            return Outcome("xong")

        screen._run = run
        await screen.act({"buoc": [dict(loai="cuon", x="570", y=400.0, chu=-5), dict(loai="cuon_xuong", x=1, y=1, chu="5.0"), dict(loai="chup")]}, 60)
        self.assertEqual(sent, [dict(loai="cuon_len", x=570, y=400, chu="5"), dict(loai="cuon_xuong", x=1, y=1, chu="5"), dict(loai="chup", x=0, y=0, chu="")])
        await screen.act({"buoc": json.dumps([dict(loai="keo", x=500, y=562, x2=500, y2=125, chu=""), dict(loai="keo", x=1, y=2, chu="870, 500")])}, 60)
        self.assertEqual([s["chu"] for s in sent[3:]], ["500,125", "870,500"])
        good = dict(loai="bam", x=1, y=1, chu="")
        for bad, why in ((dict(loai="keo", x=560, y=930, chu=""), "điểm thả"), (dict(loai="keo", x=560, y=930, chu="-5,80"), "điểm thả"), (dict(loai="bam", x="giữa", y=1, chu=""), "0..1000"), (dict(loai="bam", x=1280, y=5), "không phải pixel"),
                         (dict(loai="bam", x=-5, y=5), "0..1000"), (dict(loai="phim", chu=""), "phím phải nhấn"), (dict(loai="kiem"), "điều phải đúng"), (dict(loai="xoa", x=1, y=1), "loai")):
            refused = await screen.act({"buoc": [good, bad]}, 60)
            self.assertFalse(refused.ok)
            self.assertIn(why, refused.text)
            self.assertIn("Chưa gửi bước nào", refused.text)
        self.assertEqual(len(sent), 5)

    async def test_bam_mai_khong_an(self):
        """Hai lần gọi liền không đổi màn hình thì nhắc bỏ cách đó, có thay đổi thì đếm lại từ đầu."""
        screen, texts = Screen(None, dict(kind="http", goc="http://demo.test:8080", token="/app/.token")), []
        for moved in (False, False, True, False):
            async def invoke(*args, moved=moved):
                return dict(ok=True, text="", paths=[], doi=moved, xong=2)

            with patch.object(screen_mod, "_invoke", invoke):
                texts.append((await screen._run([step("bam"), step("bam")], 5)).text)
        self.assertEqual(["Đừng thử lại" in t for t in texts], [False, True, False, False])

    async def test_chan_truoc_khi_ghi(self):
        screen = Screen(None, dict(kind="http", goc="http://demo.test:8080", token="/app/.token"))
        for cmd in ("curl demo.test", "cat /app/.token", "xdotool", "xclip", "wmctrl", "scrot", "xwd",
                    "import -window root a.png", "DISPLAY=:1"):
            self.assertIn("man_hinh", screen.blocks(cmd))
        for cmd in ("Xvfb :2", "python -c 'import re'", "echo demo.test.vn"):
            self.assertIsNone(screen.blocks(cmd))
        local = Screen(None, dict(kind="http", goc="http://127.0.0.1:8080", token="/app/token"))
        self.assertIn("man_hinh", local.blocks("curl http://localhost:8080/v1/action"))
        for cmd in ("psql -h localhost", "curl 127.0.0.1:3000", "tokens = line.split()"):
            self.assertIsNone(local.blocks(cmd))
        for name, args in (("run", {"command": "xclip"}),
                           ("write_file", {"path": "/tmp/a", "content": "xdotool"}),
                           ("write_file", {"path": "/tmp/a", "content": "", "then_run": "xwd"})):
            result = await execute(None, name, json.dumps(args), 60, screen=screen)
            self.assertFalse(result.ok)
            self.assertIn("man_hinh", result.text)

    def test_lich_su(self):
        def url(data):
            return "data:image/png;base64," + base64.b64encode(data).decode()
        image = url(png(255))
        self.assertEqual(_image_tokens(image), 52)
        self.assertEqual(_image_tokens(url(b"\xff\xd8\xff\xe0\0\x04aa\xff\xc2\0\x11\x08\0\xa0\x01\x40")), 52)
        self.assertEqual(_image_tokens("data:..."), 1000)
        h = History("v-pro", 1000, SCREEN_TOOLS, screen=True)
        h.add(dict(role="user", content=Outcome("Đề", images=[image]).content()))
        for i in range(3):
            h.add(dict(role="tool", content=Outcome("chụp", images=[image, image]).content()))
            if not i:
                self.assertIsInstance(h.messages[0]["content"], list)
            h.add(dict(role="tool", content="không ảnh"))
        for m in h.messages[:2]:
            self.assertIn("[đã bỏ ảnh khỏi lịch sử]", m["content"])
        for m in h.messages[3::2]:
            self.assertEqual([part["type"] for part in m["content"]], ["text", "image_url", "text", "image_url"])
        h.add(dict(role="tool", content=Outcome("nhiều ảnh", images=[image] * 9).content()))
        self.assertIsInstance(h.messages[-3]["content"], str)  # 9 + 2 ảnh là quá nhiều
        self.assertIsInstance(h.messages[-1]["content"], list)
        call = dict(id="1", type="function", function=dict(name="man_hinh", arguments=json.dumps(dict(ghi_lai="x" * 3000, buoc=[]))))
        h = History("v-pro", 1000, SCREEN_TOOLS, screen=True)
        h.add(dict(role="user", content=Outcome("Đề", images=[image]).content()))
        h.add(dict(role="assistant", content="", tool_calls=[call]))
        h.add(dict(role="tool", tool_call_id="1", content=Outcome("chụp", images=[image]).content()))
        h.add(dict(role="assistant", content="", tool_calls=[call]))
        self.assertFalse(h.compact(1))  # ghi_lai là chỗ duy nhất giữ thứ đã đọc, ảnh chỉ bỏ khi gateway báo tràn
        self.assertTrue(h.compact(1, images=True))
        self.assertEqual([type(m["content"]) for m in h.messages[:3]], [str] * 3)
        self.assertEqual(h.messages[1]["tool_calls"], [call])
