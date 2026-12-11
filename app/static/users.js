(function () {
  'use strict';
  const form = document.querySelector('[data-user-filter-form]');
  const list = document.querySelector('.user-list');
  const pager = document.querySelector('[data-user-pagination]');
  if (!form || !list || !pager) return;

  const compact = window.matchMedia('(max-width: 700px)');
  const setTools = () => document.querySelectorAll('details.user-tools').forEach(section => {
    section.open = !compact.matches;
  });
  setTools();
  compact.addEventListener('change', setTools);

  const search = form.querySelector('#user-filter-search');
  const status = form.querySelector('[data-filter-status]');
  const sort = form.querySelector('[data-filter-sort]');
  const order = form.querySelector('[data-filter-order]');
  const previous = pager.querySelector('[data-page-prev]');
  const next = pager.querySelector('[data-page-next]');
  const pageLabel = pager.querySelector('[data-page-label]');
  const visibleCount = document.getElementById('users-visible-count');
  const totalCount = document.getElementById('users-total-count');
  const rows = Array.from(list.querySelectorAll('.user-row'));
  const pageSize = Number(pager.dataset.pageSize) || 50;
  const keys = {
    remaining: 'userRemaining', last_online: 'userLastOnline', traffic: 'userTraffic',
    quota: 'userQuota', name: 'userName', registration: 'userRegistered'
  };
  const names = new Intl.Collator('ru-RU', {numeric: true, sensitivity: 'base'});
  const norm = value => String(value ?? '').trim().toLocaleLowerCase('ru-RU');
  const params = new URLSearchParams(location.search);
  let fromDay = params.get('registered_from') || '';
  let toDay = params.get('registered_to') || '';
  let currentPage = Number(pager.dataset.initialPage) || 1;
  let filtered = [];
  let timer;
  if (totalCount) totalCount.textContent = String(rows.length);

  function updateUrl() {
    if (location.origin === 'null') return;
    const url = new URLSearchParams();
    if (fromDay) url.set('registered_from', fromDay);
    if (toDay) url.set('registered_to', toDay);
    if (search.value.trim()) url.set('q', search.value.trim());
    if (status.value !== 'all') url.set('status', status.value);
    if (sort.value !== 'remaining') url.set('sort', sort.value);
    if (order.value !== 'asc') url.set('order', order.value);
    if (currentPage > 1) url.set('page_number', currentPage);
    const query = url.toString();
    history.replaceState(null, '', location.pathname + (query ? '?' + query : ''));
  }

  // Clone the server's own menu only once per row. Use the original decimal
  // ID verbatim, keeping the prefix already applied by the panel middleware.
  const fullList = document.querySelector('[data-user-full-list]');
  function attachMenu(row) {
    const marker = row.querySelector('[data-user-menu]');
    if (!marker) return;
    const template = document.getElementById('user-menu-' + marker.dataset.userMenu);
    const id = row.dataset.userTgId;
    if (!template || !template.content || !/^[1-9][0-9]*$/.test(id)) return;
    const menu = template.content.cloneNode(true);
    for (const action of menu.querySelectorAll('form')) {
      const url = action.getAttribute('action') || '';
      if (!/\/users\/__user__\/(days|toggle|delete)$/.test(url)) return;
      action.setAttribute('action', url.replace(/__user__(?=\/[^/]+$)/, id));
    }
    marker.replaceWith(menu);
  }

  function showPage(page) {
    const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
    currentPage = Math.min(Math.max(1, page), pages);
    const offset = (currentPage - 1) * pageSize;
    // Keep the original row nodes (including unsaved inputs and listeners).
    // Only the visible slice belongs in the live DOM.
    if (filtered.length) {
      const visible = filtered.slice(offset, offset + pageSize);
      if (fullList) visible.forEach(attachMenu);
      list.replaceChildren(...visible);
    } else {
      const empty = document.createElement('div');
      empty.className = 'card';
      empty.textContent = 'Пользователи не найдены';
      list.replaceChildren(empty);
    }
    if (fullList) fullList.hidden = !list.querySelector('[data-user-menu]');
    pageLabel.textContent = 'Страница ' + currentPage + ' из ' + pages;
    previous.disabled = currentPage <= 1;
    next.disabled = currentPage >= pages;
    updateUrl();
  }

  function filterRows(page = 1) {
    clearTimeout(timer);
    timer = null;
    const query = norm(search.value);
    const state = status.value;
    const field = sort.value;
    const direction = order.value === 'desc' ? -1 : 1;
    const key = keys[field] || keys.remaining;
    filtered = rows.filter(({dataset: data}) => {
      if (query && !norm(data.userSearch).includes(query)) return false;
      if (state !== 'all' && !(state === 'online' && data.userOnline === '1') &&
          !String(data.userStatus || '').split(/\s+/).includes(state)) return false;
      const day = data.userRegistered;
      return (!fromDay || (day && day >= fromDay)) && (!toDay || (day && day <= toDay));
    });
    filtered.sort((a, b) => {
      const left = a.dataset[key], right = b.dataset[key];
      let cmp;
      if (field === 'name') {
        cmp = names.compare(left || '', right || '');
      } else if (field === 'registration') {
        cmp = (left || '9999-99-99').localeCompare(right || '9999-99-99');
      } else {
        const av = Number(left) || 0, bv = Number(right) || 0;
        cmp = av === bv ? 0 : (av < bv ? -1 : 1);
      }
      if (!cmp) cmp = (Number(a.dataset.userTgId) || 0) - (Number(b.dataset.userTgId) || 0);
      return cmp * direction;
    });
    if (visibleCount) visibleCount.textContent = String(filtered.length);
    showPage(page);
  }

  search.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(filterRows, 120);
  });
  [status, sort, order].forEach(el => el.addEventListener('change', () => filterRows()));
  const move = delta => timer ? filterRows() : showPage(currentPage + delta);
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  window.addEventListener('popstate', () => {
    const params = new URLSearchParams(location.search);
    search.value = params.get('q') || '';
    status.value = params.get('status') || 'all';
    sort.value = params.get('sort') || 'remaining';
    order.value = params.get('order') || 'asc';
    fromDay = params.get('registered_from') || '';
    toDay = params.get('registered_to') || '';
    filterRows(Number(params.get('page_number') || 1) || 1);
  });
  filterRows(currentPage);
})();
