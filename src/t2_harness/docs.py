"""Đọc lớp chữ trong container, chỉ gửi ảnh khi cần."""
import asyncio
import base64
import copy
import json
import re
import shlex
import struct
import time
from dataclasses import dataclass, field
from itertools import count

from openai import APIError

from . import box as storage
from .gateway import NO_CHOICES

_REMOTE = r'''
import glob
import hashlib
import json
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


def extras(f, folder):
    """Chú thích, ô điền và tệp đính kèm của PDF: pdftotext không in ra những thứ này. Trả {trang: [(nhãn, chữ, khung)]}."""
    out = defaultdict(list)
    try:
        if not run("pdfdetach", "-list", f).startswith(b"0 "):
            place = tempfile.mkdtemp(dir=folder)
            run("pdfdetach", "-saveall", "-o", place, f)
            out[1] += [("PDF có tệp đính kèm, đã tách ra", str(p), None) for p in walk(place)]
    except (OSError, RuntimeError):
        pass
    if f.stat().st_size > 60_000_000 or not any(x in f.read_bytes() for x in (b"/Annot", b"/AcroForm", b"/ObjStm")):
        return out
    try:
        import logging
        import pypdf
        logging.disable(logging.CRITICAL)
        reader = pypdf.PdfReader(str(f))
        names = {"/Text": "chú thích", "/FreeText": "chữ ghi thêm", "/Highlight": "tô sáng", "/StrikeOut": "gạch bỏ", "/Underline": "gạch chân", "/Squiggly": "gạch chân", "/Stamp": "con dấu", "/Caret": "chèn thêm", "/FileAttachment": "tệp kèm"}
        for i, page in enumerate(reader.pages, 1):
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
                text = "; ".join(fields)
                if len(text) > 1500:
                    text = (text[:1470].rpartition("; ")[0] or text[:1470]) + "… (đã cắt bớt ô điền)"
                out[i].append(("Ô điền trong biểu mẫu", text, None))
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
                more = extras(f.absolute(), folder)
            elif k in ("tif", "tiff", "gif"):  # máy quét hay gộp nhiều trang vào một tệp
                total = min(60, len(run("identify", "-format", "%n\n", safe(f, folder)).split()))
        except Exception as exc:
            error = str(exc)
        for i in range(1, total + 1):
            if ranges and not error and not any(a <= i <= b for a, b in ranges):
                continue
            n += 1
            yield dict(n=n, tep=str(f), trang=i, tong_trang=total, loai="anh", anh=None, rong=0, cao=0, trung_voi=None, chu=None,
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
        root = lambda i: i if boxes[i][4] == i else root(boxes[i][4])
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
        x, y = map(float, cols[-4:-2])
        dpi = max(dpi, x, y)
        large |= bool(x * y) and int(cols[3]) * int(cols[4]) * 72**2 >= .05 * size[0] * size[1] * x * y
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
    run("pdftoppm", "-singlefile", "-png", "-r", str(round(min(200, dpi, 2600 * 72 / max(size)))), *args, stem)
    # Chỉ hình ở đầu và cuối trang, như biểu trưng, mới được coi là lặp lại. Dấu và chữ ký ở thân trang thì trang nào cũng phải nhìn.
    edge = lambda m: m[1] + m[3] < .16 * raster.h or m[1] > .93 * raster.h
    return stem.with_suffix(".png"), marks if marks and all(map(edge, marks)) else []


def picture(page, f, stem):
    if page["kieu"] != "pdf":
        source = f"{safe(f, stem.parent)}[{page['trang'] - 1}]"
        w, h, solid, turn = run("convert", source, "-format", "%w %h %[opaque] %[EXIF:Orientation]\n", "info:").decode().split("\n")[0].split(" ")
        if max(int(w), int(h)) > 2000 or page["kieu"] not in ("jpg", "jpeg", "png", "webp") or turn.strip() not in ("", "1") or solid.lower() != "true" or page["tong_trang"] > 1:
            f = stem.with_suffix(".png")
            run("convert", source, "-auto-orient", "-resize", "2000x2000>", "-background", "white", "-alpha", "remove", "-strip", f)
            source = str(f)
    else:
        source = str(f)
    fmt = "%w %h %[hex:p{0,0}] %[hex:p{w-1,0}] %[hex:p{0,h-1}] %[hex:p{w-1,h-1}]"
    w, h, *colors = run("convert", source, "-colorspace", "sRGB", "-alpha", "on", "-depth", "8", "-format", fmt, "info:").decode().split()
    w, h = int(w), int(h)
    if all(max(ch) - min(ch) <= 15 for ch in zip(*(bytes.fromhex(c) for c in colors))):
        crop = stem.with_suffix(".trim.png")
        run("convert", source, "-fuzz", "6%", "-trim", "+repage", "-bordercolor", "#" + colors[0], "-border", "10", "-strip", crop)
        a, b = map(int, run("convert", crop, "-format", "%w %h", "info:").split())
        if min(a, b) >= 32 and a * b < w * h:
            source, f, w, h = str(crop), crop, a, b
    grow = min(2, 2000 / max(w, h))
    if grow > 1.2:  # chữ quét 100 dpi chỉ cao chừng 10 điểm ảnh, để nguyên thì model đọc lẫn ✓ với ✗
        f = stem.with_suffix(".to.jpg" if page["kieu"] in ("jpg", "jpeg") else ".to.png")
        w, h = round(w * grow), max(1, round(h * grow))
        run("convert", source, "-filter", "Lanczos", "-resize", f"{w}x{h}!", "-strip", f)
    page.update(anh=str(f), rong=w, cao=h)
    return hashlib.sha256(Path(f).read_bytes()).hexdigest()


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
    with ProcessPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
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
- Riêng ảnh chụp không phải trang giấy (hàng hóa, hiện trường, đồng hồ đo, biển báo, sơ đồ, biểu đồ): mô tả đủ thứ thấy được, từng vật kèm số lượng, tình trạng, vị trí, và mọi chữ, số trên đó.
Mỗi trang trả về đúng một phần tử, 'so' là số ghi ngay trước ảnh."""
_FIRST = _PROMPT + "\nChép xong hết mới ghi 'viet_tay': số của các trang mà các ô, các dòng được điền bằng chữ viết tay. Trang in chỉ có thêm dấu tích, nét gạch, con dấu, chữ ký hay một câu ghi chú thì không tính."

_FORMAT = {"type": "json_schema", "json_schema": {"name": "ban_chep", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["trang"],
    "properties": {"trang": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["so", "noi_dung"],
        "properties": {"so": {"type": "integer"}, "noi_dung": {"type": "string"}}}}}}}}
_FLAGGED = copy.deepcopy(_FORMAT)  # hỏi viết tay sau cùng: hỏi xen giữa các trang thì v-pro có lượt chép cả trang thành chữ thường
_FLAGGED["json_schema"]["schema"]["required"].append("viet_tay")
_FLAGGED["json_schema"]["schema"]["properties"]["viet_tay"] = {"type": "array", "items": {"type": "integer"}}
_CUT = "\n[THIẾU: bản chép bị cắt cụt]"


def _caps(text: str) -> float:
    """Tỉ lệ chữ hoa. v-pro có lượt chép cả trang thành chữ thường, làm sai mã và tên."""
    letters = [c for c in text if c.isalpha()]
    return sum(map(str.isupper, letters)) / max(1, len(letters))


_CODES = """Chỉ chép các chữ viết tắt và mã in hoa trên từng trang, đúng từng ký tự, phân biệt D với Đ. Giữ cả hai dạng nếu có.
Trả JSON, mỗi trang một phần tử, 'so' là số trước ảnh, 'noi_dung' là các mã cách nhau bằng dấu cách."""
_ABBR = re.compile(r"\b[A-ZĐ]{2,6}(?=\b|\d)")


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


async def transcribe(gateway, pages, deadline, batch_pages=8, batch_tokens=20000, on_reply=None, zoom=None) -> dict[int, str | None]:
    result = {n: None for n, _ in pages}
    handwritten = set()
    slots = asyncio.Semaphore(3)

    async def ask(model, batch, prompt, deadline=deadline):
        async with slots:
            if time.monotonic() >= deadline:
                return
            content = []
            for n, kind, data in batch:
                url = f"data:image/{kind};base64," + base64.b64encode(data).decode()
                content.extend([{"type": "text", "text": f"Trang {n}:"},
                                {"type": "image_url", "image_url": {"url": url}}])
            messages = [{"role": "system", "content": prompt}, {"role": "user", "content": content}]
            try:
                reply = await model.chat(messages, None, deadline=deadline, thinking="off",
                                         max_tokens=16384, response_format=_FLAGGED if prompt is _FIRST else _FORMAT)
            except (APIError, TimeoutError):
                return
            except RuntimeError as exc:
                if str(exc) != NO_CHOICES:
                    raise
                return
            if on_reply is not None:
                on_reply(reply)
            return reply

    async def send(batch, retries=2):
        if (reply := await ask(gateway, batch, _FIRST)) is None:
            return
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
                if isinstance(row.get("noi_dung"), str):
                    result[row["so"]] = row["noi_dung"]
        flags = body.get("viet_tay") if isinstance(body, dict) else None
        if isinstance(flags, list) and all(type(n) is int for n in flags):
            handwritten.update(n for n in flags if n in wanted and (result[n] or "").strip())
        if retries:
            await asyncio.gather(*(send([item], retries-1) for item in batch if result[item[0]] is None))

    batches, batch, tokens = [], [], 0
    for n, data in pages:
        try:
            kind, w, h = _image(data)
        except (ValueError, struct.error):
            continue
        cost = round(w/32)*round(h/32)+2
        if batch and (len(batch) >= batch_pages or tokens+cost > batch_tokens):
            batches.append(batch)
            batch, tokens = [], 0
        batch.append((n, kind, data))
        tokens += cost
    if batch:
        batches.append(batch)
    await asyncio.gather(*(send(b) for b in batches))

    async def reread(n, until):
        try:
            if time.monotonic() >= until:
                return
            data = await zoom(n)
            if not data:
                return
            reply = await ask(gateway, [(n, _image(data)[0], data)], _PROMPT, until)
            if reply is None or reply.finish_reason == "length" or time.monotonic() >= until:
                return
            match json.loads(reply.content)["trang"]:
                case [{"so": number, "noi_dung": str(text)}] if type(number) is int and number == n and text.strip():
                    if _caps(text) >= .5 * _caps(result[n]):
                        result[n] = text
        except Exception:  # lỗi riêng trang này thì giữ bản đầu
            return

    if zoom is not None and handwritten:
        now = time.monotonic()
        budget = min(60, .5 * (deadline - now))
        try:
            async with asyncio.timeout(budget):
                await asyncio.gather(*(reread(n, now + budget) for n in sorted(handwritten)[:8]))
        except TimeoutError:
            pass

    now = time.monotonic()
    soon = min(deadline - 10, now + max(8, 0.15 * (deadline - now)))  # chỉ là soát thêm: cổng treo thì bỏ, không được ăn hết giờ quyết và gửi

    async def check(batch):
        """v-pro tự thêm dấu vào mã in hoa (in HDLD, chép HĐLĐ) còn v-flash đọc đúng D với Đ: hỏi lại riêng mã của các trang như vậy."""
        batch = [item for item in batch if any("Đ" in code and code != "VNĐ" for code in _ABBR.findall(result[item[0]] or ""))]
        reply = await ask(gateway.sibling("v-flash"), batch, _CODES, soon) if batch else None
        try:
            printed = {row["so"]: set(_ABBR.findall(row["noi_dung"])) for row in json.loads(reply.content)["trang"]} if reply else {}
        except (ValueError, KeyError, TypeError):
            return
        for n in printed.keys() & {item[0] for item in batch}:
            copied = set(_ABBR.findall(result[n]))
            def as_printed(code):  # bản chép có cả hai dạng thì để nguyên, trang có thể in cả hai
                same = [c for c in printed[n] if c.replace("Đ", "D") == code[0].replace("Đ", "D")]
                return same[0] if len(same) == 1 and "Đ" in code[0] and same[0] not in copied else code[0]
            result[n] = _ABBR.sub(as_printed, result[n])

    await asyncio.gather(*(check(b) for b in batches))
    return result


@dataclass
class Reading:
    text: str
    ok: bool
    saved: str | None = None
    missing: list[str] = field(default_factory=list)  # tệp còn trang chưa đọc được
    unread: list[str] = field(default_factory=list)   # tệp chưa đọc vì có quá nhiều trang ảnh
    attached: list[str] = field(default_factory=list)  # tệp đính kèm trong PDF đã tách ra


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
    Nhóm vượt chỗ còn lại thì chỉ nhìn trang đầu của hai tệp, đủ để biết nhóm đó là gì và có cần đọc tiếp không."""
    groups = {}
    for p in need:
        name = p["tep"].rsplit("/", 1)[-1]
        groups.setdefault((0, p["tep"]) if name in task else (1, re.sub(r"\d+", "#", p["tep"])), []).append(p)
    first = set()
    for _, group in sorted(groups.items(), key=lambda g: (g[0][0], len(g[1]))):
        if len(first) + len(group) > limit:
            group = list({p["tep"]: p for p in reversed(group)}.values())[-2:] if len(first) < limit else []
        first.update(p["n"] for p in group)
    return first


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

    async def zoom(n):
        p = by_id[n]
        w, h = p["rong"], p["cao"]
        scale = min(1.5, 3000 / max(w, h))
        size = f"{max(1, int(w*scale))}x{max(1, int(h*scale))}!"
        out = f"{storage.OUT_DIR}/phong_{next(_serial)}.png"
        cmd = (f"MAGICK_THREAD_LIMIT=1 convert - +repage -resize {size} -strip png:-"
               f" < {shlex.quote(p['anh'])} > {shlex.quote(out)}")
        done = await box.run(cmd, timeout, inline=1000)
        if done.ok:
            return await box.fetch(out, 32_000_000)

    visual = [p for p in rows if p["anh"] and not p["trung_voi"]]
    copies = {p["n"]: seen[p["tep"], p["trang"]] for p in visual if (p["tep"], p["trang"]) in seen}
    fresh = [p for p in visual if p["n"] not in copies]
    images = await asyncio.gather(*(fetch(p) for p in fresh))
    if fresh:
        batch = [(p["n"], data) for p, data in zip(fresh, images) if data]
        copies |= await transcribe(gateway, batch, deadline, on_reply=on_reply, zoom=zoom)
        seen.update({(p["tep"], p["trang"]): text for p in fresh
                     if (text := copies.get(p["n"])) is not None and not text.endswith(_CUT)})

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
        header = f"===== {p['tep']} | trang {p['trang']}/{p['tong_trang']} | {mode}"
        if first is not p:
            header += f" | trùng với {first['tep']} trang {first['trang']}"
        return header, text or "", missing or (text or "").endswith(_CUT)

    chunks, missing, docs, lost = [], [], {}, {}
    for p, (header, text, failed) in zip(rows, map(render, rows)):
        docs.setdefault(p["tep"], []).append(text)
        chunks.append(header + "\n" + text + "\n")
        if failed:
            missing.append(f"{p['tep']} trang {p['trang']}")
            lost[p["tep"]] = 1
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
        names = {}
        for p in later:
            names[p["tep"]] = names.get(p["tep"], 0) + 1
        shown = ", ".join(f"{name} ({n})" for name, n in list(names.items())[:40])
        summary += (f"\nCHƯA NHÌN {len(later)} trang quét hoặc ảnh trong {len(names)} tệp, cần thì đọc tiếp, nêu đúng tệp và trang: {shown}"
                    + (" ..." if len(names) > 40 else ""))
    if len(full) > inline*3:
        lines = [f"{name} | {len(parts)} trang | " + " ".join(" ".join(parts).split())[:80]
                 for name, parts in docs.items()]
        full = "\n".join([*lines, "Toàn văn ở tệp trên, đọc bằng grep, sed hoặc Python."])
    return Reading(summary + "\n" + full, bool(rows) and not missing, saved, list(lost), list(dict.fromkeys(p["tep"] for p in later)), got["kem"])
