"""Bàn làm việc của một đề: mở đầu bằng phần dò không cần model, rồi giữ luật thu trước, quyết sau, ghi cuối cùng.

v-flash chỉ thu dữ liệu ra tệp. Công cụ `quyet` mở phiên của v-pro để tính và chốt. Trước lúc chốt, lệnh gửi lên ứng dụng web
bị từ chối, vì thao tác đã gửi thường không hoàn tác được.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import shlex
import time
import traceback
import unicodedata
from typing import Any

from . import decide as decide_mod, docs, verify as verify_mod
from .box import Box
from .decide import MAX_INPUT, Verdict, decide
from .gateway import Gateway, Reply
from .gather import gather
from .guard import sends_data, touches_input, writes_output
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

CHECK = """Ảnh là màn hình một phần mềm lúc này. Người đang thao tác cho rằng: {claim}

Trả lời đúng hai dòng.
Dòng 1: "THẤY: " rồi chép nguyên văn từ ảnh: mã, tên của mục đang mở hoặc đang được chọn; việc đang chờ xác nhận nếu có; giá trị hiện có trong từng ô/hộp chọn được nhắc tới (ô trống thì ghi là trống; nếu mã/giá trị người đó nêu không thấy trên ảnh thì ghi rõ là không thấy).
Dòng 2: DUNG hoặc SAI. BẮT BUỘC ghi SAI nếu bất kỳ mã, trạng thái, lý do hay giá trị ô/hộp chọn nào người đó nêu bị khác với ảnh, đang trống, hoặc không thấy trên ảnh trong khi ảnh hiện giá trị khác. \
Chỉ bỏ qua chi tiết không có trên màn hình khi không mâu thuẫn với ô đang hiện; viết không dấu, viết tắt, khác chữ hoa, khác dấu phân nhóm số, chữ bị cắt ở mép khung vẫn là DUNG."""
CONCLUSION = "/tmp/t2/ket_luan.txt"
ON_SCREEN = """### Cách làm riêng cho đề này
Phần mềm của đề chỉ dùng được bằng màn hình, đồng nghiệp sẽ bấm theo kết luận của bạn. {web}
- Đầu chương trình đặt dữ kiện từng mục thành biến, chép đúng từng ô, kể cả ô ghi 'không có'. In lại dữ kiện này cạnh kết luận để đối chiếu.
- Viết chương trình ngắn gọn (không lặp lại dữ kiện thành văn bản dài dòng để tránh bị cắt phản hồi do quá dài).
- Chỉ xử lý và ghi vào tệp kết quả các bản ghi đúng trạng thái chờ xử lý trong phạm vi đề; tuyệt đối không đưa bản ghi đã xử lý lịch sử vào kết quả.
- Ghi vào {stage}""" + CONCLUSION + """: theo đúng thứ tự phải làm, từng mục cần thao tác gì, chọn mã hay nhập giá trị nào, điều khoản nào. Nêu cả mục không được đụng tới.
- Đề đòi tệp kết quả thì vẫn ghi dưới {stage} như thường.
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
- Khi bảng danh sách bị rút gọn dòng, KHÔNG tự đoán địa chỉ chi tiết tuần tự (như /0001../0006) — phải đọc tệp JSON đầy đủ của trang hoặc dùng web_tai để lấy đủ mọi liên kết thật.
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
NEED_TINH = (
    "Bị từ chối lần đầu (chưa ghi gì): đề màn hình này có quy định/tài liệu hoặc điều kiện cần tính chính xác, "
    "nhưng bạn chưa gọi công cụ `tinh`. Hãy gọi `tinh` để đồng nghiệp tính bằng mã Python và ghi tệp kết quả chính xác "
    "(nếu đề thực sự chỉ chép nguyên văn không cần áp quy định/tính toán, hãy gọi lại lệnh ghi này một lần nữa)."
)
GUI_FINISH_GUARD = (
    "Chưa kết thúc được (nhắc 1 lần): chưa thấy thao tác bấm/nhập xử lý nào trên phần mềm màn hình sau khi tính kết luận. "
    "Nếu đề yêu cầu duyệt/từ chối/lưu trên giao diện phần mềm thì hãy thực hiện bằng `man_hinh` ngay; "
    "nếu kết luận thực sự không cần bấm thao tác nào trên màn hình thì gọi `finish` lần nữa."
)
WRAP_UP = ("Còn khoảng {left} giây. Nếu chưa có kết quả thì gọi `quyet` ngay với dữ liệu đang có. Có rồi thì gọi finish.")


def _clip(text: str, limit: int, rest: str) -> str:
    """Cắt ở ranh giới dòng và nói rõ là đã cắt."""
    if len(text) <= limit:
        return text
    kept = text[:limit].rsplit("\n", 1)[0]
    return f"{kept}\n[... đã cắt {len(text) - len(kept)} ký tự: {rest}]"


def _short(model: str) -> str:
    return (model or "").rsplit("/", 1)[-1]


def _is_later(g_luc: Any, r_luc: Any) -> bool:
    gl, rl = g_luc or 0, r_luc or 0
    if gl > rl:
        return True
    # Lệch đồng hồ host/container (<= 2 giây) chỉ áp cho Unix epoch thực tế.
    return gl > 1_000_000_000 and rl > 1_000_000_000 and gl >= rl - 2.0


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _parse_page_nums(pages: str) -> set[int] | None:
    text = (pages or "").strip()
    if not text:
        return None
    nums: set[int] = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        a, b = a.strip(), (b or a).strip()
        if not (a.isdigit() and b.isdigit()):
            return None
        lo, hi = int(a), int(b)
        if lo < 1 or lo > hi or hi - lo > 2000:
            return None
        nums.update(range(lo, hi + 1))
    return nums or None


_CLAIM_CODE_RE = re.compile(r"(?<![A-Z0-9_-])[A-Z][A-Z0-9_-]{3,}(?![A-Z0-9_-])")
_ABSENT_MARK_RE = re.compile(r"\b(?:không thấy|không có|chưa chọn|để trống|trống|rỗng)\b", re.I)
_FIELD_VALUE_RE = re.compile(r"(?:lý do|trạng thái|mã lý do|giá trị|hộp chọn|ô\s+\S+)\s*[:=]", re.I)


def _fold_vn(text: str) -> str:
    norm = unicodedata.normalize("NFD", text.replace("Đ", "D").replace("đ", "d"))
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^A-Z0-9]+", "_", stripped.upper()).strip("_")


def _extract_codes(text: str) -> list[str]:
    return [
        tok for tok in dict.fromkeys(_CLAIM_CODE_RE.findall(text))
        if ("_" in tok or "-" in tok or any(ch.isdigit() for ch in tok))
    ]


def _code_in_seen(code: str, seen_upper: str, seen_folded: str) -> bool:
    if re.search(rf"(?<![A-Z0-9_-]){re.escape(code)}(?![A-Z0-9_-])", seen_upper):
        return True
    folded_code = _fold_vn(code)
    if folded_code and re.search(rf"(?<![A-Z0-9]){re.escape(folded_code)}(?![A-Z0-9])", seen_folded):
        return True
    for m in re.finditer(r"([A-Z0-9_-]{4,})(?:\.\.\.|…)", seen_upper):
        if code.startswith(m.group(1)):
            return True
    return False


def _look_contradicts_claim(claim: str, seen_text: str) -> list[str]:
    """Chặn câu DUNG giả khi dòng THẤY mâu thuẫn hoặc báo thiếu mã/giá trị in hoa mà model đang khẳng định."""
    if not seen_text.strip() or not claim.strip():
        return []
    claim_codes = _extract_codes(claim)
    if not claim_codes:
        return []
    seen_upper = seen_text.upper()
    seen_folded = _fold_vn(seen_text)
    missing = [code for code in claim_codes if not _code_in_seen(code, seen_upper, seen_folded)]
    if not missing:
        return []
    seen_codes = [c for c in _extract_codes(seen_upper) if c not in claim_codes]
    has_absent = bool(_ABSENT_MARK_RE.search(seen_text))
    has_field_conflict = any("_" in c for c in missing) and bool(_FIELD_VALUE_RE.search(seen_text))
    if seen_codes or has_absent or has_field_conflict:
        return missing
    return []


class Desk:
    def __init__(self, box: Box, web: Web | None, gateway: Gateway, trace: Trace, instruction: str, deadline: float,
                 *, model: str = "v-pro", level: str = "low", reader: str = "v-pro", decides: bool = True, reasons: bool = False,
                 blocks: Any = None, verify_llm: str = "non_pro") -> None:
        self.box, self.web, self.gateway, self.trace = box, web, gateway, trace
        self.instruction, self.deadline = instruction, deadline
        self.model, self.level, self.decides = model, level, decides
        self.verify_llm = verify_llm
        self.reasons = reasons      # đề màn hình: phiên quyết chỉ tính, model đang xem màn hình tự bấm
        self.blocks = blocks
        self.shots: list[tuple[str, str]] = []
        self.notes: list[str] = []  # ghi_lai của các lần xem màn hình
        # v-flash bỏ sót nét gạch ngang ở chữ viết tay, v-pro tắt suy luận thì không (bench/do_doc_anh.py).
        # Riêng kiem_anh (CHECK) đã kiểm chứng v-swift đạt 3/3 ngang v-pro ở ~0.8s nên tách sang v-swift để giảm tải v-pro.
        self.reader = gateway.sibling(reader)
        self.checker = gateway.sibling("v-swift") if self._has_model("v-swift") else self.reader
        self.texts: list[str] = []       # tệp chữ của các lần đọc tài liệu
        self.known: dict[str, str] = {}  # tài liệu đã đọc trọn và tệp chữ của nó
        self.fetched: dict[str, str] = {}  # tệp web_tai đã tải và mô tả
        self.attached: set[str] = set()  # địa chỉ tệp đính kèm đã tải
        self.copies: dict[tuple[str, int], str] = {}  # bản chép từng trang ảnh, đọc lại tệp thì không gửi ảnh lần nữa
        self.gap_pages: dict[str, dict[str, set[int]]] = {}  # tệp -> trang hoãn (off) và trang lỗi (lost)
        self.done_pages: dict[str, set[int]] = {}  # tệp -> trang đã chép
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
        self.reasoned = False
        self.tinh_nudged = False
        self.gui_acted = False
        self.gui_acted_after_tinh = False
        self.finish_nudged = False
        self.direct_verified = False
        self.direct_code = "" 
        self.todo: list[str] = []  # việc phiên quyết giao lại, nhắc một lần trước khi cho kết thúc
        self.tries = self.returned = 0  # số lần quyết liền nhau chưa xong, số lần giao việc lại

    @property
    def tools(self) -> list[dict[str, Any]]:
        return [_read_tool("Tệp, thư mục, mẫu tên hoặc địa chỉ web của tệp" if self.web else "Tệp, thư mục hoặc mẫu tên trong máy làm việc"),
                *([WEB_TOOL, FETCH_TOOL] if self.web else []), *([DECIDE_TOOL] if self.decides else []),
                *([REASON_TOOL] if self.reasons else [])]

    def _has_model(self, short_name: str) -> bool:
        finder = getattr(self.gateway, "_find", None)
        return bool(finder(short_name)) if callable(finder) else False

    def _is_exhausted(self, model: str) -> bool:
        pacer = getattr(self.gateway, "pacer", None)
        check = getattr(pacer, "is_exhausted", None)
        if not callable(check):
            return False
        finder = getattr(self.gateway, "_find", None)
        resolved = finder(model) if callable(finder) else None
        return bool(check(resolved or model))

    def _gui_needs_tinh(self) -> bool:
        if not self.reasons or self.reasoned or self._left() <= REASON_TIME:
            return False
        if self.texts or self.web:
            return True
        return "/app/output" in self.instruction and len(self.instruction) >= 350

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
            tries: list[docs.Reading] = []
            best = None
            for _ in range(3):
                again = await docs.read(self.box, self.reader, paths, "", min(self.deadline, time.monotonic() + 100), self._log,
                                        max_images=AUTO_IMAGES, seen=self.copies, task=self.instruction)
                if again.seen:
                    self._note_docs(paths, again, keep_text=False)
                    tries.append(again)
                if best is None or again.done or again.seen and not best.seen:
                    best = again
                if getattr(again, "exhausted", False) or again.seen and not again.missing or self._left() < 330:
                    break
            seen = {name for read in tries for name in (*read.done, *read.off, *read.lost)}
            for path in paths:
                if path not in seen:
                    self.gaps.setdefault(path, "harness chưa đọc được trang nào của tệp")
            self.unread = bool(self.gaps)
            if best.seen:
                self.texts.extend(read.saved for read in tries if read is best or any(
                    set(nums) - set(best.done.get(name, ())) for name, nums in read.done.items()))
                parts.append(f"Tài liệu harness đã đọc sẵn, `{'tinh' if self.reasons else 'quyet'}` cũng nhận được, không cần đọc lại: " + best.text)
            else:
                parts.append("Harness chưa đọc được tài liệu trong /app, tự đọc bằng `doc_tai_lieu`: " + best.text[:300])
        if self.web:
            seen = await self.web.probe()
            if seen.saved:
                self.fetched[seen.saved] = "Trang đầu ứng dụng web harness đã mở sẵn (bảng danh sách đầy đủ các dòng trang đầu)"
            parts.append("Trang web harness đã mở sẵn:\n" + seen.text + await self._attachments(seen.links, 12))
        return "\n\n".join(parts)

    def _note_docs(self, paths: list[str], read: docs.Reading, asked: list[str] | None = None,
                   *, keep_text: bool = True) -> None:
        """Nhận một lần đọc trọn tệp: bản chữ, các chỗ thiếu và tệp đính kèm."""
        if keep_text:
            self.texts.append(read.saved)
        self.fetched.update(dict.fromkeys(read.attached, "Tệp đính kèm nằm trong PDF"))
        self._reconcile(read)
        complete = []
        if read.ok and not (read.unread or read.missing):
            if read.seen:
                for path in paths:
                    matching = [name for name in read.done if name == path or name.startswith(path.rstrip("/") + "/")]
                    if matching and all(name not in self.gaps for name in matching) and path not in self.gaps:
                        complete.append(path)
            else:
                complete = [path for path in paths if path not in self.gaps]
            self.known.update(dict.fromkeys(complete, read.saved))
            if len(complete) == len(paths):
                self.known.update(dict.fromkeys(asked or (), read.saved))

    def _reconcile(self, read: docs.Reading, *, subset: bool = False) -> None:
        """Cập nhật các trang đã gặp, giữ nguyên trạng thái của các tệp khác."""
        for name in dict.fromkeys([*read.done, *read.off, *read.lost]):
            total = read.total.get(name)
            if total is None:
                if name not in self.done_pages and (name in read.lost or name in read.off):
                    self.gaps.setdefault(name, "chưa biết số trang của tệp, coi như cả tệp chưa đọc được")
                continue
            have = self.gap_pages.setdefault(name, {"off": set(), "lost": set()})
            done, lost = set(read.done.get(name, ())), set(read.lost.get(name, ()))
            finished = self.done_pages.setdefault(name, set())
            finished.difference_update(lost)
            finished.update(done)
            have["lost"].difference_update(done)
            have["lost"].update(lost)
            have["off"].update(read.off.get(name, ()))
            if subset or name in self.gaps:
                have["off"].update(range(1, total + 1))
            have["off"].difference_update(finished | have["lost"])
            if have["off"] or have["lost"]:
                self.known.pop(name, None)
                self.gaps[name] = "; ".join(filter(None, (
                    f"trang quét hoặc ảnh chưa đọc: trang {docs.pages_text(have['off'])}" if have["off"] else "",
                    f"có trang không chép được, xem dòng [THIẾU trong tệp chữ: trang {docs.pages_text(have['lost'])}" if have["lost"] else "",
                )))
            else:
                del self.gap_pages[name]
                self.gaps.pop(name, None)
        self.unread = bool(self.gaps)

    def check(self, name: str, raw: str) -> str | None:
        """Lý do từ chối trước khi chạy, hoặc None."""
        early = self._left() > (REASON_TIME if self.reasons else 60)
        if self.web and (self.decides or self.reasons) and sends_data(name, raw):
            # Gửi tay thì không có sổ để tránh gửi hai lần, nên chỉ mở khi đường chính đã không làm được.
            if early and self.tries < 3 and self.returned < 2:
                return BLOCKED.format(tool="tinh" if self.reasons else "quyet")
            if self.sent:  # nhắc đúng một lần
                self.sent = False
                return SENT_BEFORE
        if self.reasons and not self.tinh_nudged and writes_output(name, raw) and self._gui_needs_tinh():
            self.tinh_nudged = True
            return NEED_TINH
        if self.reasons and name == "finish" and self._left() > 60 and not self.finish_nudged and self.reasoned and not self.gui_acted_after_tinh:
            self.finish_nudged = True
            return GUI_FINISH_GUARD
        if not self.decides:
            if not self.reasons:
                self.wrote = self.wrote or writes_output(name, raw)
                try:
                    parsed_args = json.loads(raw or "{}")
                except ValueError:
                    parsed_args = {}
                if isinstance(parsed_args, dict):
                    if name == "write_file" and str(parsed_args.get("path") or "").endswith(".py") and isinstance(parsed_args.get("content"), str):
                        self.direct_code = parsed_args["content"][:20_000]
                    elif name == "run" and isinstance(parsed_args.get("command"), str):
                        cmd = parsed_args["command"]
                        if "python" in cmd and len(cmd) >= 200:
                            self.direct_code = cmd[:20_000]
            return None
        writes = writes_output(name, raw)
        if not self.unlocked and early and writes:
            return TOO_EARLY
        if not self.unlocked and touches_input(name, raw):
            return READ_ONLY
        if name == "finish" and early:
            if not (self.done or self.refused):
                self.refused = True
                return NOT_YET
            if self.todo:
                text, self.todo = LEFT_OVER.format(todo="\n".join(f"- {t}" for t in self.todo)), []
                return text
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
        if (name == "finish" and not self.decides and not self.reasons
                and not self.direct_verified and self.wrote
                and (self.texts or self.web) and self._left() > 70
                and self._has_model("v-swift")):
            self.direct_verified = True
            if issue := await self._verify_direct():
                return Outcome(issue, ok=False)
            return None
        return None

    async def _attachments(self, links: list[str], most: int = 60) -> str:
        """Tệp đính kèm trên trang vừa mở thì tải và đọc luôn, model khỏi phải tự dò cách tải. Nhiều hơn most thì chờ model chọn."""
        new = [u for u in links if u not in self.attached]
        if not new or len(new) > most or self._left() < 90:
            return ""
        got = await self.web.download(new)
        if got.values:
            if len(got.values) >= len(new):
                self.attached.update(new)
            else:
                # Chỉ đánh dấu các URL đã tải thành công; URL lỗi để trống để lần xem sau tải lại được.
                vals = set(got.values)
                for u in new:
                    if any(u in line and any(v in line for v in vals) for line in got.text.splitlines()):
                        self.attached.add(u)
        pages, _ = await docs.find(self.box, got.values)
        self.fetched.update((p, "Tệp đính kèm tải từ web") for p in got.values if p not in pages)
        text = f"\n\nHarness đã tải các tệp đính kèm:\n{got.text[:3000]}"
        if pages:
            read = await docs.read(self.box, self.reader, pages, "", min(self.deadline - 60, time.monotonic() + 100), self._log,
                                   max_images=AUTO_IMAGES, seen=self.copies, task=self.instruction)
            if read.saved:
                self._note_docs(pages, read, new if len(pages) == len(new) else None)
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
            brief = got.text.split("\nTệp đính kèm", 1)[0].strip()
            self.fetched[path] = (
                f"Trang danh sách {', '.join(urls)[:300]} và trang chi tiết theo liên kết {args.get('theo_link')!r}.\n"
                + _clip(brief, 1600, "xem mẫu bằng xem nếu cần")
            )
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
        req_nums = _parse_page_nums(pages)

        def _already_read(p: str) -> bool:
            if p in self.known:
                return True
            if req_nums:
                done = self.done_pages.get(p, set()) | {pg for fp, pg in self.copies if fp == p}
                return req_nums <= done
            return False

        recheck = bool(paths) and (known or bool(pages) or again) and all(_already_read(p) for p in paths)
        links = [p for p in paths if re.match(r"https?://", p) or self.web and p.startswith("/") and "?" in p]
        cannot = ""
        if links and not self.web:
            paths = [p for p in paths if p not in links]
            cannot = ("Công cụ này chỉ đọc tệp có sẵn trong máy làm việc, không mở được địa chỉ web."
                      + (" Tài liệu đang hiện trên màn hình thì đọc bằng man_hinh, ảnh đã xem đủ chữ thì chép vào ghi_lai." if self.reasons else ""))
            if not paths:
                return Outcome(cannot, ok=False)
        asked = list(paths)
        if links and self.web:
            got = await self.web.download(links)
            paths = [p for p in paths if p not in links] + got.values
            if len(got.values) < len(links):
                asked = [p for p in asked if p not in links]
            if not paths:
                return Outcome(got.text, ok=False)
        # Nhìn lại thì chép mới, không dùng bản chép cũ, nên chỉ cho vài trang mỗi lần.
        read = await docs.read(self.box, self.reader, paths, pages, until or self.deadline - 30, self._log,
                               max_images=8 if recheck else None, seen=None if recheck else self.copies, force=recheck, task=self.instruction)
        if self.web and not read.saved:
            read.text += "\nTệp đính kèm trên web thì đưa thẳng địa chỉ http của nó vào paths."
        if read.saved and not pages and not recheck:
            self._note_docs(paths, read, asked)
        elif read.saved:
            self._reconcile(read, subset=bool(pages))
            if recheck and not known:
                fresh_map = getattr(read, "copies", None) or {}
                for name, nums in read.done.items():
                    for num in nums:
                        fresh_text = fresh_map.get((name, num))
                        if isinstance(fresh_text, str) and fresh_text.strip():
                            self.copies[(name, num)] = fresh_text
                        else:
                            self.copies.pop((name, num), None)
            if not known:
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
        if self.wrote:
            if wanted and (await self.box.run(" && ".join(f"test -s {shlex.quote(p)}" for p in wanted), 5)).ok:
                return
            if not wanted and (await self.box.run(f"test -d {shlex.quote(f'{APP}/output')} && find {shlex.quote(f'{APP}/output')} -type f -size +0c | grep -q .", 5)).ok:
                return
        until = max(self.deadline + 20, time.monotonic() + 20)
        if verdict := await decide_mod.salvage(self.box, self.web, self.last, self.instruction, until, self.gateway, self.trace):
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
        if self.owed:
            parts.append("### Việc trong kế hoạch trước mà ứng dụng CHƯA nhận, hoặc đã nhận nhưng chưa chắc trọn vẹn\n"
                         "Đề vẫn cần thì đưa lại vào mảng với nguyên `ma`, sửa chỗ bị từ chối nếu có. Việc DA_GUI đã có trên ứng dụng: xem lại rồi chỉ làm phần còn thiếu.\n" +
                         _clip("\n".join(f"- {r.get('ma')}: {r.get('trang_thai')} {r.get('url') or ''} {r.get('than') or ''} {r.get('loi') or r.get('ngo') or ''}" for r in self.owed),
                               8_000, f"tổng cộng {len(self.owed)} việc"))
        if self.did:
            parts.append("### Lệnh đổi trạng thái máy đã chạy từ trước, không chạy lại\n" + "\n".join(self.did)[-6000:])
        if self.gaps:
            parts.append("### Dữ liệu harness biết là CÓ THỂ CÒN THIẾU\n" + _clip("\n".join(f"- {k}: {v}" for k, v in self.gaps.items()), 6_000, "còn nữa") +
                         "\nCần cho đề thì trang web tự đọc bằng `xem`, trang ảnh thì đọc bằng `doc_anh`. Không coi phần thiếu là không có.")
        if self.machine:
            parts.append(f"### Máy\n{self.machine}")
        if str(args.get("ghi_chu") or "").strip():
            parts.append(f"### Ghi chú của đồng nghiệp\n{str(args['ghi_chu'])[:4000]}")
        parts.insert(0, await self._gather(files, parts))
        data, verdict = "\n\n".join(parts), None
        # Chỉ xét giờ còn lại, không xét nhịp các lượt trước: nhịp đó gồm cả lúc chờ hạn mức, mà đổi sang v-flash cũng phải chờ như vậy.
        if self._left() >= PRO_NEEDS and not self._is_exhausted(self.model):
            # Chừa thời gian cho tầng fallback nếu v-pro treo hoặc hết giờ.
            verdict = await self._ask(self.model, self.level, data, 90 if self._left() >= 300 else 70)
        if (verdict is None or verdict.failed and not verdict.filtered) and _short(self.model) != "v-swift" and self._has_model("v-swift") and self._left() > 110 and not self._is_exhausted("v-swift"):
            # Tầng 2 (đã kiểm chứng benchmark): v-swift bật thinking chính xác ngang v-pro với quy chế 2 chiều, nhanh & tách bucket TPM.
            if verdict is not None:
                self.last.verify_blocks = 0
            verdict = await self._ask("v-swift", "on", data, 55 if self._left() >= 200 else 25)
        if verdict is None:
            verdict = await self._ask("v-flash", "off", data)
        elif verdict.failed and not verdict.filtered and self._has_model("v-flash"):
            if _short(self.model) == "v-pro" and (not self.last.ok or self.last.half):
                if self._left() > 25:
                    self.last.verify_blocks = 0
                    verdict = await self._ask("v-flash", "on", data, reserve=5, first_required=True)
            elif self._left() > 45:
                self.last.verify_blocks = 0
                verdict = await self._ask("v-flash", "on" if self._left() > 110 else "off", data)
        if verdict.failed and not verdict.filtered and self._left() < 150 and not self.settled:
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

        self.todo, self.returned = list(verdict.todo) if verdict.ok or verdict.todo else self.todo, self.returned + bool(verdict.todo)
        self.unlocked = self.unlocked or bool(verdict.todo) or not verdict.ok and self.tries >= 3
        if verdict.clear:
            # Kết thúc luôn. Để model thu dữ liệu tính lại thì nó hay ghi đè kết quả đúng của phiên quyết.
            return Outcome(verdict.text, finished=True)
        if verdict.review and not verdict.ok:
            verdict.text += "\nĐọc lại trạng thái trên ứng dụng rồi gọi quyet lần nữa."
        if verdict.ok:
            verdict.text += (("\nViệc còn lại nào phải gửi lên ứng dụng thì gọi quyet lần nữa để làm tiếp, việc khác thì tự làm." if verdict.todo else "") +
                             "\nChỉ kiểm phần chưa chắc ở trên: ứng dụng đã nhận việc chưa, việc còn lại làm xong chưa. Không tính lại kết quả. "
                             "Xong thì gọi finish.")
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
                             _clip("\n".join(f"- {r.get('ma')}: {r.get('trang_thai')} {r.get('url')}" for r in ledger), 10_000,
                                   f"{len(ledger)} việc, việc trùng được tự bỏ qua khi gửi"))
        return parts

    async def _gather(self, files: list[dict[str, str]], parts: list[str]) -> str:
        """Gom dữ liệu vừa phần ngữ cảnh còn lại sau đề, các mục khác, chương trình của phiên trước và ảnh (mỗi ảnh tốn bằng 2.600 ký tự)."""
        taken = sum(len(p) + 2 for p in parts) + len(self.draft) + max(0, len(self.instruction) - 6_000) + 2_600 * min(decide_mod.MAX_SHOTS, len(self.shots))
        return await gather(self.box, self.texts, files, max(25_000, MAX_INPUT - taken), APP, limit=min(40, max(10, self._left() / 6)))

    async def _settle(self, verdict: Verdict) -> None:
        """Đối chiếu việc còn nợ với sổ gửi. Còn việc chưa thấy gửi thì chưa được coi là xong."""
        self.owed += verdict.pending
        if not self.owed:
            return
        ledger = await self.web.ledger()
        good = [r for r in ledger if r.get("trang_thai") == "DA_GUI" and not r.get("ngo")] if isinstance(ledger, list) else []
        keys = {r[k] for r in good for k in ("khoa", "khoa_neu") if r.get(k)}
        # Phiên sau hay dùng lại ma cho việc khác, nên cùng ma chỉ tính khi gửi tới cùng nơi và sau lúc việc kia bị nợ.
        to = lambda r: r.get("dich") or r.get("url")
        later = lambda r: [g for g in good if _is_later(g.get("luc"), r.get("luc"))]
        sent = lambda r: bool(keys & {r.get("khoa"), r.get("khoa_neu")}) or any(
            str(g.get("ma")) == str(r.get("ma")) and to(g) == to(r) for g in later(r)) or decide_mod._goes_on(r, [{"url": to(g)} for g in later(r)])
        self.owed = list({r.get("khoa") or r.get("ma"): r for r in self.owed if not sent(r)}.values())
        if self.owed and verdict.ok:
            verdict.clear = False
            verdict.text += ("\nCHƯA THẤY GỬI hoặc chưa chắc đã có hiệu lực: " + ", ".join(str(r.get("ma")) for r in self.owed[:30]) +
                             ". Mở ứng dụng xem đã có hiệu lực hoặc đã được thay bằng việc khác chưa. Chưa thì gọi quyet lần nữa.")

    async def look(self, image: bytes, claim: str, limit: float = 40.0) -> str:
        """Nhìn ảnh màn hình ngay trước thao tác không hoàn tác được. Trả chuỗi rỗng khi điều model nêu đúng, còn lại là chỗ sai."""
        url = "data:image/png;base64," + base64.b64encode(image).decode()
        checker = getattr(self, "checker", self.reader)
        reply = await checker.chat([{"role": "user", "content": [{"type": "text", "text": CHECK.format(claim=claim[:1000])}, {"type": "image_url", "image_url": {"url": url}}]}],
                                   None, deadline=time.monotonic() + limit, thinking="off", max_tokens=300)
        self.trace.add_reply(reply, "off")["extra"]["phase"] = "kiem_anh"
        *seen, last = reply.content.strip().splitlines() or [""]
        seen_text = " ".join(seen)
        if re.fullmatch(r"\W*(?:dòng 2\W*)?(?:DUNG|ĐÚNG)\W*", last, re.I):  # "Đúng mã phiếu, nhưng số tiền là..." vẫn là sai
            missing = _look_contradicts_claim(claim, seen_text)
            if not missing:
                return ""
            return (f"{seen_text[:320]}\nThiếu hoặc khác mã đã nêu ({', '.join(missing[:4])}). "
                    "Không khớp với điều bạn ghi. Mở nhầm mục hoặc chọn sai hộp chọn thì sửa lại trước khi xác nhận.")
        return (seen_text or last)[:400] + ("\nKhông khớp với điều bạn ghi. Mở nhầm mục thì tìm lại đúng dòng cần mở, đừng dùng lại y cũ.")

    async def _reason(self) -> Outcome:
        if self._left() < REASON_TIME:
            return Outcome("Không đủ giờ gọi tinh. Tự tính bằng run rồi thao tác ngay.", ok=False)
        try:
            return await self._reason_once()
        except Exception as exc:
            self.sent, self.tries = True, 3  # mở đường gửi bằng run
            return Outcome(f"Bước tính dừng vì lỗi trong harness ({type(exc).__name__}: {str(exc)[:200]}). Tự tính bằng run rồi thao tác.", ok=False)

    async def _reason_once(self) -> Outcome:
        self.reasoned = True
        self.gui_acted_after_tinh = False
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
        data, verdict = "\n\n".join(parts), None
        if self._left() >= 130 and not self._is_exhausted(self.model):
            reserve = min(80, max(35, int(self._left() * 0.35)))
            verdict = await self._ask(self.model, self.level, data, reserve, look)
        if (verdict is None or verdict.failed and not verdict.filtered) and _short(self.model) != "v-swift" and self._has_model("v-swift") and self._left() > 110 and not self._is_exhausted("v-swift"):
            if verdict is not None:
                self.last.verify_blocks = 0
            verdict = await self._ask("v-swift", "on", data, 45 if self._left() >= 180 else 25, look)
        if (verdict is None or verdict.failed and not verdict.filtered) and self._left() > 45:
            if verdict is not None:
                self.last.verify_blocks = 0
            verdict = await self._ask("v-flash", "on" if self._left() > 110 else "off", data, 25, look)
        if verdict is None:
            return Outcome("Không đủ giờ gọi tinh. Tự tính bằng run rồi thao tác ngay.", ok=False)
        self.sent = self.sent or verdict.sent
        if verdict.ok:
            self.draft = ""  # lần gọi sau có dữ kiện khác, không sửa tiếp chương trình này
        else:
            ran = (f"\nChương trình đã chạy được nhưng chưa chốt, chưa ghi gì. Nó in ra:\n{_clip(self.last.shown, 9_000, 'chỉ để đối chiếu')}"
                   if verdict.failed and not verdict.filtered and self.last.ok and not self.last.fixing else "")
            return Outcome(verdict.text.replace("gọi lại quyet", "gọi lại tinh") + ran, ok=False)
        # Kết luận nằm ở tệp riêng. Phần chương trình in ra chỉ để đối chiếu dữ kiện, và lặp lại chính các tệp vừa sinh.
        found = await self.box.run(f"cat {conclusion}", 5, 16_000)
        shown = verdict.shown.split("\n\nTệp đã sinh:", 1)[0]
        text = f"KẾT LUẬN\n{found.output}\n\nCHƯƠNG TRÌNH IN RA\n{_clip(shown, 5_000, 'chỉ để đối chiếu')}" if found.ok and found.output.strip() else _clip(shown, 9_000, "chỉ để đối chiếu")
        wrote = [f[len(decide_mod.STAGE):] for f in self.last.saved if not f.endswith(CONCLUSION)]
        if verdict.sent:
            text += "\n\nPhần gửi trên trang web:\n" + _clip(verdict.text, 4_000, "xem lại trên trang web")
        return Outcome(f"Đồng nghiệp đã tính xong. {'Đã ghi tệp ' + ', '.join(wrote[:20]) if wrote else 'Chưa ghi tệp kết quả nào'}. Thao tác trên màn hình thì chưa làm, bạn làm theo đúng "
                       "kết luận này. Dữ kiện nào ở dưới sai với màn hình thì mở lại đúng chỗ đó cho hiện rõ rồi gọi lại tinh.\n" + text)

    async def _verify_direct(self) -> str | None:
        try:
            rules_chunks: list[str] = []
            for p in self.texts[:8]:
                res = await self.box.run(f"head -c 14000 {shlex.quote(p)}", 5, 16_000)
                if res.ok and res.output.strip():
                    rules_chunks.append(f"=== {p} ===\n{res.output}")
            rules_data = _clip("\n\n".join(rules_chunks), 28_000, "xem thêm trong tệp tài liệu")
            info = await verify_mod._inspect_staged(
                self.box, stage="/app/output", plan="", ops="",
                code=self.direct_code, instruction=self.instruction, data=rules_data,
            )
            if info is None:
                return None
            hard = [str(x) for x in (info.get("hard_issues") or []) if str(x).strip()]
            if hard:
                lines = "\n".join(f"- {h}" for h in hard[:10])
                return f"Kiểm tra cơ học trước khi kết thúc phát hiện lỗi:\n{lines}\nHãy sửa các lỗi này rồi gọi finish lại."
            if self.verify_llm == "off":
                return None
            defects = await verify_mod._llm_verify(
                self.gateway, self.trace, instruction=self.instruction, data=rules_data,
                code=self.direct_code, shown="", snapshot_text=str(info.get("snapshot_text") or ""),
                matched=[], deadline=self.deadline,
            )
            if not defects:
                return None
            formatted = "\n".join(
                f"- [{d.get('dieu_khoan', '')}] {d.get('doi_tuong', '')}: {d.get('bang_chung', '')} -> Sửa: {d.get('sua', '')}"
                for d in defects[:8]
            )
            return (
                "Chưa kết thúc được (phản biện độc lập phát hiện lỗi nghiệp vụ chắc chắn):\n"
                f"{formatted}\n"
                "Hãy đối chiếu lại quy định/dữ liệu gốc, sửa code và ghi lại /app/output rồi gọi finish."
            )
        except Exception:
            return None

    async def _ask(self, model: str, level: str, data: str, reserve: int = 25, look: bool = True, *,
                   first_required: bool = False) -> Verdict:
        draft_block = ""
        if self.draft:
            draft_block = (
                "\n\n### Phiên trước\n"
                + ("Kết quả này đã được chốt và ghi. Giữ nguyên cách tính, chỉ làm nốt việc còn lại hoặc sửa chỗ có bằng chứng là sai." if self.kept
                   else "Phiên trước dừng trước khi chốt. Cách làm đúng thì sửa chỗ lỗi rồi chạy lại, không viết lại từ đầu.")
                + "\n" + self.draft
            )
        if _short(model) == "v-swift":
            base_limit = max(20_000, 75_000 - len(draft_block) - 120)
            if len(data) > base_limit:
                data = _clip(data, base_limit, "xem thêm bằng xem nếu cần")
            data = data + draft_block
            if len(data) > 75_000:
                data = _clip(data, 75_000 - 120, "xem thêm bằng xem nếu cần")
        else:
            data = data + draft_block
        async def read(paths: list[str], pages: str, until: float) -> str:
            all_known = bool(paths) and all(p in self.known for p in paths)
            return (await self._read({"paths": paths, "pages": pages}, until, again=all_known)).text
        decide_kw: dict[str, Any] = {"first_required": first_required, "verify_llm": self.verify_llm}
        if _supports_kwarg(decide, "unread_gaps"):
            decide_kw["unread_gaps"] = lambda: dict(self.gaps)
        verdict = await decide(self.box, self.web, self.gateway.sibling(model), self.trace, self.instruction, data,
                               self.deadline - reserve, level, self.last, self.deadline, read if look else None, self.blocks,
                               **decide_kw)
        if verdict.filtered:
            self.draft = ""
        elif verdict.draft:
            self.draft, self.kept = verdict.draft, verdict.ok or verdict.sent
        return verdict
