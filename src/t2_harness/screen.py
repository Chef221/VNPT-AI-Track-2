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

root = Path(__file__).parent
req = json.loads(Path(sys.argv[1]).read_text())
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


def connect(channel):
    global http_mode, origin, headers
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
    # Kết nối trực tiếp, không theo chuyển hướng hay gửi lại POST.
    cls = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    conn = cls(origin.hostname, origin.port, timeout=timeout(2 if "probe" in req else 7))
    try:
        if action is None:
            conn.request("GET", "/v1/screenshot", headers=headers)
        else:
            conn.request("POST", "/v1/action", json.dumps(action).encode(), headers)
        resp = conn.getresponse()
        body = resp.read()
        if not 200 <= resp.status < 300:
            raise RuntimeError(resp.status)
        if action is None:
            return body
        if body.strip().lower() not in (b"", b"ok"):
            result = json.loads(body)
            if not isinstance(result, dict) or result.get("error") or any(result.get(k) is False for k in ("ok", "success")):
                raise ValueError
    finally:
        conn.close()


class Stop(Exception):
    """Dừng chuỗi, lời nhắn đưa thẳng cho model."""


def grays(png):
    """Điểm ảnh xám ở cỡ gốc và cỡ nửa. Máy không có ImageMagick thì dùng Pillow."""
    if shutil.which("convert"):
        full = root / "mh_xam"
        half = run("convert", "png:-", "-colorspace", "Gray", "-depth", "8", "-write", f"gray:{full}", "-scale", "50%", "gray:-", data=png, capture=True)
        return full.read_bytes(), half
    from PIL import Image
    picture = Image.open(io.BytesIO(png)).convert("L")
    return picture.tobytes(), picture.resize(((picture.width + 1) // 2, (picture.height + 1) // 2), Image.BOX).tobytes()


class Frame:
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
        path.write_bytes(self.png)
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
            for c in (*plain, *self.hidden(r, left, right)):
                dots[c] = False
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
    """Ô nhập quanh điểm này: cột trái, cột phải, hàng. Không thấy viền thì lấy 160 điểm mỗi bên."""
    left, top = max(0, x - 300), max(0, y - 40)
    a, b = walls(frame.rough(left, min(frame.w, x + 300), top, min(frame.h, y + 41))[0], y - top, x - left)
    return x - 160 if a is None else left + a, x + 160 if b is None else left + b, y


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
    # Đã sang trang khác thì ô đó không còn ở chỗ cũ.
    typed = [t for t in typed if up - 75 <= t[2] <= down + 75 and all(abs(p - q) <= 6 for p, q in zip(field(now, (t[0] + t[1]) // 2, t[2]), t))]
    mine = lambda c, top, bottom: any(l <= c <= r and top - 12 <= y <= bottom + 12 for l, r, y in typed)
    ink = [[p or q for p, q in zip(r, s)] for r, s in zip(*(f.rough(0, edge, up, down)[1] for f in (now, old)))]
    cells = [(max(0, a - 2), b + 3) for a, b in groups(ink) if b - a >= 2 and not mine((a + b) / 2, up, down)]  # vạch mảnh là viền ô hay con trỏ nhấp nháy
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
            busy = [[abs(p - q) > 0.6 and min(p, q) >= 0 and not mine(c, top, bottom) for c, (p, q) in enumerate(zip(*rows))]
                    for rows in zip(*(f.cut(0, edge, top, bottom) for f in (now, old)))]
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
    typed: các ô vừa nhập trong lần gọi này (cột trái, cột phải, hàng)."""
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
    found = [w for raw, ink in view if (w := word(raw, ink, y - top, x - left))]
    if kind == "keo" and not any(w[0] - 6 <= x - left <= w[1] + 6 for w in found):
        return False  # kéo thanh cuộn hay thanh trượt, chỗ bám vừa đổi vị trí là thường
    if not found:
        covered = any(x in range(f.tip[0] - 6, f.tip[0] + 20) and -2 <= y - f.tip[1] <= 23 for f in (now, old) if f.tip)
        return abs(now.full[y * now.w + x] - old.full[y * old.w + x]) > 40 and not covered
    first, last = max(0, left + min(w[0] for w in found) - 2), min(now.w, left + max(w[1] for w in found) + 3)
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
    return sum(flips(*(f.cut(first, last, *part) for f in (now, old))) for part in ((up - 34, up - 3), (down + 3, down + 34))) >= 4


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


def mark(frame, x, y):
    """Ảnh có dấu cộng đỏ ở chỗ vừa bấm, để model thấy mình bấm lệch."""
    lines = f"line {x-14},{y} {x+14},{y} line {x},{y-14} {x},{y+14}"
    try:
        return run("convert", "png:-", "-stroke", "red", "-strokewidth", "3", "-draw", lines, "png:-",
                   data=frame.png, capture=True)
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


def stable():
    end = min(deadline, time.monotonic() + 3)
    time.sleep(timeout(0.3))
    last = shot()
    while time.monotonic() + 0.25 < end:
        time.sleep(0.25)
        current = shot()
        if len(current.spots(last)) < 0.001 * len(current.gray):  # đồng hồ trên màn hình chạy thì không chờ
            return current
        last = current
    return last


KEYS = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab",
        "backspace": "BackSpace", "delete": "Delete", "left": "Left", "right": "Right", "up": "Up",
        "down": "Down", "home": "Home", "end": "End", "space": "space",
        "pageup": "PageUp", "pagedown": "PageDown", "prior": "PageUp", "next": "PageDown", "insert": "Insert",
        "control": "ctrl", "plus": "+", "minus": "-", **{f"f{i}": f"F{i}" for i in range(1, 13)}}
SIGNS = {"+": "plus", "-": "minus", "=": "equal", "/": "slash", ".": "period", ",": "comma", "PageDown": "Next", "PageUp": "Prior"}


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
        run("xclip", "-selection", "clipboard", data=fields["text"].encode())
        send("key", keys=["ctrl", "v"])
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
            if 7 <= c - start <= 18 and all(near and share(lambda i: max(abs(line[i] - lines[at][i]) for line in near) > 8) >= 0.9 for at, near in edges):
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


def scroll(kind, n, point, before):
    """Cuộn rồi trả khung mới. Vùng không nhận con lăn thì quay con lăn ngay trên thanh cuộn của nó, không bấm gì."""
    across = kind in ("cuon_phai", "cuon_trai")
    wheel(kind, n, *bars.get((point, across), point))
    now = stable()
    if rolled(before, now) or (point, across) in bars:
        bars.setdefault((point, across), point)  # chỗ này ăn con lăn, lần sau không trôi nữa tức là đã hết
        return now
    for spot in bar(before, *point, across):  # dải đầu có khi chỉ là lề trống giữa mép tài liệu và thanh cuộn
        wheel(kind, n, *spot)
        now = stable()
        if holds(before, now, point):
            bars[point, across] = spot
            break
        if rolled(before, now):  # thanh cuộn của vùng khác, trả lại chỗ cũ
            wheel(BACK[kind], n, *spot)
            now = stable()
    return now


def glide(kind, point, before, now=None, blind=1):
    """Cuộn gần một khung mà vẫn còn phần chung: một nấc để đo (now là khung sau nấc đó nếu đã cuộn) rồi trôi nốt.
    Trả khung mới và số nấc. Không đo được thì dùng blind nấc."""
    now = now or scroll(kind, 1, point, before)
    shift, height = slide(before, now, point[0])
    n = max(1, min(40, int(0.85 * height / abs(shift)))) if shift else blind
    return (scroll(kind, n - 1, point, now) if n > 1 and rolled(before, now) else now), n


def rolled(a, b):
    """Khung có trôi không: một dòng chữ trôi đổi hàng trăm điểm, còn con số giây trên đồng hồ chỉ vài chục."""
    return len(b.spots(a)) > 60


def perform(kind, point, text, frame):
    x, y = point
    move = ("mousemove", str(x), str(y))
    if kind in ("bam", "bam_dup", "go"):
        if kind == "bam_dup":
            send("double_click", *move, "click", "--repeat", "2", "1", x=x, y=y)
        else:
            send("click", *move, "click", "1", x=x, y=y)
        if kind == "go":
            for keys in ([["ctrl", "a"]] if http_mode else [["ctrl", "End"], ["ctrl", "shift", "Home"]]):  # ctrl+a ở Tk là về đầu dòng
                send("key", keys=keys)
            send("key", keys=["BackSpace"])
            if text:
                send("type", text=unicodedata.normalize("NFC", text))
    elif kind == "phim":
        send("key", keys=key_names(text))
    elif kind == "keo":
        u, v = frame.point(*map(int, text.split(",")))
        send("drag", *move, "mousedown", "1", "mousemove", str(u), str(v), "mouseup", "1",
             x=x, y=y, to_x=u, to_y=v)
    elif kind == "cho":
        seconds = float(text)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError
        seconds = min(5, seconds)
        if timeout(6) < seconds + 0.55:
            raise TimeoutError
        if http_mode:
            send("wait", seconds=seconds)
        else:
            time.sleep(timeout(seconds))
    else:
        raise ValueError


def sequence():
    global sent, tip
    steps, base, room, shown = req["buoc"], req.get("tu", 0), req.get("cho", 8), req.get("thay", 0)
    lines, kept, points = [], [], [tuple(p) for p in req.get("diem", [])]
    acted, moving, typed = bool(req.get("da_lam")), False, req.get("o_nhap", [])
    current = previous = ref = None
    sent = i = 0
    stopped = False
    missed = None  # lần bấm gần nhất mà màn hình không đổi
    stuck = False  # bước cuộn hay kéo gần nhất không có tác dụng
    cache = {}

    newest = lambda: root / f"mh_{req['start'] + len(kept) - 1}.png"  # có khi là ảnh của đoạn trước bước kiem

    def seen():
        """Các khung model đã thấy lúc chọn chuỗi bước này, mới trước."""
        for n in range(shown, max(0, shown - 60), -1):
            if n not in cache and (path := root / f"mh_{n}.gray").exists():
                cache[n] = Frame.load(path)
            if n in cache:
                yield n, cache[n]

    def keep(frame, label, final=False):
        nonlocal previous
        if previous and frame.still(previous):
            lines.append(f"{label}: như ảnh {req['start'] + len(kept) - 1}")
            if final:
                frame.save(newest())
            return
        if len(kept) >= room - 1 and not final:  # chừa chỗ cuối cho ảnh mới nhất
            lines.append(label + ": bỏ, đã đủ ảnh cho một lần gọi")
            return
        n = req["start"] + len(kept)
        path = root / f"mh_{n}.png"
        frame.save(path)
        kept.append(str(path))
        previous = frame
        old = next((m for m, f in seen() if frame.same(f)), None) if acted else None
        lines.append(f"{label}: ảnh {n}" + (f", giống hệt ảnh {old} đã xem" if old else ""))

    def settle():
        """Phần mềm tải chậm thì khung vừa chụp có thể đã cũ, nên nhìn lại trước khi đưa ảnh cho model."""
        nonlocal current, missed, moving
        if timeout() < 1:
            return
        now = shot()
        if len(now.spots(current)) >= 0.001 * len(now.gray):  # ít hơn thì chỉ là đồng hồ hay con trỏ nhấp nháy
            now = stable()
            lines.append("rồi màn hình tự đổi tiếp")
            missed, moving = None, True
        current = now

    def percent(count):
        share = 100 * count / len(current.gray)
        return "dưới 0,01" if 0 < share < 0.01 else f"{share:.2f}".rstrip("0").rstrip(".").replace(".", ",")

    def read_down(label, point, onward):
        """Về đầu vùng rồi cuộn xuống từng đoạn tới hết, mỗi đoạn một ảnh. Nấc đầu dùng để tìm chỗ ăn con lăn và đo, sau đó mỗi lần trôi gần một khung."""
        nonlocal current, stuck
        if wider(current, *point):
            lines.append(label + ": khung này còn phần khuất theo chiều ngang, xem thêm bằng cuon_phai")
        start = current
        for spot in (point, *bar(start, *point, False)):
            for kind in ("cuon_xuong", "cuon_len"):
                before = current
                wheel(kind, 1, *spot)
                current = stable()
                if holds(before, current, point):
                    bars[point, False] = spot
                    break
                if rolled(before, current):
                    wheel(BACK[kind], 1, *spot)
                    current = stable()
            if (point, False) in bars:
                break
        else:
            if ref is None or not current.still(ref):
                keep(current, label)
            lines.append(label + ": không cuộn được, hoặc chỉ dài một khung")
            stuck = True
            return
        if onward and kind == "cuon_len":  # đang ở cuối sẵn, trả lại chỗ cũ
            current = scroll("cuon_xuong", 1, point, current)
            lines.append(label + ": đã tới cuối")
            return
        above, n = not onward, 0
        while above:  # khung hay mở ra ở giữa hoặc giữ chỗ cuộn của mục trước
            before = current
            current = scroll("cuon_len", 40, point, before)
            above = rolled(before, current) and not current.still(start)
        if onward:
            current, n = glide("cuon_xuong", point, before, current)
        while len(kept) < room - 1:
            if n or ref is None or not current.still(ref):  # đầu tài liệu mà model vừa xem thì không gửi lại
                keep(current, label)
            before = current  # đo ở đầu tài liệu, vì nấc dò gần cuối có khi chỉ trôi một phần
            current, n = (scroll("cuon_xuong", n, point, before), n) if n else glide("cuon_xuong", point, before)
            if not rolled(before, current):
                lines.append(label + ": đã tới cuối")
                return
        lines.append(label + ": CHƯA tới cuối, đọc tiếp bằng doc_het với chu là tiep")

    try:
        connect(req["channel"])
        if shown and (root / f"mh_{shown}.gray").exists():
            ref = Frame.load(root / f"mh_{shown}.gray")
            tip = ref.tip
        if req.get("giu") and newest().with_suffix(".gray").exists():
            previous = Frame.load(newest().with_suffix(".gray"))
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
            if kind == "chup":
                settle()
                keep(current, label)
                i += 1
                continue
            target = kind in ("bam", "bam_dup", "go", "keo")
            if target or kind in SCROLL or kind == "doc_het":
                label += f' ({step["x"]},{step["y"]})'
            if target and ref and all(math.dist(point, p) > 12 for p in points):
                # Bước đầu phải khớp ảnh mới nhất. Sau khi đã thao tác thì khớp ảnh nào đã xem cũng được, như danh sách thả xuống vừa mở lại.
                if moved(current, ref, point, kind, typed) and not (acted and any(not moved(current, f, point, kind, typed) for _, f in seen())):
                    lines.append(label + ": DỪNG, chưa bấm, màn hình chỗ này đã khác mọi ảnh bạn đã xem")
                    stopped = True
                    break
            if timeout() < 0.55:
                raise TimeoutError
            before = current
            acted = True
            if kind == "doc_het":
                missed = None
                read_down(label, point, text.startswith("tiep"))
                moving = moving or not stuck
                i += 1
                sent = 0
                continue
            if kind in SCROLL:
                current = scroll(kind, max(1, min(200, int(text))), point, before) if text else glide(kind, point, before, blind=3)[0]
            else:
                perform(kind, point, text, current)
                current = stable()
            spots = current.spots(before)
            changed = not current.still(before)
            moving = moving or changed
            missed = None if changed else point if target else missed
            stuck = kind in SCROLL and not rolled(before, current) or kind == "keo" and not changed
            if target:
                points.append(point)
            if kind == "go":
                typed.append(field(current, *point))
            note = where(current, spots) if changed and len(spots) < 0.03 * len(current.gray) else ""
            if kind in ("cuon_xuong", "cuon_len") and not stuck and slide(before, current, point[0])[0] is None:
                note += ", không còn phần chung với khung trước nên có thể đã nhảy qua một đoạn: cuộn ít nấc hơn hoặc dùng doc_het"
            lines.append(f"{label}: đổi {percent(len(spots) if changed else 0)}%" + note)
            i += 1
            sent = 0
            if i == len(steps):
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
    result = dict(ok=not stopped, xong=base + i, diem=points, da_lam=acted, o_nhap=typed, doi=moving)
    if current and req.get("tam") and not stopped:  # còn bước kiem ở sau, ảnh này chỉ để kiểm
        current.save(root / "mh_tam.png")
        same = ref and not acted and req["start"] - 1 == shown and current.still(ref)
        return dict(result, text="\n".join(lines), paths=kept, vua_xem=bool(same))
    if current:
        keep(current, "Ảnh cuối", final=True)
    spot = missed or req.get("dau") and points and points[-1]
    if spot and current and (marked := mark(current, *spot)):
        newest().write_bytes(marked)
        lines.append("Dấu cộng đỏ trên ảnh cuối do công cụ vẽ thêm, là chỗ vừa bấm" + (
            ". Lần bấm này không làm màn hình đổi. Ô chọn mà danh sách không hiện ra thì chọn bằng phim: Down, Up rồi Return" if missed else ""))
    if stuck:
        lines.append("Không cuộn thêm được ở đây: đã tới cuối, hoặc vùng này chỉ cuộn khi x,y nằm ngay trên thanh cuộn của nó")
    return dict(result, text="\n".join(lines), paths=kept)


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
    print(json.dumps(main(), ensure_ascii=False))
except Exception:
    print('{"ok":false,"text":"Không rõ kết quả, không gửi lại","paths":[]}')
'''

_ORIGIN = re.compile(r"https?://(?:\[[\da-f:]+\]|[\w.-]+)(?::\d+)?", re.I)
_TOKEN = re.compile(r"/app/[\w./-]*token[\w./-]*", re.I)
_DISPLAY = re.compile(r"\bDISPLAY=(:\d+)")
_COMMAND = re.compile(r"\b(?:xdotool|xclip|wmctrl|scrot|xwd)\b|\bimport\s+-window\b|\bDISPLAY\s*=|\bman_hinh\.py\b", re.I)
_DISCOVER = """for p in /app/.*token* /tmp/.X11-unix/X*; do
    if [ -f "$p" ] || [ -S "$p" ]; then echo "$p"; fi
done"""


# Đặt ngay sau ảnh: thử trên cùng một lượt mở đầu, có câu này v-pro bấm trúng 3/3, không có thì lệch cả 4/4.
COORDINATES = ("Ảnh ngay trên là toàn màn hình hiện tại. Tọa độ x, y của man_hinh tính theo 0..1000 của ảnh này "
               "(góc dưới phải là 1000,1000), không phải pixel.")
MAX_SHOTS = 8  # số ảnh mỗi lần gọi

Look = Callable[[bytes, str], Awaitable[str]]  # ảnh, điều cần kiểm -> chỗ sai, chuỗi rỗng khi đúng


class Screen:
    def __init__(self, box: Box, channel: dict[str, str]) -> None:
        self.box, self.channel = box, channel
        self.count = 0     # số ảnh đã đưa cho model, cũng là số thứ tự của ảnh mới nhất
        self.seen = 0      # ảnh mới nhất lúc model viết phản hồi đang chạy
        self.idle = 0      # số lần gọi liền nhau không làm màn hình đổi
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
        local = goc.hostname in ("localhost", "127.0.0.1", "::1")
        host = rf"(?:localhost|127\.0\.0\.1|\[?::1\]?):{goc.port or 80}\b" if local else re.escape(goc.hostname or "") + r"(?![\w.-])"
        token = self.channel.get("token")
        if (_COMMAND.search(command) or (goc.hostname and re.search(rf"(?<![\w.-]){host}", command, re.I))
                or (token and (token in command or re.search(rf"(?<![\w./]){re.escape(token.removeprefix('/app/'))}(?![\w.])", command)
                               and token.removeprefix("/app/").startswith(".")))):
            return "Chỉ thao tác với màn hình bằng công cụ man_hinh."
        return None

    async def first(self) -> Outcome:
        return await self._run([], 14)

    async def act(self, args: dict, remaining: float) -> Outcome:
        steps, problem = _read_steps(args.get("buoc"))
        if problem:
            return Outcome(problem + " Chưa gửi bước nào.", ok=False)
        if remaining <= 1:
            return Outcome("Hết giờ. Chưa gửi bước nào.", ok=False)
        started = time.monotonic()
        outcome = await self._run(steps, remaining - 1)
        outcome.text += f"\nCòn {int(remaining - (time.monotonic() - started))} giây."
        return outcome

    async def _run(self, steps: list[dict], limit: float) -> Outcome:
        """Chạy chuỗi bước, dừng lại nhìn ảnh ở mỗi bước kiem. Các phần nối nhau như một chuỗi liền."""
        deadline, total = time.monotonic() + limit, len(steps)
        lines, paths, ok, moved, start, wrong = [], [], True, False, 0, ""
        state: dict[str, Any] = {}
        while True:
            stop = next((i for i in range(start, len(steps)) if steps[i]["loai"] == "kiem"), len(steps))
            left = min(150, deadline - time.monotonic())
            if left < 1:
                lines.append(f"{start + 1}: DỪNG, hết giờ")
                ok = False
                break
            request = dict(channel=self.channel, thay=self.seen, start=self.count + 1, tu=start, cho=MAX_SHOTS - len(paths), giu=len(paths),
                           buoc=steps[start:stop], tam=stop < len(steps), dau=bool(wrong), **state)
            try:
                result = await _invoke(self.box, request, left)
                lines += [result["text"]] if result["text"] else []
                paths += result["paths"]
                self.count += len(result["paths"])
            except Exception:
                return Outcome("\n".join(lines + [f"Không rõ chuỗi đã chạy tới đâu từ bước {start + 1}. Chụp lại màn hình xem, không gửi lại."]), ok=False)
            ok, moved = result["ok"], moved or result.get("doi", False)
            state = {k: result[k] for k in ("diem", "da_lam", "o_nhap") if k in result}
            start = result.get("xong", stop)
            if not ok or stop >= len(steps):
                break
            if result.get("vua_xem"):
                lines.append(f"{stop + 1} kiem: bỏ qua, bạn vừa xem màn hình này")
            elif wrong := await self._check(steps[stop]["chu"]):
                lines.append(f"{stop + 1} kiem: DỪNG. {wrong}")
                steps = steps[:stop + 1]  # vòng sau chỉ còn chụp ảnh cuối
            else:
                lines.append(f"{stop + 1} kiem: đúng")
            start = stop + 1
        if start < total:
            lines.append(f"Chưa gửi bước {start + 1}" + (f"–{total}" if total > start + 1 else ""))
        text = "\n".join(lines + self._advice(steps, moved))
        return await self._show(text, paths, ok and not wrong)

    async def _check(self, claim: str) -> str:
        """Chuỗi rỗng khi màn hình đúng như model nghĩ, còn lại là lý do phải dừng."""
        if not self.look:
            return "không kiểm được ảnh, tự xem ảnh cuối"
        try:
            return await self.look(await self.box.fetch(f"{box_mod.OUT_DIR}/mh_tam.png", MAX_IMAGE_BYTES), claim)
        except Exception as exc:
            return f"không kiểm được ảnh ({type(exc).__name__}), tự xem ảnh cuối"

    def _advice(self, steps: list[dict], moved: bool) -> list[str]:
        acted = any(s["loai"] not in ("chup", "cho", "kiem") for s in steps)
        self.idle = 0 if moved or not acted else self.idle + 1
        if self.idle < 2:
            return []
        return [f"Đã {self.idle} lần gọi liền không làm màn hình đổi. Đừng thử lại cách này. Tọa độ có thể lệch: đọc lại vị trí theo dấu "
                "cộng đỏ. Nếu chỉ để kiểm lại việc phần mềm đã báo ghi nhận thì thôi, làm việc tiếp theo hoặc gọi finish."]

    async def _show(self, text: str, paths: list[str], ok: bool) -> Outcome:
        outcome = Outcome(text, ok=ok)

        async def fetch(path: str) -> bytes | None:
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
        outcome.after = COORDINATES
        return outcome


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
        for k in ("x", "y"):
            value = step.get(k, 0 if kind in NO_POINT else None)
            if not re.fullmatch(r"\d+(\.\d+)?", str(value)):  # "570" hay 570.0 vẫn là tọa độ
                return [], f"Bước {i} {kind} cần x, y là số nguyên 0..1000."
            spot[k] = round(float(value))
            if spot[k] > 1000:
                return [], f"Bước {i} có {k}={spot[k]}, ngoài ảnh. x, y tính theo 0..1000 của ảnh, không phải pixel."
        if kind == "keo":  # điểm thả nằm ở chu, model đôi khi viết thành x2, y2
            end = re.findall(r"-?\d+(?:\.\d+)?", text or f"{step.get('x2', '')},{step.get('y2', '')}")
            if len(end) != 2 or any(not 0 <= float(n) <= 1000 for n in end):
                return [], f'Bước {i} keo cần chu là tọa độ điểm thả dạng "x,y" theo 0..1000, ví dụ "500,125".'
            text = ",".join(str(round(float(n))) for n in end)
        elif kind.startswith("cuon"):
            number = re.fullmatch(r"\s*[-+]?(\d+(?:\.\d+)?)?\s*\D*", text)
            if not number:
                return [], f"Bước {i} {kind} cần chu là số nấc, ví dụ 5."
            text = str(max(1, round(float(number[1])))) if number[1] else ""
        elif kind == "cho":
            number = re.search(r"\d+(?:\.\d+)?", text)
            text = number[0] if number else "1"
        elif kind == "doc_het":
            text = "tiep" if re.match(r"\s*ti[eế]p", text, re.I) else ""
        elif kind in ("phim", "kiem") and not text.strip():
            return [], f"Bước {i} {kind} cần chu: " + ("phím phải nhấn." if kind == "phim" else "điều phải đúng trên màn hình.")
        clean.append(dict(loai=kind, chu=text, **spot))
    return clean, ""


async def _invoke(box: Box, request: dict, limit: float):
    folder = box_mod.OUT_DIR
    path = f"{folder}/man_hinh.json"
    written = await box.write(path, json.dumps(dict(request, limit=limit), ensure_ascii=False))
    if not written.ok:
        return dict(ok=False, text="Không ghi được yêu cầu.", paths=[], xong=request.get("tu", 0))
    cmd = f"python3 {shlex.quote(folder + '/man_hinh.py')} {shlex.quote(path)}"
    result = await box.run(cmd, int(limit) + 3, inline=100_000)
    if not result.ok:
        raise ValueError
    return json.loads(result.output)
