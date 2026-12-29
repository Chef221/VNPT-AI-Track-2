"""Chạy thư viện như trong container, chỉ dùng HTTP trên loopback."""
import asyncio
import builtins
import json
import io
import runpy
import shlex
import socket
import os
import select
import sys
from contextlib import redirect_stdout
import subprocess
import symtable
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

from t2_harness import box, decide, docs, gather, screen, web

HTML = """<title>Đơn</title><nav><a href="/list">Danh sách</a>
<a href="/logout">Thoát</a><a href="/bad">Đăng xuất</a></nav>
<p>Thông tin</p><table><tr><th>Mã<th colspan=2>Tên</tr>
<tr><th>1<td colspan=2><a href="/orders/1"><strike>cũ</strike></a>
<table><tr><td>con</td></tr></table></td></tr>
<tr><td colspan=3><form id=f method=post action="/send">
<input type=hidden name=csrf_token value="{token}">
<input name=x required maxlength=4><input name=id readonly value=42>
<select name=s><optgroup label="A"><option value=a>A<option value=b>Bắc</optgroup></select>
<label><input type=radio name=r value=n checked>Nam</label>
<input type=radio name=r value=f id=female><label for=female>Nữ</label>
<label><input name=c type=checkbox value=1 checked>Một</label>
<label><input name=c type=checkbox value=2 checked>Hai</label>
<button name=save value=yes>Lưu</button></form></td></tr></table>
<textarea form=f name=note>Ghi</textarea>"""


JS = """
async function goi(path, body) {
  const o = {};
  if (body) { o.method = "POST"; o.body = JSON.stringify(body); }
  return (await fetch(path, o)).json();
}
const V = { a: () => list("/api/v2/tickets", ["Mã"]), b: () => list("/api/v2/hidden", []) };
params.set("tim", x);
goi(`/api/v2/tickets/${encodeURIComponent(id)}`).then(show);
form([{ name: "amount", type: "number" }, { name: "why" }], (v) => goi(`/api/v2/tickets/${enc}/pay`, v));
form([{ name: "secret" }], (v) => goi(`/api/v2/hidden/${enc}/x`, v));
open(`/api/v2/files/${encodeURIComponent(f.name)}${/x/.test(f) ? "#view" : ""}`);
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,body='',ma=200,kind='text/html',**headers):
        self.send_response(ma)
        self.send_header('Content-Type',kind)
        for k,v in headers.items():
            self.send_header(k,v)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        visits = self.server.visits
        visits.append((self.path,self.headers.get('Cookie')))
        if self.path.startswith('/json'):
            self.reply(json.dumps(self.path),kind='application/json')
        elif self.path=='/upload':
            self.reply('<form method=post action="/save"><input type=file name=file required></form>')
        elif self.path=='/file':
            self.reply('data',kind='text/csv',**{'Content-Disposition':'attachment; filename="x.csv"'})
        elif self.path=='/error':
            self.reply('<b>Lỗi</b>',404)
        elif self.path=='/other':
            self.reply('',302,Location=self.server.other)
        elif self.path=='/echo':
            self.reply(self.headers.get('Cookie',''))
        elif self.path.startswith('/ds'):
            n = {'/ds':1,'/ds?page=2':2,'/ds/trang/3':3}.get(self.path)
            after = {1:'<a href="/ds?page=2">2</a>',2:'<a href="/ds/trang/3">Trang sau</a>'}.get(n,'')
            self.reply(f'<title>DS</title><table><tr><th>Mã</tr><tr><td><a href="/ds/{n}">{n}</a></tr></table>{after}'
                       '<a href="/ds/9/delete">Xóa</a>' if n else
                       f'<title>CT</title><p>Mã: {self.path[-1]} · Hạng: Sỉ</p><p>Giao lúc: 08:30</p>')
        elif self.path=='/spa':
            self.reply('<title>App</title><div id=app>Đang tải…</div><script src="/app.js"></script>')
        elif self.path=='/app.js':
            self.reply(JS,kind='application/javascript')
        elif self.path=='/api/v2/hidden':
            self.reply('{"error": "không có"}',404,kind='application/json')
        elif self.path.startswith('/api/v2/tickets/'):
            self.reply(json.dumps(dict(id=self.path[-2:],scan='hd 1.pdf' if self.path[-1]=='1' else 'hd2.pdf')),kind='application/json')
        elif self.path.startswith('/api/v2/tickets'):
            n = 3 if 'offset=2' in self.path else 1
            self.reply(json.dumps(dict(items=[dict(id=f'T{i}') for i in range(n,min(n+2,4))],total=3,nextOffset=2 if n==1 else None)),
                       kind='application/json')
        elif self.path=='/hoi':
            self.reply('<form method=post action="/hoi"><input type=hidden name=ma value=P1><button>Duyệt</button></form>')
        elif self.path=='/lai':
            self.reply('<form method=post action="/lai"><input name=ghi></form>')
        elif self.path=='/nha':
            self.reply('<title>Nhà</title><a href="/kho">Kho</a><a href="/kho">Kho hàng</a><a href="/phieu/1">1</a><a href="/phieu/2">2</a>')
        elif self.path=='/done':
            self.reply('<p>Đã lưu</p>')
        else:
            self.reply(HTML.format(token=len(visits)))

    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        self.server.posts.append((self.path,data))
        if self.path=='/slow':
            time.sleep(.6)
        elif self.path=='/fail' and len(self.server.posts)==1:
            self.reply('hỏng',500)
        elif self.path=='/hoi':
            sure = b'chac=1' in data
            self.reply('Đã duyệt P1' if sure else 'Bạn sắp duyệt<form method=post action="/hoi"><input type=hidden name=ma value=P1>'
                       '<input type=hidden name=chac value=1><button>Xác nhận</button></form>')
        elif self.path=='/send':
            self.reply('Thông tin<form><p>Sai số tiền</p></form>')
        elif self.path=='/lai':
            self.reply('Đã lưu<form method=post action="/lai"><input name=ghi></form>')
        elif self.path=='/buoc-1':
            the = 'MOT-LAN-7' if len(self.server.posts)<5 else f'b{len(self.server.posts)*7919:x}'
            self.reply(f'Bước 2<form method=post action="buoc-2"><input type=hidden name=the value={the}><input name=ghi_chu required></form>')
        else:
            self.reply('',303,Location='/done')


class Offline(unittest.TestCase):
    def server(self):
        try:
            server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        except PermissionError:
            # Sandbox cấm TCP. Vẫn truyền HTTP thật qua hai ống nội bộ.
            port = 8000 + len(self.servers)
            server = types.SimpleNamespace(posts=[],visits=[])
            self.servers[port] = server
            if len(self.servers)==1:
                self.enterContext(patch.object(socket,'create_connection',self.connect))
            return server,f'http://127.0.0.1:{port}'
        server.posts,server.visits = [],[]
        threading.Thread(target=server.serve_forever,args=(.02,),daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server,'http://127.0.0.1:%d' % server.server_port

    def connect(self,address,timeout,*args,**kw):
        server = self.servers[address[1]]
        read,write = os.pipe()
        back,reply = os.pipe()
        class Reader(io.FileIO):
            def readinto(self,b):
                if not select.select([self],[],[],timeout)[0]:
                    raise TimeoutError()
                return super().readinto(b)

        def serve():
            with os.fdopen(read,'rb') as incoming, os.fdopen(reply,'wb',0) as outgoing:
                peer = types.SimpleNamespace(makefile=lambda *a: incoming,sendall=outgoing.write)
                Handler(peer,address,server)
        threading.Thread(target=serve,daemon=True).start()
        outgoing = os.fdopen(write,'wb',0)
        incoming = io.BufferedReader(Reader(back,'rb'))
        return types.SimpleNamespace(makefile=lambda *a: incoming,sendall=outgoing.write,
                                     close=outgoing.close,setsockopt=lambda *args: None)

    def setUp(self):
        self.servers = {}
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.http,self.url = self.server()
        self.cookie = self.root/'.cookie'
        self.cookie.write_text('secret789')
        lib = self.root/'lib'
        lib.mkdir()
        (lib/'web.json').write_text(json.dumps(dict(goc=[self.url],phien=str(self.cookie))))
        self.w = types.ModuleType('web')
        self.w.__file__ = str(lib/'web.py')
        exec(web._LIB,self.w.__dict__)
        self.job = dict(ma='a',trang='/',truong=dict(x='123',s='Bắc',r='Nữ'))
        self.direct = dict(ma='b',method='POST',url='/next',json={'v':4})

    def test_cookie(self):
        other,url = self.server()
        self.http.other = url
        for raw in ('secret789','session=secret789','Cookie: session=secret789',
                    '# Netscape HTTP Cookie File\n#HttpOnly_127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tsecret789'):
            self.cookie.write_text(raw)
            self.assertNotIn('secret789',self.w.xem(self.w.lay('/echo')))
            self.assertEqual(self.http.visits[-1][1],'session=secret789')
        self.w.lay(url)
        self.assertIsNone(other.visits[-1][1])
        with self.assertRaises(ValueError):
            self.w.lay('/other')
        self.assertEqual(len(other.visits),1)

    def test_page(self):
        p = self.w.lay('/')
        self.assertNotIn('canh_bao',p)
        self.assertEqual(p['bang'][0]['dong'][0],{'Mã':'1','Tên':'~~cũ~~','Tên_2':'~~cũ~~','_link':'/orders/1'})
        self.assertEqual(p['bang'][1]['dong'],[dict(cot_1='con')])
        self.assertEqual([d['nhan'] for d in p['form'][0]['truong'] if d['ten']=='r'],['Nam','Nữ'])
        self.assertIn('canh_bao',self.w.page('<tr><td>x</td></tr>'))  # dòng nằm ngoài bảng thì không bóc được
        self.assertEqual(self.w.lay('/json',x=2)['json'],'/json?x=2')
        a,b,c = self.w.lay_nhieu(['/file','/error','/file'])
        self.assertIn('404: Lỗi',b['loi'])
        self.assertNotEqual(a['tep'],c['tep'])
        self.assertEqual(Path(a['tep']).read_text(),'data')
        self.assertEqual({Path(p['tep']).name for p in (a,c)},{'x.csv','x_1.csv'})

    def test_form(self):
        bad = [dict(self.job,truong=x) for x in ({},{'x':'12345'},{'x':'x','s':'Z'},
                                                {'x':'x','id':1},{'x':'x','z':0})]
        self.assertFalse(any(row['ok'] for row in self.w.thu(bad)))
        rows = self.w.gui(bad+[self.job])
        self.assertEqual({r['trang_thai'] for r in rows},{'CHUA_GUI'})
        self.assertEqual((len(rows),rows[-1]['ma']),(6,'a'))  # việc chưa tới lượt vẫn có tên
        self.assertTrue(self.w.thu([self.job])[0]['doi'])
        self.assertFalse(self.http.posts)
        row, = self.w.gui([self.job])
        self.assertEqual(row['moi'],'Sai số tiền')
        data = parse_qs(self.http.posts[0][1].decode())
        self.assertTrue(data.pop('csrf_token'))
        self.assertEqual(data,dict(x=['123'],s=['b'],r=['f'],c=['1','2'],save=['yes'],id=['42'],note=['Ghi']))
        self.assertIn('đã gửi trước đó',self.w.gui([dict(self.job,ma='c')])[0]['loi'])
        self.assertEqual(len(self.http.posts),1)
        self.assertEqual(self.w.so(),[row])
        self.assertEqual([json.loads(s)['trang_thai'] for s in self.w.SO.read_text().splitlines()],['CHO','DA_GUI'])

    def test_fail_redirect(self):
        job = dict(self.direct,url='/fail')
        row,rest = self.w.gui([job,self.job])
        self.assertEqual((row['trang_thai'],row['ma_http'],rest['trang_thai']),('KHONG_RO',500,'CHUA_GUI'))
        # Máy chủ có thể đã ghi trước khi báo 500: phải nêu đã xem lại ứng dụng thì mới gửi lần nữa.
        self.assertIn('gui_lai',self.w.thu([job])[0]['loi'][0])
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'TRUNG')
        self.assertEqual(len(self.http.posts),1)
        again = dict(job,gui_lai='đã mở danh sách, chưa có phiếu')
        self.assertTrue(self.w.thu([again])[0]['ok'])
        row, = self.w.gui([again])
        self.assertEqual((row['trang_thai'],row['url']),('DA_GUI',self.url+'/done'))
        self.assertEqual(len(self.http.posts),2)
        self.assertEqual(json.loads(self.http.posts[1][1]),{'v':4})

    def test_timeout(self):
        self.w.TIMEOUT = .2
        job = dict(self.direct,url='/slow')
        row,_ = self.w.gui([job,self.job])
        self.assertEqual(row['trang_thai'],'KHONG_RO')
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'TRUNG')
        self.assertEqual(len(self.http.posts),1)

    def test_upload_concurrent(self):
        from concurrent.futures import ThreadPoolExecutor
        path = self.root/'data.csv'
        path.write_bytes(b'abc,123')
        job = dict(ma=1,trang='/upload',tep={'file':str(path)})
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(self.w.gui,[[job],[job]]))
        self.assertEqual({r[0]['trang_thai'] for r in rows},{'DA_GUI','TRUNG'})
        post, = self.http.posts
        self.assertIn(b'filename="data.csv"',post[1])
        self.assertIn(b'abc,123',post[1])

    def test_tai_bo(self):
        """Tự sang trang tiếp, mở đủ trang chi tiết, không đụng liên kết xóa."""
        target = self.root/'du_lieu'/'ds.json'
        text = self.w.tai_bo(str(target),'/ds/','/ds')
        data = json.loads(target.read_text())
        self.assertEqual([len(data['trang']),len(data['chi_tiet'])],[3,3])
        self.assertEqual([p['thong_tin'] for p in data['chi_tiet']],
                         [{'Mã':n,'Hạng':'Sỉ','Giao lúc':'08:30'} for n in '123'])
        self.assertIn('3 dòng bảng',text)
        self.assertFalse(any('delete' in u for u,_ in self.http.visits))
        self.assertIn('không có liên kết',self.w.tai_bo(str(target),'/khac/','/ds'))
        self.assertIn('1 trang lỗi',self.w.tai_bo(str(target),'','/error'))

    def test_bo_kho(self):
        """Dòng có hai liên kết, trang chữ giống nhau nhưng liên kết khác, và danh sách dài quá hạn."""
        def fetch(make):
            self.w.lay_nhieu = lambda urls,n=12: [dict(self.w.page(make(u)),url=u,ma=200) for u in urls]
            return self.w.tai_bo(str(self.root/'a.json'),'/d/',self.url+'/a',self.url+'/b')
        self.assertIn('0 trang lỗi',fetch(lambda u: '<table><tr><th>X</tr><tr><td><a href="/d/1">A</a><a href="/d/2">B</a></td></tr></table>'))
        self.assertIn('[2 trang danh sách], "chi_tiet": [2 ',fetch(lambda u: f'<a href="/d/{u[-1]}">Xem</a>'))
        self.assertIn('CHƯA HẾT DANH SÁCH',fetch(lambda u: f'{u}<a href="{u}x">Next</a>'))
        self.assertTrue(fetch(lambda u: '<a href="/files/x.PDF">x</a><a href="http://khac/y.pdf">y</a>').endswith(
            f'Tệp đính kèm (1): ["{self.url}/files/x.PDF"]'))
        self.assertEqual(self.w.thong_tin('Ghi chú: A | B · Hạng: Sỉ'),{'Ghi chú':'A | B','Hạng':'Sỉ'})

    def test_xac_nhan(self):
        """Ứng dụng hỏi lại thì bấm xác nhận trong cùng một việc, lần sau không gửi nữa."""
        job = dict(ma='P1',trang='/hoi',action='/hoi',truong=dict(ma='P1'))
        sent = self.w.gui([job])
        self.assertEqual([d for _,d in self.http.posts],[b'ma=P1',b'ma=P1&chac=1'])
        self.assertEqual((sent[0]['trang_thai'],sent[0]['moi'],sent[0]['xac_nhan']),('DA_GUI','Đã duyệt P1',1))
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'TRUNG')
        self.assertEqual(len(self.http.posts),2)
        # Biểu mẫu nhập liệu hiện lại, nút hoàn tác, nút không rõ nghĩa: không phải bước xác nhận.
        for inner in ('<input name=ly_do><button>Xác nhận</button>','<input type=hidden name=rev value=1><button>Hoàn tác</button>',
                      '<input type=hidden name=rev value=1><button>In phiếu</button>'):
            again = self.w.page(f'<form method=post action="/a"><input type=hidden name=ma value=P1>{inner}</form>')
            self.assertIsNone(self.w.xac_nhan(dict(again,url=self.url+'/'),dict(url=self.url+'/a',truong=dict(ma='P1'),an=[])))

    def test_xac_nhan_khi_khai_json(self):
        """Không tự bấm xác nhận cho JSON."""
        p = dict(self.w.page('<form method=post action="/gia"><input type=hidden name=gia value=576000><input type=hidden name=ma value=P1>'
                             '<input type=hidden name=xac_nhan value=1><button>Xác nhận</button></form>'),url=self.url+'/gia')
        r = dict(url=self.url+'/gia',truong={},an=[],ma='gia P1',json=dict(ma='P1',gia=576000))
        self.assertIsNone(self.w.xac_nhan(p,r))
        for noi in (dict(ma='P1',gia=1),dict(ma='P1',dong=[dict(gia=576000)]),[dict(ma='P1')],None):
            self.assertIsNone(self.w.xac_nhan(p,dict(r,json=noi)),noi)

    def test_buoc_sau_nam_o_trang_tra_ve(self):
        """Biểu mẫu bước hai chỉ có trong trang trả về của bước một: trang đó được lưu và dùng lại làm trang của việc sau."""
        sent = self.w.gui([dict(ma='b1',method='POST',url='/buoc-1',truong=dict(ten='An'))])[0]
        job = dict(ma='b2',trang=sent['trang_ve'],truong=dict(ghi_chu='xong'))
        thu, = self.w.thu([job])
        gui, = self.w.gui([job])
        self.assertEqual([thu['ok'],gui['trang_thai'],thu['tu_trang'],gui['tu_trang']],[True,'DA_GUI',sent['trang_ve'],sent['trang_ve']])
        self.assertEqual(self.http.posts,[('/buoc-1',b'ten=An'),('/buoc-2',b'the=MOT-LAN-7&ghi_chu=xong')])
        self.assertIn('404',str(self.w.thu([dict(job,trang='/error')])[0]['loi']))
        # Việc của người khác đi cùng nội dung, chỉ khác trang trả về: không phải là gửi trùng.
        binh = self.w.gui([dict(ma='b1 Bình',method='POST',url='/buoc-1',truong=dict(ten='Bình'))])[0]
        khac = dict(job,ma='b2 Bình',trang=binh['trang_ve'])
        self.assertEqual([r['loi'] for r in self.w.thu([job,khac])],[[],[]])
        self.assertEqual([r['trang_thai'] for r in self.w.gui([job,khac,khac])],['TRUNG','DA_GUI','TRUNG'])
        # Kết quả gửi kèm luôn biểu mẫu của bước sau, hàng loạt việc cùng khuôn thì chỉ kèm một lần.
        rows = self.w.gui([dict(ma=x,method='POST',url='/buoc-1',truong=dict(ten=x)) for x in ('Chi','Dũng')])
        self.assertIn('Form POST buoc-2',rows[0]['form_ve'])
        self.assertIn('"ghi_chu"',rows[0]['form_ve'])
        self.assertNotIn('form_ve',rows[1])
        row, = self.w.gui([dict(ma='sửa',trang='/lai',truong=dict(ghi='x'))])  # trang trả về vẫn là biểu mẫu vừa gửi
        self.assertEqual([row['trang_thai'],'trang_ve' in row,'form_ve' in row],['DA_GUI',True,False])
        self.assertEqual(len(self.http.posts),7)
        # Đường dẫn không phải trang trả về thì báo, không đem đi mở trên ứng dụng.
        xem = len(self.http.visits)
        self.assertIn('không phải trang trả về',str(self.w.thu([dict(job,trang=str(self.w.WEB/'cu.html'))])[0]['loi']))
        self.assertEqual(len(self.http.visits),xem)

    def test_xac_nhan_thao_tac_khac(self):
        """Trang trả về mời hủy thì không bấm, trừ khi việc vừa gửi chính là hủy."""
        p = dict(self.w.page('<form method=post action="/cancel"><input type=hidden name=ma value=P1><input type=hidden name=confirm value=1>'
                             '<button>Xác nhận hủy đơn</button></form>'),url=self.url+'/')
        r = dict(url=self.url+'/a',truong=dict(ma='P1'),an=[],ma='duyet P1')
        self.assertIsNone(self.w.xac_nhan(p,r))
        r = dict(r,ma='huy_don P1',url=self.url+'/don/cancel')
        self.assertIsNone(self.w.xac_nhan(p,dict(r,url=self.url+'/luu',truong=dict(ma='khác'))))
        p = dict(self.w.page('<form method=post action="/don/cancel/confirm"><input type=hidden name=ma value=P1><input type=hidden name=confirm value=1>'
                             '<button>Xác nhận hủy đơn</button></form>'),url=self.url+'/')
        self.assertEqual(self.w.xac_nhan(p,r)[0],self.url+'/don/cancel/confirm')
        # Lưu nháp xong, trang mời công bố: thao tác khác, không tự bấm.
        p = dict(self.w.page('<form method=post action="/cong-bo"><input type=hidden name=ma value=P1><input type=hidden name=ban value=2>'
                             '<button>Tiếp tục công bố</button></form>'),url=self.url+'/')
        self.assertIsNone(self.w.xac_nhan(p,dict(r,ma='luu P1',url=self.url+'/luu-nhap')))

    def test_soat_mang_rong(self):
        check = lambda **data: self.w.thieu('/ds',[dict(json=data)])
        self.assertIn('2 bản ghi',check(items=[],total=2))
        self.assertFalse(check(items=[],total=0))
        self.assertFalse(check(total=200000))

    def test_soat_lo_207(self):
        check = lambda status: self.w.dang_ngo(dict(ma=207,json=dict(results=[dict(status=201),dict(status=status)])),'')
        self.assertTrue(check(409))
        self.assertFalse(check(204))

    def test_soat_lo_200(self):
        check = lambda errors: self.w.dang_ngo(dict(ma=200,json=dict(success=True,errors=errors)),'')
        self.assertTrue(check([dict(id=2,message='Khóa sổ')]))
        self.assertFalse(check([]))

    def test_soat_khong_luu_duoc(self):
        msg = 'Không lưu được phiếu vì kỳ đã khóa.'
        self.assertTrue(self.w.dang_ngo({},msg))
        self.assertFalse(self.w.dang_ngo({},msg,msg.lower()))

    def test_dang_ngo(self):
        """HTTP 200 chưa chắc là ứng dụng đã nhận việc."""
        page = lambda h: self.w.page(h)
        for p,moi,bad in ((dict(json=dict(success=False)),'',1),(dict(json=dict(ok=True,id='PN-1',error=None)),'{"id": "PN-1"}',0),
                          (dict(json=dict(errors=['x'])),'',1),(page('<p>a'),'Đã lưu. Lý do: Hàng lỗi',0),(page('<p>a'),'Không thể lưu phiếu',1),
                          (page('<form method=post><input type=hidden name=ma value=1><button>Xác nhận</button></form>'),'Đã nhận',1)):
            self.assertEqual(bool(self.w.dang_ngo(p,moi)),bool(bad),(p,moi))
        real = self.w.request
        self.w.request = lambda url,method='GET',body=None,*a,**k: dict(url=url,ma=200,json=dict(ok=False)) if body else real(url,method,body,*a,**k)
        job = dict(ma='P1',trang='/hoi',action='/hoi',truong=dict(ma='P1'))
        rows = self.w.gui([job,dict(job,ma='P2',truong=dict(ma='P2'))])
        self.assertEqual([r['trang_thai'] for r in rows],['TU_CHOI','CHUA_GUI'])
        self.w.request = real  # bị từ chối thì chưa có hiệu lực, sửa xong gửi lại được
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'DA_GUI')

    def test_dang_ngo_dien_dat_khac(self):
        page = self.w.page('<p>a')
        for moi in ('Phiếu đã được xử lý trước đó','Vượt hạn mức của kho','Vui lòng chọn kho','Phiên đã hết hạn','Bạn không có quyền','Số tiền không khớp'):
            self.assertTrue(self.w.dang_ngo(page,moi),moi)
        for data in (dict(status='rejected'),dict(result='từ chối')):
            self.assertTrue(self.w.dang_ngo(dict(json=data),''),data)
        self.assertFalse(self.w.dang_ngo(dict(json=dict(status='rejected')),'','{"decision": "reject"}'))  # việc gửi chính là từ chối
        self.assertFalse(self.w.dang_ngo(page,'Từ chối: Vượt hạn mức','vượt hạn mức'))
        self.assertTrue(self.w.dang_ngo(self.w.page('<form method=post><input name=u><input type=password name=p><button>Vào</button></form>'),''))

    def test_het_gio_giua_chung(self):
        """Gần hết giờ thì dừng giữa hai việc, không bỏ dở một việc đang gửi."""
        jobs = [dict(self.direct,ma=str(i),json=dict(v=i)) for i in range(3)]
        rows = self.w.gui(jobs,self.w.TIMEOUT-1)
        self.assertEqual([r['trang_thai'] for r in rows],['DA_GUI','CHUA_GUI','CHUA_GUI'])
        self.assertIn('hết giờ',rows[1]['loi'])
        self.assertEqual([r['trang_thai'] for r in self.w.gui(jobs)],['TRUNG','DA_GUI','DA_GUI'])
        self.assertEqual(len(self.http.posts),3)

    def test_kieu_da_doc_thi_gui_het(self):
        """Ba câu lạ liền nhau thì dừng chờ đọc. Kiểu việc đã được đọc thì gửi hết việc cùng kiểu, việc khác kiểu vẫn chờ."""
        replies = iter(['Vui lòng chào An','Vui lòng chào Bình','Vui lòng chào Chi','Vui lòng chào Dung','Vui lòng chào Em','Xong'])
        self.w.request = lambda url,method='GET',body=None,*a,**k: dict(self.w.page('<p>'+next(replies)),url=url,ma=200)
        jobs = [dict(self.direct,ma=str(i),url=f'/viec/{i}') for i in range(5)]+[dict(self.direct,ma='z',url='/chot')]
        rows = self.w.gui(jobs)
        self.assertEqual([r['trang_thai'] for r in rows],['DA_GUI']*3+['CHUA_GUI']*3)
        self.assertEqual({r['loi'] for r in rows[3:]},{self.w.CHO_DOC})
        self.assertEqual(self.w.CHO_DOC,decide.WAITING)
        self.w.ghi_ngo([dict(khoa=r['khoa'],ngo='') for r in rows[:3]])
        rows = self.w.gui(jobs,180,[self.w.gon(r['ngo']) for r in rows[:3]]+[rows[0]['kieu']])
        self.assertEqual([r['trang_thai'] for r in rows],['TRUNG']*3+['DA_GUI']*2+['CHUA_GUI'])
        self.assertEqual(self.w.gui(jobs,180,[self.w.gon(r['ngo']) for r in rows[3:5]])[-1]['trang_thai'],'DA_GUI')
        for text in ('Mã 12 lỗi 5/7',None,'x'*400):
            self.assertEqual(self.w.gon(text or ''),decide._alike(text))

    def test_nut_moi(self):
        """Trang trả về có nút chưa thấy ở trang biểu mẫu thì người đọc phải biết, kể cả nút chỉ có nhãn trong thuộc tính."""
        form = '<form method=post action="/a"><input name=x value=1><input type=submit value="Gửi">{}</form>'
        self.w.request = lambda url,method='GET',body=None,*a,**k: dict(self.w.page(form.format('<input name=y><input type=submit name=b value="Hoàn tất bước 2">' if body else '')),url=url,ma=200)
        row = self.w.gui([dict(ma='a',trang='/',truong=dict(x='2'))])[0]
        self.assertEqual(row['trang_thai'],'DA_GUI')
        self.assertIn('nút mới trên trang: Hoàn tất bước 2',row['moi'])
        self.assertNotIn('Gửi',row['moi'])

    def test_doi_tuong_moi_tao_con_trong(self):
        """API chỉ trả về mã: mở lại đối tượng vừa tạo để người đọc thấy đơn chưa có dòng hàng nào."""
        don = {'DH-1':dict(id='DH-1',ghi_chu='gấp',dong=[],tien=dict(phi=0,giam=[])),'DH-2':dict(id='DH-2',dong=[dict(ma='A')])}
        self.w.request = lambda url,method='GET',body=None,*a,**k: dict(url=url,ma=201,json=dict(id='DH-'+url[-1],ok=True) if body else don[url.rsplit('/',1)[1]])
        rows = self.w.gui([dict(self.direct,ma=str(i),url=f'/don?x={i}') for i in (1,2,3)]+[dict(self.direct,ma='4',url='/don/DH-4')])
        self.assertEqual([r['trang_thai'] for r in rows],['DA_GUI']*4)
        self.assertIn('[mở lại DH-1: dong, giam đang trống]',rows[0]['moi'])
        for r in rows[1:]:
            self.assertNotIn('mở lại',r['moi'])

    def test_dia_chi_trong_tep(self):
        """Đề không nêu địa chỉ: chỉ nhận máy chủ trong mạng của đề nêu ở tệp chữ, bỏ địa chỉ ngoài internet và kênh màn hình."""
        lines = ["Cổng kho: http://kho:8080/dang-nhap.", "http://kho:8080/khac", "https://www.vnpt.vn/tin", "http://10.0.0.5/api", "http://gui.local:8000", "https://a.internal/x"]

        class LocalBox:
            async def run(self, command, timeout=60, inline=0):
                return SimpleNamespace(ok=True,output=''.join(f'  1 {u.split()[-1]}\n' for u in lines))
        found = asyncio.run(web.Web._in_files(LocalBox(),{'gui.local:8000'}))
        self.assertEqual(found,['http://kho:8080/dang-nhap','http://10.0.0.5/api','https://a.internal/x'])
        self.assertEqual(self.w.song('noi_bo',self.url,'http://khong-co-that.invalid/'),[self.url])

    def test_nut_co_dich_rieng(self):
        """Hai nút gửi tới hai nơi: phải nói rõ nút nào. Nhiều biểu mẫu cùng đích: phân biệt bằng trường ẩn."""
        html = ('<form method=post action="/luu"><input name=x value=1><button>Lưu nháp</button><button formaction="/duyet">Duyệt</button></form>'
                +''.join(f'<form method=post action="/dong"><input type=hidden name=id value={i}><button>Chốt</button></form>' for i in (1,2)))
        self.w.request = lambda url,*a,**k: dict(self.w.page(html),url=self.url+'/',ma=200)
        row = lambda **job: self.w.thu([dict(dict(ma='a',trang='/'),**job)])[0]
        self.assertIn('nut',row(truong=dict(x='2'))['loi'][0])
        for extra in (dict(nut='Duyệt'),dict(action='/duyet')):
            self.assertEqual((row(truong=dict(x='2'),**extra)['ok'],row(truong=dict(x='2'),**extra)['url']),(True,self.url+'/duyet'))
        self.assertEqual(row(truong=dict(x='2'),nut='Lưu nháp')['url'],self.url+'/luu')
        self.assertIn('trường ẩn',row(action='/dong',truong={})['loi'][0])
        got = row(action='/dong',truong=dict(id='2'))
        self.assertTrue(got['ok'],got)
        self.assertIn('2',got['than'])

    def test_xac_nhan_khong_ro(self):
        """Bước xác nhận không có trả lời thì việc có thể đã có hiệu lực: không tự gửi lại."""
        job, real = dict(ma='P1',trang='/hoi',action='/hoi',truong=dict(ma='P1')), self.w.request
        def request(url,method='GET',body=None,*a,**k):
            if body and b'chac' in body:
                raise TimeoutError()
            return real(url,method,body,*a,**k)
        self.w.request = request
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'KHONG_RO')
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'TRUNG')

    def test_do_api_cac_kieu_ma(self):
        """Địa chỉ nằm trong hàm bọc, ghép từ hằng số gốc hay nối bằng dấu cộng thì vẫn dò ra danh sách và chi tiết."""
        p = self.w.request(self.url+'/spa')
        real = self.w.request
        for ma in ('async function tai(p){const d=await goi(`/api/v2/tickets?page=${p}`)} goi(`/api/v2/tickets/${encodeURIComponent(id)}/pay`, v);',
                   'const GOC = "/api/v2"; goi(`${GOC}/tickets?page=${n}`); goi(GOC + "/tickets/" + id);',
                   'goi("/api/v2/tickets?page=" + n); goi("/api/v2/tickets/" + encodeURIComponent(x.id) + "/pay", v)'):
            tep = self.root/'app.js'
            tep.write_text(ma)
            self.w.request = lambda url,*a,**k: dict(url=url,tep=str(tep)) if url.endswith('.js') else real(url,*a,**k)
            text = self.w.do_api(p,['/app.js'],[])
            self.assertIn('GET /api/v2/tickets: danh sách',text,ma)
            self.assertIn('/api/v2/tickets/{id}',text,ma)
            self.assertIn(ma,text)
        tep.write_text('goi("/dich-vu/ton", {method: "POST", body: b})')  # không GET được gì: đưa mã cho model đọc, không im lặng
        text = self.w.do_api(p,['/app.js'],[])
        self.assertTrue(text=='' or '/dich-vu/ton' in text)
        tep.write_text('goi("/dich-vu/ton?kho=" + k)')
        self.assertIn('chưa dò được API',self.w.do_api(p,['/app.js'],[]))

    def test_ung_dung_js(self):
        """Trang trống dựng bằng JavaScript: dò API, tải trọn danh sách, gửi JSON đúng đường dẫn."""
        p = self.w.request(self.url+'/spa')
        text = self.w.do_api(p,self.w.khung_js(p),[])
        for part in ('GET /api/v2/tickets: danh sách, trang đầu 2 bản ghi','/api/v2/tickets/{id}/pay','/api/v2/files/{name}','trong mã: tim'):
            self.assertIn(part,text)
        self.assertNotIn('hidden',text.split('Toàn bộ mã')[0])
        forms = self.w.form_da_thay()
        self.assertIn('name: "amount"',forms)
        self.assertIn('o.method = "POST"',forms)
        target = self.root/'ds.json'
        text = self.w.tai_bo(str(target),'/api/v2/tickets/{id}','/api/v2/tickets')
        data = json.loads(target.read_text())
        self.assertEqual([[x['id'] for x in data[k]] for k in ('ban_ghi','chi_tiet')],[['T1','T2','T3']]*2)
        self.assertIn(f'Tệp đính kèm (2): ["{self.url}/api/v2/files/hd%201.pdf", "{self.url}/api/v2/files/hd2.pdf"]',text)
        jobs = [dict(ma='a',method='POST',url='/api/v2/tickets/T1/pay',json=dict(amount=5)),dict(ma='b',url='/api/v2/tickets/T1/xoa',json={})]
        self.assertEqual([x['ok'] for x in self.w.thu(jobs)],[True,True])
        self.assertEqual(self.w.gui(jobs[:1])[0]['trang_thai'],'DA_GUI')
        self.assertEqual(self.http.posts[-1],('/api/v2/tickets/T1/pay',b'{"amount": 5}'))

    def test_ma_ung_dung_lon(self):
        """Ứng dụng có hàng chục mô-đun: phiên quyết phải nhận đúng đoạn mã của việc đề đòi dù nằm cuối tệp, phần khác chỉ nêu tên."""
        cfg = self.root/'lib'/'web.json'
        cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()),de='Lập phiếu nhập kho theo biên bản giao nhận')))
        mo_dun = lambda ten,nhan: f'function m_{ten}(o){{ dialog("{nhan}", [{{ name: "{ten}_ghi" }}], (v) => goi(`/api/v2/{ten}/${{o.id}}/gui`, v)); }}\n'+'// đệm\n'*250
        tep, real = self.root/'app.js', self.w.request
        tep.write_text('goi("/api/v2/tickets");\n'+''.join(mo_dun(f'viec{i}',f'Xử lý việc {i}') for i in range(30))+mo_dun('nhap','Lập phiếu nhập kho'))
        self.w.request = lambda url,*a,**k: dict(url=url,tep=str(tep)) if url.endswith('.js') else real(url,*a,**k)
        self.w.do_api(real(self.url+'/spa'),['/app.js'],[])
        forms = self.w.form_da_thay()
        self.assertIn('nhap_ghi',forms)
        self.assertLess(len(forms),16_000)
        self.assertRegex(forms,r'Chỗ gửi khác trong mã.*/api/v2/viec\d+/\{id\}/gui')

    def test_o_nhap_cung_dang(self):
        """Bảng sửa hàng loạt có hàng trăm ô: chỉ nêu dạng của ô, còn các lựa chọn của một câu hỏi thì nêu đủ."""
        o = ''.join(f'<input name=gia[SP{i}] value={i}><input type=checkbox name=chon value=SP{i}>' for i in range(100,400))
        ly_do = ''.join(f'<input type=radio name=ly_do value=L{i}>' for i in range(8))
        self.w.ghi_form(dict(self.w.page(f'<form method=post action=/luu>{o}{ly_do}<input name=ghi_chu><button>Lưu</button></form>'),url=self.url+'/bang'))
        text = self.w.form_da_thay()
        self.assertLess(len(text),5_000)
        for part in ('gia[SP100]','300 ô cùng dạng, ô cuối {"gia_tri": "399", "ten": "gia[SP399]"}','"SP100"','L0','L7','ghi_chu','Lưu'):
            self.assertIn(part,text)

    def test_ghi_form_khac_nut(self):
        """Hai trang cùng biểu mẫu mà khác nút bấm thì phải giữ cả hai mẫu, còn cùng nút khác số thì gộp một."""
        for path, nut in (('/phieu/1','<button name=op value=duyet>Duyệt phiếu 1</button>'),
                          ('/phieu/2','<button name=op value=huy>Hủy phiếu 2</button>'),
                          ('/phieu/3','<button name=op value=duyet>Duyệt phiếu 3</button>')):
            self.w.ghi_form(dict(self.w.page(f'<form method=post action="{path}/xu-ly"><input name=ly_do>{nut}</form>'),url=self.url+path))
        text = self.w.form_da_thay()
        self.assertIn('Duyệt phiếu 1',text)
        self.assertIn('Hủy phiếu 2',text)
        self.assertNotIn('Duyệt phiếu 3',text)

    def test_menu_ngoai_nav(self):
        (self.root/'lib'/'web.json').write_text(json.dumps(dict(goc=[self.url],dau=[self.url+'/nha'])))
        self.w.do()
        self.assertEqual([u for u,_ in self.http.visits],['/nha','/kho'])

    def test_o_nhap_trong_bang(self):
        """Bảng sửa trong ô: giá trị nằm ở ô nhập, không nằm ở chữ của ô."""
        row = self.w.page('<form method=post action=/e><table><tr><th>Mã<th>Giá<th>TT<th>Ghi<th>Khóa</tr><tr><td>SP1<input type=hidden name=id value=9>'
                               '<td><input name=gia value="1.200"> đ<td><select name=tt><option value=DD>Đang dùng<option value=CT selected>Chờ thu</select>'
                               '<td><textarea name=g>gấp</textarea><td><input type=checkbox name=k checked></tr></table></form>')['bang'][0]['dong'][0]
        self.assertEqual(row, {'Mã':'SP1','Giá':'đ 1.200','TT':'Chờ thu','Ghi':'gấp','Khóa':'[x]'})

    def test_trang_sau(self):
        go = self.w.trang_sau
        for data,want in ((dict(next='/a?page=2'),'http://h/a?page=2'),(dict(page=1,total_pages=3),'http://h/l?q=1&page=2'),
                          (dict(items=[{}],total=2,offset=0),'http://h/l?q=1&offset=1'),(dict(items=[{}],total=9,nextOffset=None),None),
                          (dict(meta=dict(nextPage=4)),'http://h/l?q=1&page=4'),([{}],None),
                          (dict(items=[{}],meta=dict(offset=0,total=2)),'http://h/l?q=1&offset=1'),
                          (dict(next_due=None,page=1,total_pages=2),'http://h/l?q=1&page=2'),
                          (dict(items=[{}],meta=dict(next=2)),'http://h/l?q=1&page=2')):
            self.assertEqual(go('http://h/l?q=1',data),want)

    def test_trang_sau_khong_noi_cach_lay(self):
        go = self.w.trang_sau
        for url,data,want in (('http://h/l',dict(items=[{}],hasMore=True),'http://h/l?page=2'),('http://h/l?page=2',dict(items=[{}],has_next=True),'http://h/l?page=3'),
                              ('http://h/l',dict(items=[{}],hasMore=False,total=9),None),('http://h/l',dict(items=[],hasMore=True),None),
                              ('http://h/l?page=2',dict(items=[{}]*5,total=12),'http://h/l?page=3'),('http://h/l?page=3',dict(items=[{}]*5,total=12),None)):
            self.assertEqual(go(url,data),want,(url,data))

    def test_kieu_phan_trang(self):
        """Mỗi ứng dụng đánh số trang một kiểu: phải tải đủ ba trang ở mọi kiểu, và không coi chi tiết là trang."""
        def tai(nut, dau='/ds'):
            trang = {f'{self.url}{nut(i)[1] if i>1 else dau}':i for i in (1,2,3)}
            def fetch(urls,n=12):
                out = []
                for u in urls:
                    i = trang.get(u)
                    body = f'<p>Tổng 3 phiếu</p><table><tr><th>Mã</tr><tr><td><a href="/ct/{i}">P{i}</a></tr></table>'+(nut(i+1)[0] if i and i<3 else '')
                    out.append(dict(self.w.page(body if i else f'<p>Mã: {u}</p>'),url=u,ma=200))
                return out
            self.w.lay_nhieu = fetch
            text = self.w.tai_bo(str(self.root/'a.json'),'/ct/',dau)
            data = json.loads((self.root/'a.json').read_text())
            return len(data['trang']),len(data['chi_tiet']),'CÓ THỂ THIẾU' in text
        for nut in (lambda i: (f'<a href="/ds/page/{i}">{i}</a>',f'/ds/page/{i}'), lambda i: (f'<a href="/ds?cursor=c{i}">Trang sau →</a>',f'/ds?cursor=c{i}'),
                    lambda i: (f'<a href="/ds?n={i}">{i}</a>',f'/ds?n={i}'), lambda i: (f'<a href="/ds?tu={i}0">Xem thêm</a>',f'/ds?tu={i}0'),
                    lambda i: (f'<a rel="next" href="/ds/k{i}"><i></i></a>',f'/ds/k{i}'), lambda i: (f'<a href="/ds/k/{i}">Xem thêm</a>',f'/ds/k/{i}'),
                    lambda i: (f'<table><tfoot><tr><td><a href="/ds?page={i}">Trang sau</a></tr></tfoot></table>',f'/ds?page={i}')):
            self.assertEqual(tai(nut),(3,3,False),nut(2))
        # Kiểu không nhận ra được thì phải báo thiếu, không im lặng.
        self.assertEqual(tai(lambda i: (f'<a href="/ds/k{i}">Lật</a>',f'/ds/k{i}')),(1,1,True))

    def test_khong_phai_phan_trang(self):
        """Lịch, bộ lọc, các bước biểu mẫu cũng có số: không kéo về hàng trăm trang, nhưng có nêu để model tự xét."""
        for html,neu in ((''.join(f'<a href="/lich?day={i}">{i}</a>' for i in range(1,32)),0),('<a href="/lich?ngay=2026-12-26">Tiếp</a>',1),
                         (''.join(f'<a href="/lich?x={i}">{i}</a>' for i in range(1,40)),1),('<a href="/lich?step=2">2</a>',0)):
            p = dict(self.w.page(html),url=self.url+'/lich')
            out,ngo = self.w.trang_ke(p,set())
            self.assertEqual((out,bool(ngo)),([],bool(neu)),html[:60])

    def test_may_chu_khong_hieu_so_trang(self):
        """API trả mãi một trang dù hỏi trang khác: dừng ngay, không nhân bản bản ghi, và báo là còn thiếu."""
        self.w.lay_nhieu = lambda urls,n=12: [dict(url=u,ma=200,json=dict(items=[dict(id=1)],page=int(u[-1]) if 'page' in u else 1,hasMore=True)) for u in urls]
        text = self.w.tai_bo(str(self.root/'a.json'),'','/api/x')
        self.assertIn('không có bản ghi mới',text)
        self.assertEqual(len(json.loads((self.root/'a.json').read_text())['ban_ghi']),1)

    def test_gui_lai_can_loi_khai_moi(self):
        """Mỗi lần không rõ kết quả cần một lời khai mới. Đổi nội dung mà giữ ma cũng không né được."""
        real, fail = self.w.request, [1,1]
        def request(url,method='GET',body=None,*a,**k):
            if body and fail.pop():
                raise TimeoutError()
            return real(url,method,body,*a,**k)
        self.w.request = request
        job = dict(self.direct)
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'KHONG_RO')
        self.assertFalse(self.w.thu([dict(job,json=dict(v=5))])[0]['ok'])
        again = dict(job,gui_lai='xem danh sách, chưa có')
        self.assertEqual(self.w.gui([again])[0]['trang_thai'],'KHONG_RO')
        self.assertEqual(self.w.gui([again])[0]['trang_thai'],'TRUNG')
        self.assertFalse(self.http.posts)

    def test_qua_cau_noi_that(self):
        """Đi trọn đường thật của harness: ghi thư viện, kiểm, gửi, ghi kết luận, đọc sổ, mỗi bước là một tiến trình riêng."""
        class LocalBox:
            async def write(self, path, data):
                Path(path).parent.mkdir(parents=True,exist_ok=True)
                Path(path).write_text(data)
                return SimpleNamespace(ok=True,output='')

            async def run(self, command, timeout=60, inline=0):
                done = subprocess.run(command,shell=True,capture_output=True,text=True,timeout=timeout)
                return SimpleNamespace(ok=not done.returncode,output=done.stdout+done.stderr)

        async def flow():
            cau = await web.Web.start(LocalBox(),f'Ứng dụng ở {self.url}/ nhé')
            plan = self.root/'viec.json'
            plan.write_text(json.dumps([self.direct]))
            self.assertTrue((await cau.dry_run(str(plan)))[0]['ok'])
            sent = (await cau.send(str(plan)))[0]
            await cau.mark([dict(khoa=sent['khoa'],ngo='tủ ngưng')])
            again = (await cau.send(str(plan)))[0]
            return sent, again, await cau.ledger()
        with patch.object(box,'OUT_DIR',str(self.root/'cau')):
            sent, again, ledger = asyncio.run(flow())
        self.assertEqual((sent['trang_thai'],again['trang_thai'],again['ngo']),('DA_GUI','TRUNG','tủ ngưng'))
        self.assertEqual((len(ledger),ledger[0]['ngo'],len(self.http.posts)),(1,'tủ ngưng',1))

    def test_khong_dung_ten_chua_khai_bao(self):
        """Tên viết sai chỉ lộ ra khi chạy tới dòng đó, thường là giữa một đề thật."""
        def undefined(code, name):
            top = symtable.symtable(code,name,'exec')
            known = {x.get_name() for x in top.get_symbols() if x.is_assigned() or x.is_imported() or x.is_namespace()} | {'__file__'}
            tables, found = [top], []
            for table in tables:
                tables += table.get_children()
                known |= {x.get_name() for x in table.get_symbols() if x.is_declared_global() and x.is_assigned()}
            for table in tables:
                found += [f'{name}: {table.get_name()}: {x.get_name()}' for x in table.get_symbols()
                          if x.is_global() and x.is_referenced() and x.get_name() not in known and not hasattr(builtins,x.get_name())]
            return found
        src = Path(web.__file__).parent
        codes = {f.name:f.read_text() for f in src.glob('*.py')} | {'web._LIB':web._LIB,'docs._REMOTE':docs._REMOTE,'gather._GATHER':gather._GATHER,'screen._REMOTE':screen._REMOTE}
        self.assertEqual([x for name,code in codes.items() for x in undefined(code,name)],[])

    def test_loi_khai_chi_dung_mot_lan(self):
        """Lời khai đã dùng để gửi lại thành công thì chạy lại nguyên kế hoạch không được gửi nữa."""
        real, fail = self.w.request, [1]
        def request(url,method='GET',body=None,*a,**k):
            if body and fail:
                fail.pop()
                raise TimeoutError()
            return real(url,method,body,*a,**k)
        self.w.request = request
        again = dict(self.direct,gui_lai='xem rồi, chưa có')
        self.assertEqual([self.w.gui([j])[0]['trang_thai'] for j in (self.direct,again,again)],['KHONG_RO','DA_GUI','TRUNG'])
        self.assertEqual(len(self.http.posts),1)
        row = self.w.so()[0]
        self.w.ghi_ngo([dict(khoa=row['khoa'],ngo='tủ ngưng nhận')])  # kết luận của người đọc còn nguyên khi gặp lại việc này
        self.assertEqual(self.w.gui([again])[0]['ngo'],'tủ ngưng nhận')

    def test_doi_doi_tuong_giua_kiem_va_gui(self):
        """Trường ẩn tự điền cũng phải giữ nguyên từ lúc kiểm tới lúc gửi, trừ các mã chỉ dùng một lần."""
        form = lambda i,k: dict(self.w.page(f'<form method=post action="/c"><input type=hidden name=id value={i}><input type=hidden name=request_id value={k}><input type=hidden name=row_token value={i}><button>Chốt</button></form>'),url=self.url+'/',ma=200)
        gui = []
        now = [1,5]
        self.w.request = lambda url,method='GET',body=None,*a,**k: gui.append(body) or form(*now) if body else form(*now)
        job = dict(ma='a',trang='/',action='/c',truong={})
        self.assertTrue(self.w.thu([job])[0]['ok'])
        khoa = self.w.thu([job])[0]['khoa']
        now[:] = [2,6]
        self.assertIn('đối tượng khác',str(self.w.gui([job])[0]['loi']))
        self.assertNotEqual(self.w.thu([job])[0]['khoa'],khoa)
        now[:] = [2,7]
        self.assertEqual(self.w.gui([job])[0]['trang_thai'],'DA_GUI')
        self.assertEqual(len(gui),1)

    def test_hai_viec_gan_giong_nhau(self):
        """Khác tệp đính kèm, khác nút bấm hay khác mã dòng là hai việc khác nhau, không được coi là gửi trùng."""
        trang = lambda url: dict(self.w.page('<form method=post action="/gui"><input type=hidden name=id value=1><input type=hidden name=row_token value='
                f'{url[-1]*16}><input type=file name=f><button name=to value=kho>Gửi kho</button><button name=to value=kt>Gửi kế toán</button></form>'),url=url,ma=200)
        gui = []
        self.w.request = lambda url,method='GET',body=None,*a,**k: gui.append(body) or dict(self.w.page('<p>Đã nhận</p>'),url=url,ma=200) if body else trang(url)
        for k in 'ab':
            (self.root/k).write_text(k)
        job = lambda ma,trang='/1',tep='a',nut='Gửi kho': dict(ma=ma,trang=trang,action='/gui',truong={},nut=nut,tep=dict(f=str(self.root/tep)))
        ds = [job('1'),job('2',tep='b'),job('3',nut='Gửi kế toán'),job('4',trang='/2')]
        self.assertTrue(all(x['ok'] for x in self.w.thu(ds)))
        self.assertEqual([x['trang_thai'] for x in self.w.gui(ds)],['DA_GUI']*4)
        self.assertEqual([x['trang_thai'] for x in self.w.gui(ds)],['TRUNG']*4)
        self.assertEqual(len(gui),4)

    def test_khong_tu_bam_thao_tac_khac(self):
        """Lưu nháp xong được mời công bố: địa chỉ, tham số hay trường thêm vào khác nghĩa thì để người quyết xem."""
        for gui,action,them in (('/phieu?op=save','/phieu?op=publish',''),('/luu','/cong-bo/confirm','<input type=hidden name=ok value=1>'),
                                ('/luu','/luu','<input type=hidden name=publish value=1>'),('/luu','/luu','<input type=hidden name=step value=publish>'),
                                ('/luu','/luu','<input type=hidden name=csrf_token value=x><button name=op value=publish>Xác nhận công bố</button>'),
                                ('/luu','/luu','<input type=hidden name=confirm value=1><button name=action value=publish>Xác nhận công bố</button>')):
            p = dict(self.w.page(f'<p>Đã lưu nháp</p><form method=post action="{action}"><input type=hidden name=id value=1>{them}{"" if "<button" in them else "<button>Xác nhận công bố</button>"}</form>'),url=self.url+gui,ma=200)
            r = dict(url=self.url+gui,truong=dict(id='1'),an=[],ma='A')
            self.assertIsNone(self.w.xac_nhan(p,r),action)
            self.assertIn('Nút này gửi POST tới',self.w.dang_ngo(p,'Đã lưu nháp'))

    def test_bieu_mau_cua_doi_tuong_khac(self):
        """Trang đổi giữa lúc kiểm và lúc gửi: biểu mẫu còn lại là của đối tượng khác thì không gửi."""
        self.w.request = lambda url,*a,**k: dict(self.w.page('<form method=post action="/c"><input type=hidden name=id value=2><input type=hidden name=kho value=20><button>Chốt</button></form>'),url=self.url+'/',ma=200)
        self.assertIn('đối tượng khác',self.w.thu([dict(ma='a',trang='/',action='/c',truong=dict(id='1'))])[0]['loi'][0])
        self.w.request = lambda url,*a,**k: dict(self.w.page('<form method=post action="/luu"><input name=x><button formaction="/duyet">Duyệt</button></form>'),url=self.url+'/',ma=200)
        self.assertFalse(self.w.thu([dict(ma='a',trang='/',action='/luu',truong=dict(x='1'))])[0]['ok'])

    def test_bao_thieu(self):
        go = lambda *pages: self.w.thieu('/ds',list(pages))
        bang = lambda n,chu: dict(chu=chu,bang=[dict(dong=[{}]*n)])
        self.assertIn('4 trang',go(bang(5,'Trang 1/4')))
        self.assertIn('1200',go(bang(5,'Tổng số: 1.200 bản ghi')))
        for p in (bang(5,'Tổng số 5 phiếu, trang 1/1'),bang(5,'Tổng tiền 1.200.000'),bang(5,'Tổng 100 đơn vị'),dict(json=dict(items=[{}],summary=dict(total=1500000)))):
            self.assertEqual(go(p),'',p)
        for chu in ('Hiển thị 1–10 trên 30 bản ghi','Tổng số bản ghi: 30','Có 30 hồ sơ'):
            self.assertIn('có 30',go(bang(10,chu)),chu)
        self.assertIn('không đếm được',go(dict(chu='Tổng 9 đơn')))
        self.assertIn('9 bản ghi',go(dict(json=dict(items=[{}]*4,total=9))))
        self.assertEqual(go(dict(json=dict(items=[{}]*4,total=9)),dict(json=dict(items=[{}]*5,total=9))),'')

    def test_nhieu_dinh_kem(self):
        p = dict(url=self.url+'/',link=[[str(i),f'/f/{i}.pdf'] for i in range(70)])
        text = self.w.dinh_kem([p])
        self.assertNotRegex(text,r'(?m)^Tệp đính kèm \(\d+\): ')  # harness không tự tải một phần rồi im lặng
        self.assertEqual(len(json.loads(Path(text.split('danh sách đủ ở ')[1].split(',')[0]).read_text())),70)

    def test_chu_dai_khong_che_bang(self):
        p = self.w.page(''.join(f'<p>điều khoản {i}</p>' for i in range(3000))+'<table><tr><th>Mã</tr><tr><td>P1</tr></table>'
                        '<form method=post action="/gui"><input name=ly_do><button>Gửi</button></form>')
        text = self.w.xem(dict(p,url='/x'))
        for part in ('P1','ly_do','JSON'):
            self.assertIn(part,text)

    def test_ban_ghi(self):
        self.assertEqual(self.w.ban_ghi(dict(items=[dict(id=1),None],facets=[{},{},{}])),[dict(id=1)])
        self.assertEqual(self.w.ban_ghi(dict(data=dict(items=[dict(id=1)]))),[dict(id=1)])
        self.w.lay_nhieu = lambda urls,n=12: [dict(url=u,json=dict(u=u)) for u in urls]
        text = self.w.bo_json(str(self.root/'a.json'),'/d/{id}',[dict(url='/a',json=[dict(name='A',id=0),dict(name='B',id='A')]),dict(url='/b',chu='Đăng nhập')],[])
        self.assertIn('[2 đối tượng]',text)
        self.assertIn('1 trang lỗi',text)
        code = 'fetch("/api/x",{method:"POST"}); list("/api/y"); goi("/api/y", v)'
        self.assertEqual([self.w.viec_ghi(p,code) for p in ('/api/x','/api/y','/api/approve')],[True,False,True])

    def test_ten_tep(self):
        self.assertEqual([self.w.ten_tep(u) for u in ('/dinh-kem?ten=thu%20moi.pdf','/a/b.XLSX','/erp?m=thu')],['thu moi.pdf','b.XLSX',''])

    def test_preview(self):
        p = self.w.page('<del>A</del><s>B</s><span style="text-decoration:line-through">C</span>')
        p.update(url='/',link=[['X',f'/orders/{i}'] for i in range(100)])
        self.assertIn('~~A~~ ~~B~~ ~~C~~',p['chu'])
        self.assertIn('/orders/<...> ×100',self.w.xem(p))
        self.assertIn('bỏ',self.w.xem(p,30))
        self.assertLessEqual(len(self.w.xem(p,30)),30)

    def test_harness(self):
        class Env:
            async def exec(_,command,**kw):
                return subprocess.run(['bash','-c',command],capture_output=True,text=True,timeout=8)
        class LocalBox(box.Box):
            async def run(local,command,timeout,inline=box.MAX_INLINE):
                if self.servers and command.startswith('python3 '+str(self.root)):
                    argv = shlex.split(command)[1:]
                    with patch.object(sys,'argv',argv), redirect_stdout(io.StringIO()) as out:
                        try:
                            runpy.run_path(argv[0],run_name='__main__')
                        except SystemExit as exc:
                            return box.Result(exc.code,out.getvalue())
                        return box.Result(0,out.getvalue())
                return await super().run(command,timeout,inline)

        self.assertEqual(web.find_targets('http://a/v1/screenshot http://a/x (https://b/x). phiên /app/.abc.'),
                         (['https://b/x'],'/app/.abc',{}))
        async def run():
            b = LocalBox(Env())
            w = await web.Web.start(b,self.url)
            self.assertIn('Đơn',(await w.probe()).text)
            self.assertEqual([u for u,_ in self.http.visits],['/','/list'])
            result = await w.view(['/json','/'])
            self.assertTrue(result.ok,result.text)
            self.assertEqual(len(json.loads(Path(result.saved).read_text())),2)
            self.assertNotIn('đính kèm',result.text)  # không có tệp nào thì không nhắc
            self.assertTrue((await b.run("python3 -B -c 'import web'",5)).ok)
            path = self.root/'jobs.json'
            path.write_text(json.dumps([self.direct]))
            self.assertTrue((await w.dry_run(path))[0]['ok'])
            sent = await w.send(path)
            self.assertEqual(sent[0]['trang_thai'],'DA_GUI')
            self.assertEqual(await w.ledger(),sent)
        with patch.object(box,'OUT_DIR',str(self.root)):
            asyncio.run(run())
