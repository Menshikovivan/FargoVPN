/* The dashboard's existing poller is the only source of new measurements. */
(() => {
  'use strict';
  const get = id => document.getElementById(id);
  const box = document.querySelector('.server-resources-main .resource-box.network');
  if (!box || get('dashboard-traffic')) return;
  const seed = get('atlas-history-seed');
  const interval = Math.max(10, Number(seed?.dataset.interval) || 60);
  const now = Number(seed?.dataset.now) || Date.now() / 1000;
  const elapsed = () => globalThis.performance?.now?.() ?? Date.now();
  const started = elapsed();
  const clock = window.fvServerClock?.(now * 1000);
  const serverTime = () => clock ? clock.now()/1000 : now + (elapsed() - started) / 1000;
  const rates = [['net_down_bps', '#6be8ca'], ['net_up_bps', '#85b3ff']];
  const resources = ['cpu', 'ram', 'disk'].map(key => {
    const bar = get('dash-' + key + '-main-bar')?.closest('.resource-bar');
    if (!bar) return null;
    const wave = document.createElement('span');
    wave.className = 'fv-spark';
    wave.hidden = true;
    bar.after(wave);
    const label = bar.parentElement.querySelector('.resource-box-head span')?.textContent || key;
    return {key, label, bar, wave};
  }).filter(Boolean);

  const chart = document.createElement('div');
  chart.id = 'dashboard-traffic';
  box.append(chart);
  const uploadLabel = get('dash-net-up-main')?.parentElement.querySelector('dt');
  if (uploadLabel) uploadLabel.textContent = 'Отдача';
  const fmt = new Intl.NumberFormat('ru-RU', {maximumFractionDigits:2});
  const time = (ts, seconds = false) => new Date(ts * 1000).toLocaleTimeString('ru-RU', {
    hour:'2-digit', minute:'2-digit', ...(seconds ? {second:'2-digit'} : {})
  });
  const units = ['Б/с','КБ/с','МБ/с','ГБ/с','ТБ/с','ПБ/с'];
  const unit = n => n < 1024 ? 0 : Math.min(units.length - 1, Math.floor(Math.log2(n) / 10));
  const rate = value => {
    if (value === null) return 'нет замера';
    const scale = unit(value);
    return (value > 0 && value < .01 ? '<0,01' : fmt.format(value / 1024 ** scale)) + ' ' + units[scale];
  };
  function svg(name, attributes = {}) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', name);
    for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, value);
    return el;
  }

  const points = [];
  let interrupted = false;
  function collect(source, ts, live) {
    const last = points.at(-1);
    if (!Number.isFinite(ts) || ts <= 0 || ts >= 8640000000000 || (last && last.ts > ts)) return;
    if (last?.ts === ts) points.pop();
    const previous = points.at(-1);
    // Stored samples follow the server setting. The open page polls every 3 s.
    const expected = previous?.live ? 3 : interval;
    const gap = interrupted || (previous && ts - previous.ts > expected * 1.5);
    const item = {ts, live, gap};
    for (const key of ['cpu', 'ram', 'disk', 'net_down_bps', 'net_up_bps']) {
      const n = source[key];
      const max = key.startsWith('net_') ? Number.MAX_SAFE_INTEGER : 100;
      item[key] = Number.isFinite(n) && n >= 0 && n <= max ? n :
        (last?.ts === ts && !last.live ? last[key] : null);
    }
    points.push(item);
    interrupted = false;
    while (points[0].ts < ts - 3600 || points.length > 1600) points.shift();
  }
  try {
    const history = JSON.parse(seed?.textContent || '[]');
    // Both the seed and subsequent samples use the server clock.
    if (Array.isArray(history)) {
      for (const row of history) {
        if (row?.ts >= now - 3600 && row.ts <= now) collect(row, row.ts, false);
      }
    }
  } catch { /* An absent or damaged seed does not prevent subsequent live updates. */ }

  // Time, not sample index, determines horizontal position.
  const fraction = ts => (ts - points[0].ts) / (points.at(-1).ts - points[0].ts);
  function trace(key, color, x, y, width) {
    const line = [];
    let pen = false;
    for (const point of points) {
      if (point[key] === null) { pen = false; continue; }
      const move = !pen || point.gap;
      line.push([x(point.ts),y(point[key]),move]);
      pen = true;
    }
    const shown = window.fvThinLine?.(line, key.startsWith('net_') ? 4 : 1.5) ?? line;
    const path = window.fvMetricPath?.(shown) ?? line.map(([x,y,m]) => (m?'M':'L')+x+' '+y).join('');
    return svg('path', {d:path, 'data-metric':key, fill:'none', stroke:color,
      'stroke-linecap':'round', 'stroke-linejoin':'round', 'stroke-width':width,
      'vector-effect':'non-scaling-stroke'});
  }
  function mini({key, label, bar, wave}) {
    const values = points.map(p => p[key]).filter(Number.isFinite);
    bar.hidden = values.length >= 2;
    wave.hidden = !bar.hidden;
    if (wave.hidden) { wave.replaceChildren(); return; }
    const min = Math.min(...values), max = Math.max(...values);
    const x = t => 1 + 98 * fraction(t);
    const [low,high] = window.fvPercentRange?.(min,max) ?? [min,max];
    const y = n => high === low ? 10 : 18 - 16 * (n - low) / (high - low);
    wave.title = label + ' · ' + time(points[0].ts) + '–' + time(points.at(-1).ts) +
      ' · ' + fmt.format(min) + '–' + fmt.format(max) + '%' +
      ' · Шкала ' + fmt.format(low) + '–' + fmt.format(high) + '%';
    const canvas = svg('svg', {viewBox:'0 0 100 20', preserveAspectRatio:'none',
      role:'img', 'aria-label':wave.title});
    canvas.append(trace(key, '#88b7dc', x, y, 1.5));
    wave.replaceChildren(canvas);
  }

  const plot = svg('svg', {'aria-hidden':'true'});
  const axis = document.createElement('div'), tip = document.createElement('div');
  axis.className = 'axis';
  tip.className = 'readout';
  axis.setAttribute('aria-hidden', 'true');
  tip.setAttribute('aria-hidden', 'true');
  const cursor = svg('line', {y1:10, y2:'95%', stroke:'#a9c1d6', opacity:.65});
  let selected = null, left = 0, span = 0, yRate;
  const xRate = ts => left + span * fraction(ts);
  function highlight(index) {
    const point = points[index];
    const x = xRate(point.ts);
    cursor.style.display = selected === null ? 'none' : '';
    cursor.setAttribute('x1',x);
    cursor.setAttribute('x2',x);
    const values = [time(point.ts, true), 'Приём ' + rate(point.net_down_bps), 'Отдача ' + rate(point.net_up_bps)];
    chart.setAttribute('aria-valuenow', index);
    chart.setAttribute('aria-valuetext', values.join(' · '));
    tip.hidden = selected === null;
    if (!tip.hidden) {
      tip.style.right = x < chart.clientWidth / 2 ? '4px' : 'auto';
      tip.style.left = x < chart.clientWidth / 2 ? 'auto' : '4px';
      tip.replaceChildren(values[0], document.createElement('br'), values[1], document.createElement('br'), values[2]);
    }
  }
  function draw() {
    const measurements = points.filter(p => rates.some(([key]) => p[key] !== null));
    if (measurements.length < 2) {
      selected = null;
      chart.replaceChildren();
      for (const attr of ['role','tabindex','aria-label','aria-valuemin','aria-valuemax','aria-valuenow','aria-valuetext'])
        chart.removeAttribute(attr);
      const note = document.createElement('small');
      note.className = 'muted';
      note.textContent = 'Для графика нужны два замера сети.';
      chart.append(note);
      chart.style.cursor = 'auto';
      return;
    }
    if (!plot.isConnected) chart.replaceChildren(plot, axis, tip);
    chart.style.cursor = '';
    chart.tabIndex = 0;
    chart.setAttribute('role','slider');
    chart.setAttribute('aria-label','Скорость сети по времени устройства. Выбор замера стрелками');
    chart.setAttribute('aria-valuemin','0');
    chart.setAttribute('aria-valuemax',points.length - 1);
    const width = chart.clientWidth, height = plot.clientHeight || 124;
    const peak = Math.max(...measurements.flatMap(p => rates.map(([key]) => p[key] ?? 0)));
    const scale = unit(peak);
    const step = 1024 ** scale;
    const max = Math.max(1, Math.ceil(peak / step * 10) / 10) * step;
    const label = n => fmt.format(n / step) + ' ' + units[scale];
    left = 4 + 7 * label(max).length;
    span = Math.max(1, width - left - 5);
    yRate = value => height - 8 - value * (height - 18) / max;
    plot.replaceChildren();
    for (const n of [0, max / 2, max]) {
      const y = yRate(n);
      const tick = svg('text', {x:0, y:y+4, fill:'#a9c1d6', 'font-size':11});
      tick.textContent = n ? label(n) : '0';
      plot.append(tick, svg('path', {d:'M'+left+' '+y+'h'+span, stroke:'#223548'}));
    }
    for (const [key, color] of rates) plot.append(trace(key, color, xRate, yRate, 2));
    plot.append(cursor);
    const first = points[0].ts, duration = points.at(-1).ts - first;
    const seconds = duration < 300;
    const ticks = span < 340 || seconds ? 2 : 4;
    axis.style.marginLeft = Math.max(0, left - (seconds ? 25 : 16)) + 'px';
    axis.replaceChildren();
    for (let i=0; i<=ticks; i++) {
      const tick = document.createElement('span');
      tick.textContent = time(first + duration * i / ticks, seconds);
      axis.append(tick);
    }
    let index = points.findIndex(p => p.ts === selected);
    if (index < 0) { selected = null; index = points.length - 1; }
    highlight(index);
  }
  function select(index) {
    if (!plot.isConnected) return;
    const i = Math.max(0, Math.min(points.length - 1, index));
    selected = points[i].ts;
    highlight(i);
  }
  function pick(event) {
    if (!plot.isConnected) return;
    const offset = event.clientX - chart.getBoundingClientRect().left;
    let nearest = 0;
    for (let i=1; i<points.length; i++) {
      if (Math.abs(xRate(points[i].ts) - offset) < Math.abs(xRate(points[nearest].ts) - offset)) nearest = i;
    }
    if (points[nearest].ts !== selected) select(nearest);
  }
  function reset() {
    selected = null;
    if (plot.isConnected) highlight(points.length - 1);
  }
  chart.addEventListener('keydown', event => {
    const index = Number(chart.getAttribute('aria-valuenow'));
    const next = {Home:0, End:points.length-1, ArrowLeft:index-1, ArrowDown:index-1,
      ArrowRight:index+1, ArrowUp:index+1, PageUp:index+10, PageDown:index-10}[event.key];
    if (!Number.isInteger(next)) return;
    event.preventDefault();
    select(next);
  });
  chart.addEventListener('pointermove', pick);
  chart.addEventListener('pointerdown', pick);
  chart.addEventListener('pointerleave', event => { if (event.pointerType === 'mouse') reset(); });
  chart.addEventListener('blur', reset);
  const render = () => { resources.forEach(mini); draw(); };
  document.addEventListener('fv:dashboard', event => {
    const data = event.detail;
    if (data && data.ok !== false) clock?.sync(data.response_at);
    const ts = Date.parse(data?.network_sampled_at ?? data?.sampled_at) / 1000;
    const age = serverTime() - ts;
    // The seed clock is rounded to a second. Ignore invalid and future replies
    // before they can evict an entire hour or block subsequent valid samples.
    if (!Number.isFinite(ts) || age < -1 || age > 3600 || data?.ok === false) {
      interrupted = true;
      return;
    }
    if (points.at(-1)?.live && ts <= points.at(-1).ts) return;
    collect(data.network_sampled_at === null ?
      {...data, net_down_bps:null, net_up_bps:null} : data, ts, true);
    render();
  });
  render();
  if (typeof ResizeObserver === 'function') new ResizeObserver(draw).observe(chart);
  else window.addEventListener('resize', draw);
})();
