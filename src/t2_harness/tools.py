"""Công cụ giao cho model, thêm man_hinh khi dò được màn hình."""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .box import MAX_INLINE, Box
from .guard import forbidden_tool, has_placeholder

if TYPE_CHECKING:
    from .desk import Desk
    from .screen import Screen

DEFAULT_TIMEOUT, MAX_TIMEOUT = 60, 180
MAX_IMAGE_BYTES = 6_000_000


def make_tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties) if required is None else required, "additionalProperties": False}}}


def unpack_arrays(tools: list[dict[str, Any]], name: str, args: dict[str, Any]) -> None:
    """Cả hai model đôi khi gói danh sách trong một chuỗi JSON, hoặc truyền chuỗi đơn cho mảng chuỗi."""
    properties = next((t["function"]["parameters"]["properties"] for t in tools if t["function"]["name"] == name), {})
    for key, spec in properties.items():
        if spec.get("type") != "array" or not isinstance(args.get(key), str):
            continue
        raw = args[key]
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, list):
            args[key] = value
        elif isinstance(spec.get("items"), dict) and spec["items"].get("type") == "string" and raw.strip():
            args[key] = [raw]


TOOLS = [
    make_tool("run", "Chạy lệnh bash trong máy làm việc, bắt đầu từ thư mục /app. Mỗi lần gọi là một shell mới: cd và "
          "biến không giữ lại, tệp thì giữ. Trả mã thoát cùng stdout và stderr. Viết script Python qua heredoc được.",
          {"command": {"type": "string", "description": "Lệnh hoặc script bash"},
           "timeout": {"type": "integer", "description": f"Số giây tối đa, mặc định {DEFAULT_TIMEOUT}, "
                                                         f"nhiều nhất {MAX_TIMEOUT}"}}, ["command"]),
    make_tool("write_file", "Ghi nguyên văn nội dung ra tệp, tự tạo thư mục. Dùng cho script Python dài hoặc tệp kết quả, "
          "khỏi phải lo dấu nháy. Ghi xong thì chạy luôn lệnh trong then_run và trả kết quả của lệnh đó.",
          {"path": {"type": "string", "description": "Đường dẫn tuyệt đối"},
           "content": {"type": "string", "description": "Toàn bộ nội dung tệp"},
           "then_run": {"type": "string", "description": "Lệnh bash chạy ngay sau khi ghi, ví dụ python3 /tmp/a.py. "
                                                         "Chỉ để chuỗi rỗng khi tệp không phải script"}},
          ["path", "content", "then_run"]),
    make_tool("view_image", "Mở một tệp ảnh PNG, JPEG, GIF hoặc WebP để nhìn trực tiếp nội dung.",
          {"path": {"type": "string", "description": "Đường dẫn tuyệt đối của tệp ảnh"}}, ["path"]),
    make_tool("finish", "Kết thúc khi mọi yêu cầu của đề đã xong và đã kiểm lại.",
          {"summary": {"type": "string", "description": "Đã làm gì, kết quả nằm ở đâu"}}, ["summary"]),
]


SCREEN_ACTIONS = ["bam", "bam_dup", "go", "go_tiep", "phim", "cuon_xuong", "cuon_len", "cuon_phai", "cuon_trai", "cuon_toi", "doc_het", "keo", "phong_to", "chup", "cho", "kiem"]
NO_POINT = ("phim", "chup", "cho", "kiem")  # các bước không dùng tọa độ
_COORD = {"type": "integer", "minimum": 0, "maximum": 1000}
SCREEN_TOOLS = [*(t for t in TOOLS if t["function"]["name"] != "view_image"), make_tool(
    "man_hinh", "Chạy một chuỗi bước trên màn hình, trả tối đa 8 ảnh, ảnh cuối luôn có. Tọa độ x,y từ 0..1000 theo ảnh toàn màn hình, gốc trên trái. "
    "Mục không dùng thì điền 0 và chuỗi rỗng.\n"
    "bam, bam_dup: bấm đơn, bấm đúp.\n"
    "go: bấm vào ô tại x,y, xóa nội dung cũ rồi nhập chu.\n"
    "go_tiep: nhập chu ngay tại con trỏ đang đứng, không bấm, không xóa, x,y không có tác dụng. Dùng cho ô bảng tính vừa bấm hay vừa nhảy tới, trang văn bản, hộp thoại. "
    "Bảng tính nhận nhiều ô một lần khi chu có tab giữa các cột và xuống dòng giữa các hàng. "
    "Ngày trong bảng tính viết kiểu 2027-01-05, vì 05/01/2027 có thể bị hiểu là ngày 1 tháng 5.\n"
    "phim: nhấn phím ghi ở chu, ví dụ Return, ctrl+a, Page_Down, không bấm chuột.\n"
    "cuon_xuong, cuon_len, cuon_phai, cuon_trai: cuộn vùng tại x,y gần một khung, hoặc đúng số nấc ghi ở chu.\n"
    "cuon_toi: kéo thanh cuộn của vùng tại x,y tới chu là dau, cuoi, trai, phai hoặc phần trăm 0..100 (dùng để cuộn ngang hoặc tới nhanh đầu/cuối).\n"
    "doc_het: đọc trọn vùng cuộn tại x,y từ đầu tới cuối, giữ ảnh từng đoạn. Dùng cho tài liệu, bảng, danh sách dài hơn khung. Chưa hết thì gọi lại với chu là tiep.\n"
    "keo: kéo chuột từ x,y tới chu dạng x2,y2.\n"
    "phong_to: phóng to 2x vùng từ x,y tới chu dạng x2,y2 (theo 0..1000; nếu chu rỗng thì tự cắt vùng 360x360 quanh x,y), vẽ lưới tọa độ quy về 0..1000 toàn màn hình để đọc chữ nhỏ hoặc bấm chính xác.\n"
    "chup: giữ ảnh tại bước này.\n"
    "cho: chờ số giây ghi ở chu, tối đa 5, ngay sau bước vừa làm màn hình đổi thì tối đa 1. Bước nào cũng tự chờ màn hình đứng yên, chỉ dùng khi ảnh cho thấy đang tải.\n"
    "kiem: nhìn lại màn hình sau các bước trước nó, điều ghi ở chu không đúng thì các bước sau không chạy. Chu chỉ ghi mã mục và giá trị phải đang hiện, "
    "ví dụ: đang mở phiếu PC-12, ô Quyết định hiện Từ chối.",
    {"ghi_lai": {"type": "string", "description": "Viết trước khi chọn bước, chỉ chép từ các ảnh trong tin ngay trên: từng mục đề cần, kèm đủ mã, "
                                                  "tên, số, ngày, trạng thái, dấu hay chữ đè. Ảnh sẽ bị bỏ, sau này chỉ còn phần ghi này. "
                                                  "Thứ của ảnh đã bỏ thì không ghi lại. Không có gì mới thì để trống"},
     "buoc": {"type": "array", "minItems": 1, "items": {
        "type": "object", "additionalProperties": False, "required": ["loai", "x", "y", "chu"],
        "properties": {"loai": {"type": "string", "enum": SCREEN_ACTIONS},
                       "x": _COORD, "y": _COORD, "chu": {"type": "string"}}}}})]


@dataclass
class Outcome:
    text: str
    ok: bool = True
    images: list[str] = field(default_factory=list)  # data URL, chỉ gửi cho model, không ghi nhật ký
    labels: list[str] = field(default_factory=list)  # tên từng ảnh, đặt ngay trước ảnh
    finished: bool = False
    saved: str | None = None
    after: str | None = None  # câu nhắc đặt ngay sau ảnh cuối

    def content(self) -> str | list[dict[str, Any]]:
        if not self.images:
            return self.text
        parts = []
        for i, url in enumerate(self.images):
            label = self.labels[i] if self.labels else f"Ảnh {i + 1}" if i else ""
            parts.append({"type": "text", "text": "\n".join(filter(None, ("" if i else self.text, label)))})
            parts.append({"type": "image_url", "image_url": {"url": url}})
        if self.after:
            parts.append({"type": "text", "text": self.after})
        return parts


_NAV_KEYS = {
    "escape", "esc", "left", "right", "up", "down", "pageup", "pagedown", "page_up", "page_down",
    "prior", "next", "home", "end", "alt+left", "alt+right", "tab",
}
_NET_CMD = re.compile(r"\b(?:curl|wget|http|fetch|nc|ncat|requests|urllib|httpx|aiohttp|socket)\b", re.I)


def _has_real_gui_action(buoc: Any) -> bool:
    if isinstance(buoc, str):
        try:
            buoc = json.loads(buoc)
        except ValueError:
            return False
    if not isinstance(buoc, list):
        return False
    for b in buoc:
        if not isinstance(b, dict):
            continue
        loai = b.get("loai")
        if loai in ("bam", "bam_dup", "go", "go_tiep", "keo"):
            return True
        if loai == "phim":
            key = re.sub(r"\s+", "", str(b.get("chu") or "")).lower()
            if key and key not in _NAV_KEYS:
                return True
    return False


async def execute(box: Box, name: str, raw_arguments: str, remaining: float, inline: int = MAX_INLINE,
                  screen: Screen | None = None, desk: Desk | None = None) -> Outcome:
    try:
        args = json.loads(raw_arguments or "{}")
    except ValueError as exc:
        return Outcome(f"Tham số không phải JSON hợp lệ ({exc}). Lệnh chưa chạy, hãy gọi lại.", ok=False)
    if not isinstance(args, dict):
        return Outcome("Tham số phải là một object JSON. Lệnh chưa chạy.", ok=False)
    unpack_arrays(SCREEN_TOOLS if screen is not None else TOOLS, name, args)
    if reason := forbidden_tool(name, raw_arguments):
        return Outcome(reason, ok=False)
    if screen is not None and name in ("run", "write_file"):
        for key in {"run": ("command",), "write_file": ("content", "then_run", "path")}[name]:
            value = args.get(key)
            if isinstance(value, str) and (reason := screen.blocks(value)):
                return Outcome(reason, ok=False)
    if desk is not None:
        if reason := desk.check(name, raw_arguments):
            return Outcome(reason, ok=False)
        if outcome := await desk.execute(name, args):
            return outcome
    if screen is not None and name == "man_hinh":
        if desk is not None and str(args.get("ghi_lai") or "").strip():
            desk.notes.append(str(args["ghi_lai"]).strip())
        outcome = await screen.act(args, remaining)
        if desk is not None and outcome.ok and screen.idle == 0 and _has_real_gui_action(args.get("buoc")):
            desk.gui_acted = True
            if desk.reasoned:
                desk.gui_acted_after_tinh = True
        return outcome
    if name == "run":
        return await _run(box, args, remaining, inline, screen)
    if name == "write_file":
        return await _write_file(box, args, remaining, inline)
    if name == "view_image":
        return await _view_image(box, args)
    if name == "finish":
        return Outcome(str(args.get("summary") or ""), finished=True)
    return Outcome(f"Không có công cụ tên {name!r}.", ok=False)


async def _run(box: Box, args: dict[str, Any], remaining: float, inline: int, screen: Screen | None = None) -> Outcome:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return Outcome("Thiếu tham số command.", ok=False)
    try:
        timeout = int(args.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    cap = max(1, int(remaining) - 20) if remaining > 25 else max(1, int(remaining) - 2)
    result = await box.run(command, max(1, min(timeout, MAX_TIMEOUT, cap)), inline)
    text = f"exit={result.code}\n{result.output or '(không in gì)'}"
    if (screen and _NET_CMD.search(command) and (not result.ok or not result.output.strip())
            and (hosts := " ".join(dict.fromkeys(re.findall(r"https?://(?:[^/\s@]*@)?([\w.-]*\w)(?![\w.{$-])", command))))):  # curl -s hỏng thì im lặng
        lost = await box.run(f"for h in {hosts}; do getent ahosts $h >/dev/null 2>&1; [ $? = 2 ] && echo $h; done; true", 5)
        if lost.ok and lost.output.strip():
            text += (f"\nMáy chạy lệnh này không tới được {', '.join(lost.output.split())}. "
                     "Trang của phần mềm chỉ mở được trên màn hình, bằng man_hinh.")
    return Outcome(text, ok=result.ok, saved=result.saved)


async def _write_file(box: Box, args: dict[str, Any], remaining: float, inline: int) -> Outcome:
    path, content = args.get("path"), args.get("content")
    if not isinstance(path, str) or not path.startswith("/") or not isinstance(content, str):
        return Outcome("Cần path là đường dẫn tuyệt đối và content là chuỗi.", ok=False)
    if has_placeholder(content):
        return Outcome("Bị từ chối ghi tệp: nội dung chứa dấu rút gọn từ lịch sử ([... đã rút gọn/đã bỏ ...]). Hãy đọc lại tệp gốc rồi ghi đầy đủ.", ok=False)
    written = await box.write(path, content)
    if not written.ok:
        return Outcome(f"Không ghi được {path}: {written.output}", ok=False)
    if not args.get("then_run"):
        return Outcome(written.output)
    ran = await _run(box, {"command": args["then_run"]}, remaining, inline)
    return Outcome(f"{written.output}\n{ran.text}", ok=ran.ok, saved=ran.saved)


_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif"))


async def _view_image(box: Box, args: dict[str, Any]) -> Outcome:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return Outcome("Thiếu tham số path.", ok=False)
    try:
        data = await box.fetch(path, MAX_IMAGE_BYTES)
    except ValueError as exc:
        return Outcome(str(exc), ok=False)
    except Exception as exc:  # docker cp lỗi thì báo cho model, không làm hỏng cả lượt
        return Outcome(f"Không tải được ảnh: {type(exc).__name__}", ok=False)
    kind = next((name for magic, name in _MAGIC if data.startswith(magic)), None)
    if kind is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        kind = "webp"
    if kind is None:
        return Outcome(f"{path} không phải ảnh PNG, JPEG, GIF hay WebP.", ok=False)
    return Outcome(f"Ảnh {path}", images=[f"data:image/{kind};base64,{base64.b64encode(data).decode()}"])
