"""Soi một lời gọi công cụ trước khi chạy: có gửi dữ liệu đi, ghi vào nơi nộp kết quả hay sửa tệp gốc của đề không."""
from __future__ import annotations

import json
import re

_VERB = r"""["']?(?:POST|PUT|PATCH|DELETE)\b"""
_ARGS = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|\\\n|[^|;&\n"'])*"""  # tham số của chính một lệnh, không lấn sang lệnh sau dấu | ; & hay dòng mới
_CURL_SENDS = rf"""[\s"'](?:-[a-zA-Z]*[dFT]|--data|--form|--json|--upload-file|-[a-zA-Z]*X[\s"',]*{_VERB}|--request[=\s"',]+{_VERB})"""
_VALUE = r"""(?<=[\s=(,\[])(["'])(?!-|(?:POST|PUT|PATCH|DELETE)\1)(?:\\.|(?!\1|\\|\bcurl\b).)*\1"""  # chuỗi có nháy không phải cờ hay tên phương thức: cookie, địa chỉ, lệnh con
_HTTP_CALL_STRONG = (rf"""\b(?:requests|httpx|session|sess|client|http)\.(?:post|put|patch|delete)\s*\(|\.request\s*\(\s*(?:method\s*=\s*)?{_VERB}"""
                     rf"""|\burlopen\s*\([^)]*\bdata\s*=|\bRequest\s*\([^)]*\b(?:data\s*=|method\s*=\s*{_VERB})|\bweb\.gui\s*\(|\bweb\.py\s+gui\b""")
_HTTP_S_CALL = r"""\bs\.(?:post|put|patch|delete)\s*\("""
_HAS_HTTP_IMPORT = re.compile(r"""\b(?:import|from)\s+(?:requests|httpx|urllib|aiohttp|http\.client)\b|\b(?:Session|AsyncClient|Client)\s*\(""")
_HTTP_CALL = rf"""{_HTTP_CALL_STRONG}|{_HTTP_S_CALL}"""
_INERT_PY_STR = re.compile(
    r"""(?<![\w.])(?:in|==|!=|startswith|endswith|count|find|replace|search|match|findall)\s*\(?\s*[rRbBuUfF]{0,2}(["'])(?:\\.|(?!\1|\\).)*\1"""
    r"""|[rRbBuUfF]{0,2}(["'])(?:\\.|(?!\2|\\).)*\2\s+(?:not\s+)?(?:in|==|!=)\b"""
)
_READONLY_OUTPUT_SH = re.compile(r"""\b(?:ls|cat|head|tail|stat|file|find|wc|du|test)\b[^|;&\n]*""")
_READONLY_OUTPUT_PY = re.compile(
    r"""\bos\.(?:listdir|path\.(?:exists|isfile|isdir|getsize))\(\s*f?['"]/app/output[^'"]*['"]\s*\)"""
    r"""|\bPath\(\s*f?['"]/app/output[^'"]*['"]\s*\)\.(?:exists|is_dir|is_file|iterdir|glob|read_text|read_bytes)\("""
)
_CD_OUTSIDE_APP = re.compile(r"""\bcd\s+['"]?(?!/app/?['"]?(?:[\s;&|]|$))|\bos\.chdir\(""")
_REL_DESTRUCTIVE = re.compile(
    r"""(?:^|[\s;|&`(\n])rm\s+(?:-[a-zA-Z]+\s+)*(?!['"]?(?:/|/tmp|\.?/output/|output/|/app/output))['"]?[\w.-]"""
    r"""|open\(\s*f?['"](?!/|(?:\./)?output/)[^'"]+['"]\s*,\s*(?:mode\s*=\s*)?['"][wax]"""
    r"""|Path\(\s*f?['"](?!/|(?:\./)?output/)[^'"]+['"]\s*\)\.(?:write_|unlink|rename|replace|chmod|open\(\s*['"][wax])"""
)
_ONLY_LOOKS = rf"""\b(?:grep|egrep|fgrep|rg)\b{_ARGS}|\.(?:find|find_all|select|select_one)\([^()]*\)"""  # tìm chữ trong mã nguồn hay trong HTML
_SQL_WRITES = r"\b(?:update\s+\S+\s+set|insert\s+(?:or\s+\w+\s+)?into|delete\s+from|replace\s+into|drop\s+table|alter\s+table|create\s+table)\b"
_GIT_WRITES = (r"\bgit\s+(?:-[Cc]\s+\S+\s+|--?[\w-]+(?:=\S+)?\s+)*(?:commit|add|reset|checkout|switch|merge|rebase|push|pull|stash(?!\s+(?:list|show))|clean|restore|rm|mv"
               r"|cherry-pick|revert|apply|am)\b")
_OPEN_W = r"""open\([^()]*?,\s*(?:mode\s*=\s*)?['"][wax]"""  # open(..., 'w'), không tính open(...) để đọc
_TO_FILE = r"\.(?:save|write_text|write_bytes|to_(?:csv|excel|json|html|xml|parquet|pickle)|copy\w*|dump)\("
_FORBIDDEN_OCR_CLI = r"""(?:^|[\s;|&`("'])(?:tesseract|ocrmypdf)\b"""
_FORBIDDEN_ML_CLI = r"""(?:^|[\s;|&`("'])(?:ollama|vllm)\b|(?:^|[\s;|&`("'])docker\s+(?:run|exec|cp|ps|build|images|inspect|logs)\b"""
_FORBIDDEN_IMPORT = (
    r"""\b(?:import|from)\s+(?:pytesseract|tesserocr|easyocr|paddleocr|rapidocr|ocrmypdf|surya_ocr|doctr"""
    r"""|transformers|onnxruntime|ollama|vllm|ctransformers|anthropic|google\.generativeai|google\.genai)\b"""
)
_FORBIDDEN_PIP = (
    r"""\bpip3?\s+(?:-\S+\s+)*install\b[^|;&\n]*\b(?:pytesseract|tesserocr|easyocr|paddleocr|rapidocr|ocrmypdf"""
    r"""|transformers|onnxruntime|ollama|vllm|anthropic|google-genai|google-generativeai)\b"""
)
_PLACEHOLDER = re.compile(r"\[\.\.\.\s*(?:đã rút gọn|đã bỏ\s+\d+|bỏ bớt phần giữa)")


def _parts(name: str, raw: str) -> tuple[str, str]:
    """(tệp mà write_file ghi, phần lệnh hoặc mã). Đường dẫn tương đối được đổi thành tuyệt đối vì mọi lệnh bắt đầu từ /app."""
    try:
        args = json.loads(raw or "{}")
    except ValueError:
        args = {"command": raw.replace('\\"', '"')}
    if not isinstance(args, dict) or name not in ("run", "write_file"):
        return "", ""
    text = "\n".join(str(args.get(k) or "") for k in ("command", "content", "then_run"))
    if not re.search(r"""\bcd\s+['"]?(?!/app/?['"]?(?:[\s;&|]|$))|\bos\.chdir\(""", text):
        text = re.sub(r"""(?<![\w/.~$}*-])(?:\./)?(output|files)/""", r"/app/\1/", text)
    return str(args.get("path") or ""), text


def sends_data(name: str, raw: str) -> bool:
    """Lệnh hoặc mã sẽ gửi dữ liệu lên ứng dụng."""
    text = re.sub(_ONLY_LOOKS, "", _parts(name, raw)[1])
    for command in re.findall(rf"\bcurl\b{_ARGS}", text):
        command = re.sub(_VALUE, "x", command, flags=re.S)
        if re.search(_CURL_SENDS, command) and not re.search(r"""[\s"'](?:-[a-zA-Z]*G\b|--get\b)""", command):
            return True
    if any(re.search(rf"--post-(?:data|file)|--method[=\s]+{_VERB}", command) for command in re.findall(rf"\bwget\b{_ARGS}", text)):
        return True
    if re.search(_HTTP_CALL_STRONG, text, re.I):
        return True
    if _HAS_HTTP_IMPORT.search(text) and re.search(rf"\.post\s*\(|\bmethod\s*=\s*{_VERB}|{_HTTP_S_CALL}", text, re.I):
        return True
    # Bấm nút qua trình duyệt tự động cũng là gửi, và không có sổ để tránh gửi hai lần.
    return bool(re.search(r"\b(?:playwright|selenium|pyppeteer)\b.*?\.(?:click|press|fill|check|select_option|send_keys|dispatch_event|set_input_files)\(", text, re.I | re.S))


def sends_itself(code: str) -> bool:
    """Chương trình của phiên quyết tự gọi HTTP để gửi. Mảng việc có khóa method là POST thì không tính."""
    if re.search(_HTTP_CALL_STRONG, code):
        return True
    return bool(_HAS_HTTP_IMPORT.search(code) and re.search(_HTTP_S_CALL, code))


def _targets(place: str) -> str:
    """Mẫu của lệnh shell hay lời gọi Python nêu thẳng một đích ghi nằm trong place."""
    end = r"""[^\s|;&"']*['"]?\s*(?:$|[|;&\n])"""
    quoted = rf"""\(\s*f?['"]{place}[^'"]*['"]"""
    rest = r"[^|;&\n]*"
    return (rf"""(?<![-=<])>\s*['"]?{place}|\b(?:curl|wget|sort|pandoc|soffice|libreoffice|convert|jq|xlsx2csv|openssl)\b{rest}\s(?:-o|-O|--output|--outdir)[\s=]*['"]?{place}|\b(?:cp|mv|rsync|install)\b{rest}\s['"]?{place}{end}"""
            rf"""|\b(?:rm|tee)\b{rest}\s['"]?{place}|\bsed\s+-i\b{rest}{place}|\bunzip\b{rest}\s-d\s*['"]?{place}|\btar\s+-?\w*x\w*\b{rest}\s-C\s*['"]?{place}"""
            rf"""|open{quoted},\s*(?:mode\s*=\s*)?['"][wax]|Path{quoted}\)\.(?:write_|unlink|rename|replace|mkdir|touch|chmod|open\(\s*['"][wax])"""
            rf"""|\bos\.(?:remove|unlink|rename|replace|chmod|makedirs|mkdir|rmdir){quoted}|\.(?:save|to_csv|to_excel|to_json){quoted}|copy\w*\([^()]*,\s*f?['"]{place}|\b(?:rmtree|move){quoted}""")


def writes_output(name: str, raw: str, *, named: bool = False) -> bool:
    """Lệnh ghi vào nơi nộp kết quả. named: chỉ tính khi đích ghi được nêu thẳng. Bình thường thì nhắc tới nơi đó mà có ghi tệp nào cũng tính, vì đích hay nằm trong biến."""
    path, text = _parts(name, raw)
    if re.match(r"/app/output\b", path):
        return True
    if "/app/output" not in text:
        return False
    if re.search(_targets("/app/output"), text):
        return True
    if named:
        return False
    stripped = _READONLY_OUTPUT_PY.sub("", _READONLY_OUTPUT_SH.sub("", text))
    return "/app/output" in stripped and bool(re.search(f"{_OPEN_W}|{_TO_FILE}", text))


def _sqlite_writes_app(kept: str) -> bool:
    """Chỉ báo lỗi khi lệnh/mã sqlite3 thực sự mở DB trong /app (ngoài /app/output) ở chế độ ghi."""
    if not (re.search(r"\bsqlite3\b", kept) and re.search(_SQL_WRITES, kept, re.I)):
        return False
    # 1. Lệnh CLI sqlite3 trỏ thẳng vào /app/(?!output) mà không có -readonly
    for cli in re.findall(r"""\bsqlite3\b[^|;&\n]*""", kept):
        if "-readonly" not in cli and re.search(r"""\s['"]?/app/(?!output\b)""", cli):
            return True
    # 2. Python sqlite3.connect(...)
    connects = re.findall(r"""sqlite3\.connect\s*\(([^)]*)\)""", kept)
    if not connects:
        return False
    app_db_mentioned = bool(re.search(r"""/app/(?!output\b)[^\s'"]*\.(?:db|sqlite3?|db3)\b""", kept, re.I))
    for arg in connects:
        if "mode=ro" in arg or ":memory:" in arg:
            continue
        if re.search(r"""['"][^'"]*/tmp/""", arg):
            continue
        if re.search(r"""/app/(?!output\b)""", arg):
            return True
        # Tham số là biến (không phải đường dẫn hằng) và trong mã có đường dẫn DB trong /app/
        if app_db_mentioned and not re.search(r"""^\s*f?['"]""", arg):
            return True
    return False


_APP_VAR_ASSIGN = re.compile(r"""\b([A-Za-z_]\w*)\s*=\s*(?:Path\s*\(\s*)?f?['"]/app/(?!output\b)[^'"]*['"]""")


def _writes_app_var(text: str) -> bool:
    """Bắt biến gán đường dẫn /app/(?!output) rồi gọi ghi/xóa qua biến đó (vd: p = Path('/app/a'); p.write_text(...))."""
    for var in dict.fromkeys(_APP_VAR_ASSIGN.findall(text)):
        ev = re.escape(var)
        if re.search(
            rf"""\b{ev}\.(?:write_text|write_bytes|unlink|rename|replace|chmod|touch|mkdir|open\s*\([^)]*['"][wax])"""
            rf"""|\bopen\s*\(\s*{ev}\s*,\s*(?:mode\s*=\s*)?['"][wax]"""
            rf"""|\bos\.(?:remove|unlink|rename|replace|chmod)\s*\(\s*{ev}\b"""
            rf"""|\.(?:save|to_csv|to_excel|to_json)\s*\(\s*{ev}\b"""
            rf"""|\b(?:rmtree|move)\s*\(\s*{ev}\b|\bcopy\w*\s*\([^,)]+,\s*{ev}\b""",
            text,
        ):
            return True
    return False


def touches_input(name: str, raw: str, *, cwd: str = "/app") -> bool:
    """Lệnh sửa tệp gốc của đề. Bộ chấm có thể kiểm thư mục gốc còn nguyên."""
    place = r"/app/(?!output\b)"
    path, text = _parts(name, raw)
    if re.match(place, path):
        return True
    if cwd == "/app" and not _CD_OUTSIDE_APP.search(text) and _REL_DESTRUCTIVE.search(text):
        return True
    if "/app" not in text and "git" not in text:
        return False
    shell = rf"""\b(?:mv|rmdir|mkdir|touch|chmod|chown|truncate)\b[^|;&\n]*\s['"]?{place}|{_GIT_WRITES}"""
    if re.search(_targets(place) + "|" + shell, text) or _writes_app_var(text):
        return True
    kept = re.sub(r"\bcp\s+[^|;&\n]*|\bcopy\w*\([^()]*\)", "", text)  # chép ra chỗ khác rồi mới sửa thì được
    return _sqlite_writes_app(kept)


def forbidden_code(text: str) -> str | None:
    """Chặn gọi công cụ OCR/ML/LLM cục bộ hoặc docker trái quy định cuộc thi."""
    if not text:
        return None
    cleaned = re.sub(_ONLY_LOOKS, "", text)
    cli_cleaned = _INERT_PY_STR.sub(" '' ", cleaned)
    if re.search(_FORBIDDEN_OCR_CLI, cli_cleaned, re.I):
        return "Bị từ chối: không dùng OCR cục bộ (tesseract/ocrmypdf). Đọc ảnh và PDF bản quét bằng `doc_tai_lieu` hoặc `doc_anh`."
    if re.search(_FORBIDDEN_IMPORT, cleaned, re.I) or re.search(_FORBIDDEN_PIP, cleaned, re.I):
        return "Bị từ chối: không dùng thư viện OCR/ML/LLM ngoài gateway cuộc thi. Đọc ảnh bằng `doc_tai_lieu` hoặc `doc_anh`."
    if re.search(_FORBIDDEN_ML_CLI, cli_cleaned, re.I):
        return "Bị từ chối: không gọi mô hình cục bộ (ollama/vllm) hoặc docker trong container."
    return None


def forbidden_tool(name: str, raw: str) -> str | None:
    """Kiểm lệnh run / write_file có vi phạm quy định không dùng OCR/ML cục bộ hay docker không."""
    _, text = _parts(name, raw)
    return forbidden_code(text)


def has_placeholder(text: str) -> bool:
    """Phát hiện chuỗi đánh dấu rút gọn lịch sử bị model chép nhầm vào tệp hoặc mã."""
    return bool(text and _PLACEHOLDER.search(text))
