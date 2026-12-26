"""Nhật ký ATIF `trajectory.json`: ghi lại toàn bộ sau mỗi bước, thay tệp nguyên tử, che key."""
from __future__ import annotations

import base64
import errno
import json
import os
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from .gateway import Reply

_IMAGE = re.compile(r"data:image/[\w.+-]+;base64,[a-zA-Z0-9+/=]+", re.I)
_CREDENTIAL = re.compile(r"\bsk-[\w-]{6,}|\bBearer\s+[\w.+/=~-]{8,}")


class Trace:
    def __init__(self, path: Path, *, agent: dict[str, Any], secret: str, context: Any = None) -> None:
        self.path = path
        self.agent = agent
        self.context = context
        self.steps: list[dict[str, Any]] = []
        self.prompt = self.completion = self.cached = 0
        self.stopped_reason: str | None = None
        self.session_id = str(uuid4())
        self._secrets = [s for s in {secret, quote(secret, safe=""),
                                     base64.b64encode(secret.encode()).decode()} if s]

    def add(self, source: str, message: str, **fields: Any) -> dict[str, Any]:
        step = {"step_id": len(self.steps) + 1, "timestamp": datetime.now(timezone.utc).isoformat(),
                "source": source, "message": message, **fields}
        self.steps.append(step)
        return step

    def add_reply(self, reply: Reply, thinking: str) -> dict[str, Any]:
        """Thêm một phản hồi của model và cộng token vào tổng."""
        self.prompt += reply.prompt_tokens
        self.completion += reply.completion_tokens
        self.cached += reply.cached_tokens or 0
        if self.context is not None:
            self.context.n_input_tokens = self.prompt
            self.context.n_output_tokens = self.completion
            self.context.n_cache_tokens = self.cached
        step = self.add(
            "agent", reply.content, model_name=reply.model, llm_call_count=1,
            metrics={"prompt_tokens": reply.prompt_tokens, "completion_tokens": reply.completion_tokens},
            extra={"usage": reply.usage, "response_id": reply.response_id, "finish_reason": reply.finish_reason, "thinking": reply.thinking or thinking,
                   "seconds": reply.seconds, "waited": reply.waited, "retries": reply.retries})
        if reply.cached_tokens is not None:
            step["metrics"]["cached_tokens"] = reply.cached_tokens
        if reply.fallback_from is not None:
            step["extra"]["fallback_from"] = reply.fallback_from
        if reply.tool_calls:
            step["tool_calls"] = [{"tool_call_id": c["id"], "function_name": c["name"],
                                   "arguments": _arguments(c["arguments"])} for c in reply.tool_calls]
        return step

    @staticmethod
    def observe(step: dict[str, Any], call_id: str, content: str, **extra: Any) -> None:
        step.setdefault("observation", {"results": []})["results"].append(
            {"source_call_id": call_id, "content": content, **({"extra": extra} if extra else {})})

    def save(self) -> None:
        if not self.steps:  # dừng ngay lúc mở đề thì nhật ký vẫn phải hợp lệ
            self.add("system", "Harness dừng trước lượt đầu.")
        body = json.dumps({
            "schema_version": "ATIF-v1.8", "session_id": self.session_id, "agent": self.agent, "steps": self.steps,
            "final_metrics": {
                "total_prompt_tokens": self.prompt, "total_completion_tokens": self.completion,
                "total_cached_tokens": self.cached, "total_steps": len(self.steps),
                "extra": {"total_tokens": self.prompt + self.completion}},
            "extra": {"stopped_reason": self.stopped_reason}}, ensure_ascii=False, indent=1)
        body = self.redact(body)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", errors="replace", dir=self.path.parent,
                                    prefix=f".{self.path.name}.", suffix=".tmp", delete=False) as output:
                tmp = Path(output.name)
                output.write(body)
            for attempt in range(8):
                try:
                    os.replace(tmp, self.path)
                except PermissionError:
                    if attempt < 7:
                        time.sleep(0.03 * (attempt + 1))
                else:
                    return
            # Windows đôi khi giữ tệp đích mở theo cách cho ghi nhưng không cho thay tên.
            _write_in_place(self.path, body.encode("utf-8", "replace"))
        except PermissionError:
            pass  # Không làm hỏng cả lượt khi tệp nhật ký đang bị giữ.
        finally:
            if tmp is not None:
                with suppress(FileNotFoundError, PermissionError):
                    tmp.unlink()

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return _CREDENTIAL.sub("[redacted]", _IMAGE.sub("[ảnh]", text))


def _write_in_place(path: Path, body: bytes) -> None:
    """Cập nhật khi đích bị khóa đổi tên, giữ nội dung cũ nếu ghi lỗi."""
    created = False
    try:
        stream = path.open("r+b", buffering=0)
    except FileNotFoundError:
        stream = path.open("x+b", buffering=0)
        created = True
    try:
        with stream:
            previous = stream.read()
            stream.seek(0)
            try:
                if stream.write(body) != len(body):
                    raise OSError(errno.EIO, "short trajectory write")
                stream.truncate()
            except OSError as exc:
                if not created:
                    try:
                        stream.seek(0)
                        if stream.write(previous) != len(previous):
                            raise OSError(errno.EIO, "short trajectory restore")
                        stream.truncate()
                    except OSError as rollback:
                        raise OSError(f"Cannot restore {path}: {rollback}") from exc
                raise
    except OSError:
        if created:
            path.unlink(missing_ok=True)
        raise


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError:
        return {"_raw": raw}
    return value if isinstance(value, dict) else {"_raw": raw}
