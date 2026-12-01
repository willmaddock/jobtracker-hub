/* Private presentation only. The server authorizes every fresh document GET. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else api.mount(root);})(typeof window==='object'?window:globalThis,function(){
  'use strict';
  const INTERVAL=15000,TIMEOUT=5000;
  function createGuard({probe,conceal,show,navigate,guidance}){
    let state='new',generation=0,pending=null,controller=null;
    function hide(){generation++;controller?.abort();pending=null;conceal();}
    function fail(){hide();state='failed';guidance();}
    async function run(restoring){
      if(pending)return pending;
      if(restoring?state!=='retired':state!=='shown')return;
      const ticket=generation;controller=new AbortController();
      pending=(async()=>{
        try{
          const valid=await probe(controller.signal);
          if(ticket!==generation)return;
          if(!valid){fail();return;}
          if(restoring){state='navigating';navigate();}
          // A successful active check never reveals a concealed document.
        }catch(_){if(ticket===generation)fail();}
        finally{if(ticket===generation)pending=null;}
      })();
      return pending;
    }
    return {
      fresh(){if(state==='new'){state='shown';show();}},
      depart(){if(state!=='failed'){hide();state='retired';}},
      restore(){return run(true);},check(){return run(false);},
      invalidate:fail,
      get state(){return state;}
    };
  }
  function mount(env){
    if(env.document.currentScript?.dataset.privateLegacy==='true'){mountLegacy(env);return;}
    const doc=env.document,script=doc.currentScript,actor=script?.dataset.privateActor;
    if(!actor)return;
    const target=new URL(env.location.href);target.hash='';
    if(target.origin!==env.location.origin)return;
    const initialLocation=env.location.pathname+env.location.search+env.location.hash;
    let ready=false,channel=null,failed=false;
    const hidden=new Set();
    function conceal(){
      doc.documentElement.removeAttribute('data-private-ready');
      const status=doc.getElementById('private-history-status');
      const waiting='Checking access to this private page. Please wait.';
      if(status&&!failed&&status.textContent!==waiting)status.textContent=waiting;
      for(const node of doc.body?.children||[]){
        if(node.id==='private-history-status')continue;
        hidden.add(node);node.style.setProperty('display','none','important');node.inert=true;
      }
    }
    function guidance(){
      failed=true;
      const status=doc.getElementById('private-history-status');
      if(status){status.hidden=false;status.textContent='This private page could not be verified. Reload to check your session, or return to the application.';
        const link=doc.createElement('a');link.href='/app/';link.textContent=' Return to application';status.append(link);}
    }
    async function probe(signal){
      const request=new AbortController();
      const abort=()=>request.abort();signal.addEventListener('abort',abort,{once:true});
      if(signal.aborted)request.abort();
      let deadline;
      try{
        const response=await Promise.race([
          env.fetch(target.href,{method:'GET',credentials:'same-origin',cache:'no-store',redirect:'manual',headers:{Accept:'text/html'},signal:request.signal}),
          new Promise((_,reject)=>{deadline=env.setTimeout(()=>{request.abort();reject(Error('timeout'));},TIMEOUT);})
        ]);
        const valid=response.status===200&&!response.redirected&&response.url===target.href
          &&response.headers.get('X-JTH-Private-Actor')===actor
          &&response.headers.get('Content-Type')?.split(';')[0]==='text/html';
        try{void response.body?.cancel().catch(()=>{});}catch(_){}
        return valid;
      }finally{env.clearTimeout(deadline);signal.removeEventListener('abort',abort);}
    }
    const guard=createGuard({probe,conceal,guidance,
      show(){doc.documentElement.setAttribute('data-private-ready','true');for(const node of hidden){node.style.removeProperty('display');node.inert=false;}hidden.clear();},
      navigate(){env.location.replace(initialLocation);}});
    const observer=new env.MutationObserver(()=>{if(guard.state!=='shown')conceal();});
    observer.observe(doc.documentElement,{childList:true,subtree:true});
    function start(){
      ready=true;conceal();
      if(env.getComputedStyle(doc.documentElement).getPropertyValue('--jth-private-history-css').trim()!=='ready'){
        guard.invalidate();return;
      }
      if(doc.visibilityState==='hidden')guard.depart();else guard.fresh();
    }
    doc.addEventListener('DOMContentLoaded',start,{once:true});
    env.addEventListener('pagehide',()=>guard.depart());
    env.addEventListener('pageshow',event=>{if(event.persisted){guard.depart();void guard.restore();}});
    doc.addEventListener('visibilitychange',()=>{
      if(doc.visibilityState==='hidden')guard.depart();
      else if(ready)void guard.restore();
    });
    env.addEventListener('focus',()=>{if(ready&&guard.state==='retired')void guard.restore();});
    function invalidated(){if(ready)guard.invalidate();else guard.depart();}
    env.addEventListener('storage',event=>{if(event.key==='jth-session-change')invalidated();});
    if(env.BroadcastChannel){try{channel=new env.BroadcastChannel('jth-session-change');channel.onmessage=invalidated;}catch(_){} }
    doc.addEventListener('submit',event=>{
      const form=event.target;
      if(!form||form.method?.toUpperCase()!=='POST')return;
      const action=new URL(form.action,env.location.href);
      if(action.origin!==env.location.origin||!['/app/sign-out/','/admin/logout/'].includes(action.pathname))return;
      guard.invalidate();
      try{channel?.postMessage('invalidated');}catch(_){}
      try{env.localStorage.setItem('jth-session-change',String(Date.now())+':'+Math.random());}catch(_){}
      // Preserve the supported browser POST, original fields and CSRF; no replay.
    },true);
    env.setInterval(()=>{if(ready&&doc.visibilityState==='visible')void guard.check();},INTERVAL);
  }
  // Ordinary React has public sign-in and private in-memory disclosures. A retired
  // tree is terminal, even for the same account: GET validation only selects guidance.
  function createLegacyGuard({probe,conceal,retire,guidance,resume=()=>{}}){
    let state='public',actor=null,mode='pre_application',enrollmentBinding=null,generation=0,pending=null,controller=null;
    function cancel(){generation++;controller?.abort();pending=null;}
    function end(next){
      if(state==='failed'||(next==='retired'&&['retired','checked'].includes(state)))return;
      const retired=['retired','checked'].includes(state);
      state=next;cancel();conceal();if(!retired)retire();
    }
    function fail(){end('failed');guidance(false);}
    async function run(restoring){
      if(pending)return pending;
      if(restoring?state!=='retired':state!=='private')return false;
      const ticket=generation;controller=new AbortController();
      pending=(async()=>{
        try{
          const valid=await probe(actor,controller.signal,mode,enrollmentBinding);
          if(ticket!==generation)return false;
          if(restoring){state='checked';guidance(valid);return false;}
          if(!valid){fail();return false;}
          resume();return true;
        }catch(_){if(ticket===generation){if(restoring){state='checked';guidance(false);}else fail();}return false;}
        finally{if(ticket===generation)pending=null;}
      })();return pending;
    }
    function arm(id,requiresApplication=false){
      if(!['public','private'].includes(state))return false;
      if(!Number.isSafeInteger(id)||id<=0||(actor!==null&&actor!==id)){fail();return false;}
      const next=['recovery','enrollment','confirming','confirmation_only'].includes(requiresApplication)?requiresApplication:requiresApplication===true?'application':'pre_application';
      if(!['enrollment','confirming'].includes(next))enrollmentBinding=null;
      if(actor!==id||mode!==next)cancel();
      actor=id;mode=next;state='private';return true;
    }
    return {
      arm,
      pending(){if(state!=='public'&&!(state==='private'&&actor===null))return false;state='private';return true;},
      recovery(){if(state!=='private'||actor===null||!arm(actor,'recovery'))return Promise.resolve(false);return run(false);},
      enrollment(binding){
        if(state!=='private'||actor===null)return Promise.resolve(false);
        if(typeof binding!=='string'||!/^ed1\.[0-9a-f]{64}$/.test(binding)
          ||(enrollmentBinding!==null&&enrollmentBinding!==binding)){fail();return Promise.resolve(false);}
        enrollmentBinding=binding;if(!arm(actor,'enrollment'))return Promise.resolve(false);return run(false);
      },
      confirming(){if(state!=='private'||mode!=='enrollment'||enrollmentBinding===null||!arm(actor,'confirming'))return Promise.resolve(false);return run(false);},
      confirmationOnly(){if(state!=='private'||actor===null||!arm(actor,'confirmation_only'))return Promise.resolve(false);return run(false);},
      application(){if(state!=='private'||actor===null||!arm(actor,true))return Promise.resolve(false);return run(false);},
      depart(){end('retired');},invalidate:fail,
      restore(){return run(true);},check(){return run(false);},
      get retired(){return !['public','private'].includes(state);},get state(){return state;}
    };
  }
  function mountLegacy(env){
    // Only the ordinary renderer and its standalone Django disclosure document
    // install this adapter. Neither is gateway authentication authority.
    if(env.JTH_GATEWAY===true||env.jthGatewaySession)return;
    const doc=env.document,disclosure=doc.currentScript?.dataset.privateDisclosure==='true';let disposer=null,channel=null,ready=false;
    const concealed=new Map();let priorFocus=null,coverFailed=false;
    function conceal(kind='retired'){
      doc.documentElement.setAttribute('data-ordinary-private-history',kind);
      for(const node of doc.body?.children||[]){
        if(node.id==='ordinary-private-status')continue;
        if(!concealed.has(node))concealed.set(node,{display:node.style.getPropertyValue?.('display')||'',priority:node.style.getPropertyPriority?.('display')||'',inert:node.inert});
        node.style.setProperty('display','none','important');node.inert=true;
      }
      // The ordinary head CSS hides new body portals immediately as well, before
      // their observer callback sets inert. Keep the non-sensitive status outside
      // that isolation so its loading guidance remains available to assistive tech.
      const cover=doc.getElementById('ordinary-private-status');
      if(cover?.showModal){
        try{
          // A top-layer cover also covers dialogs. Re-promote it if a pending
          // mutation introduced another top-layer surface. CSS hides that child
          // independently; this is defense in depth, not a compositor fence.
          if(cover.open)cover.close();
          cover.showModal();
        }catch(_){coverFailed=true;}
      }
      void doc.body?.getBoundingClientRect?.();
      if(kind==='retired'){concealed.clear();priorFocus=null;}
    }
    function resume(){
      if(coverFailed)throw Error('privacy-cover-unavailable');
      doc.getElementById('ordinary-private-status')?.close?.();
      doc.documentElement.setAttribute('data-ordinary-private-history','live');
      for(const [node,previous] of concealed){
        if(previous.display)node.style.setProperty('display',previous.display,previous.priority);else node.style.removeProperty?.('display');
        node.inert=previous.inert;
      }
      concealed.clear();
      const focus=priorFocus;priorFocus=null;
      if(focus?.isConnected&&(doc.activeElement===doc.body||doc.activeElement===focus
        ||doc.getElementById('ordinary-private-status')?.contains?.(doc.activeElement)))focus.focus({preventScroll:true});
    }
    async function beforeValidation(signal){
      if(!guard.retired&&!priorFocus&&doc.activeElement&&doc.activeElement!==doc.body
        &&!doc.getElementById('ordinary-private-status')?.contains?.(doc.activeElement))priorFocus=doc.activeElement;
      conceal(guard.retired?'retired':'checking');
      if(coverFailed)throw Error('privacy-cover-unavailable');
      if(!guard.retired){const message=doc.getElementById('ordinary-private-status')?.firstElementChild;if(message)message.textContent='Checking your current session. Private content is concealed while access is checked.';}
      await new Promise((resolve,reject)=>{
        let frame;const cleanup=()=>signal.removeEventListener('abort',abort);
        const abort=()=>{env.cancelAnimationFrame?.(frame);cleanup();reject(Error('aborted'));};
        signal.addEventListener('abort',abort,{once:true});if(signal.aborted){abort();return;}
        if(!env.requestAnimationFrame){cleanup();reject(Error('paint-unavailable'));return;}
        // Give concealment a rendering opportunity before the request. This is
        // not a compositor fence: older submitted rasters can arrive afterwards.
        frame=env.requestAnimationFrame(()=>{frame=env.requestAnimationFrame(()=>{cleanup();resolve();});});
      });
    }
    function guidance(verified){
      const status=doc.getElementById('ordinary-private-status');
      if(!status)return;
      status.replaceChildren();
      const message=doc.createElement('p');
      message.textContent=verified?'Access was checked. This previous interface was closed for privacy. Open a fresh page to continue.':
        'This previous interface was closed for privacy. Its session could not be verified. Check your session to continue.';
      status.append(message);
      const sensitive=doc.createElement('p');sensitive.textContent='Enrollment keys and recovery codes are no longer displayed. Saved codes remain unchanged. Setup or new codes require your explicit action.';status.append(sensitive);
      let continuation='/auth/continue/';
      const handoff=(doc.getElementById('compatibility-return')||doc.getElementById('disclosure-return'))?.getAttribute?.('href');
      if(handoff){try{const url=new URL(handoff,env.location.origin);if(url.origin===env.location.origin&&url.pathname==='/auth/continue/'&&!url.hash)continuation=url.pathname+url.search;}catch(_){} }
      for(const [href,text] of [[continuation,'Check session and continue'],['/auth/sign-in/','Sign-in guidance']]){
        const link=doc.createElement('a');link.href=href;link.textContent=text;status.append(link,doc.createTextNode(' '));
      }
      if(disclosure){
        const fresh=doc.createElement('a');fresh.href=doc.getElementById('disclosure').dataset.fresh;fresh.textContent=' Open a fresh setup page (no automatic restart)';status.append(fresh);
        const lost=doc.createElement('p');lost.textContent='Unsaved codes cannot be redisplayed. If setup completed, use your configured authenticator or another supported factor. Contact your account administrator if an assisted MFA reset is needed; reset removes existing MFA factors.';status.append(lost);
      }
    }
    async function readPresentation(response){
      // Parse only the small inert JSON element at the start of the existing
      // HTML response. No DOMParser, script evaluation, subresource loads or API.
      const opening='<script id="ordinary-auth-presentation" type="application/json">';
      const limit=8192;let text='',reader=null;
      try{
        if(response.body?.getReader){
          reader=response.body.getReader();const decoder=new TextDecoder();
          while(text.length<limit){
            const part=await reader.read();if(part.done)break;
            text+=decoder.decode(part.value,{stream:true}).slice(0,limit-text.length);
            const begin=text.indexOf(opening);
            if(begin>=0&&text.indexOf('</script>',begin+opening.length)>=0)break;
          }
        }else{text=(await response.text()).slice(0,limit);}
        const begin=text.indexOf(opening),end=text.indexOf('</script>',begin+opening.length);
        if(begin<0||end<0||text.indexOf(opening,begin+opening.length)>=0)return null;
        const data=JSON.parse(text.slice(begin+opening.length,end));
        const phases=['anonymous','pending_mfa','enrollment_required','verification_required','verified','invalid'];
        if(!data||Array.isArray(data)||Object.keys(data).sort().join(',')!=='actor,application_admitted,enrollment_disclosure_binding,phase,v'
          ||data.v!==2||!(data.enrollment_disclosure_binding===null||(typeof data.enrollment_disclosure_binding==='string'&&/^ed1\.[0-9a-f]{64}$/.test(data.enrollment_disclosure_binding)))||!phases.includes(data.phase)||typeof data.application_admitted!=='boolean'
          ||!(data.actor===null||(Number.isSafeInteger(data.actor)&&data.actor>0)))return null;
        if((['anonymous','pending_mfa'].includes(data.phase)&&(data.actor!==null||data.application_admitted))
          ||(['verified','verification_required','enrollment_required'].includes(data.phase)&&data.actor===null)
          ||(data.phase==='verified'&&!data.application_admitted)
          ||(data.phase==='enrollment_required'&&data.application_admitted)
          ||(data.application_admitted&&data.actor===null)
          ||(data.enrollment_disclosure_binding!==null&&(!['enrollment_required','verified'].includes(data.phase)||data.actor===null)))return null;
        return data;
      }finally{try{await reader?.cancel();}catch(_){} }
    }
    async function probe(actor,signal,mode,enrollmentBinding){
      const request=new AbortController();const abort=()=>request.abort();
      signal.addEventListener('abort',abort,{once:true});if(signal.aborted)request.abort();let deadline;
      // auth:existing is an existing passive GET/HEAD renderer. Fetching its
      // HTML never mounts React or begins enrollment. Metadata and identity are
      // projected from this one request, not assembled across separate sessions.
      const target=new URL('/auth/existing/',env.location.origin).href;
      try{return await Promise.race([(async()=>{
        await beforeValidation(request.signal);
        const response=await env.fetch(target,{method:'GET',credentials:'same-origin',cache:'no-store',redirect:'manual',headers:{Accept:'text/html'},signal:request.signal});
        if(response.status!==200||response.redirected||response.url!==target||response.headers.get('Content-Type')?.split(';')[0]!=='text/html')return false;
        const data=await readPresentation(response);if(!data)return false;
        if(actor===null)return data.actor===null&&data.phase==='pending_mfa'&&!data.application_admitted;
        if(data.actor!==actor)return false;
        if(mode==='enrollment')return enrollmentBinding!==null&&data.enrollment_disclosure_binding===enrollmentBinding&&['enrollment_required','verified'].includes(data.phase);
        if(mode==='recovery')return data.phase==='verified'&&data.application_admitted;
        if(mode==='confirmation_only')return ['enrollment_required','verified'].includes(data.phase);
        if(mode==='application')return data.application_admitted;
        return data.application_admitted||['enrollment_required','verification_required'].includes(data.phase);
      })(),new Promise((_,reject)=>{deadline=env.setTimeout(()=>{request.abort();reject(Error('timeout'));},TIMEOUT);})]);}
      finally{env.clearTimeout(deadline);signal.removeEventListener('abort',abort);}
    }
    const guard=createLegacyGuard({probe,conceal,guidance,resume,retire(){
      const dispose=disposer;disposer=null;try{dispose?.();}catch(_){}
      guidance(false);
    }});
    env.jthOrdinaryPrivacy={arm:guard.arm,pending:guard.pending,validate:guard.check,recovery:guard.recovery,enrollment:guard.enrollment,confirming:guard.confirming,confirmationOnly:guard.confirmationOnly,application:guard.application,get retired(){return guard.retired;},
      onRetire(dispose){if(guard.retired)dispose();else disposer=dispose;},
      invalidate(){guard.invalidate();},
      announce(){
        try{channel?.postMessage('invalidated');}catch(_){}
        try{env.localStorage.setItem('jth-session-change',String(Date.now())+':'+Math.random());}catch(_){}
        guard.invalidate();
      }};
    new env.MutationObserver(()=>{if(guard.retired)conceal();else if(doc.documentElement.getAttribute('data-ordinary-private-history')==='checking')conceal('checking');}).observe(doc.documentElement,{childList:true,subtree:true});
    function start(){
      ready=true;
      if(env.getComputedStyle(doc.documentElement).getPropertyValue('--jth-ordinary-history-css').trim()!=='ready'){
        guard.invalidate();return;
      }
      // A history navigation can create a new JS instance instead of BFCache.
      // Do not automatically remount a side-effectful enrollment bootstrap there.
      if(doc.visibilityState==='hidden'||env.performance?.getEntriesByType('navigation')[0]?.type==='back_forward')guard.depart();
      if(!guard.retired)doc.documentElement.setAttribute('data-ordinary-private-history','live');
    }
    doc.addEventListener('DOMContentLoaded',start,{once:true});
    doc.addEventListener('cancel',event=>{
      if(event.target?.id==='ordinary-private-status'&&doc.documentElement.getAttribute('data-ordinary-private-history')!=='live')event.preventDefault();
    },true);
    // Retire before departure can snapshot a previously painted disclosure.
    // pagehide remains a fallback, but can be too late for the cached compositor surface.
    function departure(){guard.depart();void doc.body?.getBoundingClientRect?.();}
    env.navigation?.addEventListener('navigate',event=>{if(!event.destination.sameDocument)departure();});
    env.addEventListener('beforeunload',departure);
    env.addEventListener('pagehide',departure);
    env.addEventListener('pageshow',event=>{if(event.persisted){guard.depart();void guard.restore();}});
    doc.addEventListener('visibilitychange',()=>{
      if(doc.visibilityState==='hidden'){guard.depart();}else if(ready)void guard.restore();
    });
    env.addEventListener('focus',()=>{if(!ready)return;if(guard.retired)void guard.restore();else void guard.check();});
    env.addEventListener('hashchange',()=>{if(ready&&!guard.retired)void guard.check();});
    env.addEventListener('storage',event=>{if(event.key==='jth-session-change')guard.invalidate();});
    if(env.BroadcastChannel){try{channel=new env.BroadcastChannel('jth-session-change');channel.onmessage=()=>guard.invalidate();}catch(_){} }
    env.setInterval(()=>{if(ready&&doc.visibilityState==='visible')void guard.check();},INTERVAL);
  }
  return {createGuard,createLegacyGuard,mount,mountLegacy,INTERVAL,TIMEOUT};
});
