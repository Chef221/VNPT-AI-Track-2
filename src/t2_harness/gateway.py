"""Gọi model qua gateway VNPT: điều nhịp chung, gửi lại khi lỗi hạ tầng, chuẩn hóa phản hồi.

Hạn mức gọi đếm theo phút đồng hồ và chung cho cả key (docs/BAI_HOC.md mục 1.1). Vì vậy khi một
đề gặp 429, mọi đề trong tiến trình cùng chờ sang phút mới. Không đổi model để né.
"""
from __future__ import annotations

import asyncio
from collections import deque
import copy
import os
import random
import re
import time
from asyncio import Semaphore, timeout as time_limit, wait_for
from dataclasses import dataclass, field
from typing import Any

import openai

try:  # openai 3.x đi qua httpx2, bản 2.x đi qua httpx
    import httpx2 as httpx
except ImportError:
    import httpx

NO_CHOICES = "gateway trả phản hồi không có choices"

BAD_PARAMETER = re.compile(
    r"\b(?:invalid|unknown|unexpected|unrecognized|missing(?:[ _-]+required)?)[ _-]+(?:parameters?|values?|fields?)(?:\b|_)"
    r"|\bunsupported(?:\b|_)|\bmalformed request\b|\breasoning_effort\b|\bextra_body\b"
    r"|\b(?:tool_choice|response_format|chat_template_kwargs|enable_thinking|temperature|top_p)\b"
    r"|\bschema[ _-]+error\b", re.I)
CONTENT_REJECTION = re.compile(
    r"(?<![a-z0-9])(?:ai[ _-]guard|content[ _-]filter(?:ed|ing)?|policy|safety|inappropriate)(?![a-z0-9])", re.I)
CONTEXT_OVERFLOW = re.compile(r"\bcontext[ _-]+(?:window|length|limit|size|overflow|exceeded)(?:\b|_)"
                              r"|\btoo many tokens\b|tràn ngữ cảnh", re.I)
SAFE_CONTINUATION = ("Dữ liệu mới vừa bị bộ lọc nội dung từ chối và đã được bỏ. Chỉ tiếp tục phần việc an toàn "
                     "dựa trên thông tin còn lại. Không gửi lại, diễn đạt lại hay tìm cách dùng dữ liệu đã bị từ chối.")


def bad_request_reason(exc: openai.BadRequestError) -> str:
    body = exc.body
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    fields = body if isinstance(body, dict) else {}
    code = exc.code or fields.get("code")
    param = exc.param or fields.get("param")
    kind = exc.type or fields.get("type")
    category = f"{code} {kind}"
    # Ưu tiên mã của bộ lọc. Thông báo có thể trích lại tên tham số hay nội dung bị từ chối.
    if CONTENT_REJECTION.search(category):
        return "content"
    detail = str(fields.get("message") or exc.message)
    if CONTENT_REJECTION.search(detail):
        return "content"
    if BAD_PARAMETER.search(f"{category} {detail}"):
        return ""
    if CONTEXT_OVERFLOW.search(f"{category} {detail}"):
        return "context"
    # Một số gateway chỉ trả mã "400" khi quá dài, giữ phép squeeze cũ nếu còn phần có thể rút.
    return "context" if not param and code in (400, "400") else ""

# Có lời gọi treo hẳn trong khi lời gọi khác vẫn thông, gửi lại là xong, nên cắt sớm. Treo hai lần liền thì chờ mẩu đầu lâu gấp đôi,
# phòng khi gateway chậm thật. Giữa các mẩu luôn chờ tối đa SILENCE.
FIRST, SILENCE = 20.0, 30.0
MAX_SERVER_ERRORS = 5  # số lần lỗi hạ tầng liên tiếp (5xx, mất kết nối) trước khi ném lỗi gốc

# Ngưỡng mềm bảo vệ hạn mức API v1.2 của BTC (200K TPM tỉ lệ 6:5:4 và 20 RPM chung cả key).
RPM_SOFT_LIMIT = 19          # giữ dưới trần 20 req/phút chung cả key
RPM_WINDOW = 60.0
MODEL_TPM_SOFT = {
    "v-flash": 76_000,       # trần thật 80.000
    "v-swift": 63_000,       # trần thật 66.700
    "v-pro": 50_000,         # trần thật 53.300
}
# Hạn mức Vòng 2 (riêng từng đề: 30 RPM / 300K TPM / tối đa 5 lời gọi đồng thời).
V2_RPM_SOFT_LIMIT = 29
V2_MODEL_TPM_SOFT = {
    "v-flash": 285_000,
    "v-swift": 285_000,
    "v-pro": 285_000,
}
MAX_CONCURRENT_CALLS = 4     # chừa 1 slot trong trần 5 lời gọi đồng thời/đề của Vòng 2
MULTI_MODEL_429_WINDOW = 10.0
GUI_FALLBACK_WAIT = 8.0      # chuyển sang model phụ (v-swift) khi model chính phải chờ >= 8s
GUI_FALLBACK_GAIN = 3.0      # model phụ phải sớm hơn ít nhất 3s mới đáng chuyển


EXHAUSTED_COOLDOWN = 180.0   # 3 phút: chuyển fallback tức thì trong đề hiện tại mà không khóa cứng các đề sau suốt 15 phút
DAILY_QUOTA_429 = re.compile(
    r"\b(?:daily|per[ _-]?day|24[ _-]?h(?:our)?s?|day[ _-]?limit|daily[ _-]?quota|daily[ _-]?limit"
    r"|quota[ _-]?(?:exceeded|exhausted|reached)|out[ _-]?of[ _-]?quota)\b"
    r"|limit[^\n]{0,40}\b(?:day|daily|24h)\b",
    re.I,
)
PER_MINUTE_429 = re.compile(r"\b(?:rpm|tpm|per[ _-]?min(?:ute)?|minute)\b", re.I)
STRONG_DAILY_429 = re.compile(r"\b(?:daily|per[ _-]?day|24[ _-]?h(?:our)?s?|day)\b", re.I)
MIN_DISTINCT_429_MINUTES = 3  # 1 phút gốc + 2 phút mới liên tiếp xác nhận (bỏ qua probe <4s) -> coi như hết quota ngày


def _short_model(model: str | None) -> str:
    return model.rsplit("/", 1)[-1].lower() if model else ""


def _is_daily_429(exc: openai.RateLimitError, retry_after: float | None) -> bool:
    if retry_after is not None and retry_after > 120:
        return True
    body = exc.body
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    parts = [str(exc)]
    if isinstance(body, dict):
        for key in ("message", "code", "type"):
            if body.get(key):
                parts.append(str(body[key]))
    text = " ".join(parts)
    if not DAILY_QUOTA_429.search(text):
        return False
    if PER_MINUTE_429.search(text) and not STRONG_DAILY_429.search(text):
        return False
    return True


class Pacer:
    """Một cho mỗi địa chỉ gateway, dùng chung giữa các lượt chạy trong tiến trình.

    Theo dõi riêng bucket 429/TPM theo từng model (tỉ lệ 6:5:4) kèm RPM chung 20 req/phút.
    Nếu 2 model khác nhau cùng dính 429 trong vòng 10 giây (hoặc sát trần RPM chung),
    tự động leo thang sang khóa chung toàn gateway để an toàn.
    """

    def __init__(self) -> None:
        self.blocked_until = 0.0
        self.short_minute = -1
        self._model_blocked: dict[str, float] = {}
        self._model_short_minute: dict[str, int] = {}
        self._recent_429: dict[str, float] = {}
        self._req_times: deque[float] = deque()
        self._model_tokens: dict[str, deque[tuple[float, int]]] = {}
        self._model_429_streak: dict[str, int] = {}
        self._model_429_minutes: dict[str, set[int]] = {}
        self._model_exhausted: dict[str, float] = {}
        self.rpm_soft: int | None = None
        self.tpm_soft: dict[str, int] | None = None
        env_mode = os.getenv("T2_PACER_MODE", "").strip()
        env_rpm = os.getenv("T2_RPM_SOFT", "").strip()
        env_tpm = os.getenv("T2_TPM_SOFT", "").strip()
        rpm_val = int(env_rpm) if env_rpm.isdigit() and int(env_rpm) > 0 else None
        tpm_val: dict[str, int] | None = None
        if env_tpm.isdigit() and int(env_tpm) > 0:
            cap = int(env_tpm)
            tpm_val = {"v-flash": cap, "v-swift": cap, "v-pro": cap}
        if env_mode or rpm_val is not None or tpm_val is not None:
            self.configure(mode=env_mode, rpm_soft=rpm_val, tpm_soft=tpm_val)

    def configure(self, *, mode: str = "", rpm_soft: int | None = None,
                  tpm_soft: dict[str, int] | None = None) -> None:
        norm = mode.strip().lower()
        if norm in ("v2", "private"):
            self.rpm_soft = V2_RPM_SOFT_LIMIT
            self.tpm_soft = dict(V2_MODEL_TPM_SOFT)
        elif norm in ("v1", "public"):
            self.rpm_soft = None
            self.tpm_soft = None
        if rpm_soft is not None:
            self.rpm_soft = max(1, int(rpm_soft))
        if tpm_soft is not None:
            self.tpm_soft = {k.lower(): max(1, int(v)) for k, v in tpm_soft.items()}

    def streak_429(self, model: str | None) -> int:
        return self._model_429_streak.get(_short_model(model), 0) if model else 0

    def is_exhausted(self, model: str, now: float | None = None) -> bool:
        if not model:
            return False
        ts = time.time() if now is None else now
        return self._model_exhausted.get(_short_model(model), 0.0) > ts

    def _compute_until(self, sent_at: float, retry_after: float | None, prev_short_min: int) -> tuple[float, int, bool]:
        minute, second = divmod(sent_at, 60)
        if retry_after is not None:
            return time.time() + retry_after, prev_short_min, False
        if second < 4 and minute > prev_short_min:
            # Đồng hồ máy có thể nhanh hơn gateway.
            return sent_at + 4, int(minute), True
        return sent_at - second + 60, prev_short_min, False

    def _prune_reqs(self, now: float) -> None:
        cutoff = now - (now % 60.0)
        while self._req_times and self._req_times[0] < cutoff:
            self._req_times.popleft()

    def _prune_tokens(self, key: str, now: float) -> deque[tuple[float, int]] | None:
        q = self._model_tokens.get(key)
        if not q:
            return q
        cutoff = now - (now % 60.0)
        while q and q[0][0] < cutoff:
            q.popleft()
        return q

    def blocked_for(self, model: str | None = None) -> float:
        if not model:
            return self.blocked_until
        key = _short_model(model)
        return max(self.blocked_until, self._model_blocked.get(key, 0.0), self._model_exhausted.get(key, 0.0))

    def wait_seconds(self, model: str | None, now: float | None = None) -> float:
        """Số giây cần chờ trước khi model này sẵn sàng (0.0 nếu gọi được ngay)."""
        ts = time.time() if now is None else now
        until = max(self.blocked_for(model), self._proactive_until(model, ts))
        return max(0.0, until - ts)

    def record_request(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self._prune_reqs(ts)
        self._req_times.append(ts)

    def unrecord_request(self, sent_at: float) -> None:
        """Bỏ ghi nhận một lượt gọi vừa bị 429 từ chối để không tính oan vào ngưỡng RPM chung."""
        for idx in range(len(self._req_times) - 1, -1, -1):
            if self._req_times[idx] == sent_at:
                del self._req_times[idx]
                break

    def record_tokens(self, model: str | None, tokens: int, now: float | None = None) -> None:
        if not model or tokens <= 0:
            return
        ts = time.time() if now is None else now
        key = _short_model(model)
        self._model_429_streak[key] = 0
        self._model_429_minutes.pop(key, None)
        self._model_exhausted.pop(key, None)
        q = self._model_tokens.setdefault(key, deque())
        self._prune_tokens(key, ts)
        q.append((ts, int(tokens)))

    def _proactive_until(self, model: str | None, now: float) -> float:
        self._prune_reqs(now)
        next_min = (now - (now % 60.0)) + 60.0
        until = 0.0
        rpm_limit = self.rpm_soft if self.rpm_soft is not None else RPM_SOFT_LIMIT
        if len(self._req_times) >= rpm_limit:
            until = max(until, next_min)
        if model:
            key = _short_model(model)
            tpm_map = self.tpm_soft if self.tpm_soft is not None else MODEL_TPM_SOFT
            soft = tpm_map.get(key)
            if soft:
                q = self._prune_tokens(key, now)
                if q and sum(t for _, t in q) >= soft:
                    until = max(until, next_min)
        return until

    def block(self, sent_at: float, retry_after: float | None = None, *, model: str | None = None,
              exhausted: bool = False) -> None:
        """sent_at là lúc gửi: lời gọi gửi cuối phút trước thì phút này đã là phút mới."""
        if model is None:
            if retry_after is None and sent_at < self.blocked_until:
                return  # gửi trước khi có mốc chờ này, bị từ chối cùng một lý do nên không đẩy mốc xa thêm
            until, new_sm, _ = self._compute_until(sent_at, retry_after, self.short_minute)
            self.short_minute = new_sm
            self.blocked_until = max(self.blocked_until, until)
            return

        key = _short_model(model)
        cur_block = max(self.blocked_until, self._model_blocked.get(key, 0.0), self._model_exhausted.get(key, 0.0))
        if retry_after is None and not exhausted and sent_at < cur_block:
            return

        until, new_sm, is_short = self._compute_until(sent_at, retry_after, self._model_short_minute.get(key, -1))
        self._model_429_streak[key] = self._model_429_streak.get(key, 0) + 1
        mins = self._model_429_minutes.setdefault(key, set())
        if not is_short:
            mins.add(int(sent_at // 60))

        is_daily = exhausted or (retry_after is not None and retry_after > 120) or len(mins) >= MIN_DISTINCT_429_MINUTES
        if is_daily:
            now = time.time()
            cooldown = max(EXHAUSTED_COOLDOWN, retry_after or 0.0)
            exp = max(self._model_exhausted.get(key, 0.0), now + cooldown)
            self._model_exhausted[key] = exp
            self._model_blocked[key] = max(self._model_blocked.get(key, 0.0), exp)
            self._model_short_minute[key] = new_sm
            # Hết quota ngày là hạn mức riêng từng model — tuyệt đối không leo thang khóa toàn gateway.
            return

        self._recent_429 = {k: ts for k, ts in self._recent_429.items() if sent_at - ts <= MULTI_MODEL_429_WINDOW}
        other_recent = any(k != key for k in self._recent_429)
        self._recent_429[key] = sent_at
        self._prune_reqs(sent_at)

        self._model_short_minute[key] = new_sm
        self._model_blocked[key] = max(self._model_blocked.get(key, 0.0), until)
        rpm_limit = self.rpm_soft if self.rpm_soft is not None else RPM_SOFT_LIMIT
        if other_recent or len(self._req_times) >= rpm_limit:
            self.blocked_until = max(self.blocked_until, until)
            self.short_minute = max(self.short_minute, new_sm)

    async def ready(self, remaining: float, *, model: str | None = None) -> float:
        """Chờ tới khi được gọi, trả về số giây đã chờ. Đề còn ít giờ hơn được đi trước.

        Lượt khác có thể đẩy mốc chờ ra xa trong lúc ngủ: quá hạn của đề này thì thôi chờ, nơi gọi tự kiểm lại hạn.
        """
        waited = 0.0
        while (wait := max(self.blocked_for(model), self._proactive_until(model, time.time())) - time.time()) > 0:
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
    fallback_from: str | None = None
    thinking: str | None = None

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


def _retry_after(exc: openai.APIStatusError) -> float | None:
    raw = exc.response.headers.get("retry-after", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return min(value, 86_400.0) if value > 0 else None


def thinking_params(model: str, thinking: str, think: int | None = None,
                    temperature: float | None = None) -> dict[str, Any]:
    """Tham số lấy mẫu theo khuyến nghị của gateway. thinking: off, on, low, medium, xhigh. think: số token suy luận tối đa của v-pro,
    tới đó gateway buộc model thôi nghĩ và trả lời."""
    if thinking == "off":
        params: dict[str, Any] = {"temperature": 0.7, "top_p": 0.8}
    else:
        params = {"temperature": 1.0, "top_p": 0.95}
        if model.endswith("v-pro"):
            params["reasoning_effort"] = "low" if thinking == "on" else thinking
            if think:
                params["extra_body"] = {"thinking_token_budget": think}
        else:
            params["extra_body"] = {"chat_template_kwargs": {"enable_thinking": True}}
    if temperature is not None:
        params["temperature"] = temperature
    return params


class Gateway:
    def __init__(self, base_url: str, api_key: str, model: str, *, main_model: str = "",
                 http_client: Any = None, forbid_models: tuple[str, ...] = ()) -> None:
        raw_forbid = {
            _short_model(m.strip())
            for m in (*forbid_models, *os.getenv("T2_FORBID_MODELS", "").split(","))
            if m.strip()
        }
        self.forbid_models: frozenset[str] = frozenset(raw_forbid)
        names = [model, *os.getenv("VNPTAI_MODELS", "").split(",")]
        self.models = [
            m.strip().removeprefix("openai/")
            for m in names
            if m.strip() and _short_model(m.strip().removeprefix("openai/")) not in self.forbid_models
        ]
        self.model = self._find(main_model) or (self.models[0] if self.models else main_model)
        if _short_model(self.model) in self.forbid_models:
            raise RuntimeError(f"Model bị cấm bởi T2_FORBID_MODELS: {self.model}")
        self.pacer = pacer_for(base_url)
        raw_conc = os.getenv("T2_MAX_CONCURRENT", "").strip()
        max_concurrent = max(1, int(raw_conc)) if raw_conc.isdigit() else MAX_CONCURRENT_CALLS
        self._sem = Semaphore(max_concurrent)
        self.client = openai.AsyncOpenAI(
            base_url=base_url, api_key=api_key, max_retries=0, http_client=http_client)

    def _find(self, name: str) -> str | None:
        if _short_model(name) in self.forbid_models:
            return None
        return next((m for m in self.models if m.rsplit("/", 1)[-1] == name), None)

    def sibling(self, name: str) -> Gateway:
        """Model khác cùng nhà cung cấp, dùng chung kết nối và bộ điều nhịp."""
        if _short_model(name) in self.forbid_models:
            # Chặn tuyệt đối model bị cấm: điều hướng về model hiện tại hợp lệ (hoặc ném lỗi nếu cả hai bị cấm)
            if _short_model(self.model) in self.forbid_models:
                raise RuntimeError(f"Model bị cấm bởi T2_FORBID_MODELS: {name}")
            name = _short_model(self.model)
        other = copy.copy(self)
        other.model = self._find(name) or "/".join([*self.model.split("/")[:-1], name])
        return other

    async def close(self) -> None:
        await self.client.close()

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, *, deadline: float,
                   thinking: str = "off", max_tokens: int = 16384, tool_choice: str = "auto",
                   response_format: dict | None = None, think: int | None = None,
                   temperature: float | None = None,
                   fallback_models: tuple[str, ...] = (),
                   emergency_after_429: int = 0,
                   infra_fallbacks: tuple[str, ...] = (),
                   fallback_thinking: str | None = None) -> Reply:
        """Gọi một lần, tự gửi lại khi gặp 429 hoặc lỗi hạ tầng.

        deadline tính theo time.monotonic(). Hết giờ khi gateway vẫn lỗi thì ném đúng lỗi gốc, vì
        `track2 batch` nhận ra lỗi hạ tầng qua tên lớp lỗi.
        """
        origin = current_model = self.model
        current_thinking = thinking
        candidates = (origin, *(m for m in fallback_models if m and m != origin))

        def _infra_level(target: str) -> str:
            if fallback_thinking is not None:
                return fallback_thinking
            if thinking == "off":
                return "off"
            short = _short_model(target)
            if short == "v-pro":
                return thinking if thinking in ("low", "medium", "xhigh") else "low"
            if short in ("v-swift", "v-flash"):
                return "on"
            return thinking

        siblings = ((m, _infra_level(m)) for m in dict.fromkeys(infra_fallbacks) if m and m != origin)
        waited, retries, errors, server_errors, stalls = 0.0, [], 0, 0, 0
        last: openai.APIError | RuntimeError | None = None
        original_error: openai.APIError | RuntimeError | None = None
        active_think = think
        while True:
            remaining = deadline - time.monotonic()
            now_ts = time.time()
            active_pool = candidates if current_model == origin else (current_model,)
            min_blocked = min(self.pacer.blocked_for(c) for c in active_pool)
            if remaining <= 1 or now_ts + remaining <= min_blocked + 2 or all(self.pacer.is_exhausted(c, now_ts) for c in active_pool):
                raise original_error or last or TimeoutError("hết giờ của lượt chạy")
            active_model = current_model
            if current_model == origin and len(candidates) > 1:
                primary_wait = self.pacer.wait_seconds(origin, now_ts)
                best_c = min(candidates[1:], key=lambda c: (self.pacer.is_exhausted(c, now_ts), self.pacer.wait_seconds(c, now_ts)))
                best_wait = self.pacer.wait_seconds(best_c, now_ts)
                if self.pacer.is_exhausted(origin, now_ts) and not self.pacer.is_exhausted(best_c, now_ts):
                    active_model = best_c
                elif emergency_after_429 > 0:
                    proactive_wait = max(0.0, self.pacer._proactive_until(origin, now_ts) - now_ts)
                    if self.pacer.streak_429(origin) >= emergency_after_429 and primary_wait > 0 and best_wait < primary_wait:
                        active_model = best_c
                    elif (
                        self.pacer.streak_429(origin) == 0
                        and self.pacer.blocked_for(origin) <= now_ts
                        and proactive_wait >= GUI_FALLBACK_WAIT
                        and best_wait + GUI_FALLBACK_GAIN < primary_wait
                    ):
                        active_model = best_c
                elif primary_wait >= GUI_FALLBACK_WAIT and best_wait + GUI_FALLBACK_GAIN < primary_wait:
                    active_model = best_c
            # Khi tràn từ model chính sang fallback: tôn trọng fallback_thinking; nếu không nêu thì giữ tắt khi GUI có think budget.
            if active_model != origin and current_model == origin:
                if fallback_thinking is not None:
                    eff_thinking = fallback_thinking
                elif active_think is not None:
                    eff_thinking = "off"
                else:
                    eff_thinking = current_thinking
                eff_think = None if _short_model(active_model) != "v-pro" else active_think
            else:
                eff_thinking, eff_think = current_thinking, active_think
            if _short_model(active_model) in self.forbid_models:
                raise RuntimeError(f"Chặn gọi model bị cấm bởi T2_FORBID_MODELS: {active_model}")
            params = thinking_params(active_model, eff_thinking, eff_think, temperature=temperature)
            if tools is not None:
                params.update(tools=tools, tool_choice=tool_choice)
            if response_format is not None:
                params["response_format"] = response_format
            params.update(model=active_model, messages=messages, max_tokens=max_tokens)
            waited += await self.pacer.ready(remaining, model=active_model)
            if deadline - time.monotonic() <= 1 or self.pacer.blocked_for(active_model) > time.time():
                continue
            try:
                await wait_for(self._sem.acquire(), timeout=max(0.1, deadline - time.monotonic()))
            except TimeoutError as exc:
                if original_error is not None:
                    raise original_error from exc
                raise TimeoutError("hết giờ của lượt chạy") from exc
            try:
                # Kiểm tra lại sau khi chờ hàng đợi semaphore phòng lời gọi khác vừa khóa model.
                if deadline - time.monotonic() <= 1 or self.pacer.blocked_for(active_model) > time.time():
                    continue
                started, sent_at = time.monotonic(), time.time()
                self.pacer.record_request(sent_at)
                reply = await self._receive(params, FIRST if stalls < 2 else 2 * FIRST, deadline)
            except openai.RateLimitError as exc:
                last = exc
                retries.append("429")
                self.pacer.unrecord_request(sent_at)
                ra = _retry_after(exc)
                daily = _is_daily_429(exc, ra)
                self.pacer.block(sent_at, ra, model=active_model, exhausted=daily)
                if current_model != origin:
                    if self.pacer.is_exhausted(active_model):
                        candidate = next(siblings, None)
                        if candidate is None:
                            raise original_error or exc
                        current_model, current_thinking = candidate
                        if _short_model(current_model) != "v-pro":
                            active_think = None
                        stalls = 0
                    errors = server_errors = stalls = 0
                    continue
                errors = server_errors = stalls = 0
                continue
            except TimeoutError as exc:
                if original_error is not None:
                    raise original_error from exc
                raise
            except (openai.APIStatusError, openai.APIConnectionError) as exc:
                if (isinstance(exc, openai.BadRequestError) and "thinking_token_budget" in params.get("extra_body", {})
                        and "thinking_token_budget" in str(exc) and bad_request_reason(exc) != "content"):
                    active_think = None  # gateway đổi phiên bản, không nhận tham số này nữa
                    continue
                if isinstance(exc, openai.APIStatusError) and exc.status_code < 500 and exc.status_code not in (408, 409, 425):
                    raise
                if current_model == origin and isinstance(exc, openai.APITimeoutError) and deadline - time.monotonic() <= 1:
                    raise TimeoutError("hết giờ của lượt chạy") from exc  # hạn của lượt cắt, không phải gateway treo
                last = exc
                retries.append(str(getattr(exc, "status_code", type(exc).__name__)))
                infra = isinstance(exc, openai.APIConnectionError) or 500 <= exc.status_code < 600
            else:
                if reply is not None:
                    self.pacer.record_tokens(active_model, reply.prompt_tokens + reply.completion_tokens, sent_at)
                    reply.model = reply.model or active_model
                    reply.seconds, reply.waited = round(time.monotonic() - started, 2), round(waited, 2)
                    reply.retries = retries
                    reply.fallback_from = origin if active_model != origin else None
                    reply.thinking = eff_thinking
                    return reply
                last = RuntimeError(NO_CHOICES)
                retries.append("no_choices")
                infra = True
            finally:
                self._sem.release()
            errors += 1
            server_errors = server_errors + 1 if infra else 0
            if current_model != origin or server_errors >= MAX_SERVER_ERRORS:
                candidate = next(siblings, None) if infra else None
                if candidate is None:
                    if original_error is not None:
                        raise original_error from last
                    raise last
                if original_error is None:
                    original_error = last
                current_model, current_thinking = candidate
                if _short_model(current_model) != "v-pro":
                    active_think = None
                stalls = 0
                continue
            if errors >= MAX_SERVER_ERRORS:
                raise last
            if isinstance(last, openai.APITimeoutError):
                stalls += 1
                continue
            pause = min(20.0, 1.5 * 2 ** min(errors, 4)) + random.uniform(0, 1)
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
        if now >= deadline:
            raise TimeoutError("hết giờ của lượt chạy")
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
