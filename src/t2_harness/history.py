"""Lịch sử hội thoại: giữ nguyên khi còn chỗ, chỉ rút gọn kết quả cũ khi sắp chạm giới hạn ngữ cảnh."""
from __future__ import annotations

import base64
import json
import struct
from typing import Any

from .gateway import Reply

CONTEXT = {"v-flash": 128_000, "v-swift": 64_000, "v-pro": 64_000}
SOFT_LIMIT = 70_000
LONG_RESULT, LONG_ARGUMENT = 1_200, 1_000
MAX_SCREENS = 10  # số ảnh màn hình giữ trong lịch sử, mỗi ảnh khoảng 1.000 token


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
            # Giữ ảnh của hai kết quả gần nhất. Kết quả mới nhất luôn giữ đủ, kết quả trước đó chỉ giữ khi tổng không quá nhiều.
            kept = images = 0
            for old in reversed(self.messages):
                if not isinstance(old.get("content"), list):
                    continue
                images += sum(p["type"] == "image_url" for p in old["content"])
                if kept >= 2 or kept and images > MAX_SCREENS:
                    old["content"] = _without_images(old["content"])
                elif old["role"] == "tool":
                    kept += 1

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

    def compact(self, keep: int, images: bool = False) -> bool:
        """Rút gọn mọi kết quả và lệnh dài nằm trước `keep` lượt gần nhất. images: bỏ cả ảnh màn hình trong phần đó."""
        turns = [i for i, m in enumerate(self.messages) if m["role"] == "assistant"]
        if len(turns) <= keep:
            return False
        changed = False
        for i in range(turns[-keep]):
            short = self._shorten(self.messages[i], images)
            if short != self.messages[i]:
                self.messages[i], changed = short, True
        return changed

    def squeeze(self) -> bool:
        """Gateway báo quá dài dù đã ước lượng: rút gọn kết quả cũ, hết cách thì cắt phần giữa của tin dài nhất. False khi không rút được nữa."""
        if self.compact(1, images=True):
            return True
        texts = [m for m in self.messages[1:] if isinstance(m.get("content"), str)]
        longest = max(texts, key=lambda m: len(m["content"]), default={"content": ""})
        text = longest["content"]
        if len(text) < 8_000:
            return False
        keep = len(text) * 7 // 10
        longest["content"] = f"{text[:keep * 3 // 4]}\n[... đã bỏ {len(text) - keep} ký tự ở giữa vì quá dài, đọc lại từ tệp khi cần ...]\n{text[-(keep // 4):]}"
        return True

    def _shorten(self, message: dict[str, Any], images: bool = False) -> dict[str, Any]:
        content = message.get("content")
        if self.screen and isinstance(content, list):  # các ảnh cũ hơn đã bỏ ở add()
            return {**message, "content": _without_images(content)} if images else message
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


def _without_images(parts: list[dict[str, Any]]) -> str:
    return next((p["text"] for p in parts if p["type"] == "text"), "") + " [đã bỏ ảnh khỏi lịch sử]"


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
    return size + sum(len(c["function"]["arguments"]) / 2.5 for c in message.get("tool_calls") or []) + 8


def _shorten_arguments(raw: str) -> str:
    args = json.loads(raw)
    return json.dumps({k: v[:400] + "\n[... đã rút gọn ...]" if isinstance(v, str) and len(v) > 500 else v
                       for k, v in args.items()}, ensure_ascii=False)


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
