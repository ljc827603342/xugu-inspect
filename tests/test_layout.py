"""安装路径与物理文件布局检查的单元测试。"""
import tempfile
import shutil
import unittest
from pathlib import Path

from xginspect import layout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class ParsePsTest(unittest.TestCase):
    def test_server_layout_returns_install_root(self):
        text = ("root 1 0 09:00 ? 00:00:01 "
                "/ssd02/ljc/XuguDB/Server/BIN/xugu_linux_x86_64_20260521 "
                "-c /ssd02/ljc/XuguDB/Server/SETUP/xugu.ini\n")
        self.assertEqual(layout.parse_ps(text), "/ssd02/ljc/XuguDB")

    def test_config_path_hint(self):
        text = "xugu 4321 1 0 10:00 ? 00:00:02 xugudb -c /data/xugu/SETUP/xugu.ini\n"
        self.assertEqual(layout.parse_ps(text), "/data/xugu")

    def test_flat_layout_keeps_path(self):
        text = "root 1 0 09:00 ? 00:00:01 /opt/XuguDB/BIN/xugu_linux64 -c /opt/XuguDB/SETUP/xugu.ini\n"
        self.assertEqual(layout.parse_ps(text), "/opt/XuguDB")

    def test_ignores_grep_itself(self):
        text = "root 999 1 0 10:00 pts/0 00:00:00 grep --color=auto xugu\n"
        self.assertIsNone(layout.parse_ps(text))

    def test_no_xugu_process(self):
        self.assertIsNone(layout.parse_ps("root 1 0 09:00 ? 00:00:01 /usr/sbin/sshd\n"))


class InspectTest(unittest.TestCase):
    """按现场结构：XuguDB/{Client,Server/{SETUP,XGLOG,XHOME}}。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.install = self.root / "XuguDB"
        self.server = self.install / "Server"
        (self.server / "XGLOG").mkdir(parents=True)
        (self.install / "Client").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_server_subdir_is_detected(self):
        result = layout.inspect(str(self.install))
        self.assertTrue(result.exists)
        self.assertEqual(result.server_dir, self.server)
        self.assertTrue(result.uses_server_subdir)

    def test_accepting_server_dir_directly(self):
        result = layout.inspect(str(self.server))
        self.assertEqual(result.server_dir, self.server)
        self.assertFalse(result.uses_server_subdir)

    def test_missing_install_dir(self):
        result = layout.inspect(str(self.root / "nope"))
        self.assertFalse(result.exists)
        self.assertFalse(result.has_config)
        self.assertIn("目录不存在", result.describe())

    def test_relative_paths_are_unchanged(self):
        _write(self.server / "SETUP" / "mount.ini",
               "[MOUNT]\nDATA=./XHOME/DATA\nXGLOG=./XGLOG\n")
        result = layout.inspect(str(self.install))
        self.assertTrue(result.has_config)
        self.assertFalse(result.is_changed)
        self.assertEqual(result.describe(), "物理文件路径未变更")

    def test_absolute_paths_outside_install_are_changed(self):
        outside = self.root / "data1"
        outside.mkdir()
        _write(self.server / "SETUP" / "mount.ini", f"[MOUNT]\nDATA={outside}/DATA\n")
        result = layout.inspect(str(self.install))
        self.assertTrue(result.is_changed)
        self.assertTrue(any(str(outside) in path for path in result.changed))
        self.assertIn("已变更", result.describe())

    def test_paths_inside_install_are_unchanged(self):
        _write(self.server / "SETUP" / "datafile.ini",
               f"[SYSTEM]\nDATAFILE={self.server}/XHOME/DATA/DATA1.DBF\n")
        result = layout.inspect(str(self.install))
        self.assertFalse(result.is_changed)
        self.assertEqual(len(result.paths), 1)

    def test_device_paths_are_ignored(self):
        _write(self.server / "SETUP" / "mount.ini", "[MOUNT]\nDEVICE=/dev/sdb1\nDATA=./XHOME/DATA\n")
        result = layout.inspect(str(self.install))
        self.assertFalse(result.is_changed)

    def test_datafile_backup_is_used(self):
        _write(self.server / "SETUP" / "mount.ini", "[MOUNT]\nDATA=./XHOME/DATA\n")
        _write(self.server / "SETUP" / "datafile.ini.bak", "[SYSTEM]\nDATAFILE=./XHOME/DATA/DATA1.DBF\n")
        result = layout.inspect(str(self.install))
        self.assertIn("datafile.ini.bak", result.config_files)
        self.assertFalse(result.is_changed)

    def test_backup_paths_do_not_mark_changed(self):
        outside = self.root / "data1"
        outside.mkdir()
        _write(self.server / "SETUP" / "datafile.ini.bak",
               f"[SYSTEM]\nDATAFILE={outside}/DATA1.DBF\n")
        result = layout.inspect(str(self.install))
        self.assertIn("datafile.ini.bak", result.config_files)
        self.assertEqual(result.changed, [])
        self.assertTrue(result.paths)

    def test_config_declared_log_dir(self):
        log_dir = self.root / "xugulog"
        log_dir.mkdir()
        _write(self.server / "SETUP" / "mount.ini", f"[MOUNT]\nXGLOG={log_dir}\n")
        result = layout.inspect(str(self.install))
        self.assertEqual(result.log_dir, log_dir)

    def test_flat_layout_without_server(self):
        flat = self.root / "XuguDB2"
        (flat / "XGLOG").mkdir(parents=True)
        _write(flat / "SETUP" / "mount.ini", "[MOUNT]\nDATA=./DATA\n")
        result = layout.inspect(str(flat))
        self.assertEqual(result.server_dir, flat)
        self.assertFalse(result.uses_server_subdir)


class ResolveLogDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.install = self.root / "XuguDB"
        self.server = self.install / "Server"
        (self.server / "XGLOG").mkdir(parents=True)
        _write(self.server / "SETUP" / "mount.ini", "[MOUNT]\nDATA=./XHOME/DATA\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_explicit_dir_wins(self):
        directory, source = layout.resolve_log_dir(
            str(self.server / "XGLOG"), layout.inspect(str(self.install)))
        self.assertEqual(source, "命令行指定")
        self.assertEqual(directory, self.server / "XGLOG")

    def test_explicit_missing_dir_is_reported(self):
        directory, source = layout.resolve_log_dir(str(self.root / "nope"), layout.Layout())
        self.assertIsNone(directory)
        self.assertEqual(source, "命令行指定")

    def test_default_when_unchanged(self):
        directory, source = layout.resolve_log_dir(None, layout.inspect(str(self.install)))
        self.assertEqual(source, "安装目录默认")
        self.assertEqual(directory, self.server / "XGLOG")

    def test_changed_layout_still_uses_install_xglog(self):
        """数据文件路径变更不影响日志目录：安装目录下的 XGLOG 依然有效。"""
        outside = self.root / "data1"
        outside.mkdir()
        _write(self.server / "SETUP" / "mount.ini", f"[MOUNT]\nDATA={outside}/DATA\n")
        result = layout.inspect(str(self.install))
        self.assertTrue(result.is_changed)
        directory, source = layout.resolve_log_dir(None, result)
        self.assertEqual(directory, self.server / "XGLOG")
        self.assertEqual(source, "安装目录默认")

    def test_changed_layout_finds_log_near_new_path(self):
        # 安装目录下没有 XGLOG（实例整体搬走）时，才去变更路径附近找
        shutil.rmtree(self.server / "XGLOG")
        outside = self.root / "data1"
        (outside / "XGLOG").mkdir(parents=True)
        _write(self.server / "SETUP" / "mount.ini", f"[MOUNT]\nDATA={outside}/DATA\n")
        directory, source = layout.resolve_log_dir(None, layout.inspect(str(self.install)))
        self.assertEqual(source, "变更路径查找")
        self.assertEqual(directory, outside / "XGLOG")


class MultiInstanceTest(unittest.TestCase):
    """节点上有多个实例时，要能列出全部候选而不是只取第一条。"""

    def test_parse_all_ps_returns_every_root(self):
        text = (
            "xugu  1001  1  0 10:00 ?  00:01:02 /PersonalDS/wxm/XuguDB11_arm/Server/BIN/xugu -service\n"
            "xugu  1002  1  0 10:05 ?  00:00:30 /PersonalDS/go/V12/Server/BIN/xugu -service\n"
        )
        roots = layout.parse_all_ps(text)
        self.assertEqual(roots, ["/PersonalDS/wxm/XuguDB11_arm", "/PersonalDS/go/V12"])
        # 单值接口仍然返回第一个
        self.assertEqual(layout.parse_ps(text), "/PersonalDS/wxm/XuguDB11_arm")

    def test_parse_all_ps_dedupes(self):
        line = "xugu 1 1 0 10:00 ? 00:00:01 /opt/XuguDB/Server/BIN/xugu -service\n"
        self.assertEqual(layout.parse_all_ps(line * 3), ["/opt/XuguDB"])


class PermissionSafetyTest(unittest.TestCase):
    """目录不可读时必须当作「不存在」，不能让巡检崩掉。"""

    def test_is_dir_swallows_permission_error(self):
        from unittest import mock
        with mock.patch.object(Path, "is_dir", side_effect=PermissionError("denied")):
            self.assertFalse(layout._is_dir(Path("/home/other/XuguDB")))

    def test_autodetect_skips_other_home(self):
        """自动发现只扫当前用户家目录，不再遍历 /home/*。"""
        home = str(Path.home())
        others = [str(c) for c in layout._autodetect_candidates()
                  if str(c).replace("\\", "/").startswith("/home/")
                  and not str(c).startswith(home)]
        self.assertEqual(others, [])


if __name__ == "__main__":
    unittest.main()
