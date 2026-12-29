"""Cầu nối với thư viện web độc lập trong máy của đề."""
import json
import re
import shlex
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import box as boxes

_LIB = r'''
import fcntl
import hashlib
import html.parser
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import socket
import sys
import time
import unicodedata
import uuid
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit, urlencode, unquote, urldefrag

LIB = Path(__file__).resolve().parent
WEB = LIB.parent / "web"
SO = LIB.parent / "so_gui.jsonl"
KIEM = LIB.parent / "kiem_gui.json"
TIMEOUT = 10
BAT_DAU, HAN = time.monotonic(), {'do':40,'xem':45,'tai':45,'bo':100}  # giây dành cho mỗi lệnh đọc, harness cắt muộn hơn một chút


def con_gio(ty_le=1):
    """Lệnh đọc đang chạy còn giờ không. Gọi từ chương trình của model thì không có hạn."""
    return time.monotonic()-BAT_DAU < ty_le*HAN.get(sys.argv[1] if __name__=='__main__' and len(sys.argv)>1 else '',1e9)


def config():
    return json.loads((LIB / "web.json").read_text("utf8"))


def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


# Cây từ tham_khao/boc_html.py
VOID={'input','br','img','hr','meta','link','area','base','col','embed','source','track','wbr'}
class Node:
    __slots__=('t','a','c','p')
    def __init__(s,t,a,p): s.t,s.a,s.p,s.c=t,{k:v or '' for k,v in a},p,[]
class Tree(html.parser.HTMLParser):
    def __init__(s): super().__init__(convert_charrefs=True); s.r=s.n=Node('root',(),None)
    def handle_starttag(s,t,a):
        if t in('td','th','tr','option','optgroup','li','p'):           # thẻ đóng bị bỏ sót
            q=s.n; stop={'td':('tr','table'),'th':('tr','table'),'tr':('table',),'option':('select','optgroup'),'optgroup':('select',),'li':('ul','ol'),'p':('body','td','div','form')}[t]
            same={'td':('td','th'),'th':('td','th')}.get(t,(t,))
            while q.p and q.t not in stop:
                if q.t in same: s.n=q.p; break
                q=q.p
        n=Node(t,a,s.n); s.n.c.append(n)
        if t not in VOID: s.n=n
    def handle_startendtag(s,t,a): s.n.c.append(Node(t,a,s.n))
    def handle_endtag(s,t):
        q=s.n
        while q.p and q.t!=t: q=q.p
        if q.p: s.n=q.p
    def handle_data(s,d): s.n.c.append(d)
BLOCK={'p','div','tr','table','form','h1','h2','h3','h4','li','br','section','article','pre','blockquote','dt','dd','ul','ol','header','footer','main','label'}
SKIP={'script','style','head','noscript','template'}
AN=re.compile(r'display\s*:\s*none|hidden$',re.I)  # skip có 'hidden' thì bỏ cả phần trang đang ẩn
def text(n,skip=()):
    if isinstance(n,str): return n
    if n.t in SKIP or n.t in skip or 'hidden' in skip and AN.search(n.a.get('style','')+('hidden' if 'hidden' in n.a else '')): return ''
    if n.t=='img': return n.a.get('alt','')
    s, truoc = '', None
    for c in n.c:
        x = text(c,skip)
        # Hai thẻ đứng sát nhau (nhãn rồi giá trị) thì trình duyệt tách bằng CSS, không được dính thành một từ.
        if x and s and not isinstance(c,str) and truoc is not None and not isinstance(truoc,str) and not s[-1].isspace() and not x[0].isspace(): s += ' '
        if x: s, truoc = s+x, c
    if n.t in ('del','s','strike') or 'line-through' in n.a.get('style','').lower(): s='~~'+s.strip()+'~~' if s.strip() else ''
    return '\n'+s+'\n' if n.t in BLOCK else s
clean=lambda s:re.sub(r'\s*\n\s*','\n',re.sub(r'[ \t\xa0]+',' ',s)).strip()
def walk(n):
    yield n
    for c in n.c:
        if not isinstance(c,str): yield from walk(c)


def up(n):
    while n.p:
        n = n.p
        yield n


def owner(n, tag):
    return next((p for p in up(n) if p.t == tag), None)


def dich(n):
    """Địa chỉ mà bấm vào phần tử này sẽ mở: liên kết, hoặc dòng bảng mở trang bằng JavaScript."""
    to = n.a.get('href') if n.t in ('a','area') else n.a.get('data-href') or n.a.get('data-url') if n.t!='button' else None
    if not to or to.startswith('#') or to.lower().startswith('javascript:'):
        m = re.search(r'location(?:\.href)?\s*=\s*["\x27]([^"\x27]+)|(?:location\.(?:assign|replace)|window\.open)\(\s*["\x27]([^"\x27]+)',n.a.get('onclick',''))
        to = (m[1] or m[2]) if m else to
    return to if to and not to.lower().startswith(('javascript:','mailto:','tel:')) else None


def muc_chon(n):
    options = [x for x in walk(n) if x.t=='option']
    enabled = [x for x in options if 'disabled' not in x.a and not any(p.t=='optgroup' and 'disabled' in p.a for p in up(x))]
    selected = [x for x in options if 'selected' in x.a]
    size = re.match(r'\s*\+?([0-9]+)',n.a.get('size',''))
    if not selected and 'multiple' not in n.a and (not size or size[1].lstrip('0') in ('','1')):
        selected = enabled[:1]
    return enabled, selected


def o_dang_hien(n):
    """Chữ đang hiện của một ô nhập."""
    if n.t=='select':
        return ', '.join(clean(text(x)) for x in muc_chon(n)[1])
    return clean(text(n)) if n.t=='textarea' else n.a.get('value','')


KHONG_HIEN = ('hidden','submit','button','reset','image','password','file')


def cell(c):
    """Chữ của ô bảng, kể cả giá trị đang nằm trong ô nhập. Ô chỉ có biểu tượng thì lấy lời chú hoặc tên lớp của nó."""
    parts = [clean(text(c, ('table','select','textarea')))]
    for n in walk(c):
        if n.t not in ('input','select','textarea') or next((p for p in up(n) if p.t in ('td','th')),None) is not c:
            continue
        kind = n.a.get('type','text').lower() if n.t=='input' else n.t
        if kind in KHONG_HIEN:
            continue
        parts.append(('[x]' if 'checked' in n.a else '[ ]') if kind in ('checkbox','radio') else o_dang_hien(n))
    if not any(parts):
        icon = [n for n in walk(c) if n is not c]
        parts = [next((x for n in icon for x in (n.a.get('title'),n.a.get('aria-label')) if x),'') or
                 next((f"[{n.a['class']}]" for n in icon if n.a.get('class') and (n.t in ('i','svg') or re.search(r'icon|(?:^|\s)(?:fa|bi)-|glyph|check|tick|cross|times|dot|led|status',n.a['class'],re.I))),'')]
    return ' '.join(p for p in parts if p)


def dat_ten(cols):
    """Đặt tên cho cột trống hay trùng tên."""
    used, out = {'_link','_lech_cot','_lop','_data'}, []
    for i, name in enumerate(cols):
        base = name or f'cot_{i+1}'
        name, j = base, 1
        while name in used:
            j += 1
            name = f'{base}_{j}'
        used.add(name)
        out.append(name)
    return out


DONG_TONG = re.compile(r'(?:tổng|cộng|total|grand total|sum)(?:\s+(?:cộng|số|tiền|trang|này|toàn bộ|các|giá trị|lượng))*\s*:?',re.I)
DONG_MOI = re.compile(r'\W*(?:(?:thêm|tạo|nhập|add|new)\s*)?(?:(?:dòng|hàng|mục|bản ghi|row|line|item|record)\s*)?(?:mới|new)?\W*',re.I)


def dong_them_moi(row, cells, values):
    """Dòng ô nhập trống mà phần mềm chừa sẵn để thêm bản ghi: không có chữ nào, hoặc chỉ có một lời như 'dòng mới'."""
    o = [n for n in walk(row) if n.t in ('input','textarea') and n.a.get('type','').lower() not in (*KHONG_HIEN,'checkbox','radio')]
    chu = {x for c in cells for x in [clean(text(c,('table','select','textarea')))] if x}
    return bool(o) and not any(map(o_dang_hien,o)) and (not any(values) if not chu else len(chu)==1 and bool(DONG_MOI.fullmatch(*chu)))


def table(rows):
    """Bảng thành các bản ghi. Ô gộp được điền lại ở mọi dòng, mọi cột nó phủ. Tiêu đề nhiều tầng ghép thành 'cha - con'.
    Dòng tfoot và dòng tổng ở cuối bảng để riêng ở `cuoi`, dòng ô nhập trống để thêm mới thì bỏ: tên các ô đó đã có ở biểu mẫu."""
    so = lambda x: min(1000,max(1,int(x))) if re.fullmatch(r'\d{1,4}',x or '') else 1
    luoi, treo = [], {}  # treo: cột -> [số dòng còn bị phủ, chữ]
    for row in rows:
        cells = [c for c in walk(row) if c.t in ('td','th') and owner(c,'tr') is row]
        values, moi = [], {}
        for c in [*cells,None]:
            while len(values) in treo:  # ô ở dòng trên phủ xuống cột này
                con = treo[len(values)]
                con[0] -= 1
                if not con[0]:
                    del treo[len(values)]
                values.append(con[1])
            if c is not None:
                chu, cao = cell(c), so(c.a.get('rowspan'))
                for _ in range(so(c.a.get('colspan'))):
                    if cao>1:
                        moi[len(values)] = [cao-1,chu]
                    values.append(chu)
        treo.update(moi)
        if cells or values:
            luoi.append((row,cells,values))
    dau = 0
    while dau<len(luoi) and luoi[dau][1] and (owner(luoi[dau][0],'thead') or all(c.t=='th' for c in luoi[dau][1])):
        dau += 1
    if dau==len(luoi)>1:  # cả bảng toàn th: chỉ dòng đầu là tiêu đề
        dau = 1
    tang = [v for _,cells,v in luoi[:dau] if dau==1 or len(cells)>1] or [v for _,_,v in luoi[:dau]]
    ten = [' - '.join(dict.fromkeys(filter(None,(v[i] if i<len(v) else '' for v in tang)))) for i in range(max(map(len,tang),default=0))]
    cols = dat_ten(ten or ['']*max((len(v) for _,_,v in luoi),default=0))
    lop = [row.a.get('class','') for row,_,_ in luoi[dau:]]
    lop_nghia = {x for x in lop if x and not re.search(r'\d',x) and not re.fullmatch(r'(?:odd|even|row|alt|chan|le|table-row|clickable|hover)',x.strip(),re.I)}
    records, cuoi = [], []
    for row,cells,values in luoi[dau:]:
        d = dict(zip(cols,values))
        links = list(dict.fromkeys(x for n in walk(row) if n is row or owner(n,'tr') is row for x in [dich(n)] if x))
        if not links and dong_them_moi(row,cells,values):
            continue
        if len(values)!=len(cols):
            d['_lech_cot'] = values
        if links:
            d['_link'] = links[0] if len(links)==1 else links
        if row.a.get('class','') in lop_nghia and 1<len(set(lop))<=8:  # màu hay kiểu riêng của vài dòng có thể mang nghĩa
            d['_lop'] = row.a['class']
        if data := {k[5:]:v for k,v in row.a.items() if k.startswith('data-') and v and len(v)<=80 and not re.match(r'data-(?:bs-|toggle|target|href|url|role|index)',k)}:
            d['_data'] = data
        (cuoi if owner(row,'tfoot') else records).append(d)
    while len(records)>1 and '_link' not in records[-1] and DONG_TONG.fullmatch(next(filter(None,(records[-1].get(c) for c in cols)),'')):
        cuoi.insert(0,records.pop())
    out = dict(cot=cols, dong=records)
    if cuoi:
        out['cuoi'] = cuoi
    return out


def field(c, labels):
    a = c.a
    ty = a.get('type','text' if c.t=='input' else 'submit').lower() if c.t in ('input','button') else c.t
    label = labels.get(a.get('id')) or a.get('aria-label')
    wrapper = owner(c,'label')
    if not label and wrapper:
        label = clean(text(wrapper, ('select','textarea')))
    if not label:
        siblings = c.p.c
        i = siblings.index(c)
        j = i+1 if ty in ('radio','checkbox') else i-1
        if 0 <= j < len(siblings) and isinstance(siblings[j],str):
            label = clean(siblings[j])
    value = a.get('value','on' if ty in ('radio','checkbox') else '')
    d = dict(ten=a.get('name'), loai=ty, nhan=label or a.get('placeholder'), gia_tri=value)
    for k in ('required','readonly','disabled','checked','multiple','maxlength','formaction'):
        if k in a and (a[k] or k!='formaction'):  # formaction rỗng thì gửi theo action của biểu mẫu
            d[k] = a[k] or True
    if c.t == 'button':
        d['chu'] = clean(text(c))
    if c.t == 'textarea':
        d['gia_tri'] = text(c)
    if c.t == 'select':
        choices, selected = [], []
        enabled, shown = muc_chon(c)
        chosen = set(shown)
        for x in enabled:
            title = clean(text(x))
            v = x.a.get('value', title)
            choices.append([v, x.a.get('label',title)])
            if x in chosen:
                selected.append(v)
        # "-- Chọn kho --" bị khóa mà đang được chọn: trình duyệt không gửi gì, không được tự lấy lựa chọn đầu tiên.
        d['chon'] = choices
        d['gia_tri'] = selected if 'multiple' in a else selected[-1] if selected else None
    return d


def gom(cap):
    """Các cặp (nhãn, giá trị) thành dict. Nhãn lặp lại thì giá trị là danh sách."""
    out = {}
    for k,v in cap:
        out[k] = v if k not in out else [*(out[k] if isinstance(out[k],list) else [out[k]]),v]
    return out


def json_nhung(nodes):
    """Dữ liệu JSON đặt sẵn trong trang: thẻ application/json, hoặc biến gán trong mã nội tuyến."""
    out, ma = {}, []
    for n in nodes:
        if n.t!='script' or n.a.get('src'):
            continue
        s, loai = ''.join(x for x in n.c if isinstance(x,str)).strip(), n.a.get('type','').lower()
        if 'json' in loai:
            try:
                out[n.a.get('id') or f'script_{len(out)+1}'] = json.loads(s)
            except ValueError:
                ma.append(s)
        elif s and loai in ('','text/javascript','application/javascript','module'):
            ma.append(s)
            for m in re.finditer(r'(?:^|[;\s{])(?:(?:var|let|const)\s+|window\.)?([\w$.]{2,40})\s*=\s*(?=[\[{])',s):
                try:
                    data, _ = json.JSONDecoder().raw_decode(s,m.end())
                except ValueError:
                    continue
                if data and len(dump(data))>20:
                    out[m[1].split('.')[-1]] = data
    return out, '\n'.join(ma)


def ngung(n, form):
    """Nhóm chứa ô này mà trình duyệt không gửi: fieldset bị khóa (trừ ô trong legend đầu tiên), hoặc template của dòng chưa thêm."""
    con = n
    for p in up(n):
        if p.t=='template' and p not in up(form):
            return p
        if p.t=='fieldset' and 'disabled' in p.a and con is not next((x for x in p.c if not isinstance(x,str) and x.t=='legend'),None):
            return p
        con = p


BIEU_TUONG = re.compile(r'logo|icon|avatar|sprite|favicon|banner|spinner|loading|placeholder|\.svg|\.ico|^data:',re.I)


def page(h, visible=False, url=''):
    tree = Tree()
    tree.feed(h)
    tree.close()
    nodes = list(walk(tree.r))
    if goc := next((n.a['href'] for n in nodes if n.t=='base' and n.a.get('href')),''):
        goc = urljoin(url,goc)
        for n in nodes:
            for k in ('href','src','action','formaction','data-href','data-url'):
                if n.a.get(k) and n.t!='base' and not n.a[k].startswith('#'):
                    n.a[k] = urljoin(goc,n.a[k])
    if gach := set(re.findall(r'\.([\w-]+)[^{},]*\{[^}]*line-through',' '.join(x for n in nodes if n.t=='style' for x in n.c if isinstance(x,str)))):
        for n in nodes:
            if gach&set(n.a.get('class','').split()):
                n.a['style'] = n.a.get('style','')+';text-decoration:line-through'
    labels = {n.a['for']:clean(text(n)) for n in nodes if n.t=='label' and n.a.get('for')}
    forms = {n:dict(method=n.a.get('method','get').lower(), action=n.a.get('action',''),
                    enctype=n.a.get('enctype'), truong=[], nut=[]) for n in nodes if n.t=='form'}
    ids = {f.a['id']:f for f in forms if f.a.get('id')}
    rows = {n:[] for n in nodes if n.t=='table'}
    counts = dict.fromkeys(('tr','input','select','textarea'),0)
    menu, links, tiep, o_nhap, o_ngoai, anh, khung, cap = [], [], [], [], [], [], [], []
    khoa = {}
    for n in nodes:
        if n.t in ('a','link') and n.a.get('href') and 'next' in n.a.get('rel','').lower().split():
            tiep.append(n.a['href'])
        if n.t == 'tr' and owner(n,'table') in rows:
            rows[owner(n,'table')].append(n)
            counts['tr'] += 1
        if n.t in ('input','select','textarea','button'):
            f = ids.get(n.a['form']) if 'form' in n.a else owner(n,'form')
            d = field(n, labels)
            button = n.t=='button' or d['loai'] in ('submit','reset','image','button')
            if n.t in counts:
                counts[n.t] += 1
            if f in forms:
                if not button and (nhom := ngung(n,f)):
                    d['nhom_khoa'] = khoa.setdefault(nhom,len(khoa)+1)
                forms[f]['nut' if button else 'truong'].append(d)
            if not button and d['loai'] not in KHONG_HIEN and not next((p for p in up(n) if p.t in ('td','th')),None):
                ten = d['nhan'] or d['ten'] or 'ô nhập'
                x = None if d['loai']=='radio' and not d.get('checked') else (d['ten'] or ten,d['nhan'] or d['gia_tri']) if d['loai']=='radio' else (
                    ten,'[x]' if d.get('checked') else '[ ]') if d['loai']=='checkbox' else (ten,o_dang_hien(n))
                if x and (d['nhan'] or d['ten'] or x[1]):
                    (o_nhap if f in forms else o_ngoai).append(x)
        if n.t in ('iframe','frame') and n.a.get('src') and not n.a['src'].startswith(('about:','javascript:','data:')):
            khung.append(n.a['src'])
        if n.t=='img' and n.a.get('src') and not BIEU_TUONG.search(n.a['src']+' '+n.a.get('class','')) and not any(re.fullmatch(r'[1-5]?\d(?:px)?',n.a.get(k,'')) for k in ('width','height')):
            anh.append([n.a.get('alt',''),n.a['src']])
        if n.t=='dt':
            anh_em = [x for x in n.p.c if not isinstance(x,str)]
            sau = next((x for x in anh_em[anh_em.index(n)+1:] if x.t in ('dt','dd')),None)
            if sau is not None and sau.t=='dd':
                cap.append((clean(text(n)).rstrip(' :'),clean(text(sau))))
        if to := dich(n):
            nav = any(p.t=='nav' or p.a.get('role')=='navigation' or
                      re.search(r'\b(menu|navbar)\b',p.a.get('class','')) for p in up(n))
            nhan = clean(text(n)) or n.a.get('aria-label') or n.a.get('title') or next((x for m in walk(n) for x in (m.a.get('aria-label'),m.a.get('title')) if x),'')
            (menu if nav else links).append([nhan if n.t in ('a','area','button') else nhan[:80].replace('\n',' '),to])
    result = dict(tieu_de=next((clean(text(n)) for n in nodes if n.t=='title'),''),
                  chu=clean(text(tree.r, ('table','nav','title','select','textarea','button'))),
                  bang=[table(rs) for rs in rows.values()], form=list(forms.values()), link=links, menu=menu)
    if visible:
        bo = ('title','select','textarea','button')
        result['chu'] = clean(text(tree.r, bo))
        result['an'] = sorted({*result['chu'].splitlines()}-{*clean(text(tree.r, (*bo,'hidden'))).splitlines()})  # câu có trong mã trang nhưng chưa hiện
    nhung, ma = json_nhung(nodes)
    for k,v in (('tiep',tiep),('o_nhap',gom(o_nhap+o_ngoai)),('o_ngoai',gom(o_ngoai)),('anh',anh),('khung',khung),('cap',gom(cap)),('json_nhung',nhung),('ma',ma)):
        if v:
            result[k if k!='ma' else 'ma_nhung'] = v
    warnings, tho = [], re.sub(r'(?is)<(script|template|noscript)\b.*?</\1\s*>|<!--.*?-->','',h)
    for tag, got in counts.items():
        total = len(re.findall(r'<'+tag+r'(?=[\s/>])',tho,re.I))
        if got < total:
            warnings.append(f'{tag}: bóc được {got}/{total}')
    if warnings:
        result['canh_bao'] = warnings
    return result


def origin(url):
    p = urlsplit(url)
    if p.scheme not in ('http','https') or not p.hostname or p.username is not None:
        raise ValueError('URL không hợp lệ')
    return p.scheme, p.hostname, p.port or (443 if p.scheme=='https' else 80)


def absolute(url):
    return urldefrag(urljoin(config()['goc'][0].rstrip('/')+'/',url)).url


def tep_phien():
    """(cookie, header) đọc từ tệp phiên của đề. Tệp có thể là cookie jar, 'tên=giá trị', JSON, dòng header, hay chỉ một mã."""
    c = config()
    dau = dict(c.get('header') or {})
    if not c.get('phien') or not Path(c['phien']).exists():
        return {}, dau
    raw, cookie = Path(c['phien']).read_text('utf8').strip(), {}
    try:
        data = json.loads(raw)
        data = data.get('cookies',data) if isinstance(data,dict) else data
        cap = [(x.get('name'),x.get('value')) for x in data if isinstance(x,dict)] if isinstance(data,list) else list(data.items()) if isinstance(data,dict) else []
        cookie = {str(k):str(v) for k,v in cap if k and isinstance(v,(str,int))}
    except ValueError:
        pass
    for line in [] if cookie else raw.splitlines():
        line = line.removeprefix('#HttpOnly_').strip()
        parts = line.split('\t')
        if not line or line.startswith('#'):
            continue
        if len(parts)==7:
            cookie[parts[5]] = parts[6]
        elif m := re.fullmatch(r'(Authorization|X-[\w-]+)\s*:\s*(.+)',line,re.I):
            dau[m[1]] = m[2]
        elif re.match(r'(?:Bearer|Basic)\s+\S',line,re.I):
            dau['Authorization'] = line
        elif (ten := c.get('kieu')) and '=' not in line.rstrip('='):
            dau[ten] = 'Bearer '+line if ten=='Authorization' else line
        else:
            line = re.sub(r'^Cookie:\s*','',line,flags=re.I)
            for x in (line if '=' in line.rstrip('=') else 'session='+line).split(';'):
                k,_,v = x.strip().partition('=')
                cookie[k] = v
    return cookie, dau


def hop_cookie(doi=None):
    """Cookie máy chủ đặt lúc chạy, theo từng gốc. doi(hộp) sửa hộp trong lúc giữ khóa."""
    path = WEB/'cookies.json'
    if doi is None:
        return json.loads(path.read_text('utf8') or '{}') if path.exists() else {}
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+',encoding='utf8') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        f.seek(0)
        hop = json.loads(f.read() or '{}')
        cu = dump(hop)
        doi(hop)
        if dump(hop)!=cu:
            f.seek(0)
            f.truncate()
            f.write(dump(hop))
            f.flush()


def ten_goc(url):
    return '%s://%s:%s'%origin(url)


def phien_dang_nhap(url):
    """Các header phiên đăng nhập gửi tới gốc của url. Cookie máy chủ vừa đặt đè cookie cùng tên trong tệp phiên."""
    cookie, dau = tep_phien()
    cookie |= hop_cookie().get(ten_goc(url),{})
    cookie = '; '.join(f'{k}={v}' for k,v in cookie.items() if v is not None)
    return dau|({'Cookie':cookie} if cookie else {})


def nho_cookie(url, headers):
    moi = {}
    for line in headers.get_all('Set-Cookie') or []:
        k,_,v = line.split(';',1)[0].partition('=')
        het = re.search(r';\s*max-age\s*=\s*(-?\d+)',line,re.I)
        moi[k.strip()] = None if het and int(het[1])<=0 or not v.strip() or re.search(r';\s*expires\s*=[^;]*\b19[67]\d\b',line,re.I) else v.strip()
    if moi:
        hop_cookie(lambda hop: hop.setdefault(ten_goc(url),{}).update(moi))


def hide(s):
    """Che mã phiên khỏi phần model thấy. Giá trị ngắn như lang=vi thì không che, che thì hỏng số liệu và đường dẫn."""
    try:
        cookie, dau = tep_phien()
    except (OSError,ValueError):
        return 'Không đọc được tệp phiên'
    cap = [*cookie.items(),*(x for hop in hop_cookie().values() for x in hop.items()),*(('token',v.split()[-1]) for v in dau.values() if v.split())]
    for k,v in sorted(cap,key=lambda x:-len(x[1] or '')):
        if v and not re.search(r'user|name|mail|lang|locale|theme|role',k,re.I) and (len(v)>=8 or len(v)>=4 and re.search(r'sess|sid|token|auth|jwt|csrf|key|secret|phien',k,re.I)):
            s = s.replace(v,'[ẩn]')
    return s


class LoiWeb(Exception):
    def __init__(self, ma, url, message):
        self.ma, self.url = ma, url
        super().__init__(f'HTTP {ma}: {message[:300]}')


def save(folder, name, data, numbered=False):
    folder.mkdir(parents=True,exist_ok=True)
    name = Path(name.replace('\\','/')).name
    if name in ('','..','.'):
        name = 'tep'
    path = folder / name
    i = 0
    while True:
        if i or numbered:
            path = folder / f'{Path(name).stem}_{i+int(numbered)}{Path(name).suffix}'
        try:
            with path.open('xb') as f:
                f.write(data)
            return str(path)
        except FileExistsError:
            i += 1


def giai_ma(data, khai=''):
    """Chữ trong một dãy byte. Máy chủ cũ hay khai latin-1 cho thân UTF-8, nên đọc trọn được bằng UTF-8 thì tin UTF-8."""
    if data[:2] in (b'\xff\xfe',b'\xfe\xff') or khai.lower().startswith('utf-16'):
        return data.decode('utf-16','replace')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        s = data.decode('utf-8-sig','replace')
    if s.count('\ufffd')*10 <= sum(ord(c)>127 for c in s):  # chỉ lẫn vài byte hỏng
        return s
    for bang_ma in (khai if not re.match(r'utf-?8$',khai,re.I) else 'cp1258','cp1258','cp1252'):
        try:
            return unicodedata.normalize('NFC',data.decode(bang_ma))  # cp1258 tách dấu thanh thành ký tự riêng
        except (UnicodeDecodeError,LookupError):
            pass
    return s


def decode(url, ma, headers, data, visible):
    kind, kem = headers.get_content_type(), headers.get('Content-Disposition') or ''
    if (headers.get('Content-Encoding') or '').lower() in ('gzip','x-gzip','deflate'):
        try:
            data = zlib.decompress(data,47)
        except zlib.error:
            data = zlib.decompress(data,-15)
    result = dict(url=url, ma=ma)
    meta = re.search(br'<meta[^>]+charset\s*=\s*["\x27]?([\w.-]+)',data[:4096],re.I) if not headers.get_content_charset() else None
    doc = lambda: giai_ma(data,headers.get_content_charset() or (meta[1].decode() if meta else ''))
    if ma >= 400:
        tree = Tree()
        tree.feed(doc())
        raise LoiWeb(ma,url,hide(clean(text(tree.r))))
    la_json, dinh = kind=='application/json' or kind.endswith('+json'), kem.lower().startswith('attachment')
    if not data.strip() and not dinh:
        return dict(result,chu='')
    if not dinh and (la_json or kind in ('text/plain','text/html','application/octet-stream') and data.lstrip()[:1] in (b'{',b'[')):
        try:
            return dict(result,json=json.loads(doc()))
        except ValueError:  # khai JSON mà thân là chữ, hoặc chữ thường mở đầu bằng ngoặc
            if la_json:
                return dict(result,chu=doc())
    if not dinh and kind in ('text/html','application/xhtml+xml'):
        return dict(result, **page(doc(),visible,url), tep_html=save(WEB,uuid.uuid4().hex+'.html',data))
    name = headers.get_filename() or ten_tep(url) or unquote(urlsplit(url).path.rstrip('/').split('/')[-1]) or 'tep'
    if not re.search(r'\.\w{2,5}$',name):
        name += DUOI.get(kind) or mimetypes.guess_extension(kind) or ''
    result['tep'] = save(WEB/'tep', name, data)
    if kind=='text/plain' and not dinh:
        result['chu'] = doc()[:20000]
    return result


DUOI = {'text/csv':'.csv','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet':'.xlsx','application/vnd.ms-excel':'.xls',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document':'.docx','image/jpeg':'.jpg','image/webp':'.webp','message/rfc822':'.eml'}


def request(url, method='GET', body=None, kind=None, probe=False, visible=False, dau=None):
    allowed = {origin(u) for u in config()['goc']}
    thu_lai = 0
    for _ in range(14):
        scheme, host, port = origin(url)
        headers = {'Content-Type':kind} if kind else {}
        if method!='GET':
            headers |= {'Origin':f'{scheme}://{urlsplit(url).netloc}'}|(dau or {})
        if (scheme,host,port) in allowed:
            headers = phien_dang_nhap(url)|headers
        p = urlsplit(url)
        path = quote(re.sub(r'%(?![0-9A-Fa-f]{2})','%25',(p.path or '/') + ('?'+p.query if p.query else '')), safe="/?%&=+;:@,$!~*'()-._[]")
        cls = http.client.HTTPSConnection if scheme=='https' else http.client.HTTPConnection
        conn = cls(host,port,timeout=TIMEOUT)
        try:
            conn.request(method,path,body,headers)
            with conn.getresponse() as response:
                ma = response.status
                if (scheme,host,port) in allowed:
                    nho_cookie(url,response.headers)
                if ma in (301,302,303,307,308) and response.getheader('Location'):
                    dest = urldefrag(urljoin(url,response.getheader('Location'))).url
                    if origin(dest) not in allowed|{origin(url)} or (probe and unsafe(dest)):
                        raise ValueError(f'Từ chối chuyển hướng tới {dest[:200]}')
                    if ma not in (307,308):  # hai mã này giữ nguyên lệnh gửi, các mã khác thì mở trang kết quả
                        method, body, kind = 'GET', None, None
                    url = dest
                    continue
                if method=='GET' and ma in (429,502,503,504) and thu_lai<3:
                    thu_lai += 1
                    cho = response.getheader('Retry-After') or ''
                    time.sleep(min(5,float(cho)) if re.fullmatch(r'\d+(?:\.\d+)?',cho) else .5*thu_lai)
                    continue
                return decode(url,ma,response.headers,response.read(),visible)
        except (ConnectionError,http.client.RemoteDisconnected,http.client.BadStatusLine):
            # Máy chủ nhỏ hay rớt kết nối khi bị hỏi dồn. Chỉ lệnh đọc mới được hỏi lại.
            if method!='GET' or thu_lai>=3:
                raise
            thu_lai += 1
            time.sleep(.3*thu_lai)
        finally:
            conn.close()
    raise ValueError('Quá nhiều chuyển hướng')


def mo(url, probe=False):
    """Mở một trang kèm nội dung các khung nhúng cùng gốc, vì người dùng thấy chúng trong cùng một màn hình."""
    p = request(url,probe=probe)
    for src in p.get('khung',[])[:4]:
        src = urldefrag(urljoin(p['url'],src)).url
        try:
            if origin(src)!=origin(p['url']) or unsafe(src):
                continue
            q = request(src,probe=probe)
        except Exception as exc:
            p.setdefault('canh_bao',[]).append(f'khung {src}: {exc}')
            continue
        ghi_form(q)
        p['bang'] += q.get('bang',[])
        p['chu'] = '\n'.join(filter(None,(p['chu'],q.get('chu') or dump(q.get('json','')).strip('"'))))
        for k in ('link','menu','anh'):
            if q.get(k):
                p[k] = p.get(k,[])+[[n,urljoin(src,h)] for n,h in q[k]]
        if q.get('tep'):
            p['link'].append(['tệp trong khung',src])
    ghi_form(p)
    return p


def lay(url, **tham_so):
    url = absolute(url)
    if tham_so:
        url += ('&' if '?' in url else '?') + urlencode(tham_so,doseq=True)
    p = mo(url)
    if p.get('chu') or p.get('cap'):
        p['thong_tin'] = thong_tin(p.get('chu',''))|p.pop('cap',{})
    return p


def thong_tin(chu):
    """Các cặp 'Nhãn: giá trị' trong phần chữ, kể cả nhiều cặp trên một dòng ngăn bởi dấu · hoặc |."""
    cap = (re.match(r'\s*([^:]{1,40}?)\s*:\s+(\S.*)',s) for s in re.split(r'\n|\s+[·|]\s+(?=[^:·|\n]{1,40}:\s)',chu))
    return gom((m[1],m[2].strip()) for m in cap if m)


TEP = re.compile(r'[^/\\]+\.(pdf|png|jpe?g|gif|bmp|webp|tiff?|xls[xm]?|ods|docx?|odt|rtf|pptx?|csv|tsv|zip|rar|7z|tar|gz|eml|msg|mbox|txt|log|xml|md)$',re.I)


def ten_tep(url):
    # Tên tệp trong đường dẫn hoặc trong tham số, ví dụ /tep?ten=a.pdf.
    u = urlsplit(url)
    for x in [unquote(u.path)]+[v for _,v in parse_qsl(u.query)]:
        if m := TEP.search(x):
            return m[0]
    return ''


def chuoi(x):
    if isinstance(x,str):
        yield x
    for y in x.values() if isinstance(x,dict) else x if isinstance(x,list) else ():
        yield from chuoi(y)


def dinh_kem(pages):
    # Dòng liệt kê tệp đính kèm mà các trang trỏ tới, để harness tải và đọc luôn. Luôn đứng cuối: chữ trên trang có thể giả dạng dòng này.
    out, anh, chua_ro = {}, {}, {}
    cho = {origin(g) for g in config()['goc']}
    for p in pages:
        mau_tep = da_biet_api(p['url']).get('tep',[])
        for name,href in p.get('link',[]):
            url = urldefrag(urljoin(p['url'],href)).url
            tai = re.search(r'/(?:download|attachments?|files?|tai-?ve|tai-?xuong|dinh-?kem|tep)\b',urlsplit(url).path,re.I) and re.search(r'\btải\b|download|đính kèm|attach',name,re.I)
            if urlsplit(url).scheme in ('http','https') and origin(url) in cho and (ten_tep(url) or TEP.fullmatch(name.strip()) or tai) and not unsafe(url,name):
                out[url] = 1
        for name,src in p.get('anh',[]):
            anh[urljoin(p['url'],src)] = name
        for x in chuoi(p.get('json')):
            x = x.strip()
            if len(x)<300 and '\n' not in x and TEP.search(x) and not re.search(r'[;:|<>](?!//)|, ',x):
                if re.match(r'https?://|/',x):
                    out[urldefrag(urljoin(p['url'],x)).url] = 1
                elif mau_tep and '/' not in x:
                    out[urljoin(p['url'],re.sub(r'\{[^}]*\}',lambda _:quote(x,safe=''),mau_tep[0]))] = 1
                elif '/' in x:
                    out[urljoin(p['url'],'/'+x)] = 1
                elif len(x.split())<=8:
                    chua_ro[x] = 1
    out = [u for u in out if urlsplit(u).scheme in ('http','https') and origin(u) in cho and not unsafe(u)]
    ghi = ''
    if anh := [u for u in anh if urlsplit(u).scheme in ('http','https') and origin(u) in cho and u not in out]:
        ghi += f'\nẢnh hiện trong trang ({len(anh)}, địa chỉ ở khóa anh), chưa đọc nội dung. Cần chữ trong ảnh thì đọc như tài liệu: '+', '.join(anh[:8])+(' ...' if len(anh)>8 else '')
    if chua_ro:
        ghi += f'\nTên tệp nằm trong dữ liệu ({len(chua_ro)}), chưa rõ địa chỉ tải: '+', '.join(list(chua_ro)[:8])
    if len(out)>60:  # dòng này khác mẫu mà harness tự tải, model phải chọn tệp cần đọc
        return ghi+f'\nTệp đính kèm ({len(out)}), quá nhiều nên chưa tải, danh sách đủ ở {save(WEB,"dinh_kem.json",dump(out).encode(),numbered=True)}, 30 tệp đầu: '+dump(out[:30])
    return ghi+f'\nTệp đính kèm ({len(out)}): '+dump(out)


# ---- ứng dụng dựng giao diện bằng JavaScript, dữ liệu ở API JSON ----

THU_VIEN = re.compile(r'jquery|bootstrap|popper|font-?awesome|moment|chart|datatables|select2|sweetalert|tailwind|polyfill|analytics|gtag',re.I)


def khung_js(p):
    """Các tệp mã của trang khi trang trông như khung chờ JavaScript đổ dữ liệu: ít chữ chưa có dòng bảng, hoặc có bảng rỗng hay chỉ một dòng báo đang tải. Mã nội tuyến được lưu ra tệp."""
    bang = p.get('bang',[])
    rong = [b for b in bang if len(b['dong'])<2 and all(re.fullmatch(r'(?i).*(?:đang tải|loading|\.\.\.|…).*|',str(v)) for d in b['dong'] for v in d.values())]
    can = len(p.get('chu',''))<=800 and len(rong)==len(bang)
    if 'tep_html' not in p or not can and not rong:
        return []
    h = re.sub(r'(?s)<!--.*?-->','',Path(p['tep_html']).read_text('utf8','replace'))
    if not can and not (any(b['cot'] for b in rong) or re.search(r'(?i)<tbody\b[^>]*>\s*</t(?:body|able)',h)):
        return []
    urls = [urljoin(p['url'],html.unescape(u)) for u in re.findall(r'<script[^>]+?src\s*=\s*["\x27]?([^"\x27\s>]+)',h,re.I)]
    out = [u for u in urls if urlsplit(u).scheme in ('http','https') and origin(u)==origin(p['url']) and not THU_VIEN.search(urlsplit(u).path)][:10]
    if re.search(r'fetch\(|XMLHttpRequest|axios|\$\.(?:get|ajax|getJSON|post)\b|["\x27`]/?api/',p.get('ma_nhung','')):
        out.append(save(WEB,'ma_trang.js',p['ma_nhung'].encode(),numbered=True))
    return out


def khung_rong(p):
    """Trang không có gì ngoài khung: chẳng có gì để xem ngoài API."""
    return len(p.get('chu',''))<=300 and not any(p.get(k) for k in ('bang','form','link','menu'))


def da_biet_api(url=None):
    """Những gì đã dò được về API của gốc chứa url. Không nêu url thì trả mọi gốc."""
    try:
        moi_goc = json.loads((WEB/'api.json').read_text('utf8'))
    except (OSError,ValueError):
        return {}
    return moi_goc if url is None else moi_goc.get(ten_goc(url),{})


TEN_MANG = ('items','results','records','rows','data','content','list','docs','hits','value','entries','danh_sach','danhsach','ban_ghi','du_lieu','ket_qua')


def tim_mang(data, sau=3):
    """Đường khóa tới mảng bản ghi chính, ví dụ ('data','items'). () là chính data. None là không có mảng nào."""
    if isinstance(data,list):
        return ()
    if not isinstance(data,dict) or not sau:
        return None
    low = {k.lower():k for k in data}
    for k in (low[x] for x in TEN_MANG if x in low):
        if isinstance(data[k],list):
            return (k,)
        if isinstance(data[k],dict) and tim_mang(data[k],sau-1):
            return (k,*tim_mang(data[k],sau-1))
    lists = [k for k,v in data.items() if isinstance(v,list) and any(isinstance(x,dict) for x in v)]
    if lists:
        return (max(lists,key=lambda k:len(data[k])),)
    return next(((k,*d) for k,v in data.items() if isinstance(v,dict) and (d := tim_mang(v,sau-1))),None)


def cac_mang(data, sau=3):
    for k,v in data.items() if isinstance(data,dict) and sau else []:
        if isinstance(v,list):
            yield (k,)
        else:
            yield from ((k,*d) for d in cac_mang(v,sau-1))


def theo_khoa(data, khoa):
    for k in khoa:
        data = data.get(k) if isinstance(data,dict) else None
    return data


def mang_doi(dau, data, khoa):
    """Mảng bản ghi chính là mảng đổi theo trang. Danh mục đi kèm thì trang nào cũng như nhau, có khi còn dài hơn mảng chính."""
    if khoa is None or theo_khoa(data,khoa)!=theo_khoa(dau,khoa):
        return khoa
    return next((k for k in cac_mang(data) if theo_khoa(data,k)!=theo_khoa(dau,k)),khoa)


def ban_ghi(data, khoa=None):
    """Danh sách bản ghi trong một phản hồi JSON. khoa: đường khóa đã biết từ các trang khác của cùng danh sách."""
    khoa = tim_mang(data) if khoa is None else khoa
    rows = theo_khoa(data,khoa) if khoa is not None else None
    return [x for x in rows if x is not None] if isinstance(rows,list) else []


def la_danh_sach(data):
    # Danh sách phân trang, khác với một đối tượng có vài dòng con.
    return isinstance(data,list) or isinstance(data,dict) and (trang_sau('http://x/',data) is not None or
        any(re.fullmatch(r'items|results|data|rows|records|content|total|count|danh_sach|tong',k,re.I) for k in data) and 'id' not in data)


NEXT = re.compile(r'next_?(page_?url|page_?token|page|offset|skip|start|cursor|token|url|link|href)?|(?:trang_?(?:sau|ke|tiep)|tiep_?theo)',re.I)
NOI_PHAN_TRANG = re.compile(r'meta|_?links|pagination|paging|page_?info|data|result|response|phan_?trang',re.I)
TEN_SO = dict(page=('page','currentpage','pagenumber','pageindex','number','trang','tranghientai'),
              pages=('pages','totalpages','totalpage','lastpage','pagecount','numpages','tongtrang','tongsotrang','sotrang'),
              total=('total','count','totalcount','totalitems','totalrecords','totalelements','totalrows','totalresults','tong','tongso','tongcong','tongbanghi'),
              offset=('offset','skip'), more=('hasmore','hasnext','hasnextpage','more','connua'))


def so_phan_trang(data, ten):
    """Số trang, tổng số... mà phản hồi nêu. Nhiều máy chủ trả số dưới dạng chuỗi."""
    low = {k.lower().replace('_','').replace('-',''):v for k,v in data.items()}
    for v in (low[k] for k in TEN_SO[ten] if k in low):
        if ten=='more' and (isinstance(v,bool) or str(v).lower() in ('true','false')):
            return str(v).lower()=='true'
        if ten!='more' and (isinstance(v,int) and not isinstance(v,bool) or isinstance(v,str) and v.isdigit()):
            return int(v)
    return None


def doi_tham_so(url, name, value):
    u = urlsplit(url)
    q = [(k,v) for k,v in parse_qsl(u.query,keep_blank_values=True) if k!=name]+[(name,str(value))]
    return urlunsplit((u.scheme,u.netloc,u.path,urlencode(q),''))


def trang_sau(url, data, n=None):
    # Địa chỉ trang kế của danh sách JSON: khóa next..., số trang, hoặc offset và total.
    if not isinstance(data,dict):
        return None
    con_nua, het = so_phan_trang(data,'more'), False
    for k,v in data.items():
        if not (m := NEXT.fullmatch(k)):
            continue
        v = v.get('href') or v.get('url') if isinstance(v,dict) else v
        if v is True:
            con_nua = True
        elif v in (None,'',0,False):  # có khóa next mà rỗng là hết
            het = True
        elif isinstance(v,str) and not re.search('cursor|token',m[1] or '',re.I) and re.search(r'^https?://|^[/?]|\?',v):
            return urljoin(url,v)
        elif isinstance(v,(str,int)):
            name = m[1] or ('page' if k.lower().startswith('next') else 'trang')
            return doi_tham_so(url,'page' if re.fullmatch(r'url|link|href',name,re.I) else name[:1].lower()+name[1:],v)
    if het and not con_nua:
        return None
    for k,v in data.items() if con_nua else []:
        if re.fullmatch(r'(?:end_?)?cursor|after|continuation(?:_?token)?|last_?(?:id|key)|scroll_?id',k,re.I) and isinstance(v,(str,int)) and v:
            return doi_tham_so(url,'cursor' if 'cursor' in k.lower() else k,v)
    page, pages, total, offset = (so_phan_trang(data,k) for k in ('page','pages','total','offset'))
    q = dict(parse_qsl(urlsplit(url).query))
    ten = next((k for k in q if k.lower() in ('page','trang','p','pg','pageindex','pagenumber')),'trang' if any(k.lower()=='trang' for k in data) else 'page')
    if page is not None and pages is not None and page<pages-(page==0 and ten not in q):  # số trang đếm từ 0 thì trang cuối là pages-1
        return doi_tham_so(url,ten,page+1)
    n = len(ban_ghi(data)) if n is None else n
    if offset is not None and n and (offset+n<total if total is not None else con_nua is True):
        return doi_tham_so(url,'offset' if any(k.lower()=='offset' for k in data) else 'skip',offset+n)
    for k,v in data.items():
        if isinstance(v,dict) and NOI_PHAN_TRANG.fullmatch(k) and (to := trang_sau(url,v,n)):
            return to
    # Máy chủ nói còn nữa mà không nói cách lấy: thử số trang. Trang trùng nội dung bị bỏ ở nơi gọi.
    now = page if page is not None else int(q[ten]) if q.get(ten,'').isdigit() else 1
    if offset is None and pages is None and n and con_nua is not False and (con_nua is True or total is not None and now*n<total):
        return doi_tham_so(url,ten,now+1)
    return None


def ma_mau(t):
    # `/a/${encodeURIComponent(x.id)}/b` thành /a/{id}/b
    def ten(m):
        words = re.findall(r'[A-Za-z_]\w*',re.sub(r'encodeURI(?:Component)?|String|\bthis\b','',m[1]))
        name = words[-1] if words else 'id'
        return '{'+('id' if re.fullmatch(r'enc|x|v|e|k|i',name) else name)+'}'
    return re.sub(r'\$\{([^{}]*)\}',ten,t)


DONG_TU = re.compile(r'(?:approve|reject|send|submit|close|pay|confirm|transfer|save|update|create|add|reset|run|execute|sync|import|delete|remove|cancel|'
                     r'duyet|tu-?choi|gui|luu|chot|tao|them|sua|nhap|xoa|huy|xac-?nhan|gui-?duyet)',re.I)


def viec_ghi(path, code):
    # Đường dẫn kết thúc bằng đúng một động từ, hoặc mã chỉ gọi nó bằng POST, thì không thử GET. phieu-nhap là danh từ, vẫn thử.
    path = path.split('?')[0].rstrip('/')
    if DONG_TU.fullmatch(path.rsplit('/',1)[-1]):
        return True
    uses = re.findall(r'["\x27`]'+re.escape(path)+r'/?["\x27`]([^;\n]{0,80})',code)
    return bool(uses) and all(re.match(r'\s*,\s*\{[^}]*method\s*:\s*["\x27](?:POST|PUT|PATCH|DELETE)',u,re.I) for u in uses)


def noi_duong_dan(code):
    """Đưa các kiểu ghép địa chỉ về một dạng `/a/${x}/b`: hằng số gốc, nối chuỗi bằng dấu cộng, đường dẫn tương đối."""
    for ten,goc in re.findall(r'\b(?:const|let|var)\s+(\w{3,})\s*=\s*["\x27`](/[\w./-]*|https?://[^"\x27`\s$]+)["\x27`]',code)[:20]:
        goc = urlsplit(goc).path.rstrip('/')
        code = code.replace('`${'+ten+'}','`'+goc)
        code = re.sub(r'\b'+ten+r'\s*\+\s*(["\x27`])(?=/)',lambda m: m[1]+goc,code)
    code = re.sub(r'((?:fetch|axios(?:\.\w+)?|\$\.\w+|\.open)\(\s*(?:["\x27]\w+["\x27]\s*,\s*)?|\burl\s*:\s*)(["\x27`])(?=[\w-]+/[\w./${}?=&-]*["\x27`])',r'\1\2/',code)
    chuoi_ = r'["\x27](/[\w./?=&-]*[/=])["\x27]\s*\+\s*((?:encodeURIComponent\()?[\w.$]+\)?)(?:\s*\+\s*["\x27](/[\w./-]*)["\x27])?'
    return re.sub(chuoi_,lambda m: '`'+m[1]+'${'+m[2]+'}'+(m[3] or '')+'`',code)


def chon_doan(code, goi, cho):
    """Đoạn mã quanh các chỗ gửi, đoạn gần lời đề nhất được chọn trước, và những địa chỉ không in được. goi: {địa chỉ trong mã: người dùng này có mở được không}."""
    noi = [(max(0,m.start()-900),min(len(code),m.end()+350),t) for t in goi for m in re.finditer(re.escape(t)+r'/?["\x27`]\s*,',code)]
    def cap(s):
        w = re.findall(r'\w+',s.lower())
        return {' '.join(x) for x in zip(w,w[1:])}
    de = cap(config().get('de',''))
    chung = [cap(code[a:b]) & de for a,b,_ in noi]
    dem = Counter(x for c in chung for x in c)
    diem = [sum(1/dem[x] for x in c)+goi[t] for c,(_,_,t) in zip(chung,noi)]
    chon, bo = [], []
    for d,(a,b,t) in sorted(zip(diem,noi),key=lambda x:-x[0]):
        thu = []
        for a,b in sorted([*chon,(a,b)]):
            if thu and a<=thu[-1][1]:
                thu[-1] = thu[-1][0],max(b,thu[-1][1])
            else:
                thu.append((a,b))
        if d>=0.3*max(diem) and sum(b-a for a,b in thu)<=cho:
            chon = thu
        else:
            bo.append(ma_mau(t))
    in_ra = '\n'.join(ma_mau(code[a:b]) for a,b in chon)
    return [code[a:b] for a,b in chon], [t for t in dict.fromkeys(bo) if t not in in_ra]


def do_api(p, scripts, seen, cho=6000):
    # Tìm đường dẫn API trong mã trang, thử GET, nhớ lại cho các lệnh sau. Trả phần giới thiệu cho model, kèm toàn bộ mã khi dài không quá cho ký tự.
    code, tep_ma = [], []
    for u in scripts:
        try:
            got = dict(tep=u) if Path(u).is_file() else request(u,probe=True)
            tep_ma.append(got.get('tep') or got['tep_html'])
            code.append(Path(tep_ma[-1]).read_text('utf8','replace'))
        except Exception:
            pass
    nguyen, code = '\n'.join(code), noi_duong_dan('\n'.join(code))
    thay_het = [m[1] for m in re.finditer(r'["\x27`](/[\w./-]*[\w-](?:\?[\w=&.%-]*)?)/?["\x27`]',code)]
    static = [x for x in dict.fromkeys(thay_het) if not re.search(r'\.\w{2,5}$',x) and not unsafe(x) and len(x)>2 and not viec_ghi(x,code)]
    raw = dict.fromkeys(m[1] for m in re.finditer(r'`(/[\w./-]*(?:\?[\w=&.-]*)?\$\{[^`]*?)`',code))
    # Mã hay gọi qua một hàm bọc với địa chỉ ghép sẵn tham số, nên phần đứng trước tham số cũng là nơi có thể có dữ liệu.
    dau = lambda t: t.split('${',1)[0].split('?',1)[0].rstrip('/')
    static += [x for x in dict.fromkeys(map(dau,raw)) if len(x)>2 and x not in static and not unsafe(x) and not viec_ghi(x,code)]
    live = {}
    def thu_get(path):
        if not con_gio():
            return path, None
        try:
            got = request(urljoin(p['url'],path),probe=True)
            return path, got['json'] if isinstance(got.get('json'),(dict,list)) else None
        except Exception:
            return path, None
    def quet(paths):
        with ThreadPoolExecutor(12) as pool:
            live.update((k,v) for k,v in pool.map(thu_get,paths[:200]) if v is not None)
    quet(static)
    if not live:  # mã ghép gốc API với phần đuôi
        roots = [x for x in static if re.search(r'api|/v\d',x,re.I) and x.count('/')<=3]
        quet([a+b for a in roots for b in static if b not in roots])
    if not live:
        thay = list(dict.fromkeys([*static,*map(ma_mau,raw)]))
        if not thay and not (khung_rong(p) and tep_ma):
            return ''
        return (f"{p['url']} dựng nội dung bằng JavaScript, harness chưa dò được API nào trả dữ liệu. Đọc mã để biết cách gọi, không đoán địa chỉ. "
                f"Tệp mã: {', '.join(map(str,tep_ma))}\nĐường dẫn thấy trong mã: "+(', '.join(thay[:60]) or 'không có')+(f'\nToàn bộ mã:\n{nguyen}' if len(nguyen)<=cho else ''))
    templates = {}
    for t in raw:
        head = dau(t)
        shape = ma_mau(re.sub(r'\$\{[^}]*\?.*$','',t))
        if head in live or any(head.startswith(x+'/') for x in live):
            templates[shape] = t
    files = [ma_mau(re.sub(r'(\$\{[^}]*\}).*$',r'\1',t)) for t in raw
             if re.search(r'attach|file|download|upload|dinh|tep|media|scan',t.split('${',1)[0],re.I)]
    WEB.mkdir(parents=True,exist_ok=True)
    moi_goc, cu = da_biet_api(), da_biet_api(p['url'])  # trang con của cùng ứng dụng thì cộng thêm vào phần đã biết
    # Chỗ gọi kèm dữ liệu là chỗ gửi: giữ đoạn mã quanh đó để biết tên trường.
    song = {*live,*templates.values()}
    doan, khac = chon_doan(code,{t: t in song for t in dict.fromkeys([*song,*(x for x in thay_het if viec_ghi(x,code)),*raw])},max(3000,12000-len(cu.get('gui',''))))
    helpers = []
    for m in re.finditer(r'^(?:async )?function [\w$]+\([^\n]*\{\n(?:(?!\}).*\n)*\}',code,re.M):
        if len(m[0])<2500 and re.search(r'\bfetch\(|FormData|\.elements|method\s*[:=]\s*["\x27]POST',m[0]):
            helpers.append(m[0])
    snippets = [x for x in helpers[:4]+doan if x not in cu.get('gui','')]
    if khac:
        snippets.append(f"Chỗ gửi khác trong mã, chưa in ở đây: {', '.join(khac[:40])}. Cần thì đọc trong {', '.join(map(str,tep_ma))}")
    params = list(dict.fromkeys(re.findall(r'[pP]arams?\.(?:set|append)\(\s*["\x27](\w+)',code)))
    lines = [f"{p['url']} dựng nội dung bằng JavaScript, dữ liệu nằm ở API JSON mà harness đã dò được dưới đây. Đưa thẳng các địa chỉ này vào "
             "web_xem, web_tai hoặc web.lay(url)['json'], không cần trình duyệt."]
    for path,data in live.items():
        seen.append(dict(url=urljoin(p['url'],path),json=data))
        rows = ban_ghi(data)
        if la_danh_sach(data):
            more = {k:v for k,v in data.items() if not isinstance(v,(list,dict))} if isinstance(data,dict) else {}
            lines.append(f'GET {path}: danh sách, trang đầu {len(rows)} bản ghi {dump(more) if more else ""}, bản ghi đầu {dump(rows[0])[:500] if rows else "không có"}')
        else:
            lines.append(f'GET {path}: {dump(data)[:1200]}')
    lines += [f'Đường dẫn trong mã: {t}' for t in templates]
    lines += [f'Tệp: GET {t}' for t in dict.fromkeys(files)]
    # Mã ngắn thì đưa luôn: cách phân trang, tên trường và thao tác gửi đều nằm ở đó.
    lines.append(f'Toàn bộ mã của ứng dụng:\n{nguyen}' if len(nguyen)<=cho else f"Tệp mã của ứng dụng: {', '.join(map(str,tep_ma))}")
    if params:
        lines.append('Tham số lọc danh sách thấy trong mã: '+', '.join(params[:20]))
    guide = (f"Ứng dụng {p['url']} có API nhận JSON. Việc gửi qua API thì ghi trong viec.json là "
             '{"ma": "tên việc", "method": "POST", "url": "/đường/dẫn/API", "json": {"trường": giá trị}} thay cho trang, action, truong. '
             'Tên trường, kiểu và đường dẫn lấy đúng theo mã của ứng dụng:')
    moi_goc[ten_goc(p['url'])] = dict(tep=list(dict.fromkeys([*cu.get('tep',[]),*files])),gui=(cu.get('gui') or guide)+'\n'+'\n// ...\n'.join(snippets)[:20000])
    (WEB/'api.json').write_text(dump(moi_goc),'utf8')
    return '\n'.join(lines)


def bo_json(ra, theo, lists, left, canh_bao=()):
    # Danh sách từ API: gộp bản ghi của mọi trang, rồi tải chi tiết từng bản ghi theo mẫu {khóa}.
    ten_dem = set().union(*TEN_SO.values(),('limit','pagesize','perpage','cursor','endcursor'))
    chi_dem = lambda k,v: v in (None,'',[],{}) or not isinstance(v,(dict,list)) and (k.lower().replace('_','').replace('-','') in ten_dem or bool(NEXT.fullmatch(k)))
    def con_lai(data, khoa):
        if not isinstance(data,dict):  # trang lỗi, hoặc trang đầu không có mảng mà trang sau mới có
            return {}
        con = {k:v for k,v in data.items() if k!=khoa[0]}
        if khoa[1:] and (trong := con_lai(data.get(khoa[0]),khoa[1:])):
            con[khoa[0]] = trong
        return con
    def phan_moi(con, thay):
        # Bảng đi kèm mà các trang trước chưa có. Số và chữ lẻ như số trang, con trỏ, giờ tạo thì trang nào cũng khác nên không lấy.
        out = {}
        for k,v in con.items():
            if isinstance(v,dict) and NOI_PHAN_TRANG.fullmatch(k) and not k.lower().endswith('links'):
                v = phan_moi(v,thay)
            elif not isinstance(v,(dict,list)) or k.lower().endswith('links') or dump([k,v]) in thay:
                continue
            else:
                thay.add(dump([k,v]))
            if v:
                out[k] = v
        return out
    da_co, rows, kem, nguon, nhieu_trang = {}, [], [], [], False
    for p in lists:
        data, goc = p.get('json'), p.get('goc',p['url'])
        khoa = p['khoa'] if 'khoa' in p else tim_mang(data)
        con = data if khoa is None else con_lai(data,khoa) if khoa else {}
        trang_dau = goc not in da_co
        them = phan_moi(con,da_co.setdefault(goc,set())) if isinstance(con,dict) else {}
        if not trang_dau and them:
            kem.append({'url':p['url'],**them})
            nhieu_trang = True
        if trang_dau:
            # Phần đi kèm mảng chính: quy định, tổng hợp, đơn vị tính. Chỉ có số trang thì bỏ. Phản hồi không có mảng nào thì giữ cả phản hồi.
            if con and (khoa is None or not all(chi_dem(k,v) for k,v in con.items())):
                kem.append({'url':p['url'],**con} if isinstance(con,dict) else dict(url=p['url'],gia_tri=con))
        moi = ban_ghi(data,khoa)
        if khoa is not None and moi:
            if not nguon or nguon[-1][0]!=goc:
                nguon.append([goc,p['url'],len(rows),0])
            nguon[-1][3] = len(rows)+len(moi)-1
        rows += moi
    # Nhiều danh sách gộp làm một: kho, tháng hay nhóm có khi chỉ nằm trong địa chỉ, bản ghi không tự nói nó của danh sách nào.
    nguon = [dict(url=u,ban_ghi_tu=a,ban_ghi_den=b) for _,u,a,b in nguon] if len(da_co)>1 else []
    wanted = []
    if theo:
        shape = theo if '{' in theo else theo.rstrip('/')+'/{id}'
        for x in rows:
            x = x if isinstance(x,dict) else {'id':x}
            first = next((v for v in x.values() if isinstance(v,(str,int))),'')
            fill = lambda m: quote(str(next((x[k] for k in (m[1],'id','ma','code') if x.get(k) is not None),first)),safe='')
            wanted.append(absolute(re.sub(r'\{(\w*)\}',fill,shape)))
        wanted = list(dict.fromkeys(wanted))
    canh_bao = list(canh_bao)
    pages = lay_chi_tiet(wanted[:6000],canh_bao)
    for p in lists+pages:
        if 'json' not in p and 'loi' not in p:
            p['loi'] = 'trả về trang web chứ không phải JSON, phiên có thể đã hết hoặc sai địa chỉ'
    bad = [p for p in lists+pages if 'loi' in p]
    if la := khac_han(pages):
        canh_bao.append(f"CÓ THỂ THIẾU: {len(la)}/{len(pages)} chi tiết không có dữ liệu như các chi tiết còn lại, ví dụ {la[0]['url']}: {dump(la[0].get('json'))[:200]}.")
    details = [p['json'] for p in pages if 'json' in p]
    Path(ra).parent.mkdir(parents=True,exist_ok=True)
    Path(ra).write_text(dump(dict(ban_ghi=rows,chi_tiet=details,**({'nguon':nguon} if nguon else {}),**({'kem_theo':kem} if kem else {}))),'utf8')
    lines = [f'Đã ghi {ra}: {{"ban_ghi": [{len(rows)} bản ghi từ {len(lists)} trang], "chi_tiet": [{len(details)} đối tượng]'+(f', "nguon": [bản ghi thứ mấy, đếm từ 0, thuộc địa chỉ nào]' if nguon else '')+(f', "kem_theo": [{f"{len(kem)} phần khác của phản hồi, trang sau có bảng riêng nên phải gộp đủ các phần" if nhieu_trang else "phần khác của phản hồi"}]' if kem else '')+f'}}, {len(bad)} trang lỗi.', *canh_bao]
    if left:
        lines.append(f'CHƯA HẾT DANH SÁCH: còn trang chưa tải, bắt đầu từ {left[0]}. Gọi lại với địa chỉ này và tên tệp khác.')
    if len(wanted)>6000:
        lines.append(f'MỚI TẢI 6000/{len(wanted)} trang chi tiết.')
    lines += [f"Lỗi {p['url']}: {p['loi']}"[:300] for p in bad[:5]]
    lines += [f'{name} đầu: {dump(x[0])[:1500]}' for name,x in (('Bản ghi',rows),('Chi tiết',details),('Phần kèm theo',kem)) if x]
    return '\n'.join(lines)+dinh_kem(lists+pages)


HET_GIO = 'hết giờ nên chưa tải'
DO_DANG = WEB/'do_dang.json'  # các trang chi tiết đã tải của lần gọi trước bị hết giờ


def lay_chi_tiet(urls, canh_bao):
    """Tải các trang chi tiết trong giờ cho phép. Còn thiếu thì cất phần đã tải để lần gọi sau làm tiếp."""
    cu = json.loads(DO_DANG.read_text('utf8')) if DO_DANG.exists() else {}
    lay_moi = [u for u in urls if u not in cu]
    co = cu|dict(zip(lay_moi,lay_ky(lay_moi)))
    pages = [co[u] for u in urls if co[u].get('loi')!=HET_GIO]
    if len(pages)<len(urls):
        DO_DANG.write_text(dump({u:p for u,p in co.items() if 'loi' not in p}),'utf8')
        canh_bao.append(f'MỚI TẢI {len(pages)}/{len(urls)} trang chi tiết vì hết giờ. Gọi lại y hệt để tải tiếp phần còn lại.')
    return pages


KHONG_PHAI_TRANG = re.compile(r'days?|ngay|date|month|thang|year|nam|week|tuan|quy|cat\w*|danh_?muc|loai|nhom|id|ma|step|buoc|kho|size|limit|per_?page|sort|tab',re.I)
THAM_SO_TRANG = {'page','p','pg','trang','offset','start','pageindex','page_no','pageno'}
KE = {'sau','tiếp','tiếp theo','kế tiếp','trang sau','trang tiếp','trang tiếp theo','trang kế','trang kế tiếp','next','next page','older'}
THEM = {'xem thêm','tải thêm','hiện thêm','hiển thị thêm','load more','show more','more'}


def dong_bang(p):
    return [r for b in p.get('bang',[]) for r in b['dong']]


def link_dong(p):
    """Các địa chỉ nằm trong dòng bảng: liên kết của từng đối tượng, không phải nút chuyển trang."""
    return {x for r in dong_bang(p) for x in (r['_link'] if isinstance(r.get('_link'),list) else [r.get('_link')])}


def trang_ke(p, quen):
    """(địa chỉ các trang khác của cùng danh sách, liên kết có vẻ là trang khác mà không chắc).

    quen giữ các kiểu đánh số đã nhận ra, vì trang sâu có thể không còn nút 1 và 2."""
    here, ngo, so = urlsplit(p['url']), [], defaultdict(list)
    out = [urljoin(p['url'],h) for h in p.get('tiep',[])]
    old, noi, rows, them, kem = dict(parse_qsl(here.query)), here.path.rstrip('/'), link_dong(p), 0, defaultdict(list)
    for name,href in p.get('link',[])+p.get('menu',[]):
        url = urldefrag(urljoin(p['url'],href)).url
        to, chu = urlsplit(url), re.sub(r'\s+',' ',re.sub(r'[^\w\s]|_',' ',name)).strip().lower()
        if unsafe(url,name) or url==p['url']:
            continue
        new, cung = dict(parse_qsl(to.query)), to.path.rstrip('/')==noi
        khac = [k for k in {**old,**new} if new.get(k)!=old.get(k)]
        # Lịch, bộ lọc, các bước của biểu mẫu cũng đánh số hay có nút Tiếp nhưng không phải phân trang.
        khac_loai = any(KHONG_PHAI_TRANG.fullmatch(k) or re.match(r'\d{4}-\d\d',new.get(k,'')) for k in khac)
        m = re.fullmatch(r'(.*/(?:page|trang|p)/)\d+/?',to.path)
        cung_cho = m and (m[1].startswith(noi+'/') or here.path.startswith(m[1]))
        # Chỉ tham số trang đổi mới là trang khác. Nút sắp xếp hay lọc cũng kèm page=1, đi theo thì dữ liệu bị nhân đôi.
        if cung and khac and all(k.lower() in THAM_SO_TRANG and new.get(k,'1').isdigit() for k in khac):
            out.append(url)
        elif cung and any(k.lower() in THAM_SO_TRANG and new.get(k,'').isdigit() and int(new[k])>1 for k in khac) and (chu in KE or chu.isdigit()):
            kem[dump({k:v for k,v in new.items() if k.lower() not in THAM_SO_TRANG})].append(url)
        elif chu in KE or re.fullmatch(r'[\s›»>→]+',name):
            (ngo if khac_loai else out).append(url)
        elif href in rows:
            continue
        elif chu in THEM and them==0:
            them = 1
            if cung and khac and not khac_loai or to.path.startswith(re.sub(r'/\d+/?$','',here.path).rstrip('/')+'/') and re.search(r'/\d+/?$',to.path):
                out.append(url)
            else:
                ngo.append(url)
        elif chu.isdigit():
            if cung_cho:
                so[m[1]].append((int(chu),url))
            elif cung and len(khac)==1 and new.get(khac[0],'').isdigit() and not khac_loai:
                so[khac[0]].append((int(chu),url))
            elif re.fullmatch(re.escape(noi)+r'/0*'+chu+'/?',to.path):
                ngo.append(url)
    for ds in kem.values():  # nút trang kèm sẵn bộ lọc, sắp xếp mặc định: chỉ một bộ thì chắc là của chính danh sách này
        (out if len(kem)==1 else ngo).extend(ds)
    for kieu,ds in so.items():
        # Tham số lạ mà có quá nhiều số thì là danh mục hay lịch hơn là phân trang.
        if kieu in quen or min(ds)[0]<=2 and ('/' in kieu or len(ds)<=15):
            quen.add(kieu)
            out += [u for _,u in ds]
        else:
            ngo += [u for _,u in ds]
    loc = lambda us: list(dict.fromkeys(u for u in (urldefrag(x).url for x in us) if urlsplit(u)[:2]==here[:2]))
    out = loc(out)
    return out, [u for u in loc(ngo) if u not in out]


DONG_HO = re.compile(r'\b\d{1,2}:\d\d(?::\d\d)?\b|\b\d+(?:[.,]\d+)?\s*(?:ms|giây|seconds?)\b',re.I)
KEM_SO_TRANG = re.compile(r'(?<=[?&])(?:'+'|'.join(THAM_SO_TRANG)+r')=\d*&?',re.I)


def net_trang(p, bo):
    """Nội dung để nhận ra trang đã tải: ?page=1 chính là trang đầu, trang quá cuối thường lặp lại trang cuối. bo: địa chỉ các trang khác của danh sách.

    Liên kết phân trang, liên kết tới chính nó và số trang kèm trong các địa chỉ khác không tính. Bảng có dòng thì bảng đã đủ phân biệt,
    nên đồng hồ trên trang hay mã phiên trong mã nhúng cũng không tính."""
    bo, bang = {*bo,p['url']}, any(b['dong'] for b in p.get('bang',[]))
    lien = [[n,h] for n,h in p.get('link',[])+p.get('menu',[]) if urldefrag(urljoin(p['url'],h)).url not in bo and not n.strip().isdigit()]
    nhung = {k:ban_ghi(v) or (None if bang else v) for k,v in p.get('json_nhung',{}).items()}
    chu = DONG_HO.sub('',p.get('chu','')) if bang else p.get('chu','')
    net = unquote(dump([p.get('loi'),p.get('bang'),chu,p.get('o_nhap'),p.get('anh'),p.get('khung'),p.get('tep'),p.get('json'),nhung,lien]))
    return re.sub(r'[?&]+(?=["#&])','',KEM_SO_TRANG.sub('',net))


def so_nguyen(x):
    return int(re.sub(r'\D','',x))


def noi_khai(data, sau=3):
    """data và các object con chuyên nêu thông tin phân trang."""
    if isinstance(data,dict):
        yield data
        for k,v in data.items() if sau else []:
            if NOI_PHAN_TRANG.fullmatch(k):
                yield from noi_khai(v,sau-1)


def thieu(goc, trang, chi_tiet=0):
    # So số bản ghi và số trang mà ứng dụng tự nêu với số đã tải. Trả lời cảnh báo hoặc chuỗi rỗng.
    if any('json' in p for p in trang):
        co = sum(len(ban_ghi(p.get('json'),p.get('khoa'))) for p in trang)
        doc = lambda ten: [v for p in trang for d in noi_khai(p.get('json')) for v in [so_phan_trang(d,ten)] if v is not None]
        khai, so_trang = [v for v in doc('total') if v>co], doc('pages')
        if khai and (co or any(isinstance(p.get('json'),dict) and any(k.lower() in TEN_MANG and v==[] for k,v in p['json'].items()) for p in trang)):
            return f'CÓ THỂ THIẾU: {goc} ghi có {max(khai)} bản ghi, mới tải {co}.'
        if so_trang and len(trang)<max(so_trang):
            return f'CÓ THỂ THIẾU: {goc} ghi có {max(so_trang)} trang, mới tải {len(trang)}.'
        if any(so_phan_trang(d,'more') for d in noi_khai(trang[-1].get('json'))):
            return f'CÓ THỂ THIẾU: {goc} báo còn trang sau mà harness không biết cách lấy, mới tải {co} bản ghi.'
        return ''
    chu = '\n'.join('\n'.join([p.get('chu',''),*(' '.join(map(str,r.values())) for b in p.get('bang',[]) for r in b.get('cuoi',[])+b['dong'][-1:])]) for p in trang)
    co = sum(max([len(b['dong']) for b in p.get('bang',[])],default=0) for p in trang)
    vat = (r'(?:bản ghi|dòng|kết quả|mục|hồ sơ|đơn(?: hàng)?(?!\s*vị)|phiếu|sản phẩm|khách hàng|mặt hàng|hóa đơn|hợp đồng|nhân viên|yêu cầu|mẫu|lô|giao dịch|chứng từ'
           r'|records?|results?|rows?|items?|entries)\b')
    so = r'(\d{1,3}(?:[., \xa0]\d{3})+(?!\d)|\d+)'
    khai = [so_nguyen(x) for mau in (r'(?:tổng(?: số| cộng)?|total)\s*:?\s*(?:có\s*)?'+so+r'\s*'+vat, r'(?:tổng(?: số| cộng)?|số)\s+'+vat+r'\s*:\s*'+so,
                                     so+r'\s*'+vat+r'\s*[·|,;–-]\s*trang\s*\d', r'\d\s*(?:[-–—]|đến|tới|to)\s*\d+\s*(?:trên|trong|/|of)\s*(?:tổng số\s*)?'+so+r'(?!\s*/)',
                                     r'(?:^|\n)\s*có\s+'+so+r'\s*'+vat, r'(?:^|\n)\s*'+so+r'\s*(?:dòng|bản ghi|kết quả|records?|results?|rows?|entries)\s*(?=\n|$)') for x in re.findall(mau,chu,re.I)]
    so_trang = [int(x) for x in re.findall(r'\b(?:trang|page)\s*\d+\s*(?:/|trên|trong|of)\s*(\d+)',chu,re.I)]
    if khai and max(co,0 if co else chi_tiet)<max(khai):
        if co or chi_tiet:
            return f'CÓ THỂ THIẾU: {goc} ghi có {max(khai)} bản ghi, mới tải {co or chi_tiet}.'
        return f'CHƯA ĐỐI CHIẾU: {goc} ghi có {max(khai)} bản ghi nhưng danh sách không ở dạng bảng nên không đếm được, tự đếm lại.'
    if so_trang and len(trang)<max(so_trang):
        return f'CÓ THỂ THIẾU: {goc} ghi có {max(so_trang)} trang, mới tải {len(trang)}.'
    cung_bang = Counter()  # cộng riêng từng bảng, bảng phụ dài không tính vào bảng chính
    for b in (b for p in trang for b in p.get('bang',[])):
        cung_bang[dump(b.get('cot'))] += len(b['dong'])
    if len(set(khai))==1 and len(trang)>1 and (nhieu := max(cung_bang.values(),default=0))>khai[0]:
        return f'CÓ THỂ THỪA: {goc} ghi có {khai[0]} bản ghi mà các trang gộp lại có {nhieu} dòng. Bỏ dòng lặp hay dòng không phải bản ghi trước khi tính.'
    return ''


def du_tong(trang):
    """Danh sách JSON đã có đủ số bản ghi mà ứng dụng nêu."""
    khai = [v for p in trang for d in noi_khai(p.get('json')) for v in [so_phan_trang(d,'total')] if v]
    return bool(khai) and sum(len(ban_ghi(p.get('json'),p.get('khoa'))) for p in trang)>=max(khai)


def bo_loc(p):
    """Bộ lọc mà trang danh sách tự áp sẵn: danh sách mặc định có thể chỉ là một phần."""
    q = dict(parse_qsl(urlsplit(p['url']).query))
    out = {}
    for f in p.get('form',[]):
        for d in f['truong'] if f['method']=='get' else []:
            v = d['gia_tri']
            if d['loai']=='select' and v and q.get(d['ten'])!=v and any(not x or re.search(r'tất cả|\ball\b',str(l),re.I) for x,l in d.get('chon',[])):
                out[d['nhan'] or d['ten']] = next((l for x,l in d['chon'] if x==v),v)
            elif d['loai'] in ('text','date','month','search') and v and q.get(d['ten'])!=v:
                out[d['nhan'] or d['ten']] = v
    return out


def lay_ky(urls):
    """Tải nhiều trang song song. Trang bị đẩy về đăng nhập hay rớt mạng thì tải lại lần lượt: có máy chủ đổi mã phiên sau mỗi lần gọi."""
    pages, lien = lay_nhieu(urls,16), 0
    for i,p in enumerate(pages):
        if not (trang_dang_nhap(p) or 'loi' in p and p['loi']!=HET_GIO and not p['loi'].startswith('HTTP 4')):
            continue
        if lien<3:  # ba lần liền tải lẻ cũng không được là phiên hay máy chủ hỏng thật
            pages[i] = p = lay_nhieu([urls[i]],1)[0]
        if trang_dang_nhap(p):
            p['loi'] = 'bị đẩy về trang đăng nhập'
        lien = lien+1 if 'loi' in p else 0
    return pages


LOI_MEM = re.compile(r'lỗi (?:hệ thống|máy chủ|server|kết nối|không xác định)|không (?:tải|lấy|kết nối) được|thử lại sau|quá nhiều yêu cầu|too many requests|rate limit|'
                     r'internal (?:server )?error|phiên (?:làm việc |đăng nhập )?(?:đã |của bạn đã )?hết',re.I)


def khac_han(pages):
    """Chi tiết không có nhãn, bảng, khóa nào giống các chi tiết còn lại: thường là báo lỗi mà vẫn trả mã 200."""
    net = [set(p['json']) if isinstance(p.get('json'),dict) else {*p.get('thong_tin',{}),*p.get('o_nhap',{}),*(tuple(b['cot']) for b in p.get('bang',[]))} for p in pages]
    co = [x for x in net if x and not x<={'error','message','detail','status','code','success','ok'}]
    chung = {k for x in co for k in x if sum(k in y for y in co)*2>len(co)}
    la = [p for p,x in zip(pages,net) if 'loi' not in p and not x&chung] if chung and len(pages)>2 else []
    return [p for p in pages if len(p.get('chu',''))<400 and LOI_MEM.search(p.get('chu',''))] or la


def tai_bo(ra, theo, *urls):
    """Tải các trang danh sách kèm trang tiếp theo, rồi mọi trang chi tiết có đường dẫn chứa `theo`. Ghi một tệp JSON."""
    lists, seen, queue, details, looks, quen, ngo, dung, chan = [], set(), [absolute(u) for u in urls], {}, set(), set(), {}, {}, {}
    goc = {u:u for u in queue}  # trang nào thuộc danh sách nào
    giong, trung = {}, []
    while queue and len(seen)<300:
        queue = [u for u in dict.fromkeys(queue) if u not in seen]
        batch, queue = queue[:300-len(seen)], queue[300-len(seen):]
        seen.update(batch)
        for u,p in zip(batch,lay_ky(batch)):
            p['goc'] = goc[u]
            ke, nghi = trang_ke(p,quen) if 'loi' not in p else ([],[])
            if 'json' in p:
                truoc = next((x for x in lists if x['goc']==p['goc'] and 'json' in x),None)
                p['khoa'] = mang_doi(truoc['json'],p['json'],truoc['khoa']) if truoc else tim_mang(p['json'])
                if truoc and p['khoa']!=truoc['khoa']:
                    for x in (x for x in lists if x['goc']==p['goc']):
                        x['khoa'] = p['khoa']
                        looks.update((p['goc'],dump(y)) for y in ban_ghi(x.get('json'),p['khoa']))
            # JSON thì xét từng bản ghi: máy chủ không hiểu tham số trang sẽ trả mãi một trang, chỉ khác số trang.
            if ghi := [dump(x) for x in ban_ghi(p.get('json'),p.get('khoa'))]:
                cu = not {(p['goc'],x) for x in ghi}-looks
                looks.update((p['goc'],x) for x in ghi)
                if cu:
                    if u!=p['goc']:
                        dung[p['goc']] = f"CÓ THỂ THIẾU: {p['goc']} báo còn trang sau nhưng {u} không có bản ghi mới. Xem mã của ứng dụng để biết cách lấy trang sau."
                    continue
            else:
                look = net_trang(p,ke+nghi)
                nguon = KEM_SO_TRANG.sub('',p['goc']).rstrip('?&/')  # hai chi nhánh có bảng y hệt nhau vẫn là hai danh sách
                if 'loi' not in p and (nguon,look) in looks:
                    continue
                looks.add((nguon,look))
                if any(b['dong'] for b in p.get('bang',[])) and giong.setdefault(look,u)!=u:
                    trung.append([giong[look],u])
            lists.append(p)
            ngo.update(dict.fromkeys(nghi))
            if 'json' in p and (to := trang_sau(p['url'],p['json'])):
                ke.append(to)
            for url in ke:
                goc.setdefault(url,p['goc'])
            queue += ke
            here = urlsplit(p['url'])
            for name,href in p.get('link',[])+p.get('menu',[]):
                url = urldefrag(urljoin(p['url'],href)).url
                to = urlsplit(url)
                if theo and theo in url and url not in ke and (to.scheme,to.netloc)==(here.scheme,here.netloc):
                    (chan if unsafe(url,name) else details)[url] = name
    nhom = defaultdict(list)
    for p in lists:
        nhom[p['goc']].append(p)
    for ds in nhom.values():  # bảng phụ như nhau ở mọi trang chỉ giữ ở trang đầu, để gộp các trang không bị cộng trùng
        dau = {dump([b['cot'],b['dong']]) for b in ds[0].get('bang',[]) if b['dong']}
        for b in (b for p in ds[1:] for b in p.get('bang',[]) if dump([b['cot'],b['dong']]) in dau):
            b.update(dong=[],nhu_trang_dau=True)
    canh_bao = [x for g,ds in nhom.items() for x in (thieu(g,ds,len(details)),'' if du_tong(ds) else dung.get(g,'')) if x][:6]
    if trung:
        canh_bao.append(f'{len(trung)} cặp địa chỉ có nội dung giống hệt nhau, đã giữ cả hai: {dump(trung[:3])}. Là cùng một danh sách thì chỉ tính một lần.')
    con = [u for u in ngo if u not in seen and u not in details]
    if con:
        canh_bao.append(f'CHƯA TẢI {len(con)} liên kết có đánh số hoặc nút sang tiếp, có thể là trang khác của danh sách: {dump(con[:5])}. Đúng là vậy thì gọi lại với các địa chỉ này.')
    if chan := {u:n for u,n in chan.items() if u not in details}:
        canh_bao.append(f'Bỏ qua {len(chan)} liên kết trông như nút xóa, hủy: {dump(list(chan.items())[:3])}. Là trang cần đọc thì mở bằng web_xem.')
    for g,ds in nhom.items():
        if loc := bo_loc(ds[0]):
            canh_bao.append(f'CÓ THỂ THIẾU: trang {g} đang lọc sẵn theo {dump(loc)}, danh sách này có thể chỉ là một phần.')
    if any('json' in p for p in lists):
        return bo_json(ra,theo,lists,[u for u in dict.fromkeys(queue) if u not in seen],canh_bao)
    wanted = [u for u in details if u not in seen]
    pages = lay_chi_tiet(wanted[:6000],canh_bao)
    if la := khac_han(pages):
        canh_bao.append(f"CÓ THỂ THIẾU: {len(la)}/{len(pages)} trang chi tiết không có dữ liệu như các trang còn lại, ví dụ {la[0]['url']}: {la[0].get('chu','')[:200]!r}.")
    if con := [x for x in (thieu(p['url'],[p]) for p in pages if 'loi' not in p) if x.startswith('CÓ')]:
        canh_bao.append(f'CÓ THỂ THIẾU: {len(con)} trang chi tiết có bảng con nhiều trang, ví dụ: {con[0]}')
    files = dinh_kem(lists+pages)
    for p in lists+pages:
        rows = link_dong(p)
        if 'link' in p:
            p['link'] = [x for x in p['link'] if x[1] not in rows]
        for k in ('menu','tep_html','form','ma','tiep','goc','goc_hoi','o_ngoai','ma_nhung','khung'):
            p.pop(k,None)
    Path(ra).parent.mkdir(parents=True,exist_ok=True)
    Path(ra).write_text(dump(dict(trang=lists,chi_tiet=pages)),'utf8')
    bad = [p for p in lists+pages if 'loi' in p]
    khoa_them = [f'{k}: {y}' for k,y in (('o_nhap','{nhãn: giá trị đang hiện trong ô nhập}'),('json_nhung','{dữ liệu JSON đặt sẵn trong trang}'),('anh','[[chú thích, địa chỉ]]')) if any(k in p for p in lists+pages)]
    lines = [f"Đã ghi {ra}: {{\"trang\": [{len(lists)} trang danh sách], \"chi_tiet\": [{len(pages)} trang chi tiết]}}, "
             f"{sum(len(b['dong']) for p in lists for b in p.get('bang',[]))} dòng bảng ở các trang danh sách, {len(bad)} trang lỗi.",
             *canh_bao, 'Mỗi trang là {url, tieu_de, thong_tin: {nhãn: giá trị}, chu, bang: [{cot, dong: [{cột: giá trị, _link}]}], link'+''.join(', '+x for x in khoa_them)+'}.']
    if left := [u for u in dict.fromkeys(queue) if u not in seen]:
        lines.append(f'CHƯA HẾT DANH SÁCH: còn trang chưa tải, bắt đầu từ {left[0]}. Gọi lại với địa chỉ này và tên tệp khác.')
    if len(wanted)>6000:
        lines.append(f'MỚI TẢI 6000/{len(wanted)} trang chi tiết.')
    if not pages and theo:
        lines.append(f'CHƯA TẢI trang chi tiết nào: không có liên kết nào chứa {theo!r}.')
    lines += [f"Lỗi {p['url']}: {p['loi']}"[:300] for p in bad[:5]]
    for name,p in (('Trang danh sách đầu',lists[0] if lists else {}),('Trang chi tiết đầu',pages[0] if pages else {})):
        p = dict(p,bang=[dict(b,dong=b['dong'][:1]) for b in p.get('bang',[])],link=p.get('link',[])[:3]) if p else p
        if p:
            lines.append(f'{name}: '+dump(p)[:1500])
    return '\n'.join(lines)+files


def mau(s):
    """Thay phần có chữ số trong đường dẫn để gộp các địa chỉ cùng dạng."""
    return re.sub(r'(?<=[/=])[^/=&?]*\d[^/=&?]*','<...>',s)


def ghi_form(p):
    """Nhớ một mẫu cho mỗi dạng biểu mẫu POST đã thấy, để bước quyết biết gửi vào đâu."""
    for f in p.get('form',[]):
        if f['method']=='post':
            ten = sorted({re.sub(r'\d+','#',d['ten'] or '') for d in f['truong']}) + sorted({(re.sub(r'\d+','#',f"{d['ten'] or ''}|{d.get('chu') or ''}|{d['gia_tri'] or ''}"),mau(d.get('formaction') or '')) for d in f['nut']})
            name = hashlib.sha256(dump([mau(urlsplit(p['url']).path),mau(f['action']),ten]).encode()).hexdigest()[:16]
            (WEB/'form').mkdir(parents=True,exist_ok=True)
            try:
                with (WEB/'form'/(name+'.json')).open('x',encoding='utf8') as o:
                    o.write(dump(dict(trang=p['url'],**f)))
            except FileExistsError:
                pass


def form_da_thay():
    lines = []
    for path in sorted((WEB/'form').glob('*.json'),key=lambda x:x.stat().st_mtime):
        f = json.loads(path.read_text('utf8'))
        lines.append(f"Trang {f['trang']} có biểu mẫu POST action={f['action']!r}")
        # Bảng sửa hàng loạt có hàng trăm ô cùng dạng gia[SP001], hay một ô chọn cho từng dòng: nêu vài ô đầu rồi đếm.
        nhom = defaultdict(list)
        for d in f['truong']+f['nut']:
            nhom[re.sub(r'\[[^\]]+\]|\d+','#',d.get('ten') or d.get('chu') or ''),d.get('loai'),dump(d.get('chon'))].append(d)
        for ds in nhom.values():
            khac_ten = len({d.get('ten') for d in ds})==len(ds)
            in_het = len(ds)<=(4 if khac_ten else 40)
            for d in ds if in_het else ds[:2 if khac_ten else 40]:
                d = {k:v for k,v in d.items() if v not in (None,'')}
                if len(d.get('chon',[]))>40:
                    d['chon'] = d['chon'][:40]+[f"... {len(d['chon'])} lựa chọn"]
                lines.append('  '+dump(d))
            if not in_het:
                lines.append(f"  ... {len(ds)} ô cùng dạng, ô cuối {dump({k:ds[-1].get(k) for k in ('ten','gia_tri')})}")
    lines += [x['gui'] for x in da_biet_api().values() if x.get('gui')]
    return '\n'.join(lines)


def lay_nhieu(urls, luong=12):
    def one(url):
        if not con_gio():
            return dict(url=url,loi=HET_GIO)
        try:
            return lay(url)
        except Exception as exc:
            return dict(url=url,loi=str(exc))
    with ThreadPoolExecutor(luong) as pool:
        return list(pool.map(one,urls))


def cut(lines, limit):
    lines = '\n'.join(lines).splitlines()
    size = sum(len(s)+1 for s in lines)-1
    omitted = 0
    while lines and size + (len(f'\n… bỏ {omitted} dòng, đọc đủ trong tệp JSON của trang') if omitted else 0) > limit:
        size -= len(lines.pop())+1
        omitted += 1
    if omitted:
        lines.append(f'… bỏ {omitted} dòng, đọc đủ trong tệp JSON của trang')
    return '\n'.join(lines)[:limit]


def ke_form(fs):
    return [x for f in fs for x in (f"Form {f['method'].upper()} {f['action']}",*map(dump,f['truong']+f['nut']))]


def xem(trang, dai=2500):
    p = trang
    lines = [f"{p.get('ma','')} {p['url']} {p.get('tieu_de','')}"]
    for k in ('loi','tep','json','canh_bao'):
        if k in p:
            lines.append(json.dumps(p[k],ensure_ascii=False,indent=1))
    lines.extend(f'Menu {name} {href}' for name,href in p.get('menu',[]))
    chu = p.get('chu','')
    if len(chu)>dai//2 and (p.get('bang') or p.get('form') or p.get('link')):
        chu = cut(chu.splitlines(),dai//2)
    lines.append(chu)
    if p.get('o_ngoai'):
        lines.append('Ô nhập trên trang: '+dump(p['o_ngoai'])[:dai//3])
    for ten,data in p.get('json_nhung',{}).items():
        lines.append(f'Dữ liệu JSON đặt sẵn trong trang, khóa json_nhung[{ten!r}]: '+dump(data)[:dai//4])
    for b in p.get('bang',[]):
        rows = b['dong']
        du = [*map(dump,rows)]
        ngan = len(rows)<=4 or sum(map(len,du))<=dai*.6  # bảng ngắn thì hiện đủ
        lines.append(f"Bảng {len(rows)} dòng{'' if ngan else ', hiện 3 dòng đầu và dòng cuối, đủ trong tệp JSON'}: "+' | '.join(b['cot']))
        lines.extend(du if ngan else du[:3]+du[-1:])
        lines.extend('Dòng tổng ở chân bảng: '+dump(r) for r in b.get('cuoi',[]))
        for col in b['cot'] if not ngan or len(rows)<=4 else []:
            vals = list(dict.fromkeys(r[col] for r in rows if r.get(col)))
            if 0 < len(vals) <= 12 and any(re.search(r'[^\W\d_]',v) for v in vals):
                lines.append(col+': '+', '.join(vals))
    lines.extend(ke_form(p.get('form',[])))
    groups = defaultdict(list)
    for name,href in p.get('link',[]):
        pattern = re.sub(r'(?<=/)[\d]+(?=/|$|\?)|(?<==)\d+', '<...>',href)
        groups[pattern].append(f'{name} {href}')
    for key,items in groups.items():
        lines.append(items[0] if len(items)==1 else f'{key} ×{len(items)}, ví dụ {items[0]}')
    return cut(hide('\n'.join(lines)).splitlines(),dai)


def values(v):
    # Chương trình tính ra 1200000.0 hay True: biểu mẫu cần 1200000 và true.
    chu = lambda x: ('false','true')[x] if isinstance(x,bool) else str(int(x)) if isinstance(x,float) and x.is_integer() else str(x)
    return [] if v is None else [chu(x) for x in (v if isinstance(v,(list,tuple)) else [v])]


def buttons(f):
    return [d for d in f['nut'] if d['loai']=='submit' and not d.get('disabled')]


def trang_ve(path):
    """Trang ứng dụng trả về sau một việc đã gửi. Biểu mẫu của bước sau có khi chỉ nằm ở đó, mở địa chỉ thì không thấy lại."""
    if not str(path).startswith(str(WEB)):
        return None
    with SO.open('a+',encoding='utf8') as f:
        url = next((r['url'] for r in latest(f).values() if r.get('trang_ve')==path),None)
    if not url:
        raise ValueError(f'{path} không phải trang trả về của lần gửi gần nhất. Ghi đúng đường dẫn đã nêu lúc chốt, hoặc địa chỉ trang trên ứng dụng')
    return dict(page(giai_ma(Path(path).read_bytes()),True,url),url=url)


def prepare_form(job, req, errors):
    p = trang_ve(job['trang'])
    req['da_luu'] = job['trang'] if p else ''  # mỗi trang trả về là của riêng một việc: cùng nội dung mà khác trang thì là hai việc
    p = p or request(absolute(job['trang']), visible=True)
    base = p['url']
    data, files = job.get('truong') or {}, req['tep']
    names = set(data) | set(files)
    dong = {str(x) for x in values(job.get('truong_dong'))}  # trường do JavaScript của trang thêm hay điền, HTML gốc không có
    mau_dong = lambda f: {re.sub(r'\d+','#',d['ten'] or '') for d in f['truong'] if re.search(r'\[\d+\]|[._-]\d+(?:$|[._-])',d['ten'] or '')}  # items[0][ma] có sẵn thì items[1][ma] là dòng thêm
    du = lambda f: all(x in {d['ten'] for d in f['truong']+buttons(f)} or re.sub(r'\d+','#',x) in mau_dong(f) for x in names-dong)
    goi = lambda x: clean(str(x or '')).lower()
    candidates = []
    for f in p.get('form',[]):
        if f['method'] != 'post':
            continue
        if 'action' in job:
            if urljoin(base,job['action']) not in {urljoin(base,f['action']),*(urljoin(base,d['formaction']) for d in buttons(f) if d.get('formaction'))}:
                continue
        elif not du(f):
            continue
        candidates.append(f)
    post = [f for f in p.get('form',[]) if f['method']=='post']
    if not candidates and 'action' not in job and len(post)==1:  # chỉ có một biểu mẫu thì báo trường sai, có ích hơn là báo không thấy biểu mẫu
        candidates = post
    if len(candidates)>1:  # bảng có biểu mẫu ở từng dòng: giá trị trường ẩn nêu trong việc cho biết dòng nào
        an = lambda f: {d['ten']:values(d['gia_tri']) for d in f['truong'] if (d['loai']=='hidden' or d.get('readonly')) and d['ten'] and not MA_PHIEN.search(d['ten'])}
        candidates = [f for f in candidates if all(v==values(data[k]) for k,v in an(f).items() if k in data)] or candidates
        if len(candidates)>1:  # cùng đích mà khác trường: lấy biểu mẫu có đủ các trường việc này nêu
            candidates = [f for f in candidates if du(f)] or candidates
        # Hai biểu mẫu chỉ có nút của cùng một đối tượng, như Xác nhận và Sửa lại. Khác đối tượng thì việc phải nói rõ đối tượng nào:
        # phiếu cần duyệt vừa có người duyệt, nút bị khóa hay đổi chữ, thì không được chọn sang phiếu khác.
        if len(candidates)>1 and job.get('nut') and len({dump(an(f)) for f in candidates})==1:
            candidates = [f for f in candidates if any(goi(job['nut'])==goi(d.get('chu',d['gia_tri'])) for d in f['nut'])] or candidates
        if len(candidates)>1:
            raise ValueError(f"Có {len(candidates)} form POST hợp action và trường {sorted(names)}. Thêm trường ẩn để chọn đúng một, ví dụ {dump([an(f) for f in candidates[:4]])}")
    if len(candidates)!=1:
        raise ValueError(f"Có {len(candidates)} form POST hợp action và trường {sorted(names)}. Các biểu mẫu POST trên trang: {dump([[urljoin(base,f['action']),sorted({d['ten'] for d in f['truong'] if d['ten']})[:15]] for f in post[:4]])}")
    f = candidates[0]
    if req['da_luu']:
        khuon = lambda x: (re.sub(r'\d+', '#', x['action']), {d['ten'] for d in x['truong']})
        if list(map(khuon, post)).count(khuon(f)) == 1:
            req['tu_trang'] = req['da_luu']
    for d in f['truong']:  # trang đã đổi: biểu mẫu còn lại là của đối tượng khác
        ten, cu = d['ten'] or '', values(d['gia_tri'])
        if d['loai']!='hidden' or not any(cu) or MOT_LAN.search(ten) or ten in dong or not (
                DINH_DANH.search(ten) or MA_SO.fullmatch(cu[0]) and not THEM_KHI_HOI.search(ten)):
            continue
        if ten not in data:
            req['danh'][ten] = cu
        elif cu!=values(data[ten]) and not any(e['ten']==ten and e['loai'] in ('checkbox','radio') for e in f['truong']):
            errors.append(f'{ten}: trang đang là {cu[0]}, việc này nêu {(values(data[ten]) or [""])[0]}. Biểu mẫu này là của đối tượng khác, xem lại trang. '
                          f'Trường này do người dùng chọn qua JavaScript thì thêm "truong_dong": [{dump(ten)}] vào việc')
    toi = lambda d: urldefrag(urljoin(base,d.get('formaction') or f['action'])).url
    dich, nut = {toi(d) for d in buttons(f)}, buttons(f)
    if job.get('nut'):
        nut = [d for d in nut if goi(job['nut']) in (goi(d.get('chu')),goi(d['gia_tri']),goi(d['nhan']))]
    else:
        if nut and 'action' in job:
            nut = [d for d in nut if toi(d)==urldefrag(urljoin(base,job['action'])).url]
        nut = [d for d in nut if d['ten'] in data and d['gia_tri'] in values(data[d['ten']])] or nut
    # Hai nút khác đích, khác trường gửi kèm là hai quyết định khác nhau: phải nói rõ bấm nút nào, không gửi thiếu.
    # Nút gửi bằng JavaScript, hoặc nút khóa chờ điền xong mới mở: việc này có điền vào ô đang trống.
    dien = any(d['ten'] in data and d['loai']!='hidden' and not d.get('readonly') and not d.get('disabled') and not any(values(d['gia_tri'])) for d in f['truong'])
    qua_js = any((d['loai']=='button' or dien) and (dien or not d.get('disabled')) and goi(job.get('nut'))==goi(d.get('chu') or d['gia_tri']) for d in f['nut'])
    if (buttons(f) or job.get('nut') and not qua_js) and (not nut or len({(toi(d),d['ten'] and (d['ten'],d['gia_tri'])) for d in nut})>1):
        raise ValueError(('Không có nút '+dump(job['nut']) if job.get('nut') and not nut else 'Biểu mẫu có nhiều nút khác nhau')+
                         ', nêu "nut": chữ trên nút cần bấm. Các nút: '+dump([[d.get('chu') or d['gia_tri'],toi(d)] for d in buttons(f)]))
    req.update(method='POST',url=toi(nut[0]) if nut else urldefrag(urljoin(base,f['action'])).url,
               truoc=p.get('chu',''),truoc_an=p.get('an',[]),enctype=f['enctype'],trang=base,form_cu=p['form'])
    groups = defaultdict(list)
    mo = {d.get('nhom_khoa') for d in f['truong'] if d['ten'] in names}|{None}  # việc nêu ô trong nhóm khóa hay dòng mẫu: JavaScript đã mở nhóm đó
    for d in f['truong']:
        if d['ten'] and not d.get('disabled') and d.get('nhom_khoa') in mo:
            groups[d['ten']].append(d)
    for d in nut[:1]:
        if d['ten']:
            groups[d['ten']].append(d)
    for name in names - groups.keys():
        if name in dong or re.sub(r'\d+','#',name) in mau_dong(f):
            if name in data:
                req['truong'][name] = data[name]
                req['doi'].append(f'{name}: trường thêm, không có sẵn trong HTML')
        else:
            errors.append(f'{name}: trường không có hoặc bị vô hiệu. Các trường: {", ".join(list(groups)[:30])}. Trường do JavaScript của trang thêm vào thì nêu trong "truong_dong": [tên trường]')
    for name, fields in groups.items():
        types = {d['loai'] for d in fields}
        required = any(d.get('required') for d in fields)
        if 'file' in types:
            if name in data or (required and name not in files):
                errors.append(f'{name}: cần tệp')
            continue
        if name in files:
            errors.append(f'{name}: không phải trường tệp')
        defaults, options = [], []
        for d in fields:
            if d['loai']=='hidden' and types&{'radio','checkbox'}:  # cặp ô ẩn 0 và ô chọn 1: gửi 0 là bỏ chọn
                options.append([d['gia_tri'],None])
            if d['loai'] in ('radio','checkbox','submit'):
                options.append([d['gia_tri'],d['nhan'] or d.get('chu')])
                if not d.get('checked') and d['loai']!='submit':
                    continue
            defaults.extend(values(d['gia_tri']))
            options.extend(d.get('chon',[]))
        req['nhan'] += [str(label) for x,label in options if label and x in values(data.get(name))]
        vals = values(data[name]) if name in data else defaults
        if isinstance(data.get(name),bool) and 'checkbox' in types:
            vals = [d['gia_tri'] for d in fields if d['loai']=='checkbox'] if data[name] else [d['gia_tri'] for d in fields if d['loai']=='hidden']
        if len(vals)>1 and ('radio' in types or (len(fields)==1 and not fields[0].get('multiple'))) and not name.endswith('[]') and name not in dong:
            errors.append(f'{name}: chỉ nhận một giá trị')
        if name in data and (options or 'select' in types) and name not in dong:
            for i,v in enumerate(vals):
                if any(v==x for x,_ in options):
                    continue
                matches = [x for x,label in options if label==v]
                if len(matches)==1:
                    vals[i] = matches[0]
                    req['doi'].append(f'{name}: {v} thành {vals[i]}')
                else:
                    errors.append(f'{name}: lựa chọn không hợp lệ {v}. Chọn một trong: {dump([x if x==(l or x) else [x,l] for x,l in options[:20]])}'
                                  +(f' và {len(options)-20} giá trị nữa' if len(options)>20 else '')
                                  +('. Danh sách do JavaScript nạp thêm thì nêu trường trong "truong_dong"' if 'select' in types else ''))
        if required and not any(vals):
            errors.append(f'{name}: bắt buộc'+(f'. Chọn một trong: {dump(options[:20])}' if options else ''))
        for d in fields:
            if d.get('readonly') and vals!=defaults:
                errors.append(f'{name}: chỉ đọc')
            if str(d.get('maxlength')).isdigit() and any(len(x)>int(d['maxlength']) for x in vals):
                errors.append(f"{name}: dài {max(map(len,vals))} ký tự, chỉ được {d['maxlength']}")
            if d['loai']=='checkbox' and d.get('required') and d['gia_tri'] not in vals:
                errors.append(f'{name}: phải chọn {d["gia_tri"]}')
        if types=={'hidden'} and MA_PHIEN.search(name):
            req['an'].append(name)
        if vals:
            req['truong'][name] = vals[0] if len(vals)==1 else vals


CAC_KHOA = {'ma','trang','action','truong','nut','tep','json','url','method','gui_lai','lap_lai','truong_dong','headers'}


def chuan_bi(viec):
    errors = []
    data, tep, dau = (viec.get(k) or {} for k in ('truong','tep','headers'))
    req = dict(truong={},tep={},danh={},an=[],doi=[],nhan=[],truoc='',neu=[],dau={})
    try:
        if viec.get('ma') in (None,''):
            raise ValueError('Thiếu ma')
        if not all(isinstance(x,dict) for x in (data,tep,dau)):
            raise ValueError('truong, tep, headers phải là object {"tên": "giá trị"}')
        if la := [k for k in viec if k not in CAC_KHOA and isinstance(viec[k],(dict,list))]:
            raise ValueError(f'Không có khóa {", ".join(la)}. Nội dung biểu mẫu để ở truong, JSON để ở json, tệp để ở tep')
        req['tep'] = {k:values(v) for k,v in tep.items()}
        req['neu'] = [k for k in data if not re.search('csrf|xsrf|nonce',k,re.I)]
        req['dau'] = {str(k):str(v) for k,v in dau.items() if not re.fullmatch('host|cookie|content-.*|transfer-encoding|connection',str(k),re.I)}
        if 'trang' in viec:
            if viec.get('json') is not None:
                raise ValueError('Form không nhận JSON')
            prepare_form(viec,req,errors)
        else:
            if not (viec.get('url') or viec.get('action')):
                raise ValueError('Thiếu địa chỉ. Biểu mẫu thì nêu trang (địa chỉ trang có biểu mẫu) và action, API thì nêu method, url và json')
            req.update(method=str(viec.get('method') or 'POST').upper(),url=absolute(viec.get('url') or viec['action']))
            if viec.get('json') is not None:
                if data or tep:
                    raise ValueError('Không ghép JSON với trường hoặc tệp')
                req['json'] = viec['json']
            else:
                req['truong'] = {k:values(v) for k,v in data.items()}
        origin(req['url'])
        if not re.fullmatch('[A-Z]+',req['method']):
            raise ValueError('Method không hợp lệ')
        errors += [f'Không thấy tệp {p}' for ps in req['tep'].values() for p in ps if not Path(p).is_file()]
    except Exception as exc:
        errors.append(str(exc) or type(exc).__name__)
    return req, errors


def digest(data):
    return hashlib.sha256(data).hexdigest()


def bam_tep(r):
    return [[k,Path(p).name,digest(Path(p).read_bytes())] for k,ps in r['tep'].items() for p in ps]


def khoa_khai(job, r):
    """Khóa của nguyên lời khai việc, kể cả ma."""
    return digest(dump([{k:v for k,v in job.items() if k!='gui_lai'},bam_tep(r)]).encode())


def khoa_neu(job, r):
    """Khóa theo những gì việc nêu ra và đối tượng mà trang đang mở. Số phiên bản, giờ do trang tự điền đổi sau mỗi lần tải nên không tính."""
    trang = job.get('trang')
    # Mở bằng trang đã lưu hay bằng địa chỉ thật thì vẫn là một biểu mẫu. Còn hai địa chỉ cùng dẫn về một trang (chọn kho A, kho B) là hai việc.
    if r.get('da_luu') and (r['danh'] or any(DINH_DANH.search(k) and v for k,v in (job.get('truong') or {}).items())):
        trang = r['trang']
    return digest(dump([r['method'],r['url'],trang,job.get('nut'),r.get('json'),{k:r['truong'].get(k) for k in sorted(job.get('truong') or {})},
                        r['danh'],bam_tep(r),job['ma'] if job.get('lap_lai') else '']).encode())


def chi_muc(rows):
    return {(k,str(row[k])):row for k in ('ma','khoa_neu','khoa') for row in rows if row.get(k)}


def viec_cu(muc, job, r, key):
    """Lần gửi trước của chính việc này: cùng nội dung, hoặc cùng ma và lời khai y nguyên."""
    cung = muc.get(('ma',str(job.get('ma'))))
    return muc.get(('khoa',key)) or muc.get(('khoa_neu',khoa_neu(job,r))) or (cung if cung and cung.get('khai')==khoa_khai(job,r) else None)


def doi_khac(job, r, cu):
    """Các trường ẩn định danh nay khác cu. Tải lại mà giá trị lại đổi nữa thì đó là mã một lần, không phải đối tượng khác."""
    khac = [k for k,v in (cu or {}).items() if r['danh'].get(k)!=v]
    if khac:
        lai = chuan_bi(job)[0]['danh']
        khac = [k for k in khac if lai.get(k)==r['danh'].get(k)]
    return khac


def thu(ds):
    result, keys, names, muc, kiem = [], {}, set(), chi_muc(so()), {}
    with ThreadPoolExecutor(8) as pool:  # mới chỉ tải trang để đối chiếu
        ready = list(pool.map(chuan_bi,ds))
    for job,(r,errors) in zip(ds,ready):
        key = neu = None
        if job.get('ma') in names:
            errors.append('trùng ma với việc khác trong mảng, đặt tên riêng cho từng việc')
        names.add(job.get('ma'))
        if not errors:
            try:
                key, neu = encode(r,job)[0], khoa_neu(job,r)
                kiem[khoa_khai(job,r)] = r['danh']
                if key in keys:
                    errors.append(f'trùng hoàn toàn với việc {keys[key]}. Đề thật sự cần hai lần giống hệt nhau thì thêm "lap_lai": true vào việc này')
                keys[key] = job.get('ma')
                cu = viec_cu(muc,job,r,key)
                if dang_cho(cu,job) or dang_cho(muc.get(('ma',str(job.get('ma')))),job):
                    errors.append(CHUA_RO)
                elif cu and cu['trang_thai']=='DA_GUI' and not khai_moi(cu,job):
                    if doi_khac(job,r,cu.get('danh')):
                        errors.append(f"việc này đã gửi cho {dump(cu['danh'])}, giờ trang đang mở {dump(r['danh'])}. Là việc mới cho đối tượng này thì đặt ma khác, là việc cũ thì bỏ khỏi mảng")
                    else:
                        r['doi'].append(f"giống hệt việc {cu.get('ma')} đã gửi ở lần trước nên sẽ bỏ qua")
            except Exception as exc:
                errors.append(str(exc) or type(exc).__name__)
        body = r.get('json',r['truong'])
        result.append(dict(ma=job.get('ma'),ok=not errors,khoa=key,khoa_neu=neu,loi=errors,doi=r['doi'],
                           url=r.get('url'),method=r.get('method'),than=hide(dump(body))[:600],tep=r['tep'],tu_trang=r.get('tu_trang')))
    KIEM.parent.mkdir(parents=True,exist_ok=True)
    KIEM.write_text(dump(kiem),'utf8')
    return result


def khai_moi(cu, job):
    """Việc có lời khai mới là đã xem lại ứng dụng. Mỗi lời khai chỉ dùng cho một lần gửi."""
    khai = str(job.get('gui_lai') or '').strip()
    return bool(khai) and khai!=(cu or {}).get('gui_lai')


def dang_cho(cu, job):
    """Lần gửi trước của cùng việc này chưa rõ kết quả và chưa có lời khai mới."""
    return bool(cu) and cu['trang_thai'] in ('KHONG_RO','CHO') and not khai_moi(cu,job)


def encode(r, job=()):
    fields = {k:values(v) for k,v in r['truong'].items()}
    files = [(k,Path(p).name,Path(p).read_bytes()) for k,ps in r['tep'].items() for p in ps]
    stable = {k:v for k,v in fields.items() if k not in r['an'] or k in r['neu']}
    p = urlsplit(r['url'])
    target = [origin(r['url']),p.path or '/',p.query]
    key = digest(dump([r['method'],target,'json' in r,r.get('json'),stable,bam_tep(r),job['ma'] if job and job.get('lap_lai') else r.get('da_luu','')]).encode())
    if 'json' in r:
        return key,dump(r['json']).encode(),'application/json'
    if not fields and not files and 'enctype' not in r:  # API không cần thân
        return key,b'',None
    if not files and r.get('enctype')!='multipart/form-data':
        return key,urlencode(fields,doseq=True).encode(),'application/x-www-form-urlencoded'
    boundary = uuid.uuid4().hex
    parts = []
    def part(k,v,filename=None):
        if re.search(r'[\r\n"]',k+(filename or '')):
            raise ValueError('Tên trường hoặc tên tệp không hợp lệ')
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"'
        if filename:
            header += f'; filename="{filename}"\r\nContent-Type: {mimetypes.guess_type(filename)[0] or "application/octet-stream"}'
        parts.extend([(header+'\r\n\r\n').encode(),v,b'\r\n'])
    for k,vs in fields.items():
        for v in vs:
            part(k,v.encode())
    for k,n,b in files:
        part(k,b,n)
    parts.append(f'--{boundary}--\r\n'.encode())
    return key,b''.join(parts),'multipart/form-data; boundary='+boundary


def latest(f):
    f.seek(0)
    return {row['khoa']:row for row in map(json.loads,f)}


def so():
    with SO.open('a+',encoding='utf8') as f:
        fcntl.flock(f,fcntl.LOCK_SH)
        return list(latest(f).values())


def ghi_ngo(ds):
    """Ghi kết luận của người đọc câu trả lời vào sổ, để lần sau gặp lại đúng việc này vẫn biết là chưa chắc."""
    with SO.open('a+',encoding='utf8') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        cu = latest(f)
        for x in ds:
            if x.get('khoa') in cu:
                f.write(dump(dict(cu[x['khoa']],ngo=x.get('ngo','')))+'\n')
    return True


def record(f,row,status):
    row['trang_thai'], row['luc'] = status, time.time()
    f.write(dump(row)+'\n')
    f.flush()
    os.fsync(f.fileno())


CHUA_RO = ('lần trước đã gửi mà không rõ kết quả, có thể đã có hiệu lực. Xem lại trạng thái trên ứng dụng bằng xem: chưa có hiệu lực thì thêm '
           '"gui_lai": "đã xem gì, thấy gì" vào việc này, có rồi thì bỏ việc này khỏi mảng')
CHO_DOC = 'chờ đọc câu trả lời của việc trước'  # harness đọc xong mà thấy ổn thì tự gửi tiếp
YES = re.compile(r'x[aá]c[\s_-]*nh[aậ]n|đồng ý|dong[\s_-]*y|chắc chắn|tiếp tục|confirm|proceed|\b(?:ok|yes)\b',re.I)
CON_BUOC = re.compile(YES.pattern+r'|hoàn (?:tất|thành)|kết thúc|chốt|nộp|tiếp theo|bước (?:sau|tiếp|\d)|finish|complete|submit|next|finali[sz]e',re.I)  # chỉ để cảnh báo, không tự bấm
TROUBLE = re.compile(r'(?<!hàng )(?<!phẩm )(?<!bị )\blỗi\b|không (?:(?:lưu|ghi|gửi) được|thể|hợp lệ|thành công|được phép|tìm thấy|đủ|có quyền|khớp|tồn tại)|chưa (?:được )?(?:lưu|gửi|ghi)|'
                     r'chưa đăng nhập|thất bại|bắt buộc|vui lòng|hết hạn|vượt (?:quá|hạn|tồn|mức|định|số|giới)|trước đó|đã tồn tại|bị từ chối|'
                     r'\b(?:error|invalid|failed|failure|denied|forbidden|required|rejected|expired|exceed\w*)\b',re.I)
THEM_KHI_HOI = re.compile(r'(?:^|_|-)(?:chac|sure|force|agree|accept|buoc|step|rev|version|token|time|luc)(?:$|_|-)|csrf|xsrf|nonce',re.I)
MOT_LAN = re.compile(r'csrf|xsrf|nonce|authenticity|idem|request|submi|session|phien|trace|build|verif|signature|checksum|hash|etag|(?<![a-z])(?:form|anti)',re.I)  # đổi sau mỗi lần tải trang
DINH_DANH = re.compile(r'(?:^|_|-)(?:id|ma|code|key|so|sku|ref|uuid|step|buoc|stage)(?:$|_|-)|I[dD]$|(?:row|line|dong|item|record)[\w-]*token')
MA_SO = re.compile(r'[A-Za-zĐđ]{1,8}[-_/.]?\d[\w./-]{2,20}')  # giá trị trông như mã đối tượng, ví dụ PC-0102, dù tên trường là gì
MA_PHIEN = re.compile(r'csrf|xsrf|nonce|authenticity|^_*(?:form_?|request_?)?token$',re.I)  # không thuộc nội dung việc
TU_CHOI = re.compile(r'reject|refus|denied|decline|fail|error|invalid|từ[\s_-]*chối|tu[\s_-]*choi|không[\s_-]*duyệt|bác',re.I)


def tu_choi(data, gui='', sau=2):
    """Ứng dụng nói thẳng trong JSON là không nhận. Chuỗi rỗng là không. gui là chữ của việc vừa gửi: ứng dụng chép lại nó thì không phải lỗi."""
    if not isinstance(data,dict):
        return ''
    xau, tot = [], False
    for k,v in data.items():
        chu = str(v).strip().lower()
        if re.fullmatch(r'ok|success|succeeded|saved|accepted|valid|thanh_?cong|hop_?le',k,re.I):
            tot = tot or v is True
            xau += [k]*(v is False or chu in ('0','false'))
        elif re.fullmatch(r'errors?|error_?(?:message|code)|loi',k,re.I) and v and chu not in ('0','none','null','false','ok','[]','{}') and chu not in gui:
            xau.append(k)
        elif re.fullmatch(r'status|result|trang_?thai|ket_?qua',k,re.I) and re.fullmatch(r'error|fail(?:ed|ure)?|loi|lỗi|that_?bai|thất bại',chu) and chu not in gui:
            xau.append(k)
    if xau and not tot:  # nói cả hai chiều thì để người đọc quyết
        noi = next((str(data[k]) for k in ('message','msg','detail','thong_bao','reason') if isinstance(data.get(k),str)),'')
        return ', '.join(f'{k} = {dump(data[k])[:150]}' for k in xau)+(f' ({noi})'[:300] if noi else '')
    return '' if tot or not sau else next(filter(None,(tu_choi(v,gui,sau-1) for v in data.values())),'')


def loi_gui(r):
    """Chữ của chính việc vừa gửi, gồm nhãn của lựa chọn: lý do 'Vượt hạn mức' hiện lại trên trang không phải là dấu hiệu lỗi."""
    return ' '.join([str(r.get('ma') or ''),r['url'],*chuoi(r.get('json')),dump(r.get('json')),*sum(map(values,r['truong'].values()),[]),*r.get('nhan',[])]).lower()


def trang_dang_nhap(p):
    """Bị đẩy về trang đăng nhập thay vì trang kết quả. Trang đổi mật khẩu cũng có ô mật khẩu nên phải xét cả chữ và địa chỉ."""
    for f in p.get('form',[]):
        o = [d['loai'] for d in f['truong'] if d['loai']!='hidden']
        chu = ' '.join([str(p.get('tieu_de') or ''),urlsplit(p.get('url') or '').path,*(d.get('chu') or str(d['gia_tri'] or '') for d in f['nut'])])
        if o.count('password')==1 and len(o)<=4 and re.search(r'đăng[\s_-]*nhập|dang[\s_-]*nhap|log[\s_-]*[io]n|sign[\s_-]*in',chu,re.I):
            return True
    return False


def bieu_mau_hoi(p, r):
    """Các biểu mẫu POST toàn trường ẩn trên trang trả về, kèm dữ liệu nó sẽ gửi. nguyen: mang nguyên các giá trị vừa gửi."""
    sent = {k:values(v) for k,v in r['truong'].items()}
    for f in p.get('form',[]):
        nut = buttons(f)
        if f['method']!='post' or not nut or any(d['loai']!='hidden' for d in f['truong']):
            continue
        data = defaultdict(list)
        for d in f['truong']:
            if d['ten']:
                data[d['ten']].extend(values(d['gia_tri']))
        yield f, nut, data, bool(sent) and all(k in data and (k in r['an'] or data[k]==v) for k,v in sent.items())


def dang_ngo(p, moi, gui='', r=None):
    """Dấu hiệu ứng dụng có thể chưa nhận việc dù mã HTTP là 200. Chuỗi rỗng là không có. gui là chữ của việc vừa gửi."""
    data = p.get('json')
    if why := tu_choi(data,gui):
        return why
    for k,v in data.items() if isinstance(data,dict) else []:
        if isinstance(v,str) and re.fullmatch(r'status|state|result|outcome|trang_?thai|ket_?qua',k,re.I) and TU_CHOI.search(v) and not TU_CHOI.search(gui):
            return f'{k} = {dump(v)[:150]}'
    if isinstance(data,(dict,list)):
        hop = [data] if isinstance(data,dict) else []  # kết quả hay được bọc thêm một lớp: {"success": true, "data": {"results": [...]}}
        hop += [v for x in hop for k,v in x.items() if isinstance(v,dict) and re.fullmatch(r'data|results?|response|payload|ket_?qua',k,re.I)]
        for x in hop:
            if isinstance(x.get('errors'),list) and any(x['errors']) and dump(x['errors']).lower() not in gui:
                return 'errors = '+dump(x['errors'])[:300]
        for v in [v for x in hop for v in x.values()] or [data]:  # làm theo lô: có dòng được dòng không
            if xau := [x for x in v if tu_choi(x,gui)] if isinstance(v,list) else []:
                return dump(xau)[:300]
            if p.get('ma')==207 and isinstance(v,list):
                for x in v:
                    if isinstance(x,dict) and re.fullmatch(r'[45]\d\d',str(x.get('status'))):
                        return dump(x)[:300]
        moi = '\n'.join(chuoi(data))  # tên khóa như "error": null không phải là lỗi
    for m in TROUBLE.finditer(moi):
        if re.sub(r'(?<=\w{4})ed$','',m[0].lower()) not in gui:
            return moi[max(0,m.start()-60):m.end()+90].replace('\n',' ')
    if any(d['loai']=='password' for f in p.get('form',[]) for d in f['truong']) and 'json' not in p:
        return 'trang trả về có ô mật khẩu, có thể là trang đăng nhập'
    return con_nut(p,r)[0]


def con_nut(p, r=None):
    """(nút mà ứng dụng có thể đang chờ bấm, nút đó có mang nguyên dữ liệu vừa gửi không). Mang nguyên thì gần như chắc là bước xác nhận."""
    for f,nut,data,nguyen in bieu_mau_hoi(p,r or dict(truong={},an=[])):
        for d in nut:
            if (CON_BUOC if nguyen else YES).search(d.get('chu') or str(d['gia_tri'] or '')):
                them = dict(data)|({d['ten']:d['gia_tri']} if d['ten'] else {})
                return f"trang trả về còn nút {d.get('chu') or d['gia_tri']!r}, có thể ứng dụng chờ bấm thêm. Nút này gửi POST tới {d.get('formaction') or f['action']} với {hide(dump(them))[:300]}", nguyen
    return '', False


def xac_nhan(p, r):
    # Trang trả về chỉ hỏi lại: biểu mẫu POST toàn trường ẩn, mang nguyên các giá trị vừa gửi và thêm ít nhất một trường,
    # có đúng một nút và nút hay tên trường nói rõ là xác nhận.
    sent = {k:values(v) for k,v in r['truong'].items()}
    found = []
    for f,nut,data,nguyen in bieu_mau_hoi(p,r):
        if not nguyen or len(nut)!=1:
            continue
        if nut[0]['ten']:  # nút cũng gửi đi một trường, ví dụ op=publish
            data[nut[0]['ten']] = values(nut[0]['gia_tri'])
        extra = {k:v for k,v in data.items() if k not in sent}
        words = ' '.join([nut[0].get('chu') or str(nut[0]['gia_tri'] or ''),*extra])
        to = urldefrag(urljoin(p['url'],nut[0].get('formaction') or f['action'])).url
        # Việc vừa gửi không phải việc hủy hay xóa mà nút lại hủy hay xóa thì đó là thao tác khác.
        asked = ' '.join([r['url'],str(r.get('ma') or ''),*sent,*sum(sent.values(),[])])
        other = HUY.search(phang(words+' '+to)) and not HUY.search(phang(asked))
        # Địa chỉ khác hoặc trường thêm vào không mang nghĩa xác nhận thì có thể là thao tác khác, ví dụ lưu nháp xong mời công bố.
        # Ca đó để người quyết xem, không tự bấm.
        a, b = urlsplit(r['url']), urlsplit(to)
        cung = a.query==b.query and re.fullmatch(re.escape(a.path.rstrip('/'))+r'(?:/[^/]*)?',b.path.rstrip('/')) and (a.path.rstrip('/')==b.path.rstrip('/') or YES.search(unquote(b.path)))
        hoi = lambda k,v: MOT_LAN.search(k) or v and all(YES.search(x) for x in v) or YES.search(k) and all(re.fullmatch(r'\d*|true|on|co|có',x,re.I) for x in v) or THEM_KHI_HOI.search(k) and all(re.fullmatch(r'[\d.:-]*|\S{16,}|true|on|co|có',x,re.I) or YES.search(x) for x in v)
        no = not cung or not all(hoi(k,v) for k,v in extra.items()) or re.search(r'hoàn tác|hoan[\s_-]*tac|undo|revert|quay lại|không|hủy bỏ',words,re.I)
        if extra and YES.search(words) and not no and not other:
            found.append((to, dict(data)))
    return found[0] if len(found)==1 and origin(found[0][0])==origin(r['url']) else None


HUY = re.compile(r'(?<!\w)(?:xoa|huy|delete|cancel\w*|remove)(?![^\W_])|(?<!\w)(?:dang[\s_-]*xuat|log[\s_-]*out|sign[\s_-]*out)',re.I)


def phang(s):
    """Chữ thường không dấu, để một mẫu tìm được cả 'Hủy', 'huỷ' và /huy."""
    return ''.join(c for c in unicodedata.normalize('NFD',unquote(s).replace('+',' ').replace('_',' ')) if not unicodedata.combining(c)).replace('đ','d').replace('Đ','D').lower()


def kieu(job, r):
    """Hai việc cùng kiểu là cùng một thao tác trên hai đối tượng khác nhau."""
    noi = r.get('json')
    return dump([r.get('method'),mau(urlsplit(r.get('url') or '').path),job.get('nut'),sorted(re.sub(r'\d+','#',str(k)) for k in (noi if isinstance(noi,dict) else r['truong']))])


def gui(ds, han=180, tin=()):
    """han: số giây được dùng. Hết giờ thì dừng ở ranh giới giữa hai việc, việc chưa tới lượt vẫn được nêu tên.

    Việc bị từ chối thì các việc cùng kiểu vẫn gửi tiếp vì chúng độc lập. Gặp việc khác kiểu thì dừng: bước sau như chốt sổ, gửi duyệt có thể
    dựa vào việc chưa thành. tin: các câu đáng ngờ mà người đọc đã xác nhận là vô hại, và mã các kiểu việc đã có câu như vậy."""
    da_kiem = json.loads(KIEM.read_text('utf8')) if KIEM.exists() else {}
    result, lan_nay, da_neu, bat_dau, vi = [], set(), set(), time.monotonic(), 'việc trước đó lỗi nên chưa tới lượt'
    hong, lien = {}, 0  # kiểu của việc chưa thành -> vì sao việc khác kiểu phải chờ
    con_doc = 15  # giây cho việc mở lại thứ vừa tạo, ứng dụng chậm thì nhường giờ cho các việc chưa gửi
    # Giữ khóa từ lúc đọc sổ tới lúc ghi kết quả cuối.
    with SO.open('a+',encoding='utf8') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        muc = chi_muc(latest(f).values())
        for job in ds:
            if result and time.monotonic()-bat_dau>han-TIMEOUT:
                vi = 'hết giờ nên chưa tới lượt'
                break
            r, errors = chuan_bi(job)
            for ten in [] if errors else doi_khac(job,r,da_kiem.get(khoa_khai(job,r))):
                errors.append(f"{ten}: lúc kiểm là {da_kiem[khoa_khai(job,r)][ten][0]}, giờ trang có {(r['danh'].get(ten) or ['(không còn)'])[0]}. Trang đã chuyển sang đối tượng khác, xem lại rồi nêu rõ trường này")
            loai = kieu(job,r)
            if not errors and hong and (loai not in hong or lien>=3):
                vi = next((x for x in hong.values() if x!=CHO_DOC),CHO_DOC)
                break
            row = dict(ma=job.get('ma'),url=r.get('url'),dich=r.get('url'),ma_http=None,moi='',trang_thai='CHUA_GUI')
            result.append(row)
            if errors:
                row['loi'] = errors
                break
            try:
                key,body,kind = encode(r,job)
            except Exception as exc:
                row['loi'] = str(exc)
                break
            row.update(khoa=key,khoa_neu=khoa_neu(job,r),khai=khoa_khai(job,r),danh=r['danh'])
            row['kieu'] = digest(loai.encode())[:16]
            if r.get('tu_trang'):
                row['tu_trang'] = r['tu_trang']  # việc này điền tiếp biểu mẫu trên trang trả về của việc trước
            r['ma'] = job.get('ma')
            # gui_lai là lời khai đã xem lại ứng dụng và việc chưa có hiệu lực. Trong cùng một lần gửi thì không ai kịp xem.
            cu = viec_cu(muc,job,r,key)
            if cu and cu['trang_thai']=='DA_GUI' and (key in lan_nay or not khai_moi(cu,job)):
                row.update(trang_thai='TRUNG',loi='đã gửi trước đó, trạng thái DA_GUI',ngo=cu.get('ngo',''))
                continue
            if dang_cho(cu,job) or dang_cho(muc.get(('ma',str(job.get('ma')))),job) or cu and key in lan_nay:
                row.update(trang_thai='TRUNG',loi=CHUA_RO)
                break
            if time.monotonic()-bat_dau>han-3:  # tải biểu mẫu đã ăn hết giờ
                row['loi'] = vi = 'hết giờ nên chưa tới lượt'
                break
            lan_nay.add(key)
            if khai := str(job.get('gui_lai') or (cu or {}).get('gui_lai') or '').strip():
                row['gui_lai'] = khai
            record(f,row,'CHO')
            muc.update(chi_muc([row]))
            try:
                p = request(r['url'],r['method'],body,kind,visible=True,dau=dict({'Referer':r.get('trang') or r['url']},**r['dau']))
            except LoiWeb as exc:
                row.update(ma_http=exc.ma,url=exc.url,loi=str(exc))
                # 5xx có thể đã ghi một phần. Lỗi ở trang được chuyển tới thì bản thân lần gửi đã được nhận.
                bi_bac = exc.ma<500 and urldefrag(exc.url).url==r['url']
                record(f,row,'HONG' if bi_bac else 'KHONG_RO')
                if not bi_bac or exc.ma in (401,403,429):  # phiên hỏng hay máy chủ hỏng thì việc nào cũng hỏng
                    break
                hong[loai], lien = f'việc {job.get("ma")} bị từ chối, việc này khác kiểu nên chờ xử lý xong mới gửi', lien+1
                continue
            except Exception as exc:
                row['loi'] = type(exc).__name__
                record(f,row,'KHONG_RO')
                break
            if tiep := xac_nhan(p,r):
                # Ứng dụng mới chỉ hỏi lại, việc chưa có hiệu lực. Bấm xác nhận là phần sau của cùng một việc.
                row['xac_nhan'] = 1
                try:
                    p = request(tiep[0],'POST',urlencode(tiep[1],doseq=True).encode(),'application/x-www-form-urlencoded',visible=True,dau={'Referer':p['url']})
                    if xac_nhan(p,r):
                        row['loi'] = 'đã bấm xác nhận mà ứng dụng vẫn hỏi lại'
                except Exception as exc:
                    row.update(ma_http=getattr(exc,'ma',None),loi='lỗi ở bước xác nhận: '+(str(exc) or type(exc).__name__))
            if 'loi' in row:
                # Chỉ mã 4xx mới chắc chắn là ứng dụng từ chối, lỗi khác thì việc có thể đã có hiệu lực.
                record(f,row,'HONG' if 400<=(row['ma_http'] or 0)<500 else 'KHONG_RO')
                break
            old = set(r['truoc'].splitlines())
            nut = lambda fs: dict.fromkeys(clean(str(d.get('chu') or d['gia_tri'] or '')) for x in fs for d in buttons(x))
            lines = (dump(p['json']) if 'json' in p else p.get('chu','')).splitlines()
            hien = {*r.get('truoc_an',[])}-{*p.get('an',[])}  # câu báo lỗi đặt sẵn trong trang, giờ mới hiện ra
            moi = '\n'.join(x for x in lines if x not in old or x in hien)
            if them := [x for x in nut(p.get('form',[])) if x and x not in nut(r.get('form_cu') or []) and x not in moi]:
                moi += f"\n[nút mới trên trang: {', '.join(them[:8])}]"
            if con_doc > 0:
                luc_doc = time.monotonic()
                moi += doc_lai(p,r)
                con_doc -= time.monotonic() - luc_doc
            moi = hide(moi.strip())
            if p.get('tep_html') and (ve := [x for x in p.get('form',[]) if x['method']=='post']):
                row['trang_ve'] = p['tep_html']
                dang = lambda x: (x['action'],[d['ten'] for d in x['truong']])
                ve = [x for x in ve if dang(x) not in map(dang,r.get('form_cu') or [])]
                if ve and (khuon := re.sub(r'\d+','#',dump(list(map(dang,ve))))) not in da_neu:  # chỉ kèm biểu mẫu mới hiện ra, các việc cùng khuôn thì một lần
                    da_neu.add(khuon)
                    row['form_ve'] = cut(hide('\n'.join(ke_form(ve))).splitlines(),1500)
            row.update(ma_http=p['ma'],url=p['url'],moi=moi if len(moi)<=1500 else f'{moi[:900]}\n[... bỏ {len(moi)-1400} ký tự ...]\n{moi[-500:]}')
            if trang_dang_nhap(p) and not trang_dang_nhap(dict(p,url=r['url'],form=r.get('form_cu') or [])):
                row['loi'] = 'bị đẩy về trang đăng nhập, việc chưa được nhận'
                record(f,row,'TU_CHOI')
                vi = 'phiên đăng nhập không còn dùng được nên chưa gửi tiếp'
                break
            chu = loi_gui(r)
            if why := tu_choi(p.get('json'),chu):
                row['loi'] = 'ứng dụng từ chối: '+why
                record(f,row,'TU_CHOI')
                hong[loai], lien = f'việc {job.get("ma")} bị từ chối, việc này khác kiểu nên chờ xử lý xong mới gửi', lien+1
                continue
            row['ngo'] = dang_ngo(p,moi,chu,r)
            if con_nut(p,r)[1]:
                row['cung'] = 1  # người đọc câu trả lời không được tự xóa cảnh báo này
            la = bool(row['ngo']) and gon(row['ngo']) not in tin
            lien = lien+1 if la and row['kieu'] not in tin else 0  # kiểu đã đọc rồi thì gửi hết các việc cùng kiểu, việc khác kiểu vẫn chờ đọc
            if la:
                hong.setdefault(loai,CHO_DOC)
            record(f,row,'DA_GUI')
    for row in result:
        row.setdefault('luc',time.time())
    for job in ds[len(result):]:
        try:
            dich = absolute(job.get('url') or job.get('action') or job.get('trang'))
        except Exception:
            dich = None
        result.append(dict(ma=job.get('ma'),luc=time.time(),url=dich,ma_http=None,moi='',trang_thai='CHUA_GUI',loi=vi,than=hide(dump(job.get('json',job.get('truong') or {})))[:300]))
    return result


def doc_lai(p, r):
    """API chỉ trả về mã của đối tượng vừa tạo: mở lại chính nó xem còn phần nào trống, ví dụ đơn hàng chưa có dòng nào."""
    data = p.get('json') if r['method']=='POST' and isinstance(p.get('json'),dict) else {}
    data = data['data'] if isinstance(data.get('data'),dict) else data
    trong = lambda x: [k for k,v in x.items() if v==[]]+[k for v in x.values() if isinstance(v,dict) for k in trong(v)]
    for k,v in data.items():
        if re.fullmatch(r'id|\w+_id|\w+Id|ma|ma_\w+|code|so',k) and re.fullmatch(r'[\w.-]{1,40}',str(v)) and str(v) not in r['url']:
            try:
                q = request(r['url'].split('?')[0].rstrip('/')+'/'+str(v),visible=True).get('json')
            except Exception:
                return ''
            return f"\n[mở lại {v}: {', '.join(trong(q)[:8])} đang trống]" if isinstance(q,dict) and trong(q) else ''
    return ''


def gon(s):
    return re.sub(r'\d+','#',str(s))[:300]


DOC_BANG_POST = re.compile(r'search|query|graphql|find|filter|list|lookup|report|preview|tim|tra[-_]?cuu|loc|danh[-_]?sach|thong[-_]?ke|log[-_]?in|sign[-_]?in|dang[-_]?nhap|auth|token|session',re.I)


def hoi(url, than=None, **truong):
    """POST chỉ để đọc hay đăng nhập: than là thân JSON, hoặc truong là các trường biểu mẫu. Việc làm đổi dữ liệu phải nằm trong danh sách gửi."""
    url = absolute(url)
    if not DOC_BANG_POST.search(unquote(urlsplit(url).path)) or re.search(r'\bmutation\b',dump(than)):
        raise ValueError('web.hoi chỉ dùng để đăng nhập, tìm kiếm, tra cứu. Thao tác làm đổi dữ liệu phải ghi vào danh sách việc')
    if than is not None:
        return request(url,'POST',dump(than).encode(),'application/json')
    r, errors = chuan_bi(dict(ma='hoi',trang=url,truong=truong))  # trang có biểu mẫu thì lấy cả mã CSRF và trường ẩn
    if errors:
        r = chuan_bi(dict(ma='hoi',url=url,truong=truong))[0]
    p = request(r['url'],'POST',*encode(r)[1:],dau={'Referer':url})
    if p.get('chu'):
        p['thong_tin'] = thong_tin(p['chu'])
    return p


DONG_XOA = r'(?:xoa|huy|delete|remove|cancel|destroy)'
THAO_TAC = re.compile(r'approve|reject|duyet|tu[\s-]?choi|confirm|xac[\s-]?nhan|pay|submit|send|gui|chot|close|lock|publish|reset|run|execute|sync')  # mở bằng GET có thể đã đổi dữ liệu


def unsafe(url, name=''):
    """Liên kết mà chỉ mở ra đã đăng xuất, xóa hay hủy thứ gì đó. Danh sách đơn đã hủy hay chi tiết một yêu cầu hủy vẫn là trang đọc."""
    u, nhan = urlsplit(url), re.sub(r'\s+',' ',phang(name)).strip(' .…×')
    ra = r'(?:dang[\s-]*xuat|log[\s-]*out|sign[\s-]*out|thoat)'
    if re.match(ra+r'(?![^\W_])',nhan) or (u.query or not TEP.search(unquote(u.path))) and re.fullmatch(DONG_XOA+r'(?: bo)?(?: [^\W\d]+){0,2}',nhan):
        return True
    doans = [x for x in phang(u.path).split('/') if x]
    if len(doans)>1 and re.search(r'\d',doans[-2]) and THAO_TAC.fullmatch(doans[-1]):  # /phieu/12/duyet
        return True
    for doan in doans:
        if re.fullmatch(ra+r'(?:\.\w+)?',doan) or not TEP.fullmatch(doan) and re.fullmatch(DONG_XOA+r'(?:[\s.-](?!requests?\b|list\b|history\b|logs?\b|reports?\b|reasons?\b).*)?',doan):
            return True
    return any(re.fullmatch(DONG_XOA+'|'+ra,phang(k)) or re.fullmatch(r'action|act|do|op|cmd|task|mode|_?method|thao tac|hanh dong',phang(k)) and re.match(f'(?:{DONG_XOA}|{ra})'+r'(?![^\W_])',phang(v))
               for k,v in parse_qsl(u.query,keep_blank_values=True))


def do():
    urls = list(dict.fromkeys(config().get('dau') or config()['goc']))
    roots, lines, seen, ma_da_do = len(urls), [], [], set()
    for i,url in enumerate(urls):
        if len(lines)>=12 or lines and not con_gio(.8):
            break
        if unsafe(url):
            continue
        try:
            p = mo(url,probe=True)
            if scripts := [u for u in khung_js(p) if u not in ma_da_do]:
                ma_da_do.update(scripts)
                if intro := do_api(p,scripts,seen,max(0,6000-sum(map(len,lines)))):
                    lines.append(intro)
                    if khung_rong(p):
                        continue
            seen.append(p)
            if i < roots:
                # Nhiều ứng dụng đặt menu ngoài thẻ nav. Liên kết không cùng dạng với liên kết khác thì coi như mục menu.
                same, rows = defaultdict(set), link_dong(p)
                for _,href in p.get('link',[]):
                    same[mau(href)].add(href)
                for label,href in p.get('menu',[])+[x for x in p.get('link',[]) if len(same[mau(x[1])])==1 and x[1] not in rows and not ten_tep(x[1])]:
                    dest = urldefrag(urljoin(p['url'],href)).url
                    if (urlsplit(dest).scheme in ('http','https') and origin(dest)==origin(url)
                            and not unsafe(dest,label) and dest not in urls):
                        urls.append(dest)
        except Exception as exc:
            p = dict(url=url,loi=str(exc))
        lines.append(xem(p,900))
    return cut('\n'.join(lines).splitlines(),12000 if da_biet_api() else 7000)+dinh_kem(seen)


def song(*urls):
    """Lọc các địa chỉ có máy chủ thật. Tên miền không phân giải được chỉ là địa chỉ nhắc tới cho biết. Máy chủ đang khởi động thì chờ tới 8 giây.
    Có 'noi_bo' đứng đầu (địa chỉ chỉ nằm trong tệp) thì chỉ nhận máy chủ trong mạng của đề, và chờ ngắn hơn."""
    chi_noi_bo = urls[0]=='noi_bo'
    urls = urls[chi_noi_bo:]
    def one(u):
        _, host, port = origin(u)
        het = time.monotonic()+(2 if chi_noi_bo else 8)
        try:
            ip = socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)[0][4][0]
        except OSError:
            return None
        while True:
            try:
                socket.create_connection((host,port),2).close()
                return u, True, ipaddress.ip_address(ip.split('%')[0]).is_global
            except OSError:
                if time.monotonic()>het:
                    return u, False, ipaddress.ip_address(ip.split('%')[0]).is_global
                time.sleep(.4)
    with ThreadPoolExecutor(8) as pool:
        con = [x for x in pool.map(one,urls[:12]) if x]
    # Có ứng dụng chạy ngay trong mạng của đề thì địa chỉ ngoài internet chỉ là tham khảo.
    noi_bo = [u for u,mo_duoc,ngoai in con if mo_duoc and not ngoai]
    return noi_bo if chi_noi_bo else noi_bo or [u for u,_,_ in con]


def main(cmd,*args):
    if cmd=='do':
        return do()
    if cmd=='song':
        return dump(song(*args))
    if cmd=='xem':
        pages = lay_nhieu(args)
        path = save(WEB,'xem.json',dump(pages).encode(),numbered=True)
        limit = 6000//len(pages)
        print('\n\n'.join(xem(p,limit) for p in pages)+'\nJSON: '+path+dinh_kem(pages))
        return int(all('loi' in p for p in pages))
    if cmd=='so':
        return dump(so())
    if cmd=='tai':
        urls = [u for u in args if not unsafe(u)]
        rows = []
        for u,p in zip(urls,lay_nhieu(urls)):
            if 'json' in p:
                p['tep'] = save(WEB/'tep','du_lieu.json',dump(p['json']).encode(),numbered=True)
            rows.append(dict(url=u,**{k:p[k] for k in ('tep','tep_html','loi') if k in p}))
        return dump(rows)
    if cmd=='bo':
        return tai_bo(*args)
    if cmd=='form':
        return form_da_thay()
    viec = json.loads(Path(args[0]).read_text('utf8'))
    if cmd=='gui':
        return dump(gui(viec,float(args[1]),json.loads(args[2]) if len(args)>2 else ()))
    return dump({'thu':thu,'ghi_ngo':ghi_ngo}[cmd](viec))


if __name__=='__main__':
    try:
        output = main(*sys.argv[1:])
        if isinstance(output,int):
            sys.exit(output)
        print(hide(output))
    except Exception as exc:
        sys.exit(type(exc).__name__+': '+hide(str(exc)))
'''


def find_targets(instruction):
    """(địa chỉ web nêu trong đề, tệp phiên đăng nhập, phần cấu hình xác thực thêm)."""
    urls = list(dict.fromkeys(s.rstrip(".,;:!?)]}…") for s in
                re.findall(r"""https?://[^\s<>"'\x60“”‘’]+""", instruction, re.I)))

    def origin(url):
        p = urlsplit(url)
        return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)

    screens = {origin(u) for u in urls if urlsplit(u).path.rstrip("/") == "/v1/screenshot"}
    paths = [p for p in re.finditer(r"(?<![\w/])/app/[\w./-]*[\w-]", instruction) if not DATA_FILE.search(p.group())]
    named = lambda path: bool(re.search(r"/\.|cookie|session|phien|token|auth|key", path, re.I))  # tên tệp nói rõ là phiên đăng nhập
    near = [(max(t.start()-p.end(), p.start()-t.end(), 0), p.group())
            for p in paths for t in re.finditer(r"cookie|phiên(?! họp)|session|token|api[ _-]?key|bearer", instruction, re.I)]
    session = min((x for x in near if x[0] <= (80 if named(x[1]) else 30)), key=lambda x: (not named(x[1]), x[0]), default=(0, None))[1]
    more = {}
    if header := re.search(r"\b(X-[\w-]*(?:Key|Token|Auth)[\w-]*|Authorization)\b|\b(Bearer)\b", instruction, re.I):
        more["kieu"] = header[1] or "Authorization"  # tệp phiên chỉ chứa một mã thì mã đó đi trong header này
    if given := re.search(r"\b(Authorization)\s*:\s*((?:Bearer|Basic|Token)\s+[\w.~+/=-]{6,})|\b(X-[\w-]*(?:Key|Token)[\w-]*)\s*:\s*([\w.~+/=-]{6,})", instruction, re.I):
        more["header"] = {given[1] or given[3]: given[2] or given[4]}
    return [u for u in urls if origin(u) not in screens], session, more


INTERNAL = re.compile(r"\.(?:local|internal|lan|test|localhost|intranet|corp|arpa)$|^(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.[\d.]+$", re.I)
DATA_FILE = re.compile(r"\.(?:csv|tsv|xls[xm]?|docx?|pdf|png|jpe?g|webp|zip|md|py|sh|log|html?)$|^/app/output\b|^/app/files/?$", re.I)


@dataclass
class View:
    text: str
    ok: bool
    values: list = field(default_factory=list)
    links: list = field(default_factory=list)  # địa chỉ các tệp đính kèm mà trang trỏ tới
    saved: str = ""                            # tệp JSON chứa đủ nội dung
    errors: dict[str, str] = field(default_factory=dict)

    def split(self):
        """Tách phần cuối do thư viện ghi. Chỉ tin dòng cuối cùng, vì chữ trên trang web có thể giả dạng các dòng này."""
        lines = self.text.split("\n")
        if found := re.fullmatch(r"Tệp đính kèm \(\d+\): (\[.*\])", lines[-1]):
            self.links = json.loads(found[1])
            if not self.links:
                lines.pop()
        self.saved = next((line[6:] for line in reversed(lines) if re.fullmatch(r"JSON: /\S+", line)), "")
        self.text = "\n".join(lines)
        return self


class Web:
    def __init__(self, box):
        self.box = box
        self.script = f"{boxes.OUT_DIR}/lib/web.py"

    @classmethod
    async def start(cls, box, instruction, skip=()):
        """None khi đề không có ứng dụng web nào. skip: các gốc thuộc kênh khác, ví dụ cầu nối màn hình."""
        try:
            urls, session, more = find_targets(instruction)
            given = urls = [u for u in urls if urlsplit(u).netloc not in skip]
            urls = given or await cls._in_files(box, skip)
            if not urls:
                return None
            web = cls(box)

            async def configure(urls):
                origins = list(dict.fromkeys(f"{urlsplit(u).scheme}://{urlsplit(u).netloc}" for u in urls))
                return await box.write(web.script.removesuffix(".py") + ".json",
                                       json.dumps(dict(goc=origins, dau=urls, phien=session, de=instruction[:20_000], **more)))
            for done in (await box.write(web.script, _LIB), await configure(urls)):
                if not done.ok:
                    web.error = done.output
                    return web
            alive = await web._data("song", *([] if given else ["noi_bo"]), *urls, limit=15)
            if not given and not isinstance(alive, list):
                return None
            if isinstance(alive, list) and alive != urls:
                if not alive:
                    return None
                await configure(alive)
            return web
        except Exception as exc:
            web = cls(box)
            web.error = str(exc)
            return web

    @staticmethod
    async def _in_files(box, skip):
        """Đề không nêu địa chỉ nào: tìm địa chỉ nội bộ trong các tệp chữ nhỏ của đề, ví dụ tệp hướng dẫn hay cấu hình."""
        found = await box.run(r"find -L /app \( -path /app/output -o -name .git \) -prune -o -type f -size -64k -print0 2>/dev/null | head -z -n 2000 | "
                              r"xargs -0 -r grep -Iohs -E 'https?://[A-Za-z0-9._-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?' | sort | uniq -c | sort -rn | head -300", 10)
        urls, origins = [], set()
        for line in found.output.splitlines() if found.ok else []:
            url = line.split()[-1].rstrip(".")
            p = urlsplit(url)
            local = p.port not in (None, 80, 443) or "." not in (p.hostname or ".") or INTERNAL.search(p.hostname)
            if local and p.netloc not in skip and p.netloc not in origins and len(origins) < 12:
                origins.add(p.netloc)
                urls.append(url)
        return urls

    async def _run(self, cmd, *args, limit=0):
        try:
            if hasattr(self,"error"):
                return View(self.error,False)
            command = shlex.join(["python3",self.script,cmd,*map(str,args)])
            done = await self.box.run(command,limit or {"bo":120}.get(cmd,60),1_000_000)
            return View(done.output.strip(),done.ok)
        except Exception as exc:
            return View(str(exc),False)

    async def probe(self, limit=60):
        return (await self._run("do",limit=limit)).split()

    async def view(self, urls, limit=60):
        if isinstance(urls,str):
            urls = [urls]
        if not isinstance(urls,(list,tuple)) or not 1 <= len(urls) <= 30:
            return View("Cần từ 1 đến 30 URL",False)
        return (await self._run("xem",*urls,limit=limit)).split()

    async def _data(self,*args,limit=0):
        result = await self._run(*args,limit=limit)
        if result.ok:
            try:
                return json.loads(result.text)
            except ValueError:
                return "JSON không hợp lệ hoặc bị cắt"
        return result.text

    async def dry_run(self,path,seconds=60):
        return await self._data("thu",path,limit=max(5,int(seconds)))

    async def send(self,path,seconds=180,known=()):
        """Gửi trong số giây cho phép. Việc chưa kịp gửi được trả về với trạng thái CHUA_GUI.

        known: các câu trả lời đáng ngờ đã được đọc và xác nhận là vô hại. Hạn ngoài rộng hơn hạn trong, vì bị giết giữa chừng thì
        việc đang gửi không còn ai ghi kết quả vào sổ."""
        seconds = max(1,int(seconds))
        return await self._data("gui",path,seconds,json.dumps(list(known),ensure_ascii=False),limit=seconds+13)

    async def download(self, urls, limit=60):
        """links và values là URL và đường dẫn tương ứng của các tệp tải được."""
        urls = dict.fromkeys(urls)
        got = await self._data("tai", *urls, limit=limit)
        if isinstance(got, str):
            return View(got, False, errors=dict.fromkeys(urls, got or "Không nhận được tệp"))
        rows = {r["url"]: r for r in got} if isinstance(got, list) else {}
        view = View("", bool(rows))
        lines = []
        for url in urls:
            row = rows.get(url, {})
            if path := row.get("tep"):
                view.links.append(url)
                view.values.append(path)
            elif not row or "loi" in row:
                view.errors[url] = row.get("loi") or "Không nhận được tệp"
            lines.append(f"{url}: {path or view.errors.get(url) or 'là trang web, dùng web_xem'}")
        view.text = "\n".join(lines)
        return view

    async def collect(self, target, link, urls, limit=120):
        """Tải trọn một danh sách kèm trang chi tiết ra tệp target."""
        return (await self._run("bo",target,link,*urls,limit=limit)).split()

    async def forms(self):
        """Mẫu các biểu mẫu POST đã thấy trong lúc thu dữ liệu."""
        return (await self._run("form")).text

    async def mark(self,rows):
        """Ghi vào sổ kết luận về câu trả lời của từng việc: [{khoa, ngo}]."""
        path = f"{boxes.OUT_DIR}/ngo.json"
        if (await self.box.write(path,json.dumps(rows,ensure_ascii=False))).ok:
            await self._run("ghi_ngo",path,limit=10)

    async def ledger(self,seconds=20):
        return await self._data("so",limit=max(1,int(seconds)))
