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


if __name__ == "__main__":
    unittest.main()
