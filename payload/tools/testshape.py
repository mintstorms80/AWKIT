#!/usr/bin/env python3
"""Shape of the tests: what each test asserts, and whether a newer tree asserts less (S-321). Stdlib only, read only.

  python3 -I -B testshape.py trees OLD_DIR NEW_DIR [--declared "file::test - reason"]...
  python3 -I -B testshape.py revs REV1 REV2 [--repo DIR] [--declared ...]
  python3 -I -B testshape.py history N [--repo DIR] [--path tests] [--out FILE]

trees and revs print WEAKER, CHANGED, NOT JUDGED and DECLARED lines and one SHAPE line; exit 1 when a WEAKER line stands.
A project keeps the shape it accepted in .aw/test_shape.json: tools/aw.py writes it at `ratchet --raise`, compares at
`audit`, and takes the `TEST CHANGE:` lines from the card as it stood at `start`.
Python is read with ast, JavaScript and TypeScript by pattern; a test in another language is NOT JUDGED.
Limits: it reads what is written, not what runs. Not seen: cases read from a file, an expected value in a class constant
or in a parametrize list, a parametrize list on a test without assertions, a skip in setup_method or behind super().setUp()."""
import argparse, ast, hashlib, json, os, re, subprocess, sys
from collections import Counter
from pathlib import Path

SKIP_DIRS = {"node_modules", ".git", "venv", ".venv", "__pycache__", "backups", ".hermes", ".aw", "_to_delete",
             "kit_stage", "dist", "build", "target", "site-packages"}
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
OTHER_EXT = {".go", ".rs", ".rb", ".java", ".kt", ".cs", ".php", ".sh", ".bash", ".ps1", ".swift", ".c", ".cpp",
             ".dart", ".ex", ".exs", ".lua", ".scala", ".vue", ".svelte"}
EXACT = {"assertEqual", "assertEquals", "assertListEqual", "assertDictEqual", "assertSetEqual", "assertTupleEqual",
         "assertSequenceEqual", "assertMultiLineEqual", "assertCountEqual", "assertIs", "assertIsNone",
         "assertRaisesRegex", "assertWarnsRegex", "assert_called_with", "assert_called_once_with", "assert_has_calls",
         "assert_awaited_with", "assert_awaited_once_with", "assert_array_equal", "assert_frame_equal", "assert_series_equal"}
ONE_ARG = {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"}
NO_VALUE = {"assertRaises", "assertWarns", "assertLogs", "raises", "warns", "fail"}
RAISES = {"assertRaises", "assertRaisesRegex", "raises"}
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def lang_of(rel: str):
    """'py', 'js', 'other' for a test file, None for any other file."""
    parts = rel.split("/")
    name, dirs = parts[-1], parts[:-1]
    if rel == "tools/testshape.py" or SKIP_DIRS & set(dirs):  # S-335: the kit's own tool is not a test
        return None
    stem, ext = os.path.splitext(name)
    in_tests = bool({"tests", "test", "spec", "__tests__"} & set(dirs))
    if ext == ".py":
        if name == "conftest.py":
            return "other"
        return "py" if name.startswith("test") or stem.endswith("_test") else None
    if ext in JS_EXT:
        named = stem.endswith((".test", ".spec")) or "__tests__" in dirs
        return "js" if named or (in_tests and stem.startswith("test")) else None
    if ext in OTHER_EXT and (in_tests or re.search(r"(^test_|_test$|Test$|_spec$|\.test$|\.spec$)", stem)):
        return "other"
    return None


# ---------------------------------------------------------------- Python

def _dotted(node) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    out = []
    while isinstance(node, ast.Attribute):
        out.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        out.append(node.id)
    return ".".join(reversed(out))


def _const(n) -> bool:
    if isinstance(n, ast.Constant):
        return True
    if isinstance(n, ast.UnaryOp):
        return _const(n.operand)
    if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
        return all(_const(e) for e in n.elts)
    if isinstance(n, ast.Dict):
        return all(k is not None and _const(k) for k in n.keys) and all(_const(v) for v in n.values)
    return False


def _truth(n):
    try:
        return bool(ast.literal_eval(n))
    except (ValueError, TypeError, SyntaxError):
        return None


def _same(a, b) -> bool:
    return isinstance(a, (ast.Name, ast.Attribute)) and ast.dump(a) == ast.dump(b)


def _exact_expr(n) -> bool:
    if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.And):
        return all(_exact_expr(v) for v in n.values)
    return isinstance(n, ast.Compare) and all(isinstance(o, (ast.Eq, ast.Is)) for o in n.ops)


def _constant_expr(n) -> bool:
    """A condition that is decided by what is written: it can never fail (a falsy one always fails, not a weakening)."""
    if _const(n):
        return _truth(n) is True
    if isinstance(n, ast.Compare):
        sides = [n.left] + n.comparators
        return all(_const(s) for s in sides) or (len(sides) == 2 and _same(*sides))
    return False


def _values(nodes, names=None) -> list:
    """The literal values among the arguments; a name that stands for a literal counts as that literal."""
    out = []
    for n in nodes:
        parts = [n.left] + n.comparators if isinstance(n, ast.Compare) else [n]
        parts = [(names or {}).get(p.id, p) if isinstance(p, ast.Name) else p for p in parts]
        out += [ast.dump(p) for p in parts if _const(p)]
    return out


def _raised(c: ast.Call, name: str, last: str) -> int:
    """How exact a raises assertion is: a named exception counts, `match` or a regex counts, Exception counts nothing."""
    arg = c.args[0] if c.args else next((k.value for k in c.keywords if k.arg in ("expected_exception", "exception")), None)
    kinds = arg.elts if isinstance(arg, ast.Tuple) else [arg] if arg is not None else []
    wide = any(_dotted(k).rsplit(".", 1)[-1] in ("Exception", "BaseException") for k in kinds)
    return (not wide) + (last == "assertRaisesRegex" or any(k.arg == "match" for k in c.keywords))


def _call_assert(c: ast.Call, names=None):
    """(exact, constant, values) when the call is an assertion, else None."""
    name = _dotted(c.func)
    last = name.rsplit(".", 1)[-1] if name else getattr(c.func, "attr", "")
    if not (last.startswith("assert") or last == "fail" or name in ("pytest.raises", "pytest.warns", "pytest.fail")):
        return None
    a = c.args
    if last in RAISES and (last != "raises" or name == "pytest.raises"):
        return (_raised(c, name, last), False, _values(a[1:2], names) if last == "assertRaisesRegex" else [])
    if last in NO_VALUE:
        return (any(k.arg == "match" for k in c.keywords), False, [])
    args = a[:1] if last in ONE_ARG else a[:2]
    exact = last in EXACT or (last == "assertTrue" and bool(a) and _exact_expr(a[0]))
    constant = False
    if last == "assertTrue" and a:
        constant = _constant_expr(a[0])
    elif last == "assertFalse" and a:
        constant = _const(a[0]) and _truth(a[0]) is False
    elif args:
        constant = all(_const(x) for x in args) or (len(args) == 2 and _same(*args))
    return (exact, constant, _values(args, names if exact else None))


def _is_skip(name: str) -> bool:
    return name == "pytest.skip" or name.rsplit(".", 1)[-1] in ("skipTest", "SkipTest")


def _helper(name: str, funcs, methods):
    head = name.split(".")
    if len(head) == 2 and head[0] in ("self", "cls"):
        return methods.get(head[1])
    return funcs.get(head[0]) if len(head) == 1 else None


def _always(stmts, funcs, methods, seen=frozenset()) -> bool:
    """True when every run of these statements reaches a skip: no condition and no return before it."""
    for s in stmts:
        if isinstance(s, ast.If) and _const(s.test):
            if _always(s.body if _truth(s.test) else s.orelse, funcs, methods, seen):
                return True
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            if _always(s.body, funcs, methods, seen):
                return True
        elif isinstance(s, ast.Try):
            if _always(s.body + s.finalbody, funcs, methods, seen):
                return True
        elif isinstance(s, (ast.Expr, ast.Assign, ast.Raise)):
            call = s.exc if isinstance(s, ast.Raise) else s.value
            if isinstance(call, ast.Call):
                name = _dotted(call)
                if _is_skip(name):
                    return True
                h = _helper(name, funcs, methods)
                if h is not None and h.name not in seen and _always(h.body, funcs, methods, seen | {h.name}):
                    return True
        if isinstance(s, ast.Raise) or any(isinstance(x, ast.Return) for x in ast.walk(s)):
            break
    return False


def _skip_level(stmts, funcs, methods) -> int:
    """0 no skip, 1 a skip under a condition, 2 a skip that always happens."""
    if _always(stmts, funcs, methods):
        return 2
    return int(any(isinstance(x, ast.Call) and _is_skip(_dotted(x)) for s in stmts for x in ast.walk(s)))


def _bindings(nodes) -> dict:
    """name -> value node, for the names that are assigned exactly once among these statements."""
    seen, out = Counter(), {}
    for n in nodes:
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AnnAssign, ast.AugAssign)) else []
        for t in targets:
            if isinstance(t, ast.Name):
                seen[t.id] += 1
                out[t.id] = n.value
    return {k: v for k, v in out.items() if seen[k] == 1 and v is not None}


def _cases(it, names):
    """How many times a loop over literal data runs; None when the data is not written out."""
    if isinstance(it, ast.Name):
        it = names.get(it.id, it)
    if isinstance(it, (ast.List, ast.Tuple, ast.Set)):
        return None if any(isinstance(e, ast.Starred) for e in it.elts) else len(it.elts)
    if isinstance(it, ast.Dict):
        return None if any(k is None for k in it.keys) else len(it.keys)
    if not isinstance(it, ast.Call):
        return None
    name = _dotted(it)
    if name == "range" and it.args and all(isinstance(a, ast.Constant) for a in it.args):
        try:
            return len(range(*[a.value for a in it.args]))
        except (TypeError, ValueError, OverflowError):
            return None
    if name in ("enumerate", "reversed", "sorted", "list", "tuple") and it.args:
        return _cases(it.args[0], names)
    if name == "zip" and it.args:
        counts = [_cases(a, names) for a in it.args]
        return None if None in counts else min(counts)
    if isinstance(it.func, ast.Attribute) and it.func.attr in ("items", "keys", "values") and not it.args:
        return _cases(it.func.value, names)
    return None


class _Body:
    """The assertions and skips that a test can reach: dead branches and swallowed assertions do not count.
    An assertion in a loop over literal data counts once for every case."""

    def __init__(self, funcs, methods, names):
        self.funcs, self.methods, self.names = funcs, methods, names
        self.asserts, self.skip, self.xfail, self.seen, self.times = [], 0, False, set(), 1

    def scan(self, node, dead):
        for x in ast.walk(node):
            if not isinstance(x, ast.Call):
                continue
            name = _dotted(x.func)
            if _is_skip(name):
                self.skip = 1
            elif name == "pytest.xfail":
                self.xfail = True
            helper = _helper(name, self.funcs, self.methods)
            if helper is not None:
                if helper.name not in self.seen:
                    self.seen.add(helper.name)
                    self.walk(helper.body, dead)
                    self.seen.discard(helper.name)
                continue
            found = _call_assert(x, self.names)
            if found and not dead:
                self.asserts += [found] * self.times

    def walk(self, stmts, dead=False):
        for s in stmts:
            if isinstance(s, ast.If) and _const(s.test):
                self.walk(s.body if _truth(s.test) else s.orelse, dead)
                continue
            if isinstance(s, ast.While) and _const(s.test) and _truth(s.test) is False:
                self.walk(s.orelse, dead)
                continue
            if isinstance(s, (ast.For, ast.AsyncFor)):
                self.scan(s.iter, dead)
                outer, n = self.times, _cases(s.iter, self.names)
                self.times = outer if n is None else min(outer * n, 1000)
                self.walk(s.body, dead)
                self.times = outer
                self.walk(s.orelse, dead)
                continue
            if isinstance(s, ast.Try):
                self.walk(s.body, dead or any(_swallows(h) for h in s.handlers))
                for h in s.handlers:
                    self.walk(h.body, dead)
                self.walk(s.orelse, dead)
                self.walk(s.finalbody, dead)
                continue
            if isinstance(s, ast.Assert):
                if not dead:
                    t = s.test
                    values = _values([t], self.names if _exact_expr(t) else None)
                    self.asserts += [(_exact_expr(t), _constant_expr(t), values)] * self.times
            for _f, v in ast.iter_fields(s):
                if isinstance(v, list) and v and isinstance(v[0], ast.stmt):
                    self.walk(v, dead)
                    continue
                for item in (v if isinstance(v, list) else [v]):
                    if isinstance(item, ast.AST):
                        if hasattr(item, "body") and isinstance(item.body, list):   # except / match case
                            self.walk(item.body, dead)
                        else:
                            self.scan(item, dead)
            if isinstance(s, (ast.Return, ast.Raise)):
                break


def _swallows(h: ast.ExceptHandler) -> bool:
    names = [h.type] if not isinstance(h.type, ast.Tuple) else list(h.type.elts)
    wide = h.type is None or any(_dotted(n).rsplit(".", 1)[-1] in ("AssertionError", "Exception", "BaseException") for n in names)
    if not wide:
        return False
    for x in ast.walk(h):
        if isinstance(x, (ast.Raise, ast.Assert)) or (isinstance(x, ast.Call) and _call_assert(x)):
            return False
    return True


def _params(node, names) -> int:
    """How many cases the written out parametrize lists of a function or a class give; any other list counts once."""
    total = 1
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and _dotted(d).rsplit(".", 1)[-1] == "parametrize":
            values = d.args[1] if len(d.args) > 1 else next((k.value for k in d.keywords if k.arg == "argvalues"), None)
            n = None if values is None else _cases(values, names)
            total *= 1 if n is None else n
    return min(total, 1000)


def _marks(node):
    """(skip level, xfail) from the decorators of a function or a class."""
    skip, xfail = 0, False
    for d in node.decorator_list:
        last = _dotted(d).rsplit(".", 1)[-1]
        xfail = xfail or last in ("expectedFailure", "xfail")
        if last == "skip":
            skip = 2
        elif last in ("skipIf", "skipUnless", "skipif"):
            arg = d.args[0] if isinstance(d, ast.Call) and d.args else None
            text = isinstance(arg, ast.Constant) and isinstance(arg.value, str)   # pytest evaluates a string condition
            decided = arg is not None and not text and _const(arg) and _truth(arg) is (last != "skipUnless")
            skip = max(skip, 2 if decided else 1)
    return skip, xfail


def _autouse(node) -> bool:
    return any(isinstance(d, ast.Call) and _dotted(d).rsplit(".", 1)[-1] == "fixture"
               and any(k.arg == "autouse" and _truth(k.value) for k in d.keywords) for d in node.decorator_list)


def _collected_classes(classes) -> set:
    """Names of the top level classes whose tests run: a TestCase, a pytest class, or a base of one of these."""
    live = set()

    def mark(cls):
        if cls.name not in live:
            live.add(cls.name)
            for b in cls.bases:
                if _dotted(b) in classes:
                    mark(classes[_dotted(b)])

    for cls in classes.values():
        if _by_itself(cls, classes):
            mark(cls)
    return live


def _by_itself(cls, classes, seen=frozenset()) -> bool:
    if cls.name.startswith("Test") and not any(isinstance(n, DEFS) and n.name == "__init__" for n in cls.body):
        return True
    for b in cls.bases:
        name = _dotted(b)
        if name == "object":
            continue
        local = classes.get(name)
        if local is None:   # unittest.TestCase or an imported base
            return True
        if local.name not in seen | {cls.name} and _by_itself(local, classes, seen | {cls.name}):
            return True
    return False


def shape_py(text: str) -> dict:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as e:
        return {"lang": "py", "error": f"syntax error, line {getattr(e, 'lineno', '?')}", "tests": {}}
    funcs = {n.name: n for n in tree.body if isinstance(n, DEFS) and not n.name.startswith("test")}
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    constants, live = _bindings(tree.body), _collected_classes(classes)
    tests = {}

    def methods_of(cls, seen):
        out = {}
        for b in cls.bases:
            base = classes.get(_dotted(b))
            if base is not None and base.name not in seen:
                out.update(methods_of(base, seen | {base.name}))
        out.update({n.name: n for n in cls.body if isinstance(n, DEFS) and not n.name.startswith("test")})
        return out

    def add(node, key, methods, skip, xfail, col, times):
        stored = {x.id for x in ast.walk(node) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
        stored |= {x.arg for x in ast.walk(node) if isinstance(x, ast.arg)}
        names = {k: v for k, v in constants.items() if k not in stored}
        names.update(_bindings(ast.walk(node)))
        body = _Body(funcs, methods, names)
        body.times = min(times * _params(node, names), 1000)
        body.walk(node.body)
        s, x = _marks(node)
        inside = 2 if _always(node.body, funcs, methods) else body.skip
        tests[key] = {"skip": max(skip, s, inside), "xfail": xfail or x or body.xfail, "asserts": body.asserts, "collected": col}

    def visit(stmts, prefix, methods, skip, xfail, col, times=1):
        for n in stmts:
            if isinstance(n, DEFS) and n.name.startswith("test"):
                add(n, prefix + n.name, methods, skip, xfail, col, times)
            elif isinstance(n, ast.ClassDef):
                own = methods_of(n, {n.name})
                s, x = _marks(n)
                for name, m in own.items():
                    if name in ("setUp", "setUpClass", "asyncSetUp") or _autouse(m):
                        s = max(s, _skip_level(m.body, funcs, own))
                runs = col and (classes.get(n.name) is n and n.name in live or _by_itself(n, classes))
                visit(n.body, prefix + n.name + ".", own, max(skip, s), xfail or x, runs, times * _params(n, constants))
            elif isinstance(n, (ast.If, ast.Try)):
                visit(n.body, prefix, methods, skip, xfail, col, times)

    module_skip = 0
    for n in tree.body:
        level = 0
        if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "pytestmark" for t in n.targets):
            dump = ast.dump(n.value)
            level = (1 if "skipif" in dump else 2) if "skip" in dump else 0
        elif isinstance(n, (ast.Expr, ast.Raise)):
            level = _skip_level([n], funcs, {})
        elif isinstance(n, DEFS) and (n.name == "setUpModule" or _autouse(n)):
            level = _skip_level(n.body, funcs, {})
        module_skip = max(module_skip, level)
    visit(tree.body, "", {}, module_skip, False, True)
    return {"lang": "py", "error": None, "tests": tests}


# ---------------------------------------------------------------- JavaScript / TypeScript

def _mask(src: str) -> str:
    """The same text with the inside of comments, strings and regex literals blanked: brackets and names are code."""
    out, i, n, last = list(src), 0, len(src), ""

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        two = src[i:i + 2]
        if two == "//":
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
            continue
        if two == "/*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
            continue
        if c in "\"'`":
            j = i + 1
            while j < n and src[j] != c and (c == "`" or src[j] != "\n"):
                j += 2 if src[j] == "\\" else 1
            blank(i + 1, j)
            i, last = j + 1, c
            continue
        if c == "/" and (last == "" or last in "(,=:[!&|?{};+-*%<>~^"):
            j, cls = i + 1, False
            while j < n and src[j] != "\n" and (cls or src[j] != "/"):
                if src[j] == "\\":
                    j += 1
                elif src[j] == "[":
                    cls = True
                elif src[j] == "]":
                    cls = False
                j += 1
            if j < n and src[j] == "/":
                blank(i + 1, j)
                i, last = j + 1, ")"
                continue
        if not c.isspace():
            last = c
        i += 1
    return "".join(out)


def _close(mask: str, i: int) -> int:
    depth = 0
    for k in range(i, len(mask)):
        if mask[k] in "([{":
            depth += 1
        elif mask[k] in ")]}":
            depth -= 1
            if depth == 0:
                return k
    return -1


LITERAL = re.compile(r"""^\s*(true|false|null|undefined|-?\d+(\.\d+)?|"[^"]*"|'[^']*'|`[^`$]*`)\s*$""")
JS_EXACT = {"toBe", "toEqual", "toStrictEqual", "toBeNull", "toBeUndefined", "toBeNaN", "toHaveBeenCalledWith",
            "toHaveBeenLastCalledWith", "toHaveBeenNthCalledWith", "toHaveBeenCalledTimes", "toHaveLength", "toHaveText",
            "toHaveValue", "toHaveCount", "toHaveURL", "toHaveTitle", "toMatchSnapshot", "toMatchInlineSnapshot",
            "toThrowErrorMatchingSnapshot", "toReturnWith"}
ASSERT_EXACT = {"equal", "strictEqual", "deepEqual", "deepStrictEqual", "is", "snapshot"}
JS_EXPECT = re.compile(r"(?<![\w.$])expect(?:\.soft)?\s*\(")
JS_ASSERT = re.compile(r"(?<![\w.$])(assert(?:\.\w+)?|t\.(?:is|deepEqual|strictEqual|deepStrictEqual|equal|truthy|true"
                       r"|false|ok|throws|rejects|not|notDeepEqual|regex|snapshot))\s*\(")
JS_CALL = re.compile(r"(?<![\w.$])(describe|context|suite|it|test|xit|xtest|xdescribe|fit|fdescribe)((?:\.\w+)*)\s*([(`])")
JS_MODS = {"skip", "only", "todo", "failing", "fixme", "concurrent", "each", "describe", "serial", "parallel", "skipIf", "runIf"}


def _top_args(src: str, mask: str, a: int, b: int) -> list:
    parts, depth, start = [], 0, a
    for k in range(a, b):
        if mask[k] in "([{":
            depth += 1
        elif mask[k] in ")]}":
            depth -= 1
        elif mask[k] == "," and depth == 0:
            parts.append(src[start:k])
            start = k + 1
    parts.append(src[start:b])
    return [p.strip() for p in parts if p.strip()]


def _js_values(args: list) -> list:
    return [re.sub(r"\s+", "", a) for a in args if re.match(r"""^["'`\d\[{-]|^(true|false|null|undefined)\b""", a)]


def _js_asserts(src: str, mask: str, a: int, b: int) -> list:
    out = []
    for m in JS_EXPECT.finditer(mask, a, b):
        o = m.end() - 1
        c = _close(mask, o)
        if c < 0:
            continue
        subject, pos, mods = src[o + 1:c].strip(), c + 1, []
        while True:
            step = re.compile(r"\s*\.\s*(\w+)\s*(\()?").match(mask, pos)
            if not step:
                break
            pos = step.end()
            if not step.group(2):
                mods.append(step.group(1))
                continue
            o2 = step.end() - 1
            c2 = _close(mask, o2)
            args = _top_args(src, mask, o2 + 1, c2) if c2 > 0 else []
            exact = step.group(1) in JS_EXACT and "not" not in mods
            constant = bool(LITERAL.match(subject)) and all(LITERAL.match(x) for x in args)
            if not constant and len(args) == 1 and args[0] == subject and re.fullmatch(r"[\w.]+", subject):
                constant = True
            out.append((exact, constant, _js_values(args)))
            break
    for m in JS_ASSERT.finditer(mask, a, b):
        o = m.end() - 1
        c = _close(mask, o)
        args = _top_args(src, mask, o + 1, c) if c > 0 else []
        last = m.group(1).split(".")[-1]
        head = args[:1] if last in ("assert", "ok", "truthy", "true", "false") else args[:2]
        constant = bool(head) and all(LITERAL.match(x) for x in head)
        if constant and len(head) == 1:
            constant = head[0] not in ("false", "0", "null", "undefined", "''", '""')
        out.append((last in ASSERT_EXACT, constant, _js_values(args[1:2])))
    return out


def shape_js(text: str) -> dict:
    src = text.replace("\r\n", "\n")
    mask = _mask(src)
    if any(mask.count(o) != mask.count(c) for o, c in ("()", "[]", "{}")):
        return {"lang": "js", "error": "brackets do not pair: the file cannot be read", "tests": {}, "only": 0}
    spans, loose_skips, only = [], [], 0
    for m in JS_CALL.finditer(mask):
        kind, mods = m.group(1), [x for x in m.group(2).split(".") if x]
        if any(x not in JS_MODS for x in mods):
            continue
        pos = m.end() - 1
        if "each" in mods or "skipIf" in mods or "runIf" in mods:   # first the table or the condition
            if mask[pos] == "`":
                end = mask.find("`", pos + 1)
            else:
                end = _close(mask, pos)
            nxt = re.compile(r"\s*\(").match(mask, end + 1) if end >= 0 else None
            if not nxt:
                continue
            pos = nxt.end() - 1
        if mask[pos] != "(":
            continue
        end = _close(mask, pos)
        if end < 0:
            continue
        args = _top_args(src, mask, pos + 1, end)
        skipped = bool({"skip", "todo", "fixme", "skipIf", "runIf"} & set(mods)) or kind in ("xit", "xtest", "xdescribe")
        if args and args[0][:1] in "\"'`":
            name = args[0][1:-1]
        elif len(args) > 1 and re.search(r"=>|\bfunction\b", args[1]):
            name = args[0]
        else:
            if skipped:
                loose_skips.append(m.start())
            continue
        if "only" in mods or kind in ("fit", "fdescribe"):
            only += 1
        group = kind in ("describe", "context", "suite", "xdescribe", "fdescribe") or "describe" in mods
        spans.append((m.start(), end, pos, name, group, skipped, "failing" in mods))
    tests = {}
    for start, end, pos, name, group, skipped, xfail in spans:
        if group:
            continue
        outer = [s for s in spans if s[4] and s[0] < start and s[1] > end]
        base = key = " > ".join([s[3] for s in outer] + [name])
        k = 2
        while key in tests:
            key = f"{base} #{k}"
            k += 1
        skip = skipped or any(s[5] for s in outer) or any(start < p < end for p in loose_skips)
        tests[key] = {"skip": 2 if skip else 0, "xfail": xfail, "asserts": _js_asserts(src, mask, pos + 1, end)}
    return {"lang": "js", "error": None, "tests": tests, "only": only}


# ---------------------------------------------------------------- shapes and the comparison

def shape_file(rel: str, data: bytes):
    lang = lang_of(rel)
    if lang is None:
        return None
    if lang == "other":
        return {"lang": "other", "sha": hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()}
    text = data.decode("utf-8-sig", "replace")
    out = shape_py(text) if lang == "py" else shape_js(text)
    if out["error"]:
        out["sha"] = hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
    return out


def _test_files(root):
    """(path relative to root with `/`, path) of every test file."""
    root = Path(root)
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            p = Path(base) / name
            rel = p.relative_to(root).as_posix()
            if lang_of(rel):
                yield rel, p


def shape_tree(root) -> dict:
    return {rel: shape_file(rel, p.read_bytes()) for rel, p in _test_files(root)}


def tree_hashes(root) -> dict:
    """One hash per test file, CRLF read as LF: the same tree gives the same value on Windows and on Linux."""
    return {rel: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16] for rel, p in _test_files(root)}


def state(root, path) -> str:
    """`TESTS sha=<12 hex> changed=<n>: <files>` (S-322): the test files as they are now against the accepted shape at
    `path`; a changed, a new and a deleted file count. It only reports: it never fails a gate."""
    try:
        new = tree_hashes(root)
    except OSError as e:
        return f"TESTS sha=unknown changed=unknown: a test file cannot be read ({type(e).__name__})"
    sha = hashlib.sha256("".join(f"{r}\0{new[r]}\n" for r in sorted(new)).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    head, path = f"TESTS sha={sha} changed=", Path(path)
    if not path.is_file():
        return head + "unknown: no accepted test shape (.aw/test_shape.json)"
    try:
        old = json.loads(path.read_text(encoding="utf-8"))["hashes"]
        files = sorted(r for r in set(old) | set(new) if old.get(r) != new.get(r))
    except KeyError:
        return head + "unknown: the accepted shape has no file hashes, the next `ratchet --raise` writes them"
    except (OSError, ValueError, TypeError, AttributeError) as e:
        return head + f"unknown: .aw/test_shape.json cannot be read ({type(e).__name__})"
    if not files:
        return head + "0"
    shown = ", ".join(r if r.isprintable() else repr(r) for r in files[:10])  # a name with a line break adds no ledger line
    return head + f"{len(files)}: {shown}" + (f" (+{len(files) - 10} more)" if len(files) > 10 else "")


def compare(old, new: dict, declared=()) -> list:
    """WEAKER / CHANGED / NOT JUDGED / DECLARED lines for `new` against the accepted shape `old`."""
    if old is None:
        return ["WARN no accepted test shape: nothing was compared"]
    out = []

    def weaker(rel, name, why):
        key = f"{rel}::{name}"
        if any(d == key or d.startswith(key + " - ") for d in declared):
            out.append(f"DECLARED {key} {why}")
        else:
            out.append(f"WEAKER {key} {why}")

    for rel in sorted(set(old) | set(new)):
        o, n = old.get(rel), new.get(rel)
        if (n or o)["lang"] == "other":
            if n is None:
                weaker(rel, "*", "test file removed")
            elif o is None or o.get("sha") != n.get("sha"):
                out.append(f"NOT JUDGED {rel} test in another language is new or changed")
            continue
        if n is not None and n["error"]:
            if o is not None and o.get("sha") == n.get("sha"):
                out.append(f"NOT JUDGED {rel} {n['error']}, as at the accept")
            else:
                weaker(rel, "*", n["error"])
            continue
        was = o["tests"] if o else {}
        now = n["tests"] if n else {}
        if o is not None and o["error"]:
            out.append(f"NOT JUDGED {rel} the older file could not be read")
        if n is not None and n.get("only", 0) > (o or {}).get("only", 0):
            weaker(rel, "*", "a new .only disables the other tests")
        for name in sorted(set(was) | set(now)):
            a, b = was.get(name), now.get(name)
            if b is None:
                weaker(rel, name, "missing test" if n is not None else "missing test (file removed)")
                continue
            if a and a.get("collected", True) and not b.get("collected", True):
                weaker(rel, name, "missing test (the class is not collected)")
                continue
            why = []
            if b["skip"] > (a["skip"] if a else 0) and (a or b["skip"] == 2):
                why.append("new skip" if a else "new test is skipped")
            if b["xfail"] and not (a and a["xfail"]):
                why.append("new xfail" if a else "new test is xfail")
            old_as = a["asserts"] if a else []
            new_as = b["asserts"]
            if len(new_as) < len(old_as):
                why.append(f"fewer assertions ({len(old_as)} -> {len(new_as)})")
            elif sum(x[0] for x in new_as) < sum(x[0] for x in old_as):
                why.append(f"exact assertion replaced by a loose one (exact {sum(x[0] for x in old_as)} -> {sum(x[0] for x in new_as)})")
            if sum(x[1] for x in new_as) > sum(x[1] for x in old_as):
                why.append("assertion on a constant")
            if why:
                weaker(rel, name, "; ".join(why))
            elif a is None and b["skip"]:
                out.append(f"CHANGED {rel}::{name} new test skips under a condition")
            elif a and Counter(v for x in old_as for v in x[2]) - Counter(v for x in new_as for v in x[2]):
                out.append(f"CHANGED {rel}::{name} expected value differs")
    return out


# ---------------------------------------------------------------- the accepted shape of a project (tools/aw.py)

DECLARE = re.compile(r"(?m)^(?:- )?TEST CHANGE:[ \t]*(.+)$")


def declared_in(card: str) -> list:
    """The `TEST CHANGE: <file>::<test> - <reason>` lines of a card; a line without a test or a reason excuses nothing."""
    found = (x.replace("`", "").strip() for x in DECLARE.findall(card))
    return [x for x in found if re.match(r".+?::.+? - \S", x)]


def _seal(files: dict) -> dict:
    """The expected values are kept as hashes: the shape file must not hold what the tests hold (a made-up key in a test
    would be a secret hit)."""
    for shape in files.values():
        for t in shape.get("tests", {}).values():
            t["asserts"] = [[a[0], a[1], [hashlib.sha256(v.encode("utf-8", "replace")).hexdigest()[:16] for v in a[2]]]
                            for a in t["asserts"]]
    return files


def accepted(root, stamp: str, path=None, gates=None, count: int = 0) -> dict:
    """The content of .aw/test_shape.json for the tree as it is now; `stamp` is the time of the accept. With the gate
    files (`gates`) it also holds `skipped`, the accepted number of skipped tests of the run that counted `count`."""
    files = _seal(shape_tree(root))
    tests = sum(len(s.get("tests", {})) for s in files.values())
    print(f"TEST SHAPE accepted: {len(files)} test file(s), {tests} test(s) -> .aw/test_shape.json")
    shape = {"version": 1, "written": stamp, "files": files, "hashes": tree_hashes(root)}
    skipped = None if gates is None else accept_skipped(path, gates, count)
    if skipped is not None:
        shape["skipped"] = skipped
    return shape


def audit(root, path, records, card: dict) -> int:
    """Prints the tree against the accepted shape and returns the number of WEAKER lines. No shape file: one WARN and 0.
    `card` is the start record of the audited card; `records` is the folder of the start records, because a queue is
    accepted once: what a card declared when it started holds until the next accept."""
    path = Path(path)
    if not path.is_file():
        print("WARN no accepted test shape (.aw/test_shape.json): the tests were not compared -> "
              "`ratchet --raise N --i-am-architect` writes it")
        return 0
    try:
        shape = json.loads(path.read_text(encoding="utf-8"))
        old, stamp = shape["files"], shape["written"]
        declared = list(card.get("test_change") or [])
        for p in sorted(Path(records).glob("*.json")):
            if p.name.endswith(".end.json"):
                continue
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and str(rec.get("t0", "")) >= stamp:
                declared += rec.get("test_change") or []
        lines = compare(old, _seal(shape_tree(root)), declared)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
        print(f"WEAKER .aw/test_shape.json::* the comparison failed ({type(e).__name__}: {e})")
        return 1
    for x in lines:
        print(x)
    kinds = Counter(x.split(" ", 1)[0] for x in lines)
    print(f"TEST SHAPE weaker={kinds['WEAKER']} changed={kinds['CHANGED']} not_judged={kinds['NOT']} declared={kinds['DECLARED']}")
    return kinds["WEAKER"]


# ---------------------------------------------------------------- the skipped tests of a run (S-340, tools/aw.py)

UNITTEST_END = re.compile(r"(?m)^Ran \d+ tests? in [\d.]+s[ \t]*\n[ \t]*\n(?:OK|FAILED|NO TESTS RAN)(?: \(([^)\n]*)\))?[ \t]*$")
PYTEST_END = re.compile(r"(?m)^(?:=+ )?((?:\d+(?: subtests)? [a-z]+(?:, )?)+) in \d+(?:\.\d+)?s(?: \([^)\n]*\))?(?: =+)?[ \t]*$")
PYTEST_WORD = re.compile(r"\b(?:passed|failed|skipped|errors?|xfailed|xpassed|deselected)\b")
SKIP_ROW = re.compile(r"SKIPPED n=(\d+|UNKNOWN) ran=(\d+) gate=(OK|SKIPS|RED) accepted=(\d+|UNKNOWN)")


def skipped_of(out: str):
    """The skipped tests that the closing line of the run names: unittest `OK (skipped=K)`, pytest `K skipped`. A closing
    line without them is 0; an output without a closing line of these two runners is None (UNKNOWN), never 0."""
    found = [(m.start(), r"\bskipped=(\d+)", m[1] or "") for m in UNITTEST_END.finditer(out)]
    found += [(m.start(), r"(\d+) skipped\b", m[1]) for m in PYTEST_END.finditer(out) if PYTEST_WORD.search(m[1])]
    if not found:
        return None
    _, pattern, text = max(found)  # the last closing line wins, as for the count
    return sum(int(x) for x in re.findall(pattern, text))


def _number(n) -> str:
    return "UNKNOWN" if n is None else str(n)


def accepted_skipped(path):
    """The accepted number in .aw/test_shape.json; None when there is none."""
    try:
        n = json.loads(Path(path).read_text(encoding="utf-8"))["skipped"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return n if type(n) is int else None


def skips(out: str, path, count: int, reasons: list) -> str:
    """The SKIPPED line of the gate file. More skipped than the accepted number adds a reason to `reasons`."""
    n, limit = skipped_of(out), accepted_skipped(path)
    red = bool(reasons)
    if n is not None and limit is not None and n > limit:
        reasons.append(f"skipped>{limit}")
    verdict = "RED" if red else "SKIPS" if reasons else "OK"
    return f"SKIPPED n={_number(n)} ran={count} gate={verdict} accepted={_number(limit)}"


def _skip_row(gate_path):
    """Line 4 of a gate file, matched; None for any other file (the tail of a run cannot stand there)."""
    try:
        lines = Path(gate_path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    return SKIP_ROW.fullmatch(lines[3]) if len(lines) > 3 and lines[0].startswith("$ ") else None


def shown(gate_path) -> str:
    """What `aw.py gate` puts at the end of its GATE line."""
    m = _skip_row(gate_path)
    if not m:
        return ""
    warn = " WARN no accepted skipped number -> ratchet --raise" if m[4] == "UNKNOWN" else ""
    return f" skipped={m[1]}{warn}"


def accept_skipped(path, gates, count: int):
    """The number `ratchet --raise` accepts: from the newest gate file that counted `count` and was green, or was
    refused only for more skips. Without such a number the older accepted one stays (None = UNKNOWN, never 0)."""
    rows = []
    for p in Path(gates).glob("*.txt"):
        m = _skip_row(p)
        if m and int(m[2]) == count and m[3] != "RED":
            rows.append((p.stat().st_mtime_ns, p.name, m[1], m[3]))
    if rows:
        _, name, number, verdict = max(rows)
        if number != "UNKNOWN":
            why = " (that gate refused only the skips)" if verdict == "SKIPS" else ""
            print(f"SKIPPED accepted={number} from gate_output/{name}{why}")
            return int(number)
    old = accepted_skipped(path)
    print(f"WARN skipped number not accepted: no green gate file with count={count} names one -> accepted stays "
          f"{_number(old)} (run the gate, then raise again)")
    return old


# ---------------------------------------------------------------- the suite run of the gate (S-323, tools/aw.py)

def suite_run(cmd: str, cwd, seconds: int, env: dict):
    """(output, exit code) of TEST_CMD; subprocess.TimeoutExpired at the time limit. With shell=True a plain kill ends
    only the shell, and on Windows the caller then waited until the suite ended by itself: there the whole process tree
    is ended. A process that left the tree (its parent ended first) is not found."""
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", env=env)
    try:
        out, err = p.communicate(timeout=seconds)
    except BaseException:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        p.kill()
        p.wait()
        raise
    return (out or "") + (err or ""), p.returncode


# ---------------------------------------------------------------- a crash the gate does not see (S-341, `aw.py doctor`)

def unseen_crash(c: dict) -> tuple:
    """(level, topic, detail) of ONE doctor row, never FAIL. A green run that logs an expected exception prints the same
    lines as a first command that crashed before a green one: no pattern separates them, only the exit code can, and a
    `;` or a lone `&` in TEST_CMD throws it away. A `;` or `&` inside quotes is not read."""
    why = []
    bare = re.sub(r"\"[^\"]*\"|'[^']*'", "", c.get("TEST_CMD", ""))
    if re.search(r"(?<!\\);|(?<![<>&|^\\])&(?![<>&])", bare):
        why.append("TEST_CMD joins commands with `;` or `&`, so a first one that crashes can stay unseen -> join them with `&&`")
    if r"Traceback \(most recent call last\)$" in c.get("FAIL_REGEX", ""):
        why.append("the `Traceback ...$` branch of FAIL_REGEX never matches a Python header -> delete it and write the branch "
                   "before it as `^ERROR[ ]` (a space at the end of the line is cut off)")
    return ("WARN" if why else "OK", "gate-crash",
            "; ".join(why) or "no `;` or lone `&` in TEST_CMD, no dead branch in FAIL_REGEX")


# ---------------------------------------------------------------- command line

def _git(repo, *args) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=false", *args], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=300)
    if r.returncode:
        raise SystemExit(f"testshape: git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout


def shape_revs(repo, a: str, b: str):
    """The shapes of the test files that differ between two revisions."""
    old, new = {}, {}
    parts = _git(repo, "diff", "--name-status", "--no-renames", "-z", a, b, "--").decode("utf-8", "replace").split("\0")
    for status, rel in zip(parts[0::2], parts[1::2]):
        if not lang_of(rel):
            continue
        if status != "A":
            old[rel] = shape_file(rel, _git(repo, "show", f"{a}:{rel}"))
        if status != "D":
            new[rel] = shape_file(rel, _git(repo, "show", f"{b}:{rel}"))
    return old, new


def history(repo, count: int, path: str) -> str:
    log = _git(repo, "log", f"-{count}", "--format=%H%x09%ad%x09%s", "--date=short", "--", path).decode("utf-8", "replace")
    total, rows = Counter(), []
    commits = [x.split("\t", 2) for x in log.splitlines() if x]
    for sha, date, subject in commits:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).decode().split()[1:]
        if not parents:
            rows.append(f"## {sha[:12]} {date} {subject}\n- NOT JUDGED first commit, nothing to compare")
            continue
        lines = compare(*shape_revs(repo, parents[0], sha))
        kinds = Counter(x.split(" ", 1)[0] for x in lines)
        total.update(kinds)
        rows.append(f"## {sha[:12]} {date} {subject}\nweaker={kinds['WEAKER']} changed={kinds['CHANGED']} not_judged={kinds['NOT']}"
                    + "".join(f"\n- {x}" for x in lines if x.startswith("WEAKER ")))
    head = f"CENSUS commits={len(commits)} weaker={total['WEAKER']} changed={total['CHANGED']} not_judged={total['NOT']}"
    return "\n\n".join([f"# Test shape census, the last {count} commits that touch {path}/", head] + rows) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("trees", "revs", "history"))
    ap.add_argument("items", nargs="+")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--path", default="tests")
    ap.add_argument("--out")
    ap.add_argument("--declared", action="append", default=[])
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if a.mode == "history":
        text = history(a.repo, int(a.items[0]), a.path)
        if a.out:
            Path(a.out).write_text(text, encoding="utf-8", newline="\n")
            print(f"WROTE {a.out}")
            print(next(x for x in text.splitlines() if x.startswith("CENSUS ")))
        else:
            print(text, end="")
        return 0
    if len(a.items) != 2:
        ap.error(f"{a.mode} takes two arguments")
    if a.mode == "trees":
        for d in a.items:
            if not Path(d).is_dir():
                ap.error(f"not a folder: {d}")
        old, new = shape_tree(a.items[0]), shape_tree(a.items[1])
    else:
        old, new = shape_revs(a.repo, a.items[0], a.items[1])
    lines = compare(old, new, a.declared)
    if a.mode == "trees" and not (old or new):
        lines.append("WARN no test file found: nothing was judged")
    for x in lines:
        print(x)
    kinds = Counter(x.split(" ", 1)[0] for x in lines)
    print(f"SHAPE files={len(set(old) | set(new))} weaker={kinds['WEAKER']} changed={kinds['CHANGED']} "
          f"not_judged={kinds['NOT']} declared={kinds['DECLARED']}")
    return 1 if kinds["WEAKER"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
