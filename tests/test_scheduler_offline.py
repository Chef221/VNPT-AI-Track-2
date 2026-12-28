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

        # Case B: both v-pro and v-swift fail -> v-flash succeeds with enable_thinking=True
        self.requests.clear()
        trace_b, _ = await self.play(
            [QUYET, *[err(503)] * (gw.MAX_SERVER_ERRORS * 2), self._run_code(), CHOT],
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

    async def test_long_data_skips_vswift_to_vflash(self):
        """Dữ liệu > 75,000 ký tự phải bỏ qua v-swift (64K ctx) và rơi thẳng xuống v-flash (128K ctx)."""
        async def huge_gather(*args, **kwargs):
            return "A" * 80_000

        with mock.patch.object(desk, "gather", huge_gather):
            trace, _ = await self.play(
                [QUYET, *[err(503)] * gw.MAX_SERVER_ERRORS, self._run_code(), CHOT],
                "/app/output/kq.txt",
                flow="quyet",
                max_steps=12,
                time_budget=500,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        models = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertNotIn("v-swift", models)
        self.assertTrue(models[-1] == "v-flash")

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
