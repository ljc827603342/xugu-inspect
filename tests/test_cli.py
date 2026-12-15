"""命令行参数与交互逻辑的单元测试（不连数据库）。"""
import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

from xginspect import checks, cli, layout, nodes, runner, xgcli
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def _args(**kwargs):
    base = dict(install_dir=None, check=False, demo=False, host=None,
                port=None, user=None, password=None)
    base.update(kwargs)
    return argparse.Namespace(**base)


class PayloadTest(unittest.TestCase):
    def test_plain_statement_gets_semicolon(self):
        self.assertEqual(xgcli.XgConsole.build_payload("select 1"), "select 1;\n")
        self.assertEqual(xgcli.XgConsole.build_payload("select 1;  "), "select 1;\n")

    def test_block_is_sent_as_is(self):
        block = "declare\n  x int;\nbegin\n  null;\nend;\n/"
        self.assertEqual(xgcli.XgConsole.build_payload(block), block + "\n")


class InstallDirTest(unittest.TestCase):
    def test_explicit_dir_is_kept(self):
        args = _args(install_dir="/ssd02/ljc/XuguDB")
        with mock.patch.object(layout, "detect_install_dir") as detect:
            cli._resolve_install_dir(args)
        detect.assert_not_called()
        self.assertEqual(args.install_dir, "/ssd02/ljc/XuguDB")

    def test_detected_dir_is_used_silently(self):
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=[]), \
             mock.patch.object(layout, "detect_install_dir", return_value="/ssd02/ljc/XuguDB"):
            with mock.patch("builtins.print") as printed:
                cli._resolve_install_dir(args)
        self.assertEqual(args.install_dir, "/ssd02/ljc/XuguDB")
        printed.assert_not_called()

    def test_missing_dir_does_not_block(self):
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=[]), \
             mock.patch.object(layout, "detect_install_dir", return_value=None):
            with mock.patch("builtins.print"):
                cli._resolve_install_dir(args)
        self.assertFalse(args.install_dir)

    def test_single_service_pid_is_used(self):
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=["123"]), \
             mock.patch.object(layout, "install_dir_from_pid", return_value="/ssd02/ljc/XuguDB"):
            cli._resolve_install_dir(args)
        self.assertEqual(args.pid, "123")
        self.assertEqual(args.install_dir, "/ssd02/ljc/XuguDB")

    def test_multiple_pids_ask_user(self):
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=["11", "22"]), \
             mock.patch.object(layout, "install_dir_from_pid", return_value="/data/XuguDB"), \
             mock.patch.object(sys.stdin, "isatty", return_value=True), \
             mock.patch.object(cli, "_ask", return_value="22"):
            cli._resolve_install_dir(args)
        self.assertEqual(args.pid, "22")
        self.assertEqual(args.install_dir, "/data/XuguDB")

    def test_multiple_pids_non_tty_raises(self):
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=["11", "22"]), \
             mock.patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaises(SystemExit):
                cli._resolve_install_dir(args)

    def test_check_mode_does_not_warn(self):
        args = _args(check=True)
        with mock.patch.object(layout, "service_pids", return_value=[]), \
             mock.patch.object(layout, "detect_install_dir", return_value=None):
            with mock.patch("builtins.print") as printed:
                cli._resolve_install_dir(args)
        printed.assert_not_called()

    def test_demo_uses_fixture_install_dir(self):
        args = _args(demo=True)
        cli._prompt_connection(args)
        self.assertTrue(str(args.install_dir).replace("\\", "/").endswith("fixtures/install"))


class ConfigFileTest(unittest.TestCase):
    """config.json 用来记住账号/端口，免得每次手输。"""

    def test_ensure_config_creates_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = cli._ensure_config(Path(tmp))
            self.assertTrue(path.is_file())
            data = json.loads(path.read_text(encoding="utf-8"))
        tools = data["工具参数"]
        self.assertIn("ssh_user", tools)
        self.assertIn("_ssh_port", tools)     # 说明键也在
        self.assertIn("判定阈值", data)
        self.assertIn("数据库", data["判定阈值"])

    def test_ensure_config_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.json")
            path.write_text('{"ssh_user": "keep"}', encoding="utf-8")
            cli._ensure_config(Path(tmp))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["ssh_user"],
                             "keep")

    def test_load_config_ignores_comment_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text(
                '{"_说明": "x", "_ssh_port": "注释", "ssh_port": "19136"}',
                encoding="utf-8")
            conf = cli._load_config(Path(tmp), quiet=True)
        self.assertEqual(conf["ssh_port"], "19136")
        self.assertFalse([k for k in conf if k.startswith("_")], "说明键不应出现在配置里")
        # 缺失的键会被补上默认值，老配置升级后仍可用
        self.assertIn("backup_days", conf)

    def test_reads_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text(
                '{"ssh_user": "xxx", "ssh_port": "19136"}', encoding="utf-8")
            conf = cli._load_config(Path(tmp))
        self.assertEqual(conf["ssh_user"], "xxx")
        self.assertEqual(conf["ssh_port"], "19136")

    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(cli._load_config(Path(tmp)), {})

    def test_broken_json_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text("{oops", encoding="utf-8")
            self.assertEqual(cli._load_config(Path(tmp)), {})


class NodeDirsParseTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(cli._parse_node_dirs("198.51.100.2=/home/xugu/XuguDB,198.51.100.3=/opt/X"),
                         {"198.51.100.2": "/home/xugu/XuguDB", "198.51.100.3": "/opt/X"})

    def test_ignore_invalid(self):
        self.assertEqual(cli._parse_node_dirs(""), {})
        self.assertEqual(cli._parse_node_dirs("garbage"), {})


class ConsoleStyleTest(unittest.TestCase):
    """xgconsole 新老版本参数顺序不同，两种都要能拼对。"""

    def _console(self):
        with mock.patch.object(xgcli.XgConsole, "_locate",
                               return_value=Path("/opt/xgconsole")):
            return xgcli.XgConsole(Path("."), "198.51.100.1", "15198", "SYSDBA", "pw")

    def test_old_style_positional(self):
        old = self._console().command_for("old")
        self.assertEqual(old[1:], ["nssl", "198.51.100.1", "15198", "SYSTEM", "SYSDBA", "pw"])

    def test_new_style_flags(self):
        new = self._console().command_for("new")
        self.assertEqual(new[1:5], ["-s", "nssl", "-P", "15198"])
        self.assertIn("-h", new)
        self.assertEqual(new[new.index("-h") + 1], "198.51.100.1")


class HiddenArgsTest(unittest.TestCase):
    """口令是 argv 的一部分，新版控制台可用 --hidden-args 抹掉 ps -ef 里的参数。"""

    def _console(self):
        with mock.patch.object(xgcli.XgConsole, "_locate",
                               return_value=Path("/opt/xgconsole")):
            return xgcli.XgConsole(Path("."), "198.51.100.1", "15198", "SYSDBA", "pw")

    def test_new_style_adds_flag(self):
        self.assertIn("--hidden-args", self._console().command_for("new"))

    def test_old_style_has_no_flag(self):
        self.assertNotIn("--hidden-args", self._console().command_for("old"))

    def test_falls_back_when_flag_unsupported(self):
        console = self._console()
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append((style, console._hidden))
            if style == "new" and console._hidden is None:
                raise xgcli.ConsoleError("unknown option: --hidden-args")
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake):
            self.assertEqual(console.run("select 1"), "OK")
        self.assertEqual(calls, [("new", None), ("new", False)])
        self.assertFalse(console._hidden)
        self.assertNotIn("--hidden-args", console.command_for("new"))

    def test_falls_back_to_old_style(self):
        console = self._console()
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(style)
            if style == "new":
                raise xgcli.ConsoleError("unknown option")
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake):
            self.assertEqual(console.run("select 1"), "OK")
        self.assertEqual(calls, ["new", "new", "old"])

    def test_auth_failure_does_not_retry(self):
        """认证失败要立刻抛出，避免多试一次触发账号锁定。"""
        console = self._console()
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(style)
            raise xgcli.ConsoleError("ERROR: invalid user or password")

        with mock.patch.object(console, "_run_once", side_effect=fake):
            with self.assertRaises(xgcli.ConsoleError):
                console.run("select 1")
        self.assertEqual(calls, ["new"])


class StdinPasswordTest(unittest.TestCase):
    """口令改走标准输入时，命令行里不能有 -p，提示行也要清掉。"""

    def _console(self, use_stdin_password=False):
        with mock.patch.object(xgcli.XgConsole, "_locate",
                               return_value=Path("/opt/xgconsole")):
            return xgcli.XgConsole(Path("."), "198.51.100.1", "15198", "SYSDBA", "pw",
                                   use_stdin_password=use_stdin_password)

    def test_command_omits_password(self):
        command = self._console().command_for("new", with_password=False)
        self.assertNotIn("-p", command)
        self.assertNotIn("pw", command)
        self.assertIn("-u", command)

    def test_prompt_and_echo_stripped(self):
        console = self._console()
        text = "Please input password: \npw\n+---+\n| 1 |\n+---+"
        self.assertEqual(console._strip_password_prompt(text), "+---+\n| 1 |\n+---+")

    def test_falls_back_to_password_arg(self):
        console = self._console(use_stdin_password=True)
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(with_password)
            if not with_password:
                raise xgcli.ConsoleError("unexpected input")   # 非认证类错误
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake), \
             mock.patch("builtins.print"):
            self.assertEqual(console.run("select 1"), "OK")
        self.assertEqual(calls, [False, True])
        self.assertFalse(console._stdin_pw)

    def test_syntax_error_falls_back(self):
        """控制台把口令当 SQL 执行时退出码仍是 0，必须靠输出特征识别并退回 -p。"""
        console = self._console(use_stdin_password=True)
        outputs = iter(["错误代码：E1234 语法错误", "+------+\n| OK   |\n+------+"])

        def fake_run(command, **kwargs):
            return mock.Mock(returncode=0, stdout=next(outputs).encode("utf-8"),
                             stderr=b"")

        with mock.patch.object(xgcli.subprocess, "run", side_effect=fake_run), \
             mock.patch("builtins.print"):
            text = console.run("select 1")
        self.assertIn("OK", text)
        self.assertFalse(console._stdin_pw, "应判定 stdin 传口令不可用")

    def test_fallback_does_not_print(self):
        """退回 -p 时不能在查询过程中打印，否则会打断并发进度行。"""
        console = self._console(use_stdin_password=True)
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(with_password)
            if not with_password:
                raise xgcli.StdinPasswordError("错误代码：E1234 语法错误")
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake), \
             mock.patch("builtins.print") as fake_print:
            self.assertEqual(console.run("select 1"), "OK")
        fake_print.assert_not_called()
        self.assertFalse(console._stdin_pw)

    def test_fallback_reason_keeps_triggering_line(self):
        """要能看出是哪类输出导致的判定，否则误判无从排查。"""
        console = self._console(use_stdin_password=True)

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            if not with_password:
                raise xgcli.StdinPasswordError("错误代码：E1234 语法错误")
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake):
            console.run("select 1")
        self.assertIn("未从标准输入读取口令", console.stdin_fallback_reason)
        self.assertIn("E1234", console.stdin_fallback_reason)

    def test_non_stdin_error_is_labelled_differently(self):
        """超时等非口令错误不能被写成「控制台不支持 stdin」。"""
        console = self._console(use_stdin_password=True)

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            if not with_password:
                raise xgcli.ConsoleError("查询超时（30s）")
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake):
            console.run("select 1")
        self.assertIn("用标准输入传口令时出错", console.stdin_fallback_reason)
        self.assertNotIn("未从标准输入读取口令", console.stdin_fallback_reason)

    def test_success_keeps_stdin_mode(self):
        console = self._console(use_stdin_password=True)
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(with_password)
            return "OK"

        with mock.patch.object(console, "_run_once", side_effect=fake):
            console.run("select 1")
            console.run("select 2")
        self.assertEqual(calls, [False, False], "验证通过后应一直用 stdin 传口令")
        self.assertTrue(console._stdin_pw)


class SwitchDefaultTest(unittest.TestCase):
    """安全开关的默认值。

    `remote_stdin`（远端节点口令走 stdin）默认开启；
    `stdin_password`（本机口令走 stdin）默认**关闭**——stdin 不是终端时
    控制台会多连一次，输错口令会多记一条非法登录（现场实测 2 条 vs 1 条）。
    """

    def test_default_is_none_so_config_can_decide(self):
        args = cli._parse_args([])
        self.assertIsNone(args.remote_stdin)
        self.assertIsNone(args.stdin_password)

    def test_no_flags_turn_off(self):
        args = cli._parse_args(["--no-remote-stdin", "--no-stdin-password"])
        self.assertFalse(args.remote_stdin)
        self.assertFalse(args.stdin_password)

    def test_explicit_on(self):
        args = cli._parse_args(["--remote-stdin", "--stdin-password"])
        self.assertTrue(args.remote_stdin)
        self.assertTrue(args.stdin_password)

    def test_max_runtime_default_none(self):
        self.assertIsNone(cli._parse_args([]).max_runtime)

    def test_max_runtime_parsed(self):
        self.assertEqual(cli._parse_args(["--max-runtime", "60"]).max_runtime, 60)

    def test_template_defaults(self):
        tools = cli.CONFIG_TEMPLATE["工具参数"]
        self.assertIs(tools["remote_stdin"], True)
        self.assertIs(tools["stdin_password"], True)


class ConfigOverrideNoticeTest(unittest.TestCase):
    """config.json 覆盖内置默认值时要提示，否则用户以为开关生效了。"""

    def test_both_overridden_are_reported(self):
        notices = cli._config_override_notices(
            {"remote_stdin": False, "stdin_password": False})
        self.assertEqual(len(notices), 2)
        self.assertIn('"remote_stdin" = false', notices[0])
        self.assertIn('"stdin_password" = false', notices[1])

    def test_matching_defaults_are_silent(self):
        self.assertEqual(cli._config_override_notices({"remote_stdin": True}), [])
        self.assertEqual(cli._config_override_notices({"stdin_password": True}), [])
        self.assertEqual(cli._config_override_notices({}), [])


class SectionValidationTest(unittest.TestCase):
    """--only / --skip 写错编号必须报错，不能静默产出空报告。"""

    def test_unknown_section_detected(self):
        self.assertEqual(runner.unknown_sections(["3.3", "9.9"]), ["9.9"])

    def test_known_sections_all_accepted(self):
        self.assertEqual(runner.unknown_sections(runner.known_sections()), [])

    def test_validate_rejects_typo(self):
        args = cli._parse_args(["--only", "3.l3"])
        with mock.patch("builtins.print"):
            self.assertFalse(cli._validate_sections(args))

    def test_validate_rejects_typo_in_skip(self):
        args = cli._parse_args(["--skip", "3.99"])
        with mock.patch("builtins.print"):
            self.assertFalse(cli._validate_sections(args))

    def test_validate_accepts_normal(self):
        args = cli._parse_args(["--only", "3.3,3.13", "--skip", "3.9"])
        self.assertTrue(cli._validate_sections(args))


class ReportNameTest(unittest.TestCase):
    """同一分钟内重复运行不能互相覆盖。"""

    def _report(self, host="127.0.0.1"):
        from datetime import datetime
        from xginspect.report import Report
        return Report(host=host, port="15198", user="SYSDBA",
                      generated_at=datetime(2026, 10, 30, 16, 9),
                      version_text="", results=[])

    def test_second_run_gets_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = cli._parse_args(["--output", tmp])
            first = cli._default_output(args, self._report())
            self.assertTrue(first.name.endswith("_1609.docx"))
            first.write_text("x", encoding="utf-8")

            second = cli._default_output(args, self._report())
            self.assertTrue(second.name.endswith("_1609_2.docx"), second.name)
            second.write_text("x", encoding="utf-8")

            third = cli._default_output(args, self._report())
            self.assertTrue(third.name.endswith("_1609_3.docx"), third.name)

    def test_host_with_dots_is_kept(self):
        """主机名自带点号，不能被当成后缀替换掉。"""
        with tempfile.TemporaryDirectory() as tmp:
            args = cli._parse_args(["--output", tmp])
            path = cli._default_output(args, self._report("203.0.113.150"))
            self.assertEqual(path.name, "虚谷数据库巡检报告_203.0.113.150_20261030_1609.docx")

    def test_json_only_run_also_blocks_reuse(self):
        """--dry-run 只写 json，也算占用该名字，避免后续覆盖。"""
        with tempfile.TemporaryDirectory() as tmp:
            args = cli._parse_args(["--output", tmp])
            first = cli._default_output(args, self._report())
            first.with_suffix(".json").write_text("{}", encoding="utf-8")
            second = cli._default_output(args, self._report())
            self.assertTrue(second.name.endswith("_1609_2.docx"), second.name)


class StdinFalsePositiveTest(unittest.TestCase):
    """3.13 的 SQL 里带 `err_code as "错误代码"` 列别名。

    控制台会把整条语句回显成 `SQL> select err_code as "错误代码" ...`，
    早先的实现对全文匹配关键字，于是把「查询成功」误判成「口令没读到」，
    白白把口令退回命令行。现场就是这样误报的。
    """

    @staticmethod
    def _log_sql():
        from xginspect import files
        return next(sql for _, sql, _ in files.LOG_STEPS if "错误代码" in sql)

    def test_echoed_alias_is_not_failure(self):
        sql = self._log_sql()
        text = ("SQL> " + " ".join(sql.split()) + "\n"
                "+----------+----------+----------+\n"
                "| 错误代码 | 错误编号 | 出现次数 |\n"
                "+----------+----------+----------+\n"
                "| E1001    | 1        | 7        |\n"
                "+----------+----------+----------+\n")
        self.assertFalse(xgcli._stdin_password_broken(text, sql, "SYSDBA"))

    def test_echoed_alias_without_rows_is_not_failure(self):
        sql = self._log_sql()
        text = ("SQL> " + " ".join(sql.split()) + "\n"
                "+----------+----------+----------+\n"
                "| 错误代码 | 错误编号 | 出现次数 |\n"
                "+----------+----------+----------+\n")
        self.assertFalse(xgcli._stdin_password_broken(text, sql, "SYSDBA"))

    def test_echo_without_table_is_not_failure(self):
        """无结果集时不输出表格边框，只能靠「排除回显」来避免误判。

        这条专门盯 _real_lines 的过滤：去掉它，回显里的「错误代码」就会被当成报错。
        """
        sql = self._log_sql()
        text = "SQL> " + " ".join(sql.split()) + "\n共 0 行\n"
        self.assertFalse(xgcli._stdin_password_broken(text, sql, "SYSDBA"))

    def test_password_executed_as_sql_is_failure(self):
        text = "SQL> SYSDBA\n错误代码：E1001 语法错误：near \"SYSDBA\"\n"
        self.assertTrue(xgcli._stdin_password_broken(text, "select 1;", "SYSDBA"))

    def test_no_fallback_once_stdin_proven(self):
        """已经验证 stdin 可用后，再出错只能是语句本身的问题，不能退回 -p。"""
        with mock.patch.object(xgcli.XgConsole, "_locate", return_value=Path("/opt/xgconsole")):
            console = xgcli.XgConsole(Path("."), "198.51.100.1", "15198", "SYSDBA", "pw",
                                      use_stdin_password=True)
        calls = []

        def fake(sql, style, timeout=None, with_password=True, force_pty=False):
            calls.append(with_password)
            if len(calls) == 1:
                return "+---+\n| 1 |\n+---+"
            raise xgcli.ConsoleError("错误代码：E3001 列不存在")

        with mock.patch.object(console, "_run_once", side_effect=fake):
            self.assertIn("+---+", console.run("select 1"))
            with self.assertRaises(xgcli.ConsoleError):
                console.run("select 2")
        self.assertEqual(calls, [False, False], "第二次不该改用 -p 重试")
        self.assertTrue(console._stdin_pw)


class ConsoleResultTest(unittest.TestCase):
    """退出码非 0 必须判失败，不能因为「有输出」就当成查询成功。"""

    def test_nonzero_exit_raises(self):
        with self.assertRaises(xgcli.ConsoleError):
            xgcli._check_result(1, "Connection information error, connection failed.")

    def test_nonzero_exit_with_output_still_raises(self):
        with self.assertRaises(xgcli.ConsoleError):
            xgcli._check_result(2, "some output")

    def test_zero_exit_returns_text(self):
        self.assertEqual(xgcli._check_result(0, "XuguDB 12.8.5"), "XuguDB 12.8.5")


class _DummyConsole:
    """替身：跳过真实的 xgconsole 定位与执行。"""

    def __init__(self, *args, **kwargs):
        self.app_dir = None

    def preflight(self):
        return "ok"

    def run(self, sql, timeout=None, force_pty=False):
        # 供 _verify_login 使用：返回一段正常输出
        return "SQL>show version;\n\nXuguDB 12.8.5\n"


class _FailConsole:
    """密码错误/连不上时 xgconsole 的原样输出。"""

    app_dir = None

    def __init__(self, *args, **kwargs):
        pass

    def preflight(self):
        return ""

    def run(self, sql, timeout=None, force_pty=False):
        return "Connection information error, connection failed."


class MainSmokeTest(unittest.TestCase):
    """覆盖 main 的胶水逻辑：参数解析 → 采集 → 基线 → 生成报告。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        # 样例备份文件的时间会随日期推移而「过期」，每次跑测试前刷新一次
        backup_dir = BASE / "fixtures" / "install" / "Server" / "BACKUP"
        now = time.time()
        for item in backup_dir.glob("*") if backup_dir.is_dir() else []:
            os.utime(item, (now, now))
        self.report = runner.collect_demo(
            BASE / "fixtures" / "demo_outputs.json", "127.0.0.1", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_main_without_output_option(self):
        """未指定 --output 时不能崩（曾因 Path(None) 抛 TypeError）。"""
        with mock.patch.object(cli, "APP_DIR", self.work), \
             mock.patch.object(cli.xgcli, "XgConsole", _DummyConsole), \
             mock.patch.object(cli.runner, "collect", return_value=self.report):
            code = cli.main(["--host", "127.0.0.1", "--password", "x"])
        self.assertEqual(code, 0)
        self.assertTrue(any(self.work.glob("output/*.docx")))

    def test_main_with_explicit_output(self):
        target = self.work / "custom"
        with mock.patch.object(cli.xgcli, "XgConsole", _DummyConsole), \
             mock.patch.object(cli.runner, "collect", return_value=self.report):
            code = cli.main(["--host", "127.0.0.1", "--password", "x", "--output", str(target)])
        self.assertEqual(code, 0)
        self.assertTrue(any(target.glob("*.docx")))
        self.assertTrue(cli._baseline_path(target, self.report.host, self.report.port).is_file())

    def test_main_aborts_on_bad_password(self):
        """密码错误必须直接退出，不生成报告。"""
        with mock.patch.object(cli, "APP_DIR", self.work), \
             mock.patch.object(cli.xgcli, "XgConsole", _FailConsole):
            code = cli.main(["--host", "127.0.0.1", "--password", "wrong"])
        self.assertEqual(code, 2)
        self.assertFalse(list(self.work.rglob("*.docx")))

    def test_baseline_accepts_none(self):
        self.assertEqual(cli._load_baseline(None), {})
        cli._save_baseline(None, self.report)   # 不应抛异常


if __name__ == "__main__":
    unittest.main()


class StdinPasswordHeuristicTest(unittest.TestCase):
    """判断「口令没被读进 stdin」时，别把数据库自己的报错误判进来。

    现场：3.9 的 PL/SQL 报 `[E19119] 字符不完整`，报告却写
    「未执行：无法从标准输入读取口令，改用 -p」，把排查方向带偏。
    """

    SQL = "declare begin null; end;"

    def test_db_error_code_is_not_password_issue(self):
        from xginspect import xgcli
        text = f"SQL> {self.SQL}\n\nError: [E19119 L41 C10] 字符不完整\n"
        self.assertFalse(xgcli._stdin_password_broken(text, self.SQL, "Abc123"))

    def test_real_password_issue_still_detected(self):
        from xginspect import xgcli
        text = f"SQL> {self.SQL}\n\n错误代码: E19132\n"
        self.assertTrue(xgcli._stdin_password_broken(text, self.SQL, "Abc123"))

    def test_table_result_is_not_password_issue(self):
        from xginspect import xgcli
        text = f"SQL> {self.SQL}\n\n+----+\n| A |\n+----+\n"
        self.assertFalse(xgcli._stdin_password_broken(text, self.SQL, "Abc123"))



class PtyRetryTest(unittest.TestCase):
    """管道下发被解析坏时，换伪终端重试一次。

    现场：同一条 SQL 手工在终端里执行正常，工具用管道下发却报
    `[E19132] 语法错误`，`count(*)` 甚至被吃成 `c`。控制台在非终端 stdin 下
    走的是另一条读取路径，PTY 能让它和手工一致。
    """

    def _console(self):
        from xginspect import xgcli
        obj = xgcli.XgConsole.__new__(xgcli.XgConsole)
        obj.path = __import__("pathlib").Path("/opt/xgconsole")
        obj.host, obj.port, obj.database, obj.user = "198.51.100.1", "5138", "SYSTEM", "SYSDBA"
        obj.password = "pw"
        obj.timeout = 30
        obj._style, obj._hidden, obj._stdin_pw = "new", None, True
        obj.use_stdin_password = True
        obj.stdin_fallback_reason = ""
        return obj

    def test_broken_pipe_output_retries_with_pty(self):
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        bad = "Error: [E19132] 语法错误\n"
        good = "+------+\n| 库名 |\n+------+\n| A    |\n+------+\n(1 row)\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty", return_value=(0, good)) as pty:
            run.return_value = mock.Mock(returncode=0, stdout=bad.encode(), stderr=b"")
            text = console._run_once("select 1;", "new", 30, with_password=True)

        pty.assert_called_once()
        self.assertIn("库名", text)
        self.assertNotIn("E19132", text)

    def test_good_output_does_not_use_pty(self):
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        good = "+------+\n| 库名 |\n+------+\n| A    |\n+------+\n(1 row)\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty") as pty:
            run.return_value = mock.Mock(returncode=0, stdout=good.encode(), stderr=b"")
            text = console._run_once("select 1;", "new", 30, with_password=True)

        pty.assert_not_called()
        self.assertIn("库名", text)

    def test_pty_waits_for_result_marker(self):
        """PTY 必须在拿到完成信号后才收尾，并主动结束进程。

        现场两次教训：

        1. 最后一行发出后只等 120ms 就发 EOF，此时控制台还在执行，`\\x04` 被
           丢弃，执行完继续等输入、永不退出（SQL 本身 1.6 秒，工具卡满 180 秒）。
        2. 完成信号只认 `Use time:`。但 PTY 是 TTY，控制台执行完通常只回到
           `SQL>` 提示符、不打耗时行，于是每条多行语句白等满 5 秒——现场 20 条
           语句多花约 100 秒，总耗时从 27.7s 涨到 133.5s。

        所以完成判定必须是「多标记 + 提示符计数」，且收尾要 terminate。
        """
        src = (Path(__file__).resolve().parent.parent
               / "xginspect" / "xgcli.py").read_text(encoding="utf-8")
        self.assertIn("_DONE_MARKS", src)
        self.assertIn("prompt_before", src)
        self.assertIn("proc.terminate()", src)
        # 单一标记的老写法是上面第 2 条回归的根源，不能再出现
        self.assertNotIn('stop_on="Use time:"', src)

    def test_done_marks_cover_tty_prompt(self):
        """完成标记必须覆盖 TTY：只回提示符、不打 `Use time:` 时也要能收尾。"""
        from xginspect import xgcli

        self.assertIn(b"Use time:", xgcli._DONE_MARKS)   # 管道模式
        self.assertIn(b" row)", xgcli._DONE_MARKS)       # 有结果集
        self.assertEqual(xgcli._PROMPT, b"SQL>")         # TTY 回到提示符


    def test_table_with_error_text_is_not_broken(self):
        """查询结果里含「语法错误」字样时，不能判成语句被解析坏了。

        3.13 查错误日志表，ERR_MSG 字段本身就含「语法错误」。只看关键字会
        把正常结果误判成失败，白白多跑一次 PTY。
        """
        from xginspect import xgcli

        table = ("SQL> select err_msg from sys_error_log;\n\n"
                 "+------------------+\n"
                 "| ERR_MSG          |\n"
                 "+------------------+\n"
                 "| 语法错误          |\n"
                 "+------------------+\n\n(1 row)\n")
        self.assertFalse(xgcli._looks_broken(table))

    def test_pure_error_text_is_broken(self):
        from xginspect import xgcli
        self.assertTrue(xgcli._looks_broken("Error: [E19132] 语法错误\n"))
        self.assertTrue(xgcli._looks_broken('字段变量或函数"C"不存在\n'))

    def test_multiline_goes_straight_to_pty(self):
        """多行语句直接用 PTY，不先走管道。

        管道下发多行语句几乎必然被切坏，先失败一次会在客户数据库的错误日志里
        留下 E19132 / `字段变量或函数"C"不存在`，运维看到会以为巡检失败。
        """
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        good = "+------+\n| 库名 |\n+------+\n| A    |\n+------+\n(1 row)\n"
        sql = "select d.db_name\nfrom sys_databases d\norder by 1;"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty", return_value=(0, good)) as pty:
            text = console._run_once(sql, "new", 30, with_password=True)

        pty.assert_called_once()
        run.assert_not_called()          # 不该先走管道
        self.assertIn("库名", text)

    def test_single_line_still_uses_pipe(self):
        """单行语句仍走管道，快且没问题。"""
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        good = "+------+\n| V    |\n+------+\n| 1    |\n+------+\n(1 row)\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty") as pty:
            run.return_value = mock.Mock(returncode=0, stdout=good.encode(), stderr=b"")
            text = console._run_once("show version;", "new", 30, with_password=True)

        pty.assert_not_called()
        self.assertIn("V", text)

    def test_timeout_does_not_disable_pty(self):
        """一条语句 PTY 超时，不能让后续所有语句都不再重试。

        现场：完整巡检并发 4 时，前面某条超时把 `_no_pty` 置为 True，
        后面 3.8 / 2.3 全部退回被切坏的管道输出，于是又报 E19132。
        而单跑 `--only 3.8` 没有前面的语句，所以能成功。
        """
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        bad = "Error: [E19132] 语法错误\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty",
                               side_effect=xgcli.subprocess.TimeoutExpired("x", 30)):
            run.return_value = mock.Mock(returncode=0, stdout=bad.encode(), stderr=b"")
            console._run_once("select 1;", "new", 30, with_password=True)

        self.assertFalse(getattr(console, "_no_pty", False),
                         "超时不该全局禁用 PTY")

    def test_oserror_disables_pty(self):
        """PTY 本身不可用时才全局禁用。"""
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        bad = "Error: [E19132] 语法错误\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty", side_effect=OSError("no ptmx")):
            run.return_value = mock.Mock(returncode=0, stdout=bad.encode(), stderr=b"")
            console._run_once("select 1;", "new", 30, with_password=True)

        self.assertTrue(getattr(console, "_no_pty", False))

    def test_pty_failure_keeps_pipe_output(self):
        """PTY 也失败时保留原输出，不吞掉错误信息。"""
        from unittest import mock
        from xginspect import xgcli

        console = self._console()
        bad = "Error: [E19132] 语法错误\n"

        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(xgcli.subprocess, "run") as run, \
             mock.patch.object(console, "_run_pty", return_value=(0, bad)):
            run.return_value = mock.Mock(returncode=0, stdout=bad.encode(), stderr=b"")
            text = console._run_once("select 1;", "new", 30, with_password=True)

        self.assertIn("E19132", text)


@unittest.skipUnless(os.name == "posix", "PTY 只在 POSIX 上可用")
class PtyDoneSignalTest(unittest.TestCase):
    """PTY 收尾必须在「控制台只回提示符」时也能立刻结束。

    现场回归：收尾只认 `Use time:`，但 PTY 是 TTY，控制台执行完不打这行，
    于是每条多行语句白等满 5 秒——20 条语句多花约 100 秒，总耗时从 27.7s
    涨到 133.5s。这里用一个假控制台复现两种输出风格。
    """

    _BODY = '''
import sys, time
sys.stdout.write("Fake Console GA\\n")
sys.stdout.flush()
while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.rstrip("\\n")
    sys.stdout.write(line + "\\n")
    sys.stdout.flush()
    if line.strip().endswith(";"):
        time.sleep(0.02)
        sys.stdout.write("+------+\\n|  X   |\\n+------+\\n|  1   |\\n+------+\\n")
        if EMIT_ROWS:
            sys.stdout.write("\\n(1 row)\\n")
        if EMIT_USE_TIME:
            sys.stdout.write("Use time:20 ms.\\n")
        sys.stdout.write("SQL>")
        sys.stdout.flush()
'''

    def _console(self, tmp: Path, emit_use_time: bool, emit_rows: bool):
        body = (self._BODY
                .replace("EMIT_USE_TIME", str(emit_use_time))
                .replace("EMIT_ROWS", str(emit_rows)))
        script = tmp / "fake_console.py"
        script.write_text(body, encoding="utf-8", newline="\n")
        # 只启动临时 Python 模拟程序；不依赖 shell 或真正的数据库客户端。
        console = object.__new__(xgcli.XgConsole)
        console.app_dir = tmp
        console.path = script
        console.password = "x"
        return console, script

    def _run(self, emit_use_time: bool, emit_rows: bool, lines: int = 21):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            console, script = self._console(tmp, emit_use_time, emit_rows)
            sql = "\n".join([f"select col_{i} from t_{i}" for i in range(lines)]
                            + ["select 1;"])
            started = time.monotonic()
            code, text = console._run_pty([sys.executable, str(script)], sql, 60)
            return code, text, time.monotonic() - started

    def test_tty_mode_stops_on_prompt(self):
        """TTY 模式：既不打 `Use time:` 也没有行数提示，只能靠 `SQL>` 收尾。

        这是现场最容易踩的分支——两个标记都不在，老逻辑只能白等满 5 秒。
        """
        code, text, elapsed = self._run(emit_use_time=False, emit_rows=False)
        self.assertIn("|  1   |", text)         # 结果完整
        self.assertIn("col_20", text)           # 最后一行确实发出去了
        self.assertNotIn("Use time:", text)
        # 22 行 × 50ms 静默 ≈ 1.1s；老逻辑（120ms/行 + 白等 5s）要 7s 以上
        self.assertLess(elapsed, 4.0,
                        f"TTY 模式应在提示符处收尾，实际 {elapsed:.2f}s")

    def test_pipe_mode_still_stops_on_use_time(self):
        """管道风格：有 `Use time:` 时同样立刻收尾，行为不退化。"""
        code, text, elapsed = self._run(emit_use_time=True, emit_rows=True)
        self.assertIn("(1 row)", text)
        self.assertLess(elapsed, 4.0,
                        f"有 Use time: 时应收尾，实际 {elapsed:.2f}s")


class ServicePidsTest(unittest.TestCase):
    """pgrep -f 只看命令行结尾，必须再按 xugu 过滤一次。

    现场：`/usr/libexec/dconf-service`、`/usr/libexec/goa-identity-service`
    都以 `-service` 结尾，被当成了数据库实例，于是「服务器上只有一个虚谷进程，
    却提示输入进程号」。
    """

    def _pids(self, pgrep_out: str, cmdlines: dict):
        fake = mock.Mock(returncode=0, stdout=pgrep_out.encode())
        with mock.patch.object(layout.subprocess, "run", return_value=fake), \
             mock.patch.object(layout, "_cmdline_of",
                               side_effect=lambda pid: cmdlines.get(pid, "")):
            return layout.service_pids()

    def test_system_services_are_filtered_out(self):
        out = "2025\n2100\n73795\n"
        cmdlines = {
            "2025": "/usr/libexec/dconf-service",
            "2100": "/usr/libexec/goa-identity-service",
            "73795": "/data/zww-xugudb/XuguDB/Server/BIN/"
                     "xugui1_linux_aarch64_20250731 --service",
        }
        self.assertEqual(self._pids(out, cmdlines), ["73795"])

    def test_match_is_case_insensitive(self):
        out = "1\n"
        cmdlines = {"1": "/opt/MyServer/XuguDB/Server/BIN/xugu --server"}
        self.assertEqual(self._pids(out, cmdlines), ["1"])

    def test_tool_itself_is_excluded(self):
        out = "999\n"
        cmdlines = {"999": "python3 /data/xugu-inspect/xugudb_inspect.py --service"}
        self.assertEqual(self._pids(out, cmdlines), [])

    def test_non_digit_output_is_dropped(self):
        out = "abc\n\n42\n"
        cmdlines = {"42": "/data/XuguDB/Server/BIN/xugu11 --service"}
        self.assertEqual(self._pids(out, cmdlines), ["42"])


class AuthRetryTest(unittest.TestCase):
    """口令错时绝不能换参数重试。

    现场：输错一次密码，数据库侧记到 3 条非法登录，账号被锁 3 分钟。
    原因是降级链把「认证失败」当成「参数不兼容」：stdin → -p → 去
    --hidden-args → 老式参数，每换一次都是一次真实的登录尝试。
    """

    def _console(self):
        console = object.__new__(xgcli.XgConsole)
        console._style = None
        console._hidden = None
        console._stdin_pw = None
        console.use_stdin_password = True
        console.password = "wrong"
        console.stdin_fallback_reason = ""
        return console

    def test_auth_failure_stops_after_one_attempt(self):
        console = self._console()
        err = xgcli.ConsoleError(
            "xgconsole 返回码 1：Connect error: invalid user or password")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("show version;")
        self.assertEqual(once.call_count, 1,
                         f"认证失败只应登录 1 次，实际 {once.call_count} 次")

    def test_chinese_auth_failure_also_stops(self):
        """中文文案同样要拦住——原来只匹配英文 `invalid user`/`password`。"""
        console = self._console()
        err = xgcli.ConsoleError("xgconsole 返回码 1：连接失败：用户或口令错误")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("show version;")
        self.assertEqual(once.call_count, 1)

    def test_param_rejection_still_falls_back(self):
        """老版本参数不兼容时仍要降级重试，不能被这次改动误伤。"""
        console = self._console()
        err = xgcli.ConsoleError(
            "xgconsole 返回码 1：URL format set error: ip->nssl, port->0")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("show version;")
        self.assertGreater(once.call_count, 1)

    def test_sql_error_does_not_relogin(self):
        """SQL 本身报错不该换参数重试——原来会白登录 3 次。"""
        console = self._console()
        console._style = "new"
        console._hidden = True
        console._stdin_pw = False
        err = xgcli.ConsoleError("xgconsole 返回码 1：[E19132] 语法错误")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("select bad;")
        self.assertEqual(once.call_count, 1)

    def test_connect_failure_stops_after_one_attempt(self):
        """现场实测：连接失败只报 `Connection information error, connection failed.`

        这句话不含 invalid user / password，也没有中文关键词，
        之前 `_auth_failed` 完全识别不到，于是沿降级链重试了 3 次。
        """
        console = self._console()
        err = xgcli.ConsoleError(
            "xgconsole 返回码 255: Connection information error, connection failed.")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("show version;")
        self.assertEqual(once.call_count, 1,
                         f"连接失败只应登录 1 次，实际 {once.call_count} 次")

    def test_stdin_fallback_caps_at_two(self):
        """文案识别不出来时，一次 run 也不能超过 2 次登录。

        现场：输错一次口令 → 3 条 Illegal login → 账号锁 3 分钟。
        `_auth_failed` 靠文案匹配，措辞不在列表里就兜不住；
        这里是最后一道保险，第 1 次允许 stdin 降级，第 2 次直接放弃。
        """
        console = self._console()          # _stdin_pw 为 None，会先走 stdin
        err = xgcli.ConsoleError("xgconsole 返回码 1：Connect error, try later")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.ConsoleError):
                console.run("show version;")
        self.assertEqual(once.call_count, 2,
                         f"一次 run 最多登录 2 次，实际 {once.call_count} 次")

    def test_auth_error_type_stops_immediately(self):
        """AuthError 要能被 run() 直接认出，不依赖文案匹配。"""
        console = self._console()
        err = xgcli.AuthError("Connect error: invalid user")
        with mock.patch.object(console, "_run_once", side_effect=err) as once:
            with self.assertRaises(xgcli.AuthError):
                console.run("show version;")
        self.assertEqual(once.call_count, 1)

    def test_auth_takes_priority_over_stdin_broken(self):
        """口令错时不能判成「控制台不读 stdin」，否则会降级重试。

        现场：一次巡检记到 3 条 Illegal login。PTY 回显了口令行，
        `_password_executed` 判成「口令被当 SQL 执行」，于是退回 -p 重试。
        """
        console = self._console()
        text = ("Connect error: invalid user or password\n"
                "SQL>secret\n")
        with mock.patch.object(xgcli.os, "name", "posix"), \
             mock.patch.object(console, "command_for", return_value=["x"]), \
             mock.patch.object(console, "build_payload", return_value="select 1;"), \
             mock.patch.object(console, "_run_pty", return_value=(1, text)):
            with self.assertRaises(xgcli.AuthError):
                console._run_once("select 1;\nselect 2;", "new", 30,
                                  with_password=False)


class AuthFailedMatchTest(unittest.TestCase):
    def test_english_and_chinese(self):
        for text in ("invalid user or password",
                     "Access denied for user SYSDBA",
                     "连接失败：用户或口令错误",
                     "密码不正确",
                     "登录失败，用户不存在"):
            self.assertTrue(xgcli._auth_failed(text), text)

    def test_password_prompt_is_not_failure(self):
        """`Please input password:` 是正常提示，不能判成口令错。"""
        self.assertFalse(xgcli._auth_failed("Please input password:"))
        self.assertFalse(xgcli._auth_failed("请输入口令："))

    def test_successful_login_is_not_failure(self):
        text = ("Connect to 198.51.100.1:5138 SYSTEM SYSDBA. Connect ok.\n"
                "SQL>select 1;")
        self.assertFalse(xgcli._auth_failed(text))

    def test_retryable_excludes_auth_failure(self):
        """runner 的重试也不能碰认证失败，否则又多一条非法登录。"""
        self.assertFalse(runner._retryable("xgconsole 返回码 1：用户或口令错误"))
        self.assertTrue(runner._retryable("查询超时（60s）"))

    def test_password_echo_after_login_is_not_broken(self):
        """PTY 回显口令行是正常的，登录成功（Connect ok）时不算「被当 SQL 执行」。

        现场：4 项报「无法从标准输入读取口令」，实际口令读得好好的、
        其余 17 项都跑通了。
        """
        text = ("Connect to 127.0.0.1:5138 SYSTEM SYSDBA. Connect ok.\n"
                "Please input password:\n"
                "SQL>secret\n"
                "SQL>show version;\n"
                "(1 row)\n")
        self.assertFalse(xgcli._stdin_password_broken(text, "show version;", "secret"))

    def test_real_console_connection_message(self):
        """现场原始输出：虚谷控制台对连接失败只报这一句，不区分原因。"""
        text = ("Please input password:***\n\n"
                "Connection information error, connection failed.\n")
        self.assertTrue(xgcli._connect_failed(text))
        self.assertFalse(xgcli._auth_failed(text))   # 确实不含认证关键词

    def test_connect_failure_not_retried_by_runner(self):
        self.assertFalse(runner._retryable(
            "xgconsole 返回码 255: Connection information error, connection failed."))
        # 建立后断开仍应重试
        self.assertTrue(runner._retryable("connection reset by peer"))

    def test_password_executed_without_login_is_broken(self):
        """没有登录成功迹象时，口令行出现在 SQL 提示符后仍要判失败。"""
        text = "Please input password:\nSQL>secret\n语法错误\n"
        self.assertTrue(xgcli._stdin_password_broken(text, "show version;", "secret"))


class ReportNodesTest(unittest.TestCase):
    """`--check-nodes` 只回答三件事：SSH、安装目录、xgconsole 在哪。

    目录里有多少文件、多少子目录是巡检阶段的事，打在这里只会把排查信息淹掉。
    """

    def _run(self, is_local=False, clients=None, root="/data/zww-xugudb/XuguDB"):
        console = mock.Mock()
        console.run.return_value = "fake"
        clients = clients if clients is not None else [f"{root}/Server/BIN/xgconsole"]
        with mock.patch.object(checks, "cluster_hosts", return_value=["198.51.100.9"]), \
             mock.patch.object(nodes, "local_addresses", return_value=set()), \
             mock.patch.object(nodes, "is_local", return_value=is_local), \
             mock.patch.object(nodes, "ssh_ready", return_value=True), \
             mock.patch.object(nodes, "remote_install_dir", return_value=root), \
             mock.patch.object(nodes, "remote_clients", return_value=clients), \
             mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(layout, "detect_install_dir", return_value=root), \
             mock.patch.object(cli, "_local_clients", return_value=clients), \
             mock.patch("builtins.print") as printed:
            cli._report_nodes(console, {}, "5138")
        return "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)

    def test_shows_install_dir_and_client_source(self):
        text = self._run()
        self.assertIn("安装目录：/data/zww-xugudb/XuguDB", text)
        self.assertIn("xgconsole：/data/zww-xugudb/XuguDB/Server/BIN/xgconsole（安装目录）", text)

    def test_client_from_path_is_marked(self):
        text = self._run(clients=["/usr/local/bin/xgconsole"])
        self.assertIn("（PATH）", text)

    def test_no_server_directory_listing(self):
        """Server/BACKUP、*.trc 的文件统计不该出现在这里。"""
        text = self._run()
        self.assertNotIn("BACKUP", text)
        self.assertNotIn(".trc", text)
        self.assertNotIn("个文件", text)

    def test_missing_client_is_reported(self):
        text = self._run(clients=[])
        self.assertIn("xgconsole：未找到", text)


class TraceLogFalsePositiveTest(unittest.TestCase):
    """3.13.3 查的是 `trace_str like '%Illegal login%'`，结果里必然出现该词。

    之前 `_AUTH_FAILED_HINTS` 含 "illegal login"，于是成功的查询被判成
    「口令或认证失败」，报告写「执行未成功」，但 SQL 其实跑得很好。
    """

    TEXT = (
        "+--------+------------+---------------------+----------------------------+\n"
        "| 节点号 | 跟踪类型   | 跟踪时间            | 跟踪信息                   |\n"
        "+--------+------------+---------------------+----------------------------+\n"
        "| 1      | 3          | 2026-11-20 10:00:00 | Illegal login, user SYSDBA |\n"
        "+--------+------------+---------------------+----------------------------+\n"
        "\n(1 rows)\nUse time:12 ms.\n"
    )

    def test_result_with_illegal_login_is_not_auth_failure(self):
        self.assertFalse(xgcli._auth_failed(self.TEXT))
        self.assertFalse(xgcli._connect_failed(self.TEXT))

    def test_real_connection_error_still_detected(self):
        text = "Connection information error, connection failed."
        self.assertTrue(xgcli._connect_failed(text))
        self.assertFalse(xgcli._auth_failed(text))


class ArgAuditTest(unittest.TestCase):
    """生产环境参数审计。

    「参数收了不用」是这个项目的高频问题（`--timeout`、`log`、`progress`
    都犯过），所以这里既测非法值被拒绝，也测筛选参数真的生效。
    """

    def test_numeric_args_reject_invalid(self):
        """负数/零会让工具静默退化，必须在解析阶段拒绝。"""
        for argv in (["--timeout", "-5"], ["--timeout", "0"],
                     ["--timeout", "abc"], ["--concurrency", "0"],
                     ["--concurrency", "-3"], ["--max-runtime", "-1"],
                     ["--backup-days", "-2"]):
            with self.assertRaises(SystemExit, msg=" ".join(argv)):
                with contextlib.redirect_stderr(io.StringIO()):
                    cli._parse_args(argv)

    def test_zero_allowed_where_documented(self):
        """`--max-runtime 0` 与 `--backup-days 0` 在 help 里有明确含义。"""
        args = cli._parse_args(["--max-runtime", "0", "--backup-days", "0"])
        self.assertEqual(args.max_runtime, 0)
        self.assertEqual(args.backup_days, 0)

    def test_plan_items_respects_only(self):
        """进度板必须按实际计划预列，否则 --only 时一堆项永远停在排队。"""
        items = runner.plan_items(["2.1"], None)
        self.assertEqual([section for section, _ in items], ["2.1"])

    def test_plan_items_respects_skip(self):
        items = runner.plan_items(None, ["2.1"])
        self.assertNotIn("2.1", [section for section, _ in items])
        self.assertGreater(len(items), 1)

    def test_empty_plan_detected(self):
        """同一项同时进 --only 和 --skip 会得到空计划。"""
        self.assertEqual(runner.select_plan(["2.1"], ["2.1"]), [])

    def test_main_refuses_empty_plan(self):
        """空计划必须直接退出，不能生成一份「合计 0 项」的假正常报告。"""
        with mock.patch.object(cli, "_ensure_config"), \
             mock.patch.object(cli, "_load_config", return_value={}), \
             mock.patch.object(cli, "_prepare_output"), \
             mock.patch("builtins.print"):
            code = cli.main(["--demo", "--only", "2.1", "--skip", "2.1"])
        self.assertEqual(code, 2)

    def test_demo_honours_only(self):
        """--demo 也不能把 --only 静默忽略。"""
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch("builtins.print"):
                code = cli.main(["--demo", "--only", "2.1", "--output", raw])
            self.assertEqual(code, 0)
            report = next(Path(raw).glob("*.json"))
            data = json.loads(report.read_text(encoding="utf-8"))
        sections = [item["section"] for item in data["checks"]]
        self.assertEqual(sections, ["2.1"])


class NodeCheckRobustnessTest(unittest.TestCase):
    """`--check-nodes` 在生产机上必须扛得住：目录无权限、多实例、工具自带客户端。"""

    def test_permission_error_does_not_crash(self):
        """目录读不了不能整个崩掉。

        现场：`/opt/dmt-service/xugudb/Server-arm` 属于别的服务账号，
        当前用户 glob 时抛 PermissionError，`--check-nodes` 直接打 traceback 退出。
        """
        with mock.patch.object(Path, "glob",
                               side_effect=PermissionError(13, "Permission denied")), \
             mock.patch.object(shutil, "which", return_value=None):
            try:
                result = cli._local_clients("/opt/dmt-service/xugudb/Server-arm")
            except PermissionError:
                self.fail("无权限目录不应抛异常")
        self.assertIsInstance(result, list)

    def test_bundled_client_is_listed_first(self):
        """工具自带的 xgconsole 要列在最前——巡检本身就是用它连的库。"""
        result = cli._local_clients("")
        self.assertTrue(result, "至少应列出工具自带的 xgconsole")
        self.assertIn("vendor", result[0].replace("\\", "/"))

    def test_bundled_client_marked_as_source(self):
        from xginspect.cli import APP_DIR
        bundled = str(APP_DIR / "vendor" / "xgconsole" / "x86_64" / "xgconsole")
        with mock.patch("builtins.print") as printed:
            cli._print_client("", [bundled])
        text = str(printed.call_args_list[0].args[0])
        self.assertIn("工具自带", text)

    def test_check_nodes_resolves_install_dir_first(self):
        """多实例时必须先解析安装目录，否则会拿第一个实例的目录去查。

        现场 7 个实例都以 -service 结尾，不指定进程号就选了
        `/opt/dmt-service/xugudb/Server-arm`——不是用户要巡检的库。
        """
        calls = []

        def fake_resolve(args):
            calls.append("resolve")

        def fake_report(*args, **kwargs):
            calls.append("report")
            return 0

        with mock.patch.object(cli, "_ensure_config"), \
             mock.patch.object(cli, "_load_config", return_value={}), \
             mock.patch.object(cli, "_prepare_output", return_value=None), \
             mock.patch.object(cli, "_prompt_connection"), \
             mock.patch.object(cli, "_verify_login", return_value=True), \
             mock.patch.object(cli, "_resolve_install_dir", side_effect=fake_resolve), \
             mock.patch.object(cli, "_report_nodes", side_effect=fake_report), \
             mock.patch.object(cli, "sqloverride"), \
             mock.patch.object(cli, "checks"), \
             mock.patch.object(cli, "nodes"), \
             mock.patch.object(cli.xgcli, "XgConsole"), \
             mock.patch("builtins.print"):
            code = cli.main(["--check-nodes"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["resolve", "report"])

    def test_multiple_instances_list_candidates(self):
        """多实例时必须列出 pid 与安装目录，只丢一句「请输入进程号」等于让人盲猜。"""
        args = _args()
        roots = {"11": "/data/A/XuguDB", "22": "/data/B/XuguDB"}
        with mock.patch.object(layout, "service_pids", return_value=["11", "22"]), \
             mock.patch.object(layout, "install_dir_from_pid", side_effect=roots.get), \
             mock.patch.object(sys.stdin, "isatty", return_value=True), \
             mock.patch.object(cli, "_ask", return_value="22"), \
             mock.patch("builtins.print") as printed:
            cli._resolve_install_dir(args)
        text = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("2 个数据库实例", text)
        self.assertIn("/data/A/XuguDB", text)
        self.assertIn("/data/B/XuguDB", text)
        self.assertEqual(args.pid, "22")

    def test_unresolvable_instance_still_listed(self):
        """解析不出目录的实例也要列出来（至少 pid 能填）。"""
        args = _args()
        with mock.patch.object(layout, "service_pids", return_value=["11", "22"]), \
             mock.patch.object(layout, "install_dir_from_pid",
                               side_effect=lambda pid: "/data/A" if pid == "11" else None), \
             mock.patch.object(sys.stdin, "isatty", return_value=True), \
             mock.patch.object(cli, "_ask", return_value="11"), \
             mock.patch("builtins.print") as printed:
            cli._resolve_install_dir(args)
        text = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("未能识别安装目录", text)


class EntryPointTest(unittest.TestCase):
    """入口脚本要兜住未预期异常，别在生产环境甩一屏 traceback。"""

    def test_unexpected_error_is_reported_friendly(self):
        import xugudb_inspect
        with mock.patch.object(xugudb_inspect, "main", side_effect=RuntimeError("boom")), \
             mock.patch("builtins.print") as printed:
            code = xugudb_inspect._run()
        self.assertEqual(code, 3)
        text = " ".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("未预期的错误", text)
        self.assertIn("RuntimeError", text)
        self.assertIn("XGI_DEBUG", text)

    def test_keyboard_interrupt_returns_130(self):
        import xugudb_inspect
        with mock.patch.object(xugudb_inspect, "main", side_effect=KeyboardInterrupt), \
             mock.patch("builtins.print"):
            self.assertEqual(xugudb_inspect._run(), 130)

    def test_normal_exit_passes_through(self):
        import xugudb_inspect
        with mock.patch.object(xugudb_inspect, "main", return_value=0):
            self.assertEqual(xugudb_inspect._run(), 0)
