"""Gọi model qua gateway VNPT: điều nhịp chung, gửi lại khi lỗi hạ tầng, chuẩn hóa phản hồi.

Hạn mức gọi đếm theo phút đồng hồ và chung cho cả key (docs/BAI_HOC.md mục 1.1). Vì vậy khi một
đề gặp 429, mọi đề trong tiến trình cùng chờ sang phút mới. Không đổi model để né.
"""
from __future__ import annotations

import asyncio
import copy
import os
import random
import time
from asyncio import Semaphore
from asyncio import timeout as time_limit
from dataclasses import dataclass, field
from typing import Any

import openai

try:  # openai 3.x đi qua httpx2, bản 2.x đi qua httpx
    import httpx2 as httpx
except ImportError:
    import httpx

NO_CHOICES = "gateway trả phản hồi không có choices"

# Có lời gọi treo hẳn trong khi lời gọi khác vẫn thông, gửi lại là xong, nên cắt sớm. Treo hai lần liền thì chờ mẩu đầu lâu gấp đôi,
# phòng khi gateway chậm thật. Giữa các mẩu luôn chờ tối đa SILENCE.
FIRST, SILENCE = 20.0, 30.0
PARALLEL = 4  # vòng 2 cho mỗi đề 5 lời gọi cùng lúc, quá thì 429. Chừa một chỗ cho lời gọi vừa bị bỏ dở mà gateway chưa kịp đóng
MAX_SERVER_ERRORS = 5  # số lần lỗi hạ tầng liên tiếp (5xx, mất kết nối) trước khi ném lỗi gốc


class Pacer:
    """Một cho mỗi địa chỉ gateway, dùng chung giữa các lượt chạy trong tiến trình."""

    def __init__(self) -> None:
        self.blocked_until = 0.0
        self.short_minute = -1

    def block(self, sent_at: float, retry_after: float | None = None) -> None:
        """sent_at là lúc gửi: lời gọi gửi cuối phút trước thì phút này đã là phút mới."""
        if retry_after is None and sent_at < self.blocked_until:
            return  # gửi trước khi có mốc chờ này, bị từ chối cùng một lý do nên không đẩy mốc xa thêm
        minute, second = divmod(sent_at, 60)
        if retry_after is not None:
            until = time.time() + retry_after
        elif second < 4 and minute > self.short_minute:
            # Đồng hồ máy có thể nhanh hơn gateway.
            self.short_minute = minute
            until = sent_at + 4
        else:
            until = sent_at - second + 60
        self.blocked_until = max(self.blocked_until, until)

    async def ready(self, remaining: float) -> float:
        """Chờ tới khi được gọi, trả về số giây đã chờ. Đề còn ít giờ hơn được đi trước.

        Lượt khác có thể đẩy mốc chờ ra xa trong lúc ngủ: quá hạn của đề này thì thôi chờ, nơi gọi tự kiểm lại hạn.
        """
        waited = 0.0
        while (wait := self.blocked_until - time.time()) > 0:
            if waited and wait + 2 >= remaining - waited:
                break
            wait += 0.3 + min(max(remaining, 0), 600) / 600 * 1.5 + random.uniform(0, 0.2)
            await asyncio.sleep(wait)
            waited += wait
        return waited


_PACERS: dict[str, Pacer] = {}


def pacer_for(base_url: str) -> Pacer:
    return _PACERS.setdefault(base_url.rstrip("/"), Pacer())


@dataclass
class Reply:
    content: str
    tool_calls: list[dict[str, str]]  # {"id", "name", "arguments"}, arguments là chuỗi JSON thô
    finish_reason: str | None
    response_id: str | None
    model: str | None
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int | None
    seconds: float
    waited: float
    retries: list[str] = field(default_factory=list)
    usage: dict | None = None
    thought: str = ""  # chữ suy luận, chỉ dùng để viết tiếp khi phản hồi bị cắt

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


def _retry_after(exc: openai.APIStatusError) -> float | None:
    raw = exc.response.headers.get("retry-after", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 < value <= 120 else None


def thinking_params(model: str, thinking: str, think: int | None = None) -> dict[str, Any]:
    """Tham số lấy mẫu theo khuyến nghị của gateway. thinking: off, on, low, medium, xhigh. think: số token suy luận tối đa của v-pro,
    tới đó gateway buộc model thôi nghĩ và trả lời."""
    if thinking == "off":
        return {"temperature": 0.7, "top_p": 0.8}
    params: dict[str, Any] = {"temperature": 1.0, "top_p": 0.95}
    if model.endswith("v-pro"):
        params["reasoning_effort"] = "low" if thinking == "on" else thinking
        if think:
            params["extra_body"] = {"thinking_token_budget": think}
    else:
        params["extra_body"] = {"chat_template_kwargs": {"enable_thinking": True}}
    return params


class Gateway:
    def __init__(self, base_url: str, api_key: str, model: str, *, main_model: str = "",
                 http_client: Any = None) -> None:
        names = [model, *os.getenv("VNPTAI_MODELS", "").split(",")]
        self.models = [m.strip().removeprefix("openai/") for m in names if m.strip()]
        self.model = self._find(main_model) or (self.models[0] if self.models else main_model)
        self.pacer = pacer_for(base_url)
        self.slots = Semaphore(PARALLEL)
        self.limited: dict[str, int] = {}  # số lần 429 theo model, sibling dùng chung. Đếm cả lời gọi cuối cùng phải bỏ
        self.client = openai.AsyncOpenAI(
            base_url=base_url, api_key=api_key, max_retries=0, http_client=http_client)

    def _find(self, name: str) -> str | None:
        return next((m for m in self.models if m.rsplit("/", 1)[-1] == name), None)

    def sibling(self, name: str) -> Gateway:
        """Model khác cùng nhà cung cấp, dùng chung kết nối và bộ điều nhịp."""
        other = copy.copy(self)
        other.model = self._find(name) or "/".join([*self.model.split("/")[:-1], name])
        return other

    async def close(self) -> None:
        await self.client.close()

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, *, deadline: float,
                   thinking: str = "off", max_tokens: int = 16384, tool_choice: str = "auto",
                   response_format: dict | None = None, think: int | None = None, temperature: float | None = None) -> Reply:
        """Gọi một lần, tự gửi lại khi gặp 429 hoặc lỗi hạ tầng.

        deadline tính theo time.monotonic(). Hết giờ khi gateway vẫn lỗi thì ném đúng lỗi gốc, vì
        `track2 batch` nhận ra lỗi hạ tầng qua tên lớp lỗi.
        """
        params = thinking_params(self.model, thinking, think)
        if temperature is not None:
            params["temperature"] = temperature
        if tools is not None:
            params.update(tools=tools, tool_choice=tool_choice)
        if response_format is not None:
            params["response_format"] = response_format
        waited, retries, server_errors, stalls = 0.0, [], 0, 0
        params.update(model=self.model, messages=messages, max_tokens=max_tokens)
        last: openai.APIError | RuntimeError | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 1 or time.time() + remaining <= self.pacer.blocked_until + 2:
                raise last or TimeoutError("hết giờ của lượt chạy")
            waited += await self.pacer.ready(remaining)
            if deadline - time.monotonic() <= 1 or self.pacer.blocked_until > time.time():
                continue
            try:
                async with self.slots:
                    started, sent_at = time.monotonic(), time.time()
                    reply = await self._receive(params, FIRST if stalls < 2 else 2 * FIRST, deadline)
            except openai.RateLimitError as exc:
                last = exc
                retries.append("429")
                self.limited[self.model] = self.limited.get(self.model, 0) + 1
                self.pacer.block(sent_at, _retry_after(exc))
                continue
            except (openai.APIStatusError, openai.APIConnectionError) as exc:
                if think and "thinking_token_budget" in str(exc):  # gateway đổi phiên bản, không nhận tham số này nữa
                    think = None
                    params.pop("extra_body", None)
                    continue
                if isinstance(exc, openai.APIStatusError) and exc.status_code < 500 and exc.status_code not in (408, 409, 425):
                    raise
                if isinstance(exc, openai.APITimeoutError) and deadline - time.monotonic() <= 1:
                    raise TimeoutError("hết giờ của lượt chạy") from exc  # hạn của lượt cắt, không phải gateway treo
                last = exc
                retries.append(str(getattr(exc, "status_code", type(exc).__name__)))
            else:
                if reply is not None:
                    reply.seconds, reply.waited = round(time.monotonic() - started, 2), round(waited, 2)
                    reply.retries = retries
                    return reply
                last = RuntimeError(NO_CHOICES)
                retries.append("no_choices")
            server_errors += 1
            if server_errors >= MAX_SERVER_ERRORS:
                raise last
            if isinstance(last, openai.APITimeoutError):
                stalls += 1
                continue
            pause = min(20.0, 1.5 * 2 ** server_errors) + random.uniform(0, 1)
            if pause >= deadline - time.monotonic():
                raise last
            await asyncio.sleep(pause)
            waited += pause

    async def _receive(self, params: dict[str, Any], first: float, deadline: float) -> Reply | None:
        """Nhận một phản hồi, coi im lặng quá lâu là gateway treo."""
        try:
            return await self._stream(params, first, deadline)
        except TimeoutError as exc:
            if deadline - time.monotonic() <= 1:
                raise
            raise openai.APITimeoutError(request=httpx.Request("POST", str(self.client.base_url))) from exc

    async def _stream(self, params: dict[str, Any], first: float, deadline: float) -> Reply | None:
        """Nhận phản hồi theo dòng rồi ghép lại. Trả None khi gateway không đưa lựa chọn nào."""
        # Gateway có thể giữ kết nối bằng dòng trống nên hạn đọc của HTTP chưa đủ, phải tự đếm giờ giữa hai mẩu.
        now = time.monotonic()
        until = min(now + first, deadline)
        async with time_limit(until - now):
            stream = await self.client.chat.completions.create(
                stream=True, stream_options={"include_usage": True}, timeout=min(max(first, SILENCE), deadline - now), **params)
        content, thought, calls, slots, finish, usage, answered = [], [], [], {}, None, None, False
        head = (None, None)
        try:
            async with stream:
                chunks = aiter(stream)
                while True:
                    if (now := time.monotonic()) >= deadline:
                        raise TimeoutError("hết giờ của lượt chạy")
                    async with time_limit(min(until, deadline) - now):
                        chunk = await anext(chunks, None)
                    if chunk is None:
                        break
                    until = time.monotonic() + SILENCE
                    head = head if head[0] else (chunk.id, chunk.model)
                    usage = chunk.usage or usage
                    for choice in chunk.choices[:1]:
                        answered, finish = True, choice.finish_reason or finish
                        content.append(choice.delta.content or "")
                        thought.append(getattr(choice.delta, "reasoning_content", None) or "")
                        for part in choice.delta.tool_calls or []:
                            call, name = slots.get(part.index), part.function and part.function.name
                            # Có nơi đánh cùng một số cho mọi lệnh, có nơi đổi mã ở từng mẩu: mã mới kèm tên hàm mới là lệnh khác.
                            if call is None or name and call["name"] and part.id and part.id != call["id"]:
                                call = slots[part.index] = {"id": "", "name": "", "arguments": ""}
                                calls.append((part.index, call))
                            call["id"] = part.id or call["id"]
                            if part.function:
                                call["name"] += part.function.name or ""
                                call["arguments"] += part.function.arguments or ""
        except httpx.TimeoutException as exc:
            raise openai.APITimeoutError(request=stream.response.request) from exc
        except httpx.TransportError as exc:
            raise openai.APIConnectionError(request=stream.response.request) from exc
        except openai.APIError as exc:
            if isinstance(exc, (openai.APIStatusError, openai.APIConnectionError)):
                raise
            raise openai.APIConnectionError(message=str(exc), request=stream.response.request) from exc
        if answered and finish is None:
            raise openai.APIConnectionError(message="phản hồi đứt giữa chừng", request=stream.response.request)
        if not answered:
            return None
        calls = [call for _, call in sorted(calls, key=lambda x: x[0])]
        for i, call in enumerate(calls):
            call["name"] = call["name"].strip()  # v-pro từng trả " xem"
            if not call["id"] or any(call["id"] == other["id"] for other in calls[:i]):
                call["id"] = f"{head[0] or 'call'}_{i}"
        details = getattr(usage, "prompt_tokens_details", None)
        return Reply(
            content="".join(content), thought="".join(thought), finish_reason=finish,
            tool_calls=calls,
            response_id=head[0], model=head[1],
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            cached_tokens=getattr(details, "cached_tokens", None),
            usage=usage.model_dump(exclude_none=True) if usage is not None else None, seconds=0.0, waited=0.0)
