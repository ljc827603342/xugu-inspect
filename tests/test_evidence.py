"""巡检结论必须有证据；所有外部边界都使用临时目录或替身。"""
import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from xginspect import checks, cli, files, host, htmlgen, layout, parser, report, runner, sqloverride, xgcli


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def result(self, section="2.1", key="version", parts=()):
        return report.CheckResult(key, section, "测试", "", "ok", "", list(parts))

    def make_report(self, results, address="host-a", port="5138"):
        return report.Report(address, port, "reader", datetime.now(), "", results)

    def judge(self, section, output):
        item = next(c for c in checks.CHECKS if c.section == section)
        result = runner._new_result(item)
        console = mock.Mock(timeout_override=None)
        console.run.return_value = output
        result.parts = [runner._collect_part(console, p) for p in item.parts]
        runner._judge(item, result)
        return result.status

    def test_no_response_is_not_zero_rows(self):
        for section in ("3.8", "3.10"):
            for text in ("", "   ", "XuguDB Linux Console", "Use time: 1 ms.", "(1 row)"):
                with self.subTest(section=section, text=text):
                    self.assertEqual(self.judge(section, text), "skip")

    def test_zero_rows_and_real_media_error_controls(self):
        for section in ("3.8", "3.10"):
            self.assertEqual(self.judge(section, "(0 rows)"), "ok")
        self.assertEqual(self.judge("3.10", "+---+\n| MEDIA_ERROR |\n+---+\n| 1 |\n+---+"), "fail")

    def backup(self, remote=False):
        (self.root / "Server" / "BACKUP").mkdir(parents=True, exist_ok=True)
        return files.Env(layout=layout.inspect(str(self.root)), port="5138",
                         node_hosts=["db-b"] if remote else [])

    def test_only_nonempty_backup_candidates_count(self):
        env = self.backup()
        folder = self.root / "Server" / "BACKUP"
        for name, data in [("说明.txt", b""), ("notes.txt", b"guide"), ("empty.exp", b"")]:
            (folder / name).write_bytes(data)
            with self.subTest(name=name):
                self.assertEqual(files.evaluate_backup([], env)[0], "warn")
        (folder / "full.EXP").write_bytes(b"sample")
        status, detail, table = files.evaluate_backup([], env)
        self.assertEqual(status, "ok")
        self.assertEqual(len(table.rows), 1)
        self.assertIn("恢复", detail)

    def test_remote_ambiguous_instance_not_guessed(self):
        env = self.backup(True)
        with mock.patch.object(files.nodes, "local_addresses", return_value=set()), \
             mock.patch.object(files.nodes, "ssh_ready", return_value=True), \
             mock.patch.object(files.nodes, "remote_install_dir", return_value=None), \
             mock.patch.object(files.nodes, "remote_candidates", return_value=["/a", "/b"]), \
             mock.patch.object(files.nodes, "remote_files") as listings:
            status, detail, _ = files.evaluate_backup([], env)
        self.assertNotEqual(status, "ok")
        self.assertIn("--node-dirs", detail)
        listings.assert_not_called()

    def test_remote_unknown_time_not_recent(self):
        env = self.backup(True)
        env.node_dirs = {"db-b": "/db"}
        with mock.patch.object(files.nodes, "local_addresses", return_value=set()), \
             mock.patch.object(files.nodes, "ssh_ready", return_value=True), \
             mock.patch.object(files.nodes, "remote_server_dir", return_value="/db/Server"), \
             mock.patch.object(files.nodes, "remote_files", return_value=[("full.exp", "9", "?")]):
            self.assertNotEqual(files.evaluate_backup([], env)[0], "ok")

    def test_memory_uses_config_and_handles_zero(self):
        with mock.patch.object(checks, "HOST_MEM_WARN", 70):
            for n in (20, 0):
                with self.subTest(available=n), mock.patch.object(
                        host, "_read", return_value="MemTotal: 100 kB\nMemAvailable: %d kB" % n):
                    self.assertIn("70%", host._memory().alert)

    def test_disk_uses_installation_filesystem(self):
        def df(argv):
            if str(self.root.resolve()) in argv:
                return "Filesystem Size Used Avail Use% Mounted on\n/dev/db 100G 80G 20G 80% /db volume"
            return "Filesystem Size Used Avail Use% Mounted on\n" + "\n".join(
                "/dev/r%d 100G 1G 99G 1%% /r%d" % (i, i) for i in range(4)) + "\n/dev/db 100G 80G 20G 80% /db"
        with mock.patch.object(checks, "HOST_DISK_WARN", 70), mock.patch.object(host, "_run", side_effect=df):
            item = host._disk(self.root)
        self.assertIn("/db volume", item.alert)
        self.assertIn("70%", item.alert)

    def test_csv_two_parts_two_runs_keep_all_data(self):
        for batch in ("first", "next"):
            parts = [report.PartResult(label="子项", table=parser.TableData(
                columns=["id"], rows=[[batch + p]] * 101, parsed=True)) for p in ("A", "B")]
            builder = mock.Mock()
            report.build_body(self.make_report([self.result("3.8", "invalid", parts)]), builder,
                              output_dir=self.root)
        paths = list(self.root.glob("*.csv"))
        self.assertEqual(len(paths), 4)
        values = set()
        for p in paths:
            with p.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 102)
            values.add(rows[-1][0])
        self.assertEqual(values, {"firstA", "firstB", "nextA", "nextB"})

    def test_report_coverage_controls(self):
        partial = self.make_report([self.result()])
        self.assertNotIn("整体运行状态良好", report._summary(partial))
        self.assertIn("1/21", report._summary(partial))
        self.assertNotIn("均正常", report._summary(self.make_report([])))
        full = self.make_report([self.result(s) for s in runner.known_sections()])
        self.assertIn("整体运行状态良好", report._summary(full))

    def run_cli(self, console, args, **kw):
        with mock.patch.object(cli, "APP_DIR", self.root), \
             mock.patch.object(cli, "_resolve_install_dir"), \
             mock.patch.object(cli.xgcli, "XgConsole", return_value=console), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = cli.main(["--host", kw.get("address", "host-a"), "--port", kw.get("port", "5138"),
                           "--user", "reader", "--password", "fixture", "--output", str(self.root)] + args)
        return rc, stdout.getvalue()

    def test_preflight_requires_scalar_and_preserves_error(self):
        console = mock.Mock()
        console.run.return_value = "SQL>show version;\nXuguDB 12.8.5"
        for raw, code in (("1", 0), ("+---+\n| 1 |\n+---+\n| 1 |\n+---+", 0),
                          ("SQL>select 1", 2), ("ERROR: unavailable", 2), ("2", 2)):
            with self.subTest(raw=raw):
                console.preflight.return_value = raw
                rc, msg = self.run_cli(console, ["--check"])
                self.assertEqual(rc, code)
                self.assertEqual("连接成功" in msg, code == 0)
        console.preflight.side_effect = xgcli.ConsoleError("客户端不可用")
        rc, msg = self.run_cli(console, ["--check"])
        self.assertEqual(rc, 2)
        self.assertIn("客户端不可用", msg)

    def test_baseline_is_bound_to_endpoint(self):
        console = mock.Mock()
        console.run.return_value = "SQL>show version;\nXuguDB 12.8.5"
        out = []
        def snapshot(_console, address, port, *args, **kwargs):
            data = parser.TableData(columns=["NODEID", "TARG_NAME", "TARG_VALUE"],
                                    rows=[["1", "RESEND", "5"]], parsed=True)
            return self.make_report([self.result("3.7", "resend", [report.PartResult(table=data)])],
                                    address, port)
        with mock.patch.object(cli.runner, "collect", side_effect=snapshot), \
             mock.patch.object(checks, "set_baseline", side_effect=lambda v: out.append(v)):
            for address, port in (("host-a", "5138"), ("host-b", "5138"),
                                  ("host-a", "5139"), ("host-a", "5138")):
                rc, _ = self.run_cli(console, ["--dry-run"], address=address, port=port)
                self.assertEqual(rc, 0)
        self.assertEqual(out, [{}, {}, {}, {"1|RESEND": 5}])

    def test_legacy_invalid_baseline_ignored(self):
        (self.root / "xginspect_baseline.json").write_text(json.dumps([]), encoding="utf-8")
        self.assertEqual(cli._load_baseline(self.root, "host-a", "5138"), {})

    def test_abnormal_or_truncated_text_does_not_prove_zero(self):
        for section in ("3.8", "3.10"):
            for raw in ("unexpected output", "+---+\n| MEDIA_ERROR |\n+---+\n(1 row)"):
                with self.subTest(section=section, raw=raw):
                    self.assertEqual(self.judge(section, raw), "skip")
            self.assertEqual(self.judge(section, "共 0 行"), "ok")

    def test_baseline_metadata_numeric_validation_and_atomicity(self):
        data = parser.TableData(columns=["TARG_NAME", "TARG_VALUE"], rows=[["RESEND", "6"]], parsed=True)
        r = self.make_report([self.result("3.7", "resend", [report.PartResult(table=data)])])
        cli._save_baseline(self.root, r)
        p = cli._baseline_path(self.root, r.host, r.port)
        original = p.read_bytes()
        with mock.patch.object(cli.os, "replace", side_effect=OSError("busy")):
            cli._save_baseline(self.root, r)
        self.assertEqual(p.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [p])
        for payload in ([], {"_target": ["other", r.port, "SYSTEM"], "x": 2},
                        {"_target": [r.host, r.port, "SYSTEM"], "x": True}):
            p.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(cli._load_baseline(self.root, r.host, r.port), {})

    def test_debug_omits_echo_and_redacts_before_error_truncation(self):
        marker = "fixture-marker-123"
        with mock.patch.object(xgcli.XgConsole, "_locate", return_value=self.root / "testclient"):
            client = xgcli.XgConsole(self.root, "localhost", "5138", "reader", marker)
        with mock.patch.dict(xgcli.os.environ, {"XGI_DEBUG": "1"}), \
             mock.patch.object(xgcli.subprocess, "run", return_value=mock.Mock(
                 returncode=0, stdout=("sample " + marker).encode(), stderr=b"")), \
             contextlib.redirect_stderr(io.StringIO()) as diagnostic:
            client._run_once("select 1", "new", with_password=True)
        self.assertIn("[DEBUG]", diagnostic.getvalue())
        self.assertNotIn(marker, diagnostic.getvalue())
        self.assertNotIn("sample", diagnostic.getvalue())
        with self.assertRaises(xgcli.ConsoleError) as raised:
            xgcli._check_result(1, "x" * 190 + marker, marker)
        self.assertNotIn("fixture-", str(raised.exception))

    def test_mixed_sql_entries_are_not_silently_ignored(self):
        path = self.root / sqloverride.OVERRIDE_NAME
        key, _, _, part = sqloverride._iter_parts()[0]
        path.write_text(json.dumps({key: "select 1", "missing": []}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing"):
            sqloverride.load(path)
        path.write_text(json.dumps({key: "select 1", "unknown-id": "select 2"}), encoding="utf-8")
        console = mock.Mock()
        console.run.return_value = "XuguDB 12.8.5"
        console.preflight.return_value = "1"
        with mock.patch.object(part, "sql", part.sql), mock.patch.object(part, "alternatives", part.alternatives):
            rc, msg = self.run_cli(console, ["--check"])
        self.assertEqual(rc, 0)
        self.assertIn("unknown-id", msg)
        self.assertIn("已加载 1 条", msg)

    def test_toc_replacement_consumes_only_the_outer_field(self):
        from xml.etree import ElementTree
        from xginspect.docxgen import Skeleton

        def mark(kind):
            return '<w:r><w:fldChar w:fldCharType="%s"/></w:r>' % kind

        def text_run(value):
            return "<w:r><w:t>%s</w:t></w:r>" % value

        def para(content):
            return "<w:p>" + content + "</w:p>"

        begin = mark("begin") + r"<w:r><w:instrText> TOC \o </w:instrText></w:r>" + mark("separate")
        tail = mark("end") + text_run("AfterField")
        nested = mark("begin") + mark("separate") + text_run("OldPage") + mark("end")
        expected = [(1, "1", "New & Only")]
        for name, cached in (
            ("single", para(begin + text_run("OldTitle") + tail)),
            ("multi", para(begin + text_run("OldTitle")) + para(text_run("OldTail") + tail)),
            ("nested", para(begin) + para(nested + text_run("OldTitle")) + para(text_run("OldTail") + tail)),
        ):
            with self.subTest(name=name):
                xml = '<w:body xmlns:w="urn:test">' + cached + para(text_run("BodyAfter")) + "</w:body>"
                new = Skeleton._rewrite_toc(xml, expected)
                root = ElementTree.fromstring(new)
                self.assertEqual([t.text for t in root.iter("{urn:test}t")],
                                 ["1", "New & Only", "AfterField", "BodyAfter"])
                self.assertEqual([c.get("{urn:test}fldCharType") for c in root.iter("{urn:test}fldChar")],
                                 ["begin", "separate", "end"])
                self.assertEqual(Skeleton._rewrite_toc(new, expected), new)
        incomplete = para(begin) + para(nested) + para(text_run("Unrelated"))
        self.assertEqual(Skeleton._rewrite_toc(incomplete, expected), incomplete)

    def test_generated_toc_exactly_matches_full_and_partial_plan(self):
        import zipfile
        from xml.etree import ElementTree
        from xginspect.docxgen import Skeleton, W_NS

        skeleton = Skeleton(cli.SKELETON)
        styles = ElementTree.fromstring(skeleton.parts["word/styles.xml"])
        toc_ids = {style.get(W_NS + "styleId") for style in styles.findall(W_NS + "style")
                   if style.find(W_NS + "name") is not None and
                   style.find(W_NS + "name").get(W_NS + "val", "").lower().replace(" ", "")
                   in {"toc" + str(i) for i in range(1, 10)}}
        self.assertTrue(toc_ids)
        plan = runner.plan_items()
        for label, subset in (("full", plan), ("one", plan[:1])):
            with self.subTest(scope=label):
                items = [report.CheckResult("", s, title, "", "ok", "") for s, title in subset]
                entries = report.toc_entries(self.make_report(items))
                self.assertEqual([num for level, num, _ in entries if level == 1],
                                 ["1", "2", "3", "4", "附录 A"])
                self.assertEqual([num for level, num, _ in entries if level == 2],
                                 ["1.1", "1.2", "1.3"] + [s for s, _ in subset])
                output = self.root / (label + ".docx")
                skeleton.render("<w:p/>", "2026-12-10", output, toc_entries=entries)
                with zipfile.ZipFile(output) as archive:
                    xml = ElementTree.fromstring(archive.read("word/document.xml"))
                got = []
                for para in xml.iter(W_NS + "p"):
                    style = para.find(W_NS + "pPr/" + W_NS + "pStyle")
                    if style is not None and style.get(W_NS + "val", "") in toc_ids:
                        got.append("".join(e.text or "" for e in para.iter(W_NS + "t")))
                self.assertEqual(got, [number + title for _, number, title in entries])

    def test_skeleton_keeps_only_referenced_body_images(self):
        from xml.etree import ElementTree
        from xginspect.docxgen import Skeleton

        skeleton = Skeleton(cli.SKELETON)
        root = ElementTree.fromstring(skeleton.document_xml)
        used = {v for el in root.iter() for v in el.attrib.values()}
        rels = ElementTree.fromstring(skeleton.parts["word/_rels/document.xml.rels"])
        images = {r.get("Id") for r in rels if r.get("Type", "").endswith("/image")}
        self.assertTrue(images & used, "骨架应保留封面引用的图片")
        self.assertFalse(images - used, "不应把示例正文中已移除的图片继续分发")

    def test_html_references_only_existing_csv_and_scope(self):
        part = report.PartResult(label="长表", table=parser.TableData(
            columns=["名称"], rows=[["sample"]] * 101, parsed=True))
        r = self.make_report([self.result("3.8", "object_valid", [part])])
        report.build_body(r, mock.Mock(), output_dir=self.root)
        page = self.root / "sample.html"
        htmlgen.render_html(r, page)
        html = page.read_text(encoding="utf-8")
        self.assertTrue((self.root / part.detail_csv).is_file())
        self.assertIn('href="' + part.detail_csv + '"', html)
        self.assertIn("1/21", html)
        self.assertNotIn("整体运行状态良好", html)
