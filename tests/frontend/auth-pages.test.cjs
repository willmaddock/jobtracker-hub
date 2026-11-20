/* Deterministic controller tests: no network, real accounts or browser dependencies. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createController, mount} = require('../../backend/web/static/web/auth.js');
const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => {resolve=a;reject=b;});return {promise,resolve,reject}; };
function fixture(action='password', handler=async()=>({status:200,data:{}}), continuation) {
  const states=[],calls=[],paths=[];let clears=0,cancels=0,disposes=0;
  const controller=createController({action,client:{
    request(path,options){calls.push({path,options});return handler(path,options);},
    async cancel(){cancels++;},async dispose(){disposes++;}
  },onState:s=>states.push(s),clearSensitive:()=>clears++,navigate:p=>paths.push(p),continuation});
  return {controller,states,calls,paths,get clears(){return clears;},get cancels(){return cancels;},get disposes(){return disposes;}};
}
const password={username:'synthetic',password:'PASSWORD-CANARY'};

test('mount/controller creation makes no authentication requests',()=>{
  const f=fixture();assert.equal(f.calls.length,0);assert.equal(f.states.at(-1).phase,'ready');
  assert.throws(()=>fixture('passkey'),/Unsupported/);
});
test('password action uses exact existing API then checks server state regardless of JSON claims',async()=>{
  for(const data of [{}, {mfa_required:true}, {mfa_enrollment_required:true}, {verified:true,workspaces:[{name:'PRIVATE-CANARY'}]}]){
    const f=fixture('password',async()=>({status:200,data}));await f.controller.submit(password);
    assert.deepEqual(f.calls.map(x=>x.path),['/api/auth/login']);assert.deepEqual(f.calls[0].options,{method:'POST',body:password});
    assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(f.states.at(-1).phase,'checking');
    assert.equal(JSON.stringify(f.states).includes('PRIVATE-CANARY'),false);assert.equal(JSON.stringify(f.states).includes('PASSWORD-CANARY'),false);
  }
});
test('TOTP entry remains a trimmed single six-digit field',async()=>{
  const f=fixture('totp');await f.controller.submit({code:' 123456 '});
  assert.deepEqual(f.calls[0],{path:'/api/auth/mfa/verify',options:{method:'POST',body:{code:'123456'}}});
  const bad=fixture('totp');for(const code of ['12345','abcdef','recovery-code','12 3456'])await bad.controller.submit({code});
  assert.equal(bad.calls.length,0);assert.equal(bad.states.at(-1).code,'validation_error');
});
test('duplicate submissions are ignored while an operation is active',async()=>{
  const pending=deferred(),f=fixture('password',()=>pending.promise);
  const first=f.controller.submit(password);await f.controller.submit(password);assert.equal(f.calls.length,1);
  assert.ok(f.clears>0);pending.resolve({status:200});await first;await f.controller.submit(password);assert.equal(f.calls.length,1);
});
test('invalid credentials and invalid codes retain status/code and permit only deliberate retries',async()=>{
  for(const [action,code] of [['password','invalid_credentials'],['totp','mfa_invalid_code']]){
    const f=fixture(action,async()=>{throw {code,status:401,kind:'http',message:'PASSWORD-CANARY'};});
    const input=action==='password'?password:{code:'123456'};await f.controller.submit(input);
    assert.equal(f.states.at(-1).code,code);assert.equal(f.states.at(-1).status,401);assert.equal(f.calls.length,1);
    assert.deepEqual(f.paths,[]);assert.equal(JSON.stringify(f.states).includes('PASSWORD-CANARY'),false);
    await f.controller.submit(input);assert.equal(f.calls.length,2);
  }
});
test('lockout, expiry and CSRF failure require state recheck without replay',async()=>{
  for(const code of ['mfa_locked','mfa_session_expired','authentication_required','csrf_failed','mfa_not_enrolled']){
    const f=fixture('totp',async()=>{throw {code,status:code==='csrf_failed'?403:401,kind:'http'};});
    await f.controller.submit({code:'123456'});await f.controller.submit({code:'123456'});
    assert.equal(f.states.at(-1).phase,'blocked');assert.equal(f.states.at(-1).code,code);assert.equal(f.calls.length,1);
  }
});
test('throttling exposes validated transport Retry-After without automatic resubmission',async()=>{
  const f=fixture('password',async()=>{throw {code:'throttled',status:429,kind:'throttled',retryAfter:'60'};});
  await f.controller.submit(password);assert.equal(f.states.at(-1).retryAfter,'60');assert.equal(f.states.at(-1).status,429);
  assert.equal(f.calls.length,1);assert.deepEqual(f.paths,[]);
});
test('network/timeout/protocol/server uncertainty cannot manufacture success or replay',async()=>{
  for(const kind of ['network','timeout','protocol','server','cancelled']){
    const f=fixture('password',async()=>{throw {kind,status:kind==='server'?503:0};});
    await f.controller.submit(password);await f.controller.submit(password);
    assert.equal(f.states.at(-1).phase,'blocked');assert.match(f.states.at(-1).message,/may have reached/);
    assert.equal(f.calls.length,1);assert.deepEqual(f.paths,[]);
  }
});
test('cancelled late success is discarded and cancellation does not claim server rollback',async()=>{
  const late=deferred(),f=fixture('password',()=>late.promise);const action=f.controller.submit(password);
  await f.controller.stop();assert.equal(f.cancels,1);assert.match(f.states.at(-1).message,/may already have reached/);
  late.resolve({status:200,data:{verified:true}});await action;assert.deepEqual(f.paths,[]);
  await f.controller.submit(password);assert.equal(f.calls.length,1);
});
test('page abandonment discards stale responses after account switching/navigation',async()=>{
  const late=deferred(),f=fixture('totp',()=>late.promise);const action=f.controller.submit({code:'123456'});
  await f.controller.abandon();late.resolve({status:200});await action;
  assert.equal(f.disposes,1);assert.equal(f.states.at(-1).phase,'left');assert.deepEqual(f.paths,[]);
});
test('switching to authenticator app clears idle codes without focus or navigation',async()=>{
  const f=fixture('totp');await f.controller.hidden();assert.equal(f.calls.length,0);assert.deepEqual(f.paths,[]);
  assert.ok(f.clears>0);await f.controller.submit({code:'123456'});assert.equal(f.calls.length,1);
});
test('hidden in-flight requests become uncertain and cannot be repeated',async()=>{
  const late=deferred(),f=fixture('totp',()=>late.promise);const action=f.controller.submit({code:'123456'});
  await f.controller.hidden();late.reject({kind:'cancelled'});await action;
  assert.equal(f.states.at(-1).phase,'blocked');assert.equal(f.cancels,1);assert.deepEqual(f.paths,[]);
});
test('unexpected resolved status cannot be mistaken for API success',async()=>{
  const f=fixture('password',async()=>({status:204,data:{verified:true}}));await f.controller.submit(password);
  assert.equal(f.states.at(-1).phase,'blocked');assert.deepEqual(f.paths,[]);
});

function domFixture(action='password'){
  const handlers={},events={},ids={};
  const el=(id,extra={})=>ids[id]={textContent:'',hidden:true,disabled:true,value:'',type:'text',name:id,
    querySelectorAll(){return [];},
    attrs:{},dataset:{},setAttribute(k,v){this.attrs[k]=v;},addEventListener(k,v){(handlers[id]??={})[k]=v;},...extra};
  el('auth-form',{dataset:{authAction:action},querySelectorAll(){return action==='password'?[ids.username,ids.password]:[ids.code];}});
  for(const id of ['auth-fields','auth-status','auth-error','auth-error-meta','auth-recheck','auth-cancel','password-toggle','username','password'])el(id);
  ids.password.type='password';
  if(action!=='password')el('code');
  if(['email','primary-email'].includes(action)){el('email-send-form');el('email-send');}
  if(action==='primary-email'){el('email');ids['email-send-form'].querySelectorAll=()=>[ids.email];}
  const pending=deferred(),calls=[],paths=[];
  const env={document:{hidden:false,getElementById:id=>ids[id],addEventListener:(k,v)=>{events[k]=v;}},
    location:{replace:p=>paths.push(p)},addEventListener:(k,v)=>{events[k]=v;},
    JTHAuthClient:{createClient:()=>({request:(...args)=>{calls.push(args);return pending.promise;},cancel:async()=>{},dispose:async()=>{}})}};
  return {env,ids,handlers,events,pending,calls,paths};
}
test('DOM enhancement labels toggle, clears credentials, disables duplicate submissions and never focuses',async()=>{
  const f=domFixture();mount(f.env);assert.equal(f.calls.length,0);assert.equal(f.ids['auth-fields'].disabled,false);
  f.ids.password.value='PASSWORD-CANARY';f.handlers['password-toggle'].click();assert.equal(f.ids.password.type,'text');
  assert.equal(f.ids['password-toggle'].attrs['aria-pressed'],'true');
  f.ids.username.value='synthetic';f.handlers['auth-form'].submit({preventDefault(){}});
  assert.equal(f.ids.password.value,'');assert.equal(f.ids.password.type,'password');assert.equal(f.ids['auth-fields'].disabled,true);
  f.pending.reject({code:'invalid_credentials',status:401,kind:'http'});await new Promise(r=>setImmediate(r));
  assert.equal(f.ids.password.attrs['aria-invalid'],'true');
  assert.equal(f.ids['auth-error'].dataset.httpStatus,'401');assert.equal(f.ids['auth-error'].dataset.code,'invalid_credentials');
  assert.equal(f.ids['auth-error-meta'].textContent,'');
});
test('BFCache restoration clears restored credentials and re-evaluates only through fixed server GET',()=>{
  const f=domFixture();mount(f.env);f.ids.username.value='old account';f.ids.password.value='PASSWORD-CANARY';
  f.events.pageshow({persisted:true});assert.equal(f.ids.password.value,'');assert.equal(f.ids.username.value,'');
  assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(f.calls.length,0);assert.equal(f.ids['auth-fields'].disabled,true);
});
test('gateway or absent transport never enables the form',()=>{
  for(const flag of ['JTH_GATEWAY','JTH_GATEWAY_LOGIN','jthGatewaySession']){
    const f=domFixture();f.env[flag]=true;mount(f.env);assert.equal(f.ids['auth-fields'].disabled,true);assert.equal(f.calls.length,0);
  }
  const f=domFixture();delete f.env.JTHAuthClient;mount(f.env);assert.equal(f.ids['auth-fields'].disabled,true);
});
test('read-only guidance pages re-evaluate BFCache state without constructing an API client',()=>{
  const events={},paths=[];
  mount({document:{getElementById:()=>null},addEventListener:(k,v)=>{events[k]=v;},location:{replace:p=>paths.push(p)}});
  events.pageshow({persisted:false});assert.deepEqual(paths,[]);
  events.pageshow({persisted:true});assert.deepEqual(paths,['/auth/continue/']);
});

test('recovery passes saved text unchanged to the authority without local format policy',async()=>{
  for(const code of ['saved-code-with-hyphens','  pasted code  ','x','a'.repeat(80),'保存したコード']){
    const f=fixture('recovery',async()=>{throw {status:400,code:'validation_error',kind:'http'};});
    await f.controller.submit({code});assert.deepEqual(f.calls[0],{path:'/api/auth/mfa/verify',options:{method:'POST',body:{code}}});
    assert.deepEqual(f.paths,[]);assert.equal(f.states.at(-1).code,'validation_error');
  }
});
test('recovery completion uses fixed server recheck and never publishes the submitted code',async()=>{
  const f=fixture('recovery');await f.controller.submit({code:'RECOVERY-CANARY'});
  assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(JSON.stringify(f.states).includes('RECOVERY-CANARY'),false);
  const bad=fixture('recovery',async()=>{throw {status:401,code:'mfa_invalid_code',kind:'http'};});
  await bad.controller.submit({code:'used-code'});assert.match(bad.states.at(-1).message,/saved, unused/);
});
test('email sending requires explicit action and sends no destination or provenance fields',async()=>{
  const f=fixture('email');assert.equal(f.calls.length,0);
  await f.controller.sendEmail({address:'attacker@example.test',primary_method:'password'});
  assert.deepEqual(f.calls,[{path:'/api/auth/mfa/email/send',options:{method:'POST',body:{}}}]);
  assert.equal(f.states.at(-1).phase,'sent');assert.deepEqual(f.paths,[]);
  const reload=fixture('email');assert.equal(reload.calls.length,0);
});
test('existing emailed code can be verified without an automatic send',async()=>{
  const f=fixture('email');await f.controller.submit({code:'EMAIL-CANARY',address:'arbitrary',primary_method:'password'});
  assert.deepEqual(f.calls,[{path:'/api/auth/mfa/email/verify',options:{method:'POST',body:{code:'EMAIL-CANARY'}}}]);
  assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(JSON.stringify(f.states).includes('EMAIL-CANARY'),false);
});
test('email send and verification share one duplicate-submission guard',async()=>{
  const pending=deferred(),f=fixture('email',()=>pending.promise);
  const first=f.controller.sendEmail();await f.controller.sendEmail();await f.controller.submit({code:'123456'});
  assert.equal(f.calls.length,1);pending.resolve({status:200});await first;
  await f.controller.submit({code:'123456'});assert.equal(f.calls.length,2);assert.equal(f.calls[1].path,'/api/auth/mfa/email/verify');
});
test('resend denial preserves Retry-After and allows deliberate verification of an existing code',async()=>{
  const f=fixture('email',async path=>{if(path.endsWith('/send'))throw {code:'email_code_wait',status:429,retryAfter:'45',kind:'throttled'};return {status:200};});
  await f.controller.sendEmail();assert.equal(f.states.at(-1).code,'email_code_wait');assert.equal(f.states.at(-1).retryAfter,'45');
  assert.equal(f.calls.length,1);await f.controller.submit({code:'123456'});assert.deepEqual(f.paths,['/auth/continue/']);
});
test('ineligible email-method response blocks both actions without inventing eligibility',async()=>{
  const f=fixture('email',async()=>{throw {code:'mfa_method_not_allowed',status:403,kind:'authorization'};});
  await f.controller.submit({code:'123456'});await f.controller.sendEmail();await f.controller.submit({code:'123456'});
  assert.equal(f.calls.length,1);assert.equal(f.states.at(-1).phase,'blocked');assert.deepEqual(f.paths,[]);
});
test('interrupted send outcome is uncertain, never automatically resent and stale success is ignored',async()=>{
  const late=deferred(),f=fixture('email',()=>late.promise);const first=f.controller.sendEmail();await f.controller.stop();
  late.resolve({status:200});await first;await f.controller.sendEmail();assert.equal(f.calls.length,1);
  assert.equal(f.states.at(-1).phase,'blocked');assert.match(f.states.at(-1).message,/may already have reached/);
});
test('expired emailed-code errors remain stable and clear code without a send or invented countdown',async()=>{
  const f=fixture('email',async()=>{throw {code:'email_code_invalid',status:401,kind:'http'};});
  await f.controller.submit({code:'expired'});assert.equal(f.states.at(-1).code,'email_code_invalid');
  assert.equal(f.states.at(-1).retryAfter,null);assert.equal(f.calls.length,1);assert.ok(f.clears>0);
});
test('email DOM enables explicit send and verify together, and disables both while busy',async()=>{
  const f=domFixture('email');mount(f.env);assert.equal(f.calls.length,0);assert.equal(f.ids['email-send'].disabled,false);
  f.ids.code.value='EMAIL-CANARY';f.handlers['email-send-form'].submit({preventDefault(){}});
  assert.equal(f.ids.code.value,'');assert.equal(f.ids['auth-fields'].disabled,true);assert.equal(f.ids['email-send'].disabled,true);
  f.pending.reject({code:'email_code_wait',status:429,retryAfter:'45',kind:'throttled'});await new Promise(r=>setImmediate(r));
  assert.equal(f.ids.code.attrs['aria-invalid'],'false');assert.equal(f.ids['auth-error'].dataset.code,'email_code_wait');
  assert.match(f.ids['auth-error-meta'].textContent,/45 seconds/);assert.equal(f.ids['email-send'].disabled,false);
});
test('recovery and emailed forms clear secrets on BFCache/page departure without replay',()=>{
  for(const action of ['recovery','email']){
    const f=domFixture(action);mount(f.env);f.ids.code.value='CODE-CANARY';f.events.pageshow({persisted:true});
    assert.equal(f.ids.code.value,'');assert.equal(f.calls.length,0);assert.deepEqual(f.paths,['/auth/continue/']);
  }
});

async function primaryFixture(handler=async()=>({status:200,data:{}})) {
  const f=fixture('primary-email',(path,options)=>path==='/api/auth/options'
    ? Promise.resolve({status:200,data:{email_signin:true,signup_open:true}}) : handler(path,options));
  await f.controller.initialize();return f;
}
const emailEntry={email:'synthetic@example.test',code:'PRIMARY-CODE-CANARY'};
test('primary email checks options once, with no automatic issuance or signup state',async()=>{
  const f=fixture('primary-email',async()=>({status:200,data:{email_signin:true,signup_open:true}}));
  assert.equal(f.states.at(-1).phase,'loading');assert.equal(f.calls.length,0);
  await f.controller.submit(emailEntry);await f.controller.sendEmail(emailEntry);assert.equal(f.calls.length,0);
  await f.controller.initialize();await f.controller.initialize();
  assert.deepEqual(f.calls,[{path:'/api/auth/options',options:{method:'GET'}}]);
  assert.equal(f.states.at(-1).phase,'ready');assert.deepEqual(f.paths,[]);
  assert.equal(JSON.stringify(f.states).includes('signup'),false);
});
test('disabled or malformed options fail closed without a primary email submission',async()=>{
  for(const data of [{email_signin:false},{email_signin:'true'},{}]){
    const f=fixture('primary-email',async()=>({status:200,data}));await f.controller.initialize();
    await f.controller.sendEmail(emailEntry);await f.controller.submit(emailEntry);
    assert.equal(f.calls.length,1);assert.equal(f.states.at(-1).phase,'blocked');assert.deepEqual(f.paths,[]);
  }
});
test('primary request sends only email and always gives generic acknowledgment',async()=>{
  for(const data of [{sent:true},{sent:false,new_account:true,workspaces:['PRIVATE-CANARY']}]){
    const f=await primaryFixture(async()=>({status:200,data}));
    await f.controller.sendEmail({...emailEntry,primary_method:'password',signup_open:true});
    assert.deepEqual(f.calls[1],{path:'/api/auth/email/start',options:{method:'POST',body:{email:emailEntry.email}}});
    assert.match(f.states.at(-1).message,/If this address is eligible/);assert.deepEqual(f.paths,[]);
    assert.equal(JSON.stringify(f.states).includes('PRIVATE-CANARY'),false);
    assert.equal(JSON.stringify(f.states).includes(emailEntry.email),false);
  }
});
test('primary code verification needs no send and rechecks all successful response phases',async()=>{
  for(const data of [{mfa_required:true},{mfa_enrollment_required:true},{verified:true,workspaces:['PRIVATE-CANARY']}]){
    const f=await primaryFixture(async()=>({status:200,data}));await f.controller.submit({...emailEntry,signup_open:true});
    assert.deepEqual(f.calls[1],{path:'/api/auth/email/verify',options:{method:'POST',body:emailEntry}});
    assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(JSON.stringify(f.states).includes('PRIMARY-CODE-CANARY'),false);
    assert.equal(JSON.stringify(f.states).includes('PRIVATE-CANARY'),false);
  }
});
test('primary request and verification serialize explicit operations without duplicate sends',async()=>{
  const late=deferred(),f=await primaryFixture(()=>late.promise);const sending=f.controller.sendEmail(emailEntry);
  await f.controller.sendEmail(emailEntry);await f.controller.submit(emailEntry);assert.equal(f.calls.length,2);
  late.resolve({status:200});await sending;await f.controller.submit(emailEntry);
  assert.equal(f.calls.length,3);assert.deepEqual(f.paths,['/auth/continue/']);
});
test('primary resend throttling retains server guidance and permits an existing code',async()=>{
  const f=await primaryFixture(async path=>{if(path.endsWith('/start'))throw {status:429,code:'email_code_wait',kind:'throttled',retryAfter:'60'};return {status:200};});
  await f.controller.sendEmail(emailEntry);assert.equal(f.states.at(-1).retryAfter,'60');
  assert.equal(f.calls.length,2);await f.controller.submit(emailEntry);assert.deepEqual(f.paths,['/auth/continue/']);
});
test('invalid and expired primary codes permit deliberate retry without automatic sending',async()=>{
  const f=await primaryFixture(async()=>{throw {status:401,code:'email_code_invalid',kind:'http',message:emailEntry.code};});
  await f.controller.submit(emailEntry);assert.equal(f.calls.length,2);assert.equal(f.states.at(-1).phase,'error');
  assert.equal(f.states.at(-1).retryAfter,null);assert.equal(JSON.stringify(f.states).includes(emailEntry.code),false);
  await f.controller.submit(emailEntry);assert.equal(f.calls.length,3);assert.deepEqual(f.paths,[]);
});
test('primary CSRF, disabled feature and delivery failures block without replay',async()=>{
  for(const error of [{status:403,code:'csrf_failed',kind:'csrf'},
    {status:404,code:'email_signin_unavailable',kind:'http'},{status:502,code:'email_code_send_failed',kind:'server'}]){
    const f=await primaryFixture(async()=>{throw error;});await f.controller.sendEmail(emailEntry);
    await f.controller.sendEmail(emailEntry);await f.controller.submit(emailEntry);
    assert.equal(f.calls.length,2);assert.equal(f.states.at(-1).phase,'blocked');assert.deepEqual(f.paths,[]);
  }
});
test('primary cancellation and departure ignore delayed success after account switching',async()=>{
  for(const operation of ['stop','abandon']){
    const late=deferred(),f=await primaryFixture(()=>late.promise);const pending=f.controller.submit(emailEntry);
    await f.controller[operation]();late.resolve({status:200,data:{verified:true}});await pending;
    assert.deepEqual(f.paths,[]);assert.equal(f.calls.length,2);
  }
});
test('primary validation accepts no destination or code omissions and sends no request',async()=>{
  const f=await primaryFixture();for(const values of [{},{email:' '},{code:'123456'}])await f.controller.submit(values);
  await f.controller.sendEmail({email:' '});assert.equal(f.calls.length,1);assert.ok(f.clears>0);
});
test('primary DOM preserves current-page address across requests but wipes it on lifecycle departure',async()=>{
  const f=domFixture('primary-email');mount(f.env);assert.equal(f.calls[0][0],'/api/auth/options');
  assert.equal(f.ids.email.disabled,true);f.pending.resolve({status:200,data:{email_signin:true}});
  await new Promise(r=>setImmediate(r));assert.equal(f.ids.email.disabled,false);
  f.ids.email.value=emailEntry.email;f.ids.code.value=emailEntry.code;
  f.handlers['email-send-form'].submit({preventDefault(){}});await new Promise(r=>setImmediate(r));
  assert.equal(f.ids.email.value,emailEntry.email);assert.equal(f.ids.code.value,'');
  assert.equal(f.calls[1][0],'/api/auth/email/start');
  f.env.document.hidden=true;f.events.visibilitychange();assert.equal(f.ids.email.value,'');
  f.ids.email.value=emailEntry.email;f.ids.code.value=emailEntry.code;f.events.pageshow({persisted:true});
  assert.equal(f.ids.email.value,'');assert.equal(f.ids.code.value,'');assert.deepEqual(f.paths,['/auth/continue/']);
});

test('server-rendered continuation is page-local and authentication JSON cannot replace it',async()=>{
  const first='/auth/continue/?next=%2Fapp%2Faccount%2Fpreferences%2F';
  const second='/auth/continue/?next=%2Fapp%2Fw%2F17%2Fpipeline%2F';
  for(const target of [first,second]){
    const f=fixture('password',async()=>({status:200,data:{redirect:'https://outside.example/',next:'/admin/',verified:true}}),target);
    await f.controller.submit(password);assert.deepEqual(f.paths,[target]);
    assert.equal(f.calls[0].options.body.next,undefined);assert.equal(f.calls.length,1);
  }
});
test('continuation navigation cannot target an arbitrary path, origin or unsupported parameter',async()=>{
  for(const value of ['https://outside.example/auth/continue/','//outside.example/auth/continue/',
    '/app/','/auth/continue/../outside','/auth/continue/%2e%2e/','/auth/continue/?x=1',
    '/auth/continue/?next=/app/&next=/admin/','/auth/continue/#fragment','/auth/continue/\\outside',
    '/auth/continue/?next=\n/app/', '/auth/continue/?next='+'x'.repeat(16384)]){
    const f=fixture('password',async()=>({status:200}),value);await f.controller.submit(password);
    assert.deepEqual(f.paths,['/auth/continue/']);
  }
});
test('auth BFCache recheck preserves only the current server-rendered continuation',()=>{
  const f=domFixture();const target='/auth/continue/?next=%2Fapp%2Faccount%2Fprofile%2F';
  f.ids['auth-content']={dataset:{authContinue:target}};mount(f.env);
  f.ids.password.value='PASSWORD-CANARY';f.events.pageshow({persisted:true});
  assert.deepEqual(f.paths,[target]);assert.equal(f.ids.password.value,'');assert.equal(f.calls.length,0);
});
test('guidance BFCache recheck also preserves a server-rendered destination without API calls',()=>{
  const events={},paths=[],target='/auth/continue/?next=%2Fapp%2F';
  mount({document:{getElementById:id=>id==='auth-content'?{dataset:{authContinue:target}}:null},
    addEventListener:(key,fn)=>events[key]=fn,location:{replace:p=>paths.push(p)}});
  events.pageshow({persisted:true});assert.deepEqual(paths,[target]);
});
