"""Chạy lệnh và lấy tệp trong container của đề, chỉ qua API môi trường của Harbor."""
from __future__ import annotations

import base64
import os
import posixpath
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OUT_DIR = "/tmp/.t2"
MAX_COMMAND_BYTES = 100_000  # Linux giới hạn 128 KB cho mỗi tham số dòng lệnh
_WIN_EXEC_LIMIT = 16_000  # Windows CreateProcess giới hạn 32.767 ký tự toàn dòng lệnh
_WIN_CHUNK = 12_000  # ký tự base64 mỗi lần ghi tệp trên Windows, chừa chỗ cho phần bọc lệnh
MAX_INLINE, MIN_INLINE = 16_000, 4_000  # byte kết quả đưa thẳng cho model, chia đều cho các lệnh gọi cùng lúc

# Kết quả ghi ra tệp trước, nên tiến trình nền do lệnh để lại không giữ exec chờ mãi.
_WRAPPER = """mkdir -p {dir}; cd /app 2>/dev/null
export PYTHONPATH="{dir}/lib${{PYTHONPATH:+:$PYTHONPATH}}"
setsid -w timeout -k 5 {timeout} bash -c {command} > {out} 2>&1 < /dev/null; rc=$?
size=$(stat -c %s {out}); echo "$rc $size"
if [ "$size" -le {limit} ]; then cat {out}; else
seen={dir}/.$(cksum < {out} | tr ' ' _); at=$({onward} && cat $seen 2>/dev/null || echo 0); [ "$at" -ge "$size" ] && at=0
if [ "$at" = 0 ]; then echo {head} > $seen; head -c {head} {out}; printf '\\n\\n[... bỏ bớt phần giữa, \
toàn bộ %s byte nằm ở {out}, in lại tệp này thì được đoạn kế tiếp ...]\\n\\n' "$size"; tail -c {tail} {out}
else echo $((at + {limit})) > $seen; printf '[Đoạn kế tiếp, từ byte %s trên %s]\\n' "$at" "$size"; tail -c +$((at + 1)) {out} | head -c {limit}; fi; fi"""


# Chạy trong setup(), nằm ngoài 600 giây của lượt. Không cài pandas: nó tự đổi kiểu dữ liệu khi đọc và làm mất
# định dạng khi ghi lại Excel.
_INSTALL = ("python3 -m pip install -q --disable-pip-version-check --root-user-action=ignore --timeout 10 --retries 1 "
            "openpyxl requests beautifulsoup4 pypdf $(command -v convert > /dev/null || echo pillow)")  # xử lý ảnh cần một trong hai
_INSTALL_STOP = ("temporary failure in name resolution", "nameresolutionerror", "newconnectionerror",
                 "failed to establish a new connection", "proxyerror", "could not find a version",
                 "connecttimeouterror", "readtimeouterror", "network is unreachable", "getaddrinfo failed")
_VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor_lib"
_DESCRIBE = r"""echo "Tệp trong /app (số byte, đường dẫn):"
find -L /app \( -name .git -o -name node_modules \) -prune -o -type f -printf '%s %p\n' 2>/dev/null | sort -k2 > @OUT/files
head -n 60 @OUT/files; n=$(wc -l < @OUT/files); [ "$n" -gt 60 ] && echo "... và $((n - 60)) tệp nữa"
e=$(find -L /app -type d -empty 2>/dev/null | head -n 10 | tr '\n' ' '); [ -n "$e" ] && echo "Thư mục rỗng: $e"
printf 'Lệnh có sẵn:'; for t in python3 pdftotext pdftoppm libreoffice convert tesseract jq curl unzip iconv sqlite3 \
node xdotool; do command -v $t > /dev/null && printf ' %s' $t; done; echo"""
_DESCRIBE_PIP = r"""printf 'Gói Python ngoài thư viện chuẩn: '
python3 -m pip list --format=freeze --disable-pip-version-check 2>/dev/null | cut -d= -f1 | tr '\n' ' '; echo"""


@dataclass
class Result:
    code: int
    output: str
    saved: str | None = None  # tệp trong container giữ toàn bộ kết quả

    @property
    def ok(self) -> bool:
        return self.code == 0


class Box:
    def __init__(self, environment: Any) -> None:
        self.env = environment
        self.count = 0
        self._dirs: set[str] = set()

    async def run(self, command: str, timeout: int, inline: int = MAX_INLINE) -> Result:
        return await self._run(command, timeout, inline, stage=True)

    async def _run(self, command: str, timeout: int, inline: int = MAX_INLINE, *, stage: bool = False) -> Result:
        if len(command.encode("utf-8", "replace")) > MAX_COMMAND_BYTES:
            return Result(126, f"Lệnh dài quá {MAX_COMMAND_BYTES} byte. Chia nhỏ rồi ghi dần ra tệp.")
        self.count += 1
        run_id = self.count
        out = f"{OUT_DIR}/{run_id}.txt"
        # Phải xét lệnh gốc, vì lệnh chạy tệp tạm không còn chứa đường dẫn kết quả được đọc lại.
        onward = "true" if re.search(rf"{re.escape(OUT_DIR)}/\w+\.txt", command) else "false"

        def wrap(body: str) -> str:
            return _WRAPPER.format(dir=OUT_DIR, timeout=timeout, command=shlex.quote(body), out=out,
                                   limit=inline, head=inline * 3 // 4, tail=inline // 4, onward=onward)

        script = wrap(command)
        try:
            if stage and os.name == "nt" and len(script) > _WIN_EXEC_LIMIT:
                done = None
            else:
                try:
                    done = await self.env.exec(script, timeout_sec=timeout + 20)
                except OSError as exc:
                    if not stage or getattr(exc, "winerror", None) != 206:
                        raise
                    done = None
            if done is None:
                cmd_path = f"{OUT_DIR}/cmd_{run_id}.sh"
                staged = await self.write(cmd_path, command, _staging=True)
                if not staged.ok:
                    return staged
                done = await self.env.exec(wrap(f"bash {shlex.quote(cmd_path)}"), timeout_sec=timeout + 20)
        except Exception as exc:  # Harbor ném RuntimeError khi exec quá giờ hoặc Docker lỗi
            return Result(125, f"Không chạy được lệnh: {type(exc).__name__}: {str(exc)[:300]}")
        meta, _, output = (done.stdout or "").partition("\n")
        try:
            code = int(meta.split()[0])
        except (IndexError, ValueError):
            return Result(125, f"Container trả kết quả lạ: {(done.stdout or done.stderr or '')[:500]}")
        if code in (124, 137):
            output += f"\n[Lệnh bị dừng sau {timeout} giây]"
        return Result(code, output, out)

    async def prepare(self) -> str:
        """Cài gói thường dùng rồi mô tả máy làm việc. Lỗi thì ghi vào mô tả, không làm hỏng lượt chạy."""
        vendor = await self._load_vendor()
        installed = vendor
        if not vendor:
            for _ in range(2):
                result = await self.run(_INSTALL, 50)
                installed = result.ok
                if installed or any(reason in result.output.casefold() for reason in _INSTALL_STOP):
                    break
        describe = _DESCRIBE.replace("@OUT", OUT_DIR)
        card = await self.run(describe if vendor else f"{describe}\n{_DESCRIBE_PIP}", 30)
        text = card.output.strip() if card.ok else "Không dò được máy làm việc."
        if vendor:
            return f"{text}\nGói Python từ thư viện cục bộ: openpyxl, requests, bs4, pypdf"
        return text if installed else f"{text}\nKhông cài được openpyxl, requests, beautifulsoup4 (có thể không có mạng)."

    async def _load_vendor(self) -> bool:
        upload = getattr(self.env, "upload_dir", None)
        if not callable(upload):
            return False
        configured = os.getenv("T2_VENDOR_DIR")
        path = Path(configured).expanduser() if configured else _VENDOR_DIR
        if not path.is_dir():
            path = _VENDOR_DIR
        if not path.is_dir():
            return False
        remote = f"{OUT_DIR}/lib"
        library, folder = shlex.quote(remote), shlex.quote(OUT_DIR)
        if not (await self.run(f"mkdir -p {library}", 5)).ok:
            return False
        try:
            await upload(path.resolve(), remote)
            imports = "import openpyxl, requests, bs4, pypdf, shutil\nif not shutil.which('convert'):\n    import PIL.Image"
            probe = await self.run(f"cd {folder} && PYTHONPATH={library} python3 -BS -c {shlex.quote(imports)}", 10)
            if probe.ok:
                return True
        except Exception:
            pass
        # Một thư viện tải dở có thể che các gói mà pip cài ở bước sau.
        await self.run(f"bad=$(mktemp -d {folder}/lib.hong.XXXXXX) && mv -- {library} \"$bad/\"", 5)
        return False

    async def write(self, path: str, content: str, *, _staging: bool = False) -> Result:
        raw = content.encode("utf-8", "replace")
        quoted, folder = shlex.quote(path), shlex.quote(posixpath.dirname(path) or ".")
        run = self._run if _staging else self.run  # lỗi CreateProcess khi ghi tệp tạm thì dừng, không staging lồng
        upload = getattr(self.env, "upload_file", None)
        if callable(upload):
            dir_key = posixpath.dirname(path) or "."
            mk_ok = dir_key in self._dirs
            if not mk_ok:
                mk = await run(f"mkdir -p {folder}", 10)
                mk_ok = mk.ok
                if mk_ok:
                    self._dirs.add(dir_key)
            if mk_ok:
                try:
                    with tempfile.TemporaryDirectory(prefix="t2_") as tmp:
                        local = Path(tmp) / "file"
                        local.write_bytes(raw)
                        await upload(local, path)
                    return Result(0, f"Đã ghi {len(raw)} byte vào {path}")
                except Exception:
                    pass
        data = base64.b64encode(raw).decode()
        chunk = _WIN_CHUNK if os.name == "nt" else 80_000
        for start in range(0, max(len(data), 1), chunk):
            into = ">>" if start else ">"
            done = await run(f"mkdir -p {folder} && base64 -d {into} {quoted} <<< '{data[start:start + chunk]}'", 30)
            if not done.ok:
                return done
        return Result(0, f"Đã ghi {len(raw)} byte vào {path}")

    async def fetch(self, path: str, max_bytes: int) -> bytes:
        """Tải một tệp về bộ nhớ. Ném ValueError kèm lý do mà model đọc được."""
        quoted = shlex.quote(path)
        info = await self.run(f"test -f {quoted} && stat -Lc %s {quoted}", 20)
        if not info.ok:
            raise ValueError(f"Không thấy tệp {path}")
        if int(info.output.strip()) > max_bytes:
            raise ValueError(f"Tệp {path} nặng {info.output.strip()} byte, quá mức {max_bytes} byte")
        with tempfile.TemporaryDirectory(prefix="t2_") as folder:
            local = Path(folder) / "file"
            await self.env.download_file(path, local)
            return local.read_bytes()
