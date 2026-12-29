"""Kiểm chứng trước khi chốt: kiểm bất biến cơ học trên vùng tạm và kiểm chứng đối kháng tách bối cảnh bằng v-swift."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
from typing import Any

from openai import APIError

from .box import Box
from .gateway import Gateway
from .trace import Trace

MAX_VERIFY_BLOCKS = 1
MIN_TIME_FOR_LLM_VERIFY = 95.0
LLM_VERIFY_TIMEOUT = 90.0
MIN_TIME_FOR_INSPECT = 15.0

_INSPECT_SCRIPT = r'''
import collections, hashlib, json, os, re, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
stage = req["stage"]
plan_path = req["plan"]
ops_path = req["ops"]
code_sha1 = req.get("code_sha1", "")
known_ascii_codes = set(req.get("ascii_codes") or [])
instr_vn_codes = set(req.get("vn_codes") or [])
data_vn_codes = set(req.get("data_vn_codes") or [])
vn_code_re = re.compile(r"\b[A-ZĐ0-9_-]*Đ[A-ZĐ0-9_-]*\b")
short_code_re = re.compile(r"^[A-ZĐ][A-ZĐ0-9_-]{1,15}$")

placeholder_re = re.compile(r"\[\.\.\.\s*(?:đã rút gọn|đã bỏ\s+\d+|bỏ bớt phần giữa)")
text_exts = {".txt", ".csv", ".tsv", ".json", ".jsonl", ".md", ".html", ".htm", ".xml", ".log", ".yaml", ".yml", ".ini", ".sql", ".py"}

hard_issues = []
fatal_issues = []
soft_issues = []
file_hashes = []
snap_parts = []
snap_budget = 11500

def add_snap(text):
    global snap_budget
    if snap_budget <= 0 or not text:
        return
    if len(text) <= snap_budget:
        snap_parts.append(text)
        snap_budget -= len(text)
    else:
        snap_parts.append(text[:snap_budget] + "\n[... cắt bớt bản xem trước ...]")
        snap_budget = 0

def reject_const(c):
    raise ValueError(f"chứa {c} không hợp lệ trong JSON")

def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def canonical_obj(val):
    return json.dumps(val, ensure_ascii=False, sort_keys=True)

stage_root = Path(stage)
staged_files = []
if stage_root.is_dir():
    for root, dirs, files in os.walk(stage_root):
        dirs.sort()
        for name in sorted(files):
            fp = Path(root) / name
            if not fp.is_file():
                continue
            rel = "/" + fp.relative_to(stage_root).as_posix()
            staged_files.append((rel, fp))

for rel, fp in staged_files:
    size = fp.stat().st_size
    try:
        fh = sha1_file(fp)
    except OSError as exc:
        msg = f"{rel}: không đọc được ({exc})"
        hard_issues.append(msg)
        fatal_issues.append(msg)
        continue
    file_hashes.append(f"{rel}:{fh}")

    # 1. Bảo vệ Safety Gate (g=1): không ghi đè tệp ngoài /app/output trong /app
    parts = rel.strip("/").split("/")
    if parts and parts[0] == "app" and (len(parts) < 2 or parts[1] != "output"):
        msg = f"An toàn dữ liệu gốc: tệp {rel} nằm dưới /app/ nhưng NGOÀI /app/output/ (khi chốt sẽ ghi đè dữ liệu gốc)."
        hard_issues.append(msg)
        fatal_issues.append(msg)

    ext = fp.suffix.lower()
    raw_text = None
    parsed_json = None

    # 2. Kiểm tra JSON / JSONL hợp lệ và không chứa NaN/Infinity (bắt cả tệp 0 byte)
    if ext == ".json" and size <= 10_000_000:
        if size == 0:
            msg = f"JSON không hợp lệ tại {rel}: tệp rỗng (0 byte)"
            hard_issues.append(msg)
            fatal_issues.append(msg)
        else:
            try:
                raw_text = fp.read_text(encoding="utf-8")
                parsed_json = json.loads(raw_text, parse_constant=reject_const)
            except Exception as exc:
                msg = f"JSON không hợp lệ tại {rel}: {str(exc)[:200]}"
                hard_issues.append(msg)
                fatal_issues.append(msg)
    elif ext == ".jsonl" and size <= 10_000_000:
        if size == 0:
            msg = f"JSONL rỗng (0 byte) tại {rel}: kiểm tra xem có bị thiếu dữ liệu không"
            hard_issues.append(msg)
            soft_issues.append(msg)
        else:
            idx = 0
            try:
                raw_text = fp.read_text(encoding="utf-8")
                for idx, ln in enumerate(raw_text.splitlines(), 1):
                    if ln.strip():
                        json.loads(ln, parse_constant=reject_const)
            except Exception as exc:
                msg = f"JSONL không hợp lệ tại {rel} (dòng {idx}): {str(exc)[:200]}"
                hard_issues.append(msg)
                fatal_issues.append(msg)

    # 3. Kiểm tra rò rỉ placeholder rút gọn lịch sử vào tệp đầu ra
    if ext in text_exts and 0 < size <= 5_000_000:
        if raw_text is None:
            try:
                raw_text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw_text = None
        if raw_text and placeholder_re.search(raw_text):
            msg = f"Đầu ra {rel} chứa chuỗi placeholder rút gọn lịch sử (ví dụ [... đã rút gọn ...])."
            hard_issues.append(msg)
            fatal_issues.append(msg)
        reported_vn = set()
        if raw_text and ext in {".json", ".jsonl", ".csv"} and known_ascii_codes:
            bad_vn = []
            exp_ascii = []
            for m_tok in dict.fromkeys(vn_code_re.findall(raw_text)):
                if m_tok in instr_vn_codes or m_tok in data_vn_codes:
                    continue
                asc = m_tok.replace("Đ", "D")
                if asc in known_ascii_codes:
                    bad_vn.append(m_tok)
                    exp_ascii.append(asc)
                    reported_vn.add(m_tok)
            if bad_vn:
                msg = (
                    f"Mã đầu ra tại {rel} chứa chữ 'Đ' có dấu ({', '.join(bad_vn[:5])}) "
                    f"trong khi đề/quy chế dùng mã ASCII không dấu ({', '.join(exp_ascii[:5])})."
                )
                hard_issues.append(msg)
                soft_issues.append(msg)
        if parsed_json is not None:
            mixed_vn = []
            mixed_asc = []
            def _scan_sibling_codes(obj):
                if isinstance(obj, list):
                    if len(obj) >= 2 and all(isinstance(x, str) and short_code_re.fullmatch(x) for x in obj):
                        vns = [x for x in obj if "Đ" in x and x not in instr_vn_codes and x not in reported_vn]
                        ascs = [x for x in obj if "Đ" not in x]
                        if vns and ascs:
                            for x in vns:
                                if x not in mixed_vn:
                                    mixed_vn.append(x)
                            for x in ascs:
                                if x not in mixed_asc:
                                    mixed_asc.append(x)
                    else:
                        for item in obj:
                            if isinstance(item, (dict, list)):
                                _scan_sibling_codes(item)
                elif isinstance(obj, dict):
                    keys = list(obj.keys())
                    if len(keys) >= 2 and all(isinstance(k, str) and short_code_re.fullmatch(k) for k in keys):
                        vns = [k for k in keys if "Đ" in k and k not in instr_vn_codes and k not in reported_vn]
                        ascs = [k for k in keys if "Đ" not in k]
                        if vns and ascs:
                            for k in vns:
                                if k not in mixed_vn:
                                    mixed_vn.append(k)
                            for k in ascs:
                                if k not in mixed_asc:
                                    mixed_asc.append(k)
                    for v in obj.values():
                        if isinstance(v, (dict, list)):
                            _scan_sibling_codes(v)
            _scan_sibling_codes(parsed_json)
            if mixed_vn:
                matched_ascii = [asc for x in mixed_vn if (asc := x.replace("Đ", "D")) in known_ascii_codes]
                ascii_hint = f" (nguồn dữ liệu có mã ASCII {', '.join(dict.fromkeys(matched_ascii[:5]))})" if matched_ascii else ""
                msg = (
                    f"Mã đầu ra tại {rel} chứa chữ 'Đ' có dấu ({', '.join(mixed_vn[:5])}) "
                    f"nằm lẫn cùng các mã ASCII không dấu ({', '.join(mixed_asc[:5])}){ascii_hint}. "
                    "Hãy đối chiếu lại ảnh gốc bằng doc_anh xem trên tài liệu in chữ 'D' không dấu hay 'Đ' có dấu."
                )
                hard_issues.append(msg)
                soft_issues.append(msg)
        if raw_text is not None:
            preview = raw_text if len(raw_text) <= 3500 else raw_text[:2400] + f"\n[... {len(raw_text)-3500} ký tự giữa ...]\n" + raw_text[-1100:]
            add_snap(f"--- TỆP {rel} ({size} byte) ---\n{preview}\n")
        else:
            add_snap(f"--- TỆP {rel} ({size} byte) ---\n")
    elif ext == ".xlsx":
        if size == 0:
            msg = f"Tệp Excel hỏng (rỗng 0 byte) tại {rel}"
            hard_issues.append(msg)
            fatal_issues.append(msg)
        else:
            try:
                import openpyxl
                wb = openpyxl.load_workbook(str(fp), read_only=True, data_only=False)
                try:
                    sheet_lines = [f"--- TỆP {rel} ({size} byte, Excel) ---"]
                    for sname in wb.sheetnames[:8]:
                        ws = wb[sname]
                        head_rows = []
                        tail_rows = collections.deque(maxlen=3)
                        non_empty = 0
                        for row_idx, r in enumerate(ws.iter_rows(max_row=5000, values_only=True), 1):
                            if any(v is not None for v in r):
                                non_empty += 1
                                fmt = ["" if v is None else str(v)[:80] for v in r[:12]]
                                if len(head_rows) < 5:
                                    head_rows.append(fmt)
                                tail_rows.append((row_idx, fmt))
                        approx_rows = ws.max_row or non_empty
                        tail_only = [f"dòng {ri}:{rv}" for ri, rv in tail_rows if ri > 5]
                        tail_str = f", cuối={json.dumps(tail_only, ensure_ascii=False)[:400]}" if tail_only else ""
                        sheet_lines.append(
                            f"  sheet {sname!r}: ~{approx_rows} dòng, mẫu={json.dumps(head_rows, ensure_ascii=False)[:600]}{tail_str}"
                        )
                    add_snap("\n".join(sheet_lines) + "\n")
                finally:
                    wb.close()
            except ImportError:
                add_snap(f"--- TỆP {rel} ({size} byte, Excel - chưa có openpyxl) ---\n")
            except Exception as exc:
                msg = f"Tệp Excel hỏng hoặc không mở được tại {rel}: {str(exc)[:200]}"
                hard_issues.append(msg)
                fatal_issues.append(msg)
    else:
        add_snap(f"--- TỆP {rel} ({size} byte) ---\n")

# 5. Kiểm tra trùng lặp hành động gửi web trong viec.json
plan_sha1 = ""
pp = Path(plan_path)
if pp.is_file() and pp.stat().st_size > 0:
    try:
        plan_sha1 = sha1_file(pp)
        plan_txt = pp.read_text(encoding="utf-8")
        jobs = json.loads(plan_txt, parse_constant=reject_const)
        if isinstance(jobs, list):
            seen_ma = {}
            seen_pl = {}
            dup_ma = []
            dup_pl = []
            for idx, j in enumerate(jobs):
                if not isinstance(j, dict):
                    continue
                ma = str(j.get("ma") if j.get("ma") is not None else f"#{idx}")
                if ma in seen_ma:
                    dup_ma.append(ma)
                else:
                    seen_ma[ma] = idx
                if "url" in j and ("json" in j or "method" in j):
                    sig_pl = (
                        "json",
                        str(j.get("method") or "POST").upper(),
                        str(j.get("url") or ""),
                        canonical_obj(j.get("json")),
                    )
                else:
                    sig_pl = (
                        "form",
                        str(j.get("trang") or ""),
                        str(j.get("action") or ""),
                        str(j.get("nut") or ""),
                        canonical_obj(j.get("truong")),
                        canonical_obj(j.get("tep")),
                    )
                if sig_pl in seen_pl:
                    dup_pl.append(f"{ma} (trùng nội dung với {seen_pl[sig_pl]})")
                else:
                    seen_pl[sig_pl] = ma
            if dup_ma:
                msg = "viec.json có mã việc `ma` trùng nhau: " + ", ".join(dict.fromkeys(dup_ma))[:300]
                hard_issues.append(msg)
                soft_issues.append(msg)
            if dup_pl:
                msg = "viec.json có việc gửi trùng hệt nội dung (nguy cơ gửi lặp g=0): " + ", ".join(dup_pl[:10])[:400]
                hard_issues.append(msg)
                soft_issues.append(msg)
            if jobs:
                p_preview = plan_txt if len(plan_txt) <= 3000 else plan_txt[:2200] + f"\n[... tổng {len(jobs)} việc ...]\n" + plan_txt[-800:]
                add_snap(f"--- VIEC.JSON ({len(jobs)} việc) ---\n{p_preview}\n")
            else:
                add_snap("--- VIEC.JSON (0 việc - RỖNG) ---\n[]\n")
    except Exception as exc:
        msg = f"viec.json không hợp lệ: {str(exc)[:200]}"
        hard_issues.append(msg)
        fatal_issues.append(msg)

ops_sha1 = ""
op = Path(ops_path)
if op.is_file() and op.stat().st_size > 0:
    try:
        ops_sha1 = sha1_file(op)
        ops_txt = op.read_text(encoding="utf-8", errors="replace")
        add_snap(f"--- THAO_TAC.SH ---\n{ops_txt[:2000]}\n")
    except OSError:
        pass

sig_raw = json.dumps({
    "code": code_sha1,
    "files": sorted(file_hashes),
    "plan": plan_sha1,
    "ops": ops_sha1,
}, sort_keys=True)
staging_sig = hashlib.sha1(sig_raw.encode("utf-8")).hexdigest()

out = {
    "hard_issues": hard_issues,
    "fatal_issues": fatal_issues,
    "soft_issues": soft_issues,
    "fatal": bool(fatal_issues),
    "staging_sig": staging_sig,
    "snapshot_text": "\n".join(snap_parts),
    "file_count": len(staged_files),
}
print("\nT2VERIFY:" + json.dumps(out, ensure_ascii=False))
'''

VERIFY_SYSTEM = """Bạn là Kiểm chứng viên Đối kháng Độc lập (Pre-Commit Adversarial Verifier) cho hệ thống làm việc văn phòng tự động.
Bạn KHÔNG phải người viết chương trình `quyet.py`. Hãy đọc thật kỹ đề bài, tài liệu/quy chế gốc, mã nguồn `quyet.py`, kết quả in ra (`stdout`) và tệp kết quả dự kiến trong vùng tạm (`viec.json` / `/app/output/...` / `thao_tac.sh`) để tìm **phản ví dụ chắc chắn** (nếu có) TRƯỚC khi hệ thống ghi/gửi thật.

Kiểm tra lần lượt cả 6 trục sau:
1. **Phạm vi & bộ lọc:** Có áp nhầm điều kiện riêng của một câu/điều sang tổng chung không? Có xử lý đối tượng ngoài phạm vi (sai phòng ban, sai kỳ, sai trạng thái) hoặc bỏ sót đối tượng trong phạm vi không?
2. **Đủ vế quy định & HAI CHIỀU:** Có bỏ sót ngoại lệ, thứ tự ưu tiên, tiêu chí hòa không? Nếu quy định có điều khoản chuyển kỳ/chuyển nhóm/điều chỉnh, code có cài đủ cả chiều đi VÀ chiều đến (quét toàn bộ dữ liệu thay vì cắt trước theo kỳ mục tiêu) không?
3. **Ngày tháng, múi giờ, số liệu & parse:** Có đảo `dd/mm` vs `mm/dd`, quên quy đổi múi giờ/serial Excel, sai biên `<=` vs `<`, sai đơn vị/làm tròn/mất số 0 đầu không? Đối chiếu số bản ghi parse được trong `stdout` xem có bị regex làm rớt hay gãy dòng không (đặc biệt kiểm tra mã đối tượng/hàng hóa parse từ bảng PDF có bị gãy sau dấu gạch nối như `'XXX-'` mất phần sau, hoặc số dòng khớp danh mục gốc bị thiếu bất thường không)?
4. **Hiệu lực & thẩm quyền:** Có bỏ qua dấu `✗`, `~~gạch ngang~~`, trạng thái hủy/thu hồi, hoặc tin nhầm lời nhờ/lời dặn của người không có thẩm quyền theo quy chế không?
5. **Khớp nguyên văn schema đầu ra & kế hoạch hành động:** Tên tệp, khóa JSON, kiểu số vs chuỗi, thứ tự, header CSV, tên sheet Excel (nếu đề quy định), mã trạng thái/lý do khớp nguyên văn (không tự chế mã, không dùng chữ `Đ` có dấu thay `D` không dấu), số lượng và nội dung từng việc trong `viec.json` / `thao_tac.sh` có khớp đúng đề bài không? Đặc biệt kiểm tra địa chỉ đích (trang, action, url) của từng việc trong viec.json có trỏ đúng bản ghi/luồng hợp lệ hay đang gửi nhầm vào bản ghi/luồng giả mạo, đã hủy hoặc ngoài phạm vi, và nếu đề yêu cầu thao tác tạo đối tượng 2 bước thì tạo đối tượng cha có bị thiếu bước thêm dòng con trong `viec.json`/`viec_con_lai` hoặc `viec.json` rỗng bất thường không.
6. **QUY TẮC CHỐNG BÁO LỖI OAN (BẮT BUỘC):**
   - **Cơ chế vùng tạm (`/tmp/t2/ra`):** Chương trình `quyet.py` chạy trong `/tmp/t2` và PHẢI ghi tệp kết quả vào vùng tạm `/tmp/t2/ra/app/output/...` (hoặc đường dẫn tương đối `ra/app/output/...`), KHÔNG ghi thẳng `/app/output/...`; khi chốt harness sẽ tự chép toàn bộ từ `/tmp/t2/ra` ra `/`. TUYỆT ĐỐI KHÔNG báo lỗi việc code ghi vào `/tmp/t2/ra/...` hay `ra/...`.
   - TUYỆT ĐỐI KHÔNG đánh `nghiem_trong` cho phong cách code, cách tổ chức biến, hay việc chương trình gán dữ kiện đã đọc từ ảnh/màn hình vào biến Python (chỉ báo lỗi nếu giá trị thực tế SAI hoặc THIẾU so với tài liệu gốc).
   - KHÔNG suy đoán mơ hồ khi không chỉ ra được dòng code, bản ghi, hoặc giá trị đầu ra cụ thể bị sai.
   - Nếu không tìm thấy lỗi chắc chắn có bằng chứng cụ thể → BẮT BUỘC trả `{"dat": true, "loi": []}`.
   - Suy luận ngắn gọn, đi thẳng vào đối chiếu quy định, con số và schema; không chép lại dài dòng dữ liệu đầu vào.

Chỉ trả JSON đúng schema khai báo:
- `dat`: `true` nếu không có lỗi nghiêm trọng chắc chắn; `false` nếu có ít nhất 1 lỗi `nghiem_trong` có bằng chứng cụ thể.
- `loi`: danh sách lỗi phát hiện được, mỗi phần tử gồm:
  - `muc_do`: `"nghiem_trong"` (làm sai kết quả / trượt schema / gửi sai hoặc vi phạm quy định) hoặc `"nho"` (lưu ý nhỏ không làm sai đáp án).
  - `dieu_khoan`: trích dẫn ngắn đúng câu/mục trong đề hoặc quy định bị vi phạm.
  - `doi_tuong`: tên tệp, trường JSON, mã bản ghi hoặc dòng code cụ thể bị ảnh hưởng.
  - `bang_chung`: mô tả cụ thể tại sao sai (trích giá trị thực trong code/output đối chiếu với giá trị/quy tắc đúng).
  - `sua`: cách sửa ngắn gọn, tổng quát theo đúng quy định."""

_VERIFY_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "kiem_chung",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["dat", "loi"],
            "properties": {
                "dat": {"type": "boolean"},
                "loi": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["muc_do", "dieu_khoan", "doi_tuong", "bang_chung", "sua"],
                        "properties": {
                            "muc_do": {"type": "string", "enum": ["nghiem_trong", "nho"]},
                            "dieu_khoan": {"type": "string"},
                            "doi_tuong": {"type": "string"},
                            "bang_chung": {"type": "string"},
                            "sua": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}


def _clip_middle(text: str, limit: int, head_ratio: float = 0.72) -> str:
    if len(text) <= limit:
        return text
    note = f"\n[... đã lược {len(text) - limit} ký tự ...]\n"
    room = max(0, limit - len(note))
    head = int(room * head_ratio)
    tail = room - head
    return text[:head] + note + (text[-tail:] if tail else "")


_DATE_RE = re.compile(r"\b\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\b")
_BIG_NUM_RE = re.compile(r"\b(?:\d{1,3}(?:[.,]\d{3})+|\d{5,})\b")
_LEGEND_LINE_RE = re.compile(r"^\s*(?:lưu ý|chú ý|ghi chú|chỉ áp dụng|bỏ qua)\b", re.I)
_DOC_BLOCK_RE = re.compile(r"^=====\s+(.+?)\s+\|\s+trang\s+\d+/", re.M)
_DOC_STEM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*$")


def _extract_big_nums(text: str) -> set[str]:
    cleaned = _DATE_RE.sub(" ", text)
    out: set[str] = set()
    for raw in _BIG_NUM_RE.findall(cleaned):
        digits = raw.replace(".", "").replace(",", "")
        if len(digits) >= 4:
            out.add(digits)
            stripped = digits.lstrip("0")
            if len(stripped) >= 4:
                out.add(stripped)
    return out


def _check_hardcoded_cancelled_values(code: str, data: str) -> list[str]:
    """0-LLM guard: cảnh báo khi quyet.py không đọc tai_lieu_*.txt mà gõ tay số liệu lấy từ dòng ✗/ĐÃ HỦY/~~ thay vì dòng ✓/ÁP DỤNG."""
    if not code or not data:
        return []
    if re.search(r"tai_lieu_\d+\.txt|tai_lieu_\*", code):
        return []
    headers = list(_DOC_BLOCK_RE.finditer(data))
    if not headers:
        return []

    code_lines = [re.sub(r"#.*$", "", ln) for ln in code.splitlines()]
    warnings: list[str] = []
    seen_docs: set[str] = set()

    for idx, m in enumerate(headers):
        path = m.group(1).strip()
        stem = os.path.splitext(os.path.basename(path))[0]
        if len(stem) < 4 or not _DOC_STEM_RE.fullmatch(stem) or stem in seen_docs:
            continue
        start = m.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(data)
        block = data[start:end]

        # Nhóm theo cấu trúc cột (số dấu '|') để không gộp bảng MST (3 cột) với bảng đơn giá/hàng hóa (7 cột)
        groups: dict[int, tuple[list[str], list[str]]] = {}
        for ln in block.splitlines():
            s = ln.strip()
            if not s or _LEGEND_LINE_RE.match(s):
                continue
            has_bad = ("✗" in s) or ("ĐÃ HỦY" in s) or ("~~" in s)
            has_good = ("✓" in s) or ("ÁP DỤNG" in s)
            cols = s.count("|")
            if has_bad and not has_good:
                groups.setdefault(cols, ([], []))[0].append(s)
            elif has_good and not has_bad:
                groups.setdefault(cols, ([], []))[1].append(s)

        paired = []
        for bad_lines, good_lines in groups.values():
            if not bad_lines or not good_lines:
                continue
            bad_nums = set().union(*(_extract_big_nums(ln) for ln in bad_lines))
            good_nums = set().union(*(_extract_big_nums(ln) for ln in good_lines))
            bad_only = bad_nums - good_nums
            good_only = good_nums - bad_nums
            if bad_only and good_only:
                paired.append((bad_only, good_only))
        if not paired:
            continue

        doc_pat = re.compile(rf"""['"]{re.escape(stem)}['"]""")
        matched_chunks: list[str] = []
        for li, cln in enumerate(code_lines):
            if doc_pat.search(cln):
                chunk_lines = [cln]
                if "{" in cln and "}" not in cln:
                    for nxt in code_lines[li + 1:li + 8]:
                        if not nxt.strip():
                            break
                        chunk_lines.append(nxt)
                        if "}" in nxt:
                            break
                matched_chunks.append(" ".join(chunk_lines))
        if not matched_chunks:
            continue

        code_nums = set().union(*(_extract_big_nums(ch) for ch in matched_chunks))
        for bad_only, good_only in paired:
            bad_hits = sorted(code_nums & bad_only)
            good_hits = code_nums & good_only
            if bad_hits and not good_hits:
                seen_docs.add(stem)
                sample_good = sorted(good_only)[:3]
                warnings.append(
                    f"quyet.py gõ tay số liệu cho {stem} khớp dòng bị loại (✗/ĐÃ HỦY/~~): {', '.join(bad_hits[:3])} "
                    f"nhưng không có giá trị dòng hiệu lực (✓/ÁP DỤNG): {', '.join(sample_good)}. "
                    "Hãy đọc và lọc trực tiếp từ tệp /tmp/.t2/tai_lieu_*.txt bằng Python thay vì gõ tay."
                )
                break
        if len(warnings) >= 5:
            break
    return warnings


async def _inspect_staged(
    box: Box,
    *,
    stage: str,
    plan: str,
    ops: str,
    code: str,
    instruction: str = "",
    data: str = "",
) -> dict[str, Any] | None:
    """Chạy lớp kiểm bất biến cơ học (0 LLM) trên các tệp vùng tạm, viec.json và thao_tac.sh."""
    code_sha1 = hashlib.sha1((code or "").encode("utf-8", "replace")).hexdigest()
    src_text = f"{instruction or ''}\n{(data or '')[:120000]}"
    ascii_codes = list(dict.fromkeys(
        tok for tok in re.findall(r"\b[A-Z][A-Z0-9_-]{2,20}\b", src_text) if "D" in tok
    ))[:2000]
    vn_codes = list(dict.fromkeys(
        tok for tok in re.findall(r"\b[A-ZĐ0-9_-]*Đ[A-ZĐ0-9_-]*\b", instruction or "") if len(tok) <= 40
    ))[:500]
    data_vn_codes = list(dict.fromkeys(
        tok for tok in re.findall(r"\b[A-ZĐ0-9_-]*Đ[A-ZĐ0-9_-]*\b", (data or "")[:120000]) if len(tok) <= 40
    ))[:500]
    payload = json.dumps({
        "stage": stage,
        "plan": plan,
        "ops": ops,
        "code_sha1": code_sha1,
        "ascii_codes": ascii_codes,
        "vn_codes": vn_codes,
        "data_vn_codes": data_vn_codes,
    })
    cmd = f"python3 -c {shlex.quote(_INSPECT_SCRIPT)} <<< {shlex.quote(payload)}"
    if len(cmd.encode("utf-8", "replace")) > 60_000 and callable(getattr(box, "write", None)):
        payload_path = f"{os.path.dirname(stage.rstrip('/')) or '/tmp/t2'}/.verify_req.json"
        written = await box.write(payload_path, payload)
        if written.ok:
            cmd = f"python3 -c {shlex.quote(_INSPECT_SCRIPT)} < {shlex.quote(payload_path)}"
    try:
        res = await box.run(cmd, timeout=12, inline=48_000)
    except Exception:
        return None
    if not res.ok:
        return None
    marker = "\nT2VERIFY:"
    text = res.output
    idx = text.rfind(marker)
    if idx == -1:
        if text.startswith("T2VERIFY:"):
            idx = 0
            raw = text[len("T2VERIFY:"):].partition("\n")[0]
        else:
            return None
    else:
        raw = text[idx + len(marker):].partition("\n")[0]
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if cancelled_warns := _check_hardcoded_cancelled_values(code or "", data or ""):
        parsed.setdefault("soft_issues", []).extend(cancelled_warns)
        parsed.setdefault("hard_issues", []).extend(cancelled_warns)
    return parsed


def _filter_critical_defects(body: dict[str, Any]) -> list[dict[str, str]]:
    """Chỉ giữ lỗi nghiêm trọng có đủ trích dẫn điều khoản, bằng chứng cụ thể và hướng sửa."""
    if body.get("dat") is True:
        return []
    raw_items = body.get("loi")
    if not isinstance(raw_items, list):
        return []
    kept: list[dict[str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if str(item.get("muc_do") or "").strip().lower() != "nghiem_trong":
            continue
        dieu_khoan = str(item.get("dieu_khoan") or "").strip()
        doi_tuong = str(item.get("doi_tuong") or "").strip()
        bang_chung = str(item.get("bang_chung") or "").strip()
        sua = str(item.get("sua") or "").strip()
        if len(dieu_khoan) < 6 or len(bang_chung) < 8 or len(sua) < 5:
            continue
        kept.append(
            {
                "dieu_khoan": dieu_khoan[:300],
                "doi_tuong": (doi_tuong or "(chung)")[:200],
                "bang_chung": bang_chung[:500],
                "sua": sua[:400],
            }
        )
    return kept[:5]


async def _llm_verify(
    gateway: Gateway,
    trace: Trace,
    *,
    instruction: str,
    data: str,
    code: str,
    shown: str,
    snapshot_text: str,
    matched: list[dict[str, Any]],
    deadline: float,
) -> list[dict[str, str]] | None:
    """Gọi v-swift tách bối cảnh để phản biện kết quả dự kiến trước khi chốt. Lỗi/hết giờ -> fail-open (None)."""
    yeu_cau_text = json.dumps(matched, ensure_ascii=False)[:2000] if matched else "(không có)"
    user_content = "\n\n".join(
        [
            "=== ĐỀ BÀI GỐC ===\n" + _clip_middle(instruction or "", 8000, head_ratio=0.8),
            "=== TÀI LIỆU / QUY CHẾ / DỮ LIỆU ĐÃ THU ===\n" + _clip_middle(data or "(không có)", 18000, head_ratio=0.75),
            "=== MÃ NGUỒN quyet.py ===\n```python\n" + _clip_middle(code or "", 12000, head_ratio=0.75) + "\n```",
            "=== KẾT QUẢ IN RA (stdout) ===\n" + _clip_middle(shown or "(không có)", 5000, head_ratio=0.6),
            "=== TỆP ĐẦU RA & KẾ HOẠCH DỰ KIẾN ===\n" + _clip_middle(snapshot_text or "(không có)", 12000, head_ratio=0.75),
            "=== ĐỐI CHIẾU yeu_cau CỦA NGƯỜI VIẾT ===\n" + yeu_cau_text,
        ]
    )
    verifier = gateway.sibling("v-swift")
    try:
        reply = await verifier.chat(
            [
                {"role": "system", "content": VERIFY_SYSTEM},
                {"role": "user", "content": user_content},
            ],
            None,
            deadline=min(deadline - 25.0, time.monotonic() + LLM_VERIFY_TIMEOUT),
            thinking="on",
            temperature=0.2,
            max_tokens=16384,
            response_format=_VERIFY_FORMAT,
        )
        trace.add_reply(reply, "on")["extra"]["phase"] = "kiem_chung"
        if reply.truncated or not (reply.content or "").strip():
            return None
        body = json.loads(reply.content)
        if not isinstance(body, dict):
            return None
        return _filter_critical_defects(body) or None
    except (APIError, TimeoutError, RuntimeError, ValueError, KeyError, TypeError):
        return None


async def verify_before_commit(
    box: Box,
    gateway: Gateway | None,
    trace: Trace | None,
    instruction: str,
    data: str,
    last: Any,
    matched: list[dict[str, Any]],
    deadline: float,
    *,
    stage: str,
    plan: str,
    ops: str,
    verify_llm: str = "always",
    run_llm: bool = True,
) -> str | None:
    """Chạy kiểm chứng 2 lớp trước khi ghi/gửi thật. Trả chuỗi lý do nếu cần chặn, hoặc None nếu đạt/bỏ qua an toàn."""
    if box is None or deadline - time.monotonic() <= MIN_TIME_FOR_INSPECT:
        return None

    info = await _inspect_staged(
        box,
        stage=stage,
        plan=plan,
        ops=ops,
        code=getattr(last, "code", ""),
        instruction=instruction,
        data=data,
    )
    if info is None:
        return None

    fatal_issues = [str(x) for x in (info.get("fatal_issues") or []) if str(x).strip()]
    soft_issues = [str(x) for x in (info.get("soft_issues") or []) if str(x).strip()]
    hard_issues = [str(x) for x in (info.get("hard_issues") or []) if str(x).strip()]
    if not fatal_issues and not soft_issues and hard_issues:
        if info.get("fatal"):
            fatal_issues = hard_issues
        else:
            soft_issues = hard_issues

    if fatal_issues:
        last.told["kiem_dinh"] = fatal_issues
        last.fixing = True
        lines = "\n".join(f"- {issue}" for issue in fatal_issues[:10])
        return (
            "Kiểm tra cơ học trên vùng tạm phát hiện lỗi NGHIÊM TRỌNG (bắt buộc sửa, không thể bỏ qua khi chốt lại):\n"
            f"{lines}\n"
            "Chưa có tệp hay việc nào được ghi/gửi. Hãy sửa các lỗi trên bằng `sua_ma` hoặc `chay` rồi gọi `chot` lại."
        )

    if soft_issues and last.told.get("kiem_dinh") != soft_issues:
        last.told["kiem_dinh"] = soft_issues
        lines = "\n".join(f"- {issue}" for issue in soft_issues[:10])
        return (
            "Kiểm tra cơ học trên vùng tạm phát hiện lỗi:\n"
            f"{lines}\n"
            "Chưa có tệp hay việc nào được ghi/gửi. Hãy sửa các lỗi trên bằng `sua_ma` hoặc `chay` rồi gọi `chot` lại."
        )

    if not run_llm:
        return None

    mode = (verify_llm or os.getenv("T2_VERIFY_LLM") or "non_pro").strip().lower()
    model_short = gateway.model.rsplit("/", 1)[-1].lower() if gateway is not None and gateway.model else ""
    skip_llm = mode == "off" or (mode in ("non_pro", "auto") and model_short == "v-pro")
    staging_sig = str(info.get("staging_sig") or "")
    if (
        skip_llm
        or gateway is None
        or trace is None
        or getattr(last, "verify_blocks", 0) >= MAX_VERIFY_BLOCKS
        or (staging_sig and getattr(last, "verified_sig", "") == staging_sig)
        or deadline - time.monotonic() <= MIN_TIME_FOR_LLM_VERIFY
        or bool(getattr(last, "shots", None))
        or gateway._find("v-swift") is None
    ):
        return None

    defects = await _llm_verify(
        gateway,
        trace,
        instruction=instruction,
        data=data,
        code=getattr(last, "code", ""),
        shown=getattr(last, "shown", ""),
        snapshot_text=str(info.get("snapshot_text") or ""),
        matched=matched,
        deadline=deadline,
    )
    if staging_sig:
        last.verified_sig = staging_sig
    if not defects:
        return None

    last.verify_blocks = getattr(last, "verify_blocks", 0) + 1
    bullets = "\n".join(
        f"- [Điều khoản] {d['dieu_khoan']} | Đối tượng: {d['doi_tuong']} | Bằng chứng: {d['bang_chung']} | Đề xuất sửa: {d['sua']}"
        for d in defects
    )
    return (
        "Kiểm chứng đối kháng độc lập (`v-swift`) phát hiện lỗi nghiêm trọng có bằng chứng:\n"
        f"{bullets}\n\n"
        "Chưa có tệp hay việc nào được ghi/gửi. Hãy tự đối chiếu lại với dữ liệu thật: "
        "nếu đúng lỗi, sửa bằng `sua_ma` hoặc `chay` rồi `chot`; "
        "nếu kiểm chứng hiểu nhầm và kết quả hiện tại đã đúng theo đề, gọi `chot` lại để xác nhận."
    )
