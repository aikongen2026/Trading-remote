/* Discovery filters and browser lifecycle, entirely synthetic and offline. */
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const discovery=require('./static/market-discovery.js');
const source=fs.readFileSync('./static/market-discovery.js','utf8');
const screenerSource=fs.readFileSync('./static/market-screener.js','utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function testPure() {
  const defaults=new URL(discovery.query(),'https://app.invalid');
  assert.equal(defaults.pathname,'/api/market-discovery');assert.equal(defaults.searchParams.get('limit'),'50');
  assert.equal(defaults.searchParams.get('sort'),'analysis_score');assert.equal(defaults.searchParams.get('max_age_sec'),null,'Entire catalog is visible during warmup; missing values stay unknown');
  const url=new URL(discovery.query({q:'A&B <script>',min_price:2,max_price:100,min_change:-20,max_change:60,min_volume:500,
    min_dollar_volume:10000,max_spread_bps:25,exchange:'NYSE',limit:100,sort:'dollar_volume',order:'asc'},100),'https://app.invalid');
  assert.equal(url.searchParams.get('q'),'A&B <script>');assert.equal(url.searchParams.get('min_change'),'-20');
  assert.equal(url.searchParams.get('limit'),'100');assert.equal(url.searchParams.get('offset'),'100');
  assert.equal(url.searchParams.get('exchange'),'NYSE');
  for(const values of [{limit:1000},{sort:'delete'},{order:'down'},{exchange:'<script>'},{min_price:-1},
    {min_price:20,max_price:10},{min_change:40,max_change:20},{min_volume:'Infinity'},{max_age_sec:1}, {min_price:true}])assert.throws(()=>discovery.query(values));
  assert.equal(new URL(discovery.query({},-50),'https://app.invalid').searchParams.get('offset'),'0');
  const parsed=discovery.rows([{symbol:' aapl ',name:'<img src=x onerror=alert(1)>',price:10,volume:0,eligible:true,candidate:true},
    {symbol:'AAPL',price:999},{symbol:'<script>',price:1},{symbol:'MSFT',price:null,change_pct:null,analysis_score:''},
    {symbol:'BAD',price:Infinity,volume:-1,eligible:'true'}]);
  assert.equal(parsed.length,3);assert.equal(parsed[0].symbol,'AAPL');assert.equal(parsed[0].price,10);assert.equal(parsed[0].volume,0);
  assert.equal(parsed[1].price,null);assert.equal(parsed[1].change_pct,null);assert.equal(parsed[1].analysis_score,null);
  assert.equal(parsed[2].volume,null);assert.equal(parsed[2].eligible,false);
  const fallback=discovery.rows([{symbol:'AAPL',price:10,price_source:'IEX_TRADE',quote_at:new Date().toISOString(),fresh:true}])[0];
  assert.equal(fallback.fresh,false);assert.equal(fallback.quote_at,null,'Quote timestamp cannot stand in for a fallback trade timestamp');
  assert.equal(discovery.rows(Array(500).fill({symbol:'AAPL'})).length,1);
  const when=Date.parse('2026-12-02T20:00:00Z'),quote={fresh:true,quote_at:new Date(when).toISOString()};
  assert.equal(discovery.fresh(quote,when+60000),true);assert.equal(discovery.fresh(quote,when+60001),false);
  assert.equal(discovery.fresh(quote,when-1),false);assert.equal(discovery.fresh({...quote,fresh:false},when),false);
  assert.equal(discovery.count(null),null);assert.equal(discovery.count(false),null);assert.equal(discovery.count(-1),null);
}

function harness(options={}) {
  const nodes={},requests=[],timers=new Map(),observers=[],listeners={},dirty=new Set(),opened=[];
  let document,clockOffset=0,timerId=0;
  class ClockDate extends Date {constructor(...args){super(...(args.length?args:[Date.now()+clockOffset]));}static now(){return Date.now()+clockOffset;}}
  class Element {
    constructor(tag,id=''){this.tagName=tag.toUpperCase();this.id=id;this.children=[];this.events={};this.attributes={};this.dataset={};this.value='';this.disabled=false;this._hidden=false;this._text='';}
    set hidden(value){if(this._hidden!==!!value){this._hidden=!!value;dirty.add(this);}}
    get hidden(){return this._hidden;}
    set textContent(value){this._text=String(value);this.children=[];}
    get textContent(){return this._text+this.children.map(node=>node.textContent).join('');}
    set innerHTML(_value){throw new Error('Unsafe HTML assignment');}
    append(...nodes){this.children.push(...nodes);}
    replaceChildren(...nodes){this.children=nodes;this._text='';}
    setAttribute(name,value){this.attributes[name]=String(value);}
    addEventListener(name,fn){(this.events[name]??=[]).push(fn);}
  }
  for(const id of ['mtOverlay','mtChartWorkspace','mtExternalPanel','mtExternalHost','mtExternalStatus','mtChartTab','mtDiscoveryTab','mtExternal',
    'mdPanel','mdFilters','mdSearch','mdExchange','mdMinPrice','mdMaxPrice','mdMinChange','mdMaxChange','mdMinVolume','mdMinDollarVolume','mdMaxSpread',
    'mdMaxAge','mdSort','mdOrder','mdLimit','mdRefresh','mdReset','mdCounts','mdStatus','mdRows','mdPageCount','mdPrevious','mdNext','mdShadow','mdCoverage'])nodes[id]=new Element('div',id);
  nodes.mtOverlay.hidden=true;nodes.mdPanel.hidden=true;nodes.mtExternalPanel.hidden=true;
  document={hidden:false,getElementById:id=>nodes[id]||null,createElement:tag=>new Element(tag),addEventListener:(name,fn)=>(listeners[name]??=[]).push(fn)};
  class Observer {constructor(fn){this.fn=fn;this.targets=[];observers.push(this);}observe(node){this.targets.push(node);}}
  const window={MutationObserver:Observer,
    setTimeout:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id;},clearTimeout:id=>timers.delete(id),
    TradingMarketTerminal:{open:symbol=>{opened.push(symbol);window.TradingMarketViews.show('chart');}},
    fetch:(url,init)=>new Promise((resolve,reject)=>{
      assert.ok(url.startsWith('/api/market-discovery?'));assert.equal(init.method,'GET');assert.equal(init.credentials,'same-origin');assert.equal(init.cache,'no-store');
      const request={url,init,resolve,reject};requests.push(request);
      if(options.abortReject!==false)init.signal.addEventListener('abort',()=>{const error=new Error('Aborted');error.name='AbortError';reject(error);});
    })};
  const context={window,document,Intl,Date:ClockDate,URLSearchParams,AbortController,MutationObserver:Observer,console};vm.createContext(context);
  vm.runInContext(source,context,{filename:'market-discovery.js'});vm.runInContext(screenerSource,context,{filename:'market-screener.js'});dirty.clear();
  async function flush(){for(let i=0;i<10 && dirty.size;i++){const changes=new Set(dirty);dirty.clear();for(const observer of observers)if(observer.targets.some(node=>changes.has(node)))observer.fn();}await tick();await tick();}
  async function fire(id,event='click'){for(const fn of nodes[id].events[event]||[])fn({target:nodes[id],preventDefault(){}});await flush();}
  return {window,document,nodes,requests,timers,opened,fire,
    choose:async view=>{nodes.mtOverlay.hidden=false;window.TradingMarketViews.show(view);await flush();},
    close:async()=>{nodes.mtOverlay.hidden=true;await flush();},
    reply:async(request,data,status=200)=>{request.resolve({ok:status>=200&&status<300,status,json:async()=>data,headers:{get:()=>null}});await flush();},
    visibility:async hidden=>{document.hidden=hidden;for(const fn of listeners.visibilitychange||[])fn();await flush();},
    advance:async duration=>{clockOffset+=duration;const due=Array.from(timers).filter(([,timer])=>timer.delay<=duration);for(const [id,timer] of due){timers.delete(id);timer.fn();}await flush();},
    clickRow:async index=>{const button=nodes.mdRows.children[index].children[0].children[0];for(const fn of button.events.click||[])fn({});await flush();}
  };
}
function payload(extra={}) {
  const at=new Date().toISOString();
  return {ok:true,source:'Alpaca IEX',rows:[
    {symbol:'AAPL',name:'Example A <script>',market:'STOCK',exchange:'NASDAQ',price:100,price_source:'IEX_QUOTE_MID',change_pct:2,volume:10000,dollar_volume:1000000,spread_bps:2,analysis_score:70,eligible:true,candidate:true,observed_at:at,quote_at:at,fresh:true},
    {symbol:'MSFT',name:'Example M',market:'STOCK',exchange:'NASDAQ',price:null,change_pct:null,volume:null,dollar_volume:null,spread_bps:null,analysis_score:null,eligible:false,candidate:false,observed_at:at,quote_at:null,fresh:false}],
    total:60,limit:50,offset:0,has_more:true,
    summary:{catalog_count:5000,scanned_24h:2000,eligible_count:100,core_count:75,selected_count:25,last_catalog_at:at,last_scan_at:at,state:'SCANNING',feed:'iex',batch_size:100,interval_sec:30,refresh_cycle_estimate_sec:1500,
      shadow:{pending:25,measured_15m:10,measured_60m:5,missed:2,mean_return_15m_pct:.1,mean_return_60m_pct:null}},...extra};
}

async function testLifecycleAndViews() {
  const h=harness();assert.equal(h.requests.length,0);assert.equal(h.nodes.mtExternalHost.children.length,0);
  await h.fire('mtDiscoveryTab');assert.equal(h.requests.length,0,'Closed overlay remains idle');
  await h.choose('discovery');assert.equal(h.requests.length,1);assert.equal(h.nodes.mdPanel.hidden,false);assert.equal(h.nodes.mtChartWorkspace.hidden,true);
  assert.equal(h.nodes.mtExternalPanel.hidden,true);assert.equal(h.nodes.mtDiscoveryTab.attributes['aria-pressed'],'true');
  await h.reply(h.requests[0],payload());
  assert.equal(h.nodes.mdRows.children.length,2);assert.match(h.nodes.mdRows.textContent,/<script>/,'Company names remain inert text');
  assert.match(h.nodes.mdRows.children[1].textContent,/Ukjent/);assert.match(h.nodes.mdCounts.textContent,/75i kjerneuniverset/);
  assert.match(h.nodes.mdCoverage.textContent,/Alpaca IEX/);assert.match(h.nodes.mdShadow.textContent,/målt etter 15 min/);
  assert.equal(h.nodes.mdNext.disabled,false);
  await h.fire('mdNext');assert.equal(new URL(h.requests[1].url,'https://app.invalid').searchParams.get('offset'),'50');
  await h.reply(h.requests[1],payload({offset:50,has_more:false}));assert.equal(h.nodes.mdNext.disabled,true);assert.equal(h.nodes.mdPrevious.disabled,false);
  await h.fire('mtExternal');assert.equal(h.nodes.mdPanel.hidden,true);assert.equal(h.nodes.mtExternalPanel.hidden,false);
  assert.equal(h.nodes.mtExternalHost.children.length,1);assert.equal(h.timers.size,0,'External view stops discovery polling');
  await h.advance(60001);assert.equal(h.requests.length,2);
  await h.fire('mtChartTab');assert.equal(h.nodes.mtExternalHost.children.length,0,'Chart view disposes the external iframe');assert.equal(h.nodes.mtChartWorkspace.hidden,false);
  await h.fire('mtDiscoveryTab');assert.equal(h.requests.length,3);await h.reply(h.requests[2],payload({offset:50,has_more:false}));
  await h.clickRow(0);assert.deepEqual(h.opened,['AAPL']);assert.equal(h.nodes.mtChartWorkspace.hidden,false);assert.equal(h.nodes.mdPanel.hidden,true);
  await h.close();assert.equal(h.timers.size,0);
}

async function testFiltersCancellationAndRefresh() {
  const h=harness({abortReject:false});await h.choose('discovery');const first=h.requests[0];
  h.nodes.mdMinPrice.value='100';h.nodes.mdMaxPrice.value='10';await h.fire('mdFilters','submit');
  assert.equal(h.requests.length,1);assert.match(h.nodes.mdStatus.textContent,/Filtrene er ikke endret/);
  h.nodes.mdMinPrice.value='2';h.nodes.mdMaxPrice.value='100';h.nodes.mdSearch.value='A&B';await h.fire('mdFilters','submit');
  assert.equal(first.init.signal.aborted,true);assert.equal(h.requests.length,2);assert.equal(new URL(h.requests[1].url,'https://app.invalid').searchParams.get('q'),'A&B');
  await h.reply(h.requests[1],payload({rows:[{...payload().rows[0],symbol:'NEW'}],total:1,has_more:false}));
  await h.reply(first,payload());assert.match(h.nodes.mdRows.textContent,/NEW/);assert.ok(!h.nodes.mdRows.textContent.includes('AAPL'),'Old response cannot replace current filtered results');
  await h.advance(60001);assert.equal(h.requests.length,3,'Visible view refreshes once per minute');
  const pending=h.requests[2];await h.visibility(true);assert.equal(pending.init.signal.aborted,true);assert.equal(h.timers.size,0);
  await h.reply(pending,payload());assert.match(h.nodes.mdRows.textContent,/NEW/);await h.advance(180000);assert.equal(h.requests.length,3);
  await h.visibility(false);assert.equal(h.requests.length,4);await h.reply(h.requests[3],payload({total:2,has_more:false}));
  await h.close();assert.equal(h.timers.size,0);await h.advance(60001);assert.equal(h.requests.length,4);
}

async function testUnknownAndErrors() {
  const h=harness();await h.choose('discovery');await h.reply(h.requests[0],payload());
  await h.fire('mdRefresh');await h.reply(h.requests[1],{ok:false,error:'discovery_busy',retry_after_sec:120},503);
  assert.equal(h.nodes.mdRows.children.length,2);assert.match(h.nodes.mdStatus.textContent,/Forrige lagrede oversikt/);
  await h.fire('mdRefresh');assert.equal(h.requests.length,2,'Manual refresh respects server retry delay');
  await h.advance(120001);assert.equal(h.requests.length,3);assert.match(h.nodes.mdRows.textContent,/eldre kurs/,'Old quote eligibility expires locally');
  await h.reply(h.requests[2],{ok:false,error:'unauthorized'},401);assert.match(h.nodes.mdStatus.textContent,/Logg inn/);
  assert.ok(!h.nodes.mdRows.textContent.includes('AAPL'));assert.equal(h.timers.size,0);
  await h.advance(600001);await h.fire('mdRefresh');assert.equal(h.requests.length,3,'Expired session is not polled repeatedly');await h.close();

  const unknown=harness();await unknown.choose('discovery');await unknown.reply(unknown.requests[0],{ok:true,rows:[],total:0,offset:0,limit:50,has_more:false,summary:{state:'STARTING'}});
  assert.match(unknown.nodes.mdCounts.textContent,/Ukjentaksjer i katalogen/);assert.match(unknown.nodes.mdStatus.textContent,/bygger opp/);await unknown.close();

  const live=harness();await live.choose('discovery');await live.reply(live.requests[0],{ok:false,error:'paper_only_required'},403);
  assert.match(live.nodes.mdStatus.textContent,/PAPER/);assert.equal(live.timers.size,0);await live.fire('mdRefresh');assert.equal(live.requests.length,1);await live.close();
}

const watchdog=setTimeout(()=>{console.error('market_discovery_test: test did not finish');process.exitCode=1;},5000);
(async()=>{testPure();await testLifecycleAndViews();await testFiltersCancellationAndRefresh();await testUnknownAndErrors();
  console.log('market_discovery_test: filters, bounded rows, provenance, view isolation, pagination, cancellation, freshness and errors passed');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(()=>clearTimeout(watchdog));
