// Progressive enhancement of monitoring.js. Its poller remains the only API client.
(() => {
  'use strict';
  const grid = document.querySelector('main .monitoring-grid');
  if (!grid) return;
  const get = id => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (label, cls) => {
    const node = el('button', cls, label);
    node.type = 'button';
    return node;
  };
  const clean = value => typeof value === 'string' ? value.trim() : '';
  const array = value => Array.isArray(value) ? value.filter(v => v && typeof v === 'object') : [];
  const valid = value => Number.isFinite(value) && value >= 0;
  const percent = value => valid(value) && value <= 100 ? value : null;
  const count = value => valid(value) && Number.isSafeInteger(value) ? value : null;
  const stamp = value => count(value) && value < 8640000000000;
  const fmt = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 1});
  const number = (v, suffix = '') => valid(v) ? (v && v < .1 ? '<0,1' : fmt.format(v)) + suffix : '—';
  const clock = t => stamp(t) ? new Date(t*1000).toLocaleTimeString('ru-RU', {hour:'2-digit', minute:'2-digit'}) : '—';
  const online = n => ['online','running','ok','active'].includes(clean(n.status).toLowerCase());
  const countries = new Map([
    ['lv', ['Латвия','Рига']], ['de', ['Германия','Берлин']], ['by', ['Беларусь','Минск']]
  ]);
  // TCP samples come with a label only. Never assign them to a node by array position.
  function identity(node) {
    const key = clean(node.key), label = clean(node.label);
    if (key) return key;
    for (const [code, names] of countries) if (names.includes(label)) return code;
    return label ? 'label:' + label : '';
  }
  function displayName(key, {tcp, speed, load}) {
    const names = countries.get(key);
    const label = clean(tcp?.label) || clean(speed?.label) || clean(load?.label);
    if (names && (!label || names.includes(label) || label === key)) return names[0];
    return label || clean(load?.key) || clean(speed?.key) || clean(tcp?.key) || 'Без названия';
  }

  // Events may arrive before the deferred scripts have all completed.
  const pending = new Map(), listeners = new Map();
  document.addEventListener('fv:monitor', event => {
    const {kind, data} = event.detail || {};
    const update = listeners.get(kind);
    if (update) update.forEach(fn=>fn(data));
    else pending.set(kind, data);
  });
  const listen = (kind, update) => {
    if (!listeners.has(kind)) listeners.set(kind,[]);
    listeners.get(kind).push(update);
    if (pending.has(kind)) update(pending.get(kind));
  };

  function tabs(header) {
    const bar = el('div','net-tabs');
    bar.setAttribute('role','tablist');
    bar.setAttribute('aria-label','Разделы мониторинга');
    const panes = ['Сводка','История','Карта','Система'].map((name,i) => {
      const pane = el('div','net-pane'), tab = button(name,'net-tab');
      pane.id = 'net-section-'+i;
      tab.id = 'net-btn-'+i;
      pane.setAttribute('role','tabpanel');
      pane.setAttribute('aria-labelledby',tab.id);
      tab.setAttribute('role','tab');
      tab.setAttribute('aria-controls',pane.id);
      tab.addEventListener('click',()=>select(i));
      tab.addEventListener('keydown',e => {
        const n = panes.length;
        const next = {Home:0, End:n-1, ArrowLeft:(i+n-1)%n, ArrowRight:(i+1)%n}[e.key];
        if (!Number.isInteger(next)) return;
        e.preventDefault();
        select(next);
        bar.children[next].focus();
      });
      bar.append(tab);
      grid.append(pane);
      return pane;
    });
    function select(index) {
      panes.forEach((pane,i) => {
        pane.hidden = i !== index;
        bar.children[i].setAttribute('aria-selected',String(index === i));
        bar.children[i].tabIndex = i === index ? 0 : -1;
      });
      requestAnimationFrame(()=>window.dispatchEvent(new Event('resize')));
    }
    header.after(bar);
    select(0);
    return {panes, speed() {
      select(1);
      get('mon-history').querySelector('.history-tools button')?.click();
      bar.children[1].focus({preventScroll:true});
    }};
  }

  // Samples use elapsed time, not their position. Missing intervals break the path.
  function spark(host, points, maxGap, title, unit = '') {
    host.replaceChildren();
    const values = points.filter(p=>valid(p.v)).map(p=>p.v);
    if (values.length < 2) {
      host.title = values.length ? 'Собираем данные' : 'Нет замеров';
      return;
    }
    const min = Math.min(...values), max = Math.max(...values);
    const [low,high] = (unit === '%' && window.fvPercentRange) ? window.fvPercentRange(min,max) : [min,max];
    const start = points[0].t, span = points[points.length-1].t - start;
    if (span <= 0) return;
    const coords = [];
    let last = null;
    for (const {t,v,gap} of points) {
      if (!valid(v)) { last = null; continue; }
      const x = 1+98*(t-start)/span, y = high === low ? 12 : 20-16*(v-low)/(high-low);
      const move = last == null || t-last > (gap || maxGap);
      coords.push([x,y,move]);
      last = t;
    }
    host.title = title+' · '+number(min)+'–'+number(max)+unit;
    if (unit === '%') host.title += ' · Шкала '+number(low)+'–'+number(high)+'%';
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    const line = document.createElementNS(svg.namespaceURI,'path');
    svg.setAttribute('viewBox','0 0 100 24');
    svg.setAttribute('preserveAspectRatio','none');
    svg.setAttribute('role','img');
    svg.setAttribute('aria-label',host.title);
    const shown = window.fvThinLine?.(coords, 1.5) ?? coords;
    line.setAttribute('d', window.fvMetricPath?.(shown) ?? coords.map(([x,y,m]) => (m?'M':'L')+x+' '+y).join(''));
    svg.append(line);
    host.append(svg);
  }

  function resources(pane, subtitle) {
    const box = el('section','fv-health'), head = el('div','fv-health-head');
    const rows = new Map();
    const {seed = [], seedGap = 90000, serverTime = Date.now} = pending.get('server-series') || {};
    head.append(el('h2','','Москва'),el('span','',seed.length ? 'За последний час' : 'С открытия · до 1 часа'));
    box.append(head);
    pane.append(box);
    function row(key, label, node) {
      node.classList.remove('card');
      node.querySelector('.label').textContent = label;
      const wave = el('span','fv-spark');
      node.append(wave);
      box.append(node);
      const network = key.startsWith('net_');
      const points = seed.map(p=>{
        const rate = p[key+'_bps'];
        const v = network ? (valid(rate) ? rate/1048576 : null) : key === 'online' ? count(p[key]) : percent(p[key]);
        return {t:p.ts*1000, v, gap:seedGap};
      });
      if (points.length) spark(wave,points,seedGap,label,network ? ' МБ/с' : key === 'online' ? '' : '%');
      let first = true;
      rows.set(key, (v,unit,now) => {
        const last = points.at(-1);
        if (last && last.t > now) return;
        if (last?.t === now) {
          if (v == null) return;
          points.pop();
        }
        points.push({v,t:now,gap:first ? seedGap : 15000});
        first = false;
        while (points.length > 361 || points[0].t < now-3600000) points.shift();
        spark(wave,points,15000,label,unit);
      });
    }
    const stats = [['cpu','CPU'],['ram','RAM'],['swap','Swap'],['disk','Диск'],['online','В сети']];
    for (const [key,label] of stats) row(key,label,get('mon-'+key).closest('.metric'));
    get('mon-online').parentNode.querySelector('.hint').textContent = 'По данным 3x-ui';
    const side = get('mon-boot').closest('.side');
    const rates = [['net_down','Приём','mon-bytes-in'],['net_up','Отдача','mon-bytes-out']];
    for (const [key,label,id] of rates) {
      const node = el('div','metric rate'), value = el('div','hint');
      const span = get(id);
      // The server-rendered initial values are cumulative counters, not rates.
      span.textContent = '—';
      value.append(span);
      node.append(el('div','label'),value);
      row(key,label,node);
    }
    const uptime = side.querySelector('.subtitle');
    uptime.firstChild.textContent = 'Без перезагрузки с ';
    box.append(uptime);
    side.remove();
    if (subtitle) get('mon-cascades').querySelector('.cascade-help')?.append(subtitle);
    listen('online',data => {
      const v = data?.stale || data?.ok === false ? null : count(data?.count);
      get('mon-online').textContent = number(v);
      rows.get('online')(v,'',serverTime());
    });
    listen('metrics',data => {
      const d = data?.ok === false ? null : data, now = d?.hostTime ?? serverTime();
      for (const [key] of stats.slice(0,4)) {
        const v = percent(d?.[key]);
        if (v == null) get('mon-'+key).textContent = '—';
        rows.get(key)(v,'%',now);
      }
      if (![d?.load1,d?.load5,d?.load15].every(valid))
        get('mon-load').textContent = d ? 'Нагрузка —' : 'Нет данных';
      for (const key of ['ram','swap']) {
        if (!valid(d?.[key+'_used']) || !valid(d?.[key+'_total'])) get('mon-'+key+'-hint').textContent = '—';
      }
      if (!valid(d?.disk_free)) get('mon-disk-hint').textContent = 'Свободно —';
      for (const [key,,id] of rates) {
        const rate = d?.[key+'_bps'];
        get(id).textContent = clean(d?.[key]) || '—';
        rows.get(key)(valid(rate) ? rate / 1048576 : null,' МБ/с',d?.networkTime ?? now);
      }
    });
  }

  function cascades(pane, openSpeed) {
    const box = get('mon-cascades'), help = box.querySelector('.cascade-help'), title = get('cascade-title');
    const original = el('div'), head = el('div','net-head'), labels = el('div','net-line net-labels');
    const list = el('div','net-list'), stampLine = el('div','net-stamp');
    const notice = el('div','net-alert'), advice = el('p','net-advice');
    const history = button('История скорости','net-history-link');
    history.addEventListener('click',openSpeed);
    // Keep monitoring.js's status/error reporting and explanations in the document.
    original.hidden = true;
    original.append(...box.children);
    head.append(title,history);
    notice.setAttribute('role','status');
    notice.textContent = 'Получаем данные…';
    for (const [label,unit] of [['Выход'],['Пинг','мс'],['Из Москвы','Мбит/с'],['В Москву','Мбит/с'],['Канал'],['TCP']]) {
      const field = el('span','',label);
      if (unit) field.append(el('small','',unit));
      labels.append(field);
    }
    const notes = el('div','net-notes');
    help.append(notes);
    box.classList.remove('card','full');
    box.classList.add('fv-linked');
    box.append(original,head,notice,labels,list,advice,stampLine,help);
    pane.append(box);
    labels.hidden = true;

    const rows = new Map();
    let hourly = [];
    function trends(face,key) {
      ['to_exit_mbps','to_moscow_mbps'].forEach((field,i) => {
        const points = hourly.map(sample => {
          const match = array(sample.nodes).filter(n=>identity(n)===key);
          return {t:sample.measured_at,v:match.length === 1 ? match[0][field] : null};
        });
        spark(face.querySelectorAll('.net-wave')[i],points,5400,'Скорость за сутки',' Мбит/с');
      });
    }
    listen('history',data => {
      if (data && data.hours !== 24) return;
      hourly = array(data?.speed).filter(s=>stamp(s.measured_at) && stamp(data.generated_at) &&
        s.measured_at <= data.generated_at && s.measured_at >= data.generated_at-86400)
        .sort((a,b)=>a.measured_at-b.measured_at).slice(-24);
      for (const [key,row] of rows) trends(row,key);
    });

    function renderRow(key, entry, report) {
      const {tcp:a = {}, speed:s = {}, load:n = {}} = entry;
      const back = a.reverse || {}, names = countries.get(key);
      const name = displayName(key,entry);
      const validForward = report.state === 'ok' && valid(report.interval_s) && report.interval_s > 0 && valid(a.connections);
      const validReturn = valid(back.interval_s) && back.interval_s > 0;
      const live = n.status === 'online';
      const capacity = live ? n.utilization_pct : null;
      const current = rows.get(key);
      const row = current || el('details','net-route');
      const face = current?.firstElementChild || el('summary','net-line');
      const specs = el('div','net-more');
      const title = el('span','net-name');
      if (names) {
        const flag = el('i','net-flag net-flag-'+key);
        flag.setAttribute('aria-hidden','true');
        title.append(flag);
      }
      title.append(el('span','',name));
      const ping = el('span','net-ping',number(a.rtt_ms));
      const cap = el('span','net-cap',number(capacity,' %'));
      const conns = el('span','net-conns',number(count(a.connections)));
      const speed = rate => {
        const cell = el('span','net-speed');
        cell.append(el('span','net-wave'),el('b','',number(rate)));
        return cell;
      };
      if (valid(capacity)) {
        const meter = el('meter');
        meter.max = 100;
        meter.value = Math.min(100,capacity);
        meter.setAttribute('aria-label','Загрузка канала в процентах');
        cap.prepend(meter);
      }
      cap.classList.toggle('net-warn',!!n.saturated);
      title.classList.toggle('net-warn',!!entry.load && !live);
      face.setAttribute('aria-label',[name,'Пинг '+number(a.rtt_ms,' мс'),'Из Москвы '+number(s.to_exit_mbps,' Мбит/с'),
        'В Москву '+number(s.to_moscow_mbps,' Мбит/с'),'Канал '+number(capacity,' %'),'TCP '+conns.textContent].join(', '));
      face.replaceChildren(title,ping,speed(s.to_exit_mbps),speed(s.to_moscow_mbps),cap,conns,el('i','net-expand'));
      trends(face,key);
      const item = (label,value,cls='') => {
        const cell = el('div',cls);
        cell.append(el('span','',label),el('b','',value));
        specs.append(cell);
      };
      const both = (v,w,unit='') => v===w ? number(v,unit) : number(v,unit)+' / '+number(w,unit);
      const matches = (node,comparable) => comparable ? count(node.sampled) : null;
      const left = matches(a,validForward), right = matches(back,validReturn);
      specs.append(el('h3','',name+' · Москва / выход'));
      item('Канал',number(capacity,' %'),'net-mobile');
      item('TCP из Москвы',conns.textContent,'net-mobile');
      if (back.connections !== a.connections) item('TCP на выходе',number(count(back.connections)));
      if (back.rtt_ms !== a.rtt_ms) item('Пинг с выхода',number(back.rtt_ms,' мс'));
      item('Сопоставлено',both(left,right));
      item('Повторы TCP',both(left ? count(a.retransmits) : null,right ? count(back.retransmits) : null));
      item('Сегменты',both(left ? count(a.segments) : null,right ? count(back.segments) : null));
      item('Интервал',both(report.interval_s,back.interval_s,' с'));
      if (stamp(back.measured_at) && back.measured_at !== report.measured_at) item('Замер с выхода',clock(back.measured_at));
      if (entry.load) {
        const state = new Map([['online','В сети'],['stale','Устарело'],['offline','Нет связи']]);
        item('Состояние',state.get(n.status) || 'Нет данных');
        item('CPU',number(live ? percent(n.cpu_pct) : null,' %'));
        item('RAM',number(live ? percent(n.mem_pct) : null,' %'));
        for (const [field,label] of [['net_down','Приём'],['net_up','Отдача']])
          item(label,number(live && valid(n[field]) ? n[field]/125000 : null,' Мбит/с'));
        item('Стабильность',number(percent(n.stability_pct),' %'));
        item('Проверок',number(count(n.samples)));
        item('Замер нагрузки',clock(n.ts));
        if (n.eligible !== true && clean(n.reason)) specs.append(el('p','',n.reason));
      }
      specs.append(el('p','','Через дробь указаны значения Москвы и выхода. Совпадающие значения показаны один раз.'));
      // Preserve keyboard focus and the user's open disclosure across polls.
      if (current) row.lastElementChild.replaceWith(specs);
      else {
        row.append(face,specs);
        rows.set(key,row);
        list.append(row);
      }
    }

    listen('cascades',data => {
      const report = data || {}, speed = report.speed || {}, load = report.node_performance || {};
      const tcpValid = report.ok === true && ['ok','warming','unavailable'].includes(report.state);
      const speedValid = ['ok','partial'].includes(speed.state) && stamp(speed.measured_at);
      const grouped = new Map();
      for (const [source,items] of [['tcp',tcpValid ? report.nodes : []],
                                     ['speed',speedValid ? speed.nodes : []],['load',load.nodes]]) {
        array(items).forEach((node,i) => {
          let key = identity(node);
          // Keep unidentified and duplicate rows separate instead of overwriting another reading.
          if (!key || grouped.get(key)?.[source]) key = source+':'+i+':'+key;
          if (!grouped.has(key)) grouped.set(key,{});
          grouped.get(key)[source] = node;
        });
      }
      for (const [key,row] of rows) {
        if (!grouped.has(key)) {row.remove(); rows.delete(key);}
      }
      for (const [key,entry] of grouped) renderRow(key,entry,report);
      labels.hidden = !rows.size;
      const alerts = [];
      const message = id => get(id)?.textContent.trim();
      if (!get('cascade-empty').hidden) alerts.push(message('cascade-empty'));
      if (!speedValid || speed.state === 'partial' || get('cascade-speed-table').hidden)
        alerts.push(message('cascade-speed-message'));
      if (!rows.size && !alerts.some(Boolean)) alerts.push('Нет данных о выходных узлах.');
      notice.textContent = alerts.filter(Boolean).join(' ');
      const chosen = load.recommendation, target = grouped.get(chosen?.key)?.load;
      const recommended = target?.eligible === true && target.status === 'online';
      advice.textContent = recommended ? 'Рекомендуем · '+displayName(chosen.key,grouped.get(chosen.key)) : '';
      const comments = [
        recommended ? clean(chosen.reason) : 'Уверенной рекомендации пока нет.',
        clean(load.note), 'Стабильность — доля успешных проверок за последние 30 минут.',
        message('cascade-stamp'),message('cascade-speed-stamp')
      ];
      notes.replaceChildren(...comments.filter(Boolean).map(t=>el('p','',t)));
      stampLine.replaceChildren();
      if (stamp(report.measured_at)) stampLine.append(el('span','','Пинг · '+clock(report.measured_at)));
      if (speedValid) stampLine.append(el('span','','Скорость · '+clock(speed.measured_at)));
      if (hourly.length > 1) stampLine.append(el('span','net-term','Линии за 24 часа'));
    });
  }

  function system(pane,indicator) {
    const health = el('section','sys-health'), fold = el('details','sys-route');
    const summary = el('summary'), name = el('span','','Маршрутизация'), version = el('span','sys-version');
    const local = get('routing-local'), published = get('routing-published');
    const state = get('mon-xui-state'), fail = get('mon-xui-fail2ban');
    const build = get('mon-xui-version'), tcp = get('mon-xui-tcp'), speed = get('mon-xui-speed');
    const error = get('mon-xui-error'), xui = grid.querySelector('div.compact-xui-card');
    const route = get('routing-status');
    name.append(version);
    summary.append(name,get('routing-badge'));
    fold.append(summary,get('routing-versions'),get('routing-note'));
    route.replaceChildren(fold);
    route.removeAttribute('aria-labelledby');
    const services = el('div','sys-services');
    for (const [label,value] of [['Xray',build],['Соединения TCP',tcp],['Fail2ban',fail]]) {
      const cell = el('div');
      cell.append(el('span','',label),value);
      services.append(cell);
    }
    fail.title = 'Служба на сервере FargoVPN';
    health.append(route,services,state,error);
    pane.append(health);
    xui.remove();
    listen('routing',data => {
      const same = data?.state !== 'off' && clean(data?.current) && data.current === data.published;
      version.textContent = same ? data.current : '';
      local.parentElement.hidden = published.parentElement.hidden = !!same;
    });

    const plots = Array.from(grid.querySelectorAll('.mon-live'));
    const chart = el('section','sys-chart'), tools = el('div','sys-tools');
    tools.setAttribute('role','group');
    tools.setAttribute('aria-label','Показатель в реальном времени');
    chart.append(tools);
    const hints = [], period = el('span','','Шаг 10 с');
    function select(index) {
      plots.forEach((plot,i)=>{
        plot.hidden = i!==index;
        tools.children[i].setAttribute('aria-pressed',String(i===index));
      });
    }
    plots.forEach((plot,i)=>{
      const tab = button(i ? 'Скорость 3x-ui' : 'CPU');
      plot.id = 'sys-view-'+i;
      tab.setAttribute('aria-controls',plot.id);
      tab.addEventListener('click',()=>select(i));
      tools.append(tab);
      plot.classList.remove('card','half');
      const hint = el('p','sys-wait','Собираем данные…');
      hints.push(hint);
      const canvas = plot.querySelector('.chart');
      canvas.before(hint);
      canvas.hidden = true;
      if (i) {
        const rate = el('div','sys-rate live-key');
        rate.append(el('span','','↓ Приём'), el('span','','↑ Отдача'),speed);
        hint.before(rate);
      }
      chart.append(plot);
    });
    function updatePlot(i,samples) {
      hints[i].textContent = samples ? 'Собираем данные…' : 'Нет данных';
      hints[i].hidden = samples >= 2;
      plots[i].querySelector('.chart').hidden = samples < 2;
    }
    listen('plots',({cpu,speed,stored})=>{
      period.textContent = stored ? 'За час · обновление 10 с' : 'Шаг 10 с';
      updatePlot(0,cpu);
      updatePlot(1,speed);
    });
    listen('telemetry',data=>{
      const s = data?.status || {}, available = s._available || {};
      const nodes = array(data?.nodes);
      const ok = data && !data.error && data.ok !== false;
      const running = ok && s.xray_state === 'running';
      const protectedHost = (data?.fail2ban?.status || data?.fail2ban?.state) === 'active';
      const network = ok && available.network !== false && (valid(s.net_down_speed) || valid(s.net_up_speed));
      if (!network) {
        speed.textContent = '—';
      }
      if (!ok || available.tcp_count === false || count(s.tcp_count) == null) tcp.textContent = '—';
      if (!ok) build.textContent = '—';
      build.classList.toggle('sys-ok',!!running);
      build.title = running ? 'Xray работает' : '';
      if (running) build.setAttribute('aria-label','Xray работает · '+build.textContent);
      else build.removeAttribute('aria-label');
      state.hidden = !!running;
      if (!ok) state.textContent = 'Нет связи с 3x-ui';
      fail.textContent = clean(data?.fail2ban?.label) || (protectedHost ? 'Активен' : 'Нет данных');
      fail.classList.toggle('sys-ok',protectedHost);
      const up = nodes.filter(online).length;
      indicator.textContent = nodes.length ? up+' из '+nodes.length+' в сети' : 'Нет данных об узлах';
      indicator.classList.toggle('net-good',!!nodes.length && up === nodes.length);
      get('mon-xui-nodes-card').hidden = !nodes.length;
      // Do not turn missing telemetry into zero speed or zero latency.
      const table = get('mon-xui-nodes');
      nodes.slice(0,50).forEach((node,i)=>{
        for (const [j,key] of ['net_down','net_up','latency_ms'].entries()) {
          const cell = table.rows[i]?.cells[4+j];
          if (cell && !valid(node[key])) cell.textContent = '—';
        }
      });
    });
    tools.append(period);
    select(0);
    const more = el('section','sys-more monitoring-grid');
    const nodeTable = get('mon-xui-nodes-card');
    nodeTable.querySelector('summary').replaceChildren('Узлы 3x-ui',get('mon-xui-nodes-count'));
    more.append(grid.querySelector('.mon-processes'),nodeTable);
    pane.append(chart,more);
  }

  function start() {
    const header = document.querySelector('main .page-header');
    if (!header || !get('mon-history') || !get('mon-cascades') || get('net-section-0')) return;
    grid.closest('main').id = 'fv-net';
    header.querySelector('h1').textContent = 'Мониторинг';
    const indicator = el('span','net-indicator','Ожидаем данные…');
    header.append(indicator);
    const {panes,speed} = tabs(header);
    system(panes[3],indicator);
    cascades(panes[0],speed);
    resources(panes[0],header.querySelector('.subtitle'));
    panes[1].append(get('mon-history'));
    pending.clear();
    document.dispatchEvent(new CustomEvent('fv:monitor-ready'));
  }
  if (document.readyState === 'complete') start();
  else document.addEventListener('DOMContentLoaded',start,{once:true});
})();
