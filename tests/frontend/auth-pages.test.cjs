/* Deterministic controller tests: no network, real accounts or browser dependencies. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createController, mount} = require('../../backend/web/static/web/auth.js');
const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => {resolve=a;reject=b;});return {promise,resolve,reject}; };
function fixture(action='password', handler=async()=>({status:200,data:{}})) {
  const states=[],calls=[],paths=[];let clears=0,cancels=0,disposes=0;
  const controller=createController({action,client:{
    request(path,options){calls.push({path,options});return handler(path,options);},
    async cancel(){cancels++;},async dispose(){disposes++;}
  },onState:s=>states.push(s),clearSensitive:()=>clears++,navigate:p=>paths.push(p)});
  return {controller,states,calls,paths,get clears(){return clears;},get cancels(){return cancels;},get disposes(){return disposes;}};
}
const password={username:'synthetic',password:'PASSWORD-CANARY'};

test('mount/controller creation makes no authentication requests',()=>{
  const f=fixture();assert.equal(f.calls.length,0);assert.equal(f.states.at(-1).phase,'ready');
  assert.throws(()=>fixture('recovery'),/Unsupported/);
});
test('password action uses exact existing API then checks server state regardless of JSON claims',async()=>{
  for(const data of [{}, {mfa_required:true}, {mfa_enrollment_required:true}, {verified:true,workspaces:[{name:'PRIVATE-CANARY'}]}]){
    const f=fixture('password',async()=>({status:200,data}));await f.controller.submit(password);
    assert.deepEqual(f.calls.map(x=>x.path),['/api/auth/login']);assert.deepEqual(f.calls[0].options,{method:'POST',body:password});
    assert.deepEqual(f.paths,['/auth/continue/']);assert.equal(f.states.at(-1).phase,'checking');
    assert.equal(JSON.stringify(f.states).includes('PRIVATE-CANARY'),false);assert.equal(JSON.stringify(f.states).includes('PASSWORD-CANARY'),false);
  }
});
test('TOTP entry is a trimmed single six-digit field; recovery codes are not a native action',async()=>{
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

function domFixture(){
  const handlers={},events={},ids={};
  const el=(id,extra={})=>ids[id]={textContent:'',hidden:true,disabled:true,value:'',type:'text',name:id,
    attrs:{},dataset:{},setAttribute(k,v){this.attrs[k]=v;},addEventListener(k,v){(handlers[id]??={})[k]=v;},...extra};
  el('auth-form',{dataset:{authAction:'password'},querySelectorAll(){return [ids.username,ids.password];}});
  for(const id of ['auth-fields','auth-status','auth-error','auth-error-meta','auth-recheck','auth-cancel','password-toggle','username','password'])el(id);
  ids.password.type='password';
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
