"""采集流程：逐项执行 SQL、判定、汇总成 Report。"""
from __future__ import annotations

import json
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import checks, files, host as hostinfo, nodes, parser
from .logger import NullLogger, RunLogger
from .checks import STATUS_FAIL, STATUS_SKIP
from .layout import inspect as inspect_layout, resolve_log_dir
from .report import CheckResult, PartResult, Report
from .xgcli import ConsoleError, XgConsole, _auth_failed, _connect_failed


def _version_text(result: Optional[CheckResult]) -> str:
    if result is None or not result.parts:
        return ""
    return checks.scalar(result.parts[0].table)


def _shape(part: checks.Part, data: PartResult) -> PartResult:
    """采集后的统一整形。

    真机与演示两条路径都必须经过这里，否则很容易出现
    「demo 有列、真机没列」这种只在一边生效的问题。
    """
    if not data.error and part.transform is not None:
        data.table = part.transform(data.table)
    return data


def _collect_multi_node(console: XgConsole, part: checks.Part,
                        env: files.Env,
                        log: Optional[RunLogger] = None,
                        remote_stdin: bool = False,
                        stdin_password: bool = False,
                        section: str = "") -> PartResult:
    """逐节点执行同一条命令并合并。

    有些命令（show dir）返回的是执行所在节点的文件系统，主节点跑一次只能看到
    自己，必须每台都跑。
    """
    data = PartResult(label=part.label, sql=part.sql, render="table", unit=part.unit)
    log = log or NullLogger()
    local = nodes.local_addresses()
    local_label = files._local_label(env)
    hosts = [None] + [h for h in env.node_hosts if h and not nodes.is_local(h, local)]

    rows: List[List[str]] = []
    columns: List[str] = []
    errors: List[str] = []

    def record(host_label: str, note: str, elapsed: float, size: int = 0) -> None:
        """逐节点写一行执行日志，否则 show dir 在日志里完全没有痕迹。"""
        log.sql(section, part.label, part.sql, elapsed, size, f"{host_label} {note}")

    for host in hosts:
        started = time.monotonic()
        if host is None or nodes.is_local(host, local):
            try:
                output = console.run(part.sql)
            except ConsoleError as exc:
                errors.append(f"{local_label}：{exc}")
                record(local_label, f"失败：{exc}", time.monotonic() - started)
                continue
            record(local_label, "本机执行成功", time.monotonic() - started,
                   len((output or "").encode("utf-8", errors="replace")))
            label = local_label
        else:
            if not nodes.ssh_ready(host):
                errors.append(f"{host}：{nodes.ssh_failure_text(host)}")
                record(host, "跳过：SSH 免密不可用", time.monotonic() - started)
                continue
            root = env.node_dirs.get(host) or nodes.remote_install_dir(host, env.port)
            if not root:
                errors.append(f"{host}：未识别安装目录，可用 --node-dirs 指定")
                record(host, "跳过：未识别安装目录", time.monotonic() - started)
                continue
            ok, output = nodes.remote_query(host, root, env.port, env.user,
                                            env.password, part.sql,
                                            use_stdin=remote_stdin,
                                            use_stdin_password=stdin_password)
            if not ok:
                errors.append(f"{host}：{output}")
                log.warn(f"{part.label or '-'} 节点 {host} 未执行：{output}")
                record(host, f"失败：{output}", time.monotonic() - started)
                continue
            note = "远程执行成功"
            if remote_stdin and host in nodes.stdin_fallbacks():
                note = "远程执行成功（sh -s 不可用，已退回参数形式）"
            record(host, note, time.monotonic() - started,
                   len((output or "").encode("utf-8", errors="replace")))
            label = host

        parsed = parser.parse(output or "", part.sql)
        # 连接失败等错误文本要先识别出来，否则会被当成正常结果混进表格
        if parser.looks_like_error(output or "", parsed):
            errors.append(f"{label}：{' '.join((output or '').split())[:120]}")
            continue
        if parsed.parsed and parsed.rows:
            if not columns:
                columns = ["节点"] + list(parsed.columns)
            for row in parsed.rows:
                rows.append([label] + list(row))
            continue

        # 解析不成表格时，按原始文本逐行合并
        for line in (output or "").splitlines():
            text = line.strip()
            if not text or text.startswith("SQL>"):
                continue
            rows.append([label, text])

    if not columns and not rows:
        # 所有节点都没取到结果，按失败处理，避免生成一份「看起来正常」的空报告
        data.error = "；".join(errors[:3]) or "各节点均未取到执行结果"
        return data
    for message in errors:
        node, _, detail = message.partition("：")
        rows.append([node, f"（未执行：{detail}）"])
    if not columns:
        columns = ["节点", "输出"]
    data.table = parser.TableData(columns=columns, rows=rows, parsed=True)
    return data


# 检查项之间的数据依赖：只跑右侧时，必须把左侧一并带上，否则拿不到必要数据
PLAN_DEPENDS = {
    "3.4": ("3.3",),        # 3.4 复用 3.3 的 max_hash_mem
    "3.3": ("2.1",),        # 3.3 的 12.10.13 规则依赖 show db_kernel 的版本号
    "3.13": ("3.1",),       # 日志与备份检查要知道有哪些节点
    "3.17": ("3.1",),
}


def known_sections() -> List[str]:
    """全部检查项编号，按执行顺序（供 --only/--skip 校验与提示）。"""
    return [item[0] for item in _plan()]


def unknown_sections(tokens: List[str]) -> List[str]:
    """返回 --only / --skip 里无法识别的编号。

    拼错时若静默过滤掉，用户会拿到一份 0 项的「正常」报告——
    比直接报错危险得多，所以由调用方据此拒绝运行。
    """
    known = set(known_sections())
    return [token for token in tokens if token not in known]


def select_plan(only: Optional[List[str]] = None,
                skip: Optional[List[str]] = None) -> List[tuple]:
    """按 --only / --skip 过滤执行计划，自动补齐被依赖的项。"""
    plan = _plan()
    if only:
        # 传递闭包：3.4 → 3.3 → 2.1，只展开一层会漏掉 2.1 的版本号
        keep = set()
        pending = list(only)
        while pending:
            token = pending.pop()
            if token in keep:
                continue
            keep.add(token)
            pending.extend(PLAN_DEPENDS.get(token, ()))
        plan = [item for item in plan if item[0] in keep]
    if skip:
        plan = [item for item in plan if item[0] not in skip]
    return plan


DEFAULT_CONCURRENCY = 4      # 默认并发度
MAX_CONCURRENCY = 8          # 上限（单节点连接数上限默认 1000，8 个连接很安全）


def _retryable(message: str) -> bool:
    """只对「可能自己好」的失败重试：超时、连接中断。语句错误重试没意义。"""
    text = message.lower()
    # 口令错 / 连接没建立：重试只会多记一条非法登录，还可能把账号推到锁定阈值。
    # 注意 `connection reset`（建立后断开）不在 _connect_failed 里，仍会重试。
    if _auth_failed(message) or _connect_failed(message):
        return False
    return any(hint in text for hint in ("超时", "timeout", "connection", "连接"))


def _timeout_for(sql: str, override: Optional[int] = None) -> int:
    """按语句形态给超时：show 最快，PL/SQL 与慢SQL 聚合最慢。

    override 来自 `--timeout`：显式指定时直接用它，不再按类型分级。
    之前这个参数收了却没用，`--timeout` 形同虚设。
    """
    if override:
        return override
    text = " ".join(sql.split()).lower()
    if text.startswith("show "):
        return 15
    if "begin" in text or "declare" in text:
        return 180
    # 慢SQL 日志现在是「近 6 个月 + 去 join」的聚合，正常情况下秒级返回。
    # 兜底语句（无过滤/带 join）可能很慢，但也不能让它把整轮巡检拖到三分钟——
    # 现场 180 秒超时让总耗时从 27s 涨到 227s。给 60 秒，失败就明确报「未执行」。
    if "sys_all_slowsql_log" in text:
        return 60
    return 60


_PLSQL = re.compile(r"\b(declare|begin)\b", re.IGNORECASE)


def _join_dangling_paren(sql: str) -> str:
    """把行尾的 `(` 与下一行合并。

    控制台从标准输入读多行语句时，**行尾的 `(` 会被当成语句边界**：
    `where exists (` 换行后，后面的子查询被拆散，报 `[E19132] 语法错误`。
    同一条语句在控制台里手工逐行输入却完全正常——现场 2.3.6 / 2.3.7 就是这样，
    而全工具里只有这两处行尾是 `(`。

    `where exists (select 1` 与 `where exists (\n select 1` 语义完全相同，
    合并后不再有悬空括号。
    """
    lines = sql.splitlines()
    out: List[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.rstrip().endswith("(") and index + 1 < len(lines):
            out.append(line.rstrip() + lines[index + 1].lstrip())
            index += 2
            continue
        out.append(line)
        index += 1
    return "\n".join(out)


def _candidates(part: checks.Part) -> tuple:
    """按顺序返回可尝试的语句。

    依次尝试：
    1. 规避版（行尾 `(` 已合并）——存在悬空括号时优先，这是实测过的失败原因；
       没有悬空括号时就是原语句本身。
    2. 压行版——控制台对多行边界处理出错时（如 `[E10049 L2 C1]`）的兜底。
    3. alternatives——另一套写法，代价最高。
    PL/SQL 块依赖行结构（`end;` 与 `/` 分行），不压行。
    """
    head: tuple = ()
    guarded = _join_dangling_paren(part.sql)
    if guarded != part.sql:
        head += (guarded,)
    head += (part.sql,)

    collapsed = " ".join(part.sql.split())
    if ("\n" in part.sql and collapsed != part.sql
            and not _PLSQL.search(part.sql)
            and collapsed not in head):
        head += (collapsed,)

    # alternatives 同样要规避悬空括号，否则兜底语句会踩同一个坑
    tail: List[str] = []
    for alt in part.alternatives:
        guarded_alt = _join_dangling_paren(alt)
        for cand in (guarded_alt, alt):
            if cand not in head and cand not in tail:
                tail.append(cand)
    return head + tuple(tail)


def _collect_part(console: XgConsole, part: checks.Part,
                  log: Optional[RunLogger] = None,
                  section: str = "") -> PartResult:
    data = PartResult(
        label=part.label, sql=part.sql, render=part.render,
        value_map=dict(part.value_map), unit=part.unit,
        transpose=part.transpose,
    )
    log = log or NullLogger()
    candidates = _candidates(part)
    success: Optional[tuple] = None
    for candidate in candidates:
        data.sql = candidate
        started = time.monotonic()
        try:
            output = console.run(candidate, timeout=_timeout_for(
                candidate, getattr(console, "timeout_override", None)))
        except ConsoleError as exc:
            elapsed = time.monotonic() - started
            # 超时/连接类失败重试一次，语句本身的错误不重试
            if _retryable(str(exc)):
                log.warn(f"{section}.{part.label or '-'} 首次失败，重试：{exc}")
                time.sleep(1.0)
                try:
                    output = console.run(candidate, timeout=_timeout_for(
                candidate, getattr(console, "timeout_override", None)))
                except ConsoleError as retry_exc:
                    data.error = str(retry_exc)
                    data.fatal = True
                    log.sql(section, part.label, candidate,
                            time.monotonic() - started, 0, f"失败（已重试）：{retry_exc}")
                    break
            else:
                data.error = str(exc)
                data.fatal = True
                log.sql(section, part.label, candidate, elapsed, 0, f"失败：{exc}")
                break
        table = parser.parse(output, candidate)
        data.table = table
        # 先不写日志：解析出的行数列数可能被 _shape 的整形改掉，
        # 现在写会记成「0行0列/fallback」，而报告里其实有表。
        success = (candidate, time.monotonic() - started,
                   len(output.encode("utf-8", errors="replace")))
        if parser.looks_like_error(output, table):
            # 只保留有意义的一行：原始输出里有横幅、SQL> 提示符和回显的语句，
            # 直接截断会把 SQL 片段带进报告结论
            data.error = (parser.error_summary(output, candidate)
                          or "返回内容里没有可解析的结果表")
            if candidate != candidates[-1]:
                log.warn(f"{section}.{part.label or '-'} 语句执行失败，换下一种写法重试："
                         f"{data.error}")
                continue
            break
        # 列契约：自定义 SQL 少了必需列就退回下一条（通常是内置默认语句）。
        # 空结果集拿不到列信息，此时不校验，避免把「查询成功但无数据」误判成失败。
        if part.requires and table.columns:
            missing = [col for col in part.requires
                       if checks._column_index(table, col) is None]
            if missing:
                data.error = f"结果缺少必需列：{'、'.join(missing)}"
                if candidate != candidates[-1]:
                    continue
                break
        data.error = ""
        break
    data.failed = bool(data.error)
    if part.optional and data.error:
        # 低版本没有该参数时 show 会报错；这既不是采集故障，也不该出现在报告里。
        # failed 保留原始结果，供「一条都没成功就中止」的判断使用。
        data.error = ""
        data.fatal = False
    result = _shape(part, data)
    if success is not None:
        log.sql(section, part.label, success[0], success[1], success[2],
                f"解析 {len(result.table.rows)}行{len(result.table.columns)}列"
                f"/{result.table.confidence}" if not data.failed else "未执行：未获得有效结果")
    return result


def _judge(check: checks.Check, result: CheckResult,
           shared: Optional[Dict[str, object]] = None) -> None:
    """按子项结果给出结论：全部未执行则标记未执行，否则交给判定函数。

    shared 用于跨检查项复用已采集的值（目前只有 3.4 需要 3.3 的 max_hash_mem）。
    """
    failed = [part for part in result.parts if part.error]
    tables = [part.table for part in result.parts]

    def run_evaluate():
        if shared is not None and check.key in ("memory", "params"):
            return check.evaluate(tables, shared=shared)
        return check.evaluate(tables)

    if not failed:
        result.status, result.analysis = run_evaluate()
        return

    if len(failed) == len(result.parts):
        result.status = STATUS_SKIP
        result.analysis = f"未执行：{failed[0].error or '未知错误'}"
        return

    # 部分子项未执行：仍跑判定拿已采集部分的结论，但状态统一标「未执行」。
    # 之前只在「全部失败」时才判未执行，导致报告里明明写着「执行未成功」，
    # 等级说明表里的「未执行」却是 0，读者无法判断这一项到底查没查。
    _, analysis = run_evaluate()
    names = "、".join((p.label or p.sql.split()[0]) for p in failed[:3])
    more = f" 等 {len(failed)} 项" if len(failed) > 3 else ""
    result.status = STATUS_SKIP
    result.analysis = (f"部分子项未执行（{names}{more}）：{failed[0].error or '未知错误'}。"
                       f"其余子项结论：{analysis}")
    if failed:
        labels = "、".join(part.label or "主查询" for part in failed)
        result.analysis += f"（以下子项未执行：{labels}）"


def _build_logs(console: Optional[XgConsole], env: files.Env,
                payload: Optional[Dict] = None,
                log: Optional[RunLogger] = None) -> CheckResult:
    """3.13 日志检查：三张日志系统表 + 慢 SQL 日志 + 核心转储文件。"""
    # 进度由调用方（run_item）统一上报，这里不再重复
    result = CheckResult(
        key="logs", section=files.LOG_SECTION, title=files.LOG_TITLE,
        description=files.LOG_DESCRIPTION,
        status=STATUS_SKIP, analysis="", layout="parts",
    )
    samples = _demo_samples((payload or {}).get("logs", {})) if console is None else []
    for index, (label, sql, alternatives) in enumerate(files.LOG_STEPS):
        if console is not None:
            # log 必须传下去：之前漏了，3.13 的 7 条 SQL 全部走 NullLogger，
            # 日志里只剩一条 JUDGE，出问题时（如慢 SQL 执行失败）无从定位。
            # 慢SQL时间是个裸数字（3000），单看不知道单位；用 kv 渲染并带上毫秒
            extra = ({"render": "kv", "unit": "毫秒"}
                     if index == files.IDX_SLOW_TIME else {})
            part = _collect_part(console,
                                 checks.Part(label, sql, alternatives=alternatives,
                                             **extra),
                                 log=log, section=files.LOG_SECTION)
        else:
            entry = samples[index] if index < len(samples) else {}
            part = PartResult(label=label, sql=sql)
            if index == files.IDX_SLOW_TIME:
                part.render, part.unit = "kv", "毫秒"
            output = entry.get("stdout", "")
            part.table = parser.parse(output, sql)
            if entry.get("error") or parser.looks_like_error(output, part.table):
                part.error = entry.get("error") or parser.error_summary(output, sql) or "未获取到执行结果"
                part.failed = True
        # 整形必须两条路径都做：之前只在演示分支里调用，导致真机报告缺「错误名」列
        if not part.error:
            if index == files.IDX_EVENT:
                part.table = files.event_table(part.table)
            elif index == files.IDX_ERR_DIST:
                part.table = files.err_code_table(part.table)
            elif index == files.IDX_TRACE:
                part.table = files.trace_table(part.table)
            elif index == files.IDX_ERROR:
                part.table = files.error_table(part.table)
        result.parts.append(part)

    status, analysis, extra = files.evaluate_logs([p.table for p in result.parts], env)
    for label, table, command in extra:
        # 命令里带 <Server> 占位符，换成识别到的实际路径再进报告
        result.parts.append(PartResult(label=label,
                                       sql=files.expand_server(command, env),
                                       table=table))
    # 日志分支原先直接采用 evaluate_logs 的结论，绕过了 _judge 的部分失败判定：
    # 跟踪日志明明没执行，报告却判「正常」，等级表里「未执行」是 0。
    failed = [part for part in result.parts if part.error]
    if failed:
        names = "、".join((part.label or "子项") for part in failed[:3])
        more = f" 等 {len(failed)} 项" if len(failed) > 3 else ""
        result.status = STATUS_SKIP
        result.analysis = (f"部分子项未执行（{names}{more}）：{failed[0].error}。"
                           f"其余子项结论：{analysis}")
    else:
        result.status, result.analysis = status, analysis
    return result


def _file_result(fc: files.FileCheck, env: files.Env,
                 log: Optional[RunLogger] = None) -> CheckResult:
    """执行一个依赖文件系统的巡检项（如备份任务）。"""
    # 进度由调用方（run_item）统一上报，这里不再重复
    result = CheckResult(
        key=fc.key, section=fc.section, title=fc.title,
        # 描述与命令里的 <Server> 都换成识别到的实际安装路径
        description=files.expand_server(fc.description, env),
        status=STATUS_SKIP, analysis="", layout="parts", note=fc.note,
    )
    started = time.monotonic()
    status, analysis, table = fc.evaluate([], env)
    result.parts.append(PartResult(sql=files.expand_server(fc.command, env),
                                   table=table))
    result.status, result.analysis = status, analysis
    # 和 SQL 检查一样写运行日志：之前 log 收了没用，3.17 的节点探测
    # 在日志里只有 JUDGE、没有执行记录，排查「某个节点为什么没查」时无从下手。
    if log is not None:
        log.sql(fc.section, "", files.expand_server(fc.command, env),
                time.monotonic() - started, 0, f"{status}：{analysis[:80]}")
    return result


def plan_items(only: Optional[List[str]] = None,
               skip: Optional[List[str]] = None) -> List[tuple]:
    """按执行顺序返回 [(section, title), ...]，供终端进度板预列。

    必须和 select_plan 用同一套过滤：否则 `--only 3.9` 时进度板列出 21 项、
    实际只跑 1 项，其余 20 项永远停在「排队」，看起来像卡死。
    """
    items: List[tuple] = []
    for section, kind, payload in select_plan(only, skip):
        if payload is not None:
            items.append((section, payload.title))
        elif kind == "logs":
            items.append((section, files.LOG_TITLE))
    return items


def _section_key(section: str):
    return tuple(int(part) for part in section.split(".") if part.isdigit())


def _plan() -> List[tuple]:
    """按文档章节顺序排列执行计划：SQL 检查 + 日志检查 + 文件检查。"""
    plan = [(check.section, "check", check) for check in checks.CHECKS]
    plan.append((files.LOG_SECTION, "logs", None))
    plan.extend((fc.section, "file", fc) for fc in files.FILE_CHECKS)
    plan.sort(key=lambda item: _section_key(item[0]))
    return plan


def _capture_param_context(result: CheckResult, shared: Dict[str, object]) -> None:
    """把 3.3 里后续检查项要复用的参数值存下来，避免重复查询。"""
    for index, name in enumerate(checks.PARAM_ORDER):
        if index >= len(result.parts):
            break
        if name == "max_hash_mem":
            shared["max_hash_mem"] = checks.scalar(result.parts[index].table)


def _new_result(check: checks.Check) -> CheckResult:
    return CheckResult(
        key=check.key, section=check.section, title=check.title,
        description=check.description, status=STATUS_SKIP, analysis="",
        layout=check.layout, note=check.note,
    )


def collect(console: XgConsole, host: str, port: str, user: str,
            log_dir: Optional[str] = None, install_dir: Optional[str] = None,
            progress: Optional[Callable[[str], None]] = None,
            node_dirs: Optional[Dict[str, str]] = None,
            backup_days: Optional[int] = None,
            log: Optional[RunLogger] = None,
            concurrency: int = DEFAULT_CONCURRENCY,
            backup_dirs: Optional[List[str]] = None,
            remote_stdin: bool = False,
            stdin_password: bool = False,
            max_runtime: int = 0,
            only: Optional[List[str]] = None,
            skip: Optional[List[str]] = None) -> Report:
    install_layout = inspect_layout(install_dir)
    directory, _ = resolve_log_dir(log_dir, install_layout)
    env = files.Env(layout=install_layout, log_dir=directory, host=host, port=port,
                    user=user, password=getattr(console, "password", ""),
                    node_dirs=dict(node_dirs or {}),
                    backup_days=(files.BACKUP_KEEP_DAYS if backup_days is None
                                 else backup_days),
                    backup_dirs=list(backup_dirs or []))

    log = log or NullLogger()
    log.info(f"开始巡检：{host}:{port} 用户 {user}，安装目录 {install_layout.install_dir}")
    log.info(f"口令传递：{'标准输入' if stdin_password else '命令行参数 -p'}；"
             f"远程执行：{'标准输入 sh -s' if remote_stdin else '命令行参数'}")
    workers = max(1, min(MAX_CONCURRENCY, concurrency or DEFAULT_CONCURRENCY))
    deadline = (time.monotonic() + max_runtime) if max_runtime and max_runtime > 0 else None
    if deadline is not None:
        log.info(f"总时长上限 {max_runtime} 秒，超时后中止后续检查并出部分报告")
    log.info(f"并发度 {workers}（{len(_plan())} 个检查项）")

    results: List[CheckResult] = []
    shared: Dict[str, object] = {}
    plan = select_plan(only, skip)

    # 进度按章节顺序输出：某项完成时若前面还有没完成的，先攒着，
    # 等前面的都好了再一起按顺序吐出来（既保持顺序，又保留实时性）
    order = [item[0] for item in plan]
    pending: Dict[str, tuple] = {}
    cursor = [0]
    emit_lock = threading.Lock()

    def tick(message: str, elapsed: Optional[float] = None,
             section: Optional[str] = None) -> None:
        if not progress:
            return
        if section is None:
            return
        if elapsed is None:
            # 开始事件：立即通知，不排队——它只用来点亮「正在执行」的动画
            progress(message, None, section)
            return
        with emit_lock:
            pending[section] = (message, elapsed)
            while cursor[0] < len(order) and order[cursor[0]] in pending:
                key = order[cursor[0]]
                msg, cost = pending.pop(key)
                cursor[0] += 1
                progress(msg, cost, key)

    def skip_item(item: tuple, reason: str) -> CheckResult:
        """构造一个「未执行」的结果，保证报告里这一项仍然出现。"""
        section, kind, payload = item
        if kind == "check":
            result = _new_result(payload)
        elif kind == "file":
            result = CheckResult(
                key=payload.key, section=section, title=payload.title,
                description=payload.description, status=STATUS_SKIP,
                analysis="", layout="parts", note=payload.note)
        else:
            result = CheckResult(
                key="logs", section=section, title=files.LOG_TITLE,
                description=files.LOG_DESCRIPTION, status=STATUS_SKIP,
                analysis="", layout="parts")
        result.status = STATUS_SKIP
        result.analysis = f"未执行：{reason}"
        log.warn(f"{section} {result.title} 未执行：{reason}")
        tick(f"[{section}] {result.title}", 0.0, section)
        return result

    def run_item(item: tuple) -> CheckResult:
        """执行一项，并把「这一项」的异常挡在这里。

        判定函数拿到的列数、行数与预期不一致时（换版本后字段变动最常见），
        索引越界之类会直接抛出来。不隔离的话整轮巡检会中断，连报告都没有，
        前面跑完的项也全部作废——所以单项失败必须只影响这一项。
        """
        try:
            return _run_item(item)
        except Exception as exc:          # noqa: BLE001 - 兜住任何单项异常
            return failed_item(item, exc)

    def failed_item(item: tuple, exc: BaseException) -> CheckResult:
        section, kind, payload = item
        if kind == "check":
            result = _new_result(payload)
        elif kind == "file":
            result = CheckResult(
                key=payload.key, section=section, title=payload.title,
                description=payload.description, status=STATUS_FAIL,
                analysis="", layout="parts", note=payload.note)
        else:
            result = CheckResult(
                key="logs", section=section, title=files.LOG_TITLE,
                description=files.LOG_DESCRIPTION, status=STATUS_FAIL,
                analysis="", layout="parts")
        frames = traceback.extract_tb(exc.__traceback__)
        spot = (f"{Path(frames[-1].filename).name}:{frames[-1].lineno}"
                if frames else "-")
        result.status = STATUS_FAIL
        result.analysis = (f"执行异常，本项未得出结论：{type(exc).__name__}: {exc}"
                           f"（{spot}）。其余检查项不受影响，可单独用 --only "
                           f"{section} 复跑定位。")
        log.warn(f"{section} {result.title} 执行异常："
                 f"{type(exc).__name__}: {exc} @ {spot}")
        tick(f"[{section}] {result.title}", 0.0, section)
        return result

    def _run_item(item: tuple) -> CheckResult:
        section, kind, payload = item
        title = payload.title if payload is not None else files.LOG_TITLE
        started = time.monotonic()
        if deadline is not None and started >= deadline:
            return skip_item(item, f"超过总时长上限 {max_runtime} 秒")
        tick(f"[{section}] {title}", None, section)
        if kind == "check":
            result = _new_result(payload)
            for part in payload.parts:
                if part.multi_node:
                    result.parts.append(_collect_multi_node(
                        console, part, env, log, remote_stdin, stdin_password,
                        section))
                else:
                    result.parts.append(_collect_part(console, part, log, section))
            if payload.key == "params":
                _capture_param_context(result, shared)
            _judge(payload, result, shared)
            log.judge(section, title, result.status, result.analysis)
            if payload.key == "version" and result.parts:
                # 必须取 show db_kernel：show version 的首行是客户端版本（如 V2.2.15），
                # 用它会得到错误的版本号，导致 12.10.13 的新规则永远不触发
                for part in result.parts:
                    if part.label == "数据库内核":
                        shared["db_version"] = checks.scalar(part.table)
                        break
            if payload.key == "clusters" and result.parts:
                table = result.parts[0].table
                env.node_hosts = checks.cluster_hosts(table)
                # 多网卡节点：主地址连不上时依次试备用地址
                nodes.set_host_aliases(checks.cluster_host_aliases(table))
        elif kind == "logs":
            result = _build_logs(console, env, log=log)
            log.judge(section, title, result.status, result.analysis)
        else:
            result = _file_result(payload, env, log=log)
            log.judge(section, title, result.status, result.analysis)
        tick(f"[{section}] {title}", time.monotonic() - started, section)
        return result

    if len(plan) < len(_plan()):
        log.info(f"按 --only/--skip 筛选后执行 {len(plan)} 项")

    def _is_check(item: tuple, keys: set) -> bool:
        return item[1] == "check" and item[2] is not None and item[2].key in keys

    # 3.1 必须先跑：它的结果决定后续哪些节点要访问
    head = [item for item in plan if _is_check(item, {"clusters"})]
    # 3.3 → 3.4 有数据依赖（max_hash_mem），必须串行且排在后面
    tail = [item for item in plan if _is_check(item, {"params", "memory"})]
    middle = [item for item in plan if item not in head and item not in tail]

    for item in head:
        results.append(run_item(item))

    if workers > 1 and len(middle) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_item, item) for item in middle]
            for future in as_completed(futures):
                results.append(future.result())
    else:
        for item in middle:
            results.append(run_item(item))

    for item in tail:
        results.append(run_item(item))

    results.sort(key=lambda item: _section_key(item.section))
    check_keys = {item.key for item in checks.CHECKS}
    sql_parts: List[PartResult] = [part for result in results
                                   if result.key in check_keys for part in result.parts]

    # failed 覆盖 optional 子项（error 被清空但确实没执行），error 覆盖文件类子项
    if sql_parts and all(part.failed or part.error for part in sql_parts):
        # 一条都没执行成功，说明客户端本身不可用，直接中止而不是出一份全“未执行”的报告
        raise ConsoleError(sql_parts[0].error or "无法执行 xgconsole")

    timed_out = [item for item in results
                 if item.status == STATUS_SKIP and "超过总时长上限" in item.analysis]
    if timed_out:
        log.warn(f"因超过总时长上限，{len(timed_out)} 项未执行")

    # 降级说明统一攒到这里，巡检结束后一次性输出：
    # 进度行是并发打印的，运行中插提示会打断排版，也看不出是哪个节点。
    notices: List[str] = []
    if stdin_password and not getattr(console, "password_via_stdin", False):
        reason = (getattr(console, "stdin_fallback_reason", "")
                  or "控制台未从标准输入读取口令")
        notices.append(f"本机控制台（{host}）：{reason}；已退回 -p 传参，"
                       "口令会出现在进程命令行")
    if remote_stdin:
        for node in sorted(nodes.stdin_fallbacks()):
            notices.append(f"节点 {node}：不接受 ssh 标准输入（sh -s），"
                           "已退回把命令作为 ssh 参数的形式，口令会出现在 ssh 命令行")
    for notice in notices:
        log.warn(notice)

    log.info(f"采集完成：{len(results)} 项，{len(sql_parts)} 条语句")
    version = next((item for item in results if item.key == "version"), None)
    return Report(
        host=host,
        port=str(port),
        user=user,
        generated_at=datetime.now(),
        version_text=_version_text(version),
        results=results,
        layout=install_layout,
        host_info=hostinfo.collect(install_layout.install_dir if install_layout.exists else None),
        notices=notices,
    )


def _demo_samples(sample: Dict) -> List[Dict]:
    """兼容两种样例格式：{"parts": [...]} 与旧版单个 {"stdout": ...}。"""
    if not sample:
        return []
    if "parts" in sample:
        return list(sample["parts"])
    if "stdout" in sample or "error" in sample:
        return [sample]
    return []


def collect_demo(fixtures: Path, host: str, port: str, user: str,
                 log_dir: Optional[str] = None, install_dir: Optional[str] = None,
                 progress: Optional[Callable[[str, Optional[float], Optional[str]], None]] = None,
                 only: Optional[List[str]] = None,
                 skip: Optional[List[str]] = None) -> Report:
    """离线演示：按 fixtures 里的样例输出走同一套解析与判定。"""
    payload: Dict[str, dict] = json.loads(fixtures.read_text(encoding="utf-8"))
    install_layout = inspect_layout(install_dir)
    directory, _ = resolve_log_dir(log_dir, install_layout)
    env = files.Env(layout=install_layout, log_dir=directory, host=host, port=port,
                    node_dirs={})

    log = NullLogger()
    results: List[CheckResult] = []
    shared: Dict[str, object] = {}
    # 和真实巡检一样受 --only/--skip 约束：演示模式下把这两个参数静默忽略，
    # 用户想单独看某一项时会被误导成「筛选没生效」。
    for section, kind, item in select_plan(only, skip):
        demo_started = time.monotonic()
        demo_title = item.title if item is not None else files.LOG_TITLE
        if progress:
            progress(f"[{section}] {demo_title}", None, section)
        if kind == "check":
            samples = _demo_samples(payload.get(item.key, {}))
            result = _new_result(item)
            for index, part in enumerate(item.parts):
                data = PartResult(
                    label=part.label, sql=part.sql, render=part.render,
                    value_map=dict(part.value_map), unit=part.unit,
                )
                entry = samples[index] if index < len(samples) else {}
                if entry.get("error"):
                    data.error = entry["error"]
                else:
                    output = entry.get("stdout", "")
                    data.table = parser.parse(output, part.sql)
                    if parser.looks_like_error(output, data.table):
                        data.failed = True
                        if not part.optional:
                            data.error = parser.error_summary(output, part.sql) or "未获取到执行结果"
                result.parts.append(_shape(part, data))
            if item.key == "params":
                _capture_param_context(result, shared)
            _judge(item, result, shared)
            results.append(result)
            # 演示模式不探测远程节点，避免真的发起 ssh 连接
        elif kind == "logs":
            results.append(_build_logs(None, env, payload=payload))
        else:
            results.append(_file_result(item, env))
        if progress:
            progress(f"[{section}] {demo_title}", time.monotonic() - demo_started,
                     section)
    log.info(f"演示采集完成：{len(results)} 项")
    version = next((item for item in results if item.key == "version"), None)
    return Report(
        host=host,
        port=str(port),
        user=user,
        generated_at=datetime.now(),
        version_text=_version_text(version),
        results=results,
        layout=install_layout,
        host_info=hostinfo.collect(install_layout.install_dir if install_layout.exists else None),
    )
