(() => {
  'use strict';
  const chat = document.querySelector('[data-message-chat]');
  const token = document.querySelector('meta[name="fargovpn-csrf-token"]')?.content;
  const root = document.querySelector('meta[name="fargovpn-canonical-path"]')?.content;
  const user = chat?.dataset.selectedTgId;
  if (!token || !root || !/^[1-9]\d*$/.test(user || '')) return;
  const choices = [
    ['👍','Отлично'], ['❤','Сердце'], ['🔥','Огонь'], ['😁','Улыбка'],
    ['👏','Браво'], ['🎉','Поздравляю'], ['🤔','Думаю'], ['🙏','Спасибо']
  ];
  const panel = document.createElement('div');
  panel.className = 'fv-react-pop';
  panel.id = 'fv-react-menu';
  panel.hidden = true;
  panel.setAttribute('role','group');
  panel.setAttribute('aria-label','Реакция от имени бота');
  const label = document.createElement('div');
  label.className = 'fv-react-title';
  label.textContent = 'От имени бота';
  panel.append(label);
  const buttons = [];
  for (const [value,name] of [...choices, ['', 'Убрать реакцию']]) {
    const button = document.createElement('button');
    button.type = 'button';
    button.title = name;
    button.setAttribute('aria-label', name);
    button.dataset.value = value;
    button.textContent = value === '❤' ? '❤️' : value || name;
    button.addEventListener('click', () => submit(value));
    buttons.push(button);
    panel.append(button);
  }
  const status = document.createElement('div');
  status.className = 'fv-react-notice';
  status.setAttribute('role', 'status');
  status.hidden = true;
  document.body.append(panel, status);
  let current = null, timer;
  function notice(text) {
    clearTimeout(timer);
    status.textContent = text;
    status.hidden = false;
    timer = setTimeout(() => {status.hidden = true}, 5000);
  }
  function close(focus = false) {
    if (!current) return;
    panel.hidden = true;
    const prev = current;
    current = null;
    prev.setAttribute('aria-expanded','false');
    if (focus) prev.focus({preventScroll:true});
  }
  function place() {
    if (!current?.isConnected) return close();
    const box = current.getBoundingClientRect();
    const roomAbove = box.top > panel.offsetHeight + 10;
    const y = roomAbove ? box.top - panel.offsetHeight - 5 : box.bottom + 5;
    panel.style.left = Math.max(6, Math.min(box.left, innerWidth - panel.offsetWidth - 8)) + 'px';
    panel.style.top = Math.max(6, Math.min(y, innerHeight - panel.offsetHeight - 8)) + 'px';
  }
  function open(button) {
    if (current === button) return close(true);
    close();
    current = button;
    button.setAttribute('aria-expanded','true');
    const chosen = button.closest('[data-event-id]').dataset.botReaction;
    for (const b of buttons) {
      b.hidden = !b.dataset.value && !chosen;
      b.setAttribute('aria-pressed',String(!!chosen && b.dataset.value === chosen));
    }
    panel.hidden = false;
    place();
    (buttons.find(b => b.dataset.value === chosen && !b.hidden) || buttons[0]).focus({preventScroll:true});
  }

  function draw(trigger, value) {
    trigger.classList.toggle('has-reaction', !!value);
    const label = value ? 'Реакция бота ' + value + '. Изменить или убрать' : 'Поставить реакцию от бота';
    trigger.setAttribute('aria-label', label);
    trigger.title = label;
    if (value) trigger.textContent = value;
    else trigger.innerHTML = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 14q4 5 8 0M9 9v.5M15 9v.5"/></svg>';
  }
  async function submit(value) {
    if (!current || current.disabled) return;
    const trigger = current;
    const row = trigger.closest('[data-event-id]');
    const id = row.dataset.eventId;
    if (!/^[1-9]\d*$/.test(id)) return;
    close(true);
    const group = row.dataset.reactionGroup;
    const rows = [...chat.querySelectorAll('.in[data-bot-reaction]')].filter(n => n===row || (group && n.dataset.reactionGroup===group));
    for (const n of rows) {
      const t = n.querySelector('.fv-react-toggle');
      if (t) t.disabled = true;
    }
    const controller = new AbortController();
    const timeout = setTimeout(()=>controller.abort(), 15000);
    try {
      const path = root.replace(/\/$/,'') + '/api/users/' + user + '/events/' + id + '/reaction';
      if (new URL(path,location.href).origin !== location.origin) throw new Error();
      const response = await fetch(path, {
        method: 'POST', credentials:'same-origin', cache:'no-store', redirect:'error',
        signal:controller.signal, headers:{'X-CSRF-Token':token, Accept:'application/json'},
        body:new URLSearchParams({emoji:value}),
      });
      const result = await response.json();
      if (!response.ok || result?.ok !== true || result.reaction !== value) {
        const description = String(result?.detail || '');
        notice((typeof result?.detail === 'string' && description.length < 200 && description)
          || 'Реакция не подтверждена. Попробуйте ещё раз.');
        return;
      }
      for (const n of rows) {
        n.dataset.botReaction = value;
        const t = n.querySelector('.fv-react-toggle');
        if (t) draw(t,value);
      }
    } catch {
      notice('Нет подтверждения от сервера. Повторите выбор реакции.');
    } finally {
      clearTimeout(timeout);
      for (const n of rows) {
        const t = n.querySelector('.fv-react-toggle');
        if (t) t.disabled = false;
      }
    }
  }
  function decorate(el) {
    if (!el.matches?.('.chat-message.in[data-bot-reaction][data-event-id]') || el.querySelector('.fv-react-toggle')) return;
    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'fv-react-toggle icon-only';
    trigger.setAttribute('aria-expanded','false');
    trigger.setAttribute('aria-controls',panel.id);
    draw(trigger, el.dataset.botReaction);
    trigger.addEventListener('click', () => open(trigger));
    el.append(trigger);
  }
  function hydrate() {
    const bottom = chat.scrollHeight-chat.scrollTop-chat.clientHeight < 64;
    chat.querySelectorAll('.in[data-bot-reaction]').forEach(decorate);
    if (bottom) chat.scrollTop = chat.scrollHeight;
  }
  hydrate();
  new MutationObserver(list=>{
    for (const record of list) record.addedNodes.forEach(decorate);
    if (current && !current.isConnected) close();
  }).observe(chat,{childList:true});

  document.addEventListener('keydown', e => {
    if (!current) return;
    if (e.key === 'Escape') { e.preventDefault(); close(true); return; }
    const step = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-4, ArrowDown:4}[e.key];
    if (!step || !panel.contains(e.target)) return;
    const visible = buttons.filter(b => !b.hidden);
    e.preventDefault();
    visible[(visible.indexOf(e.target)+step+visible.length)%visible.length].focus({preventScroll:true});
  });
  for (const type of ['pointerdown','focusin']) document.addEventListener(type, ev => {
    if (current && !panel.contains(ev.target) && !current.contains(ev.target)) close();
  });
  chat.addEventListener('scroll', () => close(), {passive:true});
  window.addEventListener('resize', () => {if(current)place()});
  window.addEventListener('scroll', () => {if(current)place()}, {passive:true});
})();
