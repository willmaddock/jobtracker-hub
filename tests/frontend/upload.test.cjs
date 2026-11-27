const test=require('node:test'),assert=require('node:assert/strict');
const {createController,selectionError,receipt}=require('../../backend/web/static/web/upload.js');
const id='11111111-1111-4111-8111-111111111111', entry='22222222-2222-4222-8222-222222222222';
const file=(name='resume.txt',size=8)=>({name,size});
const status=(changes={})=>({id,kind:'upload',state:'queued',phase:'preparing',revision:1,entries:[{id:entry,filename:'resume.txt',size:8,state:'staged',document:null,result_state:'staged'}],error:null,cleanup:'pending',allowed_actions:['cancel'],...changes});
const fail=(status,details)=>Object.assign(Error('sanitized fixture error'),{status,details});
const tick=()=>new Promise(r=>setImmediate(r));
function fixture(overrides={}){
 const calls={upload:[],transition:[],status:0,lookup:[],present:0,retire:0},timers=[];
 const transport={actor:async()=>{},bootstrap:async()=>{},recent:async()=>[],project:async()=>({documents:[]}),present:()=>calls.present++,retire:()=>calls.retire++,abortTransfer:()=>true,
 upload:async(files,key,progress)=>{calls.upload.push({files,key});progress({loaded:4,total:8,lengthComputable:true});return status();},status:async()=>{calls.status++;return status();},lookup:async key=>{calls.lookup.push(key);return status();},transition:async(...args)=>{calls.transition.push(args);return status();},...overrides};
 let snapshot;const c=createController({transport,view:s=>snapshot=s,makeKey:()=>id,setTimer:(fn,delay)=>{const t={fn,delay,removed:false};timers.push(t);return t;},clearTimer:t=>{t.removed=true;}});
 return {c,calls,timers,transport,get view(){return snapshot;}};
}
test('selection matches committed count, payload, filename and format policies',()=>{
 assert.match(selectionError([]),/at least/);assert.match(selectionError(Array(21).fill(file())),/20/);
 for(const size of [0,16*1024*1024+1,NaN])assert.match(selectionError([file('r.txt',size)]),/nonempty/);
 assert.match(selectionError(Array(5).fill(file('r.txt',16*1024*1024))),/total/);
 for(const name of ['a.exe','a/b.txt','a\\b.txt','a\u0000.txt','x'.repeat(256)+'.txt'])assert.ok(selectionError([file(name)]));
 for(const name of ['a.PDF','a.docx','a.md','a.markdown','a.tex','a.txt'])assert.equal(selectionError([file(name)]),'');
 assert.equal(selectionError([file('same.txt'),file('same.txt')]),'');
});
test('selection adds/removes individually; invalid addition leaves prior selection unchanged',async()=>{
 const f=fixture();await f.c.initialize();f.c.add([file(),file('second.txt')]);f.c.remove(0);assert.equal(f.view.files[0].name,'second.txt');f.c.add([file('bad.exe')]);assert.equal(f.view.files.length,1);assert.ok(f.view.error);
});
test('repeated actions issue one upload under one immutable identity; transfer is not publication',async()=>{
 let resolve;let progress;const f=fixture({upload:(files,key,p)=>{f.calls.upload.push({files,key});progress=p;return new Promise(r=>resolve=r);}});
 await f.c.initialize();f.c.add([file(),file('second.txt')]);const sent=f.c.submit();await tick();await f.c.submit();f.c.add([file('third.txt')]);f.c.remove(0);
 assert.equal(f.calls.upload.length,1);assert.equal(f.calls.upload[0].files.length,2);assert.equal(f.calls.upload[0].key,id);
 progress({loaded:10,total:20,lengthComputable:true});assert.deepEqual(f.view.transfer,{loaded:10,total:20});progress({sent:true});assert.equal(f.view.mode,'waiting');assert.equal(f.calls.present,0);
 resolve(status());await sent;assert.equal(f.view.mode,'processing');assert.equal(f.calls.present,0);
});
test('confirmed publication refreshes metadata once without hash merging distinct documents',async()=>{
 const entries=[1,2].map((n)=>({id:n===1?entry:'33333333-3333-4333-8333-333333333333',filename:'same.txt',size:8,document:{id:n,filename:'same.txt',effective_trashed:false}}));
 const f=fixture({upload:async()=>status({state:'succeeded',phase:'published',allowed_actions:[],entries})});await f.c.initialize();f.c.add([file(),file()]);await f.c.submit();assert.equal(f.calls.present,1);assert.equal(f.view.batch.entries.length,2);assert.equal(f.view.files.length,0);assert.equal(f.timers.length,0);
});
test('lost response reconciles by original key with no second upload or new identity',async()=>{
 const f=fixture({upload:async(files,key)=>{f.calls.upload.push({files,key});throw fail(0);}});await f.c.initialize();f.c.add([file()]);await f.c.submit();await tick();assert.deepEqual(f.calls.lookup,[id]);assert.equal(f.calls.upload.length,1);assert.equal(f.view.mode,'processing');f.c.newBatch();assert.notEqual(f.view.mode,'ready');
});
test('unknown receipt and absent lookup remain uncertain; no automatic new batch',async()=>{
 const f=fixture({upload:async()=>({invalid:true}),lookup:async()=>{throw fail(404);}});await f.c.initialize();f.c.add([file()]);await f.c.submit();await tick();assert.equal(f.view.mode,'uncertain');f.c.newBatch();assert.equal(f.view.mode,'uncertain');assert.match(f.view.message,/may still complete/);
});
test('manifest conflict never retries or silently selects another batch',async()=>{
 const f=fixture({upload:async()=>{throw fail(409,{code:'idempotency_conflict'});}});await f.c.initialize();f.c.add([file()]);await f.c.submit();assert.equal(f.view.mode,'conflict');assert.equal(f.calls.lookup.length,0);assert.equal(f.calls.transition.length,0);f.c.newBatch();assert.equal(f.view.mode,'conflict');
});
test('known server validation rejection requires deliberate new selection and identity',async()=>{
 const f=fixture({upload:async()=>{throw fail(400,{code:'invalid_docx'});}});await f.c.initialize();f.c.add([file('invalid.docx')]);await f.c.submit();assert.equal(f.view.mode,'rejected');await f.c.submit();assert.equal(f.calls.lookup.length,0);f.c.newBatch();assert.equal(f.view.mode,'ready');assert.equal(f.view.files.length,0);
});
test('incomplete response adopts durable receipt but original resend needs explicit retry admission',async()=>{
 const held=status({state:'awaiting_action',phase:'receiving',error:'upload_incomplete',revision:4,allowed_actions:['retry','cancel']});
 const f=fixture({upload:async(files,key)=>{f.calls.upload.push({files,key});throw fail(503,{code:'upload_incomplete',operation:held});},transition:async(...args)=>{f.calls.transition.push(args);return {...held,revision:5};}});
 await f.c.initialize();f.c.add([file()]);await f.c.submit();assert.equal(f.view.mode,'held');assert.equal(f.view.resendAllowed,false);await f.c.submit(true);assert.equal(f.calls.upload.length,1);
 await f.c.transition('retry');assert.deepEqual(f.calls.transition,[[id,'retry',4]]);assert.equal(f.view.resendAllowed,true);await f.c.submit(true);assert.equal(f.calls.upload.length,2);assert.equal(f.calls.upload[0].key,f.calls.upload[1].key);
});
test('stale retry revision reads authoritative status without repeating the mutation',async()=>{
 const held=status({state:'awaiting_action',revision:3,allowed_actions:['retry','cancel']});const f=fixture({upload:async()=>held,transition:async(...args)=>{f.calls.transition.push(args);throw fail(409);},status:async()=>{f.calls.status++;return status({state:'succeeded',phase:'published',revision:4,allowed_actions:[]});}});
 await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.transition('retry');await tick();assert.equal(f.calls.transition.length,1);assert.equal(f.calls.status,1);assert.equal(f.view.mode,'succeeded');
});
test('cancel racing publication reconciles instead of claiming cancellation',async()=>{
 const f=fixture({transition:async()=>{throw fail(409);},status:async()=>status({state:'succeeded',phase:'published',revision:8,allowed_actions:[]})});await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.transition('cancel');await tick();assert.equal(f.view.mode,'succeeded');assert.match(f.view.message,/published/);
});
test('confirmed cancellation is separate from stopping browser transfer',async()=>{
 const f=fixture({transition:async()=>status({state:'cancelled',cleanup:'complete',revision:2,allowed_actions:[]})});await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.transition('cancel');assert.equal(f.view.mode,'cancelled');assert.match(f.view.message,/Server cancellation confirmed/);
});
test('abort active transfer reconciles unknown server outcome; abort before dispatch closes controls',async()=>{
 let reject;const f=fixture({upload:()=>new Promise((_,r)=>reject=r),abortTransfer:()=>{reject(fail(0));return true;}});await f.c.initialize();f.c.add([file()]);const sent=f.c.submit();await tick();f.c.abort();await sent;await tick();assert.equal(f.view.mode,'processing');
 const b=fixture({bootstrap:async()=>{if(b.view.mode==='transfer')await new Promise(()=>{});},abortTransfer:()=>false});await b.c.initialize();b.c.add([file()]);void b.c.submit();await tick();b.c.abort();assert.equal(b.view.mode,'retired');assert.equal(b.calls.upload.length,0);
});
test('finite polling stops after 12 reads; deliberate status refresh resumes bounded checking',async()=>{
 const f=fixture();await f.c.initialize();f.c.add([file()]);await f.c.submit();
 for(let i=0;i<12;i++){const t=f.timers.find(t=>!t.removed);assert.ok(t);t.removed=true;t.fn();await tick();}
 assert.equal(f.calls.status,12);assert.match(f.view.message,/paused/);assert.equal(f.timers.filter(t=>!t.removed).length,0);await f.c.check();assert.equal(f.calls.status,13);assert.ok(f.timers.some(t=>!t.removed));
});
test('reload recovers recent receipt without file bytes, key persistence or implicit resend',async()=>{
 const held=status({state:'awaiting_action',phase:'receiving',error:'upload_incomplete',allowed_actions:['retry','cancel']});const f=fixture({recent:async()=>[held],status:async()=>held});await f.c.initialize();f.c.selectRecent(id);await tick();assert.equal(f.view.mode,'held');assert.equal(f.view.hasOriginal,false);assert.equal(f.view.resendAllowed,false);await f.c.submit(true);assert.equal(f.calls.upload.length,0);
});
test('retirement clears files/identity and rejects late responses and callbacks',async()=>{
 let resolve,progress;const f=fixture({upload:(_,__,p)=>{progress=p;return new Promise(r=>resolve=r);}});await f.c.initialize();f.c.add([file()]);const sent=f.c.submit();await tick();f.c.retire();progress({loaded:8,total:8,lengthComputable:true});resolve(status({state:'succeeded',phase:'published'}));await sent;assert.equal(f.view.mode,'retired');assert.equal(f.view.files.length,0);assert.equal(f.view.batch,null);assert.equal(f.calls.present,0);assert.equal(f.calls.retire,1);await f.c.initialize();assert.equal(f.view.mode,'retired');
});
test('changed access and authorization failures close controls before any further mutation',async()=>{
 const f=fixture();await f.c.initialize();f.transport.actor=async()=>{throw fail(403);};f.c.add([file()]);await f.c.submit();assert.equal(f.view.mode,'retired');assert.equal(f.calls.upload.length,0);
});
test('malformed receipts, wrong IDs and delivery fields are never accepted',async()=>{
 for(const invalid of [status({id:'bad'}),status({revision:-1}),status({url:'private'}),status({entries:[{id:entry,filename:'a',size:8,document:{id:1,filename:'a',effective_trashed:false,url:'private'}}]})])assert.throws(()=>receipt(invalid));
 const f=fixture({status:async()=>status({id:entry})});await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.check();assert.equal(f.view.mode,'uncertain');assert.equal(f.view.batch.id,id);
});
test('invalid retry receipt cannot authorize original-byte resend',async()=>{
 const held=status({state:'awaiting_action',phase:'receiving',error:'upload_incomplete',revision:4,allowed_actions:['retry','cancel']});
 const f=fixture({upload:async()=>{throw fail(503,{code:'upload_incomplete',operation:held});},transition:async()=>({...held,id:'invalid',revision:5}),status:async()=>held});
 await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.transition('retry');await tick();assert.equal(f.view.resendAllowed,false);assert.equal(f.view.mode,'held');
});
test('late older status cannot regress revision or revive held actions',async()=>{
 const f=fixture({upload:async()=>status({revision:7}),status:async()=>status({revision:6,state:'awaiting_action',allowed_actions:['retry']})});await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.check();assert.equal(f.view.batch.revision,7);assert.equal(f.view.mode,'processing');
});
test('receiving retry may reconcile first; original resend waits for missing-input status',async()=>{
 const held=status({state:'awaiting_action',phase:'receiving',error:'upload_incomplete',revision:4,allowed_actions:['retry','cancel']});
 const f=fixture({upload:async()=>{throw fail(503,{code:'upload_incomplete',operation:held});},transition:async()=>({...held,state:'reconciling',error:null,revision:5}),status:async()=>({...held,revision:6})});
 await f.c.initialize();f.c.add([file()]);await f.c.submit();await f.c.transition('retry');assert.equal(f.view.resendAllowed,false);await f.c.check();assert.equal(f.view.resendAllowed,true);
});
// Python's len(str) contract counts Unicode code points, without normalization.
const filenameCases=[
 ['ASCII','ordinary.txt'],['BMP','履歴書.txt'],['original review reproduction','😀'.repeat(126)+'.txt'],
 ['ASCII boundary','a'.repeat(251)+'.txt'],['BMP boundary','漢'.repeat(251)+'.txt'],
 ['supplementary boundary','😀'.repeat(251)+'.txt'],['mixed boundary','a'.repeat(125)+'😀'.repeat(126)+'.txt'],
 ['combining boundary','e\u0301'.repeat(125)+'x.txt']
];
test('Unicode filename selection and receipt boundaries share backend code-point semantics',()=>{
 for(const [label,name] of filenameCases){
  assert.ok(Array.from(name).length<=255,label);assert.equal(selectionError([file(name)]),'',label);
  const value=receipt(status({entries:[{id:entry,filename:name,size:8,document:null}]}));assert.equal(value.entries[0].filename,name,label+' must retain its exact original sequence');
 }
 for(const name of ['a'.repeat(252)+'.txt','漢'.repeat(252)+'.txt','😀'.repeat(252)+'.txt','e\u0301'.repeat(126)+'x.txt']){
  assert.ok(Array.from(name).length>255);assert.ok(selectionError([file(name)]));assert.throws(()=>receipt(status({entries:[{id:entry,filename:name,size:8,document:null}]})));
 }
});
test('Unicode receipt recovery preserves operation identity, bytes and saved activity without a new upload',async()=>{
 const name='😀'.repeat(126)+'.txt',accepted=status({entries:[{id:entry,filename:name,size:8,document:null}]});
 const f=fixture({upload:async(files,key)=>{f.calls.upload.push({files,key});return accepted;},lookup:async key=>{f.calls.lookup.push(key);return accepted;},recent:async()=>[accepted],status:async()=>accepted});
 await f.c.initialize();assert.equal(f.view.mode,'ready');f.c.add([file(name)]);await f.c.submit();assert.equal(f.view.mode,'processing');assert.equal(f.calls.upload.length,1);assert.equal(f.calls.upload[0].key,id);assert.equal(f.view.batch.entries[0].filename,name);
 const reloaded=fixture({recent:async()=>[accepted],status:async()=>accepted});await reloaded.c.initialize();assert.equal(reloaded.view.mode,'ready');reloaded.c.selectRecent(id);await tick();assert.equal(reloaded.view.mode,'processing');assert.equal(reloaded.view.batch.id,id);assert.equal(reloaded.view.hasOriginal,false);assert.equal(reloaded.calls.upload.length,0);
});
test('filename correction keeps malformed receipt structure rejected and retained redaction readable',()=>{
 for(const bad of [null,23,{},[], '😀'.repeat(256)])assert.throws(()=>receipt(status({entries:[{id:entry,filename:bad,size:8,document:null}]})));
 for(const data of [status({kind:'different'}),status({entries:[{id:entry,filename:'valid.txt',size:-1,document:null}]}),status({entries:[{id:entry,filename:'valid.txt',size:8,document:{id:0,filename:'valid.txt',effective_trashed:false}}]}),status({token:'must reject'})])assert.throws(()=>receipt(data));
 assert.equal(receipt(status({entries:[{id:entry,filename:'',size:8,document:null}]})).entries[0].filename,'','backend retention may redact old entry names');
});
