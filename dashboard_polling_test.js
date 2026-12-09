/* Execute the actual dashboard/research polling code without network or broker. */
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('./control_server.py','utf8');
const apiSource=source.match(/^async function apiFetch\(.*$/m)[0];
const postSource=source.match(/^async function postControl\(.*$/m)[0];
const pollingSource=source.slice(source.indexOf('let dashboardRefreshMs=10000;'),
  source.indexOf('// End dashboard GET polling.')+'// End dashboard GET polling.'.length);
const researchSource=fs.readFileSync('./static/paper-research.js','utf8');
const hudBegin=source.indexOf('let hudLatestStatus=null');
const hudEnd=source.indexOf("document.addEventListener('keydown',event=>{if(event.key==='Escape')hudClose()});",hudBegin);
assert.ok(hudBegin>=0&&hudEnd>hudBegin,'actual HUD functions are present');
const hudSource=source.slice(hudBegin,hudEnd);
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function harness(kind,options={}) {
  const requests=[],nodes={},timers=new Map(),listeners={},rendered=[];let timerId=0;
  const node=id=>nodes[id]??=( {textContent:'',innerHTML:'',style:{},value:'scalp',disabled:false,
    classList:{toggle(){}},setAttribute(){},children:[],appendChild(child){this.children.push(child);},replaceChildren(...children){this.children=children;}} );
  const document={hidden:options.hidden===true,getElementById:node,
    createElement:tag=>({tagName:tag,textContent:'',children:[],appendChild(child){this.children.push(child);}}),
    addEventListener:(name,fn)=>(listeners[name]??=[]).push(fn)};
  const context={document,window:{},console,AbortController,location:{href:'/'},safeHtml:String,strategySaving:false,strategyChoiceDirty:false,
    pendingControl:null,controlSeq:0,
    setTimeout:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id;},clearTimeout:id=>timers.delete(id),
    pill:String,money:String,fmt:String,renderProfit(){},renderSymbols:values=>rendered.push(values),renderOrders(){},selectedControl(){},controlMessage(){},
    setKpi:(id,value)=>{node(id).textContent=String(value);},
    fetch:(url,init={})=>new Promise((resolve,reject)=>{
      const request={url,init,resolve,reject};requests.push(request);
      if(options.ignoreAbort!==true)init.signal?.addEventListener('abort',()=>{const error=new Error('Aborted');error.name='AbortError';reject(error);});
    })};
  vm.createContext(context);vm.runInContext(apiSource+'\n'+(kind==='dashboard'?hudSource+'\n'+postSource+'\n'+pollingSource:researchSource),context);
  return {context,document,nodes,requests,timers,rendered,
    call:(name,...args)=>context[name](...args),
    hudStatus:()=>vm.runInContext('hudLatestStatus',context),
    flush:async()=>{await tick();await tick();},
    visibility:async hidden=>{document.hidden=hidden;for(const fn of listeners.visibilitychange||[])fn();await tick();await tick();},
    fireTimer:async delay=>{const due=Array.from(timers).filter(([,timer])=>timer.delay===delay);for(const [id,timer] of due){timers.delete(id);timer.fn();}await tick();await tick();},
    reply:async(request,data={},status=200)=>{request.resolve({ok:status>=200&&status<300,status,headers:{get:()=> '"test-etag"'},json:async()=>data});await tick();await tick();},
    statusRequests:()=>requests.filter(request=>request.url==='/api/status?compact=1'),
    researchRequests:()=>requests.filter(request=>request.url==='/api/research')
  };
}
const status=(extra={})=>({auth_ok:true,engine_state:'RUNNING',paper:true,market_mode:'auto',strategy_mode:'scalp',symbols:{},orders:[],render_usage:{policy:'NORMAL'},...extra});

async function testDashboardVisibilityAndFrequency() {
  const h=harness('dashboard');assert.equal(h.requests.length,1);
  await h.reply(h.requests[0],status());assert.deepEqual(Array.from(h.timers.values()).map(timer=>timer.delay),[10000]);
  await h.visibility(true);assert.equal(h.timers.size,0);await h.fireTimer(10000);assert.equal(h.requests.length,1);
  await h.visibility(false);assert.equal(h.requests.length,2,'Returning to a visible tab fetches immediately');
  await h.visibility(false);await h.visibility(false);h.call('refreshLoop');await h.flush();assert.equal(h.requests.length,2,'Repeated visible events share the one pending GET');
  await h.reply(h.requests[1],status());assert.equal(h.timers.size,1);
  await h.fireTimer(10000);assert.equal(h.requests.length,3,'Visible dashboard keeps its original ten-second interval');
  await h.reply(h.requests[2],status({render_usage:{policy:'WARN'}}));assert.deepEqual(Array.from(h.timers.values()).map(timer=>timer.delay),[60000],'Existing resource policy interval is unchanged');
  await h.visibility(true);

  const initial=harness('dashboard',{hidden:true});assert.equal(initial.requests.length,0,'Initially hidden dashboard does not poll');
  await initial.visibility(true);assert.equal(initial.requests.length,0);await initial.visibility(false);assert.equal(initial.requests.length,1);await initial.visibility(true);
}

async function testDashboardRacesAndAuthentication() {
  const h=harness('dashboard',{ignoreAbort:true});const old=h.requests[0];
  await h.visibility(true);assert.equal(old.init.signal.aborted,true);await h.visibility(false);assert.equal(h.requests.length,2);
  await h.reply(h.requests[1],status({version:'NEW'}));await h.reply(old,status({version:'OLD'}));
  assert.equal(h.hudStatus().version,'NEW','A late aborted response cannot roll dashboard state backwards');
  assert.equal(h.timers.size,1);await h.visibility(true);

  const auth=harness('dashboard');await auth.reply(auth.requests[0],{},401);
  assert.equal(auth.context.location.href,'/login');assert.equal(auth.timers.size,0);
  await auth.visibility(true);await auth.visibility(false);await auth.fireTimer(10000);assert.equal(auth.requests.length,1,'Expired authentication does not restart polling');

  const ordinary=harness('dashboard');await ordinary.reply(ordinary.requests[0],{},503);
  assert.equal(ordinary.nodes.liveText.textContent,'OFFLINE');assert.deepEqual(Array.from(ordinary.timers.values()).map(timer=>timer.delay),[10000]);await ordinary.visibility(true);
}

async function testControlPostsStayIndependent() {
  const h=harness('dashboard');const preControl=h.requests[0];
  const save=h.call('postControl','/api/control',{armed:false,paused:true});await h.flush();
  const post=h.requests.find(request=>request.init.method==='POST');assert.ok(post);assert.equal(post.init.signal,undefined);
  assert.deepEqual(JSON.parse(post.init.body),{armed:false,paused:true});await h.reply(post,{ok:true,control_revision:'saved'});
  assert.equal(h.statusRequests().length,1,'Control acknowledgement waits for the existing GET before starting its fresh follow-up');
  await h.reply(preControl,status({version:'BEFORE_POST'}));assert.equal(h.statusRequests().length,2);
  await h.reply(h.statusRequests()[1],status({version:'AFTER_POST',control_revision:'saved'}));assert.equal(await save,true);
  assert.equal(h.hudStatus().version,'AFTER_POST');await h.visibility(true);

  const hidden=harness('dashboard');await hidden.reply(hidden.requests[0],status());
  const saving=hidden.call('postControl','/api/control',{armed:false,paused:true});await hidden.flush();const pendingPost=hidden.requests.at(-1);
  await hidden.visibility(true);assert.equal(pendingPost.init.signal,undefined,'Hiding a tab never attaches cancellation to a control POST');
  await hidden.reply(pendingPost,{ok:true,control_revision:'saved-hidden'});assert.equal(await saving,true);
  assert.equal(hidden.statusRequests().length,1,'Background control completion does not resume status polling');
  await hidden.visibility(false);assert.equal(hidden.statusRequests().length,2,'Status is reconciled immediately on return');await hidden.visibility(true);
}

async function testResearchVisibilityAndFrequency() {
  const h=harness('research');assert.equal(h.requests.length,0,'Research does not poll before being requested');
  await h.visibility(true);await h.visibility(false);assert.equal(h.requests.length,0);
  const read=h.call('showResearch');await h.flush();assert.equal(h.researchRequests().length,1);
  h.call('showResearch');await h.flush();assert.equal(h.researchRequests().length,1,'Repeated requests share one research GET');
  await h.reply(h.requests[0],{busy:true});await read;assert.deepEqual(Array.from(h.timers.values()).map(timer=>timer.delay),[3000]);
  await h.fireTimer(3000);assert.equal(h.requests.length,2);const pending=h.requests[1];
  await h.visibility(true);assert.equal(pending.init.signal.aborted,true);assert.equal(h.timers.size,0);await h.fireTimer(3000);assert.equal(h.requests.length,2);
  await h.visibility(false);assert.equal(h.requests.length,3);await h.visibility(false);assert.equal(h.requests.length,3);
  await h.reply(h.requests[2],{busy:false,results:{symbols:{}},realized_review:{available:false}});assert.equal(h.timers.size,0,'Finished research stops its busy polling');await h.visibility(true);

  const initial=harness('research',{hidden:true});await initial.call('showResearch');assert.equal(initial.requests.length,0);
  await initial.visibility(false);assert.equal(initial.requests.length,1);await initial.visibility(true);
}

async function testResearchRacesPostsAndAuthentication() {
  const h=harness('research',{ignoreAbort:true});h.call('showResearch');await h.flush();const old=h.requests[0];
  await h.visibility(true);await h.visibility(false);await h.reply(h.requests[1],{busy:false,error:'NEW_RESULT'});
  await h.reply(old,{busy:true});assert.match(h.nodes.researchState.textContent,/NEW_RESULT/);assert.equal(h.timers.size,0);await h.visibility(true);

  const job=harness('research');const running=job.call('runResearch');await job.flush();const post=job.requests[0];
  assert.equal(post.url,'/api/research/run');assert.equal(post.init.method,'POST');assert.equal(post.init.signal,undefined);
  await job.visibility(true);await job.reply(post,{ok:true});await running;assert.equal(job.requests.length,1,'A hidden tab does not poll the new job, and does not cancel its POST');
  await job.visibility(false);assert.equal(job.researchRequests().length,1);await job.reply(job.requests[1],{busy:true});assert.equal(job.nodes.researchRun.disabled,false);await job.visibility(true);

  const before=harness('research');before.call('showResearch');await before.flush();const prior=before.requests[0];
  const rerun=before.call('runResearch');await before.flush();await before.reply(before.requests[1],{ok:true});
  assert.equal(before.researchRequests().length,1);await before.reply(prior,{busy:false,results:{symbols:{}}});assert.equal(before.researchRequests().length,2,'Research start performs a new GET after any old result request');
  await before.reply(before.researchRequests()[1],{busy:true});await rerun;await before.visibility(true);

  const auth=harness('research');auth.call('showResearch');await auth.flush();await auth.reply(auth.requests[0],{},401);
  assert.equal(auth.context.location.href,'/login');assert.match(auth.nodes.researchState.textContent,/Logg inn/);assert.equal(auth.timers.size,0);
  await auth.visibility(true);await auth.visibility(false);await auth.call('showResearch');assert.equal(auth.requests.length,1);
}

function testResearchPartialAndPersistentHistory() {
  const h=harness('research');
  h.call('renderResearch',{results:{symbols:{},decision_evidence:{state:'PARTIAL_EVIDENCE',
    error:'TIME_BUDGET',recorded_rows:512,markets:{CRYPTO:{fresh_candidates:5,labeled_15m:2,selected_15m:4}}},
    independent_market_archive:{state:'EVALUATED_RESEARCH_ONLY',span_days:15.854,requested_days:90,common_slots:663,validation_passed:false},
    trading_ai_v6:{version:'trading-intelligence-v6.8',models:{
      decision_crypto:{state:'INSUFFICIENT_EVIDENCE',samples:7,technical_challenger:{state:'TRAINED_SHADOW',samples:120,brier:.2,baseline_brier:.24}},
      decision_stock:{state:'TRAINED_SHADOW',development:90,holdout:30,brier:.19,baseline_brier:.22,
        technical_challenger:{state:'TRAINED_SHADOW',samples:120,brier:.18,baseline_brier:.22,holdout:30,feature_support:{outside_any:1}}}
    }}},
    independent_market_learning:{version:'independent-crypto-v1',state:'OBSERVING',storage:'PERSISTENT_SQLITE',completed_windows:37,archived_completed_windows:37}});
  const text=h.nodes.researchState.textContent;
  assert.match(text,/PARTIAL_EVIDENCE/);
  assert.match(text,/Delvis innlest/);
  assert.match(text,/Permanent SQLite-arkiv/);
  assert.match(text,/37 permanent arkiverte/);
  assert.match(text,/15\.85 dager faktisk datadekning/);
  assert.match(text,/Teknisk utfordrer: TRAINED_SHADOW/);
  assert.match(text,/Støtteområde ikke rapportert/);
  assert.match(text,/1\/30 utenfor treningsområdet/);
  assert.doesNotMatch(text,/RAM, ingen ordretilgang/);
}

const watchdog=setTimeout(()=>{console.error('dashboard_polling_test: asynchronous test did not finish');process.exitCode=1;},5000);
(async()=>{await testDashboardVisibilityAndFrequency();await testDashboardRacesAndAuthentication();await testControlPostsStayIndependent();
  await testResearchVisibilityAndFrequency();await testResearchRacesPostsAndAuthentication();testResearchPartialAndPersistentHistory();
  console.log('dashboard_polling_test: hidden/visible, active intervals, request deduplication, stale responses, auth and independent POSTs passed');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(()=>clearTimeout(watchdog));
