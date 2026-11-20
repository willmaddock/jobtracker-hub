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
