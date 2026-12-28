"""Phần đọc của thư viện web trên các ứng dụng nhỏ chạy thật ở loopback: mỗi test là một kiểu trang hay API từng làm mất dữ liệu im lặng."""
import gzip
import json
import unittest
from pathlib import Path

from t2_harness import web
from tests.web_gia import WebCase, table


class Reading(WebCase):
    # ---- trang HTML ----

    def test_gia_tri_nam_trong_o_nhap(self):
        """Trang chi tiết kiểu biểu mẫu sửa: số liệu nằm trong ô nhập, phải còn trong tệp gom và trong bản xem."""
        form = ("<title>DH1</title><p>Mã: DH1</p><form method=post action=/s><label for=t>Tổng tiền</label><input id=t name=tien value='15.500.000' readonly>"
                "<label>Trạng thái<select name=tt><option>Chờ<option selected>Đã duyệt</select></label><input type=hidden name=csrf value=bimat>"
                "<label><input type=checkbox name=gap checked>Giao gấp</label><label><input type=radio name=k value=N checked>Nam</label>"
                "<label><input type=radio name=k value=B>Bắc</label></form><label for=g>Ghi chú</label><textarea id=g>Trừ 5 triệu</textarea>")
        self.lib({"/ds": table([("DH1", "/ct/1")]), "/ct/1": form})
        text, got = self.bundle("/ct/", "/ds")
        self.assertEqual(got["chi_tiet"][0]["o_nhap"], {"Tổng tiền": "15.500.000", "Trạng thái": "Đã duyệt", "Giao gấp": "[x]", "k": "Nam", "Ghi chú": "Trừ 5 triệu"})
        self.assertIn("o_nhap", text)
        self.assertNotIn("bimat", json.dumps(got))
        self.assertIn("Trừ 5 triệu", self.w.xem(self.w.lay("/ct/1")))

    def test_trang_dau_mo_hai_lan(self):
        """Nút số 1 mở lại chính trang đầu. Menu, tiêu đề cột, liên kết chi tiết mang theo số trang và đồng hồ ở chân trang không làm nó thành trang mới."""
        lan = [0]
        def app(path,q,h):
            lan[0] += 1
            i, kem = int(q.get('trang') or 1), '&trang='+q['trang'] if 'trang' in q else ''
            so = ' '.join(str(k) if k==i else f'<a href="/erp?m=hang&trang={k}">{k}</a>' for k in (1,2,3))
            return (f'<title>Hàng{" trang "+q["trang"] if kem else ""}</title><nav><a href="/erp?m=hang">Hàng hóa</a><a href="/erp?m=ncc">NCC</a></nav><p>9 dòng</p><table><tr><th><a href="/erp?m=hang{kem}&xep=ma">Mã</a><th>Tồn</tr>'
                    +''.join(f'<tr><td><a href="/ct?id=H{i}{k}&ve=%2Ferp%3Fm%3Dhang{kem.replace("&","%26").replace("=","%3D")}">H{i}{k}</a><td>5</tr>' for k in 'abc')
                    +f'</table><p>{so} <a href="/erp?m=hang{kem}&loc=1">Lọc</a></p><p>Cập nhật lúc: 12:30:{lan[0]:02d}, xử lý {lan[0]} ms</p><script>var cfg = {{"csrf":"{lan[0]*7919}","m":"hang"}}</script>')
        self.lib(app)
        for dau in (['/erp?m=hang'],['/erp?m=hang&trang=2','/erp?m=hang&trang=3'],['/erp?m=hang&trang=1']):
            _,data = self.bundle('',*dau)
            ma = [r['Mã'] for p in data['trang'] for b in p['bang'] for r in b['dong']]
            self.assertEqual(sorted(ma),sorted(f'H{i}{k}' for i in (1,2,3) for k in 'abc'),dau)

    def test_doi_chieu_so_dong(self):
        """Ứng dụng chỉ ghi trần '40 dòng': thiếu trang thì báo thiếu, có dòng lạ lẫn vào thì báo thừa, đúng số thì im."""
        def app(khai, sau, la=''):
            def tra(path,q,h):
                i = int(q.get('trang') or q.get('k') or 1)
                return (f'<p>Lọc</p><p>{khai} dòng</p><table><tr><th>Mã<th>SL</tr>'+''.join(f'<tr><td>P{i}{k}<td>1</tr>' for k in range(20))+la
                        +'</table><table><tr><th>Kho</tr>'+''.join(f'<tr><td>K{k}</tr>' for k in range(30))+'</table>'+(f'<a href="/ds?{"trang" if sau=="2" else "k"}=2">{sau}</a>' if i==1 else ''))
            return tra
        for khai,sau,la,want in ((40,'2','',''),(40,'Lật','','THIẾU'),(40,'2','<tr><td>-- hết trang --<td></tr>','THỪA'),('1.040','2','','THIẾU')):
            self.lib(app(khai,sau,la))
            text = self.bundle('','/ds')[0]
            self.assertEqual([x for x in ('THIẾU','THỪA') if 'CÓ THỂ '+x in text],[want] if want else [],(khai,sau,text[:900]))

    def test_dong_khong_phai_ban_ghi(self):
        """Dòng trống để thêm mới và dòng tổng nằm lẫn trong thân bảng, bảng phụ lặp ở mọi trang: không được tính là bản ghi."""
        def app(path,q,h):
            i = int(q.get('trang') or 1)
            return ('<p>4 dòng</p><table><tr><th>Mã<th>Tên<th>Kho<th>SL</tr>'
                    +''.join(f'<tr><td><a href="/ct/{i}{k}">P{i}{k}</a><td>Bút<td><input name="kho[{i}{k}]" value="K1"><td>5</tr>' for k in 'ab')
                    +'<tr><td colspan=3>Tổng cộng trang:<td>10</tr><tr><td><i>dòng mới</i><td><input name="MOI[TEN]" value=""><td><input name="MOI[KHO]" value=""><td></tr></table>'
                    +'<table><tr><th>Mã riêng<th>Lượt</tr><tr><td>KH1<td>2</tr><tr><td>KH2<td>3</tr></table>'
                    +''.join(f'<a href="/ds?trang={k}">{k}</a>' for k in (1,2)))
        self.lib(app)
        text,data = self.bundle('','/ds')
        chinh, phu = ([r for p in data['trang'] for r in p['bang'][k]['dong']] for k in (0,1))
        self.assertEqual(([r['Mã'] for r in chinh],[r['Mã riêng'] for r in phu]),(['P1a','P1b','P2a','P2b'],['KH1','KH2']))
        self.assertEqual(data['trang'][1]['bang'][0]['cuoi'][0]['SL'],'10')
        self.assertNotIn('THIẾU',text)
        # Tên bắt đầu bằng chữ Tổng, dòng dữ liệu còn trống ô nhập thì vẫn là bản ghi.
        b = self.w.page('<table><tr><th>Tên<th>Mã<th>Đếm</tr><tr><td>Bút<td>B1<td><input name=a></tr><tr><td>Thước<td><td><input name=b></tr><tr><td>Tổng kho Nam<td>K9<td><input name=c></tr></table>')['bang'][0]
        self.assertEqual(([r['Tên'] for r in b['dong']],'cuoi' in b),(['Bút','Thước','Tổng kho Nam'],False))
        dem = lambda dong: len(self.w.page(f'<table><tr><th>A<th>B<th>C</tr>{dong}</table>')['bang'][0]['dong'])
        o = '<td><input name="x"><td>'
        for dong,co in ((f'<tr><td>+{o}</tr>',0),(f'<tr><td>Thêm dòng{o}<select><option>K1<option>K2</select></tr>',0),(f'<tr><td>{o}</tr>',0),
                        (f'<tr><td>1{o}</tr>',1),(f'<tr><td><select><option>Mới</select>{o}</tr>',1),(f'<tr><td>Thêm vào giỏ{o}</tr>',1),(f'<tr><td>Bút mới{o}</tr>',1),('<tr><td><td><td></tr>',1)):
            self.assertEqual(dem(dong),co,dong)

    def test_trang_khac_that_thi_giu(self):
        """Trang chỉ khác giờ trong bảng, hay thẻ khác nhau cạnh một bảng chú thích cố định, vẫn là trang khác."""
        so = lambda i: ' '.join(f'<a href="/l?page={k}">{k}</a>' for k in (1,2) if k!=i)
        lich = lambda q: f'<table><tr><th>Phòng<th>Giờ</tr><tr><td>A<td>0{q}:00</tr></table>'
        the = lambda q: f'<div>Phiếu P{q} của tổ {"AB"[q-1]}</div><table><tr><th>Ký hiệu<th>Nghĩa</tr><tr><td>X<td>Hủy</tr></table>'
        nhung = lambda q: '<p>Đang tải</p><script>var ds = {"P%d":{"kho":%d,"ten":"một phiếu nào đó"}}</script>' % (q,q)
        for ve in (lich,the,nhung):
            self.lib(lambda path,q,h: ve(int(q.get('page') or 1))+so(int(q.get('page') or 1)))
            self.assertEqual(len(self.bundle('','/l')[1]['trang']),2)

    def test_bang_gop_o(self):
        got = self.lib({"/": "<table><thead><tr><th rowspan=2>Phòng<th rowspan=2>Tên<th colspan=2>Doanh số<tr><th>Q1<th>Q2</thead><tbody>"
                             "<tr><td rowspan=2>KD<td>An<td>1<td>2<tr><td>Bình<td>3<td>4<tr><td colspan=2>Kho<td>5<td>6</tbody>"
                             "<tfoot><tr><td colspan=2>Cộng<td>9<td>12</tfoot></table>"}).lay("/")["bang"][0]
        self.assertEqual(got["cot"], ["Phòng", "Tên", "Doanh số - Q1", "Doanh số - Q2"])
        self.assertEqual([list(r.values()) for r in got["dong"]], [["KD", "An", "1", "2"], ["KD", "Bình", "3", "4"], ["Kho", "Kho", "5", "6"]])
        self.assertEqual(got["cuoi"][0]["Doanh số - Q1"], "9")  # dòng cộng không lẫn vào dữ liệu để khỏi cộng hai lần

    def test_bang_o_ngay_dau_dong(self):
        """Dòng dữ liệu có ô đầu là th, dòng nhóm toàn th ở giữa bảng, bảng toàn th: không mất dòng nào."""
        page = self.lib({}).page
        rows = lambda h: [list(r.values()) for r in page(h)["bang"][0]["dong"]]
        self.assertEqual(rows("<table><tr><th>A<th>B</tr><tr><th>x<td>1</tr><tr><th colspan=2>Nhóm</tr><tr><th>y<td>2</tr></table>"), [["x", "1"], ["Nhóm", "Nhóm"], ["y", "2"]])
        self.assertEqual(rows("<table><tr><th>A<th>B</tr><tr><th>x<th>1</tr></table>"), [["x", "1"]])
        self.assertEqual(page("<table><tr><th colspan=2>Bảng giá</tr><tr><th>Mã<th>Giá</tr><tr><td>x<td>1</tr></table>")["bang"][0]["cot"], ["Mã", "Giá"])

    def test_dau_hieu_ngoai_chu(self):
        """Biểu tượng thay chữ, dòng có màu riêng, chữ gạch bằng CSS, dòng mở trang bằng JavaScript."""
        got = self.lib({"/": "<style>.bo{color:red;text-decoration:line-through}</style><table><tr><th>Mã<th>Đạt</tr>"
                             "<tr class=huy onclick=\"location.href='/ct/1'\"><td>A<td><img src=x.png alt='Không đạt'></tr>"
                             "<tr><td><span class=bo>B</span><td><i class='fa fa-check'></i></tr></table>"
                             "<dl><dt>Hạn mức</dt><dd>5 triệu</dd></dl><img src=/scan/hd.jpg alt='Hóa đơn'><img src=/logo.png>"}).lay("/")
        self.assertEqual(got["bang"][0]["dong"], [{"Mã": "A", "Đạt": "Không đạt", "_link": "/ct/1", "_lop": "huy"}, {"Mã": "~~B~~", "Đạt": "[fa fa-check]"}])
        self.assertEqual((got["thong_tin"]["Hạn mức"], got["anh"]), ("5 triệu", [["Không đạt", "x.png"], ["Hóa đơn", "/scan/hd.jpg"]]))

    def test_khung_nhung_va_base(self):
        self.lib({"/": "<base href='/cong/'><iframe src=bang></iframe><a href=don>Đơn</a>", "/cong/bang": "<p>Hạn mức: 5</p>" + table([("A", "a")]), "/cong/don": "ok"})
        got = self.w.lay("/")
        self.assertEqual((got["thong_tin"], len(got["bang"])), ({"Hạn mức": "5"}, 1))
        self.assertEqual([h for _, h in got["link"]], [self.url + "/cong/don"] + [self.url + "/cong/a"])

    # ---- phân trang ----

    def pages(self, link, total=6, extra=""):
        def app(path, q, h):
            n = int(q.get("page", 1))
            return table([(f"P{i}", f"/ct/{i}") for i in range(2 * n - 1, 2 * n + 1)]) + extra + (link.format(n + 1) if n < 3 else "") + f"<p>Tổng {total} phiếu</p>"
        return app

    def test_nut_trang_sau(self):
        """Nút sắp xếp kèm page=1 không phải trang khác. Nút trang kèm tham số mặc định, khác dấu gạch cuối, chỉ có biểu tượng thì phải đi theo."""
        sort = "<a href='/ds?sort=ten&page=1'>Tên</a><a href='/ds?sort=ma&page=1'>Mã</a><a href='/ds?limit=50&page=1'>50</a>"
        for link, extra in (("<a href='/ds?page={}'>Sau</a>", sort), ("<a href='/ds?sort=id&page={0}'>{0}</a>", sort), ("<a href='/ds/?page={0}'>{0}</a>", ""),
                            ("<a href='/ds?page={}' aria-label='Trang sau'><svg></svg></a>", "")):
            self.lib(self.pages(link, extra=extra))
            text, got = self.bundle("", "/ds")
            self.assertEqual([r["Mã"] for p in got["trang"] for r in p["bang"][0]["dong"]], [f"P{i}" for i in range(1, 7)], link)
            self.assertNotIn("THIẾU", text)

    def test_bao_thieu_moi_kieu(self):
        self.lib({})
        for chu in ("Page 1 of 3", "Hiển thị 1 đến 2 trong 6 mục", "Tổng 1 200 phiếu", "Tổng: 1.200 giao dịch", "Showing 1 to 2 of 60 entries"):
            self.assertIn("THIẾU", self.w.thieu("/ds", [dict(chu=chu, bang=[dict(dong=[{}, {}])])]), chu)
        self.assertIn("THIẾU", self.w.thieu("/ds", [dict(chu="", bang=[dict(dong=[{}, {}], cuoi=[{"a": "Tổng 60 phiếu"}])])]))
        for chu in ("Trang 1/1", "Tổng 2 phiếu", "Ngày 12/06/2026", "Tổng cộng 1.200.000 đồng", "1 - 2 trong 2"):
            self.assertEqual(self.w.thieu("/ds", [dict(chu=chu, bang=[dict(dong=[{}, {}])])]), "", chu)

    def test_don_da_huy_van_la_du_lieu(self):
        self.lib({"/ds": table([("Yêu cầu hủy hợp đồng HD1", "/ct/1"), ("Đơn hủy 2", "/ct/2?status=cancelled")])
                         + "<a href='/ct/1/delete'>Xóa</a><a href='/ct/xoa/2'>Bỏ</a><a href='/ct/3?act=cancel'>x</a>", "/ct/1": "a", "/ct/2": "b"})
        text, got = self.bundle("/ct/", "/ds")
        self.assertEqual([p["chu"] for p in got["chi_tiet"]], ["a", "b"])
        self.assertIn("Bỏ qua 3 liên kết", text)
        for u, name in (("/logout", ""), ("/a", "Đăng xuất"), ("/a", "Hủy đơn"), ("/x/sign-out", ""), ("/a?delete=3", ""), ("/huy-don/3", "")):
            self.assertTrue(self.w.unsafe(u, name), (u, name))
        for u, name in (("/cancelled-orders", "Đơn đã hủy"), ("/cancel-requests", ""), ("/deleted-items", ""), ("/a?status=cancelled", "Đã hủy"), ("/ct/1", "Hủy đơn hàng DH-01"),
                        ("/bao-cao", "Hàng hủy tháng 6"), ("/thong-tin", "Thông tin"),
                        ("/files/huy_hop_dong.pdf", "Hủy hợp đồng"), ("/files/xoa-no.xlsx", ""), ("/files/cancel_order.docx", "cancel_order.docx"), ("/files/delete.csv", "")):
            self.assertFalse(self.w.unsafe(u, name), (u, name))
        for u, name in (("/logout?f=x.pdf", "Thoát"), ("/delete/x.pdf", ""), ("/files/huy.pdf?act=delete", ""), ("/files/42.pdf?id=42", "Xóa"), ("/files/42.pdf?method=delete", "Tệp 42")):
            self.assertTrue(self.w.unsafe(u, name), (u, name))

    def test_trang_bao_loi_ma_200(self):
        self.lib({"/ds": table([(f"A{i}", f"/ct/{i}") for i in range(5)]), **{f"/ct/{i}": f"<p>Giá: {i}</p>" if i else "<p>Đang cập nhật</p>" for i in range(5)}})
        self.assertIn("CÓ THỂ THIẾU: 1/5 trang chi tiết", self.bundle("/ct/", "/ds")[0])

    def test_dang_loc_san(self):
        self.lib({"/ds": "<form method=get><select name=tt><option value=mo selected>Đang mở<option value=''>Tất cả</select></form>" + table([("A", "/ct/1")])})
        self.assertIn("đang lọc sẵn", self.bundle("", "/ds")[0])

    # ---- API JSON ----

    def test_json_moi_kieu_phan_trang(self):
        data = [dict(id=i) for i in range(1, 6)]
        def app(path, q, h):
            n, two = int(q.get("page") or q.get("trang") or 1), lambda n: data[2 * n - 2:2 * n]
            return {"/boc": dict(code=200, data=dict(items=two(n), meta=dict(page=n, total_pages=3, total=5))),
                    "/laravel": dict(current_page=n, data=two(n), next_page_url=f"/laravel?page={n + 1}" if n < 3 else None),
                    "/chuoi": dict(rows=two(n), page=str(n), total_pages="3", total="5"),
                    "/viet": dict(ds=two(n), trang=n, tong_trang=3, tong_so=5),
                    "/tu0": dict(content=data[2 * int(q.get("page", 0)):][:2], number=int(q.get("page", 0)), totalPages=3),
                    "/co": dict(items=two(n), next=n < 3),
                    "/kem": dict(orders=two(n), kho=[{"k": 1}, {"k": 2}, {"k": 3}], page=n, total_pages=3),
                    "/troi": dict(items=data[int(q.get("cursor", 0)):][:2], cursor=int(q.get("cursor", 0)) + 2, has_more=int(q.get("cursor", 0)) < 4),
                    "/chu": (json.dumps(dict(items=two(n), page=n, pages=3)), 200, "text/plain")}[path]
        self.lib(app)
        for path in ("/boc", "/laravel", "/chuoi", "/viet", "/tu0", "/co", "/kem", "/troi", "/chu"):
            text, got = self.bundle("", path)
            self.assertEqual([r["id"] for r in got["ban_ghi"]], [1, 2, 3, 4, 5], path)
            self.assertNotIn("THIẾU", text, path)
        self.assertEqual(self.bundle("", "/kem")[1]["kem_theo"][0]["kho"][0], {"k": 1})  # danh mục đi kèm không mất

    def test_json_khong_phai_danh_sach(self):
        """Phản hồi là một đối tượng thì tệp gom vẫn giữ cả đối tượng đó."""
        self.lib({"/cd": {"han_muc": 5, "ap_dung": "từ 01/06"}, "/ds": {"items": ["a", "b"]}, "/a": {"x": 1}, "/b": {"x": 2}})
        self.assertEqual(self.bundle("", "/cd")[1]["kem_theo"][0]["han_muc"], 5)
        self.assertEqual(self.bundle("/{id}", "/ds")[1]["chi_tiet"], [{"x": 1}, {"x": 2}])

    def test_ung_dung_lai(self):
        """Khung HTML có menu, bảng rỗng, mã nội tuyến, đường dẫn có tham số hay tương đối: vẫn dò ra API. JSON đặt sẵn trong trang vẫn đọc được."""
        self.lib({"/": "<nav><a href=/kho>Kho</a></nav>", "/kho": "<table><tr><th>Mã</tr></table><script>fetch('/api/phieu-nhap?limit=9'); fetch('api/don').then(f);"
                       " fetch('/api/phieu/luu', {method:'POST'})</script>",
                  "/api/phieu-nhap": {"items": [{"id": 1}]}, "/api/don": [{"id": 2}],
                  "/next": "<script id=__NEXT_DATA__ type='application/json'>{\"don\": [{\"ma\": \"N1\"}]}</script><script>const GIA = {\"A\": 120000, \"B\": 98000, \"C\": 45500};</script>"})
        text = self.w.do()
        self.assertIn("GET /api/phieu-nhap?limit=9: danh sách", text)
        self.assertIn("GET /api/don: danh sách", text)
        self.assertFalse([p for _, p, _, _ in self.http.seen if "luu" in p])  # không thử GET vào chỗ ghi
        got = self.w.lay("/next")["json_nhung"]
        self.assertEqual((got["__NEXT_DATA__"]["don"][0]["ma"], got["GIA"]["A"]), ("N1", 120000))

    def test_trang_vua_co_chu_vua_tai_js(self):
        """Trang có chữ dài hay bảng tóm tắt sẵn kèm bảng rỗng và mã gọi API vẫn phải dò API; trang tĩnh thường không tốn thêm lượt tải."""
        self.lib({"/": "<p>" + ("Hướng dẫn dài. " * 90) + "</p><table><thead><tr><th>Mã</th></tr></thead><tbody></tbody></table><script>fetch('/api/don')</script>",
                  "/api/don": [{"id": 1}]})
        self.assertIn("GET /api/don: danh sách", self.w.do())
        self.lib({"/": "<table><tr><th>Tổng</th></tr><tr><td>5</td></tr></table><table><tbody id=ds></tbody></table><script src='/app.js'></script>",
                  "/app.js": "fetch('/api/items')", "/api/items": {"items": [{"id": 2}]}})
        self.assertIn("GET /api/items: danh sách", self.w.do())
        self.lib({"/": "<table><tr><th>Tổng</th></tr><tr><td>5</td></tr></table><table><tr><th>Mã</th><th>Tên</th></tr><tr><td colspan=2>Đang tải...</td></tr></table>"
                       "<form method=post action='/luu'><button formaction=''>Lưu</button></form><script src='/app.js'></script>",
                  "/app.js": "fetch('/api/items')", "/api/items": {"items": [{"id": 2}]}})
        self.assertIn("GET /api/items: danh sách", self.w.do())
        self.assertNotIn("không có biểu mẫu", self.w.form_da_thay())
        self.lib({"/": "<table></table><table><tbody>" + "<!-- ghi chú -->" * 40 + "<tr><td>1</td></tr></tbody></table><script src='/app.js'></script>", "/app.js": ""})
        self.w.do()  # biểu thức cũ chạy lâu theo cấp số nhân với số chú thích
        self.lib({"/": "<p>" + ("Trang tĩnh dài. " * 90) + "</p><table><tr><th>A</th></tr><tr><td>1</td></tr></table><script src='/app.js'></script>",
                  "/app.js": "fetch('/api/items')", "/api/items": {"items": [{"id": 2}]}})
        self.w.do()
        self.assertEqual([p for _, p, _, _ in self.http.seen], ["/"])

    # ---- giao thức, mã hóa, phiên ----

    def test_chuyen_huong_giu_nguyen_lenh_gui(self):
        self.lib(lambda path, q, h: {"/a": ("", 308, "text/html", ("Location", "/a/")), "/a/": {"da_nhan": h.command}}.get(path))
        got, = self.w.gui([dict(ma="x", url="/a", json={"v": 1})])
        self.assertEqual((got["trang_thai"], self.http.seen[-1][0], self.http.seen[-1][3]), ("DA_GUI", "POST", b'{"v": 1}'))

    def test_phan_hoi_rong_va_chu_thuong(self):
        self.lib({"/a": ("", 204, "application/json"), "/b": ("", 200, "application/json"), "/c": ("Lỗi: sai mã", 200, "text/plain")})
        self.assertEqual([r["trang_thai"] for r in self.w.gui([dict(ma=x, method="PATCH", url="/" + x, json={}) for x in "ab"])], ["DA_GUI"] * 2)
        self.assertEqual(self.w.lay("/c")["chu"], "Lỗi: sai mã")

    def test_ma_hoa_va_nen(self):
        chu = "Khách hàng: Nguyễn Văn Tùng"
        self.lib({"/gz": (gzip.compress(chu.encode()), 200, "text/html", ("Content-Encoding", "gzip")), "/sai": (chu.encode(), 200, "text/html; charset=iso-8859-1"),
                  "/16": (chu.encode("utf-16"), 200, "text/html"), "/cu": ("Khách".encode("cp1258"), 200, "text/html; charset=windows-1258"), "/a 100%.txt": "ok"})
        for path in ("/gz", "/sai", "/16"):
            self.assertEqual(self.w.lay(path)["chu"], chu, path)
        self.assertEqual(self.w.lay("/cu")["chu"], "Khách")

    def test_phien_dang_nhap(self):
        """Máy chủ đổi mã phiên sau mỗi lần gọi, đăng nhập bằng biểu mẫu, mã Bearer. Cookie của ứng dụng này không sang ứng dụng khác."""
        state = {"sid": "ma-0"}
        def app(path, q, h):
            if path == "/login":
                return "<p>vào</p>", 200, "text/html", ("Set-Cookie", "sid=ma-0; Path=/")
            if f"sid={state['sid']}" not in h.headers.get("Cookie", ""):
                return "<title>Đăng nhập</title><form method=post action=/login><input name=u><input type=password name=p><button>Đăng nhập</button></form>"
            state["sid"] = f"ma-{len(self.http.seen)}"
            return f"<p>Mã: {path}</p>" + (table([("A", "/ct/1"), ("B", "/ct/2")]) if path == "/ds" else ""), 200, "text/html", ("Set-Cookie", "sid=" + state["sid"])
        other, there = self.serve({"/": "x"})
        self.lib(app, session="sid=ma-0; lang=vi", more=(there,))
        text, got = self.bundle("/ct/", "/ds")
        self.assertEqual([p["thong_tin"] for p in got["chi_tiet"]], [{"Mã": "/ct/1"}, {"Mã": "/ct/2"}], text)
        self.w.lay(there)
        self.assertNotIn(state["sid"], other.seen[-1][2]["Cookie"])  # tệp phiên thì gửi tới mọi gốc của đề, cookie mới đặt thì không
        state["sid"] = "da-het"
        text, got = self.bundle("/ct/", "/ds")
        self.assertIn("1 trang lỗi", text)

    def test_ma_bearer(self):
        self.lib({"/": "x"}, session="abcdef123456", kieu="Authorization")
        self.w.lay("/")
        self.assertEqual(self.http.seen[-1][2]["Authorization"], "Bearer abcdef123456")
        self.lib({"/": "abcdef123456 và 1"}, header={"X-API-Key": "abcdef123456"})
        self.assertEqual(self.http.seen, [])
        self.assertEqual(self.w.hide(self.w.lay("/")["chu"]), "[ẩn] và 1")
        self.assertEqual(self.http.seen[-1][2]["X-API-Key"], "abcdef123456")

    def test_khong_che_nham_so_lieu(self):
        self.lib({"/": "1.500.000 cho nhân viên"}, session="lang=vi; dept=1; theme=dark; sid=k9f3a")
        self.assertEqual(self.w.hide("vi 1.500.000 dark k9f3a"), "vi 1.500.000 dark [ẩn]")

    def test_dinh_kem(self):
        self.lib({"/": "<a href='/files/Hợp đồng 01.pdf'>Hợp đồng</a><a href='/tai?id=9'>bien-ban.docx</a><a href=/download/7>Tải tệp</a><a href=/logout?f=x.pdf>Thoát</a>",
                  "/x": {"scan": "uploads/bang.xlsx", "ghi_chu": "Xem hd.pdf; gấp", "ten": "phiếu 1.pdf"},
                  "/kq": ('{"a": 1}', 200, "application/json", ("Content-Disposition", "attachment; filename=kq.json")), "/bao-cao": ("a,b", 200, "text/csv")})
        line = self.w.dinh_kem([self.w.lay("/"), self.w.lay("/x")]).splitlines()
        self.assertEqual(json.loads(line[-1].split(": ", 1)[1]), [self.url + x for x in ("/files/Hợp đồng 01.pdf", "/tai?id=9", "/download/7", "/uploads/bang.xlsx")])
        self.assertIn("phiếu 1.pdf", line[-2])
        self.assertEqual([Path(self.w.lay(x)["tep"]).name for x in ("/kq", "/bao-cao")], ["kq.json", "bao-cao.csv"])

    def test_loc_goc_khong_co_may_chu(self):
        """Địa chỉ chỉ nhắc tới cho biết thì bỏ. Ứng dụng thật trong mạng của đề thì giữ."""
        self.lib({})
        self.assertEqual(self.w.song(self.url + "/a", "http://khong-co-that.invalid/x"), [self.url + "/a"])
        self.assertEqual(self.w.song("http://khong-co-that.invalid/x"), [])

    def test_tep_phien_trong_de(self):
        go = lambda s: web.find_targets("Vào http://a.local. " + s)[1:]
        self.assertEqual(go("Cookie đăng nhập ở /app/auth/cookies.txt, dữ liệu ở /app/files/don.csv"), ("/app/auth/cookies.txt", {}))
        self.assertEqual(go("Token ở /app/.token, gửi qua header Authorization: Bearer <token>"), ("/app/.token", {"kieu": "Authorization"}))
        self.assertEqual(go("Gửi kèm X-API-Key: abc123def, ghi /app/output/kq.json"), (None, {"kieu": "X-API-Key", "header": {"X-API-Key": "abc123def"}}))
        self.assertEqual(go("Danh sách phiên họp trong /app/files/hop.xlsx"), (None, {}))
        # Từ tiếng Anh "authorization" trong văn bản đề không làm hỏng phiên cookie
        self.assertEqual(go("Check invoice authorization before approving. Cookie ở /app/.cookie"), ("/app/.cookie", {}))

    def test_zero_indexed_and_offset_real_array_and_bool_id(self):
        """API đếm trang từ 0 không gọi quá trang cuối; offset cộng đúng độ dài mảng thật; bo_json không lấy bool làm id."""
        seen_pages = []
        data = [dict(id=i) for i in range(1, 7)]

        def app(path, q, h):
            if path == "/z0":
                p = int(q.get("page", 0))
                seen_pages.append(p)
                if p >= 3:
                    return ("out of range", 400, "text/plain")
                return dict(content=data[2 * p:2 * p + 2], number=p, totalPages=3)
            if path == "/off":
                off = int(q.get("offset", 0))
                # Mảng tĩnh categories dài 10 (lớn hơn items dài 2) -> mang_doi đổi sang items và offset phải cộng 2
                return dict(categories=[{"c": k} for k in range(10)], items=data[off:off + 2], offset=off, total=6)
            return dict(id=path.rsplit("/", 1)[-1])

        self.lib(app)
        text0, got0 = self.bundle("", "/z0")
        self.assertEqual(seen_pages, [0, 1, 2])
        self.assertEqual([r["id"] for r in got0["ban_ghi"]], [1, 2, 3, 4, 5, 6])
        self.assertIn("0 trang lỗi", text0)

        text_off, got_off = self.bundle("", "/off")
        self.assertEqual([r["id"] for r in got_off["ban_ghi"]], [1, 2, 3, 4, 5, 6])
        self.assertNotIn("THIẾU", text_off)

        # bool không bị nhận làm id trong bo_json
        self.w.lay_nhieu = lambda urls, n=12: [dict(url=u, json=dict(u=u)) for u in urls]
        self.w.bo_json(str(self.root / "b.json"), "/item/{order_id}", [dict(url="/a", json=[dict(active=True, slug="x1")])], [])
        out_b = json.loads((self.root / "b.json").read_text())
        self.assertTrue(out_b["chi_tiet"][0]["u"].endswith("/item/x1"))

    def test_tep_phien_json_headers_and_meta_csrf_and_caption(self):
        """Tệp phiên JSON chứa Authorization/X-* đi vào header; page() giữ <meta csrf-token> và <caption>."""
        self.lib({"/": '<head><meta name="csrf-token" content="tok-csrf-99"></head><table><caption>Bảng tổng hợp</caption><tr><th>A</th></tr><tr><td>1</td></tr></table>'},
                 session=json.dumps({"Authorization": "Bearer jwt123", "X-API-Key": "k-99"}))
        p = self.w.lay("/")
        self.assertEqual(self.http.seen[-1][2].get("Authorization"), "Bearer jwt123")
        self.assertEqual(self.http.seen[-1][2].get("X-API-Key"), "k-99")
        self.assertNotIn("Authorization=", self.http.seen[-1][2].get("Cookie", ""))
        self.assertEqual(p.get("csrf"), "tok-csrf-99")
        self.assertIn("CSRF meta token: tok-csrf-99", self.w.xem(p))
        self.assertEqual(p["bang"][0].get("tieu_de"), "Bảng tổng hợp")


if __name__ == "__main__":
    unittest.main()
