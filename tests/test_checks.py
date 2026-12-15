import re
"""判定规则的单元测试。"""
import unittest

from xginspect import checks, files
from xginspect.checks import STATUS_FAIL, STATUS_INFO, STATUS_OK, STATUS_SKIP, STATUS_WARN
from xginspect.parser import TableData


def _single(value: str) -> TableData:
    """构造单值查询结果（真实解析后就是 1 行 1 列）。"""
    return TableData(columns=["V"], rows=[[value]], parsed=True)


class VersionCheckTest(unittest.TestCase):
    def test_all_parts_found(self):
        tables = [TableData(columns=["V"], rows=[["12.8.5"]], parsed=True) for _ in range(3)]
        status, text = checks.evaluate_version(tables)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("构建时间", text)

    def test_missing_part_warns(self):
        tables = [
            TableData(columns=["V"], rows=[["12.8.5"]], parsed=True),
            TableData(parsed=True),
        ]
        status, text = checks.evaluate_version(tables)
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("构建时间", text)


class ObjectCheckTest(unittest.TestCase):
    def test_large_table_count_is_not_warned(self):
        """表数量只陈述不判定：业务规模差异大，固定阈值报警告只会制造噪音。"""
        types = TableData(columns=["库名", "对象类型", "对象数量"],
                          rows=[["A", "表", "15000"], ["B", "表", "7000"]], parsed=True)
        status, text = checks.evaluate_objects([types])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("22000", text)

    def test_normal(self):
        types = TableData(columns=["库名", "对象类型", "对象数量"],
                          rows=[["A", "表", "10"]], parsed=True)
        status, _ = checks.evaluate_objects([types])
        self.assertEqual(status, STATUS_OK)

    def test_object_types_are_summarised(self):
        types = TableData(columns=["库名", "对象类型", "对象数量"],
                          rows=[["A", "表", "10"], ["A", "视图", "3"]], parsed=True)
        status, text = checks.evaluate_objects([types])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("视图 3", text)


class StorageCheckTest(unittest.TestCase):
    def test_breakdown_is_summarised(self):
        tables = [
            TableData(columns=["库名", "存储(GB)"], rows=[["A", "100"]], parsed=True),
            TableData(columns=["库名", "存储(GB)"], rows=[["A", "60"]], parsed=True),
            TableData(columns=["库名", "存储(GB)"], rows=[["A", "30"]], parsed=True),
        ]
        status, text = checks.evaluate_storage(tables)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("100.00 GB", text)
        self.assertIn("堆表 60.00 GB", text)

    def test_empty_warns(self):
        status, _ = checks.evaluate_storage([TableData(parsed=True)])
        self.assertEqual(status, STATUS_WARN)


class LicenseCheckTest(unittest.TestCase):
    def test_enough_days(self):
        status, text = checks.evaluate_license([
            TableData(columns=["DAYS"], rows=[["186"]], parsed=True),
            TableData(columns=["T"], rows=[["3"]], parsed=True),
        ])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("企业版本", text)

    def test_near_expiry_warns(self):
        status, _ = checks.evaluate_license([TableData(columns=["DAYS"], rows=[["12"]], parsed=True)])
        self.assertEqual(status, STATUS_WARN)

    def test_expired_warns(self):
        status, text = checks.evaluate_license(
            [TableData(columns=["DAYS"], rows=[["-3"]], parsed=True)])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("已过期", text)

    def test_unknown_warns(self):
        status, _ = checks.evaluate_license([TableData(parsed=True)])
        self.assertEqual(status, STATUS_WARN)


class TablespaceCheckTest(unittest.TestCase):
    def test_empty_is_normal(self):
        status, _ = checks.evaluate_tablespaces([TableData(parsed=True)])
        self.assertEqual(status, STATUS_OK)

    def test_rows_are_failures(self):
        table = TableData(columns=["SPACE_NAME"], rows=[["TS1"]], parsed=True)
        status, text = checks.evaluate_tablespaces([table])
        self.assertEqual(status, STATUS_FAIL)
        self.assertIn("TS1", text)


class ClusterCheckTest(unittest.TestCase):
    def test_cluster_normal(self):
        table = TableData(columns=["NODE_ID", "NODE_STATE"],
                          rows=[["1", "2"], ["2", "2"], ["3", "2"]], parsed=True)
        fault = _single("0")
        status, text = checks.evaluate_clusters([table, fault])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("3 个节点", text)

    def _clusters(self):
        return TableData(columns=["NODE_ID", "NODE_NAME", "NODE_STATE"],
                         rows=[["1", "n1", "2"], ["2", "n2", "2"], ["3", "n3", "2"]], parsed=True)

    def _run_info(self, values):
        return TableData(columns=["NODEID", "事务号差"],
                         rows=[[str(i + 1), str(v)] for i, v in enumerate(values)], parsed=True)

    def test_gap_within_threshold_is_summarised(self):
        """事务号差都在阈值内时不必逐节点罗列。"""
        status, text = checks.evaluate_clusters(
            [self._clusters(), TableData(columns=["V"], rows=[["0"]], parsed=True),
             self._run_info([1, 0, 0])])
        self.assertEqual(status, STATUS_OK)
        self.assertIn(f"阈值 {checks.TRANS_GAP_WARN} 内", text)
        self.assertNotIn("节点1差值", text)

    def test_gap_over_threshold_names_node(self):
        status, text = checks.evaluate_clusters(
            [self._clusters(), TableData(columns=["V"], rows=[["0"]], parsed=True),
             self._run_info([120, 0, 0])])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("节点1 120", text)

    def test_node_state_abnormal_warns(self):
        table = TableData(columns=["NODE_ID", "NODE_STATE"],
                          rows=[["1", "2"], ["2", "3"]], parsed=True)
        status, text = checks.evaluate_clusters([table, _single("0")])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("状态异常", text)
        self.assertIn("节点 2", text)

    def test_fault_level_one_warns(self):
        table = TableData(columns=["NODE_ID", "NODE_STATE"], rows=[["1", "2"]], parsed=True)
        fault = _single("1")
        status, text = checks.evaluate_clusters([table, fault])
        self.assertEqual(status, STATUS_FAIL)
        self.assertIn("降级", text)


class ObjectValidCheckTest(unittest.TestCase):
    def test_empty_is_normal(self):
        status, _ = checks.evaluate_object_valid([TableData(parsed=True)])
        self.assertEqual(status, STATUS_OK)

    def test_rows_warn(self):
        table = TableData(columns=["DB_ID", "DB_NAME", "USER_ID", "SCHEMA_NAME",
                                   "OBJ_NAME", "OBJ_TYPE", "RE_SQL"],
                          rows=[["1", "SYS", "3", "PUBLIC", "P1", "PROCEDURE", "..."],
                                ["1", "SYS", "3", "PUBLIC", "I1", "INDEX", "reindex ..."]],
                          parsed=True)
        status, text = checks.evaluate_object_valid([table])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("PROCEDURE 1 个", text)


class GstoreCheckTest(unittest.TestCase):
    def _table(self, rows):
        return TableData(columns=["STORE_STA", "STORE_NUM", "数量"], rows=rows, parsed=True)

    def test_single_replica_normal(self):
        status, text = checks.evaluate_gstores([self._table([["1", "1", "942"]])])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("942", text)

    def test_two_and_three_replicas_normal(self):
        status, _ = checks.evaluate_gstores([self._table([["9", "2", "100"], ["41", "3", "800"]])])
        self.assertEqual(status, STATUS_OK)

    def test_invalid_version_fails(self):
        # 3 = 第一版本为 11（无效版本）
        status, text = checks.evaluate_gstores([self._table([["3", "1", "5"]])])
        self.assertEqual(status, STATUS_FAIL)
        self.assertIn("无效版本", text)

    def test_wrong_state_for_replica_count_fails(self):
        # 三副本却只有主版本
        status, _ = checks.evaluate_gstores([self._table([["1", "3", "5"]])])
        self.assertEqual(status, STATUS_FAIL)

    def test_two_of_three_is_normal(self):
        # 57 = 主版本 + 副版本 + 无效版本，三副本配置下实际两副本时属正常
        table = self._table([["57", "2", "100"]])
        default_copy = _single("3")
        status, text = checks.evaluate_gstores([table, default_copy])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("57", text)


class SessionCheckTest(unittest.TestCase):
    def test_long_transaction_warns(self):
        table = TableData(columns=["节点号", "事务执行时长"], rows=[["1", "812"], ["2", "0"]], parsed=True)
        status, text = checks.evaluate_sessions([table])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("812", text)

    def test_short_transaction_ok(self):
        table = TableData(columns=["节点号", "事务执行时长"], rows=[["1", "12"]], parsed=True)
        status, _ = checks.evaluate_sessions([table])
        self.assertEqual(status, STATUS_OK)


class SubsectionLabelTest(unittest.TestCase):
    """需求要求 3.5 细分为当前会话/各库连接数/节点连接分布，三段都要有小节标题。"""

    def test_session_subsections_labelled(self):
        check = next(c for c in checks.CHECKS if c.key == "sessions")
        labels = [part.label for part in check.parts]
        self.assertEqual(labels, ["当前会话情况", "各库连接数", "节点连接分布"])

    def test_param_parts_labelled(self):
        """重点参数表按 label 取建议值，缺 label 会导致建议值全部落空。"""
        check = next(c for c in checks.CHECKS if c.key == "params")
        self.assertTrue(all(part.label for part in check.parts))


class PartLabelAuditTest(unittest.TestCase):
    """多子项的检查项必须每个子项都有标题。

    空标题在报告里就是一张没有说明的裸表：3.5 曾整段没标题导致章节编号错位，
    3.2 / 3.12 则是两张表直接叠在一起，读者不知道第二张是什么。
    """

    def test_multi_part_checks_all_labelled(self):
        bad = []
        for c in checks.CHECKS:
            if len(c.parts) > 1:
                missing = [i for i, p in enumerate(c.parts, 1) if not p.label]
                if missing:
                    bad.append(f"{c.section} 第 {missing} 个子项")
        self.assertEqual(bad, [], "缺少子项标题：" + "；".join(bad))

    def test_gstore_and_temp_labels(self):
        for section, expected in (("3.2", ["存储状态分布", "默认副本数"]),
                                  ("3.12", ["TEMP 数据文件", "默认临时表空间尺度"])):
            check = next(c for c in checks.CHECKS if c.section == section)
            self.assertEqual([p.label for p in check.parts], expected)


class DescriptionConsistencyTest(unittest.TestCase):
    """描述必须与实现一致，改实现时别把旧说法留下。

    这几条都是需求变更后描述没跟着改、后来被查出来的。
    """

    def _desc(self, section):
        return next(c for c in checks.CHECKS if c.section == section).description

    def test_params_does_not_claim_malloc_once_range(self):
        """需求16 第1条明确去掉了「max_malloc_once 介于哈希内存与 SGA 之间」。"""
        self.assertNotIn("单次分配", self._desc("3.3"))

    def test_memory_counts_four_aspects(self):
        """3.4 只有 4 个子项，SGA 峰值是从内存状态里算的，不是第五个维度。"""
        self.assertIn("四个方面", self._desc("3.4"))
        self.assertNotIn("五个维度", self._desc("3.4"))
        self.assertNotIn("system_sga_mem、max_hash_mem", self._desc("3.4"))

    def test_sessions_mentions_connection_stats(self):
        """需求3 第6条要求 3.5 有三段，描述不能只讲会话。"""
        desc = self._desc("3.5")
        self.assertIn("连接数", desc)
        self.assertIn("连接分布", desc)

    def test_resend_mentions_cumulative(self):
        """3.7 是累计计数，只比增量，描述必须写清楚。"""
        self.assertIn("累计", self._desc("3.7"))
        self.assertIn("增量", self._desc("3.7"))

    def test_datafiles_mentions_nodes(self):
        """3.11 的 show dir 是逐节点执行的。"""
        self.assertIn("节点", self._desc("3.11"))


class MemoryCheckTest(unittest.TestCase):
    def _mem_status(self, swap_total="100", swap_free="100", peak="1000", blk="8192"):
        return TableData(
            columns=["NODE_ID", "TOTAL_SWAP_MEM", "FREE_SWAP_MEM", "PEAK_SGA_MEM", "SGA_BLK_SIZE"],
            rows=[["1", swap_total, swap_free, peak, blk]], parsed=True)

    def _caps(self, sga="20480", hash_mem="4096"):
        return (_single(sga), _single(hash_mem))

    def test_healthy_is_normal(self):
        threads = TableData(columns=["MEM_SIZE(MB)", "THD_ID"], rows=[["256.00", "12"]], parsed=True)
        sga, hash_mem = self._caps()
        status, text = checks.evaluate_memory([threads, TableData(), TableData(), self._mem_status(), sga, hash_mem])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("256.00 MB", text)

    def test_swap_used_warns(self):
        sga, hash_mem = self._caps()
        status, text = checks.evaluate_memory(
            [TableData(), TableData(), TableData(), self._mem_status(swap_free="10"), sga, hash_mem])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("SWAP", text)

    def test_sga_peak_is_reported(self):
        status, text = checks.evaluate_memory(
            [TableData(), TableData(), TableData(), self._mem_status(peak="1250000")])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("SGA 峰值", text)
        self.assertIn("system_sga_mem", text)

    def test_nothing_collected_warns(self):
        status, _ = checks.evaluate_memory([TableData(parsed=True)])
        self.assertEqual(status, STATUS_WARN)


class FragmentationCheckTest(unittest.TestCase):
    def test_block_output_is_advice(self):
        table = TableData(parsed=False, raw=(
            '在 PORTAL 库执行:alter table "APP"."T1" rebuild heap;\n'
            '在 OC 库执行:alter table "APP"."T2" rebuild heap;\n'
            "共2张表\n"))
        status, text = checks.evaluate_fragmentation([table])
        self.assertEqual(status, STATUS_INFO)   # 碎片率属于可优化，不是故障
        self.assertIn("2 张表", text)

    def test_no_fragmented_tables(self):
        status, _ = checks.evaluate_fragmentation([TableData(parsed=False, raw="共0张表\n")])
        self.assertEqual(status, STATUS_OK)

    def test_table_result_counts_rows(self):
        """主语句是纯 SQL，表格行数即张数。"""
        table = TableData(columns=["库名", "模式名", "表名", "碎片率(%)", "重整SQL"],
                          rows=[["PORTAL", "APP", "T1", "88.5", "alter table ..."],
                                ["OC", "APP", "T2", "61.2", "alter table ..."]],
                          parsed=True)
        status, text = checks.evaluate_fragmentation([table])
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("2 张表", text)

    def test_empty_table_is_ok(self):
        """解析成功但 0 行 = 没有超阈值的表，是正常结果。"""
        status, text = checks.evaluate_fragmentation(
            [TableData(columns=["库名"], rows=[], parsed=True)])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("未发现", text)

    def test_unparsable_output_is_skip(self):
        """既解析不出表格、也没有「共 N 张表」，不能判正常。"""
        status, text = checks.evaluate_fragmentation(
            [TableData(parsed=False, raw="XuguDB Console\nSQL> select 1\n")])
        self.assertEqual(status, STATUS_SKIP)
        self.assertIn("无法解析", text)


class AccessCheckTest(unittest.TestCase):
    def test_nothing_configured(self):
        status, _ = checks.evaluate_access([TableData(parsed=True), TableData(parsed=True)])
        self.assertEqual(status, STATUS_OK)

    def test_whitelist_is_normal_with_note(self):
        """黑白名单只做说明，不单独占一个结论等级。"""
        table = TableData(columns=["IP"], rows=[["203.0.113.0/24"]], parsed=True)
        status, text = checks.evaluate_access([table, TableData(parsed=True)])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("黑白名单", text)

    def test_forbidden_ip_warns(self):
        forbidden = TableData(columns=["IP"], rows=[["192.0.2.123"]], parsed=True)
        status, text = checks.evaluate_access([TableData(parsed=True), forbidden])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("禁止登录", text)


class AclCheckTest(unittest.TestCase):
    def test_permission_bits_are_readable(self):
        self.assertEqual("、".join(checks.acl_names(14)), "插入、更新、删除")
        self.assertEqual(checks.acl_names(0x7FFFFF), ["DBA（全部库级权限）"])

    def test_non_dba_rows_are_summarised(self):
        """非 DBA 授权不逐行列，只给一行汇总，避免报告过长。"""
        rows = [["ZDCL", "DB_OPER", "T1", "0（库）", "3388607", "不可转授"] for _ in range(50)]
        table = TableData(columns=["库名", "被授权者", "对象名", "对象类型", "权限值", "可否转授"],
                          rows=rows, parsed=True)
        parsed = checks.acl_table(table)
        self.assertEqual(len(parsed.rows), 1)
        self.assertIn("未发现 DBA/DBO 级授权", parsed.rows[0][-1])
        self.assertIn("50 条", parsed.rows[0][-1])

    def test_combo_mask_is_not_partial(self):
        """组合权限必须全部位都置位：3388607 只覆盖部分库级位，不能算 DBA/DBO。"""
        names = checks.acl_names(3388607)
        self.assertNotIn("DBA（全部库级权限）", names)
        self.assertNotIn("DBO（含收授权）", names)
        self.assertIn("授权", names)

    def test_sso_is_not_ss_admin(self):
        """0x40000000 只是安全标记（SSO），不是安全管理（0xC0000000）。"""
        self.assertEqual(checks.acl_names(0x40000000), ["安全标记"])
        combined = checks.acl_names(0xC0000000)
        self.assertIn("安全标记", combined)
        self.assertIn("安全管理", combined)

    def test_table_matches_conclusion(self):
        """表格里标了 DBA，结论就必须是建议——两边不能打架。"""
        table = TableData(columns=["库名", "权限值"],
                          rows=[["PORTAL", str(0x7FFFFF)]], parsed=True)
        parsed = checks.acl_table(table)
        status, text = checks.evaluate_acls([parsed])
        self.assertIn("DBA", parsed.rows[0][-1])
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("DBA", text)

    def test_dba_is_advice(self):
        """DBA 授权属于「建议」——要复核，但不是故障。"""
        table = TableData(columns=["GRANTEE_ID", "AUTHORITY"],
                          rows=[["3", str(0x7FFFFF)]], parsed=True)
        status, text = checks.evaluate_acls([checks.acl_table(table)])
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("DBA", text)

    def test_normal_grant_is_ok(self):
        table = TableData(columns=["GRANTEE_ID", "AUTHORITY"], rows=[["3", "1"]], parsed=True)
        status, _ = checks.evaluate_acls([checks.acl_table(table)])
        self.assertEqual(status, STATUS_OK)


class ThreadDictTest(unittest.TestCase):
    def test_state_dict_covers_0_to_26(self):
        """线程状态字典必须覆盖 0-26（曾因抓文档截断只到 17）。"""
        self.assertEqual(sorted(checks.THD_STATE_NAMES), list(range(27)))

    def test_type_dict_covers_1_to_36(self):
        self.assertEqual(sorted(checks.THD_TYPE_NAMES), list(range(1, 37)))

    def test_unknown_state_falls_back(self):
        table = TableData(columns=["NODEID", "TYPE", "STATE", "数量"],
                          rows=[["1", "9", "99", "2"]], parsed=True)
        result = checks.thread_table(table)
        self.assertEqual(result.rows[0][-1], "未知状态")


class ChecksDefinitionTest(unittest.TestCase):
    def test_all_checks_have_parts_and_section(self):
        for check in checks.CHECKS:
            self.assertTrue(check.parts, check.key)
            for part in check.parts:
                self.assertTrue(part.sql.strip(), check.key)
                self.assertIn(part.render, ("table", "kv", "code"), check.key)
            self.assertTrue(check.section, check.key)
            self.assertTrue(check.title, check.key)

    def test_sections_are_unique_and_ordered(self):
        def key(section):
            return tuple(int(part) for part in section.split(".") if part.isdigit())

        sections = [check.section for check in checks.CHECKS]
        self.assertEqual(sections, sorted(sections, key=key))
        self.assertEqual(len(sections), len(set(sections)))


class TempSpaceCheckTest(unittest.TestCase):
    def _files(self, *sizes):
        return TableData(columns=["NODEID", "PATH", "FILE_NO", "MAX_SIZE", "STEP_SIZE", "CURR_SIZE"],
                         rows=[["1", f"/x/TEMP{i}.DBF", str(i), "10240", "2048", str(size)]
                               for i, size in enumerate(sizes, 1)],
                         parsed=True)

    def test_within_initial_size(self):
        status, text = checks.evaluate_temp_space([self._files(2048), _single("2048")])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("未超过初始尺度", text)

    def test_grown_beyond_initial_size(self):
        status, text = checks.evaluate_temp_space([self._files(4096), _single("2048")])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("超过初始尺度", text)

    def test_near_max_size_warns(self):
        files = TableData(columns=["NODEID", "PATH", "FILE_NO", "MAX_SIZE", "STEP_SIZE", "CURR_SIZE"],
                          rows=[["1", "/x/TEMP1.DBF", "1", "4096", "2048", "4000"]], parsed=True)
        status, text = checks.evaluate_temp_space([files, _single("2048")])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("max_size", text)


class SubsectionLabelTest(unittest.TestCase):
    """需求要求 3.5 细分为当前会话/各库连接数/节点连接分布，三段都要有小节标题。"""

    def test_session_subsections_labelled(self):
        check = next(c for c in checks.CHECKS if c.key == "sessions")
        labels = [part.label for part in check.parts]
        self.assertEqual(labels, ["当前会话情况", "各库连接数", "节点连接分布"])

    def test_param_parts_labelled(self):
        """重点参数表按 label 取建议值，缺 label 会导致建议值全部落空。"""
        check = next(c for c in checks.CHECKS if c.key == "params")
        self.assertTrue(all(part.label for part in check.parts))


class PartLabelAuditTest(unittest.TestCase):
    """多子项的检查项必须每个子项都有标题。

    空标题在报告里就是一张没有说明的裸表：3.5 曾整段没标题导致章节编号错位，
    3.2 / 3.12 则是两张表直接叠在一起，读者不知道第二张是什么。
    """

    def test_multi_part_checks_all_labelled(self):
        bad = []
        for c in checks.CHECKS:
            if len(c.parts) > 1:
                missing = [i for i, p in enumerate(c.parts, 1) if not p.label]
                if missing:
                    bad.append(f"{c.section} 第 {missing} 个子项")
        self.assertEqual(bad, [], "缺少子项标题：" + "；".join(bad))

    def test_gstore_and_temp_labels(self):
        for section, expected in (("3.2", ["存储状态分布", "默认副本数"]),
                                  ("3.12", ["TEMP 数据文件", "默认临时表空间尺度"])):
            check = next(c for c in checks.CHECKS if c.section == section)
            self.assertEqual([p.label for p in check.parts], expected)


class DescriptionConsistencyTest(unittest.TestCase):
    """描述必须与实现一致，改实现时别把旧说法留下。

    这几条都是需求变更后描述没跟着改、后来被查出来的。
    """

    def _desc(self, section):
        return next(c for c in checks.CHECKS if c.section == section).description

    def test_params_does_not_claim_malloc_once_range(self):
        """需求16 第1条明确去掉了「max_malloc_once 介于哈希内存与 SGA 之间」。"""
        self.assertNotIn("单次分配", self._desc("3.3"))

    def test_memory_counts_four_aspects(self):
        """3.4 只有 4 个子项，SGA 峰值是从内存状态里算的，不是第五个维度。"""
        self.assertIn("四个方面", self._desc("3.4"))
        self.assertNotIn("五个维度", self._desc("3.4"))
        self.assertNotIn("system_sga_mem、max_hash_mem", self._desc("3.4"))

    def test_sessions_mentions_connection_stats(self):
        """需求3 第6条要求 3.5 有三段，描述不能只讲会话。"""
        desc = self._desc("3.5")
        self.assertIn("连接数", desc)
        self.assertIn("连接分布", desc)

    def test_resend_mentions_cumulative(self):
        """3.7 是累计计数，只比增量，描述必须写清楚。"""
        self.assertIn("累计", self._desc("3.7"))
        self.assertIn("增量", self._desc("3.7"))

    def test_datafiles_mentions_nodes(self):
        """3.11 的 show dir 是逐节点执行的。"""
        self.assertIn("节点", self._desc("3.11"))


class MemoryCheckTest(unittest.TestCase):
    """SGA 峰值达到 max_hash_mem 的 90% 要告警。"""

    def _tables(self, peak_blocks, blk=8192):
        """3.4 只有 4 段；max_hash_mem 由 3.3 通过 shared 传入。"""
        empty = TableData(columns=["X"], rows=[], parsed=True)
        mem = TableData(
            columns=["NODE_ID", "PEAK_SGA_MEM", "SGA_BLK_SIZE",
                     "TOTAL_SWAP_MEM", "FREE_SWAP_MEM"],
            rows=[["1", str(peak_blocks), str(blk), "100", "100"]], parsed=True)
        return [empty, empty, empty, mem]

    def test_sga_peak_near_limit(self):
        # 4000 块 × 8192B ≈ 31.25 MB；上限 34 MB，比例约 92%
        status, text = checks.evaluate_memory(self._tables(4000),
                                              shared={"max_hash_mem": "34"})
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("排序内存峰值接近上限", text)
        self.assertIn("分配系统全局区内存失败", text)

    def test_sga_peak_below_limit_is_ok(self):
        status, text = checks.evaluate_memory(self._tables(1000),
                                              shared={"max_hash_mem": "4096"})
        self.assertEqual(status, STATUS_OK)
        self.assertIn("SGA 峰值", text)

    def test_without_shared_skips_ratio_check(self):
        """拿不到 max_hash_mem 时只记录峰值，不误判。"""
        status, text = checks.evaluate_memory(self._tables(4000))
        self.assertEqual(status, STATUS_OK)
        self.assertIn("SGA 峰值", text)


class StorageLayoutTest(unittest.TestCase):
    """存储分项的标签数组与 parts 必须一一对应，加子项时不能漏改。"""

    def test_storage_labels_align_with_parts(self):
        check = next(c for c in checks.CHECKS if c.key == "storage")
        self.assertEqual(len(checks.STORAGE_LABELS), len(check.parts),
                         "STORAGE_LABELS 与 storage 的 parts 数量不一致")


class ClusterHostTest(unittest.TestCase):
    """show clusters 里的 14320 是数据库 UDP 端口，SSH 要用纯 IP。"""

    def test_strip_db_port(self):
        table = TableData(columns=["NODE_ID", "IP"],
                          rows=[["1", "192.0.2.150:14320"],
                                ["2", "192.0.2.151:14320"]], parsed=True)
        self.assertEqual(checks.cluster_hosts(table),
                         ["192.0.2.150", "192.0.2.151"])

    def test_multi_port_cell_is_one_node(self):
        """一个单元格里塞了多个 ip:port 时，那是同一节点的多个数据库端口。

        现场 NODE_IP 写成 `192.0.2.2:51001,192.0.2.2:51002,...`，
        整串被当成主机名去 ssh，结果报「SSH 免密不可用」。
        """
        table = TableData(
            columns=["NODE_ID", "IP"],
            rows=[["1", "192.0.2.2:51001,192.0.2.2:51002,"
                       "192.0.2.2:51003,192.0.2.2:51004"],
                  ["2", "192.0.2.3:51001,192.0.2.3:51002"]],
            parsed=True)
        self.assertEqual(checks.cluster_hosts(table), ["192.0.2.2", "192.0.2.3"])

    def test_multi_nic_is_one_node(self):
        """多网卡：同一台机器两个 IP，只算一个节点，第二个留作备用。"""
        table = TableData(columns=["NODE_ID", "IP"],
                          rows=[["1", "192.0.2.11:51001,192.0.2.12:51002"]],
                          parsed=True)
        self.assertEqual(checks.cluster_hosts(table), ["192.0.2.11"])
        self.assertEqual(checks.cluster_host_aliases(table),
                         {"192.0.2.11": ["192.0.2.12"]})

    def test_multi_port_cell_with_spaces(self):
        table = TableData(columns=["NODE_ID", "IP"],
                          rows=[["1", "198.51.100.1:51001, 198.51.100.1:51002"]], parsed=True)
        self.assertEqual(checks.cluster_hosts(table), ["198.51.100.1"])

    def test_zero_address_normalised(self):
        """0.0.0.0:0 表示本节点，归一化后按本机去重。"""
        self.assertEqual(checks.strip_port("0.0.0.0:0"), "127.0.0.1")
        self.assertEqual(checks.strip_port("0.0.0.0"), "127.0.0.1")

    def test_plain_ip_and_ipv6_untouched(self):
        self.assertEqual(checks.strip_port("198.51.100.1"), "198.51.100.1")
        self.assertEqual(checks.strip_port("fe80::1"), "fe80::1")

    def test_nodes_bare(self):
        from xginspect import nodes
        self.assertEqual(nodes._bare("192.0.2.150:14320"), "192.0.2.150")
        self.assertEqual(nodes._bare("fe80::1"), "fe80::1")


class NoDataStatusTest(unittest.TestCase):
    """没取到数据时不能判「正常」——那是没有依据的结论。

    之前 3.5 / 3.11 在无数据时返回 ok，文案却写「请人工确认」，
    报告里就会出现「正常」和「需人工确认」并存。
    """

    def test_sessions_without_data_is_skip(self):
        empty = TableData(parsed=True)
        status, text = checks.evaluate_sessions([empty, empty, empty])
        self.assertEqual(status, STATUS_SKIP)
        self.assertIn("无法判断", text)

    def test_datafiles_unparsed_is_skip(self):
        status, text = checks.evaluate_datafiles([TableData(raw="乱码", parsed=False)])
        self.assertEqual(status, STATUS_SKIP)
        self.assertIn("无法判断", text)

    def test_memory_without_swap_is_warn(self):
        """其余指标正常、只有 SWAP 取不到时，不能整体给「正常」。"""
        empty = TableData(parsed=True)
        mem = TableData(columns=["NODEID", "PEAK_SGA_MEM", "SGA_BLK_SIZE"],
                        rows=[["1", "100", "4096"]], parsed=True)
        status, text = checks.evaluate_memory([empty, empty, empty, mem],
                                              {"max_hash_mem": "4096"})
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("SWAP", text)

    def test_params_missing_tables_counted(self):
        """只传 2 个参数表时，不能声称「已采集 17 个」。"""
        parts = [TableData(columns=[n.upper(), "V"], rows=[[n.upper(), "64"]], parsed=True)
                 for n in checks.PARAM_ORDER[:2]]
        status, text = checks.evaluate_params(parts)
        self.assertIn("已采集 2/20", text)
        self.assertEqual(status, STATUS_WARN)


class BinlogCheckTest(unittest.TestCase):
    def test_disabled(self):
        dbs = TableData(columns=["DB_NAME", "REG_MODIFY"], rows=[["SYSTEM", "F"]], parsed=True)
        status, text = checks.evaluate_binlog([dbs, TableData(parsed=True), _single("0")])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("未启用 BINLOG", text)

    def _tables(self, file_no: str):
        dbs = TableData(columns=["DB_NAME", "REG_MODIFY"], rows=[["PORTAL", "T"]], parsed=True)
        streams = TableData(columns=["DB_ID", "PARTI_NO", "FILE_NO"],
                            rows=[["2", "0", file_no]], parsed=True)
        modify = TableData(columns=["DB_ID", "PARTI_NO", "MAX_FILE_NO"],
                           rows=[["2", "0", "100"]], parsed=True)
        return [dbs, streams, modify]

    def test_lag_warns(self):
        status, text = checks.evaluate_binlog(self._tables("10"))
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("已达到阈值", text)
        self.assertIn("实时同步", text)

    def test_single_file_lag_warns(self):
        """落后 1 个变更日志文件就要报：实时同步下正常应追平到 0。

        原来阈值是 50，落后 1 会判「无明显积压」，与现场判断相反。
        """
        status, text = checks.evaluate_binlog(self._tables("99"))
        self.assertEqual(status, STATUS_WARN)
        self.assertNotIn("无明显积压", text)

    def test_synced_ok(self):
        status, _ = checks.evaluate_binlog(self._tables("100"))
        self.assertEqual(status, STATUS_OK)


class ResendCheckTest(unittest.TestCase):
    """丢包重发是累计计数，绝对值再大也不能报警，只能比增量。"""

    def tearDown(self):
        checks.set_baseline({})

    @staticmethod
    def _table(rows):
        return TableData(columns=["NODEID", "TARG_NAME", "TARG_VALUE"],
                         rows=rows, parsed=True)

    def test_first_run_records_baseline(self):
        checks.set_baseline({})
        status, text = checks.evaluate_resend(
            [self._table([["1", "RESEND_MSG_NUM", "7528"],
                          ["3", "RESEND_MSG_NUM", "22197"]])])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("首次采集", text)
        self.assertIn("22,197", text)

    def test_large_absolute_value_is_not_a_warning(self):
        """现场真实数据：累计 22197，上次也是 22197，增量为 0，不应告警。"""
        checks.set_baseline({"1|RESEND_MSG_NUM": 7528, "3|RESEND_MSG_NUM": 22197})
        status, text = checks.evaluate_resend(
            [self._table([["1", "RESEND_MSG_NUM", "7528"],
                          ["3", "RESEND_MSG_NUM", "22197"]])])
        self.assertEqual(status, STATUS_OK)
        self.assertIn("增幅均在阈值", text)

    def test_delta_over_threshold_warns(self):
        checks.set_baseline({"3|RESEND_MSG_NUM": 22197})
        status, text = checks.evaluate_resend(
            [self._table([["3", "RESEND_MSG_NUM", "24500"]])])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("节点 3", text)
        self.assertIn("较上次增加 2,303", text)

    def test_per_node_baseline_not_mixed(self):
        """各节点同名指标必须分开比，否则一个涨一个不涨会被掩盖。"""
        checks.set_baseline({"1|RESEND_MSG_NUM": 100, "2|RESEND_MSG_NUM": 50000})
        status, text = checks.evaluate_resend(
            [self._table([["1", "RESEND_MSG_NUM", "5000"],
                          ["2", "RESEND_MSG_NUM", "50000"]])])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("节点 1", text)
        self.assertNotIn("节点 2", text)

    def test_legacy_flat_baseline_still_read(self):
        checks.set_baseline({"RESEND_MSG_NUM": 1000})
        status, text = checks.evaluate_resend(
            [self._table([["1", "RESEND_MSG_NUM", "3000"]])])
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("较上次增加 2,000", text)

    def test_empty_result_warns(self):
        status, _ = checks.evaluate_resend([TableData(columns=["X"], rows=[], parsed=True)])
        self.assertEqual(status, STATUS_WARN)


class ParamCheckTest(unittest.TestCase):
    def _tables(self, **overrides):
        base = {name: "1000" for name in checks.PARAM_ORDER}
        base.update({"system_sga_mem": "20480", "max_hash_mem": "4096",
                     "max_malloc_once": "1024", "max_hash_size": "100000000"})
        base.update(overrides)
        return [_single(base[name]) for name in checks.PARAM_ORDER]

    def test_hash_mem_must_be_less_than_sga(self):
        status, text = checks.evaluate_params(self._tables(max_hash_mem="30720"))
        self.assertEqual(status, STATUS_WARN)
        self.assertIn("应小于 system_sga_mem", text)

    def test_zero_limits_are_reported_as_suggestion(self):
        """0 值属于可优化项，判「建议」而不是「正常」。"""
        status, text = checks.evaluate_params(self._tables(max_trans_modify="0", max_loop_num="0"))
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("max_trans_modify", text)
        self.assertIn("max_loop_num", text)

    def test_new_version_rules(self):
        """12.10.13+：max_task_mem 应为 0，max_malloc_once 不超过 2047。"""
        tables = self._tables(max_task_mem="1024", max_malloc_once="4095")
        status, text = checks.evaluate_params(tables, shared={"db_version": "XuguDB 12.10.13"})
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("max_task_mem", text)
        self.assertIn("2047", text)

    def test_old_version_skips_new_rules(self):
        """12.8.5 不适用新规则，不应误报。"""
        tables = self._tables(max_task_mem="1024", max_malloc_once="4095")
        status, text = checks.evaluate_params(tables, shared={"db_version": "XuguDB 12.8.5"})
        self.assertNotIn("max_task_mem", text)

    def test_version_parsing(self):
        # show db_kernel 的格式：12.8.5-20260521-x86_64
        self.assertEqual(checks._version_tuple("12.10.13-20260521-x86_64"), (12, 10, 13))
        self.assertEqual(checks._version_tuple("XuguDB 12.10.13 (build 1)"), (12, 10, 13))
        self.assertIsNone(checks._version_tuple("unknown"))

    def test_param_count_in_description(self):
        """描述里的参数个数必须与 PARAM_ORDER 一致。

        需求2 列了 16 个，需求16 又加了 max_task_mem，描述写死「16 个」
        会和结论里的「已采集 17 个」对不上，用户一眼就能看出来。
        """
        check = next(c for c in checks.CHECKS if c.key == "params")
        self.assertIn(f"{len(checks.PARAM_ORDER)} 个重点参数", check.description)
        self.assertEqual(len(checks.PARAM_ORDER), len(check.parts))
        self.assertEqual(len(checks.PARAM_SPECS), len(checks.PARAM_ORDER))

    def test_summary_counts_only_collected(self):
        """取不到的参数不能计入「已采集 N 个」，否则同一句话自相矛盾。"""
        tables = self._tables()
        tables[checks.PARAM_ORDER.index("max_task_mem")] = TableData(
            columns=["V"], rows=[], parsed=True)
        _, text = checks.evaluate_params(tables)
        total = len(checks.PARAM_ORDER)
        self.assertIn(f"已采集 {total - 1}/{total} 个重点参数", text)
        self.assertIn("未获取到参数：max_task_mem", text)

    def test_small_buffer_pool_is_suggestion(self):
        """内存很大但缓冲池配得极小，属于明显失衡，要给建议。"""
        from unittest import mock
        # 同时把 max_hash_mem 压到 SGA 以下，避免触发无关的告警
        tables = self._tables(data_buff_mem="256", system_sga_mem="128",
                              max_hash_mem="32")
        with mock.patch.object(checks, "_mem_total_mb", return_value=522085):
            status, text = checks.evaluate_params(tables)
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("data_buff_mem", text)
        self.assertIn("明显低于参考值", text)

    def test_reasonable_buffer_pool_no_suggestion(self):
        from unittest import mock
        tables = self._tables(data_buff_mem="200000", system_sga_mem="60000")
        with mock.patch.object(checks, "_mem_total_mb", return_value=522085):
            status, text = checks.evaluate_params(tables)
        self.assertEqual(status, STATUS_OK)
        self.assertNotIn("明显低于参考值", text)

    def test_temp_space_unlimited_is_suggestion(self):
        status, text = checks.evaluate_params(self._tables(max_temp_space_size="-1"))
        self.assertEqual(status, STATUS_INFO)
        self.assertIn("max_temp_space_size", text)


if __name__ == "__main__":
    unittest.main()


class FallbackSqlTest(unittest.TestCase):
    """多行语句要能自动退回「压成一行」再试一次。

    现场：同一条多行 SQL 在控制台手工执行正常，工具执行却报
    `[E10049 L2 C1] 字段变量或函数"c"不存在`——控制台读多行 stdin 时错位。
    """

    @staticmethod
    def _part(section):
        return next(c for c in checks.CHECKS if c.section == section).parts[0]

    def test_multiline_gets_collapsed_fallback(self):
        from xginspect import runner
        cands = runner._candidates(self._part("2.3"))
        self.assertEqual(len(cands), 2)
        self.assertIn("\n", cands[0])
        self.assertNotIn("\n", cands[1])
        self.assertEqual(" ".join(cands[0].split()), cands[1])

    def test_plsql_is_not_collapsed(self):
        """PL/SQL 依赖 end; 与 / 分行，压行会坏掉。"""
        from xginspect import runner
        cands = runner._candidates(self._part("3.9"))
        for cand in cands:
            if cand.lstrip().lower().startswith(("declare", "begin")):
                self.assertIn("\n", cand, "PL/SQL 兜底语句被压行了")

    def test_fragmentation_prefers_plain_sql(self):
        """3.9 主语句必须是纯 SQL（能压行重试），PL/SQL 只作兜底。

        现场：PL/SQL 块从标准输入下发时控制台报 `[E19119 L41 C10] 字符不完整`，
        压行兜底对 PL/SQL 不适用，导致该项一直未执行。
        """
        from xginspect import runner
        cands = runner._candidates(self._part("3.9"))
        self.assertGreaterEqual(len(cands), 3, "应有 原语句/压行/PL/SQL 三种候选")
        self.assertFalse(cands[0].lstrip().lower().startswith("declare"))
        self.assertNotIn("\n", cands[1], "第二个候选应是压行版")
        self.assertTrue(cands[-1].lstrip().lower().startswith("declare"),
                        "PL/SQL 应作为最后的兜底")

    def test_single_line_unchanged(self):
        from xginspect import runner
        self.assertEqual(len(runner._candidates(self._part("2.1"))), 1)


class SqlLiteralQuotingTest(unittest.TestCase):
    """拼接语句里不要用「引号套引号」和「字符串里的分号」。

    现场：3.8 / 3.9 的 SQL 里用 '"' 拼双引号、用 ';' 拼分号，控制台解析
    时断在字面量里，报 `[E19119 L41 C10] 字符不完整`。改用 CHR(34)/CHR(59)。
    """

    SECTIONS = ("3.8", "3.9")

    def test_no_quote_in_quote_literal(self):
        """禁止用 '"' 拼双引号（控制台会断在字面量里），但正常的列名双引号不算。"""
        for sec in self.SECTIONS:
            sql = next(c for c in checks.CHECKS if c.section == sec).parts[0].sql
            with self.subTest(section=sec):
                self.assertNotIn("'\"'", sql, f"{sec} 仍在用单引号拼双引号")

    def test_no_semicolon_literal(self):
        for sec in self.SECTIONS:
            sql = next(c for c in checks.CHECKS if c.section == sec).parts[0].sql
            with self.subTest(section=sec):
                self.assertNotIn("';'", sql, f"{sec} 仍有 ';' 字面量")

    def test_uses_chr(self):
        for sec in self.SECTIONS:
            sql = next(c for c in checks.CHECKS if c.section == sec).parts[0].sql
            with self.subTest(section=sec):
                self.assertIn("CHR(34)", sql)
                self.assertIn("CHR(59)", sql)



class DanglingParenTest(unittest.TestCase):
    """行尾的 `(` 会让控制台把多行语句拆散。

    现场：2.3.6 / 2.3.7 报 `[E19132] 语法错误`，同一条语句在控制台里手工
    逐行输入却正常。全工具里只有这两处行尾是 `(`——`where exists (` 换行后，
    后面的子查询被当成新语句。
    """

    def test_no_sql_ends_with_open_paren(self):
        """所有语句（含兜底）都不允许行尾是 `(`。"""
        bad = []
        for check in checks.CHECKS:
            for index, part in enumerate(check.parts, 1):
                for sql in (part.sql,) + tuple(part.alternatives):
                    for line_no, line in enumerate(sql.splitlines(), 1):
                        if line.rstrip().endswith("("):
                            bad.append(f"{check.section}[{index}] L{line_no}")
        self.assertEqual(bad, [], "行尾悬空括号：" + "、".join(bad))

    def test_guard_merges_next_line(self):
        from xginspect import runner
        src = "where exists (\n    select 1\n    from t\n)"
        self.assertEqual(runner._join_dangling_paren(src),
                         "where exists (select 1\n    from t\n)")

    def test_guard_keeps_sql_without_dangling(self):
        from xginspect import runner
        src = "select 1\nfrom t\nwhere a = 1;"
        self.assertEqual(runner._join_dangling_paren(src), src)

    def test_guard_handles_trailing_spaces(self):
        from xginspect import runner
        self.assertEqual(runner._join_dangling_paren("in (   \n  select 1)"),
                         "in (select 1)")

    def test_subparti_candidates_have_no_dangling(self):
        """二级分区两条的候选语句都必须先给出无悬空括号的版本。"""
        from xginspect import runner
        check = next(c for c in checks.CHECKS if c.section == "2.3")
        for index in (5, 6):
            part = check.parts[index]
            first = runner._candidates(part)[0]
            with self.subTest(part=part.label):
                self.assertFalse(
                    any(line.rstrip().endswith("(") for line in first.splitlines()),
                    f"{part.label} 首选语句仍有悬空括号")



class CountStarTest(unittest.TestCase):
    """不要用 `count(*)`。

    现场数据库错误日志里记录到 `count(*)` 变成了 `c`（`字段变量或函数"C"不存在`），
    而同一条语句手工执行正常。`count(1)` 语义完全相同，但源码里不含 `*`，
    不会再被控制台/通配符处理碰到。
    """

    def test_no_count_star_in_sql(self):
        bad = []
        for check in checks.CHECKS:
            for index, part in enumerate(check.parts, 1):
                for sql in (part.sql,) + tuple(part.alternatives):
                    if "count(*)" in sql:
                        bad.append(f"{check.section}[{index}]")
        for label, sql, _ in files.LOG_STEPS:
            if "count(*)" in sql:
                bad.append(f"{files.LOG_SECTION}/{label or '延续'}")
        self.assertEqual(bad, [], "仍在使用 count(*)：" + "、".join(bad))

    def test_count_one_still_used(self):
        """反例：确实改成了 count(1)，不是把统计整个删掉。"""
        joined = " ".join(p.sql for c in checks.CHECKS for p in c.parts)
        self.assertIn("count(1)", joined)



class DerivedTableTest(unittest.TestCase):
    """不要用派生表（inline view）。

    现场：`from (select ...) t` 和 `join (select ...) x on ...` 在虚谷上
    都报 `[E19132] 语法错误`，而同一条语句手工执行也失败——不是传输问题，
    是这个写法不被支持。2.3.6 / 2.3.7 / 3.9 都踩过。
    """

    def test_no_derived_table(self):
        bad = []
        for check in checks.CHECKS:
            for index, part in enumerate(check.parts, 1):
                for sql in (part.sql,) + tuple(part.alternatives):
                    if re.search(r"(from|join)\s*\(\s*select", sql, re.I):
                        bad.append(f"{check.section}[{index}]")
        for label, sql, _ in files.LOG_STEPS:
            if re.search(r"(from|join)\s*\(\s*select", sql, re.I):
                bad.append(f"{files.LOG_SECTION}/{label or '延续'}")
        self.assertEqual(bad, [], "仍在使用派生表：" + "、".join(bad))

    def test_fragmentation_uses_having(self):
        """3.9 用 having 过滤，不靠外层 where。"""
        sql = next(c for c in checks.CHECKS if c.section == "3.9").parts[0].sql
        self.assertIn("having", sql.lower())
        self.assertIn("group by", sql.lower())

    def test_fragmentation_reports_table_size(self):
        """3.9 要带「表存储(GB)」，且必须 distinct 去重。

        这条语句为取 row_num/del_num 多 join 了 sys_all_stores，
        若该 join 非 1:1，`count(1)` 会把片数放大、存储虚高。
        """
        sql = next(c for c in checks.CHECKS if c.section == "3.9").parts[0].sql
        self.assertIn("表存储(GB)", sql)
        self.assertIn("count(distinct gsto.gsto_no)", sql.replace("\n", " "))
        self.assertIn("*8/1024.0", sql.replace("\n", " "))
        # 与 2.3 存储统计口径一致（每片 8MB）
        self.assertNotIn("count(*)", sql.lower())


class StorageSumTest(unittest.TestCase):
    """2.3 的求和不能按固定列索引取。

    现场：加「库ID」列后索引 1 从「存储(GB)」变成「库名」，
    求和全变 0，报告写「合计约 0.00 GB」，而表格里的数值是对的。
    """

    def _t(self, rows):
        return TableData(columns=["库ID", "库名", "存储(GB)"], rows=rows, parsed=True)

    def test_sum_with_db_id_column(self):
        table = self._t([["1", "SYSTEM", "0.62"], ["2", "AI_RPA", "2.27"],
                         ["3", "CJMALL_NEW", "5.17"], ["4", "SYNC_TEST", "0.02"]])
        self.assertAlmostEqual(checks._sum_column(table), 8.08, places=2)

    def test_sum_without_db_id_column(self):
        """旧版 2 列结果也要能算（演示数据仍是这种格式）。"""
        table = TableData(columns=["库名", "存储(GB)"],
                          rows=[["SYSTEM", "1.50"], ["AI_RPA", "2.50"]], parsed=True)
        self.assertAlmostEqual(checks._sum_column(table), 4.0, places=2)

    def test_missing_column_returns_zero(self):
        table = TableData(columns=["库名", "其他"], rows=[["A", "1"]], parsed=True)
        self.assertEqual(checks._sum_column(table), 0.0)

    def test_evaluate_storage_reports_total(self):
        tables = [self._t([["1", "SYSTEM", "0.62"], ["2", "AI_RPA", "2.27"]]),
                  self._t([["1", "SYSTEM", "0.01"], ["2", "AI_RPA", "1.06"]]),
                  self._t([["2", "AI_RPA", "1.12"]]),
                  TableData(), TableData(), TableData(), TableData(), TableData()]
        status, text = checks.evaluate_storage(tables)
        self.assertEqual(status, STATUS_OK)
        self.assertIn("2.89 GB", text)      # 0.62 + 2.27
        self.assertIn("堆表 1.07 GB", text)  # 0.01 + 1.06


class ThresholdOverrideTest(unittest.TestCase):
    """阈值覆盖：值相同不提示，值不同才生效。"""

    def test_same_value_is_not_reported(self):
        """config 里把默认值抄一遍时，不该每次启动都提示「已应用自定义阈值」。"""
        self.assertEqual(checks.apply_thresholds({"BACKUP_KEEP_DAYS": 3}), [])

    def test_different_value_is_applied(self):
        original = checks.BACKUP_KEEP_DAYS
        self.addCleanup(setattr, checks, "BACKUP_KEEP_DAYS", original)
        applied = checks.apply_thresholds({"BACKUP_KEEP_DAYS": 7})
        self.assertEqual(applied, ["BACKUP_KEEP_DAYS"])
        self.assertEqual(checks.BACKUP_KEEP_DAYS, 7)

    def test_slow_sql_threshold_configurable(self):
        original = checks.SLOW_SQL_COUNT_ADVICE
        self.addCleanup(setattr, checks, "SLOW_SQL_COUNT_ADVICE", original)
        self.assertEqual(checks.apply_thresholds({"SLOW_SQL_COUNT_ADVICE": 50}),
                         ["SLOW_SQL_COUNT_ADVICE"])
