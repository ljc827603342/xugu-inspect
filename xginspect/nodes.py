"""集群节点访问：本机判定、免密登录探测、远程列文件。

核心转储与备份检查需要覆盖集群每个节点。能在本机直接读就走本地文件系统，
跨节点则依赖运维预先配置好的 SSH 免密登录；没有免密就只提示、不硬失败。
"""
from __future__ import annotations

import re
import shlex
import socket
import subprocess
from typing import Dict, List, Optional, Set, Tuple

from .layout import parse_all_ps, parse_ps

SSH_OPTIONS = (
    "-o", "BatchMode=yes",          # 不交互，避免卡在密码提示
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ConnectTimeout=5",
    "-o", "LogLevel=ERROR",
)

# 各集群的 SSH 端口不一定相同：先看显式配置与 ~/.ssh/config，再按常见端口试
COMMON_SSH_PORTS = ("22", "2222", "22222")
_PORT_CACHE: Dict[str, Optional[str]] = {}      # host -> 可用端口
_PORT_OVERRIDE: Dict[str, str] = {}             # host -> 显式指定端口
_SSH_USER: str = ""                             # 显式指定的 SSH 登录用户
# 节点的备用地址（多网卡时同一台机器有多个 IP），主地址连不上时依次尝试
_ALIASES: Dict[str, List[str]] = {}
# 每个节点最终连通的地址（可能落在备用地址上）
_ADDR_CACHE: Dict[str, str] = {}


def set_host_aliases(mapping: Optional[Dict[str, List[str]]] = None) -> None:
    """登记节点的备用地址。主地址不可达时自动改用备用地址。"""
    _ALIASES.clear()
    if mapping:
        _ALIASES.update({_bare(k): list(v) for k, v in mapping.items() if v})
    _PORT_CACHE.clear()
    _ADDR_CACHE.clear()


def _address(host: str) -> str:
    """实际用于 ssh 的地址：多网卡节点可能最终落在备用地址上。"""
    host = _bare(host)
    return _ADDR_CACHE.get(host, host)


def set_ssh_user(user: str) -> None:
    """指定 SSH 登录用户。

    run.sh 由哪个账号执行，ssh 默认就用哪个账号；若目标节点要求别的账号
    （如 ssh -p 19136 xxx@host），必须显式指定。
    """
    global _SSH_USER
    _SSH_USER = (user or "").strip()
    _PORT_CACHE.clear()


def _target(host: str) -> str:
    address = _address(host)
    return f"{_SSH_USER}@{address}" if _SSH_USER else address


def set_ssh_ports(global_port: str = "", per_node: Optional[Dict[str, str]] = None) -> None:
    """登记显式指定的 SSH 端口：全局一个，或按节点分别指定。"""
    _PORT_CACHE.clear()
    _PORT_OVERRIDE.clear()
    if per_node:
        _PORT_OVERRIDE.update({_bare(k): str(v) for k, v in per_node.items() if v})
    if global_port:
        _PORT_OVERRIDE["*"] = str(global_port)


def _ssh_args(host: str, port: Optional[str]) -> List[str]:
    args = ["ssh", *SSH_OPTIONS]
    if port:
        args += ["-p", str(port)]
    return args + ["--", _target(host)]


# 每个节点最近一次 SSH 探测的失败原因。只报「免密不可用」没法排查——
# 可能是密钥没配、主机密钥变了、端口不对或网络不通，得把 ssh 的原话带出来。
_SSH_ERRORS: Dict[str, str] = {}


def ssh_error(host: str) -> str:
    """该节点最近一次 SSH 失败的原因；没有记录时返回空串。"""
    host = _bare(host)
    if host in _SSH_ERRORS:
        return _SSH_ERRORS[host]
    for address in _ALIASES.get(host, []):
        if address in _SSH_ERRORS:
            return f"{address}：{_SSH_ERRORS[address]}"
    return ""


def ssh_failure_text(host: str) -> str:
    """报告里统一用这句，带上 ssh 的原话便于排查。"""
    reason = ssh_error(host)
    return f"SSH 免密不可用（{reason}）" if reason else "SSH 免密不可用"


def _probe(host: str, port: Optional[str], command: str = "true") -> bool:
    host = _bare(host)
    try:
        proc = subprocess.run(
            _ssh_args(host, port) + [command],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _SSH_ERRORS[host] = f"{type(exc).__name__}: {exc}"
        return False
    if proc.returncode == 0:
        _SSH_ERRORS.pop(host, None)
        return True
    detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
    _SSH_ERRORS[host] = (detail[-1][:160] if detail else f"ssh 返回码 {proc.returncode}")
    return False


def _config_port(host: str) -> Optional[str]:
    """问 ssh 自己：该主机最终会用哪个端口（会读取 ~/.ssh/config）。"""
    try:
        proc = subprocess.run(["ssh", "-G", host],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.lower().startswith("port "):
            value = line.split()[1]
            return value if value.isdigit() else None
    return None


def resolve_ssh_port(host: str) -> Optional[str]:
    """确定该节点可用的 SSH 端口，结果缓存。

    顺序：显式指定（--ssh-port / --node-ssh-ports）→ ~/.ssh/config → 常见端口探测。
    全部失败返回 None，表示该节点无法通过 SSH 访问。
    """
    host = _bare(host)
    if host in _PORT_CACHE:
        return _PORT_CACHE[host]

    found: Optional[str] = None
    for address in [host] + list(_ALIASES.get(host, [])):
        for port in _ports_for(address):
            if _probe(address, port):
                found = port
                _ADDR_CACHE[host] = address
                break
        if found:
            break
    _PORT_CACHE[host] = found
    return found


def _ports_for(host: str) -> List[str]:
    """该地址可尝试的 SSH 端口。

    显式指定时只认这一个：连不上就报不可用，不能偷偷退到 22 去连别的服务。
    """
    explicit = _PORT_OVERRIDE.get(host) or _PORT_OVERRIDE.get("*")
    if explicit:
        return [explicit]
    candidates: List[str] = []
    for value in (_config_port(host), *COMMON_SSH_PORTS):
        if value and value not in candidates:
            candidates.append(value)
    return candidates


_LOCAL_CACHE: Optional[Set[str]] = None


def local_addresses() -> Set[str]:
    """本机地址集合（进程内缓存，避免反复执行 hostname -I）。"""
    global _LOCAL_CACHE
    if _LOCAL_CACHE is None:
        _LOCAL_CACHE = _collect_local()
    return set(_LOCAL_CACHE)


def _collect_local() -> Set[str]:
    """收集本机所有地址。

    getaddrinfo(hostname) 在多网卡/容器环境下经常只返回 127.0.0.1，
    导致本机被当成远程节点去连 ssh。这里额外用 `hostname -I` 补齐网卡地址。
    """
    addresses = {"127.0.0.1", "localhost", "::1"}
    try:
        hostname = socket.gethostname().lower()
        addresses.add(hostname)
        for info in socket.getaddrinfo(hostname, None):
            addresses.add(str(info[4][0]).lower())
    except OSError:
        pass

    try:
        proc = subprocess.run(["hostname", "-I"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=3, check=False)
        for token in proc.stdout.decode("utf-8", errors="replace").split():
            addresses.add(token.lower())
    except (OSError, subprocess.SubprocessError):
        pass
    return addresses


def _sh_quote(text: str) -> str:
    """把一段文本安全地放进远端 shell 的单引号里。

    口令、用户名、目录都可能含单引号或分号。直接拼进命令会被远端 shell 当成
    命令分隔符：口令 `x'; id; echo '` 会让目标节点真的执行 `id`。
    """
    return "'" + str(text).replace("'", "'\\''") + "'"


def _bare(host: str) -> str:
    """去掉 IPv4 地址后面的端口（14320 是数据库端口，不是 SSH 端口）。"""
    host = host.strip()
    if host.count(":") == 1:
        head, _, tail = host.partition(":")
        if tail.isdigit():
            return head
    return host


def is_local(host: str, addresses: Optional[Set[str]] = None) -> bool:
    if not host:
        return True
    host = _bare(host).lower()
    if host.startswith("127.") or host in ("localhost", "::1"):
        return True
    return host in (addresses or local_addresses())


def ssh_ready(host: str) -> bool:
    """探测是否已配置免密登录（端口由 resolve_ssh_port 决定）。

    不要加 timeout 参数：探测超时由 resolve_ssh_port 内部决定，
    这里再收一个却不用，调用方传了会以为生效（`--timeout` 就踩过这个坑）。
    """
    return resolve_ssh_port(host) is not None


def _ssh_text(host: str, command: str, timeout: int = 15,
              stdin_text: Optional[str] = None) -> Optional[str]:
    """在目标节点执行命令并取回输出。

    stdin_text 不为空时，命令内容通过标准输入下发——这样脚本（可能含口令）
    就不会出现在本机 ssh 的 argv 里。默认 None，行为与以前完全一致。
    """
    port = resolve_ssh_port(host)
    if port is None:
        return None
    try:
        proc = subprocess.run(
            _ssh_args(_bare(host), port) + [command],
            input=(stdin_text.encode("utf-8") if stdin_text is not None else None),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def remote_candidates(host: str, timeout: int = 15) -> List[str]:
    """列出远程节点上所有虚谷实例的安装目录。"""
    text = _ssh_text(_bare(host), "ps -ef | grep -i xugu | grep -v grep", timeout)
    return parse_all_ps(text or "")


def _pid_by_port(host: str, port: str, timeout: int = 15) -> Optional[str]:
    """按监听端口找进程号；ss 不可用时退回 netstat。"""
    command = (f"(ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) "
               f"| grep ':{port} ' | head -3")
    text = _ssh_text(host, command, timeout) or ""
    match = re.search(r"pid=(\d+)", text)
    return match.group(1) if match else None


def remote_install_dir(host: str, port: Optional[str] = None,
                       timeout: int = 15) -> Optional[str]:
    """推断远程节点上「本集群实例」的安装目录。

    节点上可能同时跑着多个实例，ps 取第一条会选错，所以：
    1) 先按数据库端口找到监听进程，再读它的命令行；
    2) 端口法不可用时，只有唯一候选才采用，多候选交由上层提示人工指定。
    """
    host = _bare(host)
    if port:
        pid = _pid_by_port(host, port, timeout)
        if pid:
            text = _ssh_text(host, f"ps -p {pid} -o args=", timeout)
            root = parse_ps(text or "")
            if root:
                return root

    roots = remote_candidates(host, timeout)
    return roots[0] if len(roots) == 1 else None


# 扫出安装目录自带与 PATH 里所有以 xgconsole 开头的可执行文件。
# 现场常见把客户端装成 xgconsole_linux_x86_64_20260521 这类带版本号的名字，
# 只认 `xgconsole` 会漏掉，于是远程执行一直报「已尝试新老两种参数」。
_PROBE_CLIENTS = (
    "for f in {patterns} $(for d in $(printf '%s' \"$PATH\" | tr ':' ' '); "
    "do printf '%s\\n' \"$d\"/xgconsole*; done); do "
    "[ -f \"$f\" ] && [ -x \"$f\" ] && printf '%s\\n' \"$f\"; done 2>/dev/null; true"
)

_CLIENT_CACHE: Dict[Tuple[str, str], str] = {}     # (host, 安装根) -> 已验证可用
# 开了 --remote-stdin 但目标节点不接受 sh -s、退回参数形式的节点
_STDIN_FALLBACK: Set[str] = set()


def stdin_fallbacks() -> Set[str]:
    """返回退回「命令作为 ssh 参数」形式的节点集合。"""
    return set(_STDIN_FALLBACK)


def remote_clients(host: str, install_root: str = "",
                   timeout: int = 10) -> List[str]:
    """按优先级列出目标节点上可用的 xgconsole 客户端。

    顺序：PATH 里的标准名 → 安装目录自带 → PATH 里其它以 xgconsole 开头的命令。
    返回空列表表示确实没找到。
    """
    host = _bare(host)
    found: List[str] = []

    def add(path: str) -> None:
        path = path.strip()
        if (path.startswith("/") and path.rsplit("/", 1)[-1].startswith("xgconsole")
                and path not in found):
            found.append(path)

    text = _ssh_text(host, "command -v xgconsole 2>/dev/null; true", timeout)
    if text:
        for line in text.splitlines():
            add(line)

    patterns: List[str] = []
    if install_root:
        patterns = [
            f"{shlex.quote(install_root)}/Client/xgconsole/xgconsole*",
            f"{shlex.quote(install_root)}/Server/BIN/xgconsole*",
            f"{shlex.quote(install_root)}/BIN/xgconsole*",
        ]
    command = _PROBE_CLIENTS.format(
        patterns=" ".join(patterns) or "/nonexistent-dir/xgconsole*")
    text = _ssh_text(host, command, timeout)
    if text:
        for line in text.splitlines():
            add(line)
    return found


# 客户端「存在且可执行」不代表能跑：常见的是 /usr/bin/xgconsole 只是个外壳脚本，
# 里面指向的二进制被删了或架构不匹配，报错形如
#   /usr/bin/xgconsole: 行1: /usr/local/x/xgconsole_linux_aarch64_2.1.2: 没有那个文件或目录
# 这种输出必须判为失败，否则会被当成查询结果写进报告，也不会去试下一个客户端。
_SHELL_ERROR = re.compile(r":\s*(?:line|行)\s*\d+\s*:", re.IGNORECASE)

_FAIL_HINTS = (
    # 连接与认证
    "connection failed", "connection information error", "invalid user",
    "invalid password", "cannot connect", "connect refused", "login failed",
    "连接失败", "无法连接", "连接中断", "用户名或密码", "认证失败", "密码错误",
    # 客户端跑不起来（中文 locale 下 shell 报错是中文，必须一并识别）
    "command not found", "no such file", "permission denied", "cannot execute",
    "not executable", "exec format error",
    "没有那个文件或目录", "未找到命令", "命令未找到", "无法执行", "权限不够", "没有权限",
    # SQL 层
    "语法错误",
)


def _looks_ok(text: str) -> bool:
    """只有真的拿到结果才算成功——失败必须被认出来，才能换下一个客户端继续试。"""
    if not text.strip():
        return False
    lowered = text.lower()
    if any(hint in lowered for hint in _FAIL_HINTS):
        return False
    # 兜底：文案没命中关键字、但形如「<程序>: 行N: ...」的 shell 报错同样不算成功
    return _SHELL_ERROR.search(text) is None


def remote_query(host: str, install_root: str, port: str, user: str,
                 password: str, sql: str, timeout: int = 30,
                 use_stdin: bool = False,
                 use_stdin_password: bool = False) -> Tuple[bool, str]:
    """在远程节点上执行一条 SQL，返回 (是否成功, 输出或失败原因)。

    某些命令（如 show dir）反映的是**所在节点**的文件系统，主节点执行只能看到
    自己，所以要逐节点登录执行。

    use_stdin：把整段脚本从标准输入下发（`ssh host sh -s`），
    口令因此不会出现在本机 ssh 的命令行里。默认关闭。
    use_stdin_password：口令也改成从标准输入喂给 xgconsole（不带 `-p`），
    这样连远端的 execve 参数里都没有口令。默认关闭，且需要控制台支持。
    """
    host = _bare(host)
    cached = _CLIENT_CACHE.get((host, install_root))
    clients = [cached] if cached else remote_clients(host, install_root, timeout)
    if not clients:
        return False, ("目标节点未找到 xgconsole（PATH 与安装目录均无），"
                       "请确认客户端已安装或已加入 PATH")

    quoted = _sh_quote(sql)
    base = (f"-s nssl -P {_sh_quote(port)} -h 127.0.0.1 -d SYSTEM "
            f"-u {_sh_quote(user)}")
    sql_only = f"printf '%s\\n' {quoted}"
    if use_stdin_password:
        with_pw = f"printf '%s\\n' {_sh_quote(password)} {quoted}"
        # 每套参数配对应的 stdin 内容，不能共用：
        # - 新式写法从 stdin 读口令，所以 stdin 要「口令 + SQL」两行
        # - 老式位置参数把口令写在命令行，stdin 只能有 SQL
        #   之前这里错用了「口令 + SQL」，控制台把口令当 SQL 执行，
        #   真正的 SQL 被顶成第二条语句，于是 3 套参数全部「不通过」，
        #   现场 192.0.2.2 的 show dir 就是这么失败的。
        variants = (
            (with_pw, f"{base} --hidden-args"),
            (with_pw, base),
            (sql_only,
             f"nssl 127.0.0.1 {_sh_quote(port)} SYSTEM {_sh_quote(user)} "
             f"{_sh_quote(password)}"),
        )
    else:
        # 新老版本参数不同，依次尝试；新版先带 --hidden-args（让远端控制台
        # 抹掉自己 ps -ef 里的参数），不支持时退回不带该选项的写法
        variants = (
            (sql_only, f"{base} -p {_sh_quote(password)} --hidden-args"),
            (sql_only, f"{base} -p {_sh_quote(password)}"),
            (sql_only,
             f"nssl 127.0.0.1 {_sh_quote(port)} SYSTEM {_sh_quote(user)} "
             f"{_sh_quote(password)}"),
        )

    tried: List[str] = []
    last = ""
    for client in clients:
        tried.append(client.rsplit("/", 1)[-1])
        for feeder, args in variants:
            script = f"{feeder} | {shlex.quote(client)} {args} 2>&1; true"
            if use_stdin:
                # 脚本走标准输入，ssh 的 argv 里只有 `sh -s`
                text = _ssh_text(host, "sh -s", timeout, stdin_text=script)
                if text is None:
                    # 目标节点不接受 sh -s（受限 shell 等）时退回参数形式
                    _STDIN_FALLBACK.add(host)
                    text = _ssh_text(host, script, timeout)
            else:
                text = _ssh_text(host, script, timeout)
            if text is None:
                continue
            if _looks_ok(text):
                _CLIENT_CACHE[(host, install_root)] = client   # 记住，后续语句不再试探
                return True, text
            if text.strip():
                safe_text = text.replace(password, "***") if password else text
                last = " ".join(safe_text.split())[:120]
            # 客户端本身跑不起来（外壳脚本指向不存在的二进制等），换参数没用
            if _SHELL_ERROR.search(text):
                break
    hint = f"；最后返回：{last}" if last else ""
    return False, (f"远程执行失败（已尝试 {len(clients)} 个客户端：{'、'.join(tried)}；"
                   f"{len(variants)} 套参数均不通过{hint}），请确认账号与端口")




def remote_line_counts(host: str, directory: str, pattern: str = "*",
                       timeout: int = 15) -> Dict[str, str]:
    """一次 ssh 取回目录下各文件的行数，返回 {文件名: 行数}。"""
    host = _bare(host)
    text = _ssh_text(host, f"wc -l {_sh_quote(directory)}/{pattern} 2>/dev/null", timeout) or ""
    counts: Dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            counts[parts[-1].split("/")[-1]] = parts[0]
    return counts


def remote_files(host: str, directory: str, pattern: str = "*",
                 timeout: int = 15) -> Optional[List[List[str]]]:
    """列出远程目录下的普通文件，返回 [文件名, 字节数, 修改时间]。

    用 find -printf 而不是 ls -l：后者会把子目录也列进来，文件名带空格时
    还会把字段切错。这里只取 -type f，并用制表符分隔，解析稳定。
    """
    host = _bare(host)
    command = (f"find {_sh_quote(directory)} -maxdepth 1 -type f -name {_sh_quote(pattern)} "
               f"! -name '.*' "
               f"-printf '%f\\t%s\\t%TY-%Tm-%Td %TH:%TM\\n' 2>/dev/null | sort")
    text = _ssh_text(host, command, timeout)
    if text is None:
        return None

    rows: List[List[str]] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, size, stamp = parts
        rows.append([name, size, stamp])
    if rows:
        return rows

    # 有些系统的 find 不支持 -printf（如 busybox），会静默返回空。
    # 这时退回 ls：能拿到文件名与大小，时间精度略低但不至于漏报。
    return _remote_files_via_ls(host, directory, pattern, timeout)


def remote_count(host: str, directory: str, pattern: str = "*",
                 timeout: int = 15) -> Optional[int]:
    """只数匹配文件个数，不取大小与时间。

    `find -printf` 是 GNU 扩展，BusyBox / 精简系统上不支持，会让 remote_files()
    整个失败。这里只用最基础的 `find | wc -l`，用来区分「真的没有文件」和
    「命令不支持」——现场就因为前者被误报成「无法访问」。
    """
    command = (f"find {_sh_quote(directory)} -maxdepth 1 -type f -name {_sh_quote(pattern)} "
               f"! -name '.*' 2>/dev/null | wc -l")
    text = _ssh_text(_bare(host), command, timeout)
    if text is None:
        return None
    digits = text.strip().split()
    return int(digits[0]) if digits and digits[0].isdigit() else None


def remote_dir_exists(host: str, path: str, timeout: int = 10) -> bool:
    text = _ssh_text(host, f"test -d {_sh_quote(path)} && echo yes", timeout)
    return bool(text and "yes" in text)


_SERVER_DIR_CACHE: Dict[Tuple[str, str], Optional[str]] = {}


def remote_server_dir(host: str, install_root: str) -> Optional[str]:
    """定位实际的 Server 目录。

    进程命令行可能是 .../XuguDB/Server/BIN/xugu（有 Server 层），
    也可能是 .../XuguDB/BIN/xugu（安装根本身就是 Server），不能写死。
    结果缓存，避免同一节点反复探测。
    """
    key = (_bare(host), install_root)
    if key in _SERVER_DIR_CACHE:
        return _SERVER_DIR_CACHE[key]

    found = None
    for candidate in (f"{install_root}/Server", install_root):
        if remote_dir_exists(host, candidate):
            found = candidate
            break
    _SERVER_DIR_CACHE[key] = found
    return found


def _remote_dir_exists(host: str, directory: str, timeout: int = 15) -> bool:
    """远端目录是否存在（且可 stat）。

    `test -d` 对「不存在」和「无权限」都返回非零，这里按「不存在」处理：
    两种情况下都拿不到文件列表，对备份检查的语义都是「没有文件」。
    """
    text = _ssh_text(host, f"test -d {_sh_quote(directory)} && echo yes", timeout)
    return "yes" in (text or "")


def _remote_files_via_ls(host: str, directory: str, pattern: str,
                         timeout: int = 15) -> Optional[List[List[str]]]:
    text = _ssh_text(host, f"ls -ld --time-style=+%Y-%m-%d_%H:%M "
                           f"{_sh_quote(directory)}/{pattern} 2>/dev/null", timeout)
    if text is None:
        # 目录不存在或为空时 ls 也会失败（通配符展不开），退出码 2。
        # 这两种情况都是「没有文件」，不是读取故障——现场 3.17 就因此把
        # 两个节点误判成「无法核验的文件元数据」，实际只是没有 XHOME/BACKUP。
        if not _remote_dir_exists(host, directory, timeout):
            return []
        return None
    rows: List[List[str]] = []
    for line in text.splitlines():
        if not line.startswith("-"):
            continue          # 只接受普通文件，不跟随链接或展开子目录
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        size, stamp = parts[4], parts[5].replace("_", " ")
        name = parts[-1].split("/")[-1]
        if name.startswith("."):
            continue
        rows.append([name, size, stamp])
    return rows
