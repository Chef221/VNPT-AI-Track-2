"""Test ngoại tuyến cho Hướng 2: Pacer theo từng model (6:5:4 + RPM chung), điều phối 3 tầng và verify max_tokens=16384."""
import json
import unittest
from unittest import mock

try:
    import httpx2 as httpx
except ImportError:
    import httpx

from tests.test_desk_offline import CHOT, FakeWeb, QUYET, ask
from tests.test_t2_offline import Base, PNG, err, ok
from t2_harness import agent as agent_mod, decide, desk, gateway as gw, verify
from t2_harness.trace import Trace
from t2_harness.web import Web


def _ok_tokens(prompt: int, completion: int, content: str = "ok") -> httpx.Response:
    body = {
        "id": "resp-tok",
        "object": "chat.completion",
        "created": 0,
        "model": "v-pro",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": content, "tool_calls": None},
        }],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    return httpx.Response(200, json=body)


class PacerSchedulerTest(Base):
    async def _chat(self, g: gw.Gateway, seconds: float = 560.0):
        return await g.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + seconds,
        )

    async def test_per_model_429_isolation(self):
        """v-pro dính 429 thì v-swift và v-flash vẫn chạy ngay, chỉ v-pro phải chờ sang phút mới."""
        pro = self.gateway([err(429), ok("p")], model="vnptai-hackathon-2026/v-pro")
        swift = self.gateway([ok("s")], model="vnptai-hackathon-2026/v-swift")
        flash = self.gateway([ok("f")], model="vnptai-hackathon-2026/v-flash")

        # Giả lập v-pro dính 429 ở t0 mà không ngủ hết cả lượt bằng cách block trực tiếp qua API mới
        t0 = self.clock.time()
        pro.pacer.block(t0, model="vnptai-hackathon-2026/v-pro")
        self.assertGreater(pro.pacer.blocked_for("vnptai-hackathon-2026/v-pro"), t0)
        self.assertEqual(swift.pacer.blocked_for("vnptai-hackathon-2026/v-swift"), 0.0)
        self.assertEqual(flash.pacer.blocked_for("vnptai-hackathon-2026/v-flash"), 0.0)

        rep_s = await self._chat(swift)
        rep_f = await self._chat(flash)
        self.assertEqual(rep_s.waited, 0.0)
        self.assertEqual(rep_f.waited, 0.0)

        # Gọi v-pro phải chờ sang phút sau
        pro_only = self.gateway([ok("p2")], model="vnptai-hackathon-2026/v-pro")
        rep_p = await self._chat(pro_only)
        self.assertGreater(rep_p.waited, 0.0)

    async def test_multi_model_429_escalation_to_global(self):
        """2 model khác nhau cùng dính 429 trong vòng 10 giây -> leo thang khóa chung toàn gateway."""
        pacer = gw.Pacer()
        t0 = 1_800_000_030.0
        pacer.block(t0, model="vnptai-hackathon-2026/v-pro")
        self.assertEqual(pacer.blocked_until, 0.0)
        pacer.block(t0 + 5.0, model="vnptai-hackathon-2026/v-swift")
        self.assertEqual(pacer.blocked_until, t0 + 30.0)
        self.assertEqual(pacer.blocked_for("vnptai-hackathon-2026/v-flash"), t0 + 30.0)

    async def test_proactive_rpm_pacing(self):
        """Sau 19 request trong phút hiện tại (bắt đầu ở :30), request thứ 20 chờ tới đúng đầu phút sau (:00), rồi request kế tiếp không phải chờ lại."""
        flash = self.gateway([ok("x")] * 21, model="vnptai-hackathon-2026/v-flash")
        for _ in range(gw.RPM_SOFT_LIMIT):
            r = await self._chat(flash)
            self.assertEqual(r.waited, 0.0)
        r20 = await self._chat(flash)
        self.assertGreater(r20.waited, 25.0)
        self.assertLess(r20.waited, 40.0)
        r21 = await self._chat(flash)
        self.assertEqual(r21.waited, 0.0)

    async def test_proactive_per_model_tpm_pacing(self):
        """v-pro vượt ngưỡng mềm 50K TPM thì chỉ v-pro chờ tới đầu phút đồng hồ kế tiếp (:00), v-swift vẫn chạy ngay."""
        pro = self.gateway([_ok_tokens(45_000, 6_000), ok("p2"), ok("p3")], model="vnptai-hackathon-2026/v-pro")
        swift = self.gateway([ok("s1")], model="vnptai-hackathon-2026/v-swift")

        r1 = await self._chat(pro)
        self.assertEqual(r1.waited, 0.0)

        rs = await self._chat(swift)
        self.assertEqual(rs.waited, 0.0)

        r2 = await self._chat(pro)
        self.assertGreater(r2.waited, 25.0)
        self.assertLess(r2.waited, 40.0)

        r3 = await self._chat(pro)
        self.assertEqual(r3.waited, 0.0)

    async def test_wait_seconds_and_gui_fallback_on_429_and_block(self):
        """GUI (fallback_models=(v-swift,)): v-pro 429 hoặc bị block >= 8s thì chuyển ngay sang v-swift, hết hạn tự quay lại v-pro."""
        swift_name = "vnptai-hackathon-2026/v-swift"
        pro_name = "vnptai-hackathon-2026/v-pro"
        pro = self.gateway([ok("p0"), err(429), ok("s1"), ok("s2"), ok("p_back")], model=pro_name)

        # Kiểm tra wait_seconds ban đầu = 0
        self.assertEqual(pro.pacer.wait_seconds(pro_name, self.clock.time()), 0.0)

        # 1. v-pro rảnh -> gọi đúng v-pro
        r0 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            fallback_models=(swift_name,),
        )
        self.assertEqual(r0.waited, 0.0)
        self.assertEqual(self.requests[-1][1]["model"], pro_name)

        # 2. v-pro dính 429 -> chuyển tức thì sang v-swift với waited == 0
        r1 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            fallback_models=(swift_name,),
        )
        self.assertEqual(r1.waited, 0.0)
        self.assertEqual(r1.retries, ["429"])
        self.assertEqual(self.requests[-1][1]["model"], swift_name)
        self.assertGreaterEqual(pro.pacer.wait_seconds(pro_name, self.clock.time()), gw.GUI_FALLBACK_WAIT)

        # 3. v-pro đang bị block -> chọn thẳng v-swift không gọi v-pro
        before_len = len(self.requests)
        r2 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            fallback_models=(swift_name,),
        )
        self.assertEqual(r2.waited, 0.0)
        self.assertEqual(len(self.requests), before_len + 1)
        self.assertEqual(self.requests[-1][1]["model"], swift_name)

        # 4. Sang phút mới (hết block) -> tự quay lại gọi v-pro
        await self.clock.sleep(65.0)
        self.assertEqual(pro.pacer.wait_seconds(pro_name, self.clock.time()), 0.0)
        r3 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            fallback_models=(swift_name,),
        )
        self.assertEqual(r3.waited, 0.0)
        self.assertEqual(self.requests[-1][1]["model"], pro_name)

    async def test_gui_fallback_to_vswift_disables_thinking_and_budget(self):
        """Tràn từ v-pro (thinking='low', think=600) sang v-swift phải tắt thinking và bỏ thinking_token_budget."""
        swift_name = "vnptai-hackathon-2026/v-swift"
        pro_name = "vnptai-hackathon-2026/v-pro"
        pro = self.gateway([err(429), ok("swift_fast")], model=pro_name)
        r = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name,),
        )
        self.assertEqual(r.waited, 0.0)
        self.assertEqual(r.retries, ["429"])
        swift_req = self.requests[-1][1]
        self.assertEqual(swift_req["model"], swift_name)
        self.assertEqual(swift_req["temperature"], 0.7)
        self.assertNotIn("thinking_token_budget", json.dumps(swift_req))
        self.assertNotIn("enable_thinking", json.dumps(swift_req))
        self.assertNotIn("reasoning_effort", swift_req)

    async def test_proactive_tpm_wait_spills_even_with_emergency_after_429(self):
        """emergency_after_429=2: chờ TPM chủ động >= GUI_FALLBACK_WAIT tràn ngay sang v-swift, nhưng < GUI_FALLBACK_WAIT vẫn giữ v-pro."""
        swift_name = "vnptai-hackathon-2026/v-swift"
        pro_name = "vnptai-hackathon-2026/v-pro"
        pro = self.gateway([_ok_tokens(45_000, 6_000), ok("swift_spill"), ok("pro_short_wait"), ok("pro_next_min")], model=pro_name)

        # 1. Ở :30, v-pro ăn 51K tokens -> proactive wait = 30s >= GUI_FALLBACK_WAIT (8s)
        r0 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name,),
            emergency_after_429=2,
            fallback_thinking="off",
        )
        self.assertEqual(self.requests[-1][1]["model"], pro_name)
        self.assertGreaterEqual(pro.pacer.wait_seconds(pro_name, self.clock.time()), gw.GUI_FALLBACK_WAIT)

        # 2. Lượt kế tiếp không ngủ 30s trên v-pro mà tràn ngay sang v-swift (waited == 0)
        r1 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name,),
            emergency_after_429=2,
            fallback_thinking="off",
        )
        self.assertEqual(r1.waited, 0.0)
        self.assertEqual(r1.fallback_from, pro_name)
        self.assertEqual(self.requests[-1][1]["model"], swift_name)
        self.assertEqual(self.requests[-1][1]["temperature"], 0.7)

        # 3. Khi chỉ còn 5s (< GUI_FALLBACK_WAIT=8s) trong phút, vẫn chờ ngắn và giữ v-pro (không tràn)
        await self.clock.sleep(25.0)  # sang :55 -> proactive wait = 5s < 8s
        self.assertLess(pro.pacer.wait_seconds(pro_name, self.clock.time()), gw.GUI_FALLBACK_WAIT)
        r2 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name,),
            emergency_after_429=2,
            fallback_thinking="off",
        )
        self.assertEqual(self.requests[-1][1]["model"], pro_name)
        self.assertGreater(r2.waited, 0.0)

        # 4. Sang phút mới hoàn toàn -> v-pro chạy ngay không chờ
        r3 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name,),
            emergency_after_429=2,
            fallback_thinking="off",
        )
        self.assertEqual(self.requests[-1][1]["model"], pro_name)
        self.assertEqual(r3.waited, 0.0)

    async def test_forbid_models_env_hard_blocks_vpro(self):
        """T2_FORBID_MODELS=v-pro loại v-pro khỏi models/_find, điều hướng sibling('v-pro') sang model hợp lệ và chặn trực tiếp nếu bị ép."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        with mock.patch.dict(
            "os.environ",
            {
                "T2_FORBID_MODELS": "v-pro",
                "VNPTAI_MODELS": f"vnptai-hackathon-2026/v-flash,{swift_name},{pro_name}",
            },
        ):
            g = self.gateway([ok("swift_only")], model=swift_name)
            self.assertTrue(all(not m.endswith("v-pro") for m in g.models))
            self.assertIsNone(g._find("v-pro"))
            self.assertEqual(g.sibling("v-pro").model, swift_name)
            r = await g.chat(
                [{"role": "user", "content": "x"}],
                None,
                deadline=self.clock.monotonic() + 60,
                fallback_models=(pro_name,),
                infra_fallbacks=(pro_name,),
            )
            self.assertEqual(r.content, "swift_only")
            self.assertEqual(self.requests[-1][1]["model"], swift_name)
            with self.assertRaises(RuntimeError):
                gw.Gateway("https://gateway.invalid/v1", "k", pro_name, main_model="v-pro", http_client=self.client([ok("x")]),
                           forbid_models=("v-pro", "v-swift", "v-flash"))

    async def test_daily_429_regex_marks_exhausted_without_global_block(self):
        """429 mang thông điệp hết quota ngày đánh dấu exhausted ngay với cooldown 180s mà không khóa model khác."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        for msg in ("Daily quota exceeded", "Quota exhausted", "limit reached for day"):
            gw._PACERS.clear()
            daily_err = httpx.Response(429, json={"error": {"message": msg, "code": "429"}})
            pro = self.gateway([daily_err, ok("swift_ok")], model=pro_name)

            t_before = self.clock.time()
            r = await pro.chat(
                [{"role": "user", "content": "x"}],
                agent_mod.TOOLS,
                deadline=self.clock.monotonic() + 300,
                fallback_models=(swift_name,),
                emergency_after_429=2,
                fallback_thinking="off",
            )
            self.assertEqual(r.waited, 0.0)
            self.assertTrue(pro.pacer.is_exhausted(pro_name, t_before + 1.0))
            self.assertFalse(pro.pacer.is_exhausted(pro_name, t_before + gw.EXHAUSTED_COOLDOWN + 5.0))
            self.assertEqual(gw.EXHAUSTED_COOLDOWN, 180.0)
            self.assertFalse(pro.pacer.is_exhausted(swift_name, t_before + 1.0))
            self.assertEqual(pro.pacer.blocked_until, 0.0)
            self.assertEqual(self.requests[-1][1]["model"], swift_name)

    async def test_per_minute_and_kong_rate_limit_exceeded_are_not_daily_exhausted(self):
        """Thông điệp Kong 'API rate limit exceeded' và 'Rate limit exceeded per minute' KHÔNG bị nhận nhầm thành hết quota ngày."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        for body in (
            {"message": "API rate limit exceeded"},
            {"error": {"message": "Rate limit exceeded per minute", "code": "429"}},
        ):
            gw._PACERS.clear()
            rpm_err = httpx.Response(429, json=body)
            pro = self.gateway([rpm_err, ok("recovered")], model=pro_name)
            r = await self._chat(pro)
            self.assertEqual(r.retries, ["429"])
            self.assertFalse(pro.pacer.is_exhausted(pro_name, self.clock.time()))

    async def test_daily_429_without_fallback_fails_fast_even_when_remaining_gt_cooldown(self):
        """Không có fallback_models: exhausted (cooldown 180s) vẫn fail-fast tức thì dù remaining=400s > 180s."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        daily_err = httpx.Response(429, json={"error": {"message": "Daily quota exceeded", "code": "429"}})
        pro = self.gateway([daily_err], model=pro_name)
        with self.assertRaises(gw.openai.RateLimitError):
            await self._chat(pro, seconds=400.0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.clock.sleeps, [])
        self.assertTrue(pro.pacer.is_exhausted(pro_name, self.clock.time()))

    async def test_retry_after_gt_120_preserved_and_marks_exhausted(self):
        """Retry-After > 120s được giữ nguyên giá trị và đánh dấu exhausted mà không chờ ngủ 60s từng phút."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        ra_err = err(429, {"retry-after": "3600"})
        pro = self.gateway([ra_err], model=pro_name)

        with self.assertRaises(gw.openai.RateLimitError):
            await self._chat(pro, seconds=300.0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.clock.sleeps, [])
        self.assertTrue(pro.pacer.is_exhausted(pro_name, self.clock.time()))
        self.assertFalse(pro.pacer.is_exhausted(swift_name, self.clock.time()))
        self.assertEqual(pro.pacer.blocked_until, 0.0)

    def test_distinct_clock_minutes_429_trips_exhausted_and_resets_on_success(self):
        """3 phút đồng hồ xác nhận liên tiếp dính 429 trên cùng model -> exhausted không khóa toàn gateway; thành công thì xóa."""
        pacer = gw.Pacer()
        pro = "vnptai-hackathon-2026/v-pro"
        swift = "vnptai-hackathon-2026/v-swift"
        t0 = 1_800_000_030.0
        pacer.block(t0, model=pro)
        self.assertFalse(pacer.is_exhausted(pro, t0))
        # Probe đầu phút (<4s) không tính là phút mới xác nhận
        pacer.block(t0 + 31.0, model=pro)
        self.assertFalse(pacer.is_exhausted(pro, t0 + 31.0))
        pacer.block(t0 + 40.0, model=pro)  # phút thứ 2 xác nhận
        self.assertFalse(pacer.is_exhausted(pro, t0 + 40.0))
        pacer.block(t0 + 100.0, model=pro)  # phút thứ 3 xác nhận -> exhausted
        self.assertTrue(pacer.is_exhausted(pro, t0 + 100.0))
        self.assertEqual(pacer.blocked_until, 0.0)
        self.assertEqual(pacer.blocked_for(swift), 0.0)
        pacer.record_tokens(pro, 500, t0 + 101.0)
        self.assertFalse(pacer.is_exhausted(pro, t0 + 101.0))

    async def test_record_tokens_uses_sent_at_across_minute_boundary(self):
        """Lời gọi gửi cuối phút M và trả xong đầu phút M+1 tính token vào phút M, không gây ngủ oan phút M+1."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        self.clock.offset += 20.0  # :50 của phút M
        clock = self.clock

        class SlowReplyGateway(gw.Gateway):
            async def _receive(self, params, first, deadline):
                await clock.sleep(20.0)  # trả xong ở :10 của phút M+1
                return gw.Reply("ok", [], "stop", "id", params["model"], 48_000, 4_000, None, 20.0, 0.0)

        g = SlowReplyGateway(gw.URL if hasattr(gw, "URL") else "https://gateway.invalid/v1", "k", pro_name,
                             http_client=self.client([ok("x")]))
        await g.chat([{"role": "user", "content": "1"}], None, deadline=self.clock.monotonic() + 300)
        # Hiện đang ở :10 của phút M+1: token của lời gọi phút M phải được prune, chờ = 0s
        self.assertEqual(g.pacer.wait_seconds(pro_name, self.clock.time()), 0.0)
        await g.close()

    async def test_failed_429_does_not_inflate_rpm_escalation(self):
        """Request bị 429 từ chối bị gỡ khỏi bộ đếm RPM nên không kích hoạt khóa chung oan."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        pro = self.gateway([err(429), ok("p")], model=pro_name)
        now = self.clock.time()
        for _ in range(gw.RPM_SOFT_LIMIT - 1):
            pro.pacer.record_request(now)
        # Bị 429 ở đúng lượt thứ RPM_SOFT_LIMIT -> unrecord -> không khóa toàn gateway
        r = await self._chat(pro)
        self.assertEqual(r.retries, ["429"])
        self.assertEqual(pro.pacer.blocked_until, 0.0)
        self.assertEqual(pro.pacer.blocked_for(swift_name), 0.0)

    async def test_semaphore_post_acquire_rechecks_block(self):
        """Coroutine chờ trên semaphore phải kiểm lại blocked_for sau khi acquire để không bắn vào cửa sổ đã bị 429."""
        import asyncio as real_asyncio
        pro_name = "vnptai-hackathon-2026/v-pro"
        seen_after_block = []
        started = real_asyncio.Event()
        release_first = real_asyncio.Event()

        class RaceGateway(gw.Gateway):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._sem = gw.Semaphore(1)
                self.n = 0

            async def _receive(self, params, first, deadline):
                self.n += 1
                if self.n == 1:
                    started.set()
                    await release_first.wait()
                    raise gw.openai.RateLimitError(
                        "429", response=httpx.Response(429, request=httpx.Request("POST", "https://gateway.invalid/v1")), body=None,
                    )
                seen_after_block.append(gw.time.time())
                return gw.Reply("ok", [], "stop", "id", params["model"], 10, 5, None, 0.0, 0.0)

        g = RaceGateway("https://gateway.invalid/v1", "k", pro_name, http_client=self.client([ok("x")]))
        dl = self.clock.monotonic() + 300
        t1 = real_asyncio.create_task(g.chat([{"role": "user", "content": "1"}], None, deadline=dl))
        await started.wait()
        t2 = real_asyncio.create_task(g.chat([{"role": "user", "content": "2"}], None, deadline=dl))
        await real_asyncio.sleep(0)  # t2 đã qua ready() và đang đứng chờ _sem.acquire()
        block_edge = self.clock.time() - (self.clock.time() % 60.0) + 60.0
        release_first.set()
        r1, r2 = await real_asyncio.gather(t1, t2)
        self.assertEqual((r1.content, r2.content), ("ok", "ok"))
        self.assertTrue(all(ts >= block_edge for ts in seen_after_block), seen_after_block)
        await g.close()

    async def test_infra_fallback_paces_and_cascades_on_429_and_honors_thinking(self):
        """Infra fallback sang v-swift: (1) giữ thinking='on' dù có think budget khi fallback_thinking=None; (2) 429 tạm thì chờ, 429 daily thì nhảy tiếp sang v-flash."""
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        flash_name = "vnptai-hackathon-2026/v-flash"
        daily_err = httpx.Response(429, json={"error": {"message": "Daily quota exceeded", "code": "429"}})

        # Case 1: v-pro 503 x5 -> v-swift (thinking=on!) gặp 1 lần 429 tạm -> chờ phút sau thành công
        pro = self.gateway([*[err(503)] * gw.MAX_SERVER_ERRORS, err(429), ok("swift_ok")], model=pro_name)
        r1 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=8000,
            infra_fallbacks=(swift_name, flash_name),
        )
        self.assertEqual(r1.content, "swift_ok")
        self.assertEqual(self.requests[-1][1]["model"], swift_name)
        self.assertEqual(self.requests[-1][1].get("chat_template_kwargs"), {"enable_thinking": True})

        # Case 2: v-pro 503 x5 -> v-swift dính daily 429 -> nhảy tiếp sang v-flash
        self.requests.clear()
        gw._PACERS.clear()
        pro2 = self.gateway([*[err(503)] * gw.MAX_SERVER_ERRORS, daily_err, ok("flash_ok")], model=pro_name)
        r2 = await pro2.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=8000,
            infra_fallbacks=(swift_name, flash_name),
            fallback_thinking="off",
        )
        self.assertEqual(r2.content, "flash_ok")
        self.assertEqual(self.requests[-1][1]["model"], flash_name)
        self.assertEqual(self.requests[-1][1]["temperature"], 0.7)
        self.assertNotIn("chat_template_kwargs", self.requests[-1][1])


class DeskThreeTierRoutingTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(
            "os.environ",
            {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-pro"},
        ))
        work = self.root / "vung tam"
        self.dest = self.root / "dich that"
        self.dest.mkdir()
        self.out = self.dest / "app/output/kq.txt"
        self.enterContext(mock.patch.multiple(
            decide,
            WORK=str(work),
            ROOT=str(self.dest),
            STAGE=str(work / "ra"),
            PLAN=str(work / "viec.json"),
            OPS=str(work / "thao_tac.sh"),
            time=self.clock,
        ))
        self.enterContext(mock.patch.object(desk, "time", self.clock))

        async def keep(*args):
            pass

        async def skip_verify(*args, **kwargs):
            return None

        self.enterContext(mock.patch.object(decide, "_read_replies", keep))
        self.enterContext(mock.patch.object(decide, "_verify_before_commit", skip_verify))
        self.web = FakeWeb()
        self.enterContext(mock.patch.object(Web, "start", return_value=self.web))

    def _run_code(self):
        return ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/kq.txt')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('đúng')\n"
            ),
        )

    async def test_look_uses_vswift_while_reader_stays_vpro(self):
        g = self.gateway([ok("THẤY: PC-1\nDUNG")], model="vnptai-hackathon-2026/v-pro")
        trace = Trace(self.root / "look.json", agent={"name": "t"}, secret="k")
        d = desk.Desk(None, None, g, trace, "", self.clock.monotonic() + 200, decides=False, reasons=True)
        self.assertTrue(d.reader.model.endswith("/v-pro"))
        self.assertTrue(d.checker.model.endswith("/v-swift"))
        res = await d.look(PNG, "PC-1")
        self.assertEqual(res, "")
        self.assertTrue(self.requests[-1][1]["model"].endswith("/v-swift"))

    async def test_look_falls_back_to_vpro_when_no_vswift(self):
        with mock.patch.dict("os.environ", {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro"}):
            g = self.gateway([ok("THẤY: PC-1\nDUNG")], model="vnptai-hackathon-2026/v-pro")
            trace = Trace(self.root / "look2.json", agent={"name": "t"}, secret="k")
            d = desk.Desk(None, None, g, trace, "", self.clock.monotonic() + 200, decides=False, reasons=True)
            self.assertIs(d.checker, d.reader)
            self.assertTrue(d.checker.model.endswith("/v-pro"))

    async def test_three_tier_fallback_pro_swift_flash(self):
        """v-pro lỗi 503 -> rơi sang v-swift (thinking=on) trước; nếu v-swift cũng lỗi 503 -> rơi sang v-flash (thinking=on)."""
        # Case A: v-pro fail -> v-swift succeeds with enable_thinking=True
        trace_a, _ = await self.play(
            [QUYET, *[err(503)] * gw.MAX_SERVER_ERRORS, self._run_code(), CHOT],
            "/app/output/kq.txt",
            flow="quyet",
            max_steps=12,
            time_budget=500,
        )
        self.assertEqual(trace_a["extra"]["stopped_reason"], "finish")
        swift_reqs = [b for _, b in self.requests if b["model"].endswith("/v-swift")]
        self.assertGreaterEqual(len(swift_reqs), 1)
        self.assertEqual(swift_reqs[0].get("chat_template_kwargs"), {"enable_thinking": True})

        # Case B: both v-pro (5x + 1 infra_fallback) and v-swift (5x) fail -> v-flash succeeds with enable_thinking=True
        self.requests.clear()
        trace_b, _ = await self.play(
            [QUYET, *[err(503)] * (gw.MAX_SERVER_ERRORS * 2 + 1), self._run_code(), CHOT],
            "/app/output/kq.txt",
            flow="quyet",
            max_steps=12,
            time_budget=500,
        )
        self.assertEqual(trace_b["extra"]["stopped_reason"], "finish")
        models_b = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertIn("v-pro", models_b)
        self.assertIn("v-swift", models_b)
        flash_quyet = [b for _, b in self.requests if b["model"].endswith("/v-flash")][1:]
        self.assertGreaterEqual(len(flash_quyet), 1)
        self.assertEqual(flash_quyet[0].get("chat_template_kwargs"), {"enable_thinking": True})

    async def test_long_data_clips_for_vswift_fallback(self):
        """Dữ liệu > 75,000 ký tự khi rơi sang tầng 2 v-swift trong Desk._ask được cắt gọn <= 75,000 ký tự."""
        async def huge_gather(*args, **kwargs):
            return "A" * 80_000

        with mock.patch.object(desk, "gather", huge_gather):
            trace, _ = await self.play(
                [QUYET, *[err(503)] * (gw.MAX_SERVER_ERRORS + 1), self._run_code(), CHOT],
                "/app/output/kq.txt",
                flow="quyet",
                max_steps=12,
                time_budget=500,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        swift_reqs = [b for _, b in self.requests if b["model"].endswith("/v-swift")]
        self.assertGreaterEqual(len(swift_reqs), 2)
        swift_user = swift_reqs[-1]["messages"][1]["content"]
        self.assertLess(len(swift_user), 76_000)

    async def test_verify_uses_max_tokens_16384(self):
        g = self.gateway([ok(json.dumps({"dat": True, "loi": []}))], model="vnptai-hackathon-2026/v-flash")
        trace = Trace(self.root / "ver.json", agent={"name": "t"}, secret="k")
        await verify._llm_verify(
            g,
            trace,
            instruction="Đề",
            data="Dữ liệu",
            code="x = 1",
            shown="1",
            snapshot_text="{}",
            matched=[],
            deadline=self.clock.monotonic() + 200,
        )
        req = self.requests[-1][1]
        self.assertTrue(req["model"].endswith("/v-swift"))
        self.assertEqual(req["max_tokens"], 16384)
        self.assertEqual(req.get("chat_template_kwargs"), {"enable_thinking": True})


if __name__ == "__main__":
    unittest.main()
