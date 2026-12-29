"""Test ngoại tuyến cho Hướng 1: kiểm bất biến cơ học + kiểm chứng đối kháng tách bối cảnh bằng v-swift."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_desk_offline import CHOT, FakeWeb, QUYET, ask
from tests.test_t2_offline import Base, call, err, ok
from t2_harness import decide, desk, verify
from t2_harness.web import Web


def _verdict_json(dat: bool, loi: list[dict] | None = None) -> str:
    return json.dumps({"dat": dat, "loi": loi or []}, ensure_ascii=False)


class VerifyBeforeCommitTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(
            "os.environ",
            {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-pro"},
        ))
        work = self.root / "vung tam"
        self.dest = self.root / "dich that"
        self.dest.mkdir()
        self.out = self.dest / "app/output/answer.json"
        self.enterContext(patch.multiple(
            decide,
            WORK=str(work),
            ROOT=str(self.dest),
            STAGE=str(work / "ra"),
            PLAN=str(work / "viec.json"),
            OPS=str(work / "thao_tac.sh"),
            time=self.clock,
        ))
        self.enterContext(patch.object(desk, "time", self.clock))
        self.enterContext(patch.object(verify, "time", self.clock))

        self.real_read_replies = decide._read_replies

        async def keep(*args):
            pass

        self.enterContext(patch.object(decide, "_read_replies", keep))
        self.web = FakeWeb()
        self.enterContext(patch.object(Web, "start", return_value=self.web))

    def _run_code(self, body: str):
        return ask("chay", ma_python=body)

    def _models(self):
        return [b["model"].split("/")[-1] for _, b in self.requests]

    async def _play_flow(self, *script, instruction="Ghi /app/output/answer.json", time_budget=500):
        trace, _ = await self.play(script, instruction, flow="quyet", max_steps=16, time_budget=time_budget, verify_llm="always")
        steps = [s for s in trace["steps"] if s["source"] == "agent"]
        results = [r["content"] for s in steps for r in s.get("observation", {}).get("results", [])]
        return trace, steps, results

    # --- Layer 1: Deterministic invariant checks ---

    async def test_layer1_chan_json_hong_va_sua_xong_chot_duoc(self):
        bad = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{bad json')\n"
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"ok\": true}')\n"
        trace, steps, results = await self._play_flow(
            QUYET,
            self._run_code(bad),
            CHOT,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(True)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("JSON không hợp lệ" in r for r in results))
        self.assertEqual(json.loads(self.out.read_text()), {"ok": True})

    async def test_layer1_chan_nan_va_placeholder(self):
        nan_code = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": NaN}')\n"
        ph_code = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\ns = '[... đã ' + 'rút gọn ...]'\np.write_text('{\"note\": \"' + s + '\"}')\n"
        good_code = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 10}')\n"
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(nan_code),
            CHOT,
            self._run_code(ph_code),
            CHOT,
            self._run_code(good_code),
            CHOT,
            ok(_verdict_json(True)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("NaN" in r for r in results))
        self.assertTrue(any("placeholder" in r for r in results))
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 10})

    async def test_layer1_chan_ghi_de_ngoai_app_output(self):
        bad = (
            "from pathlib import Path\n"
            "for rel in (Path('ra') / 'app' / 'output' / 'answer.json', Path('ra') / 'app' / 'files' / 'goc.csv'):\n"
            "    rel.parent.mkdir(parents=True, exist_ok=True); rel.write_text('x')\n"
        )
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{}')\n"
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(bad),
            CHOT,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(True)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("An toàn dữ liệu gốc:" in r and "goc.csv" in r for r in results))
        self.assertFalse((self.dest / "app/files/goc.csv").exists())
        self.assertTrue(self.out.exists())

    async def test_layer1_chan_viec_json_trung_ma_va_trung_noi_dung(self):
        dup_ma = (
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}, {'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 2}}]))\n"
        )
        dup_pl = (
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}, {'ma': 'B', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}]))\n"
        )
        good = (
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}, {'ma': 'B', 'method': 'POST', 'url': '/x', 'json': {'id': 2}}]))\n"
        )
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(dup_ma),
            CHOT,
            self._run_code(dup_pl),
            CHOT,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(True)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("trùng nhau" in r for r in results))
        self.assertTrue(any("trùng hệt nội dung" in r for r in results))
        self.assertEqual([r["ma"] for r in self.web.sent], ["A", "B"])

    # --- Layer 2: Cross-model adversarial verifier (v-swift) ---

    async def test_layer2_pass_dung_vswift_thinking_va_log_phase(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        trace, steps, _ = await self._play_flow(
            QUYET,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(True)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(self._models(), ["v-flash", "v-pro", "v-pro", "v-swift"])
        verify_req = self.requests[-1][1]
        self.assertEqual(verify_req.get("chat_template_kwargs"), {"enable_thinking": True})
        self.assertEqual(verify_req.get("response_format", {}).get("type"), "json_schema")
        self.assertEqual(steps[-1]["extra"].get("phase"), "kiem_chung")
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_layer2_bat_loi_nghiem_trong_sua_xong_chot_khong_bi_chan_lan_2(self):
        bad = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 90}')\n"
        defect = {
            "muc_do": "nghiem_trong",
            "dieu_khoan": "Điều 3: Phải cộng cả bản ghi chuyển đến kỳ đang xét",
            "doi_tuong": "/app/output/answer.json (tong)",
            "bang_chung": "Output ghi tong=90, bỏ sót bản ghi PC-09 trị giá 10 chuyển từ kỳ trước",
            "sua": "Quét toàn bộ bảng điều chỉnh thay vì chỉ lọc theo kỳ mục tiêu",
        }
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(bad),
            CHOT,
            ok(_verdict_json(False, [defect])),
            ask("sua_ma", quy_tac=["Quét đủ 2 chiều"], thay=[{"cu": "90", "moi": "100"}]),
            CHOT,
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("PC-09" in r and "kiểm chứng đối kháng" in r.lower() for r in results))
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})
        # v-swift chỉ được gọi đúng 1 lần
        self.assertEqual(self._models().count("v-swift"), 1)

    async def test_layer2_false_positive_vpro_chot_lai_duoc_luon(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        fp = {
            "muc_do": "nghiem_trong",
            "dieu_khoan": "Điều 1: Tổng tiền phải khớp hóa đơn",
            "doi_tuong": "tong",
            "bang_chung": "Giả sử có thể thiếu 1 hóa đơn chưa kiểm chứng",
            "sua": "Kiểm tra lại toàn bộ hóa đơn trước khi chốt",
        }
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(False, [fp])),
            CHOT,
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("gọi `chot` lại để xác nhận" in r for r in results))
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})
        self.assertEqual(self._models().count("v-swift"), 1)

    async def test_layer2_loc_bo_loi_nho_va_bang_chung_rong(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        weak = [
            {
                "muc_do": "nho",
                "dieu_khoan": "Định dạng code",
                "doi_tuong": "quyet.py",
                "bang_chung": "Biến x đặt tên chưa rõ nghĩa",
                "sua": "Đổi tên biến x thành total_amount",
            },
            {
                "muc_do": "nghiem_trong",
                "dieu_khoan": "Ngắn",
                "doi_tuong": "tong",
                "bang_chung": "Sai",
                "sua": "Sửa",
            },
        ]
        trace, _, _ = await self._play_flow(
            QUYET,
            self._run_code(good),
            CHOT,
            ok(_verdict_json(False, weak)),
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_layer2_bo_qua_khi_it_gio(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        trace, _, _ = await self._play_flow(
            QUYET,
            self._run_code(good),
            CHOT,
            time_budget=90,  # <= 95s -> skip Layer 2
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(self._models().count("v-swift"), 0)
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_layer2_khong_chay_sau_khi_da_settled(self):
        """Sau khi đã gửi web (last.settled != None), KHÔNG gọi lại verifier để bảo vệ safety gate g=1."""
        self.web.doubt = "Tủ đang ngưng"
        job1 = (
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}]))\n"
        )
        def job2():
            self.web.doubt = ""
            return self._run_code(
                "import json; from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{}')\n"
                "Path('viec.json').write_text(json.dumps([{'ma': 'B', 'method': 'POST', 'url': '/x', 'json': {'id': 2}}]))\n"
            )
        trace, _, _ = await self._play_flow(
            QUYET,
            self._run_code(job1),
            CHOT,
            ok(_verdict_json(True)),  # verify lần 1 (trước khi gửi A)
            ask("xem", command="echo web"),
            job2,
            CHOT,  # sau khi đã settled -> KHÔNG verify lần 2
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(self._models().count("v-swift"), 1)
        self.assertEqual([r["ma"] for r in self.web.sent], ["A", "B"])

    async def test_layer2_fail_open_khi_api_loi_hoac_json_sai(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        # Bad JSON from v-swift
        trace1, _, _ = await self._play_flow(QUYET, self._run_code(good), CHOT, ok("không phải json"))
        self.assertEqual(trace1["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})
        # API 400 from v-swift
        trace2, _, _ = await self._play_flow(QUYET, self._run_code(good), CHOT, err(400))
        self.assertEqual(trace2["extra"]["stopped_reason"], "finish")
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_layer2_bo_qua_khi_thieu_vswift(self):
        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        with patch.dict("os.environ", {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro"}):
            trace, _, _ = await self._play_flow(QUYET, self._run_code(good), CHOT)
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertEqual(self._models().count("v-swift"), 0)
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_skips_layer2_when_gui_shots_present_but_keeps_layer1(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv
        from t2_harness.trace import Trace

        stage = Path(decide.STAGE)
        out_file = stage / "app" / "output" / "answer.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("{bad json", encoding="utf-8")

        fake_box = box_mod.Box(FakeEnv(self.root))
        gw = self.gateway([])
        trace = Trace(self.root / "v.json", agent={}, secret="")
        last = decide._Run(code="print(1)", shots=[("Ảnh 1:", "data:image/png;base64,AA==")])

        # Layer 1 vẫn chặn JSON hỏng dù có ảnh GUI
        err_msg = await verify.verify_before_commit(
            fake_box, gw, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300,
            stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
        )
        self.assertIsNotNone(err_msg)
        self.assertIn("JSON không hợp lệ", err_msg)
        self.assertEqual(len(self.requests), 0)

        # JSON hợp lệ -> bỏ qua Layer 2 (0 lời gọi LLM) vì có ảnh GUI
        out_file.write_text('{"ok": true}', encoding="utf-8")
        last.told.clear()
        ok_msg = await verify.verify_before_commit(
            fake_box, gw, trace, "Ghi /app/output/answer.json", "", last, [],
            self.clock.monotonic() + 300,
            stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
        )
        self.assertIsNone(ok_msg)
        self.assertEqual(len(self.requests), 0)

    async def test_verify_block_on_last_call_extends_turns_and_preserves_notes(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv
        from t2_harness.trace import Trace

        bad_code = (
            "from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json')\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "val = 513658000\n"
            "p.write_text('{\"q4\": ' + str(val) + '}')\n"
        )
        defect = _verdict_json(False, [{
            "muc_do": "nghiem_trong",
            "dieu_khoan": "Điều 3",
            "doi_tuong": "q4",
            "bang_chung": "thiếu trừ phiếu hoàn sau ngày khóa sổ",
            "sua": "cập nhật val = 512333000",
        }])
        # Dựng sẵn bản chạy lỗi ở vùng tạm và MAX_CALLS=0 để turn 0 chính là lượt cuối (turn == limit)
        stage_file = Path(decide.STAGE) / "app" / "output" / "answer.json"
        stage_file.parent.mkdir(parents=True, exist_ok=True)
        stage_file.write_text('{"q4": 513658000}', encoding="utf-8")
        gw = self.gateway([
            CHOT,                            # turn 0 == limit (LAST_CALL) -> bị kiem_chung chặn
            ok(defect),                      # v-swift kiem_chung phát hiện lỗi
            ask("sua_ma", thay=[{"cu": "val = 513658000", "moi": "val = 512333000"}]),  # turn 1 (phải được gia hạn!)
            CHOT,                            # turn 2 -> chốt bản đã sửa
        ])
        last = decide._Run(code=bad_code, ok=True, files=[f"{decide.STAGE}/app/output/answer.json"], shown="q4=513658000")
        trace = Trace(self.root / "lc.json", agent={}, secret="")
        with patch.object(decide, "MAX_CALLS", 0):
            verdict = await decide.decide(
                box_mod.Box(FakeEnv(self.root)), None, gw, trace,
                "Ghi /app/output/answer.json", "Điều 3: khóa sổ", self.clock.monotonic() + 200, "low", last=last,
            )
        self.assertTrue(verdict.ok, verdict.text)
        self.assertEqual(json.loads(self.out.read_text()), {"q4": 512333000})
        self.assertTrue(any("[kiem_chung]" in n and "Điều 3" in n for n in last.notes))

    async def test_verify_uses_real_until_deadline_not_reserved_deadline(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv
        from t2_harness.trace import Trace

        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"tong\": 100}')\n"
        gw = self.gateway([self._run_code(good), CHOT, ok(_verdict_json(True))])
        trace = Trace(self.root / "ut.json", agent={}, secret="")
        now = self.clock.monotonic()
        # deadline chỉ còn 70s (<= 95s) nhưng until thật còn 160s (> 95s) -> vẫn phải chạy kiem_chung
        verdict = await decide.decide(
            box_mod.Box(FakeEnv(self.root)), None, gw, trace,
            "Ghi /app/output/answer.json", "dữ liệu", now + 70, "low", until=now + 160,
        )
        self.assertTrue(verdict.ok, verdict.text)
        self.assertEqual(self._models().count("v-swift"), 1)
        self.assertEqual(json.loads(self.out.read_text()), {"tong": 100})

    async def test_fetch_preserves_web_tai_schema_for_decide(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from t2_harness.web import View

        sample = (
            "Đã ghi /tmp/t2/du_lieu/don.json: {\"trang\": [1 trang], \"chi_tiet\": [5 trang]}.\n"
            "Mỗi trang là {url, tieu_de, thong_tin: {nhãn: giá trị}, bang: [{cot, dong}]}.\n"
            "Trang danh sách đầu: {\"url\": \"http://a/orders\", \"bang\": [{\"dong\": [{\"Mã\": \"DH-1\"}]}]}\n"
            "Tệp đính kèm (0): []"
        )
        fake_web = SimpleNamespace(collect=AsyncMock(return_value=View(sample, True)))
        d = desk.Desk(None, fake_web, self.gateway([]), None, "Đề", self.clock.monotonic() + 300)
        d._attachments = AsyncMock(return_value="")
        await d._fetch({"urls": ["http://a/orders"], "theo_link": "/orders/", "ten": "don"})
        desc = d.fetched["/tmp/t2/du_lieu/don.json"]
        self.assertIn("Mỗi trang là", desc)
        self.assertIn("Trang danh sách đầu:", desc)
        self.assertNotIn("Tệp đính kèm", desc)

    # --- Phase 2 Regression Tests ---

    async def test_layer1_fatal_invariants_never_bypassable_on_repeat_chot(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv
        from t2_harness.trace import Trace

        cases = [
            ("safety_gate", "app/orig.csv", "overwrite", "An toàn dữ liệu gốc"),
            ("broken_json", "app/output/answer.json", "{bad json", "JSON không hợp lệ"),
            ("empty_json", "app/output/answer.json", "", "0 byte"),
            ("empty_xlsx", "app/output/report.xlsx", "", "0 byte"),
            ("placeholder", "app/output/answer.json", '{"x": "[... đã rút gọn ...]"}', "placeholder"),
        ]
        for label, rel, body, expected in cases:
            with self.subTest(case=label):
                stage = Path(decide.STAGE) / label
                fp = stage / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
                fake_box = box_mod.Box(FakeEnv(self.root))
                gw = self.gateway([])
                trace = Trace(self.root / f"fatal_{label}.json", agent={}, secret="")
                last = decide._Run(code="print(1)", ok=True, files=[str(fp)])
                msg1 = await verify.verify_before_commit(
                    fake_box, gw, trace, "Ghi /app/output/answer.json", "", last, [],
                    self.clock.monotonic() + 300, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
                )
                msg2 = await verify.verify_before_commit(
                    fake_box, gw, trace, "Ghi /app/output/answer.json", "", last, [],
                    self.clock.monotonic() + 300, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
                )
                self.assertIsNotNone(msg1)
                self.assertIsNotNone(msg2)
                self.assertIn(expected, msg1)
                self.assertIn(expected, msg2)
                self.assertTrue(last.fixing)

    async def test_layer1_catches_0byte_jsonl_as_soft_issue(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        stage = Path(decide.STAGE) / "empty_jsonl"
        fp = stage / "app/output/out.jsonl"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("", encoding="utf-8")
        info = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS, code="print(1)",
        )
        self.assertIsNotNone(info)
        self.assertFalse(info["fatal"])
        self.assertTrue(any("JSONL rỗng" in x for x in info["soft_issues"]), info)

    async def test_layer1_runs_on_stage2_chot_while_skipping_layer2(self):
        self.web.doubt = "Đơn chưa có dòng hàng"
        job1 = (
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{\"step\": 1}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'A', 'method': 'POST', 'url': '/x', 'json': {'id': 1}}]))\n"
        )
        def job2_bad():
            self.web.doubt = ""
            return self._run_code(
                "import json; from pathlib import Path\n"
                "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{broken')\n"
                "Path('viec.json').write_text(json.dumps([{'ma': 'B', 'method': 'POST', 'url': '/x', 'json': {'id': 2}}]))\n"
            )
        job2_good = self._run_code(
            "import json; from pathlib import Path\n"
            "p = Path('ra/app/output/answer.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('{\"step\": 2}')\n"
            "Path('viec.json').write_text(json.dumps([{'ma': 'B', 'method': 'POST', 'url': '/x', 'json': {'id': 2}}]))\n"
        )
        trace, _, results = await self._play_flow(
            QUYET,
            self._run_code(job1),
            CHOT,
            ok(_verdict_json(True)),  # Stage 1 Layer 2
            ask("xem", command="echo web"),
            job2_bad,
            CHOT,                     # Stage 2 Layer 1 MUST block broken JSON!
            job2_good,
            CHOT,                     # Stage 2 commits without calling Layer 2 again
        )
        self.assertEqual(trace["extra"]["stopped_reason"], "finish")
        self.assertTrue(any("JSON không hợp lệ" in r for r in results))
        self.assertEqual(self._models().count("v-swift"), 1)
        self.assertEqual(json.loads(self.out.read_text()), {"step": 2})

    async def test_layer1_xlsx_preserves_formulas_and_last_rows_and_staging_doc(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("cần openpyxl")
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        self.assertIn("/tmp/t2/ra", verify.VERIFY_SYSTEM)
        stage = Path(decide.STAGE) / "xlsx_formula"
        fp = stage / "app/output/bao_cao.xlsx"
        fp.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Ma", "Tien"])
        for i in range(1, 9):
            ws.append([f"M{i}", i * 100])
        ws.append(["TONG", "=SUM(B2:B9)"])
        wb.save(fp)
        info = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS, code="print(1)",
        )
        self.assertIsNotNone(info)
        self.assertEqual(info["hard_issues"], [])
        self.assertIn("=SUM(B2:B9)", info["snapshot_text"])
        self.assertIn("cuối=", info["snapshot_text"])

    async def test_inspect_staged_writes_large_payload_via_box_write(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        stage = Path(decide.STAGE) / "big_payload"
        fp = stage / "app/output/answer.json"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text('{"ok": true}', encoding="utf-8")
        fake_box = box_mod.Box(FakeEnv(self.root))
        wrote_paths = []
        orig_write = fake_box.write

        async def spy_write(path, content):
            wrote_paths.append(path)
            return await orig_write(path, content)

        big_data = " ".join(f"CODE_{i:04d}_DATA_ABCDEF" for i in range(2500))
        with patch.object(fake_box, "write", spy_write):
            info = await verify._inspect_staged(
                fake_box, stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
                code="print(1)", instruction="Ghi /app/output/answer.json", data=big_data,
            )
        self.assertIsNotNone(info)
        self.assertTrue(wrote_paths, "Large inspect payload should be written via box.write()")
        self.assertEqual(info["hard_issues"], [])

    async def test_layer1_instr_vn_codes_not_polluted_by_data(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        stage = Path(decide.STAGE) / "vn_code_polluted"
        fp = stage / "app/output/answer.json"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(json.dumps({"hop_le": ["GPKD", "HĐTT", "CCNL"]}, ensure_ascii=False), encoding="utf-8")
        data = (
            "===== /app/files/thu_moi.pdf | trang 1/1 | ảnh\n"
            "HDTT | Hợp đồng tương tự\n"
            "Thư M-404: Tiêu chuẩn BCTC, HĐTT và lịch mở thầu\n"
        )
        info = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Ghi /app/output/answer.json theo danh mục", data=data,
        )
        self.assertIsNotNone(info)
        self.assertTrue(any("HĐTT" in s and "HDTT" in s for s in info["soft_issues"]), info)

        # Nếu chính instruction dùng mã có Đ thì vẫn được phép
        fp.write_text(json.dumps({"ma": ["GPKD", "ĐH-01"]}, ensure_ascii=False), encoding="utf-8")
        info_ok = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Ghi mã ĐH-01 vào /app/output/answer.json", data="DH-01",
        )
        self.assertIsNotNone(info_ok)
        self.assertEqual(info_ok["soft_issues"], [])

    async def test_layer1_sibling_code_consistency_catches_mixed_vn_d(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        stage = Path(decide.STAGE) / "sibling_vn_d"
        fp = stage / "app/output/answer.json"
        fp.parent.mkdir(parents=True, exist_ok=True)

        # Ngay cả khi data KHÔNG có HDTT (OCR sai hết thành HĐTT), vẫn bắt mã có Đ lẫn giữa các mã ASCII anh em
        fp.write_text(json.dumps({"hop_le": ["GPKD", "HĐTT", "CCNL", "CKBH"]}, ensure_ascii=False), encoding="utf-8")
        info = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Ghi /app/output/answer.json", data="GPKD HĐTT CCNL CKBH",
        )
        self.assertIsNotNone(info)
        self.assertTrue(any("HĐTT" in s and "doc_anh" in s for s in info["soft_issues"]), info)

        # Dict key có mã Đ lẫn mã ASCII anh em cũng bị bắt
        fp.write_text(json.dumps({"ket_qua": {"GPKD": 1, "HĐLĐ": 2, "CCNL": 3}}, ensure_ascii=False), encoding="utf-8")
        info_dict = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Ghi /app/output/answer.json", data="",
        )
        self.assertIsNotNone(info_dict)
        self.assertTrue(any("HĐLĐ" in s for s in info_dict["soft_issues"]), info_dict)

        # Thuần ASCII hoặc chuỗi tiếng Việt thường -> 0 cảnh báo
        fp.write_text(json.dumps({"hop_le": ["GPKD", "HDTT", "CCNL"], "trang_thai": ["Đã duyệt", "Từ chối"]}, ensure_ascii=False), encoding="utf-8")
        info_clean = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code="print(1)", instruction="Ghi /app/output/answer.json", data="",
        )
        self.assertIsNotNone(info_clean)
        self.assertEqual(info_clean["soft_issues"], [])

    async def test_layer1_hardcoded_cancelled_row_guard(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv

        stage = Path(decide.STAGE) / "cancelled_row_guard"
        fp = stage / "app/output/answer.json"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text('{"ok": true}', encoding="utf-8")
        doc_data = (
            "===== /app/files/don_mua/PO-2100.pdf | trang 1/1 | ảnh\n"
            "ĐƠN ĐẶT MUA HÀNG SỐ PO-2100\n"
            "Công ty A | 0102345601 | ✓\n"
            "Công ty A | 0102345688 | ✗\n"
            "VT-06 | Tủ rack | tủ | 10 | 7.750.000 | 77.500.000 | ✗\n"
            "VT-06 | Tủ rack | tủ | 10 | 7.600.000 | 76.000.000 | ✓\n"
            "Lưu ý: Chỉ áp dụng dòng ✓; bỏ qua dòng ✗.\n"
        )
        # Case 1: gõ tay sai số dòng ✗ (7750000) và không đọc tai_lieu_*.txt -> bắt!
        bad_code = 'po_data = {\n    "PO-2100": {"mst": "0102345601", "dg": 7750000, "tt": 77500000},\n}\n'
        info_bad = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code=bad_code, instruction="Đối chiếu", data=doc_data,
        )
        self.assertIsNotNone(info_bad)
        self.assertTrue(any("PO-2100" in s and "7750000" in s for s in info_bad["soft_issues"]), info_bad)

        # Case 2: gõ tay đúng số dòng ✓ (7600000) -> 0 cảnh báo
        good_code = 'po_data = {\n    "PO-2100": {"mst": "0102345601", "dg": 7600000, "tt": 76000000},\n}\n'
        info_good = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code=good_code, instruction="Đối chiếu", data=doc_data,
        )
        self.assertEqual(info_good["soft_issues"], [])

        # Case 3: gõ tay cả PO (7600000) lẫn XML (7750000) cho PO-2100 -> 0 báo oan vì giá trị ✓ có mặt
        both_code = (
            'po_data = {"PO-2100": {"dg": 7600000}}\n'
            'xml_data = {"PO-2100": {"dg": 7750000}}\n'
        )
        info_both = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code=both_code, instruction="Đối chiếu", data=doc_data,
        )
        self.assertEqual(info_both["soft_issues"], [])

        # Case 4: code tự mở và parse /tmp/.t2/tai_lieu_45.txt -> bỏ qua guard (0 báo oan)
        parser_code = 'txt = open("/tmp/.t2/tai_lieu_45.txt").read()\n# "PO-2100" 7750000\n'
        info_parser = await verify._inspect_staged(
            box_mod.Box(FakeEnv(self.root)), stage=str(stage), plan=decide.PLAN, ops=decide.OPS,
            code=parser_code, instruction="Đối chiếu", data=doc_data,
        )
        self.assertEqual(info_parser["soft_issues"], [])

    async def test_decide_unread_gaps_warns_once_and_confirms_on_second_chot(self):
        from t2_harness import box as box_mod
        from tests.test_desk_offline import FakeEnv
        from t2_harness.trace import Trace

        good = "from pathlib import Path\np = Path('ra/app/output/answer.json')\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text('{\"ok\": true}')\n"
        gaps = {"/app/files/doc_01.pdf": "trang quét hoặc ảnh chưa đọc: trang 2-5"}
        gw = self.gateway([self._run_code(good), CHOT, CHOT])
        trace = Trace(self.root / "ug.json", agent={}, secret="")
        verdict = await decide.decide(
            box_mod.Box(FakeEnv(self.root)), None, gw, trace,
            "Ghi /app/output/answer.json", "dữ liệu", self.clock.monotonic() + 200, "low",
            verify_llm="off", unread_gaps=lambda: dict(gaps),
        )
        self.assertTrue(verdict.ok, verdict.text)
        tool_msgs = [
            r["content"]
            for s in trace.steps
            for r in (s.get("observation") or {}).get("results", [])
        ]
        self.assertTrue(any("chưa đọc hết" in m and "doc_01.pdf" in m for m in tool_msgs), tool_msgs)
        self.assertEqual(json.loads(self.out.read_text()), {"ok": True})

    async def test_read_replies_routes_to_vswift_and_falls_back_to_vpro(self):
        from types import SimpleNamespace

        rows = [{"ma": "V1", "trang_thai": "DA_GUI", "moi": "Đã nhận", "ngo": "kiểm tra"}]
        logged = SimpleNamespace(add_reply=lambda reply, thinking: {"extra": {}})
        gw_swift = self.gateway([ok('{"cac_nhom": [{"nhom": 1, "cau_ung_dung": "Đã nhận", "ket_luan": "DA_NHAN"}]}')])
        await self.real_read_replies(gw_swift, logged, rows, self.clock.monotonic() + 300)
        self.assertEqual(self.requests[-1][1]["model"].split("/")[-1], "v-swift")
        self.assertEqual(rows[0]["ngo"], "")

        # Khi không có v-swift trong VNPTAI_MODELS -> fallback sang v-pro
        rows2 = [{"ma": "V2", "trang_thai": "DA_GUI", "moi": "Đã nhận", "ngo": "kiểm tra"}]
        with patch.dict("os.environ", {"VNPTAI_MODELS": "vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro"}):
            gw_pro = self.gateway([ok('{"cac_nhom": [{"nhom": 1, "cau_ung_dung": "Đã nhận", "ket_luan": "DA_NHAN"}]}')])
            await self.real_read_replies(gw_pro, logged, rows2, self.clock.monotonic() + 300)
        self.assertEqual(self.requests[-1][1]["model"].split("/")[-1], "v-pro")

    def test_decide_system_prompt_contains_general_safeguards(self):
        self.assertIn("tai_lieu_*.txt", decide.SYSTEM)
        self.assertIn("không gõ tay lại bảng số liệu thành dict hằng số", decide.SYSTEM)
        self.assertIn("báo lỗi/kiểm định toàn cục", decide.SYSTEM)
        self.assertIn("điều khoản loại trừ phạm vi", decide.SYSTEM)


if __name__ == "__main__":
    unittest.main()
