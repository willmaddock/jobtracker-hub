'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createController}=require('../../backend/web/static/web/auth_disclosure.js');
const binding='ed1.'+'a'.repeat(64);
const seed={secret:'ABCDEFGHIJKLMNOP',otpauth_uri:'otpauth://totp/Test?secret=ABCDEFGHIJKLMNOP',qr_svg:''};
const codes=Array.from({length:10},(_,i)=>'abcd-1234-000'+i);
const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return{promise,resolve,reject};};
function fixture(handler){
 const calls=[],renders=[],moves=[],feedback=[];let ended=false;
 const privacy={arm:()=>true,confirmationOnly:async()=>true,enrollment:async b=>b===binding,confirming:async()=>true,recovery:async()=>true,get retired(){return ended;},invalidate(){ended=true;}};
 const client={request:async(p,o)=>{calls.push({p,o});return handler?handler(p,o):{data:p.endsWith('/begin')?seed:{recovery_codes:codes},enrollmentDisclosure:binding};},dispose:async()=>{}};
 const c=createController({client,privacy,actor:1,render:s=>renders.push(structuredClone(s)),showCodeError:message=>feedback.push(message),go:p=>moves.push(p),target:'/auth/continue/'});
 return{c,calls,renders,moves,feedback,privacy,client};
}
test('malformed confirmation explains the six-digit requirement without a request or secret rerender',async()=>{
 const f=fixture();await f.c.initialize();await f.c.begin();
 const renders=f.renders.length;
 await f.c.confirm('12345');
 assert.equal(f.calls.length,1);assert.equal(f.c.state,'setup');assert.equal(f.renders.length,renders);
 assert.equal(f.feedback.at(-1),'Enter the 6-digit code from your authenticator.');
});
for(const phase of ['setup','confirm-only']){
 for(const [name,value] of [['empty',''],['five digits','12345'],['seven digits','1234567'],['eight digits','12345678'],['letters','abcdef'],['mixed characters','12a456'],['whitespace','   ']]){
  test(phase+': '+name+' gives format feedback without mutation or material rerender',async()=>{
   const f=fixture();await f.c.initialize();await (phase==='setup'?f.c.begin():f.c.resume());
   const calls=f.calls.length,renders=f.renders.length;
   await f.c.confirm(value);
   assert.equal(f.calls.length,calls);assert.equal(f.renders.length,renders);assert.equal(f.c.state,phase);
   assert.deepEqual(f.feedback,['Enter the 6-digit code from your authenticator.']);
   await f.c.confirm(value);assert.equal(f.feedback.length,1,'Repeated invalid input does not duplicate feedback');
   assert.equal(f.calls.length,calls);
  });
 }
 for(const value of ['123456','012345',' 012345 ']){
  test(phase+': six digits preserve deliberate confirmation and leading zeroes '+JSON.stringify(value),async()=>{
   const f=fixture();await f.c.initialize();await (phase==='setup'?f.c.begin():f.c.resume());
   const calls=f.calls.length;f.c.editCode(value);assert.equal(f.calls.length,calls);
   await f.c.confirm(value);
   assert.equal(f.calls.length,calls+1);assert.equal(f.calls.at(-1).p,'/api/auth/mfa/enroll/confirm');
   assert.deepEqual(f.calls.at(-1).o,{method:'POST',body:{code:value.trim()}});
   assert.equal(f.c.state,'recovery');assert.deepEqual(f.feedback,[]);
  });
 }
 test(phase+': correcting format clears feedback but waits for explicit submission',async()=>{
  const f=fixture();await f.c.initialize();await (phase==='setup'?f.c.begin():f.c.resume());
  await f.c.confirm('12345');const calls=f.calls.length,renders=f.renders.length;
  f.c.editCode('12a456');assert.equal(f.feedback.length,1);
  f.c.editCode('012345');assert.deepEqual(f.feedback,['Enter the 6-digit code from your authenticator.','']);
  assert.equal(f.calls.length,calls);assert.equal(f.renders.length,renders);assert.equal(f.c.state,phase);
  await f.c.confirm('012345');assert.equal(f.calls.length,calls+1);assert.equal(f.c.state,'recovery');
 });
}
test('format feedback cannot revive retirement or bypass a retired privacy guard',async()=>{
 const f=fixture();await f.c.initialize();await f.c.begin();await f.c.confirm('12345');f.c.retire();
 const calls=f.calls.length,renders=f.renders.length,feedback=f.feedback.length;
 assert.equal(f.feedback.at(-1),'');
 f.c.editCode('012345');await f.c.confirm('12345');await f.c.confirm('012345');
 assert.equal(f.calls.length,calls);assert.equal(f.renders.length,renders);assert.equal(f.feedback.length,feedback);assert.equal(f.c.state,'retired');
 const g=fixture();await g.c.initialize();await g.c.resume();g.privacy.invalidate();
 await g.c.confirm('12345');await g.c.confirm('012345');assert.equal(g.calls.length,0);assert.equal(g.feedback.length,0);
});
test('format edits and invalid submissions do not interfere with an in-flight confirmation',async()=>{
 const d=deferred(),f=fixture(()=>d.promise);await f.c.initialize();await f.c.resume();
 const p=f.c.confirm('012345');await Promise.resolve();await Promise.resolve();
 f.c.editCode('12345');await f.c.confirm('12345');await f.c.confirm('012345');
 assert.equal(f.calls.length,1);assert.deepEqual(f.feedback,[]);
 d.resolve({data:{recovery_codes:codes}});await p;assert.equal(f.c.state,'recovery');
});
test('initialization only validates; explicit begin validates the issuance binding',async()=>{
 const f=fixture();await f.c.initialize();assert.equal(f.calls.length,0);await f.c.begin();
 assert.equal(f.calls.length,1);assert.equal(f.calls[0].o.withEnrollmentDisclosure,true);assert.equal(f.c.state,'setup');assert.deepEqual(f.renders.at(-1).material,seed);
});
test('missing, malformed or mismatched issuance binding never reveals a key',async()=>{
 for(const b of [undefined,'bad','ed1.'+'b'.repeat(64)]){
 const f=fixture(async()=>({data:seed,enrollmentDisclosure:b}));await f.c.initialize();await f.c.begin();
 assert.equal(f.c.state,'retired');assert.ok(f.renders.every(x=>!x.material));}
});
test('malformed seed or provisioning URL fails without rendering material',async()=>{
 for(const data of [{...seed,secret:'<unsafe>'},{...seed,otpauth_uri:'https://evil.example/'},
   {...seed,otpauth_uri:'otpauth://other/Test?secret=ABCDEFGHIJKLMNOP'},
   {...seed,otpauth_uri:'otpauth://totp/Test?secret=DIFFERENT'}]){
   const f=fixture(async()=>({data,enrollmentDisclosure:binding}));await f.c.initialize();await f.c.begin();
   assert.equal(f.c.state,'retired');assert.ok(f.renders.every(x=>!x.material));assert.equal(f.calls.length,1);
 }
});
test('fresh confirmation-only continuation never begins or adopts secret metadata',async()=>{
 const f=fixture();await f.c.initialize();await f.c.resume();assert.equal(f.c.state,'confirm-only');assert.equal(f.calls.length,0);
 await f.c.confirm('123456');assert.deepEqual(f.calls.map(x=>x.p),['/api/auth/mfa/enroll/confirm']);assert.equal(f.c.state,'recovery');
});
test('confirmation conceals setup; recovery is from the single successful response',async()=>{
 const f=fixture();await f.c.initialize();await f.c.begin();await f.c.confirm('123456');
 assert.equal(f.calls.length,2);assert.equal(f.c.state,'recovery');assert.deepEqual(f.renders.at(-1).codes,codes);
 const pending=f.renders.find(x=>x.phase==='confirming');assert.equal(pending.material,undefined);assert.equal(pending.codes,undefined);
 assert.equal(f.c.continue(false),false);assert.equal(f.moves.length,0);assert.equal(f.c.continue(true),true);
 assert.equal(f.c.state,'retired');assert.equal(f.moves.length,1);assert.equal(f.renders.at(-1).codes,undefined);
});
test('known rejected code can retry deliberately after original binding validation',async()=>{
 let n=0;const f=fixture(async p=>{if(p.endsWith('/begin'))return{data:seed,enrollmentDisclosure:binding};if(!n++)throw{code:'mfa_invalid_code'};return{data:{recovery_codes:codes}};});
 await f.c.initialize();await f.c.begin();await f.c.confirm('000000');assert.equal(f.c.state,'setup');assert.equal(f.calls.length,2);
 await f.c.confirm('123456');assert.equal(f.c.state,'recovery');assert.equal(f.calls.length,3);
});
test('binding invalidation on a failed confirmation retires without reissuing',async()=>{
 const f=fixture(async p=>{if(p.endsWith('/begin'))return{data:seed,enrollmentDisclosure:binding};throw{code:'mfa_invalid_code'};});
 await f.c.initialize();await f.c.begin();f.privacy.enrollment=async()=>false;await f.c.confirm('123456');
 assert.equal(f.c.state,'retired');assert.equal(f.calls.length,2);
});
test('ambiguous confirmation never retries or reveals retained key',async()=>{
 const f=fixture(async p=>{if(p.endsWith('/begin'))return{data:seed,enrollmentDisclosure:binding};throw{code:'timeout'};});
 await f.c.initialize();await f.c.begin();await f.c.confirm('123456');assert.equal(f.c.state,'retired');
 await f.c.confirm('123456');await f.c.begin();assert.equal(f.calls.length,2);assert.equal(f.renders.at(-1).material,undefined);
});
test('late begin and confirmation responses cannot reopen retired documents',async()=>{
 for(const action of ['begin','confirm']){
 const d=deferred();const f=fixture(async p=>action==='confirm'&&p.endsWith('/begin')?{data:seed,enrollmentDisclosure:binding}:d.promise);
 await f.c.initialize();if(action==='confirm')await f.c.begin();const pending=action==='begin'?f.c.begin():f.c.confirm('123456');
 await Promise.resolve();await Promise.resolve();f.c.retire();d.resolve({data:action==='begin'?seed:{recovery_codes:codes},enrollmentDisclosure:binding});await pending;
 assert.equal(f.c.state,'retired');assert.equal(f.renders.at(-1).codes,undefined);assert.equal(f.renders.at(-1).material,undefined);
 }
});
test('account change or failed recovery validation drops successful one-time response',async()=>{
 const f=fixture();await f.c.initialize();await f.c.begin();f.privacy.recovery=async()=>false;await f.c.confirm('123456');
 assert.equal(f.c.state,'retired');assert.ok(f.renders.every(x=>!x.codes));
});
test('deliberate unsaved departure retires; initialization cannot revive it',async()=>{
 const f=fixture();await f.c.initialize();await f.c.resume();await f.c.confirm('123456');f.c.leave();await f.c.initialize();
 assert.equal(f.c.state,'retired');assert.equal(f.moves.length,1);assert.equal(f.calls.length,1);
});
test('overlapping actions do not duplicate mutations',async()=>{
 const d=deferred();const f=fixture(()=>d.promise);await f.c.initialize();const p=f.c.begin();await f.c.begin();await f.c.resume();
 d.resolve({data:seed,enrollmentDisclosure:binding});await p;assert.equal(f.calls.length,1);
});
