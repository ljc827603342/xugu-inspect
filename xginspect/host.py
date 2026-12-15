"""主机与系统环境采集：用操作系统命令获取，无权限或命令不可用时标注需人工补充。"""
from __future__ import annotations

import glob
import gzip
import os
import re
import shutil
import subprocess
import sys
import time

from . import checks
from dataclasses import dataclass
from typing import List, Optional

MANUAL = "需人工补充（命令不可用或无权限）"


@dataclass
class HostItem:
    name: str
    value: str
    manual: bool = False
    # 需要在「总体结论」里点出的告警。目前只有 oom：它意味着数据库进程可能被杀，
    # 比大多数 3.x 警告更严重，只写在 4.1 正文里容易被漏看。
    alert: str = ""


def _run(command: List[str], timeout: int = 6) -> Optional[str]:
    if not shutil.which(command[0]):
        return None
    try:
        proc = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return text or None


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _os_version() -> HostItem:
    name = ""
    release = _read("/etc/os-release") or ""
    match = re.search(r'PRETTY_NAME="?([^"\n]+)"?', release)
    if match:
        name = match.group(1)
    kernel = _run(["uname", "-r"])
    if name and kernel:
        return HostItem("操作系统版本与内核", f"{name}，内核 {kernel}")
    if kernel:
        return HostItem("操作系统版本与内核", f"内核 {kernel}")
    return HostItem("操作系统版本与内核", MANUAL, True)


def _cpu() -> HostItem:
    text = _run(["lscpu"])
    if text:
        model = ""
        cores = ""
        threads_per_core = ""
        for line in text.splitlines():
            key, _, value = line.partition(":")
            key = key.strip().lower()
            value = value.strip()
            if key in ("model name", "型号名称") and not model:
                model = value
            elif key in ("cpu(s)", "cpu") and not cores:
                cores = value
            elif key in ("thread(s) per core", "每个核的线程数") and not threads_per_core:
                threads_per_core = value
        if model or cores:
            detail = f"{model or '未知型号'}，{cores or '?'} 核"
            if threads_per_core:
                try:
                    count = int(threads_per_core)
                    detail += f"，超线程已开启（每核 {count} 线程）" if count > 1 else "，超线程未开启"
                except ValueError:
                    detail += f"，每核线程数 {threads_per_core}"
            return HostItem("CPU 型号与核数", detail)
    info = _read("/proc/cpuinfo")
    if info:
        model = ""
        count = 0
        siblings = 0
        for line in info.splitlines():
            if line.startswith("model name") and not model:
                model = line.split(":", 1)[1].strip()
            elif line.startswith("processor"):
                count += 1
            elif line.startswith("siblings") and not siblings:
                siblings = int(line.split(":", 1)[1].strip() or 0)
        if model:
            detail = f"{model}，{count} 核"
            if siblings and count:
                per_core = siblings / count
                detail += f"，超线程已开启（每核 {per_core:.0f} 线程）" if per_core > 1 else "，超线程未开启"
            return HostItem("CPU 型号与核数", detail)
    model = _run(["dmidecode", "-s", "processor-version"])
    if model:
        cores = _run(["nproc"])
        return HostItem("CPU 型号与核数", f"{model.strip()}，{cores or '?'} 核")
    return HostItem("CPU 型号与核数", MANUAL, True)


def _memory() -> HostItem:
    info = _read("/proc/meminfo")
    if not info:
        return HostItem("内存大小及使用率", MANUAL, True)
    values = {}
    for line in info.splitlines():
        key, _, rest = line.partition(":")
        if rest:
            try:
                values[key.strip()] = float(rest.strip().split()[0])
            except (ValueError, IndexError):
                continue
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total:
        return HostItem("内存大小及使用率", MANUAL, True)
    total_mb = total / 1024
    if available is not None:
        used = (total - available) / total * 100
        alert = ""
        if used > checks.HOST_MEM_WARN:
            alert = (f"主机内存使用率 {used:.1f}%，超过 {checks.HOST_MEM_WARN:g}% 阈值，"
                     "建议检查内存占用与 SWAP 使用情况")
        return HostItem("内存大小及使用率", f"{total_mb:,.0f} MB，已用约 {used:.1f}%",
                        alert=alert)
    return HostItem("内存大小及使用率", f"{total_mb:,.0f} MB")


def _disk(install_dir=None) -> HostItem:
    name = "磁盘大小及使用率"
    if not install_dir:
        return HostItem(name, "未识别安装目录，需人工确认其所在文件系统。", True)
    # 由 df 解析实际文件系统（含符号链接、嵌套挂载），不按全机挂载列表顺序猜。
    target = os.path.realpath(install_dir)
    text = _run(["df", "-P", "-h", "--", target])
    for line in (text or "").splitlines()[1:]:
        cols = line.split(None, 5)
        if len(cols) != 6 or not re.fullmatch(r"\d+%", cols[4]):
            continue
        size, use, mount = cols[1], cols[4], cols[5]
        alert = ""
        if int(use[:-1]) > checks.HOST_DISK_WARN:
            alert = (f"磁盘 {mount} 使用率 {use}，超过 {checks.HOST_DISK_WARN:g}% 阈值，"
                     "建议清理日志或扩容")
        return HostItem(name, f"{target} 所在文件系统：{mount} {size}（已用 {use}）", alert=alert)
    return HostItem(name, f"{target}：{MANUAL}", True)


def _network() -> HostItem:
    """带宽无法从系统可靠获取，交由运维人员填写。"""
    adapters: List[str] = []
    base = "/sys/class/net"
    try:
        for name in sorted(os.listdir(base)):
            if name == "lo":
                continue
            state = (_read(f"{base}/{name}/operstate") or "").strip()
            adapters.append(f"{name}（{state or 'unknown'}）")
    except OSError:
        pass
    hint = "、".join(adapters[:4]) if adapters else "未识别到网卡"
    return HostItem("网络带宽", f"{MANUAL}；当前网卡：{hint}", True)


def _timezone() -> HostItem:
    zone = (_read("/etc/timezone") or "").strip()
    now = _run(["date", "+%Y-%m-%d %H:%M:%S %Z"])
    if zone and now:
        return HostItem("时区与时钟", f"{zone}，当前 {now}")
    if now:
        return HostItem("时区与时钟", f"当前 {now}")
    return HostItem("时区与时钟", MANUAL, True)


def _firewall() -> HostItem:
    lines: List[str] = []
    state = _run(["systemctl", "is-active", "firewalld"])
    ufw = _run(["ufw", "status"])
    if state:
        lines.append(f"firewalld：{state}")
        ports = _run(["firewall-cmd", "--list-ports"])
        services = _run(["firewall-cmd", "--list-services"])
        if ports:
            lines.append(f"放行端口：{ports}")
        if services:
            lines.append(f"放行服务：{services}")
    elif ufw:
        lines.append("ufw：")
        lines.extend(ufw.splitlines()[:12])
    else:
        rules = _run(["iptables", "-S"])
        if rules:
            lines.append(f"iptables 规则 {len(rules.splitlines())} 条")
            lines.extend(rules.splitlines()[:12])
    if not lines:
        return HostItem("防火墙", MANUAL, True)
    return HostItem("防火墙", "\n".join(lines))


SYSLOG_DIR = "/var/log"
# 轮转文件也读：按天轮转时 messages 只有当天，只读它会漏掉近 6 个月的历史
SYSLOG_PATTERNS = ("messages", "messages-*", "messages.*",
                    "syslog", "syslog-*", "syslog.*")
SYSLOG_MONTHS = 6
SYSLOG_MAX_FILES = 400           # 防止极端目录下扫描过多文件
SYSLOG_RULES = (
    ("failed", re.compile(r"failed", re.IGNORECASE)),
    ("err", re.compile(r"\berr", re.IGNORECASE)),
    ("oom", re.compile(r"\boom\b|out of memory|oom-killer", re.IGNORECASE)),
)
OOM_HINT = ("筛选中包含 oom 相关记录，数据库进程可能因系统内存不足被强制终止，"
            "建议联系虚谷数据库运维人员进行内存配置优化排查")
# err 是按关键字匹配的，会命中 error / errno 这类字段名。rasdaemon 等追踪日志
# 里大量出现 `block_rq_complete: ... error=0`，看着像错误其实是正常记录。
OOM_ALERT = ("操作系统日志中发现 oom 记录，数据库进程可能因内存不足被强制终止，"
             "建议优先排查系统内存与数据库内存配置")
KEYWORD_NOTE = ("说明：以上按关键字筛选，err 类包含 error、errno 等字样；"
                "若命中行来自 rasdaemon 等追踪日志，多为字段名（如 error=0），并非真实错误。")
MAX_LOG_LINES = 10   # 每类最多列 10 条，其余只给总数
MAX_LOG_WIDTH = 160  # 每条展示的最大字符数
# 最多读这么多字符。生产机的 /var/log/messages 动辄几百 MB，整份读进来会占
# 文件大小 5 倍的内存（实测 101MB → 498MB 峰值），巡检工具自己先被 OOM 杀掉。
MAX_LOG_BYTES = 32 * 1024 * 1024

# 先做一次「是否可能命中」的快速预判，避免每行都跑三条正则
_ANY_RULE = re.compile("|".join(p.pattern for _, p in SYSLOG_RULES), re.IGNORECASE)


def _excerpt(line: str, pattern: "re.Pattern[str]", width: int = MAX_LOG_WIDTH) -> str:
    """截取一条日志用于展示，尽量把命中位置保留在片段里。

    原来直接取前 160 字符，结果「这行为什么算 err」根本看不出来——
    rasdaemon 的 trace 记录动辄 200 字符以上，命中位置常在 160 之后，
    报告里就只能看到一串和 err 无关的内容。截断处用 … 标出。
    """
    if len(line) <= width:
        return line
    match = pattern.search(line)
    if match is None or match.start() < width:
        return line[:width] + "…"
    start = max(0, match.start() - width // 2)
    end = min(len(line), start + width)
    start = max(0, end - width)
    head = "…" if start > 0 else ""
    tail = "…" if end < len(line) else ""
    return f"{head}{line[start:end]}{tail}"


def _iter_log_bytes(path: str, limit: int):
    """按 limit 字节产出该文件的内容（bytes）。

    普通文件超限时只取尾部——日志按时间追加，截头部等于丢掉最新记录。
    .gz 无法定位，顺序读到预算用完为止（轮转压缩文件通常很小）。
    """
    if path.endswith(".gz"):
        with gzip.open(path, "rb") as handle:
            used = 0
            for raw in handle:
                used += len(raw)
                if used > limit:
                    return
                yield raw
        return
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size > limit:
            handle.seek(size - limit)
            handle.readline()          # 丢掉被切断的半行
        else:
            handle.seek(0)
        for raw in handle:
            yield raw


def _syslog_files():
    """按修改时间从新到旧列出近 6 个月的日志文件（含轮转与 .gz）。

    只读 /var/log/messages 会漏掉轮转出去的历史：按天轮转时当前文件可能只有
    当天，而报告要的是近 6 个月。
    """
    cutoff = time.time() - SYSLOG_MONTHS * 30 * 86400
    found = {}
    for pattern in SYSLOG_PATTERNS:
        for path in glob.glob(os.path.join(SYSLOG_DIR, pattern)):
            if not os.path.isfile(path):
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime >= cutoff:
                found[path] = mtime
    ordered = sorted(found.items(), key=lambda item: item[1], reverse=True)
    # 统一成 (mtime, path)，调用方按这个顺序解包
    return [(mtime, path) for path, mtime in ordered[:SYSLOG_MAX_FILES]]


def _syslog() -> HostItem:
    """近 6 个月的 failed / err / oom 记录，按类别分行展示。

    逐个日志文件（含轮转与 .gz）从新到旧流式扫描，累计到字节预算为止：
    内存只与「每类保留的展示条数」有关，与日志总量无关。
    """
    counts = {name: 0 for name, _ in SYSLOG_RULES}
    samples: dict = {name: [] for name, _ in SYSLOG_RULES}
    unique_hits = 0
    used = 0
    scanned: List[str] = []
    mtimes: List[float] = []
    truncated = False
    source = ""

    def consume(raw_lines) -> bool:
        """喂入一个文件的字节行；返回 False 表示预算已用完。"""
        nonlocal used, unique_hits
        for raw in raw_lines:
            used += len(raw)
            if used > MAX_LOG_BYTES:
                return False
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or not _ANY_RULE.search(line):
                continue
            unique_hits += 1
            for name, pattern in SYSLOG_RULES:
                if pattern.search(line):
                    counts[name] += 1
                    if len(samples[name]) < MAX_LOG_LINES:
                        samples[name].append(line)
        return True

    files = _syslog_files()
    unreadable = 0
    for mtime, path in files:
        remaining = MAX_LOG_BYTES - used
        if remaining <= 0:
            truncated = True
            break
        try:
            # 单个文件超过剩余预算时只会读尾部，这同样属于「没读全」
            if os.path.getsize(path) > remaining:
                truncated = True
            done = consume(_iter_log_bytes(path, remaining))
        except Exception:
            # 单个文件坏了就跳过：轮转中的 .gz 被截断会抛 EOFError，
            # 只捕获 OSError 会让整份巡检崩掉（主机信息在单项隔离之外）
            unreadable += 1
            continue
        scanned.append(path)
        mtimes.append(mtime)
        if not done:
            truncated = True
            break

    if scanned:
        if len(scanned) == 1:
            source = scanned[0]
        else:
            newest = time.strftime("%Y-%m-%d", time.localtime(max(mtimes)))
            oldest = time.strftime("%Y-%m-%d", time.localtime(min(mtimes)))
            source = f"{len(scanned)} 个文件（{oldest} ~ {newest}）"
    else:
        text = _run(["journalctl", "-n", "200", "--no-pager"], timeout=10)
        if not text:
            if files:
                # 文件找到了却一个都读不出来，多半是权限不足，必须说清楚
                return HostItem(
                    "操作系统日志",
                    f"需人工补充：找到 {len(files)} 个日志文件（{files[0][1]} 等）"
                    "但均无法读取，可能是当前账号权限不足（日志通常为 root:root 640）；"
                    "journalctl 也不可用。建议用有权限的账号重跑。", True)
            return HostItem("操作系统日志", MANUAL, True)
        if files:
            # 退到 journalctl 只覆盖最近 200 行，不能让读者以为统计是完整的
            source = (f"journalctl（{len(files)} 个日志文件无法读取，可能权限不足，"
                      "仅统计 journalctl 最近 200 行）")
        else:
            source = "journalctl"
        consume(ln.encode("utf-8") for ln in text.splitlines())

    blocks: List[str] = [f"日志来源：{source}"]
    if unreadable and scanned:
        blocks.append(f"说明：另有 {unreadable} 个日志文件无法读取（可能权限不足），"
                      "未纳入统计。")
    if truncated:
        limit_mb = MAX_LOG_BYTES / (1024 * 1024)
        limit_text = f"{limit_mb:.0f} MB" if limit_mb >= 1 else f"{MAX_LOG_BYTES} 字节"
        blocks.append(f"说明：累计读取超过 {limit_text}，仅统计最近的部分，"
                      "更早记录未纳入。")
    total = sum(counts.values())
    for name, pattern in SYSLOG_RULES:
        blocks.append(f"{name}：{counts[name]} 条")
        for line in samples[name]:
            blocks.append("  " + _excerpt(line, pattern))
        if counts[name] > MAX_LOG_LINES:
            blocks.append(f"  ……其余 {counts[name] - MAX_LOG_LINES} 条省略"
                          f"（共 {counts[name]} 条）")
    # 一行可能同时命中多个类别（如 oom-killer 行里也有 failed），
    # 直接相加会多于实际行数，这里说明清楚
    if total > unique_hits:
        blocks.append("")
        blocks.append(f"命中 {unique_hits} 行（上述分类可重叠，同一行可能计入多个类别）")
    if counts["err"]:
        blocks.append("")
        blocks.append(KEYWORD_NOTE)
    if counts["oom"]:
        blocks.append("")
        blocks.append(OOM_HINT)
    if total == 0:
        blocks.append("未匹配到 failed / err / oom 记录")
    return HostItem("操作系统日志", "\n".join(blocks),
                    alert=OOM_ALERT if counts["oom"] else "")


def _cron() -> HostItem:
    """定时任务：按来源分行列出，便于核对备份/巡检任务是否配置。"""
    blocks: List[str] = []
    text = _run(["crontab", "-l"])
    entries = [line.strip() for line in (text or "").splitlines()
               if line.strip() and not line.strip().startswith("#")]
    if entries:
        blocks.append(f"crontab：{len(entries)} 项")
        blocks.extend("  " + line[:150] for line in entries[:20])
    for base in ("/etc/cron.d", "/etc/cron.daily", "/etc/cron.hourly"):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        if names:
            blocks.append(f"{base}：{len(names)} 个")
            blocks.extend("  " + name for name in names[:20])
    if not blocks:
        return HostItem("定时任务", "未发现定时任务，建议为备份与巡检配置 crontab")
    return HostItem("定时任务", "\n".join(blocks))


HOST_NAMES = ("操作系统版本与内核", "CPU 型号与核数", "内存大小及使用率", "磁盘大小及使用率",
              "网络带宽", "时区与时钟", "防火墙", "操作系统日志", "定时任务")


def collect(install_dir=None) -> List[HostItem]:
    """采集主机信息；非 Linux 环境（如开发机）统一标注需人工补充。

    逐项隔离：主机信息是附属内容，任何一项探测异常都不该让整份报告生不出来。
    之前 collect() 直接串起来调，_syslog() 遇到损坏的 .gz 抛 EOFError 就会
    中断整轮巡检。
    """
    if not sys.platform.startswith("linux"):
        return [HostItem(name, MANUAL, True) for name in HOST_NAMES]
    probes = (_os_version, _cpu, _memory, lambda: _disk(install_dir), _network,
              _timezone, _firewall, _syslog, _cron)
    items: List[HostItem] = []
    for name, probe in zip(HOST_NAMES, probes):
        try:
            items.append(probe())
        except Exception as exc:          # noqa: BLE001 - 单点失败不影响整份报告
            items.append(HostItem(name, f"采集异常：{type(exc).__name__}: {exc}", True))
    return items
