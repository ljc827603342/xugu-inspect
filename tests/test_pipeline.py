"""端到端测试：样例数据 / 桩控制台 -> 判定 -> 骨架注入 -> docx。"""
import json
import shutil
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path

from xginspect import checks, cli, files, nodes, runner, sqloverride, xgcli
from xginspect.checks import STATUS_INFO, STATUS_OK, STATUS_SKIP, STATUS_WARN
from xginspect.docxgen import Skeleton
from xginspect.report import build_body, toc_entries
from xginspect.xmlbuild import DocBuilder

BASE = Path(__file__).resolve().parent.parent
FIXTURES = BASE / "fixtures" / "demo_outputs.json"
SKELETON = BASE / "assets" / "report_skeleton.docx"


def _norm(sql: str) -> str:
    return " ".join(sql.split()).lower()


class StubConsole:
    """按巡检语句返回 fixtures 输出，替代真实 xgconsole。"""

    def __init__(self, payload):
        self.payload = payload
        self.index = {}
        for check in checks.CHECKS:
            for idx, part in enumerate(check.parts):
                for sql in (part.sql,) + tuple(part.alternatives):
                    self.index[_norm(sql)] = (check.key, idx)
        for idx, (_, sql, alternatives) in enumerate(files.LOG_STEPS):
            for candidate in (sql,) + tuple(alternatives):
                self.index[_norm(candidate)] = ("logs", idx)

    def run(self, sql, timeout=None):
        key = _norm(sql)
        if key not in self.index:
            raise AssertionError(f"未匹配到样例：{sql}")
        check_key, idx = self.index[key]
        return self.payload[check_key]["parts"][idx]["stdout"]


class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(FIXTURES.read_text(encoding="utf-8"))
        cls.report = runner.collect(
            StubConsole(cls.payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"),
        )
        cls.work = BASE / "output" / f"test-{uuid.uuid4().hex[:8]}"
        cls.work.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def test_results_parsed(self):
        by_key = {item.key: item for item in self.report.results}
        self.assertIn("12.8.5", by_key["version"].parts[0].table.rows[0][0])
        self.assertEqual(len(by_key["version"].parts), 3)
        self.assertEqual(len(by_key["objects"].parts), 1)
        self.assertEqual(len(by_key["objects"].parts[0].table.rows), 11)
        storage_parts = next(c for c in checks.CHECKS if c.key == "storage").parts
        self.assertEqual(len(by_key["storage"].parts), len(storage_parts))
        self.assertEqual(len(by_key["memory"].parts), 4)
        self.assertEqual(len(by_key["datafiles"].parts), 2)
        self.assertEqual(by_key["tablespaces"].table.rows, [])

    def test_statuses(self):
        by_key = {item.key: item for item in self.report.results}
        for key in ("version", "objects", "storage", "license", "clusters",
                    "tablespaces", "gstores", "datafiles", "resend"):
            self.assertEqual(by_key[key].status, STATUS_OK, key)
        # 备份文件的时间戳来自仓库，超过 3 天后自然会变成警告，这里只要求不是“未执行”
        self.assertIn(by_key["backup"].status, (STATUS_OK, STATUS_WARN))
        for key in ("object_valid", "sessions"):
            self.assertEqual(by_key[key].status, STATUS_WARN, key)
        # 碎片率偏高属于「可优化」，不是故障
        self.assertEqual(by_key["fragmentation"].status, STATUS_INFO)
        # demo 数据里慢SQL 37 条，超过建议阈值（10），日志检查为「建议」
        self.assertEqual(by_key["logs"].status, STATUS_INFO)

    def test_progress_order_matches_sections(self):
        """进度行的章节号必须和结果一致（曾出现两个 3.9）。

        现在回调有「开始」和「完成」两种事件（elapsed 为 None 表示开始），
        这里只校验「完成」事件——它们才是最终展示的那一行。
        """
        seen = []

        def _collect(message, elapsed=None, section=None):
            if elapsed is not None:
                seen.append(message)

        report = runner.collect(
            StubConsole(self.payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"),
            progress=_collect,
        )
        sections = [line[1:line.index("]")] for line in seen]
        # 进度按章节顺序输出：即使并发执行，也要严格升序且不重不漏
        self.assertEqual(sections, [item.section for item in report.results])
        self.assertEqual(len(sections), len(set(sections)))

    def test_banner_stripped(self):
        license_part = next(p for p in next(i for i in self.report.results if i.key == "license").parts
                            if p.render == "code")
        raw = license_part.table.raw
        self.assertIn("授权类型", raw)
        self.assertNotIn("XuguDB Linux Console", raw)
        self.assertNotIn("Copyright", raw)
        self.assertNotIn("Connect ok", raw)

    def test_sections_renumbered(self):
        by_key = {item.key: item for item in self.report.results}
        self.assertEqual(by_key["license"].section, "2.4")
        expected = {
            "clusters": "3.1", "gstores": "3.2", "params": "3.3", "memory": "3.4",
            "sessions": "3.5", "threads": "3.6", "resend": "3.7", "object_valid": "3.8",
            "fragmentation": "3.9", "tablespaces": "3.10", "datafiles": "3.11",
            "temp_space": "3.12", "logs": "3.13", "access": "3.14", "acls": "3.15",
            "binlog": "3.16", "backup": "3.17",
        }
        for key, section in expected.items():
            self.assertEqual(by_key[key].section, section, key)

    def test_logs_check_present(self):
        logs = next(item for item in self.report.results if item.key == "logs")
        self.assertEqual(logs.section, "3.13")
        # 7 个 SQL 子项 + 核心转储文件
        self.assertEqual(len(logs.parts), 8)
        self.assertEqual(logs.parts[0].label, "错误日志检查")
        # 真实采集路径也必须做列整形：错误码表要有「错误名」、事件表要有「事件说明」
        err_dist = logs.parts[files.IDX_ERR_DIST]
        self.assertIn("错误名", err_dist.table.columns)
        self.assertEqual(err_dist.table.columns[:2], ["错误代码", "错误名"])
        self.assertTrue(err_dist.table.rows[0][0].startswith("E"))
        self.assertIn("事件说明", logs.parts[files.IDX_EVENT].table.columns)

    def test_install_layout_detected(self):
        self.assertFalse(self.report.layout.is_changed)
        self.assertIn("mount.ini", self.report.layout.config_files)
        self.assertTrue(self.report.layout.uses_server_subdir)

    def test_render_docx(self):
        skeleton = Skeleton(SKELETON)
        builder = DocBuilder(skeleton.styles)
        build_body(self.report, builder)
        work = self.work / f"render-{uuid.uuid4().hex[:6]}"
        output = work / "report.docx"
        skeleton.render(builder.xml(), "2026-10-20", output, toc_entries=toc_entries(self.report))
        self.assertTrue(output.exists())
        with zipfile.ZipFile(output) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("巡检结论", document)
        self.assertNotIn("@@BODY@@", document)
        self.assertNotIn("@@DATE@@", document)
        self.assertIn("2026-10-20", document)
        self.assertIn("12.8.5", document)
        self.assertIn("表碎片率检查", document)
        self.assertIn("对象有效性查询", document)
        self.assertIn('rebuild heap', document)
        self.assertIn("企业版本", document)
        self.assertIn("数据文件检查", document)
        self.assertIn("主机与系统环境", document)
        # 三级标题需要显式 ilvl=2 才能编成 2.3.1
        self.assertIn('<w:ilvl w:val="2"/>', document)
        # 默认不要求更新域：打开无提示，目录为预置清单
        with zipfile.ZipFile(output) as zf:
            settings = zf.read("word/settings.xml").decode("utf-8")
        self.assertNotIn("updateFields", settings)
        self.assertNotIn('w:dirty="true"', document)

    def test_render_with_toc_update(self):
        """--toc-update：要求更新域，目录带页码（Word 会提示一次）。"""
        skeleton = Skeleton(SKELETON)
        builder = DocBuilder(skeleton.styles)
        build_body(self.report, builder)
        work = self.work / f"static-{uuid.uuid4().hex[:6]}"
        output = work / "report.docx"
        skeleton.render(builder.xml(), "2026-10-20", output,
                        toc_entries=toc_entries(self.report), update_toc=True)
        with zipfile.ZipFile(output) as zf:
            settings = zf.read("word/settings.xml").decode("utf-8")
            document = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("updateFields", settings)
        self.assertNotIn('w:dirty="true"', document)
        self.assertIn("分项检查结论", document)
        # 目录内容预置为实际章节，打开即可读
        self.assertIn("分项检查结论", document)

    def test_json_export_contains_parts(self):
        target = self.work / f"export-{uuid.uuid4().hex[:6]}.json"
        cli._write_json(self.report, target)
        payload = json.loads(target.read_text(encoding="utf-8"))
        storage = next(item for item in payload["checks"] if item["section"] == "2.3")
        storage_parts = next(c for c in checks.CHECKS if c.key == "storage").parts
        self.assertEqual(len(storage["parts"]), len(storage_parts))
        self.assertEqual(storage["parts"][0]["label"], "整库存储")
        self.assertIn("rows", storage["parts"][0])
        self.assertIn("mount.ini", payload["install"]["config_files"])
        self.assertEqual(payload["install"]["changed_paths"], [])

    def test_xml_escaping(self):
        skeleton = Skeleton(SKELETON)
        builder = DocBuilder(skeleton.styles)
        builder.paragraph("A & B <tag> \"quoted\"")
        xml = builder.xml()
        self.assertIn("&amp;", xml)
        self.assertIn("&lt;tag&gt;", xml)


class RunnerFailureTest(unittest.TestCase):
    def test_console_error_aborts_when_nothing_runs(self):
        class Failing:
            def run(self, sql, timeout=None):
                raise xgcli.ConsoleError("boom")

        with self.assertRaises(xgcli.ConsoleError):
            runner.collect(Failing(), "127.0.0.1", "5138", "SYSDBA")

    def test_partial_failure_marks_skip(self):
        """部分子项失败要计入「未执行」，不能一边写「执行未成功」一边判正常。

        现场：3.13 的跟踪日志子项因连接失败没执行，报告里明确写着「执行未成功」，
        但等级说明表的「未执行」是 0——读者无法判断这一项到底查没查。
        """
        payload = json.loads(FIXTURES.read_text(encoding="utf-8"))
        stub = StubConsole(payload)

        class Partial:
            def run(self, sql, timeout=None):
                if "build_time" in sql.lower():
                    raise xgcli.ConsoleError("权限不足")
                return stub.run(sql)

        report = runner.collect(Partial(), "127.0.0.1", "5138", "SYSDBA")
        version = next(item for item in report.results if item.key == "version")
        self.assertEqual(version.status, STATUS_SKIP)
        self.assertIn("部分子项未执行", version.analysis)
        self.assertIn("权限不足", version.analysis)

    def test_demo_report_covers_all_checks(self):
        report = runner.collect_demo(FIXTURES, "127.0.0.1", "5138", "SYSDBA")
        self.assertEqual(len(report.results), len(checks.CHECKS) + len(files.FILE_CHECKS) + 1)
        by_key = {item.key: item for item in report.results}
        for check in checks.CHECKS:
            self.assertEqual(len(by_key[check.key].parts), len(check.parts), check.key)


class RunLoggerTest(unittest.TestCase):
    """执行日志默认开启，必须真的落盘且格式可读。"""

    def test_writes_all_levels(self):
        import tempfile
        from xginspect.logger import RunLogger
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            log = RunLogger(path)
            log.info("开始巡检")
            log.sql("3.1", "集群节点信息", "show clusters;", 0.12, 512, "解析 3行5列/exact")
            log.judge("3.1", "集群节点运行状态", "ok", "各节点状态正常")
            log.warn("节点 X 未执行")
            log.close()
            text = path.read_text(encoding="utf-8")
        self.assertIn("[INFO ]", text)
        self.assertIn("[SQL  ]", text)
        self.assertIn("[JUDGE]", text)
        self.assertIn("[WARN ]", text)
        self.assertIn("show clusters;", text)
        self.assertIn("→ ok", text)

    def test_disabled_when_no_path(self):
        from xginspect.logger import NullLogger
        log = NullLogger()
        log.info("不会报错")
        self.assertFalse(log.enabled)


class NoticeTest(unittest.TestCase):
    """降级说明要在巡检结束后统一输出，并标明是本机还是哪个节点。"""

    def tearDown(self):
        nodes._STDIN_FALLBACK.clear()

    def _payload(self):
        return json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))

    def test_local_fallback_notice(self):
        class FallbackConsole(StubConsole):
            password_via_stdin = False
            stdin_fallback_reason = "未从标准输入读取口令（把口令当 SQL 执行了），触发输出：错误代码：E1"

        report = runner.collect(FallbackConsole(self._payload()), "203.0.113.150", "15198",
                                "SYSDBA", install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=1, stdin_password=True)
        self.assertTrue(report.notices, "应记录一条降级说明")
        text = report.notices[0]
        self.assertIn("本机控制台", text)
        self.assertIn("203.0.113.150", text)
        self.assertIn("E1", text)

    def test_remote_stdin_fallback_notice_names_node(self):
        nodes._STDIN_FALLBACK.add("203.0.113.151")
        report = runner.collect(StubConsole(self._payload()), "203.0.113.150", "15198",
                                "SYSDBA", install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=1, remote_stdin=True)
        joined = "\n".join(report.notices)
        self.assertIn("203.0.113.151", joined)
        self.assertIn("sh -s", joined)

    def test_no_notice_when_nothing_degraded(self):
        report = runner.collect(StubConsole(self._payload()), "203.0.113.150", "15198",
                                "SYSDBA", install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=1)
        self.assertEqual(report.notices, [])


class SingleCheckFailureTest(unittest.TestCase):
    """单项判定异常只能影响这一项，不能中断整轮。

    换版本后列数、字段名变动时最容易触发；之前会让整轮中断、连报告都没有。
    """

    def setUp(self):
        self.target = next(c for c in checks.CHECKS if c.key == "sessions")
        self.original = self.target.evaluate

    def tearDown(self):
        self.target.evaluate = self.original

    def test_exception_is_contained(self):
        def boom(tables, shared=None):
            raise IndexError("list index out of range")
        self.target.evaluate = boom

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
                                install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=1)

        self.assertEqual(len(report.results), 21, "报告结构必须完整")
        bad = next(r for r in report.results if r.section == self.target.section)
        self.assertEqual(bad.status, "fail")
        self.assertIn("执行异常", bad.analysis)
        self.assertIn("IndexError", bad.analysis)
        # 其余项照常得出结论
        others = [r for r in report.results if r.section != self.target.section]
        self.assertTrue(all(r.status != "fail" for r in others),
                        "其它项不该被带成失败")

    def test_exception_in_concurrent_mode(self):
        """并发路径走的是同一个包装，单独确认 future.result() 不会抛。"""
        def boom(tables, shared=None):
            raise ValueError("列数不符")
        self.target.evaluate = boom

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
                                install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=4)
        self.assertEqual(len(report.results), 21)


class MaxRuntimeTest(unittest.TestCase):
    """超过总时长上限要中止后续检查，但仍产出完整结构的报告。"""

    def test_timed_out_items_are_skipped(self):
        import time as _time

        class SlowConsole(StubConsole):
            def run(self, sql, timeout=None):
                _time.sleep(0.05)
                return super().run(sql, timeout)

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(
            SlowConsole(payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"),
            concurrency=1, max_runtime=1)

        self.assertEqual(len(report.results), 21, "报告结构必须完整，不能少项")
        skipped = [r for r in report.results if "超过总时长上限" in r.analysis]
        self.assertTrue(skipped, "应该有用时超限被跳过的项")
        for item in skipped:
            self.assertEqual(item.status, "skip")
            self.assertTrue(item.analysis.startswith("未执行："))

    def test_zero_means_no_limit(self):
        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(
            StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"),
            concurrency=1, max_runtime=0)
        self.assertFalse([r for r in report.results if "超过总时长上限" in r.analysis])


class LogCoverageTest(unittest.TestCase):
    """执行日志必须覆盖全部检查项，不能漏掉日志类与文件类。"""

    def test_every_check_writes_judge_line(self):
        import tempfile
        from xginspect.logger import RunLogger

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            log = RunLogger(path)
            report = runner.collect(
                StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
                install_dir=str(BASE / "fixtures" / "install"),
                log=log, concurrency=1)
            log.close()
            text = path.read_text(encoding="utf-8")

        judges = [line for line in text.splitlines() if "[JUDGE]" in line]
        self.assertEqual(len(judges), len(report.results))
        self.assertEqual(len(judges), 21, "21 个检查项都要有判定行")
        # 日志类与文件类曾经整段缺失，单独盯一下
        self.assertTrue(any(f" {files.LOG_SECTION} " in line for line in judges),
                        "日志检查缺判定行")
        for fc in files.FILE_CHECKS:
            self.assertTrue(any(f" {fc.section} " in line for line in judges),
                            f"{fc.section} 缺判定行")

    def test_log_reflects_shaped_table(self):
        """3.9 的 PL/SQL 输出要靠 transform 才成形，日志不能写成 0行0列。"""
        import tempfile
        from xginspect.logger import RunLogger

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            log = RunLogger(path)
            runner.collect(StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
                           install_dir=str(BASE / "fixtures" / "install"),
                           log=log, concurrency=1)
            log.close()
            text = path.read_text(encoding="utf-8")

        lines = [line for line in text.splitlines()
                 if "[SQL  ]" in line and " 3.9." in line]
        self.assertTrue(lines, "3.9 应有执行日志")
        self.assertNotIn("0行0列", lines[0], f"日志应反映整形后的结果：{lines[0]}")

    def test_startup_records_delivery_mode(self):
        import tempfile
        from xginspect.logger import RunLogger

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.log"
            log = RunLogger(path)
            runner.collect(StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
                           install_dir=str(BASE / "fixtures" / "install"),
                           log=log, concurrency=1, remote_stdin=True,
                           stdin_password=True)
            log.close()
            text = path.read_text(encoding="utf-8")
        self.assertIn("口令传递：标准输入", text)
        self.assertIn("远程执行：标准输入 sh -s", text)


class TableLimitTest(unittest.TestCase):
    """HTML 与 docx 的明细行数上限必须是同一个常量。

    htmlgen 原来自己写了个 limit=100，改 ROW_EXPORT_LIMIT 时 HTML 不会跟着变，
    两份报告的截断行为就会不一致。
    """

    def test_html_uses_report_constant(self):
        from xginspect import htmlgen, report
        self.assertEqual(htmlgen._table_html.__defaults__[0], report.ROW_EXPORT_LIMIT)


class TimeoutForTest(unittest.TestCase):
    """超时按语句类型分级，`--timeout` 显式指定时覆盖分级。"""

    def _t(self, sql, override=None):
        from xginspect.runner import _timeout_for
        return _timeout_for(sql, override)

    def test_show_is_fast(self):
        self.assertEqual(self._t("show version;"), 15)

    def test_normal_query(self):
        self.assertEqual(self._t("select * from sys_databases;"), 60)

    def test_plsql_is_slowest(self):
        self.assertEqual(self._t("declare begin null; end;"), 180)

    def test_slow_sql_aggregate_gets_60(self):
        """慢SQL 现在带 6 个月过滤 + 去 join，正常秒级返回。

        兜底语句可能很慢，但也不能拖到 180 秒——现场那次超时让总耗时
        从 27s 涨到 227s。给 60 秒，失败就明确报「未执行」。
        """
        sql = ("select nodeid, db_name, user_name, count(1) "
               "from sys_all_slowsql_log where ex_time >= add_months(now(), -6) "
               "group by nodeid, db_name, user_name;")
        self.assertEqual(self._t(sql), 60)

    def test_override_wins(self):
        """--timeout 显式指定时不再按类型分级。

        之前 `--timeout` 收了却没用，设成 300 也还是 60。
        """
        self.assertEqual(self._t("select 1;", 300), 300)
        self.assertEqual(self._t("show version;", 5), 5)


class LogSectionLoggingTest(unittest.TestCase):
    """3.13 的每条 SQL 都要写进运行日志。

    现场排查「慢 SQL 检查为什么没执行」时，日志里只有一条 JUDGE、
    七条 SQL 一条记录都没有——`_build_logs` 收了 log 参数却没传给
    `_collect_part`，全部走了 NullLogger。
    """

    def test_log_steps_are_recorded(self):
        import json
        from unittest import mock
        from xginspect import runner, files
        from tests.test_pipeline import StubConsole

        payload = json.loads((BASE / "fixtures" / "demo_outputs.json")
                             .read_text(encoding="utf-8"))
        console = StubConsole(payload)
        env = files.Env(layout=__import__("xginspect.layout", fromlist=["x"]).inspect(
            str(BASE / "fixtures" / "install")))
        log = mock.Mock()

        with mock.patch.object(files, "_trace_table",
                               return_value=(files.TableData(parsed=True), 0, [])):
            runner._build_logs(console, env, log=log)

        self.assertEqual(log.sql.call_count, len(files.LOG_STEPS),
                         "3.13 的每条 SQL 都应记录到日志")
        sections = {call.args[0] for call in log.sql.call_args_list}
        self.assertEqual(sections, {files.LOG_SECTION})


class SummaryAlertTest(unittest.TestCase):
    """总体结论要把系统层面的告警带出来。

    4 主机与系统环境 不属于 21 个检查项，不计入合计；若结论里不提，
    oom 这类「数据库进程可能被杀」的信号就会被漏看。
    """

    @staticmethod
    def _report(host_items):
        from datetime import datetime
        from xginspect.report import Report
        return Report(host="h", port="15198", user="SYSDBA",
                      generated_at=datetime.now(), version_text="",
                      results=[], host_info=host_items)

    def test_alert_appended(self):
        from xginspect.report import _summary
        from xginspect.host import HostItem
        text = _summary(self._report([HostItem("操作系统日志", "oom：1 条", alert="发现 oom 记录")]))
        self.assertIn("另需注意", text)
        self.assertIn("发现 oom 记录", text)

    def test_no_good_status_claim_when_alert(self):
        from xginspect.report import _summary
        from xginspect.host import HostItem
        text = _summary(self._report([HostItem("操作系统日志", "oom：1 条", alert="发现 oom 记录")]))
        self.assertNotIn("整体运行状态良好", text, "有告警时不该说整体良好")

    def test_no_alert_keeps_original(self):
        from xginspect.report import _summary
        from xginspect.host import HostItem
        text = _summary(self._report([HostItem("操作系统日志", "failed：0 条")]))
        self.assertIn("0/21", text)
        self.assertNotIn("整体运行状态良好", text)


class StatusColorTest(unittest.TestCase):
    """分项结论表放的是中文标签，颜色映射必须认这些标签。"""

    def test_status_colors_cover_labels(self):
        from xginspect.checks import STATUS_LABEL
        from xginspect.xmlbuild import STATUS_COLOR
        for label in STATUS_LABEL.values():
            self.assertIn(label, STATUS_COLOR, f"缺少「{label}」的颜色定义")

    def test_all_four_levels_have_distinct_colors(self):
        from xginspect.xmlbuild import STATUS_COLOR
        colors = {label: STATUS_COLOR[label] for label in ("正常", "建议", "警告", "异常")}
        self.assertEqual(len(set(colors.values())), 4, f"颜色重复：{colors}")


class DetailExportTest(unittest.TestCase):
    """超过 100 行的明细要导出 CSV，报告里只留前 100 行。"""

    def test_export_csv(self):
        import csv
        from xginspect import report as report_mod

        from xginspect.parser import TableData
        table = TableData(columns=["节点", "内容"],
                          rows=[[f"198.51.100.{i}", "x"] for i in range(150)], parsed=True)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = report_mod._export_csv(Path(tmp), "3.13", "错误日志检查", table)
            self.assertIsNotNone(path)
            with path.open(encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
        self.assertEqual(rows[0], ["节点", "内容"])
        self.assertEqual(len(rows) - 1, 150)   # 表头之外全量导出

    def test_limit_constant(self):
        from xginspect import report as report_mod
        self.assertEqual(report_mod.ROW_EXPORT_LIMIT, 100)


class ConcurrencyTest(unittest.TestCase):
    """并发采集必须保证结果完整、无重复、顺序正确。"""

    def test_concurrent_collect_completes(self):
        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(
            StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"), concurrency=4)
        sections = [item.section for item in report.results]
        self.assertEqual(len(sections), 21)
        self.assertEqual(len(sections), len(set(sections)), "章节不应重复")
        self.assertEqual(sections, sorted(sections, key=runner._section_key))

    def test_serial_mode_still_works(self):
        payload = json.loads((BASE / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
        report = runner.collect(
            StubConsole(payload), "192.0.2.21", "5138", "SYSDBA",
            install_dir=str(BASE / "fixtures" / "install"), concurrency=1)
        self.assertEqual(len(report.results), 21)

    def test_concurrency_clamped_to_max(self):
        from xginspect import runner as r
        self.assertEqual(r.MAX_CONCURRENCY, 8)
        self.assertEqual(r.DEFAULT_CONCURRENCY, 4)


class PlanSelectTest(unittest.TestCase):
    """--only / --skip 要自动补齐被依赖的检查项。"""

    def test_only_brings_dependency(self):
        """3.4 → 3.3 → 2.1，依赖要按传递闭包展开。"""
        sections = [item[0] for item in runner.select_plan(only=["3.4"])]
        self.assertEqual(sections, ["2.1", "3.3", "3.4"])

    def test_only_param_brings_version(self):
        """3.3 的 12.10.13 规则依赖 2.1 的内核版本号，缺了会静默失效。"""
        sections = [item[0] for item in runner.select_plan(only=["3.3"])]
        self.assertEqual(sections, ["2.1", "3.3"])

    def test_dependency_is_transitive(self):
        for token, expected in (("3.4", ["2.1", "3.3", "3.4"]),
                                ("3.13", ["3.1", "3.13"]),
                                ("3.17", ["3.1", "3.17"])):
            sections = [item[0] for item in runner.select_plan(only=[token])]
            self.assertEqual(sections, expected, token)

    def test_only_cluster_dependency(self):
        sections = [item[0] for item in runner.select_plan(only=["3.17"])]
        self.assertEqual(sections, ["3.1", "3.17"])

    def test_skip_removes_only_listed(self):
        sections = [item[0] for item in runner.select_plan(skip=["3.9", "3.11"])]
        self.assertNotIn("3.9", sections)
        self.assertNotIn("3.11", sections)
        self.assertIn("3.10", sections)

    def test_default_is_full_plan(self):
        self.assertEqual(len(runner.select_plan()), 21)


class ThresholdTest(unittest.TestCase):
    """阈值可被配置覆盖，非法值忽略。"""

    def tearDown(self):
        from xginspect import checks as c
        c.apply_thresholds({"TRANS_GAP_WARN": 100, "FRAGMENT_RATE_WARN": 50})

    def test_apply_override(self):
        from xginspect import checks as c
        applied = c.apply_thresholds({"TRANS_GAP_WARN": 200})
        self.assertIn("TRANS_GAP_WARN", applied)
        self.assertEqual(c.TRANS_GAP_WARN, 200)

    def test_invalid_value_ignored(self):
        from xginspect import checks as c
        applied = c.apply_thresholds({"TRANS_GAP_WARN": "abc"})
        self.assertEqual(applied, [])
        self.assertEqual(c.TRANS_GAP_WARN, 100)

    def test_empty_string_ignored(self):
        from xginspect import checks as c
        self.assertEqual(c.apply_thresholds({"TRANS_GAP_WARN": ""}), [])


class NoDuplicateDefinitionTest(unittest.TestCase):
    """同名函数被定义两次时，Python 会静默用后者——曾导致改动「不生效」。"""

    def test_modules_have_no_duplicate_functions(self):
        import ast
        import inspect
        from xginspect import checks, cli, files, layout, nodes, report, runner

        for module in (checks, cli, files, layout, nodes, report, runner):
            tree = ast.parse(inspect.getsource(module))
            names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
            dupes = sorted({n for n in names if names.count(n) > 1})
            self.assertEqual(dupes, [], f"{module.__name__} 存在重复定义: {dupes}")


class SqlOverrideTest(unittest.TestCase):
    """运维改 SQL 的覆盖机制：只改要改的，改错了能回退。"""

    def setUp(self):
        self.backup = [(c, i, part.sql, part.alternatives)
                       for c in checks.CHECKS for i, part in enumerate(c.parts)]
        self.steps_backup = files.LOG_STEPS

    def tearDown(self):
        for check, index, sql, alts in self.backup:
            check.parts[index].sql = sql
            check.parts[index].alternatives = alts
        files.LOG_STEPS = self.steps_backup

    def test_dump_covers_all_parts(self):
        payload = sqloverride.dump()
        total = sum(len(c.parts) for c in checks.CHECKS) + len(files.LOG_STEPS)
        self.assertEqual(len(payload) - 1, total)

    def test_load_accepts_string_and_object(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "o.json"
            path.write_text(json.dumps({
                "_说明": "x",
                "2.1.1": "show version",
                "2.1.2": {"SQL": "show build_time;"},
            }, ensure_ascii=False), encoding="utf-8")
            loaded = sqloverride.load(path)
        self.assertEqual(loaded["2.1.1"], "show version")
        self.assertEqual(loaded["2.1.2"], "show build_time;")

    def test_load_rejects_broken_json(self):
        """非 JSON 格式必须报错，不能静默返回空。

        现场把覆盖文件写成 `3.4.4: 'select ...'` 这种形式，程序静默跳过，
        用户以为「提示丢了」，实际是文件根本没被解析。
        """
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "o.json"
            path.write_text("3.4.4: 'select 1'", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                sqloverride.load(path)
        message = str(ctx.exception)
        self.assertIn("不是合法的 JSON", message)
        self.assertIn("正确格式", message)

    def test_load_rejects_non_object(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "o.json"
            path.write_text('["a", "b"]', encoding="utf-8")
            with self.assertRaises(ValueError):
                sqloverride.load(path)

    def test_apply_moves_default_to_alternatives(self):
        clusters = next(c for c in checks.CHECKS if c.key == "clusters")
        original = clusters.parts[2].sql
        applied = sqloverride.apply({"3.1.3": "select 1 as \"事务号差\" from dual"})
        self.assertIn("3.1.3", applied)
        self.assertEqual(clusters.parts[2].sql, 'select 1 as "事务号差" from dual')
        self.assertEqual(clusters.parts[2].alternatives[0], original)


class _BrokenConsole:
    """模拟密码错误/连不上：每条查询都返回连接失败文本。"""

    app_dir = None

    def run(self, sql, timeout=None):
        return "Connection information error, connection failed."


class AllQueriesFailTest(unittest.TestCase):
    def test_abort_instead_of_empty_report(self):
        with self.assertRaises(xgcli.ConsoleError):
            runner.collect(_BrokenConsole(), "127.0.0.1", "5138", "SYSDBA",
                           install_dir=str(BASE / "fixtures" / "install"))


class HtmlTableLayoutTest(unittest.TestCase):
    """HTML 报告的宽表格不能撑破页面。

    现场：3.1 集群节点表有 15 列，`table{width:100%}` 配 `th{white-space:nowrap}`
    直接溢出 1180px 容器，右侧列被裁掉。修法是每张表套一个 `.table-scroll`
    横向滚动容器——表格本身该多宽就多宽，溢出交给容器滚。
    """

    def _render(self, columns, rows):
        from datetime import datetime

        from xginspect import htmlgen
        from xginspect.parser import TableData
        from xginspect.report import CheckResult, PartResult, Report

        table = TableData(columns=columns, rows=rows, parsed=True)
        item = CheckResult(key="k", section="3.1", title="宽表", description="",
                           status=STATUS_OK, analysis="说明",
                           parts=[PartResult(sql="select 1", table=table)])
        report_obj = Report(host="h", port="15198", user="SYSDBA",
                            generated_at=datetime.now(), version_text="",
                            results=[item], host_info=[])
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        out = Path(folder) / "r.html"
        htmlgen.render_html(report_obj, out)
        return out.read_text(encoding="utf-8")

    def test_wide_table_is_wrapped_in_scroll_container(self):
        columns = [f"COL_{i}" for i in range(15)]
        html = self._render(columns, [["203.0.113.150"] + ["x"] * 14])
        self.assertIn('<div class="table-scroll"><table>', html)
        # 所有表格都要包，不能漏——漏一张就还会撑破页面
        self.assertEqual(html.count("<table>"),
                         html.count('<div class="table-scroll"><table>'))

    def test_css_allows_horizontal_scroll(self):
        from xginspect.htmlgen import CSS
        self.assertIn("overflow-x: auto", CSS)
        self.assertIn(".table-scroll", CSS)

    def test_css_no_forced_break(self):
        """`break-all` / `anywhere` 都会把 IP 切成两行，必须用 break-word。

        anywhere 的断点参与最小宽度计算，列被压窄后 IP 照样断；
        break-word 只在放不下时才断，列宽按最长单词撑开。
        """
        from xginspect.htmlgen import CSS
        self.assertNotIn("word-break: break-all", CSS)
        self.assertNotIn("overflow-wrap: anywhere", CSS)
        self.assertIn("overflow-wrap: break-word", CSS)

    def test_unparsed_table_is_not_wrapped(self):
        """未解析的输出走 <pre>，不该套表格容器（会多出一条滚动条）。"""
        from xginspect import htmlgen
        from xginspect.parser import TableData
        html = htmlgen._table_html(TableData(parsed=False, raw="原始输出"))
        self.assertNotIn("table-scroll", html)
        self.assertIn("<pre>", html)


class LogPartialFailureTest(unittest.TestCase):
    """3.13 的日志分支不走 _judge，之前部分子项失败仍判「正常」。"""

    def test_trace_failure_marks_skip(self):
        payload = json.loads(FIXTURES.read_text(encoding="utf-8"))
        stub = StubConsole(payload)

        class TraceFail:
            def run(self, sql, timeout=None):
                if "sys_all_trace_log" in sql:
                    raise xgcli.ConsoleError("权限不足")
                return stub.run(sql)

        report = runner.collect(TraceFail(), "127.0.0.1", "5138", "SYSDBA",
                                install_dir=str(BASE / "fixtures" / "install"),
                                concurrency=1)
        logs = next(x for x in report.results if x.section == "3.13")
        self.assertEqual(logs.status, STATUS_SKIP)
        self.assertIn("部分子项未执行", logs.analysis)
        self.assertIn("权限不足", logs.analysis)


class TableTransposeTest(unittest.TestCase):
    """宽表转置：列多行少时行列互换，避免每列被压到放不下内容。"""

    def test_wide_table_is_transposed(self):
        from xginspect.report import _transpose_if_wide

        columns = [f"C{i}" for i in range(16)]
        rows = [[str(r * 100 + i) for i in range(16)] for r in range(3)]
        cols, data, note = _transpose_if_wide(columns, rows)
        self.assertEqual(len(cols), 4)      # 属性 + 3 行
        self.assertEqual(len(data), 16)     # 原 16 列 -> 16 行
        self.assertEqual(cols[0], "属性")
        self.assertEqual(data[0][0], "C0")
        self.assertIn("上表已转置", note)

    def test_narrow_table_kept(self):
        from xginspect.report import _transpose_if_wide

        cases = (
            (["库名", "存储(GB)"], [["A", "1"]]),                    # 2 列
            ([f"C{i}" for i in range(6)], [["x"] * 6] * 2),          # 6 列，不到阈值
            ([f"C{i}" for i in range(8)], [["x"] * 8] * 6),          # 行太多，转完还是宽表
        )
        for columns, rows in cases:
            cols, data, note = _transpose_if_wide(columns, rows)
            self.assertEqual(cols, columns, columns[:2])
            self.assertEqual(data, rows)
            self.assertEqual(note, "")

    def test_force_transpose_overrides_row_limit(self):
        """3.4.1/3.4.2 行数超过自动阈值，但横排列名会被挤成竖排单字，需强制转置。"""
        from xginspect.report import _transpose_if_wide

        columns = [f"C{i}" for i in range(11)]
        rows = [[str(r * 100 + i) for i in range(11)] for r in range(10)]
        # 自动规则：行 10 > 4，不转置
        cols, data, note = _transpose_if_wide(columns, rows)
        self.assertEqual(len(cols), 11)
        self.assertEqual(note, "")
        # 强制：11 列 -> 11 行，表头变成 10 行的首列值
        cols, data, note = _transpose_if_wide(columns, rows, force=True)
        self.assertEqual(len(cols), 11)     # 属性 + 10 行
        self.assertEqual(len(data), 11)     # 原 11 列 -> 11 行
        self.assertEqual(cols[0], "属性")
        self.assertIn("上表已转置", note)

    def test_force_transpose_keeps_narrow_table(self):
        """只有 1-2 列的表强行转置没有意义。"""
        from xginspect.report import _transpose_if_wide
        cols, data, note = _transpose_if_wide(["A", "B"], [["1", "2"]], force=True)
        self.assertEqual(cols, ["A", "B"])
        self.assertEqual(note, "")

    def test_single_cell_becomes_text(self):
        """1 列 1 行不值得画表格。"""
        from unittest import mock

        from xginspect.parser import TableData
        from xginspect.report import _render_rows

        builder = mock.Mock()
        _render_rows(builder, TableData(columns=["版本"], rows=[["V11"]], parsed=True))
        builder.table.assert_not_called()
        self.assertIn("版本：V11", builder.paragraph.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
