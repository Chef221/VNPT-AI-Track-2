"""Offline regressions for the selective KN-Goi 5 port."""
import base64
import errno
import http.client
import io
import json
import math
import os
import shlex
import struct
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import openai
from harbor.models.agent.context import AgentContext
from PIL import Image, ImageDraw

from tests import test_screen_offline as screen_fixtures
from tests import test_t2_offline as fixtures
from t2_harness import agent, box, decide, desk, docs, gateway, trace
from t2_harness import screen, web
from t2_harness.tools import Outcome


def rejected(message="AI Guard: content filtered", code="content_filter"):
    return fixtures.httpx.Response(400, json={"error": {"message": message, "code": code}})


def wire_keys(value):
    if isinstance(value, dict):
        yield from value
        for child in value.values():
            yield from wire_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from wire_keys(child)


class PortTest(fixtures.Base):
    async def test_windows_staging_preserves_pagination(self):
        class UploadEnv(fixtures.FakeEnv):
            async def upload_file(self, local, remote):
                uploaded.append(remote)
                Path(remote).write_bytes(local.read_bytes())

        output = "0123456789abcdefghijABCDEFGHIJ"
        # Git Bash on a Windows test host rejects a single argument over ~8 KB, so use small limits; the
        # production values (16 000 / 12 000) only matter to docker.exe, whose limit is 32 767 characters.
        limits = patch.multiple(box, _WIN_EXEC_LIMIT=6_000, _WIN_CHUNK=5_000)
        limits.start()
        self.addCleanup(limits.stop)
        long_comment = "\n# " + "x" * (box._WIN_EXEC_LIMIT + 100)
        uploaded = []
        env = UploadEnv(self.root)
        with patch.object(box, "os", SimpleNamespace(name="nt", getenv=os.getenv)):
            worker = box.Box(env)
            first = await worker.run(f"printf %s {output}" + long_comment, 10, 12)
            second = await worker.run(f"cat '{first.saved}'" + long_comment, 10, 12)
            self.assertTrue(first.ok and second.ok, (first, second))
            self.assertIn("in lại tệp này", first.output)
            self.assertEqual(second.output.splitlines(), ["[Đoạn kế tiếp, từ byte 9 trên 30]", output[9:21]])
            self.assertEqual([Path(p).name for p in uploaded], ["cmd_1.sh", "cmd_3.sh"])
            self.assertEqual(worker._dirs, {box.OUT_DIR})

            # A 206 below the preflight threshold also retries through staging.
            err = OSError("CreateProcess")
            err.winerror = 206
            commands = []

            async def exec_once(command, **kwargs):
                commands.append(command)
                if len(commands) == 2:
                    raise err
                return await env.exec(command, **kwargs)

            worker = box.Box(SimpleNamespace(exec=exec_once))
            first = await worker.run(f"printf %s {output}", 10, 12)
            second = await worker.run(f"cat '{first.saved}'", 10, 12)
            third = await worker.run(f"cat '{first.saved}'" + long_comment, 10, 12)
            self.assertTrue(first.ok and second.ok and third.ok, (first, second, third))
            self.assertIn(output[9:21], second.output)
            self.assertIn(output[21:], third.output)
            self.assertEqual(sum("base64 -d" in line for line in commands), 3)

    async def test_windows_staging_stops_when_staging_cannot_exec(self):
        err = OSError("CreateProcess")
        err.winerror = 206
        execute = AsyncMock(side_effect=err)
        worker = box.Box(SimpleNamespace(exec=execute))
        result = await worker.run("echo fixture", 10)
        self.assertEqual((result.code, worker.count, execute.await_count), (125, 2, 2))
        self.assertIn("base64 -d", execute.await_args.args[0])
        self.assertIn("CreateProcess", result.output)

    async def test_vendor_import_probe_and_offline_pip_stop(self):
        vendor = self.root / "vendor"
        vendor.mkdir()
        upload = AsyncMock()
        worker = box.Box(SimpleNamespace(upload_dir=upload))
        with patch.dict(os.environ, {"T2_VENDOR_DIR": str(vendor)}), patch.object(worker, "run", new_callable=AsyncMock) as run:
            run.return_value = box.Result(0, "card")
            self.assertIn("thư viện cục bộ", await worker.prepare())
            upload.assert_awaited_once_with(vendor.resolve(), f"{box.OUT_DIR}/lib")
            commands = [call.args[0] for call in run.await_args_list]
            self.assertTrue(any("python3 -BS" in s and "import openpyxl, requests, bs4, pypdf" in s for s in commands))
            self.assertFalse(any("pip install" in s for s in commands))
        with patch.object(worker, "_load_vendor", return_value=False), patch.object(worker, "run", new_callable=AsyncMock) as run:
            run.side_effect = [box.Result(1, "Temporary failure in name resolution"), box.Result(0, "card")]
            self.assertIn("Không cài được", await worker.prepare())
            self.assertEqual(sum("pip install" in call.args[0] for call in run.await_args_list), 1)

    def test_trace_replacement_redaction_and_restoration(self):
        path = self.root / "trajectory.json"
        log = trace.Trace(path, agent={}, secret=fixtures.KEY)
        reply = gateway.Reply(fixtures.KEY, [], "stop", "response", "v-flash", 3, 2, None, 1.0, 0.0,
                              fallback_from="v-pro", thinking="on")
        log.add_reply(reply, "low")
        replace = os.replace
        attempts = []

        def third_time(src, dest):
            attempts.append(src)
            if len(attempts) < 3:
                raise PermissionError()
            replace(src, dest)

        with patch.object(trace.time, "sleep"):
            with patch.object(trace.os, "replace", side_effect=third_time) as transient:
                log.save()
                self.assertEqual(transient.call_count, 3)
            original = path.read_bytes()
            with patch.object(trace.os, "replace", side_effect=PermissionError()) as locked:
                log.add("user", "fallback")
                log.save()
                self.assertEqual(locked.call_count, 8)
                self.assertNotEqual(locked.call_args.args[0], attempts[0])
                saved = path.read_bytes()
                self.assertNotEqual(saved, original)
                real_open = Path.open

                def partial_open(file, *args, **kwargs):
                    stream = real_open(file, *args, **kwargs)
                    if file != path or args != ("r+b",):
                        return stream
                    proxy = MagicMock(wraps=stream)
                    proxy.__enter__.return_value = proxy
                    proxy.__exit__.side_effect = lambda *_: stream.close()
                    proxy.write.side_effect = lambda data: stream.write(data if data == saved else data[:5])
                    return proxy

                log.add("user", "partial write")
                with patch.object(Path, "open", partial_open), self.assertRaisesRegex(OSError, "short trajectory write"):
                    log.save()
                self.assertEqual(path.read_bytes(), saved)
            with patch.object(trace.os, "replace", side_effect=OSError(errno.ENOSPC, "full")) as full:
                with self.assertRaises(OSError):
                    log.save()
                self.assertEqual(full.call_count, 1)

        self.assertEqual(list(self.root.iterdir()), [path])
        step = json.loads(path.read_bytes())["steps"][0]
        self.assertEqual((step["extra"]["thinking"], step["extra"]["fallback_from"]), ("on", "v-pro"))
        self.assertEqual(step["message"], "[redacted]")
        reply.thinking = reply.fallback_from = fixtures.KEY
        log.add_reply(reply, "low")
        with patch.object(trace.time, "sleep"), patch.object(trace.os, "replace", side_effect=PermissionError()):
            log.save()
        step = json.loads(path.read_bytes())["steps"][-1]
        self.assertEqual((step["extra"]["thinking"], step["extra"]["fallback_from"]), ("[redacted]", "[redacted]"))

    async def test_gateway_budget_thought_and_per_model_fallback(self):
        async def run(replies, **options):
            self.requests.clear()
            client = self.gateway(replies, model="fixture/v-pro")
            try:
                return await client.chat([], None, deadline=self.clock.monotonic() + 400, **options)
            finally:
                await client.close()

        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-pro,fixture/v-swift,fixture/v-flash"}):
            client = self.gateway([fixtures.ok()], model="fixture/v-pro")
            swift, flash = client.sibling("v-swift"), client.sibling("v-flash")
            self.assertEqual(len({client.pacer, swift.pacer, flash.pacer}), 3)
            swift.pacer.block(self.clock.time())
            self.assertEqual((client.pacer.blocked_until, flash.pacer.blocked_until), (0, 0))
            self.assertIs(swift.pacer, gateway.pacer_for(fixtures.URL + "/", swift.model))
            self.assertIsNot(swift.pacer, gateway.pacer_for("https://other.invalid/v1", swift.model))
            self.assertIsNot(swift.pacer, gateway.pacer_for(fixtures.URL, "other/v-swift"))
            self.assertIs(client.client, swift.client)
            await client.close()
            gateway._PACERS.clear()

            reply = await run([rejected("unsupported thinking_token_budget", "invalid_parameter"),
                               fixtures.ok("ok", thought="synthetic thought")], thinking="low", think=600)
            first, second = [body for _, body in self.requests]
            self.assertEqual((first["thinking_token_budget"], first["reasoning_effort"]), (600, "low"))
            self.assertNotIn("thinking_token_budget", second)
            self.assertEqual((reply.thought, reply.fallback_from, reply.thinking), ("synthetic thought", None, "low"))

            no_choices = fixtures.httpx.Response(200, json={"id": "empty", "model": "fixture/v-pro", "choices": []})
            failures = [fixtures.err(503), no_choices, fixtures.httpx.ReadError("drop"), fixtures.err(502), fixtures.err(503)]
            reply = await run([*failures, fixtures.err(500), fixtures.ok("ok")], thinking="low", think=900)
            bodies = [body for _, body in self.requests]
            self.assertEqual([b["model"].split("/")[-1] for b in bodies], ["v-pro"] * gateway.MAX_SERVER_ERRORS + ["v-swift", "v-flash"])
            self.assertEqual(reply.retries, ["503", "no_choices", "APIConnectionError", "502", "503", "500"])
            self.assertEqual((reply.fallback_from, reply.thinking), ("fixture/v-pro", "on"))
            for body in bodies[-2:]:
                self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
                self.assertNotIn("thinking_token_budget", body)
                self.assertNotIn("reasoning_effort", body)

            with self.assertRaises(openai.BadRequestError):
                await run([rejected("invalid parameter", "invalid_parameter")])
            self.assertEqual([b["model"] for _, b in self.requests], ["fixture/v-pro"])
            with self.assertRaises(openai.RateLimitError):
                await run([fixtures.err(503)] * gateway.MAX_SERVER_ERRORS + [fixtures.err(429)])
            self.assertEqual([b["model"] for _, b in self.requests], ["fixture/v-pro"] * gateway.MAX_SERVER_ERRORS + ["fixture/v-swift"])
            await run([fixtures.err(429, {"retry-after": "1"}), fixtures.ok()])
            self.assertEqual([b["model"] for _, b in self.requests], ["fixture/v-pro"] * 2)

        client = Mock()
        client.chat.completions.create = AsyncMock()
        with self.assertRaises(TimeoutError):
            await gateway.Gateway._stream(SimpleNamespace(client=client), {}, gateway.FIRST, self.clock.monotonic() - 1)
        client.chat.completions.create.assert_not_called()

    async def test_fallback_rebuilds_thinking_in_both_directions(self):
        async def send(origin, script, thinking):
            self.requests.clear()
            client = self.gateway(script, model=f"fixture/{origin}")
            try:
                reply = await client.chat([], None, deadline=self.clock.monotonic() + 300,
                                          thinking=thinking, think=600)
                return reply, [body for _, body in self.requests]
            finally:
                await client.close()

        failures = [fixtures.err(code) for code in (500, 502, 503, 504, 500)]
        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-pro,fixture/v-swift,fixture/v-flash"}):
            reply, bodies = await send("v-pro", [*failures, fixtures.err(503), fixtures.ok()], "low")
            self.assertEqual([b["model"] for b in bodies], ["fixture/v-pro"] * 5 + ["fixture/v-swift", "fixture/v-flash"])
            self.assertEqual(reply.fallback_from, "fixture/v-pro")
            for body in bodies[:5]:
                self.assertEqual((body["reasoning_effort"], body["thinking_token_budget"]), ("low", 600))
            for body in bodies[5:]:
                self.assertTrue({"thinking_token_budget", "reasoning_effort"}.isdisjoint(wire_keys(body)))
                self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
            for origin, intermediate in (("v-swift", []), ("v-flash", ["fixture/v-swift"])):
                for thinking, effort in (("off", "low"), ("medium", "medium"), ("xhigh", "xhigh")):
                    with self.subTest(origin=origin, thinking=thinking):
                        script = [*failures, *[fixtures.err(503) for _ in intermediate], fixtures.ok()]
                        reply, bodies = await send(origin, script, thinking)
                        self.assertEqual([b["model"] for b in bodies],
                                         [f"fixture/{origin}"] * 5 + intermediate + ["fixture/v-pro"])
                        for body in bodies[:-1]:
                            self.assertTrue({"thinking_token_budget", "reasoning_effort"}.isdisjoint(wire_keys(body)))
                        self.assertEqual((reply.thinking, bodies[-1]["reasoning_effort"], bodies[-1]["thinking_token_budget"]),
                                         (effort, effort, 600))
                        self.assertNotIn("chat_template_kwargs", list(wire_keys(bodies[-1])))

    async def test_deadline_stops_after_pacer_wait_retry_and_fallback_wait(self):
        async def overshoot(_):
            self.clock.offset += 350
            return 350

        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-pro,fixture/v-swift,fixture/v-flash"}):
            client = self.gateway([fixtures.err(503)], model="fixture/v-pro")
            self.addAsyncCleanup(client.close)
            with patch.object(client.pacer, "ready", side_effect=overshoot):
                with self.assertRaises(TimeoutError):
                    await client.chat([], None, deadline=self.clock.monotonic() + 300)
            self.assertEqual(self.requests, [])

            with patch.object(gateway.asyncio, "sleep", side_effect=overshoot):
                with self.assertRaises(openai.InternalServerError):
                    await client.chat([], None, deadline=self.clock.monotonic() + 300)
            self.assertEqual([b["model"] for _, b in self.requests], ["fixture/v-pro"])

            self.requests.clear()
            with patch.object(client.sibling("v-swift").pacer, "ready", side_effect=overshoot) as wait:
                with self.assertRaises(openai.InternalServerError):
                    await client.chat([], None, deadline=self.clock.monotonic() + 300)
                wait.assert_awaited_once()
            self.assertEqual([b["model"] for _, b in self.requests], ["fixture/v-pro"] * 5)

    async def test_agent_drops_rejected_turn_and_closes_on_trace_error(self):
        query = fixtures.ok(calls=[fixtures.call("run", {"command": "echo result"})])
        with patch.object(agent.Desk, "open", return_value=""), patch.object(agent, "execute", side_effect=[
                Outcome("rejected fixture result"), Outcome("done", finished=True)]):
            await self.play([query, rejected(), fixtures.FINISH])
        self.assertEqual(self.requests[1][1]["messages"][-1]["role"], "tool")
        self.assertEqual(self.requests[2][1]["messages"],
                         self.requests[0][1]["messages"] + [{"role": "user", "content": gateway.SAFE_CONTINUATION}])

        harness = agent.T2Agent(logs_dir=self.root / "logs", model_name="fixture/v-flash")
        client = SimpleNamespace(sibling=lambda _: client, model="v-flash", close=AsyncMock())
        with patch.object(harness, "_connect", return_value=(client, fixtures.KEY)), \
                patch.object(agent.Screen, "detect", return_value=None), patch.object(agent.Web, "start", return_value=None), \
                patch.object(harness, "_loop", return_value="finish"), patch.object(trace.Trace, "save", side_effect=OSError("disk")):
            with self.assertRaisesRegex(OSError, "disk"):
                await harness.run("Đề", None, AgentContext())
        client.close.assert_awaited_once()
        client.close.reset_mock()
        with patch.object(harness, "_connect", return_value=(client, fixtures.KEY)), \
                patch.object(agent.Screen, "detect", return_value=None), \
                patch.object(agent.Web, "start", side_effect=OSError("startup")):
            with self.assertRaisesRegex(OSError, "startup"):
                await harness.run("Đề", None, AgentContext())
        client.close.assert_awaited_once()

    async def test_guard_preserves_accepted_tool_pairs_and_drops_only_rejected_turn(self):
        bad = rejected("AI Guard: rejected text mentions reasoning_effort and thinking_token_budget")
        safe_turn = fixtures.ok(calls=[fixtures.call("run", {"command": "echo a"}, "a"),
                                       fixtures.call("run", {"command": "echo b"}, "b")])
        flagged_turn = fixtures.ok(calls=[fixtures.call("run", {"command": "echo new"}, "c")])
        results = [Outcome("safe a"), Outcome("safe b"), Outcome("flagged fixture result"),
                   Outcome("done", finished=True)]
        with patch.object(agent.Desk, "open", return_value=""), patch.object(agent, "execute", side_effect=results):
            await self.play([safe_turn, flagged_turn, bad, fixtures.FINISH])
        self.assertEqual(self.requests[2][1]["messages"][-1]["tool_call_id"], "c")
        accepted = self.requests[1][1]["messages"]
        self.assertEqual([m["tool_call_id"] for m in accepted if m["role"] == "tool"], ["a", "b"])
        self.assertEqual(self.requests[3][1]["messages"], [*accepted, {"role": "user", "content": gateway.SAFE_CONTINUATION}])

        self.requests.clear()
        safe_turn = fixtures.ok(calls=[fixtures.call("xem", {"command": "echo a"}, "a")])
        flagged_turn = fixtures.ok(calls=[fixtures.call("xem", {"command": "echo c"}, "c")])
        returned = fixtures.ok(calls=[fixtures.call("tra_lai", {"can_them": "more"})])
        client = self.gateway([safe_turn, flagged_turn, bad, returned], model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        until = self.clock.monotonic() + 100
        queued = [("safe a", None), ("flagged fixture result", None), ("returned", decide.Verdict("more"))]
        with patch.object(decide, "_execute", side_effect=queued):
            await decide._session(None, None, client, log, "Đề", "data", until, "low", decide._Run(), until,
                                  read=AsyncMock())
        accepted = self.requests[1][1]["messages"]
        # The last accepted message can be the one-time time warning, so compare only the tool pairs.
        self.assertEqual([m["tool_call_id"] for m in accepted if m["role"] == "tool"], ["a"])
        rejected_tools = [m for m in self.requests[2][1]["messages"] if m["role"] == "tool"]
        self.assertEqual((rejected_tools[-1]["tool_call_id"], rejected_tools[-1]["content"]), ("c", "flagged fixture result"))
        self.assertEqual(self.requests[3][1]["messages"], [*accepted, {"role": "user", "content": gateway.SAFE_CONTINUATION}])
        self.assertIn("thinking_token_budget", self.requests[3][1])

    async def test_filtered_decision_does_not_resend_original_data_via_desk_fallback(self):
        client = self.gateway([rejected(), rejected()], model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        session = desk.Desk(None, None, client, log, "Đề", time.monotonic() + 400)
        session.draft = "draft-probe"
        session.last.notes.append("notes-probe")
        with patch.object(session, "_gather", return_value="rejected-data"), \
                patch.object(session, "_web_state", return_value=[]):
            result = await session._decide_once({})
        self.assertFalse(result.ok)
        self.assertIn("bộ lọc", result.text)
        self.assertEqual(session.draft, "")
        self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro"] * 2)
        before, after = (body["messages"] for _, body in self.requests)
        self.assertIn("rejected-data", before[1]["content"])
        self.assertEqual(after[1:], [{"role": "user", "content": "Đề"},
                                     {"role": "user", "content": gateway.SAFE_CONTINUATION}])

    async def test_rendering_and_ocr_defaults(self):
        remote = {"__name__": "test_ocr"}
        exec(docs._REMOTE, remote)
        dpi = remote["render_dpi"]
        self.assertEqual(dpi("anh", 500, (432, 432)), 300)
        self.assertEqual(dpi("chu+nhin", 500, (432, 432)), 200)
        for size in ((595, 842), (842, 842), (200, 1200), (200_000, 220_000)):
            resolution = dpi("anh", 500, size)
            self.assertGreater(resolution, 0)
            pixels = [math.ceil(edge * resolution / 72) for edge in size]
            self.assertLessEqual(max(pixels), 2600)
            self.assertLessEqual(math.prod(pixels), 2600 * 1840)

        source, stem = self.root / "input.pdf", self.root / "image"
        conversions = []

        def convert(*args):
            conversions.append(args)
            if args[-1] == "info:":
                return b"350 700 000000 FFFFFF 000000 FFFFFF"
            args[-1].write_bytes(b"resized")

        remote["run"] = convert
        remote["picture"]({"kieu": "pdf"}, source, stem)
        self.assertIn(("convert", str(source), "-filter", "Lanczos", "-resize", "700x1400!", "-strip",
                       stem.with_suffix(".to.png")), conversions)

        remote["files"] = lambda _: [source]
        remote["kind"] = lambda _: "pdf"
        remote["run"] = Mock(side_effect=OSError("pdfinfo"))
        pages = list(remote["jobs"]({"paths": [source], "pages": "2"}, [], self.root))
        self.assertIsNone(pages[0]["tong_trang"])

        data = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + struct.pack(">II", 2400, 2400)
        reply = SimpleNamespace(content='{"trang":[{"so":1,"noi_dung":"a"},{"so":2,"noi_dung":"b"}]}', finish_reason="stop")
        ocr = SimpleNamespace(chat=AsyncMock(return_value=reply))
        self.assertEqual(await docs.transcribe(ocr, [(1, data), (2, data)], time.monotonic() + 60), {1: "a", 2: "b"})
        ocr.chat.assert_awaited_once()
        self.assertIn("[LỆCH: chữ … ≠ số …]", ocr.chat.call_args.args[0][0]["content"])
        self.assertIn("1?0000 (110000 hoặc 190000)", docs._PROMPT)

    async def test_doc_gaps_follow_files_through_open_and_targeted_retries(self):
        a, b = "/app/a.pdf", "/app/b.pdf"

        def row(n, name, page, total, *, image=None, text=None, error=None):
            return dict(n=n, tep=name, trang=page, tong_trang=total, anh=image, chu=text,
                        loai="chu" if text else "anh", loi=error, trung_voi=None)

        replies = [
            [row(1, a, 1, 2, text="a"), row(2, a, 2, 2, image="a2"), row(3, b, 1, 1, error="unreadable")],
            [], [row(1, b, 1, 1, text="recovered")], [row(1, a, 2, 2, text="recovered")],
        ]
        remote = [dict(trang=rows, bo_qua=[], kem=[]) for rows in replies]
        worker = SimpleNamespace(run=AsyncMock(return_value=box.Result(0, "")), write=AsyncMock(return_value=box.Result(0, "")))
        session = desk.Desk(worker, None, SimpleNamespace(sibling=lambda _: None), None, "Đề", time.monotonic() + 250)
        with patch.object(docs, "find", return_value=([a, b], [])), patch.object(docs, "_remote", side_effect=remote), \
                patch.object(desk, "AUTO_IMAGES", 0):
            await session.open()
            self.assertIn("trang 2", session.gaps[a])
            self.assertIn("trang 1", session.gaps[b])
            self.assertTrue(session.unread)
            await session._read({"paths": b, "pages": "1"})
            self.assertEqual(set(session.gaps), {a, b})
            await session._read({"paths": b, "pages": "1"})
            self.assertEqual(set(session.gaps), {a})
            await session._read({"paths": a, "pages": "2"})
            self.assertFalse(session.gaps or session.unread)
            self.assertEqual(session.done_pages, {a: {1, 2}, b: {1}})
        self.assertEqual(docs.pages_text([9, 2, 10, 9, 11, 4]), "2,4,9-11")

    async def test_doc_gaps_track_deferred_failed_and_inferred_ranges(self):
        source = "/app/report.pdf"
        rows = [dict(n=n, tep=source, trang=n, tong_trang=8, anh=f"image{n}" if n in (2, 3, 4, 5) else None,
                     chu="text" if n in (1, 4) else None, loai="trong" if n == 6 else "chu+nhin" if n == 4 else "anh",
                     loi="unreadable" if n == 7 else None, trung_voi=2 if n == 3 else None) for n in range(1, 8)]
        rows[0]["loai"] = "chu"
        worker = SimpleNamespace(write=AsyncMock(return_value=box.Result(0, "")))
        with patch.object(docs, "_remote", return_value=dict(trang=rows, bo_qua=[], kem=[])):
            got = await docs.read(worker, None, [source], "1-7", time.monotonic() + 100, max_images=0)
        self.assertEqual((got.off, got.lost, got.done, got.total),
                         ({source: [2, 3, 4, 5]}, {source: [7]}, {source: [1, 6]}, {source: 8}))
        self.assertTrue(got.seen)
        session = desk.Desk(worker, None, SimpleNamespace(sibling=lambda _: None), None, "Đề", time.monotonic() + 100)
        session._reconcile(got, subset=True)
        self.assertIn("trang 2-5,8", session.gaps[source])
        self.assertIn("tệp chữ: trang 7", session.gaps[source])
        session._reconcile(docs.Reading("empty", False))
        session._reconcile(docs.Reading("unknown total", False, lost={source: [2]}), subset=True)
        self.assertIn("trang 2-5,8", session.gaps[source])
        session._reconcile(docs.Reading("recovered", True, done={source: [2, 3, 4, 5, 7, 8]}, total={source: 8}), subset=True)
        self.assertFalse(session.gaps)
        self.assertFalse(session.unread)

    async def test_decide_guard_and_code_warning_once_without_blocking_chot(self):
        client = self.gateway([rejected(), fixtures.ok(calls=[fixtures.call("tra_lai", {"can_them": "x"})])])
        log = trace.Trace(self.root / "quyet.json", agent={}, secret="")
        until = self.clock.monotonic() + 100
        try:
            await decide._session(None, None, client, log, "Đề", "bản bị từ chối", until, "low", decide._Run(), until)
        finally:
            await client.close()
        messages = self.requests[-1][1]["messages"]
        self.assertEqual(messages[1]["content"], "Đề")
        self.assertEqual(messages[2]["content"], gateway.SAFE_CONTINUATION)

        source = self.root / "app" / "data"
        source.mkdir(parents=True)
        (source / "input.txt").write_text("HĐTT\nAB-123\nPHD-555\n", encoding="utf8")
        real_output = source.parent / "output"
        real_output.mkdir()
        (real_output / "previous.txt").write_text("CD-456\n", encoding="utf8")
        work = self.root / "work"
        stage = work / "stage"
        worker = box.Box(fixtures.FakeEnv(self.root))
        code = ("from pathlib import Path\n"
                "p = Path('stage/app/output/out.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('[\"HDTT\", \"AB-123\", \"CD-456\", \"PHĐ-555\"]', encoding='utf8')\n")
        last = decide._Run()
        with patch.multiple(decide, ROOT=self.root.as_posix(), WORK=work.as_posix(), STAGE=stage.as_posix(),
                            PLAN=(work / "plan.json").as_posix(), OPS=(work / "ops.sh").as_posix()):
            args = {"name": "chay", "arguments": json.dumps({"ma_python": code})}
            shown, _ = await decide._execute(worker, None, args, last, "Đề", until, until, None, log)
            self.assertTrue(last.ok, shown)
            self.assertIn("Mã HDTT", shown)
            self.assertIn("Có HĐTT", shown)
            self.assertIn("Mã CD-456", shown)
            self.assertIn("Mã PHĐ-555", shown)
            self.assertIn("Có PHD-555", shown)
            self.assertNotIn("Mã AB-123", shown)
            self.assertTrue(last.told["ma_nguon"])
            shown_again, _ = await decide._execute(worker, None, args, last, "Đề", until, until, None, log)
            self.assertNotIn("Chỉ cảnh báo", shown_again)
            todo = ["Kiểm phần sau"]
            args = {"name": "chot", "arguments": json.dumps({"viec_con_lai": todo})}
            _, verdict = await decide._execute(worker, None, args, last, "Đề", until, until, None, log)
            self.assertTrue(verdict.ok)
            self.assertEqual(verdict.todo, todo)
            self.assertIn("Kiểm phần sau", verdict.text)


class KeepAliveHandler(screen_fixtures.Handler):
    protocol_version = "HTTP/1.1"

    def reply(self, code, body):
        if self.command == "POST" and self.server.lose_post:
            self.close_connection = True
            return
        count = len(self.server.requests)
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        if count in self.server.close_after:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        if count in self.server.drop_after:
            self.close_connection = True

    def do_GET(self):
        self.server.requests.append(("GET", self.client_address))
        super().do_GET()

    def do_POST(self):
        self.server.requests.append(("POST", self.client_address))
        super().do_POST()


class ScreenV2Test(fixtures.Base):
    def channel(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        server.requests, server.actions, server.page, server.key_pages = [], [], [], {}
        server.close_after, server.drop_after = set(), set()
        server.color, server.fail, server.sheet, server.lose_post = 0, False, False, False
        serving = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        serving.start()
        self.addCleanup(server.server_close)
        self.addCleanup(serving.join)
        self.addCleanup(server.shutdown)
        token = self.root / "fixture.token"
        token.write_text(screen_fixtures.SECRET, encoding="utf-8")
        return server, dict(kind="http", goc=f"http://127.0.0.1:{server.server_port}", token=token.as_posix())

    def remote(self, payload):
        path = Path(box.OUT_DIR) / "man_hinh.py"
        path.parent.mkdir(exist_ok=True)
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        namespace = {"__file__": path.as_posix()}
        source = screen._REMOTE.rsplit("\ntry:\n    print(json.dumps(main()", 1)[0]
        with patch.object(sys, "argv", [path.as_posix(), "--b64", encoded]):
            exec(source, namespace)
        self.addCleanup(namespace["close_connection"])
        return namespace

    async def test_man_hinh_inline_uses_exactly_one_run_and_no_download(self):
        server, channel = self.channel()
        script = Path(box.OUT_DIR) / "man_hinh.py"
        script.parent.mkdir()
        script.write_text(screen._REMOTE, encoding="utf-8")
        env = fixtures.FakeEnv(self.root)
        worker = box.Box(env)
        gui = screen.Screen(worker, channel)
        with (patch.object(worker, "run", wraps=worker.run) as run,
              patch.object(worker, "write", wraps=worker.write) as write,
              patch.object(worker, "fetch", wraps=worker.fetch) as fetch,
              patch.object(env, "exec", wraps=env.exec) as execute,
              patch.object(env, "download_file", wraps=env.download_file) as download):
            outcome = await gui.act({"buoc": [screen_fixtures.step("go", "chữ thử")]}, 15)

        self.assertTrue(outcome.ok, outcome.text)
        run.assert_awaited_once()
        execute.assert_awaited_once()
        write.assert_not_called()
        fetch.assert_not_called()
        download.assert_not_called()
        _, _, mode, request = shlex.split(run.await_args.args[0])
        self.assertEqual(mode, "--b64")
        self.assertEqual(json.loads(base64.b64decode(request))["buoc"][0]["chu"], "chữ thử")
        self.assertEqual(server.actions, [dict(type="type", text="chữ thử")])
        self.assertEqual(len({addr for _, addr in server.requests}), 1)
        self.assertEqual(outcome.after, screen.COORDINATES)
        self.assertEqual(gui.idle, 0)
        self.assertEqual(gui.shots, list(zip(outcome.labels, outcome.images)))
        recorded = json.loads((script.parent / "1.txt").read_bytes())
        inline = base64.b64decode(recorded["blobs"][recorded["paths"][0]])
        self.assertEqual(outcome.images, ["data:image/png;base64," + base64.b64encode(inline).decode()])
        self.assertEqual(inline, Path(recorded["paths"][0]).read_bytes())
        with Image.open(io.BytesIO(inline)) as picture:
            self.assertEqual(picture.size, (1000, 1000))

    async def test_oversize_request_and_image_use_existing_files_without_replay(self):
        worker = box.Box(None)
        gui = screen.Screen(worker, dict(kind="http", goc="http://127.0.0.1", token="fixture"))
        actions, replies = [], []
        blank = screen_fixtures.png(0)
        bright = screen_fixtures.png(255)

        def request(action=None):
            if action is not None:
                actions.append(action)
            else:
                return bright if actions else blank

        async def write(path, payload):
            target = Path(path)
            target.parent.mkdir(exist_ok=True)
            target.write_text(payload, encoding="utf-8")
            return box.Result(0, "")

        async def run(command, timeout, inline):
            _, _, path = shlex.split(command)
            remote = self.remote(json.loads(Path(path).read_bytes()))
            square = remote["square"]
            remote.update(connect=lambda _: None, http_mode=True, request=request,
                          square=lambda raw: square(raw) + b"\0" * 2_500_000)
            replies.append(remote["main"]())
            return box.Result(0, json.dumps(replies[-1]))

        async def read(path, max_bytes):
            data = Path(path).read_bytes()
            self.assertLessEqual(len(data), max_bytes)
            return data

        typed = "a" * 8_000
        with (patch.object(worker, "write", side_effect=write) as store,
              patch.object(worker, "run", side_effect=run) as execute,
              patch.object(worker, "fetch", side_effect=read) as fetch):
            outcome = await gui.act({"buoc": [screen_fixtures.step("go", typed)]}, 15)
        self.assertTrue(outcome.ok, outcome.text)
        execute.assert_awaited_once()
        store.assert_awaited_once()
        self.assertEqual(actions, [dict(type="type", text=typed)])
        self.assertNotIn("blobs", replies[0])
        path, = replies[0]["paths"]
        fetch.assert_awaited_once_with(path, screen.MAX_IMAGE_BYTES)
        self.assertEqual(base64.b64decode(outcome.images[0].split(",", 1)[1]), Path(path).read_bytes())

    async def test_legacy_response_and_truncated_stdout_recover_without_replay(self):
        worker = box.Box(None)
        gui = screen.Screen(worker, {})
        path = f"{box.OUT_DIR}/mh_1.png"
        receipt = json.dumps(dict(ok=True, text="", paths=[path], doi=True, moi=True, xong=1))
        png = screen_fixtures.png(0, width=1000, height=1000)
        for truncated in (False, True):
            with self.subTest(truncated=truncated):
                output = receipt[:20] if truncated else receipt
                with (patch.object(worker, "run", return_value=box.Result(0, output, "saved.json")) as run,
                      patch.object(worker, "fetch", side_effect=[receipt.encode(), png] if truncated else [png]) as fetch):
                    result = await gui.act({"buoc": [screen_fixtures.step("phim", "Down")]}, 15)
                self.assertTrue(result.ok, result.text)
                run.assert_awaited_once()
                self.assertEqual([call.args[0] for call in fetch.await_args_list],
                                 ["saved.json", path] if truncated else [path])

    async def test_refresh_after_check_replaces_inline_image_or_fetches_it(self):
        worker = box.Box(None)
        path, checkpoint = (f"{box.OUT_DIR}/{name}" for name in ("mh_1.png", "mh_tam.png"))
        old, updated = (screen_fixtures.png(value, width=1000, height=1000) for value in (40, 80))
        encode = lambda png: base64.b64encode(png).decode()
        steps = [screen_fixtures.step("chup"), screen_fixtures.step("kiem", "đúng"), screen_fixtures.step("go", "abc")]
        first = dict(ok=True, text="", paths=[path], moi=True, xong=1,
                     blobs={path: encode(old), checkpoint: encode(old)})
        for data in (updated, updated[:-12], None):
            with self.subTest(inline=data is updated, cut=data is not None and data is not updated):
                gui = screen.Screen(worker, {})
                gui.look = AsyncMock(return_value="")
                last = dict(ok=True, text="", paths=[], doi=True, xong=3, cap_nhat=[path],
                            blobs={path: encode(data)} if data else {})
                with (patch.object(worker, "run", side_effect=[box.Result(0, json.dumps(first)),
                                                               box.Result(0, json.dumps(last))]) as run,
                      patch.object(worker, "fetch", return_value=updated) as fetch):
                    result = await gui.act({"buoc": steps}, 15)
                self.assertTrue(result.ok, result.text)
                self.assertEqual(run.await_count, 2)
                batches = [json.loads(base64.b64decode(shlex.split(c.args[0])[-1])) for c in run.await_args_list]
                self.assertEqual([[s["loai"] for s in b["buoc"]] for b in batches], [["chup"], ["go"]])
                gui.look.assert_awaited_once()
                self.assertEqual(gui.look.await_args.args[:2], (old, "đúng"))
                self.assertEqual(gui.count, 1)
                self.assertEqual(result.images, ["data:image/png;base64," + encode(updated)])
                self.assertEqual(gui.shots, list(zip(["Ảnh 1:"], result.images)))
                if data is updated:
                    fetch.assert_not_called()
                else:
                    fetch.assert_awaited_once_with(path, screen.MAX_IMAGE_BYTES)

    def test_inline_image_budget_includes_exact_boundary(self):
        remote = self.remote({"inline_imgs": True})
        paths = [Path(box.OUT_DIR) / name for name in ("first.png", "over.png", "last.png")]
        for path, size in zip(paths, (2_499_999, 2, 1)):
            path.write_bytes(b"x" * size)
        result = remote["with_images"]({}, list(map(str, paths)))
        blobs = {path: len(base64.b64decode(data)) for path, data in result["blobs"].items()}
        self.assertEqual(blobs, {str(paths[0]): 2_499_999, str(paths[2]): 1})

    async def test_inline_command_budget_includes_exact_boundary(self):
        worker = box.Box(None)
        request = {"channel": {}, "buoc": [screen_fixtures.step("go", "chữ")]}
        payload = json.dumps(dict(request, limit=12, inline_imgs=True), ensure_ascii=False).encode()
        encoded = base64.b64encode(payload).decode()
        for cap in (len(encoded), len(encoded) - 1):
            with (patch.object(screen, "_INLINE_ARG_LIMIT", cap),
                  patch.object(worker, "write", return_value=box.Result(0, "")) as write,
                  patch.object(worker, "run", return_value=box.Result(0, "{}")) as run):
                await screen._invoke(worker, request, 12)
            run.assert_awaited_once()
            args = shlex.split(run.await_args.args[0])[2:]
            if cap == len(encoded):
                self.assertEqual(args, ["--b64", encoded])
                write.assert_not_called()
            else:
                self.assertEqual(args, [f"{box.OUT_DIR}/man_hinh.json"])
                write.assert_awaited_once_with(args[0], payload.decode())

    def test_http_reuses_drained_connection_reopens_and_never_retries_post(self):
        server, channel = self.channel()
        remote = self.remote({})
        remote["connect"](channel)
        request = remote["request"]
        server.close_after = {2}
        server.drop_after = {3}
        for _ in range(4):
            self.assertTrue(request().startswith(b"\x89PNG"))
        first, second, third, fourth = [addr for method, addr in server.requests if method == "GET"]
        self.assertEqual(first, second)
        self.assertEqual(len({second, third, fourth}), 3)

        server.lose_post = True
        action = dict(type="key", keys=["Return"])
        with self.assertRaises((OSError, http.client.HTTPException)):
            request(action)
        self.assertEqual(server.actions, [action])
        self.assertIsNone(remote["conn"])
        self.assertTrue(request().startswith(b"\x89PNG"))
        post, next_get = server.requests[-2:]
        self.assertEqual(post, ("POST", fourth))
        self.assertEqual(next_get[0], "GET")
        self.assertNotEqual(next_get[1], fourth)

    def test_pillow_geometry_and_legacy_resize(self):
        remote = self.remote({})
        source = Image.new("L", (321, 161))
        source.paste(255, (161, 0, 321, 161))
        raw = io.BytesIO()
        source.save(raw, "PNG")
        raw = raw.getvalue()
        with patch.object(remote["subprocess"], "run", side_effect=AssertionError("Pillow should stay in process")):
            frame = remote["Frame"](raw)
            squared = remote["square"](raw)
        self.assertEqual((frame.w, frame.h, frame.stride), (321, 161, 161))
        self.assertEqual((len(frame.full), len(frame.gray)), (321 * 161, 161 * 81))
        self.assertEqual(frame.point(500, 500), (160, 80))
        self.assertEqual(frame.point(1000, 1000), (320, 160))
        with Image.open(io.BytesIO(squared)) as picture:
            self.assertEqual(picture.size, (1000, 1000))
            self.assertEqual(picture.convert("L").getpixel((100, 500)), 0)
            self.assertEqual(picture.convert("L").getpixel((900, 500)), 255)

        remote["Image"] = None
        with patch.object(remote["subprocess"], "run", return_value=SimpleNamespace(stdout=squared)) as convert:
            self.assertEqual(remote["square"](raw), squared)
            self.assertIn("1000x1000!", convert.call_args.args[0])
        with patch.object(remote["subprocess"], "run", side_effect=FileNotFoundError):
            self.assertEqual(remote["square"](squared), squared)
            with self.assertRaisesRegex(ValueError, "1000x1000"):
                remote["square"](raw)

        with (patch.object(remote["shutil"], "which", return_value="convert"),
              patch.dict(remote, {"run": Mock(return_value=frame.gray)})):
            full = Path(box.OUT_DIR) / "mh_xam"
            full.write_bytes(frame.full)
            self.assertEqual(remote["grays"](raw), (frame.full, frame.gray))
            self.assertIn("161x81!", remote["run"].call_args.args)
        edge, error = screen._read_steps([screen_fixtures.step("bam", x=1000, y=0)])
        self.assertEqual((edge[0]["x"], edge[0]["y"], error), (1000, 0, ""))
        for x in (1000.1, "9" * 350):
            with self.subTest(x=x):
                self.assertIn("ngoài ảnh", screen._read_steps([screen_fixtures.step("bam", x=x)])[1])

    def test_fast_settle_needs_two_matching_frames_and_falls_back_on_motion(self):
        remote = self.remote({})
        frame = remote["Frame"]
        before, changed, later = [frame(screen_fixtures.png(value)) for value in (0, 100, 255)]
        remote["http_mode"] = True
        for step in (("go", "chữ"), ("phim", "Down"), ("cuon_xuong", "3"), ("cuon_len", "3")):
            self.assertTrue(remote["fast_step"](*step))
        self.assertFalse(remote["fast_step"]("phim", "Return"))

        now, sleeps = 0.0, []

        def sleep(seconds):
            nonlocal now
            now += seconds
            sleeps.append(seconds)

        remote.update(time=SimpleNamespace(monotonic=lambda: now, sleep=sleep), deadline=10)
        remote["shot"] = Mock(side_effect=[changed, frame(changed.png)])
        result = remote["stable"](fast=True, before=before)
        self.assertEqual((result.png, result.settled), (changed.png, True))
        self.assertEqual(sleeps, [0.12, 0.12])

        sleeps.clear()
        remote["shot"] = Mock(side_effect=[changed, later, frame(later.png), frame(later.png)])
        result = remote["stable"](fast=True, before=before)
        self.assertEqual((result.png, result.settled), (later.png, True))
        self.assertEqual(sleeps, [0.12, 0.12, 0.3, 0.25])

    def test_pillow_geometry_for_fields_and_row_identity_survives_saved_preview(self):
        remote = self.remote({})

        def draw(shift):
            image = Image.new("L", (641, 321), 255)
            pen = ImageDraw.Draw(image)
            pen.rectangle((360, 47, 560, 80), outline=0)
            for x in (70, 180):
                pen.rectangle((x + shift, 60, x + shift + 4, 70), fill=0)
            out = io.BytesIO()
            image.save(out, "PNG")
            return remote["Frame"](out.getvalue())

        old, shifted = draw(0), draw(8)
        x, y = old.point(700, 206)
        self.assertEqual((x, y), (449, 66))
        self.assertEqual(remote["field"](old, x, y), (360, 560, 48, 79, True))
        path = Path(box.OUT_DIR) / "mh_1.png"
        old.save(path)
        with Image.open(path) as preview:
            self.assertEqual(preview.size, (1000, 1000))
        old = remote["Frame"].load(path.with_suffix(".gray"))
        self.assertEqual(remote["field"](old, x, y), remote["field"](shifted, x, y))
        self.assertFalse(remote["other_row"](old, old, 360, 58, 74))
        self.assertTrue(remote["other_row"](shifted, old, 360, 58, 74))
        raw, ink = old.rough(0, 360, 58, 74)
        self.assertEqual(remote["groups"](ink, raw), [[70, 74], [180, 184]])

    def test_clicks_wait_for_delayed_page_or_dialog_even_at_check_boundary(self):
        for kind in ("bam", "bam_dup"):
            with self.subTest(kind=kind):
                remote = self.remote(dict(channel={}, start=1, tam=(kind == "bam_dup"),
                                          buoc=[screen_fixtures.step(kind)]))
                frame = remote["Frame"]
                old, new = [frame(screen_fixtures.png(value)) for value in (0, 255)]
                now = 0.0

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                def shot():
                    return old if now < 1.2 else new

                remote.update(time=SimpleNamespace(monotonic=lambda: now, sleep=sleep), deadline=10,
                              connect=lambda _: None, shot=shot, perform=Mock(return_value=""))
                result = remote["sequence"]()
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["xong"], 1)
                remote["perform"].assert_called_once()
                path = Path(box.OUT_DIR) / "mh_tam.png" if kind == "bam_dup" else result["paths"][0]
                with Image.open(path) as picture:
                    self.assertEqual(picture.size, (1000, 1000))
                    self.assertEqual(picture.convert("L").getpixel((20, 20)), 255)
                self.assertGreaterEqual(now, 1.45)


class SafeguardsV2Test(fixtures.Base):
    async def test_screen_checker_is_swift_but_ocr_keeps_the_reader_and_settings(self):
        image = screen_fixtures.png(255)
        responses = [fixtures.ok("ĐÚNG"), fixtures.ok('{"trang":[{"so":1,"noi_dung":"bản chép"}]}')]
        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-pro,fixture/v-swift"}):
            client = self.gateway(responses, model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        session = desk.Desk(None, None, client, log, "Đề", time.monotonic() + 100)
        self.assertIs(session.checker.pacer, client.sibling("v-swift").pacer)
        self.assertIs(session.reader.pacer, client.pacer)
        self.assertIsNot(session.checker.pacer, session.reader.pacer)
        self.assertEqual(await session.look(image, "đúng mục", 40), "")

        source = "/app/report.pdf"
        saved = "/tmp/report.txt"

        async def ocr(_box, reader, paths, pages, deadline, on_reply, **options):
            self.assertIs(reader, session.reader)
            self.assertEqual((paths, pages, deadline), ([source], "", session.deadline - 30))
            self.assertEqual(options, dict(max_images=None, seen=session.copies, force=False, task="Đề"))
            got = await docs.transcribe(reader, [(1, image)], deadline, on_reply=on_reply)
            return docs.Reading(got[1], True, saved=saved, done={source: [1]}, off={source: [2]}, total={source: 2})

        with patch.object(docs, "read", side_effect=ocr):
            outcome = await session._read({"paths": [source]})
        self.assertEqual((outcome.text, outcome.saved), ("bản chép", saved))
        self.assertIn("trang 2", session.gaps[source])
        self.assertTrue(session.unread)
        verifier, reader = [body for _, body in self.requests]
        self.assertEqual((verifier["model"], reader["model"]), ("fixture/v-swift", "fixture/v-pro"))
        self.assertEqual((verifier["max_tokens"], reader["max_tokens"]), (300, 16384))
        self.assertEqual(reader["response_format"], docs._FORMAT)
        for body in (verifier, reader):
            self.assertNotIn("reasoning_effort", body)
            self.assertNotIn("chat_template_kwargs", body)

        with patch.dict(os.environ, {"VNPTAI_MODELS": ""}):
            pro_only = self.gateway([fixtures.ok("ĐÚNG")], model="fixture/v-pro")
        self.addAsyncCleanup(pro_only.close)
        alone = desk.Desk(None, None, pro_only, log, "Đề", time.monotonic() + 100)
        self.assertIs(alone.checker, alone.reader)
        self.assertEqual(await alone.look(image, "đúng mục", 40), "")
        self.assertEqual(self.requests[-1][1]["model"], "fixture/v-pro")

    async def test_web_deadline_caps_only_the_read_commands(self):
        worker = SimpleNamespace(run=AsyncMock(return_value=box.Result(0, "[]")),
                                 write=AsyncMock(return_value=box.Result(0, "")))
        session = web.Web(worker)
        self.assertIsNone(session.deadline)
        await session.collect("rows.json", "", [])
        self.assertEqual(worker.run.await_args.args[1], 120)
        session.deadline = 118.9
        with patch.object(web, "time", SimpleNamespace(monotonic=lambda: 100)):
            for kind in ("do", "xem", "bo", "tai", "form", "thu", "so"):
                await session._run(kind)
                self.assertEqual(worker.run.await_args.args[1], 13, kind)
            await session.probe(8)
            self.assertEqual(worker.run.await_args.args[1], 8)
            await session.send("plan.json", 40)
            self.assertEqual(worker.run.await_args.args[1], 53)
            await session.mark([])
            self.assertEqual(worker.run.await_args.args[1], 10)
            await session._run("song", limit=15)
            self.assertEqual(worker.run.await_args.args[1], 15)
            session.deadline = 101
            await session.ledger()
            self.assertEqual(worker.run.await_args.args[1], 1)
            session.deadline = 100.1
            for kind in ("do", "xem", "bo", "tai", "form", "thu", "so"):
                await session._run(kind)
                self.assertAlmostEqual(worker.run.await_args.args[1], 0.1)
            worker.run.reset_mock()
            for deadline in (100, 99):
                session.deadline = deadline
                for kind in ("do", "xem", "bo", "tai", "form", "thu", "so"):
                    expired = await session._run(kind)
                    self.assertFalse(expired.ok)
                    self.assertIn("Hết giờ", expired.text)
            worker.run.assert_not_called()
            await session.send("plan.json", 40)
            self.assertEqual(worker.run.await_args.args[1], 53)

    async def test_agent_continues_after_open_failure_with_original_screen_deadline(self):
        connected = screen.Screen(None, {})
        connected.first = AsyncMock(return_value=Outcome("màn hình"))
        browser = web.Web(None)
        start = self.clock.monotonic()
        with (patch.object(agent.Screen, "detect", return_value=connected),
              patch.object(agent.Web, "start", return_value=browser),
              patch.object(desk.Desk, "_app_files", return_value=[]),
              patch.object(desk.Desk, "open", side_effect=OSError("OCR failed")) as opened,
              patch.object(desk.Desk, "salvage") as saved):
            trajectory, _ = await self.play([fixtures.FINISH], time_budget=100, flow="quyet")
        opened.assert_awaited_once()
        saved.assert_awaited_once()
        self.assertAlmostEqual(browser.deadline, start + 120, delta=1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual((self.requests[0][1]["reasoning_effort"], self.requests[0][1]["thinking_token_budget"]), ("low", 600))
        self.assertTrue(any("xong" in s["message"] for s in trajectory["steps"] if s.get("message")))

        self.requests.clear()
        with (patch.object(agent.Screen, "detect", return_value=None),
              patch.object(agent.Web, "start", return_value=None),
              patch.object(desk.Desk, "open", side_effect=OSError("OCR failed")),
              patch.object(desk.Desk, "decide_now") as eager):
            await self.play([fixtures.FINISH], time_budget=100, flow="quyet")
        eager.assert_not_called()
        self.assertIn("Đề thử", self.requests[0][1]["messages"][1]["content"])

    async def test_salvage_missing_outputs_only_copies_available_files(self):
        worker = SimpleNamespace(run=AsyncMock(return_value=box.Result(0, "/app/output/partial.txt")))
        browser = SimpleNamespace(send=AsyncMock())
        saved = decide.STAGE + "/app/output/saved.txt"
        partial = decide.STAGE + "/app/output/partial.txt"
        plan = [dict(ma="job", than='{"amount":0}')]
        last = decide._Run(ok=True, plan=plan, jobs=1, ops="sqlite3 records.db", files=[partial], saved=[saved])
        verdict = await decide.salvage(worker, browser, last, "Ghi /app/output/saved.txt và /app/output/required.txt.",
                                       time.monotonic() + 100)
        self.assertTrue(verdict.ok)
        self.assertFalse(verdict.complete or verdict.clear or verdict.sent)
        self.assertIn("thiếu tệp đề đòi: /app/output/required.txt", verdict.text)
        self.assertNotIn("thiếu tệp đề đòi: /app/output/saved.txt", verdict.text)
        self.assertEqual((last.plan, last.jobs, last.ops, last.saved), (plan, 1, "sqlite3 records.db", [saved, partial]))
        worker.run.assert_awaited_once()
        self.assertIn("cp -r", worker.run.await_args.args[0])
        self.assertNotIn(decide.OPS, worker.run.await_args.args[0])
        browser.send.assert_not_called()

    async def test_salvage_blocks_only_whole_placeholders_even_past_preview_limit(self):
        browser = SimpleNamespace(send=AsyncMock(return_value=[dict(ma="job", trang_thai="DA_GUI")]),
                                  dry_run=AsyncMock(return_value=[dict(ma="job", ok=True, than='{"truncated":"')]))
        worker = SimpleNamespace(run=AsyncMock(return_value=box.Result(0, "")))
        until = time.monotonic() + 100
        for value in ("TODO", " PLACEHOLDER ", "XXX", "<...>", "<mã cần điền>", "...", "…", "todo"):
            with self.subTest(value=value):
                plan = [dict(ma="job", than=json.dumps({"rows": [{"cell": value}]}))]
                verdict = await decide.salvage(worker, browser, decide._Run(ok=True, plan=plan, jobs=1, ops="change"), "Đề", until)
                self.assertFalse(verdict.complete or verdict.clear or verdict.sent)
                self.assertIn("kế hoạch còn giá trị giữ chỗ", verdict.text)
                browser.send.assert_not_called()
                worker.run.assert_not_called()

        raw = json.dumps([dict(ma="job", json={"note": "x" * 650, "rows": [dict(cell="TODO")]})])
        _, plan, ok = await decide._check_plan(browser, raw)
        self.assertTrue(ok)
        verdict = await decide.salvage(worker, browser, decide._Run(ok=True, plan=plan, jobs=1), "Đề", until)
        self.assertIn("kế hoạch còn giá trị giữ chỗ", verdict.text)
        browser.send.assert_not_called()

        body = {"TODO": 0, "cells": [0, "0", "TODO item", "ID-XXX", "note ... more", "<tag>content</tag>", "đang … sửa"]}
        plan = [dict(ma="job", than=json.dumps(body))]
        verdict = await decide.salvage(worker, browser, decide._Run(ok=True, plan=plan, jobs=1, ops="change"), "Đề", until)
        self.assertTrue(verdict.complete and verdict.clear and verdict.sent)
        browser.send.assert_awaited_once()
        worker.run.assert_awaited_once()
        self.assertIn(decide.OPS, worker.run.await_args.args[0])

    async def test_salvage_rejects_placeholder_from_normalized_form_body(self):
        remote = {"__file__": str(self.root / "web.py"), "__name__": "fixture"}
        exec(web._LIB, remote)
        raw_body = dict(note="x" * 800)
        prepared = dict(truong=dict(raw_body, z_default=["TODO"]), doi=[], tep={}, danh={})
        remote.update(chuan_bi=lambda job: (prepared, []), so=lambda: [],
                      encode=lambda r, job: ("key",), khoa_neu=lambda job, r: "next",
                      khoa_khai=lambda job, r: "check", hide=lambda s: s,
                      KIEM=self.root / "checked.json")
        job = dict(ma="job", truong=raw_body)
        checks = remote["thu"]([job])
        self.assertTrue(checks[0]["ok"], checks)
        self.assertNotIn("TODO", checks[0]["than"])
        browser = SimpleNamespace(dry_run=AsyncMock(return_value=checks), send=AsyncMock())
        worker = SimpleNamespace(run=AsyncMock())
        _, plan, ok = await decide._check_plan(browser, json.dumps([job]))
        self.assertTrue(ok)
        result = await decide.salvage(worker, browser, decide._Run(ok=True, plan=plan, jobs=1), "Đề", time.monotonic() + 100)
        self.assertIn("kế hoạch còn giá trị giữ chỗ", result.text)
        browser.send.assert_not_called()

    async def test_failed_v_pro_thinking_recovery_is_bounded_and_requires_first_tools(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        note = "Đối chiếu phần tiếp"
        chot = fixtures.ok(calls=[fixtures.call("chot", {"viec_con_lai": [note]})])
        run = fixtures.ok(calls=[fixtures.call("chay", {"ma_python": "print('fixture')"})])

        def fail_pro():
            self.clock.offset = 365
            return rejected("invalid parameter", "invalid_parameter")

        async def run_flash(_worker, _web, _code, last, *_rest):
            self.assertFalse(last.ok)
            last.ok, last.nothing, last.fixing = True, True, False
            return "Fixture run succeeded"

        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-flash"}):
            client = self.gateway([fail_pro, run, chot], model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        session = desk.Desk(None, None, client, log, "Đề", until)
        with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
              patch.object(session, "_gather", return_value="data"),
              patch.object(decide, "_try", side_effect=run_flash),
              patch.object(session, "_ask", wraps=session._ask) as ask,
              patch.object(decide.History, "room", return_value=4096)):
            outcome = await session._decide({})
        self.assertTrue(outcome.ok, outcome.text)
        self.assertEqual(ask.await_args_list[1:], [call("v-flash", "on", "data", reserve=5, first_required=True)])
        self.assertEqual(session.todo, [note])
        self.assertIn(note, outcome.text)
        pro, first, second = [body for _, body in self.requests]
        self.assertEqual([p["model"] for p in (pro, first, second)], ["fixture/v-pro", "fixture/v-flash", "fixture/v-flash"])
        self.assertEqual(pro["reasoning_effort"], "low")
        self.assertEqual(first["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual((first["tool_choice"], first["max_tokens"]), ("required", 8192))
        self.assertEqual((second["tool_choice"], second["max_tokens"]), ("auto", 4096))
        self.assertTrue(first["tools"])
        self.assertLessEqual(max(self.timeouts[1:]), 30)

    async def test_failed_v_pro_preserves_usable_run_for_finalize_or_salvage(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        code = "print('fixture')"
        output = f"/app/output/{self.root.name}.txt"
        shown = "Staged fixture result"
        for left, models in ((45.01, "fixture/v-flash"), (45.01, "fixture/v-swift"),
                             (45, "fixture/v-flash"), (44.99, "fixture/v-flash"),
                             (25.01, "fixture/v-flash"), (25, "fixture/v-flash"), (24.99, "fixture/v-flash")):
            with self.subTest(left=left, models=models):
                self.clock.offset = 0
                self.requests.clear()
                run = fixtures.ok(calls=[fixtures.call("chay", {"ma_python": code})])
                chot = fixtures.ok(calls=[fixtures.call("chot", {})])
                with patch.dict(os.environ, {"VNPTAI_MODELS": models}):
                    client = self.gateway([run, chot], model="fixture/v-pro")
                self.addAsyncCleanup(client.close)
                worker = SimpleNamespace(run=AsyncMock(return_value=box.Result(0, output)))
                log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
                session = desk.Desk(worker, None, client, log, f"Ghi {output}", until)
                prior = session.last

                async def run_pro(_worker, _web, _code, last, *_rest):
                    last.ok, last.fixing = True, False
                    last.files = [decide.STAGE + output]
                    self.clock.offset = 400 - left
                    return shown

                with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
                      patch.object(session, "_gather", return_value="data"),
                      patch.object(decide, "_try", side_effect=run_pro) as run_script,
                      patch.object(session, "_ask", wraps=session._ask) as ask,
                      patch.object(decide, "salvage", wraps=decide.salvage) as salvage):
                    outcome = await session._decide({})

                self.assertTrue(outcome.finished, outcome.text)
                self.assertEqual((prior.ok, prior.half, prior.code, prior.shown), (True, False, code, shown))
                self.assertEqual(session.last.saved, [decide.STAGE + output])
                run_script.assert_awaited_once()
                if left > 45 and models == "fixture/v-flash":
                    self.assertEqual(ask.await_args_list[1:], [call("v-flash", "off", "data")])
                    salvage.assert_not_awaited()
                    self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro", "fixture/v-flash"])
                    request = self.requests[1][1]
                    self.assertNotIn("chat_template_kwargs", request)
                    self.assertEqual(request["temperature"], 0.7)
                    self.assertIn(shown, request["messages"][1]["content"])
                    self.assertIn("gọi `chot` ngay, không chạy lại", request["messages"][1]["content"])
                else:
                    self.assertEqual(ask.await_count, 1)
                    self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro"])
                    salvage.assert_awaited_once_with(worker, None, prior, session.instruction, until, client, log)
                    self.assertIs(salvage.await_args.args[2], prior)
                    self.assertIn("harness nhận kết quả", outcome.text)

    async def test_reserve_after_successful_pro_run_salvages_all_staged_files(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        work = self.root / "work"
        stage = work / "stage"
        outputs = {f"fixture-{i:02d}.xlsx": f"fixture {i}\n".encode() for i in range(25)}
        code = ("from pathlib import Path\n"
                f"for name, content in {outputs!r}.items():\n"
                "    (Path('stage/app/output') / name).write_bytes(content)\n"
                "print('fixture complete')\n")
        instruction = "Ghi các tệp " + ", ".join(f"/app/output/{name}" for name in outputs)
        run = fixtures.ok(calls=[fixtures.call("chay", {"ma_python": code})])
        rewrite = fixtures.ok(calls=[fixtures.call("chay", {"ma_python": "print('unexpected rewrite')"})])
        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-flash"}):
            client = self.gateway([run, rewrite], model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        worker = box.Box(fixtures.FakeEnv(self.root))
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        session = desk.Desk(worker, None, client, log, instruction, until)
        prior = session.last
        run_script = decide._try

        async def cross_reserve(*args):
            shown = await run_script(*args)
            self.assertIn("exit=0", shown)
            self.assertTrue(prior.ok, shown)
            self.assertFalse(prior.half)
            self.assertEqual(len(prior.files), len(outputs))
            self.assertFalse((self.root / "app" / "output").exists())
            self.clock.offset = 365
            return shown

        with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
              patch.multiple(decide, ROOT=self.root.as_posix(), WORK=work.as_posix(), STAGE=stage.as_posix(),
                             PLAN=(work / "plan.json").as_posix(), OPS=(work / "ops.sh").as_posix()),
              patch.object(session, "_gather", return_value="data"),
              patch.object(decide, "_try", side_effect=cross_reserve) as ran,
              patch.object(decide, "salvage", wraps=decide.salvage) as salvage):
            outcome = await session._decide({})

        self.assertTrue(outcome.finished, outcome.text)
        self.assertIn("harness nhận kết quả", outcome.text)
        ran.assert_awaited_once()
        self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro"])
        salvage.assert_awaited_once_with(worker, None, prior, instruction, until, client, log)
        self.assertIs(salvage.await_args.args[2], prior)
        self.assertCountEqual(session.last.saved, [(stage / "app" / "output" / name).as_posix() for name in outputs])
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / "app" / "output").iterdir()}, outputs)

    async def test_salvage_still_blocks_unfinished_edits_with_side_effects(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        run = fixtures.ok(calls=[fixtures.call("chay", {"ma_python": "print('fixture')"})])
        invalid = fixtures.ok(calls=[fixtures.call("chay", "invalid arguments")])

        def fail_pro():
            self.clock.offset = 365
            return rejected("invalid parameter", "invalid_parameter")

        for fields in ({"jobs": 1, "plan": [{"ma": "fixture"}]}, {"ops": "echo fixture"}):
            with self.subTest(fields=fields):
                self.clock.offset = 0
                self.requests.clear()
                with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-flash"}):
                    client = self.gateway([run, invalid, fail_pro], model="fixture/v-pro")
                self.addAsyncCleanup(client.close)
                worker = SimpleNamespace(run=AsyncMock())
                browser = SimpleNamespace(send=AsyncMock())
                log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
                session = desk.Desk(worker, browser, client, log, "Đề", until)
                prior = session.last

                async def run_pro(_worker, _web, _code, last, *_rest):
                    last.ok, last.fixing = True, False
                    for name, value in fields.items():
                        setattr(last, name, value)
                    return "Fixture run succeeded"

                with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
                      patch.object(session, "_web_state", return_value=[]),
                      patch.object(session, "_gather", return_value="data"),
                      patch.object(decide, "_try", side_effect=run_pro) as ran,
                      patch.object(decide, "salvage", wraps=decide.salvage) as salvage):
                    outcome = await session._decide({})

                self.assertFalse(outcome.ok or outcome.finished, outcome.text)
                self.assertEqual((prior.ok, prior.half, prior.fixing), (True, False, True))
                self.assertIs(session.last, prior)
                self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro"] * 3)
                ran.assert_awaited_once()
                salvage.assert_awaited_once_with(worker, browser, prior, session.instruction, until, client, log)
                self.assertNotIn("harness nhận kết quả", outcome.text)
                worker.run.assert_not_awaited()
                browser.send.assert_not_awaited()

    async def test_recovery_respects_clean_v_pro_missing_flash_and_short_time(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        for models, good, left in (("fixture/v-flash", True, 400), ("", False, 80),
                                   ("fixture/v-flash", False, 24.99), ("fixture/v-flash", False, 25)):
            with self.subTest(models=models, success=good, left=left):
                self.clock.offset = 0
                self.requests.clear()

                def respond():
                    self.clock.offset = 400 - left
                    return fixtures.ok(calls=[fixtures.call("chot", {})]) if good else rejected("invalid parameter", "invalid_parameter")

                with patch.dict(os.environ, {"VNPTAI_MODELS": models}):
                    client = self.gateway([respond], model="fixture/v-pro")
                self.addAsyncCleanup(client.close)
                log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
                session = desk.Desk(None, None, client, log, "Đề", until)
                session.last.ok = good
                with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
                      patch.object(session, "_gather", return_value="data")):
                    outcome = await session._decide({})
                self.assertEqual((outcome.ok, outcome.finished), (good, good))
                self.assertEqual([body["model"] for _, body in self.requests], ["fixture/v-pro"])

    async def test_expired_v_pro_session_with_half_run_enters_r9_just_above_25_seconds(self):
        self.clock.track_elapsed = False
        until = self.clock.monotonic() + 400
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        def last_error():
            self.clock.offset = 374.99
            return fixtures.err(500)

        chot = fixtures.ok(calls=[fixtures.call("chot", {})])
        with patch.dict(os.environ, {"VNPTAI_MODELS": "fixture/v-swift,fixture/v-flash"}):
            client = self.gateway([last_error, chot], model="fixture/v-pro")
        self.addAsyncCleanup(client.close)
        log = trace.Trace(self.root / "trajectory.json", agent={}, secret="")
        session = desk.Desk(None, None, client, log, "Đề", until)
        session.last.ok = session.last.half = True
        session.last.told["chay_do"] = True  # The earlier finalize attempt already asked about the partial run.
        self.assertIsNone(await decide.salvage(None, None, session.last, session.instruction, until))
        with (patch.object(desk, "time", fake_time), patch.object(decide, "time", fake_time),
              patch.object(session, "_gather", return_value="data")):
            result = await session._decide({})
        self.assertTrue(result.finished, result.text)
        primary, rescue = [body for _, body in self.requests]
        self.assertEqual((primary["model"], primary["tool_choice"], primary["reasoning_effort"]),
                         ("fixture/v-pro", "auto", "low"))
        self.assertEqual((rescue["model"], rescue["tool_choice"]), ("fixture/v-flash", "required"))
        self.assertEqual(rescue["chat_template_kwargs"], {"enable_thinking": True})
        self.assertGreaterEqual(rescue["max_tokens"], 8192)
        self.assertEqual(client.models, ["fixture/v-pro", "fixture/v-swift", "fixture/v-flash"])
