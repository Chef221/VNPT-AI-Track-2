"""Nhật ký ATIF `trajectory.json`: ghi lại toàn bộ sau mỗi bước, thay tệp nguyên tử, che key."""
from __future__ import annotations

import base64
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from .gateway import Reply

_IMAGE = re.compile(r"data:image/[\w.+-]+;base64,[a-zA-Z0-9+/=]+", re.I)
_BOUNDARY = r"(?:(?<=\\n)|(?<![A-Za-z0-9_]))"
_CREDENTIAL = re.compile(
    rf"{_BOUNDARY}sk-[\w-]{{6,}}|{_BOUNDARY}Bearer\s+[\w.+/=~-]{{8,}}|(?i:{_BOUNDARY}(?:session|sessionid|csrftoken|access_token|refresh_token)=)[\w.~%-]{{8,}}"
)


class Trace:
    def __init__(self, path: Path, *, agent: dict[str, Any], secret: str, context: Any = None) -> None:
        self.path = path
        self.agent = agent
        self.context = context
        self.steps: list[dict[str, Any]] = []
        self.prompt = self.completion = self.cached = self.reasoning = 0
        self.by_model: dict[str, dict[str, int]] = {}
        self.aborted_attempts: dict[str, int] = {}
        self.stopped_reason: str | None = None
        self.session_id = str(uuid4())
        self._secrets = [s for s in {secret, quote(secret, safe=""),
                                     base64.b64encode(secret.encode()).decode()} if s]

    def add(self, source: str, message: str, **fields: Any) -> dict[str, Any]:
        step = {"step_id": len(self.steps) + 1, "timestamp": datetime.now(timezone.utc).isoformat(),
                "source": source, "message": message, **fields}
        self.steps.append(step)
        return step

    def record_abort(self, reason: str, count: int = 1) -> None:
        """Ghi nhận số lần gọi bị hủy/timeout/lỗi hạ tầng để đo hao hụt ẩn trong final_metrics."""
        if reason and count > 0:
            self.aborted_attempts[reason] = self.aborted_attempts.get(reason, 0) + int(count)

    def add_reply(self, reply: Reply, thinking: str) -> dict[str, Any]:
        """Thêm một phản hồi của model và cộng token vào tổng."""
        self.prompt += reply.prompt_tokens
        self.completion += reply.completion_tokens
        self.cached += reply.cached_tokens or 0
        comp_details = (reply.usage or {}).get("completion_tokens_details") if isinstance(reply.usage, dict) else None
        reasoning = int((comp_details or {}).get("reasoning_tokens") or 0) if isinstance(comp_details, dict) else 0
        self.reasoning += reasoning
        mkey = (reply.model or "unknown").rsplit("/", 1)[-1]
        bucket = self.by_model.setdefault(
            mkey,
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0, "total_tokens": 0},
        )
        bucket["calls"] += 1
        bucket["prompt_tokens"] += reply.prompt_tokens
        bucket["completion_tokens"] += reply.completion_tokens
        bucket["reasoning_tokens"] += reasoning
        bucket["cached_tokens"] += reply.cached_tokens or 0
        bucket["total_tokens"] += reply.prompt_tokens + reply.completion_tokens
        for tag in reply.retries:
            self.record_abort(str(tag))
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
        final_extra: dict[str, Any] = {
            "total_tokens": self.prompt + self.completion,
            "total_reasoning_tokens": self.reasoning,
            "by_model": self.by_model,
        }
        if self.aborted_attempts:
            final_extra["aborted_attempts"] = self.aborted_attempts
            final_extra["total_aborted_attempts"] = sum(self.aborted_attempts.values())
        body = json.dumps({
            "schema_version": "ATIF-v1.8", "session_id": self.session_id, "agent": self.agent, "steps": self.steps,
            "final_metrics": {
                "total_prompt_tokens": self.prompt, "total_completion_tokens": self.completion,
                "total_cached_tokens": self.cached, "total_steps": len(self.steps),
                "extra": final_extra},
            "extra": {"stopped_reason": self.stopped_reason}}, ensure_ascii=False, indent=1)
        body = self.redact(body)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8", errors="replace")
        os.replace(tmp, self.path)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return _CREDENTIAL.sub("[redacted]", _IMAGE.sub("[ảnh]", text))


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError:
        return {"_raw": raw}
    return value if isinstance(value, dict) else {"_raw": raw}
