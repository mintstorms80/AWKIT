#!/usr/bin/env python3
"""dev/release.py - the plan of a kit release, generated instead of rebuilt from old notes (author-side, never installed). Stdlib only.
  python3 -I -B dev/release.py --staging DIR --release DIR --dry-run [--project DIR ...] [--root DIR]
--staging is the clone the change was made in, --release the folder a new project is installed from; --project (repeatable) are the
projects of the rollout, --root the development project whose gate runs after the resync. Strictly read-only: git read commands only,
no fetch, no write in either folder. It prints one `PRE OK <name>` or `PRE FAIL <name>: <reason>` per precondition, the file list
with its A/M/D letters and six steps with the commands for a POSIX shell (git-bash on Windows). Execution is not built: without
--dry-run it exits 2, and the commit stays the Author's.
Last line: `RELEASE PLAN steps=6 pre_failed=<n>`. Exit 0 = nothing failed, 1 = a precondition failed, 2 = refused."""
import argparse
import io
import os
import re
import shlex
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ENV = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
ENV["GIT_OPTIONAL_LOCKS"] = "0"   # `git status` must not refresh the index on disk


def git(d: Path, *a: str) -> tuple:
    """(return code, stdout bytes) of one git read command in d"""
    r = subprocess.run(["git", "-C", str(d), "-c", "core.fsmonitor=false", *a], capture_output=True, env=ENV, timeout=300)
    return r.returncode, r.stdout


def text(d: Path, *a: str) -> str:
    """stdout of a git read command, stripped; "" when it failed"""
    rc, out = git(d, *a)
    return out.decode("utf-8", errors="replace").strip() if rc == 0 else ""


def q(s) -> str:
    """one quoted shell word; double quotes where nothing inside them would be expanded"""
    s = s.as_posix() if isinstance(s, Path) else s
    return shlex.quote(s) if any(c in s for c in '"$`\\!') else f'"{s}"'


def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in v.split(".")) if re.fullmatch(r"\d+(\.\d+)*", v) else ()


def preconditions(staging: Path, release: Path) -> tuple:
    """([(name, reason or "")], staging version, [(letter, path)])"""
    dirty = []
    for label, d in (("staging", staging), ("release", release)):
        rc, out = git(d, "status", "--porcelain", "--untracked-files=all")
        lines = out.decode("utf-8", errors="replace").splitlines()
        if rc:
            dirty.append(f"{label}: `git status` failed")
        elif lines:
            dirty.append(f"{label} has {len(lines)} change(s), first `{lines[0]}`")
    res = [("clean", "; ".join(dirty))]

    head = text(release, "rev-parse", "--verify", "-q", "HEAD")
    origin = text(staging, "rev-parse", "--verify", "-q", "refs/remotes/origin/main")
    res.append(("origin-head", "" if head and head == origin else
                f"origin/main of staging is {origin[:12] or 'missing'}, the release HEAD is {head[:12] or 'missing'} (fetch in staging?)"))

    tree = text(release, "rev-parse", "--verify", "-q", "HEAD^{tree}")
    res.append(("release-history", "" if tree and tree in text(staging, "log", "--format=%T", "HEAD").split() else
                "the tree of the release HEAD is in no commit of the staging history: copying would undo a change made only in the release folder"))

    new, old = (text(d, "show", "HEAD:payload/.aw/KIT_VERSION") for d in (staging, release))
    res.append(("version", "" if vtuple(new) and vtuple(old) and vtuple(new) > vtuple(old) else
                f"KIT_VERSION of staging ({new or 'missing'}) is not higher than that of the release ({old or 'missing'})"))

    top = next((ln for ln in text(staging, "show", "HEAD:CHANGELOG.md").splitlines() if ln.startswith("## ")), "")
    res.append(("changelog", "" if new and top[3:].split()[:1] == [new] else f"the top CHANGELOG heading `{top or 'missing'}` does not name {new or 'the version'}"))

    files, why = [], "the tree of the release HEAD is not in the staging repository"
    rc, out = git(staging, "diff", "--name-status", "--no-renames", "-z", tree, "HEAD") if tree else (1, b"")
    if rc == 0:
        parts = out.decode("utf-8", errors="surrogateescape").split("\0")[:-1]
        files = list(zip(parts[::2], parts[1::2]))
        why = "" if files else "the list is empty: the staging HEAD and the release HEAD hold the same files"
    res.append(("file-list", why))

    # what a zip would hold: `git archive` applies the attributes of HEAD; autocrlf/eol of this machine are switched off
    rc, out = git(staging, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=zip", "HEAD")
    if rc:
        why = "`git archive HEAD` of staging failed"
    else:
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            bare = [(n, len(re.findall(rb"(?<!\r)\n", z.read(n)))) for n in z.namelist() if n.lower().endswith(".cmd")]
        why = ", ".join(f"{n} has {k} bare LF" for n, k in bare if k)
    res.append(("cmd-crlf", why))
    return res, new, files


def plan(staging: Path, release: Path, new: str, files: list, projects: list, root) -> list:
    S, R = staging.as_posix(), release.as_posix()
    paths = [p for _, p in files]
    ver = new or "X.Y.Z"
    name = f"{release.name}-{ver}-{time.strftime('%Y-%m-%d')}"
    zpath, unz = f"{release.parent.as_posix()}/{name}.zip", f"{release.parent.as_posix()}/{name}-unzipped"
    out = ["STEP 1 selftest of the staging kit; go on only at `SELFTEST PASS  failures=0`",
           f"  python3 -I -B {q(S + '/selftest.py')}",
           "STEP 2 upgrade matrix; go on only at `UPGRADE-MATRIX PASS ... failed=0`",
           f"  python3 -I -B {q(S + '/dev/upgrade_matrix.py')}",
           "STEP 3 one commit in the release folder, with the Author's word: exact paths only"]
    if not files:
        out.append("  # no file list: meet the preconditions first")
    else:
        copy = [p for st, p in files if st != "D"]
        gone = [p for st, p in files if st == "D"]
        out += [f"  mkdir -p {q(R + '/' + d)}" for d in sorted({p.rsplit('/', 1)[0] for st, p in files if st == "A" and "/" in p})]
        out += [f"  cp {q(S + '/' + p)} {q(R + '/' + p)}" for p in copy]
        if gone:
            out.append(f"  git -C {q(R)} rm -q -- {' '.join(map(q, gone))}")
        if copy:
            out.append(f"  git -C {q(R)} add -- {' '.join(map(q, copy))}")
        # git does not rewrite an unchanged file: a launcher checked out LF stays LF in the folder a new project is installed from
        cmds = [p for p in text(staging, "ls-files", "--", "*.cmd").splitlines() if p]
        checkout = [f"  touch {' '.join(q(R + '/' + p) for p in cmds)}",
                    f"  git -C {q(R)} checkout-index -u -f -- {' '.join(map(q, cmds))}"] if cmds else []
        out += [f"  git -C {q(R)} commit -m \"awkit {ver}: <one line from the CHANGELOG block>\"",
                *checkout,
                f"  git -C {q(R)} status --porcelain",
                "  # status prints nothing, and the two tree ids below are equal",
                f"  git -C {q(R)} rev-parse \"HEAD^{{tree}}\"",
                f"  git -C {q(S)} rev-parse \"HEAD^{{tree}}\""]
    out += ["STEP 4 zip of the release HEAD, then the selftest from the unpacked zip (`failures=0`; without .git more cases are SKIP)",
            f"  git -C {q(R)} archive -o {q(zpath)} HEAD",
            f"  python3 -I -m zipfile -e {q(zpath)} {q(unz)}",
            f"  python3 -I -B {q(unz + '/selftest.py')}",
            "STEP 5 resync staging with the release, then the gate of the development project (before the rollout: a gate between the commit and a re-pin is red)",
            f"  git -C {q(S)} fetch origin"]
    if "payload/tools/aw.py" in paths:
        out.append("  # payload/tools/aw.py is in the list: if a test of the development project pins its blob against origin/main, drop the old pin now")
    if root:
        out.append(f"  cd {q(root)} && bash tools/gate.sh active")
    else:
        out += ["  # run this one in the root of the development project", "  bash tools/gate.sh active"]
    out.append("STEP 6 rollout, one project at a time; stop at the first project that is worse after than before")
    if not projects:
        out.append("  # PROJECT LIST NEEDED: run again with --project DIR for each project")
    for p in [q(x) for x in projects] or ['"<PROJECT>"']:
        cmd = f"  python3 -I -B {q(R + '/upgrade_project.py')} {p}"
        out += [cmd, cmd + " --apply"]
    if "payload/tools/kit.env" in paths:
        out.append("  # payload/tools/kit.env is in the list: in every project that got a new key, after --apply:"
                   " python3 -I -B tools/aw.py integrity --write-baseline --i-am-architect --allow tools/kit.env")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="release.py", description="the plan of a kit release (read-only)", allow_abbrev=False)
    ap.add_argument("--staging", required=True, type=Path)
    ap.add_argument("--release", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--project", action="append", default=[], type=Path)
    ap.add_argument("--root", type=Path)
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not a.dry_run:
        print("REFUSED: execution is not built; run with --dry-run. The commit stays the Author's.")
        return 2
    staging, release = a.staging.resolve(), a.release.resolve()
    for flag, d in (("--staging", staging), ("--release", release)):
        top = text(d, "rev-parse", "--show-toplevel") if d.is_dir() else ""
        if not top or not os.path.samefile(top, d):   # a plain folder inside another repository would be judged by that repository
            print(f"REFUSED: {flag} {d.as_posix()} is not the top folder of a git repository")
            return 2
    res, new, files = preconditions(staging, release)
    for name, why in res:
        print(f"PRE FAIL {name}: {why}" if why else f"PRE OK {name}")
        if name == "file-list":
            for st, p in files:
                print(f"FILE {st} {p}")
    failed = sum(bool(why) for _, why in res)
    if failed:
        print("# a precondition failed: do not run the commands below yet")
    for ln in plan(staging, release, new, files, [p.resolve() for p in a.project], a.root and a.root.resolve()):
        print(ln)
    print(f"RELEASE PLAN steps=6 pre_failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
