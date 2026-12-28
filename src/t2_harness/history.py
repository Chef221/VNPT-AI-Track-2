"""Lịch sử hội thoại: giữ nguyên khi còn chỗ, chỉ rút gọn kết quả cũ khi sắp chạm giới hạn ngữ cảnh."""
from __future__ import annotations

import base64
import json
import re
import struct
from typing import Any

from .gateway import Reply

CONTEXT = {"v-flash": 128_000, "v-swift": 64_000, "v-pro": 64_000}
SOFT_LIMIT = 70_000
LONG_RESULT, LONG_ARGUMENT = 1_200, 1_000


class History:
    def __init__(self, model: str, max_tokens: int, tools: list[dict[str, Any]], *, screen: bool = False) -> None:
        self.screen = screen
        self.context = CONTEXT.get(model.rsplit("/", 1)[-1], 64_000)
        self.max_tokens = max_tokens
        self.soft_limit = min(SOFT_LIMIT, int((self.context - max_tokens) * 0.8))
        self.messages: list[dict[str, Any]] = []
        self.saved: dict[str, str] = {}  # tool_call_id -> tệp giữ bản đầy đủ trong container
        self._tools_size = len(json.dumps(tools, ensure_ascii=False)) / 2.5
        self._ratio = 1.0

    def add(self, message: dict[str, Any], saved: str | None = None) -> None:
        self.messages.append(message)
        if saved:
            self.saved[message["tool_call_id"]] = saved
        if self.screen and message["role"] == "tool" and isinstance(message["content"], list):
            self._fold()

    def _fold(self) -> None:
        """Đề màn hình, vừa có ảnh mới: các lượt trước thành bản ghi chữ ngay sau đề, chỉ lượt này còn nguyên lệnh và ảnh.
        Để nguyên mọi lượt thì model chép lại tọa độ cũ thay vì đo trên ảnh mới, mở nhầm đúng một dòng bốn lần liền."""
        now = max(i for i, m in enumerate(self.messages) if m["role"] == "assistant")
        first, turns = self.messages[1], self.messages[2:now]
        if isinstance(first["content"], list):  # lần gộp đầu
            first = {**first, "content": _text(first["content"]) + "\n\n---\nViệc đã làm tới giờ, cũ trước mới sau:"}
        calls = {c["id"]: c["function"] for m in turns for c in m.get("tool_calls") or []}
        if self.estimate() > self.soft_limit:  # gộp rồi thì fit() hết rút được, nên rút kết quả công cụ dài ngay lúc này
            turns = [self._shorten(m) if m["role"] == "tool" and calls[m["tool_call_id"]]["name"] not in ("man_hinh", "tinh") else m for m in turns]
        lines = [_told(calls[m["tool_call_id"]], _text(m["content"])) if m["role"] == "tool" else "- " + _text(m["content"])
                 for m in turns if not m.get("tool_calls")]
        merged = _prune_folded_tinh("\n".join([first["content"], *lines]))
        self.messages[1:now] = [{**first, "content": merged}]

    def _rough(self) -> float:
        return self._tools_size + sum(_size(m) for m in self.messages)

    def estimate(self) -> int:
        return int(self._rough() * self._ratio)

    def calibrate(self, prompt_tokens: int) -> None:
        """Gọi ngay sau khi có phản hồi, trước khi thêm tin mới: số token thật chỉnh lại phép ước lượng."""
        if prompt_tokens:
            self._ratio = prompt_tokens / self._rough()

    def room(self) -> int:
        """Số token còn được sinh ra mà không vượt ngữ cảnh."""
        return max(1_024, min(self.max_tokens, self.context - self.estimate() - 1_000))

    def fit(self) -> bool:
        """Rút gọn từ cũ tới mới, dừng ngay khi đủ chỗ. Trả True nếu có rút gọn."""
        changed = False
        for keep in (6, 3, 1):
            if self.estimate() <= self.soft_limit:
                break
            changed = self.compact(keep) or changed
        return changed

    def compact(self, keep: int, spare: bool = True) -> bool:
        """Rút gọn mọi kết quả và lệnh dài nằm trước `keep` lượt gần nhất. spare: chừa chương trình của lần `chay` cuối, vì mất nó là phải viết lại từ đầu."""
        turns = [i for i, m in enumerate(self.messages) if m["role"] == "assistant"]
        if len(turns) <= keep:
            return False
        program = max((i for i in turns if any(c["function"]["name"] == "chay" and len(c["function"]["arguments"]) > LONG_ARGUMENT for c in self.messages[i].get("tool_calls") or [])), default=-1)
        changed = False
        for i in range(turns[-keep]):
            if spare and i == program:
                continue
            short = self._shorten(self.messages[i])
            if short != self.messages[i]:
                self.messages[i], changed = short, True
        return changed

    def squeeze(self) -> bool:
        """Gateway báo quá dài dù đã ước lượng: rút gọn kết quả cũ, cắt giữa tin/phần chữ dài nhất hoặc bỏ ảnh cũ nhất (giữ ảnh mới nhất). False khi không rút được nữa."""
        for message in reversed(self.messages):
            if message.pop("reasoning_content", None):
                return True
        if self.compact(1, spare=False):
            return True
        text_targets: list[tuple[int, int | None, int]] = []
        img_locs: list[tuple[int, int]] = []
        for mi in range(1, len(self.messages)):
            content = self.messages[mi].get("content")
            if isinstance(content, str):
                text_targets.append((mi, None, len(content)))
            elif isinstance(content, list):
                for pi, part in enumerate(content):
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text" and isinstance(part.get("text"), str):
                        text_targets.append((mi, pi, len(part["text"])))
                    elif ptype == "image_url":
                        img_locs.append((mi, pi))
        best = max(text_targets, key=lambda x: x[2], default=None)
        if best and best[2] >= 8_000 and (len(img_locs) < 2 or best[2] >= 16_000):
            mi, pi, _ = best
            if pi is None:
                self.messages[mi]["content"] = _trim_text(self.messages[mi]["content"])
            else:
                parts = list(self.messages[mi]["content"])
                parts[pi] = {**parts[pi], "text": _trim_text(parts[pi]["text"])}
                self.messages[mi] = {**self.messages[mi], "content": parts}
            return True
        if len(img_locs) >= 2:
            mi, pi = img_locs[0]
            parts = list(self.messages[mi]["content"])
            note = "[đã bỏ ảnh cũ nhất khỏi lịch sử vì vượt ngữ cảnh]"
            parts[pi] = {"type": "text", "text": note}
            self.messages[mi] = {**self.messages[mi], "content": parts}
            return True
        if best and best[2] >= 8_000:
            mi, pi, _ = best
            if pi is None:
                self.messages[mi]["content"] = _trim_text(self.messages[mi]["content"])
            else:
                parts = list(self.messages[mi]["content"])
                parts[pi] = {**parts[pi], "text": _trim_text(parts[pi]["text"])}
                self.messages[mi] = {**self.messages[mi], "content": parts}
            return True
        return False

    def _shorten(self, message: dict[str, Any]) -> dict[str, Any]:
        content = message.get("content")
        if self.screen and isinstance(content, list):  # ảnh màn hình hiện tại, _fold() mới được bỏ
            return message
        if message["role"] == "tool":
            if isinstance(content, list):
                return {**message, "content": content[0]["text"] + " [đã bỏ ảnh khỏi lịch sử, cần thì mở lại]"}
            if len(content) > LONG_RESULT:
                where = self.saved.get(message["tool_call_id"])
                note = f"bản đầy đủ ở {where}" if where else "chạy lại lệnh nếu cần"
                return {**message, "content": f"{content[:700]}\n[... đã rút gọn, {note} ...]\n{content[-300:]}"}
        if message.get("tool_calls") and any(len(c["function"]["arguments"]) > LONG_ARGUMENT for c in message["tool_calls"]):
            return {**message, "tool_calls": [
                {**c, "function": {**c["function"], "arguments": _shorten_arguments(c["function"]["arguments"])}}
                if c["function"]["name"] != "man_hinh" else c  # ghi_lai là chỗ duy nhất còn giữ thứ đã đọc từ ảnh
                for c in message["tool_calls"]]}
        return message


_FOLD_MARK = "\n\n---\nViệc đã làm tới giờ, cũ trước mới sau:"


def _trim_text(text: str) -> str:
    keep = len(text) * 7 // 10
    last_kl = text.rfind("\nKẾT LUẬN")
    if last_kl == -1 and text.startswith("KẾT LUẬN"):
        last_kl = 0
    if last_kl != -1:
        tail = text[last_kl:]
        if len(tail) <= keep * 3 // 4 and last_kl > keep // 4:
            head_len = max(200, keep - len(tail))
            dropped = last_kl - head_len
            if dropped > 0:
                return f"{text[:head_len]}\n[... đã bỏ {dropped} ký tự ở giữa vì quá dài, đọc lại từ tệp khi cần ...]{tail}"
    return f"{text[:keep * 3 // 4]}\n[... đã bỏ {len(text) - keep} ký tự ở giữa vì quá dài, đọc lại từ tệp khi cần ...]\n{text[-(keep // 4):]}"


def _prune_folded_tinh(content: str) -> str:
    """Sau khi `tinh` trả về KẾT LUẬN, lược bỏ `CHƯƠNG TRÌNH IN RA` và `ghi_lai` dài trước đó, giữ nguyên đề, KẾT LUẬN và 3 bước cuối."""
    if "KẾT LUẬN" not in content or _FOLD_MARK not in content:
        return content
    head, _, body = content.partition(_FOLD_MARK)
    body = body.lstrip("\n")
    if not body.startswith("- "):
        return content
    entries = re.split(r"\n(?=- (?:Ghi lại: |(?:tinh|run|write_file|doc_tai_lieu|web_xem|web_tai|finish|quyet): ))", body)
    tinh_idx = max((i for i, e in enumerate(entries) if "KẾT LUẬN" in e and (e.startswith("- tinh:") or "Kết quả:" in e)), default=-1)
    if tinh_idx == -1:
        return content
    keep_from = min(tinh_idx, max(0, len(entries) - 3))
    out: list[str] = []
    for i, entry in enumerate(entries):
        if "KẾT LUẬN" in entry and "\n\nCHƯƠNG TRÌNH IN RA\n" in entry:
            before, _, after = entry.partition("\n\nCHƯƠNG TRÌNH IN RA\n")
            _, sep, web_tail = after.partition("\n\nPhần gửi trên trang web:")
            entry = before + (sep + web_tail if sep else "")
        if i < keep_from and entry.startswith("- Ghi lại: "):
            ghi_end = entry.find("\n  Các bước đã gọi:")
            if ghi_end != -1 and ghi_end - len("- Ghi lại: ") > 80:
                entry = "- Ghi lại: [đã gộp vào kết luận tinh]" + entry[ghi_end:]
        out.append(entry)
    return f"{head}{_FOLD_MARK}\n" + "\n".join(out)


def _text(content: str | list[dict[str, Any]]) -> str:
    """Phần chữ của một tin, giữ mọi nhãn ảnh và lời nhắc sau ảnh cuối."""
    if isinstance(content, str):
        return content
    parts = [re.sub(r"\n?Ảnh \d+:$", "", p["text"]) for p in content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)]
    return "\n".join(p for p in parts if p)


def _told(call: dict[str, str], result: str) -> str:
    """Một lệnh cũ và kết quả, kể lại bằng chữ. Lệnh màn hình thì không kèm tọa độ, để model không chép lại."""
    if call["name"] != "man_hinh":
        return f"- {call['name']}: {call['arguments'][:LONG_ARGUMENT]}\n  Kết quả: {result}"
    args = json.loads(call["arguments"])
    steps = args.get("buoc") or []
    try:
        steps = json.loads(steps) if isinstance(steps, str) else steps
        done = ", ".join(f"{s['loai']} «{s['chu']}»" if s.get("chu") and s["loai"] in ("go", "go_tiep", "phim", "kiem", "cuon_toi") else s["loai"] for s in steps)
    except (ValueError, TypeError, KeyError, AttributeError):
        done = "chuỗi bước viết sai mẫu"
    result = re.sub(r"^(\d+ \w+) \(\d+,\d+\)| trong khung \(\d+,\d+\)-\(\d+,\d+\)", r"\1", result, flags=re.M)
    return f"- Ghi lại: {args.get('ghi_lai') or ''}\n  Các bước đã gọi: {done}\n  Kết quả: {result}"


def _image_tokens(url: str) -> int:
    try:
        start = url.index(",") + 1
        data = base64.b64decode(url[start:start + 32])
        if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            width, height = struct.unpack_from(">II", data, 16)
        elif data.startswith(b"\xff\xd8"):
            data = base64.b64decode(url[start:])
            i = 2
            while data[i] == 255:
                i += 1
                if data[i] == 255:
                    continue
                if 0xC0 <= data[i] <= 0xCF and data[i] not in (0xC4, 0xC8, 0xCC):  # SOF
                    height, width = struct.unpack_from(">HH", data, i + 4)
                    break
                length, = struct.unpack_from(">H", data, i + 1)
                if length < 2 or data[i] in (217, 218):
                    return 1000
                i += length + 1
            else:
                return 1000
        else:
            return 1000
        return round(width / 32) * round(height / 32) + 2 if width and height else 1000
    except (ValueError, IndexError, struct.error):
        return 1000


def _size(message: dict[str, Any]) -> float:
    content = message.get("content") or ""
    if isinstance(content, list):
        size = sum(_image_tokens(p["image_url"]["url"]) if p["type"] == "image_url" else len(p["text"]) / 2.5
                   for p in content)
    else:
        size = len(content) / 2.5
    size += len(message.get("reasoning_content") or "") / 2.5
    return size + sum(len(c["function"]["arguments"]) / 2.5 for c in message.get("tool_calls") or []) + 8


def _shorten_arguments(raw: str) -> str:
    try:
        args = json.loads(raw)
    except ValueError:
        return raw[:400] + "\n[... đã rút gọn ...]" if len(raw) > 500 else raw
    if not isinstance(args, dict):
        return raw
    short: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) > 500:
            short[k] = v[:400] + "\n[... đã rút gọn ...]"
        elif isinstance(v, (list, dict)):
            dumped = json.dumps(v, ensure_ascii=False)
            short[k] = dumped[:300] + "\n[... đã rút gọn ...]" if len(dumped) > 800 else v
        else:
            short[k] = v
    return json.dumps(short, ensure_ascii=False)


def assistant_message(reply: Reply) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.content}
    if not reply.content and not reply.tool_calls:
        message["content"] = "(phản hồi rỗng)"
    if reply.tool_calls:
        # Gateway từ chối cả lịch sử nếu một tham số cũ không phải JSON object.
        message["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
            "name": c["name"], "arguments": c["arguments"] if _is_object(c["arguments"]) else "{}"}}
            for c in reply.tool_calls]
    return message


def _is_object(raw: str) -> bool:
    try:
        return isinstance(json.loads(raw), dict)
    except ValueError:
        return False
