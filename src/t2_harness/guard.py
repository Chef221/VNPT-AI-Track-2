"""Soi một lời gọi công cụ trước khi chạy: có gửi dữ liệu đi, ghi vào nơi nộp kết quả hay sửa tệp gốc của đề không."""
from __future__ import annotations

import json
import re

_VERB = r"""["']?(?:POST|PUT|PATCH|DELETE)\b"""
_ARGS = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|\\\n|[^|;&\n"'])*"""  # tham số của chính một lệnh, không lấn sang lệnh sau dấu | ; & hay dòng mới
_CURL_SENDS = rf"""[\s"'](?:-[a-zA-Z]*[dFT]|--data|--form|--json|--upload-file|-[a-zA-Z]*X[\s"',]*{_VERB}|--request[=\s"',]+{_VERB})"""
_VALUE = r"""(?<=[\s=(,\[])(["'])(?!-|(?:POST|PUT|PATCH|DELETE)\1)(?:\\.|(?!\1|\bcurl\b).)*\1"""  # chuỗi có nháy không phải cờ hay tên phương thức: cookie, địa chỉ, lệnh con
_HTTP_CALL = (rf"""\b(?:requests|httpx|session|sess|client|http|s)\.(?:post|put|patch|delete)\s*\(|\.request\s*\(\s*(?:method\s*=\s*)?{_VERB}"""
              rf"""|\burlopen\s*\([^)]*\bdata\s*=|\bRequest\s*\([^)]*\b(?:data\s*=|method\s*=\s*{_VERB})|\bweb\.gui\s*\(|\bweb\.py\s+gui\b""")
_ONLY_LOOKS = rf"""\b(?:grep|egrep|fgrep|rg)\b{_ARGS}|\.(?:find|find_all|select|select_one)\([^()]*\)"""  # tìm chữ trong mã nguồn hay trong HTML
_SQL_WRITES = r"\b(?:update\s+\S+\s+set|insert\s+(?:or\s+\w+\s+)?into|delete\s+from|replace\s+into|drop\s+table|alter\s+table|create\s+table)\b"
_GIT_WRITES = (r"\bgit\s+(?:-[Cc]\s+\S+\s+|--?[\w-]+(?:=\S+)?\s+)*(?:commit|add|reset|checkout|switch|merge|rebase|push|pull|stash(?!\s+(?:list|show))|clean|restore|rm|mv"
               r"|cherry-pick|revert|apply|am)\b")
_OPEN_W = r"""open\([^()]*?,\s*(?:mode\s*=\s*)?['"][wax]"""  # open(..., 'w'), không tính open(...) để đọc
_TO_FILE = r"\.(?:save|write_text|write_bytes|to_(?:csv|excel|json|html|xml|parquet|pickle)|copy\w*|dump)\("
_FORBIDDEN_OCR_CLI = r"""(?:^|[\s;|&`("'])(?:tesseract|ocrmypdf)\b"""
_FORBIDDEN_ML_CLI = r"""(?:^|[\s;|&`("'])(?:ollama|vllm)\b|(?:^|[\s;|&`(])docker\s+(?:run|exec|cp|ps|build|images|inspect|logs)\b"""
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
    if re.search(rf"\.post\s*\(|\bmethod\s*=\s*{_VERB}|{_HTTP_CALL}", text, re.I):
        return True
    # Bấm nút qua trình duyệt tự động cũng là gửi, và không có sổ để tránh gửi hai lần.
    return bool(re.search(r"\b(?:playwright|selenium|pyppeteer)\b.*?\.(?:click|press|fill|check|select_option|send_keys|dispatch_event|set_input_files)\(", text, re.I | re.S))


def sends_itself(code: str) -> bool:
    """Chương trình của phiên quyết tự gọi HTTP để gửi. Mảng việc có khóa method là POST thì không tính."""
    return bool(re.search(_HTTP_CALL, code))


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
    return "/app/output" in text and bool(re.search(_targets("/app/output") + ("" if named else f"|{_OPEN_W}|{_TO_FILE}"), text))


def touches_input(name: str, raw: str) -> bool:
    """Lệnh sửa tệp gốc của đề. Bộ chấm có thể kiểm thư mục gốc còn nguyên."""
    place = r"/app/(?!output\b)"
    path, text = _parts(name, raw)
    if re.match(place, path):
        return True
    if "/app" not in text and "git" not in text:
        return False
    shell = rf"""\b(?:mv|rmdir|mkdir|touch|chmod|chown|truncate)\b[^|;&\n]*\s['"]?{place}|{_GIT_WRITES}"""
    if re.search(_targets(place) + "|" + shell, text):
        return True
    kept = re.sub(r"\bcp\s+[^|;&\n]*|\bcopy\w*\([^()]*\)", "", text)  # chép ra chỗ khác rồi mới sửa thì được
    return bool("/app/" in kept and re.search(r"\bsqlite3\b", kept) and re.search(_SQL_WRITES, kept, re.I))


def forbidden_code(text: str) -> str | None:
    """Chặn gọi công cụ OCR/ML/LLM cục bộ hoặc docker trái quy định cuộc thi."""
    if not text:
        return None
    cleaned = re.sub(_ONLY_LOOKS, "", text)
    if re.search(_FORBIDDEN_OCR_CLI, cleaned, re.I):
        return "Bị từ chối: không dùng OCR cục bộ (tesseract/ocrmypdf). Đọc ảnh và PDF bản quét bằng `doc_tai_lieu` hoặc `doc_anh`."
    if re.search(_FORBIDDEN_IMPORT, cleaned, re.I) or re.search(_FORBIDDEN_PIP, cleaned, re.I):
        return "Bị từ chối: không dùng thư viện OCR/ML/LLM ngoài gateway cuộc thi. Đọc ảnh bằng `doc_tai_lieu` hoặc `doc_anh`."
    if re.search(_FORBIDDEN_ML_CLI, cleaned, re.I):
        return "Bị từ chối: không gọi mô hình cục bộ (ollama/vllm) hoặc docker trong container."
    return None


def forbidden_tool(name: str, raw: str) -> str | None:
    """Kiểm lệnh run / write_file có vi phạm quy định không dùng OCR/ML cục bộ hay docker không."""
    _, text = _parts(name, raw)
    return forbidden_code(text)


def has_placeholder(text: str) -> bool:
    """Phát hiện chuỗi đánh dấu rút gọn lịch sử bị model chép nhầm vào tệp hoặc mã."""
    return bool(text and _PLACEHOLDER.search(text))
