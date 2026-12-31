import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rename, rm, unlink, writeFile } from 'node:fs/promises';
import { isIP } from 'node:net';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const upstream = 'https://raw.githubusercontent.com/SpeedeMiner/RU-Speede-VPN/main/happ/ru-speede-vpn.json';
const sourceBase = 'https://cdn.jsdelivr.net/gh/SpeedeMiner/Geosite-ru-light@release/geosite_RU.dat';
const geoIpBase = 'https://cdn.jsdelivr.net/gh/SpeedeMiner/Geoip-ru-server@cdn/geoip_RU.dat';
const publicBase = 'https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public';
const exception = 'proxy.mob.maps.yandex.net';
// Match only Discord and its subdomains. Shared CDN ranges also host unrelated sites.
const discordDomains = [
  'discord.com', 'discord.gg', 'discordapp.com', 'discordapp.net',
  'discord.media', 'discordcdn.com', 'discordstatus.com', 'dis.gd',
  'discord.co', 'discord.gift', 'discord.gifts', 'discord.new',
  'discord-activities.com', 'discordactivities.com', 'discordsays.com', 'discordpartygames.com',
];
const discordUploadHost = 'discord-attachments-uploads-prd.storage.googleapis.com';
// Voice can connect by IP alone. RIPE allocation US-DISCORD1-20000919 (Discord Inc.).
const discordNetwork = '66.22.192.0/18';
const discordRange = parseNetwork(discordNetwork);
const output = fileURLToPath(new URL('./public/', import.meta.url));
const upstreamName = 'RU-Speede-VPN';
const productionName = 'FargoVPN';
const testName = 'FargoVPN Navigator Test';

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

async function download(url, maxBytes) {
  const response = await fetch(url, { redirect: 'error', signal: AbortSignal.timeout(25000) });
  if (!response.ok || !response.body) throw new Error('Download failed with HTTP ' + response.status);
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > maxBytes) throw new Error('Upstream file exceeds size limit');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

function* protobufFields(bytes) {
  let offset = 0;
  function uint() {
    let value = 0;
    for (let shift = 0; offset < bytes.length && shift < 49; shift += 7) {
      const octet = bytes[offset++];
      value += (octet & 127) * 2 ** shift;
      if ((octet & 128) === 0) return value;
    }
    throw new Error('Invalid protobuf varint');
  }
  while (offset < bytes.length) {
    const start = offset;
    const key = uint();
    const type = key % 8;
    const field = Math.floor(key / 8);
    let value;
    if (!field) throw new Error('Invalid protobuf field');
    if (type === 0) value = uint();
    else if (type === 2) {
      const length = uint();
      value = bytes.subarray(offset, offset + length);
      offset += length;
    } else if (type === 1 || type === 5) offset += type === 1 ? 8 : 4;
    else throw new Error('Unsupported protobuf wire type');
    if (offset > bytes.length) throw new Error('Truncated protobuf field');
    yield { field, value, raw: bytes.subarray(start, offset) };
  }
}

function encodeLength(length) {
  const octets = [];
  while (length >= 128) {
    octets.push((length & 127) | 128);
    length = Math.floor(length / 128);
  }
  octets.push(length);
  return Buffer.from(octets);
}

function matchesDomain(host, { type, value }) {
  if (type === 3) return host === value;
  if (type === 2) return host === value || host.endsWith('.' + value);
  if (type === 1) return new RegExp(value, 'i').test(host);
  return type === 0 && host.includes(value);
}

function explicitDomainRule(rule) {
  const [kind, ...parts] = rule.split(':');
  const value = parts.join(':');
  if (kind === 'full') return { type: 3, value: value.toLowerCase() };
  if (kind === 'regexp') return { type: 1, value };
  if (kind === 'keyword') return { type: 0, value: value.toLowerCase() };
  return { type: 2, value: (kind === 'domain' ? value : rule).toLowerCase() };
}

function patchGeosite(data) {
  let blockCategories = 0;
  let removed = 0;
  const categories = new Map();
  const outputFields = [...protobufFields(data)].map(entry => {
    if (entry.field !== 1 || !Buffer.isBuffer(entry.value)) return entry.raw;
    const fields = [...protobufFields(entry.value)];
    const name = fields.find(field => field.field === 1)?.value?.toString().toUpperCase();
    if (!name || categories.has(name)) throw new Error('Invalid GeoSite category');
    const rules = fields.filter(field => field.field === 2);
    function unpack(rule) {
      const f = new Map([...protobufFields(rule.value)].map(({ field, value }) => [field, value]));
      return { type: f.get(1) ?? 0, value: f.get(2)?.toString().toLowerCase() ?? '' };
    }
    categories.set(name, rules.map(unpack));
    if (name !== 'BLOCK') return entry.raw;
    blockCategories++;
    const kept = fields.filter(field => {
      if (field.field !== 2) return true;
      const { type, value } = unpack(field);
      if (value !== exception || (type !== 2 && type !== 3)) return true;
      removed++;
      return false;
    });
    categories.set(name, kept.filter(field => field.field === 2).map(unpack));
    if (kept.length === fields.length) return entry.raw;
    const patched = Buffer.concat(kept.map(field => field.raw));
    return Buffer.concat([Buffer.from([10]), encodeLength(patched.length), patched]);
  });
  if (blockCategories !== 1 || removed > 1) throw new Error('Unexpected BLOCK category structure');
  const matchesMapKit = rule => matchesDomain(exception, rule);
  if (!categories.get('RU')?.some(matchesMapKit) || categories.get('BLOCK')?.some(matchesMapKit)) {
    throw new Error('Expected the MapKit host to be direct and absent from BLOCK');
  }
  return { data: Buffer.concat(outputFields), categories, removed };
}

function network(address, prefix) {
  if (!Buffer.isBuffer(address) || ![4, 16].includes(address.length) ||
      !Number.isInteger(prefix) || prefix < 1 || prefix > address.length * 8 ||
      address.some((byte, i) => byte & (255 >> Math.max(0, Math.min(8, prefix - i * 8))))) {
    throw new Error('Invalid GeoIP CIDR or nonzero host bits');
  }
  return { address, prefix };
}

function parseNetwork(rule) {
  const [host, mask, extra] = rule.split('/');
  const family = isIP(host);
  if (!family || host.includes('%') || extra !== undefined ||
      (mask !== undefined && !/^[1-9]\d{0,2}$/.test(mask))) {
    throw new Error('Invalid IP or CIDR in profile');
  }
  let address;
  if (family === 4) {
    address = Buffer.from(host.split('.').map(Number));
  } else {
    // URL canonicalizes mixed IPv4/IPv6 spelling to hex before expanding "::".
    const hex = new URL('http://[' + host + ']/').hostname.slice(1, -1);
    const words = hex.split('::').map(part => part ? part.split(':') : []);
    const [left, right = []] = words;
    const expanded = [...left, ...Array(8 - left.length - right.length).fill('0'), ...right];
    address = Buffer.from(expanded.map(word => word.padStart(4, '0')).join(''), 'hex');
  }
  return network(address, mask === undefined ? address.length * 8 : Number(mask));
}

function overlapsDiscord({ address, prefix }) {
  if (address.length !== discordRange.address.length) return false;
  const shift = 32 - Math.min(prefix, discordRange.prefix);
  return (address.readUInt32BE() >>> shift) === (discordRange.address.readUInt32BE() >>> shift);
}

function verifyGeoIp(bytes, profile) {
  const categories = new Map();
  for (const entry of protobufFields(bytes)) {
    if (entry.field !== 1 || !Buffer.isBuffer(entry.value)) throw new Error('Invalid GeoIP entry');
    let name, count = 0, discord = false;
    for (const { field, value } of protobufFields(entry.value)) {
      if (field === 1) {
        if (name !== undefined || !Buffer.isBuffer(value)) throw new Error('Invalid GeoIP category');
        name = value.toString().toUpperCase();
      }
      if (field === 3 && value !== 0) throw new Error('Unsupported inverted GeoIP category');
      if (field === 2) {
        if (!Buffer.isBuffer(value)) throw new Error('Invalid GeoIP CIDR');
        const fields = [...protobufFields(value)];
        const cidr = new Map(fields.map(f => [f.field, f.value]));
        if (fields.length !== cidr.size) throw new Error('Duplicate GeoIP CIDR field');
        const range = network(cidr.get(1), cidr.get(2));
        if (overlapsDiscord(range)) discord = true;
        count++;
      }
    }
    if (!name || !count || categories.has(name)) throw new Error('Invalid GeoIP category');
    categories.set(name, discord);
  }
  if (!categories.has('RU') || !categories.has('PRIVATE')) throw new Error('GeoIP category missing');
  for (const key of ['BlockIp', 'ProxyIp', 'DirectIp']) {
    for (const rule of profile[key]) {
      let discord;
      if (rule.startsWith('geoip:')) {
        const category = rule.slice(6).toUpperCase();
        if (!categories.has(category)) throw new Error('GeoIP category missing: ' + rule);
        if (key !== 'DirectIp' && ['RU', 'PRIVATE'].includes(category)) {
          throw new Error(key + ' rule overrides direct GeoIP category: ' + rule);
        }
        discord = categories.get(category);
      } else {
        discord = overlapsDiscord(parseNetwork(rule));
      }
      if (key === 'BlockIp' && discord) throw new Error('BlockIp rule overrides Discord proxy routing: ' + rule);
    }
  }
}

async function existingState() {
  try { return JSON.parse(await readFile(join(output, 'sync.json'), 'utf8')); }
  catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return {};
  }
}

// The workflow publishes the entire set in one Git commit. Stage outside public,
// install immutable assets first and replace the server manifest last.
async function writeOutputs(files) {
  await mkdir(output, { recursive: true });
  const pending = [];
  for (const [name, value] of files) {
    const target = join(output, name);
    let before;
    try { before = await readFile(target); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    if (!before?.equals(Buffer.from(value))) pending.push({ name, target, value, before });
  }
  if (!pending.length) return;
  const staging = await mkdtemp(join(output, '..', '.sync-'));
  const installed = [];
  try {
    for (const { name, value, before } of pending) {
      await writeFile(join(staging, name), value);
      if (before) await writeFile(join(staging, name + '.old'), before);
    }
    for (const item of pending) {
      await rename(join(staging, item.name), item.target);
      installed.push(item);
    }
  } catch (error) {
    for (const { name, target, before } of installed.reverse()) {
      if (before) await rename(join(staging, name + '.old'), target);
      else await rm(target);
    }
    throw error;
  } finally {
    await rm(staging, { recursive: true, force: true });
  }
}

const raw = await download(upstream, 64 * 1024);
const profile = JSON.parse(raw);
const lists = ['DirectSites', 'ProxySites', 'BlockSites', 'DirectIp', 'ProxyIp', 'BlockIp'];
if (!/^\d{10}$/.test(String(profile.LastUpdated))
    || profile.Geositeurl !== sourceBase + '?v=' + profile.LastUpdated
    || profile.Geoipurl !== geoIpBase + '?v=' + profile.LastUpdated
    || profile.Name !== upstreamName
    || String(profile.GlobalProxy) !== 'true'
    || !lists.every(key => Array.isArray(profile[key]) && profile[key].every(rule =>
      typeof rule === 'string' && rule.length > 0 && rule.trim() === rule))
    || profile.RouteOrder !== 'block-proxy-direct'
    || !profile.DirectSites.includes('geosite:ru')
    || !profile.DirectIp.includes('geoip:ru') || !profile.DirectIp.includes('geoip:private')
    || !profile.BlockSites.includes('geosite:block')) {
  throw new Error('Upstream profile changed unexpectedly');
}
const geoUrl = new URL(profile.Geositeurl);
const previous = await existingState();
const upstreamTime = Number(profile.LastUpdated);
if (!Number.isSafeInteger(upstreamTime) || upstreamTime < 1) throw new Error('Invalid upstream timestamp');
// Compare the source's versions only. A changed DAT can legitimately reuse a URL.
for (const url of [previous.upstreamGeoIP, previous.upstreamGeoSite]) {
  if (url && upstreamTime < Number(new URL(url).searchParams.get('v'))) {
    throw new Error('Upstream profile older than last accepted source');
  }
}
const geosite = await download(geoUrl, 8 * 1024 * 1024);
const patched = patchGeosite(geosite);
const discordSites = [...discordDomains.map(domain => 'domain:' + domain), 'full:' + discordUploadHost];
const discordRules = discordSites.map(explicitDomainRule);
profile.ProxySites = [...new Set([...discordSites, ...profile.ProxySites.filter(rule => rule !== discordUploadHost)])];
profile.ProxyIp = [...new Set([...profile.ProxyIp, discordNetwork])];
for (const key of ['BlockSites', 'ProxySites', 'DirectSites']) {
  for (const rule of profile[key]) {
    const entries = rule.startsWith('geosite:')
      ? patched.categories.get(rule.slice(8).toUpperCase())
      : [explicitDomainRule(rule)];
    if (!entries?.length) throw new Error('GeoSite category missing: ' + rule);
    if (key !== 'DirectSites' && entries.some(entry => matchesDomain(exception, entry))) {
      throw new Error(key + ' rule overrides MapKit direct routing: ' + rule);
    }
    // Block precedes proxy, so a newly blocked subdomain must stop publication.
    if (key === 'BlockSites' && entries.some(entry => discordRules.some(proxy =>
      matchesDomain(proxy.value, entry)
      || (entry.type >= 2 && matchesDomain(entry.value, proxy))
    ))) {
      throw new Error('BlockSites rule overrides Discord proxy routing: ' + rule);
    }
  }
}

const geoIp = await download(profile.Geoipurl, 8 * 1024 * 1024);
verifyGeoIp(geoIp, profile);
const ipDigest = sha256(geoIp);
const digest = sha256(patched.data);
const input = sha256(JSON.stringify([profile, digest, ipDigest, exception, publicBase, productionName, testName]));
const timestamp = String(previous.input === input
  ? Number(previous.timestamp)
  : Math.max(upstreamTime + 1, (Number(previous.timestamp) || 0) + 1, Math.floor(Date.now() / 1000)));
if (!/^\d{10}$/.test(timestamp)) throw new Error('Invalid published timestamp');

const datName = 'geosite-' + digest.slice(0, 32) + '.dat';
const ipName = 'geoip-' + ipDigest.slice(0, 32) + '.dat';
const primary = {
  ...profile, Name: productionName,
  Geoipurl: publicBase + '/' + ipName, Geositeurl: publicBase + '/' + datName,
  LastUpdated: timestamp, lastUpdatedDate: timestamp,
};
const trial = { ...primary, Name: testName };
const asJson = value => JSON.stringify(value, null, 2) + '\n';
const profileJson = asJson(primary);
const sync = {
  input, timestamp, upstreamProfile: upstream,
  upstreamGeoSite: geoUrl.href, patchedGeoSiteSHA256: digest, removedBlockEntries: patched.removed,
  upstreamGeoIP: profile.Geoipurl, geoIPSHA256: ipDigest,
};
const server = {
  version: 1, timestamp,
  profile: { file: 'profile.json', sha256: sha256(profileJson) },
  geosite: { file: datName, sha256: digest },
  geoip: { file: ipName, sha256: ipDigest },
};
await writeOutputs([
  [datName, patched.data], [datName + '.sha256', digest + '\n'],
  [ipName, geoIp], [ipName + '.sha256', ipDigest + '\n'],
  ['profile.json', profileJson],
  ['navigator-test.json', asJson(trial)],
  ['navigator-test-happ.txt', 'happ://routing/onadd/' + Buffer.from(JSON.stringify(trial)).toString('base64') + '\n'],
  ['sync.json', asJson(sync)],
  ['server.json', asJson(server)],
]);
console.log('Verified MapKit direct and Discord proxy routing; profile timestamp ' + timestamp);

// Only the checked-out publish job can retire databases. Keep manual generation
// and test imports free of Git access, including in the Actions verify job.
if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url
    && process.env.GITHUB_ACTIONS === 'true' && process.env.GITHUB_JOB === 'publish'
    && process.env.GITHUB_REPOSITORY === 'Menshikovivan/FargoVPN' && process.env.GITHUB_REF === 'refs/heads/main'
    && process.env.GITHUB_WORKFLOW_REF === 'Menshikovivan/FargoVPN/.github/workflows/sync-fargovpn-routing.yml@refs/heads/main') {
  let retired = [];
  try {
    const { planPrune } = await import('./prune.mjs');
    retired = planPrune({ deepen: true });
  } catch {
    console.warn('::warning::Skipped routing cleanup. Could not verify seven days of Git history, profiles or assets.');
  }
  // An I/O failure here must fail the job before git add and push.
  for (const name of retired) await unlink(join(output, name));
  if (retired.length) console.log('Retired routing files including checksums: ' + retired.length);
}
