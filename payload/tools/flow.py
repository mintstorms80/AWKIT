#!/usr/bin/env python3
"""flow.py - read-only flow telemetry (M-23, S-70). Every number is printed by a parser of THIS project's registers; a source that is absent or empty prints `MISSING <metric>: <reason>`, never a guess (AGENTS.md rule 1).
Usage: python3 -I -B tools/flow.py stats [project_root] [--write] [--db name=path]... [--selftest path] [--today YYYY-MM-DD]
       python3 -I -B tools/flow.py progress [project_root ...] [--hours 4]   (plan percent and hours left; see progress())
       python3 -I -B tools/flow.py forecast [project_root] [--today YYYY-MM-DD] [--backtest] [--pace N] [--client]
forecast (S-71) prints only `FORECAST` lines (or `MISSING forecast: <reason>`): seed 20261204, 10000 trials over the (PLANNED rows, non-retro ACCEPTED rows) pairs of the last <= 28 active days; an eta is printed in calendar days or DIVERGES. A backtest (cutoffs with >= 14 active days before and >= 7 after) calibrates it; --backtest lists every cutoff; --pace N prints only `FORECAST ASSUMED` (open items at N per week); --client also writes .hermes/plans/FORECAST_latest.md.
--write only fills .hermes/plans/FLOW_latest.md (generated). --db = a Hermes state.db (read-only, table sessions), repeatable. --selftest = the kit selftest.py whose BUDGETS list is checked. --today fixes the date of the author-wait rule.
Last line: `FLOW OK` (no ACTION) or `FLOW ACTIONS <n>`. Definitions: step state = the LAST row of its id in STEPS.md (ACCEPTED, OBSOLETE, BLOCKED; everything else is open); fail = FAIL or STOP rows of WORKLOG.md;
fpy = ids whose FIRST WORKLOG row is PASS / ids; a question is answered when an `ANSWER Q-NNN <date>` line exists (the last such line gives the date); tokens = input + output (cache tokens are not added).
Rules (PLAN 32.2 / 32.4 / 33.2 / 47.6): AUD defining row = `- AUD-NN |`, `### <date> AUD-NN |` or `| AUD-NN |` (severity = first of the first two cells, status = first status cell, first row of an id wins, a STATUS line is only counted as a candidate); percentile = sorted[min(n-1, round(q*(n-1)))] (half to even); red run = a gate_output/*.txt whose first line starts `$ ` and matches FAIL_REGEX read from tools/kit.env; cost = est_usd over priced sessions only."""
import datetime, json, random, re, sqlite3, sys
from collections import Counter
from fractions import Fraction
from pathlib import Path

USAGE = "usage: flow.py stats [project_root] [--write] [--db name=path]... [--selftest path] [--today YYYY-MM-DD] | flow.py forecast [project_root] [--today YYYY-MM-DD] [--backtest] [--pace N] [--client]"
def progress(argv):
    """`flow.py progress [project ...] [--hours 4]`: percent of the plan, hours per step and hours left, in Bulgarian.
    No project = the current folder. The project is only read; hours come from the DSH session logs (needs `zstd`), and the
    per-day data is kept in ~/.dsh/aw-kit/progress_history.json, so it outlives the logs."""
    import collections, datetime, glob, json, os, shutil, subprocess

    GAP = 600  # s: a longer silence is a break, not work
    WINDOW = 28  # active days used for the average
    HISTORY = os.path.join(os.path.expanduser('~'), '.dsh', 'aw-kit', 'progress_history.json')


    def busy(times):
        t = sorted(times)
        return sum(b - a for a, b in zip(t, t[1:]) if b - a <= GAP) / 3600


    def estimate(days):
        """days = {date: [hours, accepted steps]} -> (hours per step, best, worst) over days with work and steps, or None"""
        use = [v for _, v in sorted(days.items()) if v[0] > 0][-WINDOW:]
        steps = sum(s for _, s in use)
        if steps < 3:
            return None
        mean = sum(h for h, _ in use) / steps
        ratios = [h / s for h, s in use if s >= 2] or [mean]  # a one-step day says little about the spread
        return mean, min(ratios + [mean]), max(ratios + [mean])


    def check(days, past):
        """past = {date: predicted hours per step} -> (date, predicted, real since the next day, steps) of the oldest checkable one"""
        for day in sorted(past):
            later = [v for d, v in days.items() if d > day]
            steps = sum(s for _, s in later)
            if steps >= 3:
                return day, past[day], sum(h for h, _ in later) / steps, steps


    assert busy([0, 60, 5000, 5060]) == 120 / 3600
    assert estimate({'a': [2, 4], 'b': [3, 2]}) == (5 / 6, .5, 1.5)
    assert estimate({'a': [2, 1]}) is None
    assert check({'a': [9, 1], 'b': [2, 4]}, {'a': .7}) == ('a', .7, .5, 4)


    def session_times(project):
        name = re.sub(r'[^A-Za-z0-9_.-]', lambda m: '~%04X' % ord(m[0]), re.sub(r'[\\/:]+', '-', project))
        out = []
        if not shutil.which('zstd'):
            return out  # no decompressor: the percent still prints, hours say `little data`
        for f in glob.glob(os.path.join(os.path.expanduser('~'), '.dsh', 'sessions', '--%s--' % name, '*', 'session.v4.jsonl.zstd')):
            raw = subprocess.run(['zstd', '-dc', f], capture_output=True).stdout.decode('utf-8', 'replace')
            for x in raw.split('\n'):  # not splitlines(): U+2028 inside a message cuts a row
                try:
                    e = json.loads(x)
                except ValueError:
                    continue
                if e.get('time'):
                    out.append(e['time'] / 1000)
        return out


    def accepted_by_day(plans):
        """{date: steps} from STEPS.md; accepts written with a back date (`### ARCH-ACCEPT <date> retro`) are left out."""
        with open(os.path.join(plans, 'STEPS.md'), encoding='utf-8') as fh:
            rows = re.findall(r'^\| (S-\w+) \| (\S+) \| (\w+) \|[^|]*\| ([^|\n]*)', fh.read(), re.M)
        try:
            with open(os.path.join(plans, 'AUDIT_LEDGER.md'), encoding='utf-8', errors='replace') as fh:
                ledger = fh.read().split('\n')
        except OSError:
            ledger = []
        last = {r[0]: r for r in rows}
        out = collections.Counter()
        for sid, day, event, evidence in last.values():
            m = re.search(r'AUDIT_LEDGER\.md:(\d+)', evidence)
            line = ledger[int(m[1]) - 1].split() if m and 0 < int(m[1]) <= len(ledger) else []
            if event == 'ACCEPTED' and not (line[:2] == ['###', 'ARCH-ACCEPT'] and line[3:4] == ['retro']):
                out[day] += 1
        return out


    def collect(project, saved):
        """merge today's logs into the saved days of one project: hours never shrink, steps always come from STEPS.md"""
        days = saved.setdefault('days', {})
        by = collections.defaultdict(list)
        for t in session_times(project):
            by[datetime.date.fromtimestamp(t).isoformat()].append(t)
        if by:
            saved.setdefault('since', (datetime.date.fromisoformat(min(by)) + datetime.timedelta(days=1)).isoformat())  # first day is partial
        steps = accepted_by_day(os.path.join(project, '.hermes', 'plans'))
        for d in set(by) | set(days):
            if d >= saved.get('since', '9'):
                days[d] = [round(max(busy(by.get(d, [])), days.get(d, [0])[0]), 3), steps.get(d, 0)]


    def report(project, per_day, history):
        print('=== %s' % os.path.basename(project))
        if not os.path.isfile(os.path.join(project, '.hermes', 'plans', 'STEPS.md')):
            print('ПРОГРЕС: няма STEPS.md, процент не може да се сметне честно.')
            return
        flow = subprocess.run([sys.executable, '-I', '-B', os.path.abspath(__file__), 'stats', project],
                              capture_output=True, text=True, encoding='utf-8', errors='replace').stdout
        m = re.search(r'FLOW steps total=\d+ accepted=(\d+) open=(\d+) blocked=(\d+) obsolete=\d+ pct=([\d.]+)', flow)
        if not m:
            print('ПРОГРЕС: flow.py не даде ред `FLOW steps`.')
            return
        done, left, blocked, pct = int(m[1]), int(m[2]), int(m[3]), m[4]
        print('ПРОГРЕС: %s%% — %d от %d стъпки приети, %d отворени, %d блокирани' % (pct, done, done + left + blocked, left, blocked))
        saved = history.setdefault(project, {})
        collect(project, saved)
        days = saved['days']
        e = estimate(days)
        active = [h for h, _ in days.values() if h > 0]
        if not e:
            print('ЧАСОВЕ: малко данни, трябват поне 3 приети стъпки в записаните сесии.')
            return
        mean, best, worst = e
        print('СТЪПКА: средно %.2f ч. (по дни от %.2f до %.2f), данни от %d дни' % (mean, best, worst, len(active)))
        need = left * mean
        print('ОСТАВАТ: ~%.1f ч. (от %.1f до %.1f) = %.1f дни по %g ч.; при досегашното темпо %.1f ч./ден = %.1f дни'
              % (need, left * best, left * worst, need / per_day, per_day,
                 sum(active) / len(active), need / (sum(active) / len(active))))
        past = saved.setdefault('forecasts', {})
        c = check(days, past)
        if c:
            print('ПРОВЕРКА: прогнозата от %s беше %.2f ч./стъпка, реално после %.2f (%d стъпки)' % c)
        else:
            print('ПРОВЕРКА: още няма стара прогноза с 3 приети стъпки след нея.')
        past.setdefault(datetime.date.today().isoformat(), round(mean, 3))
        print('Грубо: не брои новите стъпки, които тепърва ще влязат в плана.')


    def run(args):
        sys.stdout.reconfigure(encoding='utf-8')
        per_day = 4.0
        if '--hours' in args:
            i = args.index('--hours')
            per_day = float(args[i + 1])
            del args[i:i + 2]
        try:
            with open(HISTORY, encoding='utf-8') as fh:
                history = json.load(fh)
        except FileNotFoundError:
            history = {}
        for p in args or [os.getcwd()]:
            report(os.path.abspath(p), per_day, history)
        os.makedirs(os.path.dirname(HISTORY), exist_ok=True)
        with open(HISTORY + '.tmp', 'w', encoding='utf-8') as fh:
            json.dump(history, fh, ensure_ascii=False, indent=1)
        os.replace(HISTORY + '.tmp', HISTORY)


    run(argv)


if sys.argv[1:2] == ["progress"]:
    progress(sys.argv[2:])
    sys.exit(0)

argv = sys.argv[1:]
args, DB, OPT, i = [], [], {}, 0
while i < len(argv):
    a = argv[i]
    if a in ("--db", "--selftest", "--today", "--pace"):
        if i + 1 >= len(argv):
            print(USAGE)
            sys.exit(2)
        DB.append(argv[i + 1]) if a == "--db" else OPT.__setitem__(a[2:], argv[i + 1])
        i += 2
    elif a in ("--write", "--backtest", "--client"):
        OPT[a[2:]] = True
        i += 1
    elif a.startswith("--"):
        print(USAGE)
        sys.exit(2)
    else:
        args.append(a)
        i += 1
if (not args or args[0] not in ("stats", "forecast")
        or (args[0] == "forecast" and (OPT.get("write") or DB or "selftest" in OPT))
        or (args[0] == "stats" and OPT.keys() & {"backtest", "pace", "client"})
        or ("pace" in OPT and (not re.fullmatch(r"\d+(\.\d+)?", OPT["pace"]) or not Fraction(OPT["pace"]) or "client" in OPT))):
    print(USAGE)
    sys.exit(2)
FC = args[0] == "forecast"
ROOT = Path(args[1] if len(args) > 1 else ".").resolve()
PL = ROOT / ".hermes" / "plans"
try:
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
except Exception:
    pass
OUT, ACT = ["FLOW rule pct=round-half-even(q*(n-1))"], []


def rd(name):
    p = PL / name
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None


def miss(metric, reason):
    OUT.append(f"MISSING {metric}: {reason}")


def pct(vals, q):
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def day(s):
    return datetime.date.fromisoformat(s[:10])


# --- steps (STEPS.md rows `| S-NN | date | EVENT | module | evidence |`) and modules ---
st, mods_used, evs, last = rd("STEPS.md"), set(), [], {}
lw = (rd("AUDIT_LEDGER.md") or "").splitlines()
retro = lambda sid: sid in cite and cite[sid] <= len(lw) and [lw[cite[sid] - 1].split()[k : k + 1] for k in (0, 1, 3)] == [["###"], ["ARCH-ACCEPT"], ["retro"]]
if st is None:
    miss("steps", "no STEPS.md under .hermes/plans")
else:
    evs = [(m.group(1), m.group(2), m.group(3)) for m in re.finditer(r"^\| (S-\d+) \| (\d{4}-\d\d-\d\d) \| (PLANNED|ACCEPTED|OBSOLETE|BLOCKED|UNBLOCKED|REOPENED) \| ([^|]*?) \|", st, re.M)]
    cite = {m.group(1): int(m.group(2)) for m in re.finditer(r"^\| (S-\d+) \| \d{4}-\d\d-\d\d \| ACCEPTED \|.*AUDIT_LEDGER\.md:(\d+)\s*\|\s*$", st, re.M)}
    mods_used = {m.group(1) for m in re.finditer(r"^\| S-\d+ \| \d{4}-\d\d-\d\d \| [A-Z]+ \| ([^|]*?) \|", st, re.M)}
    last = {sid: e for sid, _, e in evs}
    if not last:
        miss("steps", "STEPS.md has no step row")
    else:
        c = Counter(last.values())
        n, acc, obs, blk = len(last), c["ACCEPTED"], c["OBSOLETE"], c["BLOCKED"]
        mt = rd("MODULES.md")
        if mt is None:
            miss("unsized_modules", "no MODULES.md under .hermes/plans")
            uns = "n/a"
        else:
            uns = 0
            for r in re.findall(r"^\| (M-\d+) \|.*\|\s*(\S*)[^|]*\|\s*$", mt, re.M):
                uns += r[1] == "PLANNED" and r[0] not in mods_used
        pc = f"{100 * acc / (n - obs):.1f}" if n - obs else "n/a"
        OUT.append(f"FLOW steps total={n} accepted={acc} open={n - acc - obs - blk} blocked={blk} obsolete={obs} pct={pc} unsized_modules={uns}")
        # rule scope-growth: arrival p50 >= acceptance p50 per active day, over >= 14 active days
        days = {}
        for _, d, e in evs:
            if e in ("PLANNED", "ACCEPTED"):
                days.setdefault(d, Counter())[e] += 1
        if len(days) < 14:
            miss("scope-growth", f"{len(days)} active days < 14")
        else:
            arr, ac = pct([v["PLANNED"] for v in days.values()], .5), pct([v["ACCEPTED"] for v in days.values()], .5)
            if arr >= ac:
                ACT.append(f"FLOW ACTION scope-growth arrival_p50={arr} >= acceptance_p50={ac} over {len(days)} active days")
        # rule right-size: lead time (first PLANNED -> last ACCEPTED date), accepts whose cited ledger line is a retro marker excluded, p85 / p50 > 3
        fp, la = {}, {}
        for sid, d, e in evs:
            if e == "PLANNED":
                fp[sid] = min(fp.get(sid, d), d)
            elif e == "ACCEPTED":
                la[sid] = max(la.get(sid, d), d)
        lead = [(day(la[s]) - day(fp[s])).days for s in la if s in fp]
        clean = [(day(la[s]) - day(fp[s])).days for s in la if s in fp and not retro(s)]
        if not lead:
            miss("right-size", "no accepted step with a PLANNED row")
        else:
            OUT.append(f"FLOW lead_time all p50/p85={pct(lead, .5)}/{pct(lead, .85)} over {len(lead)} excluding_retro p50/p85=" + (f"{pct(clean, .5)}/{pct(clean, .85)} over {len(clean)}" if clean else "n/a over 0") + f" ({len(lead) - len(clean)} retro accepts excluded)")
            if not clean:
                miss("right-size", "no accepted step without a retro accept")
            elif pct(clean, .5) == 0:
                OUT.append(f"FLOW right-size n/a (p50 0) over {len(clean)} accepted steps")
            elif pct(clean, .85) / pct(clean, .5) > 3:
                ACT.append(f"FLOW ACTION right-size lead_p85={pct(clean, .85)} / lead_p50={pct(clean, .5)} days over {len(clean)} accepted steps (retro accepts excluded)")

# --- forecast (S-71): mode `forecast` prints only its own lines and exits here, before the cards section; the sample = per active day (PLANNED rows, non-retro ACCEPTED rows) ---
if FC:
    cnt, FO = {}, []
    for sid, d, e in evs:
        if e == "PLANNED" or (e == "ACCEPTED" and not retro(sid)):
            cnt.setdefault(d, [0, 0])[e == "ACCEPTED"] += 1
    D = sorted(cnt)
    try:
        td = datetime.date.fromisoformat(OPT["today"]) if "today" in OPT else datetime.date.today()
    except ValueError:
        td = None
    if "pace" in OPT and last:
        pv, op = Fraction(OPT["pace"]), n - acc - obs - blk
        FO.append(f"FORECAST ASSUMED pace={OPT['pace']} per week open={op} eta_days={-(-op * 7 * pv.denominator // pv.numerator)}")
    elif st is None:
        FO.append("MISSING forecast: no STEPS.md under .hermes/plans")
    elif not D:
        FO.append("MISSING forecast: no active day (a PLANNED row or a non-retro ACCEPTED row) in STEPS.md")
    elif td is None:
        FO.append(f"MISSING forecast: --today {OPT['today']} is not YYYY-MM-DD")
    else:
        W = D[-28:]
        pairs = [tuple(cnt[d]) for d in W]
        span = (max(day(W[-1]), td) - day(W[0])).days + 1
        op = n - acc - obs - blk

        def sim(frozen):
            rng, res = random.Random(20261204), []
            for _ in range(10000):
                rem, k = op, 0
                while rem > 0 and k < 365:
                    p, a = pairs[rng.randrange(len(pairs))]
                    rem += -a if frozen else p - a
                    k += 1
                res.append(k if rem <= 0 else 366)
            return res

        cal = lambda v: "DIVERGES" if v > 365 else -(-v * span // len(W))
        r1, r0 = sim(False), sim(True)
        FO.append("FORECAST rule pct=round-half-even(q*(n-1)) seed=20261204 trials=10000 cap=365 window<=28")
        bt = []
        for i in range(14, len(D) - 6):
            rg = random.Random(20261204)
            hp = [cnt[x] for x in D[max(0, i - 28):i]]
            sums = [sum(hp[rg.randrange(len(hp))][1] for _ in range(7)) for _ in range(10000)]
            lo, hi, act = pct(sums, .15), pct(sums, .85), sum(cnt[x][1] for x in D[i:i + 7])
            bt.append((D[i], lo, hi, act, lo <= act <= hi))
        hit = sum(b[4] for b in bt)
        if "backtest" in OPT:
            FO += [f"BACKTEST cutoff={c} band={lo}-{hi} actual={act} {'HIT' if h else 'MISS'}" for c, lo, hi, act, h in bt]
        FO.append(f"BACKTEST cutoffs={len(bt)} hit={hit} rate=" + (f"{hit / len(bt):.2f}" if bt else "n/a"))
        cw = "CALIBRATED" if len(bt) >= 8 and hit * 10 >= 7 * len(bt) else "UNCALIBRATED"
        FO.append(f"FORECAST open={op} pct={pc} window={len(W)} eta_p50_days={cal(pct(r1, .5))} eta_p85_days={cal(pct(r1, .85))} frozen_scope_p85_days={cal(pct(r0, .85))} diverged={r1.count(366) / 10000:.2f} active_ratio={len(W) / span:.2f} {cw}")
        if OPT.get("client"):
            rg = "DIVERGES" if cal(pct(r1, .85)) == "DIVERGES" else f"{cal(pct(r1, .5))}-{cal(pct(r1, .85))}"
            (PL / "FORECAST_latest.md").write_text("<!-- WRITER: tools/flow.py forecast --client | GENERATED: never edit by hand (LAW-10) -->\n" + "\n".join([
                f"- Дата на измерване / Measurement date: {td.isoformat()}",
                f"- Приети стъпки, % / Steps accepted, %: {pc}",
                f"- Неоразмерени модули / Unsized modules: {uns}",
                f"- Диапазон p50-p85, календарни дни / Range p50-p85, calendar days: {rg}",
                f"- Калибрация / Calibration: {cw}",
                "- Нов обем работа мести диапазона. / New scope moves the range."]) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(FO))
    sys.exit(0)

# --- cards (WORKLOG.md headings `## <ID> | <time> | PASS|FAIL|STOP |`) ---
wl = rd("WORKLOG.md")
if wl is None:
    miss("cards", "no WORKLOG.md under .hermes/plans")
else:
    rows = re.findall(r"^## ((?:T|CHK|SPEC)-\d+) \| (\S+) \| (PASS|FAIL|STOP)", wl, re.M)
    if not rows:
        miss("cards", "WORKLOG.md has no card row")
    else:
        first = {}
        for cid, _, res in rows:
            first.setdefault(cid, res)
        cyc = []
        for cid, ts, res in rows:
            f = PL / "backups" / "task-start.d" / f"{cid}.json"
            if res == "PASS" and f.is_file():
                try:
                    t0 = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", json.loads(f.read_text(encoding="utf-8")).get("t0"))  # +0200 -> +02:00 (py<3.11)
                    cyc.append((datetime.datetime.fromisoformat(ts) - datetime.datetime.fromisoformat(t0)).total_seconds() / 60)
                except (ValueError, TypeError, OSError):
                    pass
        fpy = f"{sum(v == 'PASS' for v in first.values()) / len(first):.2f}"
        cy = f"{pct(cyc, .5):.1f}" if cyc else "UNMEASURED"
        OUT.append(f"FLOW cards rows={len(rows)} fail={sum(r[2] != 'PASS' for r in rows)} fpy={fpy} cycle_p50_min={cy}")
        # rule card-quality: fpy of the last 10 card ids (by first appearance) < 0.80
        if len(first) < 10:
            miss("card-quality", f"{len(first)} card ids < 10")
        else:
            l10 = [first[k] for k in list(first)[-10:]]
            if l10.count("PASS") / 10 < 0.80:
                ACT.append(f"FLOW ACTION card-quality fpy={l10.count('PASS') / 10:.2f} over the last 10 card ids")

# --- questions (QUESTIONS.md headings `## Q-NNN | <time> | ...` and `ANSWER Q-NNN <date>` lines) ---
QID = r"Q-(?:(?:T|CHK|SPEC)-\d{3,5}-\d+|\d+)"  # questions.ID; no sibling import: flow.py also runs as a lone copy
qs, qf = rd("QUESTIONS.md"), sorted((PL / "questions").glob("Q-*.md"))
if qf: qs = (qs or "") + "".join("\n" + (rd("questions/" + p.name) or "") for p in qf)
if qs is None:
    miss("questions", "no QUESTIONS.md under .hermes/plans")
else:
    heads = re.findall(rf"^## ({QID}) \| (\S+) \|", qs, re.M)
    ans = {m.group(1): m.group(2) for m in re.finditer(rf"^\s*ANSWER ({QID}) (\d{{4}}-\d\d-\d\d)", qs, re.M)}
    lat = [(day(ans[q]) - day(t)).days for q, t in heads if q in ans]
    lp = str(pct(lat, .5)) if lat else "n/a"
    OUT.append(f"FLOW questions open={sum(q not in ans for q, _ in heads)} latency_p50_days={lp}")
    try:
        today = datetime.date.fromisoformat(OPT["today"]) if "today" in OPT else datetime.date.today()
    except ValueError:
        today = None
        miss("author-wait", f"--today {OPT['today']} is not YYYY-MM-DD")
    for q, t in heads if today else []:
        if q not in ans and (today - day(t)).days > 2:
            ACT.append(f"FLOW ACTION author-wait {q} open {(today - day(t)).days} days")

# --- quality: AUDIT_LEDGER.md (PLAN 32.2: defining rows only; a STATUS line is a candidate, never merged) and ARCHITECT_FEEDBACK.md (aw.py improve logic) ---
led, fb = rd("AUDIT_LEDGER.md"), rd("ARCHITECT_FEEDBACK.md")
if led is None or fb is None:
    miss("quality", "no " + " or ".join(n for n, t in (("AUDIT_LEDGER.md", led), ("ARCHITECT_FEEDBACK.md", fb)) if t is None) + " under .hermes/plans")
else:
    DEF = [re.compile(r"^- (AUD-\d+) \|"), re.compile(r"^### \S+ (AUD-\d+) \|"), re.compile(r"^\| (AUD-\d+) \|")]
    lines, defs = led.splitlines(), {}
    for n, ln in enumerate(lines, 1):
        for rx in DEF:
            m = rx.match(ln)
            if m:
                if m.group(1) not in defs:
                    cells = [c.strip() for c in ln[m.end():].split("|")]
                    defs[m.group(1)] = (next((c for c in cells[:2] if c in ("CRIT", "HIGH", "MED", "LOW")), None), next((c for c in cells if c in ("OPEN", "AUTHOR", "FIXED", "WONTFIX")), None), n)
                break
    ids = set(re.findall(r"\bAUD-\d+\b", led))
    cand, cids = 0, set()
    for n, ln in enumerate(lines, 1):
        if re.search(r"\b(OPEN|AUTHOR|FIXED|WONTFIX)\b", ln):
            for x in set(re.findall(r"\bAUD-\d+\b", ln)):
                if defs.get(x, (0, 0, 0))[2] != n:
                    cand += 1
                    cids.add(x)
    fst, SW = {}, re.compile(r"\b(OPEN|APPLIED|IGNORED|AUTOMATED|CLOSED)\b", re.I)
    for ln in fb.splitlines():
        cols = [c.strip() for c in ln[3:].split("|")]
        fids, sw = re.findall(r"\bF-\d+\b", ln), SW.search(cols[-1]) if len(cols) >= 3 else None
        if not (ln.startswith("## ") and fids and sw):
            continue
        s = "APPLIED" if sw.group(1).upper() == "CLOSED" else sw.group(1).upper()
        if len(cols) >= 4 and re.fullmatch(r"F-\d+", cols[1]):
            fst[cols[1]] = s
        else:
            fst.update({f: s for f in fids})
    oc = Counter(v[0] for v in defs.values() if v[1] == "OPEN")
    OUT.append(f"FLOW quality aud_open_def={oc['CRIT']}/{oc['HIGH']}/{oc['MED']}/{oc['LOW']} aud_nostatus={sum(v[1] is None for v in defs.values())} aud_candidates={cand}/{len(cids)} f_open={sum(v == 'OPEN' for v in fst.values())} f_automated={sum(v == 'AUTOMATED' for v in fst.values())}")
    nod = sorted(ids - set(defs))
    if nod:
        miss("aud_def", f"no definition row ({len(nod)} ids: {', '.join(nod)})")

# --- runs: gate files (first line `$ `) matching FAIL_REGEX of tools/kit.env, read at run time; a lower bound (exit code and count < floor are not saved in the file) ---
kit = (ROOT / "tools" / "kit.env").read_text(encoding="utf-8", errors="replace") if (ROOT / "tools" / "kit.env").is_file() else ""
fr, go = re.search(r"^FAIL_REGEX=(.*)$", kit, re.M), PL / "gate_output"
if not fr or not go.is_dir():
    miss("runs", "no FAIL_REGEX in tools/kit.env" if not fr else "no gate_output under .hermes/plans")
else:
    try:
        rx = re.compile(fr.group(1).rstrip("\r"))
        gt = [t for t in (p.read_text(encoding="utf-8", errors="replace") for p in sorted(go.glob("*.txt"))) if t.startswith("$ ")]
        fc = len(list((go / "fail").glob("*.txt")))  # S-90 copies of red runs (only runs after its install); never a total, so red= stays a lower bound
        OUT.append(f"FLOW runs gate_files={len(gt)} red={sum(bool(rx.search(t)) for t in gt)} fail_copies={fc} (lower bound)")
    except re.error as e:
        miss("runs", f"FAIL_REGEX does not compile: {e}")

# --- cost: sessions of each --db (tokens = input + output; cost only when the db carries a rate) ---
if not DB:
    miss("cost", "no --db given")
for spec in DB:
    name, _, path = spec.partition("=")
    if not (name and path):
        miss("cost", f"--db needs name=path, got {spec}")
    elif not Path(path).is_file():
        miss(f"cost {name}", "no such file")
    else:
        try:
            con = sqlite3.connect("file:" + Path(path).resolve().as_posix() + "?mode=ro", uri=True)
            ti, to = con.execute("select sum(input_tokens), sum(output_tokens) from sessions").fetchone()
            rows = con.execute("select estimated_cost_usd, cost_source, actual_cost_usd from sessions").fetchall()
            con.close()
        except sqlite3.Error as e:
            miss(f"cost {name}", f"sqlite: {e}")
            continue
        if ti is None or to is None:
            miss(f"cost {name}", "no session row with token counts")
        else:
            ok = [r for r in rows if r[0] is not None and r[1] not in (None, "none")]
            ln = f"FLOW cost {name} tokens={int(ti) + int(to)}"
            if ok:
                ln += f" est_usd={sum(r[0] for r in ok):.2f} sources=" + ",".join(f"{k}:{v}" for k, v in sorted(Counter(r[1] for r in ok).items()))
            act = [r[2] for r in rows if r[2] is not None]
            OUT.append(ln + (f" actual_usd={sum(act):.2f}" if act else ""))
            if len(rows) > len(ok):
                miss(f"cost {name}", f"{len(rows) - len(ok)} sessions unpriced")

# --- rule prompt-budget: a prompt file at >= 99% of its BUDGETS limit in the kit selftest.py (chars, as the selftest counts) ---
if "selftest" not in OPT:
    miss("prompt-budget", "no --selftest <path> given")
elif not Path(OPT["selftest"]).is_file():
    miss("prompt-budget", f"no such file {OPT['selftest']}")
else:
    sp = Path(OPT["selftest"])
    m = re.search(r"BUDGETS = \[(.*?)\n\]", sp.read_text(encoding="utf-8", errors="replace"), re.S)
    pairs = re.findall(r'\("([^"]+)", (\d+)\)', m.group(1)) if m else []
    if not pairs:
        miss("prompt-budget", "no BUDGETS list in the selftest")
    for rel, lim in pairs:
        f = sp.parent / rel
        if f.is_file():
            n = len(f.read_text(encoding="utf-8", errors="replace"))
            if n * 100 >= 99 * int(lim):
                ACT.append(f"FLOW ACTION prompt-budget {rel} {n}/{lim} chars")

OUT += ACT
OUT.append("FLOW OK" if not ACT else f"FLOW ACTIONS {len(ACT)}")
print("\n".join(OUT))
if OPT.get("write"):
    (PL / "FLOW_latest.md").write_text("<!-- WRITER: tools/flow.py | GENERATED: never edit by hand (LAW-10) -->\n" + "\n".join(OUT) + "\n", encoding="utf-8", newline="\n")
