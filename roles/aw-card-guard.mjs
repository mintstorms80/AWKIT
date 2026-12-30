// Mounted only in the card engineer's DSH preset: dry-runs, card checks and the full gate go to `helper`, not to its own shell.
// The same rule as prose alone was not followed. Installed by install_roles.py; `node aw-card-guard.mjs --self-test` checks it.
import { realpathSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export const name = 'aw-card-guard';
export const inject = ['tools'];

export const HEAVY = /aw\.py['"]?\s+(dry-run|card-lint|queue-check)\b|\bbash\s+tools\/gate\.sh\b|\b(pnpm|npm|yarn)\s+(run\s+)?gate\b/;
// the escape, for what the helper may not see or cannot do; the reason is mandatory and stands on the same line
export const OWN = /#[ \t]*aw-own:[ \t]*\S/;

// the preset gives `pwsh` on Windows and `bash` elsewhere
export const blocked = (tool, command) => (tool === 'pwsh' || tool === 'bash') && HEAVY.test(command || '') && !OWN.test(command);

export const REASON = 'aw-card-guard: dry-run, card-lint, queue-check and the full gate are `helper` work, not yours. '
  + 'Call the `helper` tool now with these exact commands (absolute scratch path, a timeout per command), then `wait_agent` '
  + 'alone in your next message. Only for confidential output the helper may not read, or when the helper already failed on '
  + 'this row: repeat the command with a last line `# aw-own: <reason>`.';

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec, next) => blocked(exec.name, exec.arguments?.command)
    ? { kind: 'deny', reason: REASON, info: { name: 'AwCardGuard', code: 'AW_CARD_GUARD' } }
    : next());
}

function selfTest() {
  const refused = ['python3 -I -B tools/aw.py dry-run T-1', 'python3 tools/aw.py card-lint T-1 --strict', "python3 'tools/aw.py' queue-check q.md",
    'timeout 590 bash tools/gate.sh active', 'pnpm gate', 'npm run gate', 'yarn gate', 'pnpm gate\n# aw-own:', 'pnpm gate\n# aw-own:\necho x'];
  const passed = ['python3 tools/aw.py next-id T', 'git status', 'grep -n gate tools/gate.sh', 'pnpm gate\n# aw-own: confidential output'];
  const bad = [];
  for (const tool of ['pwsh', 'bash']) {
    bad.push(...refused.filter((c) => !blocked(tool, c)).map((c) => `${tool} let pass: ${c}`));
    bad.push(...passed.filter((c) => blocked(tool, c)).map((c) => `${tool} refused: ${c}`));
  }
  if (blocked('read', refused[0])) bad.push('another tool refused');
  let hook;
  apply({ on: (event, fn) => { if (event === 'tools/pre-execute') hook = fn; } });
  const next = () => 'next';
  if (hook?.({ name: 'pwsh', arguments: { command: refused[0] } }, next)?.kind !== 'deny') bad.push('the hook does not deny');
  if (hook?.({ name: 'pwsh', arguments: { command: passed[0] } }, next) !== 'next') bad.push('the hook does not call next');
  for (const line of bad) console.log(JSON.stringify(line));
  console.log(bad.length ? `CARD-GUARD SELFTEST FAIL failures=${bad.length}`
    : `CARD-GUARD SELFTEST PASS refused=${refused.length} passed=${passed.length}`);
  return bad.length ? 1 : 0;
}

// only when this file itself is run: an import by DSH does nothing
if (process.argv.includes('--self-test') && process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  process.exitCode = selfTest();
}
