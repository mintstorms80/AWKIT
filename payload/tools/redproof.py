"""redproof.py <ID> (S-324): the RED run of a card must fail for the reason the card names.

The card carries one or more lines `RED EXPECT: <literal text>` (outside fences and the DRY-RUN PROOF). The proof is
.hermes/plans/gate_output/<ID>.red.txt: written after the card start, the run failed by its own closing line (unittest,
pytest) or by a recorded `rc=N`, every expected text stands in it, and no exception line or closing line says that the
test never ran, unless the card names exactly that. `aw.py audit` calls audit() for a card that has such a line."""
from __future__ import annotations
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cardlint import PLANS, ROOT, card_path, parse_card, rtext

KEY = "RED EXPECT:"
RECORDED = re.compile(r"(?m)^(?:rc|exit)=(-?\d+)[ \t]*$")
UNITTEST_END = re.compile(r"(?m)^Ran \d+ tests? in [\d.]+s[ \t]*\n[ \t]*\n(OK|FAILED|NO TESTS RAN)\b[^\n]*$")
PYTEST_END = re.compile(r"(?m)^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in \d+(?:\.\d+)?s\b[^\n]*$")
BROKEN = re.compile(r"(?:E[ \t]+)?(?:(?:[A-Za-z]:)?[^:\n]*:\d+: )?(?:[A-Za-z_]\w*\.)*"
                    r"(SyntaxError|IndentationError|TabError|ImportError|ModuleNotFoundError|NameError)(?::[ \t].*)?")
NOTHING = re.compile(r"Ran 0 tests in .*|(?:=+ )?no tests ran\b.*")
WRAPPER = "ImportError: Failed to import test module:"  # unittest's own heading; the real error line follows it


def expects(text: str) -> list:
    d = parse_card(text)
    a, b = d["secs"].get("DRY-RUN PROOF", (0, 0))
    return [ln[len(KEY):].strip() for i, ln in enumerate(d["lines"], 1)
            if ln.startswith(KEY) and not d["infence"][i] and not a <= i < b]


def run_failed(text: str):
    """(True, line) | (False, line) | (None, '') by the LAST closing line or recorded exit code of the red file."""
    marks = [(m.start(), m.group(1) != "0", m.group(0)) for m in RECORDED.finditer(text)]
    marks += [(m.start(), m.group(1) == "FAILED", m.group(0).split("\n")[-1]) for m in UNITTEST_END.finditer(text)]
    marks += [(m.start(), bool(re.search(r"\d+ (?:failed|errors?)\b", m.group(1))), m.group(0))
              for m in PYTEST_END.finditer(text)]
    if not marks:
        return None, ""
    _at, failed, line = max(marks)
    return failed, line.strip()


def start_time(rec: dict):
    t0 = rec.get("t0")
    if isinstance(t0, (int, float)):
        return float(t0)
    try:
        return datetime.strptime(t0, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return None


def judge(wanted: list, red: Path, t0) -> list:
    """The reasons to refuse; empty = the RED run is proved."""
    if not all(wanted):
        return ["an empty RED EXPECT line"]
    if not red.is_file():
        return [f"no red file gate_output/{red.name}"]
    if t0 is None:
        return ["no start record of this card: the age of the red file is unknown"]
    if red.stat().st_mtime + 1 < t0:
        return [f"gate_output/{red.name} is older than the card start"]
    text = rtext(red).replace("\r\n", "\n")
    bad = []
    failed, line = run_failed(text)
    if failed is None:
        bad.append("no proof that the run failed: no unittest or pytest closing line and no recorded `rc=N`")
    elif not failed:
        bad.append(f"the run did not fail: {line[:80]!r}")
    bad += [f"expected text not in the red file: {w!r}" for w in wanted if w not in text]
    for ln in (x.rstrip() for x in text.split("\n")):
        if ln.startswith(WRAPPER):
            continue
        m = BROKEN.fullmatch(ln)
        if m and not any(w in ln and re.search(rf"\b{m.group(1)}\b", w) for w in wanted):
            bad.append(f"the run broke on {m.group(1)}, not named by the card: {ln[:120]!r}")
        if NOTHING.fullmatch(ln) and not any(w in ln and ("Ran 0 tests" in w or "no tests ran" in w) for w in wanted):
            bad.append(f"no test ran: {ln[:80]!r}")
    return list(dict.fromkeys(bad))


def check(tid: str, card: Path, rec: dict):
    """None = the card has no RED EXPECT line; else True/False, printed."""
    wanted = expects(rtext(card)) if card.is_file() else []
    if not wanted:
        return None
    red = PLANS / "gate_output" / f"{tid}.red.txt"
    bad = judge(wanted, red, start_time(rec) if rec.get("task") == tid else None)
    for x in bad[:10]:
        print(f"RED-PROOF FAIL {tid} {x}")
    if not bad:
        print(f"RED-PROOF OK {tid} expect={len(wanted)}")
    return not bad


def audit(tid: str, card: Path, rec: dict) -> bool:
    """True when the card holds the line and its RED run is not proved."""
    return check(tid, card, rec) is False


def main(argv: list) -> int:
    if len(argv) != 1 or not re.fullmatch(r"(?:T|CHK|SPEC)-\d{3,5}", argv[0]):
        print("usage: redproof.py <T-NNN>")
        return 2
    tid, rec = argv[0], {}
    for p in (PLANS / "backups/task-start.d" / f"{tid}.json", ROOT / ".aw/task-start"):
        try:
            found = json.loads(rtext(p))
        except (OSError, ValueError):
            continue
        if isinstance(found, dict) and found.get("task") == tid:
            rec = found
            break
    ok = check(tid, card_path(tid), rec)
    if ok is None:
        print(f"RED-PROOF FAIL {tid} no card with a `{KEY} <text>` line")
    return 0 if ok else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main(sys.argv[1:]))
