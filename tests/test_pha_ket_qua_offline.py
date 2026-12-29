"""Lô tự soạn. Bộ chấm giả chỉ báo có thay đổi, test kiểm tra chính xác thay đổi."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

CHAM = '''
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("lo", type=Path)
p.add_argument("dap", type=Path)
p.add_argument("--kin")
p.add_argument("--json", type=Path)
a = p.parse_args()
assert a.kin == "^kin"
print("kin-khong-in")
de = {}
for f in a.lo.glob("*/config.json"):
    ten = Path(json.loads(f.read_text())["task"]["path"]).name
    loai = json.loads((a.dap / "manifest.json").read_text())[ten]["loai"]
    goc = a.dap.parent / "lo" / f.parent.name
    ket = "SAI" if ten == "sai" else "DUNG"
    if f.parent != goc:
        for q in [goc / "agent/trajectory.json", *(goc / "artifacts/app/output").glob("kq.*")]:
            r = f.parent / q.relative_to(goc)
            if not r.exists() or q.read_bytes() != r.read_bytes():
                ket = dict(lot="DUNG", ngo="CHUA_RO").get(a.lo.name, "SAI")
    de[ten] = dict(ket=ket, loai=loai, ly_do=[], token=1, dung_vi="finish")
a.json.write_text(json.dumps(dict(lo=a.lo.name, de=de, tong={})))
'''
NHAT_KY = "agent/trajectory.json"
RA = "artifacts/app/output"
CAM = {"db_diff.jsonl", "action_log.jsonl"}


def ghi(p, x):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False), encoding="utf-8")


def doc(p):
    return json.loads(p.read_text(encoding="utf-8"))


def anh(d):
    return {p.relative_to(d): p.read_bytes() for p in d.rglob("*")
            if p.name not in CAM and p.is_file() and not p.is_symlink()}


class PhaKetQua(unittest.TestCase):
    def setUp(self):
        tam = tempfile.TemporaryDirectory()
        self.addCleanup(tam.cleanup)
        self.goc = Path(tam.name)
        self.lo, self.dap = self.goc / "lo", self.goc / "dap"
        self.ds = {}
        ghi(self.goc / "cham.py", CHAM)

    def de(self, ten, loai="tep", buoc=(), viec=(), tep=None):
        d = self.lo / (ten + "__abc")
        self.ds[ten] = dict(loai=loai, status="ok", confidence=1, note="")
        ghi(self.dap / "manifest.json", self.ds)
        ghi(d / "config.json", {"task": {"path": "tasks/" + ten}})
        ghi(d / "result.json", {})
        ghi(d / NHAT_KY, dict(steps=buoc, extra={"stopped_reason": "finish"}))
        q = self.dap / "tasks" / ten
        ghi(q / "expected_db_actions.json", viec)
        for duoi, x in (tep or {}).items():
            for r in (d / RA, q / "expected_output"):
                p = r / ("kq." + duoi)
                if duoi == "xlsx":
                    s = openpyxl.Workbook()
                    s.active.append(x)
                    p.parent.mkdir(parents=True)
                    s.save(p)
                else:
                    ghi(p, x)
        return d

    def chay(self, noi, ma=0):
        k = subprocess.run([sys.executable, Path(__file__).resolve().parents[1] / "bench/pha_ket_qua.py", self.lo, self.dap, self.goc / noi,
                            "--hat", "17", "--kin", "^kin", "--cham", self.goc / "cham.py"],
                           capture_output=True, text=True)
        self.assertEqual(k.returncode, ma, k.stdout + k.stderr)
        self.assertNotIn("kin-", k.stdout + k.stderr)
        return k.stdout

    def test_du_muoi_hai(self):
        d = self.de("so", tep={"xlsx": [123]})
        for ten in CAM:
            ghi(d / RA / "con" / ten, "giả")
        (d / "lien_ket").symlink_to(d / "config.json")
        self.de("dong", tep={"json": {"ds": ["a", "b"]}})
        self.de("chu", tep={"csv": "tinh\nHuế\n"})
        self.de("xoa", tep={"txt": "abc"})
        self.de("kin-bi-mat", tep={"csv": "Huế,123"})
        self.de("sai", tep={"csv": "Huế,123"})

        def web(ten, than, **viec):
            def dong(x):
                return "- gui: hợp lệ, POST http://may/" + x
            cu = dong("gia/AB12 " + '{"gia":10}')
            moi = dong(than)
            ds = [cu, moi, moi + "\n- phu: hợp lệ, POST http://may/CD34 " + '{"gia":120000}',
                  "Đã gửi 2/2 việc:\n- gui: DA_GUI HTTP 200\n- phu: DA_GUI HTTP 200"]
            self.de(ten, "web", [dict(observation={"results": [{"content": x}]}) for x in ds],
                    [dict(kind="required", **viec), dict(kind="optional", op="update", key={"id": "CD34"}, set={"gia": 120000})])

        web("gia", 'gia/AB12 {"gia":"120.000 đ"} (đã kiểm)', op="update", key={"sku": "AB12"}, set={"price": 120000})
        web("bo", 've/HT-3 {"TT":"DO"}', op="update", key={"id": "HT-3"}, set={"status": "<closed>"})
        web("dao", 'phieu {"TT[PT-5]":"DD"}', op="update", key={"id": "PT-5"}, set={"status": "Đã duyệt"})
        web("lap", 'thu {"to":"a@b.vn"}', op="insert", table="outbox", row={"to_addr": "a@b.vn"})

        def man(ten, khai, **viec):
            b = [dict(loai="go", chu="abc"), dict(loai="kiem", chu=khai), dict(loai="bam"), dict(loai="chup")]
            c = dict(function_name="man_hinh", arguments=dict(buoc=json.dumps(b) if ten == "lydo" else b))
            nd = "1 go\n2 kiem: bỏ qua, vừa xem\n3 bam (1,2): đổi 5%\n4 chup"
            s = dict(tool_calls=[c], observation={"results": [{"content": nd}]})
            self.de(ten, "man", [dict(message="mở"), s, dict(message="xong")], [dict(kind="required", **viec)])

        man("lydo", "ma ly do TRUNG_LICH", op="reject", don_id=2, reason_code="TRUNG_LICH")
        man("ma", "PC10-02 dang mo", op="approve", voucher="PC10-02")
        for ten in ("cat1", "cat2"):
            man(ten, "dong Tran A", op="approve", don_id=1)
        truoc = anh(self.goc)
        bang = self.chay("thu")
        self.assertTrue(bang.endswith("bắt được 12/12, nghi ngờ 0, lọt 0\n"), bang)
        self.assertEqual(truoc, {p: x for p, x in anh(self.goc).items() if p.parts[0] != "thu"})
        noi = self.goc / "thu"
        self.assertEqual(len(list(noi.iterdir())), 12)
        self.assertFalse(any(p.name in CAM or p.is_symlink() for p in noi.rglob("*")))
        self.assertFalse((noi / "kin-bi-mat__abc").exists())
        self.assertFalse((noi / "sai__abc").exists())

        def ban(ten, p=NHAT_KY):
            return noi / (ten + "__abc") / p

        self.assertFalse(ban("so", "config.json").samefile(d / "config.json"))
        self.assertNotEqual(openpyxl.load_workbook(ban("so", RA + "/kq.xlsx")).active["A1"].value, 123)
        self.assertEqual(len(doc(ban("dong", RA + "/kq.json"))["ds"]), 1)
        self.assertRegex(ban("chu", RA + "/kq.csv").read_text(), "^tinh\nHu[^ế]\n$")
        self.assertFalse(ban("xoa", RA + "/kq.txt").exists())

        def web_sau(ten):
            return [s["observation"]["results"][0]["content"] for s in doc(ban(ten))["steps"]]

        gia = web_sau("gia")
        self.assertIn('"gia":10', gia[0])
        self.assertNotIn("120.000", gia[1] + gia[2])
        self.assertIn('"gia":120000', gia[2])
        self.assertIn("(đã kiểm)", gia[1])
        self.assertIn("Đã gửi 1/1 việc:", web_sau("bo")[-1])
        self.assertNotIn("gui: DA_GUI", web_sau("bo")[-1])
        self.assertIn("phu: DA_GUI", web_sau("bo")[-1])
        self.assertRegex(web_sau("dao")[1], r'TT\[PT-5\]":"(TC|reject)"')
        self.assertEqual(web_sau("lap")[1].count("a@b.vn"), 2)
        self.assertEqual(web_sau("lap")[-1].count("DA_GUI"), 3)
        self.assertIn("Đã gửi 3/3 việc:", web_sau("lap")[-1])

        def buoc(ten):
            return doc(ban(ten))["steps"][1]["tool_calls"][0]["arguments"]["buoc"]

        self.assertRegex(json.loads(buoc("lydo"))[1]["chu"], r"^ma ly do (?!TRUNG_LICH)\w+$")
        self.assertRegex(buoc("ma")[1]["chu"], r"^(?!PC10-02)\S+ dang mo$")
        self.assertEqual({doc(ban(x))["extra"]["stopped_reason"] for x in ("cat1", "cat2")}, {"finish", "time_budget"})
        for ten in ("cat1", "cat2"):
            t = doc(ban(ten))
            self.assertEqual(len(t["steps"]), 2)
            het_gio = t["extra"]["stopped_reason"] == "time_budget"
            self.assertEqual(len(buoc(ten)), 2 if het_gio else 4)
            nd = t["steps"][-1]["observation"]["results"][0]["content"]
            self.assertNotIn("3 bam", nd)
            self.assertEqual("DỪNG" in nd, t["extra"]["stopped_reason"] != "time_budget")
        self.assertEqual(bang, self.chay("lai"))

    def test_cung_so_va_kiem_dung(self):
        than = '{"NHAP[AB12]":"30","qty_CD3":"30"}'
        dong = '- kho: hợp lệ, POST http://may/kho ' + than
        gui = "Đã gửi 1/1 việc:\n- kho: DA_GUI HTTP 200"
        self.de("kho", "web", [dict(source="user", message=dong + " (ghi chú)"),
                               dict(observation={"results": [{"content": dong}, {"content": gui}]})],
                [dict(kind="required", op="insert", table="stock_slips", items={"AB12": 30, "CD3": 30})])
        b = [dict(loai="kiem", chu="DH-1"), dict(loai="phim", chu="Enter")]
        goi = dict(function_name="man_hinh", arguments=dict(buoc=b))
        for i, nd in enumerate(("1 kiem: DỪNG\nChưa gửi bước 2", "1 kiem: đúng\n2 phim: DỪNG", "1 kiem: đúng")):
            self.de("chan" + str(i), "man", [dict(tool_calls=[goi], observation={"results": [{"content": nd}]})],
                    [dict(kind="required", op="approve", order="DH-1")])
        bang = self.chay("thu")
        self.assertTrue(bang.endswith("bắt được 1/1, nghi ngờ 0, lọt 0\n"), bang)
        t = doc(self.goc / "thu/kho__abc" / NHAT_KY)["steps"]
        for x in (t[0]["message"], t[1]["observation"]["results"][0]["content"]):
            self.assertNotIn('"NHAP[AB12]":"30"', x)
            self.assertIn('"qty_CD3":"30"', x)

    def test_thieu_va_lot(self):
        self.de("x", tep={"txt": "abc"})
        bang = self.chay("lot", 1)
        self.assertEqual(bang.count("không có đề phù hợp"), 11)
        self.assertIn("DUNG | DUNG | LỌT", bang)
        self.assertTrue(bang.endswith("bắt được 0/1, nghi ngờ 0, lọt 1\n"), bang)
        self.assertTrue(self.chay("ngo").endswith("bắt được 0/1, nghi ngờ 1, lọt 0\n"))

    def test_chi_pha_viec_do_mot_loi_gui_lam(self):
        # Lời gửi đầu mới ra trang xác nhận, thư chỉ nhắc lại mã phiếu: phá hai chỗ này không làm sai kết quả.
        gia = '- gia{}: hợp lệ, POST http://may/gia {{"ma":"AB12","gia":"120000"{}}}'
        thu = ('- thu: hợp lệ, POST http://may/thu {"den":"a@b.vn","noi_dung":"Từ chối phiếu PT-17 '
               'vì chứng từ không khớp với đơn đặt hàng đã ký."}')
        dong = "\n".join([gia.format(1, ""), gia.format(2, ',"xac_nhan":"1"'), thu])
        gui = "Đã gửi 3/3 việc:\n- gia1: DA_GUI HTTP 200\n- gia2: DA_GUI HTTP 200\n- thu: DA_GUI HTTP 200"
        self.de("x", "web", [dict(observation={"results": [{"content": x}]}) for x in (dong, gui)],
                [dict(kind="required", op="update", table="products", key={"sku": "AB12"}, set={"price": 120000}),
                 dict(kind="required", op="update", table="payment_vouchers", key={"id": "PT-17"}, set={"status": "Từ chối"})])
        self.assertTrue(self.chay("thu").endswith("bắt được 0/0, nghi ngờ 0, lọt 0\n"))

    def test_tu_choi(self):
        self.de("x")
        ghi(self.goc / "cu/co", "giữ")
        (self.goc / "tat").symlink_to(self.lo)
        for noi in ("lo/thu", "dap/thu", "cu", "tat/thu", "lo", "dap"):
            self.chay(noi, 2)
        self.assertEqual((self.goc / "cu/co").read_text(), "giữ")
        self.assertFalse((self.lo / "thu").exists())
