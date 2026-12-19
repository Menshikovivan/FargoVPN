(() => {
  'use strict';
  const root = document.querySelector('meta[name="fargovpn-canonical-path"]')?.content || '/';
  const api = path => root.replace(/\/$/, '') + path;
  const text = (id, value) => { const el = document.getElementById(id); if (el) el.textContent = String(value); };
  const number = value => Number.isFinite(Number(value)) ? Number(value) : 0;
  const bytes = value => {
    let n = Math.max(0, number(value)), i = 0;
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return n.toFixed(i ? 1 : 0) + ' ' + units[i];
  };
  const read = async path => {
    const controller = new AbortController(); controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(api(path), {cache: 'no-store', credentials: 'same-origin', signal: controller.signal});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return await response.json();
    } finally { clearTimeout(timeout); controllers.delete(controller); }
  };
  const samples = [], xuiCpu = [], download = [], upload = [];
  const controllers = new Set();
  const chart = (id, series, maximum = 100) => {
    const el = document.getElementById(id); if (!el) return;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 800 210');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', el.closest('.chart-card')?.querySelector('h2')?.textContent || 'График метрик');
    series.forEach((values, index) => {
      const points = (values.length === 1 ? [values[0], values[0]] : values)
        .map((v, i, a) => `${i * 800 / Math.max(1, a.length - 1)},${210 - Math.min(maximum, Math.max(0, v)) / maximum * 210}`).join(' ');
      const line = document.createElementNS(svg.namespaceURI, 'polyline');
      if (index) line.setAttribute('class', 'chart-upload');
      line.setAttribute('points', points);
      svg.appendChild(line);
    });
    el.replaceChildren(svg);
  };
  const sample = (list, value) => { list.push(number(value)); if (list.length > 50) list.shift(); };
  let stopped = false, timer;
  const metrics = async () => {
    try {
      const d = await read('/api/metrics');
      ['cpu', 'ram', 'swap', 'disk'].forEach(key => text('mon-' + key, Math.round(number(d[key])) + '%'));
      text('mon-load', `Load: ${number(d.load1).toFixed(2)} / ${number(d.load5).toFixed(2)} / ${number(d.load15).toFixed(2)}`);
      text('mon-ram-hint', `${bytes(d.ram_used)} из ${bytes(d.ram_total)}`);
      text('mon-swap-hint', `${bytes(d.swap_used)} из ${bytes(d.swap_total)}`);
      text('mon-disk-hint', 'Свободно ' + bytes(d.disk_free));
      text('mon-bytes-in', d.net_down || '0 Б/с');
      text('mon-bytes-out', d.net_up || '0 Б/с');
      sample(samples, d.cpu); chart('monitor-chart', [samples]);
    } catch (_) { text('mon-load', 'Метрики недоступны; повтор через 10 секунд'); }
  };
  const online = async () => {
    try { const d = await read('/api/online-metrics'); text('mon-online', d.stale ? '—' : Math.max(0, number(d.count))); }
    catch (_) { text('mon-online', '—'); }
  };
  const telemetry = async () => {
    try {
      const d = await read('/api/xui-telemetry');
      const s = d.status || {};
      text('mon-xui-state', s.xray_state || 'Нет данных');
      text('mon-xui-version', s.xray_version || '—');
      const available=s._available||{};const hasCpu=available.cpu!==false&&s.cpu!=null;const hasNetwork=available.network!==false&&s.net_down_speed!=null&&s.net_up_speed!=null;
      text('mon-xui-tcp', available.tcp_count!==false&&s.tcp_count!=null ? number(s.tcp_count) : 'Нет данных');
      text('mon-xui-speed', hasNetwork ? `${bytes(s.net_down_speed)}/с / ${bytes(s.net_up_speed)}/с` : 'Нет данных');
      if (Object.keys(s).length && !d.error) {
        if(hasCpu){sample(xuiCpu,s.cpu);chart('monitor-xui-cpu-chart',[xuiCpu]);}else{text('monitor-xui-cpu-chart','Пока нет данных CPU от 3x-ui');}
        if(hasNetwork){sample(download,s.net_down_speed);sample(upload,s.net_up_speed);chart('monitor-speed-chart',[download,upload],Math.max(1,...download,...upload));text('mon-speed-scale','Максимум шкалы: '+bytes(Math.max(1,...download,...upload))+'/с');}else{text('monitor-speed-chart','Пока нет данных скорости от 3x-ui');text('mon-speed-scale','Нет данных от 3x-ui');}
      }
      text('mon-xui-fail2ban', d.fail2ban?.status || 'Нет данных');
      text('mon-xui-error', d.error || '');
      const badge = document.getElementById('mon-xui-state');
      if (badge) badge.className = 'badge ' + (s.xray_state === 'running' ? 'good' : 'warn');
      const nodes = Array.isArray(d.nodes) ? d.nodes : [];
      const target = document.getElementById('mon-xui-nodes');
      if (target) {
        target.replaceChildren();
        for (const node of nodes.slice(0, 50)) {
          const row = document.createElement('tr');
          [node.name || 'Без имени', node.address || '—', node.status || 'unknown', node.version || '—',
            bytes(node.net_down) + '/с', bytes(node.net_up) + '/с', number(node.latency_ms) + ' мс'].forEach(value => {
            const cell = document.createElement('td'); cell.textContent = String(value); row.appendChild(cell);
          });
          target.appendChild(row);
        }
      }
      const card = document.getElementById('mon-xui-nodes-card');
      if (card) card.hidden = !nodes.length;
      text('mon-xui-nodes-count', `${nodes.filter(n => ['online', 'running', 'ok', 'active'].includes(n.status)).length}/${nodes.length} онлайн`);
    } catch (e) { text('mon-xui-error', 'Телеметрия 3x-ui недоступна: ' + e.message); }
  };
  const decimal = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 1});
  const valid = value => Number.isFinite(value) && value >= 0;
  const count = value => Number.isSafeInteger(value) && value >= 0 ? decimal.format(value) : '—';
  const element = (tag, content) => {
    const el = document.createElement(tag);
    if (content !== undefined) el.textContent = content;
    return el;
  };
  const cascadeMetrics = (node, comparable) => {
    const stats = element('dl');
    const metric = (title, value, hint) => {
      const group = element('div');
      const result = element('dd', value);
      if (hint) result.appendChild(element('small', hint));
      group.append(element('dt', title), result);
      stats.appendChild(group);
    };
    const matched = comparable && Number.isSafeInteger(node.sampled) && node.sampled > 0;
    metric('Соединения', count(node.connections), 'Сопоставлено ' + (comparable ? count(node.sampled) : '—'));
    metric('Задержка RTT', valid(node.rtt_ms) ? decimal.format(node.rtt_ms) + ' мс' : '—');
    metric('Повторы TCP', matched ? count(node.retransmits) : '—', 'Сегментов ' + (matched ? count(node.segments) : '—'));
    return stats;
  };
  const sampleStamp = data => {
    const parts = [];
    if (valid(data.measured_at) && data.measured_at > 0) {
      const time = new Date(data.measured_at * 1000);
      if (Number.isFinite(time.getTime())) parts.push('Замер в ' + time.toLocaleTimeString('ru-RU'));
    }
    if (valid(data.interval_s) && data.interval_s > 0) parts.push('Интервал ' + decimal.format(data.interval_s) + ' с');
    return parts.join(' · ');
  };
  const hasReverse = node => node.reverse && typeof node.reverse === 'object' && !Array.isArray(node.reverse);
  const speedValue = value => valid(value)
    ? (value > 0 && value < 0.1 ? '<0,1' : decimal.format(value))
    : '—';
  const renderSpeed = speed => {
    const table = document.getElementById('cascade-speed-table');
    if (!table) return;
    const body = document.getElementById('cascade-speed-rows');
    const status = document.getElementById('cascade-speed-status');
    const stamp = document.getElementById('cascade-speed-stamp');
    const date = valid(speed?.measured_at) && speed.measured_at > 0 ? new Date(speed.measured_at * 1000) : null;
    const hasTime = date && Number.isFinite(date.getTime());
    const nodes = Array.isArray(speed?.nodes) ? speed.nodes.filter(n => n && typeof n === 'object' && !Array.isArray(n)) : [];
    let mode = speed?.state;
    if (!['ok', 'partial', 'off', 'stale'].includes(mode)) mode = 'unavailable';
    if (mode === 'ok' || mode === 'partial') {
      if (!hasTime || !nodes.some(n => valid(n.to_exit_mbps) || valid(n.to_moscow_mbps))) mode = 'unavailable';
      else if (nodes.some(n => !valid(n.to_exit_mbps) || !valid(n.to_moscow_mbps))) mode = 'partial';
    }
    const [badge, tone, explanation] = {
      ok: ['Замер получен', 'good', 'Мбит/с · автоматический замер раз в час'],
      partial: ['Частичные данные', 'warn', 'Мбит/с · прочерк означает, что замер в этом направлении не получен.'],
      stale: ['Отчёт устарел', 'warn', 'Последнему замеру больше часа. Проверьте расписание на сервере.'],
      unavailable: ['Нет отчёта', 'warn', 'Свежий отчёт недоступен. Проверьте службу замеров на сервере.'],
      off: ['Выключено', '', 'Настройте отдельное SSH-подключение к выходам и включите на сервере таймер fargovpn-speed.timer. Порядок действий — в файле «Обратный-канал.md» служебного комплекта.']
    }[mode];
    if (status.textContent !== badge) status.textContent = badge;
    status.className = 'badge ' + tone;
    text('cascade-speed-message', explanation);
    // Drop old values entirely if a report expires or cannot be read.
    const visible = mode === 'ok' || mode === 'partial';
    const rows = visible ? nodes.map(node => {
      const tr = element('tr');
      const name = element('th', typeof node.label === 'string' && node.label.trim() ? node.label.trim() : 'Без названия');
      name.scope = 'row';
      name.dir = 'auto';
      tr.append(name, element('td', speedValue(node.to_exit_mbps)), element('td', speedValue(node.to_moscow_mbps)));
      return tr;
    }) : [];
    body.replaceChildren(...rows);
    table.hidden = !visible;
    stamp.hidden = !hasTime || !visible && mode !== 'stale';
    stamp.textContent = stamp.hidden ? '' : 'Замер ' + date.toLocaleString('ru-RU') + ' по времени устройства';
  };
  const cascadeRow = (node, comparable) => {
    const row = element('li');
    const label = typeof node.label === 'string' && node.label.trim() ? node.label.trim() : 'Без названия';
    const name = element('strong', label);
    name.dir = 'auto';
    const heading = element('div');
    heading.append(name, element('small', 'К выходу'));
    row.append(heading, cascadeMetrics(node, comparable));
    if (hasReverse(node)) {
      const rev = node.reverse;
      const second = element('div');
      second.className = 'cascade-return';
      second.append(element('strong', 'С выхода'), element('small', sampleStamp(rev)));
      row.append(second, cascadeMetrics(rev, valid(rev.interval_s) && rev.interval_s > 0));
    }
    return row;
  };
  const renderCascades = data => {
    renderSpeed(data?.speed);
    const routes = document.getElementById('cascade-routes');
    const status = document.getElementById('cascade-status');
    const empty = document.getElementById('cascade-empty');
    const stamp = document.getElementById('cascade-stamp');
    let state = data?.state;
    if (!['ok', 'warming', 'unconfigured', 'unavailable'].includes(state) || (state === 'ok' && data.ok !== true)) state = 'unavailable';
    const nodes = data?.ok === true && ['ok', 'warming', 'unavailable'].includes(state) && Array.isArray(data.nodes)
      ? data.nodes.filter(n => n && typeof n === 'object' && !Array.isArray(n)) : [];
    const comparable = state === 'ok' && valid(data.interval_s) && data.interval_s > 0;
    // A failed local TCP probe does not invalidate fresh reports from the exits.
    const mode = state === 'unavailable' && nodes.some(hasReverse) ? 'reverse'
      : state === 'ok' && !nodes.length ? 'idle' : state;
    const [badge, tone, explanation] = {
      ok: ['Замер получен', 'good', ''],
      idle: ['Нет соединений', '', 'Пока нет открытых TCP-соединений к выходным узлам.'],
      warming: ['Первый замер', '', 'Для подсчёта повторов нужен ещё один замер. Оставьте страницу открытой.'],
      reverse: ['Только с выхода', 'warn', 'Замер на этом сервере недоступен. Показаны данные с выходных узлов.'],
      unconfigured: ['Нет настроек', '', 'Выходные узлы не заданы. Проверьте конфигурацию каскадов на сервере.'],
      unavailable: ['Нет данных', 'warn', 'Не удалось получить статистику каскадов. Панель повторит запрос автоматически.']
    }[mode];
    if (status.textContent !== badge) status.textContent = badge;
    status.className = 'badge ' + tone;
    routes.replaceChildren(...nodes.map(n => cascadeRow(n, comparable && valid(n.connections))));
    routes.hidden = !nodes.length;
    empty.textContent = explanation;
    empty.hidden = !explanation;
    const help = document.querySelector('#mon-cascades .cascade-help');
    if (help) {
      let note = document.getElementById('cascade-reverse-help');
      if (!note) {
        note = element('p');
        note.id = 'cascade-reverse-help';
        help.appendChild(note);
      }
      const withReturn = nodes.filter(hasReverse).length;
      note.textContent = withReturn === 0
        ? 'Нет данных с выхода. Для обратного направления подключите источник статистики на выходном узле отдельно.'
        : 'Строка «С выхода» показывает отдельный замер на выходном узле. У каждого направления свой интервал.'
          + (withReturn < nodes.length ? ' Для остальных узлов подключите источник статистики отдельно.' : '');
    }
    stamp.textContent = mode === 'unavailable' || mode === 'unconfigured' ? '' : sampleStamp(data);
    stamp.hidden = !stamp.textContent;
  };
  let generation = 0;
  const cascades = async token => {
    if (!document.getElementById('mon-cascades')) return;
    let result;
    try { result = await read('/api/monitoring/cascades'); }
    catch (_) { result = {state: 'unavailable'}; }
    if (token === generation && !document.hidden) renderCascades(result);
  };
  const tick = async () => {
    if (stopped || document.hidden) return;
    const token = generation;
    await Promise.allSettled([metrics(), online(), telemetry(), cascades(token)]);
    if (!stopped && token === generation) timer = setTimeout(tick, 10000);
  };
  const pause = () => {
    stopped = true;
    generation++;
    clearTimeout(timer);
    controllers.forEach(c => c.abort());
  };
  const resume = () => {
    if (stopped && !document.hidden) { stopped = false; tick(); }
  };
  window.addEventListener('pagehide', pause);
  window.addEventListener('pageshow', resume);
  document.addEventListener('visibilitychange', () => document.hidden ? pause() : resume());
  if (document.hidden) pause();
  else tick();
})();
