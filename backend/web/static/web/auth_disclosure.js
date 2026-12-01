/* Ephemeral ordinary-Django disclosure consumer. Existing APIs alone authorize mutations.
 * No persistence, automatic mutation, cross-document secret handoff, or mutation retry.
 * Disposal releases application references; it cannot erase browser/OS memory or images.
 */
(function(root,factory){
  'use strict';const api=factory();
  if(typeof module==='object'&&module.exports)module.exports=api;
  else root.document.addEventListener('DOMContentLoaded',()=>api.mount(root),{once:true});
})(typeof window==='object'?window:globalThis,function(){
  'use strict';
  const BEGIN='/api/auth/mfa/enroll/begin',CONFIRM='/api/auth/mfa/enroll/confirm';
  const codeFormat=code=>typeof code==='string'&&/^\d{6}$/.test(code.trim());
  function createController({client,privacy,actor,render,showCodeError=()=>{},go,target}){
    let phase='initial',generation=0,busy=false,material=null,binding=null,codes=null,codeError='';
    function codeFeedback(message){
      if(message===codeError)return;
      codeError=message;showCodeError(message);
    }
    function paint(message=''){
      if(!message)message=phase==='setup'?'Add the displayed key to your authenticator, then deliberately confirm a code.'
        :phase==='recovery'?'Setup completed. Save the one-time recovery codes before continuing.'
        :phase==='idle'?'Setup has not started. Choose an explicit action.':'';
      render({phase,busy,message,...(phase==='setup'&&material?{material}:{}),...(phase==='recovery'&&codes?{codes}:{})});
    }
    function retire(message='This display is closed. Open a fresh page to check current setup; nothing is restarted automatically.'){
      if(phase==='retired')return;
      generation++;phase='retired';busy=false;material=null;binding=null;codes=null;codeFeedback('');
      paint(message);void client.dispose();
    }
    function current(ticket){return phase!=='retired'&&!privacy.retired&&ticket===generation;}
    async function checked(ticket,validation){
      const valid=await validation;
      if(!current(ticket)||!valid){retire();return false;}return true;
    }
    async function initialize(){
      if(phase!=='initial')return;
      const ticket=generation;
      if(!privacy.arm(actor)){retire();return;}
      if(!await checked(ticket,privacy.confirmationOnly()))return;
      phase='idle';paint('Setup has not started. Choose an explicit action.');
    }
    async function begin(){
      if(phase!=='idle'||busy)return;busy=true;paint();const ticket=generation;
      try{
        if(!await checked(ticket,privacy.confirmationOnly()))return;
        let response=await client.request(BEGIN,{method:'POST',withEnrollmentDisclosure:true});
        if(!current(ticket)){retire();return;}
        const b=response.enrollmentDisclosure,r=response.data;
        if(typeof b!=='string'||!/^ed1\.[0-9a-f]{64}$/.test(b)||!r||typeof r.secret!=='string'
          ||! /^[A-Z2-7]{16,128}$/.test(r.secret)||typeof r.otpauth_uri!=='string'||r.otpauth_uri.length>4096)throw Error('protocol');
        const uri=new URL(r.otpauth_uri);
        if(uri.protocol!=='otpauth:'||uri.hostname!=='totp'||uri.username||uri.password||uri.searchParams.get('secret')!==r.secret)throw Error('protocol');
        // The original binding comes ONLY from this issuance response. Passive
        // validation may reject it, never replace it with another attempt's value.
        binding=b;
        if(!await checked(ticket,privacy.enrollment(binding)))return;
        material={secret:r.secret,otpauth_uri:r.otpauth_uri,qr_svg:typeof r.qr_svg==='string'?r.qr_svg:''};
        response=null;phase='setup';
      }catch(_){if(current(ticket))retire('Setup may have started, but its response could not be safely displayed. Do not assume a retry is harmless. Check a fresh page before deliberately restarting.');}
      finally{if(current(ticket)){busy=false;paint();}}
    }
    async function resume(){
      if(phase!=='idle'||busy)return;busy=true;const ticket=generation;
      try{
        if(!await checked(ticket,privacy.confirmationOnly()))return;
        phase='confirm-only';paint('Confirm only if you already configured an authenticator. The current server attempt may differ from the one you previously saw. No key was retrieved or restarted.');
      }finally{if(current(ticket)){busy=false;paint('Enter a code from the authenticator you configured. If another session changed setup, an explicit restart may be needed.');}}
    }
    async function confirm(code){
      if(!['setup','confirm-only'].includes(phase)||busy||privacy.retired)return;
      if(!codeFormat(code)){codeFeedback('Enter the 6-digit code from your authenticator.');return;}
      codeFeedback('');
      const prior=phase,ticket=generation;busy=true;phase='confirming';paint('Checking your code. Setup material is concealed.');
      try{
        if(!await checked(ticket,prior==='setup'?privacy.confirming():privacy.confirmationOnly()))return;
        let response=await client.request(CONFIRM,{method:'POST',body:{code:code.trim()}});code='';
        if(!current(ticket)){retire();return;}
        material=null;binding=null; // Successful confirmation permanently retires the key.
        const issued=response.data?.recovery_codes;
        if(!Array.isArray(issued)||issued.length!==10||new Set(issued).size!==10||issued.some(x=>typeof x!=='string'||! /^[A-Za-z0-9-]{9,32}$/.test(x)))throw Error('protocol');
        if(!await checked(ticket,privacy.recovery()))return;
        codes=issued.slice();response=null;phase='recovery';
      }catch(error){
        code='';if(!current(ticket)){retire();return;}
        if(error?.code==='mfa_invalid_code'){
          if(!await checked(ticket,prior==='setup'?privacy.enrollment(binding):privacy.confirmationOnly()))return;
          phase=prior;busy=false;paint('That code was rejected. Check your authenticator. Another session may have changed setup. Submit again only deliberately.');return;
        }
        retire('Confirmation may have completed even though its response was lost or rejected. Codes issued by a successful confirmation cannot be retrieved again. Do not repeat the request to obtain another copy. Use a configured factor or ask your account administrator for assisted reset.');
      }finally{if(current(ticket)&&busy){busy=false;paint();}}
    }
    function leave(){if(phase==='retired')return;retire();privacy.invalidate();go(target);}
    return{initialize,begin,resume,confirm,retire,leave,
      editCode(code){
        if(['setup','confirm-only'].includes(phase)&&!busy&&!privacy.retired&&codeError&&codeFormat(code))codeFeedback('');
      },
      continue(acknowledged){if(phase!=='recovery'||busy||acknowledged!==true||privacy.retired)return false;leave();return true;},
      get state(){return phase;}};
  }
  function mount(env){
    const doc=env.document,node=doc.getElementById('disclosure');if(!node)return;
    const privacy=env.jthOrdinaryPrivacy;
    if(!privacy||!env.JTHAuthClient||env.JTH_GATEWAY||env.jthGatewaySession
      ||env.getComputedStyle(doc.documentElement).getPropertyValue('--jth-disclosure-css').trim()!=='ready')return;
    const actor=Number(node.dataset.actor);let target;
    try{target=new env.URL(node.dataset.continue,env.location.origin);if(target.origin!==env.location.origin||target.pathname!=='/auth/continue/'||target.hash)return;}catch(_){return;}
    const get=id=>doc.getElementById('disclosure-'+id),client=env.JTHAuthClient.createClient();
    let lastPhase='',controller;
    function qr(svg){
      if(!svg||svg.length>200000||/<!/i.test(svg))return null;
      const parsed=new env.DOMParser().parseFromString(svg,'image/svg+xml'),source=parsed.documentElement;
      const ns='http://www.w3.org/2000/svg';
      if(source.localName!=='svg'||source.namespaceURI!==ns||source.querySelector('parsererror'))return null;
      function copy(el){
        if(el.namespaceURI!==ns||!['svg','g','path','rect'].includes(el.localName))throw Error('unsupported QR');
        const out=doc.createElementNS(ns,el.localName);
        for(const attr of el.attributes){
          if(['xmlns','version','width','height','class'].includes(attr.name))continue;
          const safe=attr.name==='d'?/^[MLHVZmlhvz0-9.,\s-]+$/.test(attr.value)
            :['fill','stroke'].includes(attr.name)?/^(black|white|none|#[0-9a-fA-F]{3,6})$/.test(attr.value)
            :attr.name==='transform'?/^scale\([0-9]{1,2}(\.[0-9]+)?\)$/.test(attr.value)
            :['x','y','viewBox'].includes(attr.name)&&/^[0-9.\s-]+$/.test(attr.value);
          if(!safe)throw Error('unsupported QR attribute');out.setAttribute(attr.name,attr.value);
        }
        for(const child of el.children)out.append(copy(child));return out;
      }
      try{
        const width=source.getAttribute('width'),height=source.getAttribute('height');
        if(!/^[0-9]{1,4}$/.test(width)||!/^[0-9]{1,4}$/.test(height)||Number(width)<1||Number(height)<1)return null;
        const out=copy(source);out.setAttribute('viewBox','0 0 '+width+' '+height);out.setAttribute('width','240');out.setAttribute('height','240');out.setAttribute('role','img');out.setAttribute('aria-label','Authenticator setup QR code');return out;
      }catch(_){return null;}
    }
    function render(s){
      const terminal=s.phase==='retired',changed=s.phase!==lastPhase;
      get('material').replaceChildren();get('codes').replaceChildren();
      get('material').hidden=!s.material;get('recovery').hidden=!s.codes;
      get('confirm').hidden=!['setup','confirm-only'].includes(s.phase);
      get('controls').disabled=s.busy||terminal||s.phase==='initial';
      for(const id of ['begin','resume']){get(id).disabled=s.busy||s.phase!=='idle';get(id).hidden=s.phase!=='idle';}
      if(s.material){
        const image=qr(s.material.qr_svg);if(image)get('material').append(image);
        const label=doc.createElement('p');label.textContent='Add this key manually if needed:';
        const key=doc.createElement('code');key.textContent=s.material.secret;
        get('material').append(label,key);
      }
      if(s.codes)for(const value of s.codes){const li=doc.createElement('li');li.textContent=value;get('codes').append(li);}
      if(s.phase!=='recovery')get('saved').checked=false;
      get('continue').disabled=s.phase!=='recovery'||!get('saved').checked;
      if(!['setup','confirm-only'].includes(s.phase))get('code').value='';
      if(terminal){get('leave-warning').hidden=true;get('controls').inert=true;doc.documentElement.removeAttribute('data-disclosure-ready');}
      if(s.message)get('status').textContent=s.message;
      if(changed&&s.phase==='recovery')doc.getElementById('recovery-heading').focus();
      else if(changed&&['setup','confirm-only'].includes(s.phase))get('code').focus();
      lastPhase=s.phase;
    }
    function showCodeError(message){
      get('code').setAttribute('aria-invalid',message?'true':'false');
      get('code-error').textContent=message;get('code-error').hidden=!message;
    }
    controller=createController({client,privacy,actor,render,showCodeError,go:url=>env.location.assign(url),target:target.pathname+target.search});
    privacy.onRetire(()=>controller.retire());
    get('begin').addEventListener('click',()=>void controller.begin());
    get('resume').addEventListener('click',()=>void controller.resume());
    get('confirm').addEventListener('submit',e=>{
      e.preventDefault();void controller.confirm(get('code').value);
      if(get('code').getAttribute('aria-invalid')==='true'&&doc.activeElement!==get('code'))get('code').focus();
    });
    get('code').addEventListener('input',()=>controller.editCode(get('code').value));
    get('saved').addEventListener('change',()=>{get('continue').disabled=!get('saved').checked;});
    get('continue').addEventListener('click',()=>controller.continue(get('saved').checked));
    get('leave').addEventListener('click',()=>{get('leave-warning').hidden=false;get('stay').focus();});
    get('stay').addEventListener('click',()=>{get('leave-warning').hidden=true;get('leave').focus();});
    get('leave-confirm').addEventListener('click',()=>controller.leave());
    // Existing page links must offer a deliberate departure before destroying an
    // active one-time display. Browser navigation still uses terminal retirement.
    node.addEventListener('click',e=>{
      const link=e.target.closest?.('a');if(!link)return;
      if(['setup','confirm-only','confirming','recovery'].includes(controller.state)){
        e.preventDefault();get('leave-warning').hidden=false;get('stay').focus();
      }
    });
    doc.documentElement.setAttribute('data-disclosure-ready','true');
    void controller.initialize();
    env.jthDisclosure={get state(){return controller.state;}}; // Non-sensitive diagnostics only.
  }
  return{createController,mount};
});
