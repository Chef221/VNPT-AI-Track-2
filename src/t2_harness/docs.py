"""Đọc lớp chữ trong container, chỉ gửi ảnh khi cần."""
import asyncio
import base64
import inspect
import json
import re
import shlex
import struct
import time
from dataclasses import dataclass, field
from itertools import count

from openai import APIError, RateLimitError

from . import box as storage
from .gateway import NO_CHOICES

_REMOTE = r'''
import glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ.update(LC_ALL="C", MAGICK_THREAD_LIMIT="1")
SKIP = {".git", "node_modules", "__pycache__", ".venv", ".cache", ".t2"}
SIGNS = ((b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF8", "gif"), (b"II*\0", "tiff"), (b"MM\0*", "tiff"))
# Ký hiệu của phông Wingdings và Symbol, để nguyên thì không ai đọc được
GLYPHS = {0xF0FC: "✓", 0xF0FB: "✗", 0xF0FE: "☑", 0xF0FD: "☒", 0xF0A8: "☐", 0xF06F: "☐", 0xF0B7: "•", 0xF0A7: "•", 0xF0D8: "►", 0xAD: "-", 0xA0: " "}
DPI = 150


def run(*args, data=None):
    try:
        return subprocess.run(args, capture_output=True, input=data, check=True).stdout
    except subprocess.CalledProcessError as exc:
        why = exc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("PDF có mật khẩu, mở bằng pdftotext -upw <mật khẩu>" if "ncorrect password" in str(why) else why[-1][:200] if why else str(exc)) from None


def kind(f):
    """Loại tài liệu theo byte đầu, vì đuôi tệp hay sai hoặc thiếu. Tệp hỏng thì theo đuôi để còn báo lỗi."""
    try:
        with open(f, "rb") as h:
            head = h.read(1024)
    except OSError:
        return None
    if b"%PDF-" in head:
        return "pdf"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:2] == b"BM" and head[14:18] in (b"\x28\0\0\0", b"\x6c\0\0\0", b"\x7c\0\0\0"):
        return "bmp"
    ext = f.suffix.lower()[1:]
    return next((k for sign, k in SIGNS if head.startswith(sign)), None) or (ext if ext in ("pdf", "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff") else None)


def walk(root, skip=""):
    """Mọi tệp dưới root, theo cả liên kết mềm mà không đi vòng."""
    seen = set()
    for folder, dirs, names in os.walk(root, followlinks=True):
        s = os.stat(folder)
        if (s.st_dev, s.st_ino) in seen or skip and os.path.join(folder, "") == os.path.join(skip, ""):
            dirs[:] = []
            continue
        seen.add((s.st_dev, s.st_ino))
        dirs[:] = [d for d in dirs if d not in SKIP]
        yield from (p for n in names if (p := Path(folder, n)).is_file())


def order(f):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(f).lower())], str(f)


def files(paths, skip=""):
    found = {}
    for pattern in paths:
        for name in ([pattern] if Path(pattern).exists() else glob.iglob(pattern, recursive=True)):
            for f in (walk(name, skip) if Path(name).is_dir() else [Path(name)]):
                if f.is_file():
                    found.setdefault(f.resolve(), f)
    return sorted(found.values(), key=order)


def extras(f, folder, ranges=None):
    """Chú thích, ô điền và tệp đính kèm của PDF: pdftotext không in ra những thứ này. Trả {trang: [(nhãn, chữ, khung)]}."""
    out = defaultdict(list)
    try:
        if not run("pdfdetach", "-list", f).startswith(b"0 "):
            place = tempfile.mkdtemp(dir=folder)
            run("pdfdetach", "-saveall", "-o", place, f)
            out[1] += [("PDF có tệp đính kèm, đã tách ra", str(p), None) for p in walk(place)]
    except (OSError, RuntimeError):
        pass
    if f.stat().st_size > 60_000_000:
        return out
    try:
        raw = f.read_bytes()
    except OSError:
        return out
    if not any(x in raw for x in (b"/Annot", b"/AcroForm", b"/ObjStm")):
        return out
    try:
        import io
        import logging
        import pypdf
        logging.disable(logging.CRITICAL)
        reader = pypdf.PdfReader(io.BytesIO(raw))
        names = {"/Text": "chú thích", "/FreeText": "chữ ghi thêm", "/Highlight": "tô sáng", "/StrikeOut": "gạch bỏ", "/Underline": "gạch chân", "/Squiggly": "gạch chân", "/Stamp": "con dấu", "/Caret": "chèn thêm", "/FileAttachment": "tệp kèm"}
        for i, page in enumerate(reader.pages, 1):
            if ranges and not any(a <= i <= b for a, b in ranges):
                continue
            fields, (left, low) = [], map(float, page.mediabox[:2])
            for a in page.get("/Annots") or []:
                a = a.get_object()
                up = a["/Parent"].get_object() if "/Parent" in a and a.get("/Subtype") == "/Widget" else {}
                if a.get("/Subtype") == "/Widget":
                    value = a.get("/V", up.get("/V", ""))
                    if a.get("/FT", up.get("/FT")) == "/Btn":
                        value = "đánh dấu" if a.get("/AS", value) not in ("", "/Off", None) else "để trống"
                    fields.append(f"{a.get('/T') or up.get('/T') or '?'} = {value if str(value).strip() else 'để trống'}")
                elif label := names.get(a.get("/Subtype")):
                    out[i].append((label, str(a.get("/Contents") or "").strip(), [float(x) - (low if n % 2 else left) for n, x in enumerate(a.get("/Rect") or []) if not page.rotation]))
            if fields:
                out[i].append(("Ô điền trong biểu mẫu", "; ".join(fields)[:1500], None))
    except Exception:  # thiếu pypdf hoặc PDF lạ: phần nhìn ảnh vẫn thấy các chú thích có hình
        pass
    return out


def jobs(request, skipped, folder):
    ranges = []
    for part in request["pages"].split(",") if request["pages"] else []:
        a, _, b = part.partition("-")
        if not a.strip().isdigit() or not (b or a).strip().isdigit() or not 1 <= int(a) <= int(b or a):
            raise ValueError("Khoảng trang sai: " + part)
        ranges.append((int(a), int(b or a)))
    n = 0
    for f in files(request["paths"]):
        k = kind(f)
        if not k:
            skipped.append(str(f))
            continue
        total, error, more = 1, None, {}
        try:
            if k == "pdf":
                total = int(re.search(rb"Pages:\s+(\d+)", run("pdfinfo", f.absolute()))[1])
                more = extras(f.absolute(), folder, ranges or None)
            elif k in ("tif", "tiff", "gif"):  # máy quét hay gộp nhiều trang vào một tệp
                total = min(60, len(run("identify", "-format", "%n\n", safe(f, folder)).split()))
        except Exception as exc:
            error = str(exc)
        for i in range(1, total + 1):
            if ranges and not error and not any(a <= i <= b for a, b in ranges):
                continue
            n += 1
            # Lỗi đếm trang thì chưa biết tổng số trang: tong_trang=None
            yield dict(n=n, tep=str(f), trang=i, tong_trang=None if error else total, loai="anh", anh=None, rong=0, cao=0, trung_voi=None, chu=None,
                       loi=error, kieu=k, ghi=more.get(i, []), nhin=bool(request.get("force")))


def safe(f, folder):
    """ImageMagick hiểu riêng các ký tự như %, [ và : trong tên tệp, nên đọc qua một tên thường."""
    link = Path(folder, hashlib.sha256(str(f.absolute()).encode()).hexdigest()[:16])
    if not link.exists():
        try:
            link.symlink_to(f.resolve())
        except FileExistsError:
            pass
    return link


def broken(text):
    """Lớp chữ hỏng: ký tự không có nghĩa, chữ hoa thường đảo lộn, hoặc phông TCVN3, VNI cũ chưa đổi mã."""
    chars = [c for c in text if not c.isspace()]
    odd = sum(c == "\ufffd" or "\ue000" <= c <= "\uf8ff" or c in "¸µ¶·¹¨»¾¼½Æ©ÇËªÎÏÑ®Ö×ÜÞßñ÷øþäöûïëåæ" for c in chars)
    viet = sum(c in "ăâêôơưđạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ" for c in "".join(chars).lower())
    words = re.findall(r"[^\W\d_]{3,}", text)
    return odd * 50 > len(chars) and viet < 3 * odd or sum(w[0].islower() and w[1:].isupper() for w in words) * 5 > max(5, len(words))


class Raster:
    """Trang PDF đã vẽ ra điểm ảnh, kèm khung từng chữ, để tìm thứ mà lớp chữ không nói."""

    def __init__(self, args, words, size):
        self.scale = min(DPI, 2000 * 72 / max(size)) / 72
        raw = run("pdftoppm", "-r", str(round(self.scale * 72, 3)), *args)
        _, dims, _, self.px = raw.split(b"\n", 3)
        self.w, self.h = map(int, dims.split())
        # Kênh tối nhất: dấu đỏ nhạt hay mực xanh vẫn hiện rõ như mực đen.
        self.dark = bytes(map(min, self.px[0::3], self.px[1::3], self.px[2::3]))
        self.words = [([round(v * self.scale) for v in box], text) for box, text in words]

    def row(self, y, a, b):
        return self.dark[y * self.w + a:y * self.w + b]

    def struck(self):
        """Có chữ nào bị một nét chạy suốt qua thân chữ không: nét ngang, nét dọc trên trang xoay, nét hơi xiên."""
        same = {}
        for (a, b, c, d), text in self.words:
            a, b, c, d = max(3, a), max(0, b), min(self.w - 3, c), min(self.h, d)
            if not any(ch.isalnum() for ch in text) or c - a < 6 or d - b < 6:
                continue
            tall = d - b > 1.5 * (c - a) and len(text) > 2
            if tall:
                rows = [self.dark[b * self.w + x:d * self.w + x:self.w] for x in range(a, c)]
            else:
                rows = [self.row(y, a + 1, c - 1) for y in range(b, d)]
            ground = Counter(b"".join(rows)).most_common(1)[0][0]
            table = same.setdefault(ground, bytes(abs(v - ground) > 60 for v in range(256)))
            body = [r.translate(table) for r in rows[int(.35 * len(rows)):int(.72 * len(rows)) + 1]]
            # Chữ hẹp như 4 hay H tự nó đã có nét ngang, nên chỉ xét khi nét thò ra ngoài chữ.
            if len(rows[0]) >= 14 and any(r.count(1) >= .97 * len(r) for r in body):
                return True
            if tall:
                continue
            # Nét ngắn hay xiên thì thò ra ở cả hai bên của chữ, chữ thường thì hai bên là khoảng trắng.
            ink = [r.translate(table) for r in rows]
            left, right = ([y for y in range(b, d) if self.dark[y * self.w + x] < 150] for x in (a - 3, c + 2))
            if 0 < len(left) <= 8 and 0 < len(right) <= 8:
                for y1 in left:
                    for y2 in right:
                        if .2 * (d - b) < (y1 + y2) / 2 - b < .8 * (d - b):
                            n = len(ink[0])
                            hits = sum(any(0 <= y + k < d - b and ink[y + k][x] for k in (-1, 0, 1)) for x in range(n) for y in [round(y1 + (y2 - y1) * x / n) - b])
                            if hits >= .97 * n:
                                return True
        return False

    def marks(self):
        """Hình vẽ ngoài chữ và ngoài đường kẻ: dấu, chữ ký, dấu tích, nét gạch chéo. Trả [(x, y, rộng, cao, mã băm)]."""
        w, h = self.w, self.h
        mask = bytearray(self.dark.translate(bytes(v < 150 for v in range(256))))
        def fill(value):
            for (a, b, c, d), _ in self.words:
                a, c = max(0, a - 2), min(w, c + 2)
                for y in range(max(0, b - 2), min(h, d + 2)):
                    mask[y * w + a:y * w + c] = value * max(0, c - a)
        fill(b"\x01")  # lấp khung chữ trước, để nền đậm sau dòng tiêu đề không bị chữ cắt thành mảnh vụn
        # Bỏ đường kẻ bảng, khung và mảng tô: những đoạn thẳng dài theo chiều ngang hoặc dọc.
        long = re.compile(rb"\x01{%d,}" % round(30 * self.scale))
        cuts = [(m.start(), m.end(), 1) for y in range(h) for m in long.finditer(mask, y * w, (y + 1) * w)]
        for x in range(w):
            cuts += [(x + m.start() * w, x + m.end() * w, w) for m in long.finditer(bytes(mask[x::w]))]
        for a, b, step in cuts:
            mask[a:b:step] = bytes(len(range(a, b, step)))
        fill(b"\0")
        boxes, before, some = [], [], re.compile(rb"\x01+")
        def root(i):
            r = i
            while boxes[r][4] != r:
                r = boxes[r][4]
            while boxes[i][4] != r:
                nxt = boxes[i][4]
                boxes[i][4] = r
                i = nxt
            return r
        for y in range(h):
            now = []
            for m in some.finditer(mask, y * w, (y + 1) * w):
                a, b = m.start() - y * w, m.end() - y * w
                near = {root(i) for p, q, i in before if p <= b and q >= a}
                if near:
                    i = min(near)
                    for j in near - {i}:
                        x = boxes[j]
                        boxes[i] = [min(boxes[i][0], x[0]), min(boxes[i][1], x[1]), max(boxes[i][2], x[2]), max(boxes[i][3], x[3]), i]
                        x[4] = i
                    x = boxes[i]
                    x[0], x[2], x[3] = min(x[0], a), max(x[2], b), y + 1
                else:
                    i = len(boxes)
                    if i > 60_000:  # ảnh nhiều chấm, chắc chắn phải nhìn
                        return [(0, 0, w, h, "")]
                    boxes.append([a, y, b, y + 1, i])
                now.append((a, b, i))
            before = now
        out = []
        for i, (a, b, c, d, up) in enumerate(boxes):
            small, big = sorted(((c - a) / self.scale, (d - b) / self.scale))
            if up == i and (small >= 6 or small >= 3 and big >= 25):
                out.append((a, b, c - a, d - b, hashlib.md5(b"".join(mask[y * w + a:y * w + c] for y in range(b, d))).hexdigest()))
        return out

    def colors(self):
        """Chữ khác màu, chữ trên nền tô: chỉ nêu khi là số ít, vì màu của cả trang hay của tiêu đề không mang nghĩa riêng."""
        if len(self.words) < 5:
            return []
        usual, runs, last = sorted(d - b for (_, b, _, d), _ in self.words)[len(self.words) // 2], defaultdict(list), {}
        for n, ((a, b, c, d), text) in enumerate(self.words):
            a, b, c, d = max(0, a), max(0, b), min(self.w, c), min(self.h, d)
            if c - a < 3 or d - b < 4 or d - b > 1.3 * usual:
                continue
            seen = Counter()
            for k in (.3, .45, .55, .65, .75):
                y = min(self.h - 1, int(b + k * (d - b)))
                part = self.px[3 * (y * self.w + a):3 * (y * self.w + c)]
                seen.update(zip(part[0::3], part[1::3], part[2::3]))
            ground = seen.most_common(1)[0][0]
            ink = max(seen, key=lambda p: sum(abs(x - y) for x, y in zip(p, ground)))
            if max(ground) < 150 or sum(ground) < 330:
                continue  # chữ sáng trên nền đậm: dòng tiêu đề bảng
            for what, name in (("chữ", hue(ink, 70)), ("nền", hue(ground, 18))):
                if name:
                    if last.get((what, name)) == n - 1:
                        runs[what, name][-1].append(text)
                    else:
                        runs[what, name].append([text])
                    last[what, name] = n
        out = []
        for (what, name), parts in runs.items():
            if sum(map(len, parts)) * 10 <= 3 * len(self.words):
                texts = [" ".join(p)[:160] for p in parts]
                out.append(f"[{what} {'màu ' if what == 'chữ' else ''}{name}: {' | '.join(texts[:8])}{f' | ... còn {len(texts) - 8} chỗ' if len(texts) > 8 else ''}]")
        return out[:6]


def hue(p, least):
    r, g, b = p
    high, low = max(p), min(p)
    if high - low < least:
        return ""
    turn = (60 * ((g - b) / (high - low) if high == r else 2 + (b - r) / (high - low) if high == g else 4 + (r - g) / (high - low))) % 360
    return next(name for top, name in ((16, "đỏ"), (45, "cam"), (70, "vàng"), (170, "xanh lá"), (265, "xanh dương"), (335, "tím"), (361, "đỏ")) if turn < top)


def render_dpi(loai, dpi, size, force=False):
    """Mặc định anh<=200 DPI, chu+nhin<=160 DPI (cạnh <=1600, diện tích <=1600x1150) để tránh phình 3.37x token; force=True mới lên 300 DPI."""
    sw = size[0] if len(size) >= 2 and size[0] > 0 else 595.0
    sh = size[1] if len(size) >= 2 and size[1] > 0 else 842.0
    safe_size = (sw, sh)
    dpi_cap = (220 if loai == "chu+nhin" else 300) if force else (160 if loai == "chu+nhin" else 200)
    max_edge = 2600 if force else 1600
    max_area = (2600 * 1840) if force else (1600 * 1150)
    got = round(min(dpi_cap, dpi, max_edge * 72 / max(safe_size), 72 * (max_area / (sw * sh)) ** .5))
    px = lambda d: [math.ceil(v * d / 72) for v in safe_size]  # pdftoppm làm tròn lên, nên kiểm tra số điểm ảnh thật
    while got >= 1 and (max(px(got)) > max_edge or math.prod(px(got)) > max_area):
        got -= 1
    # Trang rất lớn có thể cần DPI lẻ. Chừa một pixel mỗi chiều cho phép làm tròn lên.
    return got or min(dpi, (max_edge - 1) * 72 / max(safe_size), 72 * math.sqrt((max_area - max_edge) / (sw * sh)))


def pdf(page, f, stem):
    i = str(page["trang"])
    args = ["-f", i, "-l", i, f]
    text = run("pdftotext", "-layout", *args, "-").decode("utf-8", "replace").translate(GLYPHS)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).rstrip()
    size, words, look, notes = (595.0, 842.0), [], page["nhin"], []
    good = sum(c.isalnum() for c in text) >= 20 and not broken(text)
    try:
        root = ET.fromstring(re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", run("pdftotext", "-bbox", *args, "-")))
        size = tuple(float(root.find(".//{*}page").get(k)) for k in ("width", "height"))
        words = [([float(e.get(k)) for k in ("xMin", "yMin", "xMax", "yMax")], (e.text or "").translate(GLYPHS)) for e in root.iterfind(".//{*}word")]
    except (ET.ParseError, AttributeError, TypeError):
        look = True
    for label, said, rect in page.pop("ghi"):
        if rect and len(rect) == 4 and not (label == "chú thích"):
            a, b, c, d = min(rect[0], rect[2]), size[1] - max(rect[1], rect[3]), max(rect[0], rect[2]), size[1] - min(rect[1], rect[3])
            under = " ".join(t for (p, q, r, s), t in words if a - 1 <= (p + r) / 2 <= c + 1 and b - 1 <= (q + s) / 2 <= d + 1)
            said = " ".join(x for x in (f"{said!r}" if said else "", f"tại chữ {under[:200]!r}" if under else "") if x)
        notes.append(f"[{label}: {said or 'không có chữ'}]")
    try:
        images = run("pdfimages", "-list", *args).splitlines()[2:]
    except (OSError, RuntimeError):
        images = []
    dpi, large = (96 if images else 150), False
    for line in images:
        cols = line.split()
        if len(cols) < 8:
            continue
        try:
            w_px, h_px = int(cols[3]), int(cols[4])
            x, y = float(cols[-4]), float(cols[-3])
        except (ValueError, IndexError):
            continue
        dpi = max(dpi, x, y)
        large |= bool(x * y) and size[0] > 0 and size[1] > 0 and w_px * h_px * 72**2 >= .05 * size[0] * size[1] * x * y
    marks = []
    if good and not (large or look):
        try:
            raster = Raster(args, words, size)
            notes += raster.colors()
            look = raster.struck()
            marks = [] if look else raster.marks()
        except Exception:  # không phân tích được thì nhìn ảnh cho chắc
            look = True
    if good:
        page["chu"] = "\n".join([text, *notes])
        if not (large or look or marks):
            page["loai"] = "chu"
            return None, []
        page["loai"], dpi = "chu+nhin", max(110, dpi if large else 0)
    else:
        if not text and not images:
            raw = run("pdftoppm", "-gray", "-r", "60", *args).split(b"\n", 3)[3]
            if min(raw) >= 250 and not notes:
                page["loai"] = "trong"
                return None, []
        page["truoc"] = "\n".join(notes)
    run("pdftoppm", "-singlefile", "-png", "-r", str(render_dpi(page["loai"], dpi, size, force=bool(page.get("nhin")))), *args, stem)
    # Chỉ hình ở đầu và cuối trang, như biểu trưng, mới được coi là lặp lại. Dấu và chữ ký ở thân trang thì trang nào cũng phải nhìn.
    edge = lambda m: m[1] + m[3] < .16 * raster.h or m[1] > .93 * raster.h
    return stem.with_suffix(".png"), marks if marks and all(map(edge, marks)) else []


def picture(page, f, stem):
    if page["kieu"] != "pdf":
        source = f"{safe(f, stem.parent)}[{page['trang'] - 1}]"
        raw_info = run("convert", source, "-format", "%w %h %[opaque] %[EXIF:Orientation]\n", "info:").decode("utf-8", "replace").splitlines()
        parts = raw_info[0].split() if raw_info else []
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            raise ValueError("Không đọc được kích thước ảnh")
        w_i, h_i, solid = int(parts[0]), int(parts[1]), parts[2]
        turn = parts[3] if len(parts) > 3 else ""
        if max(w_i, h_i) > 2000 or page["kieu"] not in ("jpg", "jpeg", "png", "webp") or turn.strip() not in ("", "1") or solid.lower() != "true" or page["tong_trang"] > 1:
            f = stem.with_suffix(".png")
            run("convert", source, "-auto-orient", "-resize", "2000x2000>", "-background", "white", "-alpha", "remove", "-strip", f)
            source = str(f)
    else:
        source = str(f)
    fmt = "%w %h %[hex:p{0,0}] %[hex:p{w-1,0}] %[hex:p{0,h-1}] %[hex:p{w-1,h-1}]"
    meta_parts = run("convert", source, "-colorspace", "sRGB", "-alpha", "on", "-depth", "8", "-format", fmt, "info:").decode("utf-8", "replace").split()
    if len(meta_parts) < 2 or not (meta_parts[0].isdigit() and meta_parts[1].isdigit()):
        raise ValueError("Không đọc được thông số ảnh")
    w, h = int(meta_parts[0]), int(meta_parts[1])
    colors = [c for c in meta_parts[2:6] if re.fullmatch(r"[0-9A-Fa-f]{6,8}", c)]
    if len(colors) == 4 and all(max(ch) - min(ch) <= 15 for ch in zip(*(bytes.fromhex(c[:6]) for c in colors))):
        crop = stem.with_suffix(".trim.png")
        run("convert", source, "-fuzz", "6%", "-trim", "+repage", "-bordercolor", "#" + colors[0][:6], "-border", "10", "-strip", crop)
        dims = run("convert", crop, "-format", "%w %h", "info:").decode("utf-8", "replace").split()
        if len(dims) >= 2 and dims[0].isdigit() and dims[1].isdigit():
            a, b = int(dims[0]), int(dims[1])
            if min(a, b) >= 32 and a * b < w * h:
                source, f, w, h = str(crop), crop, a, b
    forced = bool(page.get("nhin"))
    if forced:
        grow = min(2, 2000 / max(1, w, h))
    elif max(w, h) < 600:
        grow = min(1.8, 1000 / max(1, w, h))
    else:
        grow = 1.0
    if grow > 1.2:  # chỉ phóng to ảnh thực sự nhỏ (<600px -> <=1000px; force=True lên <=2000px) bằng PNG không nén mất dữ liệu
        f = stem.with_suffix(".to.png")
        w, h = round(w * grow), max(1, round(h * grow))
        run("convert", source, "-filter", "Lanczos", "-resize", f"{w}x{h}!", "-strip", f)
    page.update(anh=str(f), rong=w, cao=h)
    return hashlib.sha256(Path(f).read_bytes()).hexdigest()


def _cpu_workers():
    """Đọc hạn mức CPU thực của container (cgroup v2/v1) để không sinh quá 2 worker trong máy 2 CPU / 4GB RAM."""
    eff = os.cpu_count() or 1
    try:
        eff = min(eff, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    try:
        parts = Path("/sys/fs/cgroup/cpu.max").read_text().strip().split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) > 0:
            eff = min(eff, max(1, math.ceil(int(parts[0]) / int(parts[1]))))
    except OSError:
        try:
            q = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text().strip())
            p = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text().strip())
            if q > 0 and p > 0:
                eff = min(eff, max(1, math.ceil(q / p)))
        except (OSError, ValueError):
            pass
    return max(1, min(2, eff))


def process(job):
    page, folder = job
    stem, marks = folder / str(page["n"]), []
    f = Path(page["tep"]).absolute()
    try:
        if not page["loi"]:
            if page["kieu"] == "pdf":
                f, marks = pdf(page, f, stem)
            if f:
                return page, picture(page, f, stem), marks
    except Exception as exc:
        page["loi"] = f"{type(exc).__name__}: {exc}"[:300]
    return page, None, []


if __name__ == "__main__":
    request = json.load(sys.stdin)
    if request.get("tim"):  # chỉ tìm: đâu là tài liệu, đâu là tệp dữ liệu
        found = files(request["tim"], request.get("bo", ""))
        print("\nT2:" + json.dumps(dict(tai_lieu=[str(f) for f in found if kind(f)], khac=[str(f) for f in found if not kind(f)])))
        sys.exit()
    skipped, seen, first, pages = [], {}, {}, []
    folder = Path(tempfile.mkdtemp(dir=Path(sys.argv[0]).resolve().parent))
    with ProcessPoolExecutor(_cpu_workers()) as pool:
        for page, digest, marks in pool.map(process, ((p, folder) for p in jobs(request, skipped, folder))):
            page.pop("ghi", None)
            if marks and all(m in first for m in marks) and page["loai"] == "chu+nhin":
                page.update(loai="chu", anh=None, chu=f"{page['chu']}\n[Hình ở mép trang giống hệt {first[marks[0]]}]")
                digest = None
            for m in marks:
                first.setdefault(m, f"{page['tep']} trang {page['trang']}")
            if digest in seen:
                page["trung_voi"] = seen[digest]
            elif digest:
                seen[digest] = page["n"]
            pages.append(page)
    print("\nT2:" + json.dumps(dict(trang=pages, bo_qua=skipped, kem=[str(p) for d in folder.iterdir() if d.is_dir() for p in walk(d)])), flush=True)
'''

_PROMPT = """Chép lại nguyên văn từng trang, đủ mọi dòng, đúng từng ký tự của mã, số, ngày, tên. Không tóm tắt, không sửa, không bỏ dòng nào kể cả dòng đã hủy. Chữ đậm, chữ nghiêng, tiêu đề ghi như chữ thường, không thêm ký hiệu định dạng.
- Bảng: mỗi dòng của bảng là một dòng, các ô cách nhau bằng ' | ', giữ cả ô trống.
- Chữ hoặc dòng bị gạch ngang: bọc trong ~~ ~~, ví dụ ~~A | 12~~.
- Dấu tích ghi ✓, dấu chéo hoặc bác ghi ✗, nằm trong ô vuông hay không cũng ghi như vậy. Ô vuông để trống ghi [ ]. Không ghi [x], vì không ai biết đó là tích hay chéo. Lựa chọn được khoanh tròn ghi (O) ngay trước nó.
- Con dấu ghi trên một dòng riêng: [DẤU: chữ trong dấu]. Chữ ký: [CHỮ KÝ: tên nếu đọc được]. Chỗ ký hoặc đóng dấu còn trống: [TRỐNG: tên chỗ đó]. Chữ viết tay: [VIẾT TAY: nội dung].
- Dấu hiệu khác làm thay đổi hiệu lực của trang hay của dòng: [GHI NHẬN: mô tả ngắn].
- Chỗ không đọc chắc: [KHÔNG RÕ: phần đoán được].
- Mã số, ký hiệu, tiền tố: giữ đúng tuyệt đối chữ không dấu (D, O, A, E, U) hay có dấu (Đ, Ô, Ơ, Ă, Â) và chữ số (0/1) như in trên ảnh; không tự thêm hay bỏ dấu tiếng Việt vào mã.
- Số tiền: đọc phần bằng số và phần bằng chữ HOÀN TOÀN ĐỘC LẬP nhau, tuyệt đối không tự chỉnh chữ theo số hay chỉnh số theo chữ. Chép nguyên văn cả hai bên; hai bên khác nhau thì ghi cả hai và đánh dấu, ví dụ [LỆCH: chữ … ≠ số …]. Chữ số viết tay không chắc thì ghi các khả năng, ví dụ 1?0000 (110000 hoặc 190000). Không đoán ngầm.
- Chữ viết tay tiếng Việt (nhất là họ tên, lý do, ghi chú): soi kỹ từng nét phụ âm cuối (-c/-t/-n/-ng/-ch), dấu chấm dưới (ạ/ọ/ụ/ị/ẹ) và dấu thanh (~ / ? / ' / `); giữ đúng từ tiếng Việt có nghĩa khi nét dấu mờ, chỗ thật sự phân vân thì ghi [KHÔNG RÕ: A hoặc B].
- Riêng ảnh chụp không phải trang giấy (hàng hóa, hiện trường, đồng hồ đo, biển báo, sơ đồ, biểu đồ): mô tả đủ thứ thấy được, từng vật kèm số lượng, tình trạng, vị trí, và mọi chữ, số trên đó.
Mỗi trang trả về đúng một phần tử, 'so' là số ghi ngay trước ảnh."""

_FORMAT = {"type": "json_schema", "json_schema": {"name": "ban_chep", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["trang"],
    "properties": {"trang": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["so", "noi_dung"],
        "properties": {"so": {"type": "integer"}, "noi_dung": {"type": "string"}}}}}}}}
_CUT = "\n[THIẾU: bản chép bị cắt cụt]"
_VN_D_CODE = re.compile(r"\b(?=[A-ZĐ0-9_-]*[A-Z0-9])[A-ZĐ0-9_-]*Đ[A-ZĐ0-9_-]*\b")
_D_CHECK_PROMPT = (
    "Soi kỹ ảnh gốc từng mã có chữ Đ được liệt kê dưới đây. "
    "Chữ Đ có gạch ngang rõ cắt qua thân bên trái chữ D; chữ D thường không có gạch ngang. "
    "Với MỖI mã trong danh sách, trả đúng một mục trong `kiem`: `ma` là mã được hỏi, "
    "`tren_anh` là đúng mã in thật trên ảnh (ví dụ: ảnh in HDTT thì {\"ma\": \"HĐTT\", \"tren_anh\": \"HDTT\"}; "
    "ảnh thật sự in NĐ-CP thì {\"ma\": \"NĐ-CP\", \"tren_anh\": \"NĐ-CP\"})."
)
_D_CHECK_FORMAT = {"type": "json_schema", "json_schema": {"name": "kiem_d", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["trang"],
    "properties": {"trang": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["so", "kiem"],
        "properties": {
            "so": {"type": "integer"},
            "kiem": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["ma", "tren_anh"],
                "properties": {"ma": {"type": "string"}, "tren_anh": {"type": "string"}},
            }},
        }}}}}}}


def _image(data):
    if data.startswith(b"\x89PNG"):
        return "png", *struct.unpack_from(">II", data, 16)
    if data.startswith(b"GIF"):
        return "gif", *struct.unpack_from("<HH", data, 6)
    if data[8:12] == b"WEBP":
        if data[12:16] == b"VP8X":
            return "webp", *(1 + int.from_bytes(data[i:i+3], "little") for i in (24, 27))
        if data[12:16] == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return "webp", (bits & 16383)+1, ((bits >> 14) & 16383)+1
        return "webp", *struct.unpack_from("<HH", data, 26)
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i+4 <= len(data) and data[i] == 255:
            marker = data[i+1]
            if 192 <= marker <= 207 and marker not in (196, 200, 204):
                h, w = struct.unpack_from(">HH", data, i+5)
                return "jpeg", w, h
            i += 1 if marker == 255 else 2 + int.from_bytes(data[i+2:i+4], "big")
    raise ValueError("Không đọc được cỡ ảnh")


def _partial(raw):
    start = re.search(r'"noi_dung"\s*:\s*"', raw)
    if not start:
        return raw
    tail = raw[start.end():]
    try:
        return json.JSONDecoder().raw_decode('"' + tail + '"')[0]
    except ValueError:
        return tail


def _split_crops(data: bytes) -> list[tuple[str, bytes]]:
    """Cắt 2 dải ngang chồng lấn và phóng to tối đa 1.5x để đọc kỹ chữ viết tay/số nhỏ khi gọi lại doc_anh."""
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = img.size
        if w < 300 or h < 300:
            return []
        resamp = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
        out: list[tuple[str, bytes]] = []
        for label, y0, y1 in (("nửa trên", 0, int(h * 0.58)), ("nửa dưới", int(h * 0.42), h)):
            crop = img.crop((0, y0, w, y1))
            cw, ch = crop.size
            scale = min(1.5, 2000.0 / max(1, cw, ch))
            if scale > 1.05:
                crop = crop.resize((max(1, round(cw * scale)), max(1, round(ch * scale))), resamp)
            buf = io.BytesIO()
            crop.save(buf, "PNG")
            out.append((label, buf.getvalue()))
        return out
    except Exception:
        return []


def _supports_kwarg(fn, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _code_context(text: str, code: str, max_len: int = 100) -> str:
    for line in text.splitlines():
        if code in line:
            clean = " ".join(line.split())
            if len(clean) <= max_len:
                return clean
            idx = clean.find(code)
            start = max(0, idx - (max_len - len(code)) // 2)
            return clean[start:start + max_len]
    return code


def _is_strict_d_fix(cu: str, moi: str) -> bool:
    return len(cu) == len(moi) and cu != moi and all(a == b or (a == "Đ" and b == "D") for a, b in zip(cu, moi))


def _extract_d_fix(cu: str, raw_seen: str) -> str | None:
    """Rút mã đích từ `tren_anh`, chấp nhận chuỗi gọn hoặc bọc nhẹ trong cụm từ khi chỉ đổi Đ -> D."""
    seen = raw_seen.strip()
    if _is_strict_d_fix(cu, seen):
        return seen
    asc = cu.replace("Đ", "D")
    has_cu = bool(re.search(rf"(?<![A-ZĐ0-9_-]){re.escape(cu)}(?![A-ZĐ0-9_-])", seen))
    if has_cu:
        return None
    if asc != cu and re.search(rf"(?<![A-ZĐ0-9_-]){re.escape(asc)}(?![A-ZĐ0-9_-])", seen):
        return asc
    matches = [tok for tok in re.findall(r"[A-ZĐ0-9_-]+", seen) if _is_strict_d_fix(cu, tok)]
    return matches[0] if len(set(matches)) == 1 else None


async def _verify_d_codes(gateway, pages, result: dict[int, str | None], deadline: float, on_reply=None) -> None:
    """Ticket 07 §6: chỉ soi lại bằng v-flash các trang quét có mã chứa chữ Đ (v-pro hay tự sửa HDLD -> HĐLĐ). Fail-open."""
    if deadline - time.monotonic() < 10:
        return
    cur_model = str(getattr(gateway, "model", "") or "")
    if cur_model.rsplit("/", 1)[-1].lower() == "v-flash":
        return
    sibling = getattr(gateway, "sibling", None)
    if not callable(sibling):
        return
    flagged: list[tuple[int, str, bytes, list[str], str]] = []
    for n, data in pages:
        text = result.get(n)
        if not text:
            continue
        codes = list(dict.fromkeys(tok for tok in _VN_D_CODE.findall(text) if len(tok) >= 2))
        if not codes:
            continue
        try:
            kind, _, _ = _image(data)
        except (ValueError, struct.error):
            continue
        flagged.append((n, kind, data, codes[:20], text))
    if not flagged:
        return
    try:
        flash = sibling("v-flash")
    except Exception:
        return
    if flash is None:
        return
    extra_kw = {"temperature": 0.2} if _supports_kwarg(flash.chat, "temperature") else {}
    for start in range(0, len(flagged), 8):
        if deadline - time.monotonic() < 8:
            break
        chunk = flagged[start:start + 8]
        content = []
        wanted_codes: dict[int, set[str]] = {}
        for n, kind, data, codes, page_text in chunk:
            wanted_codes[n] = set(codes)
            url = f"data:image/{kind};base64," + base64.b64encode(data).decode()
            items_desc = "\n".join(f"- {c} (ngữ cảnh: {_code_context(page_text, c, 100)})" for c in codes)
            content.extend([
                {"type": "text", "text": f"Trang {n}: kiểm tra từng mã sau trên ảnh:\n{items_desc}"},
                {"type": "image_url", "image_url": {"url": url}},
            ])
        try:
            reply = await flash.chat(
                [{"role": "system", "content": _D_CHECK_PROMPT}, {"role": "user", "content": content}],
                None, deadline=min(deadline, time.monotonic() + 45), thinking="off",
                max_tokens=8192, response_format=_D_CHECK_FORMAT, **extra_kw,
            )
        except Exception:
            continue
        if on_reply is not None:
            on_reply(reply)
        try:
            rows = json.loads(reply.content).get("trang")
        except (ValueError, AttributeError):
            continue
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or type(row.get("so")) is not int:
                continue
            n = row["so"]
            text = result.get(n)
            allowed = wanted_codes.get(n)
            if not text or not allowed:
                continue
            checks = row.get("kiem") if isinstance(row.get("kiem"), list) else row.get("sua") if isinstance(row.get("sua"), list) else []
            for fix in checks:
                if not isinstance(fix, dict):
                    continue
                cu = fix.get("ma") if "ma" in fix else fix.get("cu")
                raw_seen = fix.get("tren_anh") if "tren_anh" in fix else fix.get("moi")
                if not (isinstance(cu, str) and isinstance(raw_seen, str) and cu in allowed):
                    continue
                moi = _extract_d_fix(cu, raw_seen)
                if moi:
                    text = re.sub(rf"(?<![A-ZĐ0-9_-]){re.escape(cu)}(?![A-ZĐ0-9_-])", moi, text)
            result[n] = text


async def transcribe(gateway, pages, deadline, batch_pages=8, batch_tokens=20000, on_reply=None,
                     zoom_detail: bool = False, state: dict | None = None) -> dict[int, str | None]:
    result = {n: None for n, _ in pages}
    slots = asyncio.Semaphore(3)
    finder = getattr(gateway, "_find", None)
    cur_model = getattr(gateway, "model", None)
    fb = tuple(m for name in ("v-swift",) if callable(finder) and (m := finder(name)) and m != cur_model)
    chat_extra: dict[str, object] = (
        {"fallback_models": fb, "emergency_after_429": 2, "infra_fallbacks": fb, "fallback_thinking": "off"}
        if fb else {}
    )
    if _supports_kwarg(gateway.chat, "temperature"):
        chat_extra["temperature"] = 0.1
    pacer = getattr(gateway, "pacer", None)
    is_exh = getattr(pacer, "is_exhausted", None)

    def _all_exhausted() -> bool:
        if not callable(is_exh) or not cur_model:
            return False
        models = (cur_model, *fb)
        return all(is_exh(m) for m in models)

    async def send(batch, retries=2):
        if _all_exhausted():
            if state is not None:
                state["exhausted"] = True
            return
        async with slots:
            if _all_exhausted():
                if state is not None:
                    state["exhausted"] = True
                return
            content = []
            use_zoom = bool(zoom_detail and len(batch) <= 4)
            for n, kind, data in batch:
                url = f"data:image/{kind};base64," + base64.b64encode(data).decode()
                content.extend([{"type": "text", "text": f"Trang {n}:"},
                                {"type": "image_url", "image_url": {"url": url}}])
                if use_zoom:
                    for lbl, cdata in _split_crops(data):
                        curl = "data:image/png;base64," + base64.b64encode(cdata).decode()
                        content.extend([
                            {"type": "text", "text": f"Trang {n} (ảnh phóng to bổ sung {lbl} của CÙNG trang {n} — chỉ để soi kỹ chữ nhỏ/viết tay, CHỈ trả ĐÚNG MỘT phần tử so={n} gộp cả trang):"},
                            {"type": "image_url", "image_url": {"url": curl}},
                        ])
            messages = [{"role": "system", "content": _PROMPT}, {"role": "user", "content": content}]
            try:
                reply = await gateway.chat(messages, None, deadline=deadline, thinking="off",
                                           max_tokens=16384, response_format=_FORMAT, **chat_extra)
            except (APIError, TimeoutError) as exc:
                if state is not None and (isinstance(exc, RateLimitError) or _all_exhausted()):
                    state["exhausted"] = True
                return
            except RuntimeError as exc:
                if str(exc) != NO_CHOICES:
                    raise
                return
            if on_reply is not None:
                on_reply(reply)
        if reply.finish_reason == "length":
            mid = len(batch)//2
            if mid:
                await asyncio.gather(send(batch[:mid], retries), send(batch[mid:], retries))
            else:
                result[batch[0][0]] = _partial(reply.content) + _CUT
            return
        try:
            body = json.loads(reply.content)
        except ValueError:
            body = {}
        rows = body.get("trang") if isinstance(body, dict) else None
        wanted = {item[0] for item in batch}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and type(row.get("so")) is int and row["so"] in wanted:
                text = row.get("noi_dung")
                if isinstance(text, str):
                    prev = result[row["so"]]
                    if prev is None:
                        result[row["so"]] = text
                    elif text.strip():
                        if not prev.strip():
                            result[row["so"]] = text
                        elif text.strip() not in prev and prev.strip() not in text:
                            result[row["so"]] = prev + "\n" + text
                        elif len(text.strip()) > len(prev.strip()):
                            result[row["so"]] = text
        if retries and not (state and state.get("exhausted")):
            await asyncio.gather(*(send([item], retries-1) for item in batch if result[item[0]] is None))

    batches, batch, tokens = [], [], 0
    eff_batch_pages = min(batch_pages, 2) if zoom_detail else batch_pages
    for n, data in pages:
        try:
            kind, w, h = _image(data)
        except (ValueError, struct.error):
            continue
        cost = round(w/32)*round(h/32)+2
        if zoom_detail:
            cost *= 3
        if batch and (len(batch) >= eff_batch_pages or tokens+cost > batch_tokens):
            batches.append(batch)
            batch, tokens = [], 0
        batch.append((n, kind, data))
        tokens += cost
    if batch:
        batches.append(batch)
    await asyncio.gather(*(send(b) for b in batches))
    if not (state and state.get("exhausted")):
        await _verify_d_codes(gateway, pages, result, deadline, on_reply=on_reply)
    return result


@dataclass
class Reading:
    text: str
    ok: bool
    saved: str | None = None
    missing: list[str] = field(default_factory=list)  # tệp còn trang chưa đọc được
    unread: list[str] = field(default_factory=list)   # tệp chưa đọc vì có quá nhiều trang ảnh
    attached: list[str] = field(default_factory=list)  # tệp đính kèm trong PDF đã tách ra
    off: dict[str, list[int]] = field(default_factory=dict)   # tệp -> trang chưa nhìn ảnh
    lost: dict[str, list[int]] = field(default_factory=dict)  # tệp -> trang không chép được
    done: dict[str, list[int]] = field(default_factory=dict)  # tệp -> trang đã chép xong, kể cả trang trống
    total: dict[str, int] = field(default_factory=dict)       # tệp -> tổng số trang của tệp
    copies: dict[tuple[str, int], str] = field(default_factory=dict)  # (tệp, trang) -> bản chép mới đọc được
    exhausted: bool = False  # mọi model đọc ảnh đều dính hạn mức 429 dai dẳng -> dừng thử lặp lại

    @property
    def seen(self) -> bool:
        """Có đọc được dòng trang nào không. Lần đọc rỗng thì không làm chứng cho tệp nào."""
        return bool(self.saved and (self.done or self.off or self.lost))


_serial = count(1)


async def _remote(box, request, timeout):
    """Chạy phần nằm trong container. Trả dict, hoặc chuỗi báo lỗi."""
    script = f"{storage.OUT_DIR}/doc_tai_lieu.py"
    written = await box.write(script, _REMOTE)
    if not written.ok:
        return written.output
    done = await box.run(f"python3 {shlex.quote(script)} <<< {shlex.quote(json.dumps(request))}", timeout, inline=1_000_000)
    if not done.ok:
        return done.output[-3000:]
    # Box gộp stdout và stderr, nên lấy đúng dòng có dấu hiệu riêng, cảnh báo của lệnh khác lẫn vào cũng không sao.
    try:
        output = done.output
        if len(output) >= 1_000_000 and done.saved:
            output = (await box.fetch(done.saved, 64_000_000)).decode()
        return json.loads(output[output.rindex("\nT2:") + 4:].partition("\n")[0])
    except (ValueError, OSError, RuntimeError) as exc:
        return f"Lỗi đọc danh sách trang: {exc}"


async def find(box, paths, skip="") -> tuple[list[str], list[str]]:
    """Mọi tệp trong các đường dẫn: (PDF và ảnh, các tệp còn lại). Nhận theo nội dung, nên tệp không đuôi hay sai đuôi cũng vào đúng nhóm."""
    got = await _remote(box, dict(tim=paths, bo=skip), 20) if paths else None
    return (got["tai_lieu"], got["khac"]) if isinstance(got, dict) else ([], [])


def _look_first(need, limit, task):
    """Số thứ tự các trang nhìn trước khi có quá nhiều trang phải nhìn ảnh. Tệp đề gọi tên đi đầu, rồi tới nhóm tệp cùng kiểu tên, nhóm ít trang trước.
    Nhóm vượt chỗ còn lại thì lấy vòng tròn qua từng tệp trong nhóm cho đủ phần hạn mức còn lại thay vì cắt xuống 2 trang."""
    groups = {}
    for p in need:
        name = p["tep"].rsplit("/", 1)[-1]
        groups.setdefault((0, p["tep"]) if name in task else (1, re.sub(r"\d+", "#", p["tep"])), []).append(p)
    first = set()
    for _, group in sorted(groups.items(), key=lambda g: (g[0][0], len(g[1]))):
        rem = limit - len(first)
        if rem <= 0:
            break
        if len(group) > rem:
            by_file = {}
            for p in group:
                by_file.setdefault(p["tep"], []).append(p)
            picked, idx = [], 0
            while len(picked) < rem:
                added = False
                for file_pages in by_file.values():
                    if idx < len(file_pages):
                        picked.append(file_pages[idx])
                        added = True
                        if len(picked) >= rem:
                            break
                if not added:
                    break
                idx += 1
            group = picked
        first.update(p["n"] for p in group)
    return first


def pages_text(nums):
    """Số trang gọn như 3,7,9-12, đầy đủ không cắt."""
    runs = []
    for n in sorted(set(nums)):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


async def read(box, gateway, paths, pages, deadline, on_reply=None, inline=6000, max_images=None, seen=None, force=False, task="") -> Reading:
    """max_images: nhiều trang phải nhìn ảnh hơn mức này thì chỉ nhìn những trang nên xem trước, trang còn lại đưa phần chữ nếu có và nêu tên.
    task: lời đề, để biết tệp nào được gọi tên.
    seen: bản chép đã có theo (tệp, trang), trang nào có rồi thì không gửi ảnh lại.
    force: nhìn ảnh mọi trang được chọn, dùng khi bản chữ lần trước đáng ngờ."""
    seen = seen if seen is not None else {}
    timeout = min(120, int(deadline-time.monotonic()))
    if timeout < 1:
        return Reading("Hết giờ đọc tài liệu.", False)
    got = await _remote(box, dict(paths=paths, pages=pages, force=force), timeout)
    if not isinstance(got, dict):
        return Reading(got, False)
    rows, skipped = got["trang"], got["bo_qua"]
    by_id = {p["n"]: p for p in rows}
    later = []
    need = [p for p in rows if p["anh"] and not p["trung_voi"] and (p["tep"], p["trang"]) not in seen]
    if max_images is not None and len(need) > max_images:
        put_off = {p["n"] for p in need} - _look_first(need, max_images, task)
        later = [p for p in rows if p["anh"] and (p["trung_voi"] or p["n"]) in put_off]
        for p in later:  # trang có lớp chữ thì vẫn đưa phần chữ
            p.update(anh=None, trung_voi=None, loai="chu")
            if p["chu"]:
                p["chu"] = "[CHƯA NHÌN ẢNH: trang này còn hình, dấu hoặc nét gạch ngoài phần chữ]\n" + p["chu"]
        dropped = {p["n"] for p in later if not p["chu"]}
        rows = [p for p in rows if p["n"] not in dropped]
    slots = asyncio.Semaphore(6)

    async def fetch(p):
        async with slots:
            try:
                return await box.fetch(p["anh"], 32_000_000)
            except Exception as exc:
                p["loi"] = str(exc)
                return None

    visual = [p for p in rows if p["anh"] and not p["trung_voi"]]
    copies = {p["n"]: seen[p["tep"], p["trang"]] for p in visual if (p["tep"], p["trang"]) in seen}
    fresh = [p for p in visual if p["n"] not in copies]
    images = await asyncio.gather(*(fetch(p) for p in fresh))
    state: dict[str, bool] = {}
    fresh_copies: dict[tuple[str, int], str] = {}
    if fresh:
        batch = [(p["n"], data) for p, data in zip(fresh, images) if data]
        copies |= await transcribe(gateway, batch, deadline, on_reply=on_reply,
                                   zoom_detail=bool(force and len(batch) <= 4), state=state)
        fresh_copies = {(p["tep"], p["trang"]): text for p in fresh
                        if (text := copies.get(p["n"])) is not None and not text.endswith(_CUT)}
        seen.update(fresh_copies)

    def render(p):
        first = by_id[p["trung_voi"] or p["n"]]
        text = copies.get(first["n"])
        mode = "ảnh" if text is not None else "chữ"
        missing = text is None and p["loai"] != "trong"
        if missing and p["chu"]:
            missing = p["loai"] != "chu"
            text = ("[THIẾU bản ảnh, lớp chữ có thể mất dấu]\n" if missing else "") + p["chu"]
        elif text is not None and p["chu"]:  # lớp chữ đúng từng ký tự, bản chép ảnh giữ dấu ngoài lớp chữ
            mode = "chữ + ảnh"
            text = p["chu"] + "\n--- Bản nhìn ảnh của cùng trang, xem dấu ✓ ✗, gạch ngang, con dấu:\n" + text
        if text is None and missing:
            text = "[THIẾU: " + (p["loi"] or first["loi"] or "không chép được ảnh") + "]"
            mode = "ảnh" if p["loai"] != "chu" else "chữ"
        if p.get("truoc"):
            text = p["truoc"] + "\n" + (text or "")
        header = f"===== {p['tep']} | trang {p['trang']}/{p['tong_trang'] or '?'} | {mode}"
        if first is not p:
            header += f" | trùng với {first['tep']} trang {first['trang']}"
        return header, text or "", missing or (text or "").endswith(_CUT)

    chunks, missing, docs, lost, fine = [], [], {}, {}, {}
    off = {}  # tệp -> số trang chưa nhìn ảnh
    for p in later:
        off.setdefault(p["tep"], []).append(p["trang"])
    later_ids = {p["n"] for p in later}
    for p, (header, text, failed) in zip(rows, map(render, rows)):
        docs.setdefault(p["tep"], []).append(text)
        chunks.append(header + "\n" + text + "\n")
        if failed:
            missing.append(f"{p['tep']} trang {p['trang']}")
            lost.setdefault(p["tep"], []).append(p["trang"])
        elif p["n"] not in later_ids:
            fine.setdefault(p["tep"], []).append(p["trang"])
    full = "\n".join(chunks)
    saved = f"{storage.OUT_DIR}/tai_lieu_{next(_serial)}.txt"
    done = await box.write(saved, full)
    if not done.ok:
        return Reading(f"Không ghi được {saved}: {done.output}", False)
    summary = (f"{len(docs)} tệp, {len(rows)} trang, {len(visual)} trang cần nhìn ảnh, "
               f"{len(missing)} trang THIẾU")
    if missing:
        summary += f" ({', '.join(missing)})"
    summary += f", bỏ qua {len(skipped)} tệp"
    if skipped:
        summary += f" ({', '.join(skipped)})"
    summary += f" | {saved}"
    if later:
        shown = ", ".join(f"{name} ({pages_text(nums)})" for name, nums in list(off.items())[:40])
        summary += (f"\nCHƯA NHÌN {len(later)} trang quét hoặc ảnh trong {len(off)} tệp, cần thì đọc tiếp, nêu đúng tệp và trang: {shown}"
                    + (" ..." if len(off) > 40 else ""))
    if len(full) > inline*3:
        lines = [f"{name} | {len(parts)} trang | " + " ".join(" ".join(parts).split())[:80]
                 for name, parts in docs.items()]
        full = "\n".join([*lines, "Toàn văn ở tệp trên, đọc bằng grep, sed hoặc Python."])
    # Kể cả trang quét đã hoãn nên bị bỏ khỏi rows.
    total = {p["tep"]: p["tong_trang"] for p in by_id.values() if p["tong_trang"]}
    return Reading(summary + "\n" + full, bool(rows) and not missing, saved,
                   missing=list(lost), unread=list(off), attached=got["kem"], off=off, lost=lost, done=fine, total=total,
                   copies=fresh_copies, exhausted=bool(state.get("exhausted")))
