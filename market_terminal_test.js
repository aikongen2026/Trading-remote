/* Deterministic indicator and browser-lifecycle regressions. No broker or network. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const math=require('./static/market-terminal.js');
const pnl=require('./static/symbol-pnl.js');
const source=fs.readFileSync('./static/market-terminal.js','utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const json=(value,status=200,headers={})=>({ok:status>=200 && status<300,status,json:async()=>value,headers:{get:key=>headers[key]??null}});
const clone=value=>JSON.parse(JSON.stringify(value));
const closeTo=(actual,expected,epsilon=1e-9)=>assert.ok(Math.abs(actual-expected)<epsilon,`${actual} != ${expected}`);
const base=Date.parse('2026-12-01T14:30:00Z')/1000;
const bars=(values,start=base)=>values.map((close,index)=>({time:start+index*60,open:close,high:close+1,low:Math.max(0.01,close-1),close,volume:10+index}));
const range=n=>Array.from({length:n},(_,i)=>i+1);

function testMath() {
  assert.equal(math.number(null),null);assert.equal(math.number(''),null);assert.equal(math.number(true),null);
  assert.equal(math.number('0'),0);assert.equal(math.number(Infinity),null);
  assert.equal(math.symbolName(' aapl '),'AAPL');assert.equal(math.symbolName('brk.b'),'BRK.B');
  assert.equal(math.symbolName('btcusd'),'BTC/USD');assert.equal(math.symbolName('SOL/USD'),'SOL/USD');
  for(const bad of ['<img src=x onerror=alert(1)>','AAPL?auth=secret','javascript:alert(1)','AAPL#account','AAPL/USD/TEST','A'.repeat(40),'BTC/EUR'])assert.equal(math.symbolName(bad),'');
  const normalized=math.normalizeCandles([...bars([10,11,12]),{...bars([11])[0],time:base+60},
    {time:base+120,open:100,close:100,high:20,low:15,volume:10},{...bars([5])[0],time:NaN}]);
  assert.equal(normalized.length,3);assert.deepEqual(normalized.map(x=>x.time),[base,base+60,base+120]);
  assert.equal(normalized[2].close,12,'Invalid later duplicate cannot replace a valid bar');
  const bounded=math.normalizeCandles(bars(range(1400)));assert.equal(bounded.length,600);assert.equal(bounded[0].close,801);
  assert.equal(math.normalizeCandles([{...bars([5])[0],volume:null}])[0].volume,null,'Missing volume is never zero');

  const trend=bars(range(80)), computed=math.indicators(trend,'1m','CRYPTO');
  assert.equal(computed.sma20[18].value,undefined);closeTo(computed.sma20[19].value,10.5);
  closeTo(computed.sma20[20].value,11.5);assert.equal(computed.sma50[48].value,undefined);closeTo(computed.sma50[49].value,25.5);
  closeTo(computed.bandUpper[19].value,10.5+2*Math.sqrt(33.25));
  closeTo(computed.bandLower[19].value,10.5-2*Math.sqrt(33.25));
  assert.equal(computed.rsi[13].value,undefined);assert.equal(computed.rsi[14].value,100);
  assert.equal(math.indicators(bars(range(30).map(i=>40-i)),'1m','CRYPTO').rsi[14].value,0);
  const flat=math.indicators(bars(Array(80).fill(50)),'1m','CRYPTO');
  assert.equal(flat.rsi[14].value,50);assert.equal(flat.bandUpper[19].value,50);assert.equal(flat.bandLower[19].value,50);
  assert.equal(flat.macd[24].value,undefined);assert.equal(flat.macd[25].value,0);
  assert.equal(flat.signal[32].value,undefined);assert.equal(flat.signal[33].value,0);assert.equal(flat.histogram[33].value,0);
  closeTo(computed.macd[25].value,7);closeTo(computed.signal[33].value,7);closeTo(computed.histogram[33].value,0);
  const prefix=math.indicators(trend.slice(0,45),'1m','CRYPTO');
  const extended=math.indicators([...trend.slice(0,45),...bars(Array(35).fill(9999),base+45*60)],'1m','CRYPTO');
  for(const key of Object.keys(prefix))assert.deepEqual(extended[key].slice(0,45),prefix[key],key+' must not look ahead');

  const missing=[...trend.slice(0,25),...trend.slice(26)];
  const gap=math.indicators(missing,'1m','CRYPTO');
  assert.equal(gap.sma20[25].value,undefined);assert.equal(gap.sma20[43].value,undefined);assert.ok(Number.isFinite(gap.sma20[44].value));
  assert.equal(gap.rsi[38].value,undefined);assert.equal(gap.rsi[39].value,100);
  assert.equal(gap.signal[57].value,undefined);assert.ok(Number.isFinite(gap.signal[58].value));
  const t=value=>Date.parse(value)/1000;
  assert.equal(math.unexpectedGap(t('2026-12-01T15:00:00Z'),t('2026-12-01T15:03:00Z'),'1m','STOCK'),true);
  assert.equal(math.unexpectedGap(t('2026-12-01T20:59:00Z'),t('2026-12-02T14:30:00Z'),'1m','STOCK'),false);
  assert.equal(math.unexpectedGap(t('2026-11-27T20:59:00Z'),t('2026-11-30T14:30:00Z'),'1m','STOCK'),false);
  assert.equal(math.unexpectedGap(t('2026-11-27T05:00:00Z'),t('2026-11-30T05:00:00Z'),'1d','STOCK'),false);
  assert.equal(math.unexpectedGap(t('2026-12-01T20:59:00Z'),t('2026-12-03T14:30:00Z'),'1m','STOCK'),true);
  assert.equal(math.unexpectedGap(t('2026-11-27T20:59:00Z'),t('2026-11-30T14:30:00Z'),'1m','CRYPTO'),true);
  assert.equal(gap.sma20.length,missing.length,'Gaps do not create fabricated bars');

  const executions=[{id:'actual',time:base,fill_epoch:base+3,side:'buy',price:11,qty:2},
    {id:'actual',time:base,fill_epoch:base+3,side:'buy',price:11,qty:2},
    {id:'signal',time:base,fill_epoch:base+4,side:'hold',price:11,qty:1},
    {id:'off-chart',time:base-60,fill_epoch:base,side:'sell',price:11,qty:1},
    {id:'no-price',time:base,fill_epoch:base+4,side:'sell',price:null,qty:1}];
  assert.deepEqual(math.normalizeMarkers(executions,trend).map(x=>x.id),['actual']);
  const many=Array.from({length:150},(_,i)=>({id:String(i),time:base,fill_epoch:base+i/10,side:'buy',price:10,qty:1}));
  assert.equal(math.normalizeMarkers(many,trend).length,120);

  const status={symbols:{
    AAPL:{price:100,pos_qty:0,market:'STOCK',debug:{intel_score:70,spread_bps:0},pnl:{}},
    MSFT:{price:100,pos_qty:0,market:'STOCK',debug:{intel_score:20,spread_bps:10},pnl:{}},
    UNKNOWN:{market:'STOCK',debug:{intel_score:null,spread_bps:null},pnl:{}},
    'BTC/USD':{pos_qty:.5,market:'CRYPTO',debug:{intel_score:80,spread_bps:20},pnl:{open_state:'OK',open_asof:new Date().toISOString(),realized_state:'OK',realized_gross_usd:-40,last_exit_at:'2026-12-01T20:00:00Z'}},
    '<script>':{market:'STOCK'},AAPL261204C00100000:{market:'OPTION'}
  }};
  const rows=math.rowValues(status);assert.equal(rows.length,4);
  assert.deepEqual(math.sortRows(rows,'score').map(x=>x.symbol),['BTC/USD','AAPL','MSFT','UNKNOWN']);
  assert.deepEqual(math.sortRows(rows,'spread').map(x=>x.symbol),['AAPL','MSFT','BTC/USD','UNKNOWN']);
  assert.equal(math.sortRows(rows,'results')[0].symbol,'BTC/USD','Loss-making executions also appear first');
  assert.deepEqual(math.filterRows(rows,'positions','').map(x=>x.symbol),['BTC/USD']);
  assert.deepEqual(math.filterRows(rows,'stocks','ms').map(x=>x.symbol),['MSFT']);
  const when=Date.parse('2026-12-02T14:00:00Z');
  const levels={stale:false,position:{state:'OK',qty:2,asof:new Date(when).toISOString()},coverage:{levels_snapshot_verified:true},levels:[
    {kind:'entry',price:10,source:'broker_position'},
    ...['new','accepted','partially_filled','pending_new','held','cancelled',''].map(order_status=>({kind:'stop',price:9,source:'broker_order_snapshot',remaining_qty:2,order_status})),
    {kind:'target',price:11,source:'strategy',remaining_qty:2,order_status:'new'},
    {kind:'stop',price:9,source:'broker_order_snapshot',remaining_qty:0,order_status:'new'}
  ]};
  assert.equal(math.visibleLevels(levels,when+14999).length,4,'Only real, active, unfilled broker levels are shown');
  assert.equal(math.visibleLevels(levels,when+15001).length,0,'Level expiry never extends the 15 second snapshot');
  assert.equal(math.visibleLevels({...levels,stale:true},when).length,0);
  assert.equal(math.visibleLevels({...levels,coverage:{levels_snapshot_verified:false}},when).length,1);
  assert.equal(math.visibleLevels({...levels,position:{state:'FLAT',qty:0,asof:new Date(when).toISOString()}},when).length,0);
  assert.equal(math.visibleLevels(levels,when-1).length,0,'Future snapshots are not fresh');
}

function testUniverse() {
  const when=Date.parse('2026-12-02T20:00:00Z'),at=new Date(when).toISOString();
  const flat={open_state:'FLAT',open_asof:at,realized_state:'NO_CLOSED_TRADES',realized_asof:at,closed_count:0};
  const status={last_update:at,market_chart_universe:{stock_symbols:['AAPL','MSFT',' aapl ','SPY','<script>'],crypto_symbols:['BTC/USD','BTCUSD'],asof:at},
    adaptive_edge:{total_symbols:999,active_symbols:2},entry_diagnostics:{configured_dynamic_top_n:1,universe_state:'SCANNING'},
    symbols:{AAPL:{market:'STOCK',pos_qty:2,pnl:{...flat,open_state:'OK'},debug:{universe_active:true}},
      MSFT:{market:'STOCK',pos_qty:0,pnl:flat,debug:{universe_active:false}},
      OLD:{market:'STOCK',display_only:true,pos_qty:0,pnl:{...flat,realized_state:'OK',closed_count:3}},
      MANUAL:{market:'STOCK',display_only:true,pos_qty:1,pnl:{...flat,open_state:'OK'}}}};
  const rows=math.rowValues(status,when),summary=math.universeSummary(status,rows,when);
  assert.equal(rows.length,6,'Configured symbols absent from the current mode remain chart-selectable');
  assert.deepEqual(summary,{stocks:3,crypto:1,active:2,target:1,positions:2,traded:1,state:'SCANNING',asof:at,current:true});
  assert.equal(rows.find(row=>row.symbol==='SPY').row.price,undefined,'Configured-only row never invents a quote');
  assert.equal(rows.find(row=>row.symbol==='OLD').configured,false,'Historical/manual account rows cannot become bot universe members');
  assert.deepEqual(math.filterRows(rows,'bot','').map(row=>row.symbol),['AAPL','MSFT','SPY','BTC/USD']);
  assert.deepEqual(math.filterRows(rows,'active','').map(row=>row.symbol),['AAPL']);
  const stale=math.universeSummary(status,rows,when+660001);
  assert.equal(stale.positions,null);assert.equal(stale.traded,null,'Unknown or stale results must not become zero trades');
  assert.equal(stale.active,null);assert.equal(stale.current,false);
  assert.deepEqual(math.filterRows(math.rowValues(status,when+120001),'active',''),[],'Old universe cannot claim to be active');
  const incomplete=clone(status);incomplete.symbols.OLD.pnl.realized_state='INCOMPLETE';
  assert.equal(math.universeSummary(incomplete,math.rowValues(incomplete,when),when).traded,null,'Incomplete history cannot produce an exact total');
  assert.equal(math.hasPosition(rows[0].row,when+15001),false);
  assert.equal(math.hasClosedTrades(rows.find(row=>row.symbol==='OLD').row,when),true);
  assert.equal(math.universeSummary({}).stocks,null);assert.equal(math.universeSummary({}).active,null);
  assert.equal(math.universeSummary({market_chart_universe:{stock_symbols:[],crypto_symbols:[]},adaptive_edge:{active_symbols:0}}).stocks,0);
  assert.equal(math.retryDelay(5),5000);assert.equal(math.retryDelay('60'),60000);
  assert.equal(math.retryDelay(0),1000);assert.equal(math.retryDelay(99999),3600000);assert.equal(math.retryDelay(null),15000);
}

function harness(options={}) {
  const elements={},requests=[],timers=new Map(),scripts=[],charts=[],observers=[],mutations=[],store=new Map();
  const listeners={},windowListeners={};let timerId=0,clockOffset=0;
  class ClockDate extends Date {constructor(...args){super(...(args.length?args:[Date.now()+clockOffset]));}static now(){return Date.now()+clockOffset;}}
  let document;
  class Element {
    constructor(tag,id='') { this.tagName=tag.toUpperCase();this.id=id;this.dataset={};this.style={};this.attributes={};this.children=[];this.events={};this.parentNode=null;this.hidden=false;this.disabled=false;this.checked=false;this.value='';this.clientWidth=900;this.clientHeight=120;this._text=''; }
    get textContent(){return this._text+this.children.map(x=>x.textContent).join('');}
    set textContent(value){this._text=String(value);this.replaceChildren();}
    set innerHTML(_value){throw new Error('Unsafe HTML assignment');}
    append(...nodes){for(const node of nodes){this.children.push(node);node.parentNode=this;}}
    appendChild(node){this.append(node);if(this===document.head)scripts.push(node);return node;}
    replaceChildren(...nodes){for(const node of this.children)node.parentNode=null;this.children=[];this.append(...nodes);}
    remove(){if(this.parentNode)this.parentNode.children=this.parentNode.children.filter(x=>x!==this);this.parentNode=null;}
    setAttribute(name,value){this.attributes[name]=String(value);}
    removeAttribute(name){delete this.attributes[name];}
    addEventListener(name,listener){(this.events[name]??=[]).push(listener);}
    focus(){document.activeElement=this;}
    contains(node){if(node===this)return true;return this.children.some(child=>child.contains(node));}
    getClientRects(){let parent=this;while(parent){if(parent.hidden)return [];parent=parent.parentNode;}return [{}];}
    querySelectorAll(){const result=[];for(const node of this.children){if(['BUTTON','INPUT','SELECT','A','SUMMARY'].includes(node.tagName) && !node.disabled)result.push(node);result.push(...node.querySelectorAll());}return result;}
  }
  const ids=['mtOverlay','mtChartWorkspace','mtClose','mtFullscreen','mtRefresh','mtSymbol','mtSymbolOptions','mtInterval',
    'mtSma','mtBands','mtRsi','mtMacd','mtPriceChart','mtRsiChart','mtMacdChart','mtChartEmpty','mtOhlc',
    'mtSingleChart','mtAllResults','mtAllRows','mtAllSummary','mtStatus','mtSource','mtWarnings','mtWatchlist','mtSearch','mtFilter','mtSort','mtPosition','mtFills','mtCount','mtTradingView',
    'mtUniverseCounts','mtUniverseNote','mtListCount','mtAlternative','mtAlternativeNote','mtOneMinute'];
  for(const id of ids){
    const tag=['mtClose','mtFullscreen','mtRefresh','mtOneMinute'].includes(id)?'button':['mtInterval','mtFilter','mtSort'].includes(id)?'select':
      ['mtSymbol','mtSma','mtBands','mtRsi','mtMacd','mtSearch'].includes(id)?'input':id==='mtTradingView'?'a':'div';
    elements[id]=new Element(tag,id);
  }
  document={hidden:false,fullscreenElement:null,activeElement:null,
    body:new Element('body'),head:new Element('head'),
    getElementById:id=>elements[id]||null,createElement:tag=>new Element(tag),
    addEventListener:(name,listener)=>(listeners[name]??=[]).push(listener),
    contains:node=>document.body.contains(node),exitFullscreen:async()=>{document.fullscreenElement=null;}
  };
  const originalFocus=new Element('button','launch');document.body.append(originalFocus,elements.mtOverlay);
  elements.mtOverlay.append(elements.mtChartWorkspace,elements.mtClose,elements.mtFullscreen);
  for(const id of ids)if(!['mtOverlay','mtChartWorkspace','mtClose','mtFullscreen'].includes(id))elements.mtChartWorkspace.append(elements[id]);
  elements.mtOverlay.hidden=true;elements.mtPriceChart.clientHeight=360;
  elements.mtMacdChart.hidden=true;elements.mtSma.checked=true;elements.mtRsi.checked=true;
  elements.mtInterval.value='1m';elements.mtFilter.value='all';elements.mtSort.value='results';originalFocus.focus();
  const library={CandlestickSeries:'candles',HistogramSeries:'histogram',LineSeries:'line',
    createChart:(element,config)=>{
      const item={element,config,series:[],removed:false,rangeListener:null,range:null,fitCount:0};
      const scale={subscribeVisibleLogicalRangeChange:fn=>{item.rangeListener=fn;},
        setVisibleLogicalRange:value=>{item.range=value;if(item.rangeListener)item.rangeListener(value);},
        fitContent:()=>{item.fitCount++;if(item.rangeListener)item.rangeListener({from:0,to:79});}};
      item.addSeries=(type,config)=>{
        const series={type,config,data:[],options:{},lines:[],writes:0,
          setData(data){this.data=clone(data);this.writes++;},
          applyOptions(value){Object.assign(this.options,value);},
          priceScale(){return {applyOptions(){}};},
          createPriceLine(value){const line={...value};this.lines.push(line);return line;},
          removePriceLine(line){this.lines=this.lines.filter(value=>value!==line);}
        };item.series.push(series);return series;
      };
      item.timeScale=()=>scale;item.applyOptions=value=>{Object.assign(item.config,value);};
      item.subscribeCrosshairMove=fn=>{item.crosshair=fn;};item.remove=()=>{item.removed=true;};charts.push(item);return item;
    },
    createSeriesMarkers:(series,initial)=>{
      const plugin={values:initial,detached:false,setMarkers(value){this.values=clone(value);},detach(){this.detached=true;}};
      series.markers=plugin;return plugin;
    }
  };
  const window={
    TradingSymbolPnl:pnl,
    localStorage:{getItem:key=>store.get(key)||null,setItem:(key,value)=>store.set(key,value)},
    setTimeout:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id;},clearTimeout:id=>timers.delete(id),
    addEventListener:(name,fn)=>(windowListeners[name]??=[]).push(fn),
    removeEventListener:(name,fn)=>{windowListeners[name]=(windowListeners[name]||[]).filter(item=>item!==fn);},
    ResizeObserver:class {constructor(fn){this.fn=fn;this.disconnected=false;observers.push(this);}observe(){}disconnect(){this.disconnected=true;}},
    MutationObserver:class {constructor(fn){this.fn=fn;mutations.push(this);}observe(node){this.node=node;}disconnect(){}},
    fetch:(url,init)=>new Promise((resolve,reject)=>{
      const request={url,init,resolve,reject};requests.push(request);
      assert.equal(init.method,'GET');assert.equal(init.credentials,'same-origin');assert.equal(init.cache,'no-store');
      assert.ok(url.startsWith('/api/market-chart?') || url==='/api/status?compact=1');
      if(options.abortReject!==false)init.signal.addEventListener('abort',()=>{const error=new Error('Aborted');error.name='AbortError';reject(error);});
      if(options.autoStatus && url==='/api/status?compact=1')resolve(json(options.autoStatus));
    })
  };
  if(options.library!==false)window.LightweightCharts=library;
  store.set('trading-market-terminal-v1',JSON.stringify(options.prefs||{interval:'1m'}));
  const context={window,document,console,Intl,Date:ClockDate,AbortController};vm.createContext(context);vm.runInContext(source,context,{filename:'market-terminal.js'});
  const api=window.TradingMarketTerminal;
  if(options.status!==false)api.updateStatus(options.status||sampleStatus());
  const fire=async(id,name,extra={})=>{
    const target=elements[id],event={key:'',target,preventDefault(){this.prevented=true;},...extra};
    for(const fn of target.events[name]||[])fn(event);await tick();return event;
  };
  return {api,window,document,elements,requests,timers,scripts,charts,observers,store,originalFocus,fire,
    chartRequests:()=>requests.filter(request=>request.url.startsWith('/api/market-chart?')),
    reply:async(request,data,status=200,headers={})=>{request.resolve(json(data,status,headers));await tick();await tick();},
    replyNonJson:async(request,status)=>{request.resolve({ok:status>=200 && status<300,status,headers:{get:()=>null},json:async()=>{throw new SyntaxError('HTML response');}});await tick();await tick();},
    loadLibrary:async()=>{window.LightweightCharts=library;for(const script of scripts)if(script.onload)script.onload();await tick();},
    visibility:async hidden=>{document.hidden=hidden;for(const fn of listeners.visibilitychange||[])fn();await tick();},
    workspaceHidden:async hidden=>{elements.mtChartWorkspace.hidden=hidden;for(const item of mutations)if(item.node===elements.mtChartWorkspace)item.fn();await tick();},
    key:async(key,shiftKey=false)=>{const event={key,shiftKey,preventDefault(){this.prevented=true;}};for(const fn of listeners.keydown||[])fn(event);await tick();return event;},
    advanceRefresh:async()=>{clockOffset+=60000;const due=Array.from(timers).filter(([,value])=>value.delay===60000);for(const [id,value] of due){timers.delete(id);value.fn();}await tick();},
    advanceTime:async milliseconds=>{clockOffset+=milliseconds;const due=Array.from(timers).filter(([,value])=>value.delay<=milliseconds);for(const [id,value] of due){timers.delete(id);value.fn();}await tick();}
  };
}
function sampleStatus() {
  const now=new Date().toISOString();
  return {last_update:now,market_chart_universe:{stock_symbols:['AAPL','MSFT'],crypto_symbols:[],asof:now},adaptive_edge:{active_symbols:1},
    symbols:{AAPL:{price:100,pos_qty:2,market:'STOCK',debug:{intel_score:80,spread_bps:3,universe_active:true},
    pnl:{realized_state:'OK',realized_gross_usd:-4,realized_asof:now,closed_count:1,
      open_state:'OK',open_asof:now,unrealized_usd:2,unrealized_pct:.01}},
    MSFT:{price:200,pos_qty:0,market:'STOCK',debug:{intel_score:30,spread_bps:6,universe_active:false},
      pnl:{open_state:'FLAT',open_asof:now,realized_state:'NO_CLOSED_TRADES',realized_asof:now,closed_count:0}}}};
}
function payload(symbol='AAPL',extra={}) {
  const data=bars(range(80).map(value=>value+100));
  return {ok:true,paper:true,symbol,market:symbol.includes('/')?'CRYPTO':'STOCK',interval:'1m',
    source:{id:'iex',label:'Alpaca · IEX',fallback:false},asof:new Date().toISOString(),last_bar_at:new Date(data.at(-1).time*1000).toISOString(),
    age_sec:0,stale:false,market_session:'REGULAR',candles:data,
    markers:[{id:'executed-buy',time:data[10].time,fill_epoch:data[10].time+3,side:'buy',qty:2,price:111}],
    position:{qty:2,avg_entry:111,unrealized_usd:2,unrealized_pct:.01,state:'OK',asof:new Date().toISOString()},
    levels:[{kind:'entry',price:111,source:'broker_position'},
      {kind:'stop',price:105,source:'broker_order_snapshot',order_status:'new',remaining_qty:2},
      {kind:'target',price:190,source:'broker_order_snapshot',order_status:'accepted',remaining_qty:2}],
    coverage:{history_complete:false,levels_snapshot_verified:true,bars_returned:80,markers_returned:1,marker_history_available:true,marker_asof:new Date().toISOString()},warnings:[],cached:false,...extra};
}

async function testLifecycle() {
  const h=harness();assert.equal(h.requests.length,0);assert.equal(h.charts.length,0);
  h.api.open('AAPL');await tick();
  assert.equal(h.chartRequests().length,1);assert.equal(h.charts.length,3);assert.equal(h.elements.mtOverlay.hidden,false);
  h.api.open('AAPL');await tick();assert.equal(h.chartRequests().length,1,'Same symbol during a pending fetch is deduplicated');
  assert.equal(h.document.body.style.overflow,'hidden');assert.equal(h.document.activeElement,h.elements.mtSymbol);
  await h.reply(h.chartRequests()[0],payload());
  const candle=h.charts[0].series.find(series=>series.type==='candles');
  assert.equal(candle.data.length,80);assert.equal(candle.markers.values.length,1);assert.equal(candle.lines.length,3);
  assert.match(h.elements.mtSource.textContent,/Europe\/Oslo/);assert.match(h.elements.mtSource.textContent,/IEX/);
  assert.match(h.elements.mtPosition.textContent,/−4,00 USD/);assert.equal(h.elements.mtCount.textContent,'(1 viste · maks 120)');
  assert.match(h.elements.mtUniverseCounts.textContent,/2aksjer \/ ETF i botens univers/);
  assert.match(h.elements.mtUniverseNote.textContent,/TradingView-treff er en separat markedsoversikt/);
  h.elements.mtFilter.value='active';await h.fire('mtFilter','change');assert.equal(h.elements.mtWatchlist.children.length,1);
  assert.equal(h.elements.mtWatchlist.children[0].dataset.symbol,'AAPL');
  h.elements.mtFilter.value='traded';await h.fire('mtFilter','change');assert.equal(h.elements.mtWatchlist.children.length,1);
  h.elements.mtFilter.value='closed';await h.fire('mtFilter','change');assert.equal(h.elements.mtWatchlist.children[0].dataset.symbol,'AAPL');
  h.elements.mtFilter.value='all';await h.fire('mtFilter','change');assert.match(h.elements.mtListCount.textContent,/Viser 2 av 2/);
  assert.equal(h.elements.mtChartEmpty.hidden,true);assert.equal(h.elements.mtMacdChart.hidden,true);
  assert.equal(Array.from(h.timers.values()).filter(value=>value.delay===60000).length,1);
  const before=h.chartRequests().length;h.api.updateStatus(sampleStatus());h.api.updateStatus(sampleStatus());await tick();
  assert.equal(h.chartRequests().length,before,'Dashboard refresh cannot trigger a chart fetch');
  h.elements.mtMacd.checked=true;await h.fire('mtMacd','change');assert.equal(h.elements.mtMacdChart.hidden,false);
  assert.equal(h.chartRequests().length,before,'Indicator toggles use existing bars');
  const stored=JSON.parse(h.store.get('trading-market-terminal-v1'));
  assert.deepEqual(Object.keys(stored).sort(),['bands','interval','macd','rsi','sma','symbol']);
  assert.ok(!JSON.stringify(stored).includes('position'));assert.match(h.elements.mtTradingView.href,/symbol=AAPL$/);
  h.elements.mtWatchlist.children[0].focus();h.api.updateStatus(sampleStatus());
  assert.equal(h.document.activeElement.dataset.symbol,'AAPL','Watchlist polling preserves keyboard focus');
  await h.advanceRefresh();assert.equal(h.chartRequests().length,before+1);
  const pending=h.chartRequests().at(-1);h.api.close();
  assert.equal(pending.init.signal.aborted,true);assert.equal(h.elements.mtOverlay.hidden,true);assert.equal(h.timers.size,0);
  assert.ok(h.charts.every(chart=>chart.removed));assert.ok(h.observers.every(observer=>observer.disconnected));
  assert.equal(candle.markers.detached,true);assert.equal(h.document.activeElement,h.originalFocus);
  await h.advanceRefresh();assert.equal(h.chartRequests().length,before+1,'Closed overlay stays idle');
}

async function testRacesAndVisibility() {
  const h=harness({abortReject:false});h.api.open('AAPL');await tick();const a=h.chartRequests()[0];
  h.api.open('MSFT');await tick();const b=h.chartRequests()[1];assert.equal(a.init.signal.aborted,true);
  await h.reply(b,payload('MSFT'));
  await h.reply(a,payload('AAPL',{candles:bars([9999])}));
  const candle=h.charts[0].series.find(series=>series.type==='candles');
  assert.equal(h.elements.mtSymbol.value,'MSFT');assert.equal(candle.data[0].close,101,'Late symbol response cannot overwrite current chart');
  await h.visibility(true);assert.equal(Array.from(h.timers.values()).filter(value=>value.delay===60000).length,0);await h.advanceRefresh();assert.equal(h.chartRequests().length,2);
  await h.visibility(false);assert.equal(h.chartRequests().length,3);
  const visibleRequest=h.chartRequests()[2];await h.workspaceHidden(true);
  assert.equal(visibleRequest.init.signal.aborted,true,'External screener pauses chart request');
  await h.reply(visibleRequest,payload('MSFT',{candles:bars([777])}));assert.equal(candle.data[0].close,101);
  await h.workspaceHidden(false);assert.equal(h.chartRequests().length,4);
  const final=h.chartRequests()[3];h.api.close();await h.reply(final,payload('MSFT'));
  assert.ok(h.charts.every(chart=>chart.removed));assert.equal(h.elements.mtOverlay.hidden,true);assert.equal(h.timers.size,0);

  const lazy=harness({library:false});lazy.api.open('AAPL');await tick();assert.equal(lazy.scripts.length,1);assert.equal(lazy.chartRequests().length,0);
  lazy.api.close();await lazy.loadLibrary();assert.equal(lazy.charts.length,0);assert.equal(lazy.chartRequests().length,0);
  lazy.api.open('AAPL');await tick();assert.equal(lazy.scripts.length,1);assert.equal(lazy.charts.length,3);assert.equal(lazy.chartRequests().length,1);
  lazy.api.close();

  const fallback=harness({status:false,autoStatus:sampleStatus()});fallback.api.open('AAPL');await tick();await tick();
  assert.equal(fallback.requests.filter(request=>request.url==='/api/status?compact=1').length,1);
  fallback.api.close();fallback.api.open('MSFT');await tick();
  assert.equal(fallback.requests.filter(request=>request.url==='/api/status?compact=1').length,1,'Cached status avoids repeat fallback requests');fallback.api.close();

  const navigation=harness();navigation.api.open('AAPL');await tick();await navigation.reply(navigation.chartRequests()[0],payload());
  await navigation.workspaceHidden(true);navigation.elements.mtChartWorkspace.hidden=false;
  navigation.api.open('MSFT');await tick();assert.equal(navigation.chartRequests().length,2);
  await navigation.workspaceHidden(false);
  assert.equal(navigation.chartRequests().length,2,'Opening a screener symbol and its queued visibility observer share one chart request');navigation.api.close();
}

async function testHonestFailuresAndKeyboard() {
  const h=harness();h.api.open('AAPL');await tick();await h.reply(h.chartRequests()[0],payload());
  h.elements.mtSymbol.value='<img src=x onerror=alert(1)>';await h.fire('mtSymbol','change');
  assert.equal(h.chartRequests().length,1);assert.equal(h.elements.mtSymbol.attributes['aria-invalid'],'true');
  h.elements.mtSymbol.value='MSFT';await h.fire('mtSymbol','change');
  const candle=h.charts[0].series.find(series=>series.type==='candles');assert.equal(candle.data.length,0,'Selection clears prices from previous symbol');
  await h.reply(h.chartRequests()[1],payload('MSFT',{source:{label:'<img src=x onerror=alert(1)>'},stale:true}));
  assert.match(h.elements.mtSource.textContent,/<img/,'Untrusted strings remain inert text');assert.equal(candle.lines.length,0,'Stale prices hide current position/stop lines');
  await h.fire('mtRefresh','click');await h.reply(h.chartRequests()[2],{ok:false,error:'chart_memory_pressure'},503);
  assert.equal(candle.data.length,80);assert.equal(h.elements.mtChartEmpty.hidden,true);assert.match(h.elements.mtStatus.textContent,/serverminnet/);
  assert.equal(candle.lines.length,0);assert.match(h.elements.mtWarnings.textContent,/posisjonslinjene er skjult/);
  await h.fire('mtRefresh','click');assert.equal(h.chartRequests().length,3,'Manual click respects retry cooldown');
  await h.advanceTime(15001);await h.reply(h.chartRequests()[3],payload('AAPL'));
  assert.equal(candle.data.length,0,'Wrong-symbol server response is rejected');
  await h.fire('mtRefresh','click');await h.reply(h.chartRequests()[4],payload('MSFT',{paper:false}));
  assert.match(h.elements.mtStatus.textContent,/PAPER/);assert.equal(candle.data.length,0);
  h.originalFocus.focus();const tab=await h.key('Tab');assert.equal(tab.prevented,true);assert.ok(h.elements.mtOverlay.contains(h.document.activeElement));
  const esc=await h.key('Escape');assert.equal(esc.prevented,true);assert.equal(h.elements.mtOverlay.hidden,true);assert.equal(h.document.activeElement,h.originalFocus);

  const stale=harness({status:{symbols:{AAPL:{market:'STOCK',pos_qty:2,price:100,pnl:{realized_state:'OK',realized_gross_usd:123,
    realized_asof:'2020-01-01T00:00:00Z',open_state:'OK',unrealized_usd:987,open_asof:'2020-01-01T00:00:00Z'}}}}});
  stale.api.open('AAPL');await tick();
  assert.match(stale.elements.mtWatchlist.textContent,/Utdatert/);assert.ok(!stale.elements.mtWatchlist.textContent.includes('123,00'));
  assert.ok(!stale.elements.mtPosition.textContent.includes('987,00'));stale.api.close();
}

async function testClosedMarketAndFreshPosition() {
  const h=harness();h.api.open('AAPL');await tick();
  const old=new Date(Date.now()-60000).toISOString();
  const s=sampleStatus();s.symbols.AAPL.pos_qty=0;
  s.symbols.AAPL.pnl={...s.symbols.AAPL.pnl,open_state:'FLAT',open_asof:new Date().toISOString()};
  h.api.updateStatus(s);
  const data=payload('AAPL',{stale:true,market_session:'CLOSED',position:{state:'STALE',qty:null,asof:old},levels:[]});
  data.markers[0]={...data.markers[0],side:'sell',pnl_basis:'FIFO_GROSS_USD',pnl_asof:s.last_update,realized_gross_usd:-.23};
  await h.reply(h.chartRequests()[0],data);
  assert.match(h.elements.mtWarnings.textContent,/Aksjemarkedet er stengt/);
  assert.match(h.elements.mtPosition.textContent,/Ingen posisjon/);
  assert.ok(!h.elements.mtPosition.textContent.includes('Posisjonssnapshot er utdatert'));
  assert.ok(h.elements.mtPosition.textContent.includes('Ingen åpen beholdning'));
  assert.match(h.elements.mtFills.textContent,/−0,23 USD/);
  h.api.updateStatus({...s,symbol_pnl:{status:'PENDING',asof:s.last_update}});
  assert.match(h.elements.mtFills.textContent,/Ikke avstemt/);
  h.api.close();
}

async function testBoundedRetry() {
  const h=harness();h.api.open('AAPL');await tick();
  await h.reply(h.chartRequests()[0],{ok:false,error:'chart_api_budget',retry_after_sec:5},503);
  assert.match(h.elements.mtStatus.textContent,/prioritet/);
  assert.equal(h.charts[0].series.find(series=>series.type==='candles').data.length,0,'Busy first load never invents bars');
  await h.fire('mtRefresh','click');await h.fire('mtRefresh','click');assert.equal(h.chartRequests().length,1);
  await h.advanceTime(5001);assert.equal(h.chartRequests().length,2,'A short bounded retry resolves temporary busy first loads');
  await h.reply(h.chartRequests()[1],payload());
  const candle=h.charts[0].series.find(series=>series.type==='candles');assert.equal(candle.data.length,80);
  await h.fire('mtRefresh','click');await h.reply(h.chartRequests()[2],{ok:false,error:'chart_provider_rate_limited'},429,{'Retry-After':'60'});
  assert.equal(candle.data.length,80);assert.equal(candle.markers.values.length,1);assert.equal(candle.lines.length,0);
  assert.match(h.elements.mtStatus.textContent,/forrige verifiserte kursutsnitt/);
  await h.visibility(true);assert.equal(h.timers.size,0,'A hidden page stops the pending retry');
  await h.advanceTime(60001);assert.equal(h.chartRequests().length,3);
  await h.visibility(false);assert.equal(h.chartRequests().length,4);
  await h.reply(h.chartRequests()[3],{ok:false,error:'unauthorized'},401);
  assert.equal(candle.data.length,0,'Authentication failure clears account chart data');
  const unauthorizedCount=h.chartRequests().length;await h.advanceTime(60001);assert.equal(h.chartRequests().length,unauthorizedCount,'Expired session does not poll repeatedly');h.api.close();

  const switched=harness();switched.api.open('AAPL');await tick();await switched.reply(switched.chartRequests()[0],payload());
  switched.api.open('MSFT');await tick();await switched.reply(switched.chartRequests()[1],{ok:false,error:'chart_busy',retry_after_sec:5},503);
  assert.equal(switched.charts[0].series.find(series=>series.type==='candles').data.length,0,'Busy new symbol never displays previous symbol candles');
  switched.api.close();await switched.advanceTime(5001);assert.equal(switched.chartRequests().length,2,'Closed overlay cancels retry');

  const selective=harness();selective.api.open('AAPL');await tick();
  await selective.reply(selective.chartRequests()[0],{ok:false,error:'chart_provider_rate_limited',retry_after_sec:3600},429);
  assert.ok(Array.from(selective.timers.values()).some(timer=>timer.delay===3600000),'Provider pause is honored in full');
  selective.api.open('MSFT');await tick();assert.equal(selective.chartRequests().length,2,'Another symbol can still use the bot’s free cached data');
  await selective.reply(selective.chartRequests()[1],payload('MSFT'));
  selective.api.open('AAPL');await tick();assert.equal(selective.chartRequests().length,2,'Returning to the throttled symbol respects its original deadline');
  assert.match(selective.elements.mtStatus.textContent,/60 minutter/);selective.api.close();

  const sparse=harness({prefs:{interval:'5m'}});sparse.api.open('AAPL');await tick();
  await sparse.reply(sparse.chartRequests()[0],{ok:false,error:'chart_api_budget',retry_after_sec:15,available_intervals:['1m'],available_bars:27},503);
  assert.equal(sparse.elements.mtInterval.value,'5m','Sparse data cannot silently change or mislabel the requested interval');
  assert.equal(sparse.elements.mtAlternative.hidden,false);assert.match(sparse.elements.mtAlternativeNote.textContent,/27 verifiserte minuttbarer/);
  await sparse.fire('mtOneMinute','click');assert.equal(sparse.elements.mtInterval.value,'1m');assert.equal(sparse.chartRequests().length,2);
  assert.match(sparse.chartRequests()[1].url,/interval=1m/);
  await sparse.reply(sparse.chartRequests()[1],payload('AAPL',{candles:bars(range(27))}));
  assert.equal(sparse.charts[0].series.find(series=>series.type==='candles').data.length,27);
  assert.equal(sparse.elements.mtAlternative.hidden,true);sparse.api.close();

  const html=harness();html.api.open('AAPL');await tick();await html.reply(html.chartRequests()[0],payload());
  const htmlCandle=html.charts[0].series.find(series=>series.type==='candles');
  await html.fire('mtRefresh','click');await html.replyNonJson(html.chartRequests()[1],503);
  assert.equal(htmlCandle.data.length,80,'Temporary Render/proxy HTML errors preserve the verified previous chart');
  assert.equal(htmlCandle.lines.length,0);assert.match(html.elements.mtStatus.textContent,/Grafserveren/);
  html.api.open('MSFT');await tick();await html.replyNonJson(html.chartRequests()[2],503);
  assert.equal(htmlCandle.data.length,0,'HTML error for another symbol cannot reuse the previous symbol');
  html.api.close();

  const expiring=harness();expiring.api.open('AAPL');await tick();await expiring.reply(expiring.chartRequests()[0],payload());
  await expiring.advanceTime(15001);assert.equal(expiring.chartRequests().length,1,'Position counters expire locally without extra API calls');
  assert.match(expiring.elements.mtUniverseCounts.textContent,/Ukjentåpne posisjonssymboler/);
  await expiring.workspaceHidden(true);await expiring.advanceTime(120001);
  assert.equal(expiring.chartRequests().length,1,'Screener counters expire without fetching chart data');
  assert.match(expiring.elements.mtUniverseCounts.textContent,/Ukjenti aktivt aksjeutvalg/);
  assert.ok(!expiring.elements.mtWatchlist.textContent.includes('Aktivt aksjeutvalg'));
  assert.match(expiring.elements.mtUniverseNote.textContent,/fersk motorstatus/);expiring.api.close();
}

function testOfficialVendorApi() {
  // Execute the actual offline distribution, without a browser, canvas, or network.
  // This verifies the names/types we use and the real marker plugin lifecycle.
  const navigator={language:'nb-NO',userAgent:'Node.js API smoke test',platform:'Linux'};
  const context={window:{navigator},navigator};
  vm.runInNewContext(fs.readFileSync('./static/vendor/lightweight-charts.standalone.production.js','utf8'),context,{filename:'lightweight-charts.vendor.js'});
  const L=context.window.LightweightCharts;
  assert.equal(L.version(),'5.3.0');
  assert.equal(typeof L.createChart,'function');assert.equal(typeof L.createSeriesMarkers,'function');
  assert.equal(L.CandlestickSeries.type,'Candlestick');assert.equal(L.LineSeries.type,'Line');assert.equal(L.HistogramSeries.type,'Histogram');
  assert.equal(L.ColorType.Solid,'solid');assert.equal(L.CrosshairMode.Normal,0);assert.equal(L.TickMarkType.DayOfMonth,2);
  let attached=null,detached=null;
  const series={attachPrimitive:primitive=>{attached=primitive;},detachPrimitive:primitive=>{detached=primitive;}};
  const marker={time:base,position:'belowBar',shape:'arrowUp',color:'#24deb7',text:'Kjøp 2 @ 111'};
  const plugin=L.createSeriesMarkers(series,[marker]);
  assert.ok(attached);assert.equal(typeof plugin.setMarkers,'function');assert.equal(typeof plugin.detach,'function');
  assert.deepEqual(clone(plugin.markers()),[marker]);plugin.setMarkers([]);assert.deepEqual(clone(plugin.markers()),[]);
  plugin.detach();assert.equal(detached,attached);
}


async function testExplicitSymbolChoice() {
  const h=harness({prefs:{symbol:'MSFT',interval:'1m'}});
  h.api.open();await tick();
  assert.equal(h.chartRequests().length,0,'Opening the generic chart must wait for an explicit symbol choice');
  assert.equal(h.elements.mtSymbol.value,'');
  assert.equal(h.elements.mtRefresh.disabled,true);
  h.api.open('ETH/USD');await tick();
  assert.equal(h.chartRequests().length,1);
  assert.equal(h.elements.mtSymbol.value,'ETH/USD');
  h.api.updateStatus(sampleStatus());
  assert.equal(h.elements.mtSymbol.value,'ETH/USD','A status poll cannot erase a chart selected outside the watchlist');
  await h.reply(h.chartRequests()[0],payload('ETH/USD'));
  h.api.close();
  h.api.open();await tick();
  assert.equal(h.chartRequests().length,1,'Reopening the generic chart does not start another chart fetch');
  assert.equal(h.elements.mtSymbol.value,'');
  h.api.close();
}


async function testAllResultsChoice() {
  const status=sampleStatus(),now=new Date().toISOString();
  status.symbols['ETH/USD']={market:'CRYPTO',pnl:{realized_state:'INCOMPLETE',
    realized_asof:now,open_state:'FLAT',open_asof:now}};
  const h=harness({status,abortReject:false});
  h.api.open();await tick();
  assert.equal(h.elements.mtSymbol.value,'','Keep the existing empty default');
  assert.ok(h.elements.mtSymbol.children.some(node=>node.tagName==='OPTION' && node.value==='__all__' && node.textContent==='Alle'),'All must be an explicit dropdown option');
  h.elements.mtFilter.value='stocks';await h.fire('mtFilter','change');
  h.elements.mtSymbol.value='__all__';await h.fire('mtSymbol','change');
  assert.equal(h.elements.mtAllResults.hidden,false);
  assert.equal(h.elements.mtSingleChart.hidden,true);
  assert.equal(h.chartRequests().length,0,'All is a local result view, not a market symbol');
  assert.equal(h.elements.mtRefresh.disabled,true);
  assert.equal(h.elements.mtInterval.disabled,true);
  const rows=h.elements.mtAllRows.children;
  assert.equal(rows.length,3,'All includes crypto even when the side list is filtered');
  const row=name=>rows.find(r=>r.children[0].textContent===name);
  assert.match(row('AAPL').textContent,/−4,00 USD/);
  assert.match(row('AAPL').textContent,/\+2,00 USD/);
  assert.match(row('ETH/USD').textContent,/Ufullstendig/);
  assert.match(row('MSFT').textContent,/Ingen avsluttede/);
  h.api.updateStatus({...status,symbols:{...status.symbols,ZZZ:{market:'STOCK',pnl:{}}}});
  assert.equal(h.elements.mtSymbol.value,'__all__');
  assert.equal(h.elements.mtAllRows.children.length,4);
  await h.advanceTime(661000);
  assert.match(h.elements.mtAllRows.textContent,/Utdatert/);
  h.api.open('AAPL');await tick();
  assert.equal(h.elements.mtAllResults.hidden,true);
  assert.equal(h.elements.mtSingleChart.hidden,false);
  assert.equal(h.elements.mtInterval.disabled,false);
  assert.equal(h.chartRequests().length,1);
  const pending=h.chartRequests()[0];
  h.elements.mtSymbol.value='__all__';await h.fire('mtSymbol','change');
  assert.equal(pending.init.signal.aborted,true);
  await h.reply(pending,payload('AAPL'));
  assert.equal(h.elements.mtAllResults.hidden,false);
  assert.equal(h.elements.mtSymbol.value,'__all__');
  await h.advanceRefresh();
  assert.equal(h.chartRequests().length,1,'No chart polling in All mode');
  h.api.close();h.api.open();await tick();
  assert.equal(h.elements.mtSymbol.value,'');
  assert.equal(h.elements.mtAllResults.hidden,true);
  assert.equal(h.elements.mtSingleChart.hidden,false);
  h.api.close();
}

const watchdog=setTimeout(()=>{console.error('market_terminal_test: asynchronous test did not finish');process.exitCode=1;},5000);
(async()=>{
  testMath();testUniverse();testOfficialVendorApi();await testExplicitSymbolChoice();await testAllResultsChoice();await testLifecycle();await testRacesAndVisibility();await testHonestFailuresAndKeyboard();await testClosedMarketAndFreshPosition();await testBoundedRetry();
  console.log('market_terminal_test: passed (official LWC API, bounded data, indicators, freshness, safe rendering, visibility, cancellation, focus)');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(()=>clearTimeout(watchdog));
