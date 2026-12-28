"""Điều khiển màn hình trong container, mỗi chuỗi chỉ chạy một tiến trình Python."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import shlex
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from . import box as box_mod
from .box import Box
from .tools import MAX_IMAGE_BYTES, NO_POINT, SCREEN_ACTIONS, Outcome

_REMOTE = r'''
import base64
import collections
import http.client
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import urlsplit

try:
    from PIL import Image
except ImportError:
    Image = None

root = Path(__file__).parent
payload = base64.b64decode(sys.argv[2], validate=True) if sys.argv[1] == "--b64" else Path(sys.argv[1]).read_bytes()
req = json.loads(payload)
deadline = time.monotonic() + req.get("limit", 60)


def timeout(seconds=5):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return min(seconds, left)


def run(*cmd, data=b"", capture=False):
    try:
        return subprocess.run(cmd, input=data, check=True, timeout=timeout(), stderr=subprocess.DEVNULL,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL).stdout
    except subprocess.TimeoutExpired:
        if not http_mode:
            for args in (("keyup", "ctrl", "shift", "alt"), ("mouseup", "1")):
                try:
                    subprocess.run(["xdotool", *args], timeout=0.5, capture_output=True)
                except Exception:
                    pass
        raise


conn = None


def close_connection():
    global conn
    if conn is not None:
        old, conn = conn, None
        try:
            old.close()
        except OSError:
            pass


def connect(channel):
    global http_mode, origin, headers
    close_connection()
    http_mode = channel["kind"] == "http"
    if http_mode:
        origin = urlsplit(channel["goc"])
        token = Path(channel["token"]).read_text().strip()
        if not token:
            raise ValueError
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    else:
        os.environ["DISPLAY"] = channel["display"]


def request(action=None):
    # Giữ kết nối trong cùng chuỗi. Chỉ GET mới được thử lại trên socket đã hỏng.
    global conn
    cls = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    if conn is not None:
        try:
            if conn.sock is None:
                close_connection()
            else:
                conn.sock.settimeout(timeout(2 if "probe" in req else 7))
        except OSError:
            close_connection()  # chưa gửi yêu cầu
    reused = conn is not None
    for attempt in range(2):
        if conn is None:
            conn = cls(origin.hostname, origin.port, timeout=timeout(2 if "probe" in req else 7))
        try:
            if action is None:
                conn.request("GET", "/v1/screenshot", headers=headers)
            else:
                conn.request("POST", "/v1/action", json.dumps(action).encode(), headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.will_close:
                close_connection()
            break
        except (OSError, http.client.HTTPException):
            close_connection()
            if action is not None or not reused or attempt:
                raise
    if not 200 <= resp.status < 300:
        raise RuntimeError(resp.status)
    if action is None:
        return body
    if body.strip().lower() not in (b"", b"ok"):
        try:
            result = json.loads(body)
        except ValueError:
            if re.search(rb"\b(?:error|fail(?:ed)?)\b", body, re.I):
                raise ValueError
        else:
            if not isinstance(result, dict) or result.get("error") or any(result.get(k) is False for k in ("ok", "success")):
                raise ValueError


class Stop(Exception):
    """Dừng chuỗi, lời nhắn đưa thẳng cho model."""


def grays(png):
    """Điểm ảnh xám ở cỡ gốc và cỡ nửa."""
    if Image is not None:
        try:
            with Image.open(io.BytesIO(png)) as img:
                picture = img.convert("L")
                half = picture.resize(((picture.width + 1) // 2, (picture.height + 1) // 2), Image.BOX)
                return picture.tobytes(), half.tobytes()
        except (OSError, ValueError):
            if not shutil.which("convert"):
                raise
    if shutil.which("convert"):
        full = root / "mh_xam"
        w, h = struct.unpack_from(">II", png, 16)
        half_size = f"{(w + 1) // 2}x{(h + 1) // 2}!"
        half = run("convert", "png:-", "-colorspace", "Gray", "-depth", "8", "-write", f"gray:{full}", "-scale", half_size, "gray:-",
                   data=png, capture=True)
        return full.read_bytes(), half
    raise ImportError("Cần Pillow hoặc ImageMagick để đọc điểm ảnh")


def square(png):
    """Ảnh cho model xem luôn cỡ 1000x1000: điểm ảnh trùng với thang tọa độ 0..1000, vì model hay lẫn hai thang đó ở một trong hai trục."""
    if Image is not None:
        try:
            with Image.open(io.BytesIO(png)) as img:
                out = io.BytesIO()
                img.convert("RGB").resize((1000, 1000), Image.LANCZOS).quantize(colors=256).save(out, "PNG")
                return out.getvalue()
        except (OSError, ValueError):
            pass
    try:  # không dùng run(): hết giờ vẫn phải trả được ảnh đã chụp
        resized = subprocess.run(["convert", "png:-", "-resize", "1000x1000!", "+dither", "-colors", "256", "png:-"], input=png,
                                 capture_output=True, check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        resized = b""
    expected = struct.pack(">II", 1000, 1000)
    if resized[:8] == b"\x89PNG\r\n\x1a\n" and resized[12:24] == b"IHDR" + expected:
        return resized
    if png[12:24] == b"IHDR" + expected:
        return png
    raise ValueError("Không đổi được ảnh sang cỡ 1000x1000")


class Frame:
    settled = False
    def __init__(self, png, tip=None, gray=None):
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or png[12:16] != b"IHDR":
            raise ValueError
        self.png, self.tip = png, tip  # tip: chỗ con trỏ chuột, kênh HTTP vẽ nó vào ảnh
        self.w, self.h = struct.unpack_from(">II", png, 16)
        self.stride = (self.w + 1) // 2
        self.full, self.gray = gray or grays(png)
        if not self.gray or len(self.full) != self.w * self.h or len(self.gray) != self.stride * ((self.h + 1) // 2):
            raise ValueError

    @classmethod
    def load(cls, path):
        """Khung đã cho model xem, chỉ còn điểm ảnh xám để so."""
        self, data = cls.__new__(cls), path.read_bytes()
        self.w, self.h, x, y = struct.unpack_from(">IIii", data)
        self.png, self.tip, self.stride = b"", (x, y) if x >= 0 else None, (self.w + 1) // 2
        both, half = zlib.decompress(data[16:]), self.stride * ((self.h + 1) // 2)
        self.gray, self.full = both[:half], both[half:]
        return self

    def save(self, path):
        path.write_bytes(square(self.png))
        path.with_suffix(".gray").write_bytes(struct.pack(">IIii", self.w, self.h, *(self.tip or (-1, -1))) + zlib.compress(self.gray + self.full, 1))

    def band(self, left, right):
        """Độ xám của các cột left..right, mỗi hàng một chuỗi byte."""
        return [self.full[i * self.w + left:i * self.w + right] for i in range(self.h)]

    def point(self, x, y):
        def scale(v, n):
            return max(0, min(n - 1, round(v * n / 1000)))
        return scale(x, self.w), scale(y, self.h)

    def spots(self, other):
        """Các điểm khác nhau ở cỡ nửa, không tính chỗ con trỏ chuột."""
        if (self.w, self.h) != (other.w, other.h):
            return range(len(self.gray))
        if self.gray == other.gray:
            return []
        found = [i for i, (x, y) in enumerate(zip(self.gray, other.gray)) if abs(x - y) > 40]
        if (self.tip or other.tip) and len(found) < 5000:
            under = lambda f, row, col: bool(f.tip) and -4 <= col - f.tip[0] // 2 <= 9 and -2 <= row - f.tip[1] // 2 <= 11
            found = [i for i in found if not any(under(f, *divmod(i, self.stride)) for f in (self, other))]
        return found

    def still(self, other):
        """Hai khung như nhau. Con trỏ nhấp nháy trong ô nhập là một vạch dọc mảnh, còn dấu tích hay một chữ số vừa gõ thì phải tính là đổi."""
        spots = self.spots(other)
        if len(spots) < 3 or len(spots) > 40:
            return len(spots) < 3
        rows, cols = {i // self.stride for i in spots}, {i % self.stride for i in spots}
        return max(cols) - min(cols) <= 1 and 4 <= max(rows) - min(rows) <= 20

    def same(self, other):
        """Như still nhưng so thưa trước, vì phải dò qua mọi khung đã xem."""
        few = lambda f: b"".join(f.gray[r * f.stride + 5:(r + 1) * f.stride:10] for r in range(5, len(f.gray) // f.stride, 10))
        return (self.w, self.h) == (other.w, other.h) and sum(abs(x - y) > 40 for x, y in zip(few(self), few(other))) <= 5 and self.still(other)

    def rough(self, left, right, top, bottom):
        """Độ lệch so với nền của từng điểm, và điểm nào là nét chữ. Chỉ để tìm chỗ có chữ, còn so chữ thì dùng cut."""
        lines = [self.full[r * self.w + left:r * self.w + right] for r in range(top, bottom)]
        plain = [c for c, column in enumerate(zip(*lines)) if max(column) - min(column) <= 4]  # lề, viền: cả cột một màu thì không phải chữ
        raw, ink = [], []
        for r, line in enumerate(lines, top):
            far, dots, at, before = [0] * len(line), [False] * len(line), 0, None
            for flat in (*FLAT.finditer(line), None):  # giữa hai đoạn phẳng là chữ, nét kẻ hay hình
                start, end = at, flat.start() if flat else len(line)
                after = line[end] if flat else None
                if end > start:
                    cell = line[start:end]
                    beside = after if before is None else before
                    ground = collections.Counter(cell).most_common(1)[0][0] if end - start >= 8 or beside is None else beside
                    peak = max(48, max(cell) - ground, ground - min(cell))
                    far[start:end] = [abs(v - ground) for v in cell]
                    dots[start:end] = [abs(v - ground) >= 0.4 * peak for v in cell]
                if flat:
                    at, before = flat.end(), after
            for c in plain:
                dots[c] = False
            for c in self.hidden(r, left, right):
                dots[c] = False
                if abs(left + c - self.tip[0]) <= 2:  # thân con trỏ chữ I cũng không phải viền ô
                    far[c] = 0
            raw.append(far)
            ink.append(dots)
        return raw, ink

    def hidden(self, r, left, right):
        """Các cột tính từ left bị hình con trỏ chuột đè ở hàng r."""
        return range(max(left, self.tip[0] - 6) - left, min(right, self.tip[0] + 20) - left) if self.tip and -2 <= r - self.tip[1] <= 23 else ()

    def cut(self, left, right, top, bottom):
        """Độ nổi 0..1 của một vùng chữ so với màu hay gặp nhất trên từng hàng, nên dòng được tô chọn hay nút đang rê chuột vẫn cho đúng số cũ."""
        rows = []
        for r in range(max(0, top), min(self.h, bottom)):
            line = self.full[r * self.w + left:r * self.w + right]
            ground = collections.Counter(line).most_common(1)[0][0]
            rows.append([abs(v - ground) for v in line])
        peak = max(48, max(map(max, rows), default=0))
        rows = [[v / peak for v in row] for row in rows]
        for r, row in enumerate(rows, max(0, top)):
            for c in self.hidden(r, left, right):
                row[c] = -1
        return rows


FLAT = re.compile(rb"(.)\1{11,}", re.S)


def flips(a, b):
    """Số điểm đổi hẳn từ nét sang nền hoặc ngược lại giữa hai vùng cỡ như nhau."""
    return sum(p >= 0 and q >= 0 and abs(p - q) > 0.6 for r, s in zip(a, b) for p, q in zip(r, s))


def alike(a, b):
    """Hai vùng gần như một, chỉ khác vài nét như một chữ số."""
    ink = [sum(v >= 0.4 for r in f for v in r) for f in (a, b)]
    both = sum(p >= 0.4 and q >= 0.4 for r, s in zip(a, b) for p, q in zip(r, s))
    return both >= 0.85 * min(ink) and max(ink) <= 2 * min(ink) + 10


def walls(raw, mid, col):
    """Vạch dọc gần nhất bên trái và bên phải: viền ô nhập, viền nút, đường kẻ bảng."""
    tall = raw[max(0, mid - 12):mid + 13]
    found = [c for c in range(len(raw[0])) if sum(row[c] >= 16 for row in tall) >= 0.8 * len(tall)]
    return max((c for c in found if c < col), default=None), min((c for c in found if c > col), default=None)


def field(frame, x, y):
    """Ô nhập quanh điểm này: cột trái, cột phải, hàng trên, hàng dưới, có đủ hai viền không. Thiếu viền thì lấy 160 điểm mỗi bên, 12 điểm trên dưới."""
    left, top = max(0, x - 450), max(0, y - 150)
    raw = frame.rough(left, min(frame.w, x + 450), top, min(frame.h, y + 151))[0]
    a, b = walls(raw, y - top, x - left)
    up = down = y - top
    if both := None not in (a, b):
        inner = lambda r: frame.full[(top + r) * frame.w + left + a + 2:(top + r) * frame.w + left + b - 1]
        ground = collections.Counter(inner(up)).most_common(1)[0][0] if b - a > 3 else 0
        # Hết viền dọc, hoặc tới vạch ngang nối hai viền là hết ô: cột của bảng kẻ ô có viền dọc chạy suốt.
        inside = lambda r: min(raw[r][a], raw[r][b]) >= 16 and sum(abs(v - ground) >= 8 for v in inner(r)) < 0.85 * (b - a - 3)
        while up > 0 and inside(up - 1):
            up -= 1
        while down < len(raw) - 1 and inside(down + 1):
            down += 1
    else:
        up, down = up - 12, down + 12
    return x - 160 if a is None else left + a, x + 160 if b is None else left + b, top + up, top + down, both


def groups(ink, raw=()):
    """Các cụm chữ, mỗi cụm là hai cột đầu cuối. Vạch dọc cao hết các hàng của raw thì ngăn hai cụm."""
    found, last = [], -99
    for c, column in enumerate(zip(*ink)):
        if not any(column):
            continue
        if raw and sum(row[c] >= 16 for row in raw) >= 0.8 * len(raw):
            last = -99
            continue
        if c - last < 14:
            found[-1][1] = c
        else:
            found.append([c, c])
        last = c
    return found


def word(raw, ink, mid, col):
    """Cụm chữ nằm ngay chỗ bấm, không có thì cụm gần nhất trong 120 điểm: hai cột đầu cuối và hai hàng đầu cuối."""
    near = lambda n: slice(max(0, mid - n), mid + n + 1)
    away = lambda g: max(g[0] - col, col - g[1], 0)
    best = min(groups(ink[near(7)], raw[near(14)]), key=away, default=None)
    if not best or away(best) > 120:
        return None
    lines, last = [], -99  # bấm lệch lên lệch xuống vẫn phải so trọn đúng một dòng chữ
    for r, row in enumerate(ink[near(18)], max(0, mid - 18)):
        if any(row[best[0]:best[1] + 1]):
            if r - last <= 2:
                lines[-1][1] = r
            else:
                lines.append([r, r])
            last = r
    line = min((g for g in lines if g[1] - g[0] >= 4), key=lambda g: max(g[0] - mid, mid - g[1], 0), default=[max(0, mid - 7), min(len(ink) - 1, mid + 7)])
    return *best, *line


def other_row(now, old, edge, up, down, typed=()):
    """Nhìn chữ bên trái cột edge: hàng này nay có phải một dòng khác không. Ô mà các bước trước vừa sửa thì vẫn là dòng đó."""
    if edge < 24:
        return False

    def stays(l, r, top, bottom, both):
        """Ô vừa gõ có còn ở chỗ cũ không: hai viền dọc còn đó, ô không viền thì chữ ngay trên và ngay dưới không đổi."""
        if not both:
            strips = (top - 34, top - 6), (bottom + 6, bottom + 34)
            return l < edge and sum(flips(*(f.cut(max(0, l), min(edge, r), *part) for f in (now, old))) for part in strips) <= 1
        raw = now.rough(max(0, l - 20), min(now.w, r + 20), top, bottom)[0]
        return all(sum(max(row[max(0, c - 3):c + 4]) >= 16 for row in raw) >= 0.8 * len(raw) for c in (min(l, 20), min(l, 20) + r - l))
    near = [(l, r, max(t, up - 60), min(b + 1, down + 60), both) for l, r, t, b, both in typed]
    boxes = [(l, r, t, b) for l, r, t, b, both in near if t < b and stays(l, r, t, b, both)]
    mine = lambda c, y: any(l <= c <= r and t - 3 <= y < b + 3 for l, r, t, b in boxes)  # gồm cả viền ngang, ô được chọn thì viền đổi màu
    ink = [[(p or q) and not mine(c, y) for c, (p, q) in enumerate(zip(*rows))] for y, rows in enumerate(zip(*(f.rough(0, edge, up, down)[1] for f in (now, old))), up)]
    cells = [(max(0, a - 2), b + 3) for a, b in groups(ink) if b - a >= 2]  # vạch mảnh là viền ô hay con trỏ nhấp nháy
    pair = lambda cell, d=0: (now.cut(*cell, up, down), old.cut(*cell, up + d, down + d))
    changed = [c for c in cells if flips(*pair(c)) > 1]
    if not changed:
        return False
    if 2 * len(changed) > len(cells) > 1:
        return True
    # Ít ô đổi thì có thể là sửa tại chỗ, cũng có thể là dồn dòng trong danh sách có các dòng gần giống nhau. Dồn dòng thì hàng trên hàng dưới cũng đổi.
    name, others = cells[0], 0
    for top, bottom in ((max(0, up - 60), up - 3), (down + 3, min(now.h, down + 60))):
        if top < bottom:
            busy = [[abs(p - q) > 0.6 and min(p, q) >= 0 and not mine(c, y) for c, (p, q) in enumerate(zip(*rows))]
                    for y, rows in enumerate(zip(*(f.cut(0, edge, top, bottom) for f in (now, old))), top)]
            if name in changed and name[1] - name[0] >= 24 and sum(sum(row[slice(*name)]) for row in busy) > 1:
                return True  # cột đầu là tên hay mã của dòng
            others += len(groups([[v and not any(l - 12 <= c <= r + 12 for l, r in changed) for c, v in enumerate(row)] for row in busy]))
    if others > 1:
        return True
    # Hàng này nay giống hệt một hàng khác lúc trước. So một hàng điểm trước cho nhanh.
    l, r = changed[0]
    line = [now.cut(l, r, m, m + 1) for m in (up + (down - up) // 3, up + (down - up) * 2 // 3)]
    return len(cells) > 1 and any(
        all(flips(part, old.cut(l, r, m + d, m + d + 1)) <= 1 for part, m in zip(line, (up + (down - up) // 3, up + (down - up) * 2 // 3)))
        and all(flips(*pair(c, d)) <= 1 for c in cells) for d in range(-up, old.h - down + 1) if abs(d) > 13)


def moved(now, old, point, kind="bam", typed=()):
    """Chỗ sắp bấm có còn là thứ model đã thấy không. Mã hai dòng kề nhau thường chỉ khác một chữ số, nên phải so tới từng nét.
    typed: các ô vừa nhập trong lần gọi này, theo field()."""
    if (now.w, now.h) != (old.w, old.h):
        return True
    x, y = point
    left, top = max(0, x - 300), max(0, y - 40)
    view = [f.rough(left, min(f.w, x + 300), top, min(f.h, y + 41)) for f in (now, old)]
    box = walls(view[0][0], y - top, x - left)
    if kind != "keo" and None not in box and box == walls(view[1][0], y - top, x - left):
        blank = lambda ink: not any(any(row[box[0] + 3:box[1] - 2]) for row in ink[max(0, y - top - 7):y - top + 8])
        if kind == "go" or blank(view[0][1]) and blank(view[1][1]):  # vẫn ô đó, chỉ còn phải biết nó có thuộc dòng khác không
            return other_row(now, old, left + box[0], max(0, y - 7), min(now.h, y + 8), typed)
        for _, ink in view:  # nút có viền thì chỉ so chữ trong viền, ô nhập đứng sát bên vừa gõ xong là đổi
            for row in ink:
                row[:box[0] + 3] = [False] * (box[0] + 3)
                row[box[1] - 2:] = [False] * (len(row) - box[1] + 2)
    beside = [(l, r) for l, r, t, b, _ in typed if t - 14 <= y <= b + 14]  # ô vừa gõ đứng sát nút thì mép ô và chữ trong đó không phải của nút
    start, end = max([r + 2 for _, r in beside if r < x], default=0), min([l - 1 for l, _ in beside if l > x], default=now.w)
    for _, ink in view:
        for row in ink:
            row[:] = [v and start <= left + c < end for c, v in enumerate(row)]
    found = [w for raw, ink in view if (w := word(raw, ink, y - top, x - left))]
    if kind == "keo" and not any(w[0] - 6 <= x - left <= w[1] + 6 for w in found):
        return False  # kéo thanh cuộn hay thanh trượt, chỗ bám vừa đổi vị trí là thường
    if not found:
        covered = any(x in range(f.tip[0] - 6, f.tip[0] + 20) and -2 <= y - f.tip[1] <= 23 for f in (now, old) if f.tip)
        return abs(now.full[y * now.w + x] - old.full[y * old.w + x]) > 40 and not covered
    first, last = max(start, left + min(w[0] for w in found) - 2), min(end, left + max(w[1] for w in found) + 3)
    up, down = top + min(w[2] for w in found), top + max(w[3] for w in found) + 1
    here = now.cut(first, last, up, down)

    def same(f, across, along):
        """Vùng chữ này trong khung f, dời đi vài điểm hay vài dòng, có đúng là nó không."""
        inside = 0 <= first + across and last + across <= f.w and 0 <= up + along and down + along <= f.h
        return inside and flips(here, f.cut(first + across, last + across, up + along, down + along)) <= 1
    if any(same(old, i, j) for i, j in sorted(((i, j) for i in range(-2, 3) for j in range(-2, 3)), key=lambda s: abs(s[0]) + abs(s[1]))):
        # Nút Xem hay chữ Chờ duyệt lặp lại ở mọi dòng của bảng thì phải nhìn chữ bên trái để biết còn đúng dòng đó không.
        return any(same(now, 0, d) for d in (*range(14, 61), *range(-60, -13))) and other_row(now, old, first - 6, up, down, typed)
    if not alike(here, old.cut(first, last, up, down)):
        return True
    # Chỉ khác vài nét: cả danh sách dồn dòng thì hàng trên hàng dưới cũng đổi, còn con số đếm trên thẻ hay nút thì không.
    return sum(flips(*(f.cut(first, last, *part) for f in (now, old))) for part in ((up - 50, up - 3), (down + 3, down + 50))) >= 4


def where(frame, spots):
    """Các khung chứa chỗ thay đổi, tính theo 0..1000. Thay đổi nhỏ như dòng 'Đã lưu' rất dễ bị bỏ qua, nên tách riêng từng chỗ."""
    groups, last = [], -99
    for i in spots:  # đã xếp theo hàng
        if i // frame.stride - last > 12:
            groups.append([])
        last = i // frame.stride
        groups[-1].append(i)
    boxes = []
    for group in sorted(groups, key=len, reverse=True)[:3]:
        xs, ys = [i % frame.stride * 2000 // frame.w for i in group], [i // frame.stride * 2000 // frame.h for i in group]
        boxes.append(f"({min(xs)},{min(ys)})-({max(xs)},{max(ys)})")
    return " trong khung " + " và ".join(boxes)


def footer(frame, spots):
    """Chỉ dòng chữ ở góc dưới bên trái đổi: trình duyệt hiện hay tắt địa chỉ liên kết lúc chuột dời đi, nên chưa chắc đã bấm trúng."""
    low = [i % frame.stride for i in spots if i > 0.9 * len(frame.gray)]
    return len(low) > 0.95 * len(spots) and min(low) < 0.01 * frame.stride


def rows(frame, x, y):
    """y theo thang 0..1000 của các dòng chữ quanh điểm này. Viền và đường kẻ chỉ có một hai điểm mỗi hàng nên không tính."""
    top, found = max(0, y - 150), []
    for r, line in enumerate(frame.cut(max(0, x - 40), min(frame.w, x + 40), top, y + 150), top):
        if sum(v > 0.25 for v in line) > 2:
            if found and r - found[-1][1] < 3:
                found[-1][1] = r
            else:
                found.append([r, r])
    return [round((a + b) * 500 / frame.h) for a, b in found if 5 < b - a < 40]


def beside(frame, x, y, near):
    """x theo thang 0..1000 của từng từ quanh chỗ bấm, trên dòng chữ gần nhất. Số trang hay liên kết ngắn chỉ rộng vài điểm, model nhắm lệch là trượt."""
    line = min(near, key=lambda n: abs(n * frame.h / 1000 - y), default=round(y * 1000 / frame.h))
    left, right, mid = max(0, x - 70), min(frame.w, x + 70), line * frame.h // 1000
    ink = "".join(".#"[any(v > 0.4 for v in column)] for column in zip(*frame.cut(left, right, mid - 5, mid + 6)))
    return line, [round((left + (m.start() + m.end() - 1) / 2) * 1000 / frame.w) for m in re.finditer(r"#(?:\.{0,3}#)*", ink)]


def mark(frame, x, y, near):
    """Ảnh có hai vạch đỏ trên và dưới chỗ vừa bấm và số y cạnh từng dòng chữ quanh đó, ghi vào chỗ trống gần nhất để không che chữ:
    trong bảng chữ nhỏ model hay đọc lệch một hai dòng rồi bấm lại y cũ."""
    badges = []
    for n in near:
        top = max(0, n * frame.h // 1000 - 7)
        patch = lambda left: b"".join(frame.full[r * frame.w + left:r * frame.w + left + 25] for r in range(top, min(frame.h, top + 14)))
        left = next((c for d in range(24, 300, 6) for c in (x + d, x - d - 24) if 0 <= c < frame.w - 25 and max(patch(c)) - min(patch(c)) <= 16), None)
        if left is not None:
            badges.append((left, top, n))
    if Image is not None:
        try:
            from PIL import ImageDraw
            with Image.open(io.BytesIO(frame.png)) as src:
                img = src.convert("RGB")
            draw = ImageDraw.Draw(img)
            draw.line([(x, max(0, y - 16)), (x, max(0, y - 7))], fill=(255, 0, 0), width=3)
            draw.line([(x, min(frame.h - 1, y + 7)), (x, min(frame.h - 1, y + 16))], fill=(255, 0, 0), width=3)
            for left, top, n in badges:
                draw.rectangle([(left, top), (left + 24, min(frame.h - 1, top + 13))], fill=(255, 255, 255), outline=(220, 0, 0))
                draw.text((left + 2, top + 1), str(n), fill=(220, 0, 0))
            out = io.BytesIO()
            img.save(out, "PNG")
            return out.getvalue()
        except Exception:
            pass
    lines = f"line {x},{y-16} {x},{y-7} line {x},{y+7} {x},{y+16}"
    numbers = []
    for left, top, n in badges:
        numbers += ["-fill", "white", "-draw", f"rectangle {left},{top} {left+24},{top+13}", "-fill", "red", "-draw", f"text {left+2},{top+11} '{n}'"]
    try:
        return run("convert", "png:-", "-stroke", "red", "-strokewidth", "3", "-draw", lines, "-stroke", "none", *numbers, "png:-",
                   data=frame.png, capture=True)
    except Exception:
        return None


def crop_box(x, y, text=""):
    """Trả (x1, y1, x2, y2) trong hệ 0..1000. Nếu text rỗng thì lấy vùng 360x360 quanh (x, y)."""
    if not text:
        x1 = max(0, min(640, x - 180))
        y1 = max(0, min(640, y - 180))
        return x1, y1, x1 + 360, y1 + 360
    bx, by = map(int, text.split(","))
    x1, x2 = min(x, bx), max(x, bx)
    y1, y2 = min(y, by), max(y, by)
    if x2 - x1 < 10:
        x1 = max(0, min(990, x1 - 5))
        x2 = x1 + 10
    if y2 - y1 < 10:
        y1 = max(0, min(990, y1 - 5))
        y2 = y1 + 10
    return x1, y1, x2, y2


def crop_grid(frame, x1, y1, x2, y2, mark_pt=None):
    """Cắt vùng (x1,y1)-(x2,y2) theo hệ 0..1000 từ ảnh gốc sắc nét, phóng to tối đa 2x, vẽ lưới tọa độ 0..1000 toàn màn hình."""
    try:
        px1 = max(0, min(frame.w - 1, round(x1 * frame.w / 1000)))
        py1 = max(0, min(frame.h - 1, round(y1 * frame.h / 1000)))
        px2 = max(px1 + 1, min(frame.w, round(x2 * frame.w / 1000)))
        py2 = max(py1 + 1, min(frame.h, round(y2 * frame.h / 1000)))
        if px2 - px1 < 20 and frame.w >= 20:
            px1 = max(0, min(frame.w - 20, px1))
            px2 = px1 + 20
        if py2 - py1 < 20 and frame.h >= 20:
            py1 = max(0, min(frame.h - 20, py1))
            py2 = py1 + 20
        cw, ch = px2 - px1, py2 - py1
        scale = min(2.0, max(1.0, 720.0 / max(1, cw, ch)))
        out_w, out_h = max(1, round(cw * scale)), max(1, round(ch * scale))
        step_g = 50 if max(x2 - x1, y2 - y1) <= 450 else 100
        nx1, ny1 = round(px1 * 1000 / frame.w), round(py1 * 1000 / frame.h)
        nx2, ny2 = round(px2 * 1000 / frame.w), round(py2 * 1000 / frame.h)
        xs = [v for v in range((nx1 // step_g) * step_g, nx2 + 1, step_g) if nx1 <= v <= nx2]
        ys = [v for v in range((ny1 // step_g) * step_g, ny2 + 1, step_g) if ny1 <= v <= ny2]
        gx = lambda v: (v * frame.w / 1000.0 - px1) * scale
        gy = lambda v: (v * frame.h / 1000.0 - py1) * scale
        try:
            from PIL import Image, ImageDraw
            img = Image.open(io.BytesIO(frame.png)).convert("RGB").crop((px1, py1, px2, py2))
            resamp = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            img = img.resize((out_w, out_h), resamp).convert("RGBA")
            overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            for vx in xs:
                lx = round(gx(vx))
                if 0 <= lx < out_w:
                    draw.line([(lx, 0), (lx, out_h - 1)], fill=(220, 40, 40, 125), width=1)
                    if lx + 28 < out_w and lx > 28:
                        draw.rectangle([(lx + 1, 1), (lx + 27, 13)], fill=(20, 20, 20, 200))
                        draw.text((lx + 3, 2), str(vx), fill=(255, 255, 255, 255))
            for vy in ys:
                ly = round(gy(vy))
                if 0 <= ly < out_h:
                    draw.line([(0, ly), (out_w - 1, ly)], fill=(40, 90, 220, 125), width=1)
                    if ly + 14 < out_h and ly > 16:
                        draw.rectangle([(1, ly + 1), (28, ly + 13)], fill=(20, 20, 20, 200))
                        draw.text((3, ly + 2), str(vy), fill=(255, 255, 255, 255))
            if mark_pt is not None:
                mx, my = (mark_pt[0] - px1) * scale, (mark_pt[1] - py1) * scale
                if 0 <= mx < out_w and 0 <= my < out_h:
                    draw.line([(mx - 16, my), (mx + 16, my)], fill=(255, 0, 0, 255), width=3)
                    draw.line([(mx, my - 16), (mx, my + 16)], fill=(255, 0, 0, 255), width=3)
            out = io.BytesIO()
            Image.alpha_composite(img, overlay).convert("RGB").save(out, "PNG")
            return out.getvalue(), (x1, y1, x2, y2)
        except Exception:
            if not shutil.which("convert"):
                return None
            cmds = []
            for vx in xs:
                lx = round(gx(vx))
                if 0 <= lx < out_w:
                    cmds += ["-stroke", "rgba(220,40,40,0.5)", "-strokewidth", "1", "-draw", f"line {lx},0 {lx},{out_h-1}"]
                    if lx + 28 < out_w and lx > 28:
                        cmds += ["-stroke", "none", "-fill", "rgba(20,20,20,0.8)", "-draw", f"rectangle {lx+1},1 {lx+27},13",
                                 "-fill", "white", "-pointsize", "10", "-annotate", f"+{lx+3}+11", str(vx)]
            for vy in ys:
                ly = round(gy(vy))
                if 0 <= ly < out_h:
                    cmds += ["-stroke", "rgba(40,90,220,0.5)", "-strokewidth", "1", "-draw", f"line 0,{ly} {out_w-1},{ly}"]
                    if ly + 14 < out_h and ly > 16:
                        cmds += ["-stroke", "none", "-fill", "rgba(20,20,20,0.8)", "-draw", f"rectangle 1,{ly+1} 28,{ly+13}",
                                 "-fill", "white", "-pointsize", "10", "-annotate", f"+3+{ly+11}", str(vy)]
            if mark_pt is not None:
                mx, my = round((mark_pt[0] - px1) * scale), round((mark_pt[1] - py1) * scale)
                if 0 <= mx < out_w and 0 <= my < out_h:
                    cmds += ["-stroke", "red", "-strokewidth", "3", "-draw", f"line {mx-16},{my} {mx+16},{my} line {mx},{my-16} {mx},{my+16}"]
            data = run("convert", "png:-", "-crop", f"{cw}x{ch}+{px1}+{py1}", "+repage", "-resize", f"{out_w}x{out_h}!", *cmds, "png:-",
                       data=frame.png, capture=True)
            return data, (x1, y1, x2, y2)
    except Exception:
        return None


tip = None  # chỗ con trỏ chuột sau thao tác gần nhất, chỉ có nghĩa ở kênh HTTP


def shot():
    if http_mode:
        return Frame(request(), tip)
    if shutil.which("convert"):  # một tiến trình vừa chụp vừa đổi sang xám, nhanh gấp đôi chụp rồi mới đổi
        try:
            half = run("convert", "x:root", "-depth", "8", "-quality", "35", "-write", f"png:{root}/mh_chup", "-colorspace", "Gray",
                       "-write", f"gray:{root}/mh_xam", "-scale", "50%", "gray:-", capture=True)
            return Frame((root / "mh_chup").read_bytes(), gray=((root / "mh_xam").read_bytes(), half))
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass
    if shutil.which("import"):
        return Frame(run("import", "-window", "root", "png:-", capture=True))
    from PIL import ImageGrab
    out = io.BytesIO()
    ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(out, "PNG")
    return Frame(out.getvalue())


_FAST_KEYS = {"down", "up", "left", "right", "home", "end", "pagedown", "pageup", "prior", "next",
              "backspace", "delete", "insert"}
_FAST_COMBOS = {("ctrl", key) for key in ("a", "c", "v", "x", "z", "f")}


def fast_step(kind, text):
    if kind == "phim":
        keys = tuple(k.lower() for k in key_names(text))
        return (len(keys) == 1 and keys[0] in _FAST_KEYS) or keys in _FAST_COMBOS
    return kind in ("go", "cuon_xuong", "cuon_len")


def stable(fast=False, before=None, wait_for_change=False):
    end = min(deadline, time.monotonic() + 3)
    if fast and before is not None:
        time.sleep(timeout(0.12))
        early = shot()
        if not early.still(before) and timeout() > 0.25:
            time.sleep(0.12)
            now = shot()
            if len(now.spots(early)) < 0.001 * len(now.gray):
                now.settled = True
                return now
    time.sleep(timeout(0.3))
    last = shot()
    while time.monotonic() + 0.25 < end:
        time.sleep(0.25)
        current = shot()
        if wait_for_change and current.still(before):
            last = current
            continue  # hai khung cũ giống nhau chưa chứng minh trang hay hộp thoại đã mở
        if len(current.spots(last)) < 0.001 * len(current.gray):  # đồng hồ trên màn hình chạy thì không chờ
            current.settled = True
            return current
        last = current
    return last


KEYS = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab",
        "backspace": "BackSpace", "delete": "Delete", "left": "Left", "right": "Right", "up": "Up",
        "down": "Down", "home": "Home", "end": "End", "space": "space",
        "pageup": "PageUp", "pagedown": "PageDown", "prior": "PageUp", "next": "PageDown", "insert": "Insert",
        "control": "ctrl", "ctrl": "ctrl", "alt": "alt", "super": "super", "meta": "meta",
        "plus": "+", "minus": "-", **{f"f{i}": f"F{i}" for i in range(1, 13)}}
SIGNS = {"+": "plus", "-": "minus", "=": "equal", "/": "slash", ".": "period", ",": "comma",
         "PageDown": "Next", "PageUp": "Prior", "Shift": "shift", "Ctrl": "ctrl", "Alt": "alt", "Super": "super", "Meta": "meta"}


def key_names(text):
    parts = [p.strip() for p in re.split(r"(?<=[^+\s])\s*\+", text.strip())]  # "ctrl++" là ctrl và dấu cộng
    keys = [KEYS.get(p.lower().replace("_", "").removeprefix("arrow"), p) for p in parts]
    if not all(re.fullmatch(r"\w+|[^\w\s]", k) for k in keys):
        raise Stop(f"không hiểu phím {text!r}")
    return [("=" if k == "+" else k) if http_mode else SIGNS.get(k, k) for k in keys]


def send(kind, *args, **fields):
    global sent, tip
    timeout()
    sent += 1
    if "x" in fields:
        tip = fields.get("to_x", fields["x"]), fields.get("to_y", fields["y"])
    if http_mode:
        request(dict(type=kind, **fields))
    elif kind == "type":
        if shutil.which("xclip"):
            run("xclip", "-selection", "clipboard", data=fields["text"].encode())
            send("key", keys=["ctrl", "v"])
        else:
            run("xdotool", "type", "--clearmodifiers", "--delay", "5", "--", fields["text"])
    elif kind == "key":
        run("xdotool", "key", "+".join(fields["keys"]))
    else:
        run("xdotool", *args)


def bar(frame, x, y, across):
    """Các thanh cuộn gần nhất ở bên phải điểm x, y, hoặc ở bên dưới khi across: dải hẹp một màu theo bề rộng, có viền suốt hai bên."""
    # Lần cuộn trước để con trỏ chuột nằm ngay trên thanh cuộn, nên bỏ các hàng hay cột có hình con trỏ.
    clear = lambda v, axis: not frame.tip or not -4 <= v - frame.tip[axis] <= 22
    if across:
        picked = [c for c in range(max(0, x - 80), min(frame.w, x + 80), 4) if clear(c, 0)]
        lines = [[row[c] for c in picked] for row in frame.band(0, frame.w)[y:]]
    else:
        lines = list(zip(*(row for r, row in enumerate(frame.band(x, frame.w)) if y - 80 <= r < y + 80 and r % 4 == 0 and clear(r, 1))))
    share = lambda test: sum(map(test, range(len(lines[0])))) / len(lines[0])
    found, start = [], None
    for c in range(len(lines)):
        flat = c < len(lines) - 1 and share(lambda i: abs(lines[c][i] - lines[c + 1][i]) <= 2) >= 0.95
        if flat and start is None:
            start = c
        elif not flat and start is not None:
            edges = [(start, lines[max(0, start - 3):start]), (c, lines[c + 1:c + 4])]
            if 4 <= c - start <= 22 and all(near and share(lambda i: max(abs(line[i] - lines[at][i]) for line in near) > 5) >= 0.9 for at, near in edges):
                found.append((start + c) // 2)
            start = None
    return [(x, y + c) if across else (x + c, y) for c in found[:3]]


def wider(frame, x, y):
    """Khung chứa điểm này còn phần khuất theo chiều ngang không: thanh cuộn ngang gồm hai đoạn khác màu, tay kéo và rãnh."""
    whole = frame.band(0, frame.w)
    for _, at in bar(frame, x, y, True):
        same = lambda c, tone, rows: all(abs(row[c] - tone) <= 2 for row in rows)
        def reach(c, step):  # hết đoạn một màu ở cả năm hàng kể từ cột c
            tone = whole[at][c]
            while 0 <= c < frame.w and same(c, tone, whole[at - 2:at + 3]):
                c += step
            return c
        def thin(c, end):  # đoạn đủ dài và không phải mảng nền cao hơn thanh cuộn
            middle = (c + end) // 2
            return abs(end - c) >= 12 and not any(same(middle, whole[at][middle], part) for part in (whole[max(0, at - 14):at + 1], whole[at:at + 15]))
        left, right = reach(x, -1), reach(x, 1)
        if not thin(left, right):
            continue
        for edge, step in ((left, -1), (right, 1)):  # giữa hai đoạn chỉ có viền
            for c in range(edge, edge + 4 * step, step):
                if 0 <= c < frame.w and thin(c, reach(c, step)) and abs(whole[at][c] - whole[at][x]) > 8:
                    return True
    return False


def slide(a, b, x):
    """Nội dung quanh cột x đã trôi lên bao nhiêu điểm và khung trôi cao bao nhiêu. Không còn phần chung thì quãng trôi là None."""
    left, right = max(0, x - 150), min(a.w, x + 150)
    old, new = a.band(left, right), b.band(left, right)
    moved = [i for i, (p, q) in enumerate(zip(old, new)) if p != q]
    if not moved:
        return None, 0
    top, bottom, places, votes = moved[0], moved[-1] + 1, {}, {}
    drawn_on = lambda row: max(row) - min(row) > 30
    for i in range(top, bottom):
        if drawn_on(old[i]):
            places.setdefault(old[i], []).append(i)
    for i in range(top, bottom):
        spots = places.get(new[i], ())
        for j in spots if len(spots) <= 4 else ():
            votes[j - i] = votes.get(j - i, 0) + 1

    def shared(d):
        """Số hàng trùng nhau khi trôi d điểm. Bảng có nhiều dòng giống nhau nên phải đa số hàng của phần chồng nhau trùng mới tính."""
        rows = [i for i in range(max(top, top - d), min(bottom, bottom - d)) if drawn_on(new[i])]
        good = sum(new[i] == old[i + d] for i in rows)
        return good if good >= 0.6 * len(rows) else 0
    best = max((d for d in sorted(votes, key=votes.get)[-6:] if d), key=shared, default=0)
    return best if best and shared(best) >= 8 else None, bottom - top


SCROLL = {"cuon_xuong": "5", "cuon_len": "4", "cuon_phai": "5", "cuon_trai": "4"}
BACK = {"cuon_xuong": "cuon_len", "cuon_len": "cuon_xuong", "cuon_phai": "cuon_trai", "cuon_trai": "cuon_phai"}
bars = {}  # (điểm con lăn không ăn, cuộn ngang) -> chỗ ăn trên thanh cuộn của vùng đó


def wheel(kind, n, x, y):
    if http_mode:
        if kind in ("cuon_phai", "cuon_trai"):
            raise Stop("màn hình này không cuộn ngang bằng con lăn được, hãy kéo thanh cuộn ngang bằng keo")
        while n:
            part = min(10, n)
            send("scroll", x=x, y=y, dy=part if kind == "cuon_xuong" else -part)
            n -= part
        return
    spin = ["click", "--delay", "10", "--repeat", str(n), SCROLL[kind]]
    if kind in ("cuon_phai", "cuon_trai"):
        spin = ["keydown", "shift", *spin, "keyup", "shift"]
    send("scroll", "mousemove", str(x), str(y), *spin)


def holds(before, now, point):
    """Vùng vừa trôi có chứa điểm này không, để không cuộn nhầm vùng bên cạnh."""
    spots = now.spots(before)
    xs, ys = [i % now.stride * 2 for i in spots], [i // now.stride * 2 for i in spots]
    return rolled(before, now) and min(xs) - 20 <= point[0] <= max(xs) + 20 and min(ys) - 20 <= point[1] <= max(ys) + 20


def _scrollbar_geom(frame, x, y, across):
    """Tìm hình học (bar_pos, t0, t1, th0, th1) của rãnh và tay kéo thanh cuộn gần (x, y). Không thấy thì trả None."""
    axis_len = frame.w if across else frame.h
    other_len = frame.h if across else frame.w
    start_pos = x if across else y
    if axis_len < 40 or other_len < 20:
        return None
    val = (lambda p, q: frame.full[q * frame.w + p]) if across else (lambda p, q: frame.full[p * frame.w + q])
    for bx, by in bar(frame, x, y, across):
        bar_pos = by if across else bx
        lo, hi = max(0, bar_pos - 2), min(other_len, bar_pos + 3)
        tones, ok_mask = [], []
        for p in range(axis_len):
            band_vals = [val(p, q) for q in range(lo, hi)]
            flat = max(band_vals) - min(band_vals) <= 4
            tone = band_vals[len(band_vals) // 2]
            top_diff = any(abs(val(p, q) - tone) > 2 for q in range(max(0, bar_pos - 14), bar_pos))
            bot_diff = any(abs(val(p, q) - tone) > 2 for q in range(bar_pos + 1, min(other_len, bar_pos + 15)))
            tones.append(tone)
            ok_mask.append(flat and top_diff and bot_diff)
        seed = start_pos if 0 <= start_pos < axis_len and ok_mask[start_pos] else next(
            (start_pos + d for r in range(1, 21) for d in (-r, r) if 0 <= start_pos + d < axis_len and ok_mask[start_pos + d]), None
        )
        if seed is None:
            continue
        def expand(pos, step):
            last, gap = pos, 0
            cur = pos + step
            while 0 <= cur < axis_len:
                if ok_mask[cur]:
                    last, gap = cur, 0
                else:
                    gap += 1
                    if gap > 3:
                        break
                cur += step
            return last
        t0, t1 = expand(seed, -1), expand(seed, 1)
        track_len = t1 - t0 + 1
        if track_len < 40:
            continue
        runs = []
        p = t0
        while p <= t1:
            if not ok_mask[p]:
                p += 1
                continue
            r0, rt = p, tones[p]
            while p <= t1 and ok_mask[p] and abs(tones[p] - rt) <= 4:
                p += 1
            if p - r0 >= 3:
                runs.append((r0, p - 1, rt))
        if len(runs) < 2:
            continue
        merged = [runs[0]]
        for r0, r1, rt in runs[1:]:
            pr0, pr1, prt = merged[-1]
            if r0 - pr1 <= 4 and abs(rt - prt) <= 4:
                merged[-1] = (pr0, r1, prt)
            else:
                merged.append((r0, r1, rt))
        if len(merged) < 2:
            continue
        thumb = None
        if len(merged) == 2:
            a, b = merged
            if abs(a[2] - b[2]) > 5:
                def _span(seg):
                    pm = (seg[0] + seg[1]) // 2
                    t = seg[2]
                    q0 = q1 = bar_pos
                    while q0 > 0 and abs(val(pm, q0 - 1) - t) <= 4:
                        q0 -= 1
                    while q1 + 1 < other_len and abs(val(pm, q1 + 1) - t) <= 4:
                        q1 += 1
                    return q1 - q0 + 1
                sa, sb = _span(a), _span(b)
                if sa != sb:
                    thumb = a if sa < sb else b
                else:
                    side = bar_pos - 20 if bar_pos >= 20 else min(other_len - 1, bar_pos + 20)
                    bg = sorted(val(p, side) for p in range(t0, t1 + 1, max(1, track_len // 12)))
                    bg_tone = bg[len(bg) // 2] if bg else 255
                    da, db = abs(a[2] - bg_tone), abs(b[2] - bg_tone)
                    thumb = (a if da > db else b) if da != db else min((a, b), key=lambda r: r[1] - r[0])
        elif len(merged) == 3:
            left_r, mid_r, right_r = merged
            if abs(left_r[2] - right_r[2]) <= 4 and abs(mid_r[2] - left_r[2]) > 5:
                thumb = mid_r
        if thumb is None:
            dominant = max(merged, key=lambda r: r[1] - r[0])
            cands = [r for r in merged if r is not dominant and abs(r[2] - dominant[2]) > 5]
            if cands:
                thumb = max(cands, key=lambda r: r[1] - r[0])
        if thumb is None:
            continue
        th0, th1, _ = thumb
        th_len = th1 - th0 + 1
        if 10 <= th_len <= int(0.92 * track_len):
            return bar_pos, t0, t1, th0, th1
    return None


def scroll_to(frame, point, target):
    """Kéo thanh cuộn của vùng tại point tới dau, cuoi, trai, phai hoặc phần trăm 0..100."""
    across = target in ("trai", "phai")
    geom = _scrollbar_geom(frame, *point, across)
    if geom is not None:
        bar_pos, t0, t1, th0, th1 = geom
        th_len = th1 - th0 + 1
        th_mid = (th0 + th1) // 2
        half = max(6, th_len // 2)
        if target in ("dau", "trai"):
            dst = t0 + half
        elif target in ("cuoi", "phai"):
            dst = t1 - half
        else:
            pct = max(0, min(100, int(target)))
            dst = int(t0 + th_len / 2 + (pct / 100.0) * max(0, (t1 - t0 + 1) - th_len))
        dst = max(t0 + 2, min(t1 - 2, dst))
        if abs(dst - th_mid) <= 2:
            return frame, False, "tay kéo đã ở đúng vị trí cần tới"
        if across:
            send("drag", "mousemove", str(th_mid), str(bar_pos), "mousedown", "1", "mousemove", str(dst), str(bar_pos), "mouseup", "1",
                 x=th_mid, y=bar_pos, to_x=dst, to_y=bar_pos)
        else:
            send("drag", "mousemove", str(bar_pos), str(th_mid), "mousedown", "1", "mousemove", str(bar_pos), str(dst), "mouseup", "1",
                 x=bar_pos, y=th_mid, to_x=bar_pos, to_y=dst)
        now = stable()
        return now, not now.still(frame), f"kéo thanh cuộn tới {target}"
    if not across and target in ("dau", "cuoi"):
        kind = "cuon_len" if target == "dau" else "cuon_xuong"
        step_n = 10 if http_mode else 40
        cur = frame
        for _ in range(3 if http_mode else 4):
            nxt = scroll(kind, step_n, point, cur)
            if not rolled(cur, nxt):
                break
            cur = nxt
        return cur, rolled(frame, cur), f"cuộn tới {target} (không thấy thanh cuộn)"
    if not across and target.isdigit():
        step_n = 10 if http_mode else 40
        cur = frame
        for _ in range(2 if http_mode else 3):
            nxt = scroll("cuon_len", step_n, point, cur)
            if not rolled(cur, nxt):
                break
            cur = nxt
        n = max(1, round(int(target) * 12 / 100))
        cur = scroll("cuon_xuong", n, point, cur)
        return cur, not cur.still(frame), (
            f"cuộn ước lượng tới {target}% (không thấy thanh cuộn để kéo; "
            "nếu xem PDF bị trắng/quá to hãy bấm nút thu nhỏ '-' hoặc dùng doc_het)"
        )
    if across and not http_mode:
        kind = "cuon_trai" if target == "trai" else "cuon_phai"
        nxt = scroll(kind, 12, point, frame)
        return nxt, rolled(frame, nxt), f"cuộn ngang tới {target}"
    return frame, False, "không tìm thấy thanh cuộn để kéo"


def scroll(kind, n, point, before):
    """Cuộn rồi trả khung mới. Vùng không nhận con lăn thì quay con lăn ngay trên thanh cuộn của nó, không bấm gì."""
    across = kind in ("cuon_phai", "cuon_trai")
    if http_mode and across:
        geom = _scrollbar_geom(before, *point, True)
        if geom is not None:
            bar_pos, t0, t1, th0, th1 = geom
            th_len = th1 - th0 + 1
            th_mid = (th0 + th1) // 2
            step_px = max(20, int(0.35 * (t1 - t0 + 1)))
            half = max(6, th_len // 2)
            dst = min(t1 - half, th_mid + step_px) if kind == "cuon_phai" else max(t0 + half, th_mid - step_px)
            if abs(dst - th_mid) <= 2:
                return before
            send("drag", "mousemove", str(th_mid), str(bar_pos), "mousedown", "1", "mousemove", str(dst), str(bar_pos), "mouseup", "1",
                 x=th_mid, y=bar_pos, to_x=dst, to_y=bar_pos)
            return stable()
        raise Stop("màn hình này không cuộn ngang bằng con lăn được, hãy kéo thanh cuộn ngang bằng keo")
    wheel(kind, n, *bars.get((point, across), point))
    now = stable(fast=not across, before=before)
    if rolled(before, now) or (point, across) in bars:
        bars.setdefault((point, across), point)  # chỗ này ăn con lăn, lần sau không trôi nữa tức là đã hết
        return now
    for spot in bar(before, *point, across):  # dải đầu có khi chỉ là lề trống giữa mép tài liệu và thanh cuộn
        wheel(kind, n, *spot)
        now = stable(fast=not across, before=now)
        if holds(before, now, point):
            bars[point, across] = spot
            break
        if holds(before, now, spot):  # thanh cuộn của vùng khác, trả lại chỗ cũ. Đổi ở nơi khác là do chuột vừa dời đi, trả lại là làm trôi chính vùng này
            wheel(BACK[kind], n, *spot)
            now = stable(fast=not across, before=now)
    return now


def glide(kind, point, before, now=None, blind=1, return_measured=False):
    """Cuộn gần một khung mà vẫn còn phần chung: một nấc để đo (now là khung sau nấc đó nếu đã cuộn) rồi trôi nốt.
    Trả khung mới và số nấc. Không đo được thì dùng blind nấc."""
    now = now or scroll(kind, 1, point, before)
    shift, height = slide(before, now, point[0])
    n = max(1, min(40, int(0.85 * height / abs(shift)))) if shift else blind
    res = scroll(kind, n - 1, point, now) if n > 1 and rolled(before, now) else now
    return (res, n, bool(shift)) if return_measured else (res, n)


def rolled(a, b):
    """Khung có trôi không: một dòng chữ trôi đổi hàng trăm điểm, đồng hồ chỉ vài chục, ô địa chỉ hiện ra lúc chuột lướt qua liên kết thì nằm ở góc dưới."""
    spots = b.spots(a)
    return len(spots) > 60 and not footer(b, spots)


def spread(before, now, x, y):
    """Vùng vừa được chọn có lan ra ngoài ô này không: ở bảng tính hay trang văn bản, chọn hết là chọn cả trang."""
    left, right, *_ = field(before, x, y)
    # Chỉ đếm ở nền phẳng: chọn hết chữ trong một ô thì trình duyệt cũng vẽ lại nét chữ cả trang, nhưng nền vẫn nguyên.
    a, b = before.gray, now.gray
    beyond = sum(abs(p - q) > 8 and p == a[i - 1] and q == b[i - 1] and abs(i // now.stride * 2 - y) > 40 and not left <= i % now.stride * 2 <= right
                 for i, (p, q) in enumerate(zip(a, b)))
    return beyond > 0.01 * len(b)


def perform(kind, point, text, frame):
    """Trả về lời báo thêm cho model, nếu có. go không kèm chỗ bấm thì gõ ngay tại con trỏ."""
    x, y = point or (0, 0)
    move = ("mousemove", str(x), str(y))
    click = lambda: send("click", *move, "click", "1", x=x, y=y)
    note = ""
    if kind == "bam_dup":
        send("double_click", *move, "click", "--repeat", "2", "1", x=x, y=y)
    elif kind in ("bam", "go"):
        if point:
            click()
        if kind == "go" and point:
            before = shot()
            jumped = False
            if http_mode:
                send("key", keys=["ctrl", "a"])
            else:
                send("key", keys=["ctrl", "End"])
                if rolled(before, shot()):
                    jumped = True
                    send("key", keys=["ctrl", "Home"])
                else:
                    send("key", keys=["ctrl", "shift", "Home"])
            time.sleep(timeout(0 if http_mode else 0.1))
            if jumped or spread(before, shot(), x, y):
                click()  # xóa lúc này là mất cả trang
                note = ", chỗ này không phải ô nhập riêng nên chỉ gõ tại chỗ bấm, không xóa gì"
            else:
                send("key", keys=["BackSpace"])
        if kind == "go" and text:
            look = lambda: Frame(request())  # không che chỗ con trỏ: nó đứng yên, còn chữ ngắn vừa dán thì nằm lọt dưới nó
            dated = http_mode and re.fullmatch(r"\d+([/:-]\d+)+([, ]+\d+(:\d+)+)?\s*([AaPp][Mm])?", text.strip())
            old = look() if dated else None
            send("type", text=unicodedata.normalize("NFC", text))
            if old and stable() and look().still(old):
                # Ô ngày, ô giờ của trình duyệt bỏ qua chữ dán, chỉ nhận từng phím. Bấm mũi tên mà chỉ một mảng nhỏ đổi thì đúng là nó,
                # còn đổi rộng là vừa sang ô khác của bảng tính đã có sẵn đúng chữ này, phải quay lại ngay.
                for key, back in (("Left", "Right"), ("Right", "Left")):
                    send("key", keys=[key])
                    spots = stable().spots(before if point else old)
                    if spots:
                        break
                rows, cols = [i // old.stride for i in spots], [i % old.stride for i in spots]
                if spots and (max(rows) - min(rows) > 20 or max(cols) - min(cols) > 45):
                    send("key", keys=[back])
                elif spots:  # lùi về đoạn đầu rồi gõ: đủ hai chữ số thì ô tự sang đoạn sau, riêng năm thì phải bấm sang
                    full = re.sub(r"(?<!\d)(?=\d(?!\d))", "0", text)
                    for key in ["left"] * len(re.findall(r"\d+", text)) + re.findall(r"(?<=\d{4})(?=\D+\d)|\d|[/-]|[AaPp]", full):
                        send("key", keys=key_names(key or "right"))
                    note = ", ô này không nhận chữ dán nên đã gõ từng số vào các đoạn từ trái sang. Nhìn ảnh xem đúng ngày chưa: ô ghi mm/dd/yyyy thì tháng đứng trước"
    elif kind == "phim":
        send("key", keys=key_names(text))
    elif kind == "keo":
        u, v = frame.point(*map(int, text.split(",")))
        send("drag", *move, "mousedown", "1", "mousemove", str(u), str(v), "mouseup", "1",
             x=x, y=y, to_x=u, to_y=v)
    else:
        raise ValueError
    return note


def sequence():
    global sent, tip
    steps, base, room, shown = req["buoc"], req.get("tu", 0), req.get("cho", 8), req.get("thay", 0)
    lines, kept, refreshed, points = [], [], [], [tuple(p) for p in req.get("diem", [])]
    acted, moving, fresh, typed = bool(req.get("da_lam")), False, False, req.get("o_nhap", [])
    current = previous = ref = None
    sent = i = 0
    stopped = False
    changed = False  # bước vừa rồi có làm màn hình đổi không
    missed = None  # lần bấm gần nhất mà màn hình không đổi
    faint = None  # lần bấm gần nhất mà chỉ dòng chữ ở góc dưới bên trái đổi
    clean = None  # khung ngay trước lần bấm gần nhất, con trỏ chuột chưa che chữ ở chỗ bấm
    stuck = ""  # loại của bước cuộn hay kéo gần nhất nếu nó không có tác dụng
    max_pct = 0.0
    last_point = None
    last_full = None
    cache = {}

    def _full_num():
        return int(re.sub(r"\D", "", last_full.name)) if last_full else req["start"] + len(kept) - 1

    newest = lambda: last_full or (root / f"mh_{req['start'] + len(kept) - 1}.png")  # luôn trỏ ảnh toàn màn hình gần nhất, không ghi đè ảnh phóng to

    def seen():
        """Các khung model đã thấy lúc chọn chuỗi bước này, mới trước."""
        for n in range(shown, max(0, shown - 60), -1):
            if n not in cache and (path := root / f"mh_{n}.gray").exists():
                cache[n] = Frame.load(path)
            if n in cache:
                yield n, cache[n]

    def keep(frame, label, final=False):
        nonlocal previous, fresh, last_full
        if previous and frame.still(previous):
            lines.append(f"{label}: như ảnh {_full_num()}")
            if final:
                path = newest()
                if str(path) not in kept:
                    refreshed.append(str(path))  # ảnh đã tính ở đoạn trước bước kiem
                frame.save(path)
            return
        if len(kept) >= room - 1 and not final:  # chừa chỗ cuối cho ảnh mới nhất
            lines.append(label + ": bỏ, đã đủ ảnh cho một lần gọi")
            return
        n = req["start"] + len(kept)
        path = root / f"mh_{n}.png"
        frame.save(path)
        kept.append(str(path))
        previous = frame
        last_full = path
        old = next((m for m, f in seen() if frame.same(f)), None)
        fresh = fresh or not old
        lines.append(f"{label}: ảnh {n}" + (f", giống hệt ảnh {old} đã xem" if old else ""))

    def settle():
        """Phần mềm tải chậm thì khung vừa chụp có thể đã cũ, nên nhìn lại trước khi đưa ảnh cho model."""
        nonlocal current, missed, faint, moving
        if timeout() < 1:
            return
        now = shot()
        if len(now.spots(current)) >= 0.001 * len(now.gray):  # ít hơn thì chỉ là đồng hồ hay con trỏ nhấp nháy
            now = stable()
            lines.append("rồi màn hình tự đổi tiếp")
            missed, faint, moving = None, None, True
        current = now

    def percent(count):
        share = 100 * count / len(current.gray)
        return "dưới 0,01" if 0 < share < 0.01 else f"{share:.2f}".rstrip("0").rstrip(".").replace(".", ",")

    def read_down(label, point, onward):
        """Về đầu vùng rồi cuộn xuống từng đoạn tới hết, mỗi đoạn một ảnh. Nấc đầu dùng để tìm chỗ ăn con lăn và đo, sau đó mỗi lần trôi gần một khung."""
        nonlocal current, stuck
        if wider(current, *point):
            lines.append(label + ": khung này còn phần khuất theo chiều ngang, xem thêm bằng " + ("keo thanh cuộn ngang" if http_mode else "cuon_phai"))
        start = current
        for spot in (point, *bar(start, *point, False)):
            for kind in ("cuon_xuong", "cuon_len"):
                before = current
                wheel(kind, 1, *spot)
                current = stable()
                if holds(before, current, point):
                    bars[point, False] = spot
                    break
                if holds(before, current, spot):
                    wheel(BACK[kind], 1, *spot)
                    current = stable()
            if (point, False) in bars:
                break
        else:
            before = current
            if not onward:  # đứng ở giấy trắng cuối tài liệu thì trôi một nấc không thấy chữ nào đổi
                wheel("cuon_len", 1, *point)  # đưa chuột từ thanh cuộn về trước, để chỗ sáng lên theo chuột không bị coi là đã trôi
                before = stable()
                wheel("cuon_len", 10 if http_mode else 40, *point)
                current = stable()
            if not rolled(before, current):
                if ref is None or not current.still(ref):
                    keep(current, label)
                lines.append(label + ": không cuộn được, hoặc chỉ dài một khung")
                stuck = "doc_het"
                return
            bars[point, False] = point
        if onward and kind == "cuon_len":  # đang ở cuối sẵn, trả lại chỗ cũ
            current = scroll("cuon_xuong", 1, point, current)
            lines.append(label + ": đã tới cuối")
            return
        above, n, moved_once = not onward, 0, False
        while above:  # khung hay mở ra ở giữa hoặc giữ chỗ cuộn của mục trước
            before = current
            current = scroll("cuon_len", 10 if http_mode else 40, point, before)  # HTTP nhận tối đa 10 nấc mỗi lệnh, mỗi lệnh gần một giây
            above = rolled(before, current) and not current.still(start)
        if onward:
            current, step_n, measured = glide("cuon_xuong", point, before, current, blind=3, return_measured=True)
            n = step_n if measured else 0
            moved_once = True
        while len(kept) < room - 1:
            if moved_once or n or ref is None or not current.still(ref):  # đầu tài liệu mà model vừa xem thì không gửi lại
                keep(current, label)
            before = current  # đo ở đầu tài liệu, vì nấc dò gần cuối có khi chỉ trôi một phần
            if n:
                current = scroll("cuon_xuong", n, point, before)
            else:
                current, step_n, measured = glide("cuon_xuong", point, before, blind=3, return_measured=True)
                if measured:
                    n = step_n
            moved_once = True
            if not rolled(before, current):
                lines.append(label + ": đã tới cuối")
                return
        lines.append(label + ": CHƯA tới cuối, đọc tiếp bằng doc_het với chu là tiep")
        return True

    try:
        connect(req["channel"])
        if shown:
            ref_n = next((m for m in range(shown, max(0, shown - 20), -1) if (root / f"mh_{m}.gray").exists()), None)
            if ref_n is not None:
                ref = Frame.load(root / f"mh_{ref_n}.gray")
                tip = ref.tip
        if req.get("chuot"):  # đi tiếp sau bước kiem thì chuột không còn ở chỗ trong ảnh đã xem
            tip = tuple(req["chuot"])
        if req.get("giu"):
            prev_n = next((m for m in range(req["start"] - 1, max(0, req["start"] - 20), -1) if (root / f"mh_{m}.gray").exists()), None)
            if prev_n is not None:
                last_full = root / f"mh_{prev_n}.png"
                previous = Frame.load(last_full.with_suffix(".gray"))
        current = shot()
        if not steps and not shown:  # lần xem đầu: phần mềm có thể chưa kịp vẽ cửa sổ
            current = drawn(current)
        while i < len(steps):
            sent = 0
            timeout()
            step = steps[i]
            kind, text = step["loai"], step["chu"]
            point = current.point(step["x"], step["y"])
            label = f"{base+i+1} {kind}"
            kind = "go" if kind == "go_tiep" else kind  # tọa độ đã về 0
            if kind == "chup":
                settle()
                keep(current, label)
                i += 1
                continue
            if kind == "phong_to":
                settle()
                zx1, zy1, zx2, zy2 = crop_box(step["x"], step["y"], text)
                zoomed = crop_grid(current, zx1, zy1, zx2, zy2)
                if zoomed is None:
                    lines.append(f"{label}: không phóng to được vùng ({zx1},{zy1})-({zx2},{zy2})")
                elif len(kept) >= room - 1:
                    lines.append(f"{label}: bỏ, đã đủ ảnh cho một lần gọi")
                else:
                    n = req["start"] + len(kept)
                    path = root / f"mh_{n}.png"
                    path.write_bytes(zoomed[0])
                    kept.append(str(path))
                    lines.append(f"{label}: ảnh phóng to {n} vùng ({zx1},{zy1})-({zx2},{zy2}) (lưới tọa độ theo 0..1000 toàn màn hình)")
                i += 1
                continue
            target = kind in ("bam", "bam_dup", "keo") or kind == "go" and bool(step["x"] or step["y"])
            if target or kind in SCROLL or kind in ("doc_het", "cuon_toi"):
                label += f' ({step["x"]},{step["y"]})'
            if target and ref and all(math.dist(point, p) > 12 for p in points):
                # Bước đầu phải khớp ảnh mới nhất. Sau khi đã thao tác thì khớp ảnh nào đã xem cũng được, như danh sách thả xuống vừa mở lại.
                if moved(current, ref, point, kind, typed) and not (acted and any(not moved(current, f, point, kind, typed) for _, f in seen())):
                    lines.append(label + ": DỪNG, chưa bấm, màn hình chỗ này đã khác mọi ảnh bạn đã xem")
                    stopped = True
                    break
            if timeout() < 0.55:
                raise TimeoutError
            before, more = current, ""
            acted = True
            if kind == "doc_het":
                missed, faint, stuck = None, None, ""
                unread = read_down(label, point, text.startswith("tiep"))
                changed = not stuck
                moving = moving or changed
                if changed:
                    max_pct = max(max_pct, 100.0)
                i += 1
                if unread and (i < len(steps) or req.get("tam")):  # đi tiếp thì đoạn đang hiện không vào ảnh nào mà lần đọc sau lại bắt đầu từ dưới nó
                    stopped = True
                    break
                continue
            fast = fast_step(kind, text)
            if kind == "cuon_toi":
                current, _, note_s = scroll_to(before, point, text)
                more = ", " + note_s
            elif kind in SCROLL:
                current = scroll(kind, max(1, min(200, int(text))), point, before) if text else glide(kind, point, before, blind=3)[0]
            elif kind == "cho":  # bước trước đã làm màn hình đổi và đứng yên rồi thì chờ thêm chỉ để chắc
                time.sleep(timeout(min(1 if changed else 5, float(text))))
                current, more = stable(), step.get("nhac", "")
            else:
                more = perform(kind, target and point, text, current)
                current = stable(fast=fast, before=before, wait_for_change=kind in ("bam", "bam_dup"))
            spots = current.spots(before)
            changed = not current.still(before)
            pct_val = (100.0 * len(spots) / len(current.gray)) if changed else 0.0
            max_pct = max(max_pct, pct_val)
            missed = None if changed else point if target else missed
            faint = (point if target and footer(current, spots) else None) if changed else faint
            moving = moving or changed and not faint
            if kind != "cho" or changed:
                stuck = kind if kind in (*SCROLL, "cuon_toi") and not (rolled(before, current) if kind in SCROLL else changed) or kind == "keo" and (faint or not changed) else ""
            if target:
                points.append(point)
                clean = before
                last_point = [step["x"], step["y"]]
            if kind == "go" and target:
                typed.append(field(before, *point))  # gõ rồi thì nét chữ nhiều dòng thẳng cột trông như viền
            note = (where(current, spots) if changed and len(spots) < 0.03 * len(current.gray) else "") + more
            if kind in ("cuon_xuong", "cuon_len") and not stuck and pct_val >= 1.0 and slide(before, current, point[0])[0] is None:
                band_rows = current.band(max(0, point[0] - 150), min(current.w, point[0] + 150))[current.h // 4:]
                ink_rows = sum(1 for r in band_rows if r and max(r) - min(r) > 30)
                if ink_rows >= 12:
                    note += ", không còn phần chung với khung trước nên có thể đã nhảy qua một đoạn: cuộn ít nấc hơn hoặc dùng doc_het"
                else:
                    note += ", phần dưới trống trắng (có thể đã hết nội dung trang tài liệu)"
            lines.append(f"{label}: đổi {percent(len(spots) if changed else 0)}%" + note)
            i += 1
            sent = 0
            if i == len(steps) and not (fast and kind != "go" and changed and current.settled):
                settle()
            if stuck and kind in SCROLL:
                j, last = i, None
                while j < len(steps) and (steps[j]["loai"] == "chup" or steps[j]["loai"] == kind and math.dist(current.point(steps[j]["x"], steps[j]["y"]), point) < 60):
                    last = j if steps[j]["loai"] == kind else last
                    j += 1
                if last is not None:
                    lines.append(f"bỏ bước {base+i+1}–{base+last+1} vì không cuộn thêm được")
                    i = last + 1
    except Exception as exc:
        stopped = True
        reason = "hết giờ" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else type(exc).__name__
        if isinstance(exc, RuntimeError):
            reason = f"HTTP {exc.args[0]}"
        elif isinstance(exc, Stop):
            reason = str(exc)
        if sent:
            lines.append(f"{base+i+1}: đã gửi {sent} lệnh, chưa rõ kết quả ({reason}), không gửi lại khi chưa xem ảnh")
            i += 1
            try:
                current = shot()
            except Exception:
                lines.append("Không chụp được sau lỗi, ảnh gần nhất có thể đã cũ")
        else:
            lines.append(f"{base+i+1}: DỪNG, {reason}")
    result = dict(ok=not stopped, xong=base + i, diem=points, da_lam=acted, o_nhap=typed, chuot=tip, doi=moving,
                  max_pct=round(max_pct, 4), last_point=last_point)
    if current and req.get("tam") and not stopped:  # còn bước kiem ở sau, ảnh này chỉ để kiểm
        checkpoint = root / "mh_tam.png"
        current.save(checkpoint)
        same = ref and not acted and req["start"] - 1 == shown and current.still(ref)
        return with_images(dict(result, text="\n".join(lines), paths=kept, moi=fresh, vua_xem=bool(same)),
                           [*kept, str(checkpoint)] if not same else kept)
    if current:
        keep(current, "Ảnh cuối", final=True)
    stay = req.get("dau") and points and current and ref and len(current.spots(ref)) < 0.1 * len(current.gray)  # sang trang khác rồi thì dấu và số y vô nghĩa
    spot = missed or faint or stay and points[-1]
    sharp = clean if missed or faint else current
    near = rows(sharp, *spot) if spot and current else []
    line, words = beside(sharp, *spot, near) if current and (missed or faint) else (0, [])
    if spot and current and (marked := mark(current, *spot, near)):
        newest().write_bytes(square(marked))
        lines.append("Hai vạch đỏ trên ảnh cuối do công cụ vẽ thêm, chỗ vừa bấm nằm giữa hai vạch" + (
            f". Số đỏ cạnh mỗi dòng chữ là y của đúng dòng đó: {', '.join(map(str, near))}. Bấm dòng nào thì dùng đúng số ghi cạnh dòng đó" if near else "") + (
            f". Trên dòng y={line} có chữ ở x: {', '.join(map(str, words))}" if words else "") + (
            "" if stuck == "keo" else ". Lần bấm này không làm màn hình đổi. Ô chọn mà danh sách không hiện ra thì chọn bằng phim: Down, Up rồi Return" if missed
            else ". Lần bấm này chỉ làm đổi dòng chữ ở góc dưới bên trái, xem hai vạch đã kẹp đúng chỗ định bấm chưa" if faint else ""))
    if (req.get("auto_zoom") and not req.get("tam") and not stopped and current
            and last_point and (not moving or max_pct < 0.5) and len(kept) < room):
        zx1 = max(0, min(700, last_point[0] - 150))
        zy1 = max(0, min(700, last_point[1] - 150))
        zx2, zy2 = zx1 + 300, zy1 + 300
        zoomed = crop_grid(current, zx1, zy1, zx2, zy2, mark_pt=current.point(*last_point))
        if zoomed is not None:
            n = req["start"] + len(kept)
            path = root / f"mh_{n}.png"
            path.write_bytes(zoomed[0])
            kept.append(str(path))
            lines.append(f"Ảnh phóng to {n}: tự động phóng to 2x vùng ({zx1},{zy1})-({zx2},{zy2}) quanh chỗ vừa thao tác "
                         f"({last_point[0]},{last_point[1]}) kèm lưới tọa độ 0..1000 toàn màn hình và dấu cộng đỏ.")
    if stuck == "keo":
        lines.append("Kéo không có tác dụng: đã hết chỗ kéo, hoặc chưa bám trúng. Danh sách dài thì đọc bằng doc_het tại giữa danh sách, công cụ tự tìm chỗ cuộn và báo khi tới cuối")
    elif stuck in SCROLL:
        lines.append(f"Không cuộn thêm được ở đây, gần như chắc là vùng này đã tới {'đầu' if stuck in ('cuon_len', 'cuon_trai') else 'cuối'}. "
                     "Chỉ kéo thanh cuộn bằng keo khi ảnh cho thấy nó còn khoảng trống ở phía đó")
    if refreshed:
        result["cap_nhat"] = refreshed
    return with_images(dict(result, text="\n".join(lines), paths=kept, moi=fresh), [*kept, *refreshed])


def with_images(result, paths):
    if req.get("inline_imgs") and paths:
        # 2.5 MB ảnh thô thành khoảng 3.34 MB base64, chừa chỗ cho phần JSON trong 4 MB stdout.
        remaining, blobs = 2_500_000, {}
        for name in paths:
            path = Path(name)
            try:
                if path.stat().st_size <= remaining:
                    raw = path.read_bytes()
                    if len(raw) <= remaining:
                        blobs[name] = base64.b64encode(raw).decode("ascii")
                        remaining -= len(raw)
            except OSError:
                pass  # vẫn trả đường dẫn để bên gọi thử tải tệp đã chụp
        if blobs:
            result["blobs"] = blobs
    return result


def drawn(frame, seconds=9):
    """Chờ tới khi màn hình không còn một màu."""
    end = time.monotonic() + seconds
    while max(frame.gray) - min(frame.gray) < 8 and time.monotonic() < end and timeout() > 1:
        time.sleep(0.5)
        frame = shot()
    return frame


def main():
    if "probe" not in req:
        return sequence()
    while True:
        wait = False
        for channel in req["probe"]:
            try:
                connect(channel)
                frame = shot()
                # Màn hình ảo dò được mà đề không nhắc tới, lại trống trơn, thì là đồ dùng của máy, không phải phần mềm của đề.
                if channel.get("do") and not any(b != frame.gray[0] for b in drawn(frame, 6).gray):
                    continue
                return channel
            except RuntimeError as exc:
                wait = wait or exc.args[0] >= 500
            except (OSError, http.client.HTTPException, subprocess.SubprocessError):
                wait = True  # máy chủ màn hình có thể chưa lên
            except Exception:
                pass
        if not wait or timeout() < 3:
            return None
        time.sleep(1)


try:
    _out = json.dumps(main(), ensure_ascii=False)
    print(("\nT2:" + _out) if req.get("mark_out") else _out)
except Exception:
    _err = '{"ok":false,"text":"Không rõ kết quả, không gửi lại","paths":[]}'
    print(("\nT2:" + _err) if req.get("mark_out") else _err)
finally:
    close_connection()
'''

_ORIGIN = re.compile(r"https?://(?:\[[\da-f:]+\]|[\w.-]+)(?::\d+)?", re.I)
_TOKEN = re.compile(r"/app/[\w./-]*token[\w./-]*", re.I)
_DISPLAY = re.compile(r"\bDISPLAY=(:\d+)")
_COMMAND = re.compile(r"\b(?:xdotool|xclip|wmctrl|scrot|xwd)\b|\bimport\s+-window\b|\bDISPLAY\s*=|\bman_hinh\.py\b", re.I)
_DISCOVER = """for p in /app/.*token* /tmp/.X11-unix/X*; do
    if [ -f "$p" ] || [ -S "$p" ]; then echo "$p"; fi
done"""


# Đặt ngay sau ảnh: thử trên cùng một lượt mở đầu, có câu này v-pro bấm trúng 3/3, không có thì lệch cả 4/4.
COORDINATES = "Ảnh ngay trên là toàn màn hình hiện tại, cỡ 1000x1000. Tọa độ x, y của man_hinh là điểm ảnh trên ảnh này."
ZOOM_COORDINATES = ("Ảnh ngay trên là ảnh phóng to kèm lưới tọa độ quy về hệ 0..1000 toàn màn hình "
                    "(ảnh toàn màn hình 1000x1000 nằm ngay trước nó). Tọa độ x, y của man_hinh luôn theo hệ 0..1000 toàn màn hình.")
MAX_SHOTS = 8  # số ảnh mỗi lần gọi
_INLINE_ARG_LIMIT = 8_000  # chừa chỗ cho lớp bọc lệnh
_INLINE_OUTPUT_LIMIT = 4_000_000
_FETCH_OUTPUT_LIMIT = 16_000_000
_NET_CLIENT_RE = re.compile(r"\b(?:curl|wget|nc|ncat|http|fetch|requests|urllib|httpx|aiohttp|socket)\b", re.I)

Look = Callable[[bytes, str, float], Awaitable[str]]  # ảnh, điều cần kiểm -> chỗ sai, chuỗi rỗng khi đúng


class Screen:
    def __init__(self, box: Box, channel: dict[str, str]) -> None:
        self.box, self.channel = box, channel
        self.count = 0     # số ảnh đã đưa cho model, cũng là số thứ tự của ảnh mới nhất
        self.shots: list[tuple[str, str]] = []  # nhãn và ảnh, mọi ảnh đã đưa cho model: phiên tính đọc lại từ đây
        self.seen = 0      # ảnh mới nhất lúc model viết phản hồi đang chạy
        self.idle = 0      # số lần gọi liền nhau vô ích: màn hình không đổi, chỉ gặp lại ảnh đã xem, bị bước kiem chặn hoặc viết sai mẫu
        self._dead_hits: dict[tuple[tuple[str, int, int], ...], int] = {}
        self._micro_sig: tuple[tuple[str, int, int], ...] = ()
        self._micro_streak = 0
        self.look: Look | None = None    # đối chiếu ảnh với một điều, dùng cho bước kiem
        self.keep_dir: Path | None = None  # chỉ dùng khi gỡ lỗi: giữ bản sao ảnh cạnh nhật ký

    @staticmethod
    async def detect(box: Box, instruction: str) -> Screen | None:
        try:
            origins = dict.fromkeys(s.rstrip(".") for s in _ORIGIN.findall(instruction))
            tokens = [s.rstrip(".") for s in _TOKEN.findall(instruction)]
            displays = dict.fromkeys(_DISPLAY.findall(instruction))
            found = await box.run(_DISCOVER, 3)
            sockets = []
            for path in found.output.splitlines():
                if path.startswith("/app/"):
                    tokens.append(path)
                elif match := re.fullmatch(r"/tmp/\.X11-unix/X(\d+)", path):
                    sockets.append(":" + match[1])
            channels = [dict(kind="http", goc=goc, token=token)
                        for goc in origins for token in dict.fromkeys(tokens)]
            channels.extend(dict(kind="x11", display=d) for d in displays)
            channels.extend(dict(kind="x11", display=d, do=1) for d in sockets if d not in displays)
            if not channels or not (await box.write(f"{box_mod.OUT_DIR}/man_hinh.py", _REMOTE)).ok:
                return None
            channel = await _invoke(box, {"probe": channels}, 18)
            if channel in channels:
                return Screen(box, channel)
        except Exception:
            pass
        return None

    def blocks(self, command: str) -> str | None:
        goc = urlsplit(self.channel.get("goc", ""))
        # Trên chính máy này thì cổng mới phân biệt được màn hình với cơ sở dữ liệu hay dịch vụ khác.
        hostname = goc.hostname or ""
        local = hostname in ("localhost", "127.0.0.1", "::1")
        host_hit = False
        if hostname:
            if local:
                host = rf"(?:localhost|127\.0\.0\.1|\[?::1\]?):{goc.port or 80}\b"
                host_hit = bool(re.search(rf"(?<![\w.-])(?<![^/]/)(?<!^/){host}", command, re.I))
            elif "." in hostname:
                host = re.escape(hostname) + r"(?![\w.-])"
                host_hit = bool(re.search(rf"(?<![\w.-])(?<![^/]/)(?<!^/){host}", command, re.I))
            else:
                esc = re.escape(hostname)
                port_pat = rf"(?:https?://|(?<![\w.-])(?<![^/]/)(?<!^/)){esc}:{goc.port or 80}\b"
                url_pat = rf"https?://{esc}(?![\w.-])"
                word_pat = rf"(?<![\w.-])(?<![^/]/)(?<!^/){esc}(?![\w.-])"
                host_hit = bool(re.search(port_pat, command, re.I) or re.search(url_pat, command, re.I)
                                or (_NET_CLIENT_RE.search(command) and re.search(word_pat, command, re.I)))
        token = self.channel.get("token")
        if (_COMMAND.search(command) or host_hit
                or (token and (token in command or re.search(rf"(?<![\w./]){re.escape(token.removeprefix('/app/'))}(?![\w.])", command)
                               and token.removeprefix("/app/").startswith(".")))):
            return "Chỉ thao tác với màn hình bằng công cụ man_hinh."
        return None

    async def first(self) -> Outcome:
        return await self._run([], 14)

    async def act(self, args: dict, remaining: float) -> Outcome:
        steps, problem = _read_steps(args.get("buoc"))
        if problem:
            self.idle += 1  # viết sai mẫu cũng là một lần vô ích, từng có đề gửi lại y nguyên 17 lần
            return Outcome(problem + " Chưa gửi bước nào.", ok=False)
        if remaining <= 1:
            return Outcome("Hết giờ. Chưa gửi bước nào.", ok=False)
        sig = _dead_sig(steps)
        if sig and self._dead_hits.get(sig, 0) >= 2:
            self.idle += 1
            return Outcome(
                "Bị từ chối (chưa gửi bước nào): bạn vừa lặp lại đúng thao tác/tọa độ đã không làm màn hình thay đổi nhiều lần. "
                "BẮT BUỘC đổi sang tọa độ khác (đọc lại theo vạch đỏ/số y) hoặc dùng thao tác khác "
                "(dropdown dùng `bam` mở rồi `bam` mục chọn hoặc `phim` Down/Up+Return, KHÔNG dùng `go`; cuộn hết rồi thì dừng cuộn và làm việc tiếp theo).",
                ok=False,
            )
        started = time.monotonic()
        outcome = await self._run(steps, remaining - 1)
        outcome.text += f"\nCòn {int(remaining - (time.monotonic() - started))} giây."
        return outcome

    async def _run(self, steps: list[dict], limit: float) -> Outcome:
        """Chạy chuỗi bước, dừng lại nhìn ảnh ở mỗi bước kiem. Các phần nối nhau như một chuỗi liền."""
        deadline, total = time.monotonic() + limit, len(steps)
        lines, paths, ok, moved, fresh, start, wrong = [], [], True, False, False, 0, ""
        max_pct: float | None = None
        sig = _dead_sig(steps)
        state: dict[str, Any] = {}
        blobs: dict[str, bytes] = {}
        while True:
            stop = next((i for i in range(start, len(steps)) if steps[i]["loai"] == "kiem"), len(steps))
            left = min(150, deadline - time.monotonic())
            if left < 1:
                lines.append(f"{start + 1}: DỪNG, hết giờ")
                ok = False
                break
            auto_zoom = bool(stop >= len(steps) and (self.idle >= 1 or (sig and sig == self._micro_sig and self._micro_streak >= 1)))
            request = dict(channel=self.channel, thay=self.seen, start=self.count + 1, tu=start, cho=MAX_SHOTS - len(paths), giu=len(paths),
                           buoc=steps[start:stop], tam=stop < len(steps), dau=bool(wrong), auto_zoom=auto_zoom, **state)
            try:
                result = await _invoke(self.box, request, left)
                lines += [result["text"]] if result["text"] else []
                paths += result["paths"]
                self.count += len(result["paths"])
                for path in result.get("cap_nhat", ()):
                    blobs.pop(path, None)
                if isinstance(inline := result.get("blobs"), dict):
                    for path, encoded in inline.items():
                        try:
                            data = base64.b64decode(encoded, validate=True)
                        except (ValueError, TypeError):
                            continue
                        if (data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
                                and len(data) <= MAX_IMAGE_BYTES):
                            blobs[path] = data
            except Exception:
                return Outcome("\n".join(lines + [f"Không rõ chuỗi đã chạy tới đâu từ bước {start + 1}. Chụp lại màn hình xem, không gửi lại."]), ok=False)
            ok, moved, fresh = result["ok"], moved or result.get("doi", False), fresh or result.get("moi", False)
            if "max_pct" in result and result["max_pct"] is not None:
                val = float(result["max_pct"])
                max_pct = val if max_pct is None else max(max_pct, val)
            state = {k: result[k] for k in ("diem", "da_lam", "o_nhap", "chuot") if k in result}
            start = result.get("xong", stop)
            if not ok or stop >= len(steps):
                break
            if result.get("vua_xem"):
                lines.append(f"{stop + 1} kiem: bỏ qua, bạn vừa xem màn hình này")
            elif wrong := await self._check(steps[stop]["chu"], deadline - time.monotonic(),
                                            blobs.pop(f"{box_mod.OUT_DIR}/mh_tam.png", None)):
                lines.append(f"{stop + 1} kiem: DỪNG. {wrong}")
                steps = steps[:stop + 1]  # vòng sau chỉ còn chụp ảnh cuối
            else:
                lines.append(f"{stop + 1} kiem: " + ("không kiểm được ảnh, sắp hết giờ nên làm tiếp" if wrong is None else "đúng"))
            start = stop + 1
        if start < total:
            lines.append(f"Chưa gửi bước {start + 1}" + (f"–{total}" if total > start + 1 else ""))
        acted = any(s["loai"] not in ("chup", "cho", "kiem", "phong_to") for s in steps)
        joined = "\n".join(lines)
        is_micro = bool(acted and ok and not wrong and sig and moved and max_pct is not None and max_pct < 0.5)
        if is_micro:
            if sig == self._micro_sig:
                if not fresh:
                    self._micro_streak += 1
                    self._dead_hits[sig] = self._dead_hits.get(sig, 0) + 1
                else:
                    self._micro_sig, self._micro_streak = (), 0
                    self._dead_hits.pop(sig, None)
            else:
                self._micro_sig, self._micro_streak = sig, 1
                self._dead_hits[sig] = self._dead_hits.get(sig, 0) + 1
        elif moved and (fresh or "giống hệt ảnh" not in joined):
            self._micro_sig, self._micro_streak = (), 0
            self._dead_hits.clear()
        elif ok and not wrong and sig and acted:
            self._dead_hits[sig] = self._dead_hits.get(sig, 0) + 1
        zoomed = any(s["loai"] == "phong_to" for s in steps)
        text = "\n".join(lines + self._advice(((fresh and (moved or not acted)) or (zoomed and not acted)) and not wrong))
        return await self._show(text, paths, ok and not wrong, blobs)

    async def _check(self, claim: str, left: float, image: bytes | None = None) -> str | None:
        """Chuỗi rỗng khi màn hình đúng như model nghĩ, còn lại là lý do phải dừng. None khi không kiểm được mà sắp hết giờ: dừng lúc này chắc chắn dở việc."""
        started = time.monotonic()
        try:
            if image is None:
                image = await self.box.fetch(f"{box_mod.OUT_DIR}/mh_tam.png", MAX_IMAGE_BYTES)
            return await self.look(image, claim, min(75, left / 2))  # nghẽn hạn mức thì người lái gọi model cũng phải chờ y như vậy
        except Exception as exc:
            return None if left - (time.monotonic() - started) < 45 else f"không kiểm được ảnh ({type(exc).__name__}), tự xem ảnh cuối"

    def _advice(self, useful: bool) -> list[str]:
        self.idle = 0 if useful else self.idle + 1
        if self._micro_streak >= 2:
            return [f"Đã {self._micro_streak} lần thao tác tại cùng vị trí nhưng màn hình chỉ đổi rất nhỏ (<0,5%, "
                    "thường do bấm nhầm dropdown/ô chỉ đọc hoặc lệch nút). Hãy xem ảnh phóng to kèm lưới 0..1000 và đổi cách thao tác "
                    "(dropdown dùng bam mở rồi bam mục chọn hoặc phim Down/Up+Return, KHÔNG dùng go)."]
        if self.idle < 2:
            return []
        return [f"Đã {self.idle} lần gọi liền không được như ý, hoặc chỉ gặp lại màn hình đã xem. Đừng thử lại đúng các bước và tọa độ vừa rồi. "
                "Nếu chỉ để kiểm lại việc phần mềm đã báo ghi nhận thì thôi, làm việc tiếp theo hoặc gọi finish."]

    async def _show(self, text: str, paths: list[str], ok: bool, blobs: dict[str, bytes] | None = None) -> Outcome:
        outcome = Outcome(text, ok=ok)

        async def fetch(path: str) -> bytes | None:
            if blobs and path in blobs:
                return blobs[path]
            try:
                return await self.box.fetch(path, MAX_IMAGE_BYTES)
            except Exception:
                return None
        for path, data in zip(paths, await asyncio.gather(*map(fetch, paths))):
            name = path.rsplit("/", 1)[-1]
            number = re.sub(r"\D", "", name)
            if data is None:
                outcome.text += f"\nẢnh {number} không tải được"
                outcome.ok = False
                continue
            if self.keep_dir:
                self.keep_dir.mkdir(parents=True, exist_ok=True)
                (self.keep_dir / name).write_bytes(data)
            outcome.images.append("data:image/png;base64," + base64.b64encode(data).decode())
            outcome.labels.append(f"Ảnh {number}:")
        zoom_nums = set(re.findall(r"[Ảả]nh phóng to (\d+)", text))
        for label, img in zip(outcome.labels, outcome.images):
            if re.sub(r"\D", "", label) not in zoom_nums:
                self.shots.append((label, img))
        last_num = re.sub(r"\D", "", outcome.labels[-1]) if outcome.labels else ""
        outcome.after = ZOOM_COORDINATES if last_num and last_num in zoom_nums else COORDINATES
        return outcome


def _dead_sig(steps: list[dict]) -> tuple[tuple[str, int, int, str], ...]:
    """Chữ ký các thao tác có tọa độ/phím (gộp sai số ~8/1000) để chặn lặp vô hạn vào vùng chết."""
    if any(s["loai"] in ("doc_het", "go_tiep") for s in steps):
        return ()
    pts = [
        (s["loai"], round(s["x"] / 8), round(s["y"] / 8),
         s["chu"].strip().lower() if s["loai"] in ("cuon_toi", "phim") else "")
        for s in steps
        if s["loai"] in ("bam", "bam_dup", "go", "phim", "cuon_xuong", "cuon_len", "cuon_phai", "cuon_trai", "cuon_toi")
    ]
    return tuple(dict.fromkeys(pts))


def _read_steps(steps: Any) -> tuple[list[dict], str]:
    """Chuẩn hóa các bước model viết. Trả thêm lý do khi có bước không dùng được."""
    if isinstance(steps, str):  # đôi khi cả mảng bị gói trong một chuỗi
        try:
            steps = json.loads(steps)
        except ValueError:
            pass
    if not isinstance(steps, list) or not steps:
        return [], "Cần mảng buoc có ít nhất một bước."
    clean = []
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            return [], f"Bước {i} phải là object có loai, x, y, chu."
        kind, text, spot = step.get("loai"), step.get("chu", ""), {}
        text = str(text) if type(text) in (int, float) else text or ""  # số nấc cuộn hay số cần gõ
        if kind == "cuon":  # tên cũ, chu có dấu
            kind = "cuon_len" if str(text).strip().startswith("-") else "cuon_xuong"
        if kind not in SCREEN_ACTIONS or not isinstance(text, str):
            return [], f"Bước {i} cần loai là một trong {', '.join(SCREEN_ACTIONS)} và chu là chuỗi."
        if not step.get("y") and kind not in (*NO_POINT, "go", "go_tiep", "phong_to"):  # cả hai tọa độ dồn vào x hay vào chu, chu của keo là điểm thả
            if both := re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*", str(step.get("x") or kind != "keo" and text)):
                step, text = {**step, "x": both[1], "y": both[2]}, text if step.get("x") else ""
        if kind == "go_tiep" or kind == "go" and not (step.get("x") or step.get("y")):  # gõ tại con trỏ thì bỏ tọa độ, model hay điền 500,500 cho có
            step = {**step, "x": 0, "y": 0}
        for k in ("x", "y"):
            value = step.get(k, 0 if kind in NO_POINT else None)
            value = value[0] if isinstance(value, list) and len(value) == 1 else value
            if not re.fullmatch(r"\d+(\.\d+)?", str(value)):  # "570" hay 570.0 vẫn là tọa độ
                return [], f"Bước {i} {kind} cần x, y là số nguyên 0..1000."
            if float(value) > 1000:
                return [], f"Bước {i} có {k}={value}, ngoài ảnh. Ảnh cỡ 1000x1000, x và y chỉ từ 0 tới 1000."
            spot[k] = round(float(value))
        if kind == "keo":  # điểm thả nằm ở chu, model đôi khi viết thành x2, y2
            end = re.findall(r"-?\d+(?:\.\d+)?", text or f"{step.get('x2', '')},{step.get('y2', '')}")
            if len(end) != 2:
                return [], f'Bước {i} keo cần chu là tọa độ điểm thả dạng "x,y" theo 0..1000, ví dụ "500,125".'
            text = ",".join(str(round(max(0, min(1000, float(n))))) for n in end)  # thả quá mép là thả ở mép
        elif kind == "phong_to":
            raw_end = text.strip() or (f"{step.get('x2', '')},{step.get('y2', '')}" if ("x2" in step or "y2" in step) else "")
            if not raw_end:
                text = ""
            else:
                end = re.findall(r"-?\d+(?:\.\d+)?", raw_end)
                if len(end) != 2 or any(not 0 <= float(n) <= 1000 for n in end):
                    return [], f'Bước {i} phong_to cần chu rỗng hoặc tọa độ góc đối dạng "x2,y2" theo 0..1000.'
                x2, y2 = round(float(end[0])), round(float(end[1]))
                if x2 == spot["x"] or y2 == spot["y"]:
                    return [], f'Bước {i} phong_to cần góc đối khác (x,y) trong hệ 0..1000.'
                text = f"{x2},{y2}"
        elif kind == "cuon_toi":
            t = text.strip().lower()
            aliases = {"dau": "dau", "đầu": "dau", "top": "dau", "cuoi": "cuoi", "cuối": "cuoi",
                       "bottom": "cuoi", "end": "cuoi", "trai": "trai", "trái": "trai", "left": "trai",
                       "phai": "phai", "phải": "phai", "right": "phai"}
            if t in aliases:
                text = aliases[t]
            elif (pct := re.fullmatch(r"(\d+(?:\.\d+)?)\s*%?", t)) and 0 <= float(pct[1]) <= 100:
                val = round(float(pct[1]))
                text = "dau" if val == 0 else "cuoi" if val == 100 else str(val)
            else:
                return [], f"Bước {i} cuon_toi cần chu là dau, cuoi, trai, phai hoặc số phần trăm 0..100."
        elif kind.startswith("cuon"):
            number = re.match(r"\s*[-+]?(\d+(?:\.\d+)?)", text)
            count = float(number[1]) if number else 0
            text = str(max(1, round(count / 100 if count >= 100 else count))) if number else ""  # từ 100 trở lên là số điểm ảnh, một nấc khoảng 100
        elif kind == "cho":
            number = re.search(r"\d+(?:\.\d+)?", text)
            text = number[0] if number else "1"
        elif kind == "doc_het":
            text = "tiep" if re.match(r"\s*ti[eế]p", text, re.I) else ""
        elif kind == "phim" and not text.strip() and clean and clean[-1]["loai"] in ("go", "go_tiep"):  # gõ xong mà quên ghi phím: lần nào model cũng gửi lại là Return
            text = "Return"
        elif kind in ("phim", "kiem") and not text.strip():  # từ chối cả chuỗi thì mất trọn một lời gọi, nên chỉ nhìn lại màn hình rồi đi tiếp
            spot["nhac"], kind, text = f", bước {kind} này không ghi chu nên bỏ qua", "cho", "0"
        clean.append(dict(loai=kind, chu=text, **spot))
    return clean, ""


def _parse_remote_json(output: str) -> Any:
    if "\nT2:" in output:
        tail = output[output.rindex("\nT2:") + 4:].partition("\n")[0]
        return json.loads(tail)
    if output.startswith("T2:"):
        return json.loads(output[3:].partition("\n")[0])
    try:
        return json.loads(output)
    except ValueError:
        for line in reversed(output.splitlines()):
            s = line.strip()
            if s.startswith("{") or s == "null":
                try:
                    return json.loads(s)
                except ValueError:
                    pass
        raise


async def _invoke(box: Box, request: dict, limit: float):
    folder = box_mod.OUT_DIR
    inline = isinstance(box, Box)
    payload = json.dumps(dict(request, limit=limit, inline_imgs=inline, mark_out=True), ensure_ascii=False)
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii") if inline else ""
    cmd = f"python3 {shlex.quote(folder + '/man_hinh.py')}"
    if encoded and len(encoded) <= _INLINE_ARG_LIMIT:
        cmd += f" --b64 {encoded}"
    else:
        path = f"{folder}/man_hinh.json"
        written = await box.write(path, payload)
        if not written.ok:
            return dict(ok=False, text="Không ghi được yêu cầu.", paths=[], xong=request.get("tu", 0))
        cmd += f" {shlex.quote(path)}"
    result = await box.run(cmd, int(limit) + 3, inline=_INLINE_OUTPUT_LIMIT if inline else 100_000)
    if not result.ok:
        raise ValueError
    try:
        return _parse_remote_json(result.output)
    except ValueError:
        if not inline or not result.saved:
            raise
        # Nếu stdout bị cắt ở lớp vận chuyển, chỉ lấy lại kết quả đã ghi, không chạy lại chuỗi.
        raw = (await box.fetch(result.saved, _FETCH_OUTPUT_LIMIT)).decode("utf-8", "replace")
        return _parse_remote_json(raw)
