"""打包产物的格式约束。

zip 的权限位藏在 external_attr 里，但解压工具是否采信它取决于
「归档自称由哪个系统创建」（create_system）。Windows 上
ZipInfo.from_file 会把它置 0（FAT），Linux 的 unzip 于是忽略
external_attr、改用 umask 推导，run.sh 解压后就成了 644，
用户 ./run.sh 直接 Permission denied。这类问题在本机解压验证不出来
（MSYS 用 NTFS 启发式伪造权限），只能靠断言字段锁住。
"""
from __future__ import annotations

import importlib.util
import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_packager():
    spec = importlib.util.spec_from_file_location(
        "_packager_under_test", ROOT / "tools" / "package.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ZipPermissionTest(unittest.TestCase):
    """zip 必须声明为 Unix 归档，否则可执行位会丢。"""

    def setUp(self):
        self.pkg = _load_packager()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _build_zip(self) -> zipfile.ZipFile:
        target = Path(self.tmp.name) / "out.zip"
        self.pkg.build_zip(self.pkg.INCLUDE, target)
        return zipfile.ZipFile(target)

    def test_all_entries_declared_as_unix(self):
        with self._build_zip() as zf:
            bad = [i.filename for i in zf.infolist() if i.create_system != 3]
        self.assertEqual(bad, [], "create_system 非 3 时 unzip 会忽略权限位")

    def test_executable_bits_preserved(self):
        with self._build_zip() as zf:
            modes = {i.filename: (i.external_attr >> 16) & 0o777
                     for i in zf.infolist()}
        for rel in self.pkg.EXECUTABLES:
            key = f"{self.pkg.NAME}/{rel}"
            self.assertEqual(modes[key], 0o755, f"{rel} 应为 755")
        # 普通文件不能被误标成可执行
        self.assertEqual(modes[f"{self.pkg.NAME}/README.md"], 0o644)

    def test_utf8_flag_for_chinese_name(self):
        with self._build_zip() as zf:
            entry = next(i for i in zf.infolist() if "清单" in i.filename)
        self.assertTrue(entry.flag_bits & 0x800, "中文名必须带 UTF-8 标志位")


class LineEndingTest(unittest.TestCase):
    """打包进 tar/zip 的 shell 脚本必须是 LF。

    run.sh 一旦带 CRLF，shebang 变成 `#!/usr/bin/env bash\r`，
    Linux 上直接报 `/usr/bin/env: "bash\r": 权限不够`，工具根本起不来。
    这是真实发生过的回归：Windows 上用 write_text() 改文件会自动转 CRLF。
    """

    def test_shell_script_keeps_lf(self):
        pkg = _load_packager()
        shells = [rel for rel in pkg.INCLUDE if rel.endswith(".sh")]
        self.assertTrue(shells, "包里应有 shell 脚本")
        for rel in shells:
            data = (ROOT / rel).read_bytes()
            self.assertNotIn(b"\r\n", data, f"{rel} 含 CRLF")
            first = data.split(b"\n", 1)[0]
            self.assertTrue(first.startswith(b"#!"), f"{rel} 缺 shebang")
            self.assertFalse(first.endswith(b"\r"), f"{rel} shebang 带 \\r")

    def test_archive_carries_lf(self):
        """走一遍真实打包，确认归档里的字节也没被转义。"""
        import tarfile
        import zipfile
        pkg = _load_packager()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tpath = Path(tmp.name) / "a.tar.gz"
        zpath = Path(tmp.name) / "a.zip"
        pkg.build_tar(pkg.INCLUDE, tpath)
        pkg.build_zip(pkg.INCLUDE, zpath)
        with tarfile.open(tpath) as tf:
            data = tf.extractfile(f"{pkg.NAME}/run.sh").read()
        self.assertNotIn(b"\r\n", data)
        with zipfile.ZipFile(zpath) as zf:
            self.assertNotIn(b"\r\n", zf.read(f"{pkg.NAME}/run.sh"))


class ArchiveParityTest(unittest.TestCase):
    """两个包的内容必须完全一致，否则用户拿哪个都不放心。"""

    def test_zip_and_tar_carry_same_bytes(self):
        pkg = _load_packager()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        zpath = Path(tmp.name) / "a.zip"
        tpath = Path(tmp.name) / "a.tar.gz"
        pkg.build_zip(pkg.INCLUDE, zpath)
        pkg.build_tar(pkg.INCLUDE, tpath)

        with zipfile.ZipFile(zpath) as zf:
            zmap = {i.filename: zf.read(i.filename) for i in zf.infolist()}
        with tarfile.open(tpath) as tf:
            tmap = {m.name: tf.extractfile(m).read() for m in tf.getmembers()}

        self.assertEqual(set(zmap), set(tmap))
        for name in tmap:
            self.assertEqual(zmap[name], tmap[name], f"{name} 内容不一致")


if __name__ == "__main__":
    unittest.main()
