/* Progressive layout for the server-rendered messages page. The existing
   form handlers and feed own the conversation, delivery and read position. */
(() => {
  const toolbar = document.querySelector('main .messages-toolbar');
  const main = toolbar?.closest('main');
  const form = toolbar?.querySelector('form[method="get"]');
  const header = main?.querySelector('.page-header > .actions');
  const chat = main?.querySelector('[data-message-chat]');
  const total = main?.querySelector('[data-message-dialog-count]');
  if (!form || !header || !chat || !total || main.classList.contains('atlas-chat')) return;
  if (!getComputedStyle(toolbar).getPropertyValue('--atlas-chat-ready')) return;

  const {tg_id: user, q: search, direction, message_kind: kind, per_page: size} = form.elements;
  if (!user || !search || !direction || !kind || !size || !search.closest('label')) return;
  const target = new URL(form.action);
  const links = Array.from(header.querySelectorAll('a[href]')).filter(a => a.pathname === target.pathname);
  const mobile = matchMedia('(max-width: 900px)');
  if (!mobile.addEventListener) return;
  const selected = Number(user.value) > 0 && Number(user.value) === Number(new URLSearchParams(location.search).get('tg_id'));

  // Reuse the server's allowed values, labels and selection. If the markup
  // changes, leave the original links and GET form available.
  function control(input, caption, items) {
    const label = document.createElement('label');
    label.textContent = caption;
    const select = document.createElement('select');
    select.name = input.name;
    for (const link of items) {
      const value = new URL(link.href).searchParams.get(input.name);
      if (!value) return null;
      select.add(new Option(link.textContent, value, value === input.value, value === input.value));
    }
    label.append(select);
    return select.value === input.value ? label : null;
  }
  if (links.length !== 7) return;
  const directions = control(direction, 'Направление', links.slice(0, 4));
  const types = control(kind, 'Тип сообщения', links.slice(4));
  if (!directions || !types) return;

  const bar = document.createElement('div');
  bar.className = 'atlas-chat-tools';
  const back = document.createElement('a');
  back.className = 'atlas-chat-back';
  const listUrl = new URL(target);
  for (const [input, initial] of [[search, ''], [direction, 'all'], [kind, 'all'], [size, '50']]) {
    if (input.value !== initial) listUrl.searchParams.set(input.name, input.value);
  }
  back.href = listUrl.href;
  function refreshCount() { back.textContent = 'К диалогам · ' + total.textContent; }
  refreshCount();
  new MutationObserver(refreshCount).observe(total, {childList: true, characterData: true, subtree: true});

  const filters = document.createElement('details');
  const summary = document.createElement('summary');
  const filtered = search.value || direction.value !== 'all' || kind.value !== 'all';
  summary.textContent = filtered ? 'Фильтры •' : 'Фильтры';
  if (filtered) summary.setAttribute('aria-label', 'Фильтры применены');
  filters.append(summary);
  const reset = document.createElement('a');
  target.searchParams.set(user.name, user.value);
  reset.href = target.href;
  reset.className = 'button secondary small';
  reset.textContent = 'Сбросить';
  const syncTools = () => { filters.open = !mobile.matches; };
  syncTools();
  mobile.addEventListener('change', syncTools);

  direction.remove();
  kind.remove();
  search.closest('label').after(directions, types);
  form.append(reset);
  toolbar.before(bar);
  bar.append(back, filters);
  filters.append(toolbar);
  main.classList.add('atlas-chat', selected ? 'atlas-thread' : 'atlas-dialogs');

  // Retain the native file picker and clear its visible caption only after
  // the existing handler has reset the form following a successful send.
  const file = main.querySelector('#messages-compose-form .chat-attachment input[type="file"]');
  const caption = file?.closest('label')?.querySelector('span');
  if (file && caption) {
    const initial = caption.textContent;
    function showFile() {
      caption.textContent = file.files[0]?.name || initial;
      caption.title = caption.textContent;
    }
    file.addEventListener('change', showFile);
    file.form.addEventListener('reset', () => queueMicrotask(showFile));
    showFile();
  }
})();
