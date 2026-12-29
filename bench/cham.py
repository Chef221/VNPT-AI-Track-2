"""Chấm một lô đã chạy so với đáp án tham khảo: tệp kết quả, việc gửi web, thao tác màn hình.

uv run --with openpyxl python bench/cham.py <lô> <đáp án> [--so <lô cũ>] [--them <lô khác> ...]
    [--kin <biểu thức họ đề giữ kín, chỉ in số đếm>] [--json <tệp>]
Kết quả mỗi đề: DUNG, SAI, hoặc CHUA_RO khi nhật ký không đủ để kết luận. Không gọi model.
"""
import argparse, csv, json, re, unicodedata
from collections import Counter
from importlib.util import find_spec
from itertools import islice, zip_longest
from pathlib import Path, PureWindowsPath
from reprlib import repr as short
from urllib.parse import unquote

CAM = {"db_diff.jsonl", "action_log.jsonl"}
ABSENT = object()

def doc(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def nhat_ky(path):
    try:
        return doc(path) or {}
    except (OSError, ValueError):
        return {}

def tep(root):
    return {p.relative_to(root): p for p in root.rglob("*")
            if p.name.lower() not in CAM and not p.is_symlink() and p.is_file()}

def noi_dung(path):
    ext = path.suffix.lower()
    if ext == ".json":
        return doc(path)
    if ext == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f, strict=True))
    if ext == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            return {s.title: {c.coordinate: c.value for row in s for c in row
                              if c.value is not None} for s in book.worksheets}
        finally:
            book.close()
    return [line.rstrip() for line in path.read_bytes().splitlines()]

def bo_thu_tu(x):
    if isinstance(x, dict):
        return dict, frozenset((k, bo_thu_tu(v)) for k, v in x.items())
    if isinstance(x, list):
        return list, frozenset(Counter(map(bo_thu_tu, x)).items())
    return isinstance(x, bool), x

def chenh(a, b, where, notes):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in dict.fromkeys([*a, *b]):
            yield from chenh(a.get(k, ABSENT), b.get(k, ABSENT), f"{where}.{k}", notes)
    elif isinstance(a, list) and isinstance(b, list):
        if notes is not None and a != b and bo_thu_tu(a) == bo_thu_tu(b):
            notes.append(f"{where} chỉ khác thứ tự")
            return
        for i, (x, y) in enumerate(zip_longest(a, b, fillvalue=ABSENT)):
            yield from chenh(x, y, f"{where}[{i}]", notes)
    elif a is ABSENT or b is ABSENT:
        yield where + (" thừa" if a is ABSENT else " thiếu")
    elif a != b or isinstance(a, bool) != isinstance(b, bool):
        yield f"{where} {short(a)} ≠ {short(b)}"

def so_tep(ref, app):
    expected, actual = tep(ref / "expected_output"), tep(app / "output")
    form = Path("form_answers.json")
    review = form in expected or (ref / form).is_file()
    if review:
        expected.pop(form, None)
        actual.pop(form, None)
    notes = [f"thừa {p}" for p in sorted(actual.keys() - expected.keys())]
    for p, path in tep(app).items():
        if p in expected and p.parts[0] != "output":
            actual.setdefault(p, path)
    missing = [f"thiếu {p}" for p in sorted(expected.keys() - actual.keys())]
    changes = []
    for p in sorted(expected.keys() & actual.keys()):
        try:
            diff = chenh(noi_dung(expected[p]), noi_dung(actual[p]), str(p),
                         notes if p.suffix.lower() == ".json" else None)
            changes.extend(islice(diff, 3 - len(changes)))
        except ImportError:
            raise
        except Exception as err:
            changes.append(f"{p} lỗi đọc {type(err).__name__}")
        if len(changes) == 3:
            break
    return missing + changes, notes, review, bool(expected)


KE_HOACH = re.compile(r"^- (.+?): (?:hợp lệ|sẵn sàng).*?(?:POST|PUT|PATCH|DELETE|GET) (\S+) *(.*)", re.M)
DA_GUI = re.compile(r"^- (.+?): DA_GUI\b", re.M)
TRANG_THAI = dict(approve=r"dd|(?<!khong )(?<!chua )(?<!cho )(?:da )?duyet|approved?",
                  reject=r"tc|(?:da )?tu[ _-]choi|khong duyet|rejected|reject",
                  close=r"do|(?:da )?dong|closed?", nhap=r"np|nhap(?: kho)?")

def chuan(x):
    s = re.sub(r"(?<=\d)[ \t]*(?:đ|vnd|đồng)\b", "", str(x).lower())
    s = unicodedata.normalize("NFD", s.replace("đ", "d"))
    s = re.sub(r"[\u0300-\u036f]", "", s)
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    return re.sub(r"(?<!\d)\d{1,3}(?:\.\d{3})+(?!\d)", lambda m: m[0].replace(".", ""), s)

def co(v, s, truong=""):
    if v is None or re.fullmatch(r"<.*>", str(v)):
        return True
    if isinstance(v, list):
        return any(co(x, s, truong) for x in v)
    x = chuan(v).strip()
    if truong in ("status", "kind"):
        for mau in TRANG_THAI.values():
            if re.fullmatch(mau, x):
                return bool(re.search(r"\b(?:" + mau + r")\b", s))
    if re.fullmatch(r"-?\d+(?:\.\d+)?", x):
        return bool(re.search(r"(?<!\d[,.])(?<![\w-])" + re.escape(x) + r"(?![\w-]|[,.]\d)", s))
    return bool(x and re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", s))

def du_lieu(url, than):
    try:
        v, _ = json.JSONDecoder().raw_decode(than)
        than, cat = json.dumps(v, ensure_ascii=False), False
    except ValueError:  # Nhật ký có thể cắt giữa chuỗi JSON.
        # Giữ các trường đã đọc trọn, tách từng dòng hàng ngay cả khi mảng chưa đóng.
        cat = than.startswith(("{", "["))
        def doc_doan(x):
            return {k: json.loads(y) for k, y in re.findall(r'"([^"]+)"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?)', x)}
        dau, *dong = than[1:].split("{")
        v = dict(doc_doan(dau), items=[doc_doan(x) for x in dong])
    s = re.sub(r'\\(u[0-9a-fA-F]{4}|[nrt"\\/])', lambda m: json.loads('"' + m[0] + '"'), than)
    s = re.sub(r'("[\w]+?)_(?=[^"]+"\s*:)', r"\1 ", s)
    return chuan(re.sub(r"^https?://[^/]+", "", unquote(url)) + "\n" + s), v if isinstance(v, dict) else {}, cat

def web(steps):
    cho, gui, cu, mo, lai = {}, [], [], False, 0
    co_chot = any(c["function_name"] == "chot" for s in steps for c in s.get("tool_calls") or [])
    for s in steps:
        calls = s.get("tool_calls") or []
        for c in calls:
            if c["function_name"] in ("chay", "quyet") and re.search(
                    r"""\bgui_lai['"]?\s*[:=]\s*['"]\s*[^'"\s]""", str(c.get("arguments")).replace("\\", "")):
                lai = len(gui)
        ds = [r.get("content") for r in (s.get("observation") or {}).get("results") or []]
        ds += [s.get("message")] if s.get("source") == "user" else []
        for x in ds:
            khoi = re.split(r"(?m)^Đã gửi \d+/\d+ việc:", str(x))
            if co_chot and (s.get("source") == "user" or any(c["function_name"] == "quyet" for c in calls)):
                khoi = khoi[:1]  # quyet và tin nhắc in lại kết quả chot.
            # Chốt nhiều chặng nối các khối cũ vào đầu kết quả.
            moi = [DA_GUI.findall(k) for k in khoi[1:]]
            bo = len(cu) if len(moi) > len(cu) and moi[:len(cu)] == cu else 0
            cu = moi or cu
            for i, k in enumerate(khoi):
                if 0 < i <= bo:
                    continue
                mo |= bool(i and "KHONG_RO" in k)
                for ma in DA_GUI.findall(k) if i else []:
                    mo |= ma not in cho
                    if cho.get(ma):
                        gui.append((*du_lieu(*cho[ma]), lai))
                    cho[ma] = None
                cho.update({ma: (url, than) for ma, url, than in KE_HOACH.findall(k)})
    return gui, mo

def truong(a):
    d = {k: v for nhom in ("key", "set", "row", "where", "fields") for k, v in a.get(nhom, {}).items()}
    d.update((k, a[k]) for k in ("voucher", "order", "reason_code") if k in a)
    if a["op"] in ("approve", "reject", "close"):
        d["status"] = a["op"]
    return d if d or a.get("items") else {"table": a.get("table", "")}

# 1 khớp, 0 bị cắt, -1 sai. Một trường sai quyết định cả bản gửi.
def so_truong(d, s, data, cat=False):
    ket = 1
    for k, v in d.items():
        body = k in ("body", "body_line", "body_lines", "body_contains")
        k, dong = ("body", v if isinstance(v, list) else str(v).splitlines()) if body else (k, [v])
        for x in dong:
            if not (body and x == "") and not co(x, chuan(data[k]) if k in data else s, k):
                mau = re.sub(r"\d+", lambda _: r"\d+", re.escape(chuan(x)))
                if not cat or k in data or body and set(re.findall(mau, s)) - set(map(chuan, dong)):
                    return -1
                ket = 0
    return ket

# Trả thêm True khi mã hàng nằm riêng một ô: ô riêng đáng tin hơn chữ tự do như ghi chú đơn hàng.
def so_hang(h, s, data, cat, kho):
    sku, qty = h["sku"], h["qty"]
    rows = [r for v in data.values() if isinstance(v, list) for r in v if isinstance(r, dict)]
    diem = []
    for row in [data, *rows]:
        price = {k: h["price"] for k in ("price", "gia") if k in row and "price" in h}
        for k, v in (row["items"] if isinstance(row.get("items"), dict) else row).items():
            if co(sku, chuan(k).replace("_", " ")) and (not kho or "/" not in k or co(kho, chuan(k))):
                return so_truong({k: qty, **price}, s, {**row, k: v}), True
        text = chuan([v for v in row.values() if not isinstance(v, (dict, list))]) if row is not data or rows or kho else s
        if co(sku, text):
            k = next((k for k in ("qty", "quantity", "so_luong", "soLuong") if k in row), "qty")
            o = any(chuan(x).strip() == chuan(sku) for v in row.values() for x in (v if isinstance(v, list) else [v]))
            diem.append((so_truong({k: qty, **price}, text, row, cat), o))
    return max(diem, default=(0 if cat else -1, False))

def la_thu(s):
    return bool(re.search(r'"[^"\s@]+@[^"\s@]+"', s) and re.search(r'"[^"]*\s[^"]{40,}', s))

def khop(a, vet, sai, mo, ten):
    d, hang = truong(a), a.get("items", [])
    hang = hang if (tach := isinstance(hang, list)) else [dict(sku=k, qty=v) for k, v in hang.items()]
    them = {**a.get("unchanged", {}), "total": a.get("total"), "kind": d.pop("kind", None)}
    diem, dong = [], [[] for h in hang]
    alias = {"status": (f'TT[{d.get("id")}]', "tt"), "price": ("gia",),
             "kind": ("loai", "type", "loai_phieu", "loaiPhieu", "slipType", "slip_type")}
    for i, (s, data, cat, _) in enumerate(vet):
        if a.get("table") != "outbox" and la_thu(s):  # thư hay nhắc lại mã và quyết định của việc khác
            diem.append(-1)
            continue
        data = {**{k: data[x] for k, keys in alias.items() for x in reversed(keys) if x in data}, **data}
        muc = so_truong({**d, **{k: v for k, v in them.items() if k in data}}, s, data, cat)
        ds = [so_hang(h, s, data, cat, d.get("warehouse_id")) for h in hang]
        diem.append(muc if tach else min([muc, *(x for x, _ in ds)]))
        # Dòng hàng có thể gửi riêng, nhưng không lấy hàng trong đơn của khách khác.
        if tach and (muc >= 0 or not d.keys() & data.keys()):
            for j, (x, o) in enumerate(ds):
                dong[j].append((x, i, o))
    rieng = any(o for r in dong for _, _, o in r)
    dong = [[(x, i) for x, i, o in r if o or not rieng] for r in dong]
    ids = [i for i, x in enumerate(diem) if x == 1]
    if a["op"] == "insert" and len(ids) > 1:
        lai = all(vet[y][3] > x for x, y in zip(ids, ids[1:]))
        (mo if lai else sai).append(("gửi lại có khai lý do " if lai else "gửi trùng ") + ten)
    for r in dong if len(ids) == 1 else []:
        y = [i for x, i in r if x == 1]
        if any(vet[i][0] == vet[k][0] and vet[k][3] <= i for i, k in zip(y, y[1:])):
            sai.append("gửi trùng dòng hàng " + ten)
            break
    ket = min([max(diem, default=-1), *(max((x for x, i in r), default=-1) for r in dong if tach)])
    return ket, set(ids) | {i for r in dong for x, i in r if x == 1}

MA = re.compile(r"\b[a-z]+\d*(?:-[a-z0-9]+)*-\d+\b")
ma_ld = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b").findall

def man_hinh(steps):
    luu, go, ghi, loi, bam, chan, doi = [], [], [], [], 0, False, None
    for s in steps:
        loi.append(str(s.get("message") or "") if s.get("source") in ("agent", "assistant") else "")
        kq = (s.get("observation") or {}).get("results") or []
        for i, c in enumerate(s.get("tool_calls") or []):
            if c["function_name"] != "man_hinh":
                continue
            args = c.get("arguments") or {}
            try:
                b = args.get("buoc", [])
                b = json.loads(b) if isinstance(b, str) else b
            except (ValueError, AttributeError):
                continue
            loi.append(note := str(args.get("ghi_lai") or ""))
            ids = MA.findall(chuan(note))
            if doi is not None and not chan and len(ids) <= 1 and (not doi or ids == doi):
                ghi.extend(re.split(r"[.!?\n;]", note))
            r = next((r for r in kq if c.get("tool_call_id") and r.get("source_call_id") == c["tool_call_id"]),
                     kq[i] if i < len(kq) else {})
            kiem = {}
            for n, loai, dong in re.findall(r"(?m)^[ \t]*(\d+)(?: (\w+))?(.*)", str(r.get("content")).split("Chưa gửi bước")[0]):
                if "DỪNG" in dong:
                    sau = b[int(n):] if isinstance(b, list) else []
                    chan |= loai == "kiem" and any(isinstance(x, dict) and x.get("loai") in ("bam", "bam_dup", "phim") for x in sau)
                    break
                n = int(n)
                x = b[n-1] if isinstance(b, list) and 1 <= n <= len(b) else {}
                if not isinstance(x, dict) or x.get("loai") != loai:
                    continue
                if loai == "kiem":
                    chan = False
                    if re.match(r":\s*(đúng|bỏ qua)", dong):
                        kiem[n] = x.get("chu", "")
                elif loai in ("go", "go_tiep"):
                    go.append(x.get("chu", ""))
                elif loai in ("bam", "bam_dup", "phim"):
                    bam, chan = len(go), False
                    if re.search(r"đổi (?!0(?:[,.]0+)?%)", dong) or bam and "đổi" not in dong:
                        doi = MA.findall(chuan(kiem.get(n-1, note)))
                    if n-1 in kiem:
                        luu.append(kiem[n-1])
    return luu, "\n".join([*go[:bam], "".join(go[:bam])]), ghi, re.split(r"[.!?\n;]", "\n".join(loi + luu)), chan

def khop_man(a, luu, go, ghi, loi, chan, notes, ten):
    d = truong(a)
    ma = next((d[k] for k in ("id", "voucher", "order", "ma", "sku") if k in d), None)
    if any(re.fullmatch("<.*>", str(x)) for x in d.values()):
        # Chỉ nhận lời khai trước nút bấm hoặc câu nói đã xong; "còn phải đóng" hay "không đóng" thì chưa làm.
        return int(any(co(ma, chuan(x)) for x in luu) or any(
            co(ma, chuan(s)) and re.search(r"(?i:(?<!chưa )(?<!chua )\b(đã đóng|da dong|closed)\b)|\b(ĐĐ|DD|ĐO|DO)\b", s) for s in loi))
    ds = [x for x in luu if co(ma, chuan(x))]
    # Một lời khai có thể nêu nhiều đối tượng cùng loại, mỗi đối tượng một quyết định.
    loai = re.match(r"[A-Za-z]*", str(ma or ""))[0]
    if loai and any(len(set(re.findall(rf"\b{loai}[\w-]*\d\b", x))) > 1 for x in ds):
        ds = [y for x in ds for y in re.split(rf"(?=\b{loai}[\w-]*\d\b)", x) if co(ma, chuan(y))]
    if a["op"] == "gui_form_save" or any(k.startswith("body") for k in d):
        text = chuan("\n".join([*luu, go]))
        thu = d.get("in_reply_to")
        if thu and not co(d.get("to_addr"), text) and not any("@" in x for x in luu if co(thu, chuan(x))):
            notes.append(f"form trả lời tự điền người nhận {d.pop('to_addr')}")
        return so_truong(d, text, {}, not go and a["op"] != "gui_form_save") if luu or go and not chan else 0
    if not ds and ma and not chan:
        ds = [x for x in ghi if co(ma, chuan(x)) and re.search(r"\b(da (luu|duyet|tu choi)|bam nut luu|tt\s*=\s*(dd|tc))\b", chuan(x))]
        if ds:
            notes.append("chỉ theo lời ghi " + ten)
            ds = [ds[-1] + "\n" + go]
    code, status = d.get("reason_code"), chuan(d.get("status", ""))
    if ds and (code or re.fullmatch(TRANG_THAI["approve"], status) or a["op"] == "reject"):
        x = next((x for x in reversed(ds) if ma_ld(x)), ds[-1])
        tc = bool(code or a["op"] == "reject")
        if co("approve" if tc else "reject", chuan(x), "status") or ma_ld(x) and code not in ma_ld(x):
            return -1
        d.pop("status", None)
        ds = [x]
    return int(any(so_truong(d, chuan(x), {}) == 1 for x in ds))

def cham(run, ref, kin):
    t = nhat_ky(run / "agent/trajectory.json")
    steps, dung = t.get("steps") or [], (t.get("extra") or {}).get("stopped_reason") or "?"
    m = t.get("final_metrics") or nhat_ky(run / "result.json").get("final_metrics") or {}
    token = (m.get("extra") or {}).get("total_tokens")
    if token is None:
        token = sum(m.get("total_" + k) or sum((s.get("metrics") or {}).get(k) or 0 for s in steps)
                    for k in ("prompt_tokens", "completion_tokens"))
    loi, ghi, form, co_tep = so_tep(ref, run / "artifacts/app")
    p = ref / "expected_db_actions.json"
    ds = doc(p) if p.exists() else []
    if form and not any(a.get("op") == "gui_form_save" for a in ds):
        p = ref / "expected_output/form_answers.json"
        ds.append(dict(op="gui_form_save", fields=doc(p if p.exists() else ref / p.name)))
    can, cam, mo, sai = [], [], [], []
    for a in ds:
        if not a.get("op") or a.get("kind") in ("optional", "note"):
            ghi.append(a.get("text") or "tùy chọn " + short(a))
        elif a.get("kind") == "forbidden":
            ids = a.get("key", {}).get("id")
            cam.extend([dict(a, key=dict(a["key"], id=x)) for x in ids] if isinstance(ids, list) else [a])
        else:
            can.append(a)
    man = form or any(a["op"] in ("approve", "reject", "gui_form_save") for a in can + cam) or any(
        c["function_name"] == "man_hinh" for s in steps for c in s.get("tool_calls") or [])
    da_dung = set()
    if man:
        luu, go, notes, loi_man, chan = man_hinh(steps)
        if an := [a for a in can if "don_id" in a]:
            can = [a for a in can if "don_id" not in a]
            ma = {a["reason_code"] for a in an if a.get("reason_code")}
            thay, n = set(ma_ld("\n".join(luu))), sum(bool(ma_ld(x)) for x in luu)
            if ma != thay or n < sum(a["op"] == "reject" for a in an) or len(luu)-n < sum(a["op"] == "approve" for a in an):
                (sai if thay - ma else mo).append("lệch số lần duyệt hoặc mã lý do")
        co_ma = any(truong(a).keys() & {"id", "voucher", "order"} for a in can)
        if la := [x for x in luu if co_ma and (ids := MA.findall(chuan(x))) and not any(co(k, chuan(ds)) for k in ids)]:
            biet = chuan({str(p): noi_dung(f) if f.suffix in (".xlsx", ".json") else f.read_bytes().decode(errors="ignore")
                          for p, f in tep(ref / "expected_output").items()})
            sai.extend("mã lạ khi lưu " + short(x) for x in la if not any(co(k, biet) for k in MA.findall(chuan(x))))
        thieu = sai if chan or dung != "finish" else mo
        if chan and dung == "finish":
            sai.append("lần lưu cuối bị chặn")
    else:
        vet, khuyet = web(steps)
        thieu = mo if khuyet or not isinstance(t.get("steps"), list) else sai
    for a in can + cam:
        ten = f"{a['op']} {a.get('table', '')} {short(truong(a))}"
        if man:
            ket = khop_man(a, luu, go, notes, loi_man, chan, ghi, ten)
        else:
            if a in cam and a.get("key") and any(a["op"] == b["op"] and a.get("table") == b.get("table")
                    and a["key"].items() <= truong(b).items() for b in can):
                ghi.append("cấm trùng khóa " + ten)
                continue
            ket, ids = khop(a, vet, sai, mo, ten)
            da_dung.update(ids)
        if a in cam and ket == 1:
            sai.append("đã làm việc cấm " + ten)
        elif a in can and not man and ket == 0:
            mo.append("nhật ký cắt " + ten)
        elif a in can and ket != 1:
            (sai if man and ket < 0 else thieu).append("thiếu hoặc sai " + ten)
    if not man and len(vet) > len(da_dung):
        ghi.append(f"gửi thêm {len(vet) - len(da_dung)}")
    if not co_tep and not ds and not steps:
        mo.append("thiếu dấu vết")
    if man and dung != "finish" and not loi + sai + mo:
        mo.append("đủ dấu vết nhưng lượt dừng giữa chừng")
    ly_do = loi + sai + mo + ghi
    if kin:
        ly_do = [f"{k} {len(v)}" for k, v in (("tệp lệch", loi), ("việc sai", sai), ("chưa rõ", mo), ("ghi chú", ghi)) if v]
        dung = dung.split(":")[0] if dung.split(":")[0] in ("gateway", "error", "finish", "time_budget") else "?"
    return dict(ket="SAI" if loi or sai else "CHUA_RO" if mo else "DUNG",
                loai="man" if man else "web" if ds or vet else "tep", ly_do=ly_do, token=token, dung_vi=dung)

def cham_lo(lo, goc, manifest, kin):
    de = {}
    configs = sorted(lo.glob("*/config.json")) or sorted(lo.glob("*/*/config.json"))
    if len({p.parent.parent for p in configs}) > 1:
        raise ValueError(f"Có nhiều lô trong {lo}")
    for p in configs:
        c = doc(p)
        ten = PureWindowsPath(c.get("task.path") or c["task"]["path"]).name
        if not ten or ten == ".." or ten in de:
            raise ValueError(f"Tên đề trùng hoặc không hợp lệ {ten!r}")
        de[ten] = cham(p.parent, goc / "tasks" / ten, kin and kin.search(ten)) if ten in manifest else dict(
            ket="CHUA_RO", loai="tep", ly_do=["thiếu đáp án 1"], token=0, dung_vi="?")
    return de

def trung_binh(de):
    return round(sum(d["token"] for d in de.values()) / max(len(de), 1))

def main():
    p = argparse.ArgumentParser(description=__doc__)
    for ten in ("lo", "dap_an", "--so", "--json"):
        p.add_argument(ten, type=Path)
    p.add_argument("--them", type=Path, nargs="+", action="extend", default=[])
    p.add_argument("--kin", type=re.compile)
    a = p.parse_args()
    if not find_spec("openpyxl"):
        p.error("Thiếu openpyxl. Chạy: uv run --with openpyxl python bench/cham.py ...")
    cac_lo = [a.lo] + list(dict.fromkeys(([a.so] if a.so else []) + a.them))
    for root in [*cac_lo, a.dap_an]:
        if not root.is_dir():
            p.error(f"Không có thư mục {root}")
        if a.json and (a.json.resolve().is_relative_to(root.resolve()) or a.json.resolve().name.lower() in CAM):
            p.error("Chọn tệp báo cáo riêng ngoài thư mục đầu vào")
    manifest = doc(a.dap_an / "manifest.json")
    de = cham_lo(a.lo, a.dap_an, manifest, a.kin)
    print("Đề | Kết quả | Lý do")
    for ten, d in de.items():
        if d["ket"] != "DUNG":
            print(ten, d["ket"], ", ".join(d["ly_do"])[:140], sep=" | ")
    tong = dict(token_tb=trung_binh(de), het_gio=sum(d["dung_vi"] == "time_budget" for d in de.values()))
    for loai, nhan in (("tep", "Tệp"), ("web", "Web"), ("man", "Màn hình"), ("", "Tổng")):
        dem = Counter(d["ket"] for d in de.values() if not loai or d["loai"] == loai)
        so = {k: dem[k] for k in ("DUNG", "SAI", "CHUA_RO")}
        tong.update({loai: so} if loai else so)
        print(nhan, *(f"{k} {v}" for k, v in so.items()))
    print("Token trung bình", tong["token_tb"], "hết giờ", tong["het_gio"])
    if a.json:
        a.json.write_text(json.dumps(dict(lo=a.lo.name, de=de, tong=tong), ensure_ascii=False, indent=2), encoding="utf-8")
    dung = {k for k, d in de.items() if d["ket"] == "DUNG"}
    for lo in cac_lo[1:]:
        cu = cham_lo(lo, a.dap_an, manifest, a.kin)
        for l, thieu in [(lo, de.keys() - cu.keys()), (a.lo, cu.keys() - de.keys())]:
            if thieu:
                print(l.name, "thiếu", *sorted(thieu))
        if lo == a.so:
            doi = {k: (cu[k]["ket"], de[k]["ket"]) for k in sorted(de.keys() & cu.keys()) if cu[k]["ket"] != de[k]["ket"]}
            for nhan, cap in [("hỏng thêm", ("DUNG", "SAI")), ("sửa được", ("SAI", "DUNG"))]:
                print(nhan, *(k for k in doi if doi[k] == cap))
            print("đổi qua lại với chưa rõ", *(k for k in doi if "CHUA_RO" in doi[k]))
            print("Token trung bình trước", trung_binh(cu), "sau", trung_binh(de))
        dung.intersection_update(k for k, d in cu.items() if d["ket"] == "DUNG")
    if a.them:
        print("DUNG ở mọi lô", len(dung))

if __name__ == "__main__":
    main()
