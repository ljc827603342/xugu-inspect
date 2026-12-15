"""打包发布物：tar.gz（推荐，保留可执行位）+ zip（备用）。

用法：python tools/package.py
"""
from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DIST = BASE.parent / "dist"
NAME = "xugu-inspect"
VERSION = "2.18.8"

INCLUDE = [
    "run.sh",
    "xugudb_inspect.py",
    "README.md",
    "SQL清单.md",
    "CHANGELOG.md",
    "config.json",
    "xginspect/__init__.py",
    "xginspect/cli.py",
    "xginspect/xgcli.py",
    "xginspect/parser.py",
    "xginspect/checks.py",
    "xginspect/errcodes.py",
    "xginspect/files.py",
    "xginspect/nodes.py",
    "xginspect/sqloverride.py",
    "xginspect/host.py",
    "xginspect/layout.py",
    "xginspect/runner.py",
    "xginspect/progress.py",
    "xginspect/report.py",
    "xginspect/xmlbuild.py",
    "xginspect/docxgen.py",
    "xginspect/htmlgen.py",
    "xginspect/logger.py",
    "assets/report_skeleton.docx",
    "vendor/xgconsole/x86_64/xgconsole",
    "vendor/xgconsole/x86_64/config.ini",
    "vendor/xgconsole/aarch64/xgconsole",
    "vendor/xgconsole/aarch64/config.ini",
]

EXECUTABLES = {
    "run.sh",
    "vendor/xgconsole/x86_64/xgconsole",
    "vendor/xgconsole/aarch64/xgconsole",
}


def mode_of(rel: str) -> int:
    return 0o755 if rel in EXECUTABLES else 0o644


def build_tar(files, target: Path) -> None:
    with tarfile.open(target, "w:gz") as tar:
        for rel in files:
            path = BASE / rel
            info = tar.gettarinfo(str(path), arcname=f"{NAME}/{rel}")
            info.mode = mode_of(rel)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with path.open("rb") as handle:
                tar.addfile(info, handle)


def build_zip(files, target: Path) -> None:
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in files:
            path = BASE / rel
            info = zipfile.ZipInfo.from_file(str(path), arcname=f"{NAME}/{rel}")
            # 必须声明为 Unix 归档：ZipInfo.from_file 在 Windows 上会把
            # create_system 置 0（FAT），Linux 的 unzip 遇到非 Unix 宿主时
            # 不读 external_attr，改用 DOS 只读位 + umask 推导，
            # 于是 run.sh 解压出来是 644，用户 ./run.sh 直接 Permission denied。
            info.create_system = 3
            info.external_attr = (0o100000 | mode_of(rel)) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())


def main() -> int:
    missing = [rel for rel in INCLUDE if not (BASE / rel).exists()]
    if missing:
        print("缺少文件：\n  " + "\n  ".join(missing))
        return 1
    DIST.mkdir(parents=True, exist_ok=True)
    tar_path = DIST / f"{NAME}_{VERSION}.tar.gz"
    zip_path = DIST / f"{NAME}_{VERSION}.zip"
    build_tar(INCLUDE, tar_path)
    build_zip(INCLUDE, zip_path)
    print(f"tar.gz: {tar_path} ({tar_path.stat().st_size / 1024 / 1024:.2f} MB)")
    print(f"zip   : {zip_path} ({zip_path.stat().st_size / 1024 / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
