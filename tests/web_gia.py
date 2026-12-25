"""Ứng dụng web nhỏ chạy thật ở loopback để thử thư viện web của harness. Không phải tệp test."""
import json
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from t2_harness import web


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, dict(self.headers), body))
        u = urlsplit(self.path)
        got = self.server.app(u.path, {k: v[0] for k, v in parse_qs(u.query).items()}, self)
        got = got if isinstance(got, tuple) else (got,)
        body, code, kind, *more = (*got, *(200, "text/html")[len(got) - 1:]) if len(got) < 3 else got
        if isinstance(body, (dict, list)):
            body, kind = json.dumps(body, ensure_ascii=False), "application/json"
        self.send_response(404 if body is None else code)
        self.send_header("Content-Type", kind)
        for k, v in more:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else (body or "Không có").encode())

    do_GET = do_POST = do_PATCH = do_DELETE = answer


def table(rows, head="<tr><th>Mã</tr>"):
    return "<table>" + head + "".join(f"<tr><td><a href='{link}'>{name}</a></tr>" for name, link in rows) + "</table>"


class WebCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "lib").mkdir()

    def serve(self, app):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.app, server.seen = (app if callable(app) else lambda path, q, h: app.get(path)), []
        threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, "http://127.0.0.1:%d" % server.server_port

    def lib(self, app, session=None, more=(), **config):
        """Thư viện trỏ vào ứng dụng app: dict đường dẫn -> phản hồi, hoặc hàm (đường dẫn, tham số, yêu cầu) -> phản hồi."""
        self.http, self.url = self.serve(app)
        if session is not None:
            (self.root / "phien").write_text(session)
            config["phien"] = str(self.root / "phien")
        (self.root / "lib" / "web.json").write_text(json.dumps(dict(goc=[self.url, *more], **config)))
        self.w = types.ModuleType("web")
        self.w.__file__ = str(self.root / "lib" / "web.py")
        exec(web._LIB, self.w.__dict__)
        return self.w

    def bundle(self, link, *urls):
        text = self.w.tai_bo(str(self.root / "bo.json"), link, *urls)
        return text, json.loads((self.root / "bo.json").read_text())
