
(function(){
  // Settings must remain usable even when an old PWA cache delays panel.js.
  const settingsForm=document.getElementById('settings-form');
  if(settingsForm){
    // Keep the tab URL intact when jumping within this unsaved form.
    const notifications=settingsForm.querySelector('#notifications');
    if(notifications){
      notifications.querySelectorAll('.notification-links a[href^="#"]').forEach(link=>{
        link.addEventListener('click',event=>{
          if(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          const target=document.getElementById(link.hash.slice(1));
          if(!target || !settingsForm.contains(target)) return;
          event.preventDefault();
          target.focus({preventScroll:true});
          target.scrollIntoView({block:'center',behavior:'instant'});
        });
      });
    }
    const admins=settingsForm.querySelector('[name="admin_ids"]');
    const recipient=settingsForm.querySelector('[name="server_alert_admin_id"]');
    const warning=document.getElementById('server-recipient-warning');
    if(admins && recipient && warning){
      const options=recipient.querySelector('optgroup');
      const syncWarning=()=>{
        warning.hidden=recipient.value!=='' && (recipient.value!=='0' || options.children.length===1);
      };
      // The administrator list is editable on another tab of this same form.
      admins.addEventListener('change',()=>{
        const selected=recipient.value;
        const ids=new Set(admins.value.split(/[,;\s]+/).map(s=>s.replace(/^0+/,'')).filter(s=>/^[1-9][0-9]*$/.test(s)));
        options.replaceChildren(...Array.from(ids,id=>new Option(id,id)));
        recipient.value=(selected==='0' || ids.has(selected)) ? selected : '';
        syncWarning();
      });
      recipient.addEventListener('change',syncWarning);
    }
    const nodeRules=settingsForm.querySelector('#node-telegram');
    if(nodeRules){
      const percent=nodeRules.querySelector('[name="server_alert_traffic_percent"]');
      const capacities=nodeRules.querySelectorAll('.node-capacities input');
      const preview=nodeRules.querySelector('#node-traffic-preview');
      const decimal=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2});
      const refreshLimits=()=>{
        for(const hint of nodeRules.querySelectorAll('[data-duration]')){
          const input=hint.previousElementSibling;
          const seconds=input.valueAsNumber;
          hint.hidden=!input.validity.valid || seconds<60;
          hint.textContent=hint.hidden?'':Math.floor(seconds/60)+' мин'+(seconds%60?' '+seconds%60+' с':'');
        }
        if(!percent || !preview) return;
        preview.hidden=!percent.validity.valid;
        preview.replaceChildren();
        if(preview.hidden) return;
        for(const input of capacities){
          const metric=document.createElement('span');
          const value=input.valueAsNumber;
          const level=!input.validity.valid?'—':value===0?'выкл.':
            '> '+decimal.format(value*percent.valueAsNumber/100)+' Мбит/с';
          metric.textContent=input.labels[0].textContent+' '+level;
          preview.append(metric);
        }
      };
      nodeRules.addEventListener('input',refreshLimits);
      refreshLimits();
    }
    const season=settingsForm.querySelector('[name="bot_new_year_theme"]');
    const example=settingsForm.querySelector('.bot-season-example');
    if(season && example){
      const service=settingsForm.querySelector('[name="service_name"]');
      const syncExample=()=>{
        example.hidden=season.value==='off';
        if(service) example.querySelectorAll('[data-season-service]').forEach(node=>{
          node.textContent=service.value.trim()||'FargoVPN';
        });
      };
      season.addEventListener('change',syncExample);
      if(service) service.addEventListener('input',syncExample);
      syncExample();
    }
    const saveButton=settingsForm.querySelector('.settings-actions button[type="submit"]');
    const saveCard=settingsForm.querySelector('.settings-actions');
    let status=settingsForm.querySelector('#settings-save-status');
    if(!status){
      status=document.createElement('div');
      status.id='settings-save-status';
      status.className='notice';
      status.style.marginTop='10px';
      status.setAttribute('role','status');
      status.setAttribute('aria-live','polite');
      if(saveCard) saveCard.appendChild(status);
    }
    settingsForm.addEventListener('submit', function(event){
      if(event.submitter===saveButton){
        settingsForm.action=(settingsForm.querySelector('[name="settings_tab"]')?.value==='xui')
          ? settingsForm.dataset.xuiAction
          : settingsForm.dataset.settingsAction;
      }
      if(status){
        status.textContent='Отправляю настройки на сервер…';
        status.hidden=false;
      }
      if(saveButton){
        saveButton.disabled=true;
        saveButton.dataset.originalText=saveButton.textContent;
        saveButton.textContent='Сохранение…';
      }
      // Do not cancel the submit event: the browser sends the real POST.
    });
  }
  const root=document.querySelector('[data-tabs]');
  if(!root) return;
  const buttons=[...root.querySelectorAll('[data-tab]')];
  const sections=[...document.querySelectorAll('[data-tab-section]')];
  const selected=settingsForm.querySelector('[name="settings_tab"]');
  // Mirror the same tab list on narrow screens. Without JS the links remain.
  let picker;
  if (root.before && buttons.length) {
    const tools=document.createElement('div');
    tools.className='settings-mobile-tools';
    picker=document.createElement('select');
    picker.setAttribute('aria-label','Раздел настроек');
    buttons.forEach(b=>picker.add(new Option(b.textContent.trim(),b.dataset.tab)));
    const jump=document.createElement('a');
    jump.href='#settings-save';
    jump.textContent='К сохранению';
    tools.append(picker,jump);
    root.before(tools);
    picker.addEventListener('change',()=>activate(picker.value,true));
  }
  const activate=(name, clicked=false)=>{
    if(selected) selected.value=name;
    if(picker) picker.value=name;
    buttons.forEach(b=>{
      const on=b.dataset.tab===name;
      b.classList.toggle('active',on);
      b.setAttribute('aria-selected',on?'true':'false');
      b.tabIndex=on?0:-1;
    });
    sections.forEach(s=>{const on=s.dataset.tabSection===name;s.classList.toggle('active',on);s.hidden=!on;});
    if(clicked){
      const url=new URL(location.href);url.searchParams.set('tab',name);url.hash='';
      try{history.replaceState(null,'',url);}catch(_){}
      window.scrollTo({top:0,behavior:'instant'});
    }
  };
  buttons.forEach(b=>b.addEventListener('click',(e)=>{e.preventDefault();activate(b.dataset.tab,true);}));
  root.addEventListener('keydown', event=>{
    const index=buttons.indexOf(document.activeElement);
    if(index<0) return;
    let next=index;
    if(event.key==='ArrowRight') next=(index+1)%buttons.length;
    else if(event.key==='ArrowLeft') next=(index-1+buttons.length)%buttons.length;
    else if(event.key==='Home') next=0;
    else if(event.key==='End') next=buttons.length-1;
    else return;
    event.preventDefault();activate(buttons[next].dataset.tab,true);buttons[next].focus();
  });
  let name=new URLSearchParams(location.search).get('tab')||'';
  if(!name){try{name=decodeURIComponent(location.hash.slice(1));}catch(_){}}
  activate(buttons.some(b=>b.dataset.tab===name)?name:(buttons[0]?.dataset.tab||''));
})();
