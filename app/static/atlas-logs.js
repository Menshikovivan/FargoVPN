/* Enhance the authenticated /logs controls. logs.js owns all requests and raw output. */
(() => {
  'use strict';
  const get = name => document.getElementById('logs-' + name);
  const service = get('service'), output = get('output');
  const main = service?.closest('main'), toolbar = service?.closest('.toolbar');
  const header = main?.querySelector('.page-header');
  const live = document.getElementById('backup-live-panel');
  if (!header || !toolbar || !output || !live || document.getElementById('fvlogs')) return;
  const lines = get('lines'), level = get('level'), query = get('query');
  const refresh = get('refresh'), download = get('download'), auto = get('auto');
  const loading = get('loading'), retry = get('retry');
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  function button(text, cls) {
    const b = node('button', cls, text);
    b.type = 'button';
    return b;
  }
  function icon(path) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const line = document.createElementNS(svg.namespaceURI, 'path');
    line.setAttribute('d', path);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.append(line);
    return svg;
  }
  function action(el, text, label, path) {
    el.classList.add('lg-icon');
    el.title = label;
    el.setAttribute('aria-label', label);
    el.replaceChildren(icon(path), node('span', '', text));
  }

  // Move the existing controls, preserving all ID bindings, selected values and links.
  const root = node('section');
  root.id = 'fvlogs';
  root.setAttribute('aria-label', 'Журналы');
  header.before(root);
  root.append(header);
  if (root.nextElementSibling?.matches('p') && root.nextElementSibling.nextElementSibling === toolbar)
    root.append(root.nextElementSibling); // Optional link to holiday history.
  const actions = node('div', 'lg-icons');
  action(refresh, 'Обновить', 'Обновить журнал', 'M20 5v6h-6M4 19v-6h6M5 8a8 8 0 0114-1l1 4M4 13l1 4a8 8 0 0014-1');
  actions.append(refresh, download);
  header.append(actions);

  const controls = node('div', 'lg-controls');
  const source = service.closest('label'), check = auto.closest('label');
  source.className = 'lg-pick';
  const labels = {
    app: 'Журнал бота', bot: 'Бот · systemd', web: 'Панель · systemd',
    'github-publish': 'Публикация GitHub', 'github-launcher': 'Запуск GitHub',
    push: 'Push-уведомления', 'backup-live': 'Ход бэкапа'
  };
  for (const option of service.options) {
    option.title = option.textContent;
    if (Object.hasOwn(labels, option.value)) option.textContent = labels[option.value];
  }
  source.prepend(icon('M3 5h18v14H3zM7 10h10M7 14h6'));
  source.append(icon('m6 9 6 6 6-6'));
  check.className = 'lg-check';
  check.replaceChildren(auto, 'Авто · 2 с');
  auto.title = 'Обновлять каждые 2 секунды';
  const search = query.closest('label');
  search.className = 'lg-search';
  query.type = 'search';
  query.autocomplete = 'off';
  query.placeholder = 'Текст или ID';
  query.setAttribute('aria-label', 'Поиск по тексту или ID');
  search.prepend(icon('M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6'));
  const filters = button('Фильтры', 'lg-filter');
  filters.prepend(icon('M3 7h3m5 0h10M3 17h10m5 0h3M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0ZM18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0Z'));
  const more = node('div', 'lg-more');
  more.id = 'logs-options';
  more.hidden = true;
  filters.setAttribute('aria-controls', more.id);
  filters.setAttribute('aria-expanded', 'false');
  filters.addEventListener('click', () => {
    more.hidden = !more.hidden;
    filters.setAttribute('aria-expanded', String(!more.hidden));
  });
  const reset = button('Сбросить', 'lg-reset');
  reset.addEventListener('click', () => {
    query.value = level.value = '';
    lines.value = '300';
    refresh.click();
  });
  more.append(lines.closest('label'), level.closest('label'), reset);
  controls.append(source, check, search, filters, more);
  const feedback = node('div', 'lg-feedback');
  feedback.append(loading, retry);
  toolbar.remove();

  const surface = node('div', 'lg-surface');
  const figure = node('figure', 'lg-figure');
  const tabs = node('div', 'lg-tabs');
  tabs.setAttribute('role', 'group');
  tabs.setAttribute('aria-label', 'Быстрый выбор уровня');
  const shortcuts = [['', 'Все'], ['ERROR', 'Ошибки'], ['WARNING', 'Предупр.']];
  for (const [value, name] of shortcuts) {
    const entry = button(name);
    entry.dataset.level = value;
    if (value === 'WARNING') entry.setAttribute('aria-label', 'Предупреждения');
    entry.addEventListener('click', () => {
      level.value = value;
      level.dispatchEvent(new Event('change'));
    });
    tabs.append(entry);
  }
  const raw = button('Текст', 'lg-raw');
  raw.title = 'Показать исходный текст журнала';
  raw.setAttribute('aria-pressed', 'false');
  raw.hidden = figure.hidden = true;
  tabs.append(raw);
  const list = node('div', 'lg-events');
  const next = button('Показать ещё', 'lg-next');
  const foot = node('div', 'lg-foot');
  surface.append(figure, tabs, list, next, output);
  root.append(controls, feedback, surface, foot, live);
  const chooseView = () => {
    const rows = !raw.hidden && raw.getAttribute('aria-pressed') !== 'true';
    root.classList.toggle('lg-rows', rows);
    if (!rows) output.scrollTop = output.scrollHeight;
  };
  raw.addEventListener('click', () => {
    raw.setAttribute('aria-pressed', String(raw.getAttribute('aria-pressed') !== 'true'));
    chooseView();
  });
  function selection() {
    const isLive = service.value === 'backup-live';
    service.title = service.selectedOptions[0]?.title || '';
    root.classList.toggle('lg-live', isLive);
    const title = isLive ? 'Скачать журнал бэкапов' : 'Скачать выборку';
    action(download, isLive ? title : 'Скачать', title, 'M12 3v12m-5-5 5 5 5-5M4 15v4q0 2 2 2h12q2 0 2-2v-4');
    if (isLive) return;
    const label = 'Фильтры · ' + lines.value + ' строк · ' + (level.value || 'Все уровни');
    filters.title = label;
    filters.setAttribute('aria-label', label);
    filters.classList.toggle('lg-applied', !!level.value);
    for (const btn of tabs.querySelectorAll('[data-level]'))
      btn.setAttribute('aria-pressed', String(btn.dataset.level === level.value));
  }
  service.addEventListener('change', selection);
  level.addEventListener('change', selection);
  lines.addEventListener('change', selection);
  query.addEventListener('search', () => { if (!query.value) refresh.click(); });
  selection();

  const names = {INFO:'Информация', ERROR:'Ошибка', WARNING:'Внимание', DEBUG:'Отладка', CRITICAL:'Критично'};
  // Count only timestamps printed by the logger. UTC arithmetic here preserves
  // wall-clock labels even when the browser and the server are in different zones.
  const prefix = /^\[?(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:[,.]\d+)?\]?(?:\s+-)?\s+/;
  const severity = /^\[?(INFO|ERROR|WARNING|DEBUG|CRITICAL)\]?(?:\s+-\s+|:\s*|\s+|$)/;
  function parseLine(text) {
    const stamp = prefix.exec(text);
    const tail = stamp ? text.slice(stamp[0].length) : text;
    const tag = severity.exec(tail);
    let minute = null;
    if (stamp) {
      const wall = stamp[1] + 'T' + stamp[2];
      const time = Date.parse(wall + 'Z');
      if (Number.isFinite(time) && new Date(time).toISOString().startsWith(wall))
        minute = Math.floor(time / 60000);
    }
    return {text, minute, clock: stamp?.[2], tag: tag?.[1], title: tag ? tail.slice(tag[0].length) : tail};
  }
  function plot(items) {
    figure.hidden = true;
    const times = items.filter(row => row.minute !== null);
    if (times.length < 2) return;
    const end = times.reduce((last, row) => Math.max(last, row.minute), -Infinity);
    const start = end - 59;
    const bins = Array.from({length:60}, () => ({total:0, ERROR:0, WARNING:0, other:0}));
    for (const row of times) {
      if (row.minute < start) continue;
      const bin = bins[row.minute - start];
      bin.total++;
      const key = row.tag === 'WARNING' ? 'WARNING' : ['ERROR', 'CRITICAL'].includes(row.tag) ? 'ERROR' : 'other';
      bin[key]++;
    }
    if (bins.filter(b => b.total).length < 2) return;
    const maximum = Math.max(...bins.map(b => b.total));
    const format = m => new Date(m * 60000).toISOString().slice(11,16);
    const date = new Date(end * 60000).toISOString().slice(0,10).split('-').reverse().join('.');
    const caption = node('figcaption', '', 'Строки по минутам');
    caption.append(node('span', '', date + ' · ' + format(start) + '–' + format(end)));
    const bars = node('div', 'lg-plot');
    bars.setAttribute('role', 'img');
    bars.setAttribute('aria-label', 'За 60 минут до последней записи. Пик за минуту — ' + maximum);
    bins.forEach((bin, i) => {
      const bar = node('span');
      bar.style.height = bin.total / maximum * 100 + '%';
      bar.title = format(start + i) + ' · строк ' + bin.total + ' · ошибок ' + bin.ERROR + ' · предупреждений ' + bin.WARNING;
      for (const key of ['ERROR', 'WARNING', 'other']) {
        if (!bin[key]) continue;
        const segment = node('i');
        segment.dataset.level = key;
        segment.style.flexGrow = String(bin[key]);
        bar.append(segment);
      }
      bars.append(bar);
    });
    figure.replaceChildren(caption, bars);
    figure.hidden = false;
  }

  let rows = [], visible = 0, signature = '', previous = '';
  function appendRows(limit, expanded = new Set()) {
    const fragment = document.createDocumentFragment();
    for (; visible < Math.min(rows.length, limit); visible++) {
      const row = rows[visible], details = node('details');
      const summary = node('summary');
      if (row.clock) summary.append(node('time', '', row.clock));
      if (row.tag) {
        const tag = node('em', '', names[row.tag]);
        tag.dataset.level = row.tag;
        summary.append(tag);
      }
      const title = row.title || row.text;
      summary.append(node('strong', '', title.length > 200 ? title.slice(0,200) + '…' : title),
                     icon('m9 6 6 6-6 6'));
      details.append(summary, node('pre', '', row.text));
      details.open = expanded.has(row.text);
      fragment.append(details);
    }
    list.append(fragment);
    next.hidden = visible >= rows.length;
  }
  next.addEventListener('click', () => appendRows(visible + 100));
  output.addEventListener('logs:read', event => {
    const data = event.detail;
    selection();
    const text = data?.status === 'ok' ? String(data.text || '') : '';
    const key = JSON.stringify([service.value, data?.lines, data?.level, data?.q]);
    if (text === previous && key === signature) return;
    const same = key === signature;
    const expanded = new Set(same ? Array.from(list.querySelectorAll('details[open] pre'), n => n.textContent) : []);
    const limit = same ? Math.max(100, visible) : 100;
    signature = key;
    previous = text;
    rows = text.split(/\r?\n/).filter(line => line.trim()).map(parseLine).reverse();
    const structured = rows.some(item => item.clock || item.tag);
    const shortcuts = tabs.querySelectorAll('[data-level]');
    for (const btn of shortcuts) {
      btn.querySelector('span')?.remove();
      if (!structured || level.value) continue;
      const tag = btn.dataset.level;
      const count = tag ? rows.filter(r => r.tag === tag).length : rows.length;
      btn.append(node('span', '', count));
    }
    raw.hidden = !structured;
    list.replaceChildren();
    visible = 0;
    if (structured) appendRows(limit, expanded);
    plot(rows);
    foot.textContent = text ? [data.source, data.detail, data.truncated ? 'Выборка ограничена по размеру.' : ''].filter(Boolean).join(' · ') : '';
    chooseView();
  });
})();
