const test=require('node:test');
const assert=require('node:assert/strict');
const {mount}=require('../../backend/web/static/web/workspace.js');
const workspaceAPI=require('../../_app/frontend/workspace-context.js');
const transportAPI=require('../../_app/frontend/api-client.js');

function fixture({handler,config:changes={},binding=''}={}) {
  const document={visibilityState:'visible',activeElement:null,listeners:{},addEventListener(k,f){this.listeners[k]=f;}};
  function node(value='') {return {value,checked:false,disabled:true,hidden:true,textContent:'',attrs:{},listeners:{},
    setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
    addEventListener(k,f){this.listeners[k]=f;},focus(){document.activeElement=this;}};}
  const name=node('New workspace'),confirmed=node(),button=node();
  const fields={name,confirmed,_jth_context:node(binding)},form=node();
  form.elements={namedItem:k=>fields[k]||null};form.querySelector=()=>button;
  const config={actor:'1',selected:null,target:null,overview_href:'/app/workspaces/',available:true,...changes};
  const nodes={'workspace-name-form':form,'workspace-name-config':{textContent:JSON.stringify(config)},
    'workspace-name-status':node(),'id_name_errors':node(),'id_confirmed_errors':node()};
  document.getElementById=id=>nodes[id];
  const calls=[],redirects=[],timers=[],location={origin:'http://fixture.test',assign:path=>redirects.push(path)};
  function response(path,status,data,extras={}) {return {url:location.origin+path,status,redirected:false,text:async()=>JSON.stringify(data),...extras};}
  const fetchImpl=async(path,options)=>{
    calls.push({path,options});
    return handler ? handler(path,options,response) : response(path,path==='/api/auth/csrf'?200:config.target?200:201,
      path==='/api/auth/csrf'?{csrfToken:'synthetic-csrf'}:{id:config.target?Number(config.target):34,name:'Saved workspace'});
  };
  const controller=mount({document,location,workspaceAPI,transportAPI,fetchImpl,setTimer:fn=>{timers.push(fn);return timers.length;},clearTimer:id=>{timers[id-1]=null;}});
  const submit=()=>form.listeners.submit({preventDefault(){}});
  return {document,name,confirmed,button,config,calls,redirects,timers,controller,nodes,submit};
}

test('workspace writes require explicit confirmation and never send passive requests',async()=>{
  const f=fixture();assert.equal(f.calls.length,0);await f.submit();
  assert.equal(f.calls.length,0);assert.equal(f.document.activeElement,f.confirmed);
  assert.equal(f.confirmed.attrs['aria-invalid'],'true');
});

test('creation uses existing CSRF transport, name-only payload and returned stable ID',async()=>{
  const f=fixture();f.confirmed.checked=true;await f.submit();
  assert.deepEqual(f.calls.map(x=>x.path),['/api/auth/csrf','/api/workspaces/']);
  assert.deepEqual(JSON.parse(f.calls[1].options.body),{name:'New workspace'});
  assert.equal(f.calls[1].options.method,'POST');assert.equal(f.calls[1].options.headers['X-CSRFToken'],'synthetic-csrf');
  assert.equal(f.calls[1].options.credentials,'same-origin');assert.equal(f.calls[1].options.cache,'no-store');
  assert.deepEqual(f.redirects,['/app/w/34/pipeline/']);assert.equal(f.button.disabled,true);
});

test('rename targets the route-owned ID and preserves a different selected workspace for return',async()=>{
  const f=fixture({config:{target:'12',selected:'7',overview_href:'/app/workspaces/?workspace=7'}});
  f.confirmed.checked=true;await f.submit();
  assert.equal(f.calls[1].path,'/api/workspaces/12/rename/');
  assert.deepEqual(JSON.parse(f.calls[1].options.body),{name:'New workspace'});
  assert.deepEqual(f.redirects,['/app/workspaces/?workspace=7']);
});

test('gateway requests retain only the original server-issued lineage binding',async()=>{
  const f=fixture({binding:'synthetic-binding'});f.confirmed.checked=true;await f.submit();
  assert.equal(f.calls[0].options.headers['X-JTH-Context'],'synthetic-binding');
  assert.equal(f.calls[1].options.headers['X-JTH-Context'],'synthetic-binding');
  assert.equal(f.calls[1].options.body.includes('synthetic-binding'),false);
});

test('backend validation feedback is associated and correction never submits or retains consent',async()=>{
  const f=fixture({handler:(path,options,response)=>response(path,path==='/api/auth/csrf'?200:400,
    path==='/api/auth/csrf'?{csrfToken:'synthetic-csrf'}:{name:['This field may not be blank.']})});
  f.name.value='';f.confirmed.checked=true;await f.submit();
  assert.equal(f.name.attrs['aria-invalid'],'true');assert.equal(f.document.activeElement,f.name);
  assert.equal(f.nodes.id_name_errors.textContent,'This field may not be blank.');assert.equal(f.button.disabled,false);
  f.name.value='Corrected';f.name.listeners.input();
  assert.equal(f.name.attrs['aria-invalid'],undefined);assert.equal(f.nodes.id_name_errors.textContent,'');
  assert.equal(f.confirmed.checked,false);assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);
});

test('pending double submits produce exactly one create mutation with captured input',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf'?response(path,200,{csrfToken:'synthetic-csrf'}):
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,201,{id:34,name:'Saved'}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  assert.equal(f.name.disabled,true);assert.equal(f.confirmed.disabled,true);await f.submit();
  assert.equal(f.calls.length,2);resolvePost();await pending;assert.equal(f.redirects.length,1);
});

test('network uncertainty is terminal without automatic creation replay',async()=>{
  const f=fixture({handler:(path,options,response)=>{
    if(path==='/api/auth/csrf')return response(path,200,{csrfToken:'synthetic-csrf'});
    throw new Error('Synthetic network loss');
  }});f.confirmed.checked=true;await f.submit();await f.submit();
  assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);assert.equal(f.button.disabled,true);
  assert.equal(f.name.value,'New workspace');assert.match(f.nodes['workspace-name-status'].textContent,/could not be confirmed/);
});

test('timeout and late creation success cannot revive or navigate',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf'?response(path,200,{csrfToken:'synthetic-csrf'}):
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,201,{id:34,name:'Saved'}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  f.timers[0]();resolvePost();await pending;await f.submit();
  assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);assert.equal(f.button.disabled,true);
});

test('hidden document retires in-flight requests and rejects stale completion',async()=>{
  let resolvePost;
  const f=fixture({handler:(path,options,response)=>path==='/api/auth/csrf'?response(path,200,{csrfToken:'synthetic-csrf'}):
    new Promise(resolve=>{resolvePost=()=>resolve(response(path,201,{id:34,name:'Saved'}));})});
  f.confirmed.checked=true;const pending=f.submit();await new Promise(setImmediate);
  f.document.visibilityState='hidden';f.document.listeners.visibilitychange();resolvePost();await pending;await f.submit();
  assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);assert.equal(f.button.disabled,true);
});

test('invalid scope or arbitrary review destinations disable mutation without requests',()=>{
  for(const config of [{available:false},{actor:'../1'},{target:'0'},{selected:'001'},{overview_href:'https://evil.test/'},
    {overview_href:'/app/workspaces/?next=https://evil.test/'},{selected:'2',overview_href:'/app/workspaces/'}]) {
    const f=fixture({config});assert.equal(f.button.disabled,true);assert.equal(f.calls.length,0);
  }
});

test('auth conflicts, unsafe IDs, wrong rename identity and response redirects stay unconfirmed',async()=>{
  for(const kind of ['mfa','conflict','unsafe','redirect','wrong-target','wrong-status']) {
    const f=fixture({config:kind==='wrong-target'?{target:'12'}:{},handler:(path,options,response)=>{
      if(path==='/api/auth/csrf')return response(path,200,{csrfToken:'synthetic-csrf'});
      if(kind==='mfa')return response(path,403,{code:'mfa_required'});
      if(kind==='conflict')return response(path,409,{code:'gateway_session_obsolete'});
      return response(path,kind==='wrong-target'||kind==='wrong-status'?200:201,
        {id:kind==='unsafe'?Number.MAX_SAFE_INTEGER+1:34,name:'Saved'},kind==='redirect'?{redirected:true}:{});
    }});f.confirmed.checked=true;await f.submit();await f.submit();
    assert.equal(f.calls.length,2);assert.equal(f.redirects.length,0);assert.equal(f.button.disabled,true);
  }
});
