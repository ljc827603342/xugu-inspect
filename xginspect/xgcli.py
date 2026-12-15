"""内置 xgconsole 的定位、授权与执行（纯标准库）。"""
from __future__ import annotations

import os
import platform
import re
import stat
import subprocess
import sys
from typing import List, Optional, Tuple
import threading
import time
from pathlib import Path

# PTY 重试串行执行：并发 4 个线程同时开伪终端时，多个会话的输出会互相干扰，
# 现场表现为「单跑 --only 3.8 成功、完整巡检却失败」。加锁后一次只跑一个 PTY，
# 代价是失败语句串行重试，但只在失败时触发，正常语句不受影响。
_PTY_LOCK = threading.Lock()

# 控制台「一条语句已经执行完」的信号。管道模式下末尾会打 `Use time:1 ms.`，
# 但 PTY 是 TTY，多数版本执行完只回到 `SQL>` 提示符、不打耗时行——只认
# `Use time:` 会让每条多行语句白等满 5 秒（现场 20 条语句因此多花约 100 秒，
# 总耗时从 27.7s 涨到 133.5s）。这里三种信号任一命中即收尾。
_DONE_MARKS = (b"Use time:", b" row)", b" rows)")
_PROMPT = b"SQL>"


ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}


class ConsoleError(RuntimeError):
    pass


class StdinPasswordError(ConsoleError):
    """控制台没吃下标准输入里的口令，把它当 SQL 执行了。

    detail 保留触发判断的那行输出，用于事后定位是哪类返回导致的误判。
    """

    def __init__(self, detail: str = ""):
        super().__init__("无法从标准输入读取口令，改用 -p")
        self.detail = detail


class AuthError(ConsoleError):
    """口令/认证失败。

    单独一个类型是为了让 `run()` 能一眼认出「换参数也不会成功」——
    每换一次参数都是一次真实登录，会往数据库记一条非法登录。
    """

    def __init__(self, detail: str = ""):
        super().__init__(f"口令或认证失败：{detail}" if detail else "口令或认证失败")
        self.detail = detail


# 控制台没吃下 stdin 口令时，会把口令那行当 SQL 执行，报这类错误。
# 注意：这些字眼也可能出现在**正常**的 SQL 与结果里（3.13 就有
# `err_code as "错误代码"` 的列别名），所以匹配前必须先排除回显。
_STDIN_PW_ERROR_HINTS = ("错误代码", "语法错误", "error code", "syntax error", "无效语句")

# 控制台回显语句时带的前缀
_ECHO_PREFIX = "SQL>"

# 数据库自己报的错误码，形如 [E19119]。出现它说明语句确实被执行了，
# 失败原因在 SQL 而不在口令——不能因为文案里有「错误」字样就判成口令问题。
_DB_ERROR_CODE = re.compile(r"\[E\d{4,}\]")

# xgconsole 输出表格的边框，形如 +------+------+
_TABLE_BORDER = re.compile(r"^\s*\+[-+]+\+\s*$", re.MULTILINE)
# 结果行数标记，如 "(3 rows)"；有些版本只打这个不打边框
_ROWS_MARK = re.compile(r"\(\s*\d+\s+rows?\s*\)", re.IGNORECASE)

# 认证失败的典型文案。命中就说明口令本身不对——换 --hidden-args 或老式参数
# 都不会成功，只会在数据库侧多留几条非法登录记录。现场输错一次口令，后台
# 记到 3 条，账号被锁 3 分钟，就是降级链把「认证失败」当成「参数不兼容」重试。
_AUTH_FAILED_HINTS = (
    "invalid user", "invalid password", "authentication", "access denied",
    "login failed", "no such user", "user not exist", "illegal login",
    "用户不存在", "无此用户", "登录失败", "认证失败", "非法登录",
)

# 参数格式被拒绝——只有这种失败才值得换一套参数重试。
_PARAM_REJECTED_HINTS = (
    "url format", "unknown option", "invalid option", "unrecognized",
    "unrecognised", "bad option", "illegal option",
    "未知选项", "无法识别",
)

# 连接没建立起来。虚谷控制台对「口令错」「地址错」「端口错」只报同一句
# `Connection information error, connection failed.`（现场实测），
# 不区分原因，也不含 invalid user / password 这类词。
# 能确定的是：换参数重试不会成功，只会多记一条 Illegal login。
_CONNECT_FAILED_HINTS = (
    "connection information error", "connection failed", "connect failed",
    "无法连接", "连接失败", "连接被拒绝",
)


def _has_result_table(text: str) -> bool:
    """输出里有没有查询结果表格。

    有表格就说明语句确实执行成功了。3.13.3 查的是 `trace_str like '%Illegal login%'`，
    结果里必然出现 "Illegal login"——不先排除这一点，成功的查询会被
    `_auth_failed` 判成口令错。
    """
    return bool(_TABLE_BORDER.search(text) or _ROWS_MARK.search(text))


def _connect_failed(text: str) -> bool:
    """连接是否根本没建立起来（IP / 端口 / 口令任一不对）。"""
    if _has_result_table(text):
        return False
    lowered = text.lower()
    return any(hint in lowered for hint in _CONNECT_FAILED_HINTS)


def _auth_failed(text: str) -> bool:
    """是否是「口令/认证」失败（中英文都认）。

    英文侧用完整短语而不是裸 `password`——`Please input password:` 是正常
    提示，出现在成功路径上，拿它判失败会把「控制台在等口令」误判成「口令错」。
    """
    if _has_result_table(text):
        return False
    lowered = text.lower()
    if any(hint in lowered for hint in _AUTH_FAILED_HINTS):
        return True
    # 「口令/密码」与「错误/无效/不正确/失败」同时出现也算；
    # 单独的「请输入口令」不含失败字样，不会命中。
    return (any(word in lowered for word in ("口令", "密码"))
            and any(word in lowered for word in ("错误", "无效", "不正确", "失败")))


def _param_rejected(text: str) -> bool:
    """参数格式是否被控制台拒绝（老版本不认识新式参数时会这样）。"""
    lowered = text.lower()
    return any(hint in lowered for hint in _PARAM_REJECTED_HINTS)


def _real_lines(text: str, sql: str = ""):
    """只产出真正的输出行，去掉控制台回显的语句。

    控制台会把执行的 SQL 打到 stdout（`SQL> select err_code as "错误代码" ...`），
    语句本身就可能含「错误代码」这类字眼。直接对全文匹配关键字，
    会把「查询成功」误判成「口令没读到」，进而无谓地把口令退回到命令行。
    """
    flat_sql = " ".join(sql.split())
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(_ECHO_PREFIX):
            continue
        if flat_sql and " ".join(stripped.split()) in flat_sql:
            continue                      # 多行语句的续行，同样属于回显
        yield stripped


def _password_executed(text: str, password: str) -> bool:
    """控制台是否把口令本身当成一条语句执行了——最直接的失败证据。"""
    if not password:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(_ECHO_PREFIX):
            stripped = stripped[len(_ECHO_PREFIX):].strip()
        if stripped.rstrip(";").strip() == password:
            return True
    return False


# 控制台把语句解析坏时的特征。只用来决定「要不要换 PTY 重试」，
# 不作为最终判定——最终仍由 runner 的 looks_like_error 决定。
_BROKEN_HINTS = ("[E19132]", "[E10049]", "语法错误", "字段变量或函数", "字符不完整")


def _looks_broken(text: str) -> bool:
    """输出是否像是「语句被解析坏了」。

    现场管道下发时 `count(*)` 会变成 `c`，报 `字段变量或函数"C"不存在`；
    多行语句报 `[E19132] 语法错误`。这些在终端里手工执行都不会出现。

    注意先判「有没有表格」：查错误日志表（3.13）时，结果里的 ERR_MSG
    本身就含「语法错误」字样，只看关键字会把正常结果误判成失败，
    白白多跑一次 PTY。
    """
    if _TABLE_BORDER.search(text):
        return False
    upper = text.upper()
    return any(hint.upper() in upper for hint in _BROKEN_HINTS)


def _stdin_password_broken(text: str, sql: str, password: str) -> bool:
    """判断是不是「控制台没读 stdin 里的口令，把它当 SQL 执行了」。

    PTY 会把输入回显出来，口令行自然出现在输出里——登录成功时那只是回显，
    不是「被当 SQL 执行」。现场因此有 4 项误报「无法从标准输入读取口令」，
    而实际口令读得好好的、其余 17 项都跑通了。
    """
    if _TABLE_BORDER.search(text):
        # 出表格了说明语句确实执行并拿到结果，口令肯定是读到了
        return False
    if _DB_ERROR_CODE.search(text):
        # 数据库报了具体错误码（如 [E19119]），说明语句执行了、口令没问题，
        # 真实原因是 SQL 本身——之前会误判成「无法从标准输入读取口令」
        return False
    if _password_executed(text, password):
        # 登录成功（Connect ok）时口令行只是回显，不是被当成 SQL 执行
        return "connect ok" not in text.lower()
    return any(hint in line.lower()
               for line in _real_lines(text, sql)
               for hint in _STDIN_PW_ERROR_HINTS)


def _first_hint_line(text: str, sql: str = "") -> str:
    """取出命中失败关键字的第一行（跳过回显），供提示里说明判定依据。"""
    for line in _real_lines(text, sql):
        if any(hint in line.lower() for hint in _STDIN_PW_ERROR_HINTS):
            return line[:120]
    return ""


def _diagnostic(text: str, password: str) -> str:
    return text.replace(password, "***") if password else text


def _check_result(returncode: int, text: str, password: str = "") -> str:
    """退出码非 0 一律视为失败。

    之前只在「返回码非 0 且无输出」时才报错，导致连不上库时
    （有错误文本、返回码非 0）被当成查询成功，整份报告变成假正常。
    """
    if returncode != 0:
        detail = " ".join(_diagnostic(text, password).split())[:200] or "无输出"
        raise ConsoleError(f"xgconsole 返回码 {returncode}：{detail}")
    return text


class XgConsole:
    def __init__(self, app_dir: Path, host: str, port: str, user: str, password: str,
                 database: str = "SYSTEM", timeout: Optional[int] = None,
                 use_stdin_password: bool = False):
        self.app_dir = Path(app_dir)
        self.host = host
        self.port = str(port)
        self.user = user
        self.password = password
        self.database = database
        # timeout 是「用户显式指定」（--timeout），None 表示按语句类型自动分级；
        # self.timeout 只是兜底值，避免 limit 为 None。
        self.timeout_override: Optional[int] = timeout
        self.timeout = timeout or 120
        self._style: Optional[str] = None   # None=未探测，成功一次后固定为 new/old
        # None=还没试过，True=该版本支持 --hidden-args，False=不支持
        self._hidden: Optional[bool] = None
        # 口令是否改走标准输入（默认否）。_stdin_pw 记录探测结果：
        # None=未验证，True=可用，False=该控制台不支持，已退回 -p
        self.use_stdin_password = use_stdin_password
        self._stdin_pw: Optional[bool] = None
        # 退回 -p 的原因（空表示未发生）。由调用方在巡检结束后统一提示，
        # 不在查询过程中打印——并发输出会把进度行打断。
        self.stdin_fallback_reason: str = ""
        self.path = self._locate()

    def _locate(self) -> Path:
        machine = platform.machine().lower()
        arch = ARCH_MAP.get(machine)
        if arch is None:
            raise ConsoleError(
                f"当前 CPU 架构 {machine} 不在支持列表（x86_64 / aarch64），"
                "可把对应架构的 xgconsole 放到 vendor/xgconsole/<arch>/ 下。"
            )
        root = self.app_dir / "vendor" / "xgconsole" / arch
        binary = root / "xgconsole"
        if not binary.exists():
            raise ConsoleError(f"内置 xgconsole 不存在：{binary}")
        self.authorize(binary)
        return binary

    @staticmethod
    def authorize(path: Path) -> None:
        """补齐可执行权限；包内文件来自 Windows 打包，权限位可能丢失。"""
        try:
            mode = path.stat().st_mode
            wanted = mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IRUSR | stat.S_IWUSR
            if wanted != mode:
                os.chmod(path, wanted)
        except OSError as exc:
            raise ConsoleError(f"无法设置执行权限：{path}（{exc}）") from exc

    @staticmethod
    def build_payload(sql: str) -> str:
        """把语句整理成标准输入内容。

        PL/SQL 块以 `/` 结尾（declare ... end; /），必须整段原样发送；
        普通语句统一补一个分号，保证控制台一定执行。
        """
        statement = sql.rstrip()
        if statement.endswith("/"):
            return statement + "\n"
        return statement.rstrip(";") + ";\n"

    def command_for(self, style: str, with_password: bool = True) -> list:
        """按版本拼命令行。

        新版本：xgconsole -s nssl -P 5138 -h 127.0.0.1 -d SYSTEM -u SYSDBA -p *** --hidden-args
        老版本：xgconsole nssl 127.0.0.1 5138 SYSTEM SYSDBA ***

        `--hidden-args` 让控制台把自己在 `ps -ef` 里的参数抹掉，口令因此不会
        留在进程列表；老版本没有该选项。探测到不支持时自动去掉。

        with_password=False 时不传 `-p`，改由标准输入先喂口令（见 `_run_once`），
        这样连进程创建时的 execve 参数里都没有口令。
        """
        if style == "old":
            return [str(self.path), "nssl", self.host, self.port,
                    self.database, self.user, self.password]
        command = [
            str(self.path),
            "-s", "nssl",
            "-P", self.port,
            "-h", self.host,
            "-d", self.database,
            "-u", self.user,
        ]
        if with_password:
            command += ["-p", self.password]
        if self._hidden is not False:
            command.append("--hidden-args")
        return command

    @property
    def password_via_stdin(self) -> bool:
        """口令实际是否走标准输入（探测失败退回 -p 后为 False）。"""
        return bool(self.use_stdin_password and self._stdin_pw is not False)

    def run(self, sql: str, timeout: Optional[int] = None) -> str:
        """执行一条 SQL。

        降级顺序：口令走 stdin → 口令走 -p（隐藏参数）→ 不隐藏参数 → 老版本参数。
        认证失败一律立即抛出，不额外重试，避免触发账号锁定。
        """
        style = self._style or "new"
        attempts = 0
        while True:
            attempts += 1
            with_password = not (self.use_stdin_password and self._stdin_pw is not False)
            try:
                text = self._run_once(sql, style, timeout, with_password)
            except ConsoleError as exc:
                # 认证失败：口令本身不对，换参数只会多留几条非法登录记录。
                if isinstance(exc, AuthError):
                    raise
                detail = getattr(exc, "detail", "") or str(exc)
                # 现场输错一次口令，数据库侧记到 3 条、账号被锁 3 分钟，
                # 就是这里把「认证失败」当成「参数不兼容」反复重试造成的。
                if _auth_failed(detail) or _connect_failed(detail):
                    raise
                # 硬上限：连到了数据库却反复失败，一次 run 最多登录 2 次。
                # `_auth_failed` 靠文案匹配，现场措辞不在列表里时兜不住——
                # 现场已两次出现「输错一次口令 → 3 条 Illegal login → 锁 3 分钟」，
                # 这里是不依赖文案的最后一道保险。
                # 只对「已经连上库」的失败计数：参数解析失败（URL format error 等）
                # 根本没走到认证，不产生 Illegal login，老版本兼容要试 3 套参数，
                # 不能被这个上限误伤。
                if attempts >= 2 and "connect" in detail.lower():
                    raise
                # 控制台不支持从 stdin 读口令，退回 -p。
                # （口令错的情况已在上面拦住，不会走到这里。）
                # 这里不打印：进度行是并发输出的，插一条提示会把排版打断。
                # 记下原因，由调用方在巡检结束后统一输出，并标明是本机控制台。
                if not with_password:
                    if self._stdin_pw is True:
                        # 前面已经验证过 stdin 传口令可用，这次失败是语句本身的问题，
                        # 不能因此退回 -p——那会让口令不必要地出现在命令行里。
                        # 但异常消息不能沿用「无法从标准输入读取口令」，那会把
                        # 排查方向带偏（现场就见过报告写「未执行：无法从标准输入
                        # 读取口令」，其实口令读得好好的，是这条 SQL 执行失败）。
                        # `detail` 为空时不能退回 str(exc)——那是「无法从标准输入
                        # 读取口令」的固定话术，拼上去就成了「口令已验证……
                        # 无法读取口令」的自相矛盾（现场报告里真出现过）。
                        detail = getattr(exc, "detail", "")
                        reason = detail or "控制台返回内容异常"
                        raise ConsoleError(
                            f"口令已通过标准输入验证，本语句执行失败：{reason}") from exc
                    # 只在还没定论时改：别的线程可能已经验证 stdin 可用，
                    # 这里覆盖成 False 会让后续语句把口令退回到命令行
                    if self._stdin_pw is None:
                        self._stdin_pw = False
                    detail = getattr(exc, "detail", "")
                    if isinstance(exc, StdinPasswordError):
                        self.stdin_fallback_reason = (
                            "未从标准输入读取口令（把口令当 SQL 执行了）"
                            + (f"，触发输出：{detail}" if detail else ""))
                    else:
                        self.stdin_fallback_reason = f"用标准输入传口令时出错：{exc}"
                    continue
                # 既不是口令问题、也不是参数格式问题（SQL 报错、连不上库等）：
                # 换一套参数不会有用，别再多登录一次。
                if not _param_rejected(detail):
                    raise
                # 老版本控制台不认识 --hidden-args，去掉再试一次
                if style == "new" and self._hidden is None:
                    self._hidden = False
                    continue
                if self._style is None and style == "new":
                    self._style = "old"
                    style = "old"
                    continue
                raise
            if not with_password and self._stdin_pw is None:
                self._stdin_pw = True
            if style == "new" and self._hidden is None:
                self._hidden = True
            return text

    def _run_once(self, sql: str, style: str, timeout: Optional[int] = None,
                  with_password: bool = True) -> str:
        command = self.command_for(style, with_password)
        payload = self.build_payload(sql)
        if not with_password:
            # 省略 -p 时控制台会提示 "Please input password:" 并从 stdin 读口令，
            # 所以口令必须在 SQL 之前送进去
            payload = self.password + "\n" + payload
        started = time.monotonic()
        limit = timeout or self.timeout

        # 多行语句直接用 PTY：管道下发几乎必然把行边界切坏（现场每一条多行 SQL
        # 都会先在数据库错误日志里留下 E19132 / `字段变量或函数"C"不存在`，
        # 然后 PTY 重试才成功）。先失败一次不但慢，还会把客户数据库的错误日志
        # 刷满——运维看到会以为巡检失败。单行语句仍走管道，快且不会出问题。
        if ("\n" in sql.strip() and os.name == "posix"
                and not getattr(self, "_no_pty", False)):
            try:
                code_pty, text_pty = self._run_pty(command, payload, limit)
            except OSError:
                self._no_pty = True
            except subprocess.TimeoutExpired:
                pass
            else:
                if not with_password:
                    # 认证失败优先：口令错了换 -p 也不会成功，只会多记一条非法登录
                    if _auth_failed(text_pty) or _connect_failed(text_pty):
                        raise AuthError(_first_hint_line(_diagnostic(text_pty, self.password), sql))
                    if _stdin_password_broken(text_pty, sql, self.password):
                        raise StdinPasswordError(_first_hint_line(_diagnostic(text_pty, self.password), sql))
                    text_pty = self._strip_password_prompt(text_pty)
                return _check_result(code_pty, text_pty, self.password)

        try:
            proc = subprocess.run(
                command,
                input=payload.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.path.parent),
                timeout=limit,
            )
        except FileNotFoundError as exc:
            raise ConsoleError(f"无法执行 xgconsole：{exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ConsoleError(f"查询超时（{timeout or self.timeout}s）：{sql[:60]}") from exc
        except OSError as exc:
            # 架构不匹配、无执行权限、被杀软拦截等都会落到这里
            raise ConsoleError(f"无法执行 xgconsole：{exc}") from exc

        stdout = self._decode(proc.stdout)
        stderr = self._decode(proc.stderr)
        text = stdout if stdout.strip() else stderr

        # 客户端可能把输入原样回显；即使调试模式也不打印载荷或输出正文。
        if os.environ.get("XGI_DEBUG"):
            sys.stderr.write(f"[DEBUG] style={style} rc={proc.returncode} "
                             f"stdout_bytes={len(proc.stdout)} stderr_bytes={len(proc.stderr)}\n")

        # 管道下发时，控制台可能把语句解析坏（现场：`count(*)` 被吃成 `c`、
        # 多行语句报 `[E19132] 语法错误`，同一条 SQL 手工在终端里执行却正常）。
        # 这类输出换伪终端重试一次——PTY 让它走和手工一致的读取路径。
        # 只有「看起来是坏的」才重试，正常结果完全不受影响。
        if (_looks_broken(text) and os.name == "posix"
                and not getattr(self, "_no_pty", False)):
            try:
                code_pty, text_pty = self._run_pty(command, payload, limit)
            except OSError:
                # PTY 本身不可用（无 /dev/ptmx、fd 耗尽等），后续不再尝试
                self._no_pty = True
            except subprocess.TimeoutExpired:
                # 只是这条语句慢，不能因此把后续所有语句的 PTY 重试都关掉——
                # 现场就是这样：前面一条超时，后面 3.8/2.3 全部退回被切坏的管道输出
                pass
            else:
                if not _looks_broken(text_pty):
                    text = text_pty
                    proc = subprocess.CompletedProcess(
                        proc.args, code_pty, b"", b"")
        if not with_password:
            # 口令错和「控制台不读 stdin」都会让语句失败，先分清：
            # 前者换 -p 只会多记一条非法登录，还可能把账号锁了。
            if _auth_failed(text) or _connect_failed(text):
                raise AuthError(_first_hint_line(_diagnostic(text, self.password), sql))
            if _stdin_password_broken(text, sql, self.password):
                # 退出码是 0，但结果是错的——必须判失败并退回 -p。
                # 把命中的那行带出去，便于核对判定依据。
                raise StdinPasswordError(_first_hint_line(_diagnostic(text, self.password), sql))
            text = self._strip_password_prompt(text)
        return _check_result(proc.returncode, text, self.password)

    def _run_pty(self, command: List[str], payload: str,
                 timeout: int) -> Tuple[int, str]:
        """在伪终端里逐行喂语句，模拟手工输入。

        现场：控制台用管道接收时会把语句读坏——`count(1)` 变成 `c`、
        `sys_subpartis` 变成 `subpartpartis`、`g.head_no` 变成 `g.heo`，
        都是字符重叠。一次性灌入整段更糟（块边界切在词中间）。

        这里改成：分配 PTY → 逐行写入 → 每行后等输出静默 → 再写下一行，
        与人在终端里敲一行、等结果、再敲下一行完全一致。
        """
        import pty
        import select

        with _PTY_LOCK:
            return self._run_pty_locked(command, payload, timeout)

    def _run_pty_locked(self, command: List[str], payload: str,
                        timeout: int) -> Tuple[int, str]:
        import pty
        import select

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                command, stdin=slave, stdout=slave, stderr=slave,
                cwd=str(self.path.parent), close_fds=True,
            )
        finally:
            os.close(slave)

        chunks: List[bytes] = []
        # 只保留最近 4KB：完成标记可能被拆成两块到达（`Use ti` + `me:`），
        # 需要跨块匹配；但没必要为它保留整份输出（大结果有几十 KB）。
        tail = bytearray()
        state = {"prompts": 0, "done": False}

        def _feed(data: bytes) -> None:
            chunks.append(data)
            tail.extend(data)
            if len(tail) > 4096:
                del tail[:-4096]
            state["prompts"] += data.count(_PROMPT)

        def pump(idle: float = 0.12, done_marks: Optional[tuple] = None,
                 prompt_before: Optional[int] = None) -> bool:
            """读到静默 idle 秒为止；返回 False 表示进程已结束。

            done_marks 命中、或 `SQL>` 出现次数超过 prompt_before 时立刻返回，
            并把 state["done"] 置位——两者都表示「结果已经完整，不必再等」。
            提示符用计数而不是「出现过」判断：语句回显里本来就带一个 `SQL>`。
            """
            last = time.monotonic()
            while True:
                ready, _, _ = select.select([master], [], [], 0.05)
                if ready:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        return False
                    if not data:
                        return False
                    _feed(data)
                    last = time.monotonic()
                    if done_marks and any(mark in tail for mark in done_marks):
                        state["done"] = True
                        return True
                    if (prompt_before is not None
                            and state["prompts"] > prompt_before):
                        state["done"] = True
                        return True
                    continue
                if proc.poll() is not None:
                    # 进程已退出，把残留读干净
                    while True:
                        try:
                            data = os.read(master, 65536)
                        except OSError:
                            break
                        if not data:
                            break
                        _feed(data)
                    return False
                if time.monotonic() - last > idle:
                    return True

        deadline = time.monotonic() + timeout
        pump()                                  # 等登录横幅
        lines = [line for line in payload.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if time.monotonic() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(command, timeout)
            before = state["prompts"]      # 本行写入前的提示符计数
            os.write(master, (line + "\n").encode("utf-8"))
            if index < len(lines) - 1:
                # 续行只需等回显到齐。每行都以 \n 结尾、PTY 按行缓冲，提前发下一行
                # 不会把语句切坏（切坏是管道一次灌整段才有的问题）。原来等满 120ms，
                # 现场 195 行累计就是 23 秒纯等待。
                if not pump(idle=0.05):
                    break
                continue

            # 最后一行：控制台开始执行语句，期间没有任何输出。若只等几十毫秒就发
            # EOF，`\x04` 会在执行期间被丢弃，控制台执行完继续等输入、永不退出，
            # 只能耗满整个超时（现场 180 秒就是这么来的，而 SQL 本身只要 1.6 秒）。
            # 所以这里等到「完成信号」再收尾，等待期间绝不发 EOF。
            #
            # 第一次就带上 prompt_before：零行结果的快语句不会有 `(0 rows)` 之外的
            # 任何标记，执行完的提示符若在这里被读走，后面的循环就再也等不到它，
            # 只能白耗到超时。续行回显不带 `SQL>`（只有首行带），所以不会误判。
            pump(idle=0.05, done_marks=_DONE_MARKS, prompt_before=before)
            while not state["done"]:
                # 提示符按「本轮新增」判断：语句回显本来就带一个 `SQL>`，
                # 拿全局计数比会把它当成执行完。
                before = state["prompts"]
                alive = pump(idle=0.8, done_marks=_DONE_MARKS,
                             prompt_before=before)
                if not alive or time.monotonic() > deadline:
                    break
            if state["done"]:
                proc.terminate()            # 结果已拿到，不再等它自己退出
                try:
                    proc.wait(timeout=0.6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
                pump(idle=0.1)
                os.close(master)
                text = self._decode(b"".join(chunks))
                return 0, text.replace("\r\n", "\n").replace("\r", "\n")
            if proc.poll() is None:        # 始终没等到信号，仍按原路收尾
                try:
                    os.write(master, b"\x04")
                except OSError:
                    pass
                pump()

        # 等待进程退出要用「剩余预算」，不能固定 5 秒：慢 SQL 执行十几秒很常见，
        # 固定 5 秒会把它 kill 掉，returncode 变成 None，报告里就成了
        # 「xgconsole 返回码 None」——看起来像执行失败，其实只是等得不够久。
        remaining = max(1.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)      # 回收，避免 returncode 停在 None
        os.close(master)
        text = self._decode(b"".join(chunks))
        return proc.returncode, text.replace("\r\n", "\n").replace("\r", "\n")

    def _strip_password_prompt(self, text: str) -> str:
        """去掉口令提示行，以及可能被回显的口令本身。

        回显那条必须去掉——否则口令会跟着查询结果一起进报告。
        """
        kept: List[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("please input password"):
                continue
            if self.password and stripped == self.password:
                continue
            kept.append(line)
        return "\n".join(kept)

    @staticmethod
    def _decode(data: bytes) -> str:
        for encoding in ("utf-8", "gbk"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")

    def preflight(self) -> str:
        return self.run("select 1")
