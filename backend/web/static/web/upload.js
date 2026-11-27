/* Native uploads over the committed transport/service. No browser persistence. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else{root.JTHUpload=api;api.mount(root);}})(typeof window==='object'?window:globalThis,function(){
  'use strict';
  const MiB=1024*1024, STATES=['queued','running','retry_wait','awaiting_action','reconciling','succeeded','failed','cancelled'];
  const TERMINAL=['succeeded','failed','cancelled'], UUID=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const safeId=n=>Number.isSafeInteger(n)&&n>0;
  // Matches Python len(str): code points, not UTF-16 units or grapheme clusters.
  const filenameLength=name=>Array.from(name).length;
  function selectionError(files){
    if(!files.length)return 'Choose at least one file.';
    if(files.length>20)return 'Choose no more than 20 files per batch.';
    let total=0;
    for(const f of files){
      if(typeof f.name!=='string'||!f.name.length||filenameLength(f.name)>255||/[\p{C}/\\]/u.test(f.name))return 'Use a filename without paths or control characters, up to 255 characters.';
      if(!/\.(pdf|txt|md|markdown|tex|docx)$/i.test(f.name))return 'Choose PDF, UTF-8 text (.txt, .md, .markdown, .tex), or macro-free DOCX. Content is checked by the server.';
      if(!Number.isSafeInteger(f.size)||f.size<1||f.size>16*MiB)return 'Each file must be nonempty and no larger than 16 MiB.';
      total+=f.size;
    }
    return total>64*MiB?'The total file payload must not exceed 64 MiB.':'';
  }
  function receipt(data){
    if(!data||!UUID.test(data.id)||data.kind!=='upload'||!STATES.includes(data.state)||!['receiving','preparing','publishing','published'].includes(data.phase)||!Number.isSafeInteger(data.revision)||data.revision<0||!Array.isArray(data.entries)||data.entries.length>20||!Array.isArray(data.allowed_actions)||data.allowed_actions.some(x=>!['retry','cancel'].includes(x)))throw Error('Unverified upload status');
    const entries=new Set(),documents=new Set();
    for(const entry of data.entries){
      if(!entry||!UUID.test(entry.id)||entries.has(entry.id)||typeof entry.filename!=='string'||filenameLength(entry.filename)>255||!Number.isSafeInteger(entry.size)||entry.size<1)throw Error('Unverified entry');
      entries.add(entry.id);
      if(entry.document!==null){const d=entry.document;if(!d||!safeId(d.id)||documents.has(d.id)||typeof d.filename!=='string'||typeof d.effective_trashed!=='boolean'||Object.keys(d).some(k=>!['id','filename','effective_trashed'].includes(k)))throw Error('Unverified document');documents.add(d.id);}
    }
    if(['file','url','object_key','prepared_facts','lease_owner','token'].some(k=>k in data))throw Error('Unexpected private fields');
    return data;
  }
  function createController({transport,view=()=>{},makeKey,setTimer=setTimeout,clearTimer=clearTimeout}){
    let generation=0,retired=false,busy=false,mode='loading',files=[],key=null,batch=null,recent=[],message='Checking current access…',error='',transfer=null,timer=null,polls=0,inputAdmitted=false;
    const current=t=>!retired&&t===generation;
    function paint(){view({mode,busy,files:files.map(f=>({name:f.name,size:f.size})),hasOriginal:!!key&&!!files.length,batch,recent,message,error,transfer,resendAllowed:inputAdmitted&&!!key&&!!files.length&&batch?.phase==='receiving'&&batch?.state==='awaiting_action'&&batch?.error==='upload_incomplete'});}
    function stop(){if(timer!==null)clearTimer(timer);timer=null;}
    function retire(text='This upload interface is closed. Reload to check saved activity; a sent request may still complete.'){
      if(retired)return;retired=true;generation++;stop();transport.retire();files=[];key=null;batch=null;recent=[];transfer=null;busy=false;mode='retired';message=text;error='';paint();
    }
    async function access(){await transport.actor();}
    function schedule(){
      stop();if(retired||busy||!batch||TERMINAL.includes(batch.state)||batch.state==='awaiting_action')return;
      if(polls>=12){message='Automatic checking paused. Use Check saved status to read the latest outcome; nothing is resubmitted.';paint();return;}
      timer=setTimer(()=>{timer=null;polls++;void check(false);},Math.min(10000,2000*2**Math.min(polls,3)));
    }
    async function refresh(t){
      try{const data=await transport.project();if(current(t)&&batch?.state==='succeeded')transport.present(data);}catch(_){if(current(t)){message='The batch is published. Current metadata could not be refreshed; use Review updated record.';paint();}}
    }
    function accept(data){
      const next=receipt(data);
      if(batch&&next.id!==batch.id)throw Error('Wrong operation');
      if(batch&&next.revision<batch.revision)return;
      batch=next;transfer=null;
      if(TERMINAL.includes(next.state)){
        mode=next.state;files=[];inputAdmitted=false;
        message=next.state==='succeeded'?'All files in this batch are published.':next.state==='cancelled'?'Server cancellation confirmed. Private staging cleanup: '+next.cleanup+'.':'This batch ended without successful publication. Check saved activity before choosing another batch.';
      }else if(next.state==='awaiting_action'){
        mode='held';message=next.phase==='receiving'?'Original input is required. Retry explicitly to reconcile saved bytes. Missing files can only be resent from this page with its original selection and key; after reload, cancel this batch before deliberately starting another.':'Server processing needs explicit review. A normal upload replay does not authorize a retry.';
      }else{mode='processing';message=next.phase==='receiving'?'Reconciling the original transfer…':'Files are accepted. Waiting for server processing and atomic publication…';}
      paint();
    }
    async function check(manual=true){
      if(retired||busy||(!batch&&!key))return;
      stop();if(manual)polls=0;busy=true;const t=generation;paint();
      try{await access();if(!current(t))return;const data=batch?await transport.status(batch.id):await transport.lookup(key);await access();if(!current(t))return;accept(data);if(batch.state==='succeeded')await refresh(t);}
      catch(e){if(!current(t))return;if([401,403].includes(e.status)||(e.status===404&&batch)){retire('This session or record is no longer available. Open a fresh page to check access.');return;}mode='uncertain';message=e.status===404?'No saved receipt is visible yet. The original request may still complete. Check again or refresh recent activity; do not submit a new batch automatically.':'The saved outcome could not be confirmed. Check again deliberately; no mutation has been repeated.';paint();}
      finally{if(current(t)){busy=false;paint();schedule();}}
    }
    async function submit(resend=false){
      if(retired||busy||(!resend&&mode!=='ready'))return;
      if(resend&&!(inputAdmitted&&key&&files.length&&batch?.phase==='receiving'&&batch?.state==='awaiting_action'&&batch?.error==='upload_incomplete'))return;
      error=selectionError(files);if(error){paint();return;}
      if(!key)key=makeKey();
      if(typeof key!=='string'||!/^[A-Za-z0-9_-]{16,128}$/.test(key)){retire('A stable request identity could not be created. Reload before uploading.');return;}
      stop();mode='transfer';message=resend?'Resending the original files under the same request identity…':'Sending the selected files…';busy=true;transfer={loaded:0,total:null};const t=generation;paint();let uncertain=false,dispatched=false;
      try{
        await access();await transport.bootstrap();if(!current(t))return;
        dispatched=true;const data=await transport.upload(files.slice(),key,event=>{if(!current(t))return;if(event.sent){mode='waiting';message='Browser transfer finished. Waiting for server acceptance; publication is not yet confirmed.';}else if(Number.isFinite(event.loaded)&&event.loaded>=0){transfer={loaded:event.loaded,total:event.lengthComputable&&event.total>0?event.total:null};}paint();});
        await access();if(!current(t))return;accept(data);if(batch.state==='succeeded')await refresh(t);
      }catch(e){
        if(!current(t))return;
        if([401,403,404].includes(e.status)){retire('Your sign-in, workspace or parent record no longer permits this upload. Open a fresh page.');return;}
        if(!dispatched){mode='rejected';message='The file transfer was not started. Check access before deliberately choosing a new batch.';}
        else if([409,503].includes(e.status)&&['upload_state_conflict','upload_incomplete'].includes(e.details?.code)&&e.details.operation){try{accept(e.details.operation);}catch(_){mode='uncertain';message='The saved receipt could not be verified. Read saved status before another action.';uncertain=true;}}
        else if(e.status===409){mode='conflict';message='The request identity or saved state conflicts. Nothing is automatically retried. Review recent activity before continuing.';}
        else if([400,413,429].includes(e.status)){mode='rejected';message=e.status===413?'The server rejected a size, count or request limit. Review the selection before starting a new logical batch.':e.status===429?'Upload capacity is currently unavailable. Review recent activity; a new attempt requires a deliberate new batch.':'The server rejected these files or input. Review the selection and choose a new batch explicitly. File extensions do not prove valid content.';}
        else{mode='uncertain';message='The response was lost or could not be verified. The batch may have completed. Checking saved status with the original request identity…';uncertain=true;}
        transfer=null;paint();
      }finally{if(current(t)){busy=false;paint();if(uncertain)void check();else schedule();}}
    }
    async function transition(action){
      if(retired||busy||!batch||!batch.allowed_actions.includes(action))return;
      stop();busy=true;const t=generation,id=batch.id,revision=batch.revision;message=action==='retry'?'Requesting explicit server retry…':'Requesting server cancellation or pending cleanup…';paint();let reconcile=false;
      try{await access();await transport.bootstrap();if(!current(t))return;const data=await transport.transition(id,action,revision);await access();if(!current(t))return;accept(data);if(action==='retry'&&batch.phase==='receiving'&&batch.revision>revision)inputAdmitted=true;if(batch.state==='succeeded')await refresh(t);}
      catch(e){if(!current(t))return;if([401,403,404].includes(e.status)){retire('The current session or record cannot perform this action. Open a fresh page.');return;}message=e.status===409?'The revision changed. Reading current status; no retry or cancellation is repeated automatically.':'The action outcome is uncertain. Reading saved status; the mutation is not repeated.';reconcile=true;mode='uncertain';paint();}
      finally{if(current(t)){busy=false;paint();if(reconcile)void check();else schedule();}}
    }
    async function loadRecent(){
      if(retired||busy)return;stop();busy=true;const t=generation;paint();
      try{await access();const rows=await transport.recent();await access();if(!current(t))return;if(!Array.isArray(rows)||rows.length>20)throw Error('Unexpected activity');recent=rows.map(receipt);}
      catch(e){if(current(t)){if([401,403,404].includes(e.status)){retire('Saved activity is unavailable for this session or record.');return;}message='Recent activity could not be read. No upload or retry was sent.';}}
      finally{if(current(t)){busy=false;paint();schedule();}}
    }
    async function initialize(){
      const t=generation;
      try{await access();await transport.bootstrap();if(!current(t))return;const rows=await transport.recent();await access();if(!current(t))return;if(!Array.isArray(rows)||rows.length>20)throw Error('Unexpected activity');recent=rows.map(receipt);mode='ready';message='Choose files for this record. Review recent activity before beginning another batch.';paint();}
      catch(_){if(current(t))retire('Upload access could not be verified. Reload to check your session and record.');}
    }
    paint();
    return {initialize,submit,check,transition,loadRecent,retire,
      add(incoming){if(retired||busy||mode!=='ready'||key)return;const next=files.concat(Array.from(incoming));error=selectionError(next);if(!error)files=next;paint();},
      remove(index){if(retired||busy||mode!=='ready'||key)return;files=files.filter((_,i)=>i!==index);error='';paint();},
      selectRecent(id){if(retired||busy||(key&&!TERMINAL.includes(mode))||!['ready','succeeded','cancelled','failed','rejected'].includes(mode))return;const row=recent.find(x=>x.id===id);if(!row)return;generation++;stop();files=[];key=null;batch=null;inputAdmitted=false;accept(row);polls=0;void check();},
      newBatch(){if(retired||busy||!['succeeded','cancelled','failed','rejected'].includes(mode))return;generation++;stop();files=[];key=null;batch=null;inputAdmitted=false;transfer=null;polls=0;error='';mode='ready';message='Choose a new logical batch. Its request identity will be created only when you explicitly upload.';paint();},
      abort(){if(retired||!['transfer','waiting'].includes(mode))return;message='Browser transfer stopped. Server cancellation is not confirmed; a sent request may still complete.';paint();if(!transport.abortTransfer())retire('This upload was closed before a browser transfer was active. Open a fresh page to check saved activity.');},
      snapshot(){return {mode,busy,retired,hasOriginal:!!key&&!!files.length,batch,recent,files:files.map(f=>({name:f.name,size:f.size})),message,error,transfer};}
    };
  }
  function mount(env){
    const doc=env.document,form=doc.getElementById('document-upload-form');if(!form)return null;
    const el=id=>doc.getElementById(id),location=env.location,initial=location.href;let controller,context,client,binding='',active=null,lookupKey=null;
    const setTimer=env.setTimeout.bind(env),clearTimer=env.clearTimeout.bind(env);
    function closed(){return location.href!==initial||doc.visibilityState==='hidden';}
    function text(node,value){if(node.textContent!==value)node.textContent=value;}
    function link(path,allowed){const url=new URL(path,location.origin);if(url.origin!==location.origin||url.username||url.password||url.hash||!allowed(url))throw Error('Invalid internal destination');return url.pathname+url.search;}
    let config;
    try{
      config=JSON.parse(el('document-upload-config').textContent);
      if(!config.available||![config.actor,config.workspace,config.application].every(v=>typeof v==='string'&&/^[1-9]\d*$/.test(v)&&safeId(Number(v)))||!env.JTHWorkspace||!env.JTHApi)throw Error('Unavailable');
      const app='/app/w/'+config.workspace+'/applications/'+config.application+'/';
      if(config.page_path!==app+'documents/upload/'||location.pathname!==config.page_path)throw Error('Wrong view');
      const queryKeys=['q','doc_type','archived','personal','view','sort','status','selected','origin','attention','section'];
      config.review_href=link(config.review_href,u=>[app,'/app/w/'+config.workspace+'/documents/'].includes(u.pathname)&&[...u.searchParams.keys()].every(k=>queryKeys.includes(k)));
      config.library_href=link(config.library_href,u=>u.pathname==='/app/w/'+config.workspace+'/documents/'&&[...u.searchParams.keys()].every(k=>['q','doc_type','archived','personal'].includes(k)));
      context=env.JTHWorkspace.createContext();context.setActor(config.actor);context.select(config.workspace);binding=form.elements.namedItem('_jth_context')?.value||'';
    }catch(_){text(el('upload-status'),'Uploading is unavailable in this interface. Review this record or open a fresh page.');return null;}
    const prefix='/api/workspaces/'+config.workspace+'/',operations=prefix+'operations/uploads/',uploadPath=prefix+'applications/'+config.application+'/uploads/';
    async function fetchImpl(path,options){
      if(closed()){controller?.retire();throw Error('Retired');}
      const headers={...options.headers};if(binding)headers['X-JTH-Context']=binding;if(path===operations&&lookupKey)headers['Idempotency-Key']=lookupKey;
      const response=await env.fetch(path,{...options,headers,redirect:'manual'});
      if(response.redirected||response.url!==new URL(path,location.origin).href){controller?.retire('The response destination could not be verified. Open a fresh page.');throw Error('Unexpected destination');}
      return response;
    }
    let pendingUpload=null;
    client=env.JTHApi.createClient({context,fetchImpl,xhrFactory:()=>{
      const xhr=new env.XMLHttpRequest(),intent=pendingUpload;if(!intent)throw Error('Missing intent');active=xhr;
      const send=xhr.send.bind(xhr);xhr.send=body=>{xhr.setRequestHeader('Idempotency-Key',intent.key);if(binding)xhr.setRequestHeader('X-JTH-Context',binding);send(body);};
      xhr.upload.addEventListener('progress',e=>intent.progress({loaded:e.loaded,total:e.total,lengthComputable:e.lengthComputable}));xhr.upload.addEventListener('load',()=>intent.progress({sent:true}));
      xhr.addEventListener('load',()=>{if(closed()||xhr.responseURL!==new URL(uploadPath,location.origin).href||!xhr.getResponseHeader('Content-Type')?.startsWith('application/json'))controller?.retire('The upload response could not be safely displayed. Reload to read saved activity.');});
      xhr.addEventListener('loadend',()=>{if(active===xhr)active=null;});return xhr;
    }});
    async function request(path,options={}){
      const abort=new AbortController(),timer=setTimer(()=>abort.abort(),15000);
      try{return await client.request(path,{...options,signal:abort.signal});}finally{clearTimer(timer);}
    }
    const transport={
      async actor(){const me=await request('/api/auth/me');if(String(me?.id)!==config.actor||closed()){controller?.retire();throw Error('Changed identity');}},
      async bootstrap(){let timer;try{return await Promise.race([client.bootstrap(),new Promise((_,reject)=>{timer=setTimer(()=>reject(Error('Access check timed out')),15000);})]);}finally{clearTimer(timer);}},
      upload(files,key,progress){
        const body=new env.FormData();files.forEach(f=>body.append('files',f));
        pendingUpload={key,progress};
        try{return client.upload(uploadPath,body,context.capture());}finally{pendingUpload=null;}
      },
      status:id=>request(operations+id+'/'),
      lookup(key){lookupKey=key;const promise=request(operations);lookupKey=null;return promise;},
      recent:()=>request(operations+'?application_id='+config.application),
      async transition(id,action,revision){const result=await request(operations+id+'/'+action+'/',{method:'POST',body:{expected_revision:revision},withStatus:true});if(result.status!==202)throw Error('Unexpected transition');return result.data;},
      async project(){
        const abort=new AbortController(),timer=setTimer(()=>abort.abort(),15000),capture=context.capture();
        try{const response=await fetchImpl(config.page_path,{method:'GET',headers:{Accept:'application/json'},credentials:'same-origin',cache:'no-store',signal:abort.signal});if(!context.current(capture)||response.status!==200)throw Error('Unavailable');const data=await response.json();if(data.actor!==config.actor||data.workspace!==config.workspace||data.application!==config.application||!Array.isArray(data.documents)){controller?.retire('This projection belongs to another session or record. Open a fresh page.');throw Error('Wrong projection');}return data;}finally{clearTimer(timer);}
      },
      present(data){
        const rows=doc.createDocumentFragment(),seen=new Set();
        for(const d of data.documents){if(!safeId(d.id)||seen.has(d.id)||typeof d.filename!=='string'||typeof d.type_label!=='string'||!Number.isSafeInteger(d.size)||d.size<0)throw Error('Invalid document projection');seen.add(d.id);const li=doc.createElement('li'),a=doc.createElement('a');li.dataset.documentId=String(d.id);a.href='/app/w/'+config.workspace+'/documents/'+d.id+'/'+new URL(config.library_href,location.origin).search;text(a,d.filename);li.append(a,doc.createTextNode(' · '+d.type_label+' · '+bytes(d.size)));rows.append(li);}
        el('upload-current-documents').replaceChildren(rows);text(el('upload-application-status'),'Status: '+String(data.status)+' · Date applied: '+(data.date_applied||'Unknown'));
      },
      abortTransfer(){if(!active)return false;active.abort();return true;},
      retire(){context.invalidate();client.clearCsrf();binding='';active?.abort();active=null;}
    };
    function bytes(n){return n>=MiB?(n/MiB).toFixed(1)+' MiB':n.toLocaleString()+' bytes';}
    function focusable(node){
      if(!node?.isConnected||node.disabled||node.closest('[hidden],[inert]')||!node.getClientRects().length)return false;
      const style=env.getComputedStyle(node);return !['hidden','collapse'].includes(style.visibility)&&style.display!=='none';
    }
    function render(s){
      const focused=doc.activeElement;
      const actionFocused=focused&&(['upload-check','upload-retry','upload-cancel','upload-abort','upload-resend','upload-reload-recent'].includes(focused.id)||(focused.tagName==='BUTTON'&&el('upload-recent').contains(focused)));
      const ready=s.mode==='ready'&&!s.busy,terminal=TERMINAL.includes(s.mode);el('upload-files').disabled=!ready;el('upload-submit').disabled=!ready||!s.files.length;
      text(el('upload-status'),s.message);text(el('upload-selection-error'),s.error);el('upload-files').setAttribute('aria-invalid',s.error?'true':'false');
      el('upload-selection').replaceChildren();s.files.forEach((f,index)=>{const li=doc.createElement('li'),span=doc.createElement('span'),button=doc.createElement('button');text(span,f.name+' · '+bytes(f.size));button.type='button';button.className='btn';button.dataset.removeIndex=String(index);text(button,'Remove');button.setAttribute('aria-label','Remove '+f.name);button.disabled=!ready;button.addEventListener('click',()=>{controller.remove(index);(el('upload-selection').querySelector('[data-remove-index="'+index+'"]')||el('upload-files')).focus();});li.append(span,button);el('upload-selection').append(li);});
      el('upload-abort').hidden=!['transfer','waiting'].includes(s.mode);el('upload-check').disabled=s.busy||(!s.batch&&!s.hasOriginal)||s.mode==='retired';el('upload-retry').hidden=!s.batch?.allowed_actions.includes('retry');el('upload-cancel').hidden=!s.batch?.allowed_actions.includes('cancel');text(el('upload-cancel'),s.batch?.state==='cancelled'?'Request pending cleanup':'Cancel server batch');el('upload-retry').disabled=el('upload-cancel').disabled=s.busy;el('upload-resend').hidden=!s.resendAllowed;el('upload-resend').disabled=s.busy;el('upload-new').hidden=!(terminal||s.mode==='rejected');el('upload-new').disabled=s.busy;
      const p=el('upload-progress');p.hidden=!s.transfer&&s.mode!=='processing';if(s.transfer?.total){p.value=Math.min(100,100*s.transfer.loaded/s.transfer.total);text(el('upload-progress-label'),'Measured request transfer: '+Math.floor(p.value)+'%');}else{p.removeAttribute('value');text(el('upload-progress-label'),s.transfer?'Sending files — '+bytes(s.transfer.loaded)+' transferred':s.mode==='processing'?'Server processing — no percentage available':'No transfer in progress');}
      el('upload-results').replaceChildren();if(s.batch?.state==='succeeded')s.batch.entries.forEach(e=>{const li=doc.createElement('li');text(li,e.document&&!e.document.effective_trashed?'Published: '+e.document.filename:'This result is no longer a live document.');el('upload-results').append(li);});
      el('upload-recent').replaceChildren();s.recent.forEach(row=>{const li=doc.createElement('li'),span=doc.createElement('span'),button=doc.createElement('button');text(span,row.entries.length+' file(s) · '+row.state+' · '+row.phase);button.type='button';button.className='btn';text(button,'Read saved status');button.disabled=s.busy||s.hasOriginal||!['ready','succeeded','cancelled','failed','rejected'].includes(s.mode);button.addEventListener('click',()=>controller.selectRecent(row.id));li.append(span,button);el('upload-recent').append(li);});el('upload-reload-recent').disabled=s.busy||s.mode==='retired';
      if(s.mode==='retired'){el('upload-current-documents').replaceChildren();text(el('upload-application-status'),'');}
      // Repair only the action that this render made unavailable. Later status
      // reads never pull focus back after the user has moved somewhere else.
      if(actionFocused&&s.mode!=='retired'&&!closed()&&!focusable(focused)&&(doc.activeElement===focused||doc.activeElement===doc.body)&&focusable(el('upload-status')))el('upload-status').focus();
    }
    controller=createController({transport,view:render,makeKey:()=>env.crypto.randomUUID(),setTimer,clearTimer});
    form.addEventListener('submit',e=>{e.preventDefault();void controller.submit();el('upload-status').focus();});el('upload-files').addEventListener('change',e=>{controller.add(e.target.files);e.target.value='';});
    const drop=el('upload-dropzone');drop.addEventListener('dragover',e=>{e.preventDefault();if(controller.snapshot().mode==='ready')drop.classList.add('dragover');});drop.addEventListener('dragleave',()=>drop.classList.remove('dragover'));drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('dragover');controller.add(e.dataTransfer.files);});
    for(const [id,fn] of [['upload-check',()=>controller.check()],['upload-retry',()=>controller.transition('retry')],['upload-cancel',()=>controller.transition('cancel')],['upload-abort',()=>controller.abort()],['upload-resend',()=>controller.submit(true)],['upload-new',()=>{controller.newBatch();el('upload-files').focus();}],['upload-reload-recent',()=>controller.loadRecent()]])el(id).addEventListener('click',fn);
    const depart=()=>controller.retire();env.addEventListener('pagehide',depart);env.addEventListener('pageshow',e=>{if(e.persisted)depart();});env.addEventListener('popstate',depart);env.addEventListener('hashchange',depart);doc.addEventListener('visibilitychange',()=>{if(doc.visibilityState==='hidden')depart();});env.addEventListener('storage',e=>{if(e.key==='jth-session-change')depart();});
    if(env.BroadcastChannel){try{const channel=new env.BroadcastChannel('jth-session-change');channel.onmessage=depart;}catch(_){} }
    if(env.MutationObserver){let ready=doc.documentElement.hasAttribute('data-private-ready');new env.MutationObserver(()=>{const current=doc.documentElement.hasAttribute('data-private-ready');if(ready&&!current)depart();ready=ready||current;}).observe(doc.documentElement,{attributes:true,attributeFilter:['data-private-ready']});}
    if(closed())depart();else void controller.initialize();return controller;
  }
  return {createController,mount,selectionError,receipt};
});
