"""Test offline cho các tính năng port từ origin/tipu lên nhánh TnH."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

import openai
from harbor.models.agent.context import AgentContext

try:
    import httpx2 as httpx
except ImportError:
    import httpx

from t2_harness import agent as agent_mod
from t2_harness import box as box_mod
from t2_harness import decide as decide_mod
from t2_harness import desk as desk_mod
from t2_harness import docs as docs_mod
from t2_harness import gateway as gw
from t2_harness import screen as screen_mod
from t2_harness import web as web_mod
from t2_harness.history import History
from t2_harness.trace import Trace

from tests.test_t2_offline import FakeEnv, KEY, PNG, URL, call, err, ok, streamed

PRO = "vnptai-hackathon-2026/v-pro"
SWIFT = "vnptai-hackathon-2026/v-swift"
FLASH = "vnptai-hackathon-2026/v-flash"


def _make_gateway(responses, model=PRO, models=None):
    queue = list(responses)
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        requests.append((request.url.path, body))
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(item):
            item = item()
        return streamed(item)

    env_models = models if models is not None else f"{PRO},{SWIFT},{FLASH}"
    with mock.patch.dict(os.environ, {"VNPTAI_MODELS": env_models}):
        g = gw.Gateway(URL, KEY, model, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return g, requests


def _content_400(message="blocked by AI guard policy"):
    return httpx.Response(400, json={"error": {"message": message, "code": "content_filter", "type": "invalid_request_error"}})


class BoxPortTest(unittest.IsolatedAsyncioTestCase):
    async def test_upload_file_and_dir_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uploads = []

            class UploadEnv(FakeEnv):
                async def upload_file(self, local: Path, remote: str) -> None:
                    uploads.append((remote, local.read_bytes()))
                    Path(remote).write_bytes(local.read_bytes())

            env = UploadEnv(root)
            box = box_mod.Box(env)
            target1 = str(root / "sub" / "a.txt")
            target2 = str(root / "sub" / "b.txt")
            with mock.patch.object(box_mod, "OUT_DIR", str(root / ".t2")):
                r1 = await box.write(target1, "xin chào")
                r2 = await box.write(target2, "tạm biệt")
            self.assertTrue(r1.ok and r2.ok)
            self.assertEqual(len(uploads), 2)
            self.assertEqual(Path(target1).read_text("utf-8"), "xin chào")
            self.assertEqual(Path(target2).read_text("utf-8"), "tạm biệt")
            self.assertEqual(box.count, 1)  # mkdir -p chỉ chạy 1 lần cho cùng thư mục

    async def test_upload_file_fallback_to_base64(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            class FailingUploadEnv(FakeEnv):
                async def upload_file(self, local: Path, remote: str) -> None:
                    raise OSError("upload disabled")

            box = box_mod.Box(FailingUploadEnv(root))
            target = str(root / "sub" / "fb.txt")
            with mock.patch.object(box_mod, "OUT_DIR", str(root / ".t2")):
                res = await box.write(target, "fallback ok")
            self.assertTrue(res.ok)
            self.assertEqual(Path(target).read_text("utf-8"), "fallback ok")

    async def test_prepare_stops_on_offline_error(self):
        box = box_mod.Box(FakeEnv(Path(tempfile.gettempdir())))
        calls = []

        async def fake_run(cmd, timeout, inline=box_mod.MAX_INLINE):
            calls.append(cmd)
            if "pip install" in cmd:
                return box_mod.Result(1, "ERROR: Temporary failure in name resolution")
            return box_mod.Result(0, "python3")

        with mock.patch.object(box, "run", side_effect=fake_run):
            out = await box.prepare()
        pip_calls = [c for c in calls if "pip install" in c]
        self.assertEqual(len(pip_calls), 1)
        self.assertIn("Không cài được", out)

    async def test_vendor_core_survives_pil_failure_and_describe_pip_always_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor_dir = Path(tmp) / "vendor"
            vendor_dir.mkdir()
            calls = []

            class VendorEnv(FakeEnv):
                async def upload_dir(self, local: Path, remote: str) -> None:
                    pass

            box = box_mod.Box(VendorEnv(Path(tmp)))

            async def fake_run(cmd, timeout, inline=box_mod.MAX_INLINE):
                calls.append(cmd)
                if "import openpyxl, requests, bs4, pypdf" in cmd:
                    return box_mod.Result(0, "")
                if "import PIL.Image" in cmd:
                    return box_mod.Result(1, "ImportError: PIL ABI mismatch")
                if "lib.hong" in cmd:
                    self.fail("Không được cách ly vendor lib khi lõi pure-Python import thành công")
                if "pip list" in cmd:
                    return box_mod.Result(0, "python3\nGói Python ngoài thư viện chuẩn: python-docx lxml")
                return box_mod.Result(0, "")

            with mock.patch.dict(os.environ, {"T2_VENDOR_DIR": str(vendor_dir)}), \
                    mock.patch.object(box, "run", side_effect=fake_run):
                card = await box.prepare()
            self.assertIn("openpyxl, requests, bs4, pypdf", card)
            self.assertIn("python-docx", card)
            self.assertIn("không dùng được PIL.Image", card)

    async def test_fetch_parses_last_line_when_stderr_has_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "f.bin"
            src.write_bytes(b"hello")
            box = box_mod.Box(FakeEnv(Path(tmp)))

            async def fake_run(cmd, timeout, inline=box_mod.MAX_INLINE):
                return box_mod.Result(0, "bash: warning: locale\n5")

            with mock.patch.object(box, "run", side_effect=fake_run):
                data = await box.fetch(str(src), 100)
            self.assertEqual(data, b"hello")

    def test_wrapper_has_setsid_alpine_fallback(self):
        self.assertIn('setsid -w true', box_mod._WRAPPER)
        self.assertIn('$_RUN timeout -k 5', box_mod._WRAPPER)


class WebPortTest(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_caps_and_blocks_read_commands(self):
        seen_limits = []

        class StubBox:
            async def run(self, command, timeout, inline=0):
                seen_limits.append(timeout)
                return box_mod.Result(0, "ok")

        w = web_mod.Web(StubBox())
        w.deadline = time.monotonic() + 20
        res = await w._run("xem", "http://a.local/p")
        self.assertTrue(res.ok)
        self.assertLessEqual(seen_limits[-1], 15)

        w.deadline = time.monotonic() - 1
        expired = await w._run("xem", "http://a.local/p")
        self.assertFalse(expired.ok)
        self.assertIn("Hết giờ", expired.text)

    def test_placeholder_regex_in_web_lib(self):
        self.assertIn("_PLACEHOLDER =", web_mod._LIB)
        self.assertIn("giu_cho", web_mod._LIB)


class GatewayPortTest(unittest.IsolatedAsyncioTestCase):
    def test_bad_request_reason(self):
        def mk(body):
            req = httpx.Request("POST", URL + "/chat/completions")
            resp = httpx.Response(400, json=body, request=req)
            return openai.BadRequestError("err", response=resp, body=body)

        self.assertEqual(gw.bad_request_reason(mk({"error": {"code": "content_filter", "message": "blocked"}})), "content")
        self.assertEqual(gw.bad_request_reason(mk({"error": {"message": "Rejected by AI Guard"}})), "content")
        self.assertEqual(gw.bad_request_reason(mk({"error": {"message": "Unknown parameter: tool_choice"}})), "")
        self.assertEqual(gw.bad_request_reason(mk({"error": {"message": "maximum context length exceeded"}})), "context")
        self.assertEqual(gw.bad_request_reason(mk({"error": {"code": "400", "message": "bad"}})), "context")

    async def test_infra_fallbacks_switches_and_logs_trace(self):
        g, reqs = _make_gateway([*[err(503)] * gw.MAX_SERVER_ERRORS, ok("từ dự phòng")])
        try:
            with mock.patch.object(gw.asyncio, "sleep", return_value=None):
                reply = await g.chat(
                    [{"role": "user", "content": "hi"}], None,
                    deadline=time.monotonic() + 60, thinking="low", infra_fallbacks=(SWIFT,),
                )
        finally:
            await g.close()
        self.assertEqual(reply.content, "từ dự phòng")
        self.assertEqual(reply.fallback_from, PRO)
        self.assertEqual(reply.thinking, "on")
        self.assertEqual(reqs[-1][1]["model"], SWIFT)
        trace = Trace(Path(tempfile.gettempdir()) / "unused_trace.json", agent={}, secret=KEY)
        step = trace.add_reply(reply, "low")
        self.assertEqual(step["extra"]["fallback_from"], PRO)
        self.assertEqual(step["extra"]["thinking"], "on")

    async def test_no_infra_fallback_raises_original(self):
        g, reqs = _make_gateway([err(503)])
        try:
            with mock.patch.object(gw.asyncio, "sleep", return_value=None), self.assertRaises(openai.InternalServerError):
                await g.chat([{"role": "user", "content": "hi"}], None, deadline=time.monotonic() + 60)
        finally:
            await g.close()
        self.assertEqual(len(reqs), gw.MAX_SERVER_ERRORS)


class DocsAndDeskPortTest(unittest.IsolatedAsyncioTestCase):
    def test_render_dpi_and_pages_text(self):
        ns = {}
        src = docs_mod._REMOTE
        start = src.index("def render_dpi(")
        end = src.index("\n\ndef pdf(")
        exec("import math\n" + src[start:end], ns)
        render_dpi = ns["render_dpi"]
        # Mặc định tiết kiệm token: anh <= 200 DPI, chu+nhin <= 160 DPI; force=True mới lên 300 DPI / 2600x1840
        self.assertEqual(render_dpi("anh", 300, (300, 400)), 200)
        self.assertEqual(render_dpi("chu+nhin", 300, (300, 400)), 160)
        self.assertEqual(render_dpi("anh", 300, (300, 400), force=True), 300)
        self.assertEqual(render_dpi("chu+nhin", 300, (300, 400), force=True), 220)
        # Trang vuông lớn bị giới hạn theo diện tích <= 2600*1840 (khi force=True) và <= 1600*1150 (mặc định)
        sq_dpi = render_dpi("anh", 300, (1000, 1000), force=True)
        self.assertLessEqual(sq_dpi * 1000 / 72, 2600)
        self.assertLessEqual(render_dpi("anh", 300, (1000, 1000)) * 1000 / 72, 1600)
        self.assertEqual(docs_mod.pages_text([1, 2, 3, 5, 7, 8, 8]), "1-3,5,7-8")
        self.assertFalse(docs_mod.Reading("x", True, saved="/tmp/a.txt").seen)
        self.assertTrue(docs_mod.Reading("x", True, saved="/tmp/a.txt", done={"/a.pdf": [1]}).seen)

    def test_desk_reconcile_tracks_exact_pages(self):
        g = SimpleNamespace(_find=lambda _: None, sibling=lambda _: None, models=())
        trace = Trace(Path(tempfile.gettempdir()) / "unused.json", agent={}, secret=KEY)
        d = desk_mod.Desk(None, None, g, trace, "", time.monotonic() + 200, decides=False)
        r1 = docs_mod.Reading("r1", True, saved="/tmp/t1.txt", off={"/a.pdf": [2, 3]}, done={"/a.pdf": [1]}, total={"/a.pdf": 3})
        d._note_docs(["/a.pdf"], r1)
        self.assertIn("/a.pdf", d.gaps)
        self.assertIn("2-3", d.gaps["/a.pdf"])
        self.assertTrue(d.unread)

        r2 = docs_mod.Reading("r2", True, saved="/tmp/t2.txt", done={"/a.pdf": [2]}, total={"/a.pdf": 3})
        d._reconcile(r2, subset=True)
        self.assertIn("trang 3", d.gaps["/a.pdf"])

        r3 = docs_mod.Reading("r3", True, saved="/tmp/t3.txt", done={"/a.pdf": [3]}, total={"/a.pdf": 3})
        d._reconcile(r3, subset=True)
        self.assertNotIn("/a.pdf", d.gaps)
        self.assertFalse(d.unread)


class GuardAndSalvagePortTest(unittest.IsolatedAsyncioTestCase):
    async def test_decide_content_filter_sets_filtered_no_salvage(self):
        g, reqs = _make_gateway([_content_400(), _content_400()])
        trace = Trace(Path(tempfile.gettempdir()) / "unused.json", agent={}, secret=KEY)
        try:
            verdict = await decide_mod.decide(
                None, None, g, trace, "Tính tổng", "dữ liệu gây lọc",
                time.monotonic() + 60, "low",
            )
        finally:
            await g.close()
        self.assertTrue(verdict.failed)
        self.assertTrue(verdict.filtered)
        self.assertEqual(verdict.draft, "")
        self.assertEqual(len(reqs), 2)
        self.assertIn("bộ lọc nội dung", reqs[1][1]["messages"][-1]["content"])

    async def test_salvage_blocks_plan_and_ops_on_placeholder_or_missing(self):
        last = decide_mod._Run(
            ok=True,
            files=[f"{decide_mod.STAGE}/app/output/a.json"],
            jobs=1,
            plan=[{"ma": "1", "than": '{"id": "<TODO_ID>"}'}],
            ops="echo danger",
        )
        committed = {}

        async def fake_commit(box, web, run_obj, todo, missing, until, gateway, trace):
            committed["plan"] = list(run_obj.plan)
            committed["jobs"] = run_obj.jobs
            committed["ops"] = run_obj.ops
            return decide_mod.Verdict("ok", ok=True, complete=True, clear=True)

        with mock.patch.object(decide_mod, "_commit", side_effect=fake_commit):
            verdict = await decide_mod.salvage(None, None, last, "Ghi /app/output/a.json", time.monotonic() + 60)
        self.assertEqual(committed, {"plan": [], "jobs": 0, "ops": ""})
        self.assertFalse(verdict.complete)
        self.assertFalse(verdict.clear)
        self.assertIn("giữ chỗ", verdict.text)

    async def test_r9_flash_thinking_required_when_pro_fails_without_run(self):
        g, reqs = _make_gateway([
            *[err(503)] * gw.MAX_SERVER_ERRORS,
            ok(calls=[call("chay", {"ma_python": "print(1)"})]),
            ok(calls=[call("chot", {"tom_tat": "xong"})]),
        ], model=PRO, models=f"{PRO},{FLASH}")
        trace = Trace(Path(tempfile.gettempdir()) / "unused.json", agent={}, secret=KEY)
        d = desk_mod.Desk(None, None, g, trace, "Tính toán", time.monotonic() + 200, decides=True)
        d.last = decide_mod._Run(ok=False)

        async def fake_gather(*args, **kwargs):
            return "du lieu"

        async def fake_exec(box, web, c, last, *args, **kwargs):
            if c["name"] == "chot":
                return "ok", decide_mod.Verdict("xong", ok=True, complete=True, clear=True)
            last.ok = True
            return "exit=0", None

        try:
            with mock.patch.object(gw.asyncio, "sleep", return_value=None), \
                    mock.patch.object(desk_mod, "gather", fake_gather), mock.patch.object(decide_mod, "_execute", fake_exec):
                out = await d._decide_once({"du_lieu": []})
        finally:
            await g.close()
        self.assertTrue(out.finished)
        flash_reqs = [b for _, b in reqs if b["model"].endswith("/v-flash")]
        self.assertEqual(flash_reqs[0].get("chat_template_kwargs"), {"enable_thinking": True})
        self.assertEqual(flash_reqs[0].get("tool_choice"), "required")

    async def test_agent_drop_rejected_turn_strips_images(self):
        h = History(PRO, 4096, [])
        h.add({"role": "system", "content": "sys"})
        h.add({"role": "user", "content": [{"type": "text", "text": "hello"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]})
        accepted = [m.copy() for m in h.messages]
        h.add({"role": "user", "content": "bad payload"})
        agent_mod._drop_rejected_turn(h, accepted, "fallback")
        self.assertEqual(len(h.messages), 2)
        self.assertEqual(h.messages[1]["content"], "hello")


class ScreenPortTest(unittest.IsolatedAsyncioTestCase):
    def test_read_steps_rejects_above_1000_before_rounding(self):
        steps, err_msg = screen_mod._read_steps([{"loai": "bam", "x": 1000.4, "y": 500}])
        self.assertEqual(steps, [])
        self.assertIn("1000.4", err_msg)

    def test_remote_fast_step_and_with_images(self):
        ns = {"req": {"inline_imgs": True}, "key_names": lambda t: [p.strip() for p in t.split("+")]}
        src = screen_mod._REMOTE
        s1 = src.index("_FAST_KEYS =")
        e1 = src.index("\n\ndef stable(")
        exec(src[s1:e1], ns)
        fast_step = ns["fast_step"]
        self.assertTrue(fast_step("go", "abc"))
        self.assertTrue(fast_step("phim", "down"))
        self.assertFalse(fast_step("phim", "tab"))
        self.assertFalse(fast_step("phim", "space"))
        self.assertFalse(fast_step("phim", "escape"))
        self.assertFalse(fast_step("phim", "ctrl+w"))
        self.assertTrue(fast_step("phim", "ctrl+a"))
        self.assertTrue(fast_step("cuon_xuong", "3"))
        self.assertFalse(fast_step("bam", ""))
        self.assertFalse(fast_step("cuon_phai", "2"))
        self.assertFalse(fast_step("phim", "alt+Left"))

        s2 = src.index("def with_images(")
        e2 = src.index("\n\ndef drawn(")
        exec("import base64\nfrom pathlib import Path\n" + src[s2:e2], ns)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mh_1.png"
            p.write_bytes(PNG)
            res = ns["with_images"]({"ok": True}, [str(p)])
            self.assertEqual(base64.b64decode(res["blobs"][str(p)]), PNG)

    async def test_invoke_uses_b64_and_fallback_file(self):
        seen_cmds = []
        written_files = []

        class StubBox(box_mod.Box):
            def __init__(self):
                super().__init__(None)

            async def write(self, path: str, content: str):
                written_files.append(path)
                return box_mod.Result(0, "ok")

            async def run(self, command: str, timeout: int, inline: int = box_mod.MAX_INLINE):
                seen_cmds.append((command, inline))
                return box_mod.Result(0, json.dumps({"ok": True, "paths": [], "text": ""}))

        sb = StubBox()
        await screen_mod._invoke(sb, {"buoc": [], "start": 1}, 10)
        self.assertIn("--b64 ", seen_cmds[-1][0])
        self.assertEqual(seen_cmds[-1][1], screen_mod._INLINE_OUTPUT_LIMIT)
        self.assertEqual(written_files, [])

        await screen_mod._invoke(sb, {"buoc": [{"chu": "x" * 10_000}], "start": 1}, 10)
        self.assertNotIn("--b64 ", seen_cmds[-1][0])
        self.assertTrue(any(p.endswith("man_hinh.json") for p in written_files))

    async def test_screen_run_uses_inline_blobs_and_invalidates_cap_nhat(self):
        fetch_calls = []

        class StubBox:
            async def fetch(self, path: str, max_bytes: int) -> bytes:
                fetch_calls.append(path)
                return PNG

        scr = screen_mod.Screen(StubBox(), {"kind": "http", "goc": "http://127.0.0.1:9", "token": "/app/.tok"})
        b64 = base64.b64encode(PNG).decode("ascii")
        p1 = f"{box_mod.OUT_DIR}/mh_1.png"
        responses = [
            {"ok": True, "xong": 1, "paths": [p1], "text": "b1", "doi": True, "moi": True,
             "blobs": {p1: b64, f"{box_mod.OUT_DIR}/mh_tam.png": b64}},
            {"ok": True, "xong": 2, "paths": [], "text": "b2", "doi": True, "moi": True,
             "cap_nhat": [p1], "blobs": {p1: b64}},
        ]

        async def fake_invoke(box, req, left):
            return responses.pop(0)

        checked = []

        async def fake_look(img, claim, limit):
            checked.append(img)
            return ""

        scr.look = fake_look
        with mock.patch.object(screen_mod, "_invoke", side_effect=fake_invoke):
            out = await scr._run([{"loai": "bam", "x": 100, "y": 100, "chu": ""},
                                  {"loai": "kiem", "x": 0, "y": 0, "chu": "ok"}], 30)
        self.assertTrue(out.ok)
        self.assertEqual(fetch_calls, [])  # không gọi box.fetch cho mh_tam lẫn mh_1
        self.assertEqual(checked, [PNG])
        self.assertEqual(len(out.images), 1)

    def test_remote_http_keep_alive_reuses_connection(self):
        conn_count = 0
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(PNG)))
                self.end_headers()
                self.wfile.write(PNG)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        class CountingServer(ThreadingHTTPServer):
            def process_request(self, request, client_address):
                nonlocal conn_count
                with lock:
                    conn_count += 1
                super().process_request(request, client_address)

        server = CountingServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tok = Path(tmp) / "tok"
                tok.write_text("abc")
                script = Path(tmp) / "man_hinh.py"
                script.write_text(screen_mod._REMOTE, encoding="utf-8")
                req = {"probe": [{"kind": "http", "goc": f"http://127.0.0.1:{port}", "token": str(tok)}]}
                # Chạy script trực tiếp để xác nhận --b64 + keep-alive + close_connection
                code = (
                    "import importlib.util, json, base64, sys\n"
                    f"payload = base64.b64encode(json.dumps({req!r}).encode()).decode()\n"
                    f"sys.argv = [{str(script)!r}, '--b64', payload]\n"
                    f"exec(open({str(script)!r}).read(), {{'__name__': '__probe__', '__file__': {str(script)!r}}})\n"
                )
                done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout.strip())["kind"], "http")
                # Kiểm tra thêm nhiều GET/POST trên cùng 1 connection
                ns = {"__file__": str(script), "__name__": "keepalive_test"}
                req2 = {"limit": 10, "buoc": [], "start": 1}
                old_argv = sys.argv
                try:
                    sys.argv = [str(script), "--b64", base64.b64encode(json.dumps(req2).encode()).decode()]
                    # chạy bằng subprocess để không làm bẩn sys.stdout
                finally:
                    sys.argv = old_argv
                code2 = (
                    "import base64, json, sys\n"
                    f"payload = base64.b64encode(json.dumps({req2!r}).encode()).decode()\n"
                    f"sys.argv = [{str(script)!r}, '--b64', payload]\n"
                    "ns = {'__name__': 't', '__file__': " + repr(str(script)) + "}\n"
                    f"exec(compile(open({str(script)!r}).read().split('\\ntry:\\n    print(json.dumps')[0], 'm', 'exec'), ns)\n"
                    f"ns['connect']({req['probe'][0]!r})\n"
                    "ns['request'](); ns['request']({'type': 'click', 'x': 1, 'y': 1}); ns['request']()\n"
                    "ns['close_connection']()\n"
                )
                before = conn_count
                done2 = subprocess.run([sys.executable, "-c", code2], capture_output=True, text=True, timeout=10)
                self.assertEqual(done2.returncode, 0, done2.stderr)
                self.assertEqual(conn_count - before, 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
