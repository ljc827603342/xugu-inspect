"""终端进度板的单元测试。

真实动画需要 TTY，这里用假的 stream 验证：
- 非 TTY 时退回逐行输出，不写 ANSI 控制字符
- TTY 时预列全部检查项，完成后就地显示耗时
- 中文按 2 列宽计算，保证列对齐
"""
import io
import unittest

from xginspect import progress


class _TtyStream(io.StringIO):
    """伪装成终端的输出流。"""

    def isatty(self) -> bool:
        return True


ITEMS = [("2.1", "数据库版本"), ("2.2", "数据库对象统计"), ("3.9", "表碎片率检查")]


class ProgressBoardTest(unittest.TestCase):
    def test_non_tty_falls_back_to_lines(self):
        """非终端不写控制字符，否则日志文件里全是乱码。"""
        stream = io.StringIO()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        self.assertFalse(board.enabled)
        board.start()
        board.update("[2.1] 数据库版本", 0.03, "2.1")
        board.update("[2.2] 数据库对象统计", 8.19, "2.2")
        board.close()

        out = stream.getvalue()
        self.assertNotIn("\033", out)
        self.assertIn("0.03s", out)
        self.assertIn("8.19s", out)

    def test_non_tty_ignores_start_event(self):
        """开始事件不产生输出，避免每个项目打两行。"""
        stream = io.StringIO()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        board.update("[2.1] 数据库版本", None, "2.1")
        self.assertEqual(stream.getvalue(), "")

    def test_tty_lists_all_items_upfront(self):
        """启动时就把全部检查项列出来。"""
        stream = _TtyStream()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        self.assertTrue(board.enabled)
        board.start()
        out = stream.getvalue()
        for _, title in ITEMS:
            self.assertIn(title, out)
        self.assertIn("[ 1/3]", out)
        self.assertIn("[ 3/3]", out)
        board.close()

    def test_tty_shows_elapsed_after_done(self):
        stream = _TtyStream()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        board.start()
        board.update("[2.1] 数据库版本", 0.03, "2.1")
        board.update("[2.2] 数据库对象统计", 8.19, "2.2")
        board.close()

        out = stream.getvalue()
        self.assertIn("0.03s", out)
        self.assertIn("8.19s", out)
        # 还没跑的项显示占位符，不能显示耗时
        self.assertIn("·", out)

    def test_running_item_shows_animation(self):
        """执行中的项目显示动画帧，而不是耗时。"""
        stream = _TtyStream()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        board.start()
        board.update("[2.2] 数据库对象统计", None, "2.2")
        out = stream.getvalue()
        self.assertTrue(any(frame in out for frame in progress.FRAMES))
        board.close()

    def test_unknown_section_ignored(self):
        """回调里没有 section 时直接忽略，不能崩。"""
        stream = _TtyStream()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        board.start()
        board.update("孤立消息", 1.0, None)
        board.close()
        self.assertIn("数据库版本", stream.getvalue())

    def test_close_is_idempotent(self):
        stream = _TtyStream()
        board = progress.ProgressBoard(ITEMS, stream=stream)
        board.start()
        board.close()
        board.close()          # 再调一次不能抛异常

    def test_display_width_counts_cjk_as_two(self):
        self.assertEqual(progress.display_width("abc"), 3)
        self.assertEqual(progress.display_width("数据库"), 6)
        self.assertEqual(progress.display_width("库a"), 3)

    def test_pad_aligns_cjk(self):
        """中文补齐后显示宽度一致，列才对得齐。"""
        self.assertEqual(progress.display_width(progress.pad("库", 6)), 6)
        self.assertEqual(progress.display_width(progress.pad("abc", 6)), 6)

    def test_demo_path_passes_section(self):
        """--demo 的进度回调也必须带 section，否则进度板收不到事件。

        这个漏过一次：collect_demo 里调用 progress 只传了 message 和 elapsed，
        section 是 None，进度板整段静默。
        """
        import json
        from pathlib import Path as _Path
        from xginspect import runner

        base = _Path(__file__).resolve().parent.parent
        payload = json.loads((base / "fixtures" / "demo_outputs.json")
                             .read_text(encoding="utf-8"))
        events = []

        def _collect(message, elapsed=None, section=None):
            events.append((section, elapsed))

        runner.collect_demo(base / "fixtures" / "demo_outputs.json",
                            "198.51.100.1", "5138", "SYSDBA",
                            install_dir=str(base / "fixtures" / "install"),
                            progress=_collect)
        self.assertTrue(events)
        self.assertTrue(all(sec is not None for sec, _ in events),
                        "有事件没带 section，进度板会忽略它")

    def test_empty_items_is_safe(self):
        stream = _TtyStream()
        board = progress.ProgressBoard([], stream=stream)
        board.start()
        board.close()
        self.assertEqual(stream.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
