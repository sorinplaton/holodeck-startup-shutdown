#!/usr/bin/env python3
"""Standard-library lint: compile every file, then report undefined global names and unused imports (symtable).
CI also runs ruff; this keeps a check available where nothing can be installed.

  python3 -I tools/lint.py [paths...]      exit 1 when anything is found
"""
import builtins
import os
import sys
import symtable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__", "__builtins__", "__package__", "__loader__"}


def walk(t):
    yield t
    for c in t.get_children():
        yield from walk(c)


def check(path):
    src = open(path).read()
    try:
        compile(src, path, "exec")
        top = symtable.symtable(src, path, "exec")
    except SyntaxError as e:
        return [f"{path}:{e.lineno}: syntax error: {e.msg}"]
    defined = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_parameter()}
    defined |= {c.get_name() for c in top.get_children()}
    out, used = [], set()
    lines = src.splitlines()
    for t in walk(top):
        for s in t.get_symbols():
            n = s.get_name()
            if s.is_referenced():
                used.add(n)
            if t is not top and s.is_referenced() and (s.is_global() or s.is_free()) and not s.is_declared_global():
                if s.is_global() and n not in defined and n not in BUILTINS:
                    out.append(f"{path}: undefined name {n!r} in {t.get_name()}")
            if t is top and s.is_referenced() and not (s.is_assigned() or s.is_imported()) and n not in BUILTINS and n not in defined:
                out.append(f"{path}: undefined name {n!r} at module level")
    for s in top.get_symbols():
        n = s.get_name()
        if s.is_imported() and n not in used and not path.endswith("__init__.py"):
            line = next((ln for ln in lines if ("import" in ln and (f" {n}" in ln or f",{n}" in ln))), "")
            if "noqa" not in line:
                out.append(f"{path}: {n!r} imported but unused")
    return out


def main(argv):
    paths = argv or [ROOT]
    files = []
    for p in paths:
        if os.path.isdir(p):
            for d, _, fs in os.walk(p):
                if "/." in d or "fixtures" in d:
                    continue
                files += [os.path.join(d, f) for f in fs if f.endswith(".py")]
        else:
            files.append(p)
    files.append(os.path.join(ROOT, "holodeck-startup-shutdown"))
    problems = [x for f in sorted(set(files)) for x in check(f)]
    print("\n".join(problems) or f"lint: {len(set(files))} files clean")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
