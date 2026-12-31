"""questions.py - the question register of tools/aw.py (S-320). stdlib only; never imports aw.py.

A question asked while no card is started goes to .hermes/plans/QUESTIONS.md as before (old questions are never moved);
its number is read and written under the lock of backups/q.lock (S-335): without it two asks took one number and,
on Windows, appends at the same moment lost whole lines.
A question asked during a card is one file .hermes/plans/questions/Q-<card>-<n>.md made with exclusive create: no lock,
no number shared by two workers, no merge conflict between two worktrees. Every reader takes the text of read_all()."""
from __future__ import annotations
import contextlib
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

ID = r"Q-(?:(?:T|CHK|SPEC)-\d{3,5}-\d+|\d+)"
CARD = r"(?:T|CHK|SPEC)-\d{3,5}"
OWNED = ".hermes/plans/questions/**"


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8-sig", errors="replace")


def files(plans: Path) -> list[Path]:
    return sorted((plans / "questions").glob("Q-*.md"))


def _all(plans: Path) -> list[Path]:
    old = plans / "QUESTIONS.md"
    return ([old] if old.is_file() else []) + files(plans)


def read_all(plans: Path) -> str | None:
    """QUESTIONS.md followed by the question files in name order, in the same line format; None when there is neither."""
    parts = [_text(p) for p in _all(plans)]
    return "".join(t if t.endswith("\n") else t + "\n" for t in parts) if parts else None


@contextlib.contextmanager
def locked(plans: Path):
    """One writer of QUESTIONS.md at a time; the system frees the lock when the process ends, nothing is removed."""
    (plans / "backups").mkdir(parents=True, exist_ok=True)
    with (plans / "backups" / "q.lock").open("ab") as f:
        end = time.monotonic() + 120
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def ask(plans: Path, card: str, body: str, stamp: str) -> str:
    """Record one question (body = one line) and return its id."""
    if re.fullmatch(CARD, card):
        (plans / "questions").mkdir(parents=True, exist_ok=True)
        n = 1
        while True:
            qid = f"Q-{card}-{n}"
            try:
                with (plans / "questions" / f"{qid}.md").open("x", encoding="utf-8", newline="\n") as f:
                    f.write(f"## {qid} | {stamp} | OPEN\n> {body}\n")
                return qid
            except FileExistsError:
                n += 1
    qp = plans / "QUESTIONS.md"
    with locked(plans):
        if not qp.is_file():
            with qp.open("w", encoding="utf-8", newline="\n") as f:
                f.write("# QUESTIONS\n")
        qid = "Q-%03d" % (max([int(x) for x in re.findall(r"^## Q-(\d+)", _text(qp), re.M)] or [0]) + 1)
        with qp.open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n## {qid} | {stamp} | OPEN\n> {body}\n")
    return qid


def home(plans: Path, qid: str) -> Path | None:
    """The file in which the question stands (its ANSWER line goes there)."""
    for p in _all(plans):
        if re.search(rf"^## {re.escape(qid)} \|", _text(p), re.M):
            return p
    return None


def open_ids(plans: Path) -> list[str]:
    txt = read_all(plans) or ""
    done = set(re.findall(rf"^ANSWER ({ID})(?![\w-])", txt, re.M))
    return [q for q in re.findall(rf"^## ({ID}) \|", txt, re.M) if q not in done]


def after_timeout(aw, args: list) -> int:
    """S-325: `aw.py after-timeout T-NNN`, read-only: one line for the question of a timed-out card."""
    if len(args) != 1:
        aw.die("usage: aw.py after-timeout T-NNN", 2)
    tid = aw.chk_id(args[0])
    print(f"AFTER-TIMEOUT {tid}: {_since_start(aw, tid)}")
    return 0


def _since_start(aw, tid: str) -> str:
    """Which OWNS files changed since `start`. Missing or unreadable start data is UNKNOWN, never DONE NOTHING.
    A file of OWNS is compared by its bytes too (S-326); a record from before S-326 has no hashes: there a write
    that keeps size and mtime is not seen, so such a record is never DONE NOTHING."""
    try:
        rec, owns = aw.start_rec(), aw.card_owns(tid)
        if rec.get("task") != tid:
            return "UNKNOWN (no start record of this card)"
        if not owns or rec.get("card") != aw.sha(aw.card_path(tid).read_bytes()):
            return "UNKNOWN (no OWNS, or the card changed since start)"
        why = copy_state(aw, tid, rec)
        if why not in ("ok", "old"):
            return f"UNKNOWN ({why})"
        got = aw.changed_since_start(rec)
    except (OSError, ValueError, TypeError) as e:
        return f"UNKNOWN ({type(e).__name__})"
    if got is None:
        return "UNKNOWN (the start record has no file list)"
    globs = [g for o in owns for g in (o, o.rstrip("/") + "/*")]
    hit = sorted([k for k in got[0] if aw.matches(k, globs)] + [f"{k} (deleted)" for k in got[1] if aw.matches(k, globs)])
    if hit:
        return f"PARTLY {len(hit)}: " + ", ".join(hit[:8]) + (f" +{len(hit) - 8}" if len(hit) > 8 else "")
    for o in owns:
        if os.path.isabs(o) or o.startswith(aw.SNAP_SKIP_ROOT) or (aw.SKIP_DIRS | {".."}) & set(o.split("/")):
            return f"UNKNOWN (the snapshot does not see {o})"
    if why == "old":
        return "UNKNOWN (a start record from before S-326 has no hashes)"
    return "DONE NOTHING"


UNWRITTEN = "start could not write the outside copy of the start record"


def content_sha(p: Path) -> str:
    """sha256 of the bytes of a file, of a link: of its target text; "" when it is no file or cannot be read."""
    h = hashlib.sha256()
    try:
        mode = os.lstat(p).st_mode
        if stat.S_ISLNK(mode):
            h.update(os.fsencode(os.readlink(p)))
        elif stat.S_ISREG(mode):
            with open(p, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
        else:
            return ""
    except OSError:
        return ""
    return h.hexdigest()


def hashes(aw, tid: str, snapshot: dict) -> dict:
    """S-326: what `start` hashes: the files of the card's OWNS and the frozen files of the kit. LIMIT: every other
    file is judged by size and mtime only, so a change there that keeps both is NOT seen."""
    globs = [g for o in aw.card_owns(tid) for g in (o, o.rstrip("/") + "/*")] + list(aw.CORE) + aw.frozen_globs()
    return {rel: content_sha(aw.ROOT / rel) for rel in snapshot if aw.matches(rel, globs)}


def rehash(aw, old: dict | None) -> dict:
    """The same files again, for the end record."""
    return {rel: content_sha(aw.ROOT / rel) for rel in (old or {})}


def other_bytes(aw, rec: dict, cur: dict, end: dict | None = None) -> list[str]:
    """Hashed files of the start record that are still in `cur` and have other bytes now (with `end`: at the window end)."""
    return [rel for rel, h in (rec.get("sha") or {}).items()
            if rel in cur and ((end or {}).get(rel) or content_sha(aw.ROOT / rel)) != h]


def unmoved(aw, rec: dict) -> dict:
    """The start entries for the secret scan, without the files whose bytes changed: a hit there is not OLD."""
    files = rec.get("files") or {}
    diff = set(other_bytes(aw, rec, files)) | set(other_bytes(aw, rec, files, rec.get("end_sha")))
    return {k: v for k, v in files.items() if k not in diff}


def _copy_path(aw, tid: str) -> Path:
    project = f"{aw.ROOT.name}-{aw.sha(os.fsencode(str(aw.ROOT)))[:8]}"
    return Path.home() / ".aw-kit/start" / project / f"{tid}.sha256"


def _rec_sha(aw, rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "end_sha"}
    return aw.sha(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def keep_copy(aw, tid: str, rec: dict) -> None:
    """S-326: the hash of a NEW start record goes outside the project. LIMIT: a process with the same user rights
    can write there too."""
    rec["copy"] = True
    try:
        p = _copy_path(aw, tid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes((_rec_sha(aw, rec) + "\n").encode("ascii"))
    except (OSError, RuntimeError) as e:   # RuntimeError: no home folder
        rec["copy"] = False
        print(f"  START-COPY UNKNOWN (not written: {type(e).__name__}): an edit of the start record will not be seen")


def copy_state(aw, tid: str, rec: dict) -> str:
    """"ok", "old" (a record from before the copy), UNWRITTEN, or why the record cannot be trusted."""
    try:
        p = _copy_path(aw, tid)
        if p.is_file():
            same = p.read_bytes().strip() == _rec_sha(aw, rec).encode("ascii")
            return "ok" if same else "the start record differs from its outside copy"
    except (OSError, ValueError, TypeError, RuntimeError) as e:
        return f"the outside copy of the start record cannot be read: {type(e).__name__}"
    if rec.get("copy") is False:
        return UNWRITTEN
    if "copy" in rec or "sha" in rec:
        return "the outside copy of the start record is missing"
    return "old"


def copy_audit(aw, tid: str, rec: dict) -> list:
    """The START-COPY line of `audit`: a copy that was made and is gone or differs is FAIL, never "nothing changed"."""
    why = copy_state(aw, tid, rec)
    if why == "ok":
        return []
    if why in ("old", UNWRITTEN):
        why = "a start record from before S-326" if why == "old" else why
        print(f"START-COPY UNKNOWN ({why}): an edit of the start record is not seen")
        return []
    print(f"START-COPY FAIL {why} -> `aw.py start {tid} --fresh --i-am-architect` only on the architect's order")
    return [f"START-COPY {why}"]
