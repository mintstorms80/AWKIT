#!/usr/bin/env python3
"""aw.py - Architect<->Worker kit engine v2 + tools/cardlint.py (the card grammar of card-lint and queue-check). stdlib only (>=3.9), no network.

  gate [label]                        run TEST_CMD, enforce count >= floor, no failure pattern; tail -> gate_output/
  audit [T-NNN]                       gate + integrity + secrets + OWNS + state tripwire + WORKLOG freshness + ledger block
  integrity [--write-baseline --i-am-architect] [--allow g1,g2]
                                      frozen manifest (implicit core + .aw/frozen.txt) + .aw/checks.d metrics
  ratchet [--raise N --i-am-architect] test-count floor: only rises; a lowered file is reported as RATCHET-LOWERED
  doctor                              read-only environment/kit health: python, PY, TEST_CMD, PYTHONPATH, bash/WSL, LF, git
  start T-NNN                         begin a card: state fingerprint + file snapshot (OWNS + tripwire baseline)
  after-timeout T-NNN                 read-only: OWNS files changed since start -> DONE NOTHING | PARTLY | UNKNOWN
  restore T-NNN [--dry-run] [--force] copy backups/T-NNN/** back over the originals; never deletes, lists NEW files
  backup T-NNN path [path..]          copy files to .hermes/plans/backups/T-NNN/ (refuses to overwrite)
  patch FILE OLD.txt NEW.txt          assert-once replace: OLD must occur exactly once; keeps each line's ending
  report                              .hermes/plans/REPORT_latest.md (<=60 lines): kit, next id, queue, doctor
  ask "text"                          one question: questions/Q-<card>-n.md in a card, else Q-NNN in QUESTIONS.md (cannot forge ANSWER/## lines)
  answer Q-NNN "text"                 append the author/architect answer line
  next-id [T|CHK|SPEC|AUD|F|P|Q|D|M|W|PH]   next free id from the union of every register, card and gate output
  card-lint CARD|ID [--strict]        card check, a SUBSET of docs/CARD_LINT_RULES.md (docs/HONEST_LIMITS.md); last line CARD-LINT OK|FAIL
  dry-run CARD|ID                     run the card's own command rows in a scratch copy of the root; gate_output/<ID>.dryrun.txt (line 1: ROWS sha=)
  queue-check QUEUE.md                Chain line grammar + card files + ran= arithmetic + OWNS overlap
  modules                             validate the MODULES.md registry: ids, deps, cycles, waves, one owner per file
  improve                             read-only self-improve check: open/ignored F-NNN, repeated topics, proposals not VERIFIED
Exit codes: 0 ok, 1 check failed, 2 usage/config error. Every error names its fix.
Secrets: findings print FILE:LINE and the rule name, NEVER the matched text.
"""
from __future__ import annotations
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; PLANS = ROOT / ".hermes/plans"; AW = ROOT / ".aw"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "backups", "kit_stage", ".pytest_cache", ".ruff_cache", ".mypy_cache", "dist", "build", "target", "site-packages", "graphify-out", "rtk"}   # S-187 (AUD-41, AUD-57): graphify/rtk rewrite git-ignored caches on every query
SNAP_SKIP_ROOT = ("graphify-out/", "rtk/")  # S-34 (2.9.5): root tool caches leave the OWNS fingerprint (snap), never the secret scan (walk/files)
MAX_SCAN = 2_000_000
# E3: implicit frozen core - always in the manifest, a worker edit shows as FROZEN-CHANGED.
CORE = ("tools/*", ".aw/frozen.txt", ".aw/secrets_allow.txt", ".aw/checks.d/**", ".hermes/prompts/*",
        "AGENTS.md", ".hermes/plans/TASK_CARD.template.md")
# E4: state files whose fingerprint `start` records and `audit T-NNN` re-checks (LAW-9).
STATE = ("ratchet.json", "baseline.json", "frozen.txt", "secrets_allow.txt", "test_shape.json"); ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,39}$")
def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
def die(msg: str, code: int = 2) -> None:
    print(msg); sys.exit(code)
def to_int(v) -> int:
    try: return int(v)
    except (TypeError, ValueError): return 0
def read_env(keys: dict[str, str] | None = None) -> dict[str, str]:
    out = dict(keys or {}); p = ROOT / "tools/kit.env"
    if not p.is_file(): return out
    try: txt = rtext(p)
    except OSError: return out
    for ln in txt.replace("\r\n", "\n").split("\n"):
        if ln.strip() and not ln.lstrip().startswith("#") and "=" in ln: k, v = ln.split("=", 1); out[k.strip()] = v.strip()
    return out
def cfg() -> dict[str, str]:
    if not (ROOT / "tools/kit.env").is_file():
        die("tools/kit.env missing -> run `python3 init_project.py <this dir> --name <Project>` to install it", 2)
    c = read_env()
    for k in ("TIMEOUT_S", "WORKLOG_STALE_S"):
        if c.get(k) is not None:
            try: int(c[k])
            except ValueError: die(f"tools/kit.env: {k}={c[k]!r} is not an integer -> fix it (e.g. {k}=900)", 2)
    for k, dflt in (("COUNT_REGEX", r"(\d+) passed"), ("FAIL_REGEX", r"$^")):
        try: rx = re.compile(c.get(k) or dflt)
        except re.error as e: die(f"GATE FAIL reason=bad-{k}\ntools/kit.env: {k} is not a valid regex ({e}) -> fix it, e.g. COUNT_REGEX=(\\d+) passed", 2)
        if k == "COUNT_REGEX" and rx.groups < 1: die("tools/kit.env: COUNT_REGEX needs one capture group -> e.g. COUNT_REGEX=(\\d+) passed", 2)
    return c
def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()
def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
sys.path.insert(0, str(Path(__file__).resolve().parent))   # -I does not put the script dir on sys.path (S-14: the card grammar is tools/cardlint.py)
from cardlint import rtext, matches, find_bash, card_owns, card_path, parse_card, lint_card, dry_run, DEFAULT_ALWAYS, _cells, _sec_lines, _overlap, _owns_cell
import questions; import testshape; import redproof  # S-321: the accepted shape of the tests; S-324: the RED proof


def _fresh(p: Path) -> None:
    """A file written a millisecond ago can still stat with its OLD size on Windows: force a re-stat, never a write."""
    try:
        p.stat()
    except OSError:
        pass


def jload(p: Path, default):
    _fresh(p)
    try: return json.loads(rtext(p))
    except (OSError, ValueError): return default
def write_utf8(p: Path, text: str) -> None:
    """Atomic, LF-only, mode-preserving: a crashed/parallel run must never leave a half-written register."""
    p.parent.mkdir(parents=True, exist_ok=True); tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))  # bytes: no CRLF translation on Windows
    try:
        if p.exists(): os.chmod(tmp, p.stat().st_mode)  # keep the exec bit of a rewritten script
    except OSError:
        pass
    os.replace(tmp, p)
def jsave(p: Path, obj) -> None:
    write_utf8(p, json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
def append_log(text: str) -> None:
    p = AW / "baseline.log"; p.parent.mkdir(parents=True, exist_ok=True); head = ""
    if p.is_file():
        b = p.read_bytes()
        if b and not b.endswith(b"\n"): head = "\n"
    with p.open("ab") as f: f.write((head + text).encode("utf-8"))
def walk(links: bool = False):
    stack = [str(ROOT)]; ln = len(str(ROOT)) + 1
    while stack:
        d = stack.pop()
        try: entries = list(os.scandir(d))
        except OSError: continue
        for e in entries:
            try: is_dir = e.is_dir(follow_symlinks=False)
            except OSError: continue
            if is_dir:
                if e.name not in SKIP_DIRS: stack.append(e.path)
                continue
            yield Path(e.path), e.path[ln:].replace(os.sep, "/")
def files():
    return walk(False)
def snap() -> dict:
    out: dict[str, list] = {}
    for p, rel in walk(True):
        if rel.startswith(SNAP_SKIP_ROOT): continue
        try: st = p.lstat()
        except OSError: continue
        out[rel] = [st.st_size, st.st_mtime_ns]
    return out
def chk_id(v: str) -> str:
    if not ID_RE.match(v or ""):
        die(f"invalid id {v!r} -> ids look like T-001, CHK-003, SPEC-002, W-12 (letters, digits, '.', '-', '_'; no path separators)", 2)
    return v
def argp(args: list[str], booleans: tuple[str, ...] = (), valued: tuple[str, ...] = ()):
    pos: list[str] = []; fl: set[str] = set(); kv: dict[str, str] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"): fl.add("--help")
        elif a in booleans: fl.add(a)
        elif a in valued:
            if i + 1 >= len(args): die(f"{a} needs a value -> e.g. {a} 5", 2)
            kv[a] = args[i + 1]; i += 1
        elif a.startswith("-") and a not in ("-", "--"): die(f"unknown flag {a} -> see `aw.py --help`", 2)
        else: pos.append(a)
        i += 1
    return pos, fl, kv
# ---------------------------------------------------------------- gate
def gate_file(label: str | None) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", (label or "gate")).lstrip(".") or "gate"; return PLANS / "gate_output" / f"{name}.txt"
def floor_now() -> tuple[int, int]:
    rat = to_int(jload(AW / "ratchet.json", {}).get("min_tests", 0)); base = to_int(jload(AW / "baseline.json", {}).get("floor", 0))
    return max(rat, base), base
def run_gate(label: str | None, c: dict[str, str]) -> tuple[bool, str, int, int]:
    cmd = c.get("TEST_CMD", "")
    if not cmd: die("tools/kit.env: TEST_CMD is empty -> set the ONE command that runs your suite (e.g. TEST_CMD=python3 -m pytest -q)", 2)
    cwd = ROOT / c.get("TEST_DIR", ".")
    if not cwd.is_dir(): die(f"TEST_DIR={c.get('TEST_DIR')!r} is not a directory under {ROOT} -> fix tools/kit.env", 2)
    try:
        out, code = testshape.suite_run(cmd, cwd, to_int(c.get("TIMEOUT_S", "900")), _clean_env())   # S-323: the limit ends the tree
    except subprocess.TimeoutExpired: out, code = "TIMEOUT", 124
    except OSError as e: out, code = f"cannot run TEST_CMD: {e}", 127
    floor, _ = floor_now(); count = 0
    try:
        ms = list(re.finditer(c.get("COUNT_REGEX") or r"(\d+) passed", out))
        if ms and not re.search(r"(?<!\w)-\Z", out[:ms[-1].start(1)]): count = to_int(ms[-1][1])   # S-323: `-5 passed` counts nothing
    except (ValueError, IndexError, re.error): count = 0
    try: red = bool(re.search(c.get("FAIL_REGEX") or r"$^", out))
    except re.error: red = False
    reasons = []
    if code != 0: reasons.append(f"exit={code}")
    if red: reasons.append("failure-pattern")
    if count == 0: reasons.append("no-count-parsed")
    elif count < floor: reasons.append(f"count<{floor}")
    sk = testshape.skips(out, AW / "test_shape.json", count, reasons); ok = not reasons; tail = "\n".join(out.strip().splitlines()[-20:]); f = gate_file(label); f.parent.mkdir(parents=True, exist_ok=True)
    write_utf8(f, f"$ {cmd}\n(cwd={c.get('TEST_DIR', '.')}) {now()}\n{testshape.state(ROOT, AW / 'test_shape.json')}\n{sk}\n{tail}\n")  # S-322, S-340
    if not ok:   # S-90: every red run keeps its own copy in gate_output/fail/ (never beside <name>.txt: flow.py/learn.py glob gate_output/*.txt)
        fd = f.parent / "fail"; fd.mkdir(exist_ok=True); b0 = f"{f.stem}.{time.strftime('%Y%m%dT%H%M%S')}"
        for k in range(1, 10000):
            try:
                with open(fd / (b0 + ("" if k == 1 else f"-{k}") + ".txt"), "xb") as h: h.write(f.read_bytes())   # "x": an existing copy is never rewritten
                break
            except FileExistsError: pass
    line = f"GATE {'OK' if ok else 'FAIL'} count={count} min={floor}" + ("" if ok else " reason=" + ",".join(reasons))
    return ok, line, count, floor
def cmd_gate(pos, fl, kv) -> int:
    if len(pos) > 1: die("usage: aw.py gate [label] -> the label names gate_output/<label>.txt", 2)
    label = pos[0] if pos else None; ok, line, _, _ = run_gate(label, cfg()); print(line + testshape.shown(gate_file(label)))
    if not ok:
        gf = gate_file(label)
        tail = rtext(gf).splitlines()[-20:] if gf.is_file() else ["(no gate file)"]
        print("\n".join(tail))
    return 0 if ok else 1
def cmd_ratchet(pos, fl, kv) -> int:
    p = AW / "ratchet.json"; cur = to_int(jload(p, {}).get("min_tests", 0))
    if "--raise" in kv:
        if "--i-am-architect" not in fl:
            die("ratchet --raise is architect-only -> add --i-am-architect (LAW-9: the worker never moves the floor)", 2)
        try: n = int(kv["--raise"])
        except ValueError: die(f"--raise needs an integer, got {kv['--raise']!r} -> e.g. ratchet --raise 602 --i-am-architect", 2)
        if n < cur: die(f"REFUSED: floor only rises ({cur} -> {n}) -> to lower it, delete .aw/baseline.json first (architect act, logged)", 1)
        jsave(AW / "test_shape.json", testshape.accepted(ROOT, now(), AW / "test_shape.json", PLANS / "gate_output", n))  # S-321: the raise accepts the tests as they stand, an equal floor too
        jsave(p, {"min_tests": n}); base = jload(AW / "baseline.json", {})
        if to_int(base.get("version", 1)) >= 2:  # E5: the shadow floor follows the architect, never falls below the raise
            base["floor"] = max(to_int(base.get("floor", 0)), n); jsave(AW / "baseline.json", base)
        append_log(f"{now()} ratchet {cur}->{n}\n"); cur = n
    print(f"RATCHET min_tests={cur}"); return 0
# ---------------------------------------------------------------- integrity
def metrics() -> tuple[dict[str, int], dict[str, int], list[str]]:
    m: dict[str, int] = {}; z: dict[str, int] = {}; errs: list[str] = []
    d = AW / "checks.d"; bash = None
    for s in sorted(d.glob("*")) if d.is_dir() else []:
        if s.name.startswith(("README", ".")) or not s.is_file() or s.suffix not in (".py", ".sh"):
            continue  # only *.py / *.sh run; "*.disabled" and docs are ignored
        if s.suffix == ".py": runner = [sys.executable, "-I", "-B", str(s)]
        else:
            bash = bash or find_bash()
            if not bash:
                errs.append(f"{s.name}: no bash (set AW_BASH or install git-bash)")
                continue
            runner = [bash, str(s)]
        try:
            r = subprocess.run(runner, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=600, env=_clean_env())
        except (OSError, subprocess.SubprocessError) as e:
            errs.append(f"{s.name}: {type(e).__name__}")
            continue
        if r.returncode != 0: errs.append(f"{s.name}: exit {r.returncode}")
        for ln in (r.stdout or "").splitlines():
            t = ln.split()
            if len(t) == 3 and t[0] in ("METRIC", "ZERO") and t[2].lstrip("-").isdigit():
                (m if t[0] == "METRIC" else z)[f"{s.stem}.{t[1]}"] = int(t[2])
    return m, z, errs
def frozen_globs() -> list[str]:
    fz = AW / "frozen.txt"
    if not fz.is_file(): return []
    return [ln.strip() for ln in rtext(fz).splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
def is_core(rel: str) -> bool:
    return matches(rel, CORE)
def manifest() -> dict[str, str]:
    globs = frozen_globs(); out: dict[str, str] = {}
    for p, rel in files():
        if not (is_core(rel) or matches(rel, globs)): continue
        try: out[rel] = sha(p.read_bytes())
        except OSError: continue
    return out
def cmd_integrity(pos, fl, kv) -> int:
    return _integrity(fl, kv)[0]
def _integrity(fl, kv) -> tuple[int, str]:
    man = manifest(); m, z, errs = metrics(); bp = AW / "baseline.json"
    allow: list[str] = []
    if "--allow" in kv: allow = [x.strip() for x in kv["--allow"].split(",") if x.strip()]
    user = sum(1 for k in man if not is_core(k)); core = len(man) - user
    if "--write-baseline" in fl:
        if "--i-am-architect" not in fl: die("--write-baseline is architect-only -> add --i-am-architect (LAW-9)", 2)
        old = jload(bp, {}); ceil = {k: min(v, old.get("ceilings", {}).get(k, v)) for k, v in m.items()}
        rat = to_int(jload(AW / "ratchet.json", {}).get("min_tests", 0)); oldfloor = to_int(old.get("floor", 0)) if to_int(old.get("version", 1)) >= 2 else 0
        floor = max(rat, oldfloor)
        if rat < oldfloor:
            print(f"WARN ratchet.json min_tests={rat} < recorded floor {oldfloor} -> the baseline keeps {oldfloor} (only the architect raises it)")
        jsave(bp, {"version": 2, "ceilings": ceil, "manifest": man, "floor": floor})
        append_log(f"{now()} baseline files={user} core={core} metrics={len(ceil)} floor={floor}\n")
        msg = f"BASELINE WRITTEN files={user} metrics={len(ceil)} core={core} floor={floor} (record it in AUDIT_LEDGER)"; print(msg)
        return 0, msg
    if not bp.is_file():
        msg = "INTEGRITY UNMEASURED no .aw/baseline.json (architect: integrity --write-baseline --i-am-architect)"; print(msg)
        return 0, msg
    base = jload(bp, {}); legacy = to_int(base.get("version", 1)) < 2; bad: list[str] = [f"ZERO {k}={v}" for k, v in z.items() if v]
    for k, v in m.items():
        ceil = base.get("ceilings", {}).get(k)
        if ceil is None: bad.append(f"NEW-METRIC {k}={v} (not in baseline)")
        elif v > ceil: bad.append(f"METRIC {k}={v} > ceiling {ceil}")
    bad += [f"MISSING-METRIC {k}" for k in base.get("ceilings", {}) if k not in m]; bman = base.get("manifest", {})
    if legacy:  # a v1 baseline never recorded the implicit core: show it, do not fail on it (upgrade path)
        changed = [k for k in sorted(set(man) & set(bman)) if man.get(k) != bman.get(k) and not matches(k, allow)]
        if any(is_core(k) for k in man if k not in bman):
            print("WARN core files not in a v1 baseline -> architect: integrity --write-baseline --i-am-architect (E3 protection starts there)")
    else:
        changed = [k for k in sorted(set(man) | set(bman)) if man.get(k) != bman.get(k) and not matches(k, allow)]
        rat = to_int(jload(AW / "ratchet.json", {}).get("min_tests", 0))
        if rat < to_int(base.get("floor", 0)):
            bad.append(f"RATCHET-LOWERED min_tests={rat} < baseline floor {base.get('floor')} (LAW-9: only the architect raises it)")
    bad += [f"FROZEN-CHANGED {k}" for k in changed]; bad += [f"CHECK-ERROR {e}" for e in errs]
    if bad:
        msg = f"INTEGRITY FAIL {len(bad)}: " + "; ".join(bad[:6]) + (" ..." if len(bad) > 6 else ""); print(msg)
        for b in bad[:12]: print("   ", b)
        return 1, msg
    msg = f"INTEGRITY OK frozen={user} metrics={len(m)} core={core}"; print(msg)
    return 0, msg
# ---------------------------------------------------------------- secrets / owns / tripwire / ledger
SECRET_RULES = [
    ("openai-style-key", re.compile(r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt])|(?<=[\[;0-9]m)|(?<=%[0-9A-Fa-f]{2})|(?<=\\x[0-9A-Fa-f]{2})|(?<=\\u[0-9A-Fa-f]{4}))sk-[A-Za-z0-9_-]{20,}")),
    ("bearer-token", re.compile(r"[Bb]earer\s+[A-Za-z0-9._~+/-]{20,}")),
    ("aws-key-id", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("slack-token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("stripe-key", re.compile(r"[sr]k_(live|test)_[A-Za-z0-9]{16,}")),
    ("google-api-key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("npm-token", re.compile(r"npm_[A-Za-z0-9]{36}")),
    ("pypi-token", re.compile(r"pypi-[A-Za-z0-9_-]{20,}")),
    ("telegram-bot-token", re.compile(r"[0-9]{8,10}:[A-Za-z0-9_-]{35}")),
    ("azure-account-key", re.compile(r"AccountKey=[A-Za-z0-9+/=]{40,}")),
]; SECRET_NAMES = ("auth.json", ".env", "*.pem", "*.key", "id_rsa", "credentials.json")
# E4: files the TOOLS write by themselves during a card. Everything else under .aw/ is a card change (E6).
GENERATED = (".aw/task-start", ".aw/ledger.json")
def live_files(c: dict[str, str]) -> tuple[list[str], list[str]]:  # S-280: kit.env LIVE_FILES = files that move by themselves -> (exact project files, entries refused by name)
    names = [v.strip() for v in c.get("LIVE_FILES", "").split(",") if v.strip()]; bad = [x for x in names if re.search(r"[*?\[\\]|^[A-Za-z]:", x) or {"", ".", ".."} & set(x.split("/")) or x.split("/")[0].casefold() in (".aw", ".hermes", "tools", "tests") or (ROOT / x).is_dir()]; return [x for x in names if x not in bad], bad
def secrets_scan(start: dict | None = None, end: dict | None = None) -> tuple[int, list[str], list[str]]:  # S-280: start/end = a card's file snapshots; a hit in an unmoved file is OLD
    def same(rel: str) -> bool:  # now (and at the window end) equals the START snapshot, never the current one
        w = (start or {}).get(rel); q = ROOT / rel; st = q.lstat() if q.exists() else None; return bool(start) and (end is None or end.get(rel) == w) and w == ([st.st_size, st.st_mtime_ns] if st else None)
    ap = AW / "secrets_allow.txt"; allow = [ln.strip() for ln in rtext(ap).splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")] if ap.is_file() else []
    by_line = {a for a in allow if re.search(r":\d+$", a)}; by_path = [a for a in allow if a not in by_line]
    gi = [ln.strip() for ln in rtext(ROOT / ".gitignore").splitlines()] if (ROOT / ".gitignore").is_file() else []; bad: list[str] = []; old: list[str] = []
    for p, rel in files():
        if matches(rel, by_path) or rel.startswith(".aw/"): continue
        if p.name != ".env.example" and any(fnmatch.fnmatch(p.name, n) for n in SECRET_NAMES):
            ignored = any(fnmatch.fnmatch(p.name, g.strip("/")) or g.strip("/") == rel for g in gi if g and not g.startswith("#"))
            if ignored: print(f"   WARN FILE {rel} (secret-type name, git-ignored; contents never read)")
            else: (old if same(rel) and same(".gitignore") else bad).append(f"FILE {rel} (secret-type name, NOT in .gitignore)")
            continue
        try:
            if p.is_symlink() or p.lstat().st_size > MAX_SCAN: continue
            txt = rtext(p)
        except (OSError, UnicodeDecodeError): continue
        hits: list[str] = []  # split on \n only: str.splitlines() also splits on \f, which shifts the reported line number
        for i, ln in enumerate(txt.split("\n"), 1):
            if f"{rel}:{i}" in by_line: continue  # E2: an exact path:LINE exemption, that line only
            for name, rx in SECRET_RULES:
                if rx.search(ln): hits.append(f"{rel}:{i} rule={name}")
        (old if hits and same(rel) else bad).extend(hits)
    return len(bad), bad, old
def start_rec() -> dict:
    p = AW / "task-start"
    if not p.is_file(): return {}
    try:
        rec = json.loads(rtext(p))
        if isinstance(rec, dict): return rec
    except (OSError, ValueError): pass
    try:
        txt = rtext(p).strip(); t0 = p.stat().st_mtime
    except OSError: return {}
    return {"version": 1, "task": txt.split()[0] if txt.split() else "?", "t0": t0}
def state_now() -> dict:
    out: dict = {}
    for n in STATE:
        p = AW / n
        try: out[n] = sha(p.read_bytes()) if p.is_file() else None
        except OSError: out[n] = None
    return out
def baseline_log_size() -> int:
    try: return (AW / "baseline.log").stat().st_size
    except OSError: return 0
TSD = PLANS / "backups/task-start.d"  # S-35 (2.9.5): per-card start/end records; git-ignored (backups/), outside snap() (SKIP_DIRS)
def card_rec(tid: str, end: bool = False) -> dict:
    p = TSD / f"{tid}{'.end' if end else ''}.json"
    try: r = json.loads(rtext(p)) if p.is_file() else {}
    except (OSError, ValueError): r = {}
    return r if isinstance(r, dict) else {}
def end_rec_write(tid: str) -> None:  # the window end: written FIRST by a non-check audit, before its own gate run and RE-AUDIT append
    lp = PLANS / "AUDIT_LEDGER.md"; lb = lp.read_bytes() if lp.is_file() else b""; TSD.mkdir(parents=True, exist_ok=True)
    jsave(TSD / f"{tid}.end.json", {"version": 1, "task": tid, "files": snap(), "sha": questions.rehash(sys.modules[__name__], card_rec(tid).get("sha")), "state": state_now(), "baseline_log": baseline_log_size(),
                                    "start_t0": card_rec(tid).get("t0"), "ledger_sha": sha(lb)})
def changed_since_start(rec: dict, cur: dict | None = None):
    old = rec.get("files")
    if rec.get("version") != 2 or not isinstance(old, dict): return None
    old = {k: v for k, v in old.items() if not any(k.startswith(prefix) for prefix in SNAP_SKIP_ROOT)}
    end = None if cur is None else rec.get("end_sha"); cur = snap() if cur is None else cur; changed = [k for k, v in cur.items() if old.get(k) != v]; changed += [k for k in questions.other_bytes(sys.modules[__name__], rec, cur, end) if k not in changed]; deleted = [k for k in old if k not in cur]; return changed, deleted
def owns_check(owns: list[str], c: dict[str, str], rec: dict | None = None, cur: dict | None = None) -> tuple[str, list[str]]:
    rec = start_rec() if rec is None else rec
    if not rec: return "UNMEASURED (no .aw/task-start: run `aw.py start T-NNN` first)", []
    allowed = owns + [x for x in c.get("ALWAYS_OWNED", "").split(",") if x] + [questions.OWNED]; got = changed_since_start(rec, cur); live = live_files(c)[0]
    if got is None:  # legacy v1 marker: mtime only, deletions invisible
        t0 = rec.get("t0") or 0; ch = [rel for p, rel in files() if rel != ".aw/task-start" and p.stat().st_mtime > t0 + 0.01]
        out = [f for f in ch if not matches(f, allowed) and not f.startswith(".aw/") and f not in live]
        return (f"{len(out)} outside OWNS" if out else f"ok ({len(ch)} changed, all in OWNS)"), out
    changed, deleted = got
    # Only the state files the tool itself may move are exempt; a worker file under .aw/ (e.g. checks.d) stays visible.
    outside = [x for x in changed + deleted if not matches(x, GENERATED) and not matches(x, allowed) and (x in deleted or x not in live)  # S-280: a deleted live file counts
               and not any(x == f".aw/{n}" for n in STATE + ("baseline.log", "ledger.json"))]
    out = [x if x not in deleted else f"{x} (deleted)" for x in sorted(outside)]
    return (f"{len(out)} outside OWNS" if out else f"ok ({len(changed)} changed, {len(deleted)} deleted, all in OWNS)"), out
def tripwire(rec: dict, end: dict | None = None) -> list[str]:
    out: list[str] = []; cur = state_now() if end is None else (end.get("state") or {})
    for k, v in (rec.get("state") or {}).items():
        if cur.get(k) != v: out.append(f"ARCHITECT-STATE-CHANGED {k}")
    if to_int(rec.get("baseline_log")) != (baseline_log_size() if end is None else to_int(end.get("baseline_log"))): out.append("ARCHITECT-STATE-CHANGED .aw/baseline.log")
    return out
def ledger_tail_warn() -> str:
    lp = PLANS / "AUDIT_LEDGER.md"
    if not lp.is_file(): return ""
    heads = [ln.strip() for ln in rtext(lp).splitlines() if ln.startswith("## ")]
    if heads and not heads[-1].startswith("## 8."):
        return f"WARN ledger section 8 is not last (last is {heads[-1][:40]!r}) -> demote later '## ' headings to '### ' (backup first)"
    return ""
def ledger_append(block: str) -> str:
    lp = PLANS / "AUDIT_LEDGER.md"
    if not lp.is_file(): return "ledger missing"
    data = lp.read_bytes(); st = jload(AW / "ledger.json", {})
    if st and (len(data) < st["len"] or sha(data[: st["len"]]) != st["sha"]):
        return "LEDGER-REWRITTEN (prefix differs from last seen: append-only violated)"
    prefix = data + (b"" if data.endswith(b"\n") else b"\n"); payload = block.encode("utf-8")
    off = len(prefix); new = prefix + payload
    lp.write_bytes(new)  # the anchor advances only after the ledger write succeeded
    blocks = list(st.get("blocks") or [])
    m = re.search(r"(?m)^### RE-AUDIT .* after ([A-Za-z0-9_.-]+)[ \t]*$", block)
    blocks.append({"off": off, "len": len(payload), "task": m.group(1) if m else "", "sha": sha(payload)})
    nst = {"len": len(new), "sha": sha(new), "blocks": blocks}
    if st and "blocks" not in st: nst["legacy_end"] = off  # S-55: only an existing 2.9.5 anchor (no blocks yet) keeps the old shape-check trust for the bytes before this first recorded block, once
    elif "legacy_end" in st: nst["legacy_end"] = st["legacy_end"]
    jsave(AW / "ledger.json", nst)
    return "ok"
def own_blocks(raw: bytes, s0: int, s1: int, task: str, st: dict) -> bool:
    if not isinstance(st.get("blocks"), list): return False
    le = to_int(st.get("legacy_end")); lo = max(s0, le); seen = False
    if s0 < min(s1, le) and raw[s0:min(s1, le)].strip():  # S-55: the legacy part is shape-checked, never the bytes at or after legacy_end
        if not own_reaudit(raw[s0:min(s1, le)].decode("utf-8", "replace").lstrip("\r\n"), task): return False
        seen = True
    if s1 <= lo: return seen
    pos = lo
    for rec in sorted(st["blocks"], key=lambda r: to_int(r.get("off"))):
        off, ln = to_int(rec.get("off")), to_int(rec.get("len"))
        if off < lo or off + ln > s1 or rec.get("task") != task: continue
        if off != pos or sha(raw[off:off + ln]) != rec.get("sha"): return False
        pos = off + ln; seen = True
    return seen and pos == s1
def own_reaudit(tl: str, task: str) -> bool:  # S-36: legacy fallback only
    hd = re.compile(r"### RE-AUDIT .+ after " + re.escape(task)); ls = [x for x in tl.splitlines() if x.strip()]
    return bool(ls) and bool(hd.fullmatch(ls[0])) and all(hd.fullmatch(x) if x.startswith("#") else x.startswith(("- GATE ", "- TESTS ", "- INTEGRITY", "- secrets=", "- WARN ", "- verdict=")) for x in ls)

def cmd_audit(pos, fl, kv) -> int:
    c = cfg()
    if len(pos) > 1: die("usage: aw.py audit [T-NNN] -> one id (the card being closed)", 2)
    task = pos[0] if pos else None; chk = "--check" in fl   # --check (S-08): the acceptor's re-run, no ledger write, own gate file
    if task: chk_id(task)
    if chk and task:   # S-119 (P-22): no recorded window = unmeasurable, never the live window of another card
        cs0, ce0 = card_rec(task), card_rec(task, True)
        if not cs0 or (ce0 and ce0.get("start_t0") != cs0.get("t0")): print(f"UNMEASURABLE no recorded window for {task}"); return 1
    if task and not chk:
        if start_rec().get("task") == task: end_rec_write(task)  # S-35: only the active card's run closes its window
        else: print(f"   NOTE window kept: .aw/task-start is {start_rec().get('task')}")
    owns_env = [x for x in os.environ.get("OWNS", "").split(",") if x]; bad = 0; ok, gline, _, _ = run_gate(f"audit-{'check-' if chk else ''}{task or 'adhoc'}", c)
    print(gline); bad += 0 if ok else 1; irc, iline = _integrity(set(), {}); bad += irc
    if "UNMEASURED" in iline:   # no baseline = nothing to compare against: a PASS here would be a silent skip
        print("INTEGRITY-FAIL no baseline -> a card audit needs one: python3 -I -B tools/aw.py integrity --write-baseline --i-am-architect")
        bad += 1
    lgk = ".hermes/plans/AUDIT_LEDGER.md"; cs = card_rec(task) if chk and task else {}; ce = card_rec(task, True) if cs else {}; rec = cs or start_rec()
    win = bool(cs.get("t0")) and ce.get("start_t0") == cs.get("t0") and isinstance(ce.get("files"), dict)  # S-35: --check judges start -> end
    rec = dict(rec, end_sha=ce.get("sha")) if win else rec; mine = questions.unmoved(sys.modules[__name__], rec) if task and rec.get("task") == task and rec.get("version") == 2 else None  # S-280: only a card's own start record can call a hit OLD
    sn, sl, so = secrets_scan(mine, ce["files"] if win else None); print(f"SECRETS {'OK' if not sn else 'FAIL ' + str(sn)} (names/lines only, never contents)")
    for x in sl[:10]: print("   ", x)
    if so: print(f"SECRETS OLD {len(so)} (file unchanged since the start of {task}: printed, no FAIL)", *so[:10], sep="\n    OLD ")
    live, blive = live_files(c); bad += (1 if sn else 0) + (1 if blive else 0)
    for x in live + blive: print(f"LIVE {x}" if x in live else f"LIVE-FILES-BAD {x!r} -> exact relative file paths only: no wildcard, folder, '..', .aw/ .hermes/ tools/ tests/")
    ostat, out = owns_check(owns_env, c, rec, ce["files"] if win else None)
    if task and lgk in out:   # S-36 + S-40: the exemption trusts exactly the tool-recorded block bytes, never an imitated shape
        s0 = to_int(((rec or {}).get("files") or {}).get(lgk, [-1])[0]); raw = (PLANS / "AUDIT_LEDGER.md").read_bytes(); s1 = to_int(ce["files"].get(lgk, [-1])[0]) if win else len(raw)
        tl = raw[s0:s1].decode("utf-8", "replace").lstrip("\r\n") if 0 <= s0 <= s1 <= len(raw) else ""
        st40 = jload(AW / "ledger.json", {}); legacy40 = "blocks" not in st40
        if legacy40 or (s0 < min(s1, to_int(st40.get("legacy_end"))) and raw[s0:min(s1, to_int(st40.get("legacy_end")))].strip()): print("   NOTE legacy ledger anchor: no block records; shape check only (AUD-63)")
        proven40 = own_reaudit(tl, task) if legacy40 else own_blocks(raw, s0, s1, task, st40)
        if (sha(raw[:s1]) == ce.get("ledger_sha") if win else st40.get("sha") == sha(raw)) and proven40:
            out = [x for x in out if x != lgk]; ostat = f"{len(out)} outside OWNS" if out else f"ok (AUDIT_LEDGER.md: RE-AUDIT blocks of {task} only{', --check' if chk else ''})"
    if task and (not rec or rec.get("task") != task):  # a card audit without its own marker is unmeasurable
        print(f"   NOTE .aw/task-start is {rec.get('task')!r}, not {task!r} -> run `aw.py start {task}` at the card start"); out = out + ["OWNS UNMEASURED (task-start mismatch)"]
    elif task: out = out + questions.copy_audit(sys.modules[__name__], task, rec)   # S-326
    if task and rec.get("card") and rec.get("task") == task:  # S-55: only the audited card's own record
        cp = card_path(task)
        if not cp.is_file() or sha(cp.read_bytes()) != rec.get("card"):
            print(f"CARD-CHANGED {cp} -> deliberate card edit is the architect's order: `aw.py start {task} --fresh --i-am-architect`")
            out = out + [f"CARD-CHANGED {cp}"]
    if task:
        co = card_owns(task)
        if co:
            c_missing = [x for x in co if x not in owns_env]; c_extra = [x for x in owns_env if x not in co]
            if c_missing or c_extra:
                print(f"OWNS-DECLARED differs from the card: missing_from_env={c_missing} not_in_card={c_extra}")
                out = out + ["OWNS-DECLARED (the card is the closed list; the env may not widen it)"]
    if chk and task and not win: print(f"   NOTE no valid end snapshot for {task} -> judged start -> now" if cs else f"   NOTE legacy: no per-card snapshot for {task}")
    print("OWNS", ostat)
    for x in out[:10]: print("    OUT", x)
    if win:  # S-35 + S-42a: end -> now is shown, never judged; tool-made POST noise is not signal
        g = changed_since_start({"version": 2, "files": ce["files"]}) or ([], []); post = []; sn2 = state_now()
        raw_post = (ROOT / lgk).read_bytes(); st_post = jload(AW / "ledger.json", {})
        for x in sorted(g[0] + g[1]):
            if matches(x, GENERATED) or any(x == f".aw/{n}" for n in STATE): continue
            if x in (f".hermes/plans/gate_output/audit-{task}.txt", f".hermes/plans/gate_output/audit-check-{task}.txt"): continue
            if x == lgk:
                s1 = to_int(ce["files"].get(lgk, [-1])[0]); tl = raw_post[s1:].decode("utf-8", "replace").lstrip("\r\n")
                own = own_blocks(raw_post, s1, len(raw_post), task, st_post) if "blocks" in st_post else own_reaudit(tl, task)
                if own: continue
            post.append(x)
        print(f"POST {len(post)} changed after the end snapshot of {task} (not judged)")
        for x in post[:10]: print("    POST", x + (" (deleted)" if x in g[1] else ""))
        for x in [k for k, v in (ce.get("state") or {}).items() if sn2.get(k) != v]: print("    POST-STATE", x)
    bad += 1 if out else 0; sline = fresh = ""
    if task:
        if rec.get("fresh") and rec.get("task") == task: fresh = f"WARN FRESH-START {task} {rec['fresh']}"; print(fresh)  # S-335
        ch = tripwire(rec, ce if win else None)
        if not (rec.get("state") or {}):
            sline = "state=UNMEASURED (legacy task-start: no fingerprint)"; print("STATE " + sline)
        else:
            print(f"STATE {'ok' if not ch else 'CHANGED (' + str(len(ch)) + ')'}")
            for x in ch: print("    ", x)
            bad += 1 if ch else 0; sline = f"state={'OK' if not ch else 'CHANGED ' + ','.join(ch)[:120]}"
    weak = testshape.audit(ROOT, AW / "test_shape.json", TSD, rec if task else {})  # S-321: weaker than accepted and not declared = FAIL
    if weak: bad += 1; sline += f" tests=WEAKER:{weak}"
    if task and redproof.audit(task, card_path(task), rec): bad += 1; sline += " red=FAIL"   # S-324
    wl, go = PLANS / "WORKLOG.md", PLANS / "gate_output"; warn = ""
    if wl.is_file() and go.is_dir():
        newest = max((f.stat().st_mtime for f in go.glob("*.txt") if not f.name.startswith("audit-")), default=0)
        if newest and newest - wl.stat().st_mtime > to_int(c.get("WORKLOG_STALE_S", "1800")):
            warn = "WARN WORKLOG older than newest gate_output (missing entry?)"; print(warn)
    lw = ledger_tail_warn()
    if lw: print(lw)
    if task and not chk:
        blk = (f"\n### RE-AUDIT {now()} after {task}\n- {gline}\n- {testshape.state(ROOT, AW / 'test_shape.json')}\n- {iline}\n- secrets={'OK' if not sn else 'FAIL'} owns={ostat} {sline}".rstrip()
               + "".join(f"\n- {w}" for w in (fresh, warn) if w) + f"\n- verdict={'PASS' if not bad else 'FAIL'}\n")
        r = ledger_append(blk); print("LEDGER", r); bad += 0 if r == "ok" else 1
    print("AUDIT " + ("PASS" if not bad else f"FAIL ({bad})")); return 1 if bad else 0
# ---------------------------------------------------------------- worker + architect helpers
def restart_report(rec: dict, tid: str) -> None:  # S-280: a RESTART keeps the first snapshot, so name what already moved
    lg = PLANS / "AUDIT_LEDGER.md"; k = ".hermes/plans/AUDIT_LEDGER.md"; out = owns_check(card_owns(tid), read_env(), rec)[1] if isinstance(rec.get("files"), dict) else []
    if k in out and own_blocks(lg.read_bytes(), to_int(rec["files"].get(k, [-1])[0]), lg.stat().st_size, tid, jload(AW / "ledger.json", {})): out.remove(k)
    if moved := tripwire(rec) + out: print(f"  MOVED since the first start: {len(moved)} -> the audit will FAIL on these; `start {tid} --fresh --i-am-architect` only on the architect's order", *moved[:10], sep="\n    MOVED ")
def cmd_start(pos, fl, kv) -> int:
    if not pos: die("usage: aw.py start T-NNN [--fresh --i-am-architect] -> run it as the FIRST step of a card", 2)
    tid = chk_id(pos[0]); prior = card_rec(tid); fresh = "--fresh" in fl
    if prior and fresh and "--i-am-architect" not in fl: die(f"START REFUSED: {tid} has a start record; --fresh is the architect's order -> `aw.py start {tid} --fresh --i-am-architect`", 2)  # S-335
    if prior and not fresh:  # S-41: a plain restart never rebaselines away earlier out-of-OWNS writes
        rec = prior; S = prior.get("files") or snap(); headline = f"RESTART {tid} (the first start stands; only the architect re-baselines)"
        TSD.mkdir(parents=True, exist_ok=True); jsave(TSD / f"{tid}.end.json", {})  # S-55: work after a restart is judged again, not POST
    else:
        S = snap(); rec = {"version": 2, "task": tid, "t0": now(), "state": state_now(), "baseline_log": baseline_log_size(), "files": S, **({"fresh": now()} if prior else {})}; cp = card_path(tid)
        if cp.is_file(): rec["card"] = sha(cp.read_bytes()); rec["test_change"] = testshape.declared_in(rtext(cp))
        rec["sha"] = questions.hashes(sys.modules[__name__], tid, S); questions.keep_copy(sys.modules[__name__], tid, rec); TSD.mkdir(parents=True, exist_ok=True); jsave(TSD / f"{tid}.json", rec); jsave(TSD / f"{tid}.end.json", {})
        headline = f"START {tid}"
    jsave(AW / "task-start", rec); print(headline); print(f"  fingerprint: {len(S)} files, {len(rec.get('state') or {})} state file(s) -> last row: OWNS='{','.join(card_owns(tid))}' bash tools/re_audit.sh {tid} re-checks them")
    if prior and not fresh: restart_report(rec, tid)
    return 0
def cmd_backup(pos, fl, kv) -> int:
    if len(pos) < 2: die("usage: aw.py backup T-NNN path [path..] -> list every file the card will change", 2)
    tid = chk_id(pos[0])
    for a in pos[1:]:
        src = (ROOT / a).resolve()
        if not src.is_file() or ROOT not in src.parents: die(f"backup: not a file inside the project: {a} -> pass a project-relative path", 1)
        dst = PLANS / "backups" / tid / src.relative_to(ROOT)
        if dst.exists():
            die(f"backup: refuses to overwrite backups/{tid}/{src.relative_to(ROOT).as_posix()} -> same card ran before: use `aw.py restore {tid}` or a new card id", 1)
        dst.parent.mkdir(parents=True, exist_ok=True); b = src.read_bytes(); dst.write_bytes(b)
        print(f"BACKUP {a} sha256={sha(b)[:12]}")
    return 0
def cmd_restore(pos, fl, kv) -> int:
    if not pos: die("usage: aw.py restore T-NNN [--dry-run] [--force] -> run it after a FAIL, before the next card", 2)
    tid = chk_id(pos[0]); src_dir = PLANS / "backups" / tid
    if not src_dir.is_dir():
        die(f"RESTORE REFUSED: no backups/{tid}/ (nothing was backed up, or the card never ran) -> use git: `git status --short`, `git checkout -- <path>`", 1)
    rec = start_rec()
    if rec.get("task") and rec.get("task") != tid and "--force" not in fl:
        die(f"RESTORE REFUSED: backups/{tid}/ was taken for {tid}, .aw/task-start now says {rec.get('task')} -> "
            "review with --dry-run, then add --force (restore never deletes)", 1)
    dry = "--dry-run" in fl
    if rec.get("task") == tid:
        got = changed_since_start(rec)
        if got:
            for rel in sorted(got[0]):
                if not (src_dir / rel).is_file() and not matches(rel, GENERATED):
                    print(f"NOT-RESTORED-NEW {rel} (a file this card created; move it to _to_delete/ by hand - restore never deletes)")
    n = 0
    for p in sorted(src_dir.rglob("*")):
        if not p.is_file(): continue
        rel = p.relative_to(src_dir); dst = ROOT / rel
        try: same = dst.is_file() and dst.read_bytes() == p.read_bytes()
        except OSError: same = False
        if dry: print(f"RESTORE would-{'skip' if same else 'write'} {rel.as_posix()}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True); dst.write_bytes(p.read_bytes())
            if not same: print(f"RESTORE --write {rel.as_posix()}")
        n += 1
    print(f"RESTORE dry-run: {n} file(s) under backups/{tid}/ (nothing written)" if dry else f"RESTORED {n} file(s) from backups/{tid}/"); return 0
def _split_lines(raw: str):
    """[(content, ending)] - ending is '\\r\\n', '\\n' or '' for the last line."""
    out = []
    for chunk in re.findall(r"[^\n]*\n|[^\n]+$", raw):
        if chunk.endswith("\r\n"):
            out.append((chunk[:-2], "\r\n"))
        elif chunk.endswith("\n"):
            out.append((chunk[:-1], "\n"))
        else: out.append((chunk, ""))
    return out


def cmd_patch(pos, fl, kv) -> int:
    if len(pos) != 3:
        die("usage: aw.py patch FILE OLD.txt NEW.txt -> OLD must occur exactly once in FILE", 2)
    f = (Path.cwd() / pos[0]).resolve() if not Path(pos[0]).is_absolute() else Path(pos[0]).resolve()
    if f != ROOT and ROOT not in f.parents:
        print(f"PATCH REFUSED: {pos[0]} is outside the project root {ROOT} -> patch only files inside the project")
        return 1
    if not f.is_file():
        print(f"PATCH REFUSED: {pos[0]} is not a file -> create it with a quoted heredoc first (LAW-4)")
        return 1
    try:
        old = rtext(Path(pos[1])).replace("\r\n", "\n"); new = rtext(Path(pos[2])).replace("\r\n", "\n"); rawf = f.read_bytes()
        raw = rawf.decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"PATCH REFUSED: cannot read the file or OLD/NEW ({type(e).__name__}) -> write both texts with a quoted heredoc first")
        return 1
    if not old:
        print("PATCH REFUSED: OLD is empty (need exactly 1 occurrence); nothing written")
        return 1
    lines = _split_lines(raw); ol = old.split("\n")
    if ol and ol[-1] == "":
        ol = ol[:-1]          # OLD ends with a newline: compare content only, endings stay the file's own
    nl = new.split("\n")
    if nl and nl[-1] == "":
        nl = nl[:-1]
    if not ol:
        print("PATCH REFUSED: OLD is empty (need exactly 1 occurrence); nothing written")
        return 1
    hits = [i for i in range(len(lines) - len(ol) + 1) if [c for c, _e in lines[i:i + len(ol)]] == ol]
    if len(hits) != 1:
        print(f"PATCH REFUSED: OLD occurs {len(hits)} times (need exactly 1); nothing written")
        print("  -> re-read the file and copy the anchor byte-for-byte (it must be unique), then retry")
        return 1
    i0 = hits[0]; span = lines[i0:i0 + len(ol)]; endings = [e for _c, e in span] or [lines[i0][1]]
    nle = "\r\n" if b"\r\n" in rawf else "\n"; repl = [(c, endings[min(n, len(endings) - 1)]) for n, c in enumerate(nl)]
    repl = [(c, e or nle) for c, e in repl[:-1]] + repl[-1:]  # only the block's last line may lack an ending (EOF): an inner one would glue two lines
    lines = lines[:i0] + repl + lines[i0 + len(ol):]; f.write_bytes("".join(c + e for c, e in lines).encode("utf-8"))
    print("PATCH OK %s (line endings kept: %s)" % (f, "CRLF" if b"\r\n" in rawf else "LF"))
    return 0


def _oneline(text: str) -> str:
    t = re.sub(r"\s+", " ", (text or "").replace("\r", " ")).strip(); return re.sub(r"(?m)(?<!^)(?=ANSWER\s+Q-\d|#{1,6}\s)", " ", t)
def next_id(kind: str = "T") -> str:
    used: set[int] = set(); rx = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(kind) + r"-(\d{1,5})(?![0-9])")
    for p, rel in files():
        # craft/example docs quote ids from other projects: never count them as used
        if p.suffix != ".md" or "template" in rel.lower() or rel.rsplit("/", 1)[-1] in ("GUIDE.md", "PLAYBOOK.md", "CARD_PATTERNS.md", "START_BLOCKS.md"):
            continue
        if not (rel.startswith(".hermes/plans/") or rel == "AGENTS.md"): continue
        try: txt = rtext(p)
        except OSError: continue
        # S-339 (AUD-241): a line that BEGINS with the id, after list, heading, table, date or STATUS marks, is a register row, whatever follows. An id later in a line is prose.
        for line in txt.splitlines():
            m2 = re.match(r"\s*(?:(?:[-*+]|\d+\.|#+|\|)\s*)?(?:\*\*)?(?:(?:\d{4}-\d{2}-\d{2}|STATUS:?(?=\s)|\|)\s*)*(?:\*\*)?(" + re.escape(kind) + r")-(\d{1,5})(?![0-9])", line)
            if m2: used.add(int(m2.group(2)))
    bdir = PLANS / "backups"
    if bdir.is_dir(): used.update(int(m.group(1)) for m in (rx.match(d.name) for d in bdir.iterdir()) if m)
    n = max(used) + 1 if used else 1; return f"{kind}-{n:02d}" if kind in ("AUD", "F", "P", "D", "M", "W", "PH") else f"{kind}-{n:03d}"
def cmd_next_id(pos, fl, kv) -> int:
    kinds = ("T", "CHK", "SPEC", "AUD", "F", "P", "Q", "D", "M", "W", "PH")
    if not pos: print("\n".join(next_id(k) for k in kinds)); return 0
    k = pos[0].upper()
    if k not in kinds: die(f"unknown id kind {pos[0]!r} -> one of {', '.join(kinds)}", 2)
    print(next_id(k)); return 0
def cmd_ask(pos, fl, kv) -> int:
    if not pos: die('usage: aw.py ask "question" (usually via worker_report.py --ask)', 2)
    if len(pos) == 1 and pos[0] in ("-h", "--help"): die('usage: aw.py ask "question" (usually via worker_report.py --ask)', 2)
    print("ASKED " + questions.ask(PLANS, str(start_rec().get("task") or ""), _oneline(" ".join(pos)), now())); return 0
def cmd_answer(pos, fl, kv) -> int:
    if len(pos) < 2: die('usage: aw.py answer Q-NNN "text" -> the architect/author answers a worker question', 2)
    if len(pos) == 2 and pos[1] in ("-h", "--help"): die('usage: aw.py answer Q-NNN "text" -> the architect/author answers a worker question', 2)
    if not re.fullmatch(r"Q-\d{3,4}|Q-(?:T|CHK|SPEC)-\d{3,5}-\d+", pos[0]): die(f"answer: {pos[0]!r} is not a question id -> `aw.py next-id Q` or see QUESTIONS.md", 2)
    qp = questions.home(PLANS, pos[0]); txt = rtext(qp) if qp else ""
    if qp is None: die(f"answer: {pos[0]} is not in .hermes/plans/QUESTIONS.md or questions/ -> run `aw.py report` for the open questions", 1)
    body = _oneline(" ".join(pos[1:]))
    if re.match(r"(?i)^(ANSWER\s+Q-\d|#{1,6}\s)", body): body = "> " + body
    with questions.locked(PLANS), qp.open("a", encoding="utf-8", newline="\n") as f:
        if txt and not txt.endswith("\n"): f.write("\n")
        f.write(f"ANSWER {pos[0]} {time.strftime('%Y-%m-%d')} {body}\n")
    print(f"ANSWERED {pos[0]}"); return 0
def open_questions() -> list[str]: return questions.open_ids(PLANS)
def queue_progress() -> str:
    qs = sorted(PLANS.glob("cards/QUEUE*.md"), key=lambda p: p.stat().st_mtime) if (PLANS / "cards").is_dir() else []
    qs = [q for q in qs if "template" not in q.name.lower()]
    if not qs: return "queue: none (no .hermes/plans/cards/QUEUE*.md)"
    q = qs[-1]; txt = rtext(q); m = re.search(r"^\s*Chain:\s*base=\d+\s*\|(.+?)\|", txt, re.M); ids = re.findall(r"\b((?:T|CHK|SPEC)-\d{3,5})\s*:", m.group(1)) if m else []
    if not ids: return f"queue: {q.name} (no Chain: line)"
    wl = PLANS / "WORKLOG.md"; wtxt = rtext(wl) if wl.is_file() else ""
    done = [i for i in ids if re.search(rf"^## {re.escape(i)} \|", wtxt, re.M)]
    return f"queue: {q.name} {len(done)}/{len(ids)} in WORKLOG, not done: {' '.join([i for i in ids if i not in done][:6]) or '-'}"
def cmd_report(pos, fl, kv) -> int:
    c = cfg(); ver = rtext(AW / "KIT_VERSION").strip() if (AW / "KIT_VERSION").is_file() else "?"
    out = [f"# REPORT_latest | {c.get('PROJECT_NAME', '?')} | {now()}",
           f"kit={ver} next-card-id={next_id('T')} ratchet min_tests={to_int(jload(AW / 'ratchet.json', {}).get('min_tests', 0))}"]
    g = PLANS / "gate_output"; last = sorted(g.glob("*.txt"), key=lambda p: p.stat().st_mtime)[-1:] if g.is_dir() else []
    out.append("last gate file: " + (f"{last[0].name} @ {time.strftime('%F %T', time.localtime(last[0].stat().st_mtime))}" if last else "none"))
    lg = PLANS / "AUDIT_LEDGER.md"
    heads = re.findall(r"^### RE-AUDIT .*$", rtext(lg), re.M)[-5:] if lg.is_file() else []
    out += ["", queue_progress(), "", "## last re-audits"] + (heads or ["(none)"]); wl = PLANS / "WORKLOG.md"
    wh = re.findall(r"^## .*$", rtext(wl), re.M)[-3:] if wl.is_file() else []
    out += ["", "## last WORKLOG entries"] + (wh or ["(none)"]); q = open_questions()
    out += ["", f"## open questions: {len(q)}"] + q[:10]; out += ["", "## file fingerprints (bytes sha256[:12])"]
    for nm in ("AUDIT_LEDGER.md", "PLAN_latest.md", "QUESTIONS.md", "WORKLOG.md"):
        p = PLANS / nm; out.append(f"{nm}: " + (f"{p.stat().st_size} {sha(p.read_bytes())[:12]}" if p.is_file() else "missing"))
    ds = doctor_checks(); bad = sum(1 for lv, _t, _m in ds if lv == "FAIL"); wrn = sum(1 for lv, _t, _m in ds if lv == "WARN")
    out += ["", f"doctor: {'PASS' if not bad else 'FAIL'} warn={wrn} fail={bad} (full: `aw.py doctor`)"]; out = out[:60]
    write_utf8(PLANS / "REPORT_latest.md", "\n".join(out) + "\n"); print(f"REPORT written ({len(out)} lines)"); return 0
def cmd_improve(pos, fl, kv) -> int:  # read-only self-improve loop check; writes nothing
    fb = PLANS / "ARCHITECT_FEEDBACK.md"; topic: dict = {}; stat: dict = {}; SW = re.compile(r"\b(OPEN|APPLIED|IGNORED|AUTOMATED|CLOSED)\b", re.I)
    for ln in (rtext(fb).splitlines() if fb.is_file() else []):
        cols = [c.strip() for c in ln[3:].split("|")]; ids = re.findall(r"\bF-\d+\b", ln); sw = SW.search(cols[-1]) if len(cols) >= 3 else None
        if not (ln.startswith("## ") and ids and sw): continue                 # templates and notes carry no status word
        s = "APPLIED" if sw.group(1).upper() == "CLOSED" else sw.group(1).upper()
        if len(cols) >= 4 and re.fullmatch(r"F-\d+", cols[1]): topic[cols[1]] = cols[2].lower(); stat[cols[1]] = s   # ## date | F-NNN | topic | STATUS
        else: stat.update({f: s for f in ids})                                  # later update: ## date | status F-014, F-015 | APPLIED
    out = [f"IMPROVE ACTION {k.lower()}-correction {f} ({topic.get(f, '?')})" for k in ("OPEN", "IGNORED") for f in stat if stat[f] == k]
    print("IMPROVE feedback " + " ".join(f"{k}={sum(1 for f in stat if stat[f] == k)}" for k in ("OPEN", "APPLIED", "IGNORED", "AUTOMATED")))
    seen: dict = {}
    for f, tp in topic.items(): seen.setdefault(tp, []).append(f)
    out += [f"IMPROVE ACTION repeated-error '{tp}' {','.join(ids)} -> a PROPOSALS row for an automatic check" for tp, ids in seen.items() if len(ids) >= 2 and tp]
    pp = PLANS / "PROPOSALS.md"; pst: dict = {}
    for ln in (rtext(pp).splitlines() if pp.is_file() else []):
        c = [x.strip() for x in ln.strip().strip("|").split("|")]
        if len(c) >= 6 and re.fullmatch(r"P-\d+", c[0]): pst[c[0]] = c[5].split()[0].upper() if c[5] else "?"
        elif not ln.startswith("|"): pst.update({m[0]: m[1].upper() for m in re.findall(r"\b(P-\d+)\s*(?:->|=>|:|=)\s*(PROPOSED|ACCEPTED|REJECTED|DONE|VERIFIED|NO_EFFECT)\b", ln, re.I)})   # later status line: `P-19 -> DONE (...)`
    ps: dict = {}
    for pid, s in pst.items(): ps.setdefault(s, []).append(pid)
    print("IMPROVE proposals " + (" ".join(f"{k}={len(v)}" for k, v in sorted(ps.items())) or "none"))
    out += [f"IMPROVE ACTION proposal {pid} accepted/done but not VERIFIED" for pid in ps.get("ACCEPTED", []) + ps.get("DONE", [])]
    print("\n".join(out)); print(f"IMPROVE open-questions={len(open_questions())}"); print("IMPROVE OK" if not out else f"IMPROVE ACTION {len(out)}"); return 0
# ---------------------------------------------------------------- card-lint (wrapper; the card grammar is tools/cardlint.py)
def cmd_card_lint(pos, fl, kv) -> int:
    if not pos: die("usage: aw.py card-lint <card.md|T-NNN> [--strict] -> bare id = .hermes/plans/cards/<ID>.md", 2)
    a = pos[0]; path = Path(a) if a.endswith(".md") else card_path(a.upper())
    if not path.is_file():
        print(f"CARD-LINT ERROR card not found: {path}"); return 2
    floor, _b = floor_now(); always = [x for x in read_env().get("ALWAYS_OWNED", DEFAULT_ALWAYS).split(",") if x]; txt = rtext(path)
    m = re.search(r"(?ms)^## DRY-RUN PROOF\s*$(.*?)(?=^## |\Z)", txt)
    mcv = read_env().get("MAX_CALL", ""); mc = int(mcv) if mcv.isdigit() else None   # S-194: no default number; unset = INFO only
    f = lint_card(path, floor, always, {"frozen": frozen_globs(), "proof": m.group(1) if m else "", "max_call": mc, "root": ROOT.as_posix()})
    for sev, rid, ln, msg in f: print(f"LINT {sev} {rid} line {ln}: {msg}")
    e = sum(1 for x in f if x[0] == "ERROR"); w = sum(1 for x in f if x[0] == "WARN"); verdict = "FAIL" if e or ("--strict" in fl and w) else "OK"; print(f"CARD-LINT {verdict} errors={e} warn={w}")
    return 0 if verdict == "OK" else 1
def cmd_dry_run(pos, fl, kv) -> int:
    if not pos: die("usage: aw.py dry-run <card.md|T-NNN> -> bare id = .hermes/plans/cards/<ID>.md", 2)
    a = pos[0]; path = Path(a) if a.endswith(".md") else card_path(a.upper())
    if not path.is_file(): print(f"DRY-RUN ERROR card not found: {path}"); return 2
    return dry_run(path, ROOT, SKIP_DIRS)   # S-187: the scratch copy skips every SKIP_DIRS name except .git (cardlint cannot import aw: by value)
# ---------------------------------------------------------------- queue-check
def _first_ran(d: dict):
    for _i, ln in _sec_lines(d, "GATE"):
        m = re.search(r"\bran=(\d+)", ln)
        if m: return int(m.group(1))
    return None
def cmd_queue_check(pos, fl, kv) -> int:
    if not pos: die("usage: aw.py queue-check .hermes/plans/cards/QUEUE.md -> validates the Chain line and every card", 2)
    q = Path(pos[0])
    if not q.is_file(): die(f"queue-check: {pos[0]} not found -> pass the queue file path", 1)
    txt = rtext(q); errs: list = []; warn: list = []
    lines = [ln.strip() for ln in txt.split("\n") if ln.strip().startswith("Chain:")]
    m = re.match(r"^Chain:\s*base=(\d+)\s*\|(.+?)\|\s*final=(\d+)\s*$", lines[0]) if len(lines) == 1 else None
    if len(lines) != 1: errs.append(f"needs exactly one `Chain:` line (found {len(lines)}) -> one line per queue")
    elif not m: errs.append("Chain grammar: `Chain: base=<int> | T-001:+0 T-002:+5 | final=<int>`")
    floor, _b = floor_now(); base = final = 0; items: list = []
    if m:
        base, final = int(m.group(1)), int(m.group(3)); items = re.findall(r"\b((?:T|CHK|SPEC)-\d{3,5})\s*:\+(\d+)", m.group(2))
        if base < floor: errs.append(f"base={base} < live floor {floor} -> re-measure the count (ratchet)")
        if final != base + sum(int(k) for _i, k in items): errs.append(f"final={final} != base+sum(k)={base + sum(int(k) for _i, k in items)}")
        wl = PLANS / "WORKLOG.md"; wtxt = rtext(wl) if wl.is_file() else ""; ids = [i for i, _k in items]
        if len(set(ids)) != len(ids): errs.append("duplicate card id in the Chain -> ids are never reused")
        errs += [f"{i}: WORKLOG already has a FAIL/STOP entry for this id -> reissue under aw.py next-id T (F-44)" for i in dict.fromkeys(ids) if re.search(rf"^## {re.escape(i)} \|[^|\n]*\| (FAIL|STOP)\b", wtxt, re.M)]  # S-157 (P-40)
        last = {m2.group(1): m2.group(2) for m2 in re.finditer(r"^## ((?:T|CHK|SPEC)-\d{3,5}) \|[^|\n]*\| (\w+)", wtxt, re.M)}  # S-200 (AUD-191): last heading per id, STATUS = 3rd field
        done = {i for i, st in last.items() if st in ("PASS", "ACCEPTED")}; prev = 0
        cards = []
        for cid, ks in items:
            cp = card_path(cid)
            if not cp.is_file():
                errs.append(f"{cid}: no card file ({cp}) -> write it or fix the id"); prev += int(ks); continue
            d = parse_card(rtext(cp)); cards.append((cid, d))
            if d["lane"] == "SPEC": errs.append(f"{cid}: SPEC lane in a worker queue -> judgement cards are never queued")
            if d["status"] in ("OBSOLETE", "PASS", "ACCEPTED", "FAIL", "STOP"): errs.append(f"{cid}: Status {d['status']} must not be queued")
            elif d["status"] in ("TODO", "RUNNING"): warn.append(f"{cid}: Status {d['status']} is not dry-run proven (READY)")
            for dep in d["depends"]:
                if dep not in {c for c, _d in cards} and dep not in done:
                    errs.append(f"{cid}: Depends {dep} is not earlier in the Chain and has no PASS in WORKLOG")
            ran = _first_ran(d)
            if ran is None: errs.append(f"{cid}: no `ran=` in its GATE section -> chain arithmetic is UNMEASURED")
            elif ran != base + prev: errs.append(f"{cid}: ran={ran} but the chain says base+previous={base + prev}")
            prev += int(ks)
        for n, (cid, d) in enumerate(cards):
            for cid2, d2 in cards[:n]:
                shared = [x for x in d["owns"] for y in d2["owns"] if _overlap(x, y)]
                if shared and cid2 not in d["depends"]:
                    errs.append(f"{cid}: OWNS {shared[0]!r} overlaps earlier {cid2} but Depends does not list it -> dependent/independent becomes guesswork")
    if re.search(r"(?m)^QUEUE DONE\s+\d+ PASS\s*/\s*\d+ FAIL\s*/\s*\d+ STOP\s*$", txt):
        warn.append(f"{q.name} carries a QUEUE DONE line: the outcome lives in WORKLOG")
    for wv in warn: print("QUEUE-WARN", wv)
    if errs:
        print(f"QUEUE-CHECK FAIL {len(errs)}: " + "; ".join(errs[:6]) + (" ..." if len(errs) > 6 else ""))
        for e in errs[:20]: print("   ", e)
        return 1
    okl = f"QUEUE-CHECK OK chain={base} -> ... -> {final}; after all PASS: ratchet --raise {final} --i-am-architect" if m else "QUEUE-CHECK OK"
    # S-155 (P-39): every checks.d judge reads the open cards before the worker does
    try: ir = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "integrity"], capture_output=True, text=True, errors="replace", timeout=300)
    except subprocess.TimeoutExpired: print("QUEUE-CHECK FAIL integrity: timeout 300 s"); return 1  # S-157 (AUD-159)
    il = [x for x in ir.stdout.splitlines() if x.strip()]
    if ir.returncode != 0:
        print("QUEUE-CHECK FAIL integrity: " + next((x for x in il if x.startswith("INTEGRITY")), (ir.stderr.strip() or "no output")[:200])); return 1
    print(okl); print("QUEUE-CHECK integrity: " + (il[-1] if il else "no output"))  # AUD-159: OK only after a green integrity
    return 0
# ---------------------------------------------------------------- modules
MOD_HEADER = ["ID", "Module", "Purpose", "OWNS", "Depends", "Wave", "Gate", "Decides", "Status"]
def cmd_modules(pos, fl, kv) -> int:
    p = PLANS / "MODULES.md"
    if not p.is_file():
        print(f"MODULES FAIL 1: {p} missing -> install it (init_project.py) or write the registry table"); return 1
    L = rtext(p).replace("\r\n", "\n").split("\n"); hi = next((n for n, ln in enumerate(L) if re.match(r"^\|\s*ID\s*\|", ln)), None)
    if hi is None:
        print("MODULES FAIL 1: no registry table -> header `| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |`")
        return 1
    cells = [c.strip().strip("<>") for c in _cells(L[hi]) if c.strip()]; errs: list = []
    if cells != MOD_HEADER: errs.append("header must be exactly `| ID | Module | Purpose | OWNS | Depends | Wave | Gate | Decides | Status |`")
    mods: dict = {}
    for ln in L[hi + 2:]:
        if not ln.strip().startswith("|"): break
        c = [x.strip() for x in _cells(ln)]
        if c and c[0] == "": c = c[1:]
        if c and c[-1] == "": c = c[:-1]
        if len(c) < len(cells): continue
        r = dict(zip(cells, c)); mid, wave = r.get("ID", "").strip("`"), r.get("Wave", "").strip("`")
        if not re.match(r"^M-\d{2,3}$", mid):
            errs.append(f"bad module id {mid!r} -> M-NN")
            continue
        if mid in mods: errs.append(f"duplicate module id {mid}")
        wm = re.match(r"^W-(\d+)$", wave)
        if not wm: errs.append(f"{mid}: Wave {wave!r} -> W-<n>")
        mods[mid] = {"wave": int(wm.group(1)) if wm else 0, "owns": _owns_cell(r.get("OWNS", "")),
                     "deps": [] if r.get("Depends", "-").strip() in ("-", "") else [x.strip() for x in re.split(r"[,\s]+", r.get("Depends", "")) if x.strip()]}
    for mid, v in mods.items():
        for dep in v["deps"]:
            if dep not in mods: errs.append(f"{mid}: unknown dependency {dep}")
            elif mods[dep]["wave"] >= v["wave"]:
                errs.append(f"{mid}: depends on {dep} of the same/later wave (W-{mods[dep]['wave']} >= W-{v['wave']}) -> waves would run it in parallel")
    def cyc(mid: str, seen: set) -> bool:
        if mid in seen: return True
        seen = seen | {mid}; return any(cyc(d, seen) for d in mods[mid]["deps"] if d in mods)
    if any(cyc(mid, set()) for mid in mods): errs.append("dependency cycle in the registry -> break it before queueing the wave")
    exist = [rel for _p, rel in files()]
    for a in sorted(mods):
        for b in sorted(mods):
            if a >= b or mods[a]["wave"] != mods[b]["wave"]: continue
            for x in mods[a]["owns"]:
                for y in mods[b]["owns"]:
                    if x == y: errs.append(f"{a} and {b} (both W-{mods[a]['wave']}) share the glob {x!r} -> one file, two owners")
                    elif any(matches(f, [x]) and matches(f, [y]) for f in exist):
                        errs.append(f"{a} and {b} (both W-{mods[a]['wave']}) both own an existing file via {x!r} / {y!r}")
    if errs:
        print(f"MODULES FAIL {len(errs)}: " + "; ".join(errs[:4]) + (" ..." if len(errs) > 4 else ""))
        for e in errs[:15]: print("   ", e)
        return 1
    print(f"MODULES OK modules={len(mods)} waves={len({v['wave'] for v in mods.values()})}"); return 0
# ---------------------------------------------------------------- doctor
def _prog_of(cmdline: str) -> str:
    try: toks = shlex.split(cmdline, posix=False)
    except ValueError: return ""
    for t in toks:
        t = t.strip("\"'")
        if not t or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t): continue
        return t
    return ""
def _prog_ok(prog: str, c: dict) -> str:
    if not prog: return "FAIL"
    if prog in ("cd", "set", "export", "echo", "true", "make", "bash", "sh"):
        return "WARN"  # shell builtin / resolved by the shell: do not guess
    if re.search(r"[\\/]", prog):
        p = Path(prog); p = p if p.is_absolute() else ROOT / c.get("TEST_DIR", ".") / p
        return "OK" if p.exists() else "FAIL"
    return "OK" if shutil.which(prog) else "FAIL"
ARGV_LADDER = (1000, 2000, 4000, 8200, 12000)   # S-194 (P-11): script lengths of the `bash -c` probe; the top is >= 8200 per P-11
ARGV_SENT = "ARGV_SENTINEL_END"
def _argv_script(n: int) -> str:
    """A `bash -c` script of exactly n chars: comment lines, then `echo ARGV_SENTINEL_END` as the very last line (a lost tail = no sentinel)."""
    tail = "\necho " + ARGV_SENT; s = "#" + "x" * 78 + "\n"; k = max(0, (n - len(tail)) // len(s)); body = s * k; r = n - len(tail) - len(body)
    return body + ("#" + "x" * (r - 1) if r > 0 else "") + tail
def _argv_probe(run, ladder=ARGV_LADDER, budget: float = 60.0) -> tuple:
    """run(script) -> stdout text or None (timeout/OS error). Returns (level, detail): `max_ok=<n>` when every rung kept its sentinel, else the first length that lost it."""
    t0 = time.monotonic(); ok = 0
    for n in ladder:
        if time.monotonic() - t0 > budget: return ("WARN", f"probe over {int(budget)} s at {n} chars (max_ok={ok})")
        out = run(_argv_script(n)); hi = n
        if out is not None and ARGV_SENT not in out:   # the rung lost its tail: bisect (ok, n] to the exact first lost length
            while hi - ok > 1 and time.monotonic() - t0 <= budget:
                m = (ok + hi) // 2; o2 = run(_argv_script(m))
                if o2 is not None and ARGV_SENT in o2: ok = m
                else: hi = m
        if out is None or ARGV_SENT not in out: return ("WARN", f"sentinel lost at {hi} chars (max_ok={ok}) -> the Author/architect may set MAX_CALL<=max_ok in tools/kit.env; cards over it lose their tail")
        ok = n
    return ("OK", f"max_ok={ok}")
def _argv_run(bash: str):
    def run(script: str):
        try: return subprocess.run([bash, "-c", script], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, env=_clean_env()).stdout or ""
        except (OSError, subprocess.SubprocessError): return None
    return run
def doctor_checks() -> list:
    r: list = []
    def add(level, topic, detail):
        r.append((level, topic, detail))
    ver = "%d.%d.%d" % sys.version_info[:3]; add("OK" if sys.version_info >= (3, 9) else "FAIL", "python", f"{ver} (engine needs >= 3.9)"); c = read_env()
    if not (ROOT / "tools/kit.env").is_file():
        add("FAIL", "kit.env", "tools/kit.env missing -> run `python3 init_project.py <this dir> --name <Project>`")
    else: add("OK", "kit.env", "tools/kit.env parsed")
    py = c.get("PY", "python3"); pyv = ""
    try:
        pr = subprocess.run([py, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, env=_clean_env())
        if pr.returncode == 0 and "Python" in ((pr.stdout or "") + (pr.stderr or "")): pyv = ((pr.stdout or "") + (pr.stderr or "")).strip()
    except (OSError, subprocess.SubprocessError): pyv = ""
    add("OK" if pyv else "FAIL", "PY", f"`{py}` runs ({pyv})" if pyv
        else f"`{py}` is not runnable -> set PY in tools/kit.env to a real python (Windows: the venv python by full path)")
    cmd = c.get("TEST_CMD", ""); prog = _prog_of(cmd); lvl = _prog_ok(prog, c) if cmd else "FAIL"
    add(lvl, "TEST_CMD", (f"`{prog}` found on PATH" if lvl == "OK" else f"`{prog}` not found -> TEST_CMD will fail with exit=127")
        if cmd else "TEST_CMD is empty -> set the ONE command that runs your suite")
    add(*testshape.unseen_crash(c))   # S-341
    if os.environ.get("PYTHONPATH"):
        add("WARN", "PYTHONPATH", f"host PYTHONPATH is set -> stripped for the gate and checks.d (/gate and /audit are safe); shell commands in cards still inherit it")
    else: add("OK", "PYTHONPATH", "not set")
    bash = find_bash()
    if os.name == "nt":
        if not bash:
            add("WARN", "bash", "no git-bash found -> gate.sh/re_audit.sh cannot run (install Git for Windows or set AW_BASH); `aw.py gate` still works")
        else: add("OK", "bash", f"git-bash: {bash}")
        wsl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/bash.exe"
        if wsl.is_file():
            add("WARN", "wsl-bash", f"{wsl} exists -> a bare `bash` from Python is WSL, not git-bash; cards must use the resolved path (set AW_BASH)")
    else: add("OK" if bash else "WARN", "bash", bash or "no bash -> .sh checks and gate.sh are skipped")
    if "noglob" in os.environ.get("MSYS", ""):   # S-61 (AUD-84): WARN only, never FAIL
        add("WARN", "transport", "MSYS=noglob makes git-bash drop double quotes in bash -c (AUD-81) -> reg delete \"HKCU\\Environment\" /v MSYS /f, then log off and on")
    elif bash:
        try: qo = subprocess.run([bash, "-c", 'x="a b"; [ "$x" = "a b" ] && echo QOK'], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, env=_clean_env()).stdout or ""
        except (OSError, subprocess.SubprocessError): qo = ""
        add("OK" if "QOK" in qo else "WARN", "transport", "bash -c keeps its double quotes" if "QOK" in qo else "bash -c lost its quotes")
    if bash: lv, det = _argv_probe(_argv_run(bash)); add(lv, "argv", det)
    need = ["tools/aw.py", "tools/kit.env", "tools/gate.sh", "tools/re_audit.sh", "tools/worker_report.py", ".aw/ratchet.json",
            ".aw/frozen.txt", ".hermes/plans/AUDIT_LEDGER.md", ".hermes/plans/WORKLOG.md", ".hermes/plans/QUESTIONS.md"]
    miss = [x for x in need if not (ROOT / x).is_file()]
    add("OK" if not miss else "FAIL", "kit-files", "all present" if not miss else "missing: " + ", ".join(miss[:6]) + " -> re-run init_project.py (it stages, never overwrites)")
    v2 = ["AGENTS.md", ".aw/KIT_VERSION", ".aw/secrets_allow.txt", ".gitattributes", ".hermes/prompts/ARCHITECT.md", ".hermes/prompts/WORKER.md",
          ".hermes/plans/TASK_CARD.template.md", ".hermes/plans/cards/QUEUE.template.md"]
    m2 = [x for x in v2 if not (ROOT / x).is_file()]
    add("OK" if not m2 else "WARN", "kit-v2", "all present" if not m2 else "missing: " + ", ".join(m2[:6]) + " -> run init_project.py (v1 install: new files land, nothing is overwritten)")
    kp = AW / "KIT_VERSION"; kv = rtext(kp).strip() if kp.is_file() else ""
    add("OK" if kv else "WARN", "KIT_VERSION", f"{kv}" if kv else "no .aw/KIT_VERSION -> kit v1 install: re-run init_project.py to record the version"); crlf: list = []
    script = Path(c.get("KIT_HOME") or "") / "install_roles.py"; lvl, det = "WARN", "no KIT_HOME in tools/kit.env -> set it to the kit folder to check the installed roles"
    if c.get("KIT_HOME"): det = f"`{script.as_posix()}` not found -> point KIT_HOME at a kit that has install_roles.py"
    if c.get("KIT_HOME") and script.is_file():
        try: out = subprocess.run([sys.executable, "-I", "-B", str(script), "--doctor"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, env=_clean_env()).stdout.strip()
        except (OSError, subprocess.SubprocessError) as e: out = f"install_roles.py did not run: {e}"
        word, _, rest = out.partition(" "); lvl, det = (word, rest) if word in ("OK", "WARN") else ("WARN", out or "install_roles.py --doctor printed nothing")
    add(lvl, "roles", det)
    for p, rel in files():
        if rel.startswith((".aw/", ".hermes/prompts/", "tools/")) or rel in ("AGENTS.md", ".gitattributes") or (rel.startswith(".hermes/plans/") and rel.endswith(".md")):
            try:
                if p.is_symlink() or b"\r" not in p.read_bytes(): continue
            except OSError: continue
            crlf.append(rel)
    if crlf:
        scripts = [x for x in crlf if x.endswith((".sh", ".py"))]
        det = f"{len(crlf)} file(s) with CRLF: " + ", ".join(crlf[:5]) + (f" +{len(crlf) - 5}" if len(crlf) > 5 else "")
        det += (" -> a CRLF .sh/.py breaks bash/python; re-install with init_project.py (it writes LF)" if scripts
                else " -> save LF (`.gitattributes` with `* text eol=lf` keeps it)")
        add("FAIL" if scripts else "WARN", "line-endings", det)
    else: add("OK", "line-endings", "LF on the kit files")
    gi = rtext(ROOT / ".gitignore") if (ROOT / ".gitignore").is_file() else ""
    if gi:
        lack = [x for x in (".env", "backups/", "kit_stage/") if x not in gi]
        add("OK" if not lack else "WARN", "gitignore", "covers .env, backups/, kit_stage/" if not lack else "missing: " + ", ".join(lack) + " -> add them (a real .env must never be committed)")
    else: add("WARN", "gitignore", "no .gitignore -> add .env, backups/, kit_stage/")
    if (ROOT / ".git").exists():
        try:
            nm = subprocess.run(["git", "config", "user.name"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
            em = subprocess.run(["git", "config", "user.email"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
            okg = nm.returncode == 0 and em.returncode == 0 and nm.stdout.strip() and em.stdout.strip()
        except (OSError, subprocess.SubprocessError): okg = False
        add("OK" if okg else "WARN", "git-identity", "user.name/user.email set" if okg else "git user.name/user.email unset -> `git commit` fails after the stage; set them")
    warn = ledger_tail_warn()
    add("OK" if not warn else "WARN", "ledger-s8", "`## 8. RE-AUDIT LOG` is the last `## ` heading" if not warn else warn.replace("WARN ", ""))
    if not (AW / "baseline.json").is_file():
        add("WARN", "baseline", "no .aw/baseline.json -> `integrity` is UNMEASURED (architect: integrity --write-baseline --i-am-architect)")
    else: add("OK", "baseline", "present")
    flo = to_int(jload(AW / "ratchet.json", {}).get("min_tests", 0))
    add("OK" if flo else "WARN", "ratchet", f"min_tests={flo}" + ("" if flo else " -> run the gate once, then `ratchet --raise <measured> --i-am-architect`"))
    return r
def cmd_doctor(pos, fl, kv) -> int:
    ds = doctor_checks()
    for lv, topic, detail in ds: print(f"DOCTOR {lv} {topic}: {detail}")
    f = sum(1 for lv, _t, _m in ds if lv == "FAIL"); w = sum(1 for lv, _t, _m in ds if lv == "WARN")
    print(f"DOCTOR {'PASS' if not f else 'FAIL'} warn={w} fail={f}"); return 0 if not f else 1
# ---------------------------------------------------------------- dispatch
VAL_FLAGS = ("--allow", "--raise")   # every flag that takes a value (kit-lint reads this too)
COMMANDS = {
    "gate": (cmd_gate, "gate [label]", ()),
    "audit": (cmd_audit, "audit [T-NNN] [--check]", ("--check",)),
    "integrity": (cmd_integrity, "integrity [--write-baseline --i-am-architect] [--allow g1,g2]", ("--write-baseline", "--i-am-architect")),
    "ratchet": (cmd_ratchet, "ratchet [--raise N --i-am-architect]", ("--i-am-architect",)),
    "doctor": (cmd_doctor, "doctor", ()),
    "start": (cmd_start, "start T-NNN [--fresh --i-am-architect]", ("--fresh", "--i-am-architect")),
    "after-timeout": (lambda pos, fl, kv: questions.after_timeout(sys.modules[__name__], pos), "after-timeout T-NNN", ()),   # S-325
    "restore": (cmd_restore, "restore T-NNN [--dry-run] [--force]", ("--dry-run", "--force")),
    "backup": (cmd_backup, "backup T-NNN path [path..]", ()),
    "patch": (cmd_patch, "patch FILE OLD.txt NEW.txt", ()),
    "report": (cmd_report, "report", ()),
    "ask": (cmd_ask, 'ask "text"', ()),
    "answer": (cmd_answer, 'answer Q-NNN "text"', ()),
    "next-id": (cmd_next_id, "next-id [T|CHK|SPEC|AUD|F|P|Q|D|M|W|PH]", ()),
    "card-lint": (cmd_card_lint, "card-lint CARD|ID [--strict]", ("--strict",)),
    "dry-run": (cmd_dry_run, "dry-run CARD|ID", ()),
    "queue-check": (cmd_queue_check, "queue-check QUEUE.md", ()),
    "modules": (cmd_modules, "modules", ()),
    "improve": (cmd_improve, "improve", ()),
}
def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try: s.reconfigure(encoding="utf-8")  # cp1252 chokes on Cyrillic and arrows
        except (AttributeError, ValueError): pass
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"): print(__doc__); return 0 if len(sys.argv) > 1 else 2
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd not in COMMANDS:
        near = difflib.get_close_matches(cmd, list(COMMANDS), n=1)
        print(f"unknown command {cmd!r}" + (f" -> did you mean `{near[0]}`?" if near else "") + " -> `aw.py --help` lists every command")
        return 2
    fn, _usage, bools = COMMANDS[cmd]
    if cmd in ("ask", "answer"): return fn(args, set(), {})  # free text: never parsed as flags
    pos, fl, kv = argp(args, bools, VAL_FLAGS)
    if "--help" in fl:
        print("usage: aw.py " + _usage); return 0
    return fn(pos, fl, kv)
if __name__ == "__main__": sys.exit(main())
