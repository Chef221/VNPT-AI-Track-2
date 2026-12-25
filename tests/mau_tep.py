"""Tệp mẫu tự tạo để thử phần đọc PDF, ảnh và gom tệp. Không lấy gì từ đề thi."""
import base64
import sqlite3
import subprocess
import zipfile
from email.message import EmailMessage


def pdf(pages, size=(595, 842), rotate=0, attach=None, annots=b""):
    """PDF viết tay: mỗi trang một chuỗi lệnh vẽ, phông /F, ảnh /Im 2x2 điểm. annots: các chú thích, ô điền đặt ở mọi trang."""
    kids = " ".join(f"{5 + 2 * i} 0 R" for i in range(len(pages)))
    names = b""
    objects = [b"", f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(), b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 4 >>\nstream\n\0\xff\xff\0\nendstream"]
    for data in pages:
        objects += [b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Rotate %d /Resources << /Font << /F 3 0 R >> /XObject << /Im 4 0 R >> >> /Contents %d 0 R /Annots [%s] >>"
                    % (*size, rotate, len(objects) + 2, annots), b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"]
    if attach:
        name, data = attach
        n = len(objects)
        objects += [b"<< /Type /EmbeddedFile /Length %d >>\nstream\n" % len(data) + data + b"\nendstream",
                    b"<< /Type /Filespec /F (%s) /EF << /F %d 0 R >> >>" % (name.encode(), n + 1)]
        names = b" /Names << /EmbeddedFiles << /Names [(%s) %d 0 R] >> >>" % (name.encode(), n + 2)
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R" + names + b" >>"
    raw, at = b"%PDF-1.4\n", ["0000000000 65535 f "]
    for i, body in enumerate(objects, 1):
        at.append(f"{len(raw):010} 00000 n ")
        raw += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    return raw + (f"xref\n0 {len(at)}\n" + "\n".join(at) + f"\ntrailer\n<< /Root 1 0 R /Size {len(at)} >>\nstartxref\n{len(raw)}\n%%EOF").encode()


def chu(x, y, s, size=11, color="0 0 0"):
    return f"{color} rg BT /F {size} Tf {x} {y} Td ({s}) Tj ET\n".encode()


def bang(rows=12, gach=(), nen=(), do=(), soc=False, ke=True):
    """Bảng có dòng tiêu đề nền đậm. gach: dòng bị gạch ngang, nen: dòng tô vàng, do: dòng chữ đỏ, soc: nền xen kẽ."""
    out = b""
    for r in range(rows):
        y, color = 760 - 24 * r, "1 1 1" if r == 0 else "0.85 0.1 0.1" if r in do else "0 0 0"
        for shade, on in (("0.1 0.2 0.5", r == 0), ("1 0.95 0.5", r in nen), ("0.94 0.94 0.94", soc and r % 2)):
            out += f"{shade} rg 50 {y - 7} 495 24 re f\n".encode() if on else b""
        for x, s in ((55, r or "STT"), (100, f"HD-{r:03}" if r else "Ma"), (200, f"Cong ty so {r}" if r else "Khach hang"), (400, f"{r * 1250000:,}" if r else "So tien")):
            out += chu(x, y, s, color=color)
        if ke:
            out += f"0 0 0 RG 0.5 w 50 {y - 7} 495 24 re S 95 {y - 7} m 95 {y + 17} l S 195 {y - 7} m 195 {y + 17} l S\n".encode()
        out += f"0 0 0 RG 1 w 52 {y + 3.5} m 540 {y + 3.5} l S\n".encode() if r in gach else b""
    return out


BIEU_TRUNG = b"0.1 0.4 0.8 rg 60 800 m 75 830 l 90 800 l 82 795 l h f 1 0.5 0 rg 95 815 12 12 re f\n"
CHU_KY = b"0 0 0.6 RG 1.5 w 380 120 m 400 150 l 410 115 l 430 145 l 445 118 l 470 140 l 500 125 l S\n"


def anh(path, *text, size="400x120", args=()):
    """Ảnh có chữ, nhiều chữ thì thành tệp nhiều trang."""
    parts = [x for t in text for x in ("(", "-size", size, "xc:white", "-fill", "black", "-pointsize", "24", "-draw", f"text 20,60 '{t}'", ")")]
    subprocess.run(["convert", *parts, *args, str(path)], check=True)


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx(path, body, **parts):
    """body và parts là XML thân, thẻ dùng tiền tố w."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
        for name, xml in parts.items():
            z.writestr(f"word/{name}.xml", f'<w:{name.rstrip("0123456789")} xmlns:w="{W}">{xml}</w:{name.rstrip("0123456789")}>')


def thu(subject, body, attach=None):
    m = EmailMessage()
    m["From"], m["To"], m["Date"], m["Subject"] = "an@vidu.test", "binh@vidu.test", "Mon, 05 Jan 2026 08:00:00 +0700", subject
    m.set_content(body)
    if attach:
        m.add_attachment(attach[1], maintype="application", subtype="octet-stream", filename=attach[0])
    return bytes(m)


def sqlite(path):
    db = sqlite3.connect(path)
    db.execute("create table kho (ma text primary key, so_luong integer, ghi_chu text)")
    db.executemany("insert into kho values (?, ?, ?)", [(f"VT-{i:03}", i * 3, "hàng mẫu" if i == 7 else None) for i in range(40)])
    db.commit()
    db.close()


PNG_1X1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
