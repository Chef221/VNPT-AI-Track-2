"""Bàn làm việc của một đề: mở đầu bằng phần dò không cần model, rồi giữ luật thu trước, quyết sau, ghi cuối cùng.

v-flash chỉ thu dữ liệu ra tệp. Công cụ `quyet` mở phiên của v-pro để tính và chốt. Trước lúc chốt, lệnh gửi lên ứng dụng web
bị từ chối, vì thao tác đã gửi thường không hoàn tác được.
"""
from __future__ import annotations

import asyncio
import base64
import json
import posixpath
import re
import shlex
import time
import traceback
from typing import Any

import openai

from . import decide as decide_mod, docs
from .box import Box
from .decide import MAX_INPUT, Verdict, decide
from .gateway import Gateway, Reply
from .gather import gather
from .guard import _parts, _targets, sends_data, touches_input, writes_output
from .tools import Outcome, make_tool, unpack_arrays
from .trace import Trace
from .web import Web

DATA = "/tmp/t2/du_lieu"
APP = "/app"
PRO_NEEDS = 170  # giây: một chương trình của v-pro dài 35 giây ở mức giữa, 108 giây ở nhóm chậm, cộng lượt chốt và phần dự phòng
REASON_TIME = 150  # giây: còn ít hơn thì không mở phiên tinh nữa
AUTO_IMAGES = 100  # số trang phải nhìn ảnh mà harness tự đọc trước lượt đầu, khoảng mười hai lời gọi song song

_read_tool = lambda where: make_tool(
    "doc_tai_lieu", "Đọc PDF, ảnh, trang quét ra chữ, nhiều tệp một lần. Trang quét được chép lại nguyên văn, dòng bị gạch ngang nằm "
    "trong ~~ ~~, dấu ✓ ✗, con dấu và chữ viết tay được ghi rõ. Trả toàn văn hoặc đường dẫn tệp chứa toàn văn.",
    {"paths": {"type": "array", "items": {"type": "string"}, "description": where},
     "pages": {"type": "string", "description": "Trang cần đọc, ví dụ 1-3,7. Chuỗi rỗng là mọi trang. Tệp đã đọc mà nêu trang thì được nhìn lại ảnh trang đó"}})
WEB_TOOL = make_tool(
    "web_xem", "Mở một hay nhiều trang web của đề, phiên đăng nhập gắn sẵn. Trả bản xem gọn: chữ, bảng (tên cột, số dòng, vài dòng mẫu), "
    "biểu mẫu, liên kết, kèm đường dẫn tệp JSON đầy đủ. Chỉ đọc, không gửi biểu mẫu.",
    {"urls": {"type": "array", "items": {"type": "string"}, "description": "Tối đa 30 địa chỉ"}})
FETCH_TOOL = make_tool(
    "web_tai", "Tải trọn dữ liệu web ra một tệp JSON mà không phải viết mã: mọi trang danh sách (tự sang trang tiếp theo) và mọi trang "
    "chi tiết mà danh sách trỏ tới. Trả cấu trúc, số trang, trang mẫu. Tệp này được chuyển cho `quyet` tự động.",
    {"urls": {"type": "array", "items": {"type": "string"}, "description": "Các trang danh sách"},
     "theo_link": {"type": "string", "description": "Đoạn đường dẫn chung của trang chi tiết cần mở, ví dụ /orders/. "
                                                    "Với API JSON thì là mẫu chi tiết, ví dụ /api/orders/{id}. "
                                                    "Chuỗi rỗng khi chỉ cần trang danh sách"},
     "ten": {"type": "string", "description": "Tên tệp, ví dụ don_hang"}})
DECIDE_TOOL = make_tool(
    "quyet", "Giao dữ liệu đã thu cho đồng nghiệp chuyên áp quy định. Đồng nghiệp tính kết quả, harness ghi tệp kết quả và gửi thao tác "
    "lên ứng dụng. Tài liệu đọc bằng doc_tai_lieu và biểu mẫu đã mở được chuyển kèm tự động.",
    {"du_lieu": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["tep", "mo_ta"],
        "properties": {"tep": {"type": "string", "description": "Đường dẫn tuyệt đối của tệp hoặc thư mục dữ liệu"},
                       "mo_ta": {"type": "string", "description": "Tệp chứa gì, lấy từ đâu, đủ bao nhiêu bản ghi"}}}},
     "ghi_chu": {"type": "string", "description": "Dữ liệu nào không lấy được, chỗ nào còn ngờ. Không nêu kết luận"}})

REASON_TOOL = make_tool(
    "tinh", "Giao việc tính cho đồng nghiệp chuyên áp quy định: đồng nghiệp tự đọc đề, tài liệu chữ và chính các ảnh bạn đã xem, tính bằng mã, trả kết luận "
    "từng mục và thao tác phải làm, ghi luôn tệp kết quả có số tính ra. Gọi một lần khi mọi mục và quy định cần dùng đều đã hiện rõ trong các ảnh đã xem, "
    "trước lần duyệt, từ chối, gửi hay lưu đầu tiên. Đề chỉ chép giá trị có sẵn thì không cần gọi.", {})  # có ô ghi chú thì người lái điền cả dữ kiện sai vào

ROWS = """Ảnh là màn hình một phần mềm. Trên ảnh có bảng hay danh sách mà mỗi dòng có trạng thái xử lý (đang chờ, đã duyệt, từ chối, chữ viết tắt như vậy…) thì chép mọi dòng nhìn thấy, mỗi dòng một hàng: mã hoặc tên | trạng thái, đúng chữ trên ảnh. Nhìn từng dòng, không suy từ dòng trên. Có chú thích chữ viết tắt thì chép thêm ở hàng cuối.
Không có bảng như vậy thì trả lời đúng một chữ: KHONG"""
CHECK = """Ảnh là màn hình một phần mềm lúc này. Trả lời đúng ba dòng, viết xong dòng trên rồi mới viết dòng dưới.
Dòng 1: "ĐANG CHỌN: " rồi chép từ ảnh đủ mọi ô của dòng đang được chọn theo thứ tự cột, hoặc mã, tên, ngày, số tiền của mục đang mở. Tìm theo dấu hiệu trên ảnh: dòng khác màu nền với các dòng kia, ô đã tích, tiêu đề trang chi tiết, hộp thoại đang hỏi. \
Con trỏ chuột không phải dấu hiệu chọn. Nhiều dòng được chọn hoặc có ô đang sửa thì chép hết các dòng đó.
Dòng 2: "Ô NHẬP: " rồi chép giá trị hiện có trong từng ô nhập, ô chọn. Ô trống thì ghi là trống.
Dòng 3: DUNG hoặc SAI, so dòng 1 và dòng 2 với điều người đang thao tác cho rằng: {claim}
SAI khi mục đang chọn không phải mục người đó nêu, hoặc một giá trị người đó nêu khác với giá trị đã chép. Mục người đó nêu có mặt ở dòng khác trong bảng vẫn là SAI. \
Thứ không thấy trong ảnh thì bỏ qua. Viết không dấu, viết tắt, khác chữ hoa, khác dấu phân nhóm số, chữ bị cắt ở mép khung vẫn là DUNG."""
CONCLUSION = "/tmp/t2/ket_luan.txt"
ON_SCREEN = """### Cách làm riêng cho đề này
Phần mềm của đề chỉ dùng được bằng màn hình, đồng nghiệp sẽ bấm theo kết luận của bạn. {web}
- Đầu chương trình đặt dữ kiện từng mục thành biến, chép đúng từng ô, kể cả ô ghi 'không có'. In lại dữ kiện này cạnh kết luận để đối chiếu.
- Ghi vào {stage}""" + CONCLUSION + """: theo đúng thứ tự phải làm, từng mục cần thao tác gì, chọn mã hay nhập giá trị nào, điều khoản nào. Nêu cả mục không được đụng tới.
- Tệp đang mở trên màn hình không nằm trong máy này. Không dựng lại tệp đó. Chỉ nêu trong kết luận phải điền gì vào đâu.
- Tệp kết quả riêng dưới /app/ thì ghi dưới {stage}/app/.
- Dữ kiện của một mục thiếu hoặc mâu thuẫn thì gọi tra_lai, nêu đúng mục và ô cần xem lại."""

COLLECT_PROMPT = """\
Bạn thu dữ liệu cho một đề việc văn phòng trong máy Linux, qua các công cụ được cấp. Việc của bạn dừng ở chỗ dữ liệu đã đủ: gọi \
`quyet` thì một đồng nghiệp chuyên áp quy định sẽ tính kết quả, rồi harness ghi tệp và gửi thao tác. Đồng nghiệp chỉ thấy đề, tài \
liệu đã đọc và các tệp bạn nêu.

Cách làm:
1. Từ đề và quy định, xác định cần những dữ liệu nào: tệp, bảng, trang web, trang chi tiết, thư, tệp đính kèm, ảnh.
2. Lấy đủ. Tệp có sẵn trong /app thì nêu thẳng đường dẫn cho `quyet`, không chép lại, không cần phân tích trước. Dữ liệu phải lấy \
bằng cách khác thì ghi ra tệp JSON trong /tmp/t2/du_lieu, giữ mọi bản ghi và mọi trường, kể cả bản ghi bị hủy, ngoài kỳ hay ngoài \
phạm vi, vì quy định có thể cần tới.
3. Dữ liệu đã đủ thì gọi `quyet` ngay. Đồng nghiệp đòi thêm thì lấy thêm rồi gọi lại.

Quy tắc:
- Không lọc theo quy định, không tính kết quả, không ghi /app/output: phần đó đồng nghiệp làm và làm chính xác hơn.
- Các lệnh không phụ thuộc nhau thì gọi cùng lúc trong một phản hồi. Lệnh lỗi thì sửa nguyên nhân, không chạy lại nguyên lệnh cũ.
- PDF, ảnh, trang quét thì dùng doc_tai_lieu, đưa mọi tệp vào một lần gọi. Tệp đính kèm trên web thì đưa thẳng địa chỉ http, không tự tải.
- Không có người trả lời câu hỏi. Tự quyết theo cách hiểu sát lời đề nhất."""
WEB_PROMPT = """
- Trang web: web_xem để biết cấu trúc, web_tai để lấy trọn dữ liệu ra tệp. Danh sách thường cắt bớt nội dung, trang chi tiết mới đủ. \
Chỉ khi web_tai không lấy được mới tự viết script Python, dùng `import web; web.lay(url)`, phiên đăng nhập gắn sẵn, trả dict có \
thong_tin, chu, bang, form, link.
- Ứng dụng JavaScript có API JSON thì harness đã liệt kê địa chỉ API: dùng thẳng, không mở trình duyệt.
- Đề có thao tác trên web thì mở trang chứa biểu mẫu sẽ dùng để biết địa chỉ và tên trường. Không tự gửi, `quyet` sẽ gửi."""

SCREEN_WEB = """
- Đề có cả trang web: web_xem để biết cấu trúc, web_tai để lấy trọn dữ liệu ra tệp. Việc phải gửi trên trang web thì `tinh` gửi, không tự gửi bằng run."""

NOT_YET = ("Chưa kết thúc được vì chưa gọi `quyet` thành công nên chưa có kết quả. Gọi `quyet` với các tệp dữ liệu đã có. "
           "Nếu bạn đã tự ghi đủ kết quả và chắc chắn đúng thì gọi finish lần nữa.")
BLOCKED = ("Bị từ chối, chưa gửi gì. Thao tác gửi lên ứng dụng phải đi qua `{tool}`, để mỗi việc được kiểm và gửi đúng một lần. "
           "POST chỉ để tra cứu hay đăng nhập thì dùng `import web; web.hoi(url, than={{...}})`.")
SENT_BEFORE = ("Bị từ chối lần này, chưa gửi gì. Trước đó đã có, hoặc có thể đã có, việc được gửi lên ứng dụng, gửi tay thì dễ thành hai lần. "
               "Mở ứng dụng xem việc nào thật sự còn thiếu rồi chỉ gửi việc đó, bằng `import web; print(web.gui([{\"ma\": \"tên việc\", "
               "\"trang\": \"địa chỉ trang có biểu mẫu\", \"action\": \"action của biểu mẫu\", \"truong\": {\"tên trường\": \"giá trị\"}}]))`: việc trùng được tự bỏ qua.")
LEFT_OVER = "Chưa kết thúc, còn việc giao lại phải chắc là đã làm:\n{todo}\nChưa làm thì làm nốt. Xong cả rồi hoặc không cần nữa thì gọi finish lần nữa."
TOO_EARLY = ("Bị từ chối, chưa ghi gì. Kết quả trong /app/output do `quyet` ghi sau khi đồng nghiệp tính. Dữ liệu đủ rồi thì gọi `quyet` ngay, "
             "nêu các tệp dữ liệu, không cần tự tính.")
READ_ONLY = ("Bị từ chối, chưa ghi gì. Không thêm hay sửa tệp trong /app. Tệp tải về hay tệp tạm thì để ở " + DATA + ".")
WRAP_UP = ("Còn khoảng {left} giây. Còn việc giao lại thì làm nốt trước. Chưa có kết quả thì gọi `quyet` ngay với dữ liệu đang có. Xong hết mới gọi finish.")


def _clip(text: str, limit: int, rest: str) -> str:
    """Cắt ở ranh giới dòng và nói rõ là đã cắt."""
    if len(text) <= limit:
        return text
    kept = text[:limit].rsplit("\n", 1)[0]
    return f"{kept}\n[... đã cắt {len(text) - len(kept)} ký tự: {rest}]"


def _gaps(errors: dict[str, str], prefix: str) -> str:
    grouped = {}
    for path, error in errors.items():
        grouped.setdefault(error, []).append(path)
    return "\n".join(f"{prefix}{', '.join(paths)}: {error}" for error, paths in grouped.items())


class Desk:
    def __init__(self, box: Box, web: Web | None, gateway: Gateway, trace: Trace, instruction: str, deadline: float,
                 *, model: str = "v-pro", level: str = "low", reader: str = "v-pro", decides: bool = True, reasons: bool = False, blocks: Any = None) -> None:
        self.box, self.web, self.gateway, self.trace = box, web, gateway, trace
        self.instruction, self.deadline = instruction, deadline
        self.model, self.level, self.decides = model, level, decides
        self.reasons = reasons      # đề màn hình: phiên quyết chỉ tính, model đang xem màn hình tự bấm
        self.blocks = blocks
        self.shots: list[tuple[str, str]] = []
        self.notes: list[str] = []  # ghi_lai của các lần xem màn hình
        # v-flash bỏ sót nét gạch ngang ở chữ viết tay, v-pro tắt suy luận thì không (bench/do_doc_anh.py).
        self.reader = gateway.sibling(reader)
        self.eye = gateway.sibling("v-swift")
        self.texts: list[str] = []       # tệp chữ của các lần đọc tài liệu
        self.known: dict[str, str] = {}  # tài liệu đã đọc trọn và tệp chữ của nó
        self.fetched: dict[str, str] = {}  # tệp web_tai đã tải và mô tả
        self.attached: set[str] = set()  # địa chỉ tệp đính kèm đã tải
        self.copies: dict[tuple[str, int], str] = {}  # bản chép từng trang ảnh, đọc lại tệp thì không gửi ảnh lần nữa
        self.gaps: dict[str, str] = {}  # nguồn dữ liệu harness biết là chưa lấy đủ, kèm lý do
        self.owed: list[dict[str, Any]] = []  # việc trong kế hoạch đã chốt mà ứng dụng chưa nhận
        self.did: list[str] = []  # lệnh đổi trạng thái máy đã chạy
        self.sent = False  # phiên quyết đã gửi việc lên ứng dụng mà model thu dữ liệu chưa được nhắc
        self.unread = False  # còn trang ảnh chưa đọc, hoặc đọc thiếu
        self.last = decide_mod._Run()  # lần chạy gần nhất của các phiên quyết
        self.draft = ""    # chương trình phiên quyết trước làm dở
        self.machine = ""  # lệnh và gói Python có trong máy, cho phiên quyết biết
        self.done = self.refused = False
        self.settled = False   # đã chốt và không giao lại việc: bản chưa ai xác nhận của phiên sau không được tự ghi đè
        self.kept = False      # chương trình đang giữ trong draft chính là bản đã chốt
        self.unlocked = False  # model thu dữ liệu được tự ghi tệp kết quả
        self.wrote = False     # và đã ghi
        self.todo: list[str] = []  # việc phiên quyết giao lại, nhắc một lần trước khi cho kết thúc
        self.tries = self.returned = 0  # số lần quyết liền nhau chưa xong, số lần giao việc lại

    @property
    def tools(self) -> list[dict[str, Any]]:
        return [_read_tool("Tệp, thư mục, mẫu tên hoặc địa chỉ web của tệp" if self.web else "Tệp, thư mục hoặc mẫu tên trong máy làm việc"),
                *([WEB_TOOL, FETCH_TOOL] if self.web else []), *([DECIDE_TOOL] if self.decides else []),
                *([REASON_TOOL] if self.reasons else [])]

    def _left(self) -> float:
        return self.deadline - time.monotonic()

    def _log(self, reply: Reply) -> None:
        """Lời gọi đọc ảnh cũng là một bước trong nhật ký, kèm mã phản hồi."""
        self.trace.add_reply(reply, "off")["extra"]["phase"] = "doc_anh"

    async def open(self) -> str:
        """Phần harness tự làm trước lượt đầu: đọc tài liệu trong /app và mở trang đầu của ứng dụng web."""
        parts = []
        (paths, _), _ = await asyncio.gather(docs.find(self.box, [APP], f"{APP}/output"), self.box.run(f"mkdir -p {DATA}", 5))
        if len(paths) > 400:
            self.gaps[f"{len(paths) - 400} PDF, ảnh trong {APP}, từ {paths[400]}"] = "nhiều quá nên harness chưa đọc"
            paths = paths[:400]
        if paths:
            # Chờ hạn mức có thể ăn hết hạn đọc: trang đã chép được giữ, lần sau chỉ gửi trang còn thiếu.
            read = None
            for _ in range(3):
                again = await docs.read(self.box, self.reader, paths, "", min(self.deadline, time.monotonic() + 100), self._log,
                                        max_images=AUTO_IMAGES, seen=self.copies, task=self.instruction)
                read = again if read is None or again.saved else read  # lần sau hỏng hẳn thì giữ bản đã có
                if read.saved and not read.missing or self._left() < 330:
                    break
            if read.saved:
                self.unread = bool(read.unread or read.missing)
                self._note_docs(paths, read)
            parts.append(f"Tài liệu harness đã đọc sẵn, `{'tinh' if self.reasons else 'quyet'}` cũng nhận được, không cần đọc lại: " + read.text)
        if self.web:
            seen = await self.web.probe()
            parts.append("Trang web harness đã mở sẵn:\n" + seen.text + await self._attachments(seen.links, 12))
        return "\n\n".join(parts)

    def _note_docs(self, paths: list[str], read: docs.Reading, asked: list[str] | None = None) -> None:
        """Nhận một lần đọc trọn tệp: bản chữ, tệp còn trang chưa đọc, tệp nay đã đủ, tệp đính kèm nằm trong PDF."""
        self.texts.append(read.saved)
        self.fetched.update(dict.fromkeys(read.attached, "Tệp đính kèm nằm trong PDF"))
        if read.ok and not (read.unread or read.missing):
            self.known.update(dict.fromkeys([*paths, *(asked or [])], read.saved))
        for path in list(self.gaps):
            if path not in read.missing and path not in read.unread and any(path == p or path.startswith(p.rstrip("/") + "/") for p in paths):
                del self.gaps[path]
        self.gaps.update(dict.fromkeys(read.missing, "có trang không chép được, xem dòng [THIẾU trong tệp chữ"))
        self.gaps.update(dict.fromkeys(read.unread, "trang quét hoặc ảnh chưa đọc"))

    def check(self, name: str, raw: str) -> str | None:
        """Lý do từ chối trước khi chạy, hoặc None."""
        left = self._left()
        early = left > (REASON_TIME if self.reasons else 60)
        if self.web and (self.decides or self.reasons) and sends_data(name, raw):
            # Gửi tay thì không có sổ để tránh gửi hai lần, nên chỉ mở khi đường chính đã không làm được.
            if early and self.tries < 3 and self.returned < 2:
                return BLOCKED.format(tool="tinh" if self.reasons else "quyet")
            if self.sent:  # nhắc đúng một lần
                self.sent = False
                return SENT_BEFORE
        if not self.decides:
            return None
        writes = writes_output(name, raw)
        if self.settled and self.last.saved and name in ("write_file", "run") and not self._stale():
            path, text = _parts(name, raw)
            saved = {p.removeprefix(decide_mod.STAGE) for p in self.last.saved}
            if posixpath.normpath(posixpath.join("/app", path)) in saved or any(
                    p in text and re.search(_targets(re.escape(p) + r"""(?=$|[\s'"|;&])"""), text) for p in saved):
                return "Không ghi đè tệp đã chốt. Chỉ bổ sung tệp còn thiếu."
        if not self.unlocked and early and writes:
            return TOO_EARLY
        if not self.unlocked and touches_input(name, raw):
            return READ_ONLY
        if name == "finish" and left > 5 and not self.refused:  # Vòng chính còn nhận một lượt gọi.
            if self.todo:
                self.refused = True
                return LEFT_OVER.format(todo="\n".join(f"- {t}" for t in self.todo))
            if early and not self.done and not (self.owed and all(r.get("chua_doc") and not r.get("ngo") for r in self.owed)):
                self.refused = True
                return NOT_YET
        self.wrote = self.wrote or writes
        return None

    async def execute(self, name: str, args: dict[str, Any]) -> Outcome | None:
        """Trả None khi không phải công cụ của lớp này."""
        unpack_arrays(self.tools, name, args)
        if name == "doc_tai_lieu":
            return await self._read(args)
        if name == "web_xem" and self.web:
            urls = args.get("urls")
            urls = [str(u) for u in (urls if isinstance(urls, list) else [urls])]
            seen = await self.web.view(urls)
            if seen.saved:
                self.fetched[seen.saved] = f"Trang web đã xem: {', '.join(urls)[:600]}"
            return Outcome(seen.text + await self._attachments(seen.links), ok=seen.ok)
        if name == "web_tai" and self.web:
            return await self._fetch(args)
        if name == "quyet" and self.decides:
            return await self._decide(args)
        if name == "tinh" and self.reasons:
            return await self._reason()
        return None

    async def _download(self, links):
        got = await self.web.download(links)
        for url in links:
            self.gaps.pop(url, None)
        self.gaps.update(got.errors)
        return got

    async def _attachments(self, links: list[str], most: int = 60) -> str:
        """Tệp đính kèm trên trang vừa mở thì tải và đọc luôn, model khỏi phải tự dò cách tải. Nhiều hơn most thì chờ model chọn."""
        new = [u for u in links if u not in self.attached]
        if not new or len(new) > most or self._left() < 90:
            return ""
        self.attached.update(new)
        got = await self._download(new)
        pages, _ = await docs.find(self.box, got.values)
        self.fetched.update((p, "Tệp đính kèm tải từ web") for p in got.values if p not in pages)
        text = f"\n\nHarness đã tải các tệp đính kèm:\n{got.text[:3000]}"
        if pages:
            read = await docs.read(self.box, self.reader, pages, "", min(self.deadline - 60, time.monotonic() + 100), self._log,
                                   max_images=AUTO_IMAGES, seen=self.copies, task=self.instruction)
            if read.saved:
                self._note_docs(pages, read, got.links if len(pages) == len(got.links) else None)
            text += "\nNội dung đã đọc, `quyet` cũng nhận được: " + read.text
        return text

    async def _fetch(self, args: dict[str, Any]) -> Outcome:
        urls = [str(u) for u in args.get("urls") or []]
        if not urls:
            return Outcome("Thiếu urls.", ok=False)
        name = re.sub(r"[^\w-]+", "_", str(args.get("ten") or "").removesuffix(".json")).strip("_") or f"web_{len(self.fetched) + 1}"
        path = f"{DATA}/{name}.json"
        got = await self.web.collect(path, str(args.get("theo_link") or ""), urls)
        source = "web " + ", ".join(urls)[:300]
        self.gaps.pop(source, None)
        if short := re.findall(r"^(?:CHƯA HẾT|CHƯA TẢI|CHƯA ĐỐI CHIẾU|CÓ THỂ THIẾU|MỚI TẢI|Lỗi ).*", got.text, re.M):
            self.gaps[source] = " ".join(short)[:700]
        if got.ok:
            self.fetched[path] = f"Trang danh sách {', '.join(urls)[:300]} và trang chi tiết theo liên kết {args.get('theo_link')!r}"
            got.text += await self._attachments(got.links)
            got.text += "\nTệp này tự chuyển cho `quyet`. Dữ liệu đã đủ thì gọi `quyet` ngay, không cần tự tính."
        return Outcome(got.text, ok=got.ok)

    async def _read(self, args: dict[str, Any], until: float | None = None, again: bool = False) -> Outcome:
        """again: tệp đã đọc thì nhìn lại ảnh, vì người gọi nghi bản chép. Nêu trang của tệp đã đọc cũng là như vậy."""
        paths, pages = args.get("paths"), str(args.get("pages") or "")
        paths = [str(p) for p in (paths if isinstance(paths, list) else [paths]) if p]
        if not paths:
            return Outcome("Thiếu paths.", ok=False)
        known = all(p in self.known for p in paths)
        if known and not (pages or again):
            return Outcome("Đã đọc rồi, không đọc lại. Cần xem thì dùng grep hoặc sed trên: "
                           + ", ".join(dict.fromkeys(self.known[p] for p in paths)) + ". Nghi bản chép sai thì nêu pages để nhìn lại ảnh trang.")
        links = [p for p in paths if re.match(r"https?://", p) or self.web and p.startswith("/") and "?" in p]
        cannot = ""
        if links and not self.web:
            paths = [p for p in paths if p not in links]
            cannot = ("Công cụ này chỉ đọc tệp có sẵn trong máy làm việc, không mở được địa chỉ web."
                      + (" Tài liệu đang hiện trên màn hình thì đọc bằng man_hinh, ảnh đã xem đủ chữ thì chép vào ghi_lai." if self.reasons else ""))
            if not paths:
                return Outcome(cannot, ok=False)
        asked = []
        if links and self.web:
            got = await self._download(links)
            cannot = _gaps(got.errors, "CHƯA TẢI ")
            paths = [p for p in paths if p not in links] + got.values
            asked = got.links
            if not paths:
                return Outcome(cannot or got.text, ok=False)
        # Nhìn lại thì chép mới, không dùng bản chép cũ, nên chỉ cho vài trang mỗi lần.
        read = await docs.read(self.box, self.reader, paths, pages, until or self.deadline - 30, self._log,
                               max_images=8 if known else None, seen=None if known else self.copies, force=known, task=self.instruction)
        if self.web and not read.saved:
            read.text += "\nTệp đính kèm trên web thì đưa thẳng địa chỉ http của nó vào paths."
        if read.saved and not pages and not known:
            self._note_docs(paths, read, asked)
        elif read.saved and not known:
            self.texts.append(read.saved)
        return Outcome(f"{cannot}\n{read.text}".strip(), ok=read.ok or bool(read.saved), saved=read.saved)

    async def _app_files(self) -> list[dict[str, str]]:
        """Mọi tệp gốc của đề mà chưa đọc thành chữ, và tệp model thu dữ liệu đã tự ghi."""
        documents, others = await docs.find(self.box, [APP, DATA], f"{APP}/output")
        files = [p for p in sorted([*documents, *others]) if p not in self.known and p not in self.fetched
                 and not (self.blocks and self.blocks(p))]  # trừ tệp token của màn hình
        if len(files) > 60:  # quá nhiều tệp thì nêu thư mục
            files = sorted({p.rsplit("/", 1)[0] for p in files})[:60]
        return [{"tep": p, "mo_ta": ""} for p in files]

    async def decide_now(self, note: str) -> Outcome:
        """Harness tự gọi phiên quyết với mọi tệp trong /app và dữ liệu đã thu, không chờ model thu dữ liệu."""
        return await self._decide({"du_lieu": await self._app_files(), "ghi_chu": note})

    async def salvage(self) -> None:
        """Dừng mà chưa có kết quả thì ghi kết quả của lần chạy đạt gần nhất, trừ khi model thu dữ liệu đã tự ghi đủ tệp."""
        if self.settled or not self.last.ok or self.reasons:
            return
        wanted = [p for p in decide_mod.wanted_outputs(self.instruction) if not p.endswith("/")]
        if self.wrote and wanted and (await self.box.run(" && ".join(f"test -s {shlex.quote(p)}" for p in wanted), 5)).ok:
            return
        if verdict := await decide_mod.salvage(self.box, self.web, self.last, self.instruction, self.deadline + 20, self.gateway, self.trace):
            self.trace.add("user", verdict.text)

    async def _decide(self, args: dict[str, Any]) -> Outcome:
        try:
            return await self._decide_once(args)
        except Exception as exc:  # lỗi bất ngờ trong harness không được làm mất cả đề, việc đã gửi vẫn còn trong sổ
            where, self.sent = traceback.extract_tb(exc.__traceback__)[-1], True
            return Outcome(f"Bước quyết dừng vì lỗi trong harness ({type(exc).__name__}: {exc}, {where.name}:{where.lineno}). "
                           "Có thể đã ghi tệp và gửi một phần. Đọc lại trạng thái rồi gọi quyet lần nữa.", ok=False)

    async def _decide_once(self, args: dict[str, Any]) -> Outcome:
        # Phiên quyết cần hơn 20 giây và chừa 25 giây để kết thúc.
        if self._left() <= 45:
            if self.settled and self.last.saved and not self._stale():
                return Outcome("Không đủ giờ gọi quyet. Giữ tệp đã chốt, bổ sung tệp còn thiếu và kiểm tra việc đã gửi.", ok=False)
            self.unlocked = True
            return Outcome("Không đủ giờ gọi quyet. Tự ghi ngay kết quả đang có rồi gọi finish.", ok=False)
        files = args.get("du_lieu", [])
        if not isinstance(files, list) or not all(
                isinstance(f, dict) and isinstance(f.get("tep"), str) and f["tep"].strip()
                and isinstance(f.get("mo_ta", ""), str) for f in files):
            return Outcome("du_lieu phải là danh sách các tệp có tep và mo_ta.", ok=False)
        files = [{"tep": f["tep"], "mo_ta": f.get("mo_ta", "")} for f in files]
        named = {f["tep"] for f in files}
        files += [{"tep": path, "mo_ta": note} for path, note in self.fetched.items() if path not in named]
        self.tries += 1
        self.refused = False
        parts = await self._web_state()
        if self.todo:
            parts.append("### Việc phiên trước giao lại\n" + "\n".join(self.todo))
        if self.did:
            parts.append("### Lệnh đổi trạng thái máy đã chạy từ trước, không chạy lại\n" + "\n".join(self.did)[-6000:])
        if self.gaps:
            parts.append("### Dữ liệu harness biết là CÓ THỂ CÒN THIẾU\n" + _clip(_gaps(self.gaps, "- "), 6_000, "còn nữa") +
                         "\nCần cho đề thì trang web tự đọc bằng `xem`, trang ảnh thì đọc bằng `doc_anh`. Không coi phần thiếu là không có.")
        if self.machine:
            parts.append(f"### Máy\n{self.machine}")
        if str(args.get("ghi_chu") or "").strip():
            parts.append(f"### Ghi chú của đồng nghiệp (chưa kiểm chứng, phải tính lại mọi kết luận từ dữ liệu gốc)\n{str(args['ghi_chu'])[:4000]}")
        parts.insert(0, await self._gather(files, parts))
        data, verdict = "\n\n".join(parts), None
        # Chỉ xét giờ còn lại, không xét nhịp các lượt trước: nhịp đó gồm cả lúc chờ hạn mức, mà đổi sang v-flash cũng phải chờ như vậy.
        if self._left() >= PRO_NEEDS:
            # Chừa một phiên v-flash nếu v-pro treo.
            verdict = await self._ask(self.model, self.level, data, 90 if self._left() >= 300 else 70)
        if verdict is None or verdict.failed and self._left() > 45:
            verdict = await self._ask("v-flash", "off", data)
        if verdict.failed and self._left() < 150 and not self.settled:
            verdict = await decide_mod.salvage(self.box, self.web, self.last, self.instruction, self.deadline, self.gateway, self.trace) or verdict
        if verdict.did:
            self.did.append(verdict.did)
        self.sent = self.sent or verdict.sent
        await self._settle(verdict)
        self.done = verdict.ok and not self.owed
        self.kept = self.kept or verdict.ok or verdict.sent
        if verdict.ok or verdict.sent or verdict.todo:
            self.settled = not verdict.todo  # còn việc giao lại thì phiên sau tính xong mà hết giờ vẫn được nhận
        if not verdict.failed:  # đã chốt, hoặc trả lại vì thiếu dữ liệu: kết quả cũ không còn dùng được
            self.last = decide_mod._Run(saved=self.last.saved)
        if verdict.ok:
            self.tries = 0

        if verdict.ok or verdict.todo:
            self.todo, self.refused = list(verdict.todo), False
        self.returned += bool(verdict.todo)
        self.unlocked = self.unlocked or bool(verdict.todo) or not verdict.ok and self.tries >= 3
        if verdict.clear:
            # Kết thúc luôn. Để model thu dữ liệu tính lại thì nó hay ghi đè kết quả đúng của phiên quyết.
            return Outcome(verdict.text, finished=True)
        if verdict.review and not verdict.ok:
            verdict.text += "\nĐọc lại trạng thái trên ứng dụng rồi gọi quyet lần nữa."
        if verdict.ok:
            printed = verdict.shown.split("\n\nTệp đã sinh:", 1)[0].strip()
            verdict.text += (("\nViệc còn lại nào phải gửi lên ứng dụng thì gọi quyet lần nữa để làm tiếp, việc khác thì tự làm." if verdict.todo else "") +
                             "\nChỉ kiểm phần chưa chắc ở trên: ứng dụng đã nhận việc chưa, việc còn lại làm xong chưa. Không tính lại kết quả. "
                             "Xong thì gọi finish." +
                             (f"\nSố liệu đã tính, phải làm nốt thì lấy ở đây, không ghi theo trí nhớ:\n{_clip(printed, 6_000, 'phần còn lại đã cắt')}" if printed else ""))
        return Outcome(verdict.text, ok=verdict.ok)

    async def _web_state(self) -> list[str]:
        """Biểu mẫu đã thấy và việc đã gửi trên ứng dụng web, cho phiên quyết."""
        parts = []
        if self.web:
            forms = await self.web.forms()
            if forms.strip():
                parts.append("### Biểu mẫu trên ứng dụng (mỗi dạng một mẫu, địa chỉ và giá trị thay theo từng đối tượng)\n"
                             + _clip(forms, 26_000, "xem biểu mẫu thật bằng web.lay(địa chỉ trang)['form']"))
            ledger = await self.web.ledger()
            if isinstance(ledger, list) and ledger:
                parts.append("### Việc đã gửi lên ứng dụng từ trước, không gửi lại\n" +
                             _clip("\n".join(f"- {r.get('ma')}: {r.get('trang_thai')} {r.get('url')}" + (f", trang trả về lưu ở {r['trang_ve']}" if self.todo and r.get("trang_ve") else "")
                                             for r in ledger), 10_000,
                                   f"{len(ledger)} việc, việc trùng được tự bỏ qua khi gửi"))
        if self.owed:
            parts.append("### Việc trong kế hoạch trước mà ứng dụng CHƯA nhận, hoặc đã nhận nhưng chưa chắc trọn vẹn\n"
                         "Đề vẫn cần thì đưa lại vào mảng với nguyên `ma`, sửa chỗ bị từ chối nếu có. Việc DA_GUI đã có trên ứng dụng: xem lại rồi chỉ làm phần còn thiếu.\n" +
                         _clip("\n".join(f"- {r.get('ma')}: {r.get('trang_thai')} {r.get('url') or ''} {r.get('than') or ''} {r.get('loi') or r.get('ngo') or ''}"
                                         + (f", trang trả về lưu ở {r['trang_ve']}" if r.get("trang_ve") else "") for r in self.owed),
                               8_000, f"tổng cộng {len(self.owed)} việc"))
        return parts

    async def _gather(self, files: list[dict[str, str]], parts: list[str]) -> str:
        """Gom dữ liệu vừa phần ngữ cảnh còn lại sau đề, các mục khác, chương trình của phiên trước và ảnh (mỗi ảnh tốn bằng 2.600 ký tự)."""
        taken = sum(len(p) + 2 for p in parts) + len(self.draft) + max(0, len(self.instruction) - 6_000) + 2_600 * min(decide_mod.MAX_SHOTS, len(self.shots))
        return await gather(self.box, self.texts, files, max(25_000, MAX_INPUT - taken), APP, limit=min(40, max(10, self._left() / 6)))

    def _stale(self) -> bool:
        """Ứng dụng từ chối một phần nên tệp đã chốt có thể nêu cả việc không thành, mà không còn giờ cho phiên quyết sửa."""
        return self._left() <= 45 and any(r.get("trang_thai") in ("TU_CHOI", "HONG", "CHUA_GUI") for r in self.owed)

    async def _settle(self, verdict: Verdict) -> None:
        """Đối chiếu việc còn nợ với sổ gửi. Còn việc chưa thấy gửi thì chưa được coi là xong."""
        self.owed += verdict.pending
        if not self.owed:
            return
        ledger = await self.web.ledger()
        to = lambda r: r.get("dich") or r.get("url")
        pages: dict[str, set[Any]] = {}  # trang trả về -> nơi các việc sau đã gửi từ trang đó
        passed = lambda r: decide_mod._moved_on(r, pages.get(r.get("trang_ve")))
        good: list[dict[str, Any]] = []
        for r in sorted(ledger if isinstance(ledger, list) else [], key=lambda r: -(r.get("luc") or 0)):  # bước sau đã xong thì bước trước nó cũng xong
            if r.get("trang_thai") == "DA_GUI" and (not r.get("ngo") or passed(r)):
                if not r.get("ngo"):
                    good.append(r)
                if r.get("tu_trang"):
                    pages.setdefault(r["tu_trang"], set()).add(to(r))
        keys = {r[k] for r in good for k in ("khoa", "khoa_neu") if r.get(k)}
        # Phiên sau hay dùng lại ma cho việc khác, nên cùng ma chỉ tính khi gửi tới cùng nơi và sau lúc việc kia bị nợ.
        later = lambda r: [g for g in good if (g.get("luc") or 0) > (r.get("luc") or 0)]
        sent = lambda r: (r.get("trang_thai") == "DA_GUI" and passed(r)) or (not r.get("chua_doc") and keys & {r.get("khoa"), r.get("khoa_neu")}) or any(
            str(g.get("ma")) == str(r.get("ma")) and to(g) == to(r) for g in later(r)) or decide_mod._goes_on(r, [{"url": to(g)} for g in later(r)])
        self.owed = list({r.get("khoa") or r.get("ma"): r for r in self.owed if not sent(r)}.values())
        if self.owed and verdict.ok:
            verdict.clear = False
            verdict.text += ("\nCHƯA THẤY GỬI hoặc chưa chắc đã có hiệu lực: " + ", ".join(str(r.get("ma")) for r in self.owed[:30]) +
                             ". Mở ứng dụng xem đã có hiệu lực hoặc đã được thay bằng việc khác chưa. Chưa thì gọi quyet lần nữa.")

    async def rows(self, url: str, limit: float) -> str:
        """Trạng thái từng dòng của bảng trên ảnh. v-pro lái màn hình có lúc đọc cả cột theo dòng đầu, nên v-swift chép riêng để đối chiếu."""
        try:
            reply = await self.eye.chat([{"role": "user", "content": [{"type": "text", "text": ROWS}, {"type": "image_url", "image_url": {"url": url}}]}],
                                        None, deadline=time.monotonic() + limit, thinking="off", max_tokens=600)
        except (TimeoutError, RuntimeError, ValueError, openai.APIError):  # thiếu bản chép thì v-pro tự đọc
            return ""
        self.trace.add_reply(reply, "off")["extra"]["phase"] = "chep_bang"
        text = reply.content.rpartition("\n")[0] if reply.truncated else reply.content
        return text.strip() if text.count("|") > 1 else ""

    async def look(self, image: bytes, claim: str, limit: float) -> str:
        """Nhìn ảnh màn hình ngay trước thao tác không hoàn tác được. Trả chuỗi rỗng khi điều model nêu đúng, còn lại là chỗ sai."""
        url = "data:image/png;base64," + base64.b64encode(image).decode()
        reply = await self.reader.chat([{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": CHECK.format(claim=claim[:1000])}]}],
                                       None, deadline=time.monotonic() + limit, thinking="off", max_tokens=600)
        self.trace.add_reply(reply, "off")["extra"]["phase"] = "kiem_anh"
        *seen, last = reply.content.strip().splitlines() or [""]
        if re.fullmatch(r"\W*(?:dòng \d\W*)?(?:DUNG|ĐÚNG)\W*", last, re.I) and not reply.truncated:  # "Đúng mã phiếu, nhưng số tiền là..." vẫn là sai
            return ""
        return (" ".join(seen) or last)[:400] + ("\nKhông khớp với điều bạn ghi. Mở nhầm mục thì tìm lại đúng dòng cần mở, đừng dùng lại y cũ.")

    async def _reason(self) -> Outcome:
        if self._left() < REASON_TIME:
            return Outcome("Không đủ giờ gọi tinh. Tự tính bằng run rồi thao tác ngay.", ok=False)
        try:
            return await self._reason_once()
        except Exception as exc:
            self.sent, self.tries = True, 3  # mở đường gửi bằng run
            return Outcome(f"Bước tính dừng vì lỗi trong harness ({type(exc).__name__}: {str(exc)[:200]}). Tự tính bằng run rồi thao tác.", ok=False)

    async def _reason_once(self) -> Outcome:
        files = await self._app_files() + [{"tep": path, "mo_ta": note} for path, note in self.fetched.items()]
        look = bool(self.web or files or self.known)
        parts = [ON_SCREEN.format(stage=decide_mod.STAGE, web="Việc trên màn hình thì chỉ nêu trong kết luận, việc phải gửi trên trang web thì ghi viec.json như thường."
                                  if self.web else "Không ghi viec.json." + ("" if look else " Mọi dữ kiện đã ở dưới đây, phiên này không xem thêm được gì."))]
        if self.machine:
            parts.append(f"### Máy\n{self.machine}")
        parts += await self._web_state()
        parts.insert(1, await self._gather(files, parts))
        self.last = decide_mod._Run(shots=self.shots, copied=_clip("\n---\n".join(self.notes), 12_000, "phần sau có trong ảnh"))
        conclusion = shlex.quote(decide_mod.ROOT.rstrip("/") + CONCLUSION)
        await self.box.run(f"rm -f {conclusion}", 5)  # lần tính trước có thể khác dữ kiện
        verdict = await self._ask(self.model, self.level, "\n\n".join(parts), 80, look)
        self.sent = self.sent or verdict.sent
        if verdict.ok:
            self.draft = ""  # lần gọi sau có dữ kiện khác, không sửa tiếp chương trình này
        else:
            ran = (f"\nChương trình đã chạy được nhưng chưa chốt, chưa ghi gì. Nó in ra:\n{_clip(self.last.shown, 9_000, 'chỉ để đối chiếu')}"
                   if verdict.failed and self.last.ok and not self.last.fixing else "")
            return Outcome(verdict.text.replace("gọi lại quyet", "gọi lại tinh") + ran, ok=False)
        # Kết luận nằm ở tệp riêng. Phần chương trình in ra chỉ để đối chiếu dữ kiện, và lặp lại chính các tệp vừa sinh.
        found = await self.box.run(f"cat {conclusion}", 5, 16_000)
        shown = verdict.shown.split("\n\nTệp đã sinh:", 1)[0]
        text = f"KẾT LUẬN\n{found.output}\n\nCHƯƠNG TRÌNH IN RA\n{_clip(shown, 5_000, 'chỉ để đối chiếu')}" if found.ok and found.output.strip() else _clip(shown, 9_000, "chỉ để đối chiếu")
        saved = [f[len(decide_mod.STAGE):] for f in self.last.saved if not f.endswith(CONCLUSION)]
        wrote = [f for f in saved if f.startswith("/app/")]
        if len(wrote) < len(saved):  # tệp đang mở trên màn hình nằm ở máy khác
            text = f"{', '.join(f for f in saved if f not in wrote)[:1000]} CHƯA có trên màn hình, phải làm bằng thao tác trên màn hình.\n" + text
        if verdict.sent:
            text += "\n\nPhần gửi trên trang web:\n" + _clip(verdict.text, 4_000, "xem lại trên trang web")
        return Outcome(f"Đồng nghiệp đã tính xong. {'Đã ghi tệp ' + ', '.join(wrote[:20]) if wrote else 'Chưa ghi tệp kết quả nào'}. Thao tác trên màn hình thì chưa làm, bạn làm theo đúng "
                       "kết luận này. Dữ kiện nào ở dưới sai với màn hình thì mở lại đúng chỗ đó cho hiện rõ rồi gọi lại tinh.\n" + text)

    async def _ask(self, model: str, level: str, data: str, reserve: int = 25, look: bool = True) -> Verdict:
        if self.draft:
            data += ("\n\n### Phiên trước\n"
                     + ("Kết quả này đã được chốt và ghi. Giữ nguyên cách tính, chỉ làm nốt việc còn lại hoặc sửa chỗ có bằng chứng là sai." if self.kept
                        else "Phiên trước dừng trước khi chốt. Cách làm đúng thì sửa chỗ lỗi rồi chạy lại, không viết lại từ đầu.")
                     + "\n" + self.draft)
        async def read(paths: list[str], pages: str, until: float) -> str:
            return (await self._read({"paths": paths, "pages": pages}, until, again=True)).text
        verdict = await decide(self.box, self.web, self.gateway.sibling(model), self.trace, self.instruction, data,
                               self.deadline - reserve, level, self.last, self.deadline, read if look else None, self.blocks)
        if verdict.draft:
            self.draft, self.kept = verdict.draft, verdict.ok or verdict.sent
        return verdict
