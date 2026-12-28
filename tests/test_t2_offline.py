"""Test ngoại tuyến cho t2_harness: gateway giả qua httpx.MockTransport, container giả chạy bash trong thư mục tạm.

    PYTHONPATH=src $KIT/.venv/bin/python -B -m unittest tests/test_t2_offline.py
"""
import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"  # Harbor nhập LiteLLM.

import openai
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories import Trajectory

try:  # openai 3.x đi qua httpx2, bản 2.x đi qua httpx: thử đúng thư viện SDK đang dùng
    import httpx2 as httpx
except ImportError:
    import httpx

from t2_harness import agent as agent_mod
from t2_harness import box as box_mod
from t2_harness import gateway as gw
from t2_harness import guard
from t2_harness.history import History
from t2_harness.tools import Outcome, execute
from t2_harness.trace import Trace

KEY = "sk-test-0123456789abcdef"
URL = "https://gateway.invalid/v1"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def call(name, args, id="c1"):
    return {"id": id, "type": "function",
            "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}


def ok(content="", calls=None, finish=None, thought=None):
    body = {"id": "resp-1", "object": "chat.completion", "created": 0, "model": "v-flash",
            "choices": [{"index": 0, "finish_reason": finish or ("tool_calls" if calls else "stop"),
                         "message": {"role": "assistant", "content": content, "tool_calls": calls, "reasoning_content": thought}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}
    return httpx.Response(200, json=body)


def err(code, headers=None):
    return httpx.Response(code, json={"error": {"message": "lỗi giả", "code": str(code)}}, headers=headers or {})


def streamed(response):
    """Phản hồi trọn gói của kịch bản được phát lại theo dòng như gateway thật."""
    if response.status_code != 200 or "text/event-stream" in response.headers.get("content-type", ""):
        return response
    body = response.json()
    base = {**{k: body.get(k) for k in ("id", "created", "model")}, "object": "chat.completion.chunk"}
    chunks = []
    for choice in body["choices"]:
        message = choice["message"]
        calls = [{"index": i, **c} for i, c in enumerate(message.get("tool_calls") or [])]
        cut = [{**c, "function": {**c["function"], "arguments": c["function"]["arguments"][:5]}} for c in calls]
        rest = [{"index": c["index"], "function": {"arguments": c["function"]["arguments"][5:]}} for c in calls]
        text = message.get("content") or ""
        thought = [{"reasoning_content": message["reasoning_content"]}] if message.get("reasoning_content") else []
        for delta, finish in (*((d, None) for d in thought), ({"role": "assistant", "content": text[:3], "tool_calls": cut or None}, None),
                              ({"content": text[3:], "tool_calls": rest or None}, choice["finish_reason"])):
            chunks.append({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
    chunks.append({**base, "choices": [], "usage": body.get("usage")})
    lines = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, content=lines.encode(), headers={"content-type": "text/event-stream"})


REAL_SLEEP, LIMIT = asyncio.sleep, asyncio.timeout
FINISH = ok(calls=[call("finish", {"summary": "xong"}, "f")])


class FakeEnv:
    """Đủ hai hàm mà harness dùng. Lệnh do chính test viết, chạy trong thư mục tạm."""

    def __init__(self, root):
        self.root = root

    async def exec(self, command, timeout_sec=None, **_):
        command = command.replace("/app", str(self.root / "app")).replace("/tmp/.X11-unix", str(self.root / "X11"))
        done = await asyncio.to_thread(subprocess.run, ["bash", "-c", command], capture_output=True,
                                       timeout=timeout_sec, cwd=self.root)
        return SimpleNamespace(stdout=done.stdout.decode(errors="replace"), stderr="", return_code=done.returncode)

    async def download_file(self, source, target):
        shutil.copy(source, target)


class Clock:
    """Đồng hồ giả: sleep không chờ thật mà đẩy giờ lên."""

    def __init__(self, start=1_800_000_030.0):  # giây thứ 30 của một phút
        self.offset = 0.0
        self.start, self.real = start, time.monotonic()
        self.sleeps = []

    def time(self):
        return self.start + self.monotonic() - self.real

    def monotonic(self):
        return REAL_MONOTONIC() + self.offset

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.offset += seconds
        await REAL_SLEEP(0)


REAL_MONOTONIC, REAL_SLEEP = time.monotonic, asyncio.sleep


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t2test_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        gw._PACERS.clear()
        self.clock = Clock()
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        fake_asyncio = SimpleNamespace(sleep=self.clock.sleep)
        for target, name, value in ((gw, "time", fake_time), (gw, "asyncio", fake_asyncio),
                                    (agent_mod, "time", fake_time), (box_mod, "OUT_DIR", str(self.root / "out"))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.requests, self.timeouts = [], []

    def client(self, script):
        script = list(script)

        def handle(request):
            self.requests.append((self.clock.time(), json.loads(request.content)))
            self.timeouts.append(request.extensions["timeout"]["read"])
            item = script.pop(0) if len(script) > 1 else script[0]
            if isinstance(item, Exception):
                raise item
            return streamed(item() if callable(item) else item)
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    def gateway(self, script, model="vnptai-hackathon-2026/v-flash"):
        return gw.Gateway(URL, KEY, model, http_client=self.client(script))

    async def play(self, script, instruction="Đề thử", **kwargs):
        """Chạy trọn agent, trả về (trajectory đã kiểm bằng schema Harbor, context)."""
        harness = agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="openai/vnptai-hackathon-2026/v-flash",
                                    **{"flow": "truc_tiep", **kwargs})
        gateway, context = self.gateway(script), AgentContext()
        self.trace_path = self.root / "logs" / "trajectory.json"
        with mock.patch.object(harness, "_connect", lambda: (gateway, KEY)):
            await harness.run(instruction, FakeEnv(self.root), context)
        return self.read_trace(), context

    def read_trace(self):
        text = self.trace_path.read_text(encoding="utf-8")
        self.assertNotIn(KEY, text)
        Trajectory.model_validate_json(text)
        return json.loads(text)


class GatewayTest(Base):
    async def chat(self, gateway, seconds=560, **kwargs):
        return await gateway.chat([{"role": "user", "content": "x"}], agent_mod.TOOLS,
                                  deadline=self.clock.monotonic() + seconds, **kwargs)

    def test_429_dau_phut(self):
        pacer = gw.Pacer()
        for start in (600, 660):
            pacer.block(start + 1)
            self.assertEqual(pacer.blocked_until, start + 5)
            pacer.block(start + 2)  # gửi trước khi có mốc chờ: cùng một lần bị chặn
            self.assertEqual(pacer.blocked_until, start + 5)
            pacer.block(start + 6)
            self.assertEqual(pacer.blocked_until, start + 60)
        pacer.block(724)
        self.assertEqual(pacer.blocked_until, 780)

    async def test_loi_tam_thoi_thi_gui_lai(self):
        for code in (408, 409, 425):
            self.assertEqual((await self.chat(self.gateway([err(code), ok("a")]))).retries, [str(code)])
        with self.assertRaises(openai.NotFoundError):
            await self.chat(self.gateway([err(404), ok("a")]))

    async def test_ghep_lenh_goi(self):
        """Gateway đánh số lệnh gọi mỗi nơi một kiểu: cùng số khác lệnh, đổi mã ở từng mẩu, không có mã, trùng mã."""
        def reply(*parts):
            chunks = [{"choices": [{"index": 0, "delta": {"tool_calls": [p]}, "finish_reason": None}]} for p in parts]
            chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
            base = {"id": "r1", "created": 0, "model": "m", "object": "chat.completion.chunk"}
            return httpx.Response(200, content="".join(f"data: {json.dumps({**base, **c})}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n",
                                  headers={"content-type": "text/event-stream"})
        part = lambda i, id, name, args: {"index": i, "id": id, "function": {"name": name, "arguments": args}}
        for parts, want in (
                ((part(0, "a", "run", "{1"), part(0, "a", None, "}"), part(0, "b", "xem", "{2}")), [("a", "run", "{1}"), ("b", "xem", "{2}")]),
                ((part(0, "a", "run", "{1"), part(0, "z", None, ",2"), part(0, "y", None, "}")), [("y", "run", "{1,2}")]),
                ((part(1, None, " xem", "{2}"), part(0, None, "run", "{1}")), [("r1_0", "run", "{1}"), ("r1_1", "xem", "{2}")]),
                ((part(0, "a", "run", "{1}"), part(1, "a", "xem", "{2}")), [("a", "run", "{1}"), ("r1_1", "xem", "{2}")])):
            got = await self.chat(self.gateway([reply(*parts)]))
            self.assertEqual([(c["id"], c["name"], c["arguments"]) for c in got.tool_calls], want)

    async def test_429_cho_sang_phut_moi(self):
        reply = await self.chat(self.gateway([err(429), ok("a")]))
        self.assertEqual(reply.retries, ["429"])
        first, second = (t for t, _ in self.requests)
        self.assertEqual(int(second // 60), int(first // 60) + 1)
        self.assertLess(second % 60, 3)

    async def test_429_co_retry_after(self):
        await self.chat(self.gateway([err(429, {"retry-after": "7"}), ok("a")]))
        first, second = (t for t, _ in self.requests)
        self.assertGreaterEqual(second - first, 7)
        self.assertLess(second - first, 10)

    async def test_429_chan_ca_luot_khac_va_doi_model_khong_ne(self):
        await self.chat(self.gateway([err(429), ok("a")]))
        flash = self.gateway([err(429), ok("a")])
        pro = self.gateway([ok("b")], model="vnptai-hackathon-2026/v-pro")
        self.assertIs(flash.pacer, pro.pacer)
        flash.pacer.block(self.clock.time())
        reply = await self.chat(pro)
        self.assertGreater(reply.waited, 0)

    async def test_429_keo_dai_nem_dung_loai_loi(self):
        with self.assertRaises(openai.RateLimitError):
            await self.chat(self.gateway([err(429)]), seconds=150)
        self.assertEqual(len(self.requests), 5)  # Hai phút mới, mỗi phút thêm một lần thử sớm.

    async def test_moc_cho_bi_day_xa_trong_luc_ngu(self):
        """Lượt khác nhận 429 lúc đề này đang ngủ: mốc mới quá hạn thì dừng ngay, không ngủ thêm một phút."""
        gateway = self.gateway([ok("a")])
        gateway.pacer.block(self.clock.time())
        real, start = self.clock.sleep, self.clock.time()

        async def sleep(seconds):
            await real(seconds)
            gateway.pacer.block(self.clock.time() + 60)
        with mock.patch.object(gw.asyncio, "sleep", sleep), self.assertRaises(TimeoutError):
            await self.chat(gateway, seconds=70)
        self.assertLess(self.clock.time() - start, 70)
        self.assertFalse(self.requests)

    async def test_bi_chan_qua_han_thi_khong_ngu_qua_gio(self):
        gateway = self.gateway([ok("a")])
        gateway.pacer.block(self.clock.time())
        with self.assertRaises(TimeoutError):
            await self.chat(gateway, seconds=10)
        self.assertEqual(self.clock.sleeps, [])

    async def test_500_va_timeout_thi_gui_lai(self):
        reply = await self.chat(self.gateway([err(500), err(503), httpx.ReadTimeout("chậm"), ok("a")]))
        self.assertEqual(reply.retries, ["500", "503", "APITimeoutError"])
        self.assertEqual([int(s) for s in self.clock.sleeps], [3, 6])

    async def test_treo_nhung_van_giu_ket_noi(self):
        """Gateway chỉ gửi dòng trống giữ kết nối: hạn đọc của HTTP không cắt được, harness phải tự đếm giờ."""
        async def beats():
            while True:
                yield b": giu\n\n"
                await REAL_SLEEP(0.01)

        held = httpx.Response(200, content=beats(), headers={"content-type": "text/event-stream"})
        with mock.patch.object(gw, "time_limit", lambda seconds: LIMIT(min(seconds, 0.5))):  # đủ rộng để máy bận vẫn kịp trả lời thật
            reply = await self.chat(self.gateway([held, ok("a")]))
        self.assertEqual((reply.content, reply.retries), ("a", ["APITimeoutError"]))
        self.assertEqual(self.clock.sleeps, [])

    async def test_loi_goi_treo_thi_bo_som_va_cho_lau_hon_o_lan_sau(self):
        hang = httpx.ReadTimeout("treo")
        with mock.patch.object(gw, "time_limit", wraps=LIMIT) as limit:
            await self.chat(self.gateway([hang, hang, hang, ok("a")]))
        self.assertEqual([round(c.args[0]) for c in limit.call_args_list[:4]], [20, 20, 40, 40])
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.timeouts, [30, 30, 40, 40])
        self.timeouts.clear()
        await self.chat(self.gateway([ok("a")]), seconds=20)
        self.assertLessEqual(self.timeouts[0], 20)

    async def test_im_lang_sau_mau_dau_o_lan_gui_thu_tu(self):
        async def stalled():
            yield streamed(ok("abcde")).content.split(b"\n\n")[0] + b"\n\n"
            raise httpx.ReadTimeout("treo giữa chừng")

        hang = httpx.ReadTimeout("treo")
        partial = httpx.Response(200, content=stalled(), headers={"content-type": "text/event-stream"})
        with mock.patch.object(gw, "time_limit", wraps=LIMIT) as limit:
            reply = await self.chat(self.gateway([hang, hang, hang, partial, ok("b")]))
        self.assertEqual(round(limit.call_args_list[5].args[0]), gw.SILENCE)
        self.assertEqual(reply.content, "b")

    async def test_mau_dau_tinh_ca_thoi_gian_cho_header(self):
        def slow_header():
            self.clock.offset += 8
            return ok("abcde")

        with mock.patch.object(gw, "time_limit", wraps=LIMIT) as limit:
            await self.chat(self.gateway([slow_header]))
        self.assertEqual([round(c.args[0]) for c in limit.call_args_list[:3]], [20, 12, 30])

    async def test_het_gio_cua_luot_khong_bao_thanh_loi_gateway(self):
        def cut():
            self.clock.offset += 30
            raise httpx.ReadTimeout("hạn của lượt")
        with self.assertRaises(TimeoutError):
            await self.chat(self.gateway([cut]), seconds=30)

    async def test_dut_giua_chung_thi_gui_lai(self):
        """Dòng phản hồi ngừng khi chưa có finish_reason thì không được dùng phần dở."""
        whole = streamed(ok(calls=[call("run", {"command": "ls -la"})])).content.split(b"\n\n")
        cut = httpx.Response(200, content=whole[0] + b"\n\n", headers={"content-type": "text/event-stream"})
        broken = httpx.Response(200, content=b'data: {"error": {"message": "engine"}}\n\n',
                                headers={"content-type": "text/event-stream"})
        reply = await self.chat(self.gateway([cut, broken, ok(calls=[call("run", {"command": "ls -la"})])]))
        self.assertEqual(json.loads(reply.tool_calls[0]["arguments"]), {"command": "ls -la"})
        self.assertEqual(reply.retries, ["APIConnectionError", "APIConnectionError"])
        self.assertTrue(self.requests[0][1]["stream_options"]["include_usage"])

    async def test_500_keo_dai_nem_loi_goc(self):
        with self.assertRaises(openai.InternalServerError):
            await self.chat(self.gateway([err(500)]))
        self.assertEqual(len(self.requests), gw.MAX_SERVER_ERRORS)

    async def test_choices_rong_coi_la_loi_ha_tang(self):
        empty = httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m", "choices": []})
        self.assertEqual((await self.chat(self.gateway([empty, ok("a")]))).content, "a")

    async def test_400_khong_gui_lai(self):
        with self.assertRaises(openai.BadRequestError):
            await self.chat(self.gateway([err(400)]))
        self.assertEqual(len(self.requests), 1)

    async def test_tham_so_suy_luan(self):
        await self.chat(self.gateway([ok("a")]), thinking="on")
        await self.chat(self.gateway([ok("a")], model="vnptai-hackathon-2026/v-pro"), thinking="low")
        await self.chat(self.gateway([ok("a")]))
        flash, pro, off = (body for _, body in self.requests)
        self.assertEqual(flash["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual((pro["reasoning_effort"], pro["temperature"]), ("low", 1.0))
        self.assertNotIn("chat_template_kwargs", off)
        self.assertEqual((off["temperature"], off["top_p"]), (0.7, 0.8))

    async def test_tran_suy_luan(self):
        """Đặt được số token suy luận tối đa cho v-pro. Gateway đổi phiên bản không nhận tham số đó nữa thì gọi lại không kèm nó."""
        pro = "vnptai-hackathon-2026/v-pro"
        refused = httpx.Response(400, json={"error": {"message": "Unknown field: thinking_token_budget"}})
        await self.chat(self.gateway([ok("a")], model=pro), thinking="low", think=700)
        await self.chat(self.gateway([ok("a")], model=pro), thinking="off", think=700)
        reply = await self.chat(self.gateway([refused, ok("b")], model=pro), thinking="low", think=700)
        self.assertEqual(reply.content, "b")
        self.assertEqual([body.get("thinking_token_budget") for _, body in self.requests], [700, None, 700, None])


class AgentTest(Base):
    @mock.patch.dict(os.environ, VNPTAI_MODELS=" , openai/a/v-flash-x, b/v-flash , openai/c/v-pro,d/v-pro")
    async def test_chon_model(self):
        conn = SimpleNamespace(resolved_base_url=URL, api_key=KEY, model_id="openai/e/v-swift")
        for name, main, expected in (("openai/h/v-swift", {}, "b/v-flash"),
                                     ("h/v-pro", {"main_model": "v-pro"}, "h/v-pro"),
                                     (None, {"main_model": "khac"}, "e/v-swift")):
            agent = agent_mod.T2Agent(logs_dir=self.root, model_name=name, **main)
            with mock.patch.object(type(agent), "model_connection", conn, create=True):
                gateway, _ = agent._connect()
            await gateway.close()
            self.assertEqual(gateway.model, expected)
            self.assertEqual(gateway.sibling("v-pro").model, "h/v-pro" if name == "h/v-pro" else "c/v-pro")
            self.assertEqual(gateway.sibling("m").model, expected.split("/")[0] + "/m")

    async def test_prompt(self):
        await self.play([ok("print(1)"), FINISH])
        messages = self.requests[-1][1]["messages"]
        self.assertIn("quy chế trao quyền cho người viết", messages[0]["content"])
        self.assertIn("Mã viết trong lời không được chạy", messages[-1]["content"])

    async def test_cache(self):
        replies = []
        for cached in (12, None, 0):
            body = ok().json()
            body["usage"]["prompt_tokens_details"] = None if cached is None else {"cached_tokens": cached}
            replies.append(httpx.Response(200, json=body))
        trace, context = await self.play([*replies, FINISH])
        steps = [s for s in trace["steps"] if s["source"] == "agent"]
        self.assertEqual(steps[0]["extra"]["usage"], replies[0].json()["usage"])
        self.assertNotIn("prompt_tokens_details", steps[1]["extra"]["usage"])
        self.assertNotIn("cached_tokens", steps[1]["metrics"])
        self.assertEqual(steps[2]["metrics"]["cached_tokens"], 0)
        self.assertEqual((context.n_cache_tokens, trace["final_metrics"]["total_cached_tokens"]), (12, 12))

    async def test_loi_gateway_sau_khi_thong(self):
        for code, name in ((400, "BadRequestError"), (401, "AuthenticationError"), (403, "PermissionDeniedError"),
                           (404, "NotFoundError"), (503, "InternalServerError"), (429, "RateLimitError")):
            trace, _ = await self.play([ok(), err(code)])
            self.assertEqual(trace["extra"]["stopped_reason"], "gateway:" + name)

    async def test_treo_va_thieu_choices(self):
        empty = httpx.Response(200, json={**ok().json(), "choices": []})
        for broken, name in ((httpx.ReadTimeout("treo"), "APITimeoutError"), (empty, "RuntimeError")):
            with self.assertRaises(openai.APIConnectionError) as caught:
                await self.play([broken])
            exc = caught.exception
            self.assertIs(type(exc), openai.APIConnectionError)
            self.assertEqual(exc.request.method, "POST")
            self.assertEqual(type(exc.__cause__).__name__, name)
            self.assertEqual(self.read_trace()["extra"]["stopped_reason"], "error:" + name)
            trace, _ = await self.play([ok(), broken])
            self.assertEqual(trace["extra"]["stopped_reason"], "gateway:" + name)

    async def test_khong_nuot_loi(self):
        reply = gw.Reply("", [], "stop", None, None, 1, 1, None, 0, 0)
        for exc in (RuntimeError("lỗi khác"), asyncio.CancelledError()):
            with mock.patch.object(gw.Gateway, "chat", side_effect=[reply, exc]), self.assertRaises(type(exc)):
                await self.play([])

    async def test_tron_luot(self):
        out = self.root / "kq.txt"
        trace, context = await self.play([
            ok("Xem trước", [call("run", {"command": f"printf 'Kết quả' > {out}; cat {out}"}, "a"),
                             call("run", {"command": "echo hai"}, "b")]), FINISH])
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(out.read_text(), "Kết quả")
        step = trace["steps"][2]
        self.assertEqual([r["source_call_id"] for r in step["observation"]["results"]], ["a", "b"])
        self.assertIn("Kết quả", step["observation"]["results"][0]["content"])
        self.assertEqual(step["extra"]["response_id"], "resp-1")
        self.assertEqual((context.n_input_tokens, context.n_output_tokens), (200, 20))

    async def test_lenh_loi_thi_bo_lenh_sau(self):
        mark = self.root / "khong_duoc_co"
        trace, _ = await self.play([
            ok(calls=[call("run", {"command": "exit 3"}, "a"), call("run", {"command": f"touch {mark}"}, "b")]), FINISH])
        self.assertFalse(mark.exists())
        results = trace["steps"][2]["observation"]["results"]
        self.assertIn("exit=3", results[0]["content"])
        self.assertEqual(results[1]["content"], agent_mod.SKIPPED)

    async def test_phan_hoi_bi_cat_thi_khong_chay(self):
        mark = self.root / "khong_duoc_co"
        trace, _ = await self.play(
            [ok("", [call("run", {"command": f"touch {mark}"})], finish="length"), FINISH], thinking="on")
        self.assertFalse(mark.exists())
        self.assertNotIn("chat_template_kwargs", self.requests[1][1])
        self.assertEqual(self.requests[1][1]["messages"][-1]["content"], agent_mod.TRUNCATED)
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")

    async def test_json_tham_so_hong(self):
        await self.play([ok(calls=[call("run", '{"command": "echo')]), FINISH])
        messages = self.requests[1][1]["messages"]
        self.assertIn("không phải JSON", messages[-1]["content"])
        self.assertEqual(messages[-2]["tool_calls"][0]["function"]["arguments"], "{}")

    async def test_chi_tra_chu_va_tra_rong(self):
        await self.play([ok("Đã xong."), ok(""), FINISH])
        self.assertEqual([b["tool_choice"] for _, b in self.requests], ["auto", "required", "required"])
        self.assertEqual(self.requests[2][1]["messages"][-2]["content"], "(phản hồi rỗng)")

    async def test_cong_cu_la_va_thieu_tham_so(self):
        trace, _ = await self.play([ok(calls=[call("xoa_het", {})]), ok(calls=[call("run", {})]), FINISH])
        self.assertIn("Không có công cụ", trace["steps"][2]["observation"]["results"][0]["content"])
        self.assertIn("Thiếu tham số", trace["steps"][3]["observation"]["results"][0]["content"])

    async def test_man_hinh(self):
        image = "data:image/png;base64," + base64.b64encode(PNG).decode()
        screen = SimpleNamespace(count=1, shots=[], idle=0, channel={}, blocks=lambda text: "chặn" if "xdotool" in text else None, first=mock.AsyncMock(
            return_value=Outcome("Ảnh /tmp/1.png", images=[image])))

        async def act(args, remaining):
            self.assertEqual(screen.seen, 1)  # lệnh thứ hai cũng dựa trên ảnh model đã thấy lúc viết
            screen.count, screen.idle = screen.count + 1, 2
            return Outcome("Ảnh /tmp/2.png", images=[image, image])

        screen.act = act
        args = {"buoc": [dict(loai="chup", x=0, y=0, chu="")]}
        with mock.patch.object(agent_mod.Screen, "detect", return_value=screen):
            trace, _ = await self.play([ok(calls=[call("run", {"command": "xdotool"}, "r"), call("run", {"command": "ls"}, "s"),  # run bị chặn không làm mất man_hinh
                                                  call("man_hinh", args, "a"), call("man_hinh", args, "b")]), FINISH],
                                       thinking="on", time_budget=500)
        self.assertEqual(len(self.requests), 2)
        first, last = [body for _, body in self.requests]
        self.assertTrue(first["model"].endswith("/v-pro"))
        self.assertEqual((first["reasoning_effort"], first["thinking_token_budget"]), ("low", agent_mod.THINK))
        self.assertEqual(last["thinking_token_budget"], 5 * agent_mod.THINK)  # hai lần gọi liền vô ích thì cho nghĩ kỹ một lượt
        self.assertIn("man_hinh", [t["function"]["name"] for t in first["tools"]])
        self.assertEqual(first["messages"][0]["content"], agent_mod.SCREEN_PROMPT)
        self.assertEqual(first["messages"][1]["content"][1]["image_url"]["url"], image)
        self.assertEqual(len(last["messages"][-1]["content"]), 4)
        log = json.dumps(trace)
        self.assertNotIn("base64", log)
        self.assertIn("/tmp/1.png", log)
        self.assertIn("/tmp/2.png", log)

    async def test_xem_anh(self):
        path = self.root / "a.png"
        path.write_bytes(PNG)
        trace, _ = await self.play([ok(calls=[call("view_image", {"path": str(path)})]), FINISH])
        content = self.requests[1][1]["messages"][-1]["content"]
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,iVBOR"))
        self.assertNotIn("base64", json.dumps(trace["steps"]))

    async def test_anh_khong_co_hoac_sai_loai(self):
        (self.root / "b.png").write_text("chữ")
        trace, _ = await self.play([ok(calls=[call("view_image", {"path": "/khong/co.png"})]),
                                    ok(calls=[call("view_image", {"path": str(self.root / "b.png")})]), FINISH])
        self.assertIn("Không thấy tệp", trace["steps"][2]["observation"]["results"][0]["content"])
        self.assertIn("không phải ảnh", trace["steps"][3]["observation"]["results"][0]["content"])

    async def test_ket_qua_dai_luu_ra_tep(self):
        trace, _ = await self.play([ok(calls=[call("run", {"command": "seq 1 20000"})]), FINISH])
        content = trace["steps"][2]["observation"]["results"][0]["content"]
        self.assertLess(len(content), 17_000)
        self.assertIn("20000", content)
        saved = re.search(re.escape(str(self.root / "out")) + r"/\d+\.txt", content)[0]
        self.assertEqual(Path(saved).read_text().count("\n"), 20000)

    async def test_nhieu_lenh_cung_luc_thi_chia_phan_in_ra(self):
        three = [call("run", {"command": "seq 1 20000"}, f"c{i}") for i in range(3)]
        trace, _ = await self.play([ok(calls=three), FINISH])
        sizes = [len(r["content"]) for r in trace["steps"][2]["observation"]["results"]]
        self.assertEqual(len(sizes), 3)
        self.assertLess(sum(sizes), 17_000)

    async def test_run_nhac_may_khong_toi_duoc(self):
        """Đề màn hình: curl trang của phần mềm thường hỏng trong im lặng, phải nói rõ là máy này không tới được."""
        box = box_mod.Box(FakeEnv(self.root))
        getent = self.root / "getent"  # không hỏi DNS thật
        getent.write_text('#!/bin/sh\n[ "$2" = noi-bo ] || exit 2\n')
        getent.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"))

        async def run(cmd, screen=agent_mod.Screen(box, {"token": "/app/.token"})):
            return (await execute(box, "run", json.dumps({"command": cmd}), 60, screen=screen)).text

        cmd = ": http://noi-bo:80 https://erp.test/a http://erp.test/b"
        self.assertEqual(await run(cmd), "exit=0\n(không in gì)\nMáy chạy lệnh này không tới được erp.test. "
                                         "Trang của phần mềm chỉ mở được trên màn hình, bằng man_hinh.")
        self.assertEqual(await run(cmd, None), "exit=0\n(không in gì)")
        for right in ("http://ten:mk@noi-bo", "http://erp.{ten}/a"):  # có tên đăng nhập, hay mẫu chưa ghép xong
            self.assertEqual(await run(f"echo '{right}'"), f"exit=0\n{right}\n")

    async def test_lenh_qua_gio_va_tien_trinh_nen(self):
        started = REAL_MONOTONIC()
        trace, _ = await self.play([ok(calls=[call("run", {"command": "sleep 30 & echo nen"})]),
                                    ok(calls=[call("run", {"command": "echo dau; sleep 30", "timeout": 1})]), FINISH])
        self.assertLess(REAL_MONOTONIC() - started, 10)
        self.assertIn("nen", trace["steps"][2]["observation"]["results"][0]["content"])
        slow = trace["steps"][3]["observation"]["results"][0]["content"]
        self.assertIn("dau", slow)
        self.assertIn("bị dừng sau 1 giây", slow)

    async def test_gan_het_gio_thi_nhac_mot_lan_roi_dung(self):
        def slow():
            self.clock.offset += 60
            return ok(calls=[call("run", {"command": "true"})])
        trace, _ = await self.play([slow])
        self.assertEqual(trace["extra"]["stopped_reason"], "time_budget")
        self.assertEqual(sum("còn việc thì chưa gọi finish" in s["message"] for s in trace["steps"]), 1)

    async def test_gateway_hong_van_co_nhat_ky(self):
        with self.assertRaises(openai.InternalServerError):
            await self.play([err(500)])
        self.assertEqual(self.read_trace()["extra"]["stopped_reason"], "error:InternalServerError")

    async def test_write_file_ghi_nguyen_van_va_chay_luon(self):
        path, text = self.root / "moi" / "a.py", "print('ổn \\n \"$HOME\" `x`')\n" + "# đệm\n" * 20_000
        trace, _ = await self.play([
            ok(calls=[call("write_file", {"path": str(path), "content": text, "then_run": f"python3 {path}"}, "a"),
                      call("write_file", {"path": str(self.root / "rong.txt"), "content": ""}, "b"),
                      call("write_file", {"path": "tuong/doi.txt", "content": "x"}, "c")]), FINISH])
        self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertEqual((self.root / "rong.txt").read_text(), "")
        first, _, third = (r["content"] for r in trace["steps"][2]["observation"]["results"])
        self.assertIn('ổn', first)
        self.assertIn('"$HOME"', first)
        self.assertIn("tuyệt đối", third)

    async def test_the_may_lam_viec_va_cai_goi_hong(self):
        box = box_mod.Box(FakeEnv(self.root))
        with mock.patch.object(box_mod, "_INSTALL", "false"):
            card = await box.prepare()
        self.assertIn("Không cài được openpyxl", card)
        self.assertIn("python3", card)
        harness = agent_mod.T2Agent(logs_dir=self.root / "logs", model_name="v-flash")
        with mock.patch.object(box_mod, "_INSTALL", "true"):
            await harness.setup(FakeEnv(self.root))
        self.assertIn("python3", harness.machine)
        for error in (RuntimeError(), TimeoutError()):
            with mock.patch.object(box_mod.Box, "prepare", side_effect=error), \
                    mock.patch.object(asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
                await harness.setup(FakeEnv(self.root))
            self.assertEqual(wait.call_args.kwargs["timeout"], 150)
            self.assertEqual(harness.machine, "")

    async def test_vuot_ngu_canh_thi_rut_gon_roi_thu_lai_mot_lan(self):
        big = ok(calls=[call("run", {"command": "seq 1 3000"})])
        trace, _ = await self.play([big, big, err(400), FINISH])
        self.assertTrue(trace["steps"][-1]["extra"]["compacted"])
        self.assertLess(len(json.dumps(self.requests[3][1])), len(json.dumps(self.requests[2][1])))
        with self.assertRaises(openai.BadRequestError):
            await self.play([err(400)])

    async def test_vuot_ngu_canh_lap_squeeze_toi_da_5_lan(self):
        """BadRequestError(context) nhiều lần liên tiếp: agent lặp squeeze() tối đa 5 lần để vượt qua."""
        big = ok(calls=[call("run", {"command": "seq 1 3000"})])
        trace, _ = await self.play([big, big, err(400), err(400), FINISH])
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(trace["steps"][-1]["extra"]["compacted"])
        self.assertEqual(len(self.requests), 5)

        # Vượt quá 5 lần squeeze (sau khi đã trả lời) thì dừng bằng gateway:BadRequestError
        h_big = ok(calls=[call("run", {"command": "seq 1 5000"})])
        with mock.patch.object(History, "squeeze", autospec=True, side_effect=History.squeeze) as sq_spy:
            trace2, _ = await self.play([h_big, h_big, h_big, err(400), err(400), err(400), err(400), err(400), err(400), err(400)])
        self.assertEqual(trace2["extra"]["stopped_reason"], "gateway:BadRequestError")
        self.assertEqual(sq_spy.call_count, 5)

    async def test_infra_fallback_va_gui_fallback_config(self):
        """GUI: bỏ v-flash khỏi fallback_models và truyền fallback_thinking='off'; collector >=48K: bỏ cả v-pro lẫn v-swift."""
        image = "data:image/png;base64," + base64.b64encode(PNG).decode()
        screen = SimpleNamespace(count=1, shots=[], idle=0, channel={}, blocks=lambda text: None,
                                 first=mock.AsyncMock(return_value=Outcome("Ảnh /tmp/1.png", images=[image])))
        captured = []

        async def fake_chat(messages, tools, **kwargs):
            captured.append(kwargs)
            return gw.Reply("", [{"id": "f", "name": "finish", "arguments": '{"summary":"ok"}'}], "tool_calls", None, None, 10, 5, None, 0, 0)

        env_models = "vnptai-hackathon-2026/v-pro,vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash"
        with mock.patch.dict(os.environ, {"VNPTAI_MODELS": env_models, "T2_GUI_TEMP": "0.2"}), \
                mock.patch.object(agent_mod.Screen, "detect", return_value=screen), \
                mock.patch.object(gw.Gateway, "chat", side_effect=fake_chat):
            await self.play([], time_budget=500)
        self.assertEqual(captured[0]["fallback_models"], ("vnptai-hackathon-2026/v-swift",))
        self.assertEqual(captured[0]["fallback_thinking"], "off")
        self.assertEqual(captured[0]["temperature"], 0.2)

        # Khi T2_GUI_TEMP không đặt -> không ép temperature (giữ mặc định gateway)
        captured.clear()
        with mock.patch.dict(os.environ, {"VNPTAI_MODELS": env_models}, clear=False):
            os.environ.pop("T2_GUI_TEMP", None)
            with mock.patch.object(agent_mod.Screen, "detect", return_value=screen), \
                    mock.patch.object(gw.Gateway, "chat", side_effect=fake_chat):
                await self.play([], time_budget=500)
        self.assertNotIn("temperature", captured[0])

        # Collector trên v-flash với est >= 48K: cả v-swift lẫn v-pro bị loại khỏi infra_fallbacks
        captured.clear()
        with mock.patch.dict(os.environ, {"VNPTAI_MODELS": env_models}), \
                mock.patch.object(History, "estimate", return_value=55_000), \
                mock.patch.object(gw.Gateway, "chat", side_effect=fake_chat):
            await self.play([])
        self.assertEqual(captured[0].get("infra_fallbacks"), None)

    async def test_che_key(self):
        trace, _ = await self.play([ok(calls=[call("run", {"command": f"echo {KEY}"})]), FINISH])
        self.assertIn("[redacted]", trace["steps"][2]["observation"]["results"][0]["content"])


class LongOutputTest(unittest.IsolatedAsyncioTestCase):
    async def test_doc_lai_ket_qua_da_luu_thi_duoc_doan_ke(self):
        """In lại tệp giữ kết quả dài thì đi tiếp phần giữa chưa hiện, hết thì quay lại từ đầu. Lệnh khác vẫn cho đầu và cuối."""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(box_mod, "OUT_DIR", f"{folder}/.t2"):
            box = box_mod.Box(FakeEnv(Path(folder)))
            command, text = "seq 1000 1999", "".join(f"{i}\n" for i in range(1000, 2000))  # 5.000 byte
            first = await box.run(command, 5, 2_000)
            self.assertTrue(first.output.startswith("1000\n") and first.output.endswith("1999\n"))
            shown = [text[:1_500]]
            saved = first.saved
            for _ in range(2):  # mỗi lần in lại thì kết quả lại được lưu sang tệp mới, model in tệp mới đó
                again = await box.run(f"cat {saved}", 5, 2_000)
                self.assertIn("Đoạn kế tiếp", again.output)
                shown.append(again.output.split("]\n", 1)[1])
                saved = again.saved
            self.assertEqual("".join(shown), text)
            self.assertTrue((await box.run(f"cat {saved}", 5, 2_000)).output.startswith("1000\n"))
            self.assertTrue((await box.run(command, 5, 2_000)).output.startswith("1000\n"))


class GuardTest(unittest.TestCase):
    def test_gui_du_lieu(self):
        for cmd in ("curl -d x", "curl --data-binary x", "curl -F x", "curl --form x", "curl -XPOST",
                    "curl --request PUT", "import requests; s.post(", "import requests; s.put(", "import requests; s.patch(", "import requests; s.delete(",
                    'import requests; method = "DELETE"', "urlopen(url, data=x)"):
            self.assertTrue(guard.sends_data("run", json.dumps({"command": cmd})), cmd)
        self.assertFalse(guard.sends_data("run", "curl -s url"))
        for cmd in ("""curl -s -b "session=$(cat .session | tr -d '\\n')" http://may/erp | head -200""", "curl -s -H 'X-Ghi-chu: bật -d thì gửi' http://may", 'curl -s "http://may/tim?q=a -F b"'):
            self.assertFalse(guard.sends_data("run", json.dumps({"command": cmd})), cmd)
        for cmd in ("""curl -H "X: $(curl -d a http://may/a)" http://may/b""", 'curl -X "POST" http://a', "curl '-d' x http://a", 'curl --data "x" http://a', "curl -sXPOST http://a", 'curl -H "X: y" -d "$(cat f)" http://a',
                    """subprocess.run(["curl", "-s", "-X", "POST", url])""", """subprocess.run(['curl', '-d', body, url])"""):
            self.assertTrue(guard.sends_data("run", json.dumps({"command": cmd})), cmd)
        self.assertFalse(guard.sends_data("finish", "s.post("))


    def test_lenh_chi_doc_khong_bi_chan(self):
        run = lambda check, command, **k: check("run", json.dumps({"command": command}), **k)
        for check, want, commands in (
                (guard.sends_data, True, ["curl --request=PUT http://a", "curl -T a.txt http://a", 'subprocess.run(["curl","-X","POST","http://a"])', "wget --post-data 'a=1' http://a",
                                          "wget --method=DELETE http://a", "requests.request('POST', u)", "requests.request(method='POST', url=u)", 'c.request("POST", "/x", body)',
                                          "urlopen(Request(u, data=d))", "grep -c x a.txt; curl -d a=1 http://a", "web.gui([dict()])"]),
                (guard.sends_data, False, ["curl -G -d q=1 http://a", 'grep -rn "requests.post(" /app/files', "rg -n 'curl -d' /app", "soup.find_all('form', method='post')",
                                           "x = urllib.request.urlopen(u).read()\ndata = json.loads(x)", "web.hoi(u, than={'q': 1})", "curl -s http://a -H 'X-Token: T' -b c.txt"]),
                (guard.touches_input, True, ["mv /app/files/a /tmp/a", "cd /app && rm files/x", "echo a >> files/a.txt", "git -C /app/repo add .", "sqlite3 /app/files/a.db 'update t set a=1'",
                                             "tee /app/files/x < /tmp/a", "unzip -q /tmp/a.zip -d /app/files", "git stash"]),
                (guard.touches_input, False, ["cat files/a.txt | tee /tmp/x", "git -C /app/repo log --grep commit", "git stash list", "echo '-> /app/files/a.txt'; cat /app/files/a.txt",
                                              "cp /app/files/a.db /tmp/a.db && sqlite3 /tmp/a.db 'create table t(a)'", "unzip -qo /app/files/a.zip -d /tmp/y", "cd /tmp/x && rm files/a",
                                              "tar czf /tmp/a.tgz -C /app/files .", "wb = load_workbook('/app/files/a.xlsx')\nwb.save('/tmp/a.xlsx')"]),
                (guard.writes_output, True, ["echo x > output/a.txt", "o='/app/output/a.json'\njson.dump(d, open(o,'w'))"]),
                (guard.writes_output, False, ["import pandas as pd\nprint(pd.read_csv('/app/output/a.csv').to_string())", "x = open('/app/output/a').read()\nsys.stdout.write(x)"])):
            for command in commands:
                self.assertEqual(run(check, command), want, (check.__name__, command))
        copy = "x = open('/app/output/a.json').read()\nopen('/tmp/nhap.json','w').write(x)"
        self.assertEqual((run(guard.writes_output, copy), run(guard.writes_output, copy, named=True)), (True, False))
        for code, want in (("requests.post(u, json=j)", True), ("urlopen(Request(u, data=b))", True), ("viec.append(dict(ma='a', method='POST', url=u, json={}))", False),
                           ("x = urllib.request.urlopen(u).read()\ndata = 5", False)):
            self.assertEqual(guard.sends_itself(code), want, code)


class HistoryTest(unittest.TestCase):
    def test_ep_nho_lai(self):
        """Hết kết quả cũ để rút thì cắt giữa tin dài nhất, giữ đầu và cuối. Còn ngắn thì thôi."""
        h = History("v-pro", 16384, [])
        h.add({"role": "system", "content": "s" * 90_000})
        h.add({"role": "user", "content": "ĐẦU" + "x" * 30_000 + "CUỐI"})
        self.assertTrue(h.squeeze())
        text = h.messages[1]["content"]
        self.assertTrue(text.startswith("ĐẦU") and text.endswith("CUỐI") and len(text) < 22_000)
        self.assertEqual(len(h.messages[0]["content"]), 90_000)
        while h.squeeze():
            pass
        self.assertLess(len(h.messages[1]["content"]), 8_000)

    def test_nhat_ky_rong(self):
        """Dừng ngay lúc mở đề thì nhật ký vẫn đúng mẫu của Harbor."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "trajectory.json"
            Trace(path, agent={"name": "t", "version": "1", "model_name": "m", "tool_definitions": []}, secret=KEY).save()
            Trajectory.model_validate_json(path.read_text())

    def build(self, model, turns, chars=9_000):
        h = History(model, 16384, agent_mod.TOOLS)
        h.add({"role": "system", "content": "s"})
        h.add({"role": "user", "content": "Đề " * 2_000})
        for i in range(turns):
            h.add({"role": "assistant", "content": "", "tool_calls": [
                call("run", {"command": "x" * 3_000, "timeout": 9}, f"c{i}")]})
            h.add({"role": "tool", "tool_call_id": f"c{i}", "content": "y" * chars}, f"/tmp/.t2/{i}.txt")
        return h

    def test_con_cho_thi_giu_nguyen(self):
        h = self.build("v-flash", 8)
        before = json.dumps(h.messages)
        self.assertFalse(h.fit())
        self.assertEqual(json.dumps(h.messages), before)

    def test_het_cho_thi_rut_phan_cu_giu_de_va_phan_moi(self):
        for model in ("vnptai-hackathon-2026/v-flash", "v-pro"):
            h = self.build(model, 30)
            self.assertTrue(h.fit())
            self.assertLessEqual(h.estimate(), h.soft_limit)
            self.assertEqual(h.messages[1]["content"], "Đề " * 2_000)
            self.assertEqual(h.messages[-1]["content"], "y" * 9_000)
            self.assertIn("/tmp/.t2/0.txt", h.messages[3]["content"])
            for m in h.messages:
                for c in m.get("tool_calls") or []:
                    self.assertEqual(json.loads(c["function"]["arguments"])["timeout"], 9)

    def test_giu_chuong_trinh_gan_nhat(self):
        """Hết chỗ thì rút kết quả xem và chương trình cũ, chương trình của lần chay gần nhất còn nguyên để sửa tiếp."""
        h = History("v-pro", 16384, [])
        h.add({"role": "system", "content": "s"})
        h.add({"role": "user", "content": "Đề " * 2_000})
        for i, name in enumerate(["chay", "chay", "chay"] + ["xem"] * 12):
            h.add({"role": "assistant", "content": "", "tool_calls": [call(name, {"ma_python": f"# {i}\n" + "x" * (8_000 if i < 2 else 90)} if name == "chay" else {"command": "ls"}, f"c{i}")]})
            h.add({"role": "tool", "tool_call_id": f"c{i}", "content": "y" * 9_000})
        self.assertTrue(h.fit())
        self.assertLessEqual(h.estimate(), h.soft_limit)
        first, last = (json.loads(h.messages[i]["tool_calls"][0]["function"]["arguments"])["ma_python"] for i in (2, 4))
        self.assertLess(len(first), 1_000)
        self.assertEqual(len(last), 8_004)
        while h.squeeze():  # gateway vẫn báo dài thì mới rút nốt
            pass
        self.assertLess(len(h.messages[4]["tool_calls"][0]["function"]["arguments"]), 1_000)

    def test_uoc_luong_theo_token_that(self):
        h = self.build("v-pro", 2)
        h.calibrate(40_000)
        self.assertAlmostEqual(h.estimate(), 40_000, delta=2)
        self.assertLess(h.room() + h.estimate(), h.context)

    def test_bo_anh_cu(self):
        h = History("v-flash", 16384, [])
        for i in range(3):
            h.add({"role": "assistant", "content": "", "tool_calls": [call("view_image", {"path": "/a.png"}, f"i{i}")]})
            h.add({"role": "tool", "tool_call_id": f"i{i}", "content": [
                {"type": "text", "text": "Ảnh /a.png"}, {"type": "image_url", "image_url": {"url": "data:..."}}]})
        h.compact(1)
        self.assertIsInstance(h.messages[1]["content"], str)
        self.assertIsInstance(h.messages[-1]["content"], list)

    def test_squeeze_da_phuong_tien_bo_anh_cu_va_cat_text_list(self):
        """squeeze() xử lý tin list-content: bỏ ảnh cũ nhất (giữ ảnh mới nhất) và cắt phần text dài trong list."""
        img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        h = History("v-pro", 16384, [])
        h.add({"role": "system", "content": "sys"})
        h.add({"role": "user", "content": [{"type": "text", "text": "ngắn"}, img, img, img]})
        self.assertTrue(h.squeeze())
        rem_imgs = [p for p in h.messages[1]["content"] if p["type"] == "image_url"]
        self.assertEqual(len(rem_imgs), 2)
        self.assertTrue(h.squeeze())
        self.assertEqual(len([p for p in h.messages[1]["content"] if p["type"] == "image_url"]), 1)
        self.assertFalse(h.squeeze())  # giữ lại ảnh cuối cùng duy nhất

        h2 = History("v-pro", 16384, [])
        h2.add({"role": "system", "content": "sys"})
        h2.add({"role": "user", "content": [{"type": "text", "text": "ĐẦU" + "x" * 20_000 + "\nKẾT LUẬN\nCHỐT 123"}, img, img]})
        self.assertTrue(h2.squeeze())
        txt = h2.messages[1]["content"][0]["text"]
        self.assertTrue(txt.startswith("ĐẦU") and "KẾT LUẬN\nCHỐT 123" in txt)
        self.assertLess(len(txt), 20_000)

    def test_fold_rut_gon_tool_dai_giu_nhan_va_tinh(self):
        """_fold(): rút gọn doc_tai_lieu/web_xem dài, giữ mọi nhãn ảnh + after, rút gọn đối số list/dict dài, lược ghi_lai trước tinh."""
        from t2_harness.history import _text, _shorten_arguments
        out = Outcome("hdr", images=["u1", "u2"], labels=["L1", "L2"], after="REMINDER")
        joined = _text(out.content())
        self.assertIn("L2", joined)
        self.assertIn("REMINDER", joined)

        big_args = json.dumps({"thay": [{"cu": "a" * 600, "moi": "b" * 600}]}, ensure_ascii=False)
        shortened = _shorten_arguments(big_args)
        self.assertLess(len(shortened), 800)
        self.assertIsInstance(json.loads(shortened), dict)

        img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        h = History("v-pro", 16384, [], screen=True)
        h.add({"role": "system", "content": "sys"})
        h.add({"role": "user", "content": [{"type": "text", "text": "Đề bài"}, img]})
        # 1: man_hinh với ghi_lai rất dài
        h.add({"role": "assistant", "content": "", "tool_calls": [call("man_hinh", {"ghi_lai": "GHI_LAI_CU " + "z" * 400, "buoc": [{"loai": "bam", "x": 1, "y": 1, "chu": ""}]}, "m1")]})
        h.add({"role": "tool", "tool_call_id": "m1", "content": [{"type": "text", "text": "ok 1"}, img]})
        # 2: doc_tai_lieu dài
        h.add({"role": "assistant", "content": "", "tool_calls": [call("doc_tai_lieu", {"paths": ["/a.pdf"]}, "d1")]})
        h.add({"role": "tool", "tool_call_id": "d1", "content": "D" * 3_000})
        h.calibrate(60_000)  # ép estimate > soft_limit để _fold rút gọn tool dài
        # 3: tinh trả về KẾT LUẬN + CHƯƠNG TRÌNH IN RA
        h.add({"role": "assistant", "content": "", "tool_calls": [call("tinh", {}, "t1")]})
        h.add({"role": "tool", "tool_call_id": "t1", "content": "Đồng nghiệp đã tính xong.\nKẾT LUẬN\nDuyệt HD-01\n\nCHƯƠNG TRÌNH IN RA\n" + "P" * 2_000})
        # 4-6: 3 bước gần nhất
        for idx in (2, 3, 4):
            h.add({"role": "assistant", "content": "", "tool_calls": [call("man_hinh", {"ghi_lai": f"buoc_{idx}", "buoc": [{"loai": "chup", "x": 0, "y": 0, "chu": ""}]}, f"m{idx}")]})
            h.add({"role": "tool", "tool_call_id": f"m{idx}", "content": [{"type": "text", "text": f"ok {idx}"}, img]})
        folded = h.messages[1]["content"]
        self.assertIn("KẾT LUẬN\nDuyệt HD-01", folded)
        self.assertNotIn("CHƯƠNG TRÌNH IN RA", folded)
        self.assertIn("[đã gộp vào kết luận tinh]", folded)
        self.assertNotIn("GHI_LAI_CU", folded)
        self.assertIn("đã rút gọn", folded)  # doc_tai_lieu đã bị rút gọn
        self.assertIn("buoc_2", folded)
        self.assertIn("buoc_3", folded)


if __name__ == "__main__":
    unittest.main()
