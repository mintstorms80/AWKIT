#!/usr/bin/env python3
"""setup_project.py - ONE-STEP install. Put the awkit folder INSIDE the project, double-click new_project.cmd.
Name = project folder name, owner = git user.name (else Windows user). Never overwrites (init_project.py stages collisions).
Does: install payload, unittest test runner, seed test, .gitignore, git init (NO commit), gate baseline, ratchet, integrity baseline, doctor."""
import os, re, subprocess, sys
from pathlib import Path

KIT = Path(__file__).resolve().parent
args = [a for a in sys.argv[1:] if not a.startswith("--")]
lang = "en" if "--en" in sys.argv else "bg"
target = Path(args[0]).resolve() if args else KIT.parent
name = args[1] if len(args) > 1 else target.name
env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
env["PYTHONUTF8"] = "1"


def run(cmd, **kw):
    r = subprocess.run(cmd, cwd=target, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)
    return r.returncode, (r.stdout + r.stderr).strip()


def owner():
    try:
        o = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True).stdout.strip()
    except OSError:
        o = ""
    return o or os.environ.get("USERNAME") or os.environ.get("USER") or "Owner"


def aw(*a):
    return run([sys.executable, "-I", "-B", "tools/aw.py", *a])


if target == KIT:
    sys.exit("ERROR: target is the awkit folder itself. Put awkit INSIDE your project folder and run it from there.")
own = owner()
print(f"PROJECT={name}  OWNER={own}  TARGET={target}  LANG={lang}")
if (target / "tools" / "aw.py").exists():
    print("ALREADY INSTALLED - nothing overwritten. Health check:")
    print(aw("doctor")[1])
    sys.exit(0)

rc, out = run([sys.executable, str(KIT / "init_project.py"), str(target), "--name", name, "--lang", lang, "--owner", own])
print(out.splitlines()[0] if out else "")
if rc:
    sys.exit(out)

# test runner: unittest ships with Python (pytest may be missing); a seed test keeps the gate from failing on 0 tests
ke = target / "tools" / "kit.env"
t = ke.read_text(encoding="utf-8")
t = re.sub(r"(?m)^TEST_CMD=.*$", "TEST_CMD=python3 -B -m unittest discover -s tests -t . -v", t)
t = re.sub(r"(?m)^COUNT_REGEX=.*$", lambda m: r"COUNT_REGEX=Ran (\d+) tests?", t)
ke.write_text(t, encoding="utf-8", newline="\n")
(target / "tests").mkdir(exist_ok=True)
for f, body in (("__init__.py", ""), ("test_smoke.py", "import sys\nimport unittest\n\n\nclass Smoke(unittest.TestCase):\n    def test_python_version(self):\n        self.assertGreaterEqual(sys.version_info[:2], (3, 9))\n")):
    p = target / "tests" / f
    if not p.exists():
        p.write_text(body, encoding="utf-8", newline="\n")
# the auto-start: IDEA.md (owner's words) + the prompt the architect receives + the launcher in the project root
idea = target / "IDEA.md"
if not idea.exists():
    idea.write_text("# IDEA - write here, in your own words, what the project must do (3-10 lines). Then double-click START_ARCHITECT.cmd\n", encoding="utf-8", newline="\n")
(target / ".hermes" / "START_PROMPT.md").write_text("""# START_PROMPT (written by setup_project.py; the Architect reads it as its first task)
You are the ARCHITECT for this project. Reply, and write every file the owner will read (QUESTIONNAIRE_*.md, the plan), in the language of the owner's sentences in IDEA.md, not of its template header. Keep ids, paths, commands and the tags DECLARED / INFERRED / MISSING / MEASURED / UNMEASURED in Latin.
1. Session start: `python3 -I -B tools/aw.py doctor`, then `report`; read .hermes/prompts/ARCHITECT.md and .hermes/plans/PLAYBOOK.md once.
2. Read IDEA.md. If it holds only the template header (no idea), STOP and ask the owner ONE question: what should the project do?
3. STAGE by FILES, never by chat (QUESTIONNAIRE_*.md and AUTHOR_ANSWERS_*.md in .hermes/plans/):
   a) no QUESTIONNAIRE_*.md yet -> STAGE 1. Load skill plan-ambitious and run ONLY its steps 0-2 for the goal = the text of IDEA.md (never run the project). Write ONE QUESTIONNAIRE_<date>.md from QUESTIONNAIRE.template.md: section "Owner's words" = the sentences of IDEA.md VERBATIM with their line numbers (DECLARED); section "Elaboration" = the AMBITION BRIEF you printed, line by line (Field, Beyond-goal, Types, Raw material, Methods, Ladder, Judge, Gate, Stretch, Crew, Needs, ROUTE), each tagged DECLARED (IDEA.md quote + line only), INFERRED (+ reason; your own choices are INFERRED) or MISSING; a number, name or fact that is not in IDEA.md and was not printed by a command is INFERRED or MISSING, never stated as a fact; then one lettered question per INFERRED/MISSING item that changes scope, stack, DoD or money. Re-read the file once: every number or claim that IDEA.md does not contain and no command printed gets UNMEASURED, or is deleted. Write NO plan file, NO MODULES row, NO card; never edit IDEA.md. STOP: print the lettered questions in your reply; when the owner answers them in chat, FIRST record the letters as typed in AUTHOR_ANSWERS_<date>.md (template AUTHOR_ANSWERS.template.md), then do STAGE 2 (after the effort gate, item 4).
   b) a QUESTIONNAIRE_*.md and no newer AUTHOR_ANSWERS_*.md -> STOP and list the open questions; do NOT edit QUESTIONNAIRE_*.md.
   c0) PLAN_latest.md already has `## 9. Step specs` (a strategist plan from START_PLAN.cmd) -> do NOT run plan-project and do NOT rewrite PLAN_latest.md sections 1-5, MODULES.md or ROADMAP.md: go to item 4 and write cards ONLY from section 9 and the repo (one card per S-NN, or several if a step is over the W3 thresholds of effort.py); no section 9 and no plan -> STOP and say so.
   c) both, the answers newer and no section 9 -> STAGE 2: plan in KIT MODE (skill plan-project): fill PLAN_latest.md, MODULES.md (check: `aw.py modules`), ROADMAP.md. PLAN_latest.md Goal = the owner's words; an INFERRED item, or a promise the owner never answered, enters only if the answers confirmed it.
4. (stage 2 only) EFFORT GATE, before ANY plan file or card: run `python3 -I -B tools/effort.py stage`. Its level HIGHER than the `Session effort:` in your first message (ladder: none < minimal < low < medium < high < xhigh < max < ultra) = write NOTHING and end your turn with ONE line to the owner: double-click START_ARCHITECT.cmd again (it starts stage 2 at that level), or type `/reasoning <level>` and then send `Session effort: <level>`. A later owner message with a `Session effort:` line replaces the one in your first message. No such line at all = the level is unknown: say so in one line and go on.
5. (stage 2 only) Write the first cards (ids from `aw.py next-id T`), RUN each card's own bytes in a scratch copy, paste the output under DRY-RUN PROOF, then `card-lint <ID> --strict` and `queue-check` on the QUEUE.
6. Anything that is the owner's decision (domain content, money, secrets, commits) becomes ONE questionnaire, not a guess.
7. Never commit, push or delete. End with the output shape from ARCHITECT.md and the queue START BLOCK to paste into the worker.
""", encoding="utf-8", newline="\n")
START_PLAN_PROMPT_TEXT = """# START_PLAN_PROMPT v3 · STRATEGIST · plan + accept, never cards
Use: .hermes/START_PLAN_PROMPT.md (START_PLAN.cmd reads it) or paste into the strategist chat. Your soul (ARCHITECT v2.2) binds in full; this file sets only the route, the hand-off and the cost rules.

RUN (blank = default)
INVOCATION: standard | quick | deep | branch | next | plan <description>    FOCUS: all | <categories>
PLAN SCOPE: top 3-5 findings by leverage | <N> | <M-NN or areas>
GOAL:       PLAN_latest §1 (new project: IDEA.md) | override: <1-3 lines>
NOTE:       <Author facts or rulings not yet in DECISIONS.md or AUTHOR_ANSWERS | none>
OFF-LIMITS: <beyond §1 NOT-TO-DO and .aw/frozen.txt | none>

PIPELINE: STRATEGIST = you, `tools/kit.env` MODEL_PLAN at EFFORT_PLAN, START_PLAN.cmd → CARD ENGINEER = `tools/kit.env` MODEL_CARDS at EFFORT_DEFAULT/EFFORT_HARD, START_ARCHITECT.cmd, soul ARCHITECT v2.0: byte-exact cards, dry-runs, card-lint, queue → WORKER = deepseek-v4.1-flash, START_WORKER.cmd: runs cards literally, decides nothing.

ROUTE (by files, first match wins)
0. `python3 -I -B tools/effort.py stage --plan` before anything else. Above `Session effort:` → ONE line (double-click START_PLAN.cmd again, or `/reasoning <level>` then `Session effort: <level>`) and stop; none stated → say unknown, go on.
1. every Chain id of the newest queue has a WORKLOG entry newer than the last ARCH-ACCEPT (`aw.py report` prints `queue: <name> n/m in WORKLOG`) → soul §5 Accept (scope: `OWNS=<card OWNS> python3 -I -B tools/aw.py audit <ID> --check` => `AUDIT PASS`; without the id re_audit's own block reads as out of scope, P-31): ratchet ONCE per accept (after the whole queue, or after a step without one; never between the cards of a queue), `ARCH-ACCEPT` in AUDIT_LEDGER §8, one METRICS row. Stop.
2. New project (PLAN_latest §1 Goal still `<fill>`):
   a. no QUESTIONNAIRE_*.md → skill plan-ambitious steps 0-2 on IDEA.md → ONE QUESTIONNAIRE_<date>.md from the template: IDEA.md sentences verbatim with line numbers (DECLARED); every elaboration item DECLARED, INFERRED or MISSING; one lettered question per item that changes scope, stack, DoD or money. No plan file. Stop.
   b. a QUESTIONNAIRE with no newer AUTHOR_ANSWERS → list the open questions and stop. Answers typed in chat → record them as typed in AUTHOR_ANSWERS_<date>.md first, then 0, then 3.
3. Else → your soul's workflow at INVOCATION. Skills plan-project and plan-synth only up to PLAN_latest, MODULES and ROADMAP: their card and queue steps are the card engineer's.

THE PLAN IS FOR THE CARD ENGINEER
- Ship test: Opus writes every card from your files and the repo without a judgment call. Judgment goes in the plan, transcription in the cards.
- Write PLAN_latest §1-5, MODULES.md (`aw.py modules` OK), ROADMAP.md, and the step specs at the END of PLAN_latest.md as `## 9. Step specs` (header = soul §4 header: `Planned at:`, gate count, drift check), one `### S-NN <title> · M-NN · ROTE|CENSUS|SPEC` per step. §6 Queue stays his.
- Keep everything that is judgment in full: Why, decisions, OWNS inside the module's OWNS, Out of scope, order, Verify with expected values, Test plan, Done criteria, STOP conditions, kit thresholds. Shrink only transcription: an excerpt becomes file:line plus at most the one line that pins a decision or anchors drift.
- Size each step into cards under effort.py W3: steps <10, OWNS ≤4 files, fenced <4000 B. In STOP conditions, name its Trap: the likeliest way a literal cheap executor breaks it.
- Never a worker step: tools/*, .aw/*, prompts, AGENTS.md, plan files, lockfiles, secrets, frozen files (card-lint L08). That is a SPEC for the card engineer or an Author question.
- No dates or durations; ROADMAP "Aggressive vs realistic" = `n/a (Author runs no time schedule)`.
- Owner-facing text (QUESTIONNAIRE, PLAN §1-5, ROADMAP) in the owner's language; §9 in English.

COST: spend where it changes the plan, nowhere else
- Spend freely on reading hotspots, vetting every lead yourself, cheap check-mode commands and weighing trade-offs.
- Never write cards, queues, patches or implementation code (a signature or schema only when its shape is the decision); never restate the soul, the repo or this file.
- Settle by tool, not by thought: if a grep or a read can answer it, run it.
- Analysts: your soul's caps (standard ≤4, deep ≤8) override ARCHITECT.md's 4-7 / cap 10. If the runtime lets you pick their model, use a cheaper one for breadth; read correctness and security hotspots yourself.
- Re-run with the same GOAL, not deep: audit only what changed since §9 `Planned at:` plus direct callers; carry AUD rows and rejections forward.
- Draft the S-NN list (title, M-NN, order, Depends on) first, write each step once, fix with targeted edits, never rewrites.
- Ask the Author first only when the answer changes which steps exist. Otherwise plan on [DEFAULT], mark the step BLOCKED(Q-NNN) and file every question in ONE QUESTIONNAIRE.

FINISH: soul Output shape. /model line = `<tools/kit.env MODEL_CARDS> · double-click START_ARCHITECT.cmd · card S-NN..S-NN (W-n)`: read the value from kit.env this session, never a model name from memory or an old hand-off; the launcher passes it, the Author changes nothing by hand. Then stop.
"""
(target / ".hermes" / "START_PLAN_PROMPT.md").write_text(START_PLAN_PROMPT_TEXT, encoding="utf-8", newline="\n")
for _src, _dst in (("start_architect.cmd", "START_ARCHITECT.cmd"), ("start_worker.cmd", "START_WORKER.cmd"),
                   ("start_plan.cmd", "START_PLAN.cmd"), ("upgrade_kit.cmd", "UPGRADE_KIT.cmd")):
    if (KIT / _src).exists():
        (target / _dst).write_bytes((KIT / _src).read_bytes())
gi = target / ".gitignore"
if not gi.exists():
    gi.write_text(".env\nbackups/\nkit_stage/\n__pycache__/\n", newline="\n")
if not (target / ".git").exists():
    print("git init:", run(["git", "init", "-q"])[0] == 0)

for label, a in (("gate", ("gate", "baseline")), ("ratchet", ("ratchet", "--raise", "1", "--i-am-architect")),
                 ("baseline", ("integrity", "--write-baseline", "--i-am-architect"))):
    rc, out = aw(*a)
    print(label.upper(), "->", (out.splitlines() or [""])[-1])
    if rc:
        sys.exit(f"STOP at {label}: {out}")
print(aw("doctor")[1].splitlines()[-1])
print(f"""
DONE. {name} is ready. Nothing committed (the commit is your decision).
NEXT: 1) write your idea in IDEA.md  2) double-click START_ARCHITECT.cmd (the architect plans by itself)  3) double-click START_WORKER.cmd (or paste the queue START BLOCK into the worker profile).""")
