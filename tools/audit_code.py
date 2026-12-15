"""静态检查：未使用的 import、声明了但没用的函数参数。

「参数收了不用」是本项目的高频 bug（`--timeout`、`log`、`progress`、
`ssh_ready(timeout)` 都犯过），表现是不报错、不警告，只在排查时暴露。
这个脚本按 AST 扫一遍，把「声明了但函数体里从没读过」的参数列出来。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "xginspect"


def _loaded_names(node: ast.AST) -> set:
    """收集节点下所有以 Load 上下文出现的名字。"""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(ast.unparse(child))
    return names


def check_imports(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = {}          # 本地名 -> 行号
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                imported[name] = node.lineno
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                imported[alias.asname or alias.name] = node.lineno
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            # `time.monotonic()` 的根名字是 time，只取第一段
            used.add(ast.unparse(node).split(".")[0])
    return [(name, line) for name, line in imported.items()
            if name not in used and name != "annotations"]


def check_params(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = fn.args
        declared = []
        for group in (args.posonlyargs, args.args, args.kwonlyargs):
            for arg in group:
                declared.append(arg.arg)
        if args.vararg:
            declared.append(args.vararg.arg)
        if args.kwarg:
            declared.append(args.kwarg.arg)
        body = ast.Module(body=fn.body, type_ignores=[])
        used = _loaded_names(body)
        # 文档字符串里的名字不算使用
        for name in declared:
            if name in ("self", "cls") or name.startswith("_"):
                continue
            if name not in used:
                problems.append((fn.name, name, fn.lineno))
    return problems


def main() -> int:
    total = 0
    for path in sorted(BASE.glob("*.py")):
        unused = check_imports(path)
        params = check_params(path)
        if not unused and not params:
            continue
        print(f"\n{path.name}")
        for name, line in unused:
            print(f"  未使用的 import      {name}  (行 {line})")
            total += 1
        for fn, name, line in params:
            print(f"  参数声明但未使用     {fn}({name})  (行 {line})")
            total += 1
    print(f"\n合计 {total} 处")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
