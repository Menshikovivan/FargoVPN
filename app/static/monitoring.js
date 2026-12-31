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
  const read = async (path, controller = new AbortController()) => {
    controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(api(path), {cache: 'no-store', credentials: 'same-origin', signal: controller.signal});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return await response.json();
    } finally { clearTimeout(timeout); controllers.delete(controller); }
  };
  // Both views consume the same hour of server measurements. Use the server
  // clock as the origin so a wrong device clock cannot erase all the points.
  const seedNode = document.getElementById('atlas-history-seed');
  const elapsed = () => globalThis.performance?.now?.() ?? Date.now();
  const started = elapsed(), now = Number(seedNode?.dataset.now)*1000 || Date.now();
  const clock = window.fvServerClock?.(now);
  const serverTime = clock?.now ?? (() => now + (elapsed() - started));
  const seedGap = Math.max(10,Number(seedNode?.dataset.interval) || 60)*1500;
  const sampleClock = stamp => {
    const ts = stamp === undefined ? serverTime() : Date.parse(stamp);
    const age = serverTime() - ts;
    return Number.isFinite(ts) && age >= -1000 && age <= 3600000 ? ts : null;
  };
  let seed = [];
  try {
    const raw = JSON.parse(seedNode?.textContent || '[]');
    if (Array.isArray(raw)) seed = raw.filter(p => Number.isSafeInteger(p?.ts) && p.ts > 0 &&
      p.ts*1000 <= now && p.ts*1000 >= now-3600000).sort((a,b)=>a.ts-b.ts)
      .filter((p,i,rows)=>p.ts !== rows[i+1]?.ts).slice(-361);
  } catch { /* Missing or old history does not prevent live sampling. */ }
  const samples = seed.map(p => ({...p, t:p.ts*1000, stored:true}));
  // The host and 3x-ui have independent sampling times and refresh periods.
  const panelSamples = samples.slice();
  let hostPoint, panelPoint, panelAge = '', panelGap = 45000;
  let hostInterrupted = false, panelInterrupted = false;
  const controllers = new Set();
  const pathData = coords => window.fvMetricPath?.(coords) ??
    coords.map(([x,y,m]) => (m?'M':'L')+x+' '+y).join('');
  // Zero baseline and a little headroom, with a hard physical limit for percentages.
  const ceilingFor = (peak, percentage = false) => {
    if (!peak) return percentage ? 5 : 1;
    const step = 10 ** Math.floor(Math.log10(peak)) / 2;
    const top = Math.ceil(peak*1.08 / step) * step;
    return percentage ? Math.min(100,Math.max(5,top)) : top;
  };
  const chart = (id, keys, maximum, tick) => {
    const el = document.getElementById(id); if (!el) return;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 800 210');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', el.closest('.chart-card')?.querySelector('h2')?.textContent || 'График метрик');
    const series = key => key === 'cpu' ? samples : panelSamples;
    const times = keys.flatMap(key => series(key).map(p=>p.t));
    if (!times.length) { el.replaceChildren(); return 0; }
    const start = Math.min(...times), span = Math.max(1,Math.max(...times)-start);
    let count = 0;
    keys.forEach((key, index) => {
      const coords = [];
      let last = null;
      series(key).forEach(p => {
        const v = p[key];
        if (!valid(v) || v > maximum) { last = null; return; }
        const gap = !last || p.breakBefore || p.t-last.t > (last.stored ? seedGap :
          key === 'cpu' ? 15000 : panelGap);
        coords.push([(p.t-start)*800/span,210-v/maximum*210,gap]);
        last = p;
      });
      count = Math.max(count,coords.length);
      const line = document.createElementNS(svg.namespaceURI, 'path');
      line.setAttribute('class', index ? 'live-line second' : 'live-line');
      line.setAttribute('data-metric',key);
      line.setAttribute('d',pathData(coords));
      svg.appendChild(line);
    });
    const axis = make('div','live-axis');
    for (const n of [maximum,maximum/2,0]) axis.append(element('span',tick(n)));
    el.replaceChildren(axis,svg);
    return count;
  };
  let stopped = false, timer;
  // One set of requests feeds both the accessible tables and the compact views.
  const emit = (kind, data) => document.dispatchEvent(new CustomEvent('fv:monitor', {detail:{kind, data}}));
  // Keep the true scale even with a large peak. Make neighboring values
  // readable independently of the vertical resolution of the SVG.
  const speedChart = document.getElementById('monitor-speed-chart');
  let scale = '';
  if (speedChart) {
    speedChart.tabIndex = 0;
    speedChart.setAttribute('aria-label','Скорость 3x-ui. Стрелки влево и вправо выбирают замер');
    speedChart.setAttribute('aria-describedby','mon-speed-scale');
    let selected;
    const reset = () => {
      selected = null;
      text('mon-speed-scale',scale);
    };
    const show = index => {
      const point = panelSamples[index];
      if (!point) return;
      selected = point;
      const rate = value => valid(value) ? bytes(value)+'/с' : '—';
      text('mon-speed-scale',new Date(point.t).toLocaleTimeString('ru-RU') +
        ' · ↓ ' + rate(point.xui_net_down_bps) + ' · ↑ ' + rate(point.xui_net_up_bps));
    };
    const pick = event => {
      if (!panelSamples.length) return;
      const {left,width} = (speedChart.querySelector('svg') || speedChart).getBoundingClientRect();
      if (!width) return;
      const first = panelSamples[0].t;
      const time = first + (event.clientX-left)/width*(panelSamples.at(-1).t-first);
      show(panelSamples.reduce((closest,p,i) =>
        Math.abs(p.t-time) < Math.abs(panelSamples[closest].t-time) ? i : closest,0));
    };
    speedChart.addEventListener('keydown',event => {
      const last = panelSamples.length-1, i = panelSamples.indexOf(selected);
      const next = {Home:0,End:last,ArrowLeft:i < 0 ? last : Math.max(0,i-1),ArrowRight:Math.min(last,i+1)}[event.key];
      if (!Number.isInteger(next)) return;
      event.preventDefault();
      show(next);
    });
    speedChart.addEventListener('pointermove',pick);
    speedChart.addEventListener('pointerdown',pick);
    speedChart.addEventListener('pointerleave',event => { if (event.pointerType === 'mouse') reset(); });
    speedChart.addEventListener('blur',reset);
  }
  const renderPlots = () => {
    const peak = Math.max(0,...panelSamples.flatMap(p=>[p.xui_net_down_bps,p.xui_net_up_bps]).filter(valid));
    const unit = 1024 ** Math.max(0, Math.min(3,Math.floor(Math.log2(peak || 1)/10)));
    const speedTop = ceilingFor(peak/unit)*unit;
    const cpuPeak = Math.max(0,...samples.map(p=>p.cpu).filter(n=>percent(n)!=null),
      ...panelSamples.map(p=>p.xui_cpu).filter(n=>percent(n)!=null));
    const cpu = chart('monitor-chart',['cpu','xui_cpu'],ceilingFor(cpuPeak,true), n=>scaleLabel.format(n)+'%');
    const measured = chart('monitor-speed-chart',['xui_net_down_bps','xui_net_up_bps'],speedTop,n=>n?bytes(n)+'/с':'0');
    const hasNetwork = panelSamples.some(p => (p.stored || (panelPoint && p === panelSamples.at(-1))) &&
      (valid(p.xui_net_down_bps) || valid(p.xui_net_up_bps)));
    const speed = hasNetwork ? measured : 0;
    scale = (speed ? 'Максимум шкалы '+bytes(speedTop)+'/с' : 'Нет данных от 3x-ui') + panelAge;
    text('mon-speed-scale',scale);
    emit('plots',{cpu,speed,stored:samples[0]?.stored});
  };
  const appendReading = (rows,point,interrupted) => {
    const last = rows.at(-1);
    if (point && (!last || point.t > last.t)) {
      rows.push({...point, breakBefore:interrupted});
      interrupted = false;
    }
    while (rows.length > 361 || rows[0]?.t < serverTime()-3600000) rows.shift();
    return !point || interrupted;
  };
  const livePlots = () => {
    hostInterrupted = appendReading(samples,hostPoint,hostInterrupted);
    panelInterrupted = appendReading(panelSamples,panelPoint,panelInterrupted);
    renderPlots();
    const reading = v => valid(percent(v)) ? decimal.format(v) + '%' : '—';
    text('mon-cpu-server', 'Сервер ' + reading(hostPoint?.cpu));
    text('mon-cpu-xui', '3x-ui ' + reading(panelPoint?.xui_cpu));
  };
  const current = token => !stopped && !document.hidden && token === generation;
  const metrics = async token => {
    try {
      const d = await read('/api/metrics');
      if (!current(token)) return;
      if (d.ok !== false) clock?.sync(d.response_at);
      const t = sampleClock(d.sampled_at);
      if (t == null || d.ok === false) throw new Error('Нет свежих метрик');
      hostPoint = {t, cpu:d.cpu};
      const networkTime = sampleClock(d.network_sampled_at === undefined ? d.sampled_at : d.network_sampled_at);
      if (networkTime == null) Object.assign(d,{net_up:'—',net_down:'—',net_up_bps:null,net_down_bps:null});
      ['cpu', 'ram', 'swap', 'disk'].forEach(key => text('mon-' + key, Math.round(number(d[key])) + '%'));
      text('mon-load', `Load: ${number(d.load1).toFixed(2)} / ${number(d.load5).toFixed(2)} / ${number(d.load15).toFixed(2)}`);
      text('mon-ram-hint', `${bytes(d.ram_used)} из ${bytes(d.ram_total)}`);
      text('mon-swap-hint', `${bytes(d.swap_used)} из ${bytes(d.swap_total)}`);
      text('mon-disk-hint', 'Свободно ' + bytes(d.disk_free));
      text('mon-bytes-in', d.net_down || '—');
      text('mon-bytes-out', d.net_up || '—');
      emit('metrics', {...d, hostTime:t, networkTime});
    } catch (_) {
      if (!current(token)) return;
      emit('metrics', null);
      text('mon-load', 'Метрики недоступны, повтор через 10 секунд');
    }
  };
  const online = async token => {
    try {
      const d = await read('/api/online-metrics');
      if (!current(token)) return;
      text('mon-online', d.stale ? '—' : count(d.count));
      emit('online', d);
    } catch (_) {
      if (!current(token)) return;
      emit('online', null);
      text('mon-online', '—');
    }
  };
  // CSS changes the table's display on small screens. Preserve its semantics
  // for accessibility trees that would otherwise flatten grid rows.
  const nodeTable = document.querySelector('#mon-xui-nodes-card table');
  if (nodeTable) {
    const roles = {table: 'table', thead: 'rowgroup', tbody: 'rowgroup', tr: 'row', th: 'columnheader', td: 'cell'};
    nodeTable.setAttribute('role', roles.table);
    nodeTable.querySelectorAll('thead,tbody,tr,th,td').forEach(el => el.setAttribute('role', roles[el.localName]));
    ['Приём', 'Отдача'].forEach((label, i) => nodeTable.rows[0]?.cells[i + 4]?.setAttribute('aria-label', label));
  }
  const telemetry = async token => {
    try {
      const d = await read('/api/xui-telemetry');
      if (!current(token)) return;
      if (d.ok !== false) clock?.sync(d.response_at);
      const t = sampleClock(d.sampled_at);
      const age = (sampleClock(d.response_at) ?? serverTime()) - t;
      const ttl = valid(d.cache_seconds) ? Math.max(15,d.cache_seconds) : 45;
      if (t == null || age < -1000 || age > (ttl+15)*1000) throw new Error('Снимок устарел');
      panelGap = d.sampled_at === undefined ? 15000 : Math.ceil(ttl / 10)*15000;
      panelAge = d.sampled_at === undefined ? '' : ' · Замер ' +
        new Date(t).toLocaleTimeString('ru-RU') + ' (' + Math.max(0,Math.floor(age/1000)) + ' с назад)';
      const s = d.status || {};
      text('mon-xui-state', s.xray_state || 'Нет данных');
      text('mon-xui-version', s.xray_version || '—');
      const available=s._available||{};
      const speed = v => available.network !== false && valid(v) ? v : null;
      const label = v => valid(v) ? bytes(v)+'/с' : '—';
      text('mon-xui-tcp', available.tcp_count !== false ? count(s.tcp_count) : '—');
      if (Object.keys(s).length && !d.error && d.ok !== false) {
        panelPoint = {t, xui_cpu:available.cpu !== false && valid(s.cpu) ? s.cpu : null,
          xui_net_down_bps:speed(s.net_down_speed), xui_net_up_bps:speed(s.net_up_speed)};
      }
      text('mon-xui-speed', panelPoint ? label(panelPoint.xui_net_down_bps)+' / '+label(panelPoint.xui_net_up_bps) : '—');
      text('mon-xui-fail2ban', d.fail2ban?.label || 'Нет данных');
      text('mon-xui-error', d.error || '');
      const badge = document.getElementById('mon-xui-state');
      if (badge) badge.className = 'badge ' + (s.xray_state === 'running' ? 'good' : 'warn');
      const nodes = Array.isArray(d.nodes) ? d.nodes : [];
      const target = document.getElementById('mon-xui-nodes');
      const onlineNode = n => ['online', 'running', 'ok', 'active'].includes(String(n.status).toLowerCase());
      if (target) {
        const rows = nodes.slice(0, 50).map(node => {
          const row = element('tr');
          row.setAttribute('role', 'row');
          const state = String(node.status || 'unknown');
          const badge = element('span', state);
          const down = ['offline', 'error', 'failed', 'disabled'].includes(state.toLowerCase());
          badge.className = 'badge ' + (onlineNode(node) ? 'good' : down ? 'bad' : 'warn');
          const live = onlineNode(node) && node.enabled !== false;
          for (const value of [node.name || 'Без имени', node.address || '—', badge, node.version || '—',
            live ? label(node.net_down) : '—', live ? label(node.net_up) : '—',
            live && valid(node.latency_ms) ? node.latency_ms + ' мс' : '—']) {
            const cell = element('td');
            cell.setAttribute('role', 'cell');
            if (row.cells.length === 1 && typeof value === 'string') {
              for (const part of value.split(/(?<=[.:])/)) {
                if (cell.firstChild) cell.append(element('wbr'));
                cell.append(part);
              }
            } else cell.append(value);
            row.appendChild(cell);
          }
          return row;
        });
        target.replaceChildren(...rows);
      }
      const card = document.getElementById('mon-xui-nodes-card');
      if (card) card.hidden = !nodes.length;
      text('mon-xui-nodes-count', `${nodes.filter(onlineNode).length}/${nodes.length} онлайн`);
      emit('telemetry', d);
    } catch (e) {
      if (!current(token)) return;
      panelAge = ' · Нет свежего замера';
      text('mon-xui-speed','—');
      text('mon-xui-error', 'Телеметрия 3x-ui недоступна · ' + e.message);
      emit('telemetry', null);
    }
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
    renderNodeSummary(data?.node_performance);
    history.receiveDay(data?.node_performance);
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
  // Hourly speeds and five-minute disk samples have separate clocks. The x
  // coordinate is always elapsed time, so gaps never shrink into an interval.
  const historySettings = [
    ['by', 'Беларусь'], ['lv', 'Латвия'], ['de', 'Германия'], ['disk', 'Задержка диска']
  ];
  const sampleTime = new Intl.DateTimeFormat('ru-RU', {
    day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'
  });
  const hourTick = new Intl.DateTimeFormat('ru-RU', {hour: '2-digit', minute: '2-digit'});
  const dayTick = new Intl.DateTimeFormat('ru-RU', {day: '2-digit', month: '2-digit'});
  const scaleLabel = new Intl.NumberFormat('ru-RU', {maximumSignificantDigits: 4});
  const make = (tag, cls, value) => {
    const node = element(tag, value);
    node.className = cls;
    return node;
  };
  const exits = historySettings.filter(([key]) => key !== 'disk');
  const percent = n => valid(n) && n <= 100 ? n : null;
  const mbps = bytes => valid(bytes) ? bytes / 125000 : null;
  const validTime = n => Number.isSafeInteger(n) && n > 0 && n < 8640000000000;
  const timeFor = n => validTime(n) ? sampleTime.format(n * 1000) : '—';
  const nodeValue = (n, suffix = '%') => n === null ? '—' : speedValue(n) + suffix;
  const findNode = (data, key) => Array.isArray(data?.nodes) && data.nodes.find(n => n?.key === key);
  const nodeState = value => {
    const [label, tone] = value === 'online' ? ['В сети', 'good'] :
      value === 'offline' ? ['Нет связи', 'bad'] : value === 'stale' ? ['Устарело', 'warn'] : ['Нет данных', 'warn'];
    return make('span', 'badge ' + tone, label);
  };
  function renderNodeSummary(data) {
    const anchor = document.querySelector('#mon-cascades .cascade-speed');
    if (!anchor) return;
    let panel = document.getElementById('cascade-load');
    if (!panel) {
      panel = element('section');
      panel.id = 'cascade-load';
      panel.setAttribute('aria-labelledby', 'cascade-load-title');
      anchor.append(panel);
    }
    const heading = element('h3', 'Загрузка выходов');
    heading.id = 'cascade-load-title';
    const summary = make('p', 'load-summary');
    const choice = data?.recommendation;
    const selected = exits.find(([key]) => key === choice?.key);
    const eligible = selected && findNode(data, selected[0]);
    if (eligible && eligible.status === 'online' && eligible.eligible === true) {
      summary.append(element('strong', 'Рекомендуем · ' + selected[1]));
      if (typeof choice.reason === 'string') summary.append('. ' + choice.reason);
    } else {
      summary.textContent = data ? 'Уверенной рекомендации пока нет.' : 'Сводка временно недоступна.';
    }
    const cards = make('div', 'load-grid');
    for (const [key, name] of exits) {
      const node = findNode(data, key);
      if (!node) continue;
      const online = node.status === 'online';
      const card = make('article', 'load-node');
      const head = make('div', 'cascade-head');
      head.append(element('h4', name), nodeState(node.status));
      const values = element('dl');
      const metric = (label, value) => {
        const group = element('div');
        group.append(element('dt', label), element('dd', value));
        values.append(group);
      };
      metric('CPU', online ? nodeValue(percent(node.cpu_pct)) : '—');
      metric('RAM', online ? nodeValue(percent(node.mem_pct)) : '—');
      metric('Приём', online ? nodeValue(mbps(node.net_down), '') : '—');
      metric('Отдача', online ? nodeValue(mbps(node.net_up), '') : '—');
      const health = make('div', 'load-health');
      if (online && valid(node.utilization_pct)) {
        const channel = element('span', 'Канал ' + decimal.format(node.utilization_pct) + '%');
        if (node.saturated) channel.className = 'badge warn';
        health.append(channel);
      }
      health.append(element('span', 'Стабильность ' + nodeValue(percent(node.stability_pct))),
        element('span', 'Проверок ' + count(node.samples)));
      card.append(head, values, health);
      if (node.eligible !== true && typeof node.reason === 'string') card.append(element('p', node.reason));
      if (validTime(node.ts)) {
        const stamp = element('time', 'Замер ' + timeFor(node.ts));
        stamp.dateTime = new Date(node.ts * 1000).toISOString();
        card.append(stamp);
      }
      cards.append(card);
    }
    panel.replaceChildren(heading, summary);
    if (cards.hasChildNodes()) {
      panel.append(cards, element('p', 'Приём и отдача узла в Мбит/с. Стабильность — доля успешных проверок за последние 30\u00a0минут.'));
    }
    if (typeof data?.note === 'string' && data.note) panel.append(element('p', data.note));
  }
  const hiddenSeries = new Set();
  function historyPlot(key, title, data, hours, {names, interval, points, state, selected: retainedTime}) {
    const disk = key === 'disk';
    const percentage = key === 'cpu' || key === 'ram';
    const unit = percentage ? '%' : disk ? 'мс' : 'Мбит/с';
    const end = data.generated_at, span = hours * 3600, start = end - span;
    const card = make('figure', 'history-panel');
    card.dataset.series = key;
    const heading = element('figcaption');
    heading.append(element('strong', title), element('span', unit));
    card.append(heading);
    let peak = -1;
    for (const p of points) {
      for (const v of p.values) if (v !== null) peak = Math.max(peak, v);
    }
    const note = {
      off: 'Замеры выключены', stale: 'Нет свежих замеров', unavailable: 'Данные недоступны',
      warming: 'Ожидаем первый интервал', idle: 'Нет операций', partial: 'Частичные данные'
    }[state];
    if (peak < 0) {
      card.append(make('p', 'history-empty', note || 'За этот период замеров нет'));
      return card;
    }
    const plot = make('div', 'history-plot');
    const x = t => (t - start) / span;
    const graph = make('div', 'history-graph');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 1000 100');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('aria-hidden', 'true');
    const yLabels = make('div', 'history-y');
    const xLabels = make('div', 'history-x');
    const tickFormat = hours === 24 ? hourTick : dayTick;
    for (const fraction of [0, 0.5, 1]) {
      xLabels.append(element('span', tickFormat.format((start + span * fraction) * 1000)));
    }
    const legend = make('div', 'history-legend');
    const cursor = make('div', 'history-cursor');
    const indicators = names.map((name, i) => {
      const path = document.createElementNS(svg.namespaceURI, 'path');
      svg.appendChild(path);
      const label = element('span', name), number = element('strong');
      label.append(number);
      const keyName = (disk ? 'disk' : 'node') + i;
      const button = element('button');
      button.type = 'button';
      button.append(label);
      const sync = () => {
        const hidden = hiddenSeries.has(keyName);
        path.classList.toggle('muted-series', hidden);
        button.setAttribute('aria-pressed', String(!hidden));
      };
      button.addEventListener('click', () => {
        if (hiddenSeries.has(keyName)) hiddenSeries.delete(keyName);
        else if (legend.querySelectorAll('[aria-pressed="true"]').length > 1) hiddenSeries.add(keyName);
        sync();
        redraw();
      });
      sync();
      legend.append(button);
      return {path,number,keyName};
    });
    function redraw() {
      const shown = indicators.map(({keyName}) => !hiddenSeries.has(keyName));
      let highest = 0;
      for (const p of points) {
        p.values.forEach((v,i) => { if (shown[i] && v !== null) highest = Math.max(highest,v); });
      }
      const top = ceilingFor(highest,percentage);
      yLabels.replaceChildren(...[top,top/2,0].map(n => element('span',scaleLabel.format(n)+(percentage?'%':''))));
      indicators.forEach(({path},i) => {
        if (!shown[i]) return;
        const coords = [];
        let last = null;
        for (const p of points) {
          const value = p.values[i];
          if (value === null) { last = null; continue; }
          const move = last === null || p.t-last > interval*1.5;
          coords.push([1000*x(p.t),100-100*value/top,move]);
          last = p.t;
        }
        path.setAttribute('d',pathData(coords));
      });
    }
    redraw();
    const caption = make('div', 'history-caption');
    const selected = element('time');
    caption.append(selected);
    if (note) caption.append(element('span', note));
    const format = v => v === null ? '—' : disk ? scaleLabel.format(v) : speedValue(v);
    const show = index => {
      const p = points[index];
      selected.dateTime = new Date(p.t * 1000).toISOString();
      selected.textContent = sampleTime.format(p.t * 1000);
      cursor.style.left = (100 * x(p.t)) + '%';
      const values = p.values.map((v, i) => {
        const {number} = indicators[i];
        number.textContent = format(v) + (unit === '%' && v !== null ? '%' : '');
        return names[i] + ' ' + (v === null ? 'нет данных' : format(v) + ' ' + unit);
      });
      graph.setAttribute('aria-valuenow', index);
      graph.setAttribute('aria-valuetext', [selected.textContent, ...values].join(', '));
    };
    graph.tabIndex = 0;
    graph.setAttribute('role', 'slider');
    graph.setAttribute('aria-label', title);
    graph.setAttribute('aria-valuemin', '0');
    graph.setAttribute('aria-valuemax', points.length - 1);
    graph.addEventListener('keydown', event => {
      const index = Number(graph.getAttribute('aria-valuenow'));
      const next = {Home: 0, End: points.length - 1, ArrowLeft: index - 1, ArrowRight: index + 1,
        ArrowUp: index + 1, ArrowDown: index - 1, PageUp: index + 12, PageDown: index - 12}[event.key];
      if (!Number.isInteger(next)) return;
      event.preventDefault();
      show(Math.min(points.length - 1, Math.max(0, next)));
    });
    const pick = event => {
      const box = graph.getBoundingClientRect();
      const when = start + span * (event.clientX - box.left) / box.width;
      let lo = 0, hi = points.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (points[mid].t < when) lo = mid + 1;
        else hi = mid;
      }
      show(lo && when - points[lo - 1].t < points[lo].t - when ? lo - 1 : lo);
    };
    graph.addEventListener('pointerdown', pick);
    graph.addEventListener('pointermove', pick);
    graph.addEventListener('pointerleave', event => {
      if (event.pointerType === 'mouse') show(points.length - 1);
    });
    const retained = retainedTime && points.findIndex(p => p.t === retainedTime);
    show(Number.isInteger(retained) && retained >= 0 ? retained : points.length - 1);
    graph.append(svg, cursor);
    plot.append(yLabels, graph, xLabels);
    card.append(legend, plot, caption);
    return card;
  }
  // One common axis for each metric. Bucket by the server's sampling interval,
  // keep missing measurements empty; hourly values never fill minute samples.
  function historyPanel() {
    const anchor = document.getElementById('mon-cascades');
    if (!anchor) return {update() {}, receiveDay() {}};
    const section = make('section', 'card full');
    section.id = 'mon-history';
    section.setAttribute('aria-labelledby', 'history-title');
    const head = make('div', 'history-head');
    const title = element('h2', 'История замеров');
    title.id = 'history-title';
    const tools = make('div', 'history-head history-tools');
    const grid = make('div', 'history-grid');
    const status = make('p', 'history-status');
    status.setAttribute('role', 'status');
    const detail = make('p', 'history-detail');
    const metrics = {
      speed: ['Скорость', 'Между серверами', 'Из Москвы', 'В Москву'],
      cpu: ['CPU', 'Загрузка CPU'], ram: ['RAM', 'Память'],
      network: ['Канал', 'Трафик выходов', 'Приём', 'Отдача'],
      disk: ['Диск', 'Задержка диска']
    };
    let hours = 24, mode = 'speed', next = 0, active, report, day, fingerprint;
    const direction = {speed: 0, network: 0};
    function group(name, options, value, select) {
      const row = make('div', 'history-periods');
      row.setAttribute('role', 'group');
      row.setAttribute('aria-label', name);
      for (const [v, label] of options) {
        const button = element('button', label);
        button.type = 'button';
        button.setAttribute('aria-pressed', value === v);
        button.addEventListener('click', () => {
          if (button.getAttribute('aria-pressed') === 'true') return;
          for (const b of row.children) b.setAttribute('aria-pressed', b === button);
          select(v);
        });
        row.append(button);
      }
      return row;
    }
    const display = (force = false) => {
      const disk = mode === 'disk', hourly = mode === 'speed';
      const load = !hourly && !disk;
      const data = load ? (hours === 24 ? day : report?.node_performance) : report;
      const end = data?.generated_at;
      const interval = hourly ? 3600 : data?.interval_seconds;
      const [,label,out,back] = metrics[mode];
      const incoming = direction[mode] === 1;
      const usable = validTime(end) && (!data.hours || hours === data.hours) &&
        Number.isSafeInteger(interval) && interval > 0 && (!load || Array.isArray(data.nodes));
      if (!usable) {
        grid.replaceChildren();
        detail.textContent = data === undefined ? 'Ожидаем замеры…' : 'История недоступна.';
        fingerprint = null;
        return;
      }
      const start = end - hours * 3600;
      const points = [];
      const channel = mode === 'network' || hourly;
      if (load) {
        const merged = new Map();
        exits.forEach(([key], i) => {
          const rows = findNode(data, key)?.history;
          if (!Array.isArray(rows)) return;
          for (const row of rows) {
            if (!validTime(row?.ts) || row.ts < start || row.ts > end) continue;
            const t = row.ts;
            if (!merged.has(t)) merged.set(t, exits.map(() => null));
            merged.get(t)[i] = channel ? mbps(incoming ? row.net_up : row.net_down) :
              percent(mode === 'cpu' ? row.cpu_pct : row.mem_pct);
          }
        });
        for (const [t, values] of merged) points.push({t, values});
        points.sort((a,b) => a.t - b.t);
      } else if (hourly) {
        for (const row of data.speed) {
          const t = row?.measured_at;
          if (!validTime(t) || t < start || t > end) continue;
          points.push({t, values: exits.map(([key]) => {
            const node = findNode(row, key);
            const value = incoming ? node?.to_moscow_mbps : node?.to_exit_mbps;
            return valid(value) ? value : null;
          })});
        }
      } else {
        for (const row of data.disk) {
          const t = row?.measured_at;
          if (validTime(t) && t >= start && t <= end)
            points.push({t, values: [row.write_ms, row.flush_ms].map(v => valid(v) ? v : null)});
        }
      }
      const state = load ? null : disk ? data.disk_state : data.speed_state;
      const signature = JSON.stringify([mode, hours, incoming, interval, Math.floor(end / interval), state, points]);
      if (!force && signature === fingerprint) return;
      fingerprint = signature;
      const slider = grid.querySelector('.history-graph');
      const focus = slider && document.activeElement === slider;
      const retain = slider && slider.getAttribute('aria-valuenow') !== slider.getAttribute('aria-valuemax');
      const selected = retain ? Date.parse(grid.querySelector('time').dateTime) / 1000 : null;
      const subtitle = channel ? label + ' · ' + (incoming ? back : out) : label;
      const names = disk ? ['Запись', 'Сброс (flush)'] : exits.map(([,name]) => name);
      grid.replaceChildren(historyPlot(mode, subtitle, data, hours, {points, names, interval, channel, selected, state}));
      if (focus) grid.querySelector('.history-graph')?.focus({preventScroll:true});
      const sample = interval % 3600 ? decimal.format(interval / 60) + ' мин' : interval / 3600 + ' ч';
      detail.textContent = (hourly ? 'Замер каждый час.' : 'Интервал ' + sample + '.') +
        ' Время устройства. Разрывы показывают пропуски. Выберите точку касанием или стрелками.';
    };
    const modeButtons = group('Показатель', Object.entries(metrics).map(([v, row]) => [v, row[0]]), mode, v => {
      mode = v; setDirection(); display(true);
    });
    function setDirection() {
      if (!tools.contains(modeButtons)) tools.append(modeButtons);
      if (tools.children.length > 1) tools.lastElementChild.remove();
      if (mode in direction) {
        const labels = metrics[mode];
        tools.append(group('Направление', [[0,labels[2]],[1,labels[3]]], direction[mode], v => {
          direction[mode] = v; display(true);
        }));
      }
    }
    const period = group('Период графиков', [[24,'24 ч'],[168,'7 дней'],[720,'30 дней']], hours, value => {
      active?.abort();
      active = null;
      next = 0;
      hours = value;
      report = undefined;
      status.textContent = '';
      grid.replaceChildren();
      display(true);
      update();
    });
    head.append(title, period);
    setDirection();
    section.append(head, tools, status, grid, detail);
    anchor.before(section);
    const update = async () => {
      if (stopped || document.hidden || Date.now() < next || active) return;
      const request = active = new AbortController();
      grid.setAttribute('aria-busy', 'true');
      try {
        const d = await read('/api/monitoring/history?hours=' + hours, request);
        if (active !== request || document.hidden || stopped) return;
        if (d?.ok === false || d?.hours !== hours || !validTime(d.generated_at)
            || !valid(d.interval_seconds) || d.interval_seconds === 0
            || !Array.isArray(d.speed) || !Array.isArray(d.disk)) throw new Error('history');
        report = d;
        display();
        emit('history', d);
        status.textContent = '';
        next = Date.now() + 300000;
      } catch (_) {
        if (active !== request || document.hidden || stopped) return;
        emit('history', null);
        status.textContent = 'Не удалось обновить историю. Повтор через минуту.';
        if (!report) { report = null; display(); }
        next = Date.now() + 60000;
      } finally {
        if (active === request) {
          active = null;
          grid.setAttribute('aria-busy', 'false');
        }
      }
    };
    return {update, receiveDay(data) {
      day = data || null;
      if (hours === 24 && ['cpu','ram','network'].includes(mode)) display();
    }};
  }
  const history = historyPanel();
  let generation = 0;
  const states = {
    ok: ['Версии совпадают', 'good', 'Контрольные суммы обеих копий на сервере проверены.'],
    waiting: ['По расписанию', '', 'На GitHub уже есть новые правила. Сервер проверит их по расписанию.'],
    late: ['Версия отстаёт', 'warn', 'После планового запуска прошло более 30 минут. Проверьте журнал обновления.'],
    ahead: ['Сервер опережает GitHub', 'warn', 'Возможно, GitHub пока отдаёт предыдущую версию.'],
    disabled: ['Таймер выключен', 'warn', 'Проверьте службу обновления и её расписание.'],
    running: ['Идёт обновление', '', 'Сверим версии после завершения.'],
    failed: ['Ошибка обновления', 'bad', 'Проверьте последний запуск fargo-routing.service.'],
    drift: ['Файлы расходятся', 'bad', 'Контрольные суммы серверных баз не совпали с сохранённой версией.'],
    pending: ['Замена не завершена', 'warn', 'Уточните состояние службы перед следующим запуском.'],
    corrupt: ['Нет подтверждения', 'bad', 'Не удалось прочитать или проверить установленный комплект.'],
    off: ['Нет данных', '', 'На этом сервере нет сведений об установленном комплекте FargoVPN.'],
    unknown: ['Нет расписания', 'warn', 'Не удалось получить состояние таймера.'],
    unavailable: ['GitHub недоступен', 'warn', 'Не удалось получить версию из GitHub.'],
    error: ['Сверка недоступна', 'warn', 'Не удалось прочитать результат проверки.']
  };
  const date = new Intl.DateTimeFormat('ru-RU', {timeZone: 'Asia/Yekaterinburg',
    day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
  const fmtRoute = ts => Number.isSafeInteger(ts) && ts > 0 && ts < 1e10 ? date.format(ts * 1000) : '—';
  let routeAfter = 0, checkingRoutes = false;
  const routing = async token => {
    const badge = document.getElementById('routing-badge');
    if (!badge || checkingRoutes || Date.now() < routeAfter) return;
    checkingRoutes = true;
    let data;
    try { data = await read('/api/monitoring/routing'); }
    catch (_) { data = {}; }
    finally { checkingRoutes = false; }
    if (token !== generation || document.hidden) return;
    routeAfter = Date.now() + 60000;
    const [label, tone, note] = Object.prototype.hasOwnProperty.call(states, data?.state)
      ? states[data.state] : states.error;
    badge.className = 'badge ' + tone;
    badge.textContent = label;
    const info = document.getElementById('routing-versions');
    if (info) info.hidden = data?.state === 'off';
    text('routing-local', data?.current ?? '—');
    text('routing-published', data?.published ?? '—');
    text('routing-last', fmtRoute(data?.last));
    text('routing-next', fmtRoute(data?.next));
    const checked = data?.checked ? ' Проверено ' + fmtRoute(data.checked) + ' · Екатеринбург.' : '';
    text('routing-note', note + checked);
    emit('routing', data);
  };
  const cascades = async token => {
    if (!document.getElementById('mon-cascades')) return;
    let result;
    try { result = await read('/api/monitoring/cascades'); }
    catch (_) { result = {state: 'unavailable'}; }
    if (token === generation && !document.hidden) {
      renderCascades(result);
      emit('cascades', result);
    }
  };
  const tick = async () => {
    if (stopped || document.hidden) return;
    const token = generation;
    history.update();
    void routing(token);
    hostPoint = panelPoint = null;
    await Promise.allSettled([metrics(token), online(token), telemetry(token), cascades(token)]);
    if (!stopped && token === generation) livePlots();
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
  emit('server-series',{seed,seedGap,serverTime});
  if (samples.length) renderPlots();
  if (document.hidden) pause();
  else tick();
})();
