// Copies the session's project into <home>/AW_VAULT before a shell command, so that a delete loses little.
// Mounted in every DSH role preset by install_roles.py, with aw_vault.py beside it.
// A worker is refused when there is no safe copy; every other role runs on and one line goes to the log.
// KNOWN LIMITS: only `pwsh` and `bash` calls are seen; SHRUNK stops the worker session whose command saw it until
// that session ends (a new session is compared with the smaller copy); after a failed copy no new one is tried for
// 5 minutes; DSH keeps both in memory only; what was written since the last copy (up to 15 minutes) is not in the vault.
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { appendFileSync, existsSync, mkdirSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, parse, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'aw-vault-hook';
export const inject = ['tools'];

export const STALE_MS = 15 * 60 * 1000;
export const LIMIT_MS = 120 * 1000;
export const RETRY_MS = 5 * 60 * 1000;
const TOOL = join(dirname(fileURLToPath(import.meta.url)), 'aw_vault.py');

const running = new Map();   // project -> the copy that runs now; children that start together share it
const covered = new Set();   // session + project that had their first command
const failed = new Map();    // project -> the last failed answer and its time
const stopped = new Map();   // worker session + project -> the SHRUNK line that stopped it

const folded = (p) => (process.platform === 'win32' ? resolve(p).toLowerCase() : resolve(p));

export function isProject(folder, home = homedir()) {
  const f = folded(folder);
  if (f === folded(parse(resolve(folder)).root) || f === folded(home) || f === folded(join(home, 'Desktop'))) return false;
  return existsSync(join(folder, '.git')) || existsSync(join(folder, '.hermes'));
}

// what one run of the tool means
export function verdict(code, text) {
  const lines = String(text).split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  const line = lines.at(-1) || 'no output';
  const unstableOnly = code === 1 && line.startsWith('SNAP PARTIAL ') && !lines.some((l) => l.startsWith('FAILED '));
  return { ok: code === 0 || unstableOnly, shrunk: lines.find((l) => l.startsWith('SHRUNK ')) || null, line };
}

function log(home, project, code, line) {
  try {
    mkdirSync(join(home, '.dsh', 'aw-kit'), { recursive: true });
    appendFileSync(join(home, '.dsh', 'aw-kit', 'vault_log.txt'),
      `${new Date().toISOString()}\t${project}\texit=${code}\t${line}\n`, 'utf8');
  } catch { /* a log that cannot be written stops nobody */ }
}

// a stamp of its own, outside the vault: with --skip-same the age of the newest copy says nothing
const stampOf = (home, project) => join(home, '.dsh', 'aw-kit', 'vault_stamp',
  createHash('sha256').update(folded(project)).digest('hex').slice(0, 16));

function age(path) {
  try { return Date.now() - statSync(path).mtimeMs; } catch { return Infinity; }
}

// an argument list, never a shell string
function runTool(python, home, project, limitMs) {
  return new Promise((done) => {
    let out = '';
    let err = '';
    let child;
    try {
      child = spawn(python, ['-I', '-B', TOOL, '--vault', join(home, 'AW_VAULT'), 'snap', project, '--skip-same'],
        { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
    } catch (error) {
      done({ code: 'spawn', text: `${python}: ${error.message}` });
      return;
    }
    const timer = setTimeout(() => {
      child.kill();
      child.stdout.destroy();
      child.stderr.destroy();
      done({ code: 'timeout', text: `the copy ran longer than ${limitMs / 1000} s` });
    }, limitMs);
    child.stdout.setEncoding('utf8').on('data', (d) => { out += d; });
    child.stderr.setEncoding('utf8').on('data', (d) => { err += d; });
    child.on('error', (error) => { clearTimeout(timer); done({ code: 'spawn', text: `${python}: ${error.message}` }); });
    child.on('close', (code) => { clearTimeout(timer); done({ code, text: `${out}\n${err}` }); });
  });
}

function copyOf(project, home, python, limitMs, retryMs) {
  const key = folded(project);
  const last = failed.get(key);
  if (last && Date.now() - last.at < retryMs) return last.result;   // no new run and no new log line
  if (!running.has(key)) {
    running.set(key, runTool(python, home, project, limitMs).then(({ code, text }) => {
      const result = verdict(code, text);
      if (result.shrunk) log(home, project, code, result.shrunk);
      if (!result.ok) log(home, project, code, result.line);
      else {
        const stamp = stampOf(home, project);
        mkdirSync(dirname(stamp), { recursive: true });
        writeFileSync(stamp, `${project}\n`, 'utf8');
      }
      if (result.ok) failed.delete(key); else failed.set(key, { at: Date.now(), result });
      return result;
    }).finally(() => running.delete(key)));
  }
  return running.get(key);
}

export function apply(ctx, config = {}) {
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (exec.name !== 'pwsh' && exec.name !== 'bash') return next();
    const home = homedir();
    let worker = /worker/.test(String(config.role || ''));
    let project;
    let refusal = null;
    try {
      const header = exec.agent?.session?.header;
      if (!config.role) worker = /worker/.test(String(header?.agentPreset || ''));
      project = header?.cwd;
      if (!project) throw new Error('the session has no folder');
      const id = `${header.id || ''}\n${folded(project)}`;
      if (!isProject(project, home)) {
        if (!covered.has(id)) log(home, project, '-', 'no copy: not a project folder');
        covered.add(id);
      } else if (stopped.has(id)) {
        refusal = stopped.get(id);
      } else if (!covered.has(id) || age(stampOf(home, project)) > STALE_MS) {
        const python = config.python || (process.platform === 'win32' ? 'python' : 'python3');
        const result = await copyOf(project, home, python, config.limitMs || LIMIT_MS, config.retryMs || RETRY_MS);
        if (result.ok) covered.add(id);
        if (!result.ok || result.shrunk) refusal = result.shrunk || result.line;
        if (result.shrunk && worker) stopped.set(id, result.shrunk);
      }
    } catch (error) {
      refusal = `the hook failed: ${error?.message}`;
      log(home, project || '?', 'error', refusal);
    }
    if (refusal === null || !worker) return next();
    return {
      kind: 'deny',
      reason: `aw-vault-hook: there is no safe copy of this project, so the command is refused: ${refusal}. `
        + 'Do not try another way: report this line and STOP.',
      info: { name: 'AwVaultHook', code: 'AW_VAULT_HOOK' },
    };
  });
}
