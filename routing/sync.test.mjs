import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

const base = 'https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public/';
const source = 'https://raw.githubusercontent.com/SpeedeMiner/RU-Speede-VPN/main/happ/ru-speede-vpn.json';
const original = {
  Name: 'RU-Speede-VPN', LastUpdated: '1798026267', lastUpdatedDate: '1798026267',
  Geoipurl: 'https://cdn.jsdelivr.net/gh/SpeedeMiner/Geoip-ru-server@cdn/geoip_RU.dat?v=1798026267',
  Geositeurl: 'https://cdn.jsdelivr.net/gh/SpeedeMiner/Geosite-ru-light@release/geosite_RU.dat?v=1798026267',
  GlobalProxy: 'true', RouteOrder: 'block-proxy-direct',
  DirectSites: ['geosite:ru'], DirectIp: ['geoip:private', 'geoip:ru'],
  BlockSites: ['geosite:block'], BlockIp: [], ProxySites: ['example.org'], ProxyIp: ['192.0.2.1/32'],
};
const sha = bytes => createHash('sha256').update(bytes).digest('hex');

// Small protobuf fixtures. Each length fits in a single byte.
function field(tag, data) {
  const b = Buffer.from(data);
  assert.ok(b.length < 128);
  return Buffer.concat([Buffer.from([tag, b.length]), b]);
}
const category = (name, ...items) => field(10, Buffer.concat([field(10, name), ...items]));
const domain = value => field(18, Buffer.concat([Buffer.from([8, 2]), field(18, value)]));
const site = blocked => Buffer.concat([
  category('RU', domain('yandex.net')),
  category('BLOCK', domain('proxy.mob.maps.yandex.net'), domain(blocked)),
]);
const cidr = octet => field(18, [10, 4, octet, 0, 0, 0, 16, 8]);
const ip = octet => Buffer.concat([category('PRIVATE', cidr(10)), category('RU', cidr(octet))]);

async function fixture(t) {
  const root = await fs.mkdtemp(join(tmpdir(), 'routing-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const script = join(root, 'sync.mjs');
  await fs.copyFile(new URL('./sync.mjs', import.meta.url), script);
  const pub = join(root, 'public');
  const read = name => fs.readFile(join(pub, name));
  const json = async name => JSON.parse(await read(name));
  const snapshot = async () => Promise.all((await fs.readdir(pub)).sort().map(async name =>
    [name, sha(await read(name)), (await fs.stat(join(pub, name), { bigint: true })).mtimeNs]));
  const inputs = new Map([
    [source, JSON.stringify(original)], [original.Geoipurl, ip(11)], [original.Geositeurl, site('ads.example')],
  ]);
  t.mock.method(globalThis, 'fetch', async url => new Response(inputs.get(String(url)) ?? assert.fail(String(url))));
  t.mock.method(Date, 'now', () => 1798035677000);
  let count = 0;
  const run = () => import(pathToFileURL(script).href + '?run=' + count++);
  return { inputs, read, json, snapshot, run };
}

test('GeoIP-only changes advance both clients, Happ link and server together. Repeats do no writes', async t => {
  const { inputs, read, json, snapshot, run } = await fixture(t);
  await run();
  const first = await json('server.json');
  const old = await json('sync.json');
  inputs.set(original.Geoipurl, ip(12));
  await run();
  const server = await json('server.json');
  const state = await json('sync.json');
  const profile = await json('profile.json');
  const trial = await json('navigator-test.json');
  const link = (await read('navigator-test-happ.txt')).toString().trim();
  const prefix = 'happ://routing/onadd/';
  assert.ok(link.startsWith(prefix));
  assert.deepEqual(JSON.parse(Buffer.from(link.slice(prefix.length), 'base64')), trial);
  assert.deepEqual(trial, { ...profile, Name: 'FargoVPN Navigator Test' });
  assert.equal(profile.Name, 'FargoVPN');
  assert.equal(server.version, 1);
  assert.notEqual(state.input, old.input);
  assert.notEqual(first.geoip.file, server.geoip.file);
  assert.deepEqual(first.geosite, server.geosite);
  assert.deepEqual(await read(first.geoip.file), ip(11));
  assert.deepEqual(await read(server.geoip.file), ip(12));
  for (const value of [profile.LastUpdated, profile.lastUpdatedDate, server.timestamp, state.timestamp]) {
    assert.equal(value, String(Number(first.timestamp) + 1));
  }
  for (const [type, key] of [['geoip', 'Geoipurl'], ['geosite', 'Geositeurl']]) {
    const asset = server[type];
    assert.equal(profile[key], base + asset.file);
    assert.equal(asset.file, type + '-' + asset.sha256.slice(0, 32) + '.dat');
    assert.equal(asset.sha256, sha(await read(asset.file)));
    assert.equal((await read(asset.file + '.sha256')).toString(), asset.sha256 + '\n');
  }
  assert.deepEqual(server.profile, { file: 'profile.json', sha256: sha(await read('profile.json')) });
  assert.equal(state.upstreamGeoIP, original.Geoipurl);
  assert.equal(state.geoIPSHA256, server.geoip.sha256);
  assert.equal(state.patchedGeoSiteSHA256, server.geosite.sha256);
  assert.equal(state.removedBlockEntries, 1);
  assert.ok(profile.ProxySites.includes('domain:discord.com') && profile.ProxySites.includes('example.org'));
  assert.ok(profile.ProxyIp.includes('66.22.192.0/18') && profile.ProxyIp.includes('192.0.2.1/32'));
  const published = await snapshot();
  await run();
  assert.deepEqual(await snapshot(), published);
});

test('GeoSite-only changes still advance the version. Invalid inputs leave the last set intact', async t => {
  const { inputs, json, snapshot, run } = await fixture(t);
  await run();
  const before = await json('server.json');
  inputs.set(original.Geositeurl, site('more-ads.example'));
  await run();
  const after = await json('server.json');
  assert.equal(Number(after.timestamp), Number(before.timestamp) + 1);
  assert.deepEqual(before.geoip, after.geoip);
  assert.notEqual(before.geosite.file, after.geosite.file);
  const published = await snapshot();
  inputs.set(original.Geoipurl, ip(12).subarray(0, -1));
  await assert.rejects(run, /Truncated protobuf/);
  assert.deepEqual(await snapshot(), published);
  inputs.set(original.Geositeurl, site('discord.com'));
  await assert.rejects(run, /overrides Discord/);
  assert.deepEqual(await snapshot(), published);
});

test('invalid rules, stale source versions and Discord address conflicts keep the last set', async t => {
  const { inputs, snapshot, run } = await fixture(t);
  await run();
  const published = await snapshot();
  const older = '1798026266';
  for (const [changes, error] of [
    [{ Geositeurl: original.Geositeurl.replace(original.LastUpdated, older) }, /profile changed/],
    [{
      LastUpdated: older, lastUpdatedDate: older,
      Geositeurl: original.Geositeurl.replace(original.LastUpdated, older),
      Geoipurl: original.Geoipurl.replace(original.LastUpdated, older),
    }, /older than last accepted/],
    [{ DirectIp: ['geoip:private'] }, /profile changed/],
    [{ DirectIp: ['geoip:ru'] }, /profile changed/],
    [{ DirectSites: 'geosite:ru' }, /profile changed/],
    [{ ProxyIp: [123] }, /profile changed/],
    [{ BlockIp: null }, /profile changed/],
    [{ ProxyIp: ['geoip:unknown'] }, /GeoIP category missing/],
    [{ ProxyIp: ['geoip:ru'] }, /overrides direct/],
    [{ ProxySites: ['geosite:absent'] }, /GeoSite category missing/],
    [{ BlockSites: ['geosite:block', 'domain:yandex.net'] }, /overrides MapKit/],
    [{ BlockIp: ['66.22.192.0'] }, /overrides Discord/],
    [{ BlockIp: ['66.22.255.255/32'] }, /overrides Discord/],
    [{ BlockIp: ['66.22.0.0/16'] }, /overrides Discord/],
    [{ BlockIp: ['66.22.224.0/19'] }, /overrides Discord/],
    ...['1.2.3.4/33', '192.0.2.1/24', '256.0.0.1', '::/0', '2001:db8::1/64', '::/129',
      ':://2', '1.2.3.4/', '1.2.3.4/01', 'fe80::1%em0'].map(rule => [{ ProxyIp: [rule] }, /CIDR/]),
  ]) {
    inputs.set(source, JSON.stringify({ ...original, ...changes }));
    await assert.rejects(run, error, JSON.stringify(changes));
  }
  assert.deepEqual(await snapshot(), published);
  inputs.set(source, JSON.stringify({
    ...original, BlockIp: ['66.22.191.255', '66.23.0.0/16', '2001:db8::/32', '2001:db8::1'],
  }));
  await run();
});

test('binary GeoIP networks must be valid and blocked categories cannot swallow Discord', async t => {
  const { inputs, snapshot, run } = await fixture(t);
  await run();
  const published = await snapshot();
  inputs.set(source, JSON.stringify({ ...original, BlockIp: ['geoip:new'] }));
  for (const [bytes, error] of [
    [[10, 4, 66, 22, 192, 0, 16, 18], /overrides Discord/],
    [[10, 4, 66, 22, 192, 1, 16, 18], /CIDR/],
    [[10, 4, 66, 22, 192, 0, 16, 33], /CIDR/],
    [[10, 4, 66, 22, 192, 0, 16, 18, 16, 32], /Duplicate/],
  ]) {
    inputs.set(original.Geoipurl, Buffer.concat([ip(11), category('NEW', field(18, bytes))]));
    await assert.rejects(run, error);
  }
  assert.deepEqual(await snapshot(), published);
});

test('late install error rolls back all changed files and removes unpublished assets', async t => {
  const { inputs, snapshot, run } = await fixture(t);
  await run();
  const before = await snapshot();
  inputs.set(original.Geoipurl, ip(13));
  const rename = fs.rename;
  const fault = t.mock.method(fs, 'rename', async (from, to) => {
    if (basename(from) === 'server.json') throw new Error('test install failure');
    return rename(from, to);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(run, /test install failure/);
  } finally {
    fault.mock.restore();
    syncBuiltinESMExports();
  }
  const bytes = files => files.map(([name, hash]) => [name, hash]);
  assert.deepEqual(bytes(await snapshot()), bytes(before));
});
