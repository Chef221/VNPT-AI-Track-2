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
import time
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


def gray(path):
    """Điểm ảnh xám cỡ gốc của ảnh đã giữ. Tệp .png cạnh đó đã đổi sang cỡ 1000x1000 cho model xem."""
    return zlib.decompress(Path(path).with_suffix(".gray").read_bytes()[16:])[-320 * 160:]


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
            rows = self.server.page[self.server.top:self.server.top + 160]
            if self.server.link and (self.server.actions or [{"x": 0}])[-1]["x"] < 250:  # chuột ở trên liên kết thì trình duyệt hiện địa chỉ ở góc dưới
                rows = rows[:146] + [b"\x10\xff" * 50 + r[100:] for r in rows[146:158]] + rows[158:]
            return self.reply(200, picture(rows))
        if self.server.actions and getattr(self.server, "late", 0):  # ứng dụng đã nhận nhưng vẽ chậm vài ảnh
            self.server.late -= 1
            return self.reply(200, png(255 - self.server.color))
        self.reply(200, png(self.server.color))

    def do_POST(self):
        if self.path != "/v1/action" or self.headers.get("Authorization") != "Bearer " + SECRET:
            return self.reply(403, b"")
        action = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.actions.append(action)
        if self.server.key_pages:
            self.server.page = self.server.key_pages.get(tuple(action.get("keys", ())), self.server.page)
        elif action["type"] == "double_click":
            self.server.color = 128
        elif action["type"] == "scroll" and self.server.page:
            height, view = len(self.server.page), 160
            self.server.top = max(0, min(height - view, self.server.top + self.server.notch * action["dy"]))
        elif action["type"] != "scroll" and not getattr(self.server, "still", False) and (self.server.sheet or action.get("keys") != ["ctrl", "a"]):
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
        self.server.page, self.server.top, self.server.notch, self.server.link = [], 0, 30, False
        self.server.sheet = False  # ctrl+a làm cả màn hình đổi màu, như chọn hết một trang bảng tính
        self.server.key_pages = {}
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

    def test_cho(self):
        """Bước trước đã làm màn hình đổi thì không ngồi chờ lâu, chưa đổi gì thì chờ đủ."""
        def seconds(*steps):
            start = time.monotonic()
            self.assertTrue(self.invoke(*steps)["ok"])
            return time.monotonic() - start
        self.assertLess(seconds(step("bam"), step("cho", "5")), 4.5)
        self.assertGreater(seconds(step("cho", "2")), 2)
        self.assertNotIn("wait", [a["type"] for a in self.actions])

    def test_het_gio(self):
        result = self.invoke(step("bam"), step("bam"), limit=0)
        self.assertIn("1: DỪNG, hết giờ", result["text"])
        self.assertEqual(result["xong"], 0)
        self.assertFalse(self.actions)

    def test_het_gio_van_tra_anh_da_chup(self):
        result = self.invoke(step("chup"), step("cho", "5"), limit=1.5)
        self.assertIn("DỪNG, hết giờ", result["text"])
        self.assertEqual(struct.unpack_from(">II", Path(result["paths"][-1]).read_bytes(), 16), (1000, 1000))

    def test_go_va_phim(self):
        result = self.invoke(step("go", "a\u0301\nớ", 250, 1000), step("phim", "Page_Down", 444, 333))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.actions, [
            dict(type="click", x=80, y=159), dict(type="key", keys=["ctrl", "a"]),
            dict(type="key", keys=["BackSpace"]), dict(type="type", text="á\nớ"),
            dict(type="key", keys=["PageDown"])])

    def test_go_trong_bang_tinh(self):
        """Ở bảng tính ctrl+a chọn cả trang, xóa lúc đó là mất hết dữ liệu. Không nêu chỗ bấm thì gõ ngay tại con trỏ."""
        self.server.sheet = True
        result = self.invoke(step("go", "12", 250, 500), step("go", "Lan"))
        self.assertTrue(result["ok"], result)
        self.assertEqual([a.get("keys") or a.get("text") or a["type"] for a in self.actions], ["click", ["ctrl", "a"], "click", "12", "Lan"])
        self.assertIn("không xóa gì", result["text"])
        self.assertNotIn("ctrl+a", result["text"])  # không xúi làm đúng việc vừa tránh

    def test_go_o_khong_nhan_dan(self):
        """Chỉ gõ từng số khi ô ngày giờ bỏ qua chữ dán, kể cả khi đã bấm vào ô ở bước trước."""
        self.dong_ho_gia()
        blank = bytes(320)
        small = [blank] * 70 + [blank[:110] + b"\xff" * 24 + blank[134:]] * 20 + [blank] * 70
        click = dict(type="click", x=80, y=80)
        date, stamp = "2/3/2027", "01/12/2027, 02:05PM"
        field = {("Left",): [], ("Right",): small}
        probe = ["Left", "Right"]
        self.server.key_pages = {**field, ("ctrl", "a"): [b"\xff" * 320] * 160}  # tới Left mới hết bôi đen
        result = self.invoke(step("go", date, 250, 500))
        self.assertTrue(result["ok"], result)
        self.assertIn("đã gõ từng số", result["text"])
        keys = probe + ["Left"] * 3 + list("02/03/2027")
        self.assertEqual(self.actions, [click, dict(type="key", keys=["ctrl", "a"]), click, dict(type="type", text=date)]
                         + [dict(type="key", keys=[k]) for k in keys])

        for text, pages, keys in (
            (stamp, field, probe + ["Left"] * 5 + list("01/12/2027") + ["Right"] + list("0205P")),
            ("2027-01-05", field, probe + ["Left"] * 3 + list("01/05/2027")),
            ("2026/12/14T08:30", field, probe + ["Left"] * 5 + list("12/14/2026") + ["Right"] + list("0830")),
            (stamp, {("Left",): [], ("Right",): []}, probe),
            (stamp, {}, []),  # nhận dán
        ):
            with self.subTest(text=text, keys=keys):
                self.actions.clear()
                self.server.page, self.server.key_pages = [], pages
                result = self.invoke(step("bam", x=250, y=500), step("go_tiep", text))
                self.assertTrue(result["ok"], result)
                self.assertIn("\n2 go_tiep: ", result["text"])
                self.assertEqual("đã gõ từng số" in result["text"], pages == field)
                self.assertEqual(self.actions, [click, dict(type="type", text=text)] + [dict(type="key", keys=[k]) for k in keys])
                if text.startswith("20"):
                    self.assertIn("tháng, ngày, năm", result["text"])
                    self.assertIn("dd/mm/yyyy", result["text"])

    def test_go_tiep_so(self):
        self.dong_ho_gia()
        for still in (True, False):
            self.actions.clear()
            self.server.still = still
            self.invoke(step("go_tiep", "2026"))
            self.assertEqual(self.actions, [dict(type="type", text="2026")] +
                             [dict(type="key", keys=[k]) for k in ("2026" if still else "")])
        self.server.still, self.server.late = False, 5
        self.actions.clear()
        self.invoke(step("go_tiep", "12"))  # chỉ là vẽ chậm: gõ thêm thì thành 1212
        self.assertEqual(self.actions, [dict(type="type", text="12")])
        self.server.still, self.server.late = True, 0
        self.actions.clear()
        self.invoke(step("go_tiep", "1"))  # nét số 1 mảnh như con trỏ, gõ lại thì thành 11
        self.assertEqual(self.actions, [dict(type="type", text="1")])

    def test_go_lai_y_het_trong_bang_tinh(self):
        """Dán lại cùng ngày rồi bấm trái thấy đổi ngoài ô thì phải quay về, tránh ghi đè ô bên cạnh."""
        blank = bytes(320)
        moved = [b"\xff" * 32 + blank[32:]] * 12 + [blank] * 58
        moved += [blank[:210] + b"\xff" * 30 + blank[240:]] * 20 + [blank] * 70
        for left, right, keys in ((moved, [], ["Left", "Right"]), ([], moved, ["Left", "Right", "Left"])):
            with self.subTest(keys=keys):
                self.actions.clear()
                self.server.page = []
                self.server.key_pages = {("Left",): left, ("Right",): right}
                result = self.invoke(step("bam", x=750, y=500), step("go", "2/3/2027"))
                self.assertTrue(result["ok"], result)
                self.assertEqual(self.actions, [dict(type="click", x=240, y=80), dict(type="type", text="2/3/2027")]
                                 + [dict(type="key", keys=[k]) for k in keys])

    def test_go_xoa_chu_cu_khi_trang_ve_lai_net(self):
        """Phân biệt vẽ lại nét chữ với tô chọn nhạt cả bảng."""
        redraw = [bytes(320)] * 100 + [bytes(120) + bytes([12, 12, 24, 24]) * 50] * 60  # chỉ nét chữ lệch, không mảng nào phẳng
        click = dict(type="click", x=32, y=16)
        for page, action in ((redraw, dict(type="key", keys=["BackSpace"])), ([bytes([13]) * 320] * 160, click)):
            with self.subTest(action=action):
                self.actions.clear()
                self.server.page, self.server.key_pages = [], {("ctrl", "a"): page}
                result = self.invoke(step("go", "Lan", 100, 100))
                self.assertTrue(result["ok"], result)
                self.assertEqual("không phải ô nhập riêng" in result["text"], action == click)
                self.assertEqual(self.actions, [click, dict(type="key", keys=["ctrl", "a"]), action, dict(type="type", text="Lan")])

    def test_dung_truoc_khi_bam(self):
        result = self.invoke(step("bam"), step("bam_dup", x=800), step("go"))
        self.assertFalse(result["ok"])
        self.assertIn("2 bam_dup (800,0): DỪNG, chưa bấm", result["text"])
        self.assertEqual(result["xong"], 1)
        self.assertEqual(self.actions, [dict(type="click", x=0, y=0)])
        self.assertEqual(set(gray(result["paths"][-1])), {255})

    def test_lat_cung_nut_va_bo_anh_trung(self):
        click = step("bam", x=750, y=500)
        result = self.invoke(click, step("chup"), step("chup"), click, step("chup"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.actions), 2)
        self.assertIn("3 chup: như ảnh 2", result["text"])
        self.assertIn("ảnh 3, giống hệt ảnh 1 đã xem", result["text"])
        self.assertEqual([set(gray(p)) for p in result["paths"]], [{255}, {0}])

    def test_lap_ma_khong_ra_anh_moi(self):
        """Màn hình có đổi giữa chừng nhưng chỉ đem về ảnh đã xem thì vẫn là gọi vô ích: gõ rồi phần mềm tự trả về như cũ, mở nhầm đúng mục cũ."""
        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")
            screen.look = lambda image, claim, limit: asyncio.sleep(0, "")
            await screen.first()
            press, shoot, idle = step("bam", x=750, y=500), step("chup"), []
            for steps in ([press, step("kiem", "như cũ"), press, shoot],  # đổi rồi về y như cũ
                          [press, shoot, press],  # về màn hình cũ nhưng giữa chừng có ảnh mới
                          [press], [shoot]):  # mở lại đúng màn hình đó, rồi chỉ chụp lại
                screen.seen = screen.count
                await screen.act({"buoc": steps}, 60)
                idle.append(screen.idle)
            self.assertEqual(idle, [1, 0, 1, 2])
            # Bấm mở nhầm trang khác rồi kiem mới dừng: dấu đỏ và số y của danh sách không được vẽ lên trang đó.
            screen.look = lambda image, claim, limit: asyncio.sleep(0, "đang là phiếu PC-09")
            text = (await screen.act({"buoc": [press, step("kiem", "phiếu PC-07"), press]}, 60)).text
            self.assertIn("2 kiem: DỪNG", text)
            self.assertNotIn("Hai vạch đỏ", text)
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_chep_trang_thai_toi_buoc_kiem_dau(self):
        """Bản chép nằm trong phần chữ để còn lại trong lịch sử khi ảnh đã bỏ. Đã tới nút không hoàn tác thì thôi chép."""
        async def check():
            screen, seen = await Screen.detect(self.box, f"Mở {self.goc}/app."), []

            async def read(image, limit):
                seen.append(limit)
                return ("PC-08 | CD", "PC-08 | DD", "PC-08 | DD")[len(seen) - 1]
            screen.look, screen.read = (lambda image, claim, limit: asyncio.sleep(0, "")), read
            press, shoot = step("bam", x=750, y=500), step("chup")
            texts = [(await screen.first()).text]
            for steps in ([press, shoot], [press, shoot], [press, step("kiem", "PC-07"), press], [shoot]):
                screen.seen = screen.count
                texts.append((await screen.act({"buoc": steps}, 60)).text)
            self.assertEqual(["PC-08 |" in t for t in texts], [True, True, False, False, False])  # bản chép y như lần trước thì không lặp lại
            self.assertRegex(texts[1], r"PC-08 \| DD\nCòn \d+ giây")
            self.assertEqual(len(seen), 3)
            self.assertLessEqual(max(seen), 12)
            self.assertLess(seen[0], 7.1)  # ảnh đầu chỉ có 14 giây
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_toi_da_tam_anh_van_co_anh_cuoi(self):
        steps = [step("bam"), step("chup")] * 8
        result = self.invoke(*steps, step("bam_dup"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["paths"]), 8)
        self.assertEqual(set(gray(result["paths"][-1])), {128})

    def test_khong_cuon_duoc(self):
        """Cuộn không ăn thì bỏ các bước cuộn cùng chỗ cùng chiều, vẫn làm bước cuộn ở chỗ khác."""
        result = self.invoke(step("cuon_xuong", "22"), step("chup"), step("cuon_xuong", "5"), step("chup"),
                             step("cuon_xuong", "3", 900, 900), step("cuon_len", "1"))
        self.assertIn("bỏ bước 2–3 vì không cuộn thêm được", result["text"])
        self.assertEqual([a["dy"] for a in self.actions], [10, 10, 2, 3, -1])
        self.assertIn("vùng này đã tới đầu", result["text"])
        self.assertFalse(result["doi"])

    def test_cuoi_trang_co_dia_chi_lien_ket(self):
        """Hết trang thì công cụ thử thanh cuộn, chuột rời liên kết làm địa chỉ ở góc dưới tắt. Đó không phải là vùng khác trôi, không được quay ngược."""
        self.long_page(700)
        self.server.page = [r[:300] + b"\x90" + b"\xc8" * 12 + b"\x90" + r[314:] for r in self.server.page]
        self.server.link, self.server.top = True, 540
        result = self.invoke(step("cuon_xuong", "3", 500, 500), step("cho", "1"), step("chup"))
        self.assertEqual((self.server.top, [a["dy"] for a in self.actions]), (540, [3, 3]), result["text"])
        self.assertIn("vùng này đã tới cuối", result["text"])
        self.assertNotIn("nhảy qua", result["text"])
        # Bấm trượt cạnh một liên kết: chỉ địa chỉ ở góc dưới đổi, phải cho model thấy mình bấm vào đâu.
        Path(result["paths"][-1]).with_suffix(".gray").replace(self.root / "mh_1.gray")  # model đã xem ảnh cuối
        result = self.invoke(step("bam", x=500, y=500), step("chup"))
        self.assertIn("Hai vạch đỏ", result["text"])
        self.assertIn("chỉ làm đổi dòng chữ ở góc dưới bên trái", result["text"])
        self.assertFalse(result["doi"])  # không tính là đã làm màn hình đổi, để còn đếm số lần bấm vô ích

    def test_con_tro_che_chu_vua_bam_hut(self):
        """Kênh HTTP vẽ con trỏ chuột đè lên chữ ngay bên phải chỗ bấm: vị trí từng từ phải lấy từ khung trước khi bấm."""
        blank, text = b"\xff" * 320, bytearray(b"\xff" * 320)
        for x in (100, 122, 150):
            text[x:x + 8] = b"\x00" * 8
        self.server.page = [bytes(text) if 74 <= r < 84 else blank for r in range(160)]
        first = self.invoke(step("chup"))
        Path(first["paths"][-1]).with_suffix(".gray").replace(self.root / "mh_1.gray")  # model đã xem ảnh này
        result = self.invoke(step("bam", x=363, y=472))  # điểm (116, 75), lọt giữa từ thứ nhất và thứ hai
        self.assertRegex(result["text"], r"có chữ ở x: \d+, \d+, \d+\.")

    def test_cuon_danh_sach_mot_dong(self):
        """Vùng cuộn chỉ có một dòng chữ vẫn là cuộn thật, không được báo đã tới cuối."""
        self.long_page(700)
        line = self.server.page[4:14]
        self.server.page = [b"\xff" * 320] * 700
        self.server.page[90:100] = line
        result = self.invoke(step("cuon_xuong", "1", 500, 500), step("cuon_xuong", "1", 500, 500), step("chup"))
        self.assertEqual((self.server.top, len(self.actions)), (60, 2), result["text"])
        self.assertNotIn("Không cuộn thêm", result["text"])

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

    def dong_ho_gia(self):
        (self.root / "man_hinh.py").write_text(_REMOTE.replace("deadline = time.monotonic()", """
giay = 0
def cho(n):
    global giay
    giay += 4 * n
from types import SimpleNamespace
time = SimpleNamespace(sleep=cho, monotonic=lambda: giay)
deadline = time.monotonic()"""))

    def test_doc_het_gio_ve_dau(self):
        self.dong_ho_gia()
        self.long_page(8000)
        self.server.top = 7840
        result = self.invoke(step("doc_het", x=500, y=500), limit=150)
        self.assertIn("phía trên chưa đọc", result["text"])
        self.assertIn("trang đầu", result["text"])
        self.assertTrue(14 <= sum(a["dy"] < 0 for a in self.actions) <= 24)  # chừng một phần ba giờ, còn lại để đọc xuống
        self.assertGreater(len(result["paths"]), 1)

    def test_doc_het_sat_han(self):
        self.dong_ho_gia()
        self.long_page(700)
        result = self.invoke(step("doc_het", "tiep", 500, 500), limit=2)
        self.assertIn("CHƯA tới cuối", result["text"])
        self.assertTrue(result["paths"])
        self.assertFalse(self.actions)

    def test_doc_het_gio_doc_xuong(self):
        self.dong_ho_gia()
        self.long_page(4000)
        result = self.invoke(step("doc_het", "tiep", 500, 500), limit=12)
        self.assertIn("CHƯA tới cuối, đọc tiếp bằng doc_het với chu là tiep", result["text"])
        self.assertTrue(result["ok"])
        self.assertTrue(1 < len(result["paths"]) < 8, (result, self.actions))
        self.assertEqual(gray(result["paths"][-1]), b"".join(self.server.page[self.server.top:self.server.top + 160]))

    def test_doc_het(self):
        self.long_page(700)
        result = self.invoke(step("doc_het", x=500, y=500))
        self.assertTrue(result["ok"], result)
        self.assertIn("đã tới cuối", result["text"])
        self.assertEqual(self.server.top, 540)
        kept = [t for t in range(0, 541, 30) if any(gray(p) == b"".join(self.server.page[t:t + 160]) for p in result["paths"])]
        self.assertEqual((kept[0], kept[-1]), (0, 540))
        again = self.invoke(step("doc_het", x=500, y=500))  # đang ở cuối thì vẫn đọc từ đầu
        self.assertEqual(gray(again["paths"][0]), b"".join(self.server.page[:160]))
        self.assertEqual(len(again["paths"]), len(result["paths"]))
        self.assertTrue(all(b - a <= 150 for a, b in zip(kept, kept[1:])), kept)  # hai ảnh liền nhau luôn có phần chung

    def test_doc_het_tu_sat_cuoi(self):
        self.long_page(700)
        self.server.top = 535  # nấc dò sát cuối chỉ trôi được một phần
        near = self.invoke(step("doc_het", x=500, y=500))
        kept = [t for t in range(0, 541, 30) if any(gray(p) == b"".join(self.server.page[t:t + 160]) for p in near["paths"])]
        self.assertTrue(kept[0] == 0 and all(b - a <= 150 for a, b in zip(kept, kept[1:])), kept)

    def test_doc_het_tu_khoang_trang_cuoi_trang(self):
        self.long_page(120)
        self.server.page += [b"\xff" * 320] * 240
        self.server.top, self.server.notch = 200, 16
        self.shown(1, 255)
        read = step("doc_het", x=500, y=500)
        result = self.invoke(read)
        self.assertTrue(result["ok"], result)
        self.assertNotIn("không cuộn được", result["text"])
        self.assertEqual(gray(result["paths"][0]), b"".join(self.server.page[:160]))

        self.long_page(500)  # cuộn hẳn lên mà chữ mới hiện ở phần trên khung, chưa chạm tới chỗ chuột
        self.server.page += [b"\xff" * 320] * 300
        self.server.top = 640
        self.shown(1, 255)
        self.assertEqual(gray(self.invoke(read)["paths"][0]), b"".join(self.server.page[:160]))

        self.server.page, self.server.top = self.server.page[-160:], 0
        blank = self.invoke(read)
        self.assertIn("không cuộn được", blank["text"])
        self.assertFalse(blank["doi"])

    def test_doc_het_it_cho(self):
        """Tài liệu chỉ dài hơn khung một chút, rồi còn bước sau: đoạn cuối vẫn phải có ảnh. Hết chỗ chứa ảnh thì dừng ở đoạn kế, không nhảy qua."""
        for height, notch, room, want in ((180, 30, 8, [0, 20]), (700, 90, 2, [0, 90]), (700, 30, 1, [0])):
            self.long_page(height)
            self.server.top, self.server.notch = 5, notch
            steps = [step("doc_het", x=500, y=500)] + [step("cuon_len", "1", 500, 500)] * (room == 8)
            paths = self.invoke(*steps, cho=room)["paths"]
            self.assertEqual([t for t in range(height - 159) if any(gray(p) == b"".join(self.server.page[t:t + 160]) for p in paths)], want)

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
        first = [t for t in range(top + 30, top + 160, 30) if gray(onward["paths"][0]) == b"".join(self.server.page[t:t + 160])]
        self.assertTrue(first, "ảnh đầu của lần đọc tiếp phải nối vào ảnh cuối đã xem")
        self.server.top = 0
        self.assertIn("có thể đã nhảy qua một đoạn", self.invoke(step("cuon_xuong", "9", 500, 500))["text"])

    def test_doc_het_chua_xong_thi_dung_chuoi(self):
        """Hết chỗ giữ ảnh mà tài liệu còn nữa: không chạy bước sau, để đoạn đang hiện vẫn thành ảnh cuối. Đọc tiếp bắt đầu từ dưới đoạn đó."""
        for more, tam in (((step("cuon_len", "1", 500, 500),), False), ((), True)):
            self.long_page(700)
            self.server.top, self.server.notch = 5, 90
            result = self.invoke(step("doc_het", x=500, y=500), *more, cho=2, tam=tam)
            self.assertEqual((result["ok"], result["xong"]), (False, 1))
            self.assertIn("CHƯA tới cuối", result["text"])
            kept = [t for t in range(541) if any(gray(p) == b"".join(self.server.page[t:t + 160]) for p in result["paths"])]
            self.assertEqual(kept, [0, 90])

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
        self.assertEqual(set(gray(result["paths"][-1])), {255})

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
            async def look(image, claim, limit):
                asked.append((*set(gray(self.root / "mh_tam.png")), claim))
                return "" if len(asked) == 1 else "đang là phiếu PC-09"
            screen.look = look
            steps = [step("kiem", "danh sách"), step("bam"), step("kiem", "phiếu PC-07"), step("bam"), step("chup"), step("kiem", "phiếu PC-08"), step("bam_dup")]
            result = await screen.act({"buoc": steps}, 60)
            self.assertFalse(result.ok)
            self.assertEqual(asked, [(0, "phiếu PC-07"), (255, "phiếu PC-08")])
            self.assertEqual([a["type"] for a in self.actions], ["click", "click"])
            for text in ("1 kiem: bỏ qua", "3 kiem: đúng", "6 kiem: DỪNG. đang là phiếu PC-09", "Ảnh cuối: như ảnh 3", "Hai vạch đỏ", "Chưa gửi bước 7"):
                self.assertIn(text, result.text)
            self.assertEqual(screen.idle, 2)  # bị kiem chặn cũng là một lần gọi vô ích, dù màn hình có đổi
            self.assertEqual(result.labels, ["Ảnh 3:"])
            seen = base64.b64decode(result.images[0].split(",")[1])
            self.assertEqual(struct.unpack_from(">II", seen, 16), (1000, 1000))  # điểm ảnh trùng với thang tọa độ
            self.assertGreater(int(subprocess.run(["convert", "png:-", "-format", "%k", "info:"], input=seen, capture_output=True).stdout), 1)  # có dấu ở chỗ vừa bấm
            # Màn hình tự đổi sau khi model xem thì vẫn phải kiểm. Lần gọi sau trong cùng phản hồi vẫn trả ảnh có dấu của chính nó.
            screen.seen, self.server.color, asked[:] = screen.count, 128, [0]
            result = await screen.act({"buoc": [step("kiem", "phiếu PC-07"), step("phim", "Return")]}, 60)
            self.assertEqual((len(asked), len(self.actions)), (2, 2), result.text)
            screen.seen = screen.count
            await screen.act({"buoc": [step("chup")]}, 60)
            with patch.object(self.server, "still", True, create=True):
                result = await screen.act({"buoc": [step("bam"), step("kiem", "phiếu PC-07")]}, 60)
            self.assertIn("Hai vạch đỏ", result.text)
            self.assertEqual(len(result.images), 1, result.text)
            del self.actions[2:]
            screen.look = None  # model chưa thấy ảnh cuối, và không gọi được model kiểm thì không được bấm tiếp
            self.assertIn("không kiểm được ảnh", (await screen.act({"buoc": [step("kiem", "a"), step("bam")]}, 60)).text)
            self.assertEqual(len(self.actions), 2)
            self.assertNotIn(SECRET, "".join(self.box.outputs))
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_kiem_khong_duoc(self):
        """Không gọi được model kiểm: còn giờ thì dừng cho người lái tự nhìn, sắp hết giờ thì làm nốt vì dừng là chắc chắn dở việc."""
        async def check():
            screen, given = await Screen.detect(self.box, f"Mở {self.goc}/app."), []

            async def look(image, claim, limit):
                given.append(limit)
                raise TimeoutError
            screen.look = look
            await screen.first()
            result = await screen.act({"buoc": [step("bam"), step("kiem", "phiếu PC-07"), step("phim", "Return")]}, 40)
            self.assertIn("sắp hết giờ nên làm tiếp", result.text)
            self.assertEqual((len(self.actions), result.ok), (2, True))
            self.assertLess(given.pop(), 20)
            for left, limit in ((400, 75), (120, 60)):  # đủ lâu để qua một phút nghẽn hạn mức, nhưng không ăn hết giờ còn lại
                self.assertIn("không kiểm được ảnh (TimeoutError)", await screen._check("phiếu PC-07", left))
                self.assertEqual(given.pop(), limit)
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_kiem_xong_van_biet_cho_con_tro(self):
        """Sau bước kiem là một lần chạy mới: con trỏ chuột vẫn ở chỗ vừa bấm, không phải chỗ trên ảnh đã xem."""
        async def check():
            screen = await Screen.detect(self.box, f"Mở {self.goc}/app.")

            async def look(image, claim, limit):
                return ""
            screen.look = look
            await screen.first()
            result = await screen.act({"buoc": [step("bam", x=250, y=500), step("kiem", "phiếu PC-07"), step("phim", "Return"), step("chup")]}, 60)
            self.assertTrue(result.ok, result.text)
            self.assertEqual(struct.unpack_from(">IIii", (self.root / f"mh_{screen.count}.gray").read_bytes())[2:], (80, 80))
        with patch.object(box, "OUT_DIR", str(self.root)):
            asyncio.run(check())

    def test_buoc_khong_ghi_chu(self):
        """phim, kiem để trống chu: bỏ qua đúng bước đó, số thứ tự giữ nguyên, không cắt chuỗi, không hỏi model."""
        async def check():
            screen, asked = await Screen.detect(self.box, f"Mở {self.goc}/app."), []

            async def look(image, claim, limit):
                asked.append(claim)
                return ""
            screen.look = look
            await screen.first()
            screen.seen = screen.count
            result = await screen.act({"buoc": [step("phim", ""), step("bam", x=250, y=500), step("kiem", " "), step("go", "abc", 250, 500), step("phim", "")]}, 60)
            self.assertTrue(result.ok, result.text)
            self.assertEqual([a.get("keys") or a.get("text") or a["type"] for a in self.actions], ["click", "click", ["ctrl", "a"], ["BackSpace"], "abc", ["Return"]])
            for line in ("1 cho: đổi 0%, bước phim này không ghi chu nên bỏ qua", "2 bam (250,500)", "3 cho: đổi 0%, bước kiem này không ghi chu nên bỏ qua", "5 phim:"):
                self.assertIn(line, result.text)
            self.assertEqual(asked, [])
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

    def repeat(self, before, after, kind="bam", *, seen=None, split=False, x=500, between=()):
        events = []

        def request(action=None):
            if action:
                events.append(action["type"])
            return (after if events else before).png

        root = self.mod["root"]
        press = step("bam", x=500, y=500)
        again = step(kind, {"keo": "700,500", "go": "abc"}.get(kind, ""), x, 500)
        req = dict(channel=dict(kind="http", goc="http://localhost", token=str(root / "yc.json")),
                   thay=2, start=3, buoc=[press] if split else [press, *between, again], tam=split)
        with patch.dict(self.mod, req=req, request=request, stable=self.mod["shot"], square=lambda png: png,
                        deadline=time.monotonic() + 30):
            (seen or self.draw(size="320x160")).save(root / "mh_1.png")
            before.save(root / "mh_2.png")
            result = self.mod["sequence"]()
            if split:
                self.assertTrue(result["ok"], result)
                req.update(buoc=[again], tam=False, tu=2, diem=result["diem"], chuot=result["chuot"], da_lam=True)
                result = self.mod["sequence"]()
        self.assertTrue(between or result["ok"] == (len(events) > 1), result)
        self.assertEqual(events[:1], ["click"])
        if not result["ok"]:
            self.assertIn("DỪNG, chưa bấm", result["text"])
            self.assertIn("đổi chữ", result["text"])
            self.assertTrue(result["paths"])
        return result["ok"]

    def test_bam_lai_doi_chu(self):
        cursor = "stroke white fill black polygon 160,80 162,97 167,92 174,91"
        for size, font in [(13, "Liberation-Sans"), (17, "DejaVu-Sans"), (24, "DejaVu-Serif")]:
            def button(text, border="", mouse=""):
                x = 160 - round(size * len(text) * 0.26)
                return self.draw(f"{border} font {font} font-size {size} fill black stroke none "
                                 f"text {x},{80 + round(size * 0.35)} '{text}' {mouse}", size="320x160")

            box = "rectangle 85,59 235,101"
            modal = "fill #eeeeee rectangle 50,15 270,130 text 75,42 'Xác nhận?'"
            for a, b, kind, border, extra in [
                ("Tiếp", "Nộp ngay", "bam", "", ""),
                ("Tiếp", "Gửi", "bam_dup", box, box),
                ("Sửa", "Xóa", "bam", "", modal),
                ("Lưu", "Hủy", "bam", box, box),
                ("Nộp ngay", "Gửi", "bam", "", ""),
            ]:
                with self.subTest(size=size, a=a, b=b):
                    self.assertFalse(self.repeat(button(a, border), button(b, extra, cursor), kind))
            with self.subTest(size=size, chuot=True):
                self.assertTrue(self.repeat(button("Lưu"), button("Lưu", box, cursor), "bam_dup"))
            with self.subTest(size=size, kiem=True):
                self.assertFalse(self.repeat(button("Tiếp"), button("Nộp ngay"), split=True))

        # 537 trên thang 1000 là 172 trên ảnh, cách chỗ vừa bấm đúng 12 điểm.
        self.assertFalse(self.repeat(self.draw((135, 80, "Tiếp"), size="320x160"),
                                     self.draw((135, 80, "Nộp ngay"), size="320x160"), x=537))
        # Giữa hai lần bấm có gõ vào ô khác thì nút vẫn phải được kiểm.
        self.assertFalse(self.repeat(self.draw((145, 80, "Tiếp"), size="320x160"), self.draw((140, 80, "Gửi ngay"), size="320x160"),
                                     between=[step("go", "a", 100, 200)]))

    def test_bam_lai_cung_nut(self):
        def draw(*parts):
            return self.draw(*parts, size="320x160")

        page = lambda n: draw((15, 80, f"Hồ sơ {n}"), (145, 55, f"Dòng {n}"), (145, 80, "Tiếp"),
                              (145, 105, f"Mục {n}"), (190, 80, f"{n}/5"))
        zoom = lambda n: draw((155, 80, "+"), (174, 80, n))
        plain = draw((145, 80, "Duyệt"))
        focus = draw("stroke blue fill #333333 rectangle 120,62 205,98 rectangle 123,65 202,95 "
                     "stroke none fill white text 145,85 'Duyệt'")
        dim = draw((145, 80, "Duyệt", "#aaaaaa", "#eeeeee"))
        cursor = "stroke white fill black polygon 160,80 162,97 167,92 174,91"
        box = "rectangle 151,71 169,89"
        for name, a, b in [
            ("sang trang", page(1), page(2)),
            ("số lượng", zoom("1"), zoom("2")),
            ("phóng to", zoom("100%"), zoom("125%")),
            ("focus", plain, focus),
            ("mờ đi", plain, dim),
            ("rõ lại", dim, plain),
            ("rê chuột", plain, draw((145, 80, "Duyệt", "black", "#eeeeee"))),
            ("con trỏ", plain, draw((145, 80, "Duyệt"), cursor)),
            ("chữ ngắn", draw((157, 80, "OK")), draw((157, 80, "OK"), cursor)),
            ("biểu tượng", draw("line 155,75 165,80 line 165,80 155,85"), draw((155, 80, "..."))),
            ("ảnh", draw("fill grey circle 160,80 160,58"), draw("fill blue rectangle 130,50 190,110")),
            ("trống", draw(), draw("fill yellow rectangle 115,60 205,100")),
            ("số đếm", draw((117, 80, "Chờ duyệt (12)")), draw((117, 80, "Chờ duyệt (11)"))),
            ("xê dịch", plain, draw((147, 79, "Duyệt"))),
            ("đánh dấu", draw(box), draw(box, "line 154,80 159,86 line 159,86 166,74")),
            ("bỏ dấu", draw((147, 80, "[ x ]")), draw((147, 80, "[   ]"))),
            ("chọn dòng", draw((120, 80, "Trần Văn An")), draw((120, 80, "Trần Văn An", "white", "#345678"))),
        ]:
            with self.subTest(name=name):
                self.assertTrue(self.repeat(a, b))
        self.assertTrue(self.repeat(draw((140, 80, "Hà Nội")), plain, seen=plain))
        self.assertTrue(self.repeat(page(1), page(2), split=True))
        for kind in ("go", "keo"):
            self.assertTrue(self.repeat(plain, draw((140, 80, "Gửi ngay")), kind))
        # Ô địa chỉ vừa gõ xong thì chữ trong ô đổi là do mình.
        url, other = draw((120, 80, "biz.local/yc?id=601")), draw((120, 80, "mail.local/thu-moi"))
        self.assertTrue(self.repeat(url, other, between=[step("go_tiep", "a")]))

    def test_chup_cuoi_chi_luu_mot_lan(self):
        frame = self.draw((20, 40, "ABC"))
        req = dict(channel=dict(kind="x11", display=":0"), start=1,
                   buoc=[dict(loai="chup", chu="", x=0, y=0)])
        with patch.dict(os.environ), patch.dict(self.mod, req=req, shot=lambda: frame, deadline=time.monotonic() + 30):
            with patch.object(frame, "save", wraps=frame.save) as save:
                result = self.mod["sequence"]()
            self.assertTrue(result["ok"], result["text"])
            self.assertEqual(len(result["paths"]), 1)
            save.assert_called_once_with(Path(result["paths"][0]))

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

    def test_so_y_canh_tung_dong(self):
        """Bấm trượt thì ảnh ghi y của từng dòng chữ quanh đó. Viền bảng, vạch cột, dòng đang tô chọn và chữ ở xa không làm lệch."""
        names = ["Người nộp", "Vũ Mỹ Nga", "Đặng Tuấn Nam", "Võ Hữu Dũng"]
        frame = self.draw(*((20, 30 + 24 * i, name, *(("white", "#4a6984") if i == 2 else ())) for i, name in enumerate(names)),
                          (20, 310, "Duyệt"), "rectangle 8,16 300,114", "line 50,16 50,114")
        found = self.mod["rows"](frame, 62, 140)
        self.assertEqual(len(found), 4, found)
        self.assertTrue(all(abs(y * 0.32 - 30 - 24 * i) <= 3 for i, y in enumerate(found)), found)
        marked = self.mod["Frame"](self.mod["mark"](frame, 62, 140, found))
        changed = {i // marked.stride * 2 for i in marked.spots(frame) if i % marked.stride * 2 > 80}  # bên phải hai vạch đỏ
        self.assertTrue(all(changed & set(range(24 + 24 * i, 37 + 24 * i)) for i in range(4)) and max(changed) < 114, sorted(changed))

    def test_bam_hut_chu_nho(self):
        """Bấm lọt giữa hai số trang: báo x của từng số trên dòng đó, vạch đỏ và số y không che chữ nào."""
        frame = self.draw((180, 100, "Trang:"), (230, 100, "1"), (243, 100, "2"), (282, 100, "3"), (310, 100, "12"), size="1000x320")
        near = self.mod["rows"](frame, 240, 104)
        for y in (100, 108):  # lệch vài điểm theo chiều dọc vẫn lấy đúng dòng chữ
            line, words = self.mod["beside"](frame, 240, y, near)
            self.assertEqual(line, near[0])
            self.assertEqual(len(words), 4, words)  # "12" ở xa chỗ bấm nên không kể
            for x, low in zip(words, (180, 230, 243, 282)):
                self.assertTrue(low <= x <= low + 30, words)
        marked = self.mod["Frame"](self.mod["mark"](frame, 240, 100, near))
        dark = [i for i, v in enumerate(frame.full) if v < 200]
        self.assertFalse([i for i in dark if abs(marked.full[i] - frame.full[i]) > 40])
        self.assertGreater(len(marked.spots(frame)), 40)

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
        typed = [self.mod["field"](old, x, y(i)) for i in (0, 2) for x in (350, 490)]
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
        self.assertEqual(field(self.draw(), 200, 60), (40, 360, 48, 72, False))
        self.assertEqual([round(v, -1) for v in field(old, 100, 60)[:4]], [60, 170, 50, 70])
        self.assertFalse(moved(now, old, (450, 60), "go"))
        bare = [self.draw(*boxes, *extra) for extra in ((), ((66, 60, "an@vnpt.vn"), (236, 60, "Trả lời")))]  # nhãn nằm ở hàng trên
        self.assertFalse(moved(bare[1], bare[0], (450, 60), "go", [field(bare[0], 100, 60), field(bare[0], 280, 60)]))

    def test_go_o_nhieu_dong_roi_gui(self):
        moved, field = self.mod["moved"], self.mod["field"]
        form = [(8, 100, "Đến"), (240, 100, "Tiêu đề"), (495, 100, "Trả lời thư"), (775, 100, "Nội dung"),
                *(f"rectangle {x},80 {x + 185},112" for x in (40, 300, 573)), "rectangle 850,40 1140,112"]
        for y in (100, 140):  # Nút lặp lại buộc moved so cả dòng.
            form += [(1170, y, "Gửi"), f"rectangle 1160,{y - 12} 1210,{y + 12}"]
        def enter(x, y, text):
            form.append(text)
            cursor = " ".join(f"line {c},{y - 11} {c},{y + 11}" for c in (x - 1, x, x + 1))
            frame = self.draw(*form, cursor, f"line {x - 4},{y - 11} {x + 4},{y - 11} line {x - 4},{y + 11} {x + 4},{y + 11}", size="1240x180")
            frame.tip = x, y
            return frame, field(frame, x, y)
        old = self.draw(*form, size="1240x180")
        _, a = enter(132, 100, (50, 86, "an@vnpt.vn"))
        _, b = enter(392, 100, (310, 86, "Xác nhận"))
        before, c = enter(666, 100, (583, 86, "MAIL-123"))
        now, d = enter(995, 76, (860, 100, "Em     đã     gửi     hồ     sơ     đi     từ     đầu     kỳ"))
        with self.subTest("viền"):
            self.assertTrue(abs(c[0] - 573) <= 1 and abs(c[1] - 758) <= 1, c)
        with self.subTest("go"):
            self.assertFalse(moved(before, old, (995, 76), "go", [a, b, c]))
        with self.subTest("bam"):
            self.assertFalse(moved(now, before, (1180, 100), "bam", [d]))

    def test_go_hai_dong_gach_do_roi_gui(self):
        form = [(510, 569, "Trả lời thư"), "rectangle 580,556 748,582", (758, 569, "Nội dung"),
                "rectangle 827,550 1008,587", (1030, 569, "Gửi"), (1030, 609, "Gửi")]
        old = self.draw(*form, size="1100x640")
        now = self.draw(*form, (830, 561, "Em    gửi"), (830, 575, "Em    đã"),
                        (891, 561, "Hồ sơ đã nhận"), (891, 575, "Hẹn gặp lại"),
                        "line 892,556 892,566 line 892,570 892,580 stroke red line 830,568 850,568 line 860,568 880,568 line 890,568 975,568 line 830,582 970,582",
                        "rectangle 998,552 1005,585 fill gray rectangle 999,553 1004,566", size="1100x640")
        typed = [self.mod["field"](old, 918, 568)]
        self.assertFalse(self.mod["moved"](now, old, (1040, 569), "bam", json.loads(json.dumps(typed))), typed)

    def test_loc_roi_bam_dong_ke_duoi(self):
        def table(names, *text):
            return self.draw("rectangle 20,28 200,52", *text,
                             *[cell for i, name in enumerate(names) for cell in ((30, 63 + 24*i, name), (260, 63 + 24*i, "Xem"))])
        names = ["Trần Thị Bình", "Nguyễn Văn An", "Lê Hoàng Cường"] + ["Lê Hoàng Cường"] * 3
        old, now = table(names), table(names[1:], (30, 40, "n"))
        typed = [self.mod["field"](old, 110, 40)]
        for y in (63, 87):
            self.assertTrue(self.mod["moved"](now, old, (272, y), "bam", typed), y)

    def test_o_loc_tren_cot_bang(self):
        """Gõ vào ô lọc nằm sát trên một cột kẻ viền: chỉ bỏ qua ô đó, không bỏ qua cả cột tên ở dưới. Ô không viền của trang trước cũng không che bảng ở trang này."""
        moved, field = self.mod["moved"], self.mod["field"]
        names = ["Nguyễn Văn An", "Trần Thị Bình", "Lê Hoàng Cường", "Phạm Mỹ Dung", "Vũ Minh Đức"]

        def table(order, line="#d8dee9", typed=""):
            rows = [f"stroke {line} " + " ".join(f"line 20,{46 + 28 * i} 410,{46 + 28 * i}" for i in range(6)),
                    "stroke #555555 line 20,18 20,186 line 200,18 200,186 line 320,18 320,186 line 410,18 410,186 line 20,18 200,18"]
            cells = [c for i, n in enumerate(order) for c in ((26, 60 + 28 * i, n), (210, 60 + 28 * i, "Chờ duyệt"), (340, 60 + 28 * i, "Xem"))]
            return self.draw(*rows, *([(26, 32, typed)] if typed else []), *cells)
        with self.subTest("ô lọc"):
            old = table(names)
            self.assertTrue(moved(table(names[1:], typed="An"), old, (355, 60), "bam", [field(old, 110, 32)]))
        with self.subTest("ô không viền ở trang trước"):
            before = self.draw("line 40,72 240,72")
            self.assertTrue(moved(table(names[1:], "#777777"), table(names, "#777777"), (355, 60), "bam", [field(before, 140, 60)]))

    def test_o_vua_go_sat_nut_gui(self):
        """Ô nội dung nhiều dòng nằm sát nút Gửi, nút ngang dòng cuối của ô: gõ xong thì viền ô đậm lên và có thanh cuộn, nút vẫn là nút đó. Chỗ nút đã thành chữ khác thì vẫn phải dừng."""
        moved, field = self.mod["moved"], self.mod["field"]
        form = lambda button, *more: self.draw("stroke #777777 rectangle 100,60 280,92", "stroke #777777 roundrectangle 284,81 324,101 3,3", (292, 91, button), *more)
        old, typed = form("Gửi"), ((106, 70, "Kết quả: CHẤP NHẬN"), (106, 85, "Mã khách: KH-07"), "rectangle 100,60 280,92 rectangle 101,61 279,91", "line 268,68 276,68 line 270,66 274,66 line 268,84 276,84 line 270,86 274,86")
        boxes = [field(old, 190, 76)]
        self.assertFalse(moved(form("Gửi", *typed), old, (304, 91), "bam", boxes))
        self.assertTrue(moved(self.draw("stroke #777777 rectangle 100,60 280,92", (292, 91, "Đã gửi thư số 7"), *typed), old, (304, 91), "bam", boxes))

    def test_con_tro_i_sat_vien_o(self):
        """Con trỏ chữ I đứng gần mép phải ô vừa gõ không làm mất viền của ô đó."""
        moved, field = self.mod["moved"], self.mod["field"]
        form = [(66, 81, "Cố định"), "stroke #666666 rectangle 60,68 170,94 rectangle 190,68 340,94 rectangle 360,68 480,94"]
        old = self.draw(*form)
        now = self.draw(*form, (196, 81, "Một    Hai    Ba"), "line 336,67 336,89 line 332,67 340,67 line 332,89 340,89")
        now.tip = (336, 78)
        self.assertFalse(moved(now, old, (420, 81), "go", [field(old, 336, 78)]))

    def test_dong_cao_ma_khac_mot_chu_so(self):
        """Dòng cao 44 điểm, bấm thẳng vào mã, bảng dồn một dòng: mã chỉ khác một chữ số nên phải nhìn được tới dòng kế."""
        table = lambda first: self.draw(*((26, 56 + 44 * i, f"PC-2026-{first + i:04d}") for i in range(5)))
        self.assertTrue(self.mod["moved"](table(12), table(11), (60, 100), "bam"))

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
        await screen.act({"buoc": [dict(loai="keo", x="940,690", chu="1007,54"), dict(loai="bam", chu="81,233"), dict(loai="cuon_xuong", x=600, y=700, chu="800"),
                                   dict(loai="cuon_xuong", chu="600,700"), dict(loai="bam", x=0, y=0, chu="118,99"), dict(loai="go", x=0, y=0, chu="12,5"),
                                   dict(loai="keo", x=0, y=0, chu="800,500")]}, 60)
        self.assertEqual(sent[5:], [dict(loai="keo", x=940, y=690, chu="1000,54"), dict(loai="bam", x=81, y=233, chu=""), dict(loai="cuon_xuong", x=600, y=700, chu="8"),
                                    dict(loai="cuon_xuong", x=600, y=700, chu=""), dict(loai="bam", x=118, y=99, chu=""), dict(loai="go", x=0, y=0, chu="12,5"),
                                    dict(loai="keo", x=0, y=0, chu="800,500")])
        sent[5:] = []
        await screen.act({"buoc": [dict(loai="go", x=5, y=5, chu="F15"), dict(loai="phim", x=0, y=0, chu=""), dict(loai="go_tiep", x=500, y=500, chu="1\t2"), dict(loai="bam", x=[121], y=[425])]}, 60)
        self.assertEqual(sent[6:], [dict(loai="phim", x=0, y=0, chu="Return"), dict(loai="go_tiep", x=0, y=0, chu="1\t2"), dict(loai="bam", x=121, y=425, chu="")])  # tọa độ điền cho có thì bỏ
        sent[5:] = []
        good = dict(loai="bam", x=1, y=1, chu="")
        for bad, why in ((dict(loai="keo", x=560, y=930, chu=""), "điểm thả"), (dict(loai="bam", x=5, chu="81,233"), "0..1000"), (dict(loai="bam", x="giữa", y=1, chu=""), "0..1000"), (dict(loai="bam", x=1280, y=5), "ngoài ảnh"),
                         (dict(loai="bam", x=-5, y=5), "0..1000"), (dict(loai="bam", x=[5, 6], y=5), "0..1000"), (dict(loai="xoa", x=1, y=1), "loai")):
            refused = await screen.act({"buoc": [good, bad]}, 60)
            self.assertFalse(refused.ok)
            self.assertIn(why, refused.text)
            self.assertIn("Chưa gửi bước nào", refused.text)
        self.assertEqual((len(sent), screen.idle), (5, 7))  # viết sai mẫu cũng là gọi vô ích

    async def test_bam_mai_khong_an(self):
        """Hai lần gọi liền không đổi màn hình thì nhắc bỏ cách đó, có thay đổi thì đếm lại từ đầu."""
        screen, texts = Screen(None, dict(kind="http", goc="http://demo.test:8080", token="/app/.token")), []
        for moved in (False, False, True, False):
            async def invoke(*args, moved=moved):
                return dict(ok=True, text="", paths=[], doi=moved, moi=True, xong=2)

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
        named = Screen(None, dict(kind="http", goc="http://app:8080", token="/app/.token"))
        self.assertIn("man_hinh", named.blocks("curl http://app:8080/v1/action"))
        self.assertIsNone(named.blocks("cat /app/output/answer.json") or named.blocks("/app/files/a.pdf"))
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
        h.add(dict(role="system", content="s"))
        h.add(dict(role="user", content=Outcome("Đề", images=[image], labels=["Ảnh 1:"]).content()))
        for i in range(3):
            buoc = [step("bam", "27,418"), step("go", f"MA-{i}")]
            h.add(dict(role="assistant", content="", tool_calls=[
                dict(id=f"m{i}", type="function", function=dict(name="man_hinh", arguments=json.dumps(dict(ghi_lai=f"phiếu {i} " + "x" * 3000, buoc=buoc if i else json.dumps(buoc))))),
                dict(id=f"r{i}", type="function", function=dict(name="run", arguments=json.dumps(dict(command=f"cat {i}"))))]))
            h.add(dict(role="tool", tool_call_id=f"m{i}", content=Outcome(f"1 bam (27,418): đổi 0,1% trong khung (1,2)-(3,4), lần {i}", images=[image] * 2, labels=["Ảnh 2:", "Ảnh 3:"]).content()))
            h.add(dict(role="tool", tool_call_id=f"r{i}", content=f"tệp {i} (27,418)"))
            h.add(dict(role="user", content=f"nhắc {i}"))
        # Chỉ lượt cuối còn nguyên lệnh và ảnh, các lượt trước là chữ, không còn tọa độ nào để chép lại.
        self.assertEqual([m["role"] for m in h.messages], ["system", "user", "assistant", "tool", "tool", "user"])
        self.assertEqual([p["type"] for p in h.messages[3]["content"]], ["text", "image_url"] * 2)
        log = h.messages[1]["content"]
        self.assertTrue(log.startswith("Đề\n"))
        for i in range(2):
            for text in (f"phiếu {i} " + "x" * 3000, f"Các bước đã gọi: bam, go «MA-{i}»", f"1 bam: đổi 0,1%, lần {i}", f"cat {i}", f"tệp {i} (27,418)", f"nhắc {i}"):
                self.assertEqual(log.count(text), 1, text)
        self.assertNotRegex(log, r"bam \(|khung|Ảnh \d|phiếu 2")  # tọa độ chỉ bỏ trong kết quả của man_hinh, dữ liệu của đề giữ nguyên
        # Lượt không đem về ảnh mới, như tinh, thì ảnh đang có vẫn phải còn để model bấm tiếp.
        h.add(dict(role="assistant", content="", tool_calls=[dict(id="t", type="function", function=dict(name="tinh", arguments="{}"))]))
        h.add(dict(role="tool", tool_call_id="t", content="từ chối MA-1"))
        h.calibrate(60_000)
        h.fit()  # sắp đầy ngữ cảnh cũng không được bỏ ảnh đang cần
        self.assertIsInstance(h.messages[3]["content"], list)
        # Đọc nhiều tệp dài bằng run rồi gộp thì vẫn phải vừa ngữ cảnh, còn đề và kết luận của tinh giữ đủ.
        h = History("v-pro", 16_384, SCREEN_TOOLS, screen=True)
        h.add(dict(role="system", content="s"))
        h.add(dict(role="user", content=Outcome("Đề", images=[image], labels=["Ảnh 1:"]).content()))
        for i in range(12):
            for name, content in ("run", "x" * 15_900), ("tinh", f"kết luận {i} " + "y" * 3_000), ("man_hinh", Outcome("1 chup: ảnh 2", images=[image], labels=["Ảnh 2:"]).content()):
                h.add(dict(role="assistant", content="", tool_calls=[dict(id=f"{name}{i}", type="function", function=dict(name=name, arguments="{}"))]))
                h.add(dict(role="tool", tool_call_id=f"{name}{i}", content=content))
            h.fit()
        self.assertLess(h.estimate(), h.context - h.max_tokens)
        self.assertEqual([h.messages[1]["content"].count(f"kết luận {i} " + "y" * 3_000) for i in range(11)], [1] * 11)
