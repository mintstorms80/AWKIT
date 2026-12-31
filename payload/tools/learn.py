#!/usr/bin/env python3
"""learn.py - read-only self-improvement miner. Reads THIS project's own registers and prints barrier suggestions.
Usage: python3 -I -B tools/learn.py [project_root] [--write]    (--write only fills .hermes/plans/LEARN_latest.md)
Last line: `LEARN OK` or `LEARN SUGGEST <n>`. Every suggestion cites file:line. It never edits code, ratchet, ledger or cards.
Suggestions are CANDIDATES: the Architect verifies one cited line, then records a PROPOSALS row (aw.py improve tracks it)."""
import json, re, subprocess, sys
from collections import Counter, defaultdict
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
ROOT = Path(args[0] if args else ".").resolve()
PL = ROOT / ".hermes" / "plans"
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

def lines(p):
    try:
        return p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

# generic kit pitfalls: family -> (regex, barrier to propose when it recurs)
FAMILIES = {
    "out-of-OWNS": (r"out of owns|outside owns|вън от owns|извън owns", "tighten the card OWNS or add the file to .aw/frozen.txt"),
    "gate-count-0": (r"count=0|no tests ran|collected 0", "a gate that counts 0 is a false green: keep the NO TESTS RAN guard, check PYTHONPATH"),
    "encoding": (r"cp1252|UnicodeEncodeError|UnicodeDecodeError|mojibake", "force UTF-8 in the card commands; add a .aw/checks.d ZERO check for U+FFFD"),
    "path-quoting": (r"\bmsys\b|\bwsl\b|path with a space|cannot change to|no such file or directory", "write native C:/ paths in the cards and put a pre-flight `test -f` assert first"),
    "timeout": (r"timed out|\btimeout\b", "split the step or give the command a bounded subset; never an open recursive scan"),
    "hand-edit": (r"hand-edit|edited by hand|ръчно редакт", "an integrity baseline entry or a generator-owned header; refuse hand edits in a check"),
    "unmeasured-claim": (r"should work|should pass|seems to|probably fixed|би трябвало|непроверен|вероятно е", "demand the gate_output path in the card; no number without a command"),
    "git-anchor": (r"no commit|uncommitted|not a git repository|няма commit", "first VCS commit before the worker starts (Author decision)"),
    "deferral": (r"deferred|отложен|отлага|next phase|later phase|out of scope|извън обхват", "defer only when BLOCKED (impossible here, infrastructure missing, or a stated invariant): name which + the proving command; a scope cut is the Author's call"),
    "placeholder": (r"\bTBD\b|placeholder|n/a\b", "a ZERO check under .aw/checks.d that scans the deliverables"),
}
PROSE_ONLY = {"deferral", "placeholder"}
out = []

def sug(kind, evidence, barrier):
    out.append(f"LEARN SUGGEST {kind} | {evidence} | barrier: {barrier}")

# 1. recurring pitfall families: the 4 registers + red run files (S-91: an occurrence is a real line, not the kit's own text)
if not PL.is_dir():
    print(f"LEARN BLIND no .hermes/plans under {ROOT}")
    sys.exit(3)
_rx = next((ln.split("=", 1)[1] for ln in lines(ROOT / "tools" / "kit.env") if ln.startswith("FAIL_REGEX=")), None)
try:
    FAIL_RX = re.compile(_rx) if _rx else None  # no key = matches nothing (the engine's `$^`): no default pattern here
except re.error:
    FAIL_RX = None
LAW3 = re.compile(r"timeout\s+(--signal=\S+|-s\s+\S+)\s+\d+")
SRC = [p for n in ("WORKLOG.md", "AUDIT_LEDGER.md", "ARCHITECT_FEEDBACK.md", "QUESTIONS.md") if (p := PL / n).exists()] + sorted((PL / "questions").glob("Q-*.md"))
_GD = PL / "gate_output"
def _red(p):
    return FAIL_RX and (lines(p) or [""])[0].startswith("$ ") and FAIL_RX.search(chr(10).join(lines(p)))
RUNS = [p for p in (sorted(_GD.glob("*.txt")) if _GD.is_dir() else []) if _red(p)]
_CP = [p for p in sorted((_GD / "fail").glob("*.txt")) if _red(p)]  # S-90 copies; direct children only (no rglob)
for p in list(RUNS):  # the red <name>.txt is the twin of its newest copy: drop one copy with the same lines
    twin = next((c for c in reversed(_CP) if lines(c) == lines(p)), None)
    if twin:
        _CP.remove(twin)
RUNS += _CP
hits = defaultdict(list)
for p in SRC + RUNS:
    skip = False
    for i, ln in enumerate(lines(p), 1):
        if p.name == "AUDIT_LEDGER.md" and ln.startswith(("## ", "### ")):
            skip = ln.startswith("### ") and ("RE-AUDIT" in ln or "ARCH-ACCEPT" in ln)
        if skip or "LEARN SUGGEST" in ln or (p in RUNS and ln.startswith(("PASS", "ok", "OK"))):
            continue
        if ln.lstrip().startswith(("#", "|", "-", "*")) or p in RUNS:
            for fam, (rx, _) in FAMILIES.items():
                if fam in PROSE_ONLY and ln.lstrip().startswith("|"):
                    continue  # a register table row names a finding, it is not a decision to defer
                if re.search(rx, LAW3.sub("", ln) if fam == "timeout" else ln, re.I):
                    hits[fam].append(f"{p.name}:{i}")
for fam, h in sorted(hits.items(), key=lambda kv: -len(kv[1])):
    if len(h) >= 3:
        sug("recurring-" + fam, f"{len(h)} hits, e.g. {', '.join(h[:3])}", FAMILIES[fam][1])

# 1b. blind checks: a checks.d script that prints ZERO but can never fail when it scanned nothing passes in silence
for p in sorted((ROOT / ".aw" / "checks.d").glob("*.py")):
    t = "\n".join(lines(p))
    if "ZERO" in t and not re.search(r"sys\.exit|raise |assert |\bexit\(", t):
        sug("blind-check", f"{p.name} prints ZERO and has no liveness guard", "fail when it scanned 0 files (assert scanned > 0): a rule that stopped detecting passes in silence")

# 2. unstable cards: several WORKLOG entries for one id with a FAIL/STOP among them
wl = PL / "WORKLOG.md"
wl_text = "\n".join(lines(wl))
runs = defaultdict(list)
cur = None
NONE = {"", "няма", "none", "no files", "-", "n/a", "no", "nothing"}
for i, ln in enumerate(lines(wl), 1):
    mf = re.match(r"\s*-\s*(Файлове|Files)\s*:\s*(.*)", ln)
    if mf and cur and cur[1] == "PASS" and mf.group(2).strip(" .`*-—").lower() in NONE and not cur[0].startswith(("CHK", "AUD")):
        sug("empty-pass", f"{cur[0]} PASS lists no changed file, WORKLOG.md:{i}", "a PASS with an empty diff is a refusal: require a file in OWNS to change, or lane it CENSUS")
    if ln.startswith("## ") and "|" in ln:
        cells = [c.strip() for c in ln[3:].split("|")]
        st = next((c.split()[0].upper() for c in cells if re.match(r"(PASS|FAIL|STOP|RED)\b", c, re.I)), None)
        cid = next((c for c in cells if re.fullmatch(r"[A-Z]+-?[A-Z0-9.]*\d[\w.]*", c)), None)
        if st and cid:
            runs[cid].append((st, i))
            cur = (cid, st)
for cid, r in runs.items():
    bad = [x for x in r if x[0] in ("FAIL", "STOP")]
    # a card whose latest run PASSed, or that a later entry says it replaces/supersedes, is resolved, not unstable
    if r[-1][0] == "PASS" or re.search(rf"(replaces|supersedes|superseded by)\W+(\w+\W+)?{re.escape(cid)}\b", wl_text, re.I):
        continue
    if len(bad) >= 3:
        sug("third-fail", f"{cid}: {len(bad)} FAIL/STOP of {len(r)} runs, WORKLOG.md:{bad[0][1]}", "3+ failures = the design is wrong, not the card: STOP, a QUESTION with options, no further attempt")
    elif len(bad) >= 2:
        sug("unstable-card", f"{cid}: {len(bad)} FAIL/STOP of {len(r)} runs, WORKLOG.md:{bad[0][1]}", "split the card or add a pre-flight assert; do not re-send it unchanged")
tot = sum(len(r) for r in runs.values())
fails = sum(1 for r in runs.values() for x in r if x[0] in ("FAIL", "STOP"))
if tot >= 10 and fails * 5 > tot:
    sug("high-fail-rate", f"{fails}/{tot} worklog runs FAIL/STOP", "lane every judgement step as SPEC; check card-lint ERRORs were zero before shipping")

# 3. open findings: the FIRST row of an id sets severity and status; a later `STATUS AUD-NN <STATE>` or `STATUS AUD-NN <YYYY-MM-DD>[:] <STATE>` wins (S-92)
led = lines(PL / "AUDIT_LEDGER.md")
st = {}   # AUD-NN -> [severity, is_open (None = no readable status), first line]
SHAPE = re.compile(r"\bSTATUS (AUD-\d+)\s+(?:\d{4}-\d{2}-\d{2}:?\s+)?(OPEN|AUTHOR|FIXED|WONTFIX)\b")
badl = []   # lines where `STATUS AUD-NN` occurs more often than the two shapes match (AGENTS.md:7: named, never guessed)
for i, ln in enumerate(led, 1):
    m = re.search(r"\b(AUD-\d+)\b\s*\|\s*(CRIT|HIGH|MED|LOW)\b(.*)", ln) or re.match(r"- (AUD-\d+) \((CRIT|HIGH|MED|LOW)\b(.*)", ln)   # S-188: the bullet shape `- AUD-NNN (SEV, ...): ... STATUS OPEN.` is a finding row too
    if m and m.group(1) not in st:
        s = re.search(r"(?:\||\bSTATUS)\s*(OPEN|AUTHOR|FIXED|WONTFIX)\b", m.group(3))
        st[m.group(1)] = [m.group(2), (s.group(1) in ("OPEN", "AUTHOR")) if s else None, i]
    got = SHAPE.findall(ln)
    for sid, state in got:
        if sid in st:
            st[sid][1] = state in ("OPEN", "AUTHOR")
    if len(re.findall(r"\bSTATUS (AUD-\d+)\b", ln)) > len(got):
        badl.append(i)
openr = [(k, v[0], v[2]) for k, v in st.items() if v[1]]
hi = [x for x in openr if x[1] in ("CRIT", "HIGH")]
if hi:
    sug("open-severe", f"{len(hi)} CRIT/HIGH OPEN: {', '.join(x[0] for x in hi[:5])}, AUDIT_LEDGER.md:{hi[0][2]}", "a card or a QUESTION per finding before any new feature")
if len(openr) >= 8:
    sug("ledger-backlog", f"{len(openr)} OPEN findings", "one cleanup queue; findings older than the last release get WONTFIX or a card")
nost = [k for k, v in st.items() if v[1] is None]
if nost or badl:
    sug("status-unreadable", f"{len(nost)} findings without a status ({', '.join(nost[:5])}), {len(badl)} STATUS lines in no accepted shape, AUDIT_LEDGER.md:{', :'.join(str(n) for n in badl[:3])}", "state each finding in its row (`| OPEN|AUTHOR|FIXED|WONTFIX`) or in a later `STATUS AUD-NN <STATE>` / `STATUS AUD-NN <YYYY-MM-DD>: <STATE>` line, one id per line (ARCHITECT.md:47)")

# 4. ratchet lag: newest measured passing count vs the floor
try:
    floor = json.loads((ROOT / ".aw" / "ratchet.json").read_text(encoding="utf-8")).get("min_tests", 0)
except Exception:
    floor = None
best = None
for p in sorted((PL / "gate_output").glob("*.txt"), key=lambda q: q.stat().st_mtime, reverse=True)[:6] if (PL / "gate_output").is_dir() else []:
    t = "\n".join(lines(p)[-12:])
    m = re.search(r"(\d+) passed|Ran (\d+) tests|count=(\d+)", t)
    if m and "FAIL" not in t.split("\n")[-1]:
        best = (int(next(g for g in m.groups() if g)), p.name)
        break
if floor is not None and best and best[0] - floor >= 10:
    sug("ratchet-lag", f"floor {floor} vs measured {best[0]} in {best[1]}", "Architect only: after a PASSing queue run `aw.py ratchet --raise N --i-am-architect`")

# 4b. stale gate: tracked source newer than the newest gate output = every PASS/number after it is UNPROVEN until the gate is re-run
_g = list((PL / "gate_output").glob("*.txt")) if (PL / "gate_output").is_dir() else []
if _g:
    _t = max(p.stat().st_mtime for p in _g)
    try:
        _tr = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.splitlines()
    except Exception:
        _tr = []
    _nw = [f for f in _tr if not f.startswith((".hermes/", ".aw/")) and (ROOT / f).is_file() and (ROOT / f).stat().st_mtime > _t + 2]
    if _nw:
        sug("stale-gate", f"{len(_nw)} tracked file(s) newer than the newest gate output, e.g. {', '.join(_nw[:3])}", "re-run `bash tools/gate.sh active` before trusting any PASS or WORKLOG number")

# 4c. stale task-start: `aw.py audit` diffs against .aw/task-start, so commits made after it (a kit upgrade, a hand fix) show as "outside OWNS" and audit FAILs on a clean tree
_ts = ROOT / ".aw" / "task-start"
if _ts.is_file():
    try:
        _n = int(subprocess.run(["git", "rev-list", "--count", f"--since={int(_ts.stat().st_mtime)}", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip() or 0)
    except Exception:
        _n = 0
    if _n >= 3:  # ponytail: fixed threshold of 3 commits; measured 17 and 12 on two projects, tune if it fires on an active task
        sug("stale-task-start", f"{_n} commits since .aw/task-start", "`aw.py audit` will list files changed by those commits as outside OWNS: run `aw.py start <next card>` before the next audit, and read an `OWNS n outside OWNS` FAIL against this")

# 4d. CR CR LF: a text-mode rewrite on Windows turns every LF into CR CR LF, which changes every byte of an append-only register and trips the ledger tripwire on the next re_audit
_CCL = bytes([13, 13, 10])
_cc = [f.name for f in sorted(PL.glob("*.md")) if _CCL in f.read_bytes()]
if _cc:
    sug("crcrlf", f"{', '.join(_cc[:3])} hold CR CR LF line endings", "re-write as LF with the same bytes otherwise (replace CR CR LF and CR LF by LF), prove the old file is a prefix of the result, then re-record .aw/ledger.json; write registers in binary mode")

# 5. hot files: touched by many worklog entries and not frozen (the places the next regression will come from)
touch = Counter()
for ln in lines(wl):
    m = re.match(r"\s*-\s*(Файлове|Files)\s*:\s*(.*)", ln)
    if m:
        for t in re.findall(r"[\w./\\-]+\.\w{1,5}", m.group(2)):
            touch[t.replace("\\", "/")] += 1
for f, n in [x for x in touch.most_common(8) if not x[0].startswith((".hermes/", ".aw/"))][:3]:
    if n >= 6:
        sug("hot-file", f"{f} touched in {n} worklog entries", "an independent .aw/checks.d check that does not import it, or split the file")

# 6. repeated feedback topics already seen twice but never automated
fb = defaultdict(list)
for i, ln in enumerate(lines(PL / "ARCHITECT_FEEDBACK.md"), 1):
    m = re.match(r"##\s+\S+\s*\|\s*F-\d+\s*\|\s*([^|]+)\|", ln)
    if m:
        fb[m.group(1).strip().lower()].append(i)
for k, v in fb.items():
    if len(v) >= 2 and not re.search(r"AUTOMATED", "\n".join(lines(PL / "ARCHITECT_FEEDBACK.md")[v[0] - 1:v[0] + 1]), re.I):
        sug("repeated-feedback", f"'{k}' x{len(v)}, ARCHITECT_FEEDBACK.md:{v[0]}", "automate it (check/guard/AGENTS line) - see SELF_IMPROVE.md section 2")

# 7. guardrails and steering size (retro: a shipped guard that is switched off, an AGENTS.md that sprawls)
cfg = ROOT / ".git" / "config"
if (ROOT / ".githooks" / "pre-commit").exists() and cfg.exists() and "hooksPath" not in "\n".join(lines(cfg)):
    sug("guardrail-off", ".githooks/pre-commit shipped, core.hooksPath unset", "Author decision: `git config core.hooksPath .githooks` makes integrity a commit-time guard")
ag = ROOT / "AGENTS.md"
if ag.exists() and len(ag.read_text(encoding="utf-8", errors="replace")) > 6500:
    sug("steering-sprawl", f"AGENTS.md is {len(ag.read_text(encoding='utf-8', errors='replace'))} chars (> 6500)", "Author: move mechanical rules to .aw/checks.d, judgement rules behind a pointer, delete no-op sentences")

# 8. kit-behind: this project's kit is older than the kit named by KIT_HOME in tools/kit.env; silent when the key or the path is missing
def _ver(p):
    try:
        return tuple(int(x) for x in p.read_text(encoding="utf-8").strip().split("."))
    except (OSError, ValueError):
        return None
_kh = next((ln.split("=", 1)[1].strip() for ln in lines(ROOT / "tools" / "kit.env") if ln.startswith("KIT_HOME=")), "")
_pv, _kv = _ver(ROOT / ".aw" / "KIT_VERSION"), _ver(Path(_kh) / "payload" / ".aw" / "KIT_VERSION") if _kh else None
if _pv and _kv and _pv < _kv:
    sug("kit-behind", f".aw/KIT_VERSION {'.'.join(map(str, _pv))} < {'.'.join(map(str, _kv))} at KIT_HOME {_kh}", "double-click UPGRADE_KIT.cmd (dry-run first, one key applies), then the Architect re-baselines")

# 9. stale-proposal: a P-NN row still PROPOSED while >= 3 METRICS rows were written after its date
_md = [m.group(1) for ln in lines(PL / "METRICS.md") if (m := re.match(r"\|\s*(\d{4}-\d\d-\d\d)\s*\|", ln))]
for i, ln in enumerate(lines(PL / "PROPOSALS.md"), 1):
    c = [x.strip() for x in ln.strip().strip("|").split("|")]
    if len(c) >= 7 and re.fullmatch(r"P-\d+", c[0]) and re.fullmatch(r"\d{4}-\d\d-\d\d", c[1]) and c[-2].upper() == "PROPOSED":
        n = sum(d > c[1] for d in _md)
        if n >= 3:
            sug("stale-proposal", f"{c[0]} PROPOSED since {c[1]}, {n} later METRICS rows, PROPOSALS.md:{i}", "decide it: ACCEPTED with a card, REJECTED with the reason, or NO_EFFECT; a proposal nobody moves is noise")

# 10. LEARN_ACK.md (D-89, S-93): the LAST row of a Key decides; a suggestion stays hidden while its count < Hits + 3; an unreadable row hides nothing
ack, badr = {}, 0
for ln in lines(PL / "LEARN_ACK.md"):
    c = [x.strip() for x in ln.strip().strip("|").split("|")]
    if ln.startswith("|") and c[0] != "Key" and not re.fullmatch(r"[-: ]+", c[0]):
        ok = len(c) >= 4 and re.fullmatch(r"[0-9]+", c[1]) is not None and bool(c[3])
        badr += not ok
        ack[c[0]] = int(c[1]) if ok else None
shown = []
for o in out:
    kind, ev = o[14:].split(" | ")[:2]   # 14 = len("LEARN SUGGEST ")
    t = re.match(r"([A-Z]+-\d+):?(?=\s|$)", ev)
    cnt = re.search(r"(?<![\w.:/-])\d+(?![\w.:-])", ev[t.end():] if t else ev)
    hit = ack.get(kind + (" " + t.group(1) if t else ""))
    if not (cnt and hit is not None and int(cnt.group()) < hit + 3):
        shown.append(o)
note = [f"LEARN ACKED {len(out) - len(shown)} unreadable={badr} (LEARN_ACK.md)"] if len(shown) < len(out) or badr else []
nsh, out = len(shown), shown + note
for o in out:
    print(o)
print("LEARN OK" if not nsh else f"LEARN SUGGEST {nsh}")
if "--write" in sys.argv:
    (PL / "LEARN_latest.md").write_text("# LEARN_latest (generated by tools/learn.py, read-only miner; candidates, not findings)\n\n" + "\n".join("- " + o for o in out) + f"\n\n{nsh and 'LEARN SUGGEST ' + str(nsh) or 'LEARN OK'}\n", encoding="utf-8")
