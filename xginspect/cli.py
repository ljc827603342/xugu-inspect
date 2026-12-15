"""命令行入口：默认只问连接信息与安装路径，其余全部使用内置默认值。"""
from __future__ import annotations

import argparse
import getpass
import os
import platform
import hashlib
import math
import tempfile
import shutil
import time
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import (checks, files, layout, nodes, parser, progress, runner,
               sqloverride, xgcli)
from .docxgen import Skeleton
from .htmlgen import render_html
from .logger import RunLogger
from .report import Report, toc_entries
from .xmlbuild import DocBuilder
from .checks import STATUS_LABEL

APP_DIR = Path(__file__).resolve().parent.parent
SKELETON = APP_DIR / "assets" / "report_skeleton.docx"
FIXTURES = APP_DIR / "fixtures" / "demo_outputs.json"
DEMO_INSTALL = APP_DIR / "fixtures" / "install"

DEFAULT_PORT = "5138"
DEFAULT_USER = "SYSDBA"


def _parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run.sh",
        description="虚谷数据库集群巡检：自动采集并生成 Word 巡检报告",
        epilog="参数按用途分组；只关心常用项时看「连接」和「采集范围」两组即可。",
    )

    conn = parser.add_argument_group("连接")
    conn.add_argument("--host", help="数据库 IP 地址（默认 127.0.0.1）")
    conn.add_argument("--port", default=None, help=f"数据库端口（默认 {DEFAULT_PORT}）")
    conn.add_argument("--user", default=None, help=f"SYSTEM 库用户（默认 {DEFAULT_USER}）")
    conn.add_argument("--password", default=None,
                      help="密码（不建议写在命令历史里，留空则交互输入）")
    conn.add_argument("--check", action="store_true", help="只验证连接")
    conn.add_argument("--timeout", type=_positive_int, default=None,
                      help="单条查询超时秒数；不指定则按语句类型自动分级"
                           "（show 15s、普通查询 60s、PL/SQL 与慢SQL 聚合 180s）")

    scope = parser.add_argument_group("采集范围")
    scope.add_argument("--only", default="",
                       help="只跑指定检查项，逗号分隔，如 3.13,3.17（依赖会自动补齐）")
    scope.add_argument("--skip", default="",
                       help="跳过指定检查项，逗号分隔，如 3.9,3.11")
    scope.add_argument("--concurrency", type=_positive_int, default=0,
                       help="并发采集度，默认 4，最大 8；填 1 表示串行（便于排查）")
    scope.add_argument("--max-runtime", type=_non_negative_int, default=None,
                       help="总时长上限（秒），超时后中止后续检查并出部分报告；默认不限制")

    locate = parser.add_argument_group("目录定位")
    locate.add_argument("--install-dir", default=None,
                        help="数据库安装目录（默认按进程号/ps 自动识别），"
                             "用于定位 Server/SETUP 与 Server/XGLOG")
    locate.add_argument("--log-dir", default=None, help="XGLOG 目录；不填则自动查找")
    locate.add_argument("--pid", default=None,
                        help="数据库进程号；指定后按 ps -p 该进程推断安装目录")
    locate.add_argument("--node-dirs", default="",
                        help="手动指定节点安装目录，如 198.51.100.2=/home/xugu/XuguDB,198.51.100.3=/opt/XuguDB")

    remote = parser.add_argument_group("远程节点（SSH）")
    remote.add_argument("--ssh-user", default="",
                        help="节点间 SSH 登录用户；不填则用运行 run.sh 的账号")
    remote.add_argument("--ssh-port", default="",
                        help="节点间 SSH 端口；不填则依次尝试 ~/.ssh/config、22、2222、22222")
    remote.add_argument("--node-ssh-ports", default="",
                        help="按节点指定 SSH 端口，如 198.51.100.2=2222,198.51.100.3=2222")
    remote.add_argument("--check-nodes", action="store_true",
                        help="只检查各节点 SSH 是否可用、安装目录与 xgconsole 位置，不跑巡检")

    backup = parser.add_argument_group("备份检查")
    backup.add_argument("--backup-dirs", default="",
                        help="额外检查的备份目录（绝对路径，逗号分隔）；"
                             "备份不在 Server/BACKUP 时用")
    backup.add_argument("--backup-days", type=_non_negative_int, default=None,
                        help="备份有效期天数，默认 3；填 0 表示不限时间")

    security = parser.add_argument_group("口令安全")
    security.add_argument("--remote-stdin", dest="remote_stdin", action="store_true",
                          default=None,
                          help="远程执行改用 ssh 标准输入下发脚本，避免口令出现在 ssh 命令行"
                               "（默认开启）")
    security.add_argument("--no-remote-stdin", dest="remote_stdin", action="store_false",
                          help="关闭：远程执行改回把整条命令作为 ssh 参数")
    security.add_argument("--stdin-password", dest="stdin_password", action="store_true",
                          default=None,
                          help="口令改从标准输入交给 xgconsole，不用 -p（默认开启）")
    security.add_argument("--no-stdin-password", dest="stdin_password", action="store_false",
                          help="关闭：口令改回用 -p 传参")

    output = parser.add_argument_group("输出")
    output.add_argument("--output", help="报告输出目录（默认 ./output）")
    output.add_argument("--toc-update", action="store_true",
                        help="打开时自动重建目录以带页码（Word 会提示一次是否更新域）")
    output.add_argument("--dry-run", action="store_true", help="只采集并输出 JSON，不生成报告")
    output.add_argument("--dump-sql", action="store_true",
                        help="导出全部 SQL 到 sql_all.json 后退出，便于按版本修改")
    output.add_argument("--sql-file", default=None,
                        help=f"自定义 SQL 覆盖文件（默认 {sqloverride.OVERRIDE_NAME}）")

    other = parser.add_argument_group("其他")
    other.add_argument("--demo", action="store_true",
                       help="用内置样例数据生成报告（不需要数据库）")

    return parser.parse_args(argv)


def _ask(prompt: str, default: str = "", secret: bool = False) -> str:
    """交互式提问。

    提示必须写到 stderr 并立即 flush：`./run.sh ... | head` 这类用法下
    stdout 是管道、会被缓冲，用户看不到提示，就会以为程序卡死。
    """
    suffix = f" [{default}]" if default else ""
    text = f"{prompt}{suffix}: "
    if secret:
        return getpass.getpass(text) or default
    sys.stderr.write(text)
    sys.stderr.flush()
    return sys.stdin.readline().strip() or default


def _resolve_install_dir(args: argparse.Namespace) -> None:
    """安装目录：--install-dir > --pid > pgrep 自动发现（多个实例时询问）> ps 回退。"""
    if args.install_dir:
        return

    pid = getattr(args, "pid", None)
    if pid:
        detected = layout.install_dir_from_pid(pid)
        if detected:
            args.install_dir = detected
            return
        print(f"未从进程号 {pid} 识别到安装目录，改为自动查找。")

    pids = layout.service_pids()
    if len(pids) == 1:
        args.pid = pids[0]
        args.install_dir = layout.install_dir_from_pid(pids[0]) or ""
    elif len(pids) > 1:
        # 只丢一句「请输入进程号」等于让人盲猜：现场机器上 7 个实例都以
        # `-service` 结尾，不看安装目录根本分不清哪个是要巡检的库。
        print(f"检测到 {len(pids)} 个数据库实例，请指定需要巡检的进程号：")
        for candidate in pids:
            root = layout.install_dir_from_pid(candidate)
            print(f"  {candidate:>8}  {root or '（未能识别安装目录）'}")
        if not sys.stdin.isatty():
            raise SystemExit("检测到多个数据库实例，请用 --pid 指定需要巡检的进程号。")
        chosen = _ask("数据库进程号")
        if chosen:
            args.pid = chosen
            args.install_dir = layout.install_dir_from_pid(chosen) or ""
    if args.install_dir:
        return

    detected = layout.detect_install_dir()
    if detected:
        args.install_dir = detected
    elif not args.check:
        print("未识别到数据库安装目录，日志检查将按常见位置自动查找（可用 --install-dir 指定）。")


def _prompt_connection(args: argparse.Namespace) -> None:
    if args.demo:
        args.host = args.host or "192.0.2.21"
        args.port = args.port or DEFAULT_PORT
        args.user = args.user or DEFAULT_USER
        args.password = args.password or ""
        args.install_dir = args.install_dir or str(DEMO_INSTALL)
        return
    if not sys.stdin.isatty():
        if not args.host:
            raise SystemExit(
                "非交互环境下必须提供 --host 与 --password，"
                "例如：bash run.sh --host 198.51.100.1 --port 5138 --user SYSDBA --password 'xxx'"
            )
        if args.password is None:
            raise SystemExit("非交互环境下必须提供 --password")
        args.port = args.port or DEFAULT_PORT
        args.user = args.user or DEFAULT_USER
        return
    if not args.host:
        args.host = _ask("数据库 IP 地址", "127.0.0.1")
    if not args.port:
        args.port = _ask("端口", DEFAULT_PORT)
    if not args.user:
        args.user = _ask("SYSTEM 库用户", DEFAULT_USER)
    if args.password is None:
        args.password = _ask("密码", secret=True)
    if not args.host:
        raise SystemExit("必须提供数据库 IP 地址")


def _ensure_config(app_dir: Path) -> Path:
    """首次运行时生成带说明的 config.json，方便直接填。已存在则不动。"""
    path = app_dir / "config.json"
    if path.is_file():
        return path
    try:
        path.write_text(json.dumps(CONFIG_TEMPLATE, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except OSError:
        pass
    return path


CONFIG_TEMPLATE = {
    "_说明": "本文件分两块：「工具参数」记连接与运行选项，「判定阈值」控制报告结论。"
             "以下划线开头的键是说明文字，程序会忽略；命令行参数优先于这里的值。",

    "工具参数": {
        "_说明": "连接、目录、并发等运行参数。留空表示使用默认行为。",
        "_ssh_user": "节点间 SSH 登录账号，例如 deployer。留空则使用运行 run.sh 的账号。",
        "ssh_user": "",
        "_ssh_port": "节点间 SSH 端口，例如 19136。留空则依次尝试 ~/.ssh/config、22、2222、22222。",
        "ssh_port": "",
        "_node_ssh_ports": "各节点端口不同时单独指定，例如 {\"198.51.100.83\": \"19136\"}。",
        "node_ssh_ports": {},
        "_node_dirs": "各节点安装目录，自动识别不准时指定，例如 {\"198.51.100.83\": \"/xgudb/XuguDB\"}。",
        "node_dirs": {},
        "_install_dir": "数据库安装目录，例如 /xgudb/XuguDB。留空则按进程号推断或自动发现。",
        "install_dir": "",
        "_log_dir": "日志目录（XGLOG），留空则按安装目录推断。",
        "log_dir": "",
        "_backup_days": "备份有效期天数，默认 3；填 0 表示不限时间。",
        "backup_days": 3,
        "_concurrency": "并发采集度，默认 4，最大 8；填 1 表示串行（排查问题时用）。",
        "concurrency": 4,
        "_max_runtime": "总时长上限（秒）；0 表示不限制。超时后中止后续检查并出部分报告。",
        "max_runtime": 0,
        "_remote_stdin": "远程执行改用 ssh 标准输入下发脚本，口令不进 ssh 命令行。"
                         "默认 true；目标节点不支持 sh -s 时会自动退回参数形式。",
        "remote_stdin": True,
        "_stdin_password": "口令改从标准输入交给 xgconsole，不用 -p，连 execve 参数里都没有。"
                           "默认 true；控制台不支持时会自动退回 -p 并打印提示。",
        "stdin_password": True,
    },

    "判定阈值": {
        "_说明": "按对象分三组；改哪项填哪项，不填用默认值。分组只便于查找，不影响取值。",

        "数据库": {
            "_TRANS_GAP_WARN": "节点间事务号差，超过判警告。反映同步延迟，约等于相差的事务数。",
            "TRANS_GAP_WARN": 50,
            "_SESSION_COUNT_WARN": "单节点连接数，超过判警告。",
            "SESSION_COUNT_WARN": 900,
            "_SESSION_CONCENTRATE": "单节点连接占比，超过视为分布集中（建议级）。0.5 即 50%。",
            "SESSION_CONCENTRATE": 0.5,
            "_SESSION_MEM_WARN_MB": "单个连接的内存占用（MB），超过判警告。",
            "SESSION_MEM_WARN_MB": 1024,
            "_MEM_ITEM_WARN_MB": "内存监控项（如各类缓存/池）占用（MB），超过判警告。",
            "MEM_ITEM_WARN_MB": 1024,
            "_LONG_TRANSACTION_SECONDS": "事务执行时长（秒），超过判警告。",
            "LONG_TRANSACTION_SECONDS": 600,
            "_SGA_PEAK_RATIO_WARN": "SGA 峰值占 max_hash_mem 的比例，达到即警告。0.9 即 90%。",
            "SGA_PEAK_RATIO_WARN": 0.9,
            "_TEMP_FILE_WARN_GB": "单个临时表空间文件大小（GB），超过判警告。",
            "TEMP_FILE_WARN_GB": 10,
            "_LOCK_WAIT_COUNT_WARN": "同时处于等锁状态的线程数，超过判警告。",
            "LOCK_WAIT_COUNT_WARN": 10,
        },

        "日志与备份": {
            "_LICENSE_WARN_DAYS": "授权剩余天数，不足即警告。",
            "LICENSE_WARN_DAYS": 30,
            "_FRAGMENT_RATE_WARN": "表碎片率（%），超过判建议。",
            "FRAGMENT_RATE_WARN": 50.0,
            "_SLOW_SQL_COUNT_ADVICE": "慢SQL 记录条数，超过给调优建议。",
            "SLOW_SQL_COUNT_ADVICE": 10,
            "_BINLOG_LAG_WARN": "BINLOG 允许落后的变更日志文件数，达到即警告。",
            "BINLOG_LAG_WARN": 1,
        },

        "主机": {
            "_HOST_MEM_WARN": "主机内存使用率（%），超过判警告。",
            "HOST_MEM_WARN": 90,
            "_HOST_DISK_WARN": "数据库安装目录所在磁盘的使用率（%），超过判警告。",
            "HOST_DISK_WARN": 90,
        },
    },

    "_备注": "密码不写入本文件。数据库口令在运行时交互输入，或使用 --password 参数。",
}

def _load_config(app_dir: Path, *, quiet: bool = False) -> dict:
    """读取 config.json，并把新版本新增的键补进去（升级后旧配置仍可用）。

    以下划线开头的键是说明文字，读取时忽略，但写回时保留。
    """
    path = app_dir / "config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}

    # 新版结构：「工具参数」+「判定阈值」两大块；旧版是扁平键值对。
    # 这里统一拍平成内部使用的扁平字典，调用方无需感知结构差异。
    if "工具参数" in data or "判定阈值" in data:
        flat: dict = {}
        tools = data.get("工具参数")
        if isinstance(tools, dict):
            flat.update({k: v for k, v in tools.items() if not k.startswith("_")})
        limits = data.get("判定阈值")
        if isinstance(limits, dict):
            flat["thresholds"] = {k: v for k, v in limits.items()
                                  if not k.startswith("_")}
        return flat

    # 旧版扁平结构：补齐新版本引入的键，并写回文件让用户看得见。
    # 默认值取自「工具参数」块——模板顶层已经改成两大块，不能再直接遍历顶层。
    tools = CONFIG_TEMPLATE.get("工具参数", {})
    defaults = {k: v for k, v in tools.items() if not k.startswith("_")}
    notes = {k[1:]: v for k, v in tools.items() if k.startswith("_")}
    added = []
    for key, default in defaults.items():
        if key in data:
            continue
        data[key] = default
        note = notes.get(key)
        if note:
            data.setdefault(f"_{key}", note)
        added.append(key)
    if added:
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
            if not quiet:
                print(f"配置已补全新增项：{'、'.join(added)}（可在 config.json 中调整）")
        except OSError:
            pass

    return {k: v for k, v in data.items() if not k.startswith("_")}


SAFETY_DEFAULTS = {"remote_stdin": True, "stdin_password": True}


# 覆盖默认值会带来什么后果。只写用户看得懂的后果，不写实现细节。
_OVERRIDE_EFFECT = {
    "stdin_password": "关闭后口令会出现在 xgconsole 的命令行参数里",
    "remote_stdin": "关闭后远端脚本的口令会出现在 ssh 命令行里",
}


def _config_override_notices(conf: dict) -> List[str]:
    """列出被 config.json 覆盖掉的安全开关。

    提示里用带引号的 JSON 键名，是因为 config.json 里还有一个
    `_stdin_password` 说明行——改错成那一行不会有任何效果。
    """
    notices: List[str] = []
    for key, default in SAFETY_DEFAULTS.items():
        if key in conf and bool(conf[key]) != default:
            effect = _OVERRIDE_EFFECT.get(key, "")
            tail = f"；后果：{effect}" if effect else ""
            notices.append(
                f'config.json 里 "{key}" = {str(bool(conf[key])).lower()}，'
                f"已覆盖内置默认值 {str(default).lower()}{tail}。"
                f'如需恢复，把 "{key}" 这一行改成 {str(default).lower()} 或整行删掉'
                f"（注意不是 _ 开头的说明行）")
    return notices


def _positive_int(text: str) -> int:
    """argparse 类型：必须 >= 1。

    `--timeout -5` 会让 `subprocess.run(timeout=-5)` 立刻抛超时，整轮巡检变成
    21 项「未执行」，而报告上看不出是参数写错了；`--timeout 0` 则是 falsy，
    会被静默当成「没指定」退回自动分级。两者都不该悄悄通过。
    """
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"不是整数：{text}")
    if value < 1:
        raise argparse.ArgumentTypeError(f"必须大于 0：{text}")
    return value


def _non_negative_int(text: str) -> int:
    """argparse 类型：必须 >= 0（这几个参数的 0 有明确含义，见各自 help）。"""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"不是整数：{text}")
    if value < 0:
        raise argparse.ArgumentTypeError(f"不能为负数：{text}")
    return value


def _parse_sections(text: str) -> List[str]:
    """解析 --only / --skip 的章节号列表，中英文逗号都认。"""
    if not text:
        return []
    normalized = text.replace("，", ",").replace(" ", ",")
    return [token.strip() for token in normalized.split(",") if token.strip()]


def _parse_node_dirs(text: str) -> dict:
    """解析 --node-dirs：节点=安装目录，逗号分隔。"""
    result = {}
    for item in (text or "").split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        if key.strip() and value.strip():
            result[key.strip()] = value.strip()
    return result


def _local_clients(install_root: str = "") -> List[str]:
    """本机可用的 xgconsole：工具自带优先，其次 PATH，最后安装目录。

    `Path.glob()` 在无权限的目录上会抛 PermissionError（现场：
    `/opt/dmt-service/xugudb/Server-arm` 属于别的服务账号，当前用户读不了），
    这里逐段捕获——检查节点连通性不该因为一个目录读不了就整个崩掉。
    """
    found: List[str] = []
    arch = xgcli.ARCH_MAP.get(platform.machine().lower())
    if arch:
        # 巡检本身就是用自带的这个连库，它最该被列出来
        bundled = APP_DIR / "vendor" / "xgconsole" / arch / "xgconsole"
        try:
            if bundled.is_file():
                found.append(str(bundled))
        except OSError:
            pass
    which = shutil.which("xgconsole")
    if which and which not in found:
        found.append(which)
    if install_root:
        base = Path(install_root)
        for pattern in ("Client/xgconsole/xgconsole*", "Server/BIN/xgconsole*",
                        "BIN/xgconsole*"):
            try:
                matches = sorted(base.glob(pattern))
            except OSError:
                continue              # 目录不存在或无权限，换下一个模式
            for path in matches:
                try:
                    if path.is_file() and str(path) not in found:
                        found.append(str(path))
                except OSError:
                    continue
    return found


def _print_client(install_root: str, clients: List[str]) -> None:
    """打印 xgconsole 位置，并标明来源：工具自带 / PATH / 安装目录。"""
    if not clients:
        print(f"  {'':<16} xgconsole：未找到（PATH 与安装目录均无）")
        return
    path = clients[0]
    prefix = install_root.rstrip("/") + "/" if install_root else ""
    if str(APP_DIR / "vendor") in path:
        source = "工具自带"
    elif prefix and path.startswith(prefix):
        source = "安装目录"
    else:
        source = "PATH"
    more = f"，另有 {len(clients) - 1} 个候选" if len(clients) > 1 else ""
    print(f"  {'':<16} xgconsole：{path}（{source}{more}）")


def _report_nodes(console, node_dirs: dict, port: str, ssh_port: str = "",
                  ssh_user: str = "", local_dir: str = "") -> int:
    """逐个节点检查三件事：SSH 是否可用、安装目录、xgconsole 在哪。

    目录里有多少文件、多少子目录是巡检阶段的事，这里打出来只会把排查信息
    淹掉——`--check-nodes` 只回答「这个节点能不能被巡检到」。
    """
    args_ssh_user = ssh_user
    output = console.run("show clusters;")
    table = parser.parse(output, "show clusters;")
    hosts = checks.cluster_hosts(table)
    if not hosts:
        print("未能从 show clusters 解析出节点列表，原始输出如下：")
        print(" ".join(output.split())[:500])
        return 1

    local = nodes.local_addresses()
    print(f"集群节点 {len(hosts)} 个：")
    for host in hosts:
        if nodes.is_local(host, local):
            print(f"  {host:<16} 本机")
            root = node_dirs.get(host) or local_dir or layout.detect_install_dir()
            if not root:
                print(f"  {'':<16} 未识别到安装目录")
                continue
            print(f"  {'':<16} 安装目录：{root}")
            _print_client(root, _local_clients(root))
            continue
        if not nodes.ssh_ready(host):
            scope = ssh_port or ("自动探测：" + "/".join(nodes.COMMON_SSH_PORTS))
            print(f"  {host:<16} SSH 不可用（端口 {scope}）；请确认端口可达且已配免密")
            continue
        target = f"{args_ssh_user}@{host}" if args_ssh_user else host
        print(f"  {host:<16} SSH 可用，{target} 端口 {nodes.resolve_ssh_port(host)}")
        root = node_dirs.get(host) or nodes.remote_install_dir(host, port)
        if not root:
            candidates = nodes.remote_candidates(host)
            if candidates:
                print(f"  {host:<16} SSH 可用，但发现 {len(candidates)} 个实例："
                      f"{'、'.join(candidates[:4])}")
                print(f"  {'':<16} 请用 --node-dirs 指定，例如 "
                      f"{host}={candidates[0]}")
            else:
                print(f"  {host:<16} SSH 可用，但未识别到安装目录")
            continue
        print(f"  {'':<16} 安装目录：{root}")
        _print_client(root, nodes.remote_clients(host, root))
    return 0


def _verify_login(args: argparse.Namespace) -> bool:
    """用输入的用户名密码试连一次；失败直接退出，避免白跑一轮再生成废报告。"""
    if not args.password:
        print("登录失败：密码为空。")
        return False
    try:
        console = xgcli.XgConsole(APP_DIR, args.host, args.port, args.user, args.password,
                                  use_stdin_password=args.stdin_password)
        # 注意：`xgconsole` 对错口令固定记 2 条 Illegal login，这是控制台自身
        # 行为（终端/管道、有无 config.ini 都是 2 条），工具侧无法消除。
        # 工具能保证的是「只调用一次」，见 run() 里的 attempts 上限。
        output = console.run("show version;")
    except xgcli.ConsoleError as exc:
        print(f"登录失败：{exc}")
        return False
    table = parser.parse(output, "show version;")
    # 双保险：既看错误特征，也要求输出里真的有版本信息
    if parser.looks_like_error(output, table) or "XUGUDB" not in parser.strip_echo(
            parser.clean(output), "show version;").upper():
        print("登录失败：客户端未返回有效版本信息，请核对账号、端口及客户端输出。")
        return False
    print("登录成功")
    return True


VERSION = "2.18.8"


def _baseline_path(directory: Path, host: str, port: str) -> Path:
    target = [host.strip().casefold(), str(port), "SYSTEM"]
    digest = hashlib.sha256(json.dumps(target).encode("utf-8")).hexdigest()[:24]
    return directory / f"xginspect_baseline_{digest}.json"


def _load_baseline(directory: Optional[Path], host: str = "", port: str = "") -> dict:
    """旧基线没有实例身份，保留但不读取；损坏的数据不能用于计算增量。"""
    if directory is None or not host or not port:
        return {}
    path = _baseline_path(directory, host, port)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("_target") != [host.strip().casefold(), str(port), "SYSTEM"]:
            raise ValueError("实例标识不匹配")
        values = {k: v for k, v in data.items() if not k.startswith("_")}
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values.values()):
            raise ValueError("计数无效")
        return values
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, OverflowError):
        print(f"提示：基线不可用（{path.name}），本次不比较历史增量。")
        return {}


def _save_baseline(directory: Optional[Path], report: Report) -> None:
    """把本次的丢包重发/丢弃计数写入基线，供下次对比。"""
    if directory is None:
        return
    for item in report.results:
        if item.key != "resend" or not item.parts or item.status == "skip":
            continue
        table = item.parts[0].table
        name_idx = checks._column_index(table, "TARG_NAME")
        val_idx = checks._column_index(table, "TARG_VALUE")
        if name_idx is None or val_idx is None:
            return
        values = {
            "_说明": "上次巡检的监控基线，用于下次对比丢包重发增量；删除本文件不影响其他检查。",
            "_更新时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        node_idx = checks._column_index(table, "NODEID", "节点号")
        for row in table.rows:
            value = checks._num(checks._cell(row, val_idx))
            if value is None or not math.isfinite(value) or value < 0:
                continue
            name = checks._cell(row, name_idx)
            node = checks._cell(row, node_idx) if node_idx is not None else ""
            # 按「节点|指标」存：各节点同名指标的值不同，只按指标名会互相覆盖
            values[f"{node}|{name}" if node else name] = value
        if len(values) > 2:
            values["_target"] = [report.host.strip().casefold(), str(report.port), "SYSTEM"]
            path = _baseline_path(directory, report.host, report.port)
            tmp = None
            try:
                directory.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(directory),
                                                 prefix=path.stem + "-", delete=False) as handle:
                    tmp = Path(handle.name)
                    json.dump(values, handle, ensure_ascii=False, indent=2, allow_nan=False)
                os.replace(tmp, path)
            except OSError as exc:
                print(f"提示：基线未保存（{exc}），下次可能缺少本轮对照。")
            finally:
                if tmp is not None and tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
        return


def _section_key(section: str):
    return tuple(int(part) for part in section.split(".") if part.isdigit())


def _print_summary(report: Report) -> None:
    print("")
    print(f"目标实例 : {report.target}    账号: {report.user}")
    install = report.layout.install_dir if report.layout and report.layout.install_dir else "未提供"
    print(f"安装路径 : {install}")
    print(f"版本信息 : {report.version_text or '未获取'}")
    print("-" * 68)
    lines = [(item.section, item.title, item.status, item.analysis) for item in report.results]
    for section, title, status, analysis in sorted(lines, key=lambda row: _section_key(row[0])):
        print(f"[{STATUS_LABEL.get(status, status)}] {section} {title}: {analysis}")
    print("-" * 68)
    ok, info = report.count("ok"), report.count("info")
    warn, fail, skip = report.count("warn"), report.count("fail"), report.count("skip")
    print(f"合计 {len(report.results)} 项：正常 {ok}，建议 {info}，警告 {warn}，"
          f"异常 {fail}，未执行 {skip}")


def _write_json(report: Report, path: Path) -> None:
    payload = {
        "generated_at": report.generated_at.isoformat(timespec="seconds"),
        "target": report.target,
        "coverage": report.coverage,
        "user": report.user,
        "version": report.version_text,
        "checks": [
            {
                "section": item.section,
                "title": item.title,
                "status": item.status,
                "status_label": STATUS_LABEL.get(item.status, item.status),
                "analysis": item.analysis,
                # 兼容旧版结构：首个子项的结果同时放在检查项层级
                "sql": item.sql,
                "columns": item.table.columns,
                "rows": item.table.rows,
                "parsed": item.table.parsed,
                "parts": [
                    {
                        "label": part.label,
                        "sql": part.sql,
                        "error": part.error,
                        "columns": part.table.columns,
                        "rows": part.table.rows,
                        "parsed": part.table.parsed,
                    }
                    for part in item.parts
                ],
            }
            for item in report.results
        ],
        "host_info": [{"name": item.name, "value": item.value, "manual": item.manual, "alert": item.alert}
                      for item in report.host_info],
        "install": {
            "path": str(report.layout.install_dir) if report.layout and report.layout.install_dir else "",
            "server_dir": str(report.layout.server_dir) if report.layout and report.layout.server_dir else "",
            "exists": bool(report.layout and report.layout.exists),
            "config_files": list(report.layout.config_files) if report.layout else [],
            "changed_paths": list(report.layout.changed) if report.layout else [],
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _prepare_output(args: argparse.Namespace) -> Optional[int]:
    """提前确认输出目录可用。

    以前是等 21 项跑完、写报告时才 mkdir，路径写错就直接抛
    FileExistsError / PermissionError 的堆栈——既浪费几分钟，
    又让人看不出是哪一步出的问题。
    """
    folder = _output_dir(args)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"错误：输出目录不可用（{folder}）：{exc}")
        print("请用 --output 指定一个可写目录，或检查磁盘空间与权限。")
        return 2
    if not os.access(folder, os.W_OK):
        print(f"错误：输出目录不可写（{folder}），请换一个目录或调整权限。")
        return 2
    return None


def _output_dir(args: argparse.Namespace) -> Path:
    """报告输出目录：--output 未指定时用默认目录（args.output 为 None）。"""
    return Path(args.output) if args.output else APP_DIR / "output"


def _validate_sections(args: argparse.Namespace) -> bool:
    """--only / --skip 写了不存在的编号时拒绝运行。

    静默过滤会产出一份 0 项的「正常」报告，看起来像巡检通过，
    实际什么都没查——比直接报错危险得多。
    """
    bad = False
    for flag, raw in (("--only", args.only), ("--skip", args.skip)):
        unknown = runner.unknown_sections(_parse_sections(raw))
        if unknown:
            bad = True
            print(f"错误：{flag} 里的检查项不存在：{'、'.join(unknown)}")
    if bad:
        print("可用检查项：" + "、".join(runner.known_sections()))
    return not bad


def _stem_taken(folder: Path, name: str) -> bool:
    """同名报告是否已存在（docx / json / html 任一）。"""
    return any((folder / f"{name}{suffix}").is_file()
               for suffix in (".docx", ".json", ".html"))


def _default_output(args: argparse.Namespace, report: Report) -> Path:
    """报告路径。时间戳只到分钟，同一分钟内跑两次会互相覆盖，故加序号。

    这里不用 Path.with_suffix 拼后缀：主机名本身带点（127.0.0.1），
    最后一段点号会被当成后缀替换掉，文件名就断了。
    """
    stamp = report.generated_at.strftime("%Y%m%d_%H%M")
    folder = _output_dir(args)
    name = f"虚谷数据库巡检报告_{report.host}_{stamp}"
    candidate, index = name, 1
    while _stem_taken(folder, candidate):
        index += 1
        candidate = f"{name}_{index}"
    return folder / f"{candidate}.docx"


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parse_args(argv)
    run_log_path = None      # demo 模式下不写日志
    elapsed = None

    if args.dump_sql:
        target = APP_DIR / sqloverride.DUMP_NAME
        count = sqloverride.write_dump(target)
        print(f"已导出 {count} 条 SQL：{target}")
        return 0

    _ensure_config(APP_DIR)
    conf = _load_config(APP_DIR)
    # 安装目录、日志目录也允许写在配置里
    args.install_dir = args.install_dir or conf.get("install_dir") or None
    args.log_dir = args.log_dir or conf.get("log_dir") or None
    # 路径写错时日志检查会静默回退到自动发现，报告上看不出用的是哪个目录
    if args.log_dir and not Path(args.log_dir).is_dir():
        print(f"提示：--log-dir 指定的目录不存在（{args.log_dir}），"
              "日志检查将回退到自动发现。")
    ssh_user = args.ssh_user or conf.get("ssh_user", "")
    ssh_port = args.ssh_port or str(conf.get("ssh_port", "") or "")
    node_ssh_ports = _parse_node_dirs(args.node_ssh_ports) or conf.get("node_ssh_ports", {})
    # --node-dirs 写错格式（漏了 =）会被静默丢成空表，节点上就「未能识别安装路径」，
    # 用户根本不知道是自己写错了。这里显式提示一次。
    node_dirs_map = _parse_node_dirs(args.node_dirs) or conf.get("node_dirs", {})
    if args.node_dirs and not _parse_node_dirs(args.node_dirs):
        print(f"提示：--node-dirs 未解析出任何条目，格式应为 节点=安装目录，"
              f"逗号分隔（当前：{args.node_dirs}）")
    applied = checks.apply_thresholds(conf.get("thresholds", {}))
    if applied:
        print(f"已应用自定义阈值：{'、'.join(applied)}")
        # apply_thresholds 改的是 checks 自己的模块全局；files 里这几个名字是
        # import 时绑定的，不同步的话 config 里配了也不生效（BACKUP_KEEP_DAYS 踩过）。
        for name in applied:
            if hasattr(files, name):
                setattr(files, name, getattr(checks, name))

    for notice in _config_override_notices(conf):
        print(f"提示：{notice}")

    # 两个安全开关默认开启；命令行 --no-xxx 或 config.json 里的 false 可关闭
    if args.remote_stdin is None:
        args.remote_stdin = bool(conf.get("remote_stdin", True))
    if args.stdin_password is None:
        args.stdin_password = bool(conf.get("stdin_password", True))

    if not _validate_sections(args):
        return 2
    # 解析一次，进度板与采集计划必须用同一套过滤，否则 --only 时进度板
    # 列出全部 21 项、实际只跑 1 项，其余永远停在「排队」看起来像卡死
    only_sections = _parse_sections(args.only)
    skip_sections = _parse_sections(args.skip)
    # 同一项同时写进 --only 和 --skip 会得到空计划，最后生成一份「合计 0 项」
    # 的报告——看起来像巡检通过，实际什么都没查。宁可直接拒绝。
    if not runner.select_plan(only_sections, skip_sections):
        print("错误：--only 与 --skip 组合后没有任何检查项可执行，"
              "请检查是否把要跑的项同时写进了 --skip。")
        return 2
    bad_output = _prepare_output(args)
    if bad_output is not None:
        return bad_output

    nodes.set_ssh_user(ssh_user)
    nodes.set_ssh_ports(ssh_port, node_ssh_ports)

    override_path = (Path(args.sql_file) if args.sql_file
                     else APP_DIR / sqloverride.OVERRIDE_NAME)
    # 显式指定却不存在：静默跳过会让人以为自定义 SQL 生效了，而报告里
    # 看不出任何区别——直接报错，别让用户带着错误的假设跑完一轮。
    if not override_path.is_file():
        if args.sql_file:
            print(f"错误：--sql-file 指定的文件不存在（{override_path}）。")
            return 2
        overrides = {}
    else:
        try:
            overrides = sqloverride.load(override_path)
        except ValueError as exc:
            # 文件存在但读不懂：必须报出来，否则用户会以为覆盖已生效
            print(f"错误：{exc}")
            return 2
    known = {key for key, *_ in sqloverride._iter_parts()}
    unknown = [key for key in overrides if key not in known]
    if unknown:
        print(f"提示：以下 SQL 编号未知，未加载：{'、'.join(unknown)}。可用 --dump-sql 核对编号。")
    applied = sqloverride.apply(overrides)
    if applied:
        # 打完整路径：现场经常放错目录，只给文件名看不出读的是哪份
        print(f"已加载 {len(applied)} 条自定义 SQL（{override_path}）："
              f"{'、'.join(applied)}")
    elif any(key in known for key in overrides):
        print("已核对自定义 SQL：已识别条目与当前语句相同，无需替换。")
    if not args.demo:
        print(f"虚谷数据库巡检工具 v{VERSION}")
    elif args.check or args.check_nodes:
        # demo 走内置样例、不连库，这两个开关不会有任何效果——
        # 不提示的话用户会以为连接/节点已经验证过了
        print("提示：--demo 使用内置样例数据，--check / --check-nodes 不会执行。")
    _prompt_connection(args)

    if not args.demo:
        if not _verify_login(args):
            return 2
        if args.check and args.check_nodes:
            # check_nodes 排在 check 之前并直接返回，--check 实际不会执行
            print("提示：--check 与 --check-nodes 同时指定时只执行 --check-nodes。")
        if args.check_nodes:
            # 必须先解析安装目录：机器上有多个虚谷实例时（都以 -service 结尾），
            # 不指定进程号就会拿第一个实例的目录去查，本机那行显示的是别人的库。
            _resolve_install_dir(args)
            return _report_nodes(xgcli.XgConsole(APP_DIR, args.host, args.port,
                                                 args.user, args.password,
                                                 use_stdin_password=args.stdin_password),
                                 node_dirs_map,
                                 args.port, ssh_port, ssh_user,
                                 local_dir=args.install_dir or "")
        _resolve_install_dir(args)

    if args.demo:
        if not FIXTURES.is_file():
            print("当前为精简发布包，不包含演示数据（fixtures/）。")
            print("请直接运行 ./run.sh 连接真实数据库，或使用完整开发版运行 --demo。")
            return 2
        started = time.monotonic()
        board = progress.ProgressBoard(runner.plan_items(only_sections, skip_sections))
        board.start()
        print("巡检中，请稍等...")
        try:
            report = runner.collect_demo(FIXTURES, args.host, args.port, args.user,
                                         args.log_dir, args.install_dir,
                                         progress=board.update,
                                         only=only_sections,
                                         skip=skip_sections)
        finally:
            board.close()
        elapsed = time.monotonic() - started
    else:
        board = None
        run_log = None
        try:
            console = xgcli.XgConsole(APP_DIR, args.host, args.port, args.user,
                                      args.password, timeout=args.timeout,
                                      use_stdin_password=args.stdin_password)
            if args.check:
                output = console.preflight()
                if not parser.preflight_ok(output):
                    print("连接预检失败：select 1 未返回预期标量 1，请核对客户端和查询权限。")
                    return 2
                print("连接成功：select 1 返回 1。")
                return 0
            if args.install_dir and not Path(args.install_dir).is_dir():
                print(f"提示：安装路径不存在或不可访问（{args.install_dir}），"
                      "日志检查将回退到自动发现。")
            print("巡检中，请稍等...")
            checks.set_baseline(_load_baseline(_output_dir(args), args.host, args.port))
            board = progress.ProgressBoard(runner.plan_items(only_sections, skip_sections))
            board.start()

            out_dir = _output_dir(args)
            run_log_path = out_dir / f"inspect-{datetime.now():%Y%m%d-%H%M%S-%f}-{os.getpid()}.log"
            run_log = RunLogger(run_log_path)
            started = time.monotonic()
            report = runner.collect(console, args.host, args.port, args.user,
                                    args.log_dir, args.install_dir,
                                    progress=board.update,
                                    node_dirs=node_dirs_map,
                                    backup_days=(args.backup_days
                                                 if args.backup_days is not None
                                                 else conf.get("backup_days")),
                                    log=run_log,
                                    concurrency=(args.concurrency
                                                 or conf.get("concurrency")
                                                 or runner.DEFAULT_CONCURRENCY),
                                    backup_dirs=_parse_sections(args.backup_dirs),
                                    remote_stdin=args.remote_stdin,
                                    stdin_password=args.stdin_password,
                                    max_runtime=(args.max_runtime
                                                 if args.max_runtime is not None
                                                 else conf.get("max_runtime", 0) or 0),
                                    only=only_sections,
                                    skip=skip_sections)
            elapsed = time.monotonic() - started
        except xgcli.ConsoleError as exc:
            if run_log is not None:
                run_log.error(str(exc))
            print(f"巡检中止：{exc}")
            return 2
        except KeyboardInterrupt:
            print("\n已取消")
            return 130
        finally:
            if run_log is not None:
                run_log.close()
            if board is not None:
                board.close()

    if not getattr(args, "demo", False):
        _save_baseline(_output_dir(args), report)
    _print_summary(report)
    if elapsed is not None:
        print(f"巡检完成，耗时 {elapsed:.1f} 秒")
    # 降级说明集中在这里输出：运行中打印会插进并发进度行中间，也看不出是哪个节点
    if report.notices:
        print("注意（不影响本次结果）：")
        for notice in report.notices:
            print(f"  · {notice}")
    if report.layout and report.layout.exists and not report.layout.has_config:
        print(f"提示：未在 {report.layout.server_dir}/SETUP 下找到 mount.ini/datafile.ini，"
              "物理文件路径未做判断。")

    if args.dry_run:
        target = _default_output(args, report).with_suffix(".json")
        _write_json(report, target)
        print(f"结果已导出：{target}")
        return 0

    skeleton = Skeleton(SKELETON)
    builder = DocBuilder(skeleton.styles)
    from .report import build_body

    output = _default_output(args, report)
    build_body(report, builder, output_dir=output.parent)
    skeleton.render(builder.xml(), report.generated_at.strftime("%Y-%m-%d"), output,
                    toc_entries=toc_entries(report),
                    update_toc=getattr(args, "toc_update", False))
    _write_json(report, output.with_suffix(".json"))
    html_output = output.with_suffix(".html")
    try:
        render_html(report, html_output)
    except OSError as exc:
        print(f"提示：HTML 报告生成失败（{exc}），docx 不受影响。")
    print(f"报告已生成：{output}")
    if html_output.is_file():
        print(f"HTML 版本：{html_output}")
    if run_log_path and run_log_path.is_file():
        print(f"执行日志：{run_log_path}")
    return 0
