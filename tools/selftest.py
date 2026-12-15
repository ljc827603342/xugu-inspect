"""发布前自测：单元测试 + 端到端生成 + 报告内容校验。

用法：
    python tools/selftest.py

任一项失败即以非 0 退出，避免把没验证过的包发出去。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(args):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def _offline_units() -> int:
    """跑真实采集、解析与渲染代码，但不启动真实 SSH/数据库客户端或连接外部地址。"""
    import os
    import socket
    import unittest
    from unittest import mock
    sys.path.insert(0, str(ROOT))
    spawn = subprocess.Popen

    def guarded(command, *args, **kwargs):
        exe = kwargs.get("executable") or (command[0] if isinstance(command, (list, tuple)) else command)
        name = Path(os.fsdecode(exe)).name.lower()
        if name in ("ssh", "ssh.exe", "plink", "plink.exe") or "xgconsole" in name or kwargs.get("shell"):
            raise OSError("离线自测禁止启动外部节点/数据库客户端")
        return spawn(command, *args, **kwargs)

    with mock.patch.object(subprocess, "Popen", guarded), \
         mock.patch.object(socket.socket, "connect", side_effect=OSError("离线自测")), \
         mock.patch.object(socket.socket, "connect_ex", return_value=101):
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1


def main() -> int:
    results = []

    # 0. 源码语法自检：有语法错误时，后面几项静态检查会抛异常而不是报错，
    #    这里先明确说出来，避免只看到一段 traceback
    sources = sorted((ROOT / "xginspect").glob("*.py")) + [ROOT / "xugudb_inspect.py"]
    bad: list = []
    for path in sources:
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except SyntaxError as exc:
            bad.append(f"{path.name}:{exc.lineno}")
    results.append(("源码语法", not bad,
                    "全部可编译" if not bad else "语法错误：" + "、".join(bad)))
    if bad:
        _report(results)
        return 1

    # 1. 单元测试
    proc = _run([sys.executable, str(Path(__file__).resolve()), "--offline-unit"])
    tail = (proc.stderr or proc.stdout).strip().splitlines()
    _ran = re.search(r"Ran (\d+) tests?", "\n".join(tail))
    test_count = int(_ran.group(1)) if _ran else 0
    results.append(("单元测试", proc.returncode == 0,
                    f"{test_count} 项，" + (tail[-1] if tail else "无输出")))
    if proc.returncode:
        print("\n".join(tail[-80:]))

    # 2. 端到端：用样例数据生成一份报告
    out_dir = Path(tempfile.mkdtemp(prefix="xg_selftest_"))
    proc = _run([sys.executable, "xugudb_inspect.py", "--demo", "--output", str(out_dir)])
    docx = sorted(out_dir.glob("*.docx"))
    ok = proc.returncode == 0 and bool(docx)
    results.append(("端到端生成", ok,
                    docx[0].name if docx else (proc.stderr or "").strip()[:120]))

    # 3. 报告内容校验：章节数、无异常项、目录存在
    if docx:
        text = proc.stdout
        total = re.search(r"合计 (\d+) 项：正常 (\d+)，建议 (\d+)，警告 (\d+)，异常 (\d+)", text)
        expect = sum(1 for line in text.splitlines() if line.startswith("·") or "]" in line[:6])
        with zipfile.ZipFile(docx[0]) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
            settings = zf.read("word/settings.xml").decode("utf-8")
        checks = {
            "21 个检查项": bool(total) and total.group(1) == "21",
            "无异常项": bool(total) and total.group(5) == "0",
            "含巡检结论": "巡检结论" in document,
            "含结论等级说明": ("结论等级说明" in document
                              and all(w in document for w in ("异常", "警告", "建议", "未执行"))),
            "含附录 SQL": "巡检语句清单" in document,
            "无域更新标记": "updateFields" not in settings,
        }
        failed = [name for name, passed in checks.items() if not passed]
        results.append(("报告内容", not failed,
                        "全部通过" if not failed else "未通过：" + "、".join(failed)))

    # 4. 包内文件与源码一致（只有打包后才适用，这里做存在性检查）
    results.append(("关键文件", all((ROOT / p).is_file() for p in (
        "xugudb_inspect.py", "run.sh", "SQL清单.md",
        "xginspect/cli.py", "xginspect/checks.py", "assets/report_skeleton.docx")),
        "齐全"))

    # 5. config.json 必须与代码里的 CONFIG_TEMPLATE 一致。
    # 包里分发的是这个实体文件，而首次运行生成用的是模板——两处脱节就会
    # 出现「改了默认值但用户拿到的还是旧值」（现场踩过：stdin_password）。
    try:
        sys.path.insert(0, str(ROOT))
        from xginspect.cli import CONFIG_TEMPLATE as _tpl
        _disk = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _diff = sorted(k for k in set(_tpl) | set(_disk)
                       if _tpl.get(k) != _disk.get(k))
        results.append(("config 模板", not _diff,
                        "一致" if not _diff else "与模板不一致：" + "、".join(_diff)))
    except Exception as exc:                      # noqa: BLE001 - 自测要如实报错
        results.append(("config 模板", False, f"检查失败：{exc}"))

    # 8. 渲染产物校验：直接看 docx 里的 XML，而不是看代码逻辑
    if docx:
        import re as _re
        with zipfile.ZipFile(docx[0]) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
        idxs = [m.start() for m in _re.finditer("分项检查结论", document)]
        section = document[idxs[-1]:idxs[-1] + 20000] if idxs else ""
        product = {
            "表格 ≥ 20 个": document.count("<w:tbl>") >= 20,
            "含状态色": any(c in document for c in ("2E7D32", "B8860B", "C00000")),
            "结论表着色": "<w:color" in section,
            "无未替换占位": "{{" not in document,
        }
        bad = [k for k, ok in product.items() if not ok]
        results.append(("渲染产物", not bad,
                        "全部通过" if not bad else "未通过：" + "、".join(bad)))

    # 5. README 的目录树必须覆盖所有源码模块
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    modules = sorted(p.name for p in (ROOT / "xginspect").glob("*.py"))
    absent = [name for name in modules if name not in readme]
    results.append(("README 目录树", not absent,
                    "模块齐全" if not absent else "未列出：" + "、".join(absent)))

    # 5b. README 声明的文件数、以及包内每个文件是否出现在**目录树代码块**里。
    #     原来的目录树只查 xginspect/*.py 有没有被提到，数量漂了发现不了：
    #     README 曾长期写「25 个文件」，实际 28 个，CHANGELOG.md 也没列进去。
    #     注意不能在整个 README 里找文件名——CHANGELOG 等词在正文里另有出现，
    #     那样即使从目录树里删掉也照样通过（实测过），等于空转。
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("_packager", ROOT / "tools" / "package.py")
    _packager = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_packager)

    _marker = "解压后的完整内容"
    _tree = ""
    if _marker in readme:
        _head = readme.split(_marker, 1)[1]
        if "```" in _head:
            _tree = _head.split("```", 2)[1] if _head.count("```") >= 2 else ""

    _declared = re.search(r"解压后的完整内容（(\d+) 个文件", readme)
    _want = int(_declared.group(1)) if _declared else -1
    _actual = len(_packager.INCLUDE)
    _unlisted = [rel for rel in _packager.INCLUDE if Path(rel).name not in _tree]
    _ok = (_want == _actual) and not _unlisted and bool(_tree)
    if _ok:
        _detail = f"{_actual} 个，一致"
    elif not _tree:
        _detail = "README 未找到目录树代码块"
    else:
        _detail = f"声明 {_want} 个 / 实际 {_actual} 个"
        if _unlisted:
            _detail += "；目录树未列出：" + "、".join(_unlisted)
    results.append(("README 文件数", _ok, _detail))

    # 5c. README 里写死的统计数字必须与代码一致。
    #     这类「文案里写死数字」已经错过三次：25 个文件、16 个参数、65 条 SQL，
    #     每次都是数据变了、文案没跟着变。
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from xginspect import checks as _c2, files as _f2, runner as _r2
    _db = sum(len([p for p in c.parts if p.sql.strip()]) for c in _c2.CHECKS)
    _logs = len(_f2.LOG_STEPS)
    _plan = len(_r2.select_plan())
    _claims = []
    _m = re.search(r"共 \*\*(\d+) 个检查项\*\*", readme)
    if _m:
        _claims.append(("检查项", int(_m.group(1)), _plan))
    _m = re.search(r"\*\*(\d+) 条 SQL\*\*（(\d+) 条常规查询 \+ (\d+) 条日志查询）", readme)
    if _m:
        _claims.append(("SQL 总数", int(_m.group(1)), _db + _logs))
        _claims.append(("数据库查询", int(_m.group(2)), _db))
        _claims.append(("日志查询", int(_m.group(3)), _logs))
    else:
        _claims.append(("README SQL 总数缺失", -1, _db + _logs))
    _m = re.search(r"单元测试与端到端测试（(\d+)\s*项", readme)
    if _m:
        _claims.append(("单元测试项数", int(_m.group(1)), test_count))
    elif "单元测试与端到端测试" in readme:
        _claims.append(("单元测试项数", -1, test_count))
    if not _claims:
        results.append(("README 数字", False, "未找到可比对的数字，检查文案格式"))
    else:
        _off = [f"{name}：文档 {doc} / 实际 {real}"
                for name, doc, real in _claims if doc != real]
        results.append(("README 数字", not _off,
                        "一致" if not _off else "；".join(_off)))

    # 5d. SQL清单.md 必须收录所有实际执行的 SQL。
    #     这份文件标称「逐条清单」，却漏过二级分区两条、max_task_mem，
    #     以及需求16 改过的 3.13 慢SQL 与 3.15 权限语句——全靠人工同步必然再漏。
    #     按「代码块」整条比对，不能用子串包含：show max_task_mem 是
    #     show max_task_mem_OLD 的子串，改坏了也照样「通过」（实测过）。
    _flat = lambda _t: re.sub(r"\s+", " ", _t.strip().lower()).rstrip(";").strip()
    _raw = (ROOT / "SQL清单.md").read_text(encoding="utf-8")
    _header = re.search(r"共 \*\*(\d+) 条常规查询\*\* \+ \*\*(\d+) 条日志查询\*\*[^\n]*合计 (\d+) 条", _raw)
    results.append(("清单页首计数", bool(_header) and tuple(map(int, _header.groups())) ==
                    (_db, _logs, _db + _logs), f"应为 {_db} + {_logs} = {_db + _logs}"))
    from xginspect.cli import VERSION
    _changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    results.append(("发布版本", VERSION == _packager.VERSION and
                    f"## {VERSION} (" in _changelog and f"xugu-inspect_{VERSION}.tar.gz" in readme,
                    VERSION))
    _blocks = {_flat(b) for b in re.findall(r"```sql\n(.*?)```", _raw, re.S)}
    _absent = [f"{c.section}/{p.label or '主查询'}"
               for c in _c2.CHECKS for p in c.parts
               if _flat(p.sql) not in _blocks]
    _absent += [f"{_f2.LOG_SECTION}/{label or '延续'}"
                for label, sql, _ in _f2.LOG_STEPS
                if _flat(sql) not in _blocks]
    results.append(("SQL 清单", not _absent,
                    "全覆盖" if not _absent else "未收录：" + "、".join(_absent[:6])))

    # 5e. 打包文件不能带 CRLF。run.sh 的 shebang 一旦变成 `bash\r`，
    #     Linux 上直接报 `/usr/bin/env: "bash\r": 权限不够`，工具完全起不来。
    #     这是真实发生过的回归：在 Windows 上用 write_text() 改文件，
    #     默认会把 \n 翻译成 \r\n。
    _text_ext = (".sh", ".py", ".md", ".json", ".txt", ".ini")
    _crlf = [rel for rel in _packager.INCLUDE
             if rel.endswith(_text_ext) and b"\r\n" in (ROOT / rel).read_bytes()]
    _shebang = []
    for rel in _packager.INCLUDE:
        if rel.endswith(".sh"):
            first = (ROOT / rel).read_bytes().split(b"\n", 1)[0]
            if not first.startswith(b"#!") or first.endswith(b"\r"):
                _shebang.append(rel)
    _eol = []
    if _crlf:
        _eol.append("CRLF：" + "、".join(_crlf[:5]))
    if _shebang:
        _eol.append("shebang 异常：" + "、".join(_shebang))
    # 5f. 源码目录里的每个模块都必须登记进打包清单。
    #     新增 progress.py 时漏了，包发出去直接 ImportError——「目录树」只查
    #     README 有没有写，管不到实际打包内容。
    _modules = {f"xginspect/{p.name}" for p in (ROOT / "xginspect").glob("*.py")}
    _lost = sorted(_modules - set(_packager.INCLUDE))
    results.append(("打包清单", not _lost,
                    "齐全" if not _lost else "未登记：" + "、".join(_lost)))

    results.append(("换行符", not _eol,
                    "全部 LF" if not _eol else "；".join(_eol)))

    # 6. 样例数据的段数必须与代码一致，否则 --demo 会静默丢段
    import json as _json
    import sys as _sys
    _sys.path.insert(0, str(ROOT))
    from xginspect import checks as _checks
    fixture = _json.loads((ROOT / "fixtures" / "demo_outputs.json").read_text(encoding="utf-8"))
    mismatched = [c.section for c in _checks.CHECKS
                  if len((fixture.get(c.key) or {}).get("parts", [])) != len(c.parts)]
    results.append(("样例数据一致性", not mismatched,
                    "段数一致" if not mismatched else "不一致：" + "、".join(mismatched)))

    # 7. README 参数表必须覆盖所有命令行参数（改了参数忘了写文档会在这里暴露）
    cli_src = (ROOT / "xginspect" / "cli.py").read_text(encoding="utf-8")
    real_args = set(re.findall(r'add_argument\("(--[a-z-]+)"', cli_src))
    doc_args = set(re.findall(r"\| `(--[a-z-]+)`", readme))
    missing_args = sorted(real_args - doc_args)
    extra_args = sorted(doc_args - real_args)
    detail = "参数齐全"
    if missing_args:
        detail = "README 未写：" + "、".join(missing_args)
    elif extra_args:
        detail = "README 多写：" + "、".join(extra_args)
    results.append(("README 参数表", not (missing_args or extra_args), detail))

    # 8. 死代码检测：定义了但全项目没人调用的顶层函数
    #    （这类「写了没接线」的问题反复出现过，只能靠机器扫）
    import ast as _ast
    modules = sorted((ROOT / "xginspect").glob("*.py"))
    corpus = {path: path.read_text(encoding="utf-8") for path in modules}
    corpus.update({path: path.read_text(encoding="utf-8")
                   for path in (ROOT / "tests").glob("*.py")})
    dead = []
    for path in modules:
        source = corpus[path]
        tree = _ast.parse(source)
        defined = {node.name for node in tree.body
                   if isinstance(node, _ast.FunctionDef)}
        used = {node.id for node in _ast.walk(tree) if isinstance(node, _ast.Name)}
        used |= {node.attr for node in _ast.walk(tree) if isinstance(node, _ast.Attribute)}
        others = "\n".join(text for other, text in corpus.items() if other != path)
        for name in sorted(defined - used):
            if name.startswith("__"):
                continue
            if re.search(rf"\b{re.escape(name)}\b", others):
                continue
            dead.append(f"{path.name}:{name}")
    results.append(("死代码检测", not dead,
                    "无未引用函数" if not dead else "疑似未引用：" + "、".join(dead)))

    _report(results)
    return 0 if all(ok for _, ok, _ in results) else 1


def _report(results) -> None:
    print("发布前自测")
    print("-" * 56)
    ok_all = True
    for name, passed, detail in results:
        print(f"{'通过' if passed else '失败':<4} {name:<10} {detail}")
        ok_all = ok_all and passed
    print("-" * 56)
    print("源码与当前骨架的离线自测通过；发布前仍需核对骨架、验证解包产物。"
          if ok_all else "存在失败项，请先修复")


if __name__ == "__main__":
    sys.exit(_offline_units() if sys.argv[1:] == ["--offline-unit"] else main())
