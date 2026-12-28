"""Gom dữ liệu đã thu thành một bản chữ cho bước quyết: quy định nguyên văn, tệp nhỏ nguyên văn, tệp lớn thì mô tả."""
from __future__ import annotations

import json
import shlex
from typing import Any

from . import box as storage
from .box import Box

# Chạy trong container. Nhận JSON {tai_lieu: [đường dẫn], du_lieu: [{tep, mo_ta}], tran: số ký tự, goc: thư mục của đề, han: số giây}.
_GATHER = r'''
import collections, csv, datetime, email, gzip, hashlib, inspect, io, itertools, json, mailbox, os, re, shutil, signal, sqlite3, subprocess, sys, tarfile, tempfile, time, unicodedata, urllib.parse, zipfile
from email import policy
from xml.etree import ElementTree

START, LIMIT = time.monotonic(), 40  # giây tự giới hạn cho cả lượt gom, harness cắt muộn hơn
BIG = 30_000_000                     # byte: tệp chữ lớn hơn thì chỉ đọc phần đầu và phần cuối
WHOLE = 9_000                        # ký tự: bảng hay JSON dài hơn thì mô tả thay vì đưa nguyên văn
TMP = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "gom")
SKIP = {".git", "node_modules", "__pycache__", ".venv", ".cache", ".t2"}
SECRET = re.compile(r"^\.?(?:[\w-]*[_-])?(?:sessions?|cookies?|tokens?|secrets?|passwords?|credentials?)(?:\.(?:txt|json|env|ya?ml|key))?$|^id_rsa$|\.(?:pem|key|p12|pfx)$", re.I)
csv.field_size_limit(10**9)


def left():
    return LIMIT - (time.monotonic() - START)


def plain(v):
    return f"<{len(v)} byte>" if isinstance(v, (bytes, memoryview)) else str(v)


def short(v, n=300):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=plain)
    return s if len(s) <= n else s[:n] + f"...(+{len(s) - n})"


def some(items, n, sep=", "):
    """Vài mục đầu, còn lại thì nói rõ là bao nhiêu."""
    items = [str(x) for x in items]
    return sep.join(items[:n]) + (f"{sep}... còn {len(items) - n}" if len(items) > n else "")


def walk(root):
    """Mọi tệp dưới root, theo cả liên kết mềm mà không đi vòng, gồm cả tệp ẩn."""
    out, seen = [], set()
    for folder, dirs, names in os.walk(root, followlinks=True):
        try:
            s = os.stat(folder)
        except OSError:
            dirs[:] = []
            continue
        if (s.st_dev, s.st_ino) in seen or os.path.join(folder, "") == os.path.join(job["goc"] or "/", "output", ""):
            dirs[:] = []
            continue
        seen.add((s.st_dev, s.st_ino))
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for n in sorted(names):
            p = os.path.join(folder, n)
            try:
                if os.path.isfile(p):
                    out.append(p)
            except OSError:
                continue
        if len(out) > 20_000:
            break
    return out


# ---- chữ ----

def wide(raw):
    """UTF-16 không có BOM: cứ một byte chữ lại một byte 0."""
    low, high = raw[:400:2], raw[1:400:2]
    return len(raw) > 8 and high.count(0) * 4 > len(high) * 3 and sum(31 < c < 127 or c in (9, 10, 13) for c in low) * 10 > len(low) * 6


def decode(raw):
    """(chữ, điều cần biết khi tự đọc tệp này bằng Python)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text, note = raw.decode("utf-16", "replace"), "mã hóa utf-16"
    elif wide(raw):
        text, note = raw.decode("utf-16-le", "replace"), "mã hóa utf-16-le không có BOM"
    else:
        text, note = raw.decode("utf-8-sig", "replace"), "có BOM, đọc bằng utf-8-sig" if raw[:3] == b"\xef\xbb\xbf" else ""
        bad = text.count("\ufffd")
        if bad > 2 and bad * 10 > sum(c > "\x7f" for c in text):
            text, note = raw.decode("cp1258", "replace"), "không phải utf-8, có vẻ là cp1258"
        elif bad:
            note = f"{bad} byte hỏng, đọc bằng errors='replace'"
    if unicodedata.normalize("NFC", text[:100_000]) != text[:100_000]:
        text = unicodedata.normalize("NFC", text)
        note += (", " if note else "") + "dấu tiếng Việt ở dạng tách rời, chuẩn hóa NFC trước khi so chuỗi"
    return text, note


def load(path):
    """Cả tệp, hoặc phần đầu và phần cuối khi tệp quá lớn. Trả thêm phần cuối và số dòng để không ai tưởng đã thấy hết."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= BIG:
            return *decode(f.read()), "", ""
        head = f.read(4_000_000)
        is_u16_be = head[:2] == b"\xfe\xff"
        is_u16_le = head[:2] == b"\xff\xfe" or (not is_u16_be and wide(head))
        nl = b"\x00\n" if is_u16_be else b"\n\x00" if is_u16_le else b"\n"
        lines, more = head.count(nl), "+"
        while left() > 15:
            if not (part := f.read(1 << 24)):
                more = ""
                break
            lines += part.count(nl)
        pos = max(0, size - 40_000)
        if is_u16_le or is_u16_be:
            pos -= pos % 2
        f.seek(pos)
        raw_tail = f.read()
        if is_u16_le or is_u16_be:
            idx = raw_tail.find(nl)
            while idx != -1 and idx % 2 != 0:
                idx = raw_tail.find(nl, idx + 1)
            raw_tail = raw_tail[idx + 2:] if idx != -1 else raw_tail
            tail = raw_tail.decode("utf-16-be" if is_u16_be else "utf-16-le", "replace")
            if unicodedata.normalize("NFC", tail[:20_000]) != tail[:20_000]:
                tail = unicodedata.normalize("NFC", tail)
            cut = head.rfind(nl)
            while cut != -1 and cut % 2 != 0:
                cut = head.rfind(nl, 0, cut)
            head_slice = head[:cut] if cut > 0 else head[:len(head) - (len(head) % 2)]
        else:
            tail = decode(raw_tail.split(b"\n", 1)[-1])[0]
            head_slice = head.rsplit(b"\n", 1)[0]
    text, note = decode(head_slice)
    return text, note, tail, f"Tệp lớn, khoảng {lines}{more} dòng. Dưới đây chỉ xét 4 MB đầu"


def both_ends(text, room, tail=""):
    """Nguyên văn quá dài thì giữ đầu và cuối, vì phần cuối hay là tổng cộng, chữ ký hay sự kiện mới nhất."""
    full = text + ("\n[...]\n" + tail if tail else "")
    if len(full) <= room:
        return full
    note = f"\n[... bỏ {len(full) - room} ký tự ở giữa, đọc bằng xem ...]\n"
    keep = max(0, room - len(note))
    return (full[:keep - keep // 3] + note + (full[-(keep // 3):] if keep // 3 else ""))[:room]


def patterns(text):
    """Nhật ký dài: gộp các dòng chỉ khác nhau con số. Mẫu hiếm đứng trước vì sự kiện đáng chú ý thường hiếm."""
    lines = [x for x in text.split("\n") if x.strip()]
    count, first = collections.Counter(), {}
    for i, x in enumerate(lines):
        count[k := re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", x)[:300]] += 1
        first.setdefault(k, (i, x))
    if len(lines) < 60 or len(count) * 4 > len(lines):
        return ""
    rows = [f"  dòng {first[k][0] + 1} ×{n}: {short(first[k][1], 240)}" for k, n in sorted(count.items(), key=lambda x: (x[1], first[x[0]][0]))]
    return "\n".join([f"{len(lines)} dòng, {len(count)} mẫu dòng (dòng cùng mẫu chỉ khác con số), mẫu hiếm trước:", *rows[:60], *([f"  ... còn {len(rows) - 60} mẫu"] if len(rows) > 60 else []),
                      "Đầu tệp:", *lines[:6], "[...]", *lines[-4:]])


def html_text(h):
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        h = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1\s*>|<!--.*?-->", "", h)
        h = re.sub(r"(?i)</t[dh]>\s*<t[dh][^>]*>", " | ", re.sub(r"(?i)</?(?:s|del|strike)(?:\s[^>]*)?>", "~~", h))
        import html
        return re.sub(r"\n\s*\n+", "\n", html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?i)<(?:br|/p|/div|/tr|/li|/h\d)\b[^>]*>", "\n", h)))).strip()
    s = BeautifulSoup(h, "html.parser")
    for x in s(["script", "style", "noscript", "template", "svg"]):
        x.decompose()
    for x in s(["s", "del", "strike"]):
        x.insert(0, "~~")
        x.append("~~")
    for x in s("input"):
        if x.get("type") != "hidden" and x.get("value"):
            x.replace_with(f"[{x.get('name') or ''}: {x['value']}]")
    for x in reversed(s("tr")):
        x.replace_with("\n" + " | ".join(" ".join(c.get_text(" ").split()) for c in x(["td", "th"], recursive=False)) + "\n")
    for x in s(["p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "title", "option", "table"]):
        x.insert_after("\n")
    return "\n".join(t for line in s.get_text().split("\n") if (t := " ".join(line.split())))


# ---- bảng ----

def shape(s):
    """HD-0012 thành A-#, 01/06/2026 thành #/#, 1.500.000 thành #.#: để thấy ngay giá trị viết khác kiểu."""
    s = re.sub(r"[^\W\d_]+", lambda m: "A" if m[0].isupper() else "a" if m[0].islower() else "Aa", re.sub(r"\d+", "#", s))
    return re.sub(r"([.,/-]#)(?:\1)+", r"\1", s)


def traits(full, count):
    """Cột nhiều giá trị khác nhau: khoảng giá trị, các kiểu viết, giá trị bị trùng."""
    bits, seen = [], list(count)
    if nums := [v for v in full if type(v) in (int, float)] or ([float(s) if "." in s else int(s) for s in seen] if all(re.fullmatch(r"-?(?:0|[1-9]\d{0,17})(?:\.\d+)?", s) for s in seen) else []):
        bits.append(f"số từ {min(nums)} tới {max(nums)}")
    if all(re.match(r"\d{4}-\d\d-\d\d", s) for s in seen):
        bits.append(f"từ {min(seen)[:16]} tới {max(seen)[:16]}")
    if sum(any(c.isdigit() for c in s) for s in seen) * 5 >= len(seen) * 4 and sum(s.count(" ") for s in seen) < 2 * len(seen):
        kinds, first = collections.Counter(), {}
        for s in seen:
            kinds[k := shape(s)] += count[s]
            first.setdefault(k, s)
        if len(kinds) > 1:
            bits.append("các kiểu viết: " + some([f"{short(first[k], 40)} ×{n}" for k, n in kinds.most_common()], 6))
    twins = [f"{short(s, 40)} ×{n}" for s, n in count.items() if n > 1]
    if twins and len(count) * 10 >= len(full) * 9:
        bits.append("bị trùng: " + some(twins, 6))
    return "".join("; " + b for b in bits)


def free_text(seen):
    """Cột ghi chú, lý do: câu nhiều chữ thường. Họ tên, địa chỉ, mã thì gần như chữ nào cũng viết hoa hoặc là số."""
    words = [w for s in seen[:300] for w in s.split()]
    return len(words) >= 3 * len(seen[:300]) and 5 * sum(w[:1].islower() for w in words) >= 2 * len(words)


def rest_chu(r):
    """Phần chữ trên trang chưa tách vào thong_tin, để không lặp lại hai lần."""
    t, info = r.get("chu"), r.get("thong_tin")
    if not (isinstance(t, str) and isinstance(info, dict) and info):
        return t
    return "\n".join(s for s in re.split(r"(?<!\s)\s+[·|]\s+(?=[^:·|\n]{1,40}:\s)|\n", t) if s.strip() and not (
        (m := re.match(r"\s*([^:]{1,40}?)\s*:\s+(\S.*)", s)) and m[1] in info and (m[2].strip() == info[m[1]] or isinstance(info[m[1]], list) and m[2].strip() in info[m[1]])))


def columns(rows, skip=()):
    """Mỗi cột: kiểu, số ô trống, mọi giá trị khác nhau khi ít, để không phải đoán từ khóa."""
    out, names = [], list(dict.fromkeys(k for r in rows for k in r))
    for name in names[:60]:
        trim = name == "chu" and "thong_tin" in skip
        vals = [rest_chu(r) for r in rows] if trim else [r.get(name) for r in rows]
        full = [v for v in vals if v not in (None, "", [], {})]
        kinds = "/".join(k for k, _ in collections.Counter(type(v).__name__ for v in full).most_common(3)) or "trống"
        if name in skip:
            out.append(f"  {name}: {kinds}, trống {len(vals) - len(full)} (xem dưới)")
            if odd := [v for v in full if not isinstance(v, (dict, list))]:
                out[-1] += f", giá trị đơn lẻ: {short(odd)}"
            continue
        count = collections.Counter(short(v if not isinstance(v, str) or v == v.strip() and "\n" not in v else json.dumps(v, ensure_ascii=False), 400) for v in full)
        seen = list(count)
        size, free = sum(map(len, seen)) + 3 * len(seen), free_text(seen)
        line = f"  {'chu (ngoài thong_tin)' if trim else name}: {kinds}, trống {len(vals) - len(full)}, {len(seen)} giá trị"
        if free and size > 2500:  # "giao trễ 3 ngày", "giao trễ 5 ngày": một mẫu câu
            alike, first = collections.Counter(), {}
            for s in seen:
                alike[k := re.sub(r"\d+", "#", s)] += count[s]
                first.setdefault(k, s)
            if len(alike) * 3 <= len(seen) and (size := sum(map(len, alike)) + 6 * len(alike)) <= 5000:
                out.append(line + f" khác nhau nhưng chỉ {len(alike)} mẫu câu, câu cùng mẫu chỉ khác con số: " + " | ".join(f"{first[k]} ×{n}" for k, n in alike.items()))
                continue
        if seen and (len(seen) <= 40 and size <= 1500 or free and size <= 5000):
            line += ": " + " | ".join(f"{s} ×{count[s]}" if len(seen) <= 12 and len(full) > len(seen) else s for s in seen)
        elif seen:
            line += " khác nhau, ví dụ " + " | ".join(short(s, 160) for s in seen[:3])
            line += f"; chữ tự do dài tổng cộng {size} ký tự, cần cho việc phân loại thì in ra đọc hết" if free else traits(full, count)
        out.append(line)
    return out + ([f"  ... còn {len(names) - 60} cột: {short(', '.join(map(str, names[60:])), 600)}"] if len(names) > 60 else [])


def describe(name, data, depth=0):
    rows = [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    if rows and len(rows) * 2 >= len(data):
        if len(rows) == len(data) and all({"cot", "dong"} <= x.keys() <= {"cot", "dong", "cuoi"} and all(isinstance(v, list) for v in x.values()) and all(isinstance(c, str) for c in x["cot"]) for x in rows):
            groups = collections.defaultdict(list)
            for b in rows:
                groups[tuple(b["cot"])].append(b)
            parts, out = list(groups.items()) if len(groups) <= 6 else [((), rows)], []
            for i, (cot, bs) in enumerate(parts):
                dong, cuoi = [r for b in bs for r in b["dong"]], [r for b in bs for r in b.get("cuoi") or () if isinstance(r, dict)]
                tag = f"{name}[].dong (bảng {i + 1}/{len(parts)}, gộp {sum(bool(b['dong']) for b in bs)} bảng)" if len(parts) > 1 else f"{name}[].dong (gộp {sum(bool(b['dong']) for b in bs)} bảng)"
                out += (describe(tag, dong, depth + 1) if dong else [f"{tag}: 0 dòng, cột {short(list(cot), 160)}"]) + (describe(tag.replace("].dong", "].cuoi"), cuoi, depth + 1) if cuoi else [])
            return out
        odd = next((x for x in data if not isinstance(x, dict)), None)
        kids = list(dict.fromkeys(k for x in rows for k, v in x.items() if isinstance(v, list) and v and isinstance(v[0], dict))) if depth < 3 else []
        expand = (kids + list(dict.fromkeys(k for x in rows for k, v in x.items() if isinstance(v, dict) and v and k not in kids)))[:8]
        out = [f"{name}: danh sách {len(data)} bản ghi" + (f", {len(data) - len(rows)} phần tử không phải object, ví dụ {short(odd, 80)}" if len(rows) < len(data) else ""), *columns(rows, expand)]
        out += ([f"  bản ghi 1: {short({k: (f'<{len(v)} mục>' if isinstance(v, list) else f'<{len(v)} khóa>') if k in expand and v and isinstance(v, (list, dict)) else v for k, v in rows[0].items()}, 600)}"] if expand
                else [f"  bản ghi {i + 1}: {short(x, 900)}" for i, x in enumerate(rows[:2])] + ([f"  bản ghi cuối: {short(rows[-1], 500)}"] if len(rows) > 2 else []))
        for key in expand:
            out += describe(f"{name}[].{key}", [y for x in rows for y in (x[key] if isinstance(x.get(key), list) else [x[key]] if x.get(key) else [])] if key in kids else [x.get(key) if isinstance(x.get(key), dict) else {} for x in rows], depth + 1)
        return out
    if isinstance(data, list) and len(data) > 5 and all(isinstance(x, list) for x in data):
        return [f"{name}: danh sách {len(data)} dòng, mỗi dòng là một mảng", *columns([{f"[{i}]": v for i, v in enumerate(x)} for x in data]), f"  dòng đầu: {short(data[0], 600)}", f"  dòng cuối: {short(data[-1], 600)}"]
    if isinstance(data, dict):
        inner = {k: v for k, v in data.items() if isinstance(v, dict)}
        rest = data
        out = [f"{name}: dict {len(data)} khóa {short(list(data), 500)}"]
        if len(inner) > 12 and len(inner) * 2 > len(data):
            rest = {k: v for k, v in data.items() if k not in inner}
            out = [f"{name}: MỘT object gồm {len(data)} khóa, khóa là {short(list(inner)[:3])}..., {len(inner)} khóa trỏ tới object như dưới" + (f", các khóa khác: {short(list(rest), 300)}" if rest else ""),
                   *describe(f"{name}[<khóa>], gộp mọi khóa", list(inner.values()), depth + 1)]
        for k, v in list(rest.items())[:25]:
            out += describe(f"{name}.{k}", v, depth + 1) if depth < 3 else [f"{name}.{k}: {short(v)}"]
        return out + ([f"{name}: ... còn {len(rest) - 25} khóa chưa mô tả"] if len(rest) > 25 else [])
    return [f"{name}: {type(data).__name__} {('dài ' + str(len(data)) + ' ') if isinstance(data, (list, str)) else ''}{short(data, 500)}"]


def header(rows):
    """Vị trí dòng tiêu đề: dòng đầu có chữ ở phần lớn các cột. Phía trên nó là tên báo cáo, ngày lập."""
    full = [sum(v not in (None, "") for v in r) for r in rows[:40]]
    wide = sorted(full)[len(full) * 3 // 4] if full else 0
    number = lambda v: not isinstance(v, str) or re.fullmatch(r"[\d.,/:% -]+", v)
    return next((i for i, n in enumerate(full) if n >= max(1, .6 * wide) and 4 * sum(bool(number(v)) for v in rows[i] if v not in (None, "")) <= n), None)


def table(text, note, tail="", big=""):
    """CSV: dấu phân cách, dòng mở đầu, cột trùng tên, dòng lệch cột, rồi từng cột."""
    lines = [x for x in text[:200_000].splitlines() if x.strip()][:200]
    def fit(sep):
        try:
            widths = collections.Counter(len(r) for r in csv.reader(lines, delimiter=sep))
        except csv.Error:
            return 0, 0
        width, n = max(((w, n) for w, n in widths.items() if w > 1), key=lambda x: x[1], default=(0, 0))
        return n / max(1, len(lines)), width
    sep = max(",;\t|", key=fit)
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=sep) if any(r)]
    top = header(rows)
    names = [n.strip() or f"(cột {i})" for i, n in enumerate(rows[top], 1)] if top is not None else [f"(cột {i})" for i in range(1, max(map(len, rows), default=0) + 1)]
    twice = [n for n, k in collections.Counter(names).items() if k > 1]
    names = [f"{n} (cột {i})" if n in twice else n for i, n in enumerate(names, 1)]
    body = rows[(top or 0) + (top is not None):]
    odd = [i for i, r in enumerate(body, 1) if len(r) != len(names)]
    out = [", ".join(x for x in (note, f"dấu cách cột {sep!r}") if x)] + ([big] if big else [])
    if top:
        out.append(f"{top} dòng mở đầu trước dòng tiêu đề: " + short(" / ".join(sep.join(r) for r in rows[:top]), 600))
    if top is None:
        out.append("Không thấy dòng tiêu đề, dòng đầu đã là dữ liệu")
    if twice:
        out.append(f"CÓ CỘT TRÙNG TÊN: {some(twice, 10)}. csv.DictReader chỉ giữ cột sau cùng, phải đọc theo vị trí cột")
    if odd:
        out.append(f"{len(odd)} dòng có số cột khác tiêu đề, dòng dữ liệu thứ {some(odd, 10)}, ví dụ {short(body[odd[0] - 1], 300)}")
    out += describe("bảng", [dict(itertools.zip_longest(names, r[:len(names)])) | ({"(thừa cột)": r[len(names):]} if len(r) > len(names) else {}) for r in body])
    return "\n".join(out + (["  ba dòng cuối tệp: " + " / ".join(tail.strip().split("\n")[-3:])[-900:]] if tail else []))


# ---- Excel ----

def spans(numbers):
    """10,11,12,20 thành 10-12, 20."""
    out = []
    for n in sorted(numbers):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def styled(cells, rows):
    """Định dạng có thể mang nghĩa mà chỉ một phần nhỏ ô dùng: gạch ngang, màu, đơn vị nằm trong định dạng số, địa chỉ liên kết."""
    from openpyxl.utils import get_column_letter as letter
    def color(c):
        if c is None or c.type == "indexed" and c.indexed in (64, 65):
            return ""
        code = c.rgb[-6:] if c.type == "rgb" and isinstance(c.rgb, str) else f"{c.type} {c.value}"
        return "" if code in ("000000", "FFFFFF", "theme 0", "theme 1") else code
    marks = collections.defaultdict(list)
    for c in cells:
        if c.font.strike:
            marks["gạch ngang"].append(c)
        if c.fill.fill_type == "solid" and (code := color(c.fill.fgColor)):
            marks[f"nền {code}"].append(c)
        if code := color(c.font.color):
            marks[f"chữ màu {code}"].append(c)
        fmt = (c.number_format or "").strip()
        if re.search(r'"[^"]*\w[^"]*"|\[\$(?!-)|%', fmt):
            marks[f"định dạng số {c.number_format!r}"].append(c)
        elif re.fullmatch(r"0[\d\s_-]*0", fmt):
            marks[f"giữ số 0 đầu {c.number_format!r}"].append(c)
        if c.hyperlink and (to := c.hyperlink.target or c.hyperlink.location) and str(c.value) != to:
            marks["liên kết"].append(c)
    out, top = [], min(rows, default=0)
    for mark, group in marks.items():
        by_row = collections.defaultdict(list)
        for c in group:
            by_row[c.row].append(c)
        body = [r for r in rows if r != top]
        if set(by_row) <= {top} and not mark.startswith("liên"):
            continue  # chỉ là màu của dòng tiêu đề
        if mark[0] in "nc" and len(body) > 5 and 2.5 * len(set(by_row) - {top}) >= len(body) and len({r % 2 for r in by_row if r != top}) == 1:
            continue  # tô xen kẽ cho dễ nhìn
        if mark == "liên kết":
            out.append("  liên kết: " + some([f"{c.coordinate} → {short(c.hyperlink.target or c.hyperlink.location, 120)}" for c in group], 8))
            continue
        whole = {r for r, cs in by_row.items() if len(cs) >= len(rows[r])}
        where, single = [f"dòng {a}" if a == b else f"dòng {a}-{b}" for a, b in spans(whole)], collections.defaultdict(list)
        for r in (r for r in by_row if r not in whole):
            for a, b in spans(c.column for c in by_row[r]):
                if a == b:
                    single[a].append(r)
                else:
                    where.append(f"{letter(a)}{r}:{letter(b)}{r}")
        for col, at in single.items():
            where += [f"{letter(col)}{a}" if a == b else f"{letter(col)}{a}:{letter(col)}{b}" for a, b in spans(at)]
        out.append(f"  {mark}: {some(where, 12)}")
    return [f"  Định dạng riêng của một số ô:", *out[:14], *([f"  ... còn {len(out) - 14} kiểu"] if len(out) > 14 else [])] if out else []


def _filter_desc(af, letter):
    if not af or not getattr(af, "filterColumn", None):
        return ""
    parts = []
    for fc in af.filterColumn[:6]:
        col_name = letter(fc.colId + 1) if isinstance(getattr(fc, "colId", None), int) else str(getattr(fc, "colId", "?"))
        vals = []
        if getattr(fc, "filters", None) and getattr(fc.filters, "filter", None):
            vals = [str(x) for x in fc.filters.filter[:6]]
            if getattr(fc.filters, "blank", False):
                vals.append("(trống)")
        elif getattr(fc, "customFilters", None) and getattr(fc.customFilters, "customFilter", None):
            vals = [f"{getattr(cf, 'operator', '') or '='}{cf.val}" for cf in fc.customFilters.customFilter[:3]]
        parts.append(f"cột {col_name}" + (f"={','.join(vals)}" if vals else ""))
    more = f", ...+{len(af.filterColumn) - 6}" if len(af.filterColumn) > 6 else ""
    return f", đang lọc {af.ref} ({'; '.join(parts)}{more})"


def _cached_formulas(path):
    """Đọc giá trị đã lưu sẵn của các ô công thức trực tiếp từ XML trong một lượt (không tải DOM openpyxl thứ 2)."""
    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    out = {}
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
                return out
            rels = {}
            for r in ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels")):
                rid, target = r.attrib.get("Id"), r.attrib.get("Target", "")
                if rid and target:
                    norm = target.lstrip("/") if target.startswith("/") else os.path.normpath("xl/" + target).replace("\\", "/")
                    rels[rid] = norm
            shared = None
            for s in ElementTree.fromstring(z.read("xl/workbook.xml")).iter(f"{ns_main}sheet"):
                title, target = s.attrib.get("name"), rels.get(s.attrib.get(ns_rel, ""))
                if not title or not target or target not in names:
                    continue
                sheet_vals = {}
                with z.open(target) as sf:
                    for _, elem in ElementTree.iterparse(sf, events=("end",)):
                        if elem.tag == f"{ns_main}c":
                            f_el = elem.find(f"{ns_main}f")
                            if f_el is not None:
                                v_el = elem.find(f"{ns_main}v")
                                if v_el is not None and v_el.text is not None:
                                    t = elem.attrib.get("t", "")
                                    val = v_el.text
                                    if t == "b":
                                        val = val == "1"
                                    elif t == "s":
                                        if shared is None and "xl/sharedStrings.xml" in names:
                                            shared = []
                                            with z.open("xl/sharedStrings.xml") as ss:
                                                for _, si in ElementTree.iterparse(ss, events=("end",)):
                                                    if si.tag == f"{ns_main}si":
                                                        shared.append("".join(tx.text or "" for tx in si.iter(f"{ns_main}t")))
                                                        si.clear()
                                        try:
                                            val = shared[int(val)] if shared is not None else val
                                        except (ValueError, IndexError):
                                            pass
                                    sheet_vals[elem.attrib.get("r", "")] = val
                            elem.clear()
                if sheet_vals:
                    out[title] = sheet_vals
    except Exception:
        return {}
    return out


def book(path):
    """Từng tờ có bản nguyên văn mọi ô và bản tóm tắt. Trả hai phương án: tờ nào vừa thì nguyên văn, và gọn nhất."""
    import openpyxl
    from openpyxl.utils import get_column_letter as letter
    size = os.path.getsize(path)
    path = path if path.lower().endswith((".xlsx", ".xlsm")) else shutil.copyfile(path, os.path.join(fresh(), "so.xlsx"))
    if size > 2_500_000:  # mở trọn vẹn thì quá lâu và tốn bộ nhớ
        out = ["Sổ lớn: CHƯA KIỂM dòng ẩn, cột ẩn, ghi chú ô, định dạng, và các dòng sau dòng 3000"]
        wb_ro = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            for ws in wb_ro.worksheets:
                top = [list(r) for r in itertools.islice(ws.iter_rows(values_only=True), 3000) if any(v is not None for v in r)]
                out += [f"sheet {ws.title!r}: khoảng {ws.max_row} dòng x {ws.max_column} cột" + (", ĐANG ẨN" if ws.sheet_state != "visible" else ""), *("  " + short(r, 500) for r in top[:5]),
                        *columns([{f"cột {letter(i)}": v for i, v in enumerate(r, 1) if v is not None} for r in top])]
        finally:
            wb_ro.close()
        return ["\n".join(out)]
    cached, sheets = None, []
    wb = openpyxl.load_workbook(path)
    try:
        for ws in wb.worksheets:
            # Chỉ xét ô có thật: sổ định dạng tới dòng cuối cùng thì duyệt theo khung sẽ không bao giờ xong.
            cells = sorted((c for c in ws._cells.values() if c.value is not None or c.comment), key=lambda c: (c.row, c.column))
            if cached is None and any(c.data_type == "f" for c in cells):
                cached = _cached_formulas(path)
            rows, notes, used_cols = {}, [], set()
            for c in cells:
                v = c.value
                if c.data_type == "f":
                    done, v = (cached or {}).get(ws.title, {}).get(c.coordinate), getattr(v, "text", None) or str(v)
                    v = f"{v} (chưa có kết quả lưu sẵn)" if done is None else f"{v} → {done}"
                if v is not None:
                    rows.setdefault(c.row, {})[c.column_letter] = v
                    used_cols.add(c.column)
                if c.comment:
                    notes.append(f"  ghi chú ô {c.coordinate}: {short(c.comment.text, 600)}")
            off = [f"{a}" if a == b else f"{a}-{b}" for a, b in spans(i for i, d in ws.row_dimensions.items() if d.hidden and i in rows)]
            off += [f"cột {letter(a)}" if a == b else f"cột {letter(a)}-{letter(b)}" for a, b in spans({i for d in ws.column_dimensions.values() if d.hidden for i in used_cols if (d.min or 0) <= i <= (d.max or i)})]
            first = list(next(iter(rows.values()), {}))
            even = first == [letter(i) for i in range(1, len(first) + 1)]
            merged = [str(m) for m in ws.merged_cells.ranges]
            head = (f"sheet {ws.title!r}: {len(rows)} dòng có dữ liệu, dòng cuối {max(rows, default=0)}, {max(map(len, rows.values()), default=0)} cột"
                    + (f", các dòng dạng mảng ứng với cột {', '.join(first)}" if first and not even else "")
                    + (f", ô gộp {some(merged, 10)}" if merged else "") + (", ĐANG ẨN" if ws.sheet_state != "visible" else "")
                    + (f", dòng hoặc cột ẩn: {some(off, 40)}" if off else "") + _filter_desc(ws.auto_filter, letter))
            lines = [f"  dòng {i}: {json.dumps(list(r.values()) if list(r) == first else r, ensure_ascii=False, default=plain)}" for i, r in rows.items()]
            extra = styled([c for c in cells if c.value is not None], rows)
            extra += [f"  ô {v.sqref} chỉ nhận {short(v.formula1, 300)}" for v in ws.data_validations.dataValidation[:8] if v.type == "list"]
            extra += notes[:30] + ([f"  ... còn {len(notes) - 30} ghi chú ô, đọc bằng openpyxl"] if len(notes) > 30 else [])
            table = list(rows.values())
            top = header([list(r.values()) for r in table[:40]])
            names = {k: f"{k} {short(str(v), 60)!r}" for k, v in table[top].items()} if top is not None else {}
            body = [{names.get(k, k): v for k, v in r.items()} for r in table[top + 1:]] if top is not None else table
            brief = [head, *(short(x, 500) for x in lines[:(top or 0) + 4]), *([f"  ...", short(lines[-1], 500)] if len(lines) > (top or 0) + 4 else []),
                     "  từng cột" + (f", tiêu đề ở dòng {list(rows)[top]}:" if top is not None else ":"), *columns(body), *extra]
            sheets.append(("\n".join([head + ". Dòng thiếu ô thì ghi kèm tên cột", *lines, *extra]), "\n".join(brief)))
    finally:
        wb.close()
    media = unpack_media(path, "xl/media/")
    tail = [f"Ảnh trong sổ, đọc bằng doc_anh: {some(media, 20)}"] if media else []
    def pick(room):
        use = {}
        for i, (whole, brief) in sorted(enumerate(sheets), key=lambda x: len(x[1][0])):
            use[i] = whole if len(whole) <= room else brief
            room -= len(use[i])
        full = all(use[i] == s[0] for i, s in enumerate(sheets))
        return ("Nguyên văn:\n" if full else "Tờ nào ghi đủ các dòng là nguyên văn, tờ còn lại là tóm tắt:\n" if any(use[i] == s[0] for i, s in enumerate(sheets)) else "") + "\n".join([*(use[i] for i in range(len(sheets))), *tail])
    return [pick(WHOLE), pick(1500)]


# ---- Word, PowerPoint, thư, cơ sở dữ liệu, gói nén ----

def unpack_media(path, prefix):
    """Ảnh nhúng trong tệp Office được tách ra đĩa để đọc bằng doc_anh."""
    with zipfile.ZipFile(path) as z:
        items = [i for i in z.infolist() if i.filename.startswith(prefix) and re.search(r"\.(?:png|jpe?g|gif|bmp|tiff?|webp)$", i.filename, re.I) and 2000 < i.file_size < 50_000_000]
        if not items:
            return []
        folder = fresh()
        return [z.extract(i, folder) for i in items[:100]]


def fresh():
    os.makedirs(TMP, exist_ok=True)
    return tempfile.mkdtemp(dir=TMP)


def _prune_tmp(max_bytes=400_000_000):
    """Dọn các thư mục tạm cũ nhất trong TMP khi tổng dung lượng vượt trần để không đầy tmpfs 4GB qua nhiều lần thử."""
    if not os.path.isdir(TMP):
        return
    entries = []
    total = 0
    for name in os.listdir(TMP):
        p = os.path.join(TMP, name)
        if not os.path.isdir(p) or name == "ho_so":
            continue
        size = 0
        try:
            st = os.stat(p)
            for root, _, files in os.walk(p):
                for fn in files:
                    try:
                        size += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            entries.append((st.st_mtime, size, p))
            total += size
        except OSError:
            continue
    for _, size, p in sorted(entries):
        if total <= max_bytes:
            break
        shutil.rmtree(p, ignore_errors=True)
        total -= size


def _cached_dir(tag, path):
    try:
        st = os.stat(path)
        key = hashlib.sha1(f"{tag}|{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]
    except OSError:
        return fresh(), False
    os.makedirs(TMP, exist_ok=True)
    place = os.path.join(TMP, f"c_{key}")
    if os.path.isdir(place) and os.listdir(place):
        return place, True
    os.makedirs(place, exist_ok=True)
    return place, False


SYMBOL = {"F0FC": "✓", "F0FB": "✗", "F0FE": "☑", "F0FD": "☒", "F0A8": "☐", "F06F": "☐", "F0B7": "•", "F0A7": "•"}


def words(path):
    """Chữ trong tệp Word: mỗi đoạn một dòng, mỗi hàng của bảng một dòng, ô cách nhau bằng |. Giữ gạch ngang, sửa đổi, bình luận, chú thích, đầu và chân trang."""
    with zipfile.ZipFile(path) as z:
        have = set(z.namelist())
        kind = lambda e: e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
        at = lambda e, name: next((v for k, v in e.attrib.items() if k.rsplit("}", 1)[-1] == name), None) if e is not None else None
        kid = lambda e, *names: next((k for x in (e if e is not None else ()) if kind(x) == names[0] for k in ([x] if len(names) == 1 else [kid(x, *names[1:])]) if k is not None), None)
        on = lambda e: e is not None and at(e, "val") not in ("0", "false", "none")
        part = lambda name: ElementTree.fromstring(z.read(name)) if name in have else None
        levels, style_raw, counters, colors, total = {}, {}, collections.Counter(), collections.defaultdict(list), [0]
        if (numbering := part("word/numbering.xml")) is not None:
            abstract = {at(a, "abstractNumId"): {at(l, "ilvl"): (at(kid(l, "numFmt"), "val"), at(kid(l, "lvlText"), "val") or "", int(at(kid(l, "start"), "val") or 1)) for l in a if kind(l) == "lvl"} for a in numbering if kind(a) == "abstractNum"}
            for n in numbering:
                if kind(n) != "num":
                    continue
                spec = dict(abstract.get(at(kid(n, "abstractNumId"), "val"), {}))
                for ov in n:
                    if kind(ov) == "lvlOverride":
                        ilvl = at(ov, "ilvl")
                        if (lvl := kid(ov, "lvl")) is not None:
                            spec[ilvl] = (at(kid(lvl, "numFmt"), "val"), at(kid(lvl, "lvlText"), "val") or "", int(at(kid(lvl, "start"), "val") or 1))
                        elif (so := at(kid(ov, "startOverride"), "val")) is not None and ilvl in spec:
                            f0, t0, _ = spec[ilvl]
                            spec[ilvl] = (f0, t0, int(so))
                levels[at(n, "numId")] = spec
        if (sheet := part("word/styles.xml")) is not None:
            style_raw = {at(s, "styleId"): (kid(s, "pPr", "numPr"), at(kid(s, "basedOn"), "val")) for s in sheet if kind(s) == "style"}

        def style_num(sid):
            seen_s = set()
            while sid and sid not in seen_s and sid in style_raw:
                seen_s.add(sid)
                npr, parent = style_raw[sid]
                if npr is not None:
                    return npr
                sid = parent
            return None

        def is_deleted_para(p):
            ppr = kid(p, "pPr")
            if ppr is not None and (rpr := kid(ppr, "rPr")) is not None and kid(rpr, "del") is not None:
                return True
            live, deleted = [], []
            def collect(e, in_del=False):
                k = kind(e)
                if k in ("pPr", "rPr", "instrText", "Fallback", "sectPr"):
                    return
                if k in ("del", "moveFrom"):
                    in_del = True
                if k in ("t", "delText"):
                    (deleted if in_del or k == "delText" else live).append(e.text or "")
                    return
                for c in e:
                    collect(c, in_del)
            collect(p)
            return bool("".join(deleted).strip()) and not bool("".join(live).strip())

        def alpha(n):
            out = ""
            while n > 0:
                n, r = divmod(n - 1, 26)
                out = chr(97 + r) + out
            return out or "a"

        def roman(n):
            out = ""
            for v, s in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
                out, n = out + s * (n // v), n % v
            return out

        def number(p):
            """Số thứ tự do Word tự đánh, như Điều 3 hay b), không nằm trong chữ của đoạn."""
            if is_deleted_para(p):
                return ""
            ppr = kid(p, "pPr")
            num = kid(ppr, "numPr")
            num = num if num is not None else style_num(at(kid(ppr, "pStyle"), "val"))
            which, level = at(kid(num, "numId"), "val"), at(kid(num, "ilvl"), "val") or "0"
            fmt, text, start = levels.get(which, {}).get(level, (None, "", 1))
            if not fmt or fmt == "none":
                return ""
            if fmt == "bullet":
                return "- "
            counters[which, level] += 1
            for deeper in range(int(level) + 1, 9):
                counters[which, str(deeper)] = 0
            def show(m):
                up = str(int(m[1]) - 1)
                form, _, begin = levels[which].get(up, (fmt, "", 1))
                n = max(1, counters[which, up]) + begin - 1
                shown = roman(n) if form in ("lowerRoman", "upperRoman") else alpha(n) if form in ("lowerLetter", "upperLetter") else str(n)
                return shown.upper() if form in ("upperRoman", "upperLetter") else shown
            return re.sub(r"%(\d)", show, text) + " "

        def inline(e):
            k = kind(e)
            if k in ("t", "delText"):
                return e.text or ""
            if k in ("tab", "br", "cr", "noBreakHyphen"):
                return {"tab": "\t", "noBreakHyphen": "-"}.get(k, "\n")
            if k in ("pPr", "rPr", "instrText", "Fallback", "sectPr"):
                return ""
            if k == "sym":
                return SYMBOL.get((at(e, "char") or "").upper(), "")
            if k in ("footnoteReference", "endnoteReference"):
                return f"[chú thích {at(e, 'id')}]"
            if k == "commentReference":
                return f"[bình luận {at(e, 'id')}]"
            if k == "txbxContent":
                return "\n[hộp chữ: " + " / ".join(t for t in lines(e) if t.strip()) + "]\n"
            text = "".join(map(inline, e))
            if k in ("del", "moveFrom", "ins", "moveTo") and text.strip():
                return f"[{'ĐÃ XÓA' if k in ('del', 'moveFrom') else 'THÊM'}: {text}]"
            if k == "r" and text.strip():
                total[0] += len(text)
                style = kid(e, "rPr")
                for name, code in (("nền", at(kid(style, "highlight"), "val")), ("nền", at(kid(style, "shd"), "fill")), ("chữ màu", at(kid(style, "color"), "val"))):
                    if code and code.lower() not in ("auto", "none", "000000", "ffffff", "white", "black"):
                        colors[f"{name} {code}"].append(text.strip())
                if on(kid(style, "vanish")):
                    text = f"[chữ ẩn: {text}]"
                if on(kid(style, "strike")) or on(kid(style, "dstrike")):
                    text = f"~~{text}~~"
            return text

        def lines(e):
            for x in e:
                if kind(x) == "p":
                    yield number(x) + inline(x).replace("~~~~", "").strip("\n")
                elif kind(x) == "tr":
                    row = []
                    for y in x:
                        yk = kind(y)
                        if yk == "tc":
                            items = [(y, None)]
                        elif yk in ("sdt", "ins", "del", "moveTo", "moveFrom"):
                            tag = "ĐÃ XÓA" if yk in ("del", "moveFrom") else "THÊM" if yk in ("ins", "moveTo") else None
                            items = [(z, tag) for z in y.iter() if kind(z) == "tc"]
                        else:
                            continue
                        for c, tag in items:
                            pr = kid(c, "tcPr")
                            up = kid(pr, "vMerge")
                            cell_txt = "↑" if up is not None and at(up, "val") != "restart" else " / ".join(t for t in lines(c) if t.strip())
                            if tag and cell_txt and cell_txt != "↑":
                                cell_txt = f"[{tag}: {cell_txt}]"
                            row.append(cell_txt)
                            row += ["←"] * (int(at(kid(pr, "gridSpan"), "val") or 1) - 1)
                    yield " | ".join(row)
                elif kind(x) not in ("Fallback", "sectPr", "tblPr", "tblGrid"):
                    yield from lines(x)

        out = list(lines(part("word/document.xml")))
        if any("←" in x.split(" | ") or "↑" in x.split(" | ") for x in out):
            out.append("(Trong bảng, ← là ô gộp với ô bên trái, ↑ là ô gộp với ô phía trên)")
        seen = set()
        for name in sorted(have):
            if m := re.fullmatch(r"word/(header|footer)\d*\.xml", name):
                text = " / ".join(t.strip() for t in lines(part(name)) if t.strip())
                if text and text not in seen:
                    seen.add(text)
                    out.append(f"[{'Đầu' if m[1] == 'header' else 'Chân'} trang: {text}]")
        for name, label in (("word/footnotes.xml", "Chú thích"), ("word/endnotes.xml", "Chú thích"), ("word/comments.xml", "Bình luận")):
            for x in part(name) if name in have else ():
                if at(x, "type") in (None, "normal") and (text := " / ".join(t.strip() for t in lines(x) if t.strip())):
                    out.append(f"[{label} {at(x, 'id')}{', ' + at(x, 'author') if at(x, 'author') else ''}: {text}]")
        for mark, texts in colors.items():
            if 4 * sum(map(len, texts)) < total[0]:  # màu của cả bài hay của tiêu đề thì không mang nghĩa riêng
                out.append(f"[{mark}: {some([short(t, 120) for t in texts], 8, ' | ')}]")
    if media := unpack_media(path, "word/media/"):
        out.append(f"[Ảnh trong tệp, đọc bằng doc_anh: {some(media, 20)}]")
    return "\n".join(x for x in out if x.strip())


def slides(path):
    with zipfile.ZipFile(path) as z:
        out = []
        order = lambda n: int(re.search(r"(\d+)\.xml$", n)[1])
        text = lambda name: [" ".join("".join(t.text or "" for t in p.iter() if t.tag.endswith("}t")).split()) for p in ElementTree.fromstring(z.read(name)).iter() if p.tag.endswith("}p")]
        for name in sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=order):
            out += [f"--- Trang chiếu {order(name)}", *filter(None, text(name))]
            rel = f"ppt/slides/_rels/{name.rsplit('/', 1)[-1]}.rels"
            for note in re.findall(r"notesSlides/notesSlide\d+\.xml", z.read(rel).decode("utf-8", "replace")) if rel in z.namelist() else []:
                out += [f"[Ghi chú người nói: {t}]" for t in text("ppt/" + note) if len(t) > 3]
    media = unpack_media(path, "ppt/media/")
    return "\n".join(out + ([f"[Ảnh trong tệp, đọc bằng doc_anh: {some(media, 20)}]"] if media else []))


def convert(path, to):
    """Định dạng cũ thì nhờ LibreOffice đổi sang định dạng mới rồi đọc như thường."""
    tool = shutil.which("soffice") or shutil.which("libreoffice")
    if not tool:
        raise ValueError("định dạng cũ, máy không có LibreOffice để đổi")
    folder = fresh()
    subprocess.run([tool, "--headless", "--norestore", f"-env:UserInstallation=file://{TMP}/ho_so", "--convert-to", to, "--outdir", folder, path], capture_output=True, timeout=max(5, min(30, left())))
    made = [os.path.join(folder, n) for n in os.listdir(folder)]
    if not made:
        raise ValueError(f"LibreOffice không đổi được sang {to}")
    return made[0]


def message(m):
    """Thư điện tử thành một bản ghi, tệp đính kèm tách ra đĩa."""
    row = {vi: str(m[en]) for vi, en in (("ngày", "Date"), ("từ", "From"), ("tới", "To"), ("cc", "Cc"), ("tiêu đề", "Subject"), ("trả lời thư", "In-Reply-To")) if m[en]}
    texts, folder, files = {"plain": [], "html": []}, "", []
    for p in m.walk():
        if p.is_multipart():
            continue
        name = p.get_filename()
        if not name and p.get_content_type() in ("text/plain", "text/html"):
            try:
                texts[p.get_content_subtype()].append(p.get_content())
            except (LookupError, UnicodeError):
                texts[p.get_content_subtype()].append(decode(p.get_payload(decode=True) or b"")[0])
        elif data := p.get_payload(decode=True):
            folder = folder or fresh()
            files.append(os.path.join(folder, re.sub(r"[/\0]", "_", name or f"phan_{len(files) + 1}.{p.get_content_subtype()}")))
            with open(files[-1], "wb") as f:
                f.write(data)
    row["nội dung"] = "\n".join(texts["plain"]).strip() or html_text("\n".join(texts["html"]))
    return row | ({"đính kèm": files} if files else {})


def letters(rows, room=1500):
    return "\n".join(f"--- Thư {i}/{len(rows)}\n" + "\n".join(f"{k}: {both_ends(v, room) if isinstance(v, str) else ', '.join(v)}" for k, v in r.items()) for i, r in enumerate(rows, 1))


def database(path):
    """SQLite: câu lệnh tạo, số dòng, từng cột và vài dòng mẫu của mỗi bảng. Mở chỉ đọc (zero-copy) hoặc chép bản nhỏ có WAL."""
    has_wal = os.path.exists(path + "-wal") and os.path.getsize(path + "-wal") > 0
    wal_warn = ""
    if has_wal and os.path.getsize(path) < 200_000_000 and os.path.getsize(path + "-wal") < 200_000_000:
        place, cached = _cached_dir("db", path)
        if not cached:
            for end in ("", "-wal", "-shm"):
                if os.path.exists(path + end):
                    shutil.copyfile(path + end, os.path.join(place, "db" + end))
        db = sqlite3.connect(os.path.join(place, "db"))
    else:
        if has_wal:
            wal_warn = "Lưu ý: CSDL lớn có tệp -wal chưa chép kèm, dữ liệu mở chỉ đọc (immutable=1) có thể chưa gồm giao dịch mới nhất."
        encoded = urllib.parse.quote(os.path.abspath(path))
        try:
            db = sqlite3.connect(f"file:{encoded}?mode=ro&immutable=1", uri=True)
        except sqlite3.Error:
            db = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True)
    out = [wal_warn] if wal_warn else []
    try:
        db.text_factory = lambda b: b.decode("utf-8", "replace")
        for name, kind, sql in db.execute("select name, type, sql from sqlite_master where type in ('table', 'view') and name not like 'sqlite_%' order by type, rowid").fetchall():
            quoted = '"' + name.replace('"', '""') + '"'
            try:
                n = db.execute(f"select count(*) from {quoted}").fetchone()[0]
                got = db.execute(f"select * from {quoted} limit 3000")
                rows = [dict(zip([c[0] for c in got.description], r)) for r in got]
            except sqlite3.Error as e:
                out.append(f"{kind} {name}: lỗi {e}")
                continue
            out += [f"{'bảng' if kind == 'table' else 'view'} {name}: {n} dòng" + (", dưới đây xét 3000 dòng đầu" if n > 3000 else ""), "  " + " ".join((sql or "").split())[:900], *columns(rows), *(f"  dòng {i}: {short(r, 500)}" for i, r in enumerate(rows[:2], 1))]
    finally:
        db.close()
    return "\n".join(out) or "không có bảng nào"


def _safe_rel(base, name):
    if not name or name.startswith("/") or ".." in name.replace("\\", "/").split("/"):
        return False
    dest = os.path.realpath(os.path.join(base, name))
    root = os.path.realpath(base)
    return dest == root or dest.startswith(root + os.sep)


def unpack(path, how, depth=0):
    """Gói nén: giải nén an toàn ra đĩa rồi mô tả như một thư mục (giới hạn độ sâu lồng và tổng dung lượng)."""
    place, cached = _cached_dir(how, path)
    if cached:
        return f"Gói nén, đã giải nén vào {place}, " + folder(place, depth + 1)
    if how == "zip":
        with zipfile.ZipFile(path) as z:
            items = z.infolist()
            if any(i.flag_bits & 1 for i in items):
                return "Gói zip có mật khẩu, trong gói: " + some([f"{i.filename} ({i.file_size} byte)" for i in items], 60)
            if sum(i.file_size for i in items) > 500_000_000 or len(items) > 3000:
                return f"Gói lớn, chưa giải nén, {len(items)} mục: " + some([f"{i.filename} ({i.file_size})" for i in items], 80)
            for i in items:
                if not i.flag_bits & 0x800:  # zip cũ ghi tên tiếng Việt không khai báo mã hóa
                    try:
                        i.filename = i.filename.encode("cp437").decode("utf-8")
                    except UnicodeError:
                        pass
                if not _safe_rel(place, i.filename):
                    continue
                z.extract(i, place)
    else:
        has_filter = "filter" in inspect.signature(tarfile.TarFile.extractall).parameters
        selected, total_size, skipped = [], 0, 0
        with tarfile.open(path) as t:
            for m in t:
                if not m.isfile():
                    continue
                if m.size >= 200_000_000 or not _safe_rel(place, m.name) or len(selected) >= 3000 or total_size + m.size > 500_000_000:
                    skipped += 1
                    continue
                selected.append(m)
                total_size += m.size
            if has_filter:
                t.extractall(place, members=selected, filter="data")
            else:
                t.extractall(place, members=selected)
        note = f" (bỏ qua {skipped} mục quá lớn/không an toàn)" if skipped else ""
        return f"Gói nén, đã giải nén vào {place}{note}, " + folder(place, depth + 1)
    return f"Gói nén, đã giải nén vào {place}, " + folder(place, depth + 1)


def listed(names, most):
    out = []
    for n in names[:most]:
        try:
            out.append(f"{os.path.getsize(n)} {n}")
        except OSError:
            out.append(f"? {n}")
    return out + ([f"... còn {len(names) - most} tệp"] if len(names) > most else [])


def tree(e):
    """XML thành dict: thuộc tính, thẻ con, chữ."""
    kids = collections.defaultdict(list)
    for c in e:
        kids[c.tag.rsplit("}", 1)[-1] if isinstance(c.tag, str) else "#"].append(tree(c))
    out = {**{k.rsplit("}", 1)[-1]: v for k, v in e.attrib.items()}, **{k: v[0] if len(v) == 1 else v for k, v in kids.items()}}
    text = (e.text or "").strip()
    return {**out, "#": text} if out and text else out or text


# ---- từng tệp ----

SIGNS = ((b"%PDF", "pdf"), (b"SQLite format 3\0", "sqlite"), (b"\xd0\xcf\x11\xe0", "ole"), (b"\x1f\x8b", "gz"), (b"BZh", "tar"), (b"\xfd7zXZ\0", "tar"), (b"{\\rtf", "rtf"), (b"\x89PNG", "ảnh"), (b"\xff\xd8\xff", "ảnh"),
         (b"GIF8", "ảnh"), (b"II*\0", "ảnh"), (b"MM\0*", "ảnh"), (b"Rar!", "gói rar"), (b"7z\xbc\xaf", "gói 7z"), (b"PAR1", "parquet"))


def sort_of(path):
    """Loại tệp theo byte đầu. Đuôi tệp chỉ dùng khi nội dung là chữ, vì đuôi hay sai."""
    with open(path, "rb") as f:
        head = f.read(8192)
    ext = os.path.splitext(path)[1][1:].lower()
    if not head:
        return "rỗng"
    if head.startswith(b"PK\3\4"):
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
        return next((k for part, k in (("xl/workbook.xml", "xlsx"), ("word/document.xml", "docx"), ("ppt/presentation.xml", "pptx"), ("content.xml", "odf")) if part in names), "zip")
    for sign, k in SIGNS:
        if head.startswith(sign):
            return k
    if head[257:262] == b"ustar":
        return "tar"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" or head[:2] == b"BM" and head[14:18] in (b"\x28\0\0\0", b"\x6c\0\0\0", b"\x7c\0\0\0"):
        return "ảnh"
    if head[:2] not in (b"\xff\xfe", b"\xfe\xff") and not wide(head) and sum(c < 9 or 13 < c < 32 and c != 27 for c in head) * 50 > len(head):
        return "nhị phân"
    text = head.decode("utf-8", "replace").lstrip("\ufeff").lstrip()
    if ext in ("csv", "tsv", "json", "jsonl", "ndjson", "md", "txt", "log", "yaml", "yml", "ini", "sql", "py", "toml") and not text.startswith(("<!DOCTYPE html", "<html")):
        return ext
    if re.match(r"(?i)<!doctype html|<html", text):
        return "html"
    if text.startswith("<?xml") or ext == "xml":
        return "xml"
    if re.match(r"From \S+.*\d{4}\r?\n", text) or ext == "mbox":
        return "mbox"
    if re.match(r"(?:[A-Za-z][\w-]*: .*\r?\n(?:[ \t].*\r?\n)*)+", text) and re.search(r"(?m)^(?:From|Subject|Message-ID): ", text) or ext == "eml":
        return "eml"
    if not ext and text[:1] in "[{":
        return "json"
    return ext or "txt"


def record(path):
    """Tệp nhỏ là một bản ghi: một thư, một phiếu JSON, một hóa đơn XML."""
    how = sort_of(path)
    if how == "eml":
        with open(path, "rb") as f:
            return message(email.message_from_binary_file(f, policy=policy.default))
    got = json.loads(load(path)[0]) if how == "json" else tree(ElementTree.parse(path).getroot()) if how == "xml" else {"chữ": load(path)[0].strip()} if how in ("txt", "md") else None
    return got if isinstance(got, dict) else None


def sample(path, room, depth=0):
    try:
        return both_ends(variants(path, depth + 1)[-1], room)
    except TimeoutError:
        raise
    except Exception as e:
        return f"không mô tả được: {type(e).__name__}: {short(str(e), 200)}"


def folder(path, depth=0):
    """Thư mục: danh sách tệp. Nhiều tệp cùng loại, mỗi tệp một bản ghi, thì gộp lại mô tả như một bảng."""
    names = walk(path)
    kinds = collections.defaultdict(list)
    for n in names:
        kinds[os.path.splitext(n)[1].lower()].append(n)
    out = [f"{len(names)} tệp" + (": " + ", ".join(f"{len(v)} {k or 'không đuôi'}" for k, v in kinds.items()) if len(kinds) > 1 else ""), *listed(names, 60 if len(names) <= 80 else 15)]
    few = len(names) <= 8  # ít tệp thì xem từng tệp
    for ext, group in ((e, [n]) for e, g in kinds.items() for n in g) if few else sorted(kinds.items(), key=lambda x: -len(x[1]))[:4]:
        if left() < 8:
            break
        if sort_of(group[0]) in ("pdf", "ảnh"):
            continue  # đọc ở phần tài liệu
        rows = []
        for n in group[:3000] if len(group) > 3 and max(map(os.path.getsize, group[:3000])) < 2_000_000 else []:
            try:
                rows += [{"(tệp)": os.path.relpath(n, path)} | r] if (r := record(n)) else []
            except TimeoutError:
                raise
            except Exception:
                pass
            if left() < 6:
                break
        if len(rows) * 2 > len(group):
            out += describe(f"gộp {len(rows)}/{len(group)} tệp {ext or 'không đuôi'}, mỗi tệp một bản ghi", rows)
        else:
            out.append(f"#### {'' if few else 'Mẫu '}{group[0]}\n{sample(group[0], 3000 if few else 2000, depth)}")
    return "\n".join(out)


def variants(path, depth=0):
    """Các cách trình bày một tệp, từ đầy đủ nhất tới gọn nhất. Chỗ còn nhiều thì dùng cách đầu."""
    if os.path.isdir(path):
        return [folder(path, depth)]
    if SECRET.search(os.path.basename(path)):
        return ["Trông như phiên đăng nhập hoặc khóa nên không in nội dung."]
    how, size = sort_of(path), os.path.getsize(path)
    if how == "rỗng":
        return ["Tệp rỗng."]
    if how == "ole":
        with open(path, "rb") as f:
            raw = f.read(20_000_000)
        name = lambda s: s.encode("utf-16-le") in raw
        if name("__substg1.0_"):
            return ["Thư Outlook .msg, chữ nhặt được: " + both_ends("\n".join(x.decode("utf-16-le", "ignore") for x in re.findall(rb"(?:[\x20-\x7e\xa0-\xff\t\r\n][\0\1\x1e]){12,}", raw)), 6000)]
        how, path = ("xlsx" if name("Workbook") or name("Book") else "pptx" if name("PowerPoint Document") else "docx"), path
        path = convert(path, how)
    elif how in ("odf", "rtf"):
        how = {"ods": "xlsx", "odp": "pptx"}.get(os.path.splitext(path)[1][1:].lower(), "docx")
        path = convert(path, how)
    if how == "xlsx":
        return book(path)
    if how in ("docx", "pptx"):
        return ["Chữ trong tệp:\n" + (words if how == "docx" else slides)(path)]
    if how in ("pdf", "ảnh"):
        return [f"Là {'PDF' if how == 'pdf' else 'ảnh'}. Nội dung không có trong phần tài liệu ở trên thì đọc bằng doc_anh."]
    if how == "sqlite":
        return [database(path)]
    if how == "zip" or how == "tar" or how == "gz" and tarfile.is_tarfile(path):
        if depth >= 2:
            return [f"Gói nén lồng quá sâu (cấp {depth}), chưa tự giải nén tiếp: {os.path.basename(path)}"]
        if how == "tar" and not tarfile.is_tarfile(path):
            return ["Tệp nén bz2 hoặc xz, giải nén bằng Python rồi đọc."]
        return [unpack(path, "zip" if how == "zip" else "tar", depth)]
    if how == "gz":
        if depth >= 2:
            return [f"Gói nén lồng quá sâu (cấp {depth}), chưa tự giải nén tiếp: {os.path.basename(path)}"]
        inner = os.path.join(fresh(), os.path.basename(path).removesuffix(".gz"))
        with gzip.open(path) as src, open(inner, "wb") as dst:
            while (part := src.read(1 << 22)) and dst.tell() < 2_000_000_000 and left() > 5:
                dst.write(part)
        return [f"Nội dung sau khi giải nén, ghi ở {inner}:\n{v}" for v in variants(inner, depth + 1)]
    if how in ("nhị phân", "parquet", "gói rar", "gói 7z"):
        with open(path, "rb") as f:
            return [f"Tệp {how}, không đọc được dạng chữ. 16 byte đầu: {f.read(16)!r}"]
    if how == "mbox":
        with open(path, "rb") as f:
            rows = [message(m) for m in mailbox.mbox(path, lambda f: email.message_from_binary_file(f, policy=policy.default), create=False)]
        return [letters(rows)] if len(rows) <= 12 else ["\n".join(describe("thư", rows))]
    if how == "eml":
        return [letters([record(path)], 12_000)]
    text, note, tail, big = load(path)
    if how == "html":
        return [f"Chữ trong trang{', ' + note if note else ''}:\n" + both_ends(html_text(text), 30_000)]
    label = f"Nguyên văn{' (' + note + ')' if note else ''}:\n"
    whole = [label + text] if len(text) <= WHOLE and not tail else []
    try:
        if how in ("csv", "tsv"):
            if len(text) <= 6000 and not tail:
                return [label + text]
            return [table(text, note, tail, big)]
        if how in ("json", "jsonl", "ndjson", "xml") and not (whole and len(text) <= 1500):
            if big and how in ("json", "xml"):
                return [f"Tệp {how.upper()} lớn (>30MB). {big}\n" + both_ends(text, 20_000, tail)]
            bad = 0
            if how == "xml":
                data = tree(ElementTree.fromstring(text.encode()))
            elif how == "json":
                data = json.loads(text)
            else:
                data = []
                for x in text.splitlines():
                    try:
                        data += [json.loads(x)] if x.strip() else []
                    except ValueError:
                        bad += 1
                if not data:
                    raise ValueError("không có dòng JSON nào")
            top = [x for x in (note, big, f"{bad} dòng không phải JSON" if bad else "") if x]
            desc = "\n".join([*top, *describe("dữ liệu", data), *([f"cuối tệp: {short(tail[-600:], 600)}"] if tail else [])])
            desc = both_ends(desc, 20_000)
            if not whole and not tail and len(text) < min(25_000, 2 * len(desc)):  # mô tả không ngắn hơn bao nhiêu mà mất chi tiết thì đưa luôn bản gốc
                whole = [label + text]
            return whole + [desc]
    except (ValueError, ElementTree.ParseError, csv.Error) as e:
        label = f"KHÔNG ĐÚNG ĐỊNH DẠNG {how} ({short(str(e), 160)}). " + label
    if re.fullmatch(r"\.env.*|.*\.(?:env|ini|conf|cfg|ya?ml|toml|properties)", os.path.basename(path)):
        text = re.sub(r"(?im)^(\s*[\w.-]*(?:token|passw|secret|api_?key)[\w.-]*\s*[=:]\s*)[^\s#]{8,}", r"\1[ẩn, đọc từ tệp khi cần]", text)
    if len(text) > WHOLE and (brief := patterns(text)):
        return [(f"({note}) " if note else "") + (big + "\n" if big else "") + brief + ("\nCuối tệp:\n" + "\n".join(tail.strip().split("\n")[-6:]) if tail else "")]
    return [label + (big + "\n" if big else "") + both_ends(text, 40_000 if how in ("md", "txt") else 20_000, tail)]


def listing(root):
    """Mọi tệp gốc của đề kèm mã băm, để thấy ngay tệp nào trùng nội dung."""
    names = walk(root)
    if not names:
        return ""
    same = collections.defaultdict(list)
    sizes = {}
    for n in names:
        try:
            sizes[n] = os.path.getsize(n)
        except OSError:
            continue
    if sum(sizes.values()) < 300_000_000:
        for n in sizes:
            if left() < 3:
                break
            try:
                h = hashlib.sha256()
                with open(n, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                same[h.hexdigest()].append(n)
            except OSError:
                continue
    twins = [g for g in same.values() if len(g) > 1 and sizes.get(g[0], 0)]
    return "\n".join([f"### Tệp gốc trong {root}: {len(names)} tệp (số byte, đường dẫn)", *listed(names, 120),
                      *([f"Giống nhau từng byte: {some(g, 6, ' = ')}" for g in twins[:40]] or ["Không có hai tệp nào giống nhau từng byte."])])


def alarm(*_):
    raise TimeoutError("quá giờ")


def main():
    _prune_tmp()
    room = job["tran"]
    signal.signal(signal.SIGALRM, alarm)
    papers, lost = [], []
    for path in job["tai_lieu"]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                papers.append((path, f.read()))
        except OSError as e:
            lost.append(f"### {path}: không đọc được ({e})")
    files, late = [], []
    for d in job["du_lieu"]:
        path = d["tep"]
        if not os.path.exists(path):
            lost.append(f"### {path}: KHÔNG CÓ TỆP NÀY")
            continue
        if left() < 3:
            late.append(path)
            continue
        signal.setitimer(signal.ITIMER_REAL, min(20, left()))
        try:
            ways = variants(path)
        except Exception as e:
            ways = [f"không mô tả được: {type(e).__name__}: {short(str(e), 300)}"]
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        head = f"### {'Thư mục' if os.path.isdir(path) else 'Tệp'} {path}" + ("" if os.path.isdir(path) else f" ({os.path.getsize(path)} byte)") + f". {d['mo_ta']}\n"
        files.append((head, [w for w in ways if w.strip()] or ["Không có chữ nào."]))
    if late:
        lost.append(f"### CHƯA GOM vì hết giờ, đọc bằng xem: {', '.join(late)}")
    top = "\n".join([*lost, *([x] if job["goc"] and (x := listing(job["goc"])) else [])])[:max(0, room - 1)]
    room -= len(top) + 1 if top else 0

    def share(texts, space):
        """Chia chỗ: bản ngắn được đủ trước, phần còn lại chia đều cho các bản dài."""
        rooms = [0] * len(texts)
        ordered = sorted(enumerate(texts), key=lambda x: len(x[1]))
        total = len(ordered)
        for pos, (i, t) in enumerate(ordered):
            rem = total - pos
            rooms[i] = min(len(t), max(0, space) // rem)
            space -= rooms[i]
        return rooms

    # Tài liệu là quy định nên được chỗ trước, chỉ chừa phần các tệp thật sự cần.
    need = sum(len(h) + len(w[-1]) + 1 for h, w in files)
    # Không nói rõ thì phiên quyết hay thử rút chữ lại từ bản quét gốc, mất một hai phút mà ra rỗng.
    title = lambda path: f"### Tài liệu {path} (nguyên văn, chương trình cần thì đọc chính tệp chữ này: trang ghi 'ảnh' là bản quét, rút chữ từ tệp gốc chỉ ra rỗng)\n"
    spare = room - min(need, job["tran"] // 3) - sum(len(title(p)) + 1 for p, _ in papers)
    for (path, text), n in zip(papers, share([t for _, t in papers], spare)):
        head = title(path)
        if len(text) > n:
            note = f"\n[... còn {len(text) - n} ký tự, đọc tiếp bằng xem ...]"
            text = text[:max(0, n - len(note))] + note
        room -= emit(head + text, room)
    if top:  # đã chừa chỗ cho top ở trên, không trừ room lần nữa
        emit(top, len(top) + 1)

    # Tệp: trước hết bản gọn cho mọi tệp, còn chỗ thì nâng lên bản đầy đủ, tệp ngắn trước.
    use = [w[-1] for _, w in files]
    spent = sum(len(h) + len(u) + 1 for (h, _), u in zip(files, use))
    for i in sorted(range(len(files)), key=lambda i: len(files[i][1][0])):
        gain = len(files[i][1][0]) - len(use[i])
        if spent + gain <= room:
            use[i], spent = files[i][1][0], spent + gain
    space = room - sum(len(h) + 1 for h, _ in files)
    rooms = share(use, space) if space > 0 else [0] * len(files)
    dropped = [h.split("\n")[0][4:] for (h, _), n, u in zip(files, rooms, use) if n < min(len(u), 80)]
    room -= 200 if dropped else 0
    for (head, _), text, n in zip(files, use, rooms):
        if n >= min(len(text), 80):
            text = text if len(text) <= n else both_ends(text, n) if text.startswith(("Nguyên văn", "Chữ trong", "KHÔNG ĐÚNG")) else text[:max(0, n - 45)] + "\n[... cắt bớt, đọc tiếp bằng xem ...]"
            room -= emit(head + text, room)
    if dropped:
        emit(f"### HẾT CHỖ, CHƯA GOM {len(dropped)} tệp, đọc bằng xem: {', '.join(dropped)}", room + 200)


def emit(text, room):
    text = (text + "\n")[:max(0, room)]
    print(text, end="", flush=True)
    return len(text)


job = json.load(open(sys.argv[1], encoding="utf-8"))
LIMIT = job.get("han", LIMIT)
main()
'''


async def gather(box: Box, documents: list[str], files: list[dict[str, Any]], budget: int, root: str = "", limit: float = 40) -> str:
    """root: thư mục gốc của đề, có thì kèm danh sách mọi tệp và các tệp trùng nội dung. limit: số giây được đọc, hết giờ thì phần còn lại chỉ nêu tên."""
    if budget <= 0:
        return ""
    script, job = (f"{storage.OUT_DIR}/gom.{ext}" for ext in ("py", "json"))
    data = json.dumps({"tai_lieu": documents, "du_lieu": files, "tran": budget, "goc": root, "han": limit}, ensure_ascii=False)
    for path, content in ((script, _GATHER), (job, data)):
        written = await box.write(path, content)
        if not written.ok:
            return written.output[:budget]
    done = await box.run(shlex.join(["python3", script, job]), int(limit) + 20, 4 * budget)
    text = done.output if done.ok else f"{done.output}\n(Không gom được hết dữ liệu, đọc tệp bằng xem.)"
    return text[:budget]
