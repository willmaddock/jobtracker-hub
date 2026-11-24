const test = require('node:test');
const assert = require('node:assert/strict');
const {mount} = require('../../backend/web/static/web/company.js');
const workspaceAPI = require('../../_app/frontend/workspace-context.js');
const transportAPI = require('../../_app/frontend/api-client.js');

function fixture({handler, config:changes={}, binding=''}={}) {
  const document={visibilityState:'visible',activeElement:null,listeners:{},addEventListener(k,fn){this.listeners[k]=fn;}};
  function node(value='') { return {value,checked:false,disabled:false,hidden:true,textContent:'',attrs:{},listeners:{},
    setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
    addEventListener(k,fn){this.listeners[k]=fn;},focus(){document.activeElement=this;}}; }
  const canonical=node('New Group'),confirmed=node(),save=node('set'),remove=node('remove');
  const fields={canonical,confirmed,_jth_context:node(binding)};
  const form=node();form.elements={namedItem:name=>fields[name]||null};form.querySelectorAll=()=>[save,remove];
  const config={workspace:'12',actor:'1',source:'Original Co',supported:true,remove_allowed:true,
    review_href:'/app/w/12/companies/records/7/?q=a&archived=1&personal=1',...changes};
  const nodes={'company-alias-form':form,'company-alias-config':{textContent:JSON.stringify(config)},
    'company-alias-status':node(),'id_canonical_errors':node(),'id_confirmed_errors':node()};
  document.getElementById=id=>nodes[id];
  const calls=[],redirects=[],timers=[];
  const location={origin:'http://fixture.test',assign:path=>redirects.push(path)};
  function response(path,status,data,extras={}) {return {url:location.origin+path,status,redirected:false,text:async()=>JSON.stringify(data),...extras};}
  const fetchImpl=async(path,options)=>{
    calls.push({path,options});
    return handler ? handler(path,options,response) : response(path,200,path==='/api/auth/csrf'?{csrfToken:'synthetic-csrf'}:{ok:true});
  };
  const controller=mount({document,location,workspaceAPI,transportAPI,fetchImpl,
    setTimer:fn=>{timers.push(fn);return timers.length;},clearTimer:id=>{timers[id-1]=null;}});
  const submit=(operation='set')=>form.listeners.submit({preventDefault(){},submitter:{value:operation}});
  return {document,form,canonical,confirmed,save,remove,calls,redirects,timers,controller,nodes,submit,config};
}

test('explicit review is required before any authentication or mutation request',async()=>{
  const f=fixture();assert.equal(f.calls.length,0);await f.submit();
  assert.equal(f.calls.length,0);assert.equal(f.confirmed.attrs['aria-invalid'],'true');
  assert.equal(f.document.activeElement,f.confirmed);
});

test('one deliberate alias save uses existing CSRF transport and exact single-source payload',async()=>{
  const f=fixture();f.confirmed.checked=true;await f.submit();
  assert.deepEqual(f.calls.map(x=>x.path),['/api/auth/csrf','/api/workspaces/12/manage/merge/']);
  const sent=f.calls[1].options;
  assert.equal(sent.method,'POST');assert.equal(sent.credentials,'same-origin');assert.equal(sent.cache,'no-store');
  assert.equal(sent.headers['X-CSRFToken'],'synthetic-csrf');
  assert.deepEqual(JSON.parse(sent.body),{names:['Original Co'],canonical:'New Group'});
  assert.deepEqual(f.redirects,[f.config.review_href]);assert.equal(f.save.disabled,true);
});

test('remove calls only the existing unmerge endpoint without rewriting or resubmitting names',async()=>{
  const f=fixture();f.confirmed.checked=true;await f.submit('remove');
  assert.equal(f.calls[1].path,'/api/workspaces/12/manage/unmerge/');
  assert.deepEqual(JSON.parse(f.calls[1].options.body),{alias:'Original Co'});
});

test('gateway requests carry only the original server-issued lineage binding',async()=>{
  const f=fixture({binding:'synthetic-page-binding'});f.confirmed.checked=true;await f.submit();
  assert.equal(f.calls[0].options.headers['X-JTH-Context'],'synthetic-page-binding');
  assert.equal(f.calls[1].options.headers['X-JTH-Context'],'synthetic-page-binding');
  assert.equal(f.calls[1].options.body.includes('synthetic-page-binding'),false);
});

test('validation failure retains input with accessible errors; correction does not submit',async()=>{
  const f=fixture({handler:(path,options,response)=>response(path,path==='/api/auth/csrf'?200:400,
    path==='/api/auth/csrf'?{csrfToken:'synthetic-csrf'}:{canonical:['This field may not be blank.']})});
  f.canonical.value='';f.confirmed.checked=true;await f.submit();
  assert.equal(f.canonical.value,'');assert.equal(f.canonical.attrs['aria-invalid'],'true');
  assert.equal(f.nodes.id_canonical_errors.textContent,'This field may not be blank.');
  assert.equal(f.document.activeElement,f.canonical);assert.equal(f.save.disabled,false);assert.equal(f.canonical.disabled,false);
  f.canonical.value='Corrected';f.canonical.listeners.input();
  assert.equal(f.canonical.attrs['aria-invalid'],undefined);assert.equal(f.nodes.id_canonical_errors.textContent,'');
  assert.equal(f.confirmed.checked,false);assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);
});

test('double submission remains one mutation while controls are pending',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf' ? response(path,200,{csrfToken:'synthetic-csrf'}) :
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,200,{ok:true}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  assert.equal(f.canonical.disabled,true);assert.equal(f.confirmed.disabled,true);
  await f.submit();assert.equal(f.calls.length,2);resolvePost();await pending;
  assert.equal(f.redirects.length,1);
});

test('network uncertainty is terminal and never automatically replays a mutation',async()=>{
  const f=fixture({handler:(path,options,response)=>{
    if(path==='/api/auth/csrf')return response(path,200,{csrfToken:'synthetic-csrf'});
    throw new Error('Synthetic connection loss');
  }});f.confirmed.checked=true;await f.submit();await f.submit();
  assert.equal(f.calls.length,2);assert.equal(f.save.disabled,true);assert.equal(f.canonical.disabled,true);
  assert.equal(f.canonical.value,'New Group');assert.match(f.nodes['company-alias-status'].textContent,/could not be confirmed/);
  assert.equal(f.redirects.length,0);
});

test('timeout and late success cannot revive the form or redirect',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf' ? response(path,200,{csrfToken:'synthetic-csrf'}) :
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,200,{ok:true}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  f.timers[0]();resolvePost();await pending;await f.submit();
  assert.equal(f.redirects.length,0);assert.equal(f.save.disabled,true);assert.equal(f.calls.length,2);
});

test('hiding a page prevents stale completion and further requests',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf' ? response(path,200,{csrfToken:'synthetic-csrf'}) :
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,200,{ok:true}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  f.document.visibilityState='hidden';f.document.listeners.visibilitychange();resolvePost();await pending;await f.submit();
  assert.equal(f.redirects.length,0);assert.equal(f.calls.length,2);
});

test('missing source support, unavailable removal and unsafe review destinations cannot send requests',async()=>{
  for(const config of [{supported:false},{workspace:'../other'},{review_href:'https://evil.test/'},
                       {review_href:'/app/w/12/companies/records/7/?next=https://evil.test/'}]){
    const f=fixture({config});assert.equal(f.save.disabled,true);assert.equal(f.calls.length,0);
  }
  const f=fixture({config:{remove_allowed:false}});f.confirmed.checked=true;await f.submit('remove');
  assert.equal(f.calls.length,0);
});

test('authentication failures, wrong response destinations and malformed success remain unconfirmed',async()=>{
  for(const kind of ['mfa','redirect','shape']) {
    const f=fixture({handler:(path,options,response)=>{
      if(path==='/api/auth/csrf')return response(path,200,{csrfToken:'synthetic-csrf'});
      return kind==='mfa' ? response(path,403,{code:'mfa_required'}) : kind==='redirect' ?
        response(path,200,{ok:true},{redirected:true,url:'http://fixture.test/auth/sign-in/'}) : response(path,200,{unexpected:true});
    }});f.confirmed.checked=true;await f.submit();await f.submit();
    assert.equal(f.redirects.length,0);assert.equal(f.save.disabled,true);assert.equal(f.calls.length,2);
  }
});
