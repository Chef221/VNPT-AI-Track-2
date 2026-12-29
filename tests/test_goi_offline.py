"""Kiểm tra gói mang theo và bước chuẩn bị máy đề, không chạy pip thật."""
import asyncio
import hashlib
import subprocess
import unittest
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename

from t2_harness import box

GOI = Path(box.__file__).with_name("goi")
CHINH = {"openpyxl", "requests", "beautifulsoup4", "pypdf", "pillow"}


class GoiTest(unittest.TestCase):
    def test_bang_sha256(self):
        readme = GOI / "README.md"
        rows = []
        table = [line.strip() for line in readme.read_text(encoding="utf-8").splitlines()
                 if line.strip().startswith("|")]
        for line in table[2:]:
            name, version, _, digest = map(str.strip, line.strip("|").split("|"))
            rows.append((canonicalize_name(name), version, digest.strip("`")))
        files = []
        for path in GOI.iterdir():
            if path != readme:
                name, version, _, _ = parse_wheel_filename(path.name)
                files.append((name, str(version), hashlib.sha256(path.read_bytes()).hexdigest()))
        self.assertCountEqual(files, rows)

    def test_du_phu_thuoc(self):
        env = dict(python_version="3.12", python_full_version="3.12.16", sys_platform="linux",
                   platform_system="Linux", platform_machine="x86_64", os_name="posix", extra="")
        versions, needed = {}, []
        for path in GOI.glob("*.whl"):
            with ZipFile(path) as wheel:
                metadata, = (p for p in wheel.namelist() if p.endswith(".dist-info/METADATA"))
                info = BytesParser().parsebytes(wheel.read(metadata))
            versions[canonicalize_name(info["Name"])] = info["Version"]
            self.assertIn(env["python_full_version"], SpecifierSet(info.get("Requires-Python", "")), path.name)
            for req in map(Requirement, info.get_all("Requires-Dist", [])):
                if not req.marker or req.marker.evaluate(env):
                    needed.append(req)
        self.assertFalse(CHINH - versions.keys())
        for req in needed:
            name = canonicalize_name(req.name)
            self.assertIn(name, versions, str(req))
            self.assertIn(versions[name], req.specifier, str(req))


class ChuanBiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = mock.AsyncMock()
        self.env.exec.return_value = SimpleNamespace(stdout="0 7\npython3")
        self.machine = box.Box(self.env)

    def test_lenh_cai(self):
        for convert in (True, False):
            # PATH rỗng, hàm python3 chỉ in các đối số kể cả khi mã cũ gọi pip.
            script = 'python3() { printf "%s\\n" "$@"; }\n'
            if convert:
                script += "convert() { :; }\n"
            args = subprocess.check_output(["/bin/bash", "-c", script + box._INSTALL],
                                           env={"PATH": ""}, text=True).splitlines()
            self.assertIn("--disable-pip-version-check", args)
            self.assertIn("--no-index", args)
            self.assertIn("--find-links", args)
            self.assertNotIn("://", " ".join(args))
            self.assertEqual(CHINH.intersection(args), CHINH if not convert else CHINH - {"pillow"})

    async def test_chep_truoc_khi_cai_va_thu_lai(self):
        self.env.exec.side_effect = lambda script, **kw: SimpleNamespace(
            stdout="1 0\n" if "pip install" in script else "0 7\npython3")
        with mock.patch.object(box, "OUT_DIR", "/tmp/thu"), \
                mock.patch.object(asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
            card = await self.machine.prepare()
        self.assertEqual(self.env.upload_dir.await_count, 2)
        slack = 20  # Box.run chờ thêm mỗi lệnh, chỉ dùng tới khi chính Docker treo
        seconds = sum(c.kwargs["timeout_sec"] - slack for c in self.env.exec.await_args_list)
        self.assertLess(seconds + sum(c.kwargs["timeout"] for c in wait.call_args_list), 150)
        source, target = self.env.upload_dir.await_args.args
        self.assertEqual(Path(source), GOI)
        self.assertEqual(Path(target).parent, Path("/tmp/thu"))
        calls = self.env.mock_calls
        upload = next(i for i, c in enumerate(calls) if c[0] == "upload_dir")
        self.assertTrue(any(f"mkdir -p {target}" in c.args[0] for c in calls[:upload]))
        installs = [(i, c.args[0]) for i, c in enumerate(calls) if c[0] == "exec" and "pip install" in c.args[0]]
        self.assertEqual(len(installs), 2)
        for i, command in installs:
            self.assertLess(upload, i)
            self.assertIn(f"--find-links {target}", command)
        self.assertIn("Không cài được", card)
        self.assertNotIn("mạng", card)

    async def test_chep_loi_hoac_treo(self):
        async def stuck(*args):
            await asyncio.Event().wait()

        wait_for = asyncio.wait_for
        for problem in (RuntimeError(), stuck):
            self.env.reset_mock()
            self.env.upload_dir.side_effect = problem
            with mock.patch.object(asyncio, "wait_for", lambda task, timeout: wait_for(task, min(timeout, 0.01))):
                card = await wait_for(self.machine.prepare(), 1)
            self.assertEqual(self.env.upload_dir.await_count, 2)
            self.assertIn("python3", card)
            self.assertIn("Không cài được", card)
            self.assertNotIn("mạng", card)
            self.assertFalse(any("pip install" in call.args[0] for call in self.env.exec.await_args_list))

    async def test_chep_hong_mot_lan_roi_duoc(self):
        self.env.upload_dir.side_effect = [RuntimeError(), None]
        self.assertNotIn("Không cài được", await self.machine.prepare())
