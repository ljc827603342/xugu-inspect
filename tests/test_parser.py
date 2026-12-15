"""xgconsole 输出解析的单元测试。"""
import unittest

from xginspect import parser


class ParseTableTest(unittest.TestCase):
    def test_dashed_table(self):
        text = (
            "SQL>select db_name,count(*) from sys_databases;\n"
            "\n"
            "DB_NAME        表数量\n"
            "-------------  -------\n"
            "SYSTEM            128\n"
            "PORTAL           1204\n"
            "\n"
            "(2 rows)\n"
        )
        table = parser.parse(text, "select db_name,count(*) from sys_databases;")
        self.assertTrue(table.parsed)
        self.assertEqual(table.columns, ["DB_NAME", "表数量"])
        self.assertEqual(table.rows, [["SYSTEM", "128"], ["PORTAL", "1204"]])

    def test_tab_separated(self):
        text = "id\tname\n1\tfoo\n2\tbar\n"
        table = parser.parse(text, fmt="tsv")
        self.assertTrue(table.parsed)
        self.assertEqual(table.columns, ["id", "name"])
        self.assertEqual(len(table.rows), 2)

    def test_empty_result(self):
        text = "SQL>select * from sys_all_tablespaces where media_error='T';\n\n(0 rows)\n"
        table = parser.parse(text, "select * from sys_all_tablespaces where media_error='T';")
        self.assertTrue(table.parsed)
        self.assertEqual(table.rows, [])
        self.assertEqual(table.raw, "")

    def test_multiline_echo_is_stripped(self):
        sql = (
            "select a from sys_procedures where valid='F'\n"
            "UNION ALL\n"
            "select b from sys_VIEWS where valid='F';"
        )
        text = (
            "SQL>select a from sys_procedures where valid='F'\n"
            "UNION ALL\n"
            "select b from sys_VIEWS where valid='F';\n"
            "\n"
            "(0 rows)\n"
        )
        table = parser.parse(text, sql)
        self.assertTrue(table.parsed)
        self.assertEqual(table.rows, [])

    def test_single_value(self):
        text = "SQL>select version();\n\nVERSION\n-------\n12.8.5\n\n(1 row)\n"
        table = parser.parse(text, "select version();")
        self.assertTrue(table.parsed)
        self.assertEqual(table.rows[0][0], "12.8.5")


class ParseBoxTableTest(unittest.TestCase):
    """xgconsole 默认输出是 +====+ / | 单元格 | 的表格。"""

    def test_single_column(self):
        text = (
            "SQL> show databases;\n\n"
            "+==============+\n"
            "|  DB_NAME     |\n"
            "+==============+\n"
            "|  SYSTEM      |\n"
            "|  SYNC_TEST   |\n"
            "+==============+\n\n"
            "(2 rows)\n"
            "Use time:1 ms.\n"
        )
        table = parser.parse(text, "show databases;")
        self.assertTrue(table.parsed)
        self.assertEqual(table.columns, ["DB_NAME"])
        self.assertEqual(table.rows, [["SYSTEM"], ["SYNC_TEST"]])

    def test_multi_column(self):
        text = (
            "SQL> select nodeid, db_name from sys_all_sessions;\n\n"
            "+---------+-----------+\n"
            "|  NODEID |  DB_NAME  |\n"
            "+---------+-----------+\n"
            "|  1      |  PORTAL   |\n"
            "|  2      |  SYSTEM   |\n"
            "+---------+-----------+\n\n"
            "(2 rows)\n"
        )
        table = parser.parse(text, "select nodeid, db_name from sys_all_sessions;")
        self.assertTrue(table.parsed)
        self.assertEqual(table.columns, ["NODEID", "DB_NAME"])
        self.assertEqual(table.rows, [["1", "PORTAL"], ["2", "SYSTEM"]])

    def test_wrapped_cell_is_merged(self):
        text = (
            "SQL> select id, msg from t;\n\n"
            "+------+---------------------------+\n"
            "|  ID  |  MSG                      |\n"
            "+------+---------------------------+\n"
            "|  1   |  2026-10-20 [ERROR]       |\n"
            "|      |  [NETWORK] 连接失败       |\n"
            "+------+---------------------------+\n\n"
            "(1 row)\n"
        )
        table = parser.parse(text, "select id, msg from t;")
        self.assertEqual(len(table.rows), 1)
        self.assertIn("连接失败", table.rows[0][1])

    def test_empty_box_result(self):
        text = (
            "SQL> select * from sys_all_tablespaces where media_error='T';\n\n"
            "+--------+\n"
            "|  NAME  |\n"
            "+========+\n"
            "+--------+\n\n"
            "(0 rows)\n"
        )
        table = parser.parse(text, "select * from sys_all_tablespaces where media_error='T';")
        self.assertTrue(table.parsed)
        self.assertEqual(table.rows, [])

    def test_use_time_is_not_data(self):
        text = (
            "SQL> select 1;\n\n"
            "+-----+\n"
            "|  X  |\n"
            "+-----+\n"
            "|  1  |\n"
            "+-----+\n\n"
            "Use time:1 ms.\n"
        )
        table = parser.parse(text, "select 1;")
        self.assertEqual(table.rows, [["1"]])


class ErrorDetectionTest(unittest.TestCase):
    def test_error_text_detected_when_not_parsed(self):
        table = parser.parse("错误代码: 1001\n无法连接数据库", "select 1;")
        self.assertFalse(table.parsed)
        self.assertTrue(parser.looks_like_error("错误代码: 1001\n无法连接数据库", table))

    def test_table_content_is_not_error(self):
        text = "COL\n---\n错误代码说明\n"
        table = parser.parse(text, "select 1;")
        self.assertTrue(table.parsed)
        self.assertFalse(parser.looks_like_error(text, table))


BANNER = (
    "XuguDB Linux Console GA V2.2.15\n\n"
    "Copyright (c) 2002-2026 Chengdu Xugu Weiye Technology Co.,Ltd. All rights reserved.\n\n"
    "Connect to 203.0.113.14:5138 SYSTEM SYSDBA. Connect ok.\n\n"
)


class NoResultTest(unittest.TestCase):
    """控制台只打横幅、没执行语句时，不能当成「查询成功但 0 行」。

    现场踩过：报告写「整库存储合计约 0.00 GB」还判正常，其实是控制台没执行。
    """

    SQL = 'select count(*) from sys_gstores;'

    def test_banner_only_is_no_result(self):
        text = BANNER + f"SQL> {self.SQL}\n"
        table = parser.parse(text, self.SQL)
        self.assertFalse(table.parsed)
        self.assertTrue(table.no_result)
        self.assertTrue(parser.looks_like_error(text, table))

    def test_real_empty_result_stays_ok(self):
        """明确报告 0 行的空结果仍是正常结果，不能被判成失败。"""
        text = f"SQL> {self.SQL}\n\nTotal 0 records.\n"
        table = parser.parse(text, self.SQL)
        self.assertTrue(table.parsed)
        self.assertFalse(parser.looks_like_error(text, table))

    def test_non_table_output_is_not_error(self):
        """show version 这类非表格输出不是错误。"""
        text = "SQL>show version;\n\nXuguDB 12.8.5\n"
        table = parser.parse(text, "show version;")
        self.assertFalse(parser.looks_like_error(text, table))


class ErrorSummaryTest(unittest.TestCase):
    """错误原因不能把横幅和回显的 SQL 带进报告。"""

    SQL = 'select d.db_name from sys_databases d join sys_gstores g;'

    def test_picks_error_line(self):
        text = BANNER + f"SQL> {self.SQL}\n" + "\n错误代码: E19132, 语法错误\n"
        summary = parser.error_summary(text, self.SQL)
        self.assertEqual(summary, "错误代码: E19132, 语法错误")

    def test_strips_banner_and_echo(self):
        text = BANNER + f"SQL> {self.SQL}\n"
        summary = parser.error_summary(text, self.SQL)
        self.assertNotIn("XuguDB", summary)
        self.assertNotIn("select", summary.lower())
        self.assertNotIn("Copyright", summary)


class ErrorHintTest(unittest.TestCase):
    """连接/认证失败的原样输出必须被识别为错误。"""

    def test_connection_failure(self):
        text = "Connection information error, connection failed."
        self.assertTrue(parser.looks_like_error(text, parser.parse(text, "show version;")))

    def test_auth_failure(self):
        text = "ERROR: invalid user or password"
        self.assertTrue(parser.looks_like_error(text, parser.parse(text, "show version;")))

    def test_normal_output_is_not_error(self):
        text = "SQL>show version;\n\nXuguDB 12.8.5\n"
        self.assertFalse(parser.looks_like_error(text, parser.parse(text, "show version;")))

    def test_table_result_is_not_error(self):
        text = "+----+\n| ID |\n+----+\n| 1  |\n+----+\n\n(1 row)\n"
        self.assertFalse(parser.looks_like_error(text, parser.parse(text, "select id from t;")))


if __name__ == "__main__":
    unittest.main()
