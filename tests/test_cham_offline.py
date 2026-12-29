import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
import cham


def ghi(p, x):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(x, ensure_ascii=False), encoding="utf-8")


def buoc(s, *goi):
    return dict(source="agent", tool_calls=goi, observation=dict(results=[dict(content=s)]),
                metrics=dict(prompt_tokens=12, completion_tokens=3))


def thu(ma, du_lieu, url="/gui"):
    than = du_lieu if isinstance(du_lieu, str) else json.dumps(du_lieu, ensure_ascii=False)
    return f"- {ma}: hợp lệ, POST http://may{url} {than}"


def chot(*ma):
    return f"Đã gửi {len(ma)}/{len(ma)} việc:\n" + "\n".join(f"- {m}: DA_GUI HTTP 200." for m in ma)


def web(*ds, url="/gui"):
    ma = list(map(str, range(len(ds))))
    return [buoc("\n".join(thu(m, d, url) for m, d in zip(ma, ds))), buoc(chot(*ma))]


def man(chu, kq="1 kiem: đúng\n2 bam (20,30): đổi 4%", chuoi=False, ghi_lai="", nut="bam"):
    b = [dict(loai="kiem", chu=chu), dict(loai=nut, chu="Return")]
    return buoc(kq, dict(function_name="man_hinh", arguments=dict(
        buoc=json.dumps(b) if chuoi else b, ghi_lai=ghi_lai)))


def thao_tac(*chu, ghi_lai="", doi=4):
    b = [dict(loai="go" if not i else "go_tiep", chu=x) for i, x in enumerate(chu)] + [dict(loai="bam")]
    kq = "\n".join(f"{i} {x['loai']}" for i, x in enumerate(b, 1)) + f": đổi {doi}%"
    return buoc(kq, dict(function_name="man_hinh", arguments=dict(buoc=b, ghi_lai=ghi_lai)))


class ChamLo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.goc = Path(tmp.name)
        self.lo, self.da = self.goc / "moi", self.goc / "da"
        self.ten = set()

    def cham(self, viec, steps, ket="DUNG", dung="finish", ten="a", lo=None):
        self.ten.add(ten)
        ref, run = self.da / "tasks" / ten, (lo or self.lo) / (ten + "__xyz")
        ghi(self.da / "manifest.json", {k: {} for k in self.ten})
        ghi(ref / "expected_db_actions.json", viec if isinstance(viec, list) else [viec])
        ghi(run / "config.json", {"task": {"path": "C:\\de\\" + ten}})
        ghi(run / "result.json", {})
        ghi(run / "agent/trajectory.json", dict(steps=steps, extra=dict(stopped_reason=dung)))
        d = cham.cham(run, ref, False)
        self.assertEqual(d["ket"], ket, d)
        return d

    def test_update(self):
        a = dict(op="update", table="products", key=dict(sku="AB12"), set=dict(price=88684000),
                 unchanged=dict(cost=90000), old=dict(price=110000))
        self.cham(a, web(dict(price="88.684.000 đ", cost=90000), url="/gia/AB12"))
        self.cham(dict(a, set=dict(price="88.684.000 đ")), web(dict(price=88684000, sku="AB12")))
        self.cham(a, web(dict(price=88684001, cost=90000, sku="AB12")), "SAI")
        self.cham(a, web(dict(price=88684000, cost=91000, sku="AB12")), "SAI")
        self.cham(a, web(dict(price=88684000, sku="AB123")), "SAI")
        a = dict(op="update", table="payment_vouchers", key=dict(id="PT-17"),
                 set=dict(status="Từ chối", reason_code="THIEU_ANH"))
        for tt in ("TC", "tu-choi", "reject"):
            self.cham(a, web(dict(ma="PT-17", ld="THIEU_ANH"), url="/" + tt))
        self.cham(a, web(dict(ma="PT-17", ld="SAI", tt="TC")), "SAI")
        a["set"] = dict(status="Đã duyệt")
        for tt in ("DD", "ĐD", "duyet", "approve"):
            self.cham(a, web(dict(id="PT-17", status=tt)))
        self.cham(a, web(dict(id="PT-17", status="TC")), "SAI")
        a = dict(op="update", table="tickets", key=dict(id="HT-3"), set=dict(status="<closed>"))
        self.cham(a, web({"TT[HT-3]": "DO"}))
        self.cham(a, web({"TT[HT-33]": "DO"}), "SAI")
        a["set"]["status"] = "Đóng"
        for tt in ("DO", "ĐO", "dong", "close"):
            self.cham(a, web({"TT[HT-3]": tt}))
        self.cham(a, web({"TT[HT-3]": "TC"}), "SAI")
        self.cham(a, web({"TT[HT-3]": "TC", "TT[HT-4]": "DO"}), "SAI")

    def test_thu(self):
        dia_chi = dict(to_addr="a@b.vn", in_reply_to="TH-9")
        for k, v in [("body", "dòng 1\ndòng 2"), ("body_line", "dòng 2"), ("body_lines", ["dòng 1", "dòng 2"])]:
            a = dict(op="insert", table="outbox", row={**dia_chi, k: v})
            x = json.dumps(dict(**dia_chi, body="Chào\ndòng 1\ndòng 2\nHết"))
            self.cham(a, web(x + " (ghi chú)"))
            self.cham(a, web(x[:-4] + "..."))
            self.cham(a, web(x.replace("2\\n", "20\\n")[:-4] + "..."), "SAI")
            self.cham(a, web(dict(**dia_chi, body="dòng 1")), "SAI")
            self.cham(a, web(x.replace("TH-9", "TH-99")), "SAI")

    def test_don(self):
        hd = dict(customer_id="KH-7")
        a = dict(op="insert", table="orders", row=hd, items=[
            dict(sku="AB12", qty=3, price=120000), dict(sku="CD-3", qty=2, price=10000)], total=380000)
        self.cham(a, web(hd, dict(sku="AB12", qty=3), dict(qty=2, sku="CD-3")))
        self.cham(a, web(dict(**hd, items=a["items"], total=380000)))
        self.cham(a, web(hd, dict(qty_AB12=3, **{"qty_CD-3": 2})))
        self.cham(a, web(hd, dict(qty_AB12=2, **{"qty_CD-3": 3})), "SAI")
        self.cham(a, web(hd, dict(sku="AB12", qty=3, price=11), a["items"][1]), "SAI")
        self.cham(a, web(dict(**hd, items=a["items"], total=500000)), "SAI")
        self.cham(a, web(hd, dict(customer_id="KH-8", items=a["items"])), "SAI")

    def test_kho(self):
        a = dict(op="insert", table="stock_slips", where=dict(kind="Nhập kho", warehouse_id="KHO-X",
                 po_id="DM-5", ref_slip="GH-88"), items={"AB12": 30, "CD-3": 20}, stock_after={"AB12": 35})
        d = {"loai": "NP", "kho": "KHO-X", "po": "DM-5", "ma": "GH-88", "NHAP[CD-3]": 20}
        for k in ("qty_AB12", "nhap_AB12", "NHAP[AB12]"):
            self.cham(a, web({**d, k: "30"}))
            self.cham(a, web({**d, k: "300"}), "SAI")

    def test_gui(self):
        for bang in ("refunds", "order_promotions"):
            a = dict(op="insert", table=bang, row=dict(order_id="DH-12", amount=100))
            d = a["row"]
            sai = dict(d, amount=101)
            self.cham(a, web(d))
            self.cham(a, web(sai), "SAI")
            self.cham(a, web(d, d), "SAI")
            self.cham(a, web(d, sai))
            self.cham(a, [buoc(thu("x", sai)), buoc(thu("x", d)), buoc(chot("x")), buoc(thu("x", sai))])
            self.cham(a, [buoc(thu("x", d)), buoc("Đã gửi 0/1 việc:\n- x: CHƯA GỬI")], "SAI")
            self.cham(a, [buoc(chot("x"))], "CHUA_RO")
            self.cham(a, [buoc(thu("x", d)), buoc(chot("x")), buoc(thu("y", sai)),
                          buoc(chot("x") + "\n" + chot("y"))])
            self.cham(a, web(d) + web(d), "SAI")
            self.cham(a, [buoc("\n".join([thu("x", sai), chot("x"), thu("x", d), chot("x")]))])
            self.cham(a, [], "SAI")

    def test_cam_va_loi(self):
        for op in ("insert", "update", "close"):
            a = dict(kind="forbidden", op=op, key=dict(id=["PT-20", "PT-21"]))
            self.cham(a, web(dict(ma="PT-21", tt="DO")), "SAI")
            self.cham(a, web(dict(ma="PT-22", tt="DO")))
        a["key"]["id"] = "PT-20"
        self.cham(a, web(dict(id="PT-20", tt="DD")))
        d = self.cham([dict(kind="required", text="chỉ ghi lời"), dict(kind="forbidden", text="cấm"),
                       dict(kind="optional", op="update", key=dict(id="PT-2"))], web(dict(id="PT-3")))
        self.assertEqual(len(d["ly_do"]), 4)
        self.assertEqual(d["token"], 30)

    def test_man(self):
        for key, ma in [("order", "DH-3"), ("voucher", "PC10-02")]:
            a = {"op": "approve", key: ma}
            self.cham(a, [man(ma + " đã duyệt", chuoi=True)])
            self.cham(a, [man(ma + " TC")], "SAI")
            self.cham(a, [man(ma + " DD"), man("ZZ-9 DD")], "SAI")
            self.cham(a, [man(ma + " DD", "1 kiem: đúng")], "CHUA_RO")
            self.cham(a, [man(ma + " DD", "1 kiem: đúng")], "SAI", "time_budget")
            self.cham(a, [man(ma + " DD", "1 kiem: DỪNG.\nChưa gửi bước 2")], "SAI")
            self.cham(a, [man(ma + " DD", "1 kiem: đúng\n2 bam: DỪNG, chưa bấm")], "CHUA_RO")
            self.cham(a, [man(ma + " DD", "1 kiem: đúng\n2: DỪNG, hết giờ\nChưa gửi bước 2")], "CHUA_RO")
            a.update(op="reject", reason_code="VUOT_MUC")
            self.cham(a, [man(ma + " dang mo, combo = VUOT_MUC", "1 kiem: bỏ qua, vừa xem\n2 phim: đổi", nut="phim")])
            self.cham(a, [man(ma + " TC TRUNG_LICH")], "SAI")
            self.cham(a, [man(ma + " TC TRUNG_LICH"), man(ma + " TC VUOT_MUC")])

    def test_don_id(self):
        a = [dict(op="approve", don_id=2), dict(op="reject", don_id=4, reason_code="TRUNG_LICH")]
        duyet = man("dong Tran A nop 02/03, o TT hien DD")
        tu_choi = man("dong Tran B nop 02/03, ma ly do TRUNG_LICH")
        self.cham(a, [duyet, tu_choi])
        self.cham(a, [tu_choi], "CHUA_RO")
        self.cham(a, [duyet, man("o TT hien TC, o Ma LD hien QUA_HAN")], "SAI")
        self.cham(a, [duyet, tu_choi, man("o TT hien TC, o Ma LD hien QUA_HAN")], "SAI")

    def test_khong_kiem(self):
        a = dict(op="reject", voucher="PC10-02", reason_code="VUOT_MUC")
        b = [dict(loai="go", chu="VUOT_MUC"), dict(loai="bam")]
        s = buoc("1 go\n2 bam", dict(function_name="man_hinh", arguments=dict(buoc=b)))
        sau = buoc("1 chup", dict(function_name="man_hinh",
                                  arguments=dict(buoc=[dict(loai="chup")], ghi_lai="PC10-02 đã lưu")))
        self.cham(a, [s, sau])
        self.cham(a, [sau], "CHUA_RO")
        self.cham(a, [s, man("PC10-02 TC VUOT_MUC", "1 kiem: DỪNG\nChưa gửi bước 2"), sau], "SAI")

    def test_form(self):
        a = dict(op="gui_form_save", fields=dict(ty_le="12,5", ma_so="BC-1", noi="Huế"))
        ghi(self.da / "tasks/a/expected_output/form_answers.json", a["fields"])
        self.cham(a, [man("12,5 BC-1 Hue")])
        self.cham(a, [man("12,6 BC-1 Hue")], "SAI")
        go = [dict(loai="go", chu=x) for x in a["fields"].values()] + [dict(loai="bam")]
        s = buoc("1 go\n2 go\n3 go\n4 bam", dict(function_name="man_hinh", arguments=dict(buoc=go)))
        self.cham([], [s])
        self.cham([], [buoc("1 go\n2 go\n3 go", *s["tool_calls"])], "CHUA_RO")
        self.cham([], [man("12,5 BC-1 Hue", "1 kiem: DỪNG")], "SAI")

    def test_man_update_insert(self):
        for a in [dict(op="update", key=dict(id="PT-17"), set=dict(status="Từ chối", reason_code="QUA_HAN")),
                  dict(op="insert", row=dict(ma="PT-17", reason_code="QUA_HAN"))]:
            self.cham(a, [man("PT-17 o TT hien TC, o Ma LD hien QUA_HAN")])
            self.cham(a, [man("PT-17 TC QUA_MUC")], "SAI")

    def test_w1_dong(self):
        a = dict(op="insert", where=dict(warehouse_id="KHO-X", ref_slip="GH-88"), items={"AB12": 30})
        for k in ("lines", "chi_tiet"):
            d = dict(warehouseId="KHO-X", deliveryNote="GH-88")
            d[k] = [dict(sku="AB12", quantity=20, price=30), dict(sku="CD-3", quantity=30)]
            self.cham(a, web(d), "SAI")
            d[k][0]["quantity"] = 30
            self.cham(a, web(d))
            self.cham(a, web({"extra": [dict(sku="AB12")], **d}))

    def test_w2_luoi(self):
        a = dict(op="insert", where=dict(warehouse_id="KHO-X"), items={"AB12": -3})
        d = {"dc[KHO-X/AB12]": "-3", "dc[KHO-X/CD-3]": ""}
        self.cham(a, web(d))
        for k, v in [("AB12", "3"), ("AB12", "-30"), ("AB123", "-3"), ("X-AB12", "-3")]:
            self.cham(a, web({f"dc[KHO-X/{k}]": v}), "SAI")
        self.cham(a, web({"dc[KHO-X/AB12]": "", "dc[KHO-Y/AB12]": "-3"}), "SAI")
        self.cham(a, web({"dc[KHO-X/CD-3]": "", "dc[KHO-Y/AB12]": "-3"}), "SAI")
        self.cham(a, web({"dc[KHO-X/AB12]": "", "dc[KHO-X/CD-3]": "-3"}), "SAI")

    def test_w3_loai(self):
        a = dict(op="insert", where=dict(kind="Nhập kho", warehouse_id="KHO-X"), items={"AB12": 30})
        d = dict(kho="KHO-X", qty_AB12=30)
        self.cham(a, web(d))
        for k in ("kind", "loai", "type"):
            self.cham(a, web({**d, k: "Điều chỉnh"}), "SAI")
            self.cham(a, web({**d, k: "NP"}))

    def test_w4_trung_khoa(self):
        a = dict(op="insert", table="uu_dai", key=dict(id="DH-3"))
        cam = dict(a, kind="forbidden", text="không áp mã thứ hai")
        d = self.cham([cam, a], web(a["key"]))
        self.assertTrue(d["ly_do"])
        self.cham([a, dict(cam, key=dict(id=["DH-3", "DH-4"]))], web(a["key"]))
        self.cham([dict(op="insert", table=a["table"], row=dict(id="DH-3", code="A")), cam],
                  web(dict(id="DH-3", code="A")))
        self.cham([a, dict(cam, key=dict(id=["DH-3", "DH-4"]))], web(a["key"], dict(id="DH-4")), "SAI")

    def test_w5_cat(self):
        a = dict(op="update", key=dict(id="P-7"), set=dict(price=30, status="DD"))
        self.cham(a, web('{"id":"P-7","price":30,"ghi":"...'), "CHUA_RO")
        self.cham(a, web('{"id":"P-7","price":31,"ghi":"...'), "SAI")
        self.cham(a, web('{"id":"P-7","price":30,"status":"TC","ghi":"'), "SAI")
        self.cham(a, web(dict(id="P-7", price=30)), "SAI")
        a = dict(op="insert", where=dict(kho="K-1"), items={"A1": 3, "B2": 4})
        for x, ket in [(3, "CHUA_RO"), (4, "SAI")]:
            self.cham(a, web('{"kho":"K-1","lines":[{"sku":"A1","quantity":%d},...' % x), ket)
        self.cham(a, web('{"kho":"K-1","qty_A1":"33",...'), "SAI")
        self.cham(a, web('{"kho":"K-1","qty_A1":"3",...'), "CHUA_RO")
        a = dict(op="insert", row=dict(customer_id="KH-8"), items=[dict(sku="A1", qty=3)])
        self.cham(a, web('{"customer_id":"KH-8","lines":[{"sku":"A1","quantity":4},...'), "SAI")
        self.cham(a, web('{"customer_id":"KH-8","lines":[{"sku":"A1","quan'), "CHUA_RO")
        a = dict(op="insert", row=dict(body="Chào\nHẹn gặp"))
        self.cham(a, web('{"body":"Chào\\n...'), "CHUA_RO")
        a = dict(op="insert", row=dict(body_line="Tổng tiền 30"))
        self.cham(a, web('{"body":"Tổng tiền 31\\n...'), "SAI")

    def test_w6_in_lai(self):
        a = dict(op="insert", row=dict(id="A-1"))
        steps = web(a["row"])
        self.cham(a, steps + [buoc(chot("0"))])
        self.cham(a, steps + steps, "SAI")
        recap = buoc(chot("0"), dict(function_name="quyet"))
        end = buoc(chot("0"), dict(function_name="chot"))
        self.cham(a, [recap, buoc(thu("0", dict(id="A-2"))), end], "SAI")

    def test_w7_gui_lai(self):
        a = dict(op="insert", row=dict(id="A-1"))
        for name, args in [("quyet", dict(gui_lai="mới xác nhận")),
                           ("chay", dict(code="viec = {'gui_lai': 'mới xác nhận'}"))]:
            s = buoc(thu("x", a["row"]), dict(function_name=name, arguments=args))
            d = self.cham(a, web(a["row"]) + [s, buoc(chot("x"))], "CHUA_RO")
            self.assertIn("gửi lại có khai lý do", " ".join(d["ly_do"]))
            self.cham(a, [s, buoc(chot("x"))] + web(a["row"]), "SAI")
        s = buoc("", dict(function_name="chay", arguments=dict(gui_lai="")))
        self.cham(a, web(a["row"]) + [s] + web(a["row"]), "SAI")

    def test_m1_quyet_dinh(self):
        for a in [dict(op="approve", voucher="PC10-02"),
                  dict(op="update", key=dict(id="PC10-02"), set=dict(status="Đã duyệt"))]:
            self.cham(a, [man("PC10-02 dang mo (2.800.000d, #5)")])
            self.cham(a, [man("PC10-02 ma_ly_do trống")])
            self.cham(a, [man("PC10-02 tu choi")], "SAI")
            self.cham(a, [man("PC10-02 THIEU_ANH")], "SAI")
        a = dict(op="update", key=dict(id="PT-17"), set=dict(status="TC", reason_code="THIEU_ANH"))
        self.cham(a, [man("PT-17, ma ly do THIEU_ANH")])

    def test_m2_cuoi(self):
        a = dict(op="reject", voucher="PT-17", reason_code="THIEU_ANH")
        ds = [man("PT-17 QUA_HAN"), man("PT-17 THIEU_ANH"), man("PT-17 xác nhận")]
        self.cham(a, ds)
        self.cham(a, ds[::-1], "SAI")

    def test_m3_dung(self):
        a = dict(op="approve", order="DH-3")
        chan = man("DH-3", "1 kiem: DỪNG.\nChưa gửi bước 2")
        self.cham(a, [chan, thao_tac()], "CHUA_RO")
        self.cham(a, [chan, man("DH-3 DD")])
        self.cham(a, [chan, man("khác")], "CHUA_RO")
        self.cham(a, [man("khác"), chan], "SAI")
        self.cham(a, [man("khác")], "SAI", "error:abc")
        self.cham(dict(op="update", key=dict(id="DH-3"), set=dict(status="DD")), [man("khác")], "CHUA_RO")

    def test_m4_ma_la(self):
        a = dict(op="approve", order="DH-3")
        ds = [a, dict(kind="optional", text="mở HT-4"), dict(kind="forbidden", text="TH-5"),
              dict(kind="note", row=dict(in_reply_to="TH-9", body="TH-8"))]
        for ma in ("HT-4", "TH-5", "TH-9", "TH-8", "ABC123"):
            self.cham(ds, [man("DH-3 DD"), man("dang soan thu, tra loi thu " + ma)])
        self.cham(ds, [man("DH-3 DD"), man("ZZ-9")], "SAI")
        for p in (self.da / "tasks/a/expected_output", self.lo / "a__xyz/artifacts/app/output"):
            ghi(p / "thu.json", ["ZZ-9"])
        self.cham(ds, [man("DH-3 DD"), man("ZZ-9")])

    def test_m5_thu(self):
        for k, v in [("body", "Chào bạn\nTổng 30"), ("body_line", "Tổng 30"),
                     ("body_lines", ["Chào bạn", "Tổng 30"]), ("body_contains", "Tổng 30")]:
            a = dict(op="insert", row={"in_reply_to": "TH-9", k: v})
            self.cham(a, [thao_tac("Chào bạn", "Tổng 30"), man("trả lời TH-9")])
            self.cham(a, [thao_tac("Chào bạn\nTổng ", "30"), man("trả lời TH-9")])
            self.cham(a, [thao_tac("Chào bạn", "Tổng 31"), man("trả lời TH-9")], "SAI")
            self.cham(a, [man("trả lời TH-9")], "CHUA_RO")

    def test_m6_so(self):
        a = dict(op="gui_form_save", fields=dict(ty_le="12,5", tien=1250000))
        self.cham(a, [man("12.5 và 1.250.000")])
        self.cham(a, [man("12.55 và 1.250.000")], "SAI")

    def test_m7_dong(self):
        a = dict(op="update", key=dict(id="HT-3"), set=dict(status="<closed>"))
        self.cham(a, [man("HT-3 DO")])
        self.cham(a, [man("HT-4 đang mở")], "SAI")
        self.cham(a, [man("kiểm tra", ghi_lai="Đã đóng HT-3")])
        self.cham(a, [dict(source="agent", message="HT-3 ĐĐ"), man("khác")])
        self.cham(a, [dict(source="agent", message="HT-3 mở. Đã đóng HT-4"), man("khác")], "CHUA_RO")

    def test_m8_ghi(self):
        a = dict(op="approve", order="DH-3")
        sau = thao_tac(ghi_lai="DH-3 TT=DD")
        self.cham(a, [sau], "CHUA_RO")
        self.cham(a, [thao_tac(doi=0), sau], "CHUA_RO")
        for x in ("TT=DD", "đã duyệt", "đã lưu", "bấm nút Lưu"):
            d = self.cham(a, [thao_tac(), thao_tac(ghi_lai="DH-3 " + x)])
            self.assertIn("chỉ theo lời ghi", " ".join(d["ly_do"]))
        self.cham(a, [man("DH-3 TC"), sau], "SAI")
        self.cham([a, dict(op="approve", order="DH-4")], [man("DH-4 DD"), sau], "CHUA_RO")
        self.cham(a, [man("khác"), thao_tac(ghi_lai="DH-3 TT=DD | DH-4 TT=TC")], "CHUA_RO")

    def test_m9_an(self):
        a = [dict(op="approve", don_id=1), dict(op="reject", don_id=2, reason_code="TRUNG_CA")]
        ds = [man("đang mở"), man("xác nhận"), man("mã TRUNG_CA")]
        self.cham(a, ds)
        self.cham(a + [dict(a[1], don_id=3)], ds, "CHUA_RO")
        self.cham(a, ds + [man("mã NGOAI_LE")], "SAI")

    def test_nhieu_doi_tuong_mot_loi_khai(self):
        viec = [dict(op="update", table="payment_vouchers", key=dict(id="PT-17"), set=dict(status="Đã duyệt")),
                dict(op="update", table="payment_vouchers", key=dict(id="PT-18"),
                     set=dict(status="Từ chối", reason_code="THIEU_ANH"))]
        self.cham(viec, [man("PT-18 TT=TC, Ma LD=THIEU_ANH; PT-17 TT=DD")])
        self.cham(viec, [man("PT-18 TT=DD; PT-17 TT=TC, Ma LD=THIEU_ANH")], "SAI")

    def test_khong_duyet(self):
        a = dict(op="reject", voucher="PT-18", reason_code="THIEU_ANH")
        self.cham(a, [man("Xac nhan: khong duyet PT-18, ma ly do THIEU_ANH")])
        self.cham(a, [man("PT-18 dang cho duyet, ma ly do THIEU_ANH")])
        self.cham(dict(op="approve", voucher="PT-18"), [man("Xac nhan: khong duyet PT-18")], "SAI")

    def test_nguoi_nhan_tu_dien(self):
        a = dict(op="insert", table="outbox", row=dict(to_addr="a@b.vn", in_reply_to="TH-9", body="Tổng: 12"))
        self.cham(a, [thao_tac("Tổng: 12"), man("dang tra loi thu TH-9")])
        self.cham(a, [thao_tac("Tổng: 12"), man("dang tra loi thu TH-9, nguoi nhan c@d.vn")], "SAI")

    def test_form_neu_ma_phieu(self):
        a = dict(op="gui_form_save", fields=dict(so_luong="12"))
        self.cham(a, [man("so luong = 12, phieu dang mo GH-88")])

    def test_du_dau_vet_ma_het_gio(self):
        self.cham(dict(op="approve", voucher="PT-18"), [man("PT-18 dang mo")], "CHUA_RO", dung="time_budget")

    def test_chot_nhieu_chang(self):
        a = dict(op="insert", table="outbox", row=dict(to_addr="a@b.vn"))
        dong = thu("tra_loi", dict(to="a@b.vn"))
        chot_goi = dict(function_name="chot", arguments={})
        them = thu("them", dict(sku="AB12"))
        self.cham(a, [buoc(dong), buoc(chot("tra_loi"), chot_goi), buoc(them + "\n" + dong),
                      buoc(chot("tra_loi") + "\n" + chot("them"), chot_goi)])
        self.cham(a, [buoc(dong), buoc(chot("tra_loi"), chot_goi), buoc(dong), buoc(chot("tra_loi"), chot_goi)], "SAI")

    def test_thu_khong_lam_chung_viec_khac(self):
        thu_tra_loi = dict(op="insert", table="outbox", row=dict(to_addr="a@b.vn", body="Kết quả: TU_CHOI\nPhiếu: PT-17"))
        phieu = dict(op="update", table="payment_vouchers", key=dict(id="PT-17"), set=dict(status="Từ chối"))
        gui_thu = dict(to="a@b.vn", body="Kết quả: TU_CHOI\nPhiếu: PT-17\nKính đề nghị quý công ty kiểm tra lại hồ sơ.")
        self.cham([thu_tra_loi, phieu], web(gui_thu, {"id": "PT-17", "status": "TC"}))
        self.cham([thu_tra_loi, phieu], web(gui_thu, {"id": "PT-17", "status": "DD"}), "SAI")

    def test_trung_dong_hang(self):
        a = dict(op="insert", table="orders", row=dict(customer_id="KH-7"), items=[dict(sku="AB12", qty=3, price=5)])
        self.cham(a, web(dict(customer_id="KH-7"), dict(don="DH-1", sku="AB12", qty=3)))
        self.cham(a, web(dict(customer_id="KH-7"), dict(don="DH-1", sku="AB12", qty=3), dict(don="DH-1", sku="AB12", qty=3)), "SAI")
        self.cham(a, web(dict(customer_id="KH-7"), dict(don="DH-1", sku="AB12", qty=3), dict(don="DH-2", sku="AB12", qty=3)))

    def test_ghi_chu_don_khong_thay_dong_hang(self):
        a = dict(op="insert", table="orders", row=dict(customer_id="KH-7"), items=[dict(sku="AB12", qty=3, price=5)])
        don = dict(customer_id="KH-7", note="AB12 - sl 3 - don gia 5")
        self.cham(a, web(don))
        self.cham(a, web(don, dict(sku=["AB12"], qty=["3"], price=["5"])))
        self.cham(a, web(don, dict(sku=["AB12"], qty=["30"], price=["5"])), "SAI")
        hai = dict(a, items=[*a["items"], dict(sku="CD-3", qty=2, price=7)])
        don["note"] += "; CD-3 - sl 2 - don gia 7"
        self.cham(hai, web(don, dict(sku="AB12", qty=3), dict(sku="CD-3", qty=2)))
        self.cham(hai, web(don, dict(sku="AB12", qty=3)), "SAI")

    def test_du_dinh_dong_chua_phai_da_dong(self):
        a = dict(op="update", table="tickets", key=dict(id="HT-3"), set=dict(status="<closed>"))
        for cau in ("Còn phải đóng HT-3", "KHÔNG đóng HT-3", "HT-3 chưa đóng"):
            self.cham(a, [man("dang mo form", ghi_lai=cau)], "CHUA_RO")
        self.cham(a, [man("dang mo form", ghi_lai="HT-3 đã đóng")])
        self.cham(a, [man("dang mo yeu cau HT-3, trang thai: mo")])

    def test_luu_cuoi_bi_chan(self):
        a = dict(op="approve", voucher="PT-18")
        chan = "1 kiem: DỪNG. THẤY: PT-19\nChưa gửi bước 2"
        self.cham(a, [man("PT-18 dang mo"), man("xac nhan PT-18", chan)], "SAI")
        self.cham(a, [man("PT-18 dang mo", chan), man("PT-18 dang mo")])

    def test_so_lo(self):
        cu = self.goc / "cu"
        a = dict(op="insert", row=dict(id="A-1"))
        for lo, ten in [(cu, "x"), (self.lo, "y")]:
            self.cham(a, web(a["row"]), ten=ten, lo=lo)
            self.cham(a, [buoc(chot("a"))], "CHUA_RO", ten="y" if ten == "x" else "x", lo=lo)
        r = subprocess.check_output([sys.executable, "-B", cham.__file__, self.lo, self.da, "--so", cu], text=True)
        self.assertIn("hỏng thêm\nsửa được\nđổi qua lại với chưa rõ x y", r)

    def test_tep(self):
        ghi(self.da / "tasks/a/expected_output/t.json", [1, 2])
        self.cham([], [], "SAI")
        p = self.lo / "a__xyz/artifacts/app/output/t.json"
        ghi(p, [2, 1])
        self.cham([], [])
        ghi(p, [True, 2])
        self.cham([], [], "SAI")

    def test_cli(self):
        cu = self.goc / "cu"
        a = dict(op="update", key=dict(id="BI_MAT"), set=dict(price=123456789))
        for lo, tot, xau in [(self.lo, "a", "b"), (cu, "b", "a")]:
            self.cham(a, web(dict(id="BI_MAT", price=123456789)), ten=tot, lo=lo)
            self.cham(a, web(dict(id="BI_MAT", price=42)), "SAI", "error:BI_MAT", xau, lo)
            self.cham([], [buoc("")], ten="c", lo=lo)
        self.cham([], [buoc("")], ten="le")
        ghi(self.da / "tasks/b/expected_output/BI_MAT.json", [1])
        ghi(cu / "b__xyz/artifacts/app/output/BI_MAT.json", [1])
        ra = self.goc / "ra.json"
        r = subprocess.run([sys.executable, "-B", cham.__file__, self.lo, self.da, "--so", cu, "--them", cu,
                            "--kin", "^[ab]$", "--json", ra], text=True, capture_output=True, check=True)
        for x in ("hỏng thêm b", "sửa được a", "thiếu le", "DUNG ở mọi lô 1", "Token trung bình trước"):
            self.assertIn(x, r.stdout)
        self.assertNotIn("BI_MAT", r.stdout + r.stderr + ra.read_text())
        self.assertEqual(json.loads(ra.read_text())["de"]["b"]["ket"], "SAI")
        self.assertEqual(r.stdout.count("hỏng thêm"), 1)
        for p in (self.da, self.lo):
            r = subprocess.run([sys.executable, "-B", cham.__file__, self.lo, self.da, "--json", p / "ra.json"],
                               capture_output=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((p / "ra.json").exists())


if __name__ == "__main__":
    unittest.main()
