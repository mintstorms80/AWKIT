#!/usr/bin/env python3
"""barrier_coverage.py - how many known fault classes (fault_corpus/FC-NN) a kit payload's barriers catch. Author-side QA, not installed.
  python3 -I -B dev/barrier_coverage.py --payload DIR [--project-checks DIR] [--corpus DIR] [--proposals FILE]
Per fixture: a scratch copy of the payload + fault_corpus/_base + FC-NN/tree is judged by the detector named in expect.txt (kit: card-lint
LINT ERROR line | effort-block refusal | none); then FC-NN/control (tree with the fault fixed) must stay clean. Prints, in order:
  FC-NN caught|missed <detector line or ->            one per fixture (kit detector)
  BARRIER-COVERAGE caught=<n>/<m> holdout_caught=<k>/<j>   j = fixtures whose expect.txt says holdout != no; k = those the kit caught
  PREDICTIONS held=<a>/<b> false=<c>                  b = (PROPOSALS row >= P-33, fixture) pairs where the row's PREDICT text names the fixture's source id
  ATTRIBUTION <P-NN> caught=<x>/<y>                   one per such row
  CONCEPT-OVERLAP <n>                                 fixtures sharing an identical concept text with another (target 0)
  CONTROL FC-NN clean|flagged <line or ->         one per control fixture
  FALSE-ALARM <x>/<y>                                 y controls, x flagged by their detector (target 0)
  with --project-checks (checks that already fire on the clean base are listed as NOISE-CHECKS and ignored): PROJECT FC-NN caught|missed <ZERO line or -> and PROJECT-COVERAGE caught=<n>/<m>
Stdlib + subprocess only; imports nothing from the payload; writes only inside a temp dir. Exit 0 after printing."""
import argparse, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path

PY = [sys.executable, "-I", "-B"]
ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--payload", required=True); ap.add_argument("--project-checks"); ap.add_argument("--corpus")
ap.add_argument("--proposals", default=".hermes/plans/PROPOSALS.md")
A = ap.parse_args()
CORPUS = Path(A.corpus) if A.corpus else Path(__file__).resolve().parent / "fault_corpus"
TMP = Path(tempfile.mkdtemp(prefix="bc_"))


def run(cmd, cwd, t=120):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"


def overlay(src, dst, root):
    for f in src.rglob("*"):
        if f.is_file():
            d = dst / f.relative_to(src); d.parent.mkdir(parents=True, exist_ok=True)
            d.write_bytes(f.read_bytes().replace(b"@ROOT@", root.as_posix().encode()))


def build(fx, control):
    root = TMP / f"{fx.name}-{'c' if control else 'f'}"
    shutil.copytree(A.payload, root, ignore=shutil.ignore_patterns(".git"))
    overlay(CORPUS / "_base", root, root); overlay(fx / "tree", root, root)
    if control: overlay(fx / "control", root, root)
    return root


def kit(fx, ex, root):
    k = ex["kit"]
    if k == "card-lint":
        rc, out = run(PY + ["tools/aw.py", "card-lint", ex["card"], "--strict"], root)
        err = [l.strip() for l in out.splitlines() if (m := re.match(r"LINT ERROR (\S+)", l)) and m.group(1) not in PROVENANCE]
        return (err[0] if err else None)
    if k == "effort-block":
        rc, out = run(PY + ["tools/effort.py", "block", ex["card"], "--out", str(root / "blk.txt")], root)
        hit = [l.strip() for l in out.splitlines() if "not this tree" in l]
        return (hit[0].split(" is not this tree")[0] + " is not this tree" if rc != 0 and hit else None)
    return None


NOISE = set()
PROVENANCE = {"L61"}  # proof-provenance rules: the corpus models content faults; its fixture cards carry no dry-run proof and are never edited (PLAN 61 STOP, Q-142 a)


def project(root):
    d = root / ".aw" / "checks.d"; d.mkdir(parents=True, exist_ok=True)
    for f in Path(A.project_checks).glob("*.py"): shutil.copy(f, d / f.name)
    hits = []
    for f in sorted(d.glob("*.py")):
        rc, out = run(PY + [str(f)], root)
        hits += [l.strip() for l in out.splitlines() if re.match(r"ZERO \S+ [1-9]\d*\s*$", l.strip())]
    return hits


def first(hits): return next((h for h in hits if h.split()[1] not in NOISE), None)


if A.project_checks:  # a check that fires on the clean base tree (payload + _base) is noise for every fixture: its name is ignored
    base = TMP / "base"; shutil.copytree(A.payload, base, ignore=shutil.ignore_patterns(".git")); overlay(CORPUS / "_base", base, base)
    NOISE = {h.split()[1] for h in project(base)}
    print("NOISE-CHECKS " + (",".join(sorted(NOISE)) or "-"))

print("PROVENANCE-RULES " + ",".join(sorted(PROVENANCE)))
fxs = sorted(p for p in CORPUS.glob("FC-*") if p.is_dir())
man, res, ctl, prj, pctl = {}, {}, {}, {}, {}
for fx in fxs:
    ex = dict(l.split(": ", 1) for l in (fx / "expect.txt").read_text(encoding="utf-8").splitlines() if ": " in l); man[fx.name] = ex
    rf, rc_ = build(fx, False), build(fx, True)
    res[fx.name] = kit(fx, ex, rf); ctl[fx.name] = kit(fx, ex, rc_)
    if A.project_checks: prj[fx.name] = first(project(rf)); pctl[fx.name] = first(project(rc_))
for n in man: print(f"{n} {'caught' if res[n] else 'missed'} {res[n] or '-'}")
hold = [n for n in man if man[n]["holdout"] != "no"]
print(f"BARRIER-COVERAGE caught={sum(bool(v) for v in res.values())}/{len(res)} holdout_caught={sum(bool(res[n]) for n in hold)}/{len(hold)}")
# PREDICT text of every PROPOSALS row >= P-33: names a corpus source id (first token of expect.txt source) as a whole token
rows = {}
pf = Path(A.proposals)
for l in (pf.read_text(encoding="utf-8", errors="replace").splitlines() if pf.exists() else []):
    m = re.match(r"\| (P-(\d+)) \|", l)
    if m and int(m.group(2)) >= 33 and "PREDICT:" in l: rows[m.group(1)] = l.split("PREDICT:", 1)[1].split(" | ", 1)[0]
pairs = {p: [n for n in man if re.search(r"(?<![\w-])" + re.escape(man[n]["source"].split()[0]) + r"(?![\w-])", t)] for p, t in rows.items()}
held = sum(bool(res[n]) for ns in pairs.values() for n in ns); tot = sum(len(ns) for ns in pairs.values())
print(f"PREDICTIONS held={held}/{tot} false={sum(bool(ctl[n]) for ns in pairs.values() for n in ns)}")
for p, ns in pairs.items():
    if ns: print(f"ATTRIBUTION {p} caught={sum(bool(res[n]) for n in ns)}/{len(ns)}")
cs = [re.sub(r"\W+", " ", man[n]["concept"]).strip().lower() for n in man]
print(f"CONCEPT-OVERLAP {sum(cs.count(c) for c in set(cs) if cs.count(c) > 1)}")
for n in man: print(f"CONTROL {n} {'flagged' if ctl[n] or pctl.get(n) else 'clean'} {ctl[n] or pctl.get(n) or '-'}")
print(f"FALSE-ALARM {sum(bool(v) for v in ctl.values()) + sum(bool(v) for v in pctl.values())}/{len(ctl)}")
if A.project_checks:
    for n in man: print(f"PROJECT {n} {'caught' if prj[n] else 'missed'} {prj[n] or '-'}")
    print(f"PROJECT-COVERAGE caught={sum(bool(v) for v in prj.values())}/{len(prj)}")
shutil.rmtree(TMP, ignore_errors=True)
