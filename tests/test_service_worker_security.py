from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "app"


def test_notification_click_never_navigates_to_push_payload_url():
    worker = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    assert "data.url" not in worker
    assert "event.notification.data.url" not in worker
    assert "new URL(String(raw" not in worker
    assert "const target = appPrefix + (destinations.get(event.notification.tag) || '');" in worker
    assert "client.navigate(" not in worker
    assert "['payment-review', 'payments']" in worker
    assert "['backup-error', 'backups']" in worker
    assert "data: { source: 'fargovpn' }" in worker
    assert "`${self.location.origin}${BASE}`" in worker


def test_service_worker_keeps_push_and_static_cache_handlers():
    worker = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    assert "self.addEventListener('push'" in worker
    assert "self.registration.showNotification" in worker
    assert "caches.open(CACHE)" in worker
    assert "request.method !== 'GET'" in worker


def test_service_worker_never_cache_firsts_api_or_json_responses():
    worker = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    fetch_block = worker[worker.index("self.addEventListener('fetch'"):]
    api_branch = fetch_block.index("if (isApi || wantsJson || request.cache === 'no-store'")
    assert "event.respondWith(fetch(request).catch" in fetch_block[api_branch:]
    assert fetch_block.index("const cached = await cache.match(request)") > api_branch
    assert "caches.match(request)" not in fetch_block
    assert "const cache = await caches.open(CACHE)" in fetch_block


def test_wins_open_only_the_same_origin_game_log(tmp_path):
    import shutil
    import subprocess

    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    worker = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    (tmp_path / "worker.js").write_text(worker.replace("__FARGOVPN_BASE__", "/app/"), encoding="utf-8")
    script = r"""
const assert = require("node:assert/strict");
const handlers = {};
let shown, opened;
global.self = {
  location: new URL("https://fargo.test/app/service-worker.js"),
  addEventListener(name, fn) { handlers[name] = fn; },
  registration: { async showNotification(title, opts) { shown = opts; } },
  clients: { async matchAll() { return []; }, async openWindow(path) { opened = path; } }
};
require("./worker.js");
async function run(tag, target) {
  let finished;
  const waitUntil = pending => { finished = pending; };
  handlers.push({data: {json: () => ({tag, url:"https://other.invalid/example"})}, waitUntil});
  await finished;
  assert.equal(shown.tag, tag);
  handlers.notificationclick({notification: {...shown, close() {}}, waitUntil});
  await finished;
  assert.equal(opened, "https://fargo.test/app/" + target);
}
(async () => {
  await run("holiday-win-112233445566aabb", "logs/holiday");
  await run("holiday-win-112233445566aabb/bad", "");
  await run("payment-review", "payments");
})().catch(err => {console.error(err); process.exitCode = 1;});
"""
    subprocess.run([node, "-e", script], cwd=tmp_path, check=True, timeout=15)
