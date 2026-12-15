"""日志检查与依赖文件系统的巡检项。

3.9 日志检查：错误/事件/跟踪日志改用数据库内部日志系统表
（SYS_ALL_ERROR_LOG / SYS_ALL_EVENT_LOG / SYS_ALL_TRACE_LOG），
同时检查日志目录下的慢 SQL 日志与核心转储文件（*.trc）。

3.13 备份任务检查：扫描 Server/BACKUP 下最近三天的备份文件。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from .checks import (
    BACKUP_KEEP_DAYS,
    SLOW_SQL_COUNT_ADVICE,
    STATUS_FAIL,
    STATUS_INFO,
    STATUS_OK,
    STATUS_SKIP,
    STATUS_WARN,
    _cell,
    _column_index,
    _num,
    scalar,
)
from . import nodes
from .errcodes import ERROR_CODE_NAMES
from .layout import Layout
from .parser import TableData

# 3.9 的 SQL 子项：(label, sql, 备用语句)
# 只做过滤查询，不把整张日志表倒进报告
EVENT_SQL = """select nodeid as "节点号", event_type as "事件类型",
       substr(event_time,1,10) as "日期", count(1) as "数量"
from sys_all_event_log
where event_type in ('CLU_EVENT','EXCEPTION','IB_ERR','KILL_TRANS','MEDIA_ERR',
                     'REPAIR','PERAIR_ERR','REPAIR_CRASH','SYS_EXIT','SYS_START','SYS_START_ERR')
group by nodeid, event_type, substr(event_time,1,10)
order by nodeid, count(1) desc;"""

# 事件类型说明（来源：虚谷事件日志文档）
EVENT_TYPE_NAMES = {
    "CLU_EVENT": "集群事件", "EXCEPTION": "系统异常", "IB_ERR": "IB 网络错误",
    "KILL_TRANS": "事务被终止", "MEDIA_ERR": "介质错误", "REPAIR": "存储修复",
    "PERAIR_ERR": "存储修复失败", "REPAIR_CRASH": "修复过程崩溃",
    "SYS_EXIT": "系统退出", "SYS_START": "系统启动", "SYS_START_ERR": "系统启动失败",
}
# 出现即视为需要关注的严重事件
EVENT_CRITICAL = ("EXCEPTION", "MEDIA_ERR", "REPAIR_CRASH", "SYS_START_ERR", "PERAIR_ERR")

LOG_MONTHS = 6   # 日志类查询只看最近 N 个月，避免全表扫描拖慢生产库

# 时间条件优先用 now()，兼容性不足时退回 sysdate，最后退回不限时间（避免整项不可用）
def _months_ago(field: str, fn: str) -> str:
    return f"{field} >= add_months({fn}, -{LOG_MONTHS})"


ERR_19002_SQL = (
    "select * from sys_all_error_log "
    f"where err_code like '%19002%' and {_months_ago('ex_time', 'now()')};"
)
ERR_19002_ALTS = (
    "select * from sys_all_error_log "
    f"where err_code like '%19002%' and {_months_ago('ex_time', 'sysdate')};",
    "select * from sys_all_error_log where err_code like '%19002%';",
)

ERR_DIST_SQL = (
    'select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" '
    f"from sys_all_error_log where {_months_ago('ex_time', 'now()')} "
    "group by err_code, err_no order by count(1) desc;"
)
ERR_DIST_ALTS = (
    'select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" '
    f"from sys_all_error_log where {_months_ago('ex_time', 'sysdate')} "
    "group by err_code, err_no order by count(1) desc;",
    'select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" '
    "from sys_all_error_log group by err_code, err_no order by count(1) desc;",
)

EVENT_SQL = (
    'select nodeid as "节点号", event_type as "事件类型", '
    'substr(event_time,1,10) as "日期", count(1) as "数量" '
    "from sys_all_event_log "
    "where event_type in ('CLU_EVENT','EXCEPTION','IB_ERR','KILL_TRANS','MEDIA_ERR',"
    "'REPAIR','PERAIR_ERR','REPAIR_CRASH','SYS_EXIT','SYS_START','SYS_START_ERR') "
    f"and {_months_ago('event_time', 'now()')} "
    "group by nodeid, event_type, substr(event_time,1,10) order by nodeid, count(1) desc;"
)
EVENT_ALTS = (
    EVENT_SQL.replace(_months_ago("event_time", "now()"), _months_ago("event_time", "sysdate")),
    EVENT_SQL.replace(f"and {_months_ago('event_time', 'now()')} ", ""),
)

TRACE_SQL = (
    'select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", '
    'trace_str as "跟踪信息" from sys_all_trace_log '
    f"where TRACE_STR like '%Illegal login%' and {_months_ago('trace_time', 'now()')};"
)
TRACE_ALTS = (
    'select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", '
    'trace_str as "跟踪信息" from sys_all_trace_log '
    f"where TRACE_STR like '%Illegal login%' and {_months_ago('trace_time', 'sysdate')};",
    'select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", '
    'trace_str as "跟踪信息" from sys_all_trace_log where TRACE_STR like \'%Illegal login%\';',
)

LOG_STEPS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("错误日志检查", ERR_19002_SQL, ERR_19002_ALTS),
    ("", ERR_DIST_SQL, ERR_DIST_ALTS),
    ("", "show exclude_errno;", ()),
    ("事件日志检查", EVENT_SQL, EVENT_ALTS),
    ("跟踪日志检查", TRACE_SQL, TRACE_ALTS),
    ("慢SQL日志检查", "show slow_sql_time;", ()),
    # 慢SQL 日志表只有 db_id、没有 db_name，必须关联 sys_databases 才能显示库名。
    # 之前误判它「全表聚合太慢」而加时间过滤、去掉 join —— 现场手工执行只要
    # 1655 ms，180 秒超时是 PTY 等不到进程退出造成的（见 2.12.41），
    # SQL 本身没问题，这里保持需求原文。
    ("", 'select nodeid, db_name, user_name, count(1) as "慢SQL条数"\n'
         'from sys_all_slowsql_log s\n'
         'join sys_databases d on s.db_id = d.db_id\n'
         'group by nodeid, db_name, user_name\n'
         'order by nodeid, db_name, user_name;', ()),
)

# LOG_STEPS 中各子项在 tables 里的下标
IDX_ERROR, IDX_ERR_DIST, IDX_EXCLUDE, IDX_EVENT, IDX_TRACE = range(5)
IDX_SLOW_TIME, IDX_SLOW = 5, 6
# 同一个 err_no 重复次数达到该值即建议配置错误过滤
ERR_REPEAT_WARN = 100              # 同一 err_no 重复次数达到该值才给过滤建议


TRACE_COMMAND = "ls -l <Server>/*.trc"
BACKUP_COMMAND = "ls -lt <Server>/BACKUP"

_ERROR_FATAL = ("19002", "E19002", "系统存取保护事故")


@dataclass
class Env:
    """文件类检查的运行环境。"""

    layout: Layout
    log_dir: Optional[Path] = None
    node_hosts: List[str] = field(default_factory=list)   # 集群节点 IP / 主机名
    host: str = ""                                        # 当前连接的数据库地址
    user: str = ""                                        # 巡检账号
    password: str = ""                                    # 巡检账号口令（仅用于远程执行）
    port: str = ""                                        # 数据库端口，用于定位远程实例
    node_dirs: Dict[str, str] = field(default_factory=dict)  # 手动指定：节点 -> 安装目录
    backup_days: int = BACKUP_KEEP_DAYS                      # 备份有效天数
    backup_dirs: List[str] = field(default_factory=list)     # 额外检查的备份目录

    @property
    def server_dir(self) -> Optional[Path]:
        return self.layout.server_dir


SERVER_PLACEHOLDER = "<Server>"


def expand_server(text: str, env: "Env") -> str:
    """把文案里的 `<Server>` 换成识别到的实际 Server 目录。

    报告里写 `Server/BACKUP` 这种相对路径，运维还得自己去猜装在哪；
    识别到安装路径就直接展开成绝对路径。识别不到时退回 `Server`——
    报告里不能留 `<Server>` 这种占位符。
    """
    server = env.server_dir
    return text.replace(SERVER_PLACEHOLDER, str(server) if server else "Server")


def _parse_stamp(text: str) -> Optional[datetime]:
    """解析 ls 输出的「YYYY-MM-DD HH:MM」，解析不了返回 None。"""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    return None


def _local_label(env: Env) -> str:
    """表格里「本机」显示成实际 IP，便于和其他节点对照。"""
    local = nodes.local_addresses()
    for host in env.node_hosts:
        if host and nodes.is_local(host, local):
            return nodes._bare(host)
    return env.host or "本机"


def _safe_is_dir(path: Path) -> bool:
    """目录不可读时当作不存在，避免权限问题把巡检带崩。"""
    try:
        return path.is_dir()
    except OSError:
        return False


def _table(columns: List[str], rows: List[List[str]]) -> TableData:
    return TableData(columns=columns, rows=rows, parsed=True)


def _fmt_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024:.1f} KB"


def _size(path: Path) -> str:
    try:
        return _fmt_size(path.stat().st_size)
    except OSError:
        return "-"


def _mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return "-"


def _lines(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def _row_text(row: List[str]) -> str:
    return " ".join(str(cell) for cell in row)


def _hit_rows(table: TableData, keywords: Sequence[str]) -> List[str]:
    hits: List[str] = []
    for row in table.rows:
        text = _row_text(row)
        if any(keyword.lower() in text.lower() for keyword in keywords):
            hits.append(text.strip()[:200])
    return hits


def err_code_table(table: TableData) -> TableData:
    """在「错误代码」后插入「错误名」，并把代码补成 E 开头的标准写法。

    数据库里 err_code 是纯数字（13001），字典键是 E13001，展示时也统一带 E。
    """
    if not table.rows:
        return table
    idx = _column_index(table, "错误代码", "ERR_CODE", "ERRCODE")
    if idx is None:
        # 列名不认识时退而求其次：第一列若像错误码（纯数字或 E 开头）就当作错误码
        first = _cell(table.rows[0], 0).strip().upper() if table.rows[0] else ""
        if first.startswith("E") or first.isdigit():
            idx = 0
        else:
            return table

    width = len(table.columns)
    rows: List[List[str]] = []
    for row in table.rows:
        cells = list(row) + [""] * max(0, width - len(row))
        raw = _cell(row, idx).strip().upper()
        code = raw if raw.startswith("E") else f"E{raw}"
        cells[idx] = code
        cells.insert(idx + 1, ERROR_CODE_NAMES.get(code) or "未收录")
        rows.append(cells)

    columns = list(table.columns)
    columns.insert(idx + 1, "错误名")
    return TableData(columns=columns, rows=rows, parsed=True, raw=table.raw)


def event_table(table: TableData) -> TableData:
    """给事件类型补上中文说明。"""
    idx = _column_index(table, "事件类型", "EVENT_TYPE", "TYPE")
    if idx is None or not table.rows:
        return table
    columns = list(table.columns) + ["事件说明"]
    rows = [list(row) + [EVENT_TYPE_NAMES.get(_cell(row, idx).strip(), "未知事件")]
            for row in table.rows]
    return TableData(columns=columns, rows=rows, parsed=True, raw=table.raw)


TRACE_LIMIT = 10   # 跟踪日志最多展示的行数


def trace_table(table: TableData) -> TableData:
    """原样返回；篇幅由渲染层统一控制（超过 100 行导出明细）。"""
    return table


def error_table(table: TableData) -> TableData:
    """原样返回；篇幅由渲染层统一控制（超过 100 行导出明细）。"""
    return table


def _event_stats(table: TableData) -> Tuple[str, bool]:
    """统计事件日志；列名不标准时退化为按整行文本识别，避免漏掉严重事件。"""
    if not table.rows:
        return "", False
    idx = _column_index(table, "事件类型", "EVENT_TYPE", "TYPE")
    cnt = _column_index(table, "数量", "COUNT", "CNT")
    if idx is not None:
        agg: dict = {}
        for row in table.rows:
            name = _cell(row, idx).strip()
            value = int(_num(_cell(row, cnt)) or 0) if cnt is not None else 1
            agg[name] = agg.get(name, 0) + value
        detail = "、".join(f"{EVENT_TYPE_NAMES.get(name, name)} {count}"
                           for name, count in sorted(agg.items(), key=lambda item: item[1],
                                                     reverse=True)[:5])
        return detail, any(name in EVENT_CRITICAL for name in agg)

    hits = []
    for row in table.rows:
        text = " ".join(str(cell) for cell in row)
        for key in EVENT_CRITICAL:
            if key in text:
                hits.append(EVENT_TYPE_NAMES.get(key, key))
                break
    if hits:
        return "、".join(sorted(set(hits))), True
    return "", False


def _trace_table(env: Env) -> Tuple[TableData, int, List[str]]:
    """扫描集群各节点 Server 目录下的 *.trc，并记录每个节点的探测结果。

    没有 .trc 文件是常态，不该逐个节点写「0 个」——各节点都为 0 时合并成一句。
    也不猜「权限不足」：`find -printf` 在 BusyBox 上不支持就会失败，看起来像
    没权限。这里失败时用最基础的 `find | wc -l` 再数一次，能数出 0 就是 0。
    """
    columns = ["节点", "文件", "大小", "修改时间", "行数"]
    server = env.server_dir
    local = nodes.local_addresses()
    hosts = [None] + [h for h in env.node_hosts if h and not nodes.is_local(h, local)]

    rows: List[List[str]] = []
    notes: List[str] = []
    count = 0
    local_label = _local_label(env)
    probes: List[Tuple[str, Optional[int]]] = []      # (节点, .trc 个数 / None=探测不到)

    for host in hosts:
        if host is None or nodes.is_local(host, local):
            if server is None or not _safe_is_dir(server):
                probes.append((local_label, 0))       # 目录都没有，自然没有 .trc
                continue
            found = sorted(server.glob("*.trc"))
            probes.append((local_label, len(found)))
            for path in found:
                rows.append([local_label, path.name, _size(path), _mtime(path),
                             str(_lines(path))])
                count += 1
            continue

        if not nodes.ssh_ready(host):
            notes.append(f"{host}：{nodes.ssh_failure_text(host)}")
            continue

        remote_root = env.node_dirs.get(host) or nodes.remote_install_dir(host, env.port)
        if not remote_root:
            candidates = nodes.remote_candidates(host)
            if len(candidates) > 1:
                notes.append(f"{host}：发现 {len(candidates)} 个实例"
                             f"（{'、'.join(candidates[:3])}），无法确定巡检目标，"
                             "请用 --node-dirs 指定")
            else:
                notes.append(f"{host}：未能识别安装目录")
            continue
        server_dir = nodes.remote_server_dir(host, remote_root)
        if not server_dir:
            probes.append((host, 0))                  # 没有 Server 目录，也就没有 .trc
            continue

        directory, _, suffix = f"{server_dir}/*.trc".rpartition("/")
        entries = nodes.remote_files(host, directory, suffix)
        if entries is None:
            # remote_files 依赖 `find -printf`（GNU 扩展），精简系统上会失败。
            # 换最基础的计数方式再试，能数出结果就不该报「无法访问」。
            total = nodes.remote_count(host, directory, suffix)
            probes.append((host, total))
            continue
        probes.append((host, len(entries)))
        lines_map = nodes.remote_line_counts(host, directory, suffix) if entries else {}
        for name, size, stamp in entries:
            rows.append([host, name, _fmt_size(int(size or 0)), stamp,
                         lines_map.get(name, "—")])
            count += 1

    # 汇总：有文件的节点逐个列，全为 0 就合并成一句
    with_files = [(label, num) for label, num in probes if num]
    unknown = [label for label, num in probes if num is None]
    for label, num in with_files:
        notes.append(f"{label}：{num} 个 .trc")
    for label in unknown:
        notes.append(f"{label}：.trc 数量未能探测（目录不可达或 find 不可用）")
    if probes and not with_files and not unknown:
        notes.append("各节点均未发现 .trc 文件")

    if not rows:
        rows = [["-", "（无）", "-", "-", "0"]]
    return _table(columns, rows), count, notes


def _sum_column(table: TableData, *names: str) -> Optional[float]:
    """按列名对所有行求和；列不存在时返回 None。

    慢SQL 查询按「节点 + 库 + 用户」分组，返回的是多行，每行一个计数。
    原来用 `scalar()` 取第一行第一列——那是 nodeid，不是条数，于是报告里的
    「共记录 N 条」实际印的是节点号，和明细表对不上。
    """
    idx = _column_index(table, *names)
    if idx is None:
        return None
    total = 0.0
    for row in table.rows:
        total += _num(_cell(row, idx)) or 0
    return total


def evaluate_logs(tables: Sequence[TableData], env: Env) -> Tuple[str, str, List[Tuple[str, TableData, str]]]:
    """返回 (状态, 结论, 额外的文件类子项)。

    只有真正的问题才进 issues；EXCLUDE_ERRNO、普通事件统计等属于背景信息，
    只做说明，不能因为「查到了正常事件」或「配置了错误过滤」就报警告。
    """
    def table_at(index: int) -> TableData:
        return tables[index] if len(tables) > index else TableData()

    error_log = table_at(IDX_ERROR)
    err_dist = table_at(IDX_ERR_DIST)
    exclude = scalar(table_at(IDX_EXCLUDE))
    event_log = table_at(IDX_EVENT)
    trace_log = table_at(IDX_TRACE)
    slow_time = _num(scalar(table_at(IDX_SLOW_TIME)))
    # 缺列时 _sum_column 返回 None，后面要参与数值比较，统一归一化
    slow_count = _sum_column(table_at(IDX_SLOW), "慢SQL条数", "COUNT") or 0
    event_detail, event_critical = _event_stats(event_log)

    trc_table, trc_count, node_notes = _trace_table(env)
    extra = [("核心转储文件检查", trc_table, TRACE_COMMAND)]

    fatal = _hit_rows(error_log, _ERROR_FATAL)
    illegal = _hit_rows(trace_log, ("Illegal login", "非法登录"))

    if fatal or trc_count:
        parts: List[str] = []
        if fatal:
            parts.append(f"错误日志中命中 {len(fatal)} 条 19002 记录（最近：{fatal[-1]}）")
        if trc_count:
            parts.append(f"服务端目录下存在 {trc_count} 个 .trc 核心转储文件")
        if illegal:
            parts.append(f"另有 {len(illegal)} 条非法登录记录，"
                         "建议核对来源 IP 并加强口令策略")
        return STATUS_FAIL, "；".join(parts) + "。属于严重异常，需立即排查。", extra

    issues: List[str] = []
    info: List[str] = []
    # info 只作为结论后缀，不改变状态；只有 suggestions 才把整项判成「建议」
    suggestions: List[str] = []

    if event_critical:
        issues.append(f"事件日志中出现需要关注的事件（{event_detail}），建议结合事件详情确认影响")
    elif event_detail:
        info.append(f"事件日志统计：{event_detail}")
    if illegal:
        issues.append(f"跟踪日志中命中 {len(illegal)} 条非法登录记录，建议核对来源 IP 并加强口令策略")
    if slow_time == 0:
        info.append("慢SQL记录未开启（slow_sql_time=0），本次不涉及慢SQL分析")
    elif slow_count > SLOW_SQL_COUNT_ADVICE:
        # 慢SQL 有记录不等于有问题：业务高峰出现几十条属常态，报「警告」会天天告警。
        # 超过阈值才提示，且归到「建议」——需要的是调优，不是处理故障。
        suggestions.append(
            f"慢SQL记录已开启（阈值 {slow_time:,.0f} ms），共记录 {slow_count:,.0f} 条，"
            f"超过 {SLOW_SQL_COUNT_ADVICE} 条，建议检索 sys_all_slowsql_log "
            "对高频、高耗时语句做调优")
    issues.extend(_err_filter_advice(err_dist))
    if exclude:
        info.append(f"当前错误过滤设置 EXCLUDE_ERRNO = {exclude}")
    if len(node_notes) > 1 or (node_notes and "本机" not in node_notes[0]):
        info.append("节点检查情况：" + "；".join(node_notes[:6]))

    suffix = ("。" + "；".join(info) + "。") if info else "。"
    if issues:
        return STATUS_WARN, "；".join(issues) + suffix, extra
    if suggestions:
        return STATUS_INFO, "；".join(suggestions) + suffix, extra

    text = "错误日志未命中 19002，跟踪日志无非法登录记录，服务端目录未生成 .trc 文件"
    if slow_time and slow_count == 0:
        text += "，慢SQL日志无记录"
    elif slow_time and slow_count <= SLOW_SQL_COUNT_ADVICE:
        text += (f"，慢SQL 记录 {slow_count:,.0f} 条"
                 f"（未超过 {SLOW_SQL_COUNT_ADVICE} 条）")
    return STATUS_OK, text + suffix, extra


def _err_filter_advice(err_dist: TableData) -> List[str]:
    """按 err_no 的重复次数给出错误过滤建议。"""
    if not err_dist.rows:
        return []
    err_no_idx = _column_index(err_dist, "错误编号", "ERR_NO")
    count_idx = _column_index(err_dist, "出现次数", "COUNT")
    if err_no_idx is None or count_idx is None:
        return []
    heavy: List[str] = []
    for row in err_dist.rows:
        count = _num(_cell(row, count_idx)) or 0
        if count >= ERR_REPEAT_WARN:
            heavy.append(f"err_no {_cell(row, err_no_idx)}（{count:,.0f} 次）")
    if not heavy:
        return []
    return [
        f"错误日志中 {'、'.join(heavy)} 重复较多，可按需配置错误过滤避免日志急剧增长："
        "SET EXCLUDE_ERRNO TO 12 屏蔽违反唯一值约束、TO 90 屏蔽语法错误、"
        "TO -90 取消屏蔽、TO 0 清空屏蔽列表"
    ]


# --------------------------------------------------------------------------
# 3.13 备份任务
# --------------------------------------------------------------------------
BACKUP_SUFFIXES = (".exp", ".dmp", ".bak", ".exp.gz", ".dmp.gz", ".bak.gz")
BACKUP_SUBDIRS = ("BACKUP", "XHOME/BACKUP")   # V11/V12 早期版本的备份在 XHOME 下


def _ini_backup_dirs(env: "Env") -> List[str]:
    """从 SETUP/*.ini 里找出含 backup 字样的路径。

    虚谷的 SETUP 配置里默认没有备份目录项（mount.ini 只有 CATA/DATA/REDO/TEMP/UNDO/XGLOG），
    备份路径通常由备份命令指定。这里只是尽力而为：现场若手工加了 backup 配置，能自动带上。
    """
    found: List[str] = []
    server = env.layout.server_dir
    if not server:
        return found
    for name in ("mount.ini", "datafile.ini"):
        path = Path(server) / "SETUP" / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if "backup" not in line.lower() or "=" not in line:
                continue
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value and value not in found:
                found.append(value)
    return found


def evaluate_backup(_tables: Sequence[TableData], env: Env) -> Tuple[str, str, TableData]:
    columns = ["节点", "备份文件", "大小", "修改时间"]
    server = env.server_dir
    if server is None or not _safe_is_dir(server):
        return STATUS_SKIP, "未识别到安装目录，无法检查备份文件。", _table(columns, [])

    local = nodes.local_addresses()
    hosts = [None] + [h for h in env.node_hosts if h and not nodes.is_local(h, local)]
    # SETUP/*.ini 里若手工配了备份路径，一并纳入；与 --backup-dirs 合并去重
    extras: List[str] = list(env.backup_dirs)
    for path in _ini_backup_dirs(env):
        if path not in extras:
            extras.append(path)
    days = env.backup_days
    deadline = datetime.now() - timedelta(days=days) if days > 0 else None

    rows: List[List[str]] = []
    local_label = _local_label(env)
    recent_by_host: dict = {}
    latest_by_host: dict = {}
    missing: List[str] = []
    unreachable: List[str] = []
    unresolved: List[str] = []
    notes: List[str] = []
    uncertain = set()
    seen = set()

    def record(label, folder, display, name, size, stamp):
        if name.startswith(".") or not name.lower().endswith(BACKUP_SUFFIXES):
            return
        try:
            size = int(size)
        except (TypeError, ValueError):
            uncertain.add(label)
            return
        if size <= 0:
            return
        if stamp is None or stamp > datetime.now():
            uncertain.add(label)
            return
        identity = (label, str(folder).rstrip("/"), name)
        if identity in seen:
            return
        seen.add(identity)
        if deadline is not None and stamp < deadline:
            latest_by_host[label] = max(latest_by_host.get(label, stamp), stamp)
            return
        rows.append([label, f"{display}/{name}", _fmt_size(size), stamp.strftime("%Y-%m-%d %H:%M")])
        recent_by_host[label] = recent_by_host.get(label, 0) + 1

    for host in hosts:
        label = host or local_label
        if host is None:
            folders = [(Path(d), d) for d in extras] + [(server / sub, sub) for sub in BACKUP_SUBDIRS]
            for folder, display in folders:
                try:
                    if not folder.is_dir():
                        continue
                    for path in folder.iterdir():
                        if path.is_symlink() or not path.is_file():
                            continue
                        metadata = path.stat()
                        record(label, folder, display, path.name, metadata.st_size,
                               datetime.fromtimestamp(metadata.st_mtime))
                except (OSError, OverflowError, ValueError):
                    uncertain.add(label)
        else:
            if not nodes.ssh_ready(host):
                unreachable.append(host)
                continue
            remote_root = env.node_dirs.get(host) or nodes.remote_install_dir(host, env.port)
            if not remote_root:
                if len(nodes.remote_candidates(host)) > 1:
                    unresolved.append(host)
                    continue
                remote_root = str(server.parent)
            remote_server = nodes.remote_server_dir(host, remote_root) or f"{remote_root}/Server"
            folders = [(d, d) for d in extras] + [(f"{remote_server}/{s}", s) for s in BACKUP_SUBDIRS]
            for folder, display in folders:
                entries = nodes.remote_files(host, folder)
                if entries is None:
                    uncertain.add(label)
                    continue
                for name, size, stamp in entries:
                    record(label, folder, display, name, size, _parse_stamp(stamp))
        if label not in recent_by_host and label not in uncertain:
            missing.append(label)

    if not rows:
        rows = [["-", "（无）", "-", "-"]]
    table = _table(columns, rows)

    if unreachable and not recent_by_host and not (uncertain or unresolved):
        return STATUS_WARN, (
            f"节点 {'、'.join(unreachable)} 无法通过 SSH 访问，未能检查其备份目录；"
            "可执行 ./run.sh --check-nodes 查看账号/端口/免密情况，或人工确认。"
        ), table

    if uncertain:
        notes.append("节点 " + "、".join(sorted(uncertain)) + " 存在无法读取的目录或无法核验的文件元数据")
    if unresolved:
        notes.append("节点 " + "、".join(unresolved) + " 上存在多个实例，未猜测路径，请用 --node-dirs 指定")
    scope = f"最近 {days} 天内的" if days > 0 else ""
    if recent_by_host:
        # 有节点存在有效备份时，只列出这些节点，其余节点合并成一句概括
        notes.append("；".join(f"节点 {host} 有 {count} 个{scope}备份"
                               for host, count in recent_by_host.items()))
        # 「没备份」和「没连上」是两回事，合并成一句会让运维无从下手
        others: List[str] = []
        if missing:
            others.append(f"{len(missing)} 个未找到{scope}备份文件")
        if unreachable:
            others.append(f"{len(unreachable)} 个因 SSH 不可达未检查")
        if unresolved:
            others.append(f"{len(unresolved)} 个未能识别安装路径")
        if others:
            notes.append("其余节点：" + "、".join(others))
    else:
        # 全都没有备份时才逐个说明原因，便于排查
        if missing:
            notes.append(f"节点 {'、'.join(missing)} 未找到{scope}备份文件")
        if unreachable:
            notes.append(f"节点 {'、'.join(unreachable)} 因 SSH 不可达未检查")


    detail = "；".join(notes) + "。"
    scope = "<Server>/BACKUP、<Server>/XHOME/BACKUP"
    if extras:
        scope += "、" + "、".join(extras)
    detail += f"检查范围：{expand_server(scope, env)}。"
    # 只要有一个节点存在有效备份就算通过，其余节点的情况仅作说明
    if recent_by_host:
        return STATUS_OK, detail + "仅确认存在非空备份候选文件，未验证可恢复性。", table
    if uncertain or unresolved or unreachable:
        return STATUS_WARN, detail + "已检查范围内未确认近期备份，请人工核对。", table
    if latest_by_host:
        newest = max(latest_by_host.values())
        ago = (datetime.now() - newest).days
        span = f"{days} 天" if days > 0 else "设定范围"
        return STATUS_WARN, (
            detail + f"所有节点的备份均已超过 {span} 有效期，"
            f"最近一次是 {newest:%Y-%m-%d %H:%M}（{ago} 天前），请检查备份任务是否停摆。"
        ), table
    return STATUS_WARN, (
        detail + "在已检查目录中未找到任何备份文件符合候选规则；其他格式、外部备份及可恢复性请人工核对。"
    ), table


@dataclass
class FileCheck:
    key: str
    section: str
    title: str
    description: str
    command: str
    evaluate: Callable[[Sequence[TableData], Env], Tuple[str, str, TableData]]
    note: str = ""


FILE_CHECKS: List[FileCheck] = [
    FileCheck(
        key="backup", section="3.17", title="备份任务检查",
        description="检查 <Server>/BACKUP、<Server>/XHOME/BACKUP 及额外指定目录中的近期非空备份候选文件；天数可用 --backup-days 调整。"
                    "本项不执行恢复验证。",
        command=BACKUP_COMMAND,
        evaluate=evaluate_backup,
    ),
]

LOG_SECTION = "3.13"
LOG_TITLE = "数据库日志检查"
LOG_DESCRIPTION = (
    "按需过滤查询数据库内部日志（错误日志、事件日志、跟踪日志），统计慢SQL记录数，"
    "并检查服务端目录是否生成核心转储文件。"
    "错误日志、事件日志与跟踪日志的查询限定最近 6 个月，避免全表扫描；"
    "慢SQL 按节点、库、用户聚合计数；只展示命中记录，不导出整张日志表。"
    "重点确认是否存在 19002/系统存取保护事故、严重事件与非法登录。"
)
