#!/usr/bin/env python3
"""aw_vault: copies of a project, outside it, that a child process cannot delete or overwrite (S-308).

usage: aw_vault.py --vault DIR [--min-free-gb N] snap ROOT [--skip-same] | verify [ID] | list | restore ID --to NEWFOLDER
Layout: DIR/<project>/objects/<2>/<sha256> and DIR/<project>/<time>/manifest.json (written last: a copy without
a manifest is not a copy). No command deletes a copy. Exit: 0 ok, 1 damaged or not copied, 2 refused, 3 low disk space.
snap prints SHRUNK when 20 files and a tenth of the last copy are gone. --skip-same: no new copy of an unchanged tree.
Skipped: node_modules .venv __pycache__ dist; listed: .env .env.* mcr/data links and the lines of .aw/vault_skip.txt.
Known limit: the owner of the files can lift the lock on purpose (icacls, takeown, chmod), and a copy on the same
disk is no help against a dead disk. An unchanged size and time means an unchanged file.
"""
import argparse, fnmatch, hashlib, json, os, shutil, stat, subprocess, sys, time

NOISE = {"node_modules", ".venv", "__pycache__", "dist"}
CHUNK = 1 << 20
WINDOWS = os.name == "nt"


class Stop(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def lp(path):
    """Absolute path that may be longer than 260 characters."""
    p = os.path.abspath(path)
    if not WINDOWS or p.startswith("\\\\?\\"):
        return p
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


def inside(path, folder):
    a, b = (os.path.normcase(os.path.realpath(x)) for x in (path, folder))
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def copy_new(src, dst):
    """Write src into the new file dst; return the sha256 of the bytes written."""
    h = hashlib.sha256()
    with open(src, "rb") as f, open(dst, "xb") as g:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
            g.write(block)
    return h.hexdigest()


def icacls(folder, *aces):
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True).stdout
    sid = out.decode("ascii", "replace").strip().rsplit(",", 1)[-1].strip('"')
    cmd = ["icacls", folder]
    for ace in aces:
        cmd += ["/deny", f"*{sid}:{ace}"]
    r = subprocess.run(cmd + ["/Q"], capture_output=True)
    if r.returncode != 0:
        raise Stop(1, f"LOCK FAILED icacls rc={r.returncode} on {folder}")


def lock_new(vault, project):
    """Deny ACEs that every later file and folder inherits; adding new files stays allowed."""
    marker = os.path.join(project, "locked")
    if not WINDOWS or os.path.exists(marker):
        return
    icacls(vault, "(DE,DC)")
    icacls(project, "(OI)(IO)(DE,WD,AD)", "(CI)(DE,DC)")
    try:
        with open(marker, "x"):
            pass
    except FileExistsError:
        pass                                # another copy that started at the same moment made it


def chmod_tree(project, locked):
    """Outside Windows: folders lose the write bit after a copy and get it back for the next one."""
    if WINDOWS or not os.path.isdir(project):
        return
    for cur, _dirs, files in os.walk(project):
        os.chmod(cur, 0o555 if locked else 0o755)
        for name in files if locked else ():
            os.chmod(os.path.join(cur, name), 0o444)


def check_free(vault, need, min_free):
    at = os.path.abspath(vault)
    while not os.path.exists(at):
        at = os.path.dirname(at)
    free = shutil.disk_usage(at).free
    if free - need < min_free:
        raise Stop(3, f"LOW DISK free={free} need={need} keep={min_free}: nothing more is written, no copy is made")


def safe_rel(rel):
    parts = rel.split("/")
    return bool(rel) and "\\" not in rel and ":" not in rel and all(p not in ("", ".", "..") for p in parts)


def load(snapdir):
    try:
        with open(os.path.join(snapdir, "manifest.json"), "rb") as f:
            m = json.loads(f.read().decode("utf-8"))
        ok = all(safe_rel(e["path"]) for e in m["files"]) and all(safe_rel(d) for d in m["dirs"])
        return m if ok and m["root"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def copies(project):
    """(name, manifest or None) of every copy folder, oldest first."""
    if not os.path.isdir(project):
        return []
    names = sorted(n for n in os.listdir(project) if n != "objects" and os.path.isdir(os.path.join(project, n)))
    return [(n, load(os.path.join(project, n))) for n in names]


def last_copy(project):
    good = [m for _n, m in copies(project) if m]
    return good[-1] if good else None


def why_skipped(rel, name, isdir, patterns):
    if isdir and name in NOISE:
        return "noise"
    if not isdir and (name == ".env" or name.startswith(".env.")):
        return "default"
    if rel == "mcr/data":
        return "default"
    for p in patterns:
        if rel == p or rel.startswith(p + "/") or fnmatch.fnmatch(rel, p):
            return "vault_skip"
    return None


def is_link(path):
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or (stat.S_ISDIR(st.st_mode) and bool(getattr(st, "st_file_attributes", 0) & 0x400))


def walk(root):
    """(files, folders, skipped [rel, reason], failed) of root, as project-relative names with '/'."""
    base = lp(root)
    patterns = []
    skip = os.path.join(base, ".aw", "vault_skip.txt")
    if os.path.isfile(skip):
        with open(skip, encoding="utf-8-sig") as f:
            patterns = [s.strip().replace("\\", "/").strip("/") for s in f]
        patterns = [s for s in patterns if s and not s.startswith("#")]
    files, folders, skipped, failed = [], [], [], []
    for cur, dirs, names in os.walk(base, onerror=lambda e: failed.append(f"{e.filename}: {e.strerror}")):
        head = cur[len(base):].strip(os.sep).replace(os.sep, "/")
        for isdir, group in ((True, sorted(dirs)), (False, sorted(names))):
            for name in group:
                rel = f"{head}/{name}" if head else name
                why = why_skipped(rel, name, isdir, patterns) or ("link" if is_link(os.path.join(cur, name)) else None)
                if why:
                    if why != "noise":
                        skipped.append([rel, why])
                    if isdir:
                        dirs.remove(name)
                else:
                    (folders if isdir else files).append(rel)
    return files, folders, skipped, failed


def stamp_of(path):
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


def written(obj, sha):
    """True when the object another copy is writing gets its whole content within 5 seconds."""
    for _attempt in range(50):
        if sha_file(obj) == sha:
            return True
        time.sleep(0.1)
    return False


def put(project, src, sha):
    """Keep the content of src once, read it back; return the object name or None when src changed meanwhile."""
    for n in range(100):
        name = f"{sha[:2]}/{sha}" + (f".{n}" if n else "")
        obj = os.path.join(project, "objects", name)
        if os.path.exists(obj):
            if sha_file(obj) == sha:
                return name, False
            continue                        # left by a broken run: keep it, write beside it
        os.makedirs(os.path.dirname(obj), exist_ok=True)
        try:
            if copy_new(src, obj) != sha:
                return None, False
        except FileExistsError:             # another copy is writing this object now
            if written(obj, sha):
                return name, False
            continue
        if sha_file(obj) != sha:
            raise Stop(1, f"READ BACK FAILED {obj}: no copy is made")
        return name, True
    raise Stop(1, f"READ BACK FAILED {sha}: 100 damaged objects")


def take(project, vault, src, old, min_free):
    """Manifest entry of one file and whether an object was written; (None, False) when it never held still."""
    size, mtime = stamp_of(src)
    if old and (old["size"], old["mtime_ns"]) == (size, mtime):
        obj = os.path.join(project, "objects", old["obj"])
        if os.path.isfile(obj) and os.path.getsize(obj) == size:
            return dict(old), False
    for _attempt in range(3):
        before = stamp_of(src)
        check_free(vault, before[0], min_free)
        sha = sha_file(src)
        name, new = put(project, src, sha)
        if name and stamp_of(src) == before:
            return {"size": before[0], "mtime_ns": before[1], "sha256": sha, "obj": name}, new
    return None, False


def new_folder(project, now):
    """Make the folder of this copy and return its name."""
    when, n = now, 1
    while True:
        try:
            os.mkdir(os.path.join(project, when))
            return when
        except FileExistsError:
            n += 1
            when = f"{now}_{n:03d}"


def content(entries):
    return {e["path"]: (e["sha256"], e["obj"]) for e in entries}


def snap(vault, root, min_free, skip_same=False):
    started = time.monotonic()
    root = os.path.abspath(root)
    if not os.path.isdir(lp(root)):
        raise Stop(2, f"REFUSED not a folder: {root}")
    if inside(root, vault) or inside(vault, root):
        raise Stop(2, "REFUSED the vault and the project must be outside each other")
    check_free(vault, 0, min_free)
    base = os.path.basename(root.rstrip("\\/")) or "root"
    project = os.path.join(vault, base)
    last = last_copy(project)
    if last and os.path.normcase(last["root"]) != os.path.normcase(root):
        base += "-" + hashlib.sha256(os.path.normcase(root).encode("utf-8")).hexdigest()[:8]
        project = os.path.join(vault, base)
        last = last_copy(project)
    os.makedirs(project, exist_ok=True)
    chmod_tree(project, False)
    lock_new(vault, project)
    os.makedirs(os.path.join(project, "objects"), exist_ok=True)
    now = time.strftime("%Y-%m-%d_%H%M%S")
    # A folder here cannot be removed again, so with --skip-same it is made after the comparison.
    when = None if skip_same and last else new_folder(project, now)
    old = {e["path"]: e for e in last["files"]} if last else {}
    files, folders, skipped, failed = walk(root)
    entries, unstable, new, total = [], [], 0, 0
    for rel in files:
        src = os.path.join(lp(root), *rel.split("/"))
        try:
            entry, wrote = take(project, vault, src, old.get(rel), min_free)
        except OSError as e:
            failed.append(f"{rel}: {e.strerror or e}")
            continue
        if entry is None:
            unstable.append(rel)
            continue
        entry["path"] = rel
        entries.append(entry)
        new += wrote
        total += entry["size"]
    gone = len(set(old) - set(files))
    if when is None:
        if not (unstable or failed) and content(entries) == content(last["files"]) and (
                folders, skipped) == (last["dirs"], last.get("skipped")):
            chmod_tree(project, True)
            for rel, why in skipped:
                print(f"SKIPPED {rel} ({why})")
            print(f"SNAP SAME id={base}/{last['time']}")
            return 0
        when = new_folder(project, now)
    manifest = {"root": root, "time": when, "files": entries, "dirs": folders, "skipped": skipped,
                "unstable": unstable, "failed": failed}
    with open(os.path.join(project, when, "manifest.json"), "xb") as f:
        f.write(json.dumps(manifest, ensure_ascii=False, indent=0).encode("utf-8"))
    chmod_tree(project, True)
    for rel, why in skipped:
        print(f"SKIPPED {rel} ({why})")
    for rel in unstable:
        print(f"UNSTABLE {rel} (changed while it was copied: not in this copy)")
    for text in failed:
        print(f"FAILED {text} (not in this copy)")
    if gone >= 20 and gone * 10 >= len(old):
        print(f"SHRUNK files={len(files)} before={len(old)} missing={gone}")
    word = "PARTIAL" if unstable or failed else "OK"
    print(f"SNAP {word} id={base}/{when} files={len(entries)} new={new} bytes={total} seconds={time.monotonic() - started:.1f}")
    return 0 if word == "OK" else 1


def projects(vault):
    if not os.path.isdir(vault):
        raise Stop(2, f"REFUSED no vault at {vault}")
    return sorted(n for n in os.listdir(vault) if os.path.isdir(os.path.join(vault, n, "objects")))


def find(vault, ident):
    parts = ident.replace("\\", "/").split("/")
    if len(parts) != 2 or not all(safe_rel(p) for p in parts):
        raise Stop(2, f"REFUSED an ID is <project>/<time>, got {ident}")
    m = load(os.path.join(vault, *parts))
    if not m:
        raise Stop(2, f"REFUSED no copy {ident} (no readable manifest)")
    return os.path.join(vault, parts[0]), m


def show(vault):
    for p in projects(vault):
        for name, m in copies(os.path.join(vault, p)):
            if m:
                print(f"{p}/{name} files={len(m['files'])} bytes={sum(e['size'] for e in m['files'])} root={m['root']}")
            else:
                print(f"INCOMPLETE {p}/{name}")
    return 0


def verify(vault, ident):
    if ident:
        find(vault, ident)
    seen, bad, count = {}, 0, 0
    for p in projects(vault):
        for name, m in copies(os.path.join(vault, p)):
            if ident and f"{p}/{name}" != ident.replace("\\", "/"):
                continue
            if not m:
                print(f"INCOMPLETE {p}/{name}")
                continue
            count += 1
            for e in m["files"]:
                obj = os.path.join(vault, p, "objects", e["obj"])
                if obj not in seen:
                    try:
                        seen[obj] = (os.path.getsize(obj), sha_file(obj))
                    except OSError:
                        seen[obj] = None
                if seen[obj] != (e["size"], e["sha256"]):
                    bad += 1
                    print(f"BAD {p}/{name} {e['path']} object={e['obj']}")
    print(f"VERIFY {'FAIL' if bad else 'OK'} copies={count} objects={len(seen)} bad={bad}")
    return 1 if bad else 0


def restore(vault, ident, to):
    project, m = find(vault, ident)
    to = os.path.abspath(to)
    if os.path.lexists(lp(to)):
        raise Stop(2, f"REFUSED the folder exists, give a new one: {to}")
    if inside(to, m["root"]) or inside(to, vault):
        raise Stop(2, f"REFUSED restore never writes into the project or the vault: {to}")
    os.makedirs(lp(to))
    for rel in m["dirs"]:
        os.makedirs(os.path.join(lp(to), *rel.split("/")), exist_ok=True)
    bad = 0
    for e in m["files"]:
        dst = os.path.join(lp(to), *e["path"].split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            ok = copy_new(os.path.join(project, "objects", e["obj"]), dst) == e["sha256"]
            os.utime(dst, ns=(e["mtime_ns"], e["mtime_ns"]))
        except OSError:
            ok = False
        if not ok:
            bad += 1
            print(f"BAD {e['path']}")
    print(f"RESTORE {'FAIL' if bad else 'OK'} files={len(m['files']) - bad} bad={bad} to={to}")
    return 1 if bad else 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="aw_vault.py", description="Copies that a child cannot delete.")
    ap.add_argument("--vault", required=True)
    ap.add_argument("--min-free-gb", type=float, default=5.0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    copy = sub.add_parser("snap")
    copy.add_argument("root")
    copy.add_argument("--skip-same", action="store_true")
    sub.add_parser("verify").add_argument("ident", nargs="?")
    sub.add_parser("list")
    back = sub.add_parser("restore")
    back.add_argument("ident")
    back.add_argument("--to", required=True)
    a = ap.parse_args(argv)
    vault = os.path.abspath(a.vault)
    try:
        if a.cmd == "snap":
            return snap(vault, a.root, int(a.min_free_gb * 2 ** 30), a.skip_same)
        if a.cmd == "verify":
            return verify(vault, a.ident)
        if a.cmd == "list":
            return show(vault)
        return restore(vault, a.ident, a.to)
    except Stop as e:
        print(e)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
