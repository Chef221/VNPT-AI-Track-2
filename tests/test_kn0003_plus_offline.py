"""Offline regressions for the selective KN-Goi 5 port."""
import errno
import json
import math
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import openai
from harbor.models.agent.context import AgentContext

from tests import test_t2_offline as fixtures
from t2_harness import agent, box, decide, desk, docs, gateway, trace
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
