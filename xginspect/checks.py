"""巡检项定义与判定规则（纯标准库）。

SQL 取自巡检模板；判定只依据可确定的事实：能判断就下结论，判断不了就标注需人工确认。

每个巡检项（Check）由一个或多个子查询（Part）组成：
- 只有一个子查询时，报告直接展示该查询的结果；
- 多个子查询时，报告按子项分别展示，判定函数按子项顺序拿到结果表列表。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .parser import TableData

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"
STATUS_INFO = "info"

# 结论分四级：正常 / 建议 / 警告 / 异常（另有“未执行”表示没采集到）
STATUS_LABEL = {
    STATUS_OK: "正常",
    STATUS_INFO: "建议",
    STATUS_WARN: "警告",
    STATUS_FAIL: "异常",
    STATUS_SKIP: "未执行",
}

# 可被 config.json 的 thresholds 覆盖的阈值（键名 = 常量名）
THRESHOLD_CASTERS = {
    "TRANS_GAP_WARN": int,
    "SESSION_COUNT_WARN": int,
    "SESSION_MEM_WARN_MB": int,
    "FRAGMENT_RATE_WARN": float,
    "RESEND_DELTA_WARN": int,
    "BACKUP_KEEP_DAYS": int,
    "SGA_PEAK_RATIO_WARN": float,
    "LICENSE_WARN_DAYS": int,
    "BINLOG_LAG_WARN": int,
    "SLOW_SQL_COUNT_ADVICE": int,
    "MEM_ITEM_WARN_MB": int,
    "TEMP_FILE_WARN_GB": float,
    "LOCK_WAIT_COUNT_WARN": int,
    "HOST_MEM_WARN": float,
    "HOST_DISK_WARN": float,
}


def _flatten_thresholds(values: Dict[str, object]) -> Dict[str, object]:
    """把分组的阈值拍平。

    config.json 里按「数据库 / 日志与备份 / 主机」分组，只为便于查找；
    程序按扁平键名匹配，这里统一展开，同时兼容不分组的旧写法。
    """
    flat: Dict[str, object] = {}
    for key, value in values.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict):
            flat.update({k: v for k, v in value.items() if not k.startswith("_")})
        else:
            flat[key] = value
    return flat


def apply_thresholds(values: Optional[Dict[str, object]]) -> List[str]:
    """用配置覆盖阈值常量，返回实际生效的项。

    类型不符或非法值时跳过（保留默认），不因一个错值让整份巡检失败。
    """
    applied: List[str] = []
    if not values:
        return applied
    values = _flatten_thresholds(values)
    for name, caster in THRESHOLD_CASTERS.items():
        if name not in values:
            continue
        raw = values[name]
        if raw is None or raw == "":
            continue
        try:
            value = caster(raw)
        except (TypeError, ValueError):
            continue
        # 与默认值相同就不算「自定义」：config.json 里把默认值抄了一遍时，
        # 不该每次启动都提示「已应用自定义阈值」
        if value == globals().get(name):
            continue
        globals()[name] = value
        applied.append(name)
    return applied


# 现场如与默认值不同，改这里的常量即可（或写在 config.json 的 thresholds 里）
LONG_TRANSACTION_SECONDS = 600     # 会话长事务阈值（秒）
LICENSE_WARN_DAYS = 30             # 授权剩余天数关注阈值
FRAGMENT_RATE_WARN = 50.0          # 表碎片率关注阈值（百分比）
BACKUP_KEEP_DAYS = 3               # 备份文件有效期（天）
# BINLOG 是实时同步：正常应追平到 0，落后 1 个变更日志文件就说明没跟上。
# 原来的 50 是按「批量同步」的直觉设的，对实时链路过于宽松。
BINLOG_LAG_WARN = 1                # 允许落后的变更日志文件数
SLOW_SQL_COUNT_ADVICE = 10         # 慢SQL 记录条数超过该值才给调优建议
MEM_ITEM_WARN_MB = 1024            # 内存监控项（缓存/池等）占用告警阈值（MB）
TEMP_FILE_WARN_GB = 10             # 单个临时表空间文件大小告警阈值（GB）
LOCK_WAIT_COUNT_WARN = 10          # 同时处于等锁状态的线程数告警阈值
HOST_MEM_WARN = 90                 # 主机内存使用率告警阈值（%）
HOST_DISK_WARN = 90                # 安装目录所在磁盘使用率告警阈值（%）
SESSION_COUNT_WARN = 900           # 单实例连接数告警阈值
SESSION_CONCENTRATE = 0.5          # 单节点连接占比超过该值视为分布集中
SESSION_MEM_WARN_MB = 1024         # 单连接内存占用告警阈值（MB）
TRANS_GAP_WARN = 50                # 事务号差值告警阈值（反映节点间同步延迟）
RESEND_DELTA_WARN = 1000           # 丢包重发较上次增加量的告警阈值
SGA_PEAK_RATIO_WARN = 0.9          # SGA 峰值达到 max_hash_mem 的该比例即告警
NODE_STATE_NORMAL = "2"            # show clusters 中节点正常的 node_state 取值
# STORE_STA 按位标记三个版本：01 主版本、10 副版本、11 无效版本
# 正常值：单副本 1、双副本 9、三副本 41
GSTORE_STA_NORMAL = {1: 1, 2: 9, 3: 41}
GSTORE_STA_TWO_OF_THREE = 57       # 三副本配置下实际只有两副本时的正常状态

# sys_thd_status 的 TYPE / STATE 字典（来源：虚谷官方文档）
THD_TYPE_NAMES = {
    1: "主线程", 2: "TCP监听线程", 3: "TCP数据读取线程", 4: "空闲buffer保障线程",
    5: "脏buffer写盘提交线程", 6: "buffer数据写盘线程", 7: "重做日志写盘线程",
    8: "重做日志归档辅助线程", 9: "任务处理线程", 10: "自动化作业调度线程",
    11: "集群维护线程", 12: "系统事件处理线程", 13: "存储维护线程", 14: "内部消息通讯维护",
    15: "内部消息发送线程", 16: "内部消息接收线程", 17: "数据同步线程", 18: "死锁检测线程",
    19: "全局锁处理线程", 20: "代理事务处理线程", 21: "IB网监听线程",
    22: "IB网通讯的消息处理线程", 23: "大buffer交换线程", 24: "变更消息服务线程",
    25: "变更消息写盘线程", 26: "测试线程", 27: "回滚维护线程", 28: "系统时钟线程",
    29: "自动分析维护线程", 30: "任务线程池维护线程", 31: "TCP网络接收线程",
    32: "节点故障辅助处理线程", 33: "节点故障消息广播处理线程", 34: "CHKPT收集服务线程",
    35: "CHKPT推进服务线程", 36: "变更日志写锁消息处理线程",
}
THD_STATE_NAMES = {
    0: "空闲", 1: "运行中", 2: "等候buffer加锁", 3: "等候自由buffer内存", 4: "等候全局锁",
    5: "等候全局锁（带超时）", 6: "等候本地锁", 7: "等候本地锁（带超时）",
    8: "等候局部锁释放", 9: "等候局部锁释放（带超时）", 10: "等待事务提交完成",
    11: "等候redo日志内存", 12: "等候系统日志写盘完成", 13: "等候消息发送窗口",
    14: "等候数据同步完成", 15: "等候RFC调用返回", 16: "等候RMC调用返回",
    17: "等候RBC发送窗口", 18: "等候RBC所有调用返回", 19: "RPC读取等候数据",
    20: "RPC发送等候窗口", 21: "弹射器读等候数据", 22: "弹射器等候发送窗口",
    23: "弹射器执行异常时等候所有管线取消任务", 24: "等候代理事务提交完成",
    25: "等候事务变更日志记载完成", 26: "等候数据buffer写盘完成",
}
# sys_acls.AUTHORITY 位含义（来源：虚谷官方文档）
ACL_OBJECT_BITS = [
    (0x1, "读取"), (0x2, "插入"), (0x4, "更新"), (0x8, "删除"), (0x10, "引用"),
    (0x20, "执行"), (0x40, "建索引"), (0x80, "修改结构"), (0x100, "删除对象"),
    (0x200, "建触发器"), (0x400, "清理空间"),
]
ACL_DB_BITS = [
    (0x7FFFFF, "DBA（全部库级权限）"), (0xFFFFFF, "DBO（含收授权）"),
    (0x80, "在自有模式创建对象"), (0x100, "创建任意对象"), (0x200, "修改任意对象"),
    (0x400, "删除任意对象"), (0x800, "备份"), (0x1000, "恢复"), (0x2000, "整理空间"),
    (0x4000, "数据同步"), (0x8000, "刷新数据"), (0x10000, "授权"), (0x20000, "加密"),
    (0x40000, "创建定时任务"), (0x80000, "调试连接"), (0x10000000, "审计设置"),
    (0x30000000, "审计管理"), (0x40000000, "安全标记"), (0xC0000000, "安全管理"),
]
ACL_DB_MASK = 0xFFFFF800           # 出现这些位即按库级权限解析
# 这些是“组合权限”，必须所有位都置位才算拥有；用 value & bit 会误判
ACL_COMBO_BITS = {0x7FFFFF, 0xFFFFFF, 0x30000000, 0xC0000000}
# sys_objects.obj_type 说明（与 2.2 的 decode 保持一致）
OBJ_TYPE_NAMES = {
    "0": "库", "5": "表", "7": "过程或函数", "8": "序列值", "9": "视图", "11": "触发器",
    "15": "私有同义词", "18": "包", "19": "用户自定义类型", "29": "域",
    "30": "VPD策略", "35": "公共同义词",
}
GSTORE_VERSION_STATE = {0: "不存在", 1: "主版本", 2: "副版本", 3: "无效版本"}

LICENSE_TYPE_NAMES = {
    "0": "试用版",
    "1": "个人版本",
    "2": "标准版本",
    "3": "企业版本",
    "4": "分布式集群版本",
    "5": "通用版本",
    "6": "敏捷版本",
}

FAULT_LEVEL_NAMES = {
    "0": "无故障",
    "1": "仅剩当前 Master 节点，集群已降级为只读",
}

Evaluator = Callable[[Sequence[TableData]], Tuple[str, str]]


@dataclass
class Part:
    """巡检项下的一个子查询。"""

    label: str
    sql: str
    alternatives: Tuple[str, ...] = ()      # 兼容不同版本的备用语句
    render: str = "table"                   # table / kv / code
    value_map: Dict[str, str] = field(default_factory=dict)
    transform: Optional[Callable[[TableData], TableData]] = None   # 采集后对结果做一次整形
    unit: str = ""                          # 单值结果的单位，如 MB
    requires: Tuple[str, ...] = ()          # 结果必须包含的列，缺列即判失败（含自定义 SQL 校验）
    multi_node: bool = False                # 需要逐个节点执行（结果与所在节点有关）
    optional: bool = False                  # 采集失败不算故障（如参数在低版本不存在）
    transpose: bool = False                 # 强制转置：列多行多、横向放不下时用


@dataclass
class Check:
    key: str
    section: str
    title: str
    description: str
    parts: Tuple[Part, ...]
    evaluate: Evaluator
    layout: str = "parts"                   # parts：逐子项展示；kv：汇总为“项目/结果”表
    note: str = ""                          # 章节内的补充说明

    @property
    def sql(self) -> str:
        return self.parts[0].sql if self.parts else ""


# --------------------------------------------------------------------------
# 判定辅助
# --------------------------------------------------------------------------
def _num(value: str) -> Optional[float]:
    """从单元格里取数值，允许带单位（如 "812秒"）。"""
    text = str(value).strip().replace(",", "")
    match = re.match(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _cell(row: List[str], idx: int) -> str:
    return str(row[idx]).strip() if idx < len(row) else ""


def _table(tables: Sequence[TableData], index: int = 0) -> TableData:
    return tables[index] if index < len(tables) else TableData()


COLUMN_LABELS = {
    "ID": "编号", "NODEID": "节点号", "NODE_ID": "节点号", "DB_ID": "库ID",
    "DB_NAME": "库名", "USER_ID": "用户ID", "USER_NAME": "用户名",
    "IP": "IP地址", "TYPE": "类型", "STATE": "状态", "STATUS": "状态",
    "PATH": "路径", "FILE_NO": "文件号", "FILE_NAME": "文件名",
    "MAX_SIZE": "最大大小", "STEP_SIZE": "扩展步长", "CURR_SIZE": "当前大小",
    "MEDIA_ERROR": "介质错误", "CREATE_TIME": "创建时间", "UPDATE_TIME": "更新时间",
    "TRACE_TYPE": "跟踪类型", "TRACE_TIME": "跟踪时间", "TRACE_STR": "跟踪信息",
    "EVENT_TYPE": "事件类型", "EVENT_TIME": "事件时间", "EVENT_STR": "事件信息",
    "START_TIME": "开始时间", "END_TIME": "结束时间", "REMARK": "备注",
}
# 表头被翻成中文后，判定仍要能按英文列名找到它
_LABEL_TO_COLUMN = {label: column for column, label in COLUMN_LABELS.items()}


def _column_index(table: TableData, *keywords: str) -> Optional[int]:
    for idx, name in enumerate(table.columns):
        upper = name.upper()
        original = _LABEL_TO_COLUMN.get(name, "")
        for keyword in keywords:
            key = keyword.upper()
            if key in upper or key == original:
                return idx
    return None


def _has_content(table: TableData) -> bool:
    return bool(table.rows) or bool((table.raw or "").strip())


def scalar(table: TableData) -> str:
    """取单值查询的文本结果（兼容定宽表格与单行输出）。"""
    if table.rows and table.rows[0]:
        return _cell(table.rows[0], 0)
    if table.parsed:
        # 解析成功但没有数据行：说明查询无结果，不要回退到表格边框文本
        return ""
    for line in (table.raw or "").splitlines():
        text = line.strip()
        if text:
            return text[:200]
    return ""


def _sum_column(table: TableData, name: str = "存储(GB)") -> float:
    """按列名取数值列求和。

    不能用固定索引：2.3 加了「库ID」列后，索引 1 从「存储(GB)」变成了「库名」，
    求和全变成 0，报告却写「合计约 0.00 GB」——SQL 和表格都是对的，只是取错了列。
    """
    idx = _column_index(table, name)
    if idx is None:
        return 0.0
    return sum(_num(_cell(row, idx)) or 0.0 for row in table.rows)


def _fmt_gb(value: float) -> str:
    return f"{value:.2f} GB"


# --------------------------------------------------------------------------
# 各巡检项判定
# --------------------------------------------------------------------------
def evaluate_version(tables: Sequence[TableData]) -> Tuple[str, str]:
    labels = ("版本信息", "构建时间", "数据库内核")
    found = [labels[i] for i in range(min(len(labels), len(tables))) if _has_content(tables[i])]
    if not found:
        return STATUS_WARN, "未能获取数据库版本信息，请人工执行 show version 确认。"
    if len(found) < len(tables):
        missing = [labels[i] for i in range(len(tables)) if labels[i] not in found]
        return STATUS_WARN, f"已获取 {'、'.join(found)}；未获取 {'、'.join(missing)}，请人工确认。"
    return STATUS_OK, f"已获取 {'、'.join(found)}，请与业务系统的兼容性矩阵核对。"


def evaluate_objects(tables: Sequence[TableData]) -> Tuple[str, str]:
    types = _table(tables, 0)
    if not types.rows:
        return STATUS_WARN, "未查询到对象统计结果，请确认巡检账号是否有权限访问系统视图。"

    db_idx = _column_index(types, "库名", "DB_NAME")
    type_idx = _column_index(types, "对象类型", "OBJ_TYPE")
    count_idx = _column_index(types, "对象数量", "COUNT")
    if db_idx is None or type_idx is None or count_idx is None:
        return STATUS_WARN, (
            "对象统计结果缺少「库名 / 对象类型 / 对象数量」列，无法汇总，请人工确认上表。")

    by_type: Dict[str, int] = {}
    by_db: Dict[str, int] = {}
    for row in types.rows:
        name = _cell(row, type_idx)
        count = int(_num(_cell(row, count_idx)) or 0)
        by_type[name] = by_type.get(name, 0) + count
        db_name = _cell(row, db_idx)
        by_db[db_name] = by_db.get(db_name, 0) + count

    total = sum(by_type.values())
    tables_count = sum(count for name, count in by_type.items()
                       if name.strip().upper() in ("表", "TABLE"))
    detail = "、".join(f"{name} {count}" for name, count in sorted(
        by_type.items(), key=lambda item: item[1], reverse=True)[:6])
    top_db, top_count = "", 0
    for name, count in by_db.items():
        if count > top_count:
            top_db, top_count = name, count

    text = f"共 {len(by_db)} 个库、{total} 个对象，其中表 {tables_count} 张"
    if top_db:
        text += f"，{top_db} 库对象最多（{top_count} 个）"
    text += f"；按类型分布：{detail}"
    # 表数量只陈述不判定：不同业务规模差异极大，20 万张表也可能完全正常，
    # 按固定阈值报「警告」只会制造噪音。
    return STATUS_OK, text + "。"


def evaluate_storage(tables: Sequence[TableData]) -> Tuple[str, str]:
    labels = STORAGE_LABELS
    sums = [_sum_column(table) for table in tables]
    if not any(table.rows for table in tables):
        return STATUS_WARN, "未查询到存储统计结果，请确认巡检账号权限。"

    # 没取到的子项不能当成 0：否则会出现「整库 0.00 GB、堆表 170 GB」这种自相矛盾
    have = [bool(table.rows) for table in tables]
    detail = "、".join(f"{labels[i]} {_fmt_gb(sums[i])}"
                       for i in range(1, min(len(labels), len(sums))) if have[i])
    total = sums[0] if sums and have[0] else 0.0
    if have[0]:
        text = f"整库存储合计约 {_fmt_gb(total)}"
    else:
        text = "整库存储未获取到"
    if detail:
        text += f"；其中{detail}"
    if total > 0:
        classified = sum(sums[i] for i in range(1, len(sums)) if have[i])
        ratio = classified / total * 100
        if ratio < 90:
            text += (f"。明细合计约占整库的 {ratio:.1f}%，其余为未分类存储"
                     "（系统对象、临时空间等），建议结合现场确认")
    # 合计是这一项的结论主体，它缺了就说明判断不完整
    status = STATUS_OK if have[0] else STATUS_WARN
    return status, text + "。"


def evaluate_license(tables: Sequence[TableData]) -> Tuple[str, str]:
    remain = _num(scalar(_table(tables, 0)))
    type_text = scalar(_table(tables, 1))
    type_name = LICENSE_TYPE_NAMES.get(type_text, "")

    if remain is None:
        return STATUS_WARN, "未能获取授权剩余天数，请人工执行 select get_license_remain_days() 确认。"

    suffix = f"，授权类型为 {type_name}（{type_text}）" if type_name else ""
    if remain < 0:
        return STATUS_WARN, (
            f"授权已过期 {-remain:.0f} 天{suffix}，需立即更换授权文件。")
    if remain <= LICENSE_WARN_DAYS:
        return STATUS_WARN, (
            f"授权剩余 {remain:.0f} 天{suffix}，低于 {LICENSE_WARN_DAYS} 天阈值，"
            "建议尽快安排授权续期。"
        )
    return STATUS_OK, f"授权剩余 {remain:.0f} 天{suffix}，授权有效期充足。"


def _resend_stats(table: TableData) -> Tuple[Dict[str, Dict[str, float]], float]:
    """按节点聚合丢包重发计数，返回 (节点->指标, 最大值)。

    注意 RESEND_MSG_NUM / DISCARD_MSG_NUM 是**自节点启动以来的累计计数**，
    绝对值大小与是否异常无关，只能看相邻两次巡检的增量。
    """
    name_idx = _column_index(table, "TARG_NAME")
    val_idx = _column_index(table, "TARG_VALUE")
    node_idx = _column_index(table, "NODEID", "节点号")
    if name_idx is None or val_idx is None:
        return {}, 0.0

    per_node: Dict[str, Dict[str, float]] = {}
    for row in table.rows:
        node = _cell(row, node_idx).strip() if node_idx is not None else ""
        name = _cell(row, name_idx).strip()
        value = _num(_cell(row, val_idx)) or 0.0
        per_node.setdefault(node or "未知", {})[name] = value

    worst = max((value for values in per_node.values() for value in values.values()),
                default=0.0)
    return per_node, worst


def strip_port(value: str) -> str:
    """去掉地址里的端口。

    show clusters 里的节点常写成 192.0.2.150:14320，那个 14320 是数据库
    内部 UDP 通信端口，与 SSH（默认 22）无关，直接拿去 ssh 会连不上。
    """
    value = value.strip()
    if value.count(":") == 1:                 # IPv4:port
        host, _, port = value.partition(":")
        if port.isdigit():
            value = host
    # 单节点集群的 NODE_IP 常写成 0.0.0.0:0，表示「本节点」，
    # 归一化成回环地址，后续按本机去重，避免同一节点出现两次
    if value in ("0.0.0.0", "*"):
        return "127.0.0.1"
    return value


# show clusters 的 NODE_IP 单元格里可能塞了多个地址：
# `192.0.2.2:51001,192.0.2.2:51002,192.0.2.2:51003,192.0.2.2:51004`
# —— 那是同一个节点的多个数据库内部端口，不是四台机器。
# 整串拿去 ssh 会当成主机名，必然连不上，所以要先拆开再逐个剥端口。
_ADDR_SEP = re.compile(r"[,，;；\s]+")


def _is_network_address(value: str) -> bool:
    """判断是否为网段地址（不是主机）。

    `x.x.x.0` 是网络地址，`0.0.0.0` 是监听地址，都不该被当成集群节点。
    `127.0.0.1` 最后一段是 1，不受影响。
    """
    if value == "0.0.0.0":
        return True
    parts = value.split(".")
    return len(parts) == 4 and parts[3] == "0" and all(p.isdigit() for p in parts)


def cluster_host_aliases(table: TableData) -> Dict[str, List[str]]:
    """每个节点的主地址 -> 备用地址（多网卡、多端口时会有多个）。

    一个节点的 NODE_IP 可能是 `192.0.2.11:51001,192.0.2.12:51002`——
    两块网卡、两个数据库端口，属于**同一台机器**。整串拿去 ssh 会当成主机名；
    拆成两台节点又会让节点数翻倍。所以按顺序取第一个作主地址，其余留作备用：
    主地址连不上时再依次试，避免「业务网卡不通、管理网卡能通」的情况直接失败。
    """
    if not table.rows:
        return {}
    idx = _column_index(table, "IP", "IPADDR", "HOST")
    if idx is None:
        idx = _column_index(table, "NODE_NAME", "NODE", "NAME")
    if idx is None:
        return {}
    mapping: Dict[str, List[str]] = {}
    for row in table.rows:
        tokens = [strip_port(token) for token in _ADDR_SEP.split(_cell(row, idx))]
        tokens = [token for token in tokens if token]
        # `192.0.2.0` 这类网段地址不是主机，拿去 ssh 必然失败，
        # 却会被当成一个节点，报「远程执行失败 / 3 套参数均不通过」。
        real = [token for token in tokens if not _is_network_address(token)]
        tokens = real or tokens          # 全被过滤掉时保留原样，避免节点凭空消失
        if not tokens:
            continue
        primary = tokens[0]
        rest = [token for token in tokens[1:] if token != primary]
        mapping.setdefault(primary, [])
        for token in rest:
            if token not in mapping[primary]:
                mapping[primary].append(token)
    return mapping


def cluster_hosts(table: TableData) -> List[str]:
    """从 show clusters 结果中取节点标识：每个节点一个地址，按出现顺序。"""
    return list(cluster_host_aliases(table))


def evaluate_clusters(tables: Sequence[TableData]) -> Tuple[str, str]:
    clusters, fault = _table(tables, 0), _table(tables, 1)
    fault_level = scalar(fault)
    fault_note = FAULT_LEVEL_NAMES.get(fault_level, "")

    if fault_level == "1":
        return STATUS_FAIL, (
            "集群故障级别为 1：仅剩当前 Master 节点，集群已降级为只读，"
            "需立即排查其余节点状态并联系技术支持。"
        )

    run_info = _table(tables, 2)
    gap_note, gap_max = "", 0.0
    if run_info.rows:
        gap_idx = _column_index(run_info, "事务号差")
        run_node_idx = _column_index(run_info, "节点ID", "NODEID", "节点号")
        if gap_idx is not None:
            gaps = [(_cell(row, run_node_idx if run_node_idx is not None else 0),
                     _num(_cell(row, gap_idx)) or 0.0) for row in run_info.rows]
            gap_max = max((value for _, value in gaps), default=0.0)
            if gap_max > TRANS_GAP_WARN:
                over = [(node.strip(), value) for node, value in gaps if value > TRANS_GAP_WARN]
                gap_note = (f"事务号差超过阈值 {TRANS_GAP_WARN}："
                            + "；".join(f"节点{node} {value:,.0f}" for node, value in over[:5]))
            else:
                # 全部在阈值内时不必逐节点罗列
                gap_note = (f"各节点事务号差均在阈值 {TRANS_GAP_WARN} 内"
                            f"（最大 {gap_max:,.0f}）")

    if not clusters.rows:
        raw = (clusters.raw or "").strip()
        if not raw:
            return STATUS_WARN, "未获取到集群信息，请人工执行 show clusters 确认。"
        return STATUS_WARN, "已获取集群信息，但无法自动判定节点状态，请人工确认上表内容。"

    # 判定依据：所有节点 node_state 均为 2，且 cluster_fault_level 为 0
    state_idx = _column_index(clusters, "NODE_STATE", "节点状态")
    if state_idx is None:
        return STATUS_WARN, "集群信息中没有 node_state 列，请人工确认各节点状态。"

    node_idx = _column_index(clusters, "NODE_ID", "NODE_NAME", "节点号")
    if node_idx is None:
        node_idx = 0
    bad = []
    for row in clusters.rows:
        state = _cell(row, state_idx)
        if state != NODE_STATE_NORMAL:
            bad.append(f"节点 {_cell(row, node_idx)}（状态值 {state}）")

    if bad:
        return STATUS_WARN, (
            f"集群共 {len(clusters.rows)} 个节点，其中 {len(bad)} 个节点状态异常："
            f"{'、'.join(bad[:5])}，请结合上表确认节点是否离线或降级。"
        )

    if fault_level and fault_level != "0":
        return STATUS_WARN, (
            f"集群共 {len(clusters.rows)} 个节点，各节点状态正常，但集群故障级别为 "
            f"{fault_level}（{fault_note or '未知'}），请人工确认。"
        )

    text = f"集群共 {len(clusters.rows)} 个节点，各节点状态正常"
    if fault_note:
        text += f"，故障级别为 {fault_level}（{fault_note}）"
    if gap_max > TRANS_GAP_WARN:
        return STATUS_WARN, (
            text + f"，但{gap_note}，"
            "说明节点间事务进度差异较大，建议检查同步与网络状况。"
        )
    return STATUS_OK, text + "，集群状态正常。" + (f"{gap_note}。" if gap_note else "")


def evaluate_tablespaces(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if table.rows:
        name_idx = _column_index(table, "TABLESPACE_NAME", "表空间名", "NAME")
        names = "、".join(_cell(row, name_idx if name_idx is not None else 0)
                          for row in table.rows[:5])
        return STATUS_FAIL, f"发现 {len(table.rows)} 个表空间存在介质错误（{names}），属于严重异常，需立即处理。"
    if not table.confirmed_empty:
        return STATUS_SKIP, "未能确认查询结果，不能判断是否存在介质错误。"
    return STATUS_OK, "未发现表空间介质错误（查询成功且返回零行）。"


def evaluate_object_valid(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.rows:
        if not table.confirmed_empty:
            return STATUS_SKIP, "未能确认查询结果，不能判断是否存在失效对象。"
        return STATUS_OK, "未发现失效对象（存储过程、视图、触发器、索引均有效）。"

    type_idx = _column_index(table, "OBJ_TYPE", "对象类型")
    by_type: Dict[str, int] = {}
    for row in table.rows:
        name = _cell(row, type_idx) if type_idx is not None else "未知"
        by_type[name] = by_type.get(name, 0) + 1
    detail = "、".join(f"{name} {count} 个" for name, count in sorted(by_type.items()))
    return STATUS_WARN, (
        f"发现 {len(table.rows)} 个失效对象（{detail}），"
        "报告已给出对应对象的重建语句，建议确认失效原因后批量执行。"
    )


def gstore_state_text(sta: str) -> str:
    """把 STORE_STA 解成“主版本+副版本”的可读描述。"""
    try:
        value = int(str(sta).strip())
    except ValueError:
        return ""
    parts = []
    for index in range(3):
        state = (value >> (2 * index)) & 0b11
        if state == 0:
            continue
        parts.append(f"第{index + 1}版本{GSTORE_VERSION_STATE[state]}")
    return "、".join(parts)


def evaluate_gstores(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.rows:
        return STATUS_WARN, "未查询到存储副本状态，请人工执行 select store_sta,store_num,count(1) from sys_gstores 确认。"

    default_copy = _num(scalar(_table(tables, 1)))
    sta_idx = _column_index(table, "STORE_STA")
    num_idx = _column_index(table, "STORE_NUM")
    cnt_idx = _column_index(table, "COUNT", "数量")
    if sta_idx is None:
        return STATUS_WARN, "存储副本结果中没有 STORE_STA 列，请人工确认上表。"

    total = 0
    bad: List[str] = []
    for row in table.rows:
        sta = _cell(row, sta_idx)
        count = int(_num(_cell(row, cnt_idx)) or 0) if cnt_idx is not None else 1
        copies = int(_num(_cell(row, num_idx)) or 0) if num_idx is not None else 0
        total += count

        value = _num(sta)
        expected = GSTORE_STA_NORMAL.get(copies)
        if expected is not None and value == expected:
            continue
        # 两副本但登记了三版本（第三版本无效，STORE_STA=57）属正常：
        # 集群默认按三副本配置、实际只有两个节点时就是这种状态
        # default_copy_num=3 时，两节点集群实际只有两个副本，STORE_STA=57 属正常
        if value == GSTORE_STA_TWO_OF_THREE and (default_copy is None or default_copy >= 3):
            continue
        detail = gstore_state_text(sta) or "未知状态"
        bad.append(f"STORE_STA={sta}（{detail}，副本数 {copies}）{count} 个")

    if not bad:
        note = f"共 {total} 个 GSTORE，状态全部符合预期（单副本 1、双副本 9、三副本 41"
        if default_copy is not None:
            note += f"；default_copy_num={default_copy:.0f}，两副本时 57 亦属正常"
        return STATUS_OK, note + "）。"
    return STATUS_FAIL, (
        f"共 {total} 个 GSTORE，其中 {len(bad)} 种状态异常：{'；'.join(bad[:5])}。"
        "正常值应为单副本 1、双副本 9、三副本 41（01 主版本 + 10 副版本），"
        "出现 11（无效版本）或缺少主版本说明副本异常，需立即排查节点与存储状态。"
    )


def evaluate_sessions(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.rows:
        # 没数据就是没判断依据，不能给「正常」
        return STATUS_SKIP, "未获取到会话明细，无法判断连接与长事务情况，请人工执行会话查询确认。"

    idx = _column_index(table, "事务执行时长", "执行时长", "ELAPSED")
    longest = 0.0
    if idx is not None:
        for row in table.rows:
            value = _num(_cell(row, idx))
            if value is not None:
                longest = max(longest, value)

    by_db, by_node = _table(tables, 1), _table(tables, 2)
    count_idx = _column_index(by_db, "连接数", "COUNT")
    node_idx = _column_index(by_node, "连接数", "COUNT")
    total = 0
    if by_db.rows and count_idx is not None:
        total = sum(int(_num(_cell(row, count_idx)) or 0) for row in by_db.rows)
    elif by_node.rows and node_idx is not None:
        total = sum(int(_num(_cell(row, node_idx)) or 0) for row in by_node.rows)

    issues: List[str] = []
    suggestions: List[str] = []
    notes: List[str] = []
    if total:
        notes.append(f"当前连接总数 {total}")
        if total > SESSION_COUNT_WARN:
            issues.append(f"连接数 {total} 超过阈值 {SESSION_COUNT_WARN}，建议排查连接池配置与连接泄漏")
    if by_node.rows and node_idx is not None and total > 0 and len(by_node.rows) > 1:
        peak_row = max(by_node.rows, key=lambda row: _num(_cell(row, node_idx)) or 0)
        peak = _num(_cell(peak_row, node_idx)) or 0
        ratio = peak / total
        notes.append(f"连接最多的节点为 {_cell(peak_row, 0)}（{peak:,.0f} 个，占 {ratio * 100:.0f}%）")
        if ratio >= SESSION_CONCENTRATE:
            suggestions.append(
                f"连接集中在节点 {_cell(peak_row, 0)}（占 {ratio * 100:.0f}%），"
                "建议检查负载均衡配置或应用连接串")
    if idx is None:
        issues.append("未能解析「事务执行时长」列，长事务情况需人工确认")
    elif longest > LONG_TRANSACTION_SECONDS:
        issues.append(
            f"最近 10 个会话中事务最长执行时长约 {longest:.0f} 秒，超过阈值 "
            f"{LONG_TRANSACTION_SECONDS} 秒，建议排查长事务或锁等待")

    summary = "；".join(notes)
    if issues:
        return STATUS_WARN, (summary + "；" if summary else "") + "；".join(issues) + "。"
    if suggestions:
        return STATUS_INFO, (summary + "；" if summary else "") + "；".join(suggestions) + "。"
    detail = f"共采集 {len(table.rows)} 条会话明细"
    if summary:
        detail += "；" + summary
    if idx is None:
        return STATUS_OK, detail + "。"
    return STATUS_OK, detail + "，未发现长时间挂起的事务。"


def evaluate_memory(tables: Sequence[TableData],
                    shared: Optional[Dict[str, object]] = None) -> Tuple[str, str]:
    threads, sessions = _table(tables, 0), _table(tables, 1)
    monitors, mem_status = _table(tables, 2), _table(tables, 3)
    if not any(t.rows for t in (threads, sessions, monitors, mem_status)):
        return STATUS_WARN, "未获取到内存相关信息，请人工执行内存查询确认。"

    notes: List[str] = []
    issues: List[str] = []

    if threads.rows:
        idx = _column_index(threads, "MEM_SIZE(MB)", "MEM_SIZE")
        peak = max((_num(_cell(row, idx)) or 0.0) for row in threads.rows) if idx is not None else 0.0
        text = f"内存占用最高的线程 {len(threads.rows)} 条"
        if peak:
            text += f"（单线程最大约 {peak:,.2f} MB）"
        notes.append(text)
    if sessions.rows:
        idx = _column_index(sessions, "MEM_SIZE(MB)", "MEM_SIZE")
        peak_conn = max((_num(_cell(row, idx)) or 0.0) for row in sessions.rows) if idx is not None else 0.0
        text = f"内存占用最高的连接 {len(sessions.rows)} 条"
        if peak_conn:
            text += f"（单连接最大约 {peak_conn:,.2f} MB）"
        notes.append(text)
        if peak_conn > SESSION_MEM_WARN_MB:
            issues.append(
                f"存在单连接内存占用 {peak_conn:,.2f} MB，超过 {SESSION_MEM_WARN_MB} MB 阈值，"
                "建议排查该连接执行的大查询或排序")
    if monitors.rows:
        notes.append(f"内存监控项 {len(monitors.rows)} 项")
        # MEM_MONITOR_SQL 已把 targ_value 换算成「监控值」列（形如 512.34MB）
        name_idx = _column_index(monitors, "TARG_NAME", "targ_name")
        val_idx = _column_index(monitors, "监控值")
        heavy: List[str] = []
        if val_idx is not None:
            for row in monitors.rows:
                raw = _num(_cell(row, val_idx))
                if raw is not None and raw > MEM_ITEM_WARN_MB:
                    label = _cell(row, name_idx) if name_idx is not None else "未命名项"
                    heavy.append(f"{label}（{raw:,.2f} MB）")
        if heavy:
            issues.append(
                f"存在 {len(heavy)} 个内存监控项超过 {MEM_ITEM_WARN_MB} MB"
                f"（{'、'.join(heavy[:3])}），建议结合业务负载确认是否正常")
    if mem_status.rows:
        notes.append(f"内存状态指标 {len(mem_status.rows)} 项")

    # SWAP 是否被使用
    total_swap_idx = _column_index(mem_status, "交换内存总的块数量", "TOTAL_SWAP_MEM")
    free_swap_idx = _column_index(mem_status, "当前剩余交换内存块数量", "FREE_SWAP_MEM")
    node_idx = _column_index(mem_status, "节点ID", "NODEID", "节点号")
    if node_idx is None:
        node_idx = 0
    swap_checked = total_swap_idx is not None and free_swap_idx is not None
    if swap_checked:
        for row in mem_status.rows:
            total_swap = _num(_cell(row, total_swap_idx)) or 0.0
            free_swap = _num(_cell(row, free_swap_idx)) or 0.0
            if total_swap > 0 and free_swap < total_swap:
                issues.append(
                    f"节点 {_cell(row, node_idx)} 已使用 SWAP"
                    f"（空闲 {free_swap:,.0f} / 总 {total_swap:,.0f}），"
                    "说明物理内存可能不足"
                )
                break

    # SGA 峰值（上限对比见“重点参数检查”中的 system_sga_mem / max_hash_mem）
    peak_idx = _column_index(mem_status, "峰值数量", "PEAK_SGA_MEM")
    blk_idx = _column_index(mem_status, "排序内存缓存块大小", "SGA_BLK_SIZE")
    peak_mb = 0.0
    if peak_idx is not None and blk_idx is not None:
        for row in mem_status.rows:
            peak = _num(_cell(row, peak_idx)) or 0.0
            blk = _num(_cell(row, blk_idx)) or 0.0
            peak_mb = max(peak_mb, peak * blk / 1024 / 1024)
    # max_hash_mem 已在 3.3 采集过，这里复用，避免重复查询
    max_hash = _num((shared or {}).get("max_hash_mem"))
    if peak_mb and max_hash:
        if peak_mb >= max_hash * SGA_PEAK_RATIO_WARN:
            issues.append(
                f"排序内存峰值接近上限（SGA 峰值约 {peak_mb:,.2f} MB，已达 max_hash_mem "
                f"{max_hash:,.0f} MB 的 {peak_mb / max_hash * 100:.2f}%），"
                "可能发生错误：分配系统全局区内存失败")
        else:
            notes.append(
                f"SGA 峰值约 {peak_mb:,.2f} MB，为 max_hash_mem（{max_hash:,.0f} MB）的 "
                f"{peak_mb / max_hash * 100:.2f}%")
    elif peak_mb:
        notes.append(f"SGA 峰值约 {peak_mb:,.2f} MB，可与重点参数检查中的 max_hash_mem 对照")

    summary = "已采集：" + "；".join(notes) + "。"
    if issues:
        return STATUS_WARN, summary + "；".join(issues) + "。建议排查大排序、大哈希连接或内存泄漏。"
    if not swap_checked:
        # 其余指标正常，但 SWAP 这一项没判断依据，不能整体给「正常」
        return STATUS_WARN, summary + "内存状态指标中未包含 SWAP 字段，SWAP 使用情况未纳入判断。"
    return STATUS_OK, summary + "未使用 SWAP。"


def evaluate_datafiles(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.parsed:
        return STATUS_SKIP, "数据文件信息未能自动解析，无法判断文件状态，请参考上表或原始输出人工确认。"
    if not table.rows:
        return STATUS_WARN, "未查询到数据文件信息，请确认巡检账号权限。"
    return STATUS_OK, f"共查询到 {len(table.rows)} 个数据文件，文件清单与目录分布见上表，运维人员需记录和确认。"


_FRAGMENT_LINE = re.compile(r"在\s*(\S+?)\s*库执行[:：]\s*(.+)$")


def fragmentation_table(table: TableData) -> TableData:
    """整理 3.9 的结果。

    主语句是纯 SQL，直接给出表格，无需处理；只有退回 PL/SQL 块时，输出才是
    send_msg 的「在 X 库执行:alter table …」文本，这里整理成 库名/重整SQL 两列。
    """
    if table.rows:
        return table
    rows: List[List[str]] = []
    for line in (table.raw or "").splitlines():
        match = _FRAGMENT_LINE.search(line.strip())
        if match:
            rows.append([match.group(1), match.group(2).strip()])
    if not rows:
        return table
    return TableData(columns=["库名", "重整SQL"], rows=rows, parsed=True, raw=table.raw)


def evaluate_fragmentation(tables: Sequence[TableData]) -> Tuple[str, str]:
    """统计碎片率超阈值的表。

    主路径是纯 SQL，结果直接是表格，行数即张数；退回 PL/SQL 块时结果由
    send_msg 输出，只能从「共 N 张表」里取汇总值。
    """
    table = _table(tables, 0)
    raw = table.raw or ""
    # 子项全部失败时 _judge 会直接标「未执行」，不会走到这里；
    # 能进来就说明语句执行过，parsed=True 且 0 行是合法的「没有超阈值表」。
    count = len(table.rows) if table.parsed else 0
    match = re.search(r"共\s*(\d+)\s*张表", raw)
    if count == 0 and match:
        # 表格没解析出行时才退回语句块里的汇总值，避免与表格行数打架
        count = int(match.group(1))
    if count == 0 and not table.parsed and not match:
        # 解析不出表格、也没有汇总值：语句多半没真正执行
        return STATUS_SKIP, "碎片率查询结果无法解析，未能判断碎片情况，请参考原始输出人工确认。"

    if count <= 0:
        return STATUS_OK, f"未发现碎片率超过 {FRAGMENT_RATE_WARN:.0f}% 的表，无需重整。"

    # 碎片率偏高属于「可优化」，不是故障：不影响可用性，只需要择机重整
    return STATUS_INFO, (
        f"共 {count} 张表碎片率超过 {FRAGMENT_RATE_WARN:.0f}%，上表已列出各库对应的 rebuild heap 语句。"
        "执行期间可能会发生存储扩充和迁移，并在重整对象上产生排他锁，建议在业务低峰期执行。"
    )


# --------------------------------------------------------------------------
# 巡检语句
# --------------------------------------------------------------------------
TYPE_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       decode(o.obj_type,
              5,  '表',
              7,  '过程或函数',
              8,  '序列值',
              9,  '视图',
              11, '触发器',
              15, '私有同义词',
              18, '包',
              19, '用户自定义类型UDT',
              29, '域',
              30, 'VPD策略',
              35, '公共同义词',
              '未知') as "对象类型",
       count(1) as "对象数量"
from sys_objects o
join sys_databases d
  on o.db_id = d.db_id
group by d.db_id, d.db_name, o.obj_type
order by d.db_id, count(1) desc, o.obj_type;"""

STORAGE_ALL_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
group by d.db_id, d.db_name
order by d.db_id;"""

STORAGE_HEAP_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_tables t
join sys_databases d on t.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and t.gsto_no = g.head_no
group by d.db_id, d.db_name
order by d.db_id;"""

STORAGE_HEAP_INDEX_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_indexes i
join sys_databases d on i.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and i.gsto_no = g.head_no
group by d.db_id, d.db_name
order by d.db_id;"""

STORAGE_PARTI_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_partis p
join sys_databases d on p.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and p.gsto_nos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;"""

STORAGE_PARTI_INDEX_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_idx_partis ip
join sys_databases d on ip.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and ip.gsto_nos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;"""

# 顺序必须与下方 Check("storage") 的 parts 一一对应
STORAGE_LABELS = ("整库", "堆表", "堆表索引", "分区表", "分区表索引",
                  "二级分区表", "二级分区索引", "行外大对象")

STORAGE_LOB_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_lobs l
join sys_databases d on l.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and l.lob_gstos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;"""

# 二级分区的存储号要靠 FORMAT_GSTO_NOS(分区存储号, 子分区号) 换算出来。
# 主语句用需求原文的 `where exists` 写法——现场手工执行验证过能返回结果。
# 注意 `where exists (select 1` 必须写在同一行：控制台从标准输入读多行时，
# 会把行尾的 `(` 当成语句边界，后面的子查询被拆散，报 `[E19132] 语法错误`。
STORAGE_SUBPARTI_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
where exists (select 1
    from sys_partis p
    join sys_subpartis s on p.db_id = s.db_id and p.table_id = s.table_id
    where p.db_id = g.db_id and g.head_no = format_gsto_nos(p.gsto_nos, s.subparti_no)
)
group by d.db_id, d.db_name
order by d.db_id;"""

STORAGE_SUBPARTI_INDEX_SQL = """select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
where exists (select 1
    from sys_idx_partis ip
    join sys_indexes i on i.db_id = ip.db_id and i.index_id = ip.index_id
    join sys_subpartis s on s.db_id = i.db_id and s.table_id = i.table_id
    where ip.db_id = g.db_id and g.head_no = format_gsto_nos(ip.gsto_nos, s.subparti_no)
)
group by d.db_id, d.db_name
order by d.db_id;"""

# 兜底：派生表写法。个别版本对相关子查询优化不佳时可用；
# 但现场反馈虚谷不支持这种 inline view 关联（同样报语法错误），所以只作兜底。
OBJECT_VALID_SQL = """select d.db_id, d.db_name, p.user_id, s.schema_name, p.proc_name as obj_name,
       'PROCEDURE' as obj_type,
       to_char('alter procedure '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||p.proc_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_procedures p,
     sys_databases d,
     sys_schemas s
where p.db_id = d.db_id
  and p.db_id = s.db_id
  and p.schema_id = s.schema_id
  and p.valid = 'F'
union all
select d.db_id, d.db_name, t.user_id, s.schema_name, i.index_name as obj_name,
       'INDEX' as obj_type,
       to_char('reindex '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||t.table_name||CHR(34)||'.'||CHR(34)||i.index_name||CHR(34)||CHR(59)) as re_sql
from sys_indexes i,
     sys_tables t,
     sys_databases d,
     sys_schemas s
where i.table_id = t.table_id
  and i.db_id = t.db_id
  and i.db_id = d.db_id
  and t.schema_id = s.schema_id
  and t.db_id = s.db_id
  and i.valid = 0
union all
select d.db_id, d.db_name, v.user_id, s.schema_name, v.view_name as obj_name,
       'VIEW' as obj_type,
       to_char('alter view '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||v.view_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_views v,
     sys_databases d,
     sys_schemas s
where v.db_id = d.db_id
  and v.schema_id = s.schema_id
  and v.db_id = s.db_id
  and v.valid = 'F'
union all
select d.db_id, d.db_name, t.user_id, s.schema_name, t.trig_name as obj_name,
       'TRIGGER' as obj_type,
       to_char('alter trigger '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||t.trig_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_triggers t,
     sys_databases d,
     sys_schemas s
where t.db_id = d.db_id
  and t.schema_id = s.schema_id
  and t.db_id = s.db_id
  and t.valid = 'F'
order by db_id, schema_name, obj_name;"""

# 3.9 的统计口径：按表聚合 sum(del_num) / (sum(row_num)+sum(del_num))。
# 不用派生表（`from (select ...) t`）：现场虚谷对该写法报 `[E19132] 语法错误`，
# 改为「直接聚合 + having 过滤」，语义完全等价。
# 碎片率超过阈值才需要列出，过滤条件放 having 里。
FRAGMENT_SQL = """select db.db_name as "库名",
       scm.schema_name as "模式名",
       tb.table_name as "表名",
       round(to_number(case when sum(row_num)+sum(del_num) > 0
                      then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                      else 0 end), 2) as "碎片率",
       round(count(distinct gsto.gsto_no)*8/1024.0, 2) as "表存储(GB)",
       'alter table '||CHR(34)||scm.schema_name||CHR(34)||'.'||CHR(34)||tb.table_name||CHR(34)||' rebuild heap'||CHR(59) as "重整SQL"
from sys_databases db
join sys_schemas scm on db.db_id = scm.db_id
join sys_tables tb on tb.schema_id = scm.schema_id
                  and tb.db_id = scm.db_id
join sys_gstores gsto on tb.gsto_no = gsto.head_no
join sys_all_stores sto on gsto.gsto_no = sto.gsto_no
                       and gsto.node_id1 = sto.nodeid
group by db.db_name, scm.schema_name, tb.table_name
having to_number(case when sum(row_num)+sum(del_num) > 0
                      then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                      else 0 end) > 50
order by to_number(case when sum(row_num)+sum(del_num) > 0
                        then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                        else 0 end) desc,
         count(distinct gsto.gsto_no) desc;"""

FRAGMENT_PLSQL = """declare
    cursor cur is
        select
            db.db_name,
            scm.schema_name,
            tb.table_name
        from sys_databases db
        inner join sys_schemas scm on db.db_id = scm.db_id
        inner join sys_tables tb on tb.schema_id = scm.schema_id
                                and tb.db_id = scm.db_id
        inner join sys_gstores gsto on tb.gsto_no = gsto.head_no
        inner join sys_all_stores sto on gsto.gsto_no = sto.gsto_no
                                     and gsto.node_id1 = sto.nodeid
        group by db.db_name, scm.schema_name, tb.table_name
        having to_number(case when sum(row_num)+sum(del_num) > 0
                              then sum(del_num)*1.0/(sum(row_num)+sum(del_num))
                              else 0 end) > 0.5
        order by db.db_name,
                 to_number(case when sum(row_num)+sum(del_num) > 0
                                then sum(del_num)*1.0/(sum(row_num)+sum(del_num))
                                else 0 end) desc;
    db_name varchar;
    schema_name varchar;
    table_name varchar;
    datemark varchar;
begin
    if not cur%isopen then
        open cur;
    end if;
    fetch cur into db_name, schema_name, table_name;
    while cur%found loop
        send_msg('在 '||db_name||' 库执行:'||
                 'alter table '||CHR(34)||schema_name||CHR(34)||'.'||
                 CHR(34)||table_name||CHR(34)||' rebuild heap'||CHR(59));
        fetch cur into db_name, schema_name, table_name;
    end loop;
    send_msg('共'||cur%rowcount||'张表');
    close cur;
end;
/"""

# 显式列出 V11 就有的字段，不用 select *：V12 新增了 SCHED_GRP/SCHED_ID/NUMA_ID，
# 通配符会让报告列数随版本漂移。MEM_SIZE 只保留换算后的 MB 列，避免同一数据出现两次。
MEM_THREAD_SQL = """select nodeid,
       round(mem_size/1024.0/1024, 2) as "MEM_SIZE(MB)",
       id, type, state, curr_tid, wait_type, wait_obj,
       "DATABASE", user_name, loop_num
from sys_all_thd_status
order by mem_size desc limit 10;"""

MEM_SESSION_SQL = """select NODEID,
       round(mem_size/1024.0/1024, 2) as "MEM_SIZE(MB)", SESSION_ID, USER_ID,
       USER_NAME, CURR_USER_ID, CURR_USER_NAME, SCHEMA_ID, SCHEMA, DB_ID, DB_NAME,
       IP, START_T, VISIT_T, STATUS, CURR_TID, CURR_CID, AUTO_COMMIT,
       TRANS_START_T, CMD_START_T
from sys_all_sessions
order by mem_size desc limit 10;"""

MEM_MONITOR_SQL = """select *, round(targ_value::bigint/1024.0/1024, 2)||'MB' as "监控值"
from sys_all_monitors
where targ_name like '%mem%'
order by targ_value::bigint desc, nodeid;"""

# 列名与含义取自官方文档 sys_mem_status；SWAP_* 三列文档标注 V12 才引入，
# 所以另备一份 V11 版（去掉这三列）作为 alternatives，避免 11.0 上整项报错。
MEM_STATUS_SQL = """select nodeid as "节点ID",
       curr_t as "系统时钟",
       buff_size as "数据缓存块大小(Byte)",
       total_buff_num as "数据缓存总的缓存块数量",
       free_buff_num as "当前剩余数据缓存块数量",
       dirty_buff_num as "当前脏数据缓存块数量",
       lru_buff_num as "当前LRU缓存块数量",
       sga_blk_size as "排序内存缓存块大小(Byte)",
       total_sga_mem as "排序内存总的缓存块数量",
       free_sga_mem as "当前剩余排序内存缓存块数量",
       peak_sga_mem as "排序内存缓存块使用峰值数量",
       swap_blk_size as "交换内存块大小(Byte)",
       total_swap_mem as "交换内存总的块数量",
       free_swap_mem as "当前剩余交换内存块数量"
from sys_all_mem_status
order by peak_sga_mem desc, nodeid;"""

MEM_STATUS_SQL_V11 = """select nodeid as "节点ID",
       curr_t as "系统时钟",
       buff_size as "数据缓存块大小(Byte)",
       total_buff_num as "数据缓存总的缓存块数量",
       free_buff_num as "当前剩余数据缓存块数量",
       dirty_buff_num as "当前脏数据缓存块数量",
       lru_buff_num as "当前LRU缓存块数量",
       sga_blk_size as "排序内存缓存块大小(Byte)",
       total_sga_mem as "排序内存总的缓存块数量",
       free_sga_mem as "当前剩余排序内存缓存块数量",
       peak_sga_mem as "排序内存缓存块使用峰值数量"
from sys_all_mem_status
order by peak_sga_mem desc, nodeid;"""

GSTORE_SQL = """select store_sta, store_num, count(1) as "数量"
from sys_gstores
group by store_sta, store_num
order by store_sta, store_num;"""

TEMP_DBF_SQL = """select nodeid, path, file_no, max_size, step_size, curr_size
from sys_all_datafiles
where PATH like '%TEMP%';"""

TEMP_SIZE_SQL = """show def_temp_space_size;"""

# 字段含义与单位取自官方文档 sys_run_info：*_BYTES 均为 Byte，换算成 MB 便于阅读
RUN_INFO_SQL = """select nodeid as "节点ID",
       disk_r_n as "磁盘读取数据块次数",
       round(disk_r_bytes/1024.0/1024, 2) as "磁盘读取数据总大小(MB)",
       disk_w_n as "磁盘写入数据块次数",
       round(disk_w_bytes/1024.0/1024, 2) as "磁盘写入数据总大小(MB)",
       round(net_r_bytes/1024.0/1024, 2) as "连接上读取字节数(MB)",
       round(net_w_bytes/1024.0/1024, 2) as "连接上写入字节数(MB)",
       min_trans_id as "当前节点最小事务ID",
       max_trans_id as "当前节点最大事务ID",
       max_trans_id-min_trans_id as "事务号差"
from sys_all_run_info;"""

THREAD_SQL = """select nodeid, type, state, count(1) as "数量"
from sys_all_thd_status
where state > 0
group by nodeid, type, state
order by nodeid, count(1) desc;"""

ACCESS_LIST_SQL = """select * from sys_all_black_white_list;"""

FORBIDDEN_IP_SQL = """select * from sys_all_forbidden_ips;"""

ACL_SQL = """select d.db_name as "库名",
       gu.user_name as "授权者",
       ru.user_name as "被授权者",
       o.obj_name as "对象名",
       a.object_type as "对象类型",
       a.authority as "权限值",
       a.regrant as "可否转授"
from sys_acls a
left join sys_databases d on a.db_id = d.db_id
left join sys_users gu on a.db_id = gu.db_id and a.grantor_id = gu.user_id
left join sys_users ru on a.db_id = ru.db_id and a.grantee_id = ru.user_id
left join sys_objects o on a.db_id = o.db_id and a.object_id = o.obj_id
order by d.db_name, ru.user_name;"""

ACL_FALLBACK_SQL = "select * from sys_acls;"

BINLOG_DB_SQL = """select db_id, db_name, reg_modify from sys_databases;"""

STREAM_SQL = """select * from sys_streams order by db_id, subs_id, parti_no;"""

MODIFY_LOG_SQL = """select * from sys_modify_logs order by db_id, parti_no;"""

# 重点参数：名称、说明、建议值（show <name> 逐个查询）
PARAM_SPECS: List[Tuple[str, str, str]] = [
    ("task_thd_num", "任务处理线程数", "业务最大并发数 × 2"),
    ("data_buff_mem", "数据缓冲区内存(M)", "实际可用内存的 60%"),
    ("system_sga_mem", "系统全局区内存(M)", "实际可用内存的 20%"),
    ("max_hash_size", "最大 Hash 表槽数", "按 1 亿槽≈800MB 估算，不耗尽内存即可"),
    ("min_hash_size", "最小 Hash 表槽数", "默认 1000，用于修正数据量预估偏差"),
    ("max_hash_mem", "单节点哈希最大内存(M)", "需小于 system_sga_mem"),
    ("max_malloc_once", "最大单次分配内存块(M)",
     "12.10.13 及以上版本上限为 2047；按实际单次内存申请需求设置，不宜无必要地调大"),
    ("max_task_mem", "单任务最大内存(M)",
     "12.10.13 及以上版本需设为 0（不再限制单任务内存）"),
    ("max_loop_num", "存储过程最大循环次数", "按业务预估，0 表示无限制（不建议）"),
    ("def_data_space_size", "默认数据表空间初始尺度(M)", "按业务数据量预估，仅首次初始化生效"),
    ("def_temp_space_size", "默认临时表空间初始尺度(M)", "按业务数据量预估"),
    ("def_undo_space_size", "默认回滚表空间初始尺度(M)", "按业务数据量预估"),
    ("def_redo_file_size", "默认重做日志文件尺度(M)", "适当增大可减少刷盘"),
    ("def_file_step_size", "默认表空间文件增长步长(M)", "避免高峰扩容等待，仅首次初始化生效"),
    ("max_temp_space_size", "临时表空间最大尺度(M)", "-1 表示不限制"),
    ("datafile_write_through", "数据文件立即写盘", "虚拟化环境可设为 false 提升扩容速度"),
    ("max_trans_modify", "单事务最大变更行数", "按业务预估，0 表示无限制（不建议）"),
    ("enable_node_degrade", "是否启用节点降级",
     "默认 true。集群管理节点故障时降级为只读，避免脑裂导致数据不一致；"
     "关闭后故障节点不降级，存在脑裂风险，不建议关闭"),
    ("reg_command", "记录 SQL 命令",
     "默认 false。开启后所有 SQL 记入 COMMAND 日志（超 16KB 截断），便于审计追溯；"
     "高并发场景会增加日志量，按需开启"),
    ("def_compatible_mode", "默认兼容模式",
     "默认 NONE。按业务需要设为 ORACLE/MYSQL/POSTGRESQL 以兼容异构库语法；"
     "仅对新建连接生效，不影响已有会话"),
]

# 各参数的引入版本：低于该版本时参数不存在，不能算「未获取到」
PARAM_MIN_VERSION = {
    "enable_node_degrade": (12, 0, 0),
    "def_compatible_mode": (12, 2, 0),
}

PARAM_ORDER: List[str] = [name for name, _, _ in PARAM_SPECS]


def param_advice(name: str) -> Tuple[str, str]:
    for key, label, advice in PARAM_SPECS:
        if key == name:
            return label, advice
    return name, ""


def _mem_total_mb() -> Optional[float]:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return float(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def evaluate_temp_space(tables: Sequence[TableData]) -> Tuple[str, str]:
    files, param = _table(tables, 0), _table(tables, 1)
    limit = _num(scalar(param))
    if not files.rows:
        return STATUS_WARN, "未查询到 TEMP 数据文件，请人工确认临时表空间是否正常。"
    if limit is None:
        return STATUS_WARN, "未能获取 def_temp_space_size，请人工对比临时表空间文件大小。"

    idx_curr = _column_index(files, "CURR_SIZE")
    idx_max = _column_index(files, "MAX_SIZE")
    idx_path = _column_index(files, "PATH")
    grown: List[str] = []
    near_limit: List[str] = []
    oversized: List[str] = []
    total = 0.0
    for row in files.rows:
        curr = _num(_cell(row, idx_curr)) if idx_curr is not None else None
        max_size = _num(_cell(row, idx_max)) if idx_max is not None else None
        name = _cell(row, idx_path) if idx_path is not None else ""
        if curr is None:
            continue
        total += curr
        if curr > limit:
            grown.append(f"{name}（{curr:,.2f} MB）")
        if max_size and max_size > 0 and curr >= max_size * 0.9:
            near_limit.append(f"{name}（{curr:,.2f}/{max_size:,.2f} MB）")
        if curr > TEMP_FILE_WARN_GB * 1024:
            oversized.append(f"{name}（{curr / 1024:,.1f} GB）")

    if idx_curr is None:
        return STATUS_WARN, (
            f"临时表空间初始尺度 def_temp_space_size = {limit:,.0f} MB，"
            "但结果中没有 CURR_SIZE 列，无法判断文件是否超过初始尺度，请人工核对上表。"
        )
    text = (f"临时表空间初始尺度 def_temp_space_size = {limit:,.0f} MB；"
            f"共 {len(files.rows)} 个临时数据文件，当前合计 {total:,.2f} MB")
    if grown:
        text += f"；已超过初始尺度的文件：{'、'.join(grown[:5])}"
    if oversized:
        return STATUS_WARN, text + (
            f"；{len(oversized)} 个临时数据文件超过 {TEMP_FILE_WARN_GB:g} GB"
            f"（{'、'.join(oversized[:3])}），建议评估临时空间用量与 max_temp_size。"
        )
    if near_limit:
        return STATUS_WARN, text + (
            f"；其中 {len(near_limit)} 个文件已达 max_size 的 90%（{'、'.join(near_limit[:3])}），"
            "继续增长会触发扩容或报 E3018，建议评估 max_temp_space_size 与临时空间使用量。"
        )
    if grown:
        return STATUS_OK, text + "。已发生过自动扩展，可结合业务临时空间用量评估初始尺度。"
    return STATUS_OK, text + "，单个文件均未超过初始尺度。"


def evaluate_binlog(tables: Sequence[TableData]) -> Tuple[str, str]:
    dbs, streams, modify = _table(tables, 0), _table(tables, 1), _table(tables, 2)
    name_idx = _column_index(dbs, "DB_NAME", "库名")
    flag_idx = _column_index(dbs, "REG_MODIFY", "变更开关")
    if name_idx is None or flag_idx is None:
        return STATUS_WARN, (
            "BINLOG 开关结果中缺少 DB_NAME 或 REG_MODIFY 列，无法判断哪些库已开启，请人工确认上表。")

    enabled = [_cell(row, name_idx) for row in dbs.rows
               if _cell(row, flag_idx).strip().upper() in ("T", "1", "Y", "TRUE", "ON")]
    if not enabled:
        return STATUS_OK, "各库 reg_modify 均未开启，未启用 BINLOG 变更记录，无需检查同步状态。"

    head = f"已开启 BINLOG 的库：{'、'.join(enabled)}。"
    if not streams.rows or not modify.rows:
        return STATUS_WARN, head + "未能获取同步任务或变更日志记录，请人工确认同步是否正常。"

    def index_of(table: TableData, *names: str) -> Optional[int]:
        return _column_index(table, *names)

    s_db, s_parti, s_file = (index_of(streams, "DB_ID"), index_of(streams, "PARTI_NO"),
                             index_of(streams, "FILE_NO"))
    m_db, m_parti, m_max = (index_of(modify, "DB_ID"), index_of(modify, "PARTI_NO"),
                            index_of(modify, "MAX_FILE_NO"))
    if None in (s_db, s_parti, s_file, m_db, m_parti, m_max):
        return STATUS_WARN, head + "同步表或变更日志表缺少 DB_ID / PARTI_NO / FILE_NO / MAX_FILE_NO 列，请人工确认。"

    latest: Dict[Tuple[str, str], float] = {}
    for row in modify.rows:
        key = (_cell(row, m_db), _cell(row, m_parti))
        value = _num(_cell(row, m_max))
        if value is None:
            continue
        latest[key] = max(latest.get(key, 0.0), value)

    lags: List[Tuple[Tuple[str, str], float]] = []
    for row in streams.rows:
        key = (_cell(row, s_db), _cell(row, s_parti))
        if key not in latest:
            continue
        file_no = _num(_cell(row, s_file))
        if file_no is None:
            continue
        lags.append((key, latest[key] - file_no))

    if not lags:
        return STATUS_WARN, head + "未能在 sys_streams 与 sys_modify_logs 之间匹配到同库同分区的记录，请人工确认。"

    # 只说明有差异的分区，落后的为 0 不再逐个罗列
    positive = [(key, lag) for key, lag in lags if lag > 0]
    worst = max((lag for _, lag in lags), default=0.0)
    total = len(lags)
    if not positive:
        return STATUS_OK, (
            head + f"按 db_id、parti_no 对齐比较了 {total} 个分区，各分区均无落后，同步无明显积压。")

    values = {lag for _, lag in positive}
    if len(values) == 1 and len(positive) == total:
        # 所有分区落后量一致时逐条罗列只是噪音
        body = f"{total} 个分区均落后 {positive[0][1]:,.0f} 个变更日志文件"
    else:
        detail = "；".join(f"库 {key[0]} 分区 {key[1]} 落后 {lag:,.0f}"
                           for key, lag in positive[:6])
        more = f"等 {len(positive)} 个分区存在落后" if len(positive) > 6 else ""
        body = f"{total} 个分区中 {len(positive)} 个存在落后：{detail}{more}"
    if worst >= BINLOG_LAG_WARN:
        return STATUS_WARN, (
            head + f"{body}。"
            f"最大差值 {worst:,.0f}，已达到阈值 {BINLOG_LAG_WARN}。"
            "BINLOG 为实时同步，正常情况下应追平到 0；存在文件级落后说明同步任务没跟上，"
            "建议检查下游同步链路与任务运行状态。"
        )
    return STATUS_OK, (
        head + f"{body}。"
        f"最大差值 {worst:,.0f}，未达到阈值 {BINLOG_LAG_WARN}。")


_BASELINE: Dict[str, float] = {}


def set_baseline(values: Dict[str, float]) -> None:
    """注入上次巡检的基线值（如 RESEND_MSG_NUM / DISCARD_MSG_NUM）。"""
    _BASELINE.clear()
    _BASELINE.update(values or {})


def evaluate_resend(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    per_node, worst = _resend_stats(table)
    if not per_node:
        return STATUS_WARN, "未查询到节点间丢包重发/丢弃计数，请人工执行 sys_all_monitors 查询确认。"

    # 累计计数的绝对值没有意义（跑得越久越大），只看与上次巡检的增量
    if not _BASELINE:
        return STATUS_OK, (
            f"首次采集，已记录本次基线（当前最大值 {worst:,.0f}）。"
            "丢包重发为累计计数，需与下次巡检对比增量才能判断是否异常。")

    deltas: List[Tuple[str, str, float]] = []
    for node, values in per_node.items():
        for name, value in values.items():
            previous = _BASELINE.get(f"{node}|{name}")
            if previous is None:
                previous = _BASELINE.get(name)      # 兼容旧版只按指标名存的基线
            if previous is None:
                continue
            delta = value - previous
            if delta >= RESEND_DELTA_WARN:
                deltas.append((node, name, delta))

    if deltas:
        deltas.sort(key=lambda item: item[2], reverse=True)
        detail = "、".join(f"节点 {node} 的 {name} 较上次增加 {delta:,.0f}"
                           for node, name, delta in deltas[:3])
        more = f" 等 {len(deltas)} 项" if len(deltas) > 3 else ""
        return STATUS_WARN, (
            f"{detail}{more}，增幅超过阈值 {RESEND_DELTA_WARN}，"
            "说明节点间丢包/重发明显增多，建议检查网络质量与链路负载。")

    return STATUS_OK, (
        f"各节点丢包重发计数较上次的增幅均在阈值 {RESEND_DELTA_WARN} 内"
        f"（当前累计最大值 {worst:,.0f}），节点间通信正常。")


def thread_table(table: TableData) -> TableData:
    """给线程状态结果补上可读的类型/状态说明，同时保留原始字典值。"""
    type_idx = _column_index(table, "TYPE")
    state_idx = _column_index(table, "STATE")
    if type_idx is None or state_idx is None:
        return table
    columns = list(table.columns) + ["类型说明", "状态说明"]
    rows: List[List[str]] = []
    for row in table.rows:
        try:
            type_name = THD_TYPE_NAMES.get(int(_num(_cell(row, type_idx)) or -1), "未知类型")
        except (TypeError, ValueError):
            type_name = "未知类型"
        try:
            state_name = THD_STATE_NAMES.get(int(_num(_cell(row, state_idx)) or -1), "未知状态")
        except (TypeError, ValueError):
            state_name = "未知状态"
        rows.append(list(row) + [type_name, state_name])
    return TableData(columns=columns, rows=rows, parsed=True, raw=table.raw)


def evaluate_threads(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.rows:
        return STATUS_OK, "当前所有线程均处于空闲状态，无运行中或等待中的线程。"

    cnt_idx = _column_index(table, "数量", "COUNT")
    state_idx = _column_index(table, "STATE")
    total = 0
    waits: Dict[str, int] = {}
    for row in table.rows:
        count = int(_num(_cell(row, cnt_idx)) or 0) if cnt_idx is not None else 0
        total += count
        if state_idx is not None:
            try:
                name = THD_STATE_NAMES.get(int(_num(_cell(row, state_idx)) or -1), "未知状态")
            except (TypeError, ValueError):
                name = "未知状态"
            waits[name] = waits.get(name, 0) + count

    # state > 0 是「非空闲」，其中 1 = 运行中，并不属于等待。
    # 原来把 49 个运行中线程算进「等待」，还说「以 IO / 消息等待为主」，与数据矛盾。
    running = waits.pop("运行中", 0)
    waiting = total - running

    detail = "、".join(f"{name} {count}" for name, count in
                       sorted(waits.items(), key=lambda item: item[1], reverse=True)[:4])
    unknown = sum(count for name, count in waits.items() if name == "未知状态")
    if unknown:
        return STATUS_WARN, (
            f"共有 {total} 个线程处于等待状态（{detail}），其中 {unknown} 个线程的状态值"
            "不在字典内，无法判断等待类型，请对照表中原始状态值确认。"
        )
    lock_waits = sum(count for name, count in waits.items()
                     if "锁" in name or name.startswith("同上"))
    if lock_waits > LOCK_WAIT_COUNT_WARN:
        return STATUS_WARN, (
            f"共 {total} 个非空闲线程（运行中 {running}、等待中 {waiting}：{detail}），"
            f"其中锁相关等待 {lock_waits} 个，超过阈值 {LOCK_WAIT_COUNT_WARN}，"
            "建议结合长事务与锁等待情况排查。"
        )
    if lock_waits > 0:
        return STATUS_OK, (
            f"共 {total} 个非空闲线程（运行中 {running}、等待中 {waiting}：{detail}），"
            f"其中锁相关等待 {lock_waits} 个（未超过 {LOCK_WAIT_COUNT_WARN}）。"
        )
    if waiting == 0:
        return STATUS_OK, f"共 {total} 个非空闲线程，全部处于运行中，没有等待中的线程。"
    return STATUS_OK, (
        f"共 {total} 个非空闲线程（运行中 {running}、等待中 {waiting}：{detail}），"
        "等待集中在 IO / 消息收发，属正常现象。")


def evaluate_access(tables: Sequence[TableData]) -> Tuple[str, str]:
    white_black, forbidden = _table(tables, 0), _table(tables, 1)
    forbidden_rows = len(forbidden.rows)
    list_rows = len(white_black.rows)

    if forbidden_rows:
        return STATUS_WARN, (
            f"存在 {forbidden_rows} 条禁止登录 IP 记录，说明曾有来源被主动封禁，"
            "建议核对这些 IP 是否仍在尝试连接，并确认封禁策略是否满足安全要求。"
        )
    if list_rows:
        return STATUS_OK, (
            f"已配置 {list_rows} 条黑白名单访问控制记录，未发现禁止登录 IP，"
            "建议定期复核名单与实际访问来源是否一致。"
        )
    return STATUS_OK, "未配置黑白名单，也未发现禁止登录 IP，当前按默认策略允许访问。"


def acl_level(value: int) -> str:
    """判断是否 DBO/DBA（组合权限，必须全部位都置位）。"""
    if value & 0xFFFFFF == 0xFFFFFF:
        return "DBO（含收授权）"
    if value & 0x7FFFFF == 0x7FFFFF:
        return "DBA（全部库级权限）"
    return ""


def acl_names(value: int) -> List[str]:
    """把权限值解析成可读权限项，组合掩码按“全部置位”判断。"""
    level = acl_level(value)
    if level:
        return [level]
    bits = ACL_DB_BITS if value & ACL_DB_MASK else ACL_OBJECT_BITS
    names: List[str] = []
    known = 0
    for bit, name in bits:
        if bit in ACL_COMBO_BITS:
            # 组合掩码不参与“已覆盖位”统计，避免掩盖未定义位
            if value & bit == bit:
                names.append(name)
            continue
        known |= bit
        if value & bit:
            names.append(name)
    rest = value & ~known
    if rest:
        names.append(f"其他权限位 0x{rest:X}（文档未定义）")
    return names




def tidy_table(table: TableData) -> TableData:
    """只去掉 RESERVED* 保留字段，列名保持与 SQL 查询结果一致（不做翻译）。"""
    if not table.columns:
        return table
    keep = [i for i, name in enumerate(table.columns)
            if not name.upper().startswith("RESERVED")]
    if len(keep) == len(table.columns):
        return table
    columns = [table.columns[i] for i in keep]
    rows = [[_cell(row, i) for i in keep] for row in table.rows]
    return TableData(columns=columns, rows=rows, parsed=True, raw=table.raw)


def acl_table(table: TableData) -> TableData:
    """权限表只保留 DBA/DBO 级授权，其余按汇总描述，避免几百行把报告撑爆。

    原始统计（总条数、用户数、对象数）写进 TableData.raw，供判定函数取用。
    """
    if not table.rows:
        return table

    keep = [i for i, name in enumerate(table.columns)
            if not name.upper().startswith("RESERVED")]
    columns = [table.columns[i] for i in keep] + ["权限说明"]
    auth_idx = _column_index(table, "AUTHORITY", "权限值")
    type_idx = _column_index(table, "OBJECT_TYPE", "对象类型")
    grantee_idx = _column_index(table, "GRANTEE_ID", "被授权者")

    rows: List[List[str]] = []
    users, objects = set(), set()
    db_level = 0
    for row in table.rows:
        cells = [("—" if _cell(row, i).strip().upper() in ("", "NULL") else _cell(row, i))
                 for i in keep]
        value = int(_num(_cell(row, auth_idx)) or 0) if auth_idx is not None else 0

        if type_idx is not None and type_idx in keep:
            pos = keep.index(type_idx)
            type_name = OBJ_TYPE_NAMES.get(cells[pos].strip())
            if type_name:
                cells[pos] = f"{cells[pos]}（{type_name}）"

        if grantee_idx is not None:
            users.add(_cell(row, grantee_idx).strip())
        obj_idx = _column_index(table, "对象名", "OBJ_NAME")
        if obj_idx is not None:
            objects.add(_cell(row, obj_idx).strip())
        if value & ACL_DB_MASK:
            db_level += 1

        level = acl_level(value)
        if level:
            rows.append(cells + [level])

    stats = {"total": len(table.rows), "users": len(users),
             "objects": len(objects), "db_level": db_level, "dba": len(rows)}

    if not rows:
        note = (f"未发现 DBA/DBO 级授权；共 {stats['total']} 条授权，"
                f"涉及 {stats['users']} 个用户、{stats['objects']} 个对象")
        if db_level:
            note += f"，其中 {db_level} 条含部分库级权限"
        if stats["total"] - db_level > 0:
            note += f"，{stats['total'] - db_level} 条为对象级授权"
        rows = [["—"] * (len(columns) - 1) + [note]]

    return TableData(columns=columns, rows=rows, parsed=True,
                     raw=json.dumps(stats, ensure_ascii=False))


def evaluate_acls(tables: Sequence[TableData]) -> Tuple[str, str]:
    table = _table(tables, 0)
    if not table.rows:
        return STATUS_OK, "未查询到显式授权记录，当前仅使用默认权限。"

    try:
        stats = json.loads(table.raw) if table.raw.startswith("{") else {}
    except ValueError:
        stats = {}

    total = stats.get("total", len(table.rows))
    dba = stats.get("dba", 0)
    db_level = stats.get("db_level", 0)
    summary = f"共 {total} 条显式授权记录"

    if dba:
        return STATUS_INFO, (
            f"{summary}，其中 {dba} 条为 DBA/DBO 级高权限授权（见上表）。"
            "高权限账号应严格控制，建议复核被授权者是否为必要账号，并遵循最小权限原则。"
        )
    detail = f"{summary}，未发现 DBA/DBO 级高权限授权"
    if db_level:
        detail += f"；另有 {db_level} 条含部分库级权限（如创建/删除任意对象、授权等），建议复核"
    return STATUS_OK, detail + "。"


def _version_tuple(text: str) -> Optional[Tuple[int, int, int]]:
    """从「XuguDB 12.8.5 (build ...)」里取出 (12, 8, 5)。"""
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def evaluate_params(tables: Sequence[TableData],
                    shared: Optional[Dict[str, object]] = None) -> Tuple[str, str]:
    values: Dict[str, str] = {}
    for name, table in zip(PARAM_ORDER, tables):
        values[name] = scalar(table)
    # zip 会按短的截断：子项没全传时，多出来的参数不会进 values，
    # 于是「已采集 17 个」却只拿到 2 个——缺的必须补成空值才算得准
    for name in PARAM_ORDER:
        values.setdefault(name, "")

    version = _version_tuple(str((shared or {}).get("db_version") or ""))
    # 低于引入版本的参数在库里根本不存在，show 会报错；这不算「未获取到」
    unsupported = set()
    if version is not None:
        unsupported = {name for name, need in PARAM_MIN_VERSION.items() if version < need}
    missing = [name for name in PARAM_ORDER
               if not values.get(name) and name not in unsupported]

    issues: List[str] = []
    suggestions: List[str] = []      # 可优化的配置项 -> 建议
    advices: List[str] = []          # 纯参考信息，不影响结论
    num = {name: _num(value) for name, value in values.items() if value}

    sga = num.get("system_sga_mem")
    hash_mem = num.get("max_hash_mem")
    malloc_once = num.get("max_malloc_once")
    hash_size = num.get("max_hash_size")

    if sga and hash_mem and hash_mem >= sga:
        issues.append(f"max_hash_mem（{hash_mem:,.0f}）应小于 system_sga_mem（{sga:,.0f}）")
    # max_malloc_once 只提示"按需设置、不必调大"，不再用「大于哈希内存/小于 SGA」这类
    # 硬性区间判断，避免结论与建议值自相矛盾
    if num.get("max_trans_modify") == 0:
        suggestions.append("max_trans_modify 为 0（不限制单事务变更行数），建议按业务设置上限")
    if num.get("max_loop_num") == 0:
        suggestions.append("max_loop_num 为 0（存储过程循环不限制），建议按业务设置上限")
    if num.get("max_temp_space_size") == -1:
        suggestions.append("max_temp_space_size 为 -1（临时表空间不限制），建议设置上限")
    degrade = (values.get("enable_node_degrade") or "").strip().lower()
    if degrade in ("false", "0", "off"):
        suggestions.append(
            "enable_node_degrade 为 false，管理节点故障时不会降级为只读，"
            "存在脑裂导致数据不一致的风险，建议设为 true")

    # 12.10.13 起的规则变化：max_task_mem 需为 0，max_malloc_once 上限降到 2047
    if version is not None and version >= (12, 10, 13):
        task_mem = num.get("max_task_mem")
        if task_mem not in (None, 0):
            suggestions.append(
                f"max_task_mem 为 {task_mem:,.0f} MB，12.10.13 及以上版本应设为 0")
        once = num.get("max_malloc_once")
        if once is not None and once > 2047:
            suggestions.append(
                f"max_malloc_once 为 {once:,.0f} MB，超过 12.10.13 及以上版本的上限 2047")

    mem_total = _mem_total_mb()
    if mem_total:
        buff = num.get("data_buff_mem")
        sga = num.get("system_sga_mem")
        if buff and buff > mem_total * 0.8:
            issues.append(f"data_buff_mem（{buff:,.0f} MB）超过物理内存的 80%（{mem_total:,.0f} MB）")
        # 只报「超过 80%」会漏掉另一个方向：内存很大但缓冲池配得极小。
        # 低于参考值的 1/4 才算明显偏低，避免小库、多实例场景频繁打扰。
        if buff and buff < mem_total * 0.6 / 4:
            suggestions.append(
                f"data_buff_mem 为 {buff:,.0f} MB，明显低于参考值 {mem_total * 0.6:,.0f} MB"
                "（物理内存的 60%），建议结合业务数据量评估是否扩容")
        if sga and sga < mem_total * 0.2 / 4:
            suggestions.append(
                f"system_sga_mem 为 {sga:,.0f} MB，明显低于参考值 {mem_total * 0.2:,.0f} MB"
                "（物理内存的 20%），建议结合业务并发与排序需求评估是否扩容")
        advices.append(
            f"本机物理内存约 {mem_total:,.0f} MB，参考值：data_buff_mem≈{mem_total * 0.6:,.0f} MB、"
            f"system_sga_mem≈{mem_total * 0.2:,.0f} MB"
        )

    if missing:
        issues.append(f"未获取到参数：{'、'.join(missing[:5])}")

    # 计数按实际取到值的个数，不能用 PARAM_ORDER 的长度：
    # 老版本没有 max_task_mem 之类的参数时，会同时说「已采集 17 个」和
    # 「未获取到参数：max_task_mem」，自相矛盾。
    checked_total = len(PARAM_ORDER) - len(unsupported)
    collected = checked_total - len(missing)
    summary = (f"已采集 {collected} 个重点参数。" if not missing
               else f"已采集 {collected}/{checked_total} 个重点参数。")
    if unsupported:
        summary += f"当前版本不含：{'、'.join(sorted(unsupported))}。"
    tail = "；".join(advices)
    if issues:
        return STATUS_WARN, summary + "；".join(issues) + "。" + tail
    if suggestions:
        return STATUS_INFO, summary + "；".join(suggestions) + "。" + tail
    if tail:
        return STATUS_OK, summary + tail + "。"
    return STATUS_OK, summary + "各项参数取值在合理范围内。"



CHECKS: List[Check] = [
    Check("version", "2.1", "数据库版本",
          "读取数据库版本、构建时间与内核版本，确认与业务系统要求及厂商支持矩阵一致。",
          parts=(
              Part("版本信息", "show version;", render="kv"),
              Part("构建时间", "show build_time;", render="kv"),
              Part("数据库内核", "show db_kernel;", render="kv"),
          ),
          evaluate=evaluate_version, layout="kv"),

    Check("objects", "2.2", "数据库对象统计",
          "按库、按对象类型统计对象数量，用于评估对象规模与统计信息维护压力。",
          parts=(Part("", TYPE_SQL),),
          evaluate=evaluate_objects),

    Check("storage", "2.3", "数据库存储统计",
          "分别统计整库、堆表、堆表索引、分区表、分区表索引、二级分区表、"
          "二级分区索引与行外大对象的存储规模"
          "（每个 gstore 为 8MB，按存储个数折算），用于评估容量水位与空间分布。",
          # 顺序与 STORAGE_LABELS 一一对应，调整时两处同步
          parts=(
              Part("整库存储", STORAGE_ALL_SQL),
              Part("堆表存储（不含索引）", STORAGE_HEAP_SQL),
              Part("堆表索引存储", STORAGE_HEAP_INDEX_SQL),
              Part("分区表存储", STORAGE_PARTI_SQL),
              Part("分区表索引存储", STORAGE_PARTI_INDEX_SQL),
              Part("二级分区表存储", STORAGE_SUBPARTI_SQL),
              Part("二级分区索引存储", STORAGE_SUBPARTI_INDEX_SQL),
              Part("行外大对象存储", STORAGE_LOB_SQL),
          ),
          evaluate=evaluate_storage),

    Check("license", "2.4", "数据库授权信息",
          "读取授权剩余天数、授权类型与完整授权信息，用于评估授权到期与功能范围风险。",
          parts=(
              Part("授权剩余天数", "select get_license_remain_days();", render="kv"),
              Part("授权类型", "show license_type;", render="kv", value_map=LICENSE_TYPE_NAMES),
              Part("完整授权信息", "show license_info;", render="code"),
          ),
          evaluate=evaluate_license, layout="kv",
          note="授权类型对照：0 试用版、1 个人版本、2 标准版本、3 企业版本、"
               "4 分布式集群版本、5 通用版本、6 敏捷版本。"),

    Check("clusters", "3.1", "集群节点运行状态",
          "查看集群节点、角色与运行状态，并确认集群故障级别，确保无节点缺失或降级。",
          parts=(
              Part("集群节点信息", "show clusters;", requires=("NODE_STATE",)),
              Part("集群故障级别", "show cluster_fault_level;", render="kv",
                   value_map=FAULT_LEVEL_NAMES),
              Part("集群运行状态", RUN_INFO_SQL, requires=("事务号差",)),
          ),
          evaluate=evaluate_clusters,
          note="故障级别 0 表示无故障；1 表示仅剩当前 Master 节点，集群已降级为只读。"),

    Check("tablespaces", "3.10", "表空间状态",
          "查询存在介质错误的表空间；成功返回零行表示未发现介质错误，无响应不作判断。",
          parts=(Part("", "select * from sys_all_tablespaces where media_error = 'T';",
                      transform=tidy_table, requires=("MEDIA_ERROR",)),),
          evaluate=evaluate_tablespaces),

    Check("object_valid", "3.8", "对象有效性查询",
          "汇总存储过程、索引、视图、触发器的失效对象，并给出重建语句或重编译语句，"
          "在运维人员确认失效原因后，便于批量执行修复失效对象。",
          parts=(Part("", OBJECT_VALID_SQL),),
          evaluate=evaluate_object_valid),

    Check("gstores", "3.2", "集群存储状态",
          "按 STORE_STA 与副本数统计 GSTORE，确认副本分布与健康状态，"
          "并读取 default_copy_num 作为副本数基准。"
          "STORE_STA 按位标记三个版本（01 主版本、10 副版本、11 无效版本），"
          "正常值：单副本 1、双副本 9、三副本 41。",
          parts=(
              Part("存储状态分布", GSTORE_SQL, requires=("STORE_STA",)),
              Part("默认副本数", "show default_copy_num;", render="kv"),
          ),
          evaluate=evaluate_gstores),

    Check("sessions", "3.5", "节点连接情况",
          "按事务执行时长倒序查看各节点活动会话，并统计各库连接数与节点连接分布，"
          "用于发现长事务、异常连接与连接倾斜。",
          parts=(Part("当前会话情况",
                      "select nodeid 节点号, user_name 访问用户, ip 访问IP, db_name 登录库名, "
                      "start_t 登录时间, decode(status,112,'IDLE',114,'Running') 运行状态, "
                      "auto_commit 自动提交, curr_tid 当前事务号, trans_start_t 事务开始时间, "
                      "nvl(timestampdiff(second, trans_start_t, sysdate),0)||'秒' as 事务执行时长 "
                      "from sys_all_sessions "
                      "order by 事务执行时长 desc limit 10;"),
              Part("各库连接数",
                   "select d.db_id, d.db_name, count(1) as \"连接数\" "
                   "from sys_all_sessions s join sys_databases d on s.db_id = d.db_id "
                   "group by d.db_id, d.db_name order by d.db_id, d.db_name;"),
              Part("节点连接分布",
                   "select nodeid, count(1) as \"连接数\" from sys_all_sessions "
                   "group by nodeid order by nodeid;"),
          ),
          evaluate=evaluate_sessions),

    Check("memory", "3.4", "内存使用情况",
          "从线程、连接、内存监控项与内存状态四个方面采集内存使用情况，"
          "重点关注 SWAP 占用与 SGA 峰值是否接近 max_hash_mem 上限。",
          parts=(
              # 这两张表列多（11/20 列）且行多（最多 10 行），不转置时列名会被挤成
              # 竖排单字（现场截图里 NODEID 显示成 N O D E I D），只能强制转置。
              Part("内存占用较高的线程", MEM_THREAD_SQL, transpose=True),
              Part("内存占用较高的连接", MEM_SESSION_SQL, transpose=True),
              Part("各类内存监控项", MEM_MONITOR_SQL),
              Part("内存状态指标", MEM_STATUS_SQL,
                   alternatives=(MEM_STATUS_SQL_V11,), transform=tidy_table),
          ),
          evaluate=evaluate_memory),

    Check("datafiles", "3.11", "数据文件检查",
          "查看数据文件基本信息与状态标记，并在每个集群节点上执行 SHOW DIR '/'，"
          "列出该节点数据库目录下各物理文件的分布。",
          parts=(
              Part("数据文件信息", "select * from sys_all_datafiles;", transform=tidy_table),
              Part("数据文件位置", "show dir '/';", render="code", multi_node=True),
          ),
          evaluate=evaluate_datafiles),

    Check("fragmentation", "3.9", "表碎片率检查",
          f"按表聚合删除行与有效行数，统计各库表碎片率，列出碎片率超过 {FRAGMENT_RATE_WARN:.0f}% 的表"
          "并输出重整语句，用于回收删除行占用的空间、降低全表扫描开销。",
          parts=(Part("", FRAGMENT_SQL, alternatives=(FRAGMENT_PLSQL,),
                      transform=fragmentation_table),),
          evaluate=evaluate_fragmentation,
          note="碎片率 = 删除行数 /（有效行数 + 删除行数）。只输出重整语句，不会真正执行 rebuild；"
               "重整会占用额外空间并产生锁，建议在业务低峰期执行。"
               "主语句为纯 SQL；若版本差异导致执行失败，会自动退回等价的 PL/SQL 块。"),

    Check("temp_space", "3.12", "临时表空间使用情况",
          "查询 TEMP 数据文件的当前大小、上限与增长步长（单位 MB），并与 def_temp_space_size"
          "（临时表空间初始尺度，单位 MB）对比，判断临时空间是否发生过扩充、是否接近上限。",
          parts=(
              Part("TEMP 数据文件", TEMP_DBF_SQL),
              Part("默认临时表空间尺度", TEMP_SIZE_SQL, render="kv", unit="MB"),
          ),
          evaluate=evaluate_temp_space,
          note="curr_size、max_size、step_size 与 def_temp_space_size 的单位均为 MB，可直接比较。"),

    Check("access", "3.14", "登录访问限制检查",
          "查看黑白名单访问控制与禁止登录 IP 列表，确认是否存在被主动封禁的来源。",
          parts=(
              Part("黑白名单", ACCESS_LIST_SQL, transform=tidy_table),
              Part("禁止登录 IP", FORBIDDEN_IP_SQL, transform=tidy_table),
          ),
          evaluate=evaluate_access),

    Check("acls", "3.15", "用户权限检查",
          "读取对象授权表 sys_acls，把权限位解析成可读的权限列表，"
          "重点确认是否存在 DBA/DBO 级高权限授权。",
          parts=(Part("", ACL_SQL, alternatives=(ACL_FALLBACK_SQL,),
                      transform=acl_table),),
          evaluate=evaluate_acls,
          note="AUTHORITY 为权限位之和（读取 1、插入 2、更新 4、删除 8、执行 0x20、"
               "修改结构 0x80、删除对象 0x100 等），DBA=0x7fffff、DBO=0xffffff。"
               "库级与对象级权限存在位重叠（如 0x80 在表上是修改结构、在库上是创建对象），"
               "表中保留 AUTHORITY 原始值，解析结果如有疑问请以原值为准。"),

    Check("binlog", "3.16", "BINLOG 同步状态",
          "先检查各库是否开启 BINLOG 变更记录；开启时用 sys_streams.file_no 与 "
          "sys_modify_logs.max_file_no 差值判断同步任务是否积压。",
          parts=(
              Part("各库 BINLOG 开关", BINLOG_DB_SQL, requires=("DB_NAME", "REG_MODIFY")),
              Part("同步任务进度", STREAM_SQL, transform=tidy_table,
                   requires=("DB_ID", "PARTI_NO", "FILE_NO")),
              Part("变更日志文件号", MODIFY_LOG_SQL, transform=tidy_table,
                   requires=("DB_ID", "PARTI_NO", "MAX_FILE_NO")),
          ),
          evaluate=evaluate_binlog,
          note="reg_modify 为 T 表示开启变更记录；差值越大说明同步越滞后。"
               "比较时按相同 db_id、parti_no 对齐。"),

    Check("params", "3.3", "重点参数检查",
          f"逐个 show 出 {len(PARAM_ORDER)} 个重点参数，"
          "主要检查参数当前值是否在合理的范围内。",
          parts=tuple(Part(name, f"show {name};", render="kv",
                              optional=name in PARAM_MIN_VERSION)
                    for name in PARAM_ORDER),
          evaluate=evaluate_params, layout="param",
          note="建议值仅为通用经验：data_buff_mem≈可用内存 60%、system_sga_mem≈20%、"
               "max_hash_mem < system_sga_mem。"),

    Check("threads", "3.6", "节点线程状态",
          "按节点、线程类型与状态统计处于等待中的线程，用于发现锁等待、IO 等待等阻塞点。",
          parts=(Part("", THREAD_SQL, transform=thread_table),),
          evaluate=evaluate_threads,
          note="类型与状态说明依据虚谷线程字典翻译，表中同时保留原始字典值。"),

    Check("resend", "3.7", "节点间丢包重发数",
          "统计节点间丢包重发与丢弃的报文数（RESEND_MSG_NUM / DISCARD_MSG_NUM）。"
          "两者是自节点启动以来的累计计数，需与上次巡检的增量对比，"
          "用于发现集群内部网络质量问题。",
          parts=(Part("", "select * from sys_all_monitors "
                          "where targ_name in ('RESEND_MSG_NUM','DISCARD_MSG_NUM');",
                      transform=tidy_table),),
          evaluate=evaluate_resend),
]


# 执行顺序 = 文档章节顺序
CHECKS.sort(key=lambda item: tuple(int(part) for part in item.section.split(".") if part.isdigit()))
