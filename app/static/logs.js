(function(){
  const select=document.getElementById('logs-service');if(!select)return;
  const lines=document.getElementById('logs-lines'),level=document.getElementById('logs-level'),query=document.getElementById('logs-query');
  const refresh=document.getElementById('logs-refresh'),auto=document.getElementById('logs-auto'),download=document.getElementById('logs-download'),output=document.getElementById('logs-output');
  const panel=document.getElementById('backup-live-panel'),loading=document.getElementById('logs-loading'),retry=document.getElementById('logs-retry');
  const status=document.getElementById('backup-live-status'),archive=document.getElementById('backup-live-archive'),phase=document.getElementById('backup-live-phase'),bar=document.getElementById('backup-live-progress-bar'),text=document.getElementById('backup-live-progress-text'),events=document.getElementById('backup-live-events');
  const scope=document.querySelector('meta[name="fargovpn-sw-scope"]');const prefix=(scope?.content||'').replace(/\/$/,'');const path=p=>{const raw=String(p||'/');return prefix&&raw.startsWith('/')&&!raw.startsWith(prefix+'/')&&raw!==prefix?prefix+raw:raw;};
  let seq=0,timer=0,autoTimer=0,lastLiveUpdate='',liveErrors=0;
  const api=async(resource,options={})=>{if(window.apiFetch){const result=await window.apiFetch(path(resource),{...options,timeout:16000});return result.data||{};}const r=await fetch(path(resource),{...options,credentials:'same-origin',cache:'no-store',signal:AbortSignal.timeout(16000),headers:{Accept:'application/json',...(options.headers||{})}});const ct=String(r.headers.get('content-type')||'').toLowerCase();const raw=await r.text();let d=null;try{if(ct.includes('application/json')&&raw.trim())d=JSON.parse(raw);}catch(_){}if(!r.ok)throw new Error('HTTP '+r.status+' · '+raw.replace(/\s+/g,' ').slice(0,240));if(!d)throw new Error('Не JSON: '+raw.replace(/\s+/g,' ').slice(0,240));return d;};
  function renderLive(d){const key=String(d?.updated_at||'');if(key&&key===lastLiveUpdate)return;lastLiveUpdate=key;const st=String(d?.status||'idle'),p=Math.max(0,Math.min(100,Number(d?.progress)||0));if(status){status.textContent=st==='success'?'Завершён':st==='error'?'Ошибка':st==='partial'?'Частично':(['running','created','delivering','retry'].includes(st)?'Выполняется':'Ожидание');status.className='badge '+(st==='success'?'good':st==='error'?'bad':st==='partial'?'warn':'');}if(archive)archive.textContent='Архив: '+(String(d?.archive||'').split('/').pop()||'—');if(phase)phase.textContent='Этап: '+String(d?.phase||'—');if(bar)bar.style.width=p+'%';if(text)text.textContent=p+'%';if(events){events.textContent='';const list=Array.isArray(d?.events)?d.events.slice(-60):[];if(!list.length)events.textContent=st==='idle'?'Бэкап ещё не запускался — новых событий нет.':'Событий пока нет.';else list.forEach(item=>{const row=document.createElement('div');row.className='backup-live-event';['at','phase','message'].forEach((k,i)=>{const el=document.createElement(i===1?'b':'span');el.textContent=String(item?.[k]||'');row.appendChild(el);});events.appendChild(row);});}}
  async function load() {
    const mine=++seq, isLive=select.value==='backup-live';
    if(panel)panel.style.display=isLive?'block':'none';
    if(output)output.style.display=isLive?'none':'block';
    let value=Number(lines?.value||300);
    if(!Number.isFinite(value))value=300;
    value=Math.max(50,Math.min(2000,Math.trunc(value)));
    if(lines)lines.value=String(value);
    clearTimeout(timer);
    clearTimeout(autoTimer);
    if(loading)loading.textContent='Загрузка…';
    if(retry)retry.hidden=true;

    const params=new URLSearchParams({service:select.value,lines:String(value),level:level?.value||'',q:query?.value||''});
    try {history.replaceState(null,'',location.pathname+'?'+params.toString());} catch(_) {}
    // The live progress API has no download. Offer the backup journal explicitly.
    if(download) {
      const file=isLive?new URLSearchParams({service:'backup',lines:String(value)}):params;
      download.href=path('/api/logs/download')+'?'+file.toString();
    }
    try {
      if(isLive) {
        const d=await api('/api/backup/live');
        if(mine!==seq)return;
        liveErrors=0;
        renderLive(d);
      } else {
        const d=await api('/api/logs?'+params.toString());
        if(mine!==seq)return;
        const detail=d.detail?String(d.detail):'';
        const source=d.source?String(d.source):'';
        const statusText=d.status==='not_found'?'Файл не найден':d.status==='permission'?'Нет прав':d.status==='empty'?'Журнал пуст':d.status==='error'?'Ошибка чтения':'Журнал доступен';
        const header='['+statusText+'] '+(source||select.value)+(detail?' · '+detail:'');
        if(output) {
          output.textContent=header+'\n\n'+String(d.text||'Журнал пуст.');
          output.dispatchEvent(new CustomEvent('logs:read',{detail:d}));
          requestAnimationFrame(()=>{output.scrollTop=output.scrollHeight;});
        }
        if(retry)retry.hidden=!['not_found','permission','error'].includes(d.status);
      }
    } catch(e) {
      if(mine!==seq)return;
      if(retry)retry.hidden=false;
      if(isLive) {
        liveErrors++;
        lastLiveUpdate='';
        const msg='Live-журнал недоступен: '+(e?.message||e)+'; повтор через '+(liveErrors>=3?'5':'1')+' сек.';
        if(status){status.textContent='Недоступен';status.className='badge bad';}
        if(phase)phase.textContent='Этап: live · '+msg;
        if(events)events.textContent=msg;
      } else if(output) {
        output.textContent='Не удалось загрузить журнал: '+(e?.message||e)+'\nНажмите «Повторить» или «Обновить».';
        output.dispatchEvent(new CustomEvent('logs:read'));
      }
    } finally {
      if(mine!==seq)return;
      if(loading)loading.textContent='';
      if(isLive)timer=setTimeout(load,document.hidden?10000:(liveErrors>=3?5000:1000));
      else if(auto?.checked)autoTimer=setTimeout(load,2000);
    }
  }
  select.addEventListener('change',load);retry?.addEventListener('click',load);lines?.addEventListener('change',load);level?.addEventListener('change',load);query?.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();load();}});refresh?.addEventListener('click',load);auto?.addEventListener('change',()=>{clearTimeout(autoTimer);load();});document.addEventListener('visibilitychange',()=>{if(select.value==='backup-live'&&!document.hidden){clearTimeout(timer);load();}});load();
})();
