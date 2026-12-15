"""数据库安装路径与物理文件布局检查。

虚谷数据库的实际安装目录形如：

    /ssd02/ljc/XuguDB/
    ├── Client/xgconsole/          # 客户端
    └── Server/
        ├── BIN/
        ├── SETUP/                 # mount.ini、datafile.ini、xugu.ini
        ├── XGLOG/                 # ERROR.LOG / TRACE.LOG / EVENT.LOG / COMMAND.LOG
        └── XHOME/                 # CATA / DATA / REDO / TEMP / UNDO / XMODI

因此安装目录下不一定直接有 SETUP、XGLOG，需要先定位到 `Server` 子目录。
判断规则：

- 配置里出现的绝对路径都落在安装目录内 → 视为“未变更”，
  日志检查直接读取 `<Server>/XGLOG`；
- 出现安装目录之外的绝对路径 → 视为“已变更”，
  日志目录需要按配置或自动发现定位，并在报告里说明。

相对路径（如 `./DATA`）无法判断绝对位置，按“未变更”处理；
`datafile.ini` 不存在时回退读 `datafile.ini.bak`（现场常见）。
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

SERVER_DIR_NAME = "Server"
SETUP_FILES = ("mount.ini", "datafile.ini")
LOG_DIR_NAME = "XGLOG"

# /dev、/proc 这类设备/虚拟路径与数据文件布局无关，不计入变更
_IGNORED_PREFIXES = ("/dev/", "/proc/", "/sys/", "/run/")
# 只认绝对路径：前面不能是字母、数字、点、波浪号或斜杠，避免把 "./DATA" 当成 "/DATA"
_PATH_RE = re.compile(r"(?<![\w.~\\/])(?:[A-Za-z]:[\\/]|/)[^\s,;=\"'<>|]+")
_PS_HINTS = (
    re.compile(r"(/[^\s]*?)/(?:BIN|bin)/(?:xugu|xugudb|xgserver)", re.IGNORECASE),
    re.compile(r"(/[^\s]*?)/SETUP/xugu\.ini", re.IGNORECASE),
    re.compile(r"-c\s+(/[^\s]+)/SETUP/", re.IGNORECASE),
)


def _norm(path: str) -> str:
    """统一大小写与分隔符（统一成 /），便于跨平台比较。"""
    return os.path.normcase(str(path)).replace("\\", "/").rstrip("/")


@dataclass
class Layout:
    """安装目录与物理文件布局的检查结果。"""

    install_dir: Optional[Path] = None
    server_dir: Optional[Path] = None
    exists: bool = False
    config_files: List[str] = field(default_factory=list)
    backup_files: List[str] = field(default_factory=list)
    paths: List[str] = field(default_factory=list)
    changed: List[str] = field(default_factory=list)
    log_dir: Optional[Path] = None

    @property
    def has_config(self) -> bool:
        return bool(self.config_files)

    @property
    def is_changed(self) -> bool:
        return bool(self.changed)

    @property
    def uses_server_subdir(self) -> bool:
        return (self.install_dir is not None and self.server_dir is not None
                and self.server_dir != self.install_dir)

    def describe(self) -> str:
        if self.install_dir is None:
            return "未提供安装路径"
        if not self.exists:
            return f"目录不存在：{self.install_dir}"
        if not self.has_config:
            return "未找到 SETUP/mount.ini、SETUP/datafile.ini"
        if self.changed:
            return f"物理文件路径已变更（{len(self.changed)} 处不在安装目录内）"
        return "物理文件路径未变更"


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_entries(path: Path) -> List[Tuple[str, str]]:
    """按 key=value 读取 ini 内容；无等号的行整体作为值。"""
    entries: List[Tuple[str, str]] = []
    try:
        text = _decode(path.read_bytes())
    except OSError:
        return entries
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            entries.append((key.strip(), value.strip()))
        else:
            entries.append(("", line))
    return entries


def _extract_paths(value: str) -> List[str]:
    found = []
    for match in _PATH_RE.findall(value):
        path = match.rstrip("/\\")
        if not path or path.lower().startswith(_IGNORED_PREFIXES):
            continue
        found.append(path)
    return found


def _is_under(path: str, base: str) -> bool:
    target, root = _norm(path), _norm(base)
    return target == root or target.startswith(root + "/")


def resolve_server_dir(install: Path) -> Path:
    """安装目录可能带一层 Server（XuguDB/Server/BIN），统一收敛到服务端目录。"""
    candidate = install / SERVER_DIR_NAME
    return candidate if _is_dir(candidate) else install


def _find_config(setup: Path, name: str) -> Optional[Tuple[Path, bool]]:
    """返回 (配置文件, 是否为备份)。正式配置优先，没有则回退 .bak。"""
    active = setup / name
    if active.is_file():
        return active, False
    backup = setup / f"{name}.bak"
    if backup.is_file():
        return backup, True
    return None


def _is_dir(path: Path) -> bool:
    """安全判断目录是否存在。

    /home/<其他用户>/XuguDB 这类路径常常不可读，直接 is_dir() 会抛
    PermissionError 把整次巡检带崩；探测失败一律当作「不存在」。
    """
    try:
        return path.is_dir()
    except OSError:
        return False


def inspect(install_dir: Optional[str]) -> Layout:
    """读取安装目录下的 SETUP 配置，判断物理文件路径是否变更。

    只有正式配置（mount.ini / datafile.ini）参与“是否变更”的判定；
    .bak 备份里的路径只做展示，避免过期备份把结论带偏。
    """
    layout = Layout()
    if not install_dir:
        return layout

    path = Path(str(install_dir).strip().strip("\"'")).expanduser()
    layout.install_dir = path
    layout.exists = _is_dir(path)
    if not layout.exists:
        return layout

    layout.server_dir = resolve_server_dir(path)
    setup = layout.server_dir / "SETUP"
    for name in SETUP_FILES:
        found_config = _find_config(setup, name)
        if found_config is None:
            continue
        config, is_backup = found_config
        layout.config_files.append(config.name)
        if is_backup:
            layout.backup_files.append(config.name)
        for key, value in _read_entries(config):
            for found in _extract_paths(value):
                if found not in layout.paths:
                    layout.paths.append(found)
                if (not is_backup and not _is_under(found, str(path))
                        and found not in layout.changed):
                    layout.changed.append(found)
            # 正式配置里显式写了日志目录时，优先采信
            if is_backup or layout.log_dir is not None:
                continue
            if "XGLOG" in (key + value).upper():
                for found in _extract_paths(value):
                    candidate = Path(found)
                    if _is_dir(candidate):
                        layout.log_dir = candidate
                        break
    return layout


def parse_all_ps(text: str) -> List[str]:
    """从 ps 输出里提取所有虚谷实例的安装目录（去重、保序）。"""
    roots: List[str] = []
    for line in text.splitlines():
        lowered = line.lower()
        if "xugu" not in lowered or "grep" in lowered or "xugu-inspect" in lowered:
            continue
        for hint in _PS_HINTS:
            match = hint.search(line)
            if match:
                root = _install_root(match.group(1))
                if root not in roots:
                    roots.append(root)
                break
    return roots


def parse_ps(text: str) -> Optional[str]:
    """从 ps 输出里推断虚谷进程的安装目录（多实例时取第一个，慎用）。"""
    roots = parse_all_ps(text)
    return roots[0] if roots else None


def _install_root(path: str) -> str:
    """`XuguDB/Server/BIN/xugu...` 的安装目录是 Server 的上一级。"""
    trimmed = path.rstrip("/")
    if "/" in trimmed and trimmed.rsplit("/", 1)[-1].lower() == SERVER_DIR_NAME.lower():
        trimmed = trimmed.rsplit("/", 1)[0]
    return trimmed


def detect_install_dir() -> Optional[str]:
    """在数据库服务器上尝试自动识别安装目录；非 Linux 或失败时返回 None。"""
    try:
        proc = subprocess.run(
            ["ps", "-ef"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_ps(proc.stdout.decode("utf-8", errors="replace"))


def install_dir_from_pid(pid: str) -> Optional[str]:
    """按进程号查命令行，推出安装目录（ps -p <pid>）。"""
    pid = str(pid).strip()
    if not pid:
        return None
    for args in (["ps", "-p", pid, "-o", "args="], ["ps", "-p", pid, "-f"]):
        try:
            proc = subprocess.run(
                args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        text = proc.stdout.decode("utf-8", errors="replace")
        found = parse_ps(text)
        if found:
            return found
    return None


def _cmdline_of(pid: str) -> str:
    """读进程完整命令行；/proc 不可读（权限/非 Linux）时退回 ps。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
        if raw:
            return raw.replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-p", pid, "-o", "args="],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", errors="replace")


def _is_xugu_process(pid: str) -> bool:
    """命令行里是否含 xugu（不区分大小写），排除本工具自身。"""
    text = _cmdline_of(pid).lower()
    if "xugu-inspect" in text or "xugudb_inspect" in text:
        return False
    return "xugu" in text


def service_pids() -> List[str]:
    """用 pgrep 找数据库主进程（命令行以 -service / --service / -server 结尾）。

    `-f` 匹配的是**完整命令行且只锚定结尾**，所以生产机上
    `/usr/libexec/dconf-service`、`/usr/libexec/goa-identity-service` 这类系统服务
    同样会命中——现场表现为「只有一个虚谷进程，却提示输入进程号」。
    命中后再按命令行含 `xugu` 过滤一次，只留真正的数据库进程。
    """
    pattern = r"(--?service|--?server)$"
    try:
        proc = subprocess.run(
            ["pgrep", "-f", "--", pattern],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids = [line.strip() for line in proc.stdout.decode("utf-8", "replace").split()
            if line.strip().isdigit()]
    return [pid for pid in pids if _is_xugu_process(pid)]


def resolve_log_dir(explicit: Optional[str], layout: Layout) -> Tuple[Optional[Path], str]:
    """返回 (日志目录, 定位方式)。"""
    if explicit:
        directory = Path(explicit).expanduser()
        return (directory, "命令行指定") if _is_dir(directory) else (None, "命令行指定")

    if layout.log_dir is not None:
        return layout.log_dir, "配置文件指定"

    server = layout.server_dir or layout.install_dir
    if server is not None and layout.exists:
        # is_changed 说的是数据文件路径变了，与 XGLOG 无关；
        # 日志目录在安装目录下是常态，存在就直接用，别绕到别处去翻
        default = server / LOG_DIR_NAME
        if _is_dir(default):
            return default, "安装目录默认"

    # 物理路径变更或默认目录不存在：先到变更后的路径附近找，再退回自动发现
    if layout.is_changed:
        for changed in layout.changed:
            for candidate in (Path(changed) / LOG_DIR_NAME, Path(changed).parent / LOG_DIR_NAME):
                if _is_dir(candidate):
                    return candidate, "变更路径查找"

    for candidate in _autodetect_candidates():
        if _is_dir(candidate):
            return candidate, "自动发现"
    return None, ""


def _autodetect_candidates() -> List[Path]:
    candidates: List[Path] = []
    for name in ("XUGU_HOME", "XUGUHOME", "XUGUDB_HOME"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value) / LOG_DIR_NAME)
    candidates.extend([
        Path("/opt/XuguDB") / LOG_DIR_NAME,
        Path("/opt/xugu") / LOG_DIR_NAME,
        Path("/usr/local/XuguDB") / LOG_DIR_NAME,
        Path.cwd() / LOG_DIR_NAME,
    ])
    # 只扫当前用户家目录与 /opt 下的实例；遍历 /home/* 会翻到别人的目录，
    # 既慢又可能因为无权限而报错
    try:
        home = Path.home()
        if _is_dir(home):
            candidates.append(home / "XuguDB" / "Server" / LOG_DIR_NAME)
            candidates.append(home / "XuguDB" / LOG_DIR_NAME)
    except (OSError, RuntimeError):
        pass
    for base in (Path("/opt"),):
        if not _is_dir(base):
            continue
        try:
            for child in base.iterdir():
                candidates.append(child / "XuguDB" / "Server" / LOG_DIR_NAME)
                candidates.append(child / "XuguDB" / LOG_DIR_NAME)
        except OSError:
            continue
    return candidates
