"""cardlint.py - the card grammar of tools/aw.py (card-lint, queue-check, start, audit, modules), moved out of the engine byte for byte
(S-14, kit 2.9.5): data, parser, lint rules and the 3 shared helpers rtext, matches, find_bash. stdlib only (>=3.9), no network.
aw.py imports it (`from cardlint import ...`); this file never imports aw.py."""
from __future__ import annotations
import fnmatch
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; PLANS = ROOT / ".hermes/plans"
def rtext(p: Path) -> str:
    """Read text without newline translation (Path.read_text(newline=) is 3.13+): an LF file must stay LF."""
    with open(p, encoding="utf-8-sig", errors="replace", newline="") as f:
        return f.read()
def matches(rel: str, globs) -> bool:
    return any(fnmatch.fnmatch(rel, g.strip()) for g in globs if g and g.strip())
def find_bash() -> str | None:
    cands: list[str] = []
    if os.environ.get("AW_BASH"): cands.append(os.environ["AW_BASH"])
    w = shutil.which("bash")
    if w: cands.append(w)
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", "C:/Program Files"), os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if base: cands += [base + "/Git/bin/bash.exe", base + "/Git/usr/bin/bash.exe", base + "/Programs/Git/bin/bash.exe"]
    else: cands += ["/bin/bash", "/usr/bin/bash"]
    for c in cands:
        try:
            p = Path(c)
            if not p.is_file(): continue
        except OSError: continue
        low = str(p).lower().replace("\\", "/")
        if "/windows/system32/" in low or "/windowsapps/" in low or "/microsoft/windowsapps/" in low: continue  # the WSL launcher, not a shell
        return str(p)
    return None
def card_owns(cid: str) -> list[str]:
    """The card's OWNS bullets (closed list). Empty when there is no card or no section."""
    p = card_path(cid)
    if not p or not p.is_file(): return []
    m = re.search(r"^##\s*OWNS[^\n]*\n(.*?)(?=^##\s)", rtext(p), re.M | re.S)
    if not m: return []
    return [ln.strip()[2:].strip().strip("`") for ln in m.group(1).splitlines()
            if ln.strip().startswith(("- ", "* ")) and "<" not in ln]
def card_paths(cid: str) -> list[Path]:
    return [PLANS / "cards" / f"{cid}.md", PLANS / f"{cid}.md"]  # v2 location first, v1 layout second
def card_path(cid: str) -> Path:
    for p in card_paths(cid):
        if p.is_file(): return p
    return card_paths(cid)[0]
# ---------------------------------------------------------------- card grammar (card-lint + queue-check)
# Data copied verbatim from e-cards/CARD_LINT_RULES.md section 3 (SPEC_DATA); rule ids are stable.
ID = r"(?:T|CHK|SPEC)-\d{3,5}"; IDS = rf"{ID}(?:\s*,\s*{ID})*"
QD = r"(?:D-\d{2,4}|Q-\d{3,4})"; TITLE_RE = re.compile(rf"^# ({ID}) [\u2014\u2013-] (\S.*)$")
HEAD_RE = re.compile(
    rf"^Status: (TODO|READY|RUNNING|PASS|FAIL|STOP|ACCEPTED|REWORK|OBSOLETE) \| Lane: (ROTE|CENSUS|SPEC) \| "
    rf"Depends: (-|{IDS}) \| Module: (-|M-\d{{2,3}}) \| Author decisions needed: (none|{QD}(?:\s*[,/]\s*{QD})*)\s*$")
LINE3_KEYS = ("Supersedes", "Superseded by", "Executor")
REQ = ["GOAL", "OWNS", "READ-ONLY", "PRE-FLIGHT", "BACKUP", "STEPS", "RED PROOF", "GATE", "INVARIANTS", "STOP", "EVIDENCE", "AFTER"]
CHAIN_RE = re.compile(r"^CHAIN: ran=(\d+) \+(\d+) -> ran=(\d+) \((MEASURED|UNMEASURED)\)\s*$")
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9 +_/|-]*>|\b(?:T|CHK|SPEC)-NNN\b|\bTODO\b|\bTBD\b|\bFIXME\b|\?\?\?"); CATASTROPHIC = {"*", "**", "**/*", ".", "./", "./**", "/"}
NEVER_OWN = ["tools/aw.py", "tools/gate.sh", "tools/re_audit.sh", "tools/worker_report.py", "tools/kit.env", ".aw/*", ".hermes/prompts/*",
             "AGENTS.md", ".hermes/plans/TASK_CARD.template.md", ".hermes/plans/AUDIT_LEDGER.md", ".hermes/plans/PLAN_latest.md",
             ".hermes/plans/MODULES.md", ".hermes/plans/ROADMAP.md", ".hermes/plans/PLAYBOOK.md", ".hermes/plans/CARD_PATTERNS.md",
             ".hermes/plans/START_BLOCKS.md", ".hermes/plans/GUIDE.md", ".hermes/plans/ARCHITECT_FEEDBACK.md", ".hermes/plans/PROPOSALS.md",
             ".hermes/plans/METRICS.md", ".hermes/plans/DECISIONS.md", ".hermes/plans/cards/*", ".env", ".env.*", "*.pem", "*.key", "id_rsa*",
             "auth.json", "credentials.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "uv.lock", "poetry.lock"]
FROZEN_CLASS = ["tools/*"]
DEFAULT_ALWAYS = ".hermes/plans/WORKLOG.md,.hermes/plans/gate_output/**,.hermes/plans/backups/**,.hermes/plans/REPORT_latest.md,.hermes/plans/QUESTIONS.md,.hermes/plans/questions/**,.aw/task-start"
FAMILY = [
    ("L20", "E", "exp", "RCS", None, r"~\s*\d|\u2248|\b(?:about|approx\w*|roughly|around|circa)\b\s+~?\d|\d\s*(?:\+/-|\u00b1)", "approximate number in an expected output -> measure it or write UNMEASURED"),
    ("L20", "W", "prose", "RCS", None, r"~\s*\d|\u2248|\b(?:about|approx\w*|roughly|around|circa)\b\s+~?\d|\d\s*(?:\+/-|\u00b1)", "approximate number -> exact or UNMEASURED"),
    ("L21", "E", "prose", "RC", None, r"as you see fit|at your discretion|your (?:best )?judg(?:e)?ment|you (?:may|can|should|must) (?:decide|choose|pick)|decide (?:whether|if|which|how)|choose (?:between|one|the)|pick (?:one|the)|whichever|feel free|if you (?:think|feel|prefer|want|like|see)|use (?:common )?sense|adapt (?:as|it|to)|do whatever|\u043f\u043e \u0442\u0432\u043e\u044f \u043f\u0440\u0435\u0446\u0435\u043d\u043a\u0430|\u0430\u043a\u043e \u043f\u0440\u0435\u0446\u0435\u043d\u0438\u0448", "worker must not decide -> make it a pre-flight assert or a Q-NNN"),
    ("L22", "W", "prose", "RC", None, r"\b(?:maybe|perhaps|probably|possibly|somehow|something like|or similar|and so on|etc\.?|if needed|if necessary|as needed|as appropriate|optionally|try to|might)\b", "hedge word -> exact instruction"),
    ("L25", "E", "cmd", "RC", None, r"\brm\s+(?:-[a-zA-Z]*[rRfF][a-zA-Z]*|--recursive|--force)\b|\bgit\s+(?:push|commit|reset|clean|stash|rebase|restore|filter-branch|checkout\s+--)\b|\bshutil\.rmtree\b|Remove-Item\b.*-Recurse|\brmdir\s+/s|\bdel\s+/[sS]|\bfind\b.*\s-delete\b", "irreversible command -> mv to _to_delete/ or architect act"),
    ("L25", "W", "cmd", "RC", None, r"\brm\s+[^-\s]|\bdel\s+[^/\s]|\bos\.(?:remove|unlink)\(|\.unlink\(", "deletes data -> mv to _to_delete/"),
    ("L25", "W", "body", "RC", ".py", r"shutil\.rmtree|os\.(?:remove|unlink|rmdir)\(|\.unlink\(|\.rmdir\(", "payload deletes files -> move to _to_delete/"),
    ("L26", "E", "cmd", "RC", None, r"--i-am-architect|--write-baseline|\bratchet\s+--raise|--raise\s+\d+", "architect-only flag in a worker command -> architect runs it (AFTER)"),
    ("L27", "E", "cmd", "RC", None, r"\bsed\s+(?:-[a-zA-Z]*i\b|--in-place)|\bperl\s+-[a-zA-Z]*i\b|\bawk\s+-i\s+inplace", "in-place edit (LAW-4) -> quoted heredoc or aw.py patch"),
    ("L27", "W", "cmd", "RC", None, r"\b(?:echo|printf)\b[^|<>]*>{1,2}\s*(?!&|/dev/null|\S*gate_output)\S+", "echo/printf write -> quoted heredoc"),
    ("L28", "E", "all", "RCS", None, r"(?<![A-Za-z0-9])[A-Za-z]:\\", "Windows drive path -> use C:/ forward slashes or a relative path"),
    ("L28", "W", "all", "RCS", None, r"(?<![\w.:/-])/tmp/", "/tmp differs between bash and Windows python -> use gate_output/"),
    ("L33", "E", "cmd", "RC", None, r"\b(?:pip3?|uv\s+pip|npm|pnpm|yarn)\s+(?:install|add|i)\b|\buv\s+add\b|\bcargo\s+install\b|\bgo\s+get\b|\b(?:apt(?:-get)?|winget|choco|brew)\s+install\b", "install = new dependency -> author decision (Q-NNN)"),
    ("L33", "W", "cmd", "RC", None, r"\b(?:curl|wget)\b|\bgit\b(?:\s+-\S+(?:\s+(?:\"[^\"]*\"|'[^']*'|[^\s-]\S*))?)*\s+(?:clone|fetch|pull|ls-remote|remote\s+update|submodule\s+update)\b|Invoke-WebRequest|https?://", "network command -> only if the card needs it; else remove"),
]; CMD_SECS = ("PRE-FLIGHT", "BACKUP", "STEPS", "RED PROOF", "GATE", "ROLLBACK", "EVIDENCE"); TBL_SECS = ("PRE-FLIGHT", "STEPS", "GATE")
def _cells(ln: str) -> list:
    """Split a markdown table row on | outside `code spans`; callers strip the empty edge cells."""
    segs, cur, tick = [], "", False
    for ch in ln:
        if ch == "`": tick = not tick; cur += ch
        elif ch == "|" and not tick: segs.append(cur); cur = ""
        else: cur += ch
    return segs + [cur]
def parse_card(text: str) -> dict:
    t = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff"); L = t.split("\n"); infence = [False] * (len(L) + 1); op = [False] * (len(L) + 1); fenced: list = []
    i = 0
    while i < len(L):
        f = re.match(r"^\s{0,3}(```+|~~~+)\s*(\w*)", L[i])
        if f:
            ch, n = f.group(1)[0], len(f.group(1)); j = i + 1
            while j < len(L):
                c = re.match(r"^\s{0,3}(```+|~~~+)\s*$", L[j])
                if c and c.group(1)[0] == ch and len(c.group(1)) >= n: break
                j += 1
            op[i + 1] = True
            for k in range(i, min(j + 1, len(L))): infence[k + 1] = True
            fenced.append((i + 1, min(j + 1, len(L)), f.group(2) or f.group(1)[0] * 3)); i = j + 1; continue
        i += 1
    secs: dict = {}; heads: list = []; cur, cur_i = None, 0
    for idx, ln in enumerate(L, 1):
        if infence[idx] or op[idx]: continue
        m = re.match(r"^## ([A-Z][A-Z -]*?)(?: \((.*)\))?\s*$", ln)
        if m:
            if cur: secs[cur] = (cur_i, idx)
            cur, cur_i = m.group(1).strip(), idx; heads.append((cur, idx))
    if cur: secs[cur] = (cur_i, len(L) + 1)
    d = {"lines": L, "infence": infence, "fenced": fenced, "secs": secs, "heads": heads, "title": None, "id": None,
         "status": None, "lane": None, "depends": [], "module": None, "decisions": [], "line3": {"line": 0}, "owns": [], "status_line": 0}
    if L and (m := TITLE_RE.match(L[0])): d["id"], d["title"] = m.group(1), m.group(2).strip()
    sl = secs["Status"][0] if "Status" in secs else next((k for k in (1, 2, 3) if k < len(L) and HEAD_RE.match(L[k])), None)
    if sl is not None:
        a = sl; d["status_line"] = a + 1; m = HEAD_RE.match(L[a]) if a < len(L) else None
        if m:
            d.update(status=m.group(1), lane=m.group(2), module=m.group(4)); d["depends"] = [] if m.group(3) == "-" else [x.strip() for x in m.group(3).split(",")]
            d["decisions"] = [] if m.group(5) == "none" else [x.strip() for x in re.split(r"[,/]", m.group(5))]
    if "OWNS" in secs:
        a, b = secs["OWNS"]
        for ln in L[a:b - 1]:
            if ln.strip().startswith("-"):
                body = ln.strip()[1:].strip(); sp = re.search(r"`([^`]+)`", body)
                tok = (sp.group(1) if sp else (body.split()[0] if body.split() else "")).strip().rstrip(".,;")
                if tok: d["owns"].append(tok)
    for key in LINE3_KEYS:
        for idx in range(2, 6):
            if idx < len(L) and re.match(rf"^{key}:\s*\S", L[idx]):
                d["line3"][key] = L[idx].split(":", 1)[1].strip(); d["line3"]["line"] = idx + 1
                break
    return d
def _sec_lines(d: dict, name: str):
    if name not in d["secs"]: return []
    a, b = d["secs"][name]
    return [(i, d["lines"][i - 1]) for i in range(a + 1, min(b, len(d["lines"]) + 1))]
def _cmds(d: dict):
    out = []
    for name in CMD_SECS:
        for i, ln in _sec_lines(d, name):
            if d["infence"][i] or ln.lstrip().startswith("#"): continue
            if ln.startswith("|"):
                cells = [c for c in _cells(ln) if c.strip()]
                if len(cells) > 1: out += [(i, c) for c in re.findall(r"`([^`]+)`", cells[1])]
            elif name in ("BACKUP", "ROLLBACK"): out += [(i, c) for c in re.findall(r"`([^`]+)`", ln)]
    for a, b, lang in d["fenced"]:   # commands written in a fenced shell block count too; a heredoc body is payload, not a command
        if lang not in ("bash", "sh", "shell", "console", "```", "~~~") or not any(s in d["secs"] and d["secs"][s][0] < a < d["secs"][s][1] for s in CMD_SECS): continue
        tag = None
        for i in range(a + 1, b):
            ln = d["lines"][i - 1]
            if tag:
                tag = None if ln.strip() == tag else tag; continue
            m = re.search(r"<<-?\s*['\"]?([A-Za-z_]\w*)['\"]?", ln)
            closed = bool(m) and any(x.strip() == m.group(1) for x in d["lines"][i:b - 1])   # the opener carries its terminator only if the block has one
            if ln.strip() and not ln.lstrip().startswith("#"): out.append((i, ln.strip() + ("\n" + m.group(1) if closed else "")))
            if m: tag = m.group(1)
    return out
DRY_SECS = ("PRE-FLIGHT", "BACKUP", "STEPS", "RED PROOF", "GATE"); DRY_ABS = re.compile(r"[A-Za-z]:[\\/]|/c/|~/|\$HOME|\$\{HOME\}|\$USERPROFILE|\$LOCALAPPDATA|\$APPDATA")
WHOLE_RUN = r"\bbash\s+\S*(?:gate|re_audit)\.sh|aw\.py audit|\bpython3\s+(?:-\w+\s+)*\S*selftest\.py"   # one whole gate, audit or selftest: L59 and L63
def dry_units(d: dict) -> list:
    """(section, line, text) of every row the dry run executes: table-row and BACKUP backtick spans as _cmds reads them, each fenced shell block ONE unit with its heredoc body (S-166, P-41)."""
    out = []
    for name in DRY_SECS:
        for i, ln in _sec_lines(d, name):
            if d["infence"][i] or ln.lstrip().startswith("#"): continue
            if ln.startswith("|"):
                cells = [c for c in _cells(ln) if c.strip()]
                if len(cells) > 1: out += [(name, i, c) for c in re.findall(r"`([^`]+)`", cells[1])]
            elif name == "BACKUP": out += [(name, i, c) for c in re.findall(r"`([^`]+)`", ln)]
    for a, b, lang in d["fenced"]:
        s = next((n for n in DRY_SECS if n in d["secs"] and d["secs"][n][0] < a < d["secs"][n][1]), None)
        if s and lang in ("bash", "sh", "shell", "console", "```", "~~~"): out.append((s, a + 1, "\n".join(d["lines"][a:b - 1])))
    return sorted(out, key=lambda u: u[1])
def dry_sha(d: dict) -> str:
    return hashlib.sha256("\x00".join(t for _s, _l, t in dry_units(d)).encode("utf-8")).hexdigest()[:12]
def _rm_tree(path: Path) -> list:
    """rmtree that also removes read-only files (Windows rmtree skips them); never raises, never stops at the first entry it cannot remove, returns those entries ([] = clean) (S-169, S-174, AUD-166, AUD-171)."""
    import sys
    left = []
    def fix(fn, p, *_):
        try: os.chmod(p, 0o700); fn(p)
        except Exception: left.append(str(p))
    try: shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": fix})
    except Exception: left.append(str(path))
    return left
def dry_run(card: Path, root: Path, skip=()) -> int:
    """Run the card's own rows in a scratch copy of root; write gate_output/<ID>.dryrun.txt in the real tree (S-166): never stops at a nonzero rc, never invents a timeout."""
    import tempfile
    d = parse_card(rtext(card)); cid = d["id"] or card.stem; us = dry_units(d); bash = find_bash()
    if not bash: print("DRY-RUN ERROR no bash"); return 2
    stale = []
    for q in Path(tempfile.gettempdir()).glob("aw_dryrun_*"):
        try: stale.append((q.stat().st_mtime, q.name)) if q.is_dir() else None
        except OSError: pass
    stale = [n for _t, n in sorted(stale, reverse=True)]; left = []   # newest first; only listed, never deleted (D-119)
    tmp = Path(tempfile.mkdtemp(prefix="aw_dryrun_")); lines = [f"DRY-RUN {cid} ROWS sha={dry_sha(d)} n={len(us)}"]; ran = skipped = bad = 0; secs = ["DRY-RUN SECONDS"]
    if stale: lines += [f"DRY-RUN STALE n={len(stale)}"] + ["    " + n for n in stale[:5]]
    try:
        if tmp.resolve().is_relative_to(root.resolve()): print("DRY-RUN ERROR temp dir inside the tree"); return 1
        names = set(skip) - {".git"}   # S-187 (AUD-179): .git stays (rows read it)
        def left_out(folder, found):   # S-340 (AUD-243): of the `backups` folders only .hermes/plans/backups of this project
            own = os.path.relpath(folder, root).replace(os.sep, "/") == ".hermes/plans"
            return {n for n in found if n in names and (own or n != "backups")}
        shutil.copytree(root, tmp / "tree", symlinks=True, ignore=left_out)
        for k, (sec, ln, text) in enumerate(us, 1):
            h = f"ROW {k} {sec}:{ln} sha={hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]}"; why = None if "timeout --signal=KILL" in text else "no-timeout"
            if not why and DRY_ABS.search(text): why = "abs-path"
            if not why:
                t0 = time.monotonic()
                try: r = subprocess.run([bash, "-c", text], cwd=tmp / "tree", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
                except subprocess.TimeoutExpired: why = "timeout600"
                secs.append(f"{k}={time.monotonic() - t0:.1f}")   # S-297: a row cut at 600 s keeps its seconds
            if why: skipped += 1; lines.append(f"{h} SKIP {why}"); continue
            ran += 1; bad += r.returncode != 0; lines.append(f"{h} rc={r.returncode}"); lines += ["    " + x for x in r.stdout.decode("utf-8", "replace").splitlines()[:20]]
    finally: left = _rm_tree(tmp)
    lines.append(" ".join(secs))
    rc = 3 if left or tmp.exists() else 0
    if rc: lines += [f"DRY-RUN LEFT {tmp} entries={len(left)}"] + ["    " + x for x in left[:5]]
    lines.append(f"DRY-RUN DONE ran={ran} skipped={skipped} nonzero={bad}"); out = root / ".hermes/plans/gate_output" / f"{cid}.dryrun.txt"; out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(("\n".join(lines) + "\n").encode("utf-8")); print(lines[0]); [print(x) for x in lines[1:-1] if x.startswith(("DRY-RUN STALE", "DRY-RUN LEFT"))]; print(lines[-1]); return rc
def _write_targets(cmd: str) -> list:
    out = [m.group(1) for m in re.finditer(r"(?<![0-9&])>{1,2}\s*([^\s|;&)]+)", cmd)]; out += [m.group(1) for m in re.finditer(r"\baw\.py\s+patch\s+(\S+)", cmd)]
    out += [m.group(1) for m in re.finditer(r"\b(?:cp|mv)\s+[^|;]+?\s+([^\s|;&]+)\s*$", cmd)]
    return [x.strip("'\"`") for x in out if x and not x.startswith(("&", "/dev/null", "$("))]
# ---------------------------------------------------------------- card-lint
def _sh_blocks(fuse: list, raw_lines: list):
    blocks = [(a, b) for a, b, lang in fuse if lang in ("bash", "sh", "shell", "console")]
    if not blocks: return []
    bash = find_bash()
    if not bash: return [("WARN", "L23", blocks[0][0], "no bash found -> bash -n skipped (UNMEASURED; set AW_BASH or install git-bash)")]
    text_of = {a: "\n".join(raw_lines[a:b - 1]) for a, b in blocks}
    try: r = subprocess.run([bash, "-n"], input="\n".join(text_of.values()).encode("utf-8"), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError): return [("WARN", "L23", blocks[0][0], "bash -n could not run (UNMEASURED)")]
    if r.returncode == 0: return []
    out: list = []
    for a, b in blocks:
        try: r2 = subprocess.run([bash, "-n"], input=text_of[a].encode("utf-8"), capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError): continue
        if r2.returncode != 0:
            err = r2.stderr.decode("utf-8", "replace").strip().splitlines()
            msg = next((x.split(":", 2)[-1].strip() for x in err if ":" in x and "syntax error" in x.lower()),
                       err[-1] if err else "syntax error")
            out.append(("ERROR", "L23", a, "bash -n: " + msg[:90] + " -> fix the block before queueing"))
    return out
def _overlap(a: str, b: str) -> bool:
    """'These two globs can match one file': fnmatch either way, or (both have wildcards) a shared literal prefix+tail."""
    if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a): return True
    if not any(ch in a for ch in "*?[") or not any(ch in b for ch in "*?["):
        return False   # a literal path vs a glob: fnmatch above is the answer
    pa, pb = re.split(r"[*?\[]", a, maxsplit=1), re.split(r"[*?\[]", b, maxsplit=1); lita, litb = pa[0], pb[0]
    taila, tailb = (pa[1] if len(pa) > 1 else ""), (pb[1] if len(pb) > 1 else ""); pre = bool(lita) and bool(litb) and (lita.startswith(litb) or litb.startswith(lita))
    suf = not taila or not tailb or taila.endswith(tailb) or tailb.endswith(taila)
    return bool(pre and suf)


def _module_owns(mid: str):
    """OWNS globs of module `mid` from MODULES.md; None when the file or the row is missing."""
    p = PLANS / "MODULES.md"
    if not p.is_file(): return None
    for ln in rtext(p).replace("\r\n", "\n").split("\n"):
        if not ln.strip().startswith("|"): continue
        c = [x.strip() for x in _cells(ln)]
        if c and c[0] == "": c = c[1:]
        if len(c) > 3 and c[0].strip("`") == mid: return _owns_cell(c[3])
    return None
def lint_card(path: Path, floor: int, always: list, ctx: dict) -> list:
    out: list = []
    def add(sev, rule, ln, msg):
        out.append((sev, rule, ln, msg))
    raw = path.read_bytes()
    try: text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        add("ERROR", "L01", raw[: e.start].count(b"\n") + 1, "not valid UTF-8 -> re-save the card as UTF-8"); text = raw.decode("utf-8", "replace")
    if raw.startswith(b"\xef\xbb\xbf"): add("ERROR", "L01", 1, "BOM at byte 0 -> save without BOM (a heredoc terminator never matches)")
    if b"\r" in raw:
        add("ERROR", "L01", raw[: raw.index(b"\r")].count(b"\n") + 1, "CRLF/CR in the card -> save LF; `EOF\\r` never closes a heredoc")
    d = parse_card(text); L, SEC = d["lines"], d["secs"]; dr = SEC.get("DRY-RUN PROOF", (0, 0))
    def prose(i: int) -> str:
        return re.sub(r"`[^`]*`", " ", L[i - 1])
    if not d["id"]: add("ERROR", "L02", 1, "# <ID> - <title> expected -> e.g. `# T-014 - fix the X parser`")
    else:
        if re.match(r"^(T|CHK|SPEC)-\d", path.stem) and path.stem != d["id"]:
            add("ERROR", "L02", 1, f"title id {d['id']} != file name {path.stem} -> one id per file")
        if len(d["title"] or "") < 3: add("ERROR", "L02", 1, "title too short -> one line naming the change")
    if not d["status"]:
        add("ERROR", "L03", d["status_line"] or 2, "Status line malformed -> `Status: TODO | Lane: ROTE | Depends: - | Module: - | Author decisions needed: none`")
    else:
        want = {"T": "ROTE", "CHK": "CENSUS", "SPEC": "SPEC"}.get((d["id"] or "").split("-")[0])
        if want and d["lane"] != want:
            add("ERROR", "L04", d["status_line"], f"a {d['id'].split('-')[0]}- card must use Lane: {want} (got {d['lane']}) -> a judgement card never goes to the cheap worker")
    names = [h for h, _i in d["heads"]]
    for h, i in d["heads"]:
        if h in REQ and names.count(h) > 1: add("ERROR", "L05", i, f"`## {h}` appears {names.count(h)} times -> exactly once")
    miss = [h for h in REQ if h not in SEC]
    if miss: add("ERROR", "L05", 1, "missing H2: " + ", ".join(miss) + " -> required by the card grammar")
    order = [h for h in names if h in REQ]
    if order != [h for h in REQ if h in order]: add("ERROR", "L05", 1, "H2 out of order -> " + " ".join(REQ))
    hdr = max(3, d["status_line"])   # the header block carries legal words like `Status: TODO`
    for i, ln in enumerate(L, 1):
        if i <= hdr or d["infence"][i] or (dr[0] < i < dr[1]): continue
        m = PLACEHOLDER_RE.search(ln)
        if m: add("ERROR", "L06", i, f"placeholder {m.group(0)!r} left in -> fill it or delete the line")
    if not d["owns"]: add("ERROR", "L07", SEC.get("OWNS", (1, 1))[0], "OWNS has no bullet -> a closed list of project-relative paths is required")
    for o in d["owns"]:
        if "\\" in o or ".." in o.split("/") or re.match(r"^[A-Za-z]:", o) or o.startswith("/"):
            add("ERROR", "L07", 1, f"OWNS {o!r} must be project-relative with '/' only, no '..' -> fix it")
        if d["lane"] in ("ROTE", "CENSUS") and o in CATASTROPHIC:
            add("ERROR", "L07", 1, f"OWNS {o!r} is the whole tree -> list the files the card writes")
        for prot, why in ([(n, "never-owned path") for n in NEVER_OWN] + [(n, "implicit frozen core (E3)") for n in FROZEN_CLASS]
                          + [(n, "a frozen.txt glob") for n in ctx.get("frozen", [])]):
            if _overlap(o, prot):
                add("ERROR", "L08", 1, f"OWNS {o!r} overlaps {prot!r} ({why}) -> LAW-8; the architect re-baselines, the card does not")
                break
    if d["module"] and d["module"] != "-":  # L44: Module: M-NN must be a MODULES.md row and every OWNS entry inside that row's OWNS globs
        mg = _module_owns(d["module"])
        if mg is None: add("ERROR", "L44", 3, f"Module {d['module']} is not a row of MODULES.md -> register it or use `-`")
        else:
            for o in d["owns"]:
                if not matches(o, mg): add("ERROR", "L44", 1, f"OWNS {o!r} is outside module {d['module']} ({', '.join(mg) or 'no OWNS'}) -> cross-module write; fix the card or the registry")
    always = always or [x for x in DEFAULT_ALWAYS.split(",") if x]
    def owned(p: str) -> bool:
        return matches(p, d["owns"]) or matches(p, always) or re.search(r"[$()~<>]", p) is not None
    cmds = _cmds(d)
    for i, c in cmds:
        for t in _write_targets(c):
            if not owned(t): add("ERROR", "L10", i, f"write target {t!r} is outside OWNS -> add it to OWNS or write elsewhere")
    backed: list = []
    for _i, ln in _sec_lines(d, "BACKUP"):
        for c in re.findall(r"`([^`]+)`", ln):
            m = re.search(r"\baw\.py\s+backup\s+(\S+)\s+([^$`]+)", c)
            if m: backed += [x.strip("'\"") for x in m.group(2).split() if x.strip("'\"")]
    newf: list = []
    for _i, ln in _sec_lines(d, "BACKUP"):
        m = re.match(r"\s*NEW:\s*(.+)$", ln)
        if m and m.group(1).strip().upper() not in ("NONE", "-"): newf += [x.strip("'\"` ") for x in m.group(1).split(",") if x.strip("'\"` ")]
    for i, c in cmds:
        for t in _write_targets(c):
            if matches(t, always) or re.search(r"[$()~<>]", t): continue
            done = matches(t, backed) or t in newf   # a patch target must ALSO be back upped (R-3: no backup, no restore)
            if not done: add("ERROR", "L11", i, f"{t!r} is written but neither backed up nor listed under `NEW:` -> R-3: no backup, no restore")
    for b in backed:
        if not matches(b, d["owns"]): add("WARN", "L11", 1, f"backup arg {b!r} is outside OWNS -> back up only what the card may change")
        if b in newf: add("ERROR", "L11", 1, f"{b!r} is both backed up and NEW -> a new file has no backup")
    for i, c in cmds:
        m = re.search(r"\baw\.py\s+patch\s+(.+)$", c)
        if m and len(m.group(1).split()) != 3: add("ERROR", "L12", i, "aw.py patch needs exactly 3 args (FILE OLD.txt NEW.txt) -> fix the row")
    ch = [(i, CHAIN_RE.match(L[i - 1])) for i, _ln in _sec_lines(d, "GATE")]; ch = [(i, m) for i, m in ch if m]; before = after = k = None
    if len(ch) != 1:
        add("ERROR", "L14", SEC.get("GATE", (1, 1))[0], f"GATE needs exactly one `CHAIN: ran=N +K -> ran=M (MEASURED|UNMEASURED)` line (found {len(ch)})")
    else:
        i, m = ch[0]; before, k, after = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if after != before + k: add("ERROR", "L14", i, f"CHAIN arithmetic: {before}+{k} != {after} -> fix ran= or k")
    pf = [(i, ln) for i, ln in _sec_lines(d, "PRE-FLIGHT") if ln.startswith("|")]; grow = [(i, ln) for i, ln in pf if "tools/gate.sh" in ln]
    if not grow: add("ERROR", "L15", SEC.get("PRE-FLIGHT", (1, 1))[0], "PRE-FLIGHT needs a `bash tools/gate.sh pre-<ID>` row -> R-1")
    for i, ln in grow:
        cells = [c for c in _cells(ln) if c.strip()]; cvec = re.search(r"count=(\d+)\s+min=(\d+)", cells[2] if len(cells) > 2 else "")
        if not cvec:
            add("ERROR", "L15", i, "gate row expects no `GATE OK count=N min=F` -> paste the measured line")
            continue
        if before is not None and int(cvec.group(1)) != before:
            add("ERROR", "L15", i, f"PRE-FLIGHT count={cvec.group(1)} != CHAIN ran={before} -> stale `ran=` from an older card")
        if int(cvec.group(2)) != floor: add("ERROR", "L15", i, f"PRE-FLIGHT min={cvec.group(2)} != live floor {floor} -> re-measure (ratchet)")
    if not any("integrity" in ln for _i, ln in pf):
        add("ERROR", "L15", SEC.get("PRE-FLIGHT", (1, 1))[0], "PRE-FLIGHT needs an `aw.py integrity` row expecting INTEGRITY OK")
    for i, ln in _sec_lines(d, "GATE"):   # L51 (S-85): a GATE gate.sh row expects the CHAIN ran=<after>; PRE-FLIGHT rows are L15's, a count in DRY-RUN PROOF is never read
        if d["infence"][i] or not (ln.startswith("|") and "tools/gate.sh" in ln and after is not None and after == before + k): continue
        cells = [c for c in _cells(ln) if c.strip()]; cm = re.search(r"count=(\d+)", cells[2] if len(cells) > 2 else "")
        if cm and int(cm.group(1)) != after: add("WARN" if d["lane"] == "SPEC" else "ERROR", "L51", i, f"GATE count={cm.group(1)} != CHAIN ran={after} -> the gate runs after the card's tests are added")
    for i, ln in enumerate(L, 1):
        if d["infence"][i] or (dr[0] < i < dr[1]) or PLACEHOLDER_RE.search(ln): continue
        for m in re.finditer(r"(?:min_tests=|min=|floor )(\d+)", ln):
            if int(m.group(1)) != floor: add("ERROR", "L16", i, f"{m.group(0)} != live floor {floor} -> stale number from an older card")
    at = SEC.get("AFTER", (0, 0))
    for i in range(at[0], at[1]):
        m = re.search(r"--raise\s+(\d+)", L[i - 1]) if i < len(L) else None
        if m and int(m.group(1)) != floor: add("WARN", "L16", i, "AFTER raises the floor to one card's count -> raise ONCE to the queue `final=`")
    allowed = {0, floor} | {x for x in (before, after, k) if x is not None}
    for name in TBL_SECS:
        n = 0
        rows = _sec_lines(d, name)
        for k, (i, ln) in enumerate(rows):
            if not ln.startswith("|") or d["infence"][i]: continue
            nxt = rows[k + 1][1] if k + 1 < len(rows) else ""
            if re.match(r"^\|?[\s:|-]+\|?\s*$", nxt) or re.match(r"^\|[\s:|-]+\|", ln): continue  # header + separator
            cells = [c.strip() for c in _cells(ln)]
            if cells and cells[0] == "": cells = cells[1:]
            if cells and cells[-1] == "": cells = cells[:-1]
            if len(cells) != 3 or set("".join(cells)) <= set("-: "): continue
            n += 1
            if not cells[0].isdigit() or int(cells[0]) != n: add("ERROR", "L17", i, f"table row # {cells[0]!r} should be {n} -> number the rows 1..n")
            if not cells[1]: add("ERROR", "L17", i, "empty action cell -> one command or one patch per row")
            if not (re.search(r"`[^`]+`", cells[2]) or re.search(r"\d", cells[2]) or re.search(r"(?i)UNMEASURED|record|none", cells[2])):
                add("ERROR", "L17", i, "Expected has no checkable output -> a span, a number, UNMEASURED, record or none")
            for tok in re.findall(r"`([^`]+)`", cells[2]) or [cells[2]]:
                for num in re.findall(r"\d{3,}", tok):
                    if int(num) not in allowed and num not in ctx.get("proof", ""):
                        sev = "ERROR" if d["status"] in ("READY", "RUNNING") else "WARN"
                        add(sev, "L18", i, f"expected number {num} is not in {{chain,floor}} nor DRY-RUN PROOF -> measure it or write UNMEASURED")
    if d["status"] in ("READY", "RUNNING") and d["lane"] in ("ROTE", "CENSUS"):
        blocks = [(a, b) for a, b, _lg in d["fenced"] if dr[0] <= a < dr[1]]
        if not blocks: add("ERROR", "L19", d["status_line"], "Status READY needs DRY-RUN PROOF -> run the card in a copy and paste the real output")
        elif ch and ch[0][1].group(4) == "MEASURED" and after is not None:
            pr = " ".join(x for a, b in blocks for x in L[a:b - 1])
            if f"count={after}" not in pr and f"ran={after}" not in pr:
                add("ERROR", "L19", dr[0], f"CHAIN says MEASURED but DRY-RUN PROOF shows no count={after}/ran={after} -> paste it or mark UNMEASURED")
    for i, c in cmds:
        try: shlex.split(c.replace("|", " "))
        except ValueError: add("ERROR", "L23", i, "unbalanced quote -> an apostrophe inside a single-quoted grep ends the string")
        if re.search(r"<<-?\s*[A-Za-z_]", c): add("ERROR", "L23", i, "unquoted heredoc (<<EOF) -> use <<'EOF' or $ and backticks expand")
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_]\w*)['\"]?", c)
        if m and not re.search(rf"(?m)^{re.escape(m.group(1))}\s*$", c):
            add("ERROR", "L23", i, f"heredoc {m.group(1)} has no closing line in the same command -> the rest of the card becomes its body")
    out += _sh_blocks([fb for fb in d["fenced"] if not (dr[0] <= fb[0] < dr[1])], L); out += [("ERROR", "L47", i, "' & ' in a shell block -> the Hermes terminal refuses it (a heredoc body too under `timeout`): use && or one command per line") for a, b, lg in d["fenced"] if lg in ("bash", "sh", "shell", "console") and d["lane"] in ("ROTE", "CENSUS") and not (dr[0] <= a < dr[1]) for i, x in enumerate(L[a:b - 1], a + 1) if re.search(r"(?:^|\s)&(?:\s|$)", x)]; rp = SEC.get("RED PROOF", (0, 0))
    for sn in ("PRE-FLIGHT", "STEPS", "GATE", "BACKUP"):   # L48: the LAW-3 prefix on every numbered command row and every BACKUP command line (mirrors .aw/checks.d/card_law3.py)
        for i, x in _sec_lines(d, sn):
            if sn == "BACKUP": x = "| 0 | " + x if x.startswith("`") and not x.startswith("```") else ""  # a BACKUP command line starts with one backtick; fence markers, NEW: lines and prose are not commands
            m = re.match(r"\|\s*\d+\s*\|\s*(?:RED: |GREEN: )?(`+)(.*?)\1", x)
            sp = m.group(2).strip() if m else None
            p = re.match(r"timeout --signal=KILL [0-9]+ (\S+)", sp or "")
            if sp is not None and not (p and not re.match(r"[A-Za-z_]\w*=|\(", p.group(1))) and d["lane"] in ("ROTE", "CENSUS", "SPEC"): add("ERROR" if d["lane"] != "SPEC" else "WARN", "L48", i, "command row without `timeout --signal=KILL <n> ` + a plain command -> the worker re-types it (F-05)")
    first = next((L[i - 1].strip() for i in range(rp[0] + 1, rp[1]) if i < len(L) and L[i - 1].strip()), "")
    if not first: add("ERROR", "L35", rp[0] or 1, "RED PROOF is empty -> R-6: paste the failing line")
    elif d["lane"] == "ROTE" and not (re.match(r"(?i)n/a", first) and len(first) >= 13) and \
            not (re.search(r"(?i)step\s+(\d+)", first) and "fail" in first.lower()):
        add("ERROR", "L35", rp[0], "ROTE RED PROOF must name the failing step + 'fail' or start `n/a <reason>`")
    elif d["lane"] == "CENSUS" and not re.match(r"(?i)n/a", first): add("ERROR", "L35", rp[0], "CENSUS RED PROOF must start `n/a` (report-only lane)")
    if d["id"]:
        for i, c in cmds:
            for m in re.finditer(r"(?:aw\.py\s+(?:start|backup|restore|audit)|(?:gate|re_audit)\.sh)\s+(?:pre-)?((?:T|CHK|SPEC)-\d{3,5})", c):
                if m.group(1) != d["id"]: add("ERROR", "L38", i, f"command names {m.group(1)} but this is {d['id']} -> templated from a neighbour")
            for m in re.finditer(r"(?:gate_output|backups)/((?:T|CHK|SPEC)-\d{3,5})", c):
                if m.group(1) != d["id"]: add("ERROR", "L38", i, f"evidence path names {m.group(1)} but this is {d['id']}")
    gr = [(i, ln) for i, ln in _sec_lines(d, "GATE") if ln.startswith("|")]
    if gr and not any("tools/gate.sh" in ln for _i, ln in gr):
        add("ERROR", "L40", SEC.get("GATE", (1, 1))[0], "GATE needs a `bash tools/gate.sh <ID>` row expecting `GATE OK count=<after>`")
    if gr:
        last_i, last = gr[-1]
        if not re.search(r"(?:re_audit\.sh|aw\.py\s+audit)\s+" + re.escape(d["id"] or "?"), last) or "AUDIT PASS" not in last:
            add("ERROR", "L40", last_i, "the LAST GATE row must be `re_audit.sh <ID>` expecting `AUDIT PASS` -> R-10")
        m = re.search(r"OWNS='([^']*)'", "\n".join(ln for _i, ln in gr))
        if m:
            if {x.strip() for x in m.group(1).split(",") if x.strip()} != set(d["owns"]):
                add("ERROR", "L40", last_i, "GATE OWNS='...' != the OWNS section -> a false OUT FAIL on correct work")
        elif d["lane"] == "ROTE": add("WARN", "L40", last_i, "no OWNS='...' on the re_audit row -> `audit` sees no scope (UNMEASURED)")
    for rid, sev, scope, lanes, ext, rx_s, msg in FAMILY:   # spec rows are (id, E|W, scope, lanes, ext, regex, msg)
        if d["lane"] and d["lane"][0] not in lanes: continue
        sev = "ERROR" if sev == "E" else "WARN"
        rx = re.compile(rx_s, re.I if rid in ("L21", "L22") else 0)
        if scope == "cmd":
            for i, c in cmds:
                if rx.search(c): add(sev, rid, i, msg)
        elif scope == "body":
            for a, b, _lg in d["fenced"]:
                if rx.search("\n".join(L[a:b - 1])): add(sev, rid, a, msg)
        elif scope == "exp":
            for name in TBL_SECS:
                for i, ln in _sec_lines(d, name):
                    cells = [c for c in _cells(ln) if c.strip()]
                    if ln.startswith("|") and len(cells) > 2 and rx.search(cells[2]): add(sev, rid, i, msg)
        else:
            for i in range(1, len(L) + 1):
                if not d["infence"][i] and not (dr[0] < i < dr[1]) and rx.search(prose(i)): add(sev, rid, i, msg)
    pl = path.resolve().parent.parent / "PLAN_latest.md"   # S-83 L50 / S-120 L52: the plan of the project the card sits in (<root>/.hermes/plans/cards/<card>.md); no plan -> no check
    if path.resolve().parent.name == "cards" and pl.is_file():
        PL = rtext(pl).splitlines(); proof = "\n".join(L[dr[0]:dr[1] - 1]) if dr[0] else ""; sev = "WARN" if d["lane"] == "SPEC" else "ERROR"
        refs = [(i, {int(x) for x in m.group(1).split(",")}) for i in range(1, len(L) + 1) if not d["infence"][i] and not (dr[0] <= i < dr[1]) and (m := re.match(r"Plan refs: (\d+(?:,\d+)*)\s*$", L[i - 1]))]
        cited, at = set().union(*(s for _i, s in refs)), (refs[0][0] if refs else 1)
        sids = sorted(set(re.findall(r"S-\d+[a-z]?", L[0] if L else "")))
        rxs = [re.compile(r"(?<![\w-])" + re.escape(s) + r"(?![\w])") for s in sids]   # whole token: S-42 does not match S-42b
        for s, rx in zip(sids, rxs):
            need = sorted(i for i, ln in enumerate(PL, 1) if rx.search(ln) and i not in cited)
            if need: add(sev, "L50", at, f"Plan refs lacks PLAN_latest.md:{','.join(map(str, need))} (lines naming {s}) -> read each line, cite it")
        for n in sorted(cited) if sids else []:
            if not (1 <= n <= len(PL) and any(rx.search(PL[n - 1]) for rx in rxs)): add("WARN", "L50", at, f"Plan refs cites PLAN_latest.md:{n} which names none of {', '.join(sids)} (stale after a plan edit) -> re-read it")
        for n in sorted(cited):   # L52 (P-27): not waivable in any lane
            if 1 <= n <= len(PL) and PL[n - 1].lstrip().startswith("EXPECT ") and PL[n - 1].strip() not in proof: add("ERROR", "L52", at, f"DRY-RUN PROOF lacks PLAN_latest.md:{n} EXPECT line -> copy it verbatim")
    fl = [i for i, ln in enumerate(L, 1) if ln.startswith("```")]   # L53 (S-121, P-28): an odd fence count swallows the rest of the card; a template H2 repeated outside fences
    if len(fl) % 2: add("ERROR", "L53", fl[-1], f"{len(fl)} lines start with three backticks (odd) -> the last one, line {fl[-1]}, has no partner and swallows the rest of the card; close it")
    tp = path.resolve().parent.parent / "TASK_CARD.template.md"   # the template of the project the card sits in; none -> no heading half
    for h in sorted({x for x, _i in parse_card(rtext(tp))["heads"]} if tp.is_file() else []):
        at = [i for x, i in d["heads"] if x == h]
        if len(at) > 1: add("ERROR", "L53", at[1], f"`## {h}` appears {len(at)} times outside fences (first repeat: line {at[1]}) -> a template section appears once")
    sev = "WARN" if d["lane"] == "SPEC" else "ERROR"   # L54-L57 (S-128, PLAN 63.2): free barriers for F-02, F-11, F-12, F-31; ERROR in ROTE/CENSUS, WARN in SPEC like L51
    insec = lambda i, names: any(s in d["secs"] and d["secs"][s][0] < i < d["secs"][s][1] for s in names)
    gids = {m.group(1) for s in ("PRE-FLIGHT", "GATE") for i, ln in _sec_lines(d, s) if ln.startswith("|") and not d["infence"][i] for m in re.finditer(r"tools/gate\.sh\s+([\w.-]+)", ln)}
    for i, c in cmds:   # L54 (F-02): gate.sh <X> writes gate_output/<X>.txt itself
        for t in _write_targets(c) if insec(i, ("PRE-FLIGHT", "STEPS")) else []:
            m = re.fullmatch(r"(?:\.hermes/plans/)?gate_output/([\w.-]+)\.txt", t)
            if m and m.group(1) in gids: add(sev, "L54", i, f"write target {t!r} is the file gate.sh {m.group(1)} owns (gate_output/{m.group(1)}.txt) -> write gate_output/{m.group(1)}.<suffix>.txt")
    rows = [(i, [c for c in _cells(ln) if c.strip()]) for s in ("PRE-FLIGHT", "GATE") for i, ln in _sec_lines(d, s) if ln.startswith("|") and not d["infence"][i]]
    if any("INTEGRITY OK" in (cl[2] if len(cl) > 2 else "") for _i, cl in rows):   # L55 (F-11): the proof contradicts a row that expects INTEGRITY OK
        for i, ln in _sec_lines(d, "DRY-RUN PROOF"):
            if ln.lstrip().startswith("INTEGRITY FAIL"): add(sev, "L55", i, f"DRY-RUN PROOF line {ln.strip()[:60]!r} contradicts the row expecting INTEGRITY OK -> the proof contradicts the row; fix the tree or the expectation")
    root = path.resolve().parents[3] if len(path.resolve().parents) > 3 else None   # L56 (F-12): a pinned sha256 prefix must be the real file's; a missing file may be NEW
    for i, cl in rows:
        m = re.search(r"sha256sum\s+([^\s`|;&]+)", cl[1]) if len(cl) > 2 else None; h = re.search(r"`([0-9a-f]{8,64})`", cl[2]) if m else None
        f = root / m.group(1) if root and m and h else None
        if f and f.is_file():
            real = hashlib.sha256(f.read_bytes()).hexdigest()
            if not real.startswith(h.group(1)): add(sev, "L56", i, f"sha256sum {m.group(1)} expects `{h.group(1)}` but the file's sha256 starts {real[:12]} -> pin `{real[:12]}`")
    for i, ln in _sec_lines(d, "OWNS"):   # L57 (F-31): one path per OWNS bullet, no text after it
        if d["infence"][i] or not ln.strip().startswith("-"): continue
        body = ln.strip()[1:].strip(); sp = re.search(r"`([^`]+)`", body); rest = body[sp.end():] if sp else body[len(body.split()[0]):] if body.split() else ""
        if rest.strip(): add(sev, "L57", i, f"OWNS bullet has text after the path ({rest.strip()[:40]!r}) -> one path per bullet, no comment; NEW goes to the BACKUP `NEW:` line")
    for a, b, lang in d["fenced"]:   # L58 (F-04, F-46): a heredoc body over 4000 B is re-typed by a worker; keep the bytes in a payload file and `cp` it
        if lang not in ("bash", "sh", "shell", "console", "```", "~~~") or not insec(a, CMD_SECS) or (dr[0] <= a < dr[1]): continue
        tag = None; opener = 0; size = 0
        for i in range(a + 1, b):
            ln = L[i - 1]
            if tag:
                if ln.strip() == tag:
                    if size > 4000: add(sev, "L58", opener, f"heredoc body is {size} B, over 4000 -> a worker re-types it (F-04, F-46): keep the bytes in a payload file and `cp` it")
                    tag = None
                else: size += len(ln.encode("utf-8")) + 1
                continue
            m = re.search(r"<<-?\s*['\"]?([A-Za-z_]\w*)['\"]?", ln)
            if m: tag = m.group(1); opener = i; size = 0
    for i, ln in enumerate(L, 1):   # L59 (P-38, Q-163.2): the same timeout judge as .aw/checks.d/row_timeouts.py, per card row: KILL <= 590, and gate/re_audit/audit/selftest rows >= 300
        if not ln.lstrip().startswith("|"): continue
        for m in re.finditer(r"timeout --signal=KILL (\d+) ([^`]*)", ln):
            s = int(m.group(1))
            if s > 590: add(sev, "L59", i, f"timeout --signal=KILL {s} is over 590 -> the Hermes foreground limit is 600 s; use 590 at most")
            elif s < 300 and re.search(WHOLE_RUN, m.group(2)): add(sev, "L59", i, f"timeout --signal=KILL {s} is under 300 on a gate/audit/selftest row -> use 300 to 590")
    for i, ln in enumerate(L, 1):   # L60 (P-35, D-111): same judge as .aw/checks.d/vacuous_pipe.py parse()+is_pipe(): a numbered row whose first backtick span pipes without pipefail reports the exit of the last command only
        m = re.match(r"\|\s*\d+\s*\|\s*", ln)
        if not m: continue
        c = ln[m.end():]
        for tg in ("RED: ", "GREEN: "):
            if c.startswith(tg): c = c[len(tg):]
        if not c.startswith("`"): continue
        tk = "``" if c.startswith("``") else "`"
        e = c.find(tk, len(tk))
        sp = (c[len(tk):e] if e >= 0 else c[len(tk):]).strip()
        if "|" in sp.replace("||", "") and "pipefail" not in sp: add(sev, "L60", i, "the command pipes (`a | b`) without pipefail -> the row reports the exit of the last command only (F-49); write `timeout --signal=KILL <s> bash -o pipefail -c '<cmd>'`")
    if d["status"] in ("READY", "RUNNING") and dry_units(d):   # L61 (S-167, P-41): the proof must carry the `ROWS sha=` that `aw.py dry-run <ID>` prints for the CURRENT command rows
        proof61 = "\n".join(L[dr[0]:dr[1] - 1]) if dr[0] else ""
        if f"ROWS sha={dry_sha(d)}" not in proof61: add(sev, "L61", dr[0] or d["status_line"], f"DRY-RUN PROOF lacks `ROWS sha={dry_sha(d)}` of the current command rows -> run `aw.py dry-run {d['id'] or path.stem}` and paste its first line")
    if "max_call" in ctx:   # L62 (S-194, P-11, D-150): a fence as the worker sends it (`cd "<root>" && ` + block) over the host's argv limit can lose its tail; the number is the Author's/architect's (tools/kit.env MAX_CALL), never a default
        mc = ctx["max_call"]
        if mc is None: add("INFO", "L62", 1, "MAX_CALL unset: run aw.py doctor")
        else:
            pre62 = 'cd "' + str(ctx.get("root", "")) + '" && '
            for a, b, lang in d["fenced"]:
                if lang not in ("bash", "sh", "shell", "console", "```", "~~~") or not insec(a, CMD_SECS) or (dr[0] <= a < dr[1]): continue
                n62 = len(pre62) + len("\n".join(L[a:b - 1]))
                if n62 > mc: add("ERROR", "L62", a, f"fence at line {a} is {n62} chars as sent (`cd \"<root>\" && ` + block), over MAX_CALL={mc} -> split it into shorter blocks or `cp` a payload file")
    if d["status"] in ("READY", "RUNNING") and ctx.get("root"):   # L63 (S-297, Q-256): a row close to its KILL in the dry run is killed in the worker's run (T-143: 524 s of 590)
        f63 = Path(ctx["root"]) / ".hermes/plans/gate_output" / f"{d['id'] or path.stem}.dryrun.txt"
        ev = rtext(f63).split("\n") if f63.is_file() else [""]
        if f"ROWS sha={dry_sha(d)}" in ev[0]:
            took = dict(re.findall(r" (\d+)=(\d+\.\d)", next((x for x in ev if x.startswith("DRY-RUN SECONDS ")), "")))
            for k, (_s, i, t) in enumerate(dry_units(d), 1):
                s = took.get(str(k), "0"); kill = sum(map(int, re.findall(r"timeout --signal=KILL (\d+)", t)))
                if kill and 4 * float(s) > 3 * kill: add("WARN" if re.search(WHOLE_RUN, t) else "ERROR", "L63", i, f"row took {s} s in the dry run under KILL {kill}, over 3/4 -> split the row, or repeat the dry run when no other suite runs")
    t64 = Path(ctx["root"]) / ".hermes/plans/TASK_CARD.template.md" if ctx.get("root") else None   # L64 (S-324) asks only where the project's own template names the line
    if d["status"] in ("TODO", "READY", "RUNNING") and t64 and t64.is_file() and "RED EXPECT:" in rtext(t64):
        named = any(x.startswith("RED EXPECT:") and x[11:].strip() and not d["infence"][i] and not dr[0] <= i < dr[1] for i, x in enumerate(L, 1))
        red64 = rf"(?:>>?|\btee(?:\s+-a)?)\s*[\"']?(?:\S*/)?gate_output/{re.escape(d['id'] or path.stem)}\.red\.txt"
        hit = next((i for i, c in cmds if re.search(red64, c)), None)
        if hit and not named: add("WARN", "L64", hit, "the card writes a red file and has no `RED EXPECT: <text>` line -> add the text the RED run must fail with")
    return sorted(set(out), key=lambda x: (x[2], x[1], x[0], x[3]))
def _owns_cell(v: str) -> list:
    return [x.strip().strip("`") for x in v.split(",") if x.strip().strip("`")]
