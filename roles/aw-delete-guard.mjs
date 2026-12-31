// Refuses a delete that can reach a real project. Born from 2026-12-28: a helper told "read-only" ran `rm -f` in a
// script that also held the real path, and 2735 files went. `node aw-delete-guard.mjs --self-test` checks it.
// A command is denied when it holds a delete verb AND (a) it names a protected root in any spelling, or (b) a delete
// target can reach a root from the folder the command runs in, or (c) it uses `bash -c`, `sh -c` or `eval` with
// positional arguments. Protected roots: the session's folder, every folder directly under Desktop, and AW_VAULT.
// There is NO escape comment: only the Author deletes in a real project.
// A `cd` can fail when its target is not in the text or is no folder on disk right now (`mkdir` in the same text does
// not count). Then, after `;` or a new line, a relative target is judged in the new folder AND in the one before it,
// unless `&&`, `|| exit`, `|| return`, `set -e`, `-ErrorAction Stop` or `$ErrorActionPreference = 'Stop'` hold it.
// KNOWN LIMITS (not seen; copies outside the project, aw_vault.py, are for that):
//  - a delete inside a script file that is started by name (also `uv run x.py`, `npm run clean`, `make clean`);
//  - `git checkout <one word>`: the word may be a branch or a file, so it is allowed;
//  - `cd` to a folder the text does not give is not followed; `popd` is not followed;
//  - a verb or a method built in other ways (`$($a)`, `& ($x)`, `.ForEach('Delete')`, `-ArgumentList @(...)`);
//  - other tools that delete (`make`, `truncate`, `mv` over a file, a redirect over a file).
import { readdirSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { pathToFileURL } from 'node:url';

export const name = 'aw-delete-guard';
export const inject = ['tools'];

const VERBS = new Set(['rm', 'rmdir', 'unlink', 'shred', 'del', 'erase', 'rd', 'ri', 'remove-item', 'rimraf']);
const SHELLS = new Set(['bash', 'sh', 'zsh', 'dash', 'pwsh', 'powershell', 'cmd']);
const CODERS = /^(python[\d.]*|py|node|nodejs)$/;
const MOVES = new Set(['cd', 'chdir', 'pushd', 'set-location', 'sl', 'push-location']);
const BREAKS = new Set([';', '\n', '&']); // after one of these the next command also runs when a `cd` failed
const OPENERS = new Set(['for', 'while', 'until', 'if', 'case', 'select']);
const CLOSERS = new Set(['done', 'fi', 'esac']);
const OBJECT = /\$(?:\w+|\{[^}\n]*\})(?:\.\w+)*\s*\.\s*Delete\s*\(/gi; // pwsh: $_.Delete(), $item.Delete()
const SKIP = new Set(['then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', 'time', 'nohup', 'command', 'exec', 'sudo', 'env', 'builtin', '.']);
const CALLS = /shutil\s*\.\s*rmtree|\brmtree\s*\(|\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs)\b|\.\s*unlink\s*\(|\.\s*rmdir\s*\(|\bfs(?:\s*\.\s*promises)?\s*\.\s*(?:rm|rmdir|unlink)(?:Sync)?\b|\b(?:rmSync|unlinkSync|rmdirSync)\b|\[(?:System\.)?IO\.(?:File|Directory)\]\s*::\s*Delete|\)\s*\.\s*Delete\s*\(/gi;
// used only when the judge itself fails: a command with a delete verb is then refused
export const CRUDE = /\b(rimraf|rm|rmdir|unlink|shred|del|erase|rd|ri|remove-item|rmtree|rmsync|unlinksync|rmdirsync)\b|-delete\b|\/mir\b|\/purge\b|--delete|git\b[^\n]*\b(clean|reset|checkout|restore|stash)\b|::delete|\.delete\(|os\.remove/i;

export const REASON = 'aw-delete-guard: this delete can reach a real project. Copy into a NEW empty folder (never clean or '
  + 'refresh an old one); move what must go to `_to_delete/`; or split the work into two calls, the one that deletes '
  + 'holding no real project path and using absolute paths outside every project. Only the Author deletes in a real project.';

// ---- paths ----------------------------------------------------------------
export function norm(p) {
  let s = String(p).replace(/\\/g, '/').replace(/^\/\/\?\//, '');
  s = s.replace(/^\/(?:mnt\/|cygdrive\/)?([a-z])(?=\/|$)/i, '$1:').toLowerCase();
  const out = [];
  for (const part of s.split('/')) {
    if (part === '.' || (part === '' && out.length)) continue;
    if (part === '..' && out.length > 1) out.pop();
    else out.push(part);
  }
  return out.join('/');
}
const isAbs = (p) => /^([a-z]:(\/|$)|\/)/i.test(p);
const under = (p, root) => p === root || p.startsWith(root + '/');
const reaches = (p, roots) => roots.some((r) => under(p, r) || under(r, p));
// read-only; any error means "not a folder", so a `cd` to it can fail
const isDir = (p) => { try { return statSync(p.endsWith(':') ? `${p}/` : p).isDirectory(); } catch { return false; } };

function builtins(home) {
  const temp = `${home}/appdata/local/temp`;
  return new Map([['home', home], ['userprofile', home], ['appdata', `${home}/appdata/roaming`], ['localappdata', `${home}/appdata/local`],
    ['temp', temp], ['tmp', temp], ['tmpdir', temp]]);
}

function expand(s, vars, cwd) {
  let t = s.replace(/\$\{env:(\w+)\}|\$env:(\w+)|\$\{(\w+)\}|\$(\w+)|%(\w+)%/gi, (m, ...g) => {
    const key = g.slice(0, 5).find(Boolean).toLowerCase();
    if (key === 'pwd' && cwd) return cwd;
    return vars.has(key) ? vars.get(key) : m;
  });
  t = t.replace(/^~(?=$|[\\/])/, vars.get('home'));
  return t.replace(/^\/tmp(?=$|\/)/, vars.get('temp'));
}

// the usual ways to build a temporary path, rewritten as the path they give
const built = (code) => code
  .replace(/\$\(\s*cygpath(?:\s+-\w+)*\s+"?([^"()\n]+?)"?\s*\)/g, '$1')
  .replace(/\$\(\s*mktemp(?:\s+-d)?\s*\)/g, '$TEMP/mktemp')
  .replace(/\bJoin-Path\s+(\$env:\w+|\$\w+|'[^'\n]*'|"[^"\n]*")\s+("[^"\n]*"|'[^'\n]*'|[^\s;|)'"]+)/gi,
    (m, a, b) => `"${a.replace(/^['"]|['"]$/g, '')}/${b.replace(/^['"]|['"]$/g, '')}"`);

// an absolute, normalised path; null when it cannot be known from the text
function resolve(word, vars, cwd) {
  let t = expand(word, vars, cwd).replace(/\\/g, '/');
  // from the first wildcard or unknown name on, only the folder before it is known
  const open = t.search(/[*?[$`]|%\w+%/);
  if (open >= 0) {
    const folder = t.slice(0, t.lastIndexOf('/', open) + 1);
    if (/[$`%]/.test(t[open]) && !isAbs(folder)) return null;
    t = folder || '.';
  }
  if (isAbs(t)) return norm(t);
  return cwd ? norm(`${cwd}/${t}`) : null;
}

// ---- parsing --------------------------------------------------------------
// statements in order; `bare` is the code with quoted text and comments blanked
function parse(code, lang) {
  const out = [];
  let words = [];
  let word = null;
  let bare = '';
  let heredocs = [];
  let pending = [];
  let redirect = false;
  let piped = false;
  let orElse = false;
  let after = '';
  const add = (c, quoted) => {
    if (!word) word = { v: '', q: false };
    word.v += c;
    if (quoted) word.q = true;
  };
  const end = () => {
    if (!word) return;
    if (redirect) redirect = false;
    else words.push(word);
    word = null;
  };
  const cut = (sep) => {
    end();
    redirect = false;
    const full = words.length > 0 || heredocs.length > 0;
    if (full) out.push({ words, heredocs, piped, orElse, after });
    if (full || !['&&', '||', '|', sep === '(' || sep === '{' ? after : ''].includes(after)) after = sep;
    words = [];
    heredocs = [];
    piped = sep === '|';
    orElse = sep === '||';
    if (sep === '(' || sep === ')') out.push({ paren: sep, after });
    if (sep === '{' || sep === '}') out.push({ brace: sep });
  };
  const n = code.length;
  let i = 0;
  const substitution = (from) => {
    let depth = 1;
    let j = from;
    while (j < n && depth) {
      if (code[j] === '(') depth++;
      else if (code[j] === ')') depth--;
      j++;
    }
    out.push({ paren: '(', after }, ...parse(code.slice(from, depth ? j : j - 1), lang).out, { paren: ')' });
  };
  while (i < n) {
    const c = code[i];
    const two = code.slice(i, i + 2);
    if (lang === 'pwsh' && (two === "@'" || two === '@"') && /^\r?\n/.test(code.slice(i + 2, i + 4))) {
      const close = '\n' + two[1] + '@';
      const stop = code.indexOf(close, i + 2);
      const body = code.slice(code.indexOf('\n', i) + 1, stop < 0 ? n : stop);
      add(body, true);
      bare += '""';
      i = stop < 0 ? n : stop + close.length;
      continue;
    }
    if (c === "'") {
      const stop = code.indexOf("'", i + 1);
      add(code.slice(i + 1, stop < 0 ? n : stop), true);
      bare += '""';
      i = stop < 0 ? n : stop + 1;
      continue;
    }
    if (c === '"') {
      let j = i + 1;
      let text = '';
      while (j < n && code[j] !== '"') {
        const esc = lang === 'pwsh' ? '`' : '\\';
        if (code[j] === esc && j + 1 < n && '"$`\\'.includes(code[j + 1])) { text += code[j + 1]; j += 2; continue; }
        if (code[j] === '$' && code[j + 1] === '(') substitution(j + 2);
        text += code[j++];
      }
      add(text, true);
      bare += '""';
      i = j + 1;
      continue;
    }
    if (c === '#' && !word) {
      const stop = code.indexOf('\n', i);
      i = stop < 0 ? n : stop;
      continue;
    }
    if (lang === 'pwsh' && two === '<#') {
      const stop = code.indexOf('#>', i + 2);
      i = stop < 0 ? n : stop + 2;
      continue;
    }
    if ((lang === 'bash' && c === '\\') || (lang === 'pwsh' && c === '`')) {
      if (code[i + 1] === '\n') { i += 2; continue; }
      if (code[i + 1] === '\r' && code[i + 2] === '\n') { i += 3; continue; }
      if (i + 1 < n) { add(code[i + 1], true); bare += code[i + 1]; }
      i += 2;
      continue;
    }
    if (lang === 'bash' && two === '<<' && code[i + 2] !== '<') {
      const m = /^<<(-?)[ \t]*(['"]?)\\?([A-Za-z_]\w*)\2/.exec(code.slice(i));
      if (m) {
        end();
        pending.push({ tag: m[3], strip: m[1] === '-', holder: heredocs });
        i += m[0].length;
        continue;
      }
    }
    if (c === '\n') {
      if (pending.length) {
        let j = i + 1;
        for (const doc of pending) {
          const body = [];
          while (j < n) {
            let stop = code.indexOf('\n', j);
            if (stop < 0) stop = n;
            const line = code.slice(j, stop).replace(/\r$/, '');
            j = stop + 1;
            if ((doc.strip ? line.replace(/^\t+/, '') : line) === doc.tag) break;
            body.push(line);
          }
          doc.holder.push(body.join('\n'));
        }
        pending = [];
        cut('\n');
        bare += '\n';
        i = j;
        continue;
      }
      cut('\n');
      bare += c;
      i++;
      continue;
    }
    if (c === '>' || c === '<') {
      if (word && /^\d+$|^\*$/.test(word.v)) word = null;
      end();
      while (i < n && '<>&|'.includes(code[i])) i++;
      if (/\d|-/.test(code[i] || '') && code[i - 1] === '&') { while (/[\d-]/.test(code[i] || '')) i++; } else redirect = true;
      continue;
    }
    if (c === '&' && code[i + 1] === '>') { end(); i++; continue; }
    if (c === '$' && code[i + 1] === '(') { substitution(i + 2); add('$()', false); let d = 1; i += 2; while (i < n && d) { if (code[i] === '(') d++; else if (code[i] === ')') d--; i++; } continue; }
    if (c === '`' && lang === 'bash') { const stop = code.indexOf('`', i + 1); if (stop > i) { out.push({ paren: '(', after }, ...parse(code.slice(i + 1, stop), lang).out, { paren: ')' }); add('$()', false); i = stop + 1; continue; } }
    if (c === '{' || c === '}') {
      if (word || code[i + 1] === '}' || (c === '{' && lang === 'bash' && !/\s/.test(code[i + 1] || ' '))) { add(c, false); bare += c; i++; continue; }
      cut(c);
      bare += c;
      i++;
      continue;
    }
    if (';&|()'.includes(c)) {
      const sep = two === '||' || two === '&&' ? two : c;
      cut(sep);
      bare += sep;
      i += sep.length;
      continue;
    }
    if (c === ' ' || c === '\t' || c === '\r' || c === ',') {
      if (c === ',' && lang !== 'pwsh') { add(c, false); bare += c; i++; continue; }
      end();
      bare += c;
      i++;
      continue;
    }
    add(c, false);
    bare += c;
    i++;
  }
  cut('');
  return { out, bare };
}

const base = (w) => w.replace(/\\/g, '/').split('/').pop().replace(/\.exe$/i, '').toLowerCase();
const literal = (text) => /^\s*\(\s*(?:[rbu]{0,2})(['"])([^'"\n]*)\1/i.exec(text)?.[2];

// every delete found in the code: { verb, targets (words, or null when unknown), cwd, also (the other folders) }
function scan(code, lang, cwd, vars, found, flags, depth = 0, others = []) {
  if (depth > 6) { found.push({ verb: 'nesting', targets: null, cwd: null }); return; }
  if (lang === 'python' || lang === 'node') {
    for (const m of code.matchAll(CALLS)) {
      const target = literal(code.slice(m.index + m[0].length));
      found.push({ verb: m[0].replace(/[\s(]/g, ''), targets: target === undefined ? null : [target], cwd, also: others });
    }
    for (const imported of code.matchAll(/\bfrom\s+(?:shutil|os)\s+import\s+\(?([^;\n)]+)/g)) {
      for (const alias of imported[1].matchAll(/\b(?:rmtree|remove|unlink|rmdir|removedirs)\s+as\s+([A-Za-z_]\w*)/g)) {
        for (const m of code.matchAll(new RegExp(`(?<![\\w.])${alias[1]}(?=\\s*\\()`, 'g'))) {
          const target = literal(code.slice(m.index + m[0].length));
          found.push({ verb: 'alias', targets: target === undefined ? null : [target], cwd, also: others });
        }
      }
    }
    for (const m of code.matchAll(/(?:system|popen|run|call|check_output|check_call|execSync|exec)\s*\(\s*\[?\s*(['"])((?:(?!\1)[^\\\n]|\\.)*)\1/g)) {
      scan(m[2], 'bash', cwd, vars, found, flags, depth + 1, others);
    }
    return;
  }
  const { out, bare } = parse(built(code), lang);
  const calls = [...bare.matchAll(CALLS), ...(lang === 'pwsh' ? bare.matchAll(OBJECT) : [])];
  const visited = new Set(others);
  const stack = [];
  const saved = [];
  let here = cwd;
  let maybe = others; // other folders the shell can be in here
  let stale = []; // folders it is in if a `cd` of the running `&&` chain failed
  let level = 0;
  let cdLevel = 0;
  let errexit = false;
  let stops = false;
  const breakChain = () => { maybe = [...new Set([...maybe, ...stale])].filter((m) => m !== here); stale = []; };
  const feeds = out.some((s) => s.piped && s.words.length && (SHELLS.has(base(s.words[0].v)) || CODERS.test(base(s.words[0].v)))
    && s.words.slice(1).every((w) => w.v.startsWith('-')));
  let failed; // the folder a `cd` left: the `||` branch runs there when the `cd` failed
  let resume;
  for (const st of out) {
    if (resume !== undefined) { here = resume; resume = undefined; }
    visited.add(here);
    for (const m of maybe) visited.add(m);
    if (st.brace) {
      level += st.brace === '{' ? 1 : -1;
      cdLevel = Math.min(cdLevel, level);
      continue;
    }
    // the running chain ends: a new command, or a `||` branch that is not the one of the `cd` itself
    const leaves = /^(exit|return)$/.test(st.words?.[0]?.v);
    if (stale.length && ((level <= cdLevel && (BREAKS.has(st.after) || (st.after === '||' && failed === undefined && !leaves)))
      || (st.after === '||' && !st.orElse && !leaves))) breakChain();
    if (st.paren) {
      if (st.paren === '(') {
        stack.push(here);
        saved.push({ maybe, stale, cdLevel, errexit });
        level++;
      }
      else if (stack.length) here = stack.pop();
      if (st.paren === ')' && saved.length) { ({ maybe, stale, cdLevel, errexit } = saved.pop()); level--; }
      continue;
    }
    if (st.orElse && failed !== undefined) { resume = here; here = failed; }
    failed = undefined;
    const w = st.words.map((x) => x.v);
    if (stale.length && st.after === '||' && /^(exit|return)$/.test(w[0]) && level <= cdLevel) { stale = []; continue; }
    if (/^\$erroractionpreference\b/i.test(w[0] || '')) stops = /^\S+ ?= ?stop$/i.test(w.join(' '));
    const first = w.find((x) => !['then', 'do', 'else'].includes(x));
    if (lang === 'bash' && OPENERS.has(first)) level++;
    if (lang === 'bash' && CLOSERS.has(first)) { level--; cdLevel = Math.min(cdLevel, level); }
    let k = 0;
    for (; k < w.length; k++) {
      const assign = /^\$?(?:env:)?([A-Za-z_]\w*)=(.*)$/s.exec(w[k]);
      const spaced = /^\$(?:env:)?([A-Za-z_]\w*)$/.exec(w[k]);
      if (assign) {
        const value = expand(assign[2], vars, here);
        if (value && !value.includes('$()')) vars.set(assign[1].toLowerCase(), value);
        else vars.delete(assign[1].toLowerCase());
        continue;
      }
      if (spaced && w[k + 1] === '=') {
        const value = w.length === k + 3 ? expand(w[k + 2], vars, here) : '';
        if (value && st.words[k + 2].q) vars.set(spaced[1].toLowerCase(), value);
        else vars.delete(spaced[1].toLowerCase());
        k += 1;
        continue;
      }
      const b = base(w[k]);
      if (SKIP.has(b) || b === 'busybox') continue;
      if (b === 'npx' || b === 'bunx') {
        while (w[k + 1]?.startsWith('-')) { k++; if (/^(-p|--package)$/.test(w[k])) k++; }
        continue;
      }
      if ((b === 'pnpm' || b === 'yarn' || b === 'npm') && /^(exec|dlx|x|rimraf(@.*)?)$/.test(w[k + 1] || '')) {
        if (!w[k + 1].startsWith('rimraf')) { k++; while (w[k + 1]?.startsWith('-')) k++; }
        continue;
      }
      if ((b === 'uv' || b === 'poetry') && w[k + 1] === 'run') {
        k++;
        while (w[k + 1]?.startsWith('-')) { k++; if (/^(-p|--python|--with|--with-editable|--with-requirements|--project|--directory|--env-file|--extra|--group)$/.test(w[k])) k++; }
        continue;
      }
      if (b === 'timeout' || b === 'nice' || b === 'stdbuf') {
        while (w[k + 1]?.startsWith('-')) { k++; if (/^-[ksn]$/.test(w[k])) k++; }
        if (b === 'timeout') k++;
        continue;
      }
      if (b === 'xargs') {
        while (w[k + 1]?.startsWith('-')) { k++; if (/^-[IinLPsEd]$/.test(w[k])) k++; }
        continue;
      }
      break;
    }
    if (feeds) {
      for (const text of [...st.heredocs, ...st.words.filter((x) => x.q).map((x) => x.v)]) scan(text, 'bash', here, vars, found, flags, depth + 1, maybe);
    }
    if (k >= w.length) continue;
    // a verb that comes out of a variable the text itself sets: A=rm; $A -rf build
    const variable = /^\$\{?(\w+)\}?$/.exec(w[k]);
    const held = variable && vars.get(variable[1].toLowerCase())?.split(/\s+/).filter(Boolean);
    const line = held?.length ? [...held, ...w.slice(k + 1)] : w.slice(k);
    const verb = base(line[0]).replace(/^rimraf@.*/, 'rimraf');
    const args = line.slice(1);
    const plain = args.filter((a) => !a.startsWith('-'));
    const hit = (targets, label = verb) => found.push({ verb: label, targets, cwd: here, also: maybe });
    if (lang === 'bash' && verb === 'set') {
      if (args.some((a, j) => /^-[a-z]*e/.test(a) || (a === 'errexit' && /^-[a-z]*o$/.test(args[j - 1] || '')))) errexit = true;
      if (args.includes('+e')) errexit = false;
      continue;
    }
    if (MOVES.has(verb)) {
      const dest = args.filter((a, j) => !a.startsWith('-') && !/^-(erroraction|ea)$/i.test(args[j - 1] || ''));
      const to = dest.length ? resolve(dest[0], vars, here) : null;
      if (to) {
        const sure = errexit || stops || args.some((a, j) => /^-(erroraction|ea)$/i.test(a) && /^stop$/i.test(args[j + 1] || ''));
        const known = !/[*?[$`]|%\w+%/.test(expand(dest[0], vars, here));
        const failing = sure ? [] : [here, ...maybe].filter((from) => !known || !isDir(resolve(dest[0], vars, from) || ''));
        if (failing.length) {
          cdLevel = stale.length ? Math.min(cdLevel, level) : level;
          stale = [...new Set([...stale, ...failing])];
        }
        maybe = [...new Set(maybe.map((m) => resolve(dest[0], vars, m)))].filter((m) => m !== to);
        failed = here;
        here = to;
      }
      continue;
    }
    if (VERBS.has(verb)) {
      const targets = [];
      for (let a = 0; a < args.length; a++) {
        if (/^-(erroraction|errorvariable|warningaction|outvariable|include|exclude|filter|ea|ev|ov)$/i.test(args[a])) a++;
        else if (!args[a].startsWith('-') && !/^\/[a-z?](:\S*)?$/i.test(args[a])) targets.push(args[a]);
      }
      // pwsh: `Env:x`, `Variable:x` and the like are not files
      const files = lang === 'pwsh' ? targets.filter((t) => !/^(env|variable|function|alias):/i.test(t)) : targets;
      if (files.length || !targets.length) hit(files.length ? files : null);
      continue;
    }
    if (verb === 'find') {
      const stop = args.findIndex((a) => /^[-(!]/.test(a) && !/^-[HLP]$/.test(a));
      const starts = args.slice(0, stop < 0 ? args.length : stop).filter((a) => !/^-[HLP]$/.test(a));
      const exec = args.some((a, j) => /^-(exec|execdir|ok|okdir)$/.test(a) && VERBS.has(base(args[j + 1] || '')));
      if (exec || args.includes('-delete')) hit(starts.length ? starts : ['.'], exec ? 'find-exec-rm' : 'find-delete');
      else {
        const j = args.findIndex((a) => /^-(exec|execdir)$/.test(a));
        if (j >= 0 && SHELLS.has(base(args[j + 1] || ''))) scan(args[j + 3] || '', 'bash', here, vars, found, flags, depth + 1, maybe);
      }
      continue;
    }
    if (verb === 'robocopy') {
      if (args.some((a) => /^\/(mir|purge)$/i.test(a))) {
        const paths = args.filter((a) => !/^\/[a-z]+(:\S*)?$/i.test(a));
        hit(paths[1] ? [paths[1]] : null);
      }
      continue;
    }
    if (verb === 'rsync') {
      if (args.some((a) => a.startsWith('--delete'))) hit(plain.length ? [plain[plain.length - 1]] : null);
      continue;
    }
    if (verb === 'git') {
      let a = 0;
      let dir = '.';
      for (; a < args.length && args[a].startsWith('-'); a++) {
        if (args[a] === '-C') dir = args[++a] || '.';
        else if (args[a] === '-c') a++;
        else if (args[a].startsWith('--work-tree=')) dir = args[a].slice(12);
      }
      const sub = args[a];
      const rest = args.slice(a + 1);
      const flag = (re) => rest.some((r) => re.test(r));
      const names = rest.filter((r) => !r.startsWith('-'));
      if ((sub === 'clean' && !rest.some((r) => /^-[a-z]*n|^--dry-run$/.test(r))) || (sub === 'reset' && rest.includes('--hard'))
        || (sub === 'checkout' && rest.includes('--')) || sub === 'restore' || (sub === 'stash' && !['list', 'show'].includes(rest[0]))
        || (sub === 'checkout' && (flag(/^-[a-z]*f[a-z]*$|^--force$/) || names.includes('.') || names.includes(':/')
          || (names.length > 1 && !flag(/^(-b|-B|--orphan)$/))))
        || (sub === 'switch' && flag(/^-[a-z]*f[a-z]*$|^--(force|discard-changes)$/))
        || (sub === 'rm' && !flag(/^(--cached|--dry-run|-[a-z]*n[a-z]*)$/))
        || (sub === 'worktree' && rest[0] === 'remove' && flag(/^(-f|--force)$/))) {
        hit([dir], `git-${sub}`);
      }
      continue;
    }
    if (verb === 'eval' || verb === 'invoke-expression' || verb === 'iex') {
      if (verb === 'eval' && args.length > 1) flags.positional = true;
      scan(args.join(' '), verb === 'eval' ? 'bash' : 'pwsh', here, vars, found, flags, depth + 1, maybe);
      continue;
    }
    if (lang === 'pwsh' && (verb === 'start-process' || verb === 'saps' || verb === 'start')) {
      let file;
      let dir;
      const list = [];
      for (let a = 0; a < args.length; a++) {
        const x = args[a];
        if (/^-filepath$/i.test(x)) file = args[++a];
        else if (/^-(argumentlist|args)$/i.test(x)) { if (a + 1 < args.length) list.push(args[++a]); }
        else if (/^-workingdirectory$/i.test(x)) dir = args[++a];
        else if (/^-(redirectstandard\w+|verb|windowstyle|credential)$/i.test(x)) a++;
        else if (/^-(wait|nonewwindow|passthru|loaduserprofile|usenewenvironment)$/i.test(x)) continue;
        else if (file === undefined) file = x;
        else list.push(x);
      }
      if (file && (SHELLS.has(base(file)) || VERBS.has(base(file)))) {
        const inner = list.length > 1 ? list.map((x) => (/\s/.test(x) ? `"${x}"` : x)) : list;
        const from = (dir && resolve(dir, vars, here)) || here;
        scan(`${base(file)} ${inner.join(' ')}`, 'pwsh', from, new Map(vars), found, flags, depth + 1, maybe);
      }
      continue;
    }
    if (/^perl[\d.]*$/.test(verb)) {
      const j = args.findIndex((a) => /^-[a-z0-9]*e$/i.test(a));
      for (const text of [...(j >= 0 ? [args[j + 1] || ''] : []), ...st.heredocs]) {
        if (/\b(unlink|rmdir|rmtree|remove_tree)\b/.test(text)) hit(null, 'perl-unlink');
      }
      continue;
    }
    if (SHELLS.has(verb)) {
      const cmd = verb === 'cmd';
      const j = args.findIndex((a) => (cmd ? /^\/\/?[ck]$/i.test(a) : /^(-[a-z]*c|-command)$/i.test(a)));
      if (j >= 0) {
        const inner = verb === 'pwsh' || verb === 'powershell' ? 'pwsh' : 'bash';
        const posix = !cmd && inner === 'bash';
        scan(posix ? args[j + 1] || '' : args.slice(j + 1).join(' '), inner, here, new Map(vars), found, flags, depth + 1, maybe);
        if (posix && args.length > j + 2) flags.positional = true;
      }
      for (const text of st.heredocs) scan(text, 'bash', here, new Map(vars), found, flags, depth + 1, maybe);
      continue;
    }
    if (CODERS.test(verb)) {
      const lng = verb.startsWith('node') ? 'node' : 'python';
      const j = args.findIndex((a) => /^(-c|-e|--eval|-p)$/.test(a));
      if (j >= 0) scan(args[j + 1] || '', lng, here, vars, found, flags, depth + 1, maybe);
      for (const text of st.heredocs) scan(text, lng, here, vars, found, flags, depth + 1, maybe);
    }
  }
  // a method call names no folder: it is judged in every folder this code can be in
  for (const m of calls) found.push({ verb: m[0].replace(/[\s()]/g, ''), targets: null, cwd, also: [...visited], method: true });
}

// the folders of a real project that the text of the command names
function named(command, roots, vars) {
  const home = vars.get('home');
  let t = command.replace(/\$\{env:(userprofile|home)\}|\$env:(userprofile|home)|\$\{(userprofile|home)\}|\$(userprofile|home)\b|%(userprofile)%/gi, home);
  t = t.replace(/(^|[\s"'=(])~(?=[\\/"');]|$|\s(?!\s*["'/]))/g, `$1${home}`);
  t = t.replace(/\\ /g, ' ').replace(/["'`]/g, '').replace(/\\+/g, '/').toLowerCase();
  t = t.replace(/(^|[\s=(;,>])\/(?:mnt\/|cygdrive\/)?([a-z])(?=\/)/g, '$1$2:').replace(/\/{2,}/g, '/').replace(/\/\.(?=\/)/g, '');
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  for (const root of roots) {
    if (new RegExp(`${esc(root)}(?![\\p{L}\\p{N}_.\\-])`, 'u').test(t)) return root;
    for (let up = root.slice(0, root.lastIndexOf('/')); up; up = up.slice(0, Math.max(up.lastIndexOf('/'), 0))) {
      if (new RegExp(`(?<![\\p{L}\\p{N}_])${esc(up)}${up.length === 2 ? '/' : '/?'}\\*?(?=$|[\\s;|&),])`, 'u').test(t)) return up;
    }
  }
  return null;
}

// null = let it run; a string = why it is refused. It reads the text and asks the disk if a `cd` target is a folder; it runs nothing.
export function judge(tool, command, cwd, workdir, roots, home = homedir()) {
  if (tool !== 'pwsh' && tool !== 'bash') return null;
  const code = String(command || '');
  const vars = builtins(String(home).replace(/\\/g, '/'));
  const list = roots.filter(Boolean).map(norm);
  const start = workdir ? resolve(String(workdir), vars, cwd ? norm(cwd) : null) : cwd ? norm(cwd) : null;
  const found = [];
  const flags = { positional: false };
  scan(code, tool, start, new Map(vars), found, flags);
  if (!found.length) return null;
  const say = (rule, verb, why) => `${REASON} [rule=${rule} verb=${verb}] ${why}`;
  const root = named(code, list, builtins(norm(home)));
  if (root) return say('a', found[0].verb, `The command names a protected folder: ${root}`);
  if (flags.positional) return say('c', found[0].verb, '`bash -c`, `sh -c` or `eval` got positional arguments.');
  for (const del of found) {
    for (const dir of [del.cwd, ...(del.also || [])]) {
      const hint = dir !== del.cwd && !del.method ? ' A `cd` before it can fail: join with `&&` (pwsh: -ErrorAction Stop).' : '';
      const risky = !dir || reaches(dir, list);
      if (!del.targets) {
        if (risky) return say('b', del.verb, `Its target is not in the text and it can run in or above a project.${hint}`);
        continue;
      }
      for (const word of del.targets) {
        const path = resolve(word, new Map([...vars, ...assigned(built(code), vars)]), dir);
        if (path === null ? risky : reaches(path, list)) return say('b', del.verb, `A target can be inside a project.${hint}`);
      }
    }
  }
  return null;
}

// literal `name=value` / `$name = 'value'` assignments of the whole text; a name with two values stays unknown
function assigned(code, base_) {
  const seen = new Map();
  for (const m of code.matchAll(/(?:^|[\s;({])\$?([A-Za-z_]\w*)[ \t]*=[ \t]*(?:"([^"\n]*)"|'([^'\n]*)'|([^\s;&|'"()]+))/g)) {
    const key = m[1].toLowerCase();
    const value = expand(m[2] ?? m[3] ?? m[4], new Map([...base_, ...seen].filter(([, v]) => v !== null)), null);
    seen.set(key, seen.has(key) && seen.get(key) !== value ? null : value);
  }
  return [...seen].filter(([, v]) => v !== null);
}

export function protectedRoots(cwds, home = homedir()) {
  const h = norm(home);
  const roots = cwds.filter(Boolean).map(norm).filter((c) => !under(`${h}/desktop`, c));
  try {
    for (const e of readdirSync(`${home}/Desktop`, { withFileTypes: true })) if (e.isDirectory()) roots.push(`${h}/desktop/${e.name.toLowerCase()}`);
  } catch { /* no Desktop: the session folder and the vault remain */ }
  roots.push(`${h}/aw_vault`);
  return [...new Set(roots)];
}

export function apply(ctx) {
  ctx.on('tools/pre-execute', (exec, next) => {
    if (exec.name !== 'pwsh' && exec.name !== 'bash') return next();
    const command = String(exec.arguments?.command || '');
    let reason;
    try {
      const session = exec.agent?.session;
      const first = session?.header?.cwd;
      let current;
      try { current = session && ctx.get?.('workingDirectory')?.get(session); } catch { current = undefined; }
      reason = judge(exec.name, command, current || first, exec.arguments?.workdir, protectedRoots([first, current]));
    } catch (error) {
      reason = CRUDE.test(command) ? `${REASON} [rule=error] The guard failed: ${error?.message}` : null;
    }
    return reason ? { kind: 'deny', reason, info: { name: 'AwDeleteGuard', code: 'AW_DELETE_GUARD' } } : next();
  });
}

function selfTest() {
  const home = 'C:/Users/x';
  const proj = `${home}/Desktop/Made Up`;
  const roots = [proj, `${home}/AW_VAULT`];
  const refused = ['rm -rf build', `rm -rf "${proj}/x"`, 'bash -c \'rm -f "$1"\' x y', 'git clean -fdx',
    "python3 -c \"import shutil; shutil.rmtree('data')\""];
  const passed = ['git status', 'grep -rn "rm -rf" tools/', 'mv x _to_delete/', `rm -f ${home}/scratch/a.txt`,
    `cd ${home}/scratch && rm -rf out`];
  const bad = [];
  bad.push(...refused.filter((c) => !judge('bash', c, proj, undefined, roots, home)).map((c) => `let pass: ${c}`));
  bad.push(...passed.filter((c) => judge('bash', c, proj, undefined, roots, home)).map((c) => `refused: ${c}`));
  if (judge('read', refused[0], proj, undefined, roots, home)) bad.push('another tool refused');
  let hook;
  apply({ on: (event, fn) => { if (event === 'tools/pre-execute') hook = fn; } });
  const next = () => 'next';
  const agent = { session: { header: { cwd: process.cwd() } } };
  if (hook?.({ name: 'pwsh', agent, arguments: { command: 'Remove-Item -Recurse x' } }, next)?.kind !== 'deny') bad.push('the hook does not deny');
  if (hook?.({ name: 'pwsh', agent, arguments: { command: 'git status' } }, next) !== 'next') bad.push('the hook does not call next');
  const broken = { session: { get header() { throw new Error('boom'); } } };
  if (hook?.({ name: 'pwsh', agent: broken, arguments: { command: 'rm x' } }, next)?.kind !== 'deny') bad.push('a failing guard lets a delete pass');
  if (hook?.({ name: 'pwsh', agent: broken, arguments: { command: 'git status' } }, next) !== 'next') bad.push('a failing guard stops everything');
  for (const line of bad) console.log(JSON.stringify(line));
  console.log(bad.length ? `DELETE-GUARD SELFTEST FAIL failures=${bad.length}`
    : `DELETE-GUARD SELFTEST PASS refused=${refused.length} passed=${passed.length}`);
  return bad.length ? 1 : 0;
}

// only when this file itself is run: an import by DSH does nothing
if (process.argv.includes('--self-test') && process.argv[1] && pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url) {
  process.exitCode = selfTest();
}
