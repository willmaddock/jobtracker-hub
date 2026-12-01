'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createGuard,mount,INTERVAL,TIMEOUT}=require('../../backend/web/static/web/private_history.js');
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};};
function fixture(probe=async()=>true){const events=[];const guard=createGuard({probe,conceal:()=>events.push('hide'),show:()=>events.push('show'),navigate:()=>events.push('navigate'),guidance:()=>events.push('guidance')});return {guard,events};}
test('bounded cadence is 15 seconds plus a 5 second request deadline',()=>{assert.equal(INTERVAL,15000);assert.equal(TIMEOUT,5000);});
test('fresh server document can show once; history is concealed before validation and never reshown',async()=>{
 const f=fixture();f.guard.fresh();f.guard.depart();assert.deepEqual(f.events,['show','hide']);await f.guard.restore();
 assert.ok(f.events.indexOf('hide')<f.events.indexOf('navigate'));assert.equal(f.events.filter(x=>x==='show').length,1);
 f.guard.fresh();await f.guard.restore();assert.equal(f.events.filter(x=>x==='navigate').length,1);
});
test('failed authorization never reveals old data or navigates',async()=>{
 for(const probe of [async()=>false,async()=>{throw Error('offline');}]){const f=fixture(probe);f.guard.fresh();f.guard.depart();await f.guard.restore();assert.equal(f.events.at(-1),'guidance');assert.equal(f.events.filter(x=>x==='show').length,1);assert.ok(!f.events.includes('navigate'));}
});
test('invalidations are terminal hints and stale successful replies cannot reveal or navigate',async()=>{
 const d=deferred(),f=fixture(()=>d.promise);f.guard.fresh();f.guard.depart();const pending=f.guard.restore();f.guard.invalidate();d.resolve(true);await pending;assert.ok(!f.events.includes('navigate'));assert.equal(f.events.filter(x=>x==='show').length,1);
});
test('overlapping restoration and checks cannot create request or reload storms',async()=>{
 const d=deferred();let calls=0;const f=fixture(()=>{calls++;return d.promise;});f.guard.fresh();f.guard.depart();const first=f.guard.restore();const second=f.guard.restore();assert.equal(calls,1);d.resolve(true);await Promise.all([first,second]);assert.equal(f.events.filter(x=>x==='navigate').length,1);
});
test('active successful checks do not grant a new display; failed checks conceal',async()=>{
 let valid=true;const f=fixture(async()=>valid);f.guard.fresh();await f.guard.check();assert.deepEqual(f.events,['show']);valid=false;await f.guard.check();assert.deepEqual(f.events,['show','hide','guidance']);
});
test('lifecycle retirement invalidates pending active checks without manufacturing success',async()=>{
 const d=deferred(),f=fixture(()=>d.promise);f.guard.fresh();const pending=f.guard.check();f.guard.depart();d.resolve(true);await pending;assert.equal(f.events.at(-1),'hide');assert.equal(f.events.filter(x=>x==='show').length,1);
});
const settle=()=>new Promise(r=>setImmediate(r));
function documentFixture(reply={}){
 const events={},docEvents={},attrs=new Map(),paths=[],requests=[],timers=new Map(),nodes=[{id:'private-data',style:{setProperty(){},removeProperty(){}},inert:false}];let timeoutId=0;
 const status={id:'private-history-status',hidden:false,textContent:'',append(){}};
 const target='https://app.test/app/w/7/pipeline/?q=a%26b&status=applied&status=drafted';
 const env={document:{currentScript:{dataset:{privateActor:'7'}},documentElement:{setAttribute:(k,v)=>attrs.set(k,v),removeAttribute:k=>attrs.delete(k)},body:{children:nodes},visibilityState:'visible',getElementById:()=>status,createElement:()=>({}),addEventListener:(k,f)=>docEvents[k]=f},
  location:{href:target,origin:'https://app.test',pathname:'/app/w/7/pipeline/',search:'?q=a%26b&status=applied&status=drafted',hash:'',replace:p=>paths.push(p)},
  getComputedStyle:()=>({getPropertyValue:()=> reply.cssReady===false?'':'ready'}),MutationObserver:class{observe(){}},
  addEventListener:(k,f)=>events[k]=f,setInterval:f=>{env.poll=f;},setTimeout:f=>{timers.set(++timeoutId,f);return timeoutId;},clearTimeout:i=>timers.delete(i),
  fetch:async(url,options)=>{requests.push({url,options});if(reply.error)throw Error('network');if(reply.hang)return new Promise(()=>{});
   return {status:200,redirected:false,url:target,headers:new Headers({'Content-Type':'text/html','X-JTH-Private-Actor':'7'}),...reply};}};
 mount(env);docEvents.DOMContentLoaded();return {env,events,docEvents,attrs,paths,requests,timers,nodes,status};
}
test('mounted restore obtains only a same-origin fresh GET and preserves repeated query state',async()=>{
 const f=documentFixture();f.events.pagehide();f.events.pageshow({persisted:true});await settle();
 assert.deepEqual(f.paths,['/app/w/7/pipeline/?q=a%26b&status=applied&status=drafted']);
 assert.equal(f.requests[0].options.method,'GET');assert.equal(f.requests[0].options.cache,'no-store');assert.equal(f.requests[0].options.credentials,'same-origin');assert.equal(f.requests[0].options.redirect,'manual');
 assert.ok(!f.attrs.has('data-private-ready'));
});
test('mounted checks reject status, identity, redirect, JSON and wrong-document responses',async()=>{
 const cases=[{status:401},{status:403},{status:503},{status:204},{redirected:true},{url:'https://outside.test/'},
  {headers:new Headers({'Content-Type':'text/html','X-JTH-Private-Actor':'8'})},
  {headers:new Headers({'Content-Type':'application/json','X-JTH-Private-Actor':'7'})}];
 for(const reply of cases){const f=documentFixture(reply);f.events.pagehide();f.events.pageshow({persisted:true});await settle();assert.equal(f.paths.length,0);assert.ok(!f.attrs.has('data-private-ready'));assert.match(f.status.textContent,/could not/);}
});
test('timeout and network failure remain concealed, including an uncooperative request',async()=>{
 for(const reply of [{hang:true},{error:true}]){const f=documentFixture(reply);f.events.pagehide();f.events.pageshow({persisted:true});for(const fn of [...f.timers.values()])fn();await settle();assert.equal(f.paths.length,0);assert.ok(!f.attrs.has('data-private-ready'));assert.match(f.status.textContent,/could not/);}
});
test('cross-tab messages invalidate without authorization and CSS initialization failure stays closed',async()=>{
 const f=documentFixture();f.events.storage({key:'jth-session-change',newValue:'verified'});await settle();assert.equal(f.requests.length,0);assert.equal(f.paths.length,0);assert.ok(!f.attrs.has('data-private-ready'));
 const g=documentFixture({cssReady:false});assert.ok(!g.attrs.has('data-private-ready'));assert.equal(g.paths.length,0);
});

// Ordinary React must never resume the retired component tree, even for the same actor.
const {createLegacyGuard}=require('../../backend/web/static/web/private_history.js');
test('standalone confirmation-only checking never invents an enrollment disclosure binding',async()=>{
 const seen=[];const g=createLegacyGuard({probe:async(...args)=>{seen.push(args);return true;},conceal(){},retire(){},guidance(){}});
 g.arm(1);assert.equal(await g.confirmationOnly(),true);assert.equal(seen[0][2],'confirmation_only');assert.equal(seen[0][3],null);
 g.depart();assert.equal(await g.confirmationOnly(),false);
});
function legacyFixture(probe=async()=>true){
 const events=[];const guard=createLegacyGuard({probe,conceal:()=>events.push('hide'),retire:()=>events.push('unmount'),guidance:verified=>events.push(verified?'verified-guidance':'failed-guidance')});
 return {guard,events};
}
test('ordinary retirement conceals before clearing React and never resurrects same-account disclosures',async()=>{
 const f=legacyFixture();f.guard.arm(7);f.guard.depart();await f.guard.restore();
 assert.deepEqual(f.events,['hide','unmount','verified-guidance']);
 assert.equal(f.guard.arm(7),false);await f.guard.restore();assert.equal(f.events.filter(e=>e==='unmount').length,1);
});
test('ordinary active checks are single flight, read-only and bound to the original actor',async()=>{
 const d=deferred();let calls=0,actor;const f=legacyFixture((id)=>{calls++;actor=id;return d.promise;});f.guard.arm(7);
 const one=f.guard.check(),two=f.guard.check();assert.equal(calls,1);assert.equal(actor,7);
 d.resolve(false);await Promise.all([one,two]);assert.deepEqual(f.events,['hide','unmount','failed-guidance']);
});
test('ordinary late success and attempted actor switch cannot revive terminal state',async()=>{
 const d=deferred(),f=legacyFixture(()=>d.promise);f.guard.arm(7);const checking=f.guard.check();f.guard.invalidate();d.resolve(true);await checking;
 assert.equal(f.guard.arm(8),false);assert.ok(!f.events.includes('verified-guidance'));assert.equal(f.events[0],'hide');
 const g=legacyFixture();g.guard.arm(7);assert.equal(g.guard.arm(8),false);assert.equal(g.guard.state,'failed');
});
test('ordinary offline and timeout-shaped failures clear private state, public checks do not authenticate',async()=>{
 const f=legacyFixture(async()=>{throw Error('offline');});await f.guard.check();assert.deepEqual(f.events,[]);
 f.guard.arm(7);await f.guard.check();assert.deepEqual(f.events,['hide','unmount','failed-guidance']);
});

test('ordinary invalidation cancels a restore probe and cannot offer stale verified guidance',async()=>{
 const d=deferred(),f=legacyFixture(()=>d.promise);f.guard.arm(7);f.guard.depart();const checking=f.guard.restore();f.guard.invalidate();d.resolve(true);await checking;
 assert.equal(f.guard.state,'failed');assert.ok(!f.events.includes('verified-guidance'));
});
function legacyDocument(reply={}){
 const events={},docEvents={},attrs=new Map(),requests=[],timers=new Map();let timerId=0,disposed=0;
 const status={id:'ordinary-private-status',replaceChildren(){},append(){},contains:node=>node?.privateCover===true};
 if(reply.cover){Object.assign(status,{open:false,showModal:reply.cover,close(){}});}
 const portal={id:'portal',style:{setProperty(){}},inert:false};
 const env={document:{currentScript:{dataset:{privateLegacy:'true'}},documentElement:{setAttribute:(k,v)=>attrs.set(k,v),getAttribute:k=>attrs.get(k)},body:{children:[portal]},visibilityState:'visible',getElementById:()=>status,createElement:()=>({}),createTextNode:()=>({}),addEventListener:(k,f)=>docEvents[k]=f},
  navigation:{addEventListener:(k,f)=>events['navigation:'+k]=f},
  location:{origin:'https://app.test'},performance:{getEntriesByType:()=>[{type:reply.navigation||'navigate'}]},
  MutationObserver:class{observe(){}},addEventListener:(k,f)=>events[k]=f,
  getComputedStyle:()=>({getPropertyValue:()=>reply.cssReady===false?'':'ready'}),
  requestAnimationFrame:f=>{queueMicrotask(()=>f());return 1;},cancelAnimationFrame(){},
  setInterval:f=>env.poll=f,setTimeout:f=>{timers.set(++timerId,f);return timerId;},clearTimeout:i=>timers.delete(i),
  fetch:async(url,options)=>{requests.push({url,options});if(reply.hang)return new Promise(()=>{});if(reply.error)throw Error('offline');return {status:200,url:'https://app.test/auth/existing/',redirected:false,headers:new Headers({'Content-Type':'text/html'}),json:async()=>({id:7,workspaces:[]}),text:async()=>'<head><script id="ordinary-auth-presentation" type="application/json">'+JSON.stringify(reply.presentation||{v:2,actor:7,phase:'verified',enrollment_disclosure_binding:null,application_admitted:true})+'</script></head>',...reply};},...reply.env};
 mount(env);docEvents.DOMContentLoaded?.();env.jthOrdinaryPrivacy?.onRetire(()=>disposed++);
 return {env,events,docEvents,attrs,requests,timers,portal,get disposed(){return disposed;}};
}
test('ordinary mounted read-only checks enforce identity, policy response, status, MIME, URL and deadline',async()=>{
 for(const reply of [{status:401},{status:403},{status:503},{redirected:true},{url:'https://outside.test/'},
  {headers:new Headers({'Content-Type':'application/json'})},{presentation:{v:2,actor:8,phase:'verified',enrollment_disclosure_binding:null,application_admitted:true}},{presentation:{v:2,actor:7,phase:'invalid',enrollment_disclosure_binding:null,application_admitted:false}},{text:async()=>'<head></head>'},{hang:true},{error:true}]){
   const f=legacyDocument(reply);f.env.jthOrdinaryPrivacy.arm(7,true);f.env.poll();await settle();for(const fn of [...f.timers.values()])fn();await settle();
   assert.equal(f.attrs.get('data-ordinary-private-history'),'retired');assert.equal(f.disposed,1);assert.equal(f.portal.inert,true);
   assert.equal(f.requests.length,1);assert.equal(f.requests[0].url,'https://app.test/auth/existing/');
   assert.equal(f.requests[0].options.method,'GET');assert.equal(f.requests[0].options.credentials,'same-origin');assert.equal(f.requests[0].options.redirect,'manual');assert.equal(f.requests[0].options.cache,'no-store');
 }
});
test('ordinary history navigation never automatically remounts enrollment, even without BFCache',()=>{
 const f=legacyDocument({navigation:'back_forward'});assert.equal(f.env.jthOrdinaryPrivacy.retired,true);assert.equal(f.disposed,1);assert.equal(f.requests.length,0);
});
test('ordinary initial public UI remains live, broadcasts/storage are invalidation only',()=>{
 const f=legacyDocument();assert.equal(f.attrs.get('data-ordinary-private-history'),'live');f.events.storage({key:'jth-session-change',newValue:'authenticated-as-7'});
 assert.equal(f.env.jthOrdinaryPrivacy.retired,true);assert.equal(f.disposed,1);assert.equal(f.requests.length,0);
});
test('ordinary entry never installs over gateway security or changes gateway behavior',()=>{
 const f=legacyDocument({env:{JTH_GATEWAY:true}});assert.equal(f.env.jthOrdinaryPrivacy,undefined);assert.equal(f.requests.length,0);
});

test('ordinary pending prompts use read-only expiry checks without authenticating or binding an invented actor',async()=>{
 let actor='unread';const f=legacyFixture(async id=>{actor=id;return false;});assert.equal(f.guard.pending(),true);await f.guard.check();assert.equal(actor,null);assert.equal(f.guard.state,'failed');
 const g=legacyDocument({presentation:{v:2,actor:null,phase:'pending_mfa',enrollment_disclosure_binding:null,application_admitted:false}});g.env.jthOrdinaryPrivacy.pending();g.env.poll();await settle();
 assert.equal(g.requests[0].url,'https://app.test/auth/existing/');assert.equal(g.requests[0].options.method,'GET');assert.equal(g.env.jthOrdinaryPrivacy.retired,false);
 g.docEvents.visibilitychange();g.events.pagehide();assert.equal(g.env.jthOrdinaryPrivacy.retired,true);
});

test('ordinary pre-departure hooks conceal before a browser can snapshot disclosures without retiring hash navigation',()=>{
 const f=legacyDocument();f.env.jthOrdinaryPrivacy.arm(7);f.events['navigation:navigate']({destination:{sameDocument:true}});assert.equal(f.disposed,0);
 f.events['navigation:navigate']({destination:{sameDocument:false}});assert.equal(f.disposed,1);assert.equal(f.attrs.get('data-ordinary-private-history'),'retired');
 const g=legacyDocument();g.events.beforeunload();assert.equal(g.disposed,1);assert.equal(g.attrs.get('data-ordinary-private-history'),'retired');
});

test('matching /me identity must not keep enrollment alive when fresh server phase is invalid',async()=>{
 const f=legacyDocument({json:async()=>({id:7}),presentation:{v:2,actor:7,phase:'invalid',enrollment_disclosure_binding:null,application_admitted:false}});
 f.env.jthOrdinaryPrivacy.arm(7,false);f.env.poll();await settle();
 assert.equal(f.env.jthOrdinaryPrivacy.retired,true);assert.equal(f.disposed,1);
});

test('fresh same-request enrollment admission stays live; malformed or expired server projections fail closed exactly once',async()=>{
 const valid={v:2,actor:7,phase:'enrollment_required',enrollment_disclosure_binding:null,application_admitted:false};
 const f=legacyDocument({presentation:valid});f.env.jthOrdinaryPrivacy.arm(7);assert.equal(await f.env.jthOrdinaryPrivacy.validate(),true);assert.equal(f.disposed,0);
 for(const phase of ['invalid','anonymous','pending_mfa','unknown']){
  const g=legacyDocument({presentation:{...valid,phase}});g.env.jthOrdinaryPrivacy.arm(7);assert.equal(await g.env.jthOrdinaryPrivacy.validate(),false);assert.equal(g.disposed,1);
  g.env.poll();g.events.storage({key:'jth-session-change'});assert.equal(g.disposed,1);assert.equal(await g.env.jthOrdinaryPrivacy.validate(),false);
 }
});
test('recovery requires a fresh verified phase, not identity or application admission alone',async()=>{
 for(const phase of ['invalid','pending_mfa','verification_required','enrollment_required']){
  const f=legacyDocument({presentation:{v:2,actor:7,phase,enrollment_disclosure_binding:null,application_admitted:phase==='verification_required'}});f.env.jthOrdinaryPrivacy.arm(7,true);
  assert.equal(await f.env.jthOrdinaryPrivacy.recovery(),false);assert.equal(f.disposed,1);
 }
 const g=legacyDocument();g.env.jthOrdinaryPrivacy.arm(7);assert.equal(await g.env.jthOrdinaryPrivacy.recovery(),true);assert.equal(g.disposed,0);
});
test('phase-policy transitions cancel stale probes and never discard or revive a different generation',async()=>{
 const old=deferred();let calls=0;const f=legacyFixture(async()=>++calls===1?old.promise:true);
 f.guard.arm(7);const pending=f.guard.check();const verified=f.guard.recovery();old.resolve(false);await pending;assert.equal(await verified,true);
 assert.equal(f.guard.retired,false);f.guard.depart();assert.equal(await f.guard.recovery(),false);assert.equal(f.events.filter(e=>e==='unmount').length,1);
});
test('metadata is inert, bounded and strictly shaped; legacy /me or cached phase flags are never proof',async()=>{
 for(const reply of [{text:async()=>'{"id":7,"workspaces":[]}'},{text:async()=>'x'.repeat(9000)},
  {presentation:{v:3,actor:7,phase:'verified',enrollment_disclosure_binding:null,application_admitted:true}},
  {presentation:{v:2,actor:'7',phase:'verified',enrollment_disclosure_binding:null,application_admitted:true}},
  {presentation:{v:2,actor:7,phase:'verified',enrollment_disclosure_binding:null,application_admitted:'true'}},
  {presentation:{v:2,actor:7,phase:'verified',enrollment_disclosure_binding:null,application_admitted:true,extra:'untrusted'}}]){
   const f=legacyDocument(reply);f.env.jthOrdinaryPrivacy.arm(7,true);assert.equal(await f.env.jthOrdinaryPrivacy.validate(),false);assert.equal(f.disposed,1);
 }
});

test('streamed HTML validation reads a bounded inert prefix and cancels the unused document body',async()=>{
 let cancelled=0;const encoder=new TextEncoder();
 const body=new ReadableStream({start(c){
  c.enqueue(encoder.encode('<head><script id="ordinary-auth-presentation" type="application/json">'));
  c.enqueue(encoder.encode('{"v":2,"actor":7,"phase":"enrollment_required","enrollment_disclosure_binding":null,"application_admitted":false}</script>'));
  c.enqueue(encoder.encode('<script>throw Error("must never execute")</script>'));
 },cancel(){cancelled++;}});
 const f=legacyDocument({body});f.env.jthOrdinaryPrivacy.arm(7);assert.equal(await f.env.jthOrdinaryPrivacy.validate(),true);assert.equal(cancelled,1);assert.equal(f.disposed,0);
});
test('timeout also bounds a stalled HTML metadata stream, not just fetch headers',async()=>{
 const f=legacyDocument({body:{getReader:()=>({read:()=>new Promise(()=>{}),cancel:async()=>{}})}});
 f.env.jthOrdinaryPrivacy.arm(7);const checking=f.env.jthOrdinaryPrivacy.validate();await settle();for(const fn of [...f.timers.values()])fn();
 assert.equal(await checking,false);assert.equal(f.disposed,1);assert.equal(f.env.jthOrdinaryPrivacy.retired,true);
});

test('successful active checks may restore only the still-live tree; retired and stale epochs never resume',async()=>{
 const old=deferred();let restored=0;const g=createLegacyGuard({probe:()=>old.promise,conceal(){},retire(){},guidance(){},resume:()=>restored++});
 g.arm(7);const checking=g.check();g.depart();old.resolve(true);assert.equal(await checking,false);assert.equal(restored,0);
 const f=legacyDocument({presentation:{v:2,actor:7,phase:'enrollment_required',enrollment_disclosure_binding:null,application_admitted:false}});f.env.jthOrdinaryPrivacy.arm(7);
 assert.equal(await f.env.jthOrdinaryPrivacy.validate(),true);assert.equal(f.disposed,0);assert.equal(f.attrs.get('data-ordinary-private-history'),'live');assert.equal(f.portal.inert,false);
});

test('fresh validation preserves keyboard focus in a live disclosure without stealing a user-moved focus',async()=>{
 const f=legacyDocument({presentation:{v:2,actor:7,phase:'enrollment_required',enrollment_disclosure_binding:null,application_admitted:false}});let restored=0;
 const input={isConnected:true,focus(){restored++;}};f.env.document.activeElement=input;f.env.jthOrdinaryPrivacy.arm(7);
 assert.equal(await f.env.jthOrdinaryPrivacy.validate(),true);assert.equal(restored,1);
 const d=deferred(),g=legacyDocument({text:()=>d.promise});g.env.document.activeElement=input;g.env.jthOrdinaryPrivacy.arm(7,true);
 const checking=g.env.jthOrdinaryPrivacy.validate();await settle();g.env.document.activeElement={isConnected:true};
 d.resolve('<script id="ordinary-auth-presentation" type="application/json">{"v":2,"actor":7,"phase":"verified","enrollment_disclosure_binding":null,"application_admitted":true}</script>');
 assert.equal(await checking,true);assert.equal(restored,1);
});


test('required and optional enrollment reject a replaced or completed attempt despite matching identity',async()=>{
 for(const phase of ['enrollment_required','verified']){
  const original='ed1.'+'a'.repeat(64),reply={presentation:{v:2,actor:7,phase,application_admitted:phase==='verified',enrollment_disclosure_binding:original}};
  const f=legacyDocument(reply);f.env.jthOrdinaryPrivacy.arm(7);
  assert.equal(typeof f.env.jthOrdinaryPrivacy.enrollment,'function');
  assert.equal(await f.env.jthOrdinaryPrivacy.enrollment(original),true);assert.equal(f.disposed,0);
  reply.presentation.enrollment_disclosure_binding='ed1.'+'b'.repeat(64);
  assert.equal(await f.env.jthOrdinaryPrivacy.validate(),false);assert.equal(f.disposed,1);
  reply.presentation.enrollment_disclosure_binding=original;
  assert.equal(await f.env.jthOrdinaryPrivacy.validate(),false);f.env.poll();assert.equal(f.disposed,1);
 }
});


test('enrollment never learns a missing or malformed expected/current binding from passive metadata',async()=>{
 const binding='ed1.'+'a'.repeat(64);
 for(const value of [null,undefined,'ed1.invalid',false]){
  const f=legacyDocument({presentation:{v:2,actor:7,phase:'verified',application_admitted:true,enrollment_disclosure_binding:value}});
  f.env.jthOrdinaryPrivacy.arm(7);assert.equal(await f.env.jthOrdinaryPrivacy.enrollment(binding),false);assert.equal(f.disposed,1);
 }
 const f=legacyDocument({presentation:{v:2,actor:7,phase:'verified',application_admitted:true,enrollment_disclosure_binding:binding}});
 f.env.jthOrdinaryPrivacy.arm(7);assert.equal(await f.env.jthOrdinaryPrivacy.enrollment(undefined),false);assert.equal(f.disposed,1);
});
test('confirmation cancels old enrollment probes and recovery is independent of the retired attempt',async()=>{
 const deferredReply=deferred();let calls=0;
 const f=legacyFixture(async(actor,signal,mode)=>{if(++calls===1)return deferredReply.promise;return mode==='confirming'||mode==='recovery';});
 f.guard.arm(7);const check=f.guard.enrollment('ed1.'+'a'.repeat(64));const submitting=f.guard.confirming();deferredReply.resolve(false);
 assert.equal(await check,false);assert.equal(await submitting,true);assert.equal(await f.guard.recovery(),true);assert.equal(f.guard.retired,false);
 f.guard.invalidate();assert.equal(await f.guard.recovery(),false);assert.equal(f.events.filter(x=>x==='unmount').length,1);
});

test('ordinary cover and inert isolation are synchronous, precede fetch and preserve live inputs',async()=>{
 const d=deferred();let covers=0;
 const f=legacyDocument({cover:()=>covers++,text:()=>d.promise});
 f.env.jthOrdinaryPrivacy.arm(7,true);
 const checking=f.env.jthOrdinaryPrivacy.validate();
 assert.equal(f.attrs.get('data-ordinary-private-history'),'checking');
 assert.equal(f.portal.inert,true);
 assert.equal(covers,1);assert.equal(f.requests.length,0);
 await settle();assert.equal(f.requests.length,1);assert.equal(f.portal.inert,true);
 d.resolve('<script id="ordinary-auth-presentation" type="application/json">{"v":2,"actor":7,"phase":"verified","enrollment_disclosure_binding":null,"application_admitted":true}</script>');
 assert.equal(await checking,true);assert.notEqual(f.env.document.body.inert,true);assert.equal(f.portal.inert,false);
 f.env.jthOrdinaryPrivacy.invalidate();assert.equal(f.disposed,1);assert.equal(f.portal.inert,true);
 assert.notEqual(f.env.document.body.inert,true);assert.equal(await f.env.jthOrdinaryPrivacy.validate(),false);
});
test('ordinary CSS or cover initialization failure is terminal without a passive request or disclosure',async()=>{
 for(const reply of [{cssReady:false},{cover:()=>{throw Error('top layer unavailable');}}]){
  const f=legacyDocument(reply);f.env.jthOrdinaryPrivacy.arm(7,true);
  assert.equal(await f.env.jthOrdinaryPrivacy.validate(),false);
  assert.equal(f.env.jthOrdinaryPrivacy.retired,true);assert.equal(f.disposed,1);assert.equal(f.portal.inert,true);
  assert.equal(f.requests.length,0);
 }
});
test('shared enrollment confirmation concealment is scoped to ordinary privacy, preserving gateway presentation',()=>{
 const fs=require('node:fs');const source=fs.readFileSync(require.resolve('../../_app/frontend/index.html'),'utf8');
 assert.match(source,/setMessage\(""\); setConfirming\(!!privacy\)/);
 assert.match(source,/setError\(""\); setConfirming\(!!ordinaryPrivacy\)/);
 assert.doesNotMatch(source,/setConfirming\(true\)/);
});

test('Escape cannot dismiss a pending or retired ordinary privacy cover',()=>{
 const f=legacyDocument();let prevented=0;
 f.env.jthOrdinaryPrivacy.invalidate();
 f.docEvents.cancel({target:{id:'ordinary-private-status'},preventDefault(){prevented++;}});
 assert.equal(prevented,1);assert.equal(f.disposed,1);
 f.docEvents.cancel({target:{id:'unrelated-dialog'},preventDefault(){prevented++;}});
 assert.equal(prevented,1);
});

test('valid modal-cover revalidation restores the original input from cover-owned focus',async()=>{
 const d=deferred(),f=legacyDocument({text:()=>d.promise});let restored=0;
 f.env.document.activeElement={isConnected:true,focus(){restored++;}};f.env.jthOrdinaryPrivacy.arm(7,true);
 const checking=f.env.jthOrdinaryPrivacy.validate();await settle();f.env.document.activeElement={privateCover:true};
 d.resolve('<script id="ordinary-auth-presentation" type="application/json">{"v":2,"actor":7,"phase":"verified","enrollment_disclosure_binding":null,"application_admitted":true}</script>');
 assert.equal(await checking,true);assert.equal(restored,1);
});
