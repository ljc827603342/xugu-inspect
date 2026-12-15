"""故障注入：把每个外部边界都喂一遍坏输入，确认只降级、不崩溃。

为什么单独建这个文件：之前的问题都是「某个边界没被想过」——
`host.py` 零测试时藏了整份日志读入内存、损坏 .gz 崩溃、轮转文件漏读。
逐个靠人回忆不可靠，这里把「外部输入 × 失败模式」列成矩阵跑一遍。

任何一条抛异常都算缺陷：巡检工具的定位是「尽量出报告」，单点故障只能降级。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xginspect import cli, files, host, layout, logger, nodes, parser, report, sqloverride

BASE = Path(__file__).resolve().parent.parent


class HostReadTest(unittest.TestCase):
    """_read 覆盖 /etc/os-release、SETUP/*.ini 等小文件。"""

    def test_missing_file(self):
        self.assertIsNone(host._read("/nonexistent/definitely/not/here"))

    def test_permission_denied(self):
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertIsNone(host._read("/var/log/messages"))

    def test_binary_garbage(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as handle:
            handle.write(b"\x00\xff\xfe\x80 binary \x00")
            path = handle.name
        self.addCleanup(os.unlink, path)
        self.assertIsNotNone(host._read(path))

    def test_empty_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as handle:
            path = handle.name
        self.addCleanup(os.unlink, path)
        self.assertEqual(host._read(path), "")


class HostRunTest(unittest.TestCase):
    """_run 覆盖 uname / df / free / journalctl / crontab 等外部命令。"""

    def test_command_missing(self):
        self.assertIsNone(host._run(["definitely-not-a-command-xyz"]))

    def test_timeout(self):
        import subprocess
        with mock.patch.object(host.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertIsNone(host._run(["uname"]))

    def test_oserror(self):
        with mock.patch.object(host.subprocess, "run", side_effect=OSError("boom")):
            self.assertIsNone(host._run(["uname"]))

    def test_nonzero_exit_returns_none(self):
        """非零退出视为无结果：crontab -l 无任务时就是这样，不能当数据用。"""
        with mock.patch.object(host.shutil, "which", return_value="/bin/x"):
            with mock.patch.object(host.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=1, stdout=b"oops", stderr=b"")
                self.assertIsNone(host._run(["x"]))


class SyslogFaultTest(unittest.TestCase):
    """日志目录里的各种坏情况。"""

    def _scan(self, folder):
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            return host._syslog()

    def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            item = self._scan(folder)
        self.assertIn("需人工补充", item.value)

    def test_unreadable_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "messages")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("10月 30 00:00:00 node1 kernel: error\n")
            with mock.patch("builtins.open", side_effect=PermissionError("denied")):
                item = self._scan(folder)
        # 读不到就明确标需人工补充，不能假装统计过
        self.assertIn("需人工补充", item.value)

    def test_file_with_nul_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "messages"), "wb") as handle:
                handle.write(b"10\x00\x00 kernel: err\x00or\n")
            item = self._scan(folder)
        self.assertIn("日志来源", item.value)

    def test_very_long_single_line(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "messages"), "w", encoding="utf-8") as handle:
                handle.write("error " + "x" * 2_000_000 + "\n")
            item = self._scan(folder)
        self.assertIn("err：1 条", item.value)


class LayoutFaultTest(unittest.TestCase):
    """安装目录识别：目录不存在、没有 SETUP、ini 损坏。"""

    def test_missing_dir(self):
        result = layout.inspect("/nonexistent/install")
        self.assertFalse(result.exists)

    def test_none(self):
        result = layout.inspect(None)
        self.assertFalse(result.exists)

    def test_setup_without_ini(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "Server", "SETUP"))
            result = layout.inspect(folder)
            self.assertTrue(result.exists)

    def test_malformed_ini(self):
        with tempfile.TemporaryDirectory() as folder:
            setup = os.path.join(folder, "Server", "SETUP")
            os.makedirs(setup)
            with open(os.path.join(setup, "mount.ini"), "wb") as handle:
                handle.write(b"\xff\xfe\x00garbage")
            result = layout.inspect(folder)
            self.assertTrue(result.exists)


class ParserFaultTest(unittest.TestCase):
    """控制台输出解析：空、乱码、截断表格、超宽表格。"""

    def test_empty(self):
        table = parser.parse("", "select 1;")
        self.assertFalse(table.rows)

    def test_garbage(self):
        table = parser.parse("这不是表格\n随便几行\n", "select 1;")
        self.assertFalse(table.rows)

    def test_truncated_table(self):
        text = "+-----+-----+\n| A | B |\n+-----+-----+\n| 1 |"
        table = parser.parse(text, "select 1;")
        self.assertIsNotNone(table)

    def test_very_wide_row(self):
        header = "+" + "+".join("-" * 3 for _ in range(200)) + "+"
        cells = "|" + "|".join("v" for _ in range(200)) + "|"
        table = parser.parse(f"{header}\n{cells}\n{header}", "select 1;")
        self.assertIsNotNone(table)


class SqlOverrideFaultTest(unittest.TestCase):
    """SQL 覆盖文件：缺失、非 JSON、结构不对、未知键。"""

    def test_missing_file_raises(self):
        """文件不存在要报错：静默返回空会让用户以为覆盖生效了。"""
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                sqloverride.load(Path(folder) / "nope.json")

    def test_not_json_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.json"
            path.write_text("not json at all", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                sqloverride.load(path)
        self.assertIn("不是合法的 JSON", str(ctx.exception))

    def test_wrong_shape_raises(self):
        """合法 JSON 但值不是 SQL 字符串，也要说清楚。"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.json"
            path.write_text(json.dumps({"version": 123}), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                sqloverride.load(path)
        self.assertIn("格式不对", str(ctx.exception))


class LoggerFaultTest(unittest.TestCase):
    """日志目录不可写时不能影响巡检。"""

    def test_unwritable_path(self):
        with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
            run_log = logger.RunLogger(Path("/nonexistent/dir/x.log"))
        self.assertFalse(run_log.enabled)
        run_log.info("不应抛异常")
        run_log.close()


class ReportFaultTest(unittest.TestCase):
    """报告生成：空结果、超长文本、特殊字符。"""

    def test_summary_with_empty_results(self):
        from datetime import datetime
        item = report.Report(host="h", port="1", user="u",
                             generated_at=datetime.now(), version_text="",
                             results=[], host_info=[])
        self.assertIn("没有可用于判定", report._summary(item))

    def test_huge_cell_does_not_break_width(self):
        from xginspect.report import _text_width
        self.assertGreater(_text_width("中文" * 1000), 1000)


class NodesFaultTest(unittest.TestCase):
    """SSH 层：命令不存在、连不上、输出为空。"""

    def test_ssh_missing(self):
        with mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(nodes.subprocess, "run",
                               side_effect=FileNotFoundError("no ssh")):
            self.assertIsNone(nodes._ssh_text("198.51.100.1", "true", 1))

    def test_ssh_timeout(self):
        import subprocess
        with mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(nodes.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("ssh", 1)):
            self.assertIsNone(nodes._ssh_text("198.51.100.1", "true", 1))

    def test_weird_host_does_not_raise(self):
        for value in ("", "-oProxyCommand=id", "a b", "198.51.100.1:15198", "中文主机"):
            with mock.patch.object(nodes, "_probe", return_value=False):
                self.assertIsNone(nodes.resolve_ssh_port(value))


class CliFaultTest(unittest.TestCase):
    """命令行：非法参数、输出目录不可写。"""

    def test_unknown_section_rejected(self):
        args = cli._parse_args(["--only", "9.9"])
        with mock.patch("builtins.print"):
            self.assertFalse(cli._validate_sections(args))

    def test_output_path_is_a_file(self):
        """--output 指向已存在的文件：要给明确提示，不能抛堆栈。"""
        with tempfile.TemporaryDirectory() as folder:
            blocker = Path(folder) / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            args = cli._parse_args(["--output", str(blocker)])
            with mock.patch("builtins.print"):
                self.assertEqual(cli._prepare_output(args), 2)

    def test_output_dir_created(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "deep" / "nested"
            args = cli._parse_args(["--output", str(target)])
            self.assertEqual(cli._output_dir(args), target)
            self.assertIsNone(cli._prepare_output(args))
            self.assertTrue(target.is_dir(), "预检应把目录建出来")


class FilesCheckFaultTest(unittest.TestCase):
    """备份检查：目录不存在、为空、只有子目录。"""

    def _env(self, folder):
        return files.Env(layout=layout.inspect(folder))

    def test_missing_backup_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            status, analysis, table = files.evaluate_backup([], self._env(folder))
        self.assertIn(status, ("skip", "warn", "ok"))
        self.assertIsNotNone(table)

    def test_empty_backup_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "BACKUP"))
            with mock.patch.object(nodes, "remote_files", return_value=None), \
                 mock.patch.object(nodes, "local_addresses", return_value=set()), \
                 mock.patch.object(nodes, "is_local", return_value=True):
                status, analysis, table = files.evaluate_backup([], self._env(folder))
        self.assertIsNotNone(analysis)


class EndToEndResilienceTest(unittest.TestCase):
    """整条流水线喂坏数据：必须仍能出报告，或给出明确错误。

    单点故障（一条语句报错、某个表解析失败）绝不能让整份报告消失。
    """

    def _payload(self):
        return json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))

    def _collect(self, console):
        from xginspect import runner
        return runner.collect(console, "198.51.100.1", "15198", "SYSDBA",
                              install_dir=str(BASE / "fixtures" / "install"),
                              concurrency=1)

    def test_partial_failures_still_produce_report(self):
        """一半语句抛异常，报告仍要有 21 项。"""
        from xginspect.xgcli import ConsoleError
        from tests.test_pipeline import StubConsole

        class Flaky(StubConsole):
            def __init__(self, payload):
                super().__init__(payload)
                self.count = 0

            def run(self, sql, timeout=None):
                self.count += 1
                if self.count % 2 == 0:
                    raise ConsoleError("模拟查询失败")
                return super().run(sql, timeout)

        report_obj = self._collect(Flaky(self._payload()))
        self.assertEqual(len(report_obj.results), 21)
        self.assertTrue(any(r.status in ("fail", "skip") for r in report_obj.results))

    def test_garbage_output_still_produces_report(self):
        """控制台返回乱码，解析不了就标未获取，不能崩。"""
        from tests.test_pipeline import StubConsole

        class Garbage(StubConsole):
            def run(self, sql, timeout=None):
                return "?? 这不是表格 ??\n@@@\n"

        report_obj = self._collect(Garbage(self._payload()))
        self.assertEqual(len(report_obj.results), 21)

    def test_console_banner_does_not_leak_sql(self):
        """控制台只打横幅、没执行语句时：判未执行，且结论里不能出现 SQL 片段。"""
        from tests.test_pipeline import StubConsole

        def banner(sql):
            return ("XuguDB Linux Console GA V2.2.15\n\n"
                    "Copyright (c) 2002-2026 Chengdu Xugu Weiye Technology Co.,Ltd. "
                    "All rights reserved.\n\n"
                    "Connect to 198.51.100.1:15198 SYSTEM SYSDBA. Connect ok.\n\n"
                    f"SQL> {sql}\n")

        class Banner(StubConsole):
            def run(self, sql, timeout=None):
                if "sys_gstores" in sql and "sys_tables" not in sql:
                    return banner(sql)
                return super().run(sql, timeout)

        report_obj = self._collect(Banner(self._payload()))
        res = next(x for x in report_obj.results if x.section == "2.3")
        # 只拿到横幅说明这条语句没真正执行，按「未执行」处理而不是「警告」
        self.assertEqual(res.status, "skip")
        self.assertNotIn("select", res.analysis.lower(), "结论里混进了 SQL")
        self.assertNotIn("XuguDB", res.analysis, "结论里混进了控制台横幅")
        self.assertNotIn("0.00 GB", res.analysis, "没取到数据却报了 0")

    def test_all_failures_raise_clear_error(self):
        """一条都跑不通时明确报错，而不是出一份全「未执行」的假报告。"""
        from xginspect import runner
        from xginspect.xgcli import ConsoleError

        class Dead:
            def run(self, sql, timeout=None):
                raise ConsoleError("连不上")

        with self.assertRaises(ConsoleError):
            runner.collect(Dead(), "198.51.100.1", "15198", "SYSDBA",
                           install_dir=str(BASE / "fixtures" / "install"),
                           concurrency=1)

    def test_report_renders_with_empty_and_huge_data(self):
        """0 项结果、超长单元格、emoji 都要能出 docx/html。"""
        from datetime import datetime
        from xginspect.docxgen import Skeleton
        from xginspect.htmlgen import render_html
        from xginspect.report import CheckResult, PartResult, Report, build_body
        from xginspect.xmlbuild import DocBuilder
        from xginspect.parser import TableData

        huge = TableData(columns=["A"], rows=[["x" * 5000]], parsed=True)
        result = CheckResult(key="k", section="9.9", title="压力测试",
                             description="超长内容", status="ok",
                             analysis="中文😀 emoji 与特殊字符 <&>\"'" * 50,
                             parts=[PartResult(sql="select 1", table=huge)])
        empty = CheckResult(key="e", section="9.8", title="空结果",
                            description="", status="skip", analysis="无数据")
        report_obj = Report(host="h", port="15198", user="SYSDBA",
                            generated_at=datetime.now(), version_text="",
                            results=[empty, result], host_info=[])

        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        out = Path(folder) / "r.docx"
        skeleton = Skeleton(BASE / "assets" / "report_skeleton.docx")
        builder = DocBuilder(skeleton.styles)
        build_body(report_obj, builder, output_dir=Path(folder))
        skeleton.render(builder.xml(), "2026-11-02", out)
        render_html(report_obj, Path(folder) / "r.html")
        self.assertTrue(out.is_file())
        self.assertTrue((Path(folder) / "r.html").is_file())


class MoreBoundaryTest(unittest.TestCase):
    """其余外部边界：ps 解析、ini、console 二进制、config、CSV。"""

    def test_parse_ps_garbage(self):
        for text in ("", "garbage", "\x00\x01", "xugu  1  root  /a/b"):
            self.assertIsInstance(layout.parse_all_ps(text), (list, tuple))

    def test_parse_ps_empty(self):
        self.assertFalse(layout.parse_ps(""))

    def test_ini_with_weird_content(self):
        with tempfile.TemporaryDirectory() as folder:
            setup = Path(folder) / "Server" / "SETUP"
            setup.mkdir(parents=True)
            (setup / "datafile.ini").write_bytes(b"\xff\xfe\x00backup_dir=\n")
            result = layout.inspect(folder)
            self.assertTrue(result.exists)

    def test_console_binary_missing(self):
        """内置 xgconsole 缺失时抛 ConsoleError，且消息里指明路径。"""
        from xginspect import xgcli
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(xgcli.ConsoleError) as ctx:
                xgcli.XgConsole(Path(folder), "198.51.100.1", "15198", "SYSDBA", "pw")
        self.assertIn("xgconsole", str(ctx.exception))

    def test_broken_config_json_falls_back(self):
        """config.json 损坏时回退默认值，不能抛异常。"""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "config.json").write_text("{ not json", encoding="utf-8")
            loaded = cli._load_config(Path(folder), quiet=True)
        self.assertIsInstance(loaded, dict)
        self.assertNotIn("concurrency", loaded)   # 损坏 → 不采用任何值

    def test_valid_config_is_read(self):
        """反例：配置正常时必须真的读到，证明上一条不是空转。"""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "config.json").write_text(
                json.dumps({"concurrency": 7}), encoding="utf-8")
            loaded = cli._load_config(Path(folder), quiet=True)
        self.assertEqual(loaded.get("concurrency"), 7)

    def test_csv_export_with_huge_rows(self):
        from xginspect.parser import TableData
        from xginspect.report import _render_rows  # noqa: F401  (存在性检查)
        table = TableData(columns=["A", "B"],
                          rows=[[str(i), "x" * 200] for i in range(5000)],
                          parsed=True)
        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        from xginspect.report import CheckResult, PartResult
        result = CheckResult(key="k", section="9.9", title="大表", description="",
                             status="ok", analysis="",
                             parts=[PartResult(sql="select 1", table=table)])
        from xginspect.docxgen import Skeleton
        from xginspect.xmlbuild import DocBuilder
        skeleton = Skeleton(BASE / "assets" / "report_skeleton.docx")
        builder = DocBuilder(skeleton.styles)
        from xginspect.report import _render_rows as render_rows
        render_rows(builder, table, "9.9", "大表", Path(folder))
        self.assertTrue(list(Path(folder).glob("*.csv")), "大表应导出 CSV")


if __name__ == "__main__":
    unittest.main()
