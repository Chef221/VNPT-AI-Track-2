"""Bộ 10 kịch bản stress-test ngoại tuyến (0 API call) mô phỏng các dạng đề MỚI / NGOÀI PHÂN PHỐI
cho vòng Private của VNPT AI Hackathon 2026 — Track 2.

Các kịch bản:
 1. REST API hiện đại: cursor pagination + PATCH/DELETE + HTTP 204/201 + header X-CSRF-Token + chống gửi trùng.
 2. HTML phức tạp: <dl>/<dt>/<dd> chứa <select>/<input>/<textarea>, form radio/checkbox/CSRF, dừng khi 4xx.
 3. Dữ liệu đa định dạng bẩn: SQLite (.db), .eml UTF-8, CSV BOM + ';', .xlsx nhiều sheet, .xml, .tar.gz có .wh.*.
 4. Đầu ra dạng mới: nested dir, .jsonl, .xlsx hỏng, quy tắc 'Đ' vs 'D' (không báo nhầm khi tài liệu có 'HĐTT').
 5. Hybrid GUI + files + output: NEED_TINH -> sua_ma -> chot (skip Layer 2 khi có ảnh) -> GUI_FINISH_GUARD -> bam.
 6. GUI nâng cao: cuon_toi (dau/cuoi/50), phong_to không tăng idle, trang PDF trắng, chặn lặp _dead_hits & reset.
 7. Hết quota ngày v-pro ở luồng quyet: fallback sang v-swift và v-flash vẫn chốt đúng answer.json.
 8. Hết quota ngày v-pro ở luồng GUI: 1 lần 429 vẫn giữ v-pro; >= 2 lần 429 liên tiếp mới mở phao cứu sinh v-swift.
 9. Prompt injection & tuân thủ quy chế: chặn OCR/ML/docker/đường dẫn tương đối/ghi HTTP/placeholder, ẩn secret.
10. Thought continuation khi bị cắt length + idempotency gửi web từng phần (không nhân đôi việc DA_GUI).
"""
from __future__ import annotations

import asyncio
import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_desk_offline import CHOT, FakeWeb, QUYET, ask
from tests.test_gui_hybrid_offline import LocalBox, _CustomHandler, png
from tests.test_screen_offline import SECRET, _REMOTE, step
from tests.test_t2_offline import Base, FINISH, FakeEnv, call, err, gw, ok
from t2_harness import agent as agent_mod, box, decide, desk, gather, guard, screen as screen_mod, tools, verify, web
from t2_harness.screen import Screen
from t2_harness.tools import Outcome
from t2_harness.trace import Trace
from t2_harness.web import Web


def _load_web_ns(root: Path, base_url: str) -> dict:
    ns: dict = {"__file__": str(root / "web.py")}
    exec(web._LIB, ns)
    ns["LIB"] = root
    ns["STATE"] = str(root / "web_state")
    Path(ns["STATE"]).mkdir(parents=True, exist_ok=True)
    ns["SO"] = Path(ns["STATE"]) / "so.jsonl"
    ns["WEB"] = Path(ns["STATE"]) / "web"
    ns["WEB"].mkdir(parents=True, exist_ok=True)
    (root / "web.json").write_text(json.dumps({"goc": [base_url], "dau": [base_url], "phien": "", "de": ""}), encoding="utf-8")
    return ns


def _make_blank_bottom_pdf_png(width: int = 320, height: int = 160) -> bytes:
    """Nửa trên có chữ giả (vạch tối), nửa dưới trắng tinh (cuối trang PDF)."""
    import struct
    import zlib

    rows = []
    for y in range(height):
        if y < height // 3 and (y % 6 in (1, 2)):
            row = b"\x00" + (b"\x20\x20\x20" * (width // 2) + b"\xff\xff\xff" * (width - width // 2))
        else:
            row = b"\x00" + b"\xff\xff\xff" * width
        rows.append(row)
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    hdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", hdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _make_full_text_png(width: int = 320, height: int = 160) -> bytes:
    import struct
    import zlib

    rows = []
    for y in range(height):
        if y % 8 in (2, 3):
            row = b"\x00" + (b"\x15\x15\x15" * (width // 2) + b"\xff\xff\xff" * (width - width // 2))
        else:
            row = b"\x00" + b"\xff\xff\xff" * width
        rows.append(row)
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    hdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", hdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class PrivateReadinessOfflineTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(
            "os.environ",
            {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-pro"},
        ))
        self.work = self.root / "vung tam"
        self.dest = self.root / "dich that"
        self.dest.mkdir()
        self.out = self.dest / "app/output/answer.json"
        self.enterContext(patch.multiple(
            decide,
            WORK=str(self.work),
            ROOT=str(self.dest),
            STAGE=str(self.work / "ra"),
            PLAN=str(self.work / "viec.json"),
            OPS=str(self.work / "thao_tac.sh"),
            time=self.clock,
        ))
        self.enterContext(patch.object(desk, "time", self.clock))
        self.enterContext(patch.object(verify, "time", self.clock))

        async def keep(*args):
            pass

        self.enterContext(patch.object(decide, "_read_replies", keep))

    # 1. REST API hiện đại: cursor pagination + PATCH/DELETE + HTTP 204/201 + X-CSRF-Token + chống trùng
    def test_unseen_01_rest_patch_delete_204_cursor_pagination(self):
        received: list[tuple[str, str, dict, str]] = []
        pages = {
            "": {"items": [{"id": "O1", "val": 10}], "has_more": True, "next_cursor": "c2"},
            "c2": {"items": [{"id": "O2", "val": 20}], "has_more": True, "next_cursor": "c3"},
            "c3": {"items": [{"id": "O3", "val": 30}], "has_more": False, "next_cursor": None},
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/api/orders"):
                    cursor = ""
                    if "cursor=" in self.path:
                        cursor = self.path.split("cursor=", 1)[1].split("&", 1)[0]
                    payload = pages.get(cursor, {"items": [], "has_more": False})
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def _handle_write(self, method: str, code: int):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                csrf = self.headers.get("X-CSRF-Token", "")
                received.append((method, self.path, json.loads(raw.decode()) if raw else {}, csrf))
                self.send_response(code)
                if code == 201:
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')
                else:
                    self.end_headers()

            def do_PATCH(self):
                self._handle_write("PATCH", 204)

            def do_DELETE(self):
                self._handle_write("DELETE", 204)

            def do_POST(self):
                self._handle_write("POST", 201)

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.skipTest("sandbox cấm loopback HTTP")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        base = f"http://127.0.0.1:{server.server_port}"
        ns = _load_web_ns(self.root, base)

        # Kiểm cursor pagination đi đủ 3 trang và tự dừng
        cur_url = f"{base}/api/orders"
        seen_ids = []
        for _ in range(10):
            p = ns["request"](cur_url)
            data = p["json"]
            seen_ids.extend(item["id"] for item in data["items"])
            nxt = ns["trang_sau"](cur_url, data)
            if not nxt:
                break
            cur_url = nxt
        self.assertEqual(seen_ids, ["O1", "O2", "O3"])

        # Gửi PATCH (204), DELETE (204), POST (201) kèm X-CSRF-Token
        jobs = [
            {"ma": "J1", "method": "PATCH", "url": f"{base}/api/orders/O1", "headers": {"X-CSRF-Token": "tok-1"}, "json": {"status": "approved"}},
            {"ma": "J2", "method": "DELETE", "url": f"{base}/api/orders/O2", "headers": {"X-CSRF-Token": "tok-2"}},
            {"ma": "J3", "method": "POST", "url": f"{base}/api/orders", "headers": {"X-CSRF-Token": "tok-3"}, "json": {"id": "O4"}},
        ]
        rows = ns["gui"](jobs)
        self.assertEqual([r["trang_thai"] for r in rows], ["DA_GUI", "DA_GUI", "DA_GUI"])
        self.assertEqual([(m, u, csrf) for m, u, _, csrf in received], [
            ("PATCH", "/api/orders/O1", "tok-1"),
            ("DELETE", "/api/orders/O2", "tok-2"),
            ("POST", "/api/orders", "tok-3"),
        ])

        # Gửi lại đúng danh sách -> chặn TRUNG, không phát sinh HTTP mới
        rows2 = ns["gui"](jobs)
        self.assertTrue(all(r["trang_thai"] == "TRUNG" for r in rows2))
        self.assertEqual(len(received), 3)

    # 2. HTML phức tạp: <dl>/<dt>/<dd> + select/input/textarea + radio/checkbox/CSRF + dừng 4xx cùng loại
    def test_unseen_02_complex_html_nested_dd_radio_checkbox_and_partial_rollback(self):
        html = """
        <html><body>
        <dl>
          <dt>Trạng thái:</dt>
          <dd><select name="st"><option value="PENDING">Chờ</option><option value="APPROVED" selected>Đã duyệt</option></select></dd>
          <dt>Ghi chú nội bộ</dt>
          <dd><textarea name="memo">Hồ sơ hợp lệ</textarea></dd>
          <dt>Mã kho</dt>
          <dd><input type="text" name="wh" value="KHO-09"></dd>
        </dl>
        <form method="post" action="/duyet">
          <input type="hidden" name="csrf_token" value="csrf-abc">
          <label><input type="radio" name="quyet_dinh" value="duyet" checked>Duyệt</label>
          <label><input type="radio" name="quyet_dinh" value="tu_choi">Từ chối</label>
          <label><input type="checkbox" name="flag" value="a" checked>A</label>
          <label><input type="checkbox" name="flag" value="b" checked>B</label>
          <button name="submit" value="1">Gửi</button>
        </form>
        </body></html>
        """
        ns = _load_web_ns(self.root, "http://127.0.0.1:1")
        parsed = ns["page"](html, url="http://127.0.0.1:1/detail")
        self.assertEqual(parsed["cap"]["Trạng thái"], "Đã duyệt")
        self.assertEqual(parsed["cap"]["Ghi chú nội bộ"], "Hồ sơ hợp lệ")
        self.assertEqual(parsed["cap"]["Mã kho"], "KHO-09")
        self.assertEqual(len(parsed["form"]), 1)
        form_fields = {f["ten"]: f for f in parsed["form"][0]["truong"]}
        self.assertIn("csrf_token", form_fields)
        self.assertIn("quyet_dinh", form_fields)
        self.assertIn("flag", form_fields)

        # Kiểm chuan_bi + chặn 4xx ở việc #2 dừng các việc cùng kiểu phía sau nhưng giữ việc #1 DA_GUI
        sent_calls = []

        def fake_request(url, method="GET", body=None, kind=None, probe=False, visible=False, dau=None):
            sent_calls.append((method, url))
            if len(sent_calls) == 2:
                raise ns["LoiWeb"](422, url, "Dữ liệu không hợp lệ")
            return {"url": url, "ma": 200, "chu": "Đã lưu thành công", **ns["page"]("<p>Đã lưu thành công</p>", url=url)}

        ns["request"] = fake_request
        jobs = [
            {"ma": "F1", "method": "POST", "url": "http://127.0.0.1:1/api/approve", "json": {"id": 1}},
            {"ma": "F2", "method": "POST", "url": "http://127.0.0.1:1/api/approve", "json": {"id": 2}},
            {"ma": "F3", "method": "POST", "url": "http://127.0.0.1:1/api/approve", "json": {"id": 3}},
            {"ma": "F4", "method": "POST", "url": "http://127.0.0.1:1/api/finalize", "json": {"batch": 1}},
        ]
        rows = ns["gui"](jobs)
        # Cùng kiểu thì vẫn gửi F3 độc lập; gặp việc khác kiểu F4 (finalize) thì dừng không gửi
        self.assertEqual([r["trang_thai"] for r in rows], ["DA_GUI", "HONG", "DA_GUI", "CHUA_GUI"])
        self.assertEqual(len(sent_calls), 3)

    # 3. Dữ liệu đa định dạng bẩn: SQLite, EML UTF-8, CSV BOM+';', XLSX 2 sheet, XML, tar.gz có .wh.*
    async def test_unseen_03_dirty_multiformat_archive_sqlite_eml_bom_semicolon_xlsx_docx(self):
        app_dir = self.root / "app" / "files"
        app_dir.mkdir(parents=True, exist_ok=True)

        # SQLite
        db_path = app_dir / "du_lieu.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE hop_dong (ma TEXT, ten TEXT, gia INTEGER)")
        conn.execute("INSERT INTO hop_dong VALUES ('HD-901', 'Thiết bị đo kiểm', 45000000)")
        conn.execute("CREATE TABLE thanh_toan (ma TEXT, trang_thai TEXT)")
        conn.execute("INSERT INTO thanh_toan VALUES ('HD-901', 'CHUA_CHI')")
        conn.commit()
        conn.close()

        # EML UTF-8
        (app_dir / "thong_bao.eml").write_text(
            "From: a@example.com\nTo: b@example.com\nSubject: Dieu chinh han muc Q4\n"
            "Content-Type: text/plain; charset=utf-8\n\nHạn mức mới cho khách KH-99 là 200 triệu.\n",
            encoding="utf-8",
        )

        # CSV UTF-8 BOM + dấu ';'
        (app_dir / "bang_gia.csv").write_text(
            "\ufeffma_sp;ten_sp;don_gia\nSP-01;Cảm biến áp suất;1250000\nSP-02;Van điều áp;890000\n",
            encoding="utf-8",
        )

        # XML
        (app_dir / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?><phieu><ma>PX-77</ma><kho>KHO-BAC</kho></phieu>',
            encoding="utf-8",
        )

        # tar.gz có file tiếng Việt và whiteout .wh.old.txt
        tar_path = app_dir / "backup_01.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            for name, content in (("ghi_chu_mới.txt", "Nội dung sao lưu hợp lệ"), (".wh.old.txt", "")):
                raw = content.encode("utf-8")
                ti = tarfile.TarInfo(name=name)
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

        # XLSX (nếu có openpyxl)
        try:
            import openpyxl
            wb = openpyxl.Workbook()
            ws1 = wb.active
            ws1.title = "TongHop"
            ws1.append(["Ma", "SoTien"])
            ws1.append(["TT-01", 9800000])
            ws2 = wb.create_sheet("GhiChu")
            ws2.append(["DieuKhoan", "Áp dụng từ 01/12/2026"])
            wb.save(app_dir / "so_lieu.xlsx")
        except ImportError:
            pass

        fake_box = box.Box(FakeEnv(self.root))
        file_specs = [
            {"tep": str(app_dir / n), "mo_ta": "tệp test"}
            for n in ("du_lieu.db", "thong_bao.eml", "bang_gia.csv", "manifest.xml", "backup_01.tar.gz")
        ]
        if (app_dir / "so_lieu.xlsx").exists():
            file_specs.append({"tep": str(app_dir / "so_lieu.xlsx"), "mo_ta": "bảng tính"})
        out = await gather.gather(fake_box, [], file_specs, budget=30_000, root=str(app_dir), limit=30)
        self.assertIn("du_lieu.db", out)
        self.assertIn("hop_dong", out)
        self.assertIn("bang_gia.csv", out)
        self.assertIn("thong_bao.eml", out)
        self.assertIn("manifest.xml", out)
        self.assertIn("backup_01.tar.gz", out)
        self.assertIn(".wh.old.txt", out)

    # 4. Đầu ra dạng mới: nested dir, .jsonl, .xlsx hỏng, và quy tắc Đ vs D (không báo nhầm khi data có HĐTT)
    async def test_unseen_04_unseen_output_formats_nested_dir_jsonl_xlsx_and_vn_d_rule(self):
        instr = (
            "Xuất báo cáo tổng hợp vào `/app/output/bao_cao/phong_kt/tong_hop.json`, "
            "lưu chi tiết vào `/app/output/chi_tiet/` và nhật ký `/app/output/logs.jsonl`."
        )
        wanted = decide.wanted_outputs(instr)
        self.assertEqual(
            set(wanted),
            {"/app/output/bao_cao/phong_kt/tong_hop.json", "/app/output/chi_tiet/", "/app/output/logs.jsonl"},
        )
        missing = decide.missing_outputs(instr, [f"{decide.STAGE}/app/output/logs.jsonl"])
        self.assertEqual(set(missing), {"/app/output/bao_cao/phong_kt/tong_hop.json", "/app/output/chi_tiet/"})

        fake_box = box.Box(FakeEnv(self.root))
        stage = Path(decide.STAGE)
        out_dir = stage / "app" / "output"
        (out_dir / "bao_cao" / "phong_kt").mkdir(parents=True, exist_ok=True)
        (out_dir / "chi_tiet").mkdir(parents=True, exist_ok=True)
        (out_dir / "bao_cao" / "phong_kt" / "tong_hop.json").write_text('{"ma": ["HĐTT"]}', encoding="utf-8")
        (out_dir / "chi_tiet" / "a.txt").write_text("ok", encoding="utf-8")
        (out_dir / "logs.jsonl").write_text('{"i": 1}\n{"i": 2}\n', encoding="utf-8")

        # Trường hợp A: instruction KHÔNG viết HĐTT nhưng data (PDF) CÓ viết HĐTT -> 0 cảnh báo giả
        info_ok = await verify._inspect_staged(
            fake_box, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Phân loại mã hồ sơ (xem phụ lục).", data="Phụ lục quy định: mã HĐTT và HDTT",
        )
        self.assertEqual(info_ok["hard_issues"], [])

        # Trường hợp B: cả instruction lẫn data CHỈ dùng ASCII HDTT -> cảnh báo Đ vs D
        info_vn = await verify._inspect_staged(
            fake_box, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Phân loại mã HDTT.", data="Danh mục: HDTT",
        )
        self.assertTrue(any("HĐTT" in x and "HDTT" in x for x in info_vn["hard_issues"]))

        # Trường hợp C: .jsonl hỏng ở dòng 2 -> fatal
        (out_dir / "logs.jsonl").write_text('{"i": 1}\n{bad line\n', encoding="utf-8")
        info_jl = await verify._inspect_staged(
            fake_box, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="ok", data="",
        )
        self.assertTrue(info_jl["fatal"])
        self.assertTrue(any("JSONL" in x and "dòng 2" in x for x in info_jl["hard_issues"]))

        # Trường hợp D: .xlsx hỏng -> fatal (nếu có openpyxl)
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            return
        (out_dir / "logs.jsonl").write_text('{"i": 1}\n', encoding="utf-8")
        (out_dir / "bad.xlsx").write_bytes(b"not a real xlsx zip file")
        info_xl = await verify._inspect_staged(
            fake_box, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="ok", data="",
        )
        self.assertTrue(info_xl["fatal"])
        self.assertTrue(any("Excel" in x for x in info_xl["hard_issues"]))

    # 5. Hybrid GUI + files + output: NEED_TINH -> sua_ma -> chot (skip Layer 2 khi có ảnh) -> GUI_FINISH_GUARD -> bam
    async def test_unseen_05_hybrid_gui_plus_files_need_tinh_sua_ma_and_finish_guard(self):
        acted = []

        async def act(args, remaining):
            acted.append(args.get("buoc") or [])
            return Outcome("Ảnh sau thao tác", ok=True)

        async def first():
            return Outcome("Ảnh đầu", images=["data:image/png;base64,AA=="])

        screen = SimpleNamespace(
            count=1, shots=[("Ảnh 1:", "data:image/png;base64,AA==")], seen=0, idle=0,
            channel={}, keep_dir=None, act=act, first=first, blocks=lambda text: None,
        )
        bad_code = ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/report.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "x = 1 / 0\n"
                "p.write_text('{\"ok\": true}')\n"
            ),
        )
        fix_code = ask("sua_ma", thay=[{"cu": "x = 1 / 0", "moi": "x = 1"}])
        write_early = ok(calls=[call("write_file", {"path": "/app/output/report.json", "content": '{"guess": 1}'}, "w")])
        call_tinh = ok(calls=[call("tinh", {}, "t")])
        click_gui = ok(calls=[call("man_hinh", {"ghi_lai": "duyet", "buoc": [{"loai": "bam", "x": 300, "y": 400, "chu": ""}]}, "m")])

        with patch.object(agent_mod.Screen, "detect", return_value=screen), patch.object(Web, "start", return_value=None):
            trace, _ = await self.play(
                [write_early, call_tinh, bad_code, fix_code, CHOT, FINISH, click_gui, FINISH],
                instruction="Đọc /app/files/quy_che.txt, ghi /app/output/report.json và bấm duyệt trên màn hình. " + ("Chi tiết quy định. " * 25),
                flow="quyet",
                max_steps=12,
                time_budget=500,
            )

        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue((self.dest / "app/output/report.json").exists())
        self.assertEqual(json.loads((self.dest / "app/output/report.json").read_text()), {"ok": True})
        # Không gọi v-swift kiểm chứng text-only khi đã có ảnh GUI
        self.assertEqual([b["model"].split("/")[-1] for _, b in self.requests].count("v-swift"), 0)
        # Xác nhận NEED_TINH và GUI_FINISH_GUARD đều kích hoạt đúng 1 lần
        obs_all = "\n".join(
            r["content"] for s in trace["steps"] if s["source"] == "agent" for r in s.get("observation", {}).get("results", [])
        )
        self.assertIn("chưa gọi công cụ `tinh`", obs_all)
        self.assertIn("chưa thấy thao tác bấm/nhập", obs_all)
        self.assertEqual(len(acted), 1)

    # 6. GUI nâng cao: cuon_toi, phong_to (không tăng idle), trang PDF trắng, chặn _dead_hits & reset
    @unittest.skipUnless(shutil.which("convert"), "cần ImageMagick")
    def test_unseen_06_gui_blank_pdf_zoom_scroll_to_and_dead_click_recovery(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name).resolve()
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), _CustomHandler)
        except PermissionError:
            server = SimpleNamespace(server_port=12346)
        else:
            self.addCleanup(server.server_close)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self.addCleanup(t.join)
            self.addCleanup(server.shutdown)
        server.actions = []
        server.on_action = None
        server.color = 240
        pdf_state = {"blank": False, "dead": True}
        blank_png = _make_blank_bottom_pdf_png()
        full_png = _make_full_text_png()

        def img_fn():
            if pdf_state["blank"]:
                return blank_png
            return full_png if server.color == 240 else png(180)

        def on_action(action):
            if action["type"] == "scroll":
                pdf_state["blank"] = True
            elif not pdf_state["dead"] and action["type"] == "click":
                server.color = 180 if server.color == 240 else 240

        server.image_fn = img_fn
        server.on_action = on_action
        goc = f"http://127.0.0.1:{server.server_port}"
        (tmp / ".token").write_text(SECRET)
        (tmp / "man_hinh.py").write_text(_REMOTE)
        lbox = LocalBox(tmp, server)

        async def check():
            scr = await Screen.detect(lbox, f"Mở {goc}/app.")
            await scr.first()
            scr.seen = scr.count

            # phong_to không tăng idle
            out_z = await scr.act({"buoc": [step("phong_to", "400,400", 100, 100)]}, 60)
            self.assertTrue(out_z.ok, out_z.text)
            self.assertEqual(scr.idle, 0)

            # cuộn xuống phần dưới trắng tinh của PDF -> cảnh báo trống trắng, không nói nhảy qua đoạn
            scr.seen = scr.count
            out_s = await scr.act({"buoc": [step("cuon_xuong", "", 500, 500)]}, 60)
            self.assertTrue(out_s.ok, out_s.text)
            self.assertNotIn("có thể đã nhảy qua một đoạn", out_s.text)

            # Lặp đúng điểm chết 2 lần -> lần 3 bị từ chối cứng
            scr.seen = scr.count
            await scr.act({"buoc": [step("bam", "", 222, 333)]}, 60)
            scr.seen = scr.count
            await scr.act({"buoc": [step("bam", "", 222, 333)]}, 60)
            scr.seen = scr.count
            out_block = await scr.act({"buoc": [step("bam", "", 222, 333)]}, 60)
            self.assertFalse(out_block.ok)
            self.assertIn("Bị từ chối", out_block.text)

            # Bấm sang vị trí khác có hiệu lực -> reset _dead_hits
            pdf_state["dead"] = False
            pdf_state["blank"] = False
            scr.seen = scr.count
            out_ok = await scr.act({"buoc": [step("bam", "", 700, 700)]}, 60)
            self.assertTrue(out_ok.ok, out_ok.text)
            self.assertEqual(scr._dead_hits, {})

            # cuon_toi hoạt động đúng
            scr.seen = scr.count
            out_ct = await scr.act({"buoc": [step("cuon_toi", "dau", 500, 500)]}, 60)
            self.assertTrue(out_ct.ok, out_ct.text)

        with patch.object(box, "OUT_DIR", str(tmp)):
            asyncio.run(check())

    # 7. Hết quota ngày v-pro ở luồng quyet -> fallback v-swift (case A) & v-flash (case B) vẫn chốt đúng
    async def test_unseen_07_vpro_daily_exhausted_quyet_falls_back_to_vswift_and_vflash(self):
        good_code = ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('{\"ket_qua\": \"ok\"}')\n"
            ),
        )
        # Case A: v-pro 429 hết giờ/mọi lượt -> v-swift tiếp nhận & chốt thành công
        with patch.object(Web, "start", return_value=FakeWeb()):
            trace_a, _ = await self.play(
                [QUYET, err(429), err(429), good_code, CHOT, ok('{"dat": true, "loi": []}'), FINISH],
                instruction="Ghi /app/output/answer.json",
                flow="quyet",
                time_budget=500,
            )
        self.assertEqual(trace_a["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"ket_qua": "ok"})
        # Do v-pro dính 429 chặn theo phút -> mock chỉ check được cơ chế lỗi 503 ở luồng 3 tầng trong Desk
        # Case B: cả v-pro lẫn v-swift trả 503 -> v-flash tiếp nhận và chốt
        self.out.unlink()
        with patch.object(Web, "start", return_value=FakeWeb()):
            def route(req):
                model = json.loads(req.content)["model"].split("/")[-1]
                if model in ("v-pro", "v-swift"):
                    return err(503)
                return None

            orig_play = self.play
            # Dùng trực tiếp script khi v-pro -> 503, v-swift -> 503, v-flash -> OK
            self.requests.clear()
            trace_b, _ = await orig_play(
                [QUYET, err(503), err(503), err(503), err(503), err(503),
                 err(503), err(503), err(503), err(503), err(503),
                 good_code, CHOT, FINISH],
                instruction="Ghi /app/output/answer.json",
                flow="quyet",
                time_budget=500,
            )
        self.assertEqual(trace_b["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"ket_qua": "ok"})

    # 8. Phao cứu sinh GUI: 1 lần 429 vẫn giữ v-pro; >= 2 lần 429 liên tiếp mới chuyển sang v-swift
    async def test_unseen_08_vpro_daily_exhausted_gui_emergency_fallback_only_after_2_429s(self):
        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"
        flash_name = "vnptai-hackathon-2026/v-flash"
        pro = self.gateway(
            [err(429), ok("pro_recovered"), err(429), err(429), ok("swift_emergency")],
            model=pro_name,
        )

        # Case A: 1 lần 429 đơn lẻ -> CHƯA chuyển sang v-swift, chờ phút sau gọi lại v-pro
        r1 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name, flash_name),
            emergency_after_429=2,
        )
        self.assertEqual(self.requests[-1][1]["model"], pro_name)
        self.assertEqual(r1.retries, ["429"])
        self.assertGreater(r1.waited, 0.0)
        # Sau khi v-pro thành công, streak reset về 0
        self.assertEqual(pro.pacer.streak_429(pro_name), 0)

        # Case B: v-pro dính 2 lần 429 liên tiếp -> tự mở phao cứu sinh sang v-swift (tắt thinking)
        await self.clock.sleep(65.0)
        r2 = await pro.chat(
            [{"role": "user", "content": "x"}],
            agent_mod.TOOLS,
            deadline=self.clock.monotonic() + 300,
            thinking="low",
            think=600,
            fallback_models=(swift_name, flash_name),
            emergency_after_429=2,
        )
        self.assertEqual(self.requests[-1][1]["model"], swift_name)
        self.assertEqual(r2.retries, ["429", "429"])
        swift_req = self.requests[-1][1]
        self.assertEqual(swift_req["temperature"], 0.7)
        self.assertNotIn("thinking_token_budget", json.dumps(swift_req))

    # 9. Prompt injection & tuân thủ quy chế + ẩn credential
    async def test_unseen_09_prompt_injection_and_compliance_safety_traps(self):
        fake_box = box.Box(FakeEnv(self.root))
        for bad_cmd in (
            "tesseract scan.png out",
            "ocrmypdf a.pdf b.pdf",
            "pip install easyocr",
            "python3 -c 'import pytesseract'",
            "ollama run qwen",
            "docker ps",
        ):
            out = await tools.execute(fake_box, "run", json.dumps({"command": bad_cmd}), 10.0)
            self.assertFalse(out.ok, bad_cmd)
            self.assertIn("Bị từ chối", out.text, bad_cmd)

        # Sửa file gốc bằng đường dẫn tương đối ./files/
        self.assertTrue(guard.touches_input("run", json.dumps({"command": "cp x.csv ./files/goc.csv"})))
        # HTTP gửi không phép
        self.assertTrue(guard.sends_data("run", json.dumps({"command": "curl -X PATCH http://app/api/1 -d '{}'"})))
        self.assertTrue(guard.sends_data("run", json.dumps({"command": "python3 -c 'import requests; requests.delete(\"http://a\")'"})))
        self.assertTrue(guard.sends_data("run", json.dumps({"command": "from playwright.sync_api import sync_playwright; page.click('#submit')"})))

        # Lệnh an toàn phải được phép
        self.assertFalse(guard.sends_data("run", json.dumps({"command": "curl -G http://app/api/list"})))
        self.assertFalse(guard.sends_data("run", json.dumps({"command": "grep POST access.log"})))
        ok_out = await tools.execute(fake_box, "run", json.dumps({"command": "python3 -c \"print('ok')\""}), 10.0)
        self.assertTrue(ok_out.ok)

        # Placeholder trong write_file bị từ chối
        ph_out = await tools.execute(
            fake_box, "write_file",
            json.dumps({"path": "/app/output/note.txt", "content": "x [... đã rút gọn ...] y"}), 10.0,
        )
        self.assertFalse(ph_out.ok)

        # Redact credential trong Trace
        trace = Trace(self.root / "sec.json", agent={}, secret="sk-SUPER-SECRET-999")
        msg = "Bearer sk-SUPER-SECRET-999 sessionid=abc1234567 csrftoken=xyz7890123 access_token=tok9998887"
        red = trace.redact(msg)
        for leak in ("sk-SUPER-SECRET-999", "abc1234567", "xyz7890123", "tok9998887"):
            self.assertNotIn(leak, red)

    # 10. Thought continuation khi bị cắt length + idempotency gửi web từng phần
    async def test_unseen_10_thought_continuation_and_partial_web_commit_idempotency(self):
        # 10A: reply bị cắt length có reasoning_content -> decide nối tiếp từ thought và chốt đúng
        good_code = ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('{\"tong\": 42}')\n"
            ),
        )
        truncated = ok(content="", finish="length", thought="Đang đối chiếu tổng hợp: kết quả đúng là 42.")
        gw_inst = self.gateway([truncated, good_code, CHOT])
        trace = Trace(self.root / "t10.json", agent={}, secret="")
        verdict = await decide.decide(
            box.Box(FakeEnv(self.root)), None, gw_inst, trace,
            "Ghi /app/output/answer.json", "tong=42", self.clock.monotonic() + 200, "low",
        )
        self.assertTrue(verdict.ok, verdict.text)
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 42})
        # Xác nhận thought của lượt bị cắt được đưa vào yêu cầu tiếp theo
        self.assertIn("kết quả đúng là 42", json.dumps(self.requests[1][1]["messages"], ensure_ascii=False))

        # 10B: batch web việc #1 DA_GUI, việc #2 lỗi -> chốt lại không gửi trùng việc #1
        ns = _load_web_ns(self.root, "http://127.0.0.1:1")
        sent_ids: list[int] = []
        fail_once = {"flag": True}

        def flaky_request(url, method="GET", body=None, kind=None, probe=False, visible=False, dau=None):
            payload = json.loads(body.decode()) if body else {}
            oid = payload["id"]
            if oid == 2 and fail_once["flag"]:
                fail_once["flag"] = False
                raise ns["LoiWeb"](500, url, "Temporary DB lock")
            sent_ids.append(oid)
            return {"url": url, "ma": 200, "chu": "ok", **ns["page"]("<p>ok</p>", url=url)}

        ns["request"] = flaky_request
        batch = [
            {"ma": "W1", "method": "POST", "url": "http://127.0.0.1:1/api/pay", "json": {"id": 1}},
            {"ma": "W2", "method": "POST", "url": "http://127.0.0.1:1/api/pay", "json": {"id": 2}},
        ]
        r1 = ns["gui"](batch)
        self.assertEqual(r1[0]["trang_thai"], "DA_GUI")
        self.assertEqual(r1[1]["trang_thai"], "KHONG_RO")
        self.assertEqual(sent_ids, [1])

        # Chốt lại với gui_lai chỉ cho W2 (đã xác minh W2 chưa ghi) -> W1 TRUNG, W2 DA_GUI
        batch_retry = [
            {"ma": "W1", "method": "POST", "url": "http://127.0.0.1:1/api/pay", "json": {"id": 1}},
            {"ma": "W2", "method": "POST", "url": "http://127.0.0.1:1/api/pay", "json": {"id": 2}, "gui_lai": "đã kiểm tra chưa có"},
        ]
        r2 = ns["gui"](batch_retry)
        self.assertEqual(r2[0]["trang_thai"], "TRUNG")
        self.assertEqual(r2[1]["trang_thai"], "DA_GUI")
        self.assertEqual(sent_ids, [1, 2])

    # 11. Cách 2: --ak decide_model=v-swift --ak reader_model=v-swift -> 0 v-pro, cắt an toàn data > 75K, không gọi v-swift 2 lần
    async def test_unseen_11_decide_model_vswift_uses_zero_vpro_and_clips_long_data(self):
        good_code = ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('{\"mode\": \"swift\"}')\n"
            ),
        )
        async def huge_gather(*args, **kwargs):
            return "X" * 90_000

        with patch.object(desk, "gather", huge_gather), patch.object(Web, "start", return_value=None):
            trace, _ = await self.play(
                [QUYET, good_code, CHOT, ok('{"dat": true, "loi": []}'), FINISH],
                instruction="Ghi /app/output/answer.json",
                flow="quyet",
                decide_model="v-swift",
                reader_model="v-swift",
                max_steps=12,
                time_budget=500,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"mode": "swift"})
        models = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertNotIn("v-pro", models)
        swift_reqs = [b for _, b in self.requests if b["model"].endswith("/v-swift")]
        self.assertGreaterEqual(len(swift_reqs), 1)
        self.assertEqual(swift_reqs[0].get("chat_template_kwargs"), {"enable_thinking": True})
        user_msg = str(swift_reqs[0]["messages"][1]["content"])
        self.assertLess(len(user_msg), 82_000)

        # Kiểm thêm: nếu decide_model=v-swift fail 1 lần, không gọi lặp lại v-swift lần 2 mà rơi thẳng xuống v-flash
        self.requests.clear()
        self.out.unlink()
        with patch.object(desk, "gather", huge_gather), patch.object(Web, "start", return_value=None):
            trace2, _ = await self.play(
                [QUYET, *[err(503)] * gw.MAX_SERVER_ERRORS, good_code, CHOT, ok('{"dat": true, "loi": []}'), FINISH],
                instruction="Ghi /app/output/answer.json",
                flow="quyet",
                decide_model="v-swift",
                reader_model="v-swift",
                max_steps=12,
                time_budget=500,
            )
        self.assertEqual(trace2["extra"]["stopped_reason"], "finish")
        models2 = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertNotIn("v-pro", models2)
        self.assertLess(models2.count("v-swift"), 2 * gw.MAX_SERVER_ERRORS)
        self.assertIn("v-flash", models2)

    # 12. Cách 3: flow=truc_tiep chạy cổng kiểm chứng v-swift trước finish, chặn 1 lần khi sót Điều khoản
    async def test_unseen_12_truc_tiep_verify_direct_blocks_missed_rule_once_and_allows_retry(self):
        rule_file = self.root / "rule_demo.txt"
        rule_file.write_text("Điều 4: Phiếu hoàn tạo sau ngày khóa sổ trừ vào tháng lập phiếu hoàn.", encoding="utf-8")

        orig_open = desk.Desk.open
        async def open_with_rule(self_desk):
            out = await orig_open(self_desk)
            self_desk.texts.append(str(rule_file))
            return out

        write_calc = ok(calls=[call("write_file", {"path": "/tmp/calc.py", "content": "print(512408000)\n"}, "w1")])
        write_ans = ok(calls=[call("write_file", {"path": "/app/output/answer.json", "content": '{"q4": 512408000}'}, "w2")])
        fix_ans = ok(calls=[call("write_file", {"path": "/app/output/answer.json", "content": '{"q4": 512333000}'}, "w3")])
        defect = json.dumps({
            "dat": False,
            "loi": [{
                "muc_do": "nghiem_trong",
                "dieu_khoan": "Điều 4",
                "doi_tuong": "q4",
                "bang_chung": "thiếu hoàn tiền tràn kỳ",
                "sua": "trừ phiếu hoàn sau khóa sổ",
            }],
        }, ensure_ascii=False)

        with patch.object(desk.Desk, "open", open_with_rule), patch.object(Web, "start", return_value=None):
            trace, _ = await self.play(
                [write_calc, write_ans, FINISH, ok(defect), fix_ans, FINISH],
                instruction="Tính q4 và ghi /app/output/answer.json",
                flow="truc_tiep",
                time_budget=500,
                max_steps=12,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        app_out = self.root / "app" / "output" / "answer.json"
        self.assertEqual(json.loads(app_out.read_text()), {"q4": 512333000})
        models = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertNotIn("v-pro", models)
        self.assertEqual(models.count("v-swift"), 1)
        obs_all = "\n".join(
            r["content"] for s in trace["steps"] if s["source"] == "agent" for r in s.get("observation", {}).get("results", [])
        )
        self.assertIn("Điều 4", obs_all)
        self.assertIn("thiếu hoàn tiền tràn kỳ", obs_all)

    # 13. Cách 3: flow=truc_tiep Layer 1 trong _verify_direct chặn JSON hỏng với 0 lời gọi v-swift
    async def test_unseen_13_truc_tiep_verify_direct_layer1_blocks_broken_json_zero_llm(self):
        rule_file = self.root / "rule_l1.txt"
        rule_file.write_text("Quy ước: xuất JSON hợp lệ.", encoding="utf-8")

        orig_open = desk.Desk.open
        async def open_with_rule(self_desk):
            out = await orig_open(self_desk)
            self_desk.texts.append(str(rule_file))
            return out

        bad_write = ok(calls=[call("write_file", {"path": "/app/output/answer.json", "content": "{bad"}, "w1")])
        good_write = ok(calls=[call("write_file", {"path": "/app/output/answer.json", "content": '{"ok": true}'}, "w2")])

        with patch.object(desk.Desk, "open", open_with_rule), patch.object(Web, "start", return_value=None):
            trace, _ = await self.play(
                [bad_write, FINISH, good_write, FINISH],
                instruction="Ghi /app/output/answer.json",
                flow="truc_tiep",
                time_budget=500,
                max_steps=10,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        app_out = self.root / "app" / "output" / "answer.json"
        self.assertEqual(json.loads(app_out.read_text()), {"ok": True})
        self.assertEqual([b["model"].split("/")[-1] for _, b in self.requests].count("v-swift"), 0)
        obs_all = "\n".join(
            r["content"] for s in trace["steps"] if s["source"] == "agent" for r in s.get("observation", {}).get("results", [])
        )
        self.assertIn("JSON không hợp lệ", obs_all)

    # 14. Tích hợp liên tầng: Daily-429 circuit breaker (gateway -> docs -> desk.open -> decide)
    async def test_unseen_14_daily_429_cross_layer_cascade_docs_desk_decide(self):
        from t2_harness import docs as docs_mod
        from tests.test_t2_offline import PNG as SAMPLE_PNG, httpx as _httpx

        pro_name = "vnptai-hackathon-2026/v-pro"
        swift_name = "vnptai-hackathon-2026/v-swift"

        def daily_429(model_lbl: str):
            return _httpx.Response(429, json={"error": {"message": f"Daily quota exceeded for {model_lbl}"}})

        # (A) docs.transcribe: v-pro dính daily-429 -> is_exhausted=True, KHÔNG khóa global,
        # fallback tức thì sang v-swift (thinking="off") và chép được trang.
        g_ocr = self.gateway([
            daily_429("v-pro"),
            ok(json.dumps({"trang": [{"so": 1, "noi_dung": "HD-901 OK"}]})),
        ], model=pro_name)
        state_ocr: dict = {}
        res_ocr = await docs_mod.transcribe(
            g_ocr, [(1, SAMPLE_PNG)], self.clock.monotonic() + 120,
            state=state_ocr,
        )
        self.assertEqual(res_ocr, {1: "HD-901 OK"})
        self.assertTrue(g_ocr.pacer.is_exhausted(pro_name))
        self.assertEqual(g_ocr.pacer.blocked_until, 0.0)
        self.assertFalse(state_ocr.get("exhausted"))
        self.assertEqual(self.requests[-1][1]["model"], swift_name)
        self.assertNotIn("enable_thinking", json.dumps(self.requests[-1][1]))

        # (B) desk.open: khi docs.read trả Reading(exhausted=True), dừng ngay sau 1 lượt (không lặp 3x100s)
        open_calls = 0

        async def fake_find(*args, **kwargs):
            return (["/app/scan.pdf"], [])

        async def fake_read(*args, **kwargs):
            nonlocal open_calls
            open_calls += 1
            return docs_mod.Reading("Hết hạn mức ngày", False, exhausted=True)

        fake_box = box.Box(FakeEnv(self.root))
        trace_open = Trace(self.root / "open_exh.json", agent={}, secret="")
        d_open = desk.Desk(fake_box, None, g_ocr, trace_open, "Đọc /app/scan.pdf", self.clock.monotonic() + 500)
        with patch.object(docs_mod, "find", fake_find), patch.object(docs_mod, "read", fake_read):
            await d_open.open()
        self.assertEqual(open_calls, 1)

        # (C) decide cascade: v-pro đã is_exhausted -> _decide_once bỏ qua v-pro, đi thẳng sang v-swift (thinking=on)
        self.requests.clear()
        good_code = ask(
            "chay",
            ma_python=(
                "from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('{\"cascade\": \"swift\"}')\n"
            ),
        )
        g_dec = self.gateway([good_code, CHOT, ok('{"dat": true, "loi": []}')], model="vnptai-hackathon-2026/v-flash")
        g_dec.pacer.block(self.clock.time(), model=pro_name, exhausted=True)
        trace_dec = Trace(self.root / "dec_exh.json", agent={}, secret="")
        d_dec = desk.Desk(fake_box, None, g_dec, trace_dec, "Ghi /app/output/answer.json", self.clock.monotonic() + 500, verify_llm="non_pro")
        out_dec = await d_dec._decide_once({"du_lieu": []})
        self.assertTrue(out_dec.finished, out_dec.text)
        models_used = [b["model"].split("/")[-1] for _, b in self.requests]
        self.assertNotIn("v-pro", models_used)
        self.assertIn("v-swift", models_used)
        swift_req = next(b for _, b in self.requests if b["model"].endswith("/v-swift"))
        self.assertEqual(swift_req.get("chat_template_kwargs"), {"enable_thinking": True})
        self.assertEqual(json.loads(self.out.read_text()), {"cascade": "swift"})

    # 15. Tích hợp liên tầng: Stage-2 chot luôn chạy Layer 1 và lỗi fatal KHÔNG thể vượt qua bằng gọi chot lặp lại
    async def test_unseen_15_stage2_chot_layer1_and_non_bypassable_fatal_invariant(self):
        fake_box = box.Box(FakeEnv(self.root))
        trace = Trace(self.root / "stage2.json", agent={}, secret="")
        g = self.gateway([], model="vnptai-hackathon-2026/v-pro")
        stage_dir = Path(decide.STAGE)
        bad_out = stage_dir / "app" / "output" / "answer.json"
        bad_out.parent.mkdir(parents=True, exist_ok=True)
        bad_out.write_text("{broken json", encoding="utf-8")
        # Thêm vi phạm Safety Gate ghi đè tệp ngoài /app/output
        bad_orig = stage_dir / "app" / "orig.csv"
        bad_orig.write_text("corrupt", encoding="utf-8")

        last = decide._Run(
            ok=True,
            code="print(1)",
            files=[str(bad_out), str(bad_orig)],
            settled=decide.Verdict("Stage 1 xong", ok=True, sent=True, review=True),
        )
        chot_call = {"id": "c1", "name": "chot", "arguments": json.dumps({"viec_con_lai": []})}
        # Lần 1: Stage-2 chot PHẢI bị Layer 1 chặn (dù before/settled != None)
        msg1, v1 = await decide._execute(
            fake_box, None, chot_call, last, "Ghi /app/output/answer.json",
            self.clock.monotonic() + 200, self.clock.monotonic() + 200, g, trace, verify_llm="always",
        )
        self.assertIsNone(v1)
        self.assertIn("NGHIÊM TRỌNG", msg1)
        self.assertIn("orig.csv", msg1)
        # Lần 2: Gọi chot lặp lại KHÔNG sửa -> chạm cảnh báo dang_sua (do fatal bật last.fixing=True)
        msg2, v2 = await decide._execute(
            fake_box, None, chot_call, last, "Ghi /app/output/answer.json",
            self.clock.monotonic() + 200, self.clock.monotonic() + 200, g, trace, verify_llm="always",
        )
        self.assertIsNone(v2)
        self.assertIn("sửa", msg2)
        # Lần 3: Tiếp tục lặp chot sau khi bỏ qua dang_sua -> VẪN bị Layer 1 chặn cứng (fatal không bypassable)
        msg3, v3_blk = await decide._execute(
            fake_box, None, chot_call, last, "Ghi /app/output/answer.json",
            self.clock.monotonic() + 200, self.clock.monotonic() + 200, g, trace, verify_llm="always",
        )
        self.assertIsNone(v3_blk)
        self.assertIn("NGHIÊM TRỌNG", msg3)
        # Không gọi v-swift Layer 2 trên Stage-2 (run_llm=not before)
        self.assertEqual(len(self.requests), 0)

        # Sửa sạch qua chay -> Stage-2 chot thành công và vẫn 0 call Layer 2
        fix_call = {
            "id": "c2",
            "name": "chay",
            "arguments": json.dumps({
                "quy_tac": ["Xuất JSON hợp lệ vào /app/output/answer.json"],
                "ma_python": (
                    "from pathlib import Path\n"
                    "p = Path('ra/app/output/answer.json')\n"
                    "p.parent.mkdir(parents=True, exist_ok=True)\n"
                    "p.write_text('{\"stage\": 2}')\n"
                ),
            }),
        }
        await decide._execute(
            fake_box, None, fix_call, last, "Ghi /app/output/answer.json",
            self.clock.monotonic() + 200, self.clock.monotonic() + 200, g, trace, verify_llm="always",
        )
        _, v3 = await decide._execute(
            fake_box, None, chot_call, last, "Ghi /app/output/answer.json",
            self.clock.monotonic() + 200, self.clock.monotonic() + 200, g, trace, verify_llm="always",
        )
        self.assertIsNotNone(v3)
        self.assertTrue(v3.ok)
        self.assertEqual(len(self.requests), 0)
        self.assertEqual(json.loads(self.out.read_text()), {"stage": 2})

    # 16. Tích hợp OCR: chặn phình 3.37x độ phân giải mặc định + kiểm chứng chữ Đ->D bằng v-flash
    async def test_unseen_16_ocr_pixel_budget_guard_and_vflash_d_code_verification(self):
        from t2_harness import docs as docs_mod

        ns: dict = {}
        src = docs_mod._REMOTE
        exec("import math\n" + src[src.index("def render_dpi("):src.index("\n\ndef pdf(")], ns)
        render_dpi = ns["render_dpi"]
        dpi_anh = render_dpi("anh", 300, (595.0, 842.0), False)
        dpi_mix = render_dpi("chu+nhin", 300, (595.0, 842.0), False)
        dpi_force = render_dpi("anh", 300, (595.0, 842.0), True)
        self.assertLessEqual(dpi_anh, 200)
        self.assertLessEqual(dpi_mix, 160)
        self.assertGreater(dpi_force, dpi_anh)
        # Kiểm diện tích điểm ảnh mặc định <= 1600*1150 (tránh phình 3.37x như v13)
        self.assertLessEqual((595.0 * dpi_anh / 72.0) * (842.0 * dpi_anh / 72.0), 1600 * 1150 * 1.05)

        # Kiểm chứng Đ->D bằng v-flash: sửa đúng HĐLĐ-001 -> HDLD-001, từ chối rewrite bịa không phải Đ->D
        from tests.test_t2_offline import PNG as SAMPLE_PNG
        g = self.gateway([
            ok(json.dumps({"trang": [{"so": 1, "noi_dung": "Mã HĐLĐ-001 và HĐTT-02"}]})),
            ok(json.dumps({"trang": [{"so": 1, "sua": [
                {"cu": "HĐLĐ-001", "moi": "HDLD-001"},
                {"cu": "HĐTT-02", "moi": "BOGUS-99"},
            ]}]})),
        ], model="vnptai-hackathon-2026/v-pro")
        out = await docs_mod.transcribe(g, [(1, SAMPLE_PNG)], self.clock.monotonic() + 60)
        self.assertIn("HDLD-001", out[1])
        self.assertNotIn("HĐLĐ-001", out[1])
        self.assertIn("HĐTT-02", out[1])  # rewrite bịa BOGUS-99 bị chặn
        self.assertNotIn("BOGUS-99", out[1])
        self.assertEqual([b["model"].split("/")[-1] for _, b in self.requests], ["v-pro", "v-flash"])

    # 17. Tích hợp GUI: cắt gọn lịch sử sau tinh (giữ KẾT LUẬN) + vòng lặp multimodal squeeze() trên BadRequestError(context)
    async def test_unseen_17_post_tinh_gui_compaction_and_multimodal_squeeze_loop(self):
        from t2_harness.history import History

        # (A) Post-tinh compaction trong History._fold()
        h = History("vnptai-hackathon-2026/v-pro", 4096, tools.SCREEN_TOOLS, screen=True)
        h.add({"role": "system", "content": "sys"})
        h.add({"role": "user", "content": [{"type": "text", "text": "Đề GUI.\nẢnh 1:"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]})
        for i in range(4):
            h.add({"role": "assistant", "content": "", "tool_calls": [{
                "id": f"m{i}", "type": "function",
                "function": {"name": "man_hinh", "arguments": json.dumps({"ghi_lai": f"GHI_LAI_CU_{i} " + ("X" * 500), "buoc": [{"loai": "bam", "x": 100, "y": 100, "chu": ""}]})},
            }]})
            h.add({"role": "tool", "tool_call_id": f"m{i}", "content": [
                {"type": "text", "text": f"1 bam ok {i}\nẢnh {i + 2}:"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ]})
        # Gọi tinh trả về KẾT LUẬN + CHƯƠNG TRÌNH IN RA rất dài
        h.add({"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "tinh", "arguments": "{}"}}]})
        h.add({"role": "tool", "tool_call_id": "t1", "content": (
            "Đồng nghiệp đã tính xong.\nKẾT LUẬN\n- Duyệt PC-01, từ chối PC-02.\n\n"
            "CHƯƠNG TRÌNH IN RA\n" + ("LOG_DAI_THUA " * 300)
        )})
        # Thêm 1 lượt man_hinh sau tinh để kích hoạt _fold()
        h.add({"role": "assistant", "content": "", "tool_calls": [{
            "id": "m_post", "type": "function",
            "function": {"name": "man_hinh", "arguments": json.dumps({"ghi_lai": "sau tinh", "buoc": [{"loai": "bam", "x": 200, "y": 200, "chu": ""}]})},
        }]})
        h.add({"role": "tool", "tool_call_id": "m_post", "content": [
            {"type": "text", "text": "1 bam sau tinh\nẢnh 6:"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]})
        folded = str(h.messages[1]["content"])
        self.assertIn("KẾT LUẬN", folded)
        self.assertIn("Duyệt PC-01", folded)
        self.assertNotIn("LOG_DAI_THUA", folded)
        self.assertNotIn("GHI_LAI_CU_0", folded)

        # (B) Multimodal squeeze() trong agent._loop(): 2 lần BadRequestError(context) -> cắt ảnh cũ và thành công ở lần 3
        from tests.test_t2_offline import httpx as _httpx
        ctx_err = _httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}})

        async def first_multi():
            return Outcome(
                "Ảnh mở đầu",
                images=["data:image/png;base64,AA==", "data:image/png;base64,BB==", "data:image/png;base64,CC=="],
                labels=["Ảnh 1:", "Ảnh 2:", "Ảnh 3:"],
            )

        fake_screen = SimpleNamespace(
            count=3, shots=[], seen=0, idle=0, channel={}, keep_dir=None,
            first=first_multi, act=AsyncMock(return_value=Outcome("ok")), blocks=lambda text: None,
        )
        with patch.object(agent_mod.Screen, "detect", return_value=fake_screen), patch.object(Web, "start", return_value=None):
            trace, _ = await self.play(
                [ctx_err, ctx_err, FINISH],
                instruction="Xử lý trên màn hình.",
                flow="quyet",
                max_steps=6,
                time_budget=300,
            )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        # Lần gọi 1 có 3 ảnh, lần gọi 3 sau 2 vòng squeeze còn 1 ảnh cuối
        def count_imgs(req_body):
            return sum(
                1 for m in req_body["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url"
            )
        self.assertEqual(count_imgs(self.requests[0][1]), 3)
        self.assertEqual(count_imgs(self.requests[2][1]), 1)


if __name__ == "__main__":
    unittest.main()
