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
  return {createGuard,mount,INTERVAL,TIMEOUT};
});
