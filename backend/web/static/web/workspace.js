/* Native workspace forms; existing owned workspace APIs remain the only writers. */
(function (root) {
  'use strict';
  function mount({document, location, workspaceAPI, transportAPI, fetchImpl, setTimer, clearTimer}) {
    const form = document.getElementById('workspace-name-form');
    if (!form) return null;
    const status = document.getElementById('workspace-name-status');
    const errors = document.getElementById('id_name_errors');
    const consentErrors = document.getElementById('id_confirmed_errors');
    const name = form.elements.namedItem('name'), confirmed = form.elements.namedItem('confirmed');
    const button = form.querySelector('button[type=submit]');
    let busy = false, retired = false, context, client, binding = '', config;
    function message(text) { status.textContent = text; status.hidden = false; status.focus(); }
    function retire(text) {
      retired = true; button.disabled = true; name.disabled = true; confirmed.disabled = true;
      context?.invalidate(); client?.clearCsrf(); binding = '';
      if (text) message(text);
    }
    const validId = value => typeof value==='string' && /^[1-9]\d{0,18}$/.test(value);
    try {
      config = JSON.parse(document.getElementById('workspace-name-config').textContent);
      if (config.available!==true || !validId(config.actor) || (config.target!==null && !validId(config.target)) ||
          (config.selected!==null && !validId(config.selected)) || !workspaceAPI || !transportAPI) throw new Error('Unavailable');
      // The server emits exactly this owned, allowlisted review route. Never use
      // arbitrary return URLs or a workspace ID from a query/form as write scope.
      const expected = '/app/workspaces/' + (config.selected ? '?workspace='+config.selected : '');
      if (config.overview_href!==expected) throw new Error('Invalid review');
      context=workspaceAPI.createContext(); context.setActor(config.actor); context.select(config.target || config.selected);
      binding=form.elements.namedItem('_jth_context')?.value || '';
      client=transportAPI.createClient({context,fetchImpl:async(path,options)=>{
        const headers={...options.headers};
        if (binding) headers['X-JTH-Context']=binding;
        const response=await fetchImpl(path,{...options,headers});
        if (response.redirected || response.url!==new URL(path,location.origin).href) throw new Error('Unexpected destination');
        return response;
      }});
    } catch (_) { retire('Workspace changes are unavailable on this page. Review the saved list or reload.'); return {retire}; }
    button.disabled=false;
    name.addEventListener('input',()=>{
      if (busy || retired) return;
      name.removeAttribute('aria-invalid'); confirmed.removeAttribute('aria-invalid');
      errors.textContent=''; consentErrors.textContent=''; status.hidden=true; confirmed.checked=false;
    });
    confirmed.addEventListener('change',()=>{
      if (!busy && !retired && confirmed.checked) {confirmed.removeAttribute('aria-invalid');consentErrors.textContent='';}
    });
    form.addEventListener('submit',async event=>{
      event.preventDefault(); if (busy || retired) return;
      if (!confirmed.checked) {
        confirmed.setAttribute('aria-invalid','true'); consentErrors.textContent='Review and confirm this workspace change before submitting.';
        message('Review this change before continuing.');confirmed.focus();return;
      }
      busy=true;button.disabled=true;name.disabled=true;confirmed.disabled=true;errors.textContent='';
      status.textContent='Submitting workspace change…';status.hidden=false;
      const captured=context.capture(), value=name.value;
      const path=config.target ? '/api/workspaces/'+config.target+'/rename/' : '/api/workspaces/';
      const timer=setTimer(()=>retire('The outcome could not be confirmed. Do not resubmit. Review workspaces before opening a fresh form.'),15000);
      try {
        await client.bootstrap(); if (retired || !context.current(captured)) return;
        const result=await client.request(path,{method:'POST',body:{name:value},captured,withStatus:true});
        if (retired || !context.current(captured)) return;
        const data=result.data;
        if (result.status!==(config.target ? 200 : 201) || !data || !Number.isSafeInteger(data.id) || data.id<1 ||
            typeof data.name!=='string' || (config.target && String(data.id)!==config.target)) throw new Error('Unconfirmed result');
        retire(); location.assign(config.target ? config.overview_href : '/app/w/'+data.id+'/pipeline/');
      } catch(error) {
        if (retired || !context.current(captured)) return;
        if (error.status===400 && error.details && Array.isArray(error.details.name)) {
          name.disabled=false;confirmed.disabled=false;name.setAttribute('aria-invalid','true');
          errors.textContent=error.details.name.map(String).join(' ');confirmed.checked=false;
          message('The workspace name was not accepted. Correct it and deliberately submit again.');name.focus();busy=false;button.disabled=false;
        } else retire([401,403,404,409].includes(error.status) ?
          'Your current sign-in or workspace state does not permit this change. Review saved workspaces before continuing.' :
          'The outcome could not be confirmed. Do not resubmit. Review workspaces before opening a fresh form.');
      } finally {clearTimer(timer);}
    });
    document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='hidden')retire();});
    return {retire};
  }
  if (typeof module!=='undefined' && module.exports) module.exports={mount};
  else {
    const controller=mount({document:root.document,location:root.location,workspaceAPI:root.JTHWorkspace,transportAPI:root.JTHApi,
      fetchImpl:root.fetch.bind(root),setTimer:root.setTimeout.bind(root),clearTimer:root.clearTimeout.bind(root)});
    root.addEventListener('pagehide',()=>controller?.retire());
  }
})(typeof window==='undefined' ? globalThis : window);
