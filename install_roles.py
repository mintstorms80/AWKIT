#!/usr/bin/env python3
"""Install the role texts of roles/ for Hermes, Claude Code or DeepSeek Harness (DSH). Standard library only.

  python3 install_roles.py --target hermes|claude|dsh|print [--home DIR] [--role NAME] [--apply] [--check]
  python3 install_roles.py --doctor        (one line for `aw.py doctor`: OK or WARN)

Without --apply it prints the plan and writes nothing. States per role: MISSING, SAME, OUTDATED (the file is what this
script wrote, the kit text is newer), CHANGED (the file is yours). --apply writes MISSING and OUTDATED, keeps a backup of
what it replaces and never touches CHANGED. --check: exit 0 when every selected role is SAME, else 1.
Profile names: PROFILE_* keys of tools/kit.env (the current folder's, else the kit's own), else the defaults below.
--target dsh writes a plugin bundle folder (default ~/.aw-kit/dsh-roles) with one agent preset per role; you add that
folder in DSH (Plugins > Add plugin). The DSH folder and its settings are never written. Child models come from
DSH_MODEL_CARDS, DSH_MODEL_WORKER, DSH_MODEL_HELPER=<provider>/<model> in tools/kit.env; without one the child uses
the model of the session that starts it. EFFORT_DEFAULT (card engineer) and EFFORT_WORKER go with such a model.
Every preset mounts roles/aw-delete-guard.mjs and then roles/aw-vault-hook.mjs, which runs roles/aw_vault.py. The bundle
also holds roles/aw-card-guard.mjs, mounted in the card engineer's preset only, and roles/stuck.py, which the conductor's
preset names (roles/README.md).
"""
from __future__ import annotations
import argparse
import ast
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent
ROLES = {   # role: (kit.env key of its Hermes profile, default profile = what the launchers start, description for Claude Code)
    "strategist": ("PROFILE_PLAN", "aw-strategist", "Plans, audits and accepts finished queues; never implements. Use for planning and acceptance."),
    "card-engineer": ("PROFILE_CARDS", "architect", "Turns plan steps into exact task cards and queues and dry-runs them."),
    "worker": ("PROFILE_WORKER", "worker", "Executes one task card or queue byte for byte."),
    "helper": ("PROFILE_HELPER", "aw-helper", "Runs exact commands, reads and searches, reports raw lines."),
    "conductor": ("PROFILE_CONDUCTOR", "aw-conductor", "Strategist that starts the other roles in one session and runs the loop."),
}
MANIFEST = ".aw-roles.json"
GUARD = "aw-card-guard.mjs"                         # DSH plugin of the card engineer
STUCK = "stuck.py"                                  # which DSH child is silent: the conductor runs it
DELETE_GUARD = "aw-delete-guard.mjs"                # DSH plugin of every role: refuses a delete that can reach a project
VAULT_HOOK = "aw-vault-hook.mjs"                    # DSH plugin of every role: a copy of the project before a command
VAULT_TOOL = "aw_vault.py"                          # the copy tool the hook runs, from the same folder
EXTRA = {   # more files of the DSH bundle folder: key: (file, role it comes with, "*" = every role, label)
    "delete-hook": (DELETE_GUARD, "*", "DELETE-HOOK"), "vault-hook": (VAULT_HOOK, "*", "VAULT-HOOK"),
    "vault-tool": (VAULT_TOOL, "*", "VAULT-TOOL"),
    "card-guard": (GUARD, "card-engineer", "GUARD"), "stuck-tool": (STUCK, "conductor", "STUCK")}

# ---- DeepSeek Harness: agent preset rows, written as JSON (which the YAML loader of DSH reads); JS marks a `!!js` value
AGENT = "@deepseek-ai/dsh-"
PREFIX = "awkit-"                                   # preset ids; duplicate ids fail to load, so they are the kit's own
BUNDLE = "package.json"
JS = "@@js:"
DSH_ROLES = {   # role: (roster order, asks the AUTHOR, keeps a task list, delegation tools (tool name, role, max depth))
    "strategist": (90, True, True, (("subagent", None, 1),)),
    "card-engineer": (91, False, True, (("helper", "helper", 2),)),
    "worker": (92, False, True, ()),
    "helper": (93, False, False, ()),
    "conductor": (94, True, True, (("subagent", None, 1), ("card_engineer", "card-engineer", 1), ("worker", "worker", 1), ("helper", "helper", 1))),
}
DSH_MODELS = {"card-engineer": ("DSH_MODEL_CARDS", "EFFORT_DEFAULT"), "worker": ("DSH_MODEL_WORKER", "EFFORT_WORKER"),
              "helper": ("DSH_MODEL_HELPER", None)}


def row(rid: str, package: str, config: dict | None = None, **more) -> dict:
    out: dict = {"id": rid, "name": AGENT + package}
    if config is not None:
        out["config"] = config
    out.update(more)
    return out


def child_route(role: str, env: dict[str, str]) -> dict[str, str]:
    """agentOptions for one child role, {} when kit.env names no DSH model for it."""
    key, effort_key = DSH_MODELS[role]
    value = env.get(key, "")
    if not value:
        return {}
    provider, _, model = value.partition("/")
    if not provider or not model:
        die(f"tools/kit.env {key}={value!r} is not <provider>/<model>")
    out = {"provider": provider, "model": model}
    effort = env.get(effort_key or "", "")
    if effort and effort != "auto":
        out["reasoningEffort"] = effort
    return out


def preset_patch(role: str, text: bytes, env: dict[str, str], home: Path) -> bytes:
    order, asks, todo, tools = DSH_ROLES[role]
    host = KIT / "roles/host-dsh.md"
    if not host.is_file():
        die(f"{host} is missing -> the kit copy is incomplete")
    prefix = (text + b"\n" + lf(host.read_bytes())).decode("utf-8")
    if role == "conductor":     # only here: no other host and no other role has the file
        prefix += (f'\n- A child that seems stuck: run `python3 -I -B "{Path(os.path.abspath(home / STUCK)).as_posix()}"` first; '
                   "look into logs or processes only for the child it flags.\n")
    if "{{" in prefix:      # DSH reads {{name}} in a persona as a variable and the preset then fails
        die(f"the {role} text holds '{{{{' -> remove it")
    plugins = [
        row("persona", "persona", {"prefix": prefix}),
        row("agent-instructions", "agent-instructions", {"maxBytes": 65536}),
        row("time-context", "time-context"),
        row("tool-bash", "tool-bash", disabled=JS + "process.platform === 'win32'"),
        row("tool-pwsh", "tool-pwsh", disabled=JS + "process.platform !== 'win32'"),
        row("tool-fs", "tool-fs"),
        row("tool-fs-search", "tool-fs-search", {"sampleOverCapGlobResults": False}),
        row("tool-jobs", "tool-jobs"),
        {"id": "compaction", "name": "cordis:group", "group": True, "isolate": {"compaction": True, "toolResultPruner": True},
         "config": [row("compaction-basic", "compaction-basic"), row("command-compact", "command-compact"),
                    row("tool-result-pruner", "compaction-tool-result-pruner", {"thresholdChars": 8192, "headChars": 4096, "tailChars": 1024})]},
    ]
    if tools:
        plugins.append(row("tool-subagent-control", "tool-subagent-control", {"interrupt": False}))
    for tool, child, depth in tools:
        config: dict = {"provider": "spawn", "toolName": tool, "maxDepth": depth}
        if child:
            config["agentPreset"] = PREFIX + child
            route = child_route(child, env)
            if route:
                config["agentOptions"] = route
        plugins.append(row("tool-" + tool.replace("_", "-"), "tool-subagent", config))
    if asks:
        plugins.append(row("tool-ask-user", "tool-ask-user"))
    if todo:
        plugins.append(row("tool-todo", "tool-todo", {"allowParallelInProgress": True}))
    def installed(name: str) -> str:
        return Path(os.path.abspath(home / name)).as_posix()

    plugins.append({"id": "aw-delete-guard", "name": installed(DELETE_GUARD)})   # the guard stands first
    plugins.append({"id": "aw-vault-hook", "name": installed(VAULT_HOOK), "config": {"role": role}})
    if role == "card-engineer":   # no other role: the helper must run what the guard refuses
        plugins.append({"id": "aw-card-guard", "name": installed(GUARD)})
    preset = {"id": PREFIX + role, "name": "AW " + role.replace("-", " "), "description": ROLES[role][2], "order": order, "plugins": plugins}
    patch = [{"insert": [row("preset-" + PREFIX + role, "agent-preset", preset)]}]
    body = json.dumps(patch, ensure_ascii=False, indent=1)
    body = re.sub(r'"' + JS + r'([^"\\]*)"', r'!!js "\1"', body)
    return (body + "\n").encode("utf-8")


def bundle_json(home: Path) -> bytes:
    """The manifest lists only the preset files that exist: a listed missing file would break the whole bundle."""
    patches = [f"./presets/{r}.patch.yml" for r in ROLES if (home / f"presets/{r}.patch.yml").is_file()]
    data = {"name": "@local/aw-kit-roles", "version": "1.0.0", "private": True, "type": "module", "dsh": {"bundle": {"patch": patches}}}
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def die(msg: str) -> None:
    print("INSTALL_ROLES ERROR: " + msg)
    raise SystemExit(2)


def lf(b: bytes) -> bytes:
    return b.replace(b"\r\n", b"\n")


def sha(b: bytes) -> str:
    return hashlib.sha256(lf(b)).hexdigest()


def kit_env() -> dict[str, str]:
    p = Path("tools/kit.env")
    if not p.is_file():
        p = KIT / "payload/tools/kit.env"
    out: dict[str, str] = {}
    if p.is_file():
        for ln in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def default_home(target: str) -> Path:
    if target == "claude":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if target == "dsh":
        return Path.home() / ".aw-kit" / "dsh-roles"      # outside the DSH folder: DSH installs the bundle itself
    h = os.environ.get("HERMES_HOME")
    if h:   # inside a running profile HERMES_HOME is <root>/profiles/<name>
        return Path(h).parent.parent if Path(h).parent.name == "profiles" else Path(h)
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hermes"
    return Path.home() / ".hermes"


def role_text(role: str) -> bytes:
    def read(name: str) -> bytes:
        p = KIT / f"roles/{name}.md"
        if not p.is_file():
            die(f"{p} is missing -> the kit copy is incomplete")
        return lf(p.read_bytes())
    # conductor.md is an addition to the strategist text, so it is installed after it
    return read("strategist") + b"\n" + read("conductor") if role == "conductor" else read(role)


def targets(target: str, home: Path) -> dict[str, tuple[Path, bytes]]:
    """role -> (file, wanted bytes), for dsh also each EXTRA file before the preset of its role.
    Two roles on one file are refused: the second would overwrite the first."""
    env = kit_env() if target in ("hermes", "dsh") else {}
    out: dict[str, tuple[Path, bytes]] = {}
    for role, (key, default, description) in ROLES.items():
        if target == "claude":
            head = f"---\nname: aw-{role}\ndescription: {json.dumps(description)}\n---\n\n"
            out[role] = (home / f"agents/aw-{role}.md", head.encode("utf-8") + role_text(role))
            continue
        if target == "dsh":
            for extra, (name, owner, _) in EXTRA.items():
                if owner in (role, "*") and extra not in out:
                    source = KIT / "roles" / name
                    if not source.is_file():
                        die(f"{source} is missing -> the kit copy is incomplete")
                    out[extra] = (home / name, lf(source.read_bytes()))
            out[role] = (home / f"presets/{role}.patch.yml", preset_patch(role, role_text(role), env, home))
            continue
        name = env.get(key) or default
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) or name.lower() == "default":
            die(f"tools/kit.env {key}={name!r} is not a profile name")
        out[role] = (home / "profiles" / name / "SOUL.md", role_text(role))
    seen: dict[str, str] = {}
    for role, (path, _) in out.items():
        other = seen.setdefault(str(path).lower(), role)
        if other != role:
            die(f"roles {other} and {role} would share {path} -> give them different PROFILE_* names in tools/kit.env")
    return out


def manifest_path(target: str, home: Path) -> Path:
    return home / {"claude": "agents", "dsh": "presets", "hermes": "profiles"}[target] / MANIFEST


def load_manifest(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
    except (OSError, ValueError, AssertionError):
        die(f"{path} is unreadable -> move it aside; every installed file then counts as yours")
    return data


def stock_soul(home: Path) -> str | None:
    """The text Hermes itself seeds into a new profile, read from its source without running it."""
    p = home / "hermes-agent/hermes_cli/default_soul.py"
    try:
        for node in ast.parse(p.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "DEFAULT_SOUL_MD" for t in node.targets):
                return str(ast.literal_eval(node.value)).strip()
    except (OSError, SyntaxError, ValueError):
        pass
    return None


def state_of(target: str, home: Path, path: Path, want: bytes, manifest: dict[str, str]) -> tuple[str, str]:
    if not path.exists() and not path.is_symlink():
        if target == "hermes" and not path.parent.is_dir():
            return "MISSING", f"no profile folder -> run `hermes profile create {path.parent.name}` first"
        return "MISSING", ""
    if path.is_symlink() or not path.is_file():
        return "CHANGED", "not a plain file"
    have = path.read_bytes()
    if sha(have) == sha(want):
        return "SAME", ""
    if manifest.get(path.relative_to(home).as_posix()) == sha(have):
        return "OUTDATED", ""
    if target == "hermes" and lf(have).decode("utf-8-sig", "replace").strip() == stock_soul(home):
        return "MISSING", "the untouched stock soul of Hermes is there"
    return "CHANGED", "your text: never touched"


def states(target: str, home: Path) -> dict[str, tuple[str, str, Path, bytes]]:
    manifest = load_manifest(manifest_path(target, home))
    return {role: (*state_of(target, home, path, want, manifest), path, want) for role, (path, want) in targets(target, home).items()}


def write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".aw-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def backup(path: Path) -> Path:
    stem = f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    out, n = path.with_name(stem), 1
    while out.exists():
        n += 1
        out = path.with_name(f"{stem}-{n}")
    out.write_bytes(path.read_bytes())
    return out


def run(target: str, home: Path, only: str | None, apply: bool) -> bool:
    """Print one ROLE line per selected role (and write when apply); True when every selected role is SAME at the end."""
    found = states(target, home)
    mpath = manifest_path(target, home)
    manifest = load_manifest(mpath)
    done = True
    for role, (state, note, path, want) in found.items():
        extra = EXTRA.get(role)      # a file that goes and is judged with its role
        if only and (extra[1] if extra else role) not in (only, "*"):
            continue
        no_profile = target == "hermes" and not path.parent.is_dir()
        if apply and state in ("MISSING", "OUTDATED") and not no_profile:
            if path.is_file():
                note = f"was {state}, backup {backup(path).name}"
            else:
                note = f"was {state}"
            write_file(path, want)
            manifest[path.relative_to(home).as_posix()] = sha(want)
            write_file(mpath, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            state = "SAME"
        done = done and state == "SAME"
        print((extra[2] if extra else f"ROLE {role}") + f" {state} {path}" + (f"  ({note})" if note else ""))
    if target == "dsh":
        done = bundle(home, [r for r in ROLES if not only or r == only], apply) and done
    return done


def bundle(home: Path, roles: list[str], apply: bool) -> bool:
    """package.json of the bundle, under the same rules as a role file; True when it lists every selected role."""
    path, mpath = home / BUNDLE, manifest_path("dsh", home)
    manifest = load_manifest(mpath)
    want = bundle_json(home)
    state, note = state_of("dsh", home, path, want, manifest)
    if apply and state in ("MISSING", "OUTDATED"):
        note = f"was {state}" + (f", backup {backup(path).name}" if path.is_file() else "")
        write_file(path, want)
        manifest[BUNDLE] = sha(want)
        write_file(mpath, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        state = "SAME"
    print(f"BUNDLE {state} {path}" + (f"  ({note})" if note else ""))
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    return all(f"./presets/{r}.patch.yml" in text for r in roles)


def doctor_line(home: str | None) -> str:
    """OK when one present host has all five roles; a user's own text counts as installed."""
    command = f'python3 "{(KIT / "install_roles.py").as_posix()}" --target'
    best = None
    for target in ("hermes", "claude", "dsh"):
        root = Path(home) if home else default_home(target)
        # the DSH bundle folder is the kit's own: DSH itself being there is what makes it a host
        host = root if home or target != "dsh" or root.is_dir() else Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")
        if not host.is_dir():
            continue
        found = states(target, root)
        missing = [r for r, v in found.items() if v[0] == "MISSING"]
        outdated = [r for r, v in found.items() if v[0] == "OUTDATED"]
        own = [r for r, v in found.items() if v[0] == "CHANGED"]
        score = (len(missing), len(outdated))   # AUD-225: a host with every role, even old ones, is the one in use
        if best is None or score < best[0]:
            best = (score, target, missing, outdated, own)
    if best is None:
        return f"WARN no Hermes, Claude Code or DSH folder found -> the texts: {command} print"
    score, target, missing, outdated, own = best
    mine = f" (your own text kept: {', '.join(own)})" if own else ""
    if not any(score):
        loaded = "; preset files only, whether DSH loaded them is not checked" if target == "dsh" else ""
        return f"OK {target}: all five roles installed{mine}{loaded}"
    parts = [f"{label} {', '.join(rs)}" for label, rs in (("missing", missing), ("outdated", outdated)) if rs]
    return f"WARN {target}: {'; '.join(parts)}{mine} -> {command} {target} --apply"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", choices=("hermes", "claude", "dsh", "print"))
    ap.add_argument("--home", help="Hermes or Claude Code folder, or the DSH bundle folder (default: HERMES_HOME / CLAUDE_CONFIG_DIR, else the usual place)")
    ap.add_argument("--role", choices=tuple(ROLES))
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--doctor", action="store_true")
    a = ap.parse_args(argv)
    if a.doctor:
        print(doctor_line(a.home))
        return 0
    if not a.target:
        ap.error("--target is required")
    if a.target == "print":
        if a.apply or a.check:
            ap.error("--target print only shows the texts")
        for role in ([a.role] if a.role else list(ROLES)):
            print(f"===== {role} =====")
            print(role_text(role).decode("utf-8"))
        return 0
    home = Path(a.home) if a.home else default_home(a.target)
    print(f"INSTALL_ROLES target={a.target} home={home} " + ("apply" if a.apply else "check" if a.check else "plan: nothing is written"))
    done = run(a.target, home, a.role, a.apply)
    if a.target == "hermes" and a.role in (None, "strategist") and kit_env().get("PROFILE_PLAN", "") == "":
        print("NOTE start_plan.cmd uses the card engineer profile while PROFILE_PLAN is empty -> set PROFILE_PLAN=aw-strategist in tools/kit.env")
    if a.target == "dsh":
        env = kit_env()
        for child, (key, _) in DSH_MODELS.items():
            if not env.get(key):
                print(f"NOTE {key} is empty in tools/kit.env -> {child} runs on the model of the session that starts it")
        print(f"NOTE add the folder in DSH: Plugins > Add plugin -> {home}  (after an update, add it again; then start a new session)")
    if a.apply or a.check:
        return 0 if done else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
