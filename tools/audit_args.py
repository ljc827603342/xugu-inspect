"""审计命令行参数：定义 → 读取 → 下游传递，找出「收了不用」的参数。

「参数收了不用」是本项目的高频 bug（`--timeout`、`log`、`progress`、
`ssh_ready(timeout)` 都犯过），表现是不报错、不警告，只在排查时暴露。
这里用 AST 把每个参数的实际读取点列出来，人工再判断读到的值有没有传下去。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]


def _dest_of(call: ast.Call) -> str:
    """从 add_argument("--foo-bar", ...) 推出 argparse 的 dest。"""
    flag = ""
    if call.args and isinstance(call.args[0], ast.Constant):
        flag = str(call.args[0].value)
    dest = ""
    default = "None"
    kind = ""
    for kw in call.keywords:
        if kw.arg == "dest" and isinstance(kw.value, ast.Constant):
            dest = str(kw.value.value)
        elif kw.arg == "default":
            try:
                default = ast.literal_eval(kw.value)
            except (ValueError, SyntaxError):
                default = "<expr>"
        elif kw.arg == "action" and isinstance(kw.value, ast.Constant):
            kind = str(kw.value.value)
    if not dest:
        dest = flag.lstrip("-").replace("-", "_")
    return dest, flag, default, kind


def collect(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    params = {}          # dest -> (flag, default, kind, lineno)
    reads = {}           # dest -> [(func, lineno, expr)]
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def owner(lineno: int) -> str:
        best = "<module>"
        for fn in funcs:
            if fn.lineno <= lineno <= (fn.end_lineno or fn.lineno):
                if best == "<module>" or fn.lineno > 0:
                    best = fn.name
        return best

    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            dest, flag, default, kind = _dest_of(node)
            params[dest] = (flag, default, kind, node.lineno)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == "args":
            reads.setdefault(node.attr, []).append(
                (owner(node.lineno), node.lineno, ast.unparse(node)))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name) and node.args[0].id == "args"
                and isinstance(node.args[1], ast.Constant)):
            name = str(node.args[1].value)
            reads.setdefault(name, []).append(
                (owner(node.lineno), node.lineno, ast.unparse(node)))
    return params, reads


def main() -> int:
    params, reads = collect(BASE / "xginspect" / "cli.py")
    print(f"参数定义 {len(params)} 个\n")

    unused = [d for d in params if d not in reads]
    print("=" * 78)
    print("① 定义了但从未读取")
    print("=" * 78)
    if unused:
        for d in sorted(unused):
            flag, default, kind, line = params[d]
            print(f"  {flag:<24} dest={d:<18} 默认={default!r} 行 {line}")
    else:
        print("  无")

    print()
    print("=" * 78)
    print("② 读取点（按参数）")
    print("=" * 78)
    for d in sorted(params):
        flag, default, kind, _ = params[d]
        hits = reads.get(d, [])
        if not hits:
            continue
        places = "、".join(sorted({h[0] for h in hits}))
        print(f"  {flag:<24} 默认={str(default):<10} {len(hits):>2} 处  {places}")

    print()
    print("=" * 78)
    print("③ 读了但只在同一处用过一次（可能是读了没传下去）")
    print("=" * 78)
    for d in sorted(params):
        hits = reads.get(d, [])
        if len(hits) == 1:
            flag = params[d][0]
            fn, line, expr = hits[0]
            print(f"  {flag:<24} {fn}:{line}  {expr}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
