import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstatSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const week = 7 * 24 * 60 * 60;
const asset = /^geo(?:ip|site)-[a-f0-9]{32}\.dat$/;
const publicBase = 'https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public/';
const profiles = ['server.json', 'profile.json', 'navigator-test.json', 'navigator-test-happ.txt'];
const prefix = 'happ://routing/onadd/';

function check(value) {
  if (!value) throw new Error('Unverified routing history or assets');
}

// Include the snapshot immediately BEFORE the cutoff. It may have been served for
// months and replaced exactly seven days ago. Do not rely on file dates or LastUpdated.
function history(git, cutoff, deepen) {
  const head = git('rev-parse', '--verify', 'HEAD').trim();
  check(/^[0-9a-f]{40}$/.test(head));
  for (const step of [0, 32, 64, 128]) {
    if (step) {
      check(deepen && git('rev-parse', '--is-shallow-repository').trim() === 'true');
      git('fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
        '--deepen', String(step), 'origin', head);
    }
    const commits = [];
    let last = Infinity;
    for (const line of git('log', '--first-parent', '-n', '225', '--format=%ct %H', head).trim().split('\n')) {
      const [time, sha] = line.split(' ');
      check(/^\d+$/.test(time) && Number(time) <= last && /^[a-f0-9]{40}$/.test(sha));
      last = Number(time);
      commits.push(sha);
      if (last < cutoff) return commits;
    }
  }
  throw new Error('Incomplete seven-day routing history');
}

function references(name, raw) {
  let text = raw.trim();
  if (name === 'navigator-test-happ.txt') {
    const encoded = text.slice(prefix.length);
    const decoded = Buffer.from(encoded, 'base64');
    check(text.startsWith(prefix) && decoded.toString('base64') === encoded);
    text = decoded.toString('utf8');
  }
  const doc = JSON.parse(text);
  const names = [];
  for (const [kind, field] of [['geoip', 'Geoipurl'], ['geosite', 'Geositeurl']]) {
    let file;
    if (name === 'server.json') {
      const ref = doc[kind];
      file = ref.file;
      check(doc.version === 1 && /^[0-9a-f]{64}$/.test(ref.sha256)
        && file === kind + '-' + ref.sha256.slice(0, 32) + '.dat');
    } else {
      const url = doc[field];
      // Before versioned GeoIP the client used the upstream CDN directly.
      if (kind === 'geoip' && /^https:\/\/cdn\.jsdelivr\.net\/gh\/SpeedeMiner\/Geoip-ru-server@cdn\/geoip_RU\.dat\?v=\d{10}$/.test(url)) continue;
      check(url.startsWith(publicBase));
      file = url.slice(publicBase.length);
    }
    check(asset.test(file) && file.startsWith(kind + '-'));
    names.push(file);
  }
  return names;
}

function readTree(git, sha) {
  const tree = new Map();
  for (const line of git('ls-tree', '-z', sha + ':routing/public').split('\0')) {
    if (!line) continue;
    const match = /^100644 blob ([0-9a-f]{40})\t(.+)$/.exec(line);
    if (match) tree.set(match[2], match[1]);
  }
  return tree;
}

// Only reported paths may be unlinked by the publish job. This function never
// modifies the worktree or index. Offline callers do not fetch missing history.
export function planPrune({
  root = fileURLToPath(new URL('../', import.meta.url)),
  now = Math.floor(Date.now() / 1000),
  deepen = false,
  git = (...args) => execFileSync('git', args, {
    cwd: root, encoding: 'utf8', timeout: 20000, stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, GIT_TERMINAL_PROMPT: '0', GIT_NO_LAZY_FETCH: '1', GIT_OPTIONAL_LOCKS: '0' },
  }),
} = {}) {
  const dir = join(root, 'routing', 'public');
  check(Number.isSafeInteger(now) && lstatSync(join(root, 'routing')).isDirectory() && lstatSync(dir).isDirectory());
  const commits = history(git, now - week, deepen);
  const trees = commits.map(sha => readTree(git, sha));
  const head = trees[0];
  const keep = new Set();
  const blobs = new Map();
  for (const name of profiles) {
    // The generator may be reactivating a previously retired database.
    check(lstatSync(join(dir, name)).isFile());
    for (const file of references(name, readFileSync(join(dir, name), 'utf8'))) keep.add(file);
    for (const tree of trees) {
      const id = tree.get(name);
      check(id);
      if (!blobs.has(id)) blobs.set(id, git('cat-file', 'blob', id));
      for (const file of references(name, blobs.get(id))) {
        check(tree.has(file));
        keep.add(file);
      }
    }
  }

  git('diff', '--cached', '--quiet', '--', 'routing/public');
  const changed = new Set(git('diff', '--name-only', '-z', 'HEAD', '--', 'routing/public').split('\0'));
  const remove = [];
  for (const [name, id] of head) {
    if (!asset.test(name) || keep.has(name)) continue;
    const side = name + '.sha256';
    const sideId = head.get(side);
    if (trees.some(tree => tree.get(name) !== id || tree.get(side) !== sideId)) continue;
    if (changed.has('routing/public/' + name) || changed.has('routing/public/' + side)) continue;
    const path = join(dir, name);
    const checksum = join(dir, side);
    const stat = lstatSync(checksum, { throwIfNoEntry: false });
    if (!lstatSync(path).isFile() || (stat ? !sideId || !stat.isFile() : sideId)) continue;
    const digest = createHash('sha256').update(readFileSync(path)).digest('hex');
    check(name.endsWith('-' + digest.slice(0, 32) + '.dat'));
    if (sideId) check(readFileSync(checksum, 'utf8').trim() === digest);
    remove.push(name);
    if (sideId) remove.push(side);
  }
  return remove;
}
