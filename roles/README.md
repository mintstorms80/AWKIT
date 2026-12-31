# roles/ - generic role texts (one file per role)
The human is the AUTHOR. A model tier is strong, mid or cheap; the concrete id is a setting of your project (`tools/kit.env`) or of your host's profile, never part of a role text.

| File | Role | What it does | Model tier | Who starts it |
|---|---|---|---|---|
| `strategist.md` | strategist | plans, audits, accepts the finished queues; never implements | strong | the AUTHOR |
| `card-engineer.md` | card engineer | turns plan steps into exact cards and queues, dry-runs them | mid | the AUTHOR or the conductor |
| `worker.md` | worker | executes one card or queue byte for byte | cheap | the AUTHOR or the conductor |
| `helper.md` | helper | runs exact commands, reads and searches, reports raw lines | cheap | the conductor or the card engineer |
| `conductor.md` | conductor | an addition to the strategist text: one session starts the other roles and runs the loop | strong | the AUTHOR |

Install them with `install_roles.py` (kit root, see the main `README.md`); it installs `conductor.md` after the strategist text, as one file.

`card-engineer.md` and `worker.md` are thin on purpose: the project's `.hermes/prompts/ARCHITECT.md` and `.hermes/prompts/WORKER.md` bind. `profiles/hermes-architect.SOUL.md` and `profiles/hermes-worker.SOUL.md` are byte copies of them: edit the file in `roles/`, copy it over, and `selftest.py` (r3) checks the two stay equal.

## DeepSeek Harness (`install_roles.py --target dsh`)
It writes a plugin bundle (default folder `~/.aw-kit/dsh-roles`) with the agent presets `awkit-strategist`, `awkit-card-engineer`, `awkit-worker`, `awkit-helper` and `awkit-conductor`; `host-dsh.md` is added to each of them. Without `--apply` it only prints the plan. Then add the folder in DSH: Plugins > Add plugin (add it again after an update) and start a new session with the preset you want. The DSH folder and its settings are never written.

A child role runs on the model of the session that starts it, unless `tools/kit.env` names one: `DSH_MODEL_CARDS`, `DSH_MODEL_WORKER`, `DSH_MODEL_HELPER`, each `<provider>/<model>` as DSH lists them. `EFFORT_DEFAULT` (card engineer) and `EFFORT_WORKER` go with such a model; the level must be one that the model accepts. Run the installer from the project folder, so that it reads that project's `kit.env`.

The bundle also holds `aw-card-guard.mjs`, a plugin that only the `awkit-card-engineer` preset mounts, by its absolute path in the bundle folder (move the folder: run the installer again). In that preset a `pwsh` or `bash` command with `aw.py dry-run`, `card-lint` or `queue-check`, `bash tools/gate.sh` or the package manager's `gate` is refused: that work belongs to `helper`. The escape, for confidential output the helper may not read or a row it already failed on, is a line `# aw-own: <reason>` in the command; without a reason it is refused. `node aw-card-guard.mjs --self-test` checks the file. It is a reminder against drift, not a sandbox.

The bundle also holds `stuck.py` (read-only): which child is working, since when it is silent, which command it waits on. Only the `awkit-conductor` preset names it, by its absolute path; `--role conductor` installs it.

Every preset also mounts two more plugins from the bundle folder, the delete guard first. `aw-delete-guard.mjs` refuses a `pwsh` or `bash` delete that can reach a project. `aw-vault-hook.mjs` runs `aw_vault.py --vault ~/AW_VAULT snap <project> --skip-same` before the first command of a session and before a command when the last good copy is older than 15 minutes; children that start together share one copy. When the copy fails, runs longer than 120 s or says `SHRUNK`, a worker is refused and every other role runs on, with one line in `~/.dsh/aw-kit/vault_log.txt`. A failed copy is not tried again for that project for 5 minutes: till then a worker is refused with the kept reason and no new line is written. After `SHRUNK` every command of the same worker session is refused until the session ends. A session folder without `.git` and `.hermes`, the home folder, Desktop and a drive root get no copy. The hook starts `python` on Windows and `python3` elsewhere. `node aw-delete-guard.mjs --self-test` checks the guard. Both are a net, not a sandbox.

Written for the preset format of DSH 0.3.0-rc.5.
