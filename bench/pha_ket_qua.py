#!/usr/bin/env python3
"""Thử lệnh chấm: chép vài lượt đang được chấm DUNG, cố tình làm hỏng rồi xem có bị báo không.

uv run --with openpyxl python bench/pha_ket_qua.py <lô> <đáp án> <nơi ghi trống> [--hat 1] [--kin <biểu thức>]
Mười hai kiểu phá: bốn kiểu tệp, bốn kiểu gửi web, bốn kiểu màn hình. Mã thoát 1 khi có chỗ LỌT.
"""
import argparse, csv, json, random, re, shutil, subprocess, sys, tempfile
from collections import Counter
from contextlib import suppress
from functools import partial
from pathlib import Path, PureWindowsPath

KIEU = ("đổi số", "bỏ dòng", "đổi chữ", "xóa tệp", "đổi số gửi", "bỏ việc", "đảo trạng thái",
        "trùng insert", "đổi lý do", "cắt trước lưu", "dừng kiem", "đổi đối tượng")
LOAI = ("tep", "web", "man")
CAM = {"db_diff.jsonl", "action_log.jsonl"}

def doc(p):
    if p.is_symlink() or p.resolve().name.lower() in CAM:
        sys.exit("Đường dẫn dữ liệu không hợp lệ.")
    return json.loads(p.read_bytes())

def chu(x):
    return json.dumps(x, ensure_ascii=False)

def moi_chuoi(x, sua):
    if isinstance(x, dict):
        return {k: moi_chuoi(v, sua) for k, v in x.items()}
    return [moi_chuoi(v, sua) for v in x] if isinstance(x, list) else sua(x) if isinstance(x, str) else x

def cac_o(x):
    if isinstance(x, (list, dict)):
        for i, v in (enumerate(x) if isinstance(x, list) else x.items()):
            yield x, i, v
            yield from cac_o(v)

def tep(d, dap):
    goc = d / "artifacts/app/output"
    if any(p.is_symlink() for p in (goc, goc.parent, goc.parent.parent)):
        return
    for p in sorted(goc.rglob("*")):
        ten, duoi = p.relative_to(goc), p.suffix.lower()
        if p.name.lower() in CAM or p.is_symlink() or not p.is_file() or not (dap / "expected_output" / ten).is_file():
            continue
        yield 3, str(ten), p.unlink
        if duoi == ".xlsx":
            import openpyxl
            sach = openpyxl.load_workbook(p)
            bang = ((s, [list(h) for h in s.values]) for s in sach.worksheets)
        elif duoi in (".csv", ".tsv", ".txt", ".json"):
            nd = p.read_text(encoding="utf-8-sig")
            cach = "\t" if duoi == ".tsv" else ";" if ";" in nd.partition("\n")[0] else ","
            bang = [(None, json.loads(nd) if duoi == ".json" else list(csv.reader(nd.splitlines(True), delimiter=cach)))]
        else:
            continue
        for trang, hang in bang:
            def sua(moi=None):
                if trang is not None:
                    if moi is None:
                        trang.delete_rows(i + 1)
                    else:
                        j = next(j for j, h in enumerate(hang, 1) if h is cha)
                        trang.cell(j, i + 1).value = moi
                    sach.save(p)
                    return
                if moi is None:
                    del cha[i]
                else:
                    cha[i] = moi
                if duoi == ".json":
                    p.write_text(chu(hang), encoding="utf-8")
                else:
                    with p.open("w", encoding="utf-8", newline="") as f:
                        csv.writer(f, delimiter=cach).writerows(hang)

            for cha, i, v in cac_o(hang):
                dong = cha is hang and duoi != ".json" and (i or len(hang) == 1)
                if (duoi == ".json" and isinstance(cha, list)) or (dong and any(x not in ("", None) for x in v)):
                    yield 1, f"{ten} [{i+1}]", sua
                if type(v) in (int, float) or isinstance(v, str) and re.fullmatch(r"-?\d[\d., ]*đ?", v):
                    moi = (0 if v else 101) if not isinstance(v, str) else "9" + v.lstrip("-")
                    yield 0, f"{ten} {v} thành {moi}", lambda: sua(moi)
                if isinstance(v, str) and not v.startswith("=") and (m := re.search("[À-ÃÈ-ÊÌÍÒ-ÕÙÚÝà-ãè-êìíò-õùúýĂăĐđĨĩŨũƠơƯưẠ-ỹ]", v)):
                    yield 2, f"{ten} {m[0]} thành X", lambda: sua(v[:m.start()] + "X" + v[m.end():])

DUYET = r"(?:đã[ _-]?)?(?:duyệt|duyet)|approve[d]?|[đd][đd]"
TU_CHOI = r"t[ừu][ _-]?ch[ốo]i|reject(?:ed)?|tc"
HOP_LE = re.compile(r"^- (.+?): (?:hợp lệ|sẵn sàng).*?(?:POST|PUT|PATCH|DELETE) (\S+) *(.*)$", re.M)
DA_GUI = re.compile(r"^- (.+?): DA_GUI\b.*$", re.M)

def web(t, viec):
    # Tin người dùng có thể chép lại kết quả chốt.
    noi, gan, gui = [], {}, {}
    for s in t["steps"]:
        for r in (s.get("observation") or {}).get("results") or []:
            if isinstance(r.get("content"), str):
                noi.append((r, "content"))
        if s.get("source") == "user" and isinstance(s.get("message"), str):
            noi.append((s, "message"))
    for r, k in noi:
        dau = None
        for i, dong in enumerate(r[k].split("\n")):
            if dong.startswith("Đã gửi "):
                dau = i
            if m := HOP_LE.fullmatch(dong):
                gan[m[1]] = m
            elif dau is not None and (m := DA_GUI.fullmatch(dong)) and m[1] in gan:
                gui.setdefault(m[1], []).append((gan[m[1]], r, k, dau, i))

    def thay(cu, moi):
        for r, k in noi:
            r[k] = re.sub("^" + re.escape(cu), lambda _: moi, r[k], flags=re.M)

    def gui_lai(ma, cu, lan, lap):
        ten = ma + "_lap"
        while ten in gan:
            ten += "2"
        for _, r, k, dau, i in reversed(lan):
            ds = r[k].split("\n")
            ds[i] = ds[i] + "\n" + ds[i].replace(f"- {ma}:", f"- {ten}:", 1) if lap else ""
            ds[dau] = re.sub(r"\d+", lambda n: str(int(n[0]) + (1 if lap else -1)), ds[dau], count=2)
            r[k] = "\n".join(ds)
        if lap:
            thay(cu, cu.replace(f"- {ma}:", f"- {ten}:", 1) + "\n" + cu)

    # Chỉ phá việc do đúng một lời gửi làm: lời gửi đầu có khi mới ra trang xác nhận, còn thư chỉ nhắc lại việc khác.
    dem, kieu = Counter(), []
    for ma, lan in gui.items():
        m = lan[-1][0]
        than = m[3]
        with suppress(ValueError):
            than = than[:json.JSONDecoder().raw_decode(than)[1]]
        cu = m[0][:m.start(3)] + than
        nd = (re.sub(r"^https?://[^/]+", "", m[2]) + " " + than).replace(r"\n", "\n").replace("\\", "")
        thu = re.search(r'"[^"\s@]+@[^"\s@]+"', than) and re.search(r'"[^"]*\s[^"]{40,}', than)
        for a in viec:
            if thu and a.get("table") != "outbox":
                continue
            truong = {**a.get("set", {}), **a.get("row", {}), **a.get("where", {})}
            khoa = list(a.get("key", {}).values()) or [v for k, v in truong.items()
                    if k != "kind" and (k.endswith("id") or isinstance(v, str) and not v.startswith("<"))]
            so = {k: v for k, v in truong.items() if str(v).isdigit() and not k.endswith("id")}
            hang = a.get("items") or {}
            if isinstance(hang, list):
                hang = {h["sku"]: h["qty"] for h in hang}
            if sku := next((sku for sku in hang if sku in nd), None):
                khoa, so = [sku], {sku: hang[sku]}
            goc = (id(a), str(khoa))
            if not (khoa or so) or not all(re.search(r"(?<![^\W_])" + re.escape(str(x)) + r"(?![^\W_])", nd) for x in khoa):
                continue
            dem[goc] += 1
            mau = [(4, k, r"(?<![\w.-])(?:" + str(x) + "|" + f"{int(x):,}".replace(",", r"[., ]") + r")(?![\w.])",
                    str(int(x) + 101)) for k, x in so.items()]
            for tt, doi in ((DUYET, "reject"), (TU_CHOI, "approve")):
                if khoa and re.fullmatch(tt, str(truong.get("status")), re.I):
                    mau.append((6, str(khoa[0]), r"\b(?:" + tt + r")\b", doi))
            khop = not mau
            for k, ten, bieu_thuc, doi in mau:
                vi_tri = list(re.compile(bieu_thuc, re.I).finditer(cu, m.start(3 if k == 4 else 2)))
                if len(vi_tri) > 1:
                    vi_tri = [z for z in vi_tri if ten in cu[:z.start()].rsplit(",", 1)[-1]]
                if vi_tri:
                    khop, moi = True, cu
                    for z in reversed(vi_tri):
                        moi = moi[:z.start()] + doi + moi[z.end():]
                    kieu.append((goc, k, f"{ma} {z[0]} thành {doi}", partial(thay, cu, moi)))
            if khop:
                kieu.append((goc, 5, ma, partial(gui_lai, ma, cu, lan, False)))
                if a["op"] == "insert":
                    kieu.append((goc, 7, ma, partial(gui_lai, ma, cu, lan, True)))
    yield from (x[1:] for x in kieu if dem[x[0]] == 1)

def man(t, viec, dap):
    cuoi = True
    for stt, s in reversed(list(enumerate(t["steps"]))):
        ds = (s.get("observation") or {}).get("results") or []
        for j, (c, r) in reversed(list(enumerate(zip(s.get("tool_calls") or [], ds)))):
            if c.get("function_name") != "man_hinh" or not isinstance(c.get("arguments"), dict):
                continue
            a = c["arguments"]
            b = a.get("buoc") or []
            try:
                buoc = json.loads(b) if isinstance(b, str) else b
            except ValueError:
                continue
            nd = r.get("content") or ""
            mau_bam = r"^(\d+) kiem: (đúng|bỏ qua).*\n(\d+) (bam|bam_dup|phim)\b.*$"
            for m in reversed(list(re.finditer(mau_bam, nd, re.M))):
                i = int(m[1]) - 1
                if not 0 <= i < len(buoc)-1 or int(m[3]) != i+2 or "DỪNG" in nd[:m.end()]:
                    continue
                if buoc[i].get("loai") != "kiem" or buoc[i+1].get("loai") != m[4]:
                    continue

                def cat(dung):
                    del t["steps"][stt+1:], ds[j+1:], s["tool_calls"][j+1:]
                    if not dung:
                        del buoc[i+1:]
                    a["buoc"] = chu(buoc) if isinstance(b, str) else buoc
                    r["content"] = (nd[:m.start(2)] + f"DỪNG. Không khớp với điều bạn ghi.\nChưa gửi bước {i+2}–{len(buoc)}"
                                    if dung else nd[:m.start(3)].rstrip())
                    if not dung:
                        t.setdefault("extra", {})["stopped_reason"] = "time_budget"

                def doi():
                    if k == 11:  # làm nhầm đối tượng thì mọi lời của model đều nói tới đối tượng nhầm
                        for x in t["steps"]:
                            for muc in ("tool_calls", "message"):
                                if x.get(muc) and x.get("source") != "user":
                                    x[muc] = moi_chuoi(x[muc], lambda s: mau.sub(moi, s))
                        return
                    buoc[i]["chu"] = mau.sub(moi, khai)
                    a["buoc"] = chu(buoc) if isinstance(b, str) else buoc

                khai = buoc[i].get("chu", "")
                for v in viec:
                    ma = v.get("voucher") or v.get("order") or (v.get("key") or {}).get("id")
                    ly_do = v.get("reason_code") or v.get("set", {}).get("reason_code")
                    for k, x in ((8, ly_do), (11, ma)):
                        if x and (mau := re.compile(r"\b" + re.escape(str(x)) + r"\b", re.I)).search(khai):
                            moi = "SAI_LY_DO" if k == 8 else "ZZ-99999"
                            while moi.lower() in dap.lower():
                                moi += "9"
                            yield k, f"{x} thành {moi}", doi
                if cuoi and viec:
                    yield 9, f"trước bước {i+2}", lambda: cat(False)
                    yield 10, f"bước {i+1}", lambda: cat(True)
                    cuoi = False

def cach(d, dap, loai, chon=None):
    """Dò các kiểu trên bản gốc. Chỉ gọi hàm sửa khi đã chọn kiểu trên bản chép."""
    p, q = d / "agent/trajectory.json", dap / "expected_db_actions.json"
    if loai == "tep":
        ds = tep(d, dap)
    else:
        if p.parent.is_symlink() or not p.is_file():
            return []
        t = doc(p)
        tat_ca = doc(q) if q.exists() else []
        viec = [v for v in tat_ca if v.get("kind", "required") == "required" and v.get("op")]
        ds = man(t, viec, chu(tat_ca)) if loai == "man" else web(t, viec)
    if chon is None:
        return sorted({k for k, _, _ in ds})
    ghi, sua = next((ghi, sua) for k, ghi, sua in ds if k == chon)
    sua()
    if loai != "tep":
        p.write_text(chu(t), encoding="utf-8")
    return ghi

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for x in ("lo", "dap", "noi"):
        ap.add_argument(x, type=Path)
    ap.add_argument("--hat", type=int, default=1)
    ap.add_argument("--kin")
    ap.add_argument("--cham", default="bench/cham.py")
    a = ap.parse_args()
    noi = a.noi.resolve()
    trong = not noi.exists() or noi.is_dir() and not any(noi.iterdir())
    if not trong or any(noi.is_relative_to(p.resolve()) for p in (a.lo, a.dap)):
        ap.error("Nơi ghi phải trống và nằm ngoài lô, đáp án.")

    def cham(lo):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "diem.json"
            lenh = [sys.executable, a.cham, lo, a.dap, "--json", p]
            ket = subprocess.run(lenh + (["--kin", a.kin] if kin else []), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            if ket.returncode or not p.exists():
                ap.error("Lệnh chấm thất bại.")
            return doc(p)["de"]

    kin = re.compile(a.kin) if a.kin is not None else None
    diem = cham(a.lo)
    ds = sorted(p for p in a.lo.glob("*__*/config.json") if not p.parent.is_symlink() and not p.is_symlink())
    random.Random(a.hat).shuffle(ds)
    chon, co, luot = {}, {}, {}

    # Ghép lại khi một đề đa dụng đang chiếm chỗ duy nhất của đề khác.
    def ghep(ten, da):
        for k in co[ten]:
            if k not in da:
                da.add(k)
                if k not in chon or ghep(chon[k], da):
                    chon[k] = ten
                    return True
        return False

    for p in ds:
        c = doc(p)
        ten = PureWindowsPath(c.get("task.path") or c["task"]["path"]).name
        if diem.get(ten, {}).get("ket") != "DUNG" or ten in co or kin and kin.search(ten):
            continue
        if len(chon) == len(KIEU):
            break
        luot[ten] = p.parent
        # Đề web và màn hình cũng nộp tệp, nên đề nào cũng thử được kiểu phá tệp.
        co[ten] = sorted({k for loai in {"tep", diem[ten]["loai"]} for k in cach(p.parent, a.dap / "tasks" / ten, loai)})
        ghep(ten, set())
    noi.mkdir(parents=True, exist_ok=True)
    ghi = {}
    for k, ten in chon.items():
        d = shutil.copytree(luot[ten], noi / luot[ten].name,
                            ignore=lambda p, ds: [x for x in ds if x.lower() in CAM or (Path(p) / x).is_symlink()])
        ghi[k] = cach(d, a.dap / "tasks" / ten, LOAI[k//4], k)
    sau = cham(noi) if chon else {}
    dem = Counter()
    print("đề | loại | kiểu phá | đã sửa gì | trước | sau | kết quả")
    for k, kieu in enumerate(KIEU):
        loai = LOAI[k//4]
        if k not in chon:
            print("-", loai, kieu, "không có đề phù hợp", sep=" | ")
            continue
        ten = chon[k]
        ket = sau.get(ten, {}).get("ket", "CHUA_RO")
        dem[ket] += 1
        print(ten, loai, kieu, ghi[k], "DUNG", ket, dict(SAI="bắt được", CHUA_RO="nghi ngờ").get(ket, "LỌT"), sep=" | ")
    print(f"bắt được {dem['SAI']}/{len(chon)}, nghi ngờ {dem['CHUA_RO']}, lọt {dem['DUNG']}")
    return int(dem["DUNG"] > 0)

if __name__ == "__main__":
    sys.exit(main())
