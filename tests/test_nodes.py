"""集群节点访问相关的单元测试（不发起真实 SSH）。"""
import shlex
import unittest
from unittest import mock

from xginspect import nodes


class LocalAddressTest(unittest.TestCase):
    """本机识别失败会把本机当远程节点去连 ssh，必须先认出来。"""

    def test_hostname_i_fills_nic_addresses(self):
        with mock.patch.object(nodes.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout=b"203.0.113.150 192.0.2.5\n")
            addresses = nodes._collect_local()
        self.assertIn("203.0.113.150", addresses)
        self.assertIn("192.0.2.5", addresses)

    def test_is_local_matches_host_with_db_port(self):
        with mock.patch.object(nodes, "local_addresses",
                               return_value={"203.0.113.150"}):
            self.assertTrue(nodes.is_local("203.0.113.150:14320"))
            self.assertFalse(nodes.is_local("203.0.113.151:14320"))


class LegacyArgvFallbackTest(unittest.TestCase):
    """老版本控制台只认位置参数，必须留一条兜底。

    现场报错：`URL format set error: ip->nssl, port->0, db_name->5138,
    user_name->-h` —— `-s nssl -P ... -h ...` 被当成位置参数错位解析。
    而 `xgconsole nssl 127.0.0.1 5138 SYSTEM SYSDBA pwd` 能正常登录。
    """

    def _variants(self, **kwargs):
        seen = []

        def fake_ssh(host, command, timeout=15, stdin_text=None):
            seen.append(stdin_text or command)
            return "ok"

        with mock.patch.object(nodes, "remote_clients", return_value=["/opt/xgconsole"]), \
             mock.patch.object(nodes, "_ssh_text", side_effect=fake_ssh), \
             mock.patch.object(nodes, "_looks_ok", side_effect=[False, False, True]):
            nodes.remote_query("198.51.100.1", "/opt/XuguDB", "5138", "SYSDBA",
                               "pw123", "select 1;", **kwargs)
        return seen

    def test_stdin_password_keeps_positional_fallback(self):
        """口令走 stdin 时也要有位置参数写法兜底，否则老版本永远连不上。"""
        calls = self._variants(use_stdin=True, use_stdin_password=True)
        joined = " ".join(calls)
        self.assertIn("nssl 127.0.0.1", joined, "缺少位置参数兜底")
        self.assertNotIn("-s nssl", calls[-1], "最后一套应是纯位置参数")

    def test_legacy_variant_stdin_has_no_password(self):
        """老式位置参数的口令在命令行，stdin 只能有 SQL。

        之前共用 feeder，第三套会多发一行口令：控制台把口令当 SQL 执行，
        真正的 SQL 被顶成第二条语句，于是三套参数全部「不通过」。
        现场 192.0.2.2 的 `show dir` 就是这么失败的。
        """
        calls = self._variants(use_stdin=True, use_stdin_password=True)
        feeder = calls[-1].split("|")[0]
        self.assertNotIn("pw123", feeder, "老式参数的 stdin 不该再发口令")
        self.assertIn("select 1", feeder)

    def test_new_style_stdin_has_password(self):
        """新式写法从 stdin 读口令，feed 里必须带口令。"""
        calls = self._variants(use_stdin=True, use_stdin_password=True)
        feeder = calls[0].split("|")[0]
        self.assertIn("pw123", feeder)

    def test_new_style_tried_first(self):
        calls = self._variants(use_stdin=True, use_stdin_password=True)
        self.assertIn("-s nssl", calls[0], "新式写法应优先，口令不进 argv")


class ShellQuoteTest(unittest.TestCase):
    """拼进远端 shell 的文本必须整体被单引号包住。

    口令含单引号时，`-p 'x'; id; echo ''` 会让目标节点真的执行 id。
    """

    SAMPLES = ["simple", "Abc'123", "x'; id; echo '", "/opt/My DB", "a b\tc",
               "$(id)", "`id`", "a&&b", "a|b"]

    def test_roundtrip_through_posix_quoting(self):
        for raw in self.SAMPLES:
            with self.subTest(raw=raw):
                self.assertEqual(shlex.split(nodes._sh_quote(raw)), [raw])

    def test_empty_string(self):
        self.assertEqual(shlex.split(nodes._sh_quote("")), [""])


class RemoteQueryQuotingTest(unittest.TestCase):
    """整条远端脚本里，口令与用户名都要是单个 token。"""

    def _capture(self, **kwargs):
        seen = []

        def fake_ssh(host, command, timeout=15, stdin_text=None):
            seen.append(stdin_text if stdin_text is not None else command)
            return "ok"

        with mock.patch.object(nodes, "remote_clients", return_value=["/opt/xgconsole"]), \
             mock.patch.object(nodes, "_ssh_text", side_effect=fake_ssh), \
             mock.patch.object(nodes, "_looks_ok", return_value=True):
            ok, _ = nodes.remote_query("198.51.100.1", "/opt/XuguDB", "15198",
                                       "SYSDBA", "x'; id; echo '", "show version;",
                                       **kwargs)
        self.assertTrue(ok)
        return seen[0]

    def test_password_stays_one_token(self):
        script = self._capture(use_stdin=False)
        tokens = shlex.split(script)
        self.assertIn("x'; id; echo '", tokens, f"口令被拆开了：{tokens}")

    def test_stdin_password_variant_quoted(self):
        script = self._capture(use_stdin=True, use_stdin_password=True)
        tokens = shlex.split(script)
        self.assertIn("x'; id; echo '", tokens, f"口令被拆开了：{tokens}")


class RemoteClientTest(unittest.TestCase):
    """远程节点上的客户端可能叫 xgconsole_xxx，只认标准名会漏。"""

    def tearDown(self):
        nodes._CLIENT_CACHE.clear()

    def test_probe_finds_versioned_name(self):
        calls = []

        def fake(host, command, timeout=15):
            calls.append(command)
            if "command -v" in command:
                return ""
            return "/usr/local/bin/xgconsole_linux_x86_64_20260521\n"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            clients = nodes.remote_clients("198.51.100.1", "/opt/X")
        self.assertEqual(clients, ["/usr/local/bin/xgconsole_linux_x86_64_20260521"])
        self.assertTrue(any("Client/xgconsole" in c for c in calls))

    def test_exact_name_comes_first(self):
        def fake(host, command, timeout=15):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            return "/usr/local/bin/xgconsole_linux\n/usr/bin/xgconsole\n"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            clients = nodes.remote_clients("198.51.100.1")
        self.assertEqual(clients, ["/usr/bin/xgconsole", "/usr/local/bin/xgconsole_linux"])

    def test_query_falls_back_to_second_client(self):
        used = []

        def fake(host, command, timeout=15):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            if "Client/xgconsole" in command or "for f in" in command:
                return "/usr/bin/xgconsole\n/opt/xgconsole_v2\n"
            if command.startswith("/usr/bin/xgconsole") or "/usr/bin/xgconsole " in command:
                used.append("/usr/bin/xgconsole")
                return "invalid user or password"
            used.append("/opt/xgconsole_v2")
            return "+------+\n| OK   |\n+------+\n"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            ok, text = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                          "show dir '/';")
        self.assertTrue(ok)
        self.assertIn("/opt/xgconsole_v2", used)

    def test_failure_message_lists_candidates(self):
        def fake(host, command, timeout=15):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            if "for f in" in command:
                return "/opt/xgconsole_v2\n"
            return "connection information error"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            ok, text = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                          "show dir '/';")
        self.assertFalse(ok)
        self.assertIn("xgconsole", text)
        self.assertIn("connection information error", text)

    def test_shell_wrapper_error_is_failure(self):
        """外壳脚本指向不存在的二进制时，中文 locale 的报错也必须判为失败。"""
        broken = ("/usr/bin/xgconsole:行1: /usr/local/xgconsole/"
                  "xgconsole_linux_aarch64_2.1.2/xgconsole_linux_aarch64_2.1.2: "
                  "没有那个文件或目录")
        self.assertFalse(nodes._looks_ok(broken))
        english = ("/usr/bin/xgconsole: line 1: /opt/x/xgconsole: "
                   "No such file or directory")
        self.assertFalse(nodes._looks_ok(english))

    def test_auth_failure_is_not_success(self):
        self.assertFalse(nodes._looks_ok("ERROR: invalid user or password"))
        self.assertFalse(nodes._looks_ok("连接失败：用户名或密码错误"))

    def test_valid_table_is_success(self):
        self.assertTrue(nodes._looks_ok("+------+\n| DIR  |\n+------+"))
        self.assertFalse(nodes._looks_ok("   "))

    def test_query_skips_broken_wrapper(self):
        """坏掉的 /usr/bin/xgconsole 要跳过，继续试下一个客户端直到成功。"""
        broken = "/usr/bin/xgconsole:行1: /opt/x/xgconsole: 没有那个文件或目录"
        used = []

        def fake(host, command, timeout=15):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            if "for f in" in command:
                return "/opt/xgconsole_v2\n"
            if "/usr/bin/xgconsole " in command:
                used.append("/usr/bin/xgconsole")
                return broken
            used.append("/opt/xgconsole_v2")
            return "+------+\n| OK   |\n+------+"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            ok, text = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                          "show dir '/';")
        self.assertTrue(ok)
        self.assertIn("OK", text)
        self.assertIn("/opt/xgconsole_v2", used)
        # 客户端本身跑不起来时换参数没用，不该把新老两套都试一遍
        self.assertEqual(used.count("/usr/bin/xgconsole"), 1)

    def test_successful_client_is_cached(self):
        probes = []

        def fake(host, command, timeout=15):
            if "command -v" in command:
                probes.append("which")
                return "/usr/bin/xgconsole\n"
            if "for f in" in command:
                probes.append("probe")
                return ""
            return "+------+\n| OK   |\n+------+\n"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw", "select 1")
            nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw", "select 2")
        self.assertEqual(probes.count("which"), 1, "第二次应直接复用缓存")


class SshStdinTest(unittest.TestCase):
    """脚本走标准输入，ssh 的 argv 里就看不到口令。"""

    def test_stdin_text_passed_through(self):
        captured = {}

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["input"] = kwargs.get("input")
            return mock.Mock(returncode=0, stdout=b"ok")

        with mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(nodes.subprocess, "run", side_effect=fake_run):
            out = nodes._ssh_text("198.51.100.1", "sh -s", 10, stdin_text="echo hi")
        self.assertEqual(out, "ok")
        self.assertEqual(captured["args"][-1], "sh -s")
        self.assertEqual(captured["input"], b"echo hi")

    def test_no_stdin_keeps_input_none(self):
        captured = {}

        def fake_run(args, **kwargs):
            captured["input"] = kwargs.get("input")
            return mock.Mock(returncode=0, stdout=b"ok")

        with mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(nodes.subprocess, "run", side_effect=fake_run):
            nodes._ssh_text("198.51.100.1", "ls")
        self.assertIsNone(captured["input"])


class RemoteStdinQueryTest(unittest.TestCase):
    """远程执行的两个安全开关。"""

    def tearDown(self):
        nodes._CLIENT_CACHE.clear()
        nodes._STDIN_FALLBACK.clear()

    @staticmethod
    def _fake(record):
        def fake(host, command, timeout=15, stdin_text=None):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            if "for f in" in command:
                return ""
            record.append((command, stdin_text))
            return "+------+\n| OK   |\n+------+"
        return fake

    def test_script_goes_through_stdin(self):
        record = []
        with mock.patch.object(nodes, "_ssh_text", side_effect=self._fake(record)):
            ok, _ = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                       "show dir '/';", use_stdin=True)
        self.assertTrue(ok)
        self.assertEqual(record[0][0], "sh -s", "ssh 的命令参数应只有 sh -s")
        self.assertIn("xgconsole", record[0][1])
        self.assertNotIn("pw", record[0][0], "口令不能出现在 ssh 的参数里")

    def test_stdin_password_drops_p_flag(self):
        record = []
        with mock.patch.object(nodes, "_ssh_text", side_effect=self._fake(record)):
            ok, _ = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                       "show dir '/';", use_stdin=True,
                                       use_stdin_password=True)
        self.assertTrue(ok)
        script = record[0][1]
        self.assertNotIn("-p '", script, "开启后不应再传 -p")
        self.assertTrue(script.startswith("printf '%s\\n' 'pw'"),
                        f"口令应作为 stdin 第一行，实际：{script[:60]}")

    def test_sh_s_failure_is_recorded(self):
        """sh -s 不被接受时要留痕，否则无法确认开关到底有没有生效。"""
        def fake(host, command, timeout=15, stdin_text=None):
            if "command -v" in command:
                return "/usr/bin/xgconsole\n"
            if "for f in" in command:
                return ""
            if command == "sh -s":
                return None          # 目标节点不接受 sh -s
            return "+------+\n| OK   |\n+------+"

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            ok, _ = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                       "show dir '/';", use_stdin=True)
        self.assertTrue(ok, "退回参数形式后仍应成功")
        self.assertIn("198.51.100.1", nodes.stdin_fallbacks())

    def test_without_flags_keeps_old_behaviour(self):
        record = []
        with mock.patch.object(nodes, "_ssh_text", side_effect=self._fake(record)):
            ok, _ = nodes.remote_query("198.51.100.1", "/opt/X", "5138", "SYSDBA", "pw",
                                       "show dir '/';")
        self.assertTrue(ok)
        self.assertIn("-p 'pw'", record[0][0])
        self.assertIsNone(record[0][1])


class RemoteFilesTest(unittest.TestCase):
    """find -printf 在部分系统不可用，必须有 ls 兜底。"""

    LS_OUTPUT = (
        "total 12\n"
        "drwxr-xr-x 2 xugu xugu 4096 2026-10-27_10:00 20261027\n"
        "-rw-r--r-- 1 xugu xugu 1024 2026-10-27_09:00 a.trc\n"
        "-rw-r--r-- 1 xugu xugu 2048 2026-10-26_08:00 b.trc\n"
        "-rw-r--r-- 1 xugu xugu  512 2026-10-26_07:00 .hidden\n"
    )

    def test_ls_fallback_skips_dirs_and_hidden(self):
        with mock.patch.object(nodes, "_ssh_text", return_value=self.LS_OUTPUT):
            rows = nodes._remote_files_via_ls("198.51.100.1", "/d", "*.trc")
        self.assertEqual([r[0] for r in rows], ["a.trc", "b.trc"])
        self.assertEqual(rows[0][1], "1024")

    def test_find_empty_falls_back_to_ls(self):
        calls = []

        def fake(host, command, timeout=15):
            calls.append(command)
            if "printf" in command:
                return ""                      # find -printf 不支持
            return self.LS_OUTPUT

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            rows = nodes.remote_files("198.51.100.1", "/d", "*.trc")
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("ls -l" in c for c in calls))


class SshUserTest(unittest.TestCase):
    """目标节点要求的登录账号可能不是运行 run.sh 的账号。"""

    def tearDown(self):
        nodes.set_ssh_user("")

    def test_user_prefix(self):
        nodes.set_ssh_user("xxx")
        self.assertEqual(nodes._target("198.51.100.1"), "xxx@198.51.100.1")

    def test_no_user_keeps_bare_host(self):
        nodes.set_ssh_user("")
        self.assertEqual(nodes._target("198.51.100.1"), "198.51.100.1")


class HostAliasFallbackTest(unittest.TestCase):
    """多网卡节点：主地址连不上时改用备用地址。

    现场 `192.0.2.11:51001,192.0.2.12:51002` 是同一台机器的两块网卡，
    业务网卡不一定通，管理网卡往往才是可达的那个。
    """

    def tearDown(self):
        nodes.set_host_aliases({})
        nodes._SSH_ERRORS.clear()

    def test_falls_back_to_alias(self):
        def fake(host, port, command="true"):
            return host == "192.0.2.12" and port == "22"

        nodes.set_host_aliases({"192.0.2.11": ["192.0.2.12"]})
        with mock.patch.object(nodes, "_probe", side_effect=fake):
            self.assertEqual(nodes.resolve_ssh_port("192.0.2.11"), "22")
        self.assertEqual(nodes._address("192.0.2.11"), "192.0.2.12")
        self.assertEqual(nodes._target("192.0.2.11"), "192.0.2.12")

    def test_primary_used_when_reachable(self):
        nodes.set_host_aliases({"192.0.2.11": ["192.0.2.12"]})
        with mock.patch.object(nodes, "_probe", return_value=True):
            self.assertEqual(nodes.resolve_ssh_port("192.0.2.11"), "22")
        self.assertEqual(nodes._address("192.0.2.11"), "192.0.2.11")

    def test_both_unreachable(self):
        nodes.set_host_aliases({"192.0.2.11": ["192.0.2.12"]})
        with mock.patch.object(nodes, "_probe", return_value=False):
            self.assertIsNone(nodes.resolve_ssh_port("192.0.2.11"))


class SshFailureReasonTest(unittest.TestCase):
    """「SSH 免密不可用」必须带上 ssh 的原话。

    现场只看到「SSH 免密不可用」，不知道是密钥没配、主机密钥变了还是端口不对，
    而手工 ssh 明明是通的——没有原因就无法判断。
    """

    def tearDown(self):
        nodes._SSH_ERRORS.clear()

    def test_probe_records_stderr(self):
        with mock.patch.object(nodes, "resolve_ssh_port", return_value="22"), \
             mock.patch.object(nodes.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=255,
                                         stderr=b"Permission denied (publickey).\n")
            self.assertFalse(nodes._probe("198.51.100.9", "22"))
        self.assertIn("Permission denied", nodes.ssh_error("198.51.100.9"))

    def test_failure_text_includes_reason(self):
        nodes._SSH_ERRORS["198.51.100.9"] = "Host key verification failed."
        self.assertEqual(nodes.ssh_failure_text("198.51.100.9"),
                         "SSH 免密不可用（Host key verification failed.）")

    def test_success_clears_reason(self):
        nodes._SSH_ERRORS["198.51.100.9"] = "old error"
        with mock.patch.object(nodes.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr=b"")
            self.assertTrue(nodes._probe("198.51.100.9", "22"))
        self.assertEqual(nodes.ssh_error("198.51.100.9"), "")

    def test_no_reason_keeps_short_text(self):
        self.assertEqual(nodes.ssh_failure_text("198.51.100.10"), "SSH 免密不可用")


class SshPortTest(unittest.TestCase):
    """SSH 端口来源优先级：显式指定 → ~/.ssh/config → 常见端口探测。"""

    def setUp(self):
        nodes.set_ssh_ports()

    def test_explicit_global_port(self):
        nodes.set_ssh_ports(global_port="2222")
        with mock.patch.object(nodes, "_probe", side_effect=lambda h, p: p == "2222"):
            self.assertEqual(nodes.resolve_ssh_port("198.51.100.9"), "2222")

    def test_explicit_per_node_port(self):
        nodes.set_ssh_ports(per_node={"198.51.100.9": "22022"})
        with mock.patch.object(nodes, "_probe", side_effect=lambda h, p: p == "22022"):
            self.assertEqual(nodes.resolve_ssh_port("198.51.100.9"), "22022")

    def test_config_port_used_before_common(self):
        with mock.patch.object(nodes, "_config_port", return_value="22022"), \
             mock.patch.object(nodes, "_probe", side_effect=lambda h, p: p == "22022"):
            self.assertEqual(nodes.resolve_ssh_port("198.51.100.8"), "22022")

    def test_falls_back_to_common_ports(self):
        with mock.patch.object(nodes, "_config_port", return_value=None), \
             mock.patch.object(nodes, "_probe", side_effect=lambda h, p: p == "22222"):
            self.assertEqual(nodes.resolve_ssh_port("198.51.100.7"), "22222")

    def test_explicit_port_does_not_fallback(self):
        """指定了端口就只认它，连不上不能偷偷试 22。"""
        nodes.set_ssh_ports(global_port="6139")
        with mock.patch.object(nodes, "_probe", side_effect=lambda h, p: p == "22"):
            self.assertIsNone(nodes.resolve_ssh_port("198.51.100.4"))

    def test_all_fail_returns_none(self):
        with mock.patch.object(nodes, "_config_port", return_value=None), \
             mock.patch.object(nodes, "_probe", return_value=False):
            self.assertIsNone(nodes.resolve_ssh_port("198.51.100.6"))

    def test_result_is_cached(self):
        calls = []

        def fake_probe(host, port):
            calls.append(port)
            return port == "22"

        with mock.patch.object(nodes, "_config_port", return_value=None), \
             mock.patch.object(nodes, "_probe", side_effect=fake_probe):
            nodes.resolve_ssh_port("198.51.100.5")
            first = len(calls)
            nodes.resolve_ssh_port("198.51.100.5")
        self.assertEqual(len(calls), first, "同一节点不应重复探测")


if __name__ == "__main__":
    unittest.main()


class RemoteFilesEmptyDirTest(unittest.TestCase):
    """远端目录不存在/为空时不能报「无法读取」。

    现场：`XHOME/BACKUP` 在三个节点上都不存在，`ls .../*` 通配符展不开、
    退出码 2，3.17 把 151/152 判成「无法核验的文件元数据」——而本机分支
    用 `is_dir()` 直接跳过了，所以只有远端受影响。
    """

    def test_missing_dir_returns_empty_list(self):
        with mock.patch.object(nodes, "_ssh_text", return_value=None):
            result = nodes._remote_files_via_ls("198.51.100.1", "/data/XHOME/BACKUP", "*")
        self.assertEqual(result, [], "目录不存在应返回空列表，而不是 None")

    def test_existing_but_unreadable_returns_none(self):
        """目录存在却读不到（权限等）仍要报失败，不能当成「没有文件」。"""

        def fake(host, command, timeout=15):
            if "test -d" in command:
                return "yes"
            return None

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            self.assertIsNone(
                nodes._remote_files_via_ls("198.51.100.1", "/data/BACKUP", "*"))

    def test_empty_dir_returns_empty_list(self):
        """目录存在但为空：ls 同样失败，应判「没有文件」。"""

        def fake(host, command, timeout=15):
            if "test -d" in command:
                return "yes"
            return ""          # ls 返回空输出（不是 None）

        with mock.patch.object(nodes, "_ssh_text", side_effect=fake):
            self.assertEqual(
                nodes._remote_files_via_ls("198.51.100.1", "/data/BACKUP", "*"), [])
