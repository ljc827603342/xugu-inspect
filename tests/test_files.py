"""日志检查与备份检查的单元测试。"""
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from xginspect import files
from xginspect.checks import STATUS_FAIL, STATUS_INFO, STATUS_OK, STATUS_SKIP, STATUS_WARN
from xginspect.layout import Layout
from xginspect.parser import TableData


def _rows(columns, rows):
    return TableData(columns=columns, rows=rows, parsed=True)


class LogCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.server = self.root / "XuguDB" / "Server"
        self.log_dir = self.server / "XGLOG"
        self.log_dir.mkdir(parents=True)
        self.env = files.Env(
            layout=Layout(install_dir=self.root / "XuguDB", server_dir=self.server, exists=True),
            log_dir=self.log_dir,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _tables(self, errors=None, err_dist=None, exclude=None, event=None, trace=None,
                slow_time="1000", slow=None):
        """按 LOG_STEPS 顺序组装 7 个子项。"""
        return [
            errors if errors is not None else _rows(["ERR_CODE"], []),
            err_dist if err_dist is not None else _rows(["ERR_CODE", "ERR_NO", "出现次数"], []),
            exclude if exclude is not None else _rows(["EXCLUDE_ERRNO"], []),
            event if event is not None else _rows(["EVENT_TYPE", "数量"], []),
            trace if trace is not None else _rows(["TRACE_STR"], []),
            _rows(["SLOW_SQL_TIME"], [[slow_time]]),
            slow if slow is not None else _rows(["慢SQL条数"], [["0"]]),
        ]

    def test_clean_is_ok(self):
        status, text, extra = files.evaluate_logs(self._tables(), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("未命中 19002", text)
        self.assertEqual(len(extra), 1)

    def test_19002_is_fail(self):
        errors = _rows(["LOG_TIME", "ERROR_STR"],
                       [["2026-10-20 10:00:00", "E19002 系统存取保护事故"]])
        status, text, _ = files.evaluate_logs(self._tables(errors=errors), self.env)
        self.assertEqual(status, STATUS_FAIL)
        self.assertIn("19002", text)

    def test_trace_file_is_fail(self):
        self._write(self.server / "exception.trc", "stack\n")
        status, text, extra = files.evaluate_logs(self._tables(), self.env)
        self.assertEqual(status, STATUS_FAIL)
        self.assertIn("核心转储", text)
        self.assertEqual(len(extra[0][1].rows), 1)

    def test_illegal_login_is_warn(self):
        trace = _rows(["TRACE_STR"], [["LOGIN Illegal login (IP=192.0.2.123 User=X DB=Y)."]])
        status, text, _ = files.evaluate_logs(self._tables(trace=trace), self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("非法登录", text)

    def test_slow_sql_below_threshold_is_ok(self):
        """慢SQL 有记录不等于有问题：未超阈值只陈述，不报警。"""
        slow = _rows(["慢SQL条数"], [["5"]])
        status, text, _ = files.evaluate_logs(self._tables(slow=slow), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("5", text)

    def test_slow_sql_above_threshold_is_advice(self):
        """超过 100 条归为「建议」——需要调优，不是故障。"""
        slow = _rows(["慢SQL条数"], [["150"]])
        status, text, _ = files.evaluate_logs(self._tables(slow=slow), self.env)
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("150", text)
        self.assertIn("调优", text)

    def test_slow_sql_sums_all_rows(self):
        """慢SQL 按节点/库/用户分组返回多行，总条数必须求和。

        原来用 `scalar()` 取第一行第一列——那是 nodeid，不是条数：报告会印成
        「共记录 1 条」而明细其实是 12 条，和表格对不上。
        """
        slow = _rows(["节点号", "库名", "用户", "慢SQL条数"],
                     [["1", "DB1", "SYSDBA", "2"],
                      ["2", "DB1", "SYSDBA", "3"],
                      ["3", "DB2", "APP", "4"]])
        status, text, _ = files.evaluate_logs(self._tables(slow=slow), self.env)
        # 合计 9 条未超过建议阈值（10），结论为正常，但条数仍要正确
        self.assertEqual(status, STATUS_OK)
        self.assertIn("9", text)

    def test_slow_sql_missing_column_does_not_crash(self):
        """列名对不上时不能编出一个条数，按「无记录」处理。"""
        slow = _rows(["节点号"], [["1"], ["2"]])
        status, text, _ = files.evaluate_logs(self._tables(slow=slow), self.env)
        self.assertNotIn("共记录", text)

    def test_expand_server_uses_install_path(self):
        text = files.expand_server("检查 <Server>/BACKUP", self.env)
        self.assertEqual(text, f"检查 {self.server}/BACKUP")
        self.assertNotIn("<Server>", text)

    def test_expand_server_falls_back_when_unknown(self):
        """识别不到安装路径时退回 `Server`，报告里不能留占位符。"""
        env = files.Env(layout=Layout())
        self.assertEqual(files.expand_server("检查 <Server>/BACKUP", env),
                         "检查 Server/BACKUP")

    def test_backup_description_expands_server(self):
        check = next(c for c in files.FILE_CHECKS if c.key == "backup")
        self.assertIn("<Server>", check.description)
        self.assertIn(str(self.server),
                      files.expand_server(check.description, self.env))

    def test_slow_sql_zero_is_ok(self):
        status, text, _ = files.evaluate_logs(self._tables(slow=_rows(["慢SQL条数"], [["0"]])), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("慢SQL日志无记录", text)

    def test_slow_sql_disabled(self):
        """slow_sql_time=0 表示未开启，不因慢SQL报任何问题。"""
        status, text, _ = files.evaluate_logs(
            self._tables(slow_time="0", slow=_rows(["慢SQL条数"], [["0"]])), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("未开启", text)

    def test_err_filter_advice(self):
        dist = _rows(["ERR_CODE", "ERR_NO", "出现次数"],
                     [["E13001", "12", "860"], ["E10021", "90", "3"]])
        status, text, _ = files.evaluate_logs(self._tables(err_dist=dist), self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("SET EXCLUDE_ERRNO TO 12", text)
        self.assertNotIn("err_no 90", text)

    def test_normal_event_is_not_warning(self):
        """正常的系统启动事件只做说明，不能升为警告。"""
        event = _rows(["EVENT_TYPE", "数量"], [["SYS_START", "1"]])
        status, text, _ = files.evaluate_logs(self._tables(event=event), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("系统启动", text)

    def test_critical_event_warns(self):
        event = _rows(["EVENT_TYPE", "数量"], [["MEDIA_ERR", "2"]])
        status, text, _ = files.evaluate_logs(self._tables(event=event), self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("介质错误", text)

    def test_exclude_errno_alone_is_not_warning(self):
        """配置了错误过滤属于背景信息，本身不构成问题。"""
        exclude = _rows(["EXCLUDE_ERRNO"], [["12"]])
        status, text, _ = files.evaluate_logs(self._tables(exclude=exclude), self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("EXCLUDE_ERRNO = 12", text)

    def test_event_with_unusual_columns_still_warns(self):
        """事件表列名不标准时，也要能从内容里认出严重事件。"""
        event = _rows(["TYPE", "CNT"], [["MEDIA_ERR", "5"]])
        status, text, _ = files.evaluate_logs(self._tables(event=event), self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("介质错误", text)

    def test_exclude_errno_is_reported(self):
        exclude = _rows(["EXCLUDE_ERRNO"], [["12"]])
        status, text, _ = files.evaluate_logs(self._tables(exclude=exclude), self.env)
        self.assertIn("EXCLUDE_ERRNO = 12", text)


class BackupTimeFilterTest(unittest.TestCase):
    """最近 N 天的过滤必须对本机和远程一视同仁。"""

    def test_parse_stamp(self):
        self.assertEqual(files._parse_stamp("2026-10-20 04:11").day, 20)
        self.assertIsNone(files._parse_stamp("garbage"))

    def test_remote_old_backup_is_filtered(self):
        from datetime import datetime, timedelta
        from unittest import mock
        from xginspect.layout import inspect

        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M")
        new = datetime.now().strftime("%Y-%m-%d %H:%M")
        root = Path(__file__).resolve().parent.parent / "fixtures" / "install"
        env = files.Env(layout=inspect(str(root)),
                        port="5138", node_hosts=["198.51.100.9"],
                        node_dirs={"198.51.100.9": "/opt/X"})
        with mock.patch.object(files.nodes, "is_local", return_value=False), \
             mock.patch.object(files.nodes, "ssh_ready", return_value=True), \
             mock.patch.object(files.nodes, "remote_server_dir",
                               return_value="/opt/X/Server"), \
             mock.patch.object(files.nodes, "remote_files",
                               return_value=[("old.exp", "1024", old),
                                             ("new.exp", "2048", new)]):
            _, _, table = files.evaluate_backup([], env)
        names = [row[1] for row in table.rows]
        self.assertTrue(any("new.exp" in n for n in names))
        self.assertFalse(any("old.exp" in n for n in names))


class UnreadableSyslogTest(unittest.TestCase):
    """日志文件读不了时必须说明，不能静默退到 journalctl 装成完整统计。

    现场踩过：/var/log/messages 是 root:root 640，巡检账号读不到，
    报告只写「日志来源：journalctl」并给出 3 条 failed——看不出只统计了 200 行。
    """

    def _scan(self, journal):
        import os
        import tempfile
        from unittest import mock
        from xginspect import host
        folder = tempfile.mkdtemp()
        target = os.path.join(folder, "messages")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("10月 30 00:00:00 node1 kernel: error\n")
        real_open = open

        def deny(path, *args, **kwargs):
            if str(path) == target:
                raise PermissionError(13, "Permission denied", target)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch("builtins.open", side_effect=deny), \
             mock.patch.object(host, "_run", return_value=journal):
            return host._syslog()

    def test_fallback_explains_why(self):
        item = self._scan("Jan 1 host kernel: failed x")
        self.assertIn("journalctl", item.value)
        self.assertIn("无法读取", item.value, "退到 journalctl 却没说明原因")
        self.assertIn("200 行", item.value)

    def test_no_journalctl_says_manual(self):
        item = self._scan("")
        self.assertTrue(item.manual)
        self.assertIn("无法读取", item.value)
        self.assertIn("权限", item.value)


class BackupConclusionTest(unittest.TestCase):
    """有节点存在有效备份时，只描述这些节点。"""

    def _env(self, hosts):
        from xginspect.layout import inspect
        root = Path(__file__).resolve().parent.parent / "fixtures" / "install"
        return files.Env(layout=inspect(str(root)), port="5138", node_hosts=hosts,
                         node_dirs={h: "/opt/X" for h in hosts})

    def test_partial_backup_mentions_only_hit_nodes(self):
        from datetime import datetime
        from unittest import mock
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        env = self._env(["198.51.100.2", "198.51.100.3"])

        def fake(host, directory, pattern="*", timeout=15):
            return [("bak.exp", "1024", now)] if host == "198.51.100.2" else []

        with mock.patch.object(files.nodes, "is_local", return_value=False), \
             mock.patch.object(files.nodes, "ssh_ready", return_value=True), \
             mock.patch.object(files.nodes, "remote_server_dir",
                               return_value="/opt/X/Server"), \
             mock.patch.object(files.nodes, "remote_files", side_effect=fake):
            status, text, _ = files.evaluate_backup([], env)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("节点 198.51.100.2", text)
        # 其余节点要说明原因（没备份 / 连不上 / 未识别），不能笼统一句「未检查」
        self.assertIn("其余节点：1 个未找到", text)
        self.assertIn("备份文件", text)
        # 不应逐个点出没备份的节点
        self.assertNotIn("198.51.100.3", text)

    def test_no_backup_lists_each_node(self):
        import tempfile
        from unittest import mock
        from xginspect.layout import inspect
        # 用一个空的安装目录，让本机也没有备份
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "install"
        for sub in ("BACKUP", "XHOME/BACKUP"):
            (root / "Server" / sub).mkdir(parents=True, exist_ok=True)
        env = files.Env(layout=inspect(str(root)), port="5138",
                        node_hosts=["198.51.100.2", "198.51.100.3"],
                        node_dirs={"198.51.100.2": "/opt/X", "198.51.100.3": "/opt/X"})
        with mock.patch.object(files.nodes, "is_local", return_value=False), \
             mock.patch.object(files.nodes, "ssh_ready", return_value=True), \
             mock.patch.object(files.nodes, "remote_server_dir",
                               return_value="/opt/X/Server"), \
             mock.patch.object(files.nodes, "remote_files", return_value=[]):
            status, text, _ = files.evaluate_backup([], env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("198.51.100.2", text)
        self.assertIn("198.51.100.3", text)
        # 目录里一个文件都没有，措辞要说「任何备份文件」，不能和「过期」混为一谈
        self.assertIn("未找到任何备份文件", text)

    def test_stale_backup_reports_last_time(self):
        """有备份文件但都过期时，要说出最近一次是什么时候。

        现场反馈：备份停了 9 天，报告写「未找到有效备份」，看着像目录是空的。
        """
        import os
        import tempfile
        from datetime import datetime, timedelta
        from xginspect.layout import inspect

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "install"
        backup = root / "Server" / "BACKUP"
        backup.mkdir(parents=True, exist_ok=True)
        stale = backup / "full_20261028.exp"
        stale.write_bytes(b"x")
        old = (datetime.now() - timedelta(days=9)).timestamp()
        os.utime(stale, (old, old))

        env = files.Env(layout=inspect(str(root)), port="5138",
                        node_hosts=[], backup_days=3)
        status, text, _ = files.evaluate_backup([], env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("最近一次", text)
        self.assertNotIn("未找到任何备份文件", text)


class ExtraBackupDirTest(unittest.TestCase):
    """备份放在非默认目录时，--backup-dirs 要能扫到并注明范围。"""

    def test_extra_dir_scanned(self):
        import tempfile
        from xginspect.layout import inspect
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "install"
        for sub in ("BACKUP", "XHOME/BACKUP"):
            (root / "Server" / sub).mkdir(parents=True, exist_ok=True)
        extra = Path(tmp.name) / "mybackup"
        extra.mkdir()
        (extra / "DB_20261028.exp").write_text("x")

        env = files.Env(layout=inspect(str(root)), backup_dirs=[str(extra)])
        status, text, table = files.evaluate_backup([], env)
        self.assertEqual(status, STATUS_OK)
        self.assertTrue(any("DB_20261028.exp" in row[1] for row in table.rows))
        self.assertIn(str(extra), text, "检查范围应包含自定义目录")


class IniBackupDirTest(unittest.TestCase):
    """SETUP 配置里手工加过备份路径时，要能自动带上（需求16 第5条）。"""

    def test_ini_backup_dir_discovered(self):
        import tempfile
        from xginspect.layout import inspect
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "install"
        for sub in ("BACKUP", "XHOME/BACKUP"):
            (root / "Server" / sub).mkdir(parents=True, exist_ok=True)
        setup = root / "Server" / "SETUP"
        setup.mkdir(parents=True, exist_ok=True)
        (setup / "mount.ini").write_text(
            "CATA = ./XHOME/CATA\nBACKUP_DIR = /data/xgbackup\n", encoding="utf-8")

        env = files.Env(layout=inspect(str(root)))
        _, text, _ = files.evaluate_backup([], env)
        self.assertIn("/data/xgbackup", text, "ini 里配的备份目录应纳入检查范围")

    def test_no_ini_keeps_default_scope(self):
        import tempfile
        from xginspect.layout import inspect
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "install"
        for sub in ("BACKUP", "XHOME/BACKUP"):
            (root / "Server" / sub).mkdir(parents=True, exist_ok=True)

        env = files.Env(layout=inspect(str(root)))
        _, text, _ = files.evaluate_backup([], env)
        self.assertNotIn("/data/xgbackup", text)


class ErrCodeTableTest(unittest.TestCase):
    """错误码说明列：位置在 err_code 之后，且兼容纯数字编码。"""

    def _table(self, rows, columns=("错误代码", "错误编号", "出现次数")):
        return TableData(columns=list(columns), rows=rows, parsed=True)

    def test_columns_and_prefixed_code(self):
        out = files.err_code_table(self._table([["13001", "12", "1"]]))
        self.assertEqual(out.columns, ["错误代码", "错误名", "错误编号", "出现次数"])
        self.assertEqual(out.rows[0][0], "E13001")      # 展示也补 E 前缀
        self.assertEqual(out.rows[0][1], "违反唯一值约束")

    def test_english_columns_still_work(self):
        out = files.err_code_table(
            self._table([["E5021", "1", "1"]], columns=("ERR_CODE", "ERR_NO", "出现次数")))
        self.assertEqual(out.rows[0][1], "表或视图%s不存在")

    def test_unknown_code_is_marked(self):
        out = files.err_code_table(self._table([["99999999", "1", "1"]]))
        self.assertEqual(out.rows[0][0], "E99999999")
        self.assertEqual(out.rows[0][1], "未收录")


class BackupCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = Path(self.tmp.name) / "XuguDB" / "Server"
        self.server.mkdir(parents=True)
        self.env = files.Env(
            layout=Layout(install_dir=Path(self.tmp.name) / "XuguDB",
                          server_dir=self.server, exists=True))

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_dir(self):
        status, text, _ = files.evaluate_backup([], self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("BACKUP", text)

    def test_recent_backup(self):
        target = self.server / "BACKUP" / "PORTAL.exp"
        target.parent.mkdir(parents=True)
        target.write_text("x", encoding="utf-8")
        status, text, table = files.evaluate_backup([], self.env)
        self.assertEqual(status, STATUS_OK)
        self.assertEqual(len(table.rows), 1)

    def test_stale_backup(self):
        target = self.server / "BACKUP" / "OLD.exp"
        target.parent.mkdir(parents=True)
        target.write_text("x", encoding="utf-8")
        old = time.mktime((datetime.now() - timedelta(days=10)).timetuple())
        os.utime(target, (old, old))
        status, text, _ = files.evaluate_backup([], self.env)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("最近 3 天", text)

    def test_without_install_dir(self):
        env = files.Env(layout=Layout())
        status, _, _ = files.evaluate_backup([], env)
        self.assertEqual(status, STATUS_SKIP)


if __name__ == "__main__":
    unittest.main()



class TraceNoteTest(unittest.TestCase):
    """`.trc` 探测的措辞。

    现场报告写「192.0.2.2：免密可用，但 /data/hlw-xugudb/*.trc 无法访问」，
    但实际只是没有 .trc 文件。没有文件是常态，不该逐个节点写 0 个，
    更不该猜「权限不足」——`find -printf` 在 BusyBox 上不支持就会失败。
    """

    def _notes(self, files_map, count_map=None):
        import tempfile
        from unittest import mock
        from xginspect import files as fmod, layout, nodes

        count_map = count_map or {}
        env = fmod.Env(layout=layout.inspect(tempfile.mkdtemp()))
        env.node_hosts = ["198.51.100.19", "198.51.100.18"]

        with mock.patch.object(nodes, "is_local", return_value=False), \
             mock.patch.object(nodes, "ssh_ready", return_value=True), \
             mock.patch.object(nodes, "remote_install_dir", return_value="/opt/XuguDB"), \
             mock.patch.object(nodes, "remote_server_dir", return_value="/opt/XuguDB/Server"), \
             mock.patch.object(nodes, "remote_files", side_effect=lambda h, d, p: files_map[h]), \
             mock.patch.object(nodes, "remote_count", side_effect=lambda h, d, p: count_map.get(h)):
            _, _, notes = fmod._trace_table(env)
        return " ".join(notes)

    def test_all_nodes_without_trc_merged(self):
        """所有节点都没有 .trc 时合并成一句，不逐个列 0 个。"""
        text = self._notes({"198.51.100.19": [], "198.51.100.18": []})
        self.assertIn("各节点均未发现 .trc 文件", text)
        self.assertNotIn("无法访问", text)
        self.assertNotIn("权限", text)

    def test_printf_failure_falls_back_to_count(self):
        """`find -printf` 不支持时改用计数，能数出 0 就不报无法访问。"""
        text = self._notes({"198.51.100.19": None, "198.51.100.18": []},
                           {"198.51.100.19": 0})
        self.assertIn("各节点均未发现 .trc 文件", text)
        self.assertNotIn("无法访问", text)

    def test_trc_found_is_listed(self):
        text = self._notes({"198.51.100.19": [["a.trc", "1024", "2026-11-02 10:00"]],
                            "198.51.100.18": []})
        self.assertIn("198.51.100.19：1 个 .trc", text)

    def test_undetectable_says_so_without_guessing(self):
        """连计数都失败时如实说「未能探测」，不猜权限。"""
        text = self._notes({"198.51.100.19": None, "198.51.100.18": None},
                           {"198.51.100.19": None, "198.51.100.18": None})
        self.assertIn("未能探测", text)
        self.assertNotIn("权限不足", text)


