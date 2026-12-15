"""主机与系统环境采集的单元测试（不依赖真实 /var/log）。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from xginspect import host

ERR = dict(host.SYSLOG_RULES)["err"]


class ExcerptTest(unittest.TestCase):
    """展示用的日志片段必须让人看出「为什么这行被选中」。

    现场踩过：rasdaemon 的 trace 记录超过 160 字符，err 在 161 位，
    报告只显示前 160 字符，看起来跟 err 毫无关系。
    """

    def test_short_line_kept_as_is(self):
        line = "10月 30 16:57:34 node1 kernel: error 5"
        self.assertEqual(host._excerpt(line, ERR), line)

    def test_match_beyond_cut_is_kept_visible(self):
        line = ("10月 30 16:57:34 node1 rasdaemon[2215]:           <idle>-0     [010]     "
                "0.192605: block_rq_complete:    2026-10-30 16:57:35 +0800 21:0 N () "
                "18446744073709551615 error=0 nr_sector=8")
        self.assertGreater(line.lower().find("err"), host.MAX_LOG_WIDTH - 1,
                           "用例前提：命中位置要在截断点之后")
        out = host._excerpt(line, ERR)
        self.assertIn("error", out)
        self.assertTrue(out.startswith("…"), "开头被截断要标出来")
        self.assertLessEqual(len(out), host.MAX_LOG_WIDTH + 2)

    def test_long_line_without_match_is_truncated(self):
        line = "x" * 300
        out = host._excerpt(line, ERR)
        self.assertTrue(out.endswith("…"))
        self.assertEqual(len(out), host.MAX_LOG_WIDTH + 1)


class SyslogSectionTest(unittest.TestCase):
    """操作系统日志小节：计数与展示内容要一致。"""

    def _dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def _item(self, content, limit=None, name="messages", folder=None):
        """写成真实文件再跑：_syslog 走的是流式读取，打桩 _read 测不到。"""
        folder = folder or self._dir()
        with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
            handle.write(content)
        patches = [mock.patch.object(host, "SYSLOG_DIR", folder),
                   mock.patch.object(host, "_run", return_value="")]
        if limit is not None:
            patches.append(mock.patch.object(host, "MAX_LOG_BYTES", limit))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return host._syslog()

    def test_counts_and_excerpt_agree(self):
        long_noise = ("10月 30 16:57:34 node1 rasdaemon[2215]:           <idle>-0     "
                      "[010]     0.192605: block_rq_complete:    2026-10-30 16:57:35 "
                      "+0800 21:0 N () 18446744073709551615 error=0 nr_sector=8")
        content = "\n".join([
            long_noise,
            "10月 30 16:57:40 node1 kernel: EXT4-fs error (device sda1)",
            "10月 30 16:57:45 node1 systemd: Started Session 12.",
        ])
        item = self._item(content)
        self.assertIn("err：2 条", item.value)
        self.assertIn("failed：0 条", item.value)
        self.assertIn("oom：0 条", item.value)
        # 两条 err 的展示里都要能看到触发字眼
        err_block = item.value.split("err：2 条", 1)[1].split("oom：", 1)[0]
        self.assertEqual(err_block.count("error"), 2, f"展示行没体现命中：{err_block}")

    def test_overlap_note_counts_unique_lines(self):
        """一行可同时命中 failed 和 oom，直接相加会多于实际行数。"""
        content = "\n".join([
            "10月 30 16:57:40 node1 systemd: Failed to start backup.service",
            "10月 30 16:57:45 node1 kernel: Out of memory: Killed process 1234",
            "10月 30 16:57:50 node1 kernel: oom-killer: reclaim failed after 3 tries",
        ])
        item = self._item(content)
        self.assertIn("failed：2 条", item.value)
        self.assertIn("oom：2 条", item.value)
        self.assertIn("命中 3 行", item.value)
        self.assertIn("分类可重叠", item.value)

    def test_no_overlap_note_when_disjoint(self):
        content = "\n".join([
            "10月 30 16:57:40 node1 systemd: Failed to start backup.service",
            "10月 30 16:57:45 node1 kernel: Out of memory: Killed process 1234",
        ])
        item = self._item(content)
        self.assertNotIn("分类可重叠", item.value)

    def test_oom_sets_alert(self):
        """oom 要在总体结论里点出来，不能只躺在 4.1 正文里。"""
        item = self._item("10月 30 16:57:45 node1 kernel: Out of memory: Killed process 1234")
        self.assertTrue(item.alert)
        self.assertIn("oom", item.alert)

    def test_err_and_failed_do_not_set_alert(self):
        """err/failed 噪音大（rasdaemon 的 error=0），不升级到结论。"""
        item = self._item("10月 30 16:57:40 node1 kernel: EXT4-fs error (device sda1)\n"
                          "10月 30 16:57:41 node1 systemd: Failed to start backup.service")
        self.assertEqual(item.alert, "")

    def test_rotated_files_are_read(self):
        """轮转文件必须一起统计：按天轮转时 messages 只有当天。"""
        folder = self._dir()
        self._item("10月 30 16:57:34 node1 kernel: Out of memory: Killed process 1\n",
                   name="messages", folder=folder)
        self._item("10月 29 16:57:34 node1 kernel: EXT4-fs error (device sda1)\n",
                   name="messages-20261029", folder=folder)
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            item = host._syslog()
        self.assertIn("2 个文件", item.value)
        self.assertIn("oom：1 条", item.value)
        self.assertIn("err：1 条", item.value)

    def test_gz_rotated_file_is_read(self):
        import gzip
        folder = self._dir()
        with gzip.open(os.path.join(folder, "messages-20261028.gz"), "wt",
                       encoding="utf-8") as handle:
            handle.write("10月 28 16:57:34 node1 kernel: EXT4-fs error (device sda1)\n")
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            item = host._syslog()
        self.assertIn("err：1 条", item.value)

    def test_corrupt_gz_is_skipped(self):
        """轮转中被截断的 .gz 会抛 EOFError，不能让它拖垮整轮。"""
        import gzip
        folder = self._dir()
        good = os.path.join(folder, "_full.gz")
        with gzip.open(good, "wt", encoding="utf-8") as handle:
            handle.write("10月 28 03:00:00 node1 kernel: error\n" * 200)
        payload = open(good, "rb").read()
        os.remove(good)
        with open(os.path.join(folder, "messages-20261028.gz"), "wb") as handle:
            handle.write(payload[: len(payload) // 2])      # 截断
        self._item("10月 30 16:57:34 node1 kernel: Out of memory: Killed process 1\n",
                   name="messages", folder=folder)
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            item = host._syslog()
        self.assertIn("oom：1 条", item.value, "损坏文件不该影响其它文件")

    def test_debian_style_rotation_is_read(self):
        """Debian 系用 syslog.1 / syslog.2.gz，不是 syslog-日期。"""
        folder = self._dir()
        self._item("10月 30 16:57:34 node1 kernel: Out of memory: Killed process 1\n",
                   name="messages", folder=folder)
        self._item("10月 29 03:00:00 node1 kernel: EXT4-fs error (device sda1)\n",
                   name="syslog.1", folder=folder)
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            item = host._syslog()
        self.assertIn("2 个文件", item.value)
        self.assertIn("err：1 条", item.value)

    def test_old_files_are_skipped(self):
        """超过 6 个月的文件不该再统计。"""
        folder = self._dir()
        self._item("10月 30 16:57:34 node1 kernel: error\n",
                   name="messages", folder=folder)
        old = os.path.join(folder, "messages-20250101")
        with open(old, "w", encoding="utf-8") as handle:
            handle.write("1月 1 00:00:00 node1 kernel: error\n")
        stamp = time.time() - 200 * 86400
        os.utime(old, (stamp, stamp))
        with mock.patch.object(host, "SYSLOG_DIR", folder), \
             mock.patch.object(host, "_run", return_value=""):
            item = host._syslog()
        self.assertIn("err：1 条", item.value, "旧文件被算进来了")

    def test_truncates_to_tail(self):
        """超过上限只统计尾部：日志按时间追加，旧记录不如新记录重要。"""
        content = "".join(f"line {i:03d} error\n" for i in range(100))
        item = self._item(content, limit=200)
        self.assertIn("仅统计最近的部分", item.value)
        # 只应统计到最后若干行，绝不可能把 100 行全算上
        self.assertNotIn("err：100 条", item.value)

    def test_no_truncate_note_for_small_file(self):
        item = self._item("10月 30 16:57:34 node1 kernel: error\n")
        self.assertNotIn("仅统计最近的部分", item.value)

    def test_keyword_note_when_err_hits(self):
        """有 err 命中时要说明是按关键字匹配，避免把 error=0 当成真错误。"""
        item = self._item("10月 30 16:57:40 node1 kernel: EXT4-fs error (device sda1)")
        self.assertIn("按关键字筛选", item.value)

    def test_no_keyword_note_without_err(self):
        item = self._item("10月 30 16:57:45 node1 systemd: Started Session 12.")
        self.assertNotIn("按关键字筛选", item.value)

    def test_no_hits_reports_clean(self):
        item = self._item("10月 30 16:57:45 node1 systemd: Started Session 12.")
        self.assertIn("未匹配到 failed / err / oom 记录", item.value)

    def test_oom_hint_added(self):
        item = self._item("10月 30 16:57:45 node1 kernel: Out of memory: Killed process 1234")
        self.assertIn("oom：1 条", item.value)
        self.assertIn("数据库进程可能因系统内存不足被强制终止", item.value)


class SyslogRuleTest(unittest.TestCase):
    """规则边界：别把无关内容算成错误，也别漏掉真正的错误。"""

    def test_err_rule_matches_common_forms(self):
        for text in ("kernel: EXT4-fs error", "errno=5", "disk err_count=1"):
            self.assertTrue(ERR.search(text), text)

    def test_err_rule_ignores_embedded_word(self):
        # \b 边界：kernel_err 这类不匹配，避免把字段名当错误
        self.assertFalse(ERR.search("kernel_err=0"))
        self.assertFalse(ERR.search("block_rq_complete"))

    def test_oom_rule_needs_word_boundary(self):
        oom = dict(host.SYSLOG_RULES)["oom"]
        self.assertTrue(oom.search("oom-killer invoked"))
        self.assertFalse(oom.search("boomtown"))


if __name__ == "__main__":
    unittest.main()


class CollectIsolationTest(unittest.TestCase):
    """主机信息是附属内容，单项探测失败不能让整份报告生不出来。"""

    PROBES = ("_os_version", "_cpu", "_memory", "_disk", "_network",
              "_timezone", "_firewall", "_syslog", "_cron")

    def test_failing_probe_is_contained(self):
        patches = [mock.patch.object(host.sys, "platform", "linux")]
        for name in self.PROBES:
            item = host.HostItem(name, "ok")
            patches.append(mock.patch.object(host, name, return_value=item))
        patches[-2].stop() if False else None
        # _syslog 单独改成抛异常
        patches = [mock.patch.object(host.sys, "platform", "linux")]
        for name in self.PROBES:
            if name == "_syslog":
                patches.append(mock.patch.object(host, name,
                                                 side_effect=EOFError("broken gz")))
            else:
                patches.append(mock.patch.object(host, name,
                                                 return_value=host.HostItem(name, "ok")))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        items = host.collect()
        self.assertEqual(len(items), len(host.HOST_NAMES))
        bad = items[host.HOST_NAMES.index("操作系统日志")]
        self.assertTrue(bad.manual)
        self.assertIn("采集异常", bad.value)
        self.assertIn("EOFError", bad.value)
