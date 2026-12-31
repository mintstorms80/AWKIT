#!/usr/bin/env python3
"""stuck.py [hours of history=6] | stuck.py --self-test

Which DeepSeek Harness (DSH) children are working now, since when each is silent and which command it waits on.
Reads the session logs (DSH_HOME, else the .dsh of the home folder) and writes nothing. Needs the `zstd` program.
CUT <child> <time>: the last turn of a child of the current session (DSH_SESSION_ID; every child when that is not set)
ended at the length limit, whether it still counts as working or has finished. No text of an answer is printed.
NOT YET TRIED ON A LIVE STUCK CHILD: only on made-up logs.
Exit: 0 = logs were read, or none is that recent; 2 = nothing could be read or bad arguments; 1 = self-test failed.
A log that cannot be read gets an UNREADABLE line of its own: its children are unknown, not calm."""
import glob
import json
import os
import shutil
import subprocess
import sys
import time

LOG_NAME = 'session.v4.jsonl.zstd'
# 20: in one week of use 53 of 56 child silences over 10 min were normal waits, all under 20 (measured 2026-12-25)
QUIET_MIN, LONG_MIN = 20, 60


def look(ev, now):
    """None for the root session or a finished child, else (label, preset, total min, silent min, pending calls)."""
    head, label, open_turn, pending, last = {}, '', False, {}, 0
    for e in ev:
        t, d = e.get('type'), e.get('data') or {}
        last = e.get('time') or last
        if t == 'session':
            head = e
        elif t == 'subagent/descriptor':
            label = d.get('label', '')
        elif t == 'turn/start':
            open_turn = True
        elif t == 'turn/end':
            open_turn, pending = False, {}
        elif t == 'tool/call':
            pending[d.get('callId')] = (d.get('name'), d.get('arguments') or '', e.get('time') or last)
        elif t == 'tool/result':
            pending.pop(d.get('message', {}).get('toolCallId'), None)
    if head.get('origin') != 'subagent' or not open_turn:
        return None
    mins = lambda ms: (now * 1000 - ms) / 60000
    calls = []
    for name, args, at in pending.values():
        try:
            args = json.loads(args).get('command') or args
        except (ValueError, AttributeError):
            pass
        calls.append((name, ' '.join(str(args).split())[:160], mins(at)))
    return label, head.get('agentPreset', ''), mins(head.get('createdAt', last)), mins(last), calls


def cut(ev, me):
    """(child, time in ms) when the LAST turn of a child of session `me` (any child if `me` is empty) ended max-tokens, else None."""
    head, label, at = {}, '', None
    for e in ev:
        t, d = e.get('type'), e.get('data') or {}
        if t == 'session':
            head = e
        elif t == 'subagent/descriptor':
            label = d.get('label', '')
        elif t == 'turn/start':
            at = None
        elif t == 'turn/end':
            at = (e.get('time') or 0) if (d.get('reason') or {}).get('kind') == 'max-tokens' else None
    if head.get('origin') != 'subagent' or at is None or (me and head.get('parentSession') != me):
        return None
    return ' '.join(str(label).split()) or head.get('id', '?'), at


def verdict(total, silent):
    if silent >= QUIET_MIN:
        return 'SILENT %.0f min - probably stuck' % silent
    return 'working over an hour' if total >= LONG_MIN else 'working'


def events(zstd, path):
    """The events of one log. The last frame of a live log may be half written: what decodes is used."""
    try:
        raw = subprocess.run([zstd, '-dc', path], capture_output=True).stdout
    except OSError:
        return []
    ev = []
    for line in raw.decode('utf-8', 'replace').split('\n'):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            ev.append(e)
    return ev


def self_test():
    h = [{'type': 'session', 'origin': 'subagent', 'createdAt': 0, 'agentPreset': 'p'},
         {'type': 'turn/start', 'time': 1},
         {'type': 'tool/call', 'time': 60000, 'data': {'callId': 'a', 'name': 'pwsh', 'arguments': '{"command": "sleep  9"}'}}]
    done = {'type': 'tool/result', 'time': 90000, 'data': {'message': {'toolCallId': 'a'}}}
    cases = [
        look(h, 1200)[2:] == (20, 19, [('pwsh', 'sleep 9', 19)]),
        look(h + [done], 1200)[4] == [],
        look(h + [{'type': 'turn/end', 'time': 2}], 1200) is None,
        look([dict(h[0], origin='user')] + h[1:], 1200) is None,
        verdict(30, 25).startswith('SILENT'),
        verdict(20, 19) == 'working',
        verdict(20, 20).startswith('SILENT'),
        verdict(59, 1) == 'working',
        verdict(60, 1) == 'working over an hour',
    ]
    bad = [n for n, ok in enumerate(cases, 1) if not ok]
    print('STUCK SELFTEST FAIL cases=%s' % bad if bad else 'STUCK SELFTEST PASS cases=%d' % len(cases))
    return 1 if bad else 0


def main(argv):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if argv == ['--self-test']:
        return self_test()
    try:
        if len(argv) > 1:
            raise ValueError
        hours = float(argv[0]) if argv else 6.0
    except ValueError:
        print('usage: stuck.py [hours of history=6] | --self-test')
        return 2
    now = time.time()
    root = os.path.join(os.environ.get('DSH_HOME') or os.path.join(os.path.expanduser('~'), '.dsh'), 'sessions')
    if not os.path.isdir(root):
        print('UNREADABLE: no sessions folder %s - the state of the children is unknown.' % root)
        return 2
    zstd = shutil.which('zstd')
    if not zstd:
        print('UNREADABLE: no `zstd` program on PATH, the session logs cannot be read - the state of the children is unknown.')
        return 2
    seen = read = bad = found = 0
    me = os.environ.get('DSH_SESSION_ID', '')
    for folder in sorted(glob.glob(os.path.join(glob.escape(root), '*', '*'))):
        logs = glob.glob(os.path.join(glob.escape(folder), 'session*.jsonl*'))
        if not logs:
            continue
        seen += 1
        path = os.path.join(folder, LOG_NAME)
        known = path in logs
        try:
            if now - max(os.path.getmtime(f) for f in ([path] if known else logs)) > hours * 3600:
                continue
            ev = events(zstd, path) if known else []
            if not any(e.get('type') == 'session' for e in ev):
                raise ValueError('no session events in it' if known else 'no %s here, only a log with another name' % LOG_NAME)
            r = look(ev, now)
            c = cut(ev, me)
            c = c and 'CUT %s %s' % (c[0], time.strftime('%Y-%m-%d %H:%M', time.localtime(c[1] / 1000)))
        except Exception as error:  # any surprise in one log is said and the other logs are still read
            bad += 1
            print('UNREADABLE %s: %s: %s' % (folder, type(error).__name__, error))
            continue
        read += 1
        if c:
            print(c)
        if not r:
            continue
        found += 1
        label, preset, total, silent, calls = r
        project = os.path.basename(next((str(e.get('cwd', '')) for e in ev if e.get('type') == 'session'), ''))
        print('\n%s | %s | %s\n   %s; started %.0f min ago, last sign %.0f min ago' % (
            project, preset, label, verdict(total, silent), total, silent))
        for name, command, age in calls:
            print('   waiting %.0f min: %s  %s' % (age, name, command))
    if not seen:
        print('UNREADABLE: no session log under %s - the state of the children is unknown.' % root)
        return 2
    if found:
        print('\nIf DSH is closed, the children listed were cut off; they are not working.')
    elif read:
        print('No working child in the %d log(s) read (last %g h).' % (read, hours))
    elif not bad:
        print('No working child: no session log was written in the last %g h (%d older, not opened).' % (hours, seen))
    if bad:
        print('%d log(s) could not be read (above): their children are unknown.' % bad)
    return 2 if bad and not read else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
