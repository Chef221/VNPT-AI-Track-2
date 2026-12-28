"""Test offline cho gói 4 tối ưu Vòng 2: temperature=0.2, Pacer V2 + Semaphore(4), verify_llm gating, vendor_lib."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

from t2_harness import agent as agent_mod
from t2_harness import box as box_mod
from t2_harness import decide as decide_mod
from t2_harness import desk as desk_mod
from t2_harness import gateway as gw
from t2_harness import verify as verify_mod
from t2_harness.trace import Trace
from tests.test_desk_offline import CHOT, ask
from tests.test_t2_offline import Base, FakeEnv, KEY, URL, err, ok

PRO = "vnptai-hackathon-2026/v-pro"
SWIFT = "vnptai-hackathon-2026/v-swift"
FLASH = "vnptai-hackathon-2026/v-flash"


class TemperatureAndConcurrencyTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"VNPTAI_MODELS": f"{PRO},{SWIFT},{FLASH}"}))

    async def test_default_temperature_preserved_and_decide_verify_use_0_2(self):
        g_def = self.gateway([ok("a"), ok("b")], model=PRO)
        await g_def.chat([{"role": "user", "content": "1"}], None, deadline=self.clock.monotonic() + 60, thinking="low")
        await g_def.chat([{"role": "user", "content": "2"}], None, deadline=self.clock.monotonic() + 60, thinking="off")
        self.assertEqual(self.requests[0][1]["temperature"], 1.0)
        self.assertEqual(self.requests[1][1]["temperature"], 0.7)

        self.requests.clear()
        g_ver = self.gateway([ok(json.dumps({"dat": True, "loi": []}))], model=PRO)
        trace = Trace(self.root / "tv.json", agent={}, secret=KEY)
        await verify_mod._llm_verify(
            g_ver, trace, instruction="Đề", data="dl", code="x=1", shown="1", snapshot_text="{}", matched=[],
            deadline=self.clock.monotonic() + 200,
        )
        self.assertEqual(self.requests[-1][1]["temperature"], 0.2)
        self.assertEqual(self.requests[-1][1]["max_tokens"], 16384)

        self.requests.clear()
        g_dec = self.gateway([CHOT], model=PRO)
        last = decide_mod._Run(ok=True, files=[f"{decide_mod.STAGE}/app/output/a.json"])
        await decide_mod.decide(
            box_mod.Box(FakeEnv(self.root)), None, g_dec, trace, "Đề", "dl", self.clock.monotonic() + 120, "low", last=last, verify_llm="off",
        )
        self.assertEqual(self.requests[0][1]["temperature"], 0.2)

    def test_pacer_configure_v2_and_v1_and_env(self):
        p = gw.Pacer()
        now = 1_700_000_000.0
        for _ in range(gw.RPM_SOFT_LIMIT):
            p.record_request(now)
        self.assertGreater(p.wait_seconds(PRO, now), 0.0)

        p.configure(mode="v2")
        self.assertEqual(p.rpm_soft, gw.V2_RPM_SOFT_LIMIT)
        self.assertEqual(p.tpm_soft["v-pro"], 285_000)
        self.assertEqual(p.wait_seconds(PRO, now), 0.0)
        p.record_tokens(PRO, 200_000, now)
        self.assertEqual(p.wait_seconds(PRO, now), 0.0)
        p.record_tokens(PRO, 90_000, now)
        self.assertGreater(p.wait_seconds(PRO, now), 0.0)

        p.configure(mode="v1")
        self.assertIsNone(p.rpm_soft)
        self.assertIsNone(p.tpm_soft)
        with mock.patch.object(gw, "RPM_SOFT_LIMIT", 10):
            self.assertGreater(p.wait_seconds(PRO, now), 0.0)

        with mock.patch.dict(os.environ, {"T2_PACER_MODE": "v2"}):
            p_env = gw.Pacer()
        self.assertEqual(p_env.rpm_soft, gw.V2_RPM_SOFT_LIMIT)

    async def test_gateway_semaphore_caps_concurrent_calls_and_releases_on_error(self):
        in_flight = 0
        peak = 0

        class SlowGateway(gw.Gateway):
            async def _receive(self, params, first, deadline):
                nonlocal in_flight, peak
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.05)
                in_flight -= 1
                if params["messages"][0]["content"] == "boom":
                    raise RuntimeError("boom")
                return gw.Reply("ok", [], "stop", "id", params["model"], 1, 1, None, 0.05, 0.0)

        with mock.patch.dict(os.environ, {"T2_MAX_CONCURRENT": "4", "VNPTAI_MODELS": f"{PRO},{SWIFT},{FLASH}"}):
            g = SlowGateway(URL, KEY, PRO)
        g_sib = g.sibling("v-swift")
        self.assertIs(g._sem, g_sib._sem)
        dl = time.monotonic() + 10
        tasks = [
            *(g.chat([{"role": "user", "content": f"ok{i}"}], None, deadline=dl) for i in range(4)),
            *(g_sib.chat([{"role": "user", "content": f"sib{i}"}], None, deadline=dl) for i in range(4)),
        ]
        res = await asyncio.gather(*tasks)
        self.assertEqual(len(res), 8)
        self.assertEqual(peak, 4)

        with self.assertRaises(RuntimeError):
            await g.chat([{"role": "user", "content": "boom"}], None, deadline=dl)
        self.assertEqual(g._sem._value, 4)
        await g.close()


class VerifyLlmGatingTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"VNPTAI_MODELS": f"{PRO},{SWIFT},{FLASH}"}))
        self.stage = self.root / "stage"
        self.out = self.stage / "app" / "output" / "answer.json"
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.write_text('{"ok": true}', encoding="utf-8")

    async def test_non_pro_skips_vpro_layer2_but_keeps_layer1_and_non_pro(self):
        fake_box = box_mod.Box(FakeEnv(self.root))
        trace = Trace(self.root / "vg.json", agent={}, secret=KEY)
        last = decide_mod._Run(code="print(1)")

        # Layer 1 vẫn chặn JSON hỏng dù verify_llm="non_pro" với v-pro
        self.out.write_text("{broken", encoding="utf-8")
        g_pro = self.gateway([ok(json.dumps({"dat": True, "loi": []}))], model=PRO)
        msg_l1 = await verify_mod.verify_before_commit(
            fake_box, g_pro, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300, stage=str(self.stage), plan="/tmp/x", ops="/tmp/y", verify_llm="non_pro",
        )
        self.assertIsNotNone(msg_l1)
        self.assertIn("JSON không hợp lệ", msg_l1)
        self.assertEqual(len(self.requests), 0)

        # JSON hợp lệ + v-pro + non_pro -> bỏ qua Layer 2 (0 call v-swift)
        self.out.write_text('{"ok": true}', encoding="utf-8")
        last.told.clear()
        msg_skip = await verify_mod.verify_before_commit(
            fake_box, g_pro, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300, stage=str(self.stage), plan="/tmp/x", ops="/tmp/y", verify_llm="non_pro",
        )
        self.assertIsNone(msg_skip)
        self.assertEqual(len(self.requests), 0)

        # v-swift + non_pro -> VẪN chạy Layer 2
        g_swift = self.gateway([ok(json.dumps({"dat": True, "loi": []}))], model=SWIFT)
        await verify_mod.verify_before_commit(
            fake_box, g_swift, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300, stage=str(self.stage), plan="/tmp/x", ops="/tmp/y", verify_llm="non_pro",
        )
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.requests[-1][1]["model"].endswith("/v-swift"))

        # v-pro + always -> chạy Layer 2
        last.verified_sig = ""
        await verify_mod.verify_before_commit(
            fake_box, g_pro, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300, stage=str(self.stage), plan="/tmp/x", ops="/tmp/y", verify_llm="always",
        )
        self.assertEqual(len(self.requests), 2)

        # v-swift + off -> bỏ qua Layer 2
        last.verified_sig = ""
        await verify_mod.verify_before_commit(
            fake_box, g_swift, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300, stage=str(self.stage), plan="/tmp/x", ops="/tmp/y", verify_llm="off",
        )
        self.assertEqual(len(self.requests), 2)

    def test_agent_defaults_and_validation(self):
        ag = agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="v-flash")
        self.assertEqual(ag.verify_llm, "non_pro")
        self.assertEqual(ag.pacer_mode, "")
        ag_v2 = agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="v-flash", verify_llm="always", pacer_mode="v2")
        self.assertEqual((ag_v2.verify_llm, ag_v2.pacer_mode), ("always", "v2"))
        with self.assertRaises(ValueError):
            agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="v-flash", verify_llm="bad")
        with self.assertRaises(ValueError):
            agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="v-flash", pacer_mode="bad")

    async def test_verify_direct_respects_off(self):
        g = self.gateway([ok(json.dumps({"dat": True, "loi": []}))], model=FLASH)
        trace = Trace(self.root / "vd.json", agent={}, secret=KEY)
        d = desk_mod.Desk(box_mod.Box(FakeEnv(self.root)), None, g, trace, "Đề", self.clock.monotonic() + 200,
                          decides=False, verify_llm="off")
        self.assertIsNone(await d._verify_direct())
        self.assertEqual(len(self.requests), 0)


class BoxVendorTest(unittest.IsolatedAsyncioTestCase):
    async def test_load_vendor_success_skips_pip_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor_dir = Path(tmp) / "vendor"
            vendor_dir.mkdir()
            (vendor_dir / "marker.py").write_text("OK = 1\n")
            uploaded = []
            cmds = []

            class VendorEnv:
                async def upload_dir(self, local: Path, remote: str) -> None:
                    uploaded.append((local, remote))

            box = box_mod.Box(VendorEnv())

            async def fake_run(cmd, timeout, inline=box_mod.MAX_INLINE):
                cmds.append(cmd)
                return box_mod.Result(0, "python3")

            with mock.patch.dict(os.environ, {"T2_VENDOR_DIR": str(vendor_dir)}), \
                    mock.patch.object(box, "run", side_effect=fake_run):
                card = await box.prepare()
            self.assertEqual(len(uploaded), 1)
            self.assertFalse(any("pip install" in c for c in cmds))
            self.assertIn("thư viện cục bộ", card)

    async def test_load_vendor_failure_quarantines_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor_dir = Path(tmp) / "vendor"
            vendor_dir.mkdir()
            cmds = []

            class VendorEnv:
                async def upload_dir(self, local: Path, remote: str) -> None:
                    pass

            box = box_mod.Box(VendorEnv())

            async def fake_run(cmd, timeout, inline=box_mod.MAX_INLINE):
                cmds.append(cmd)
                if "import openpyxl" in cmd:
                    return box_mod.Result(1, "ModuleNotFoundError")
                return box_mod.Result(0, "ok")

            with mock.patch.dict(os.environ, {"T2_VENDOR_DIR": str(vendor_dir)}), \
                    mock.patch.object(box, "run", side_effect=fake_run):
                await box.prepare()
            self.assertTrue(any("lib.hong." in c for c in cmds))
            self.assertTrue(any("pip install" in c for c in cmds))


class TraceMetricsTest(unittest.TestCase):
    def test_trace_final_metrics_per_model_reasoning_and_aborted_attempts(self):
        """final_metrics.extra ghi đủ tổng theo từng model, total_reasoning_tokens và số lượt hủy/timeout, hợp chuẩn ATIF."""
        from harbor.models.trajectories import Trajectory

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trajectory.json"
            tr = Trace(path, agent={"name": "t2-harness", "version": "1.0.0", "model_name": PRO}, secret=KEY)
            tr.add_reply(
                gw.Reply(
                    "ok1", [], "stop", "r1", PRO, 1000, 400, 0, 5.0, 1.0,
                    retries=["APITimeoutError", "429"],
                    usage={"prompt_tokens": 1000, "completion_tokens": 400, "completion_tokens_details": {"reasoning_tokens": 350}},
                ),
                "low",
            )
            tr.add_reply(
                gw.Reply(
                    "ok2", [], "stop", "r2", SWIFT, 2000, 1300, None, 8.0, 0.0,
                    retries=[],
                    usage={"prompt_tokens": 2000, "completion_tokens": 1300, "completion_tokens_details": {"reasoning_tokens": 1200}},
                ),
                "on",
            )
            tr.record_abort("APIConnectionError")
            tr.save()

            raw = path.read_text(encoding="utf-8")
            Trajectory.model_validate_json(raw)
            data = json.loads(raw)
            extra = data["final_metrics"]["extra"]
            self.assertEqual(extra["total_tokens"], 4700)
            self.assertEqual(extra["total_reasoning_tokens"], 1550)
            self.assertEqual(extra["by_model"]["v-pro"]["calls"], 1)
            self.assertEqual(extra["by_model"]["v-pro"]["reasoning_tokens"], 350)
            self.assertEqual(extra["by_model"]["v-pro"]["total_tokens"], 1400)
            self.assertEqual(extra["by_model"]["v-swift"]["total_tokens"], 3300)
            self.assertEqual(extra["aborted_attempts"], {"APITimeoutError": 1, "429": 1, "APIConnectionError": 1})
            self.assertEqual(extra["total_aborted_attempts"], 3)


if __name__ == "__main__":
    unittest.main()
