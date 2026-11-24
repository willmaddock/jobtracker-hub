/* Native alias form. Existing transport and Merge/Unmerge APIs own every write. */
(function (root) {
  'use strict';
  function mount({document, location, workspaceAPI, transportAPI, fetchImpl, setTimer, clearTimer}) {
    const form = document.getElementById('company-alias-form');
    if (!form) return null;
    const status = document.getElementById('company-alias-status');
    const errors = document.getElementById('id_canonical_errors');
    const consentErrors = document.getElementById('id_confirmed_errors');
    const canonical = form.elements.namedItem('canonical');
    const confirmed = form.elements.namedItem('confirmed');
    const buttons = Array.from(form.querySelectorAll('button[type=submit]'));
    let busy = false, retired = false, context, client, binding = '';
    const disable = () => { buttons.forEach(button => { button.disabled = true; }); };
    function message(text) { status.textContent = text; status.hidden = false; status.focus(); }
    function retire(text) {
      retired = true; disable(); canonical.disabled = true; confirmed.disabled = true;
      context?.invalidate(); client?.clearCsrf(); binding = '';
      if (text) message(text);
    }
    let config;
    try {
      config = JSON.parse(document.getElementById('company-alias-config').textContent);
      if (!config.supported || typeof config.source !== 'string' ||
          !/^[1-9]\d{0,18}$/.test(config.workspace) || !/^[1-9]\d{0,18}$/.test(config.actor)) throw new Error('Unavailable');
      const review = new URL(config.review_href, location.origin);
      if (review.origin !== location.origin || review.username || review.password || review.hash ||
          !new RegExp('^/app/w/'+config.workspace+'/companies/records/[1-9]\\d*/$').test(review.pathname) ||
          Array.from(review.searchParams.keys()).some(key => !['q','archived','personal'].includes(key))) throw new Error('Invalid review');
      if (!workspaceAPI || !transportAPI) throw new Error('Missing transport');
      context = workspaceAPI.createContext(); context.setActor(config.actor); context.select(config.workspace);
      binding = form.elements.namedItem('_jth_context')?.value || '';
      client = transportAPI.createClient({context, fetchImpl: async (path, options) => {
        const headers = {...options.headers};
        // Same server-issued binding and API header already used by gateway
        // forms/session lineage; never adopt a replacement response binding.
        if (binding) headers['X-JTH-Context'] = binding;
        const response = await fetchImpl(path, {...options, headers});
        if (response.redirected || response.url !== new URL(path, location.origin).href) throw new Error('Unexpected destination');
        return response;
      }});
    } catch (_) {
      retire('Alias changes are unavailable on this page. Review the saved information or reload.');
      return {retire};
    }
    buttons.forEach(button => { button.disabled = button.value === 'remove' && !config.remove_allowed; });
    function corrected() {
      if (busy || retired) return;
      canonical.removeAttribute('aria-invalid'); confirmed.removeAttribute('aria-invalid');
      errors.textContent = ''; consentErrors.textContent = ''; status.hidden = true;
      confirmed.checked = false;
    }
    canonical.addEventListener('input', corrected);
    confirmed.addEventListener('change', () => {
      if (!busy && !retired && confirmed.checked) {
        confirmed.removeAttribute('aria-invalid'); consentErrors.textContent = '';
      }
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (busy || retired) return;
      const operation = event.submitter?.value;
      if (!['set','remove'].includes(operation) || (operation==='remove' && !config.remove_allowed)) {
        message('Choose an explicit Save display alias or Remove display alias action.'); return;
      }
      if (!confirmed.checked) {
        confirmed.setAttribute('aria-invalid','true');
        consentErrors.textContent = 'Review the workspace-wide change and confirm before saving.';
        message('Review this change before continuing.'); confirmed.focus(); return;
      }
      busy = true; disable(); canonical.disabled = true; confirmed.disabled = true;
      errors.textContent = ''; consentErrors.textContent = '';
      status.textContent = 'Submitting display change…'; status.hidden = false;
      const captured = context.capture();
      const body = operation==='remove' ? {alias:config.source} : {names:[config.source], canonical:canonical.value};
      const path = '/api/workspaces/'+config.workspace+'/manage/'+(operation==='remove' ? 'unmerge/' : 'merge/');
      const timer = setTimer(() => retire('The request outcome could not be confirmed. Do not resubmit. Review the saved information before opening a fresh form.'),15000);
      try {
        await client.bootstrap();
        if (retired || !context.current(captured)) return;
        const result = await client.request(path,{method:'POST',body,captured,withStatus:true});
        if (retired || !context.current(captured)) return;
        if (result.status!==200 || !result.data || result.data.ok!==true) throw new Error('Unconfirmed result');
        // Success does not assert a particular mapping: the API deliberately
        // leaves names equal to canonical untouched. A fresh GET shows reality.
        retire(); location.assign(config.review_href);
      } catch (error) {
        if (retired || !context.current(captured)) return;
        if (error.status===400 && error.details && Array.isArray(error.details.canonical)) {
          canonical.disabled = false; confirmed.disabled = false;
          errors.textContent = error.details.canonical.map(String).join(' ');
          canonical.setAttribute('aria-invalid','true'); confirmed.checked = false;
          message('The display name was not accepted. Correct it and deliberately submit again.'); canonical.focus();
          busy = false;
          buttons.forEach(button => { button.disabled = button.value==='remove' && !config.remove_allowed; });
        } else {
          retire(error.status===401 || error.status===403 || error.status===404 || error.status===409 ?
            'Your current sign-in or workspace state does not permit this change. Review saved information before continuing.' :
            'The request outcome could not be confirmed. Do not resubmit. Review the saved information before opening a fresh form.');
        }
      } finally { clearTimer(timer); }
    });
    document.addEventListener('visibilitychange', () => { if (document.visibilityState==='hidden') retire(); });
    return {retire};
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = {mount};
  else {
    const controller = mount({document:root.document,location:root.location,workspaceAPI:root.JTHWorkspace,
      transportAPI:root.JTHApi,fetchImpl:root.fetch.bind(root),setTimer:root.setTimeout.bind(root),clearTimer:root.clearTimeout.bind(root)});
    root.addEventListener('pagehide', () => controller?.retire());
  }
})(typeof window==='undefined' ? globalThis : window);
