/* Read-only PAPER terminal. Prices and executions come from our bounded endpoint;
 * the browser renders charts only while this dialog is open. No order controls. */
(function () {
  'use strict';
  const MAX_BARS = 600, MAX_MARKERS = 120, REFRESH_MS = 60000, MAX_RETRY_MS = 3600000, STATUS_MAX_AGE_MS = 120000;
  const INTERVALS = Object.freeze(Object.assign(Object.create(null),{'1m':60, '5m':300, '15m':900, '1h':3600, '1d':86400}));
  const STORAGE_KEY = 'trading-market-terminal-v1';
  const LIBRARY_URL = '/static/vendor/lightweight-charts.standalone.production.js';
  const number = value => {
    if ((typeof value !== 'number' && typeof value !== 'string') || String(value).trim() === '') return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  };
  function symbolName(value, market) {
    if (typeof value !== 'string') return '';
    let name = value.trim().toUpperCase();
    if (!name || name.length > 25) return '';
    if (String(market).toUpperCase() === 'CRYPTO' || name.includes('/') || ['BTCUSD','ETHUSD','SOLUSD'].includes(name)) {
      if (!/^[A-Z0-9]{2,12}(?:\/|\-)?USD$/.test(name)) return '';
      name = name.replace(/[/-]/g, '');
      return name.slice(0, -3) + '/USD';
    }
    return /^[A-Z][A-Z0-9.\-]{0,14}$/.test(name) ? name : '';
  }
  function normalizeCandles(raw) {
    const byTime = new Map();
    if (!Array.isArray(raw)) return [];
    for (const row of raw.slice(-MAX_BARS * 2)) {
      if (!row || typeof row !== 'object') continue;
      const time = number(row.time), open = number(row.open), high = number(row.high);
      const low = number(row.low), close = number(row.close), volume = number(row.volume);
      if (!Number.isInteger(time) || time <= 0 || time > 4102444800 ||
          [open,high,low,close].some(v => v === null || v <= 0) ||
          high < Math.max(open,close,low) || low > Math.min(open,close,high)) continue;
      byTime.set(time, {time,open,high,low,close,volume:volume !== null && volume >= 0 ? volume : null});
    }
    return Array.from(byTime.values()).sort((a,b) => a.time-b.time).slice(-MAX_BARS);
  }
  const nyFormatter = new Intl.DateTimeFormat('en-CA', {timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'});
  function exchangeDay(time) {
    const parts = {};
    for (const part of nyFormatter.formatToParts(new Date(time * 1000))) parts[part.type] = part.value;
    return Date.UTC(Number(parts.year), Number(parts.month)-1, Number(parts.day));
  }
  function unexpectedGap(previous, current, interval, market) {
    if (previous === null || previous === undefined) return false;
    const step = INTERVALS[interval] || 60, delta = current-previous;
    if (delta > 0 && delta <= step*1.5) return false;
    if (delta <= 0 || String(market).toUpperCase() === 'CRYPTO') return true;
    const before = exchangeDay(previous), after = exchangeDay(current), days = (after-before)/86400000;
    // Daily observations and intraday studies keep normal overnight/weekend
    // continuity, but never fill a missing bar or bridge an unexplained session.
    const ordinaryBreak = days === 1 || (days === 3 && new Date(before).getUTCDay() === 5);
    return !ordinaryBreak;
  }
  function movingAverage(period, exponential) {
    let queue = [], sum = 0, last = null;
    return {
      reset() { queue=[]; sum=0; last=null; },
      add(value) {
        if (value === null) { this.reset(); return null; }
        if (exponential && last !== null) { last += (2/(period+1))*(value-last); return last; }
        queue.push(value); sum += value;
        if (queue.length > period) sum -= queue.shift();
        if (queue.length < period) return null;
        last = sum/period;
        return last;
      }
    };
  }
  function indicators(bars, interval, market) {
    const output = {sma20:[],sma50:[],bandUpper:[],bandLower:[],rsi:[],macd:[],signal:[],histogram:[]};
    const sma20=movingAverage(20,false), sma50=movingAverage(50,false);
    const fast=movingAverage(12,true), slow=movingAverage(26,true), signal=movingAverage(9,true);
    let bandWindow=[], previousTime=null, previousClose=null, gain=0, loss=0, changes=0;
    const point=(time,value) => value === null || !Number.isFinite(value) ? {time} : {time,value};
    for (const bar of bars.slice(-MAX_BARS)) {
      if (unexpectedGap(previousTime,bar.time,interval,market)) {
        [sma20,sma50,fast,slow,signal].forEach(state => state.reset());
        bandWindow=[]; previousClose=null; gain=0; loss=0; changes=0;
      }
      const mean=sma20.add(bar.close), longMean=sma50.add(bar.close);
      output.sma20.push(point(bar.time,mean)); output.sma50.push(point(bar.time,longMean));
      bandWindow.push(bar.close); if (bandWindow.length > 20) bandWindow.shift();
      let upper=null, lower=null;
      if (bandWindow.length === 20 && mean !== null) {
        const variance=bandWindow.reduce((sum,v) => sum+(v-mean)*(v-mean),0)/20;
        const width=2*Math.sqrt(Math.max(0,variance)); upper=mean+width; lower=mean-width;
      }
      output.bandUpper.push(point(bar.time,upper)); output.bandLower.push(point(bar.time,lower));
      let rsi=null;
      if (previousClose !== null) {
        const change=bar.close-previousClose, up=Math.max(0,change), down=Math.max(0,-change);
        changes++;
        if (changes <= 14) { gain+=up; loss+=down; if (changes === 14) { gain/=14; loss/=14; } }
        else { gain=(gain*13+up)/14; loss=(loss*13+down)/14; }
        if (changes >= 14) rsi=loss === 0 ? (gain === 0 ? 50 : 100) : 100-100/(1+gain/loss);
      }
      output.rsi.push(point(bar.time,rsi));
      const fastValue=fast.add(bar.close), slowValue=slow.add(bar.close);
      const macd=fastValue !== null && slowValue !== null ? fastValue-slowValue : null;
      const signalValue=signal.add(macd);
      output.macd.push(point(bar.time,macd)); output.signal.push(point(bar.time,signalValue));
      const histogram=macd !== null && signalValue !== null ? macd-signalValue : null;
      output.histogram.push(histogram === null ? {time:bar.time} : {
        time:bar.time,value:histogram,color:histogram >= 0 ? '#16b69d' : '#eb6477'
      });
      previousTime=bar.time; previousClose=bar.close;
    }
    return output;
  }
  function normalizeMarkers(raw, bars) {
    const times=new Set(bars.map(bar=>bar.time)), seen=new Set(), result=[];
    if (!Array.isArray(raw)) return result;
    for (const item of raw.slice(-MAX_MARKERS*2)) {
      if (!item || !['buy','sell'].includes(item.side)) continue;
      const time=number(item.time), price=number(item.price), qty=number(item.qty), epoch=number(item.fill_epoch);
      const at=epoch === null ? Date.parse(item.fill_time || '')/1000 : epoch;
      if (!times.has(time) || price === null || price <= 0 || qty === null || qty <= 0 || !Number.isFinite(at)) continue;
      const id=String(item.id || '').slice(0,160);
      const identity=id || [time,at,item.side,price,qty].join(':');
      if (seen.has(identity)) continue;
      const gross=item.side==='sell' && item.pnl_basis==='FIFO_GROSS_USD'?number(item.realized_gross_usd):null;
      seen.add(identity); result.push({id,time,fill_epoch:at,side:item.side,price,qty,
        ...(gross!==null && typeof item.pnl_asof==='string'?{realized_gross_usd:gross,pnl_asof:item.pnl_asof}:{})});
    }
    return result.sort((a,b)=>a.time-b.time || a.fill_epoch-b.fill_epoch).slice(-MAX_MARKERS);
  }
  function configuredUniverse(status) {
    const info=status?.market_chart_universe;
    const names=(values,market)=>Array.isArray(values)?new Set(values.slice(0,500).map(value=>symbolName(value,market)).filter(Boolean)):null;
    return {stocks:names(info?.stock_symbols,'STOCK'),crypto:names(info?.crypto_symbols,'CRYPTO')};
  }
  function rowValues(status,now=Date.now()) {
    const symbols=status && typeof status.symbols === 'object' && status.symbols ? status.symbols : {};
    const result=[], seen=new Set(), universe=configuredUniverse(status);
    const current=freshAt(status?.last_update||status?.market_chart_universe?.asof,STATUS_MAX_AGE_MS,now);
    for (const [key,value] of Object.entries(symbols).slice(0,500)) {
      if (!value || typeof value !== 'object') continue;
      const symbol=symbolName(key,value.market);
      if (!symbol || seen.has(symbol) || String(value.market).toUpperCase() === 'OPTION') continue;
      seen.add(symbol);
      const market=String(value.market).toUpperCase() === 'CRYPTO' || symbol.includes('/') ? 'CRYPTO' : 'STOCK';
      const configured=market==='CRYPTO'?universe.crypto:universe.stocks;
      result.push({symbol,row:value,market,configured:configured?configured.has(symbol):value.display_only!==true,
        active:current && market==='STOCK'?value.debug?.universe_active===true:null});
    }
    for(const [names,market] of [[universe.stocks,'STOCK'],[universe.crypto,'CRYPTO']])for(const symbol of names||[]){
      if(seen.has(symbol) || result.length>=500)continue;
      seen.add(symbol);result.push({symbol,market,configured:true,active:null,row:{market,configured_only:true,pnl:{}}});
    }
    return result;
  }
  function freshAt(value,maxAge,now=Date.now()) {
    const at=Date.parse(value||''),age=now-at;
    return Number.isFinite(at) && age>=0 && age<=maxAge;
  }
  function hasPosition(row,now=Date.now()) {
    return row?.pnl?.open_state==='OK' && freshAt(row.pnl.open_asof,15000,now) && number(row.pos_qty)!==null && number(row.pos_qty)!==0;
  }
  function hasClosedTrades(row,now=Date.now()) {
    return ['OK','INCOMPLETE'].includes(row?.pnl?.realized_state) && number(row.pnl.closed_count)>0 && freshAt(row.pnl.realized_asof,660000,now);
  }
  function universeSummary(status,rows=rowValues(status),now=Date.now()) {
    const universe=configuredUniverse(status),diagnostics=status?.entry_diagnostics||{},adaptive=status?.adaptive_edge||{};
    const count=value=>{const n=number(value);return Number.isInteger(n) && n>=0?n:null;};
    const observed=rows.filter(item=>item.row.configured_only!==true);
    const positionsKnown=observed.length>0 && observed.every(item=>(item.row.pnl?.open_state==='FLAT' ||
      (item.row.pnl?.open_state==='OK' && number(item.row.pos_qty)!==null)) && freshAt(item.row.pnl.open_asof,15000,now));
    const tradesKnown=observed.length>0 && observed.every(item=>['OK','NO_CLOSED_TRADES'].includes(item.row.pnl?.realized_state) &&
      count(item.row.pnl.closed_count)!==null && freshAt(item.row.pnl.realized_asof,660000,now));
    const asof=status?.last_update||status?.market_chart_universe?.asof||null,current=freshAt(asof,STATUS_MAX_AGE_MS,now);
    return {stocks:universe.stocks?universe.stocks.size:count(adaptive.total_symbols),
      crypto:universe.crypto?universe.crypto.size:null,
      active:current?(count(diagnostics.active_universe_size)??count(adaptive.active_symbols)):null,
      target:count(diagnostics.configured_dynamic_top_n),
      positions:positionsKnown?observed.filter(item=>hasPosition(item.row,now)).length:null,
      traded:tradesKnown?observed.filter(item=>hasClosedTrades(item.row,now)).length:null,
      state:current?String(diagnostics.universe_state||''):'UNKNOWN',asof,current};
  }
  function sortRows(rows, sort) {
    const known=(a,b,desc) => a === null ? (b === null ? 0 : 1) : b === null ? -1 : desc ? b-a : a-b;
    const resultRow=row => {
      const qty=number(row.pos_qty), count=number(row.pnl?.closed_count);
      return (qty !== null && qty !== 0) || (count !== null && count > 0) || ['OK','INCOMPLETE'].includes(row.pnl?.realized_state);
    };
    const exit=row => { const at=Date.parse(row.pnl?.last_exit_at || ''); return Number.isFinite(at) ? at : null; };
    return rows.slice().sort((a,b) => {
      let order=0;
      if (sort === 'score') order=known(number(a.row.debug?.intel_score),number(b.row.debug?.intel_score),true);
      else if (sort === 'spread') order=known(number(a.row.debug?.spread_bps),number(b.row.debug?.spread_bps),false);
      else if (sort !== 'symbol') {
        order=Number(resultRow(b.row))-Number(resultRow(a.row)) || known(exit(a.row),exit(b.row),true) ||
          Number(number(b.row.pos_qty) !== null && number(b.row.pos_qty) !== 0)-Number(number(a.row.pos_qty) !== null && number(a.row.pos_qty) !== 0);
      }
      return order || a.symbol.localeCompare(b.symbol,'en');
    });
  }
  function filterRows(rows, filter, query) {
    const search=String(query || '').trim().toUpperCase().slice(0,40);
    return rows.filter(item => (!search || item.symbol.includes(search)) &&
      (filter !== 'stocks' || item.market === 'STOCK') && (filter !== 'crypto' || item.market === 'CRYPTO') &&
      (filter !== 'bot' || item.configured===true) &&
      (filter !== 'active' || (item.market==='STOCK' && item.configured===true && item.active===true)) &&
      (filter !== 'positions' || hasPosition(item.row)) &&
      (filter !== 'closed' || hasClosedTrades(item.row)) &&
      (filter !== 'traded' || hasPosition(item.row) || hasClosedTrades(item.row)));
  }
  function visibleLevels(data,now=Date.now()) {
    const position=data?.position,at=Date.parse(position?.asof||''),age=now-at;
    const qty=number(position?.qty);
    if(!data || data.stale || position?.state!=='OK' || qty===null || qty===0 || !Number.isFinite(at) || age<0 || age>15000)return [];
    return (Array.isArray(data.levels)?data.levels:[]).slice(0,32).filter(level=>{
      const value=number(level?.price);
      if(!['entry','stop','target'].includes(level?.kind) || value===null || value<=0)return false;
      if(level.kind==='entry')return level.source==='broker_position';
      return data.coverage?.levels_snapshot_verified===true && level.source==='broker_order_snapshot' &&
        ['new','accepted','partially_filled'].includes(level.order_status) && number(level.remaining_qty)>0;
    });
  }
  function retryDelay(value,fallback=15000) {
    const seconds=number(value);
    return seconds!==null && seconds>=0?Math.min(MAX_RETRY_MS,Math.max(1000,Math.ceil(seconds*1000))):fallback;
  }
  const pure = {number,symbolName,normalizeCandles,normalizeMarkers,indicators,unexpectedGap,configuredUniverse,rowValues,universeSummary,hasPosition,hasClosedTrades,sortRows,filterRows,visibleLevels,retryDelay,MAX_BARS,MAX_MARKERS};
  if (typeof module !== 'undefined' && module.exports) module.exports=pure;
  if (typeof window === 'undefined' || typeof document === 'undefined') return;

  const state = {
    opened:false,bound:false,status:null,symbol:'',allSelected:false,interval:'5m',data:null,bars:[],markers:[],
    selection:0,request:0,chartAbort:null,statusAbort:null,timer:null,libraryPromise:null,symbolOptionsKey:null,
    charts:[],series:null,markerPlugin:null,priceLines:[],observer:null,previousFocus:null,
    previousOverflow:'',fit:true,rangeBusy:false,prefs:null,paneObserver:null,levelTimer:null,levelKey:'',cooldowns:new Map(),statusTimer:null
  };
  const $=id=>document.getElementById(id);
  const text=(id,value)=>{const element=$(id); if(element)element.textContent=String(value ?? '');};
  const osloDate=new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',year:'numeric',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
  const osloDay=new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',day:'2-digit',month:'short'});
  const osloYear=new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',year:'numeric'});
  const osloClock=new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',hour:'2-digit',minute:'2-digit',hour12:false});
  const pretty=(value,maximum=4)=>{const n=number(value);return n === null ? 'Ukjent' : n.toLocaleString('nb-NO',{maximumFractionDigits:maximum});};
  const price=value=>{const n=number(value);return n === null ? 'Ukjent' : n.toLocaleString('nb-NO',{minimumFractionDigits:2,maximumFractionDigits: n < 1 ? 6 : 4});};
  function timeText(value) {
    const at=typeof value === 'number' ? value*1000 : Date.parse(value || '');
    return Number.isFinite(at) ? osloDate.format(new Date(at)) : 'Ukjent tidspunkt';
  }
  function publicLink(symbol) {
    return 'https://www.tradingview.com/chart/?symbol='+encodeURIComponent(symbol.replace('/',''));
  }
  function make(tag,className,value) {
    const node=document.createElement(tag); if(className)node.className=className;
    if(value !== undefined)node.textContent=String(value); return node;
  }
  function replace(element,children) {
    if(element)element.replaceChildren(...children);
  }
  function prefs() {
    if(state.prefs)return state.prefs;
    let value={};
    try { const stored=JSON.parse(window.localStorage.getItem(STORAGE_KEY)||'{}'); if(stored && typeof stored==='object')value=stored; } catch (_) {}
    state.prefs={symbol:symbolName(value.symbol),interval:INTERVALS[value.interval]?value.interval:'5m',
      sma:typeof value.sma==='boolean'?value.sma:true,bands:value.bands===true,
      rsi:typeof value.rsi==='boolean'?value.rsi:true,macd:value.macd===true};
    return state.prefs;
  }
  function savePrefs() {
    const value={symbol:state.symbol,interval:state.interval,sma:!!$('mtSma')?.checked,
      bands:!!$('mtBands')?.checked,rsi:!!$('mtRsi')?.checked,macd:!!$('mtMacd')?.checked};
    state.prefs=value;
    try { window.localStorage.setItem(STORAGE_KEY,JSON.stringify(value)); } catch (_) {}
  }
  function setEmpty(message) {
    const node=$('mtChartEmpty'); if(node){node.textContent=message;node.hidden=!message;}
  }
  function setStatus(message,error) {
    text('mtStatus',message);
    const element=$('mtStatus'); if(element)element.dataset.state=error?'error':'info';
  }
  function cancelTimer() { if(state.timer !== null){window.clearTimeout(state.timer);state.timer=null;} }
  function abortChart() { if(state.chartAbort){state.chartAbort.abort();state.chartAbort=null;}state.request++; }
  function active() { return state.opened && !$('mtOverlay')?.hidden && !$('mtChartWorkspace')?.hidden && !document.hidden; }
  function cooldownKey() { return state.symbol+':'+state.interval; }
  function cooldownRemaining() { return Math.max(0,(state.cooldowns.get(cooldownKey())||0)-Date.now()); }
  function setCooldown(delay) {
    const key=cooldownKey();state.cooldowns.delete(key);
    if(delay>0)state.cooldowns.set(key,Date.now()+delay);
    while(state.cooldowns.size>16)state.cooldowns.delete(state.cooldowns.keys().next().value);
  }
  const waitText=delay=>delay>=60000?Math.ceil(delay/60000)+' minutt'+(Math.ceil(delay/60000)===1?'':'er'):Math.ceil(delay/1000)+' sekunder';
  function schedule(delay=REFRESH_MS) {
    cancelTimer();
    if(active())state.timer=window.setTimeout(()=>{state.timer=null;refresh(false);},Math.max(delay,cooldownRemaining(),1000));
  }
  function library() {
    if(window.LightweightCharts)return Promise.resolve(window.LightweightCharts);
    if(state.libraryPromise)return state.libraryPromise;
    state.libraryPromise=new Promise((resolve,reject)=>{
      const script=document.createElement('script');script.src=LIBRARY_URL;script.async=true;
      script.onload=()=>{
        script.onload=null;script.onerror=null;
        if(window.LightweightCharts)resolve(window.LightweightCharts);
        else {state.libraryPromise=null;script.remove();reject(new Error('library_unavailable'));}
      };
      script.onerror=()=>{state.libraryPromise=null;script.remove();reject(new Error('library_unavailable'));};
      document.head.appendChild(script);
    });
    return state.libraryPromise;
  }
  function pnlModel(row,now) {
    if(window.TradingSymbolPnl?.model)return window.TradingSymbolPnl.model(row?.pnl,now);
    return {realized:{label:'Realisert',text:'Ukjent',className:'symbolPnlUnknown',detail:'Venter på verifisert historikk.'},
      open:{label:'Åpen',text:'Ukjent',className:'symbolPnlUnknown',detail:'Venter på verifisert posisjon.'}};
  }
  function currentRow() { return rowValues(state.status).find(item=>item.symbol===state.symbol)?.row || null; }
  function cancelStatusTimer() { if(state.statusTimer!==null){window.clearTimeout(state.statusTimer);state.statusTimer=null;} }
  function scheduleStatusExpiry(rows) {
    cancelStatusTimer();if(!state.opened || document.hidden)return;
    const now=Date.now(),deadlines=[];
    const add=(value,age)=>{const at=Date.parse(value||'')+age+1;if(Number.isFinite(at) && at>now)deadlines.push(at);};
    add(state.status?.last_update||state.status?.market_chart_universe?.asof,STATUS_MAX_AGE_MS);
    for(const item of rows){add(item.row.pnl?.open_asof,15000);add(item.row.pnl?.realized_asof,660000);}
    if(deadlines.length)state.statusTimer=window.setTimeout(()=>{state.statusTimer=null;renderWatchlist();renderPosition();renderLevels();renderFills();},Math.max(1,Math.min(...deadlines)-now));
  }
  function renderUniverseSummary(all) {
    const summary=universeSummary(state.status,all),counts=[];
    const add=(label,value,detail)=>{const node=make('span','mtUniverseCount');node.title=detail;
      node.append(make('strong','',value===null?'Ukjent':pretty(value,0)),make('span','',label));counts.push(node);};
    add('aksjer / ETF i botens univers',summary.stocks,'Hele listen boten er konfigurert til å analysere. Dette er ikke antall kjøp.');
    add('i aktivt aksjeutvalg',summary.active,'Botens dynamiske utvalg. Åpne posisjoner kan komme i tillegg til grunnstørrelsen. Alle øvrige handelsvilkår gjelder fortsatt.');
    add('kryptopar i botens univers',summary.crypto,'Kryptopar i botens konfigurasjon. Markedsmodus og risikokontroller avgjør om de handles.');
    add('åpne posisjonssymboler',summary.positions,'Bekreftede åpne posisjoner i siste tilgjengelige kontosnapshot, også eventuelle manuelle handler.');
    if(summary.traded===null){
      const verified=all.filter(item=>item.row.pnl?.realized_state==='OK' && hasClosedTrades(item.row)).length;
      if(verified){
        const node=make('span','mtUniverseCount');
        node.title='Verifisert minimum; andre symboler har ufullstendig regnskapsgrunnlag.';
        node.append(make('strong','','Minst '+pretty(verified,0)),make('span','','symboler avsluttet siste 7 d'));counts.push(node);
      }else add('symboler avsluttet siste 7 d',null,'Ufullstendig eller utdatert regnskapsgrunnlag.');
    }else add('symboler avsluttet siste 7 d',summary.traded,'Symboler med bekreftede helt eller delvis avsluttede handler i kontoens siste syvdagersrapport.');
    replace($('mtUniverseCounts'),counts);
    const notes=['TradingView-treff er en separat markedsoversikt. Botens utvalg og kontoens handler vises her.'];
    if(summary.state==='MARKET_CLOSED')notes.push('Aksjemarkedet er stengt for botens nåværende sesjon.');
    else if(summary.state==='DISABLED')notes.push('Aksjehandel er av i valgt markedsmodus.');
    if(!summary.current)notes.push('Det aktive utvalget er ukjent til en fersk motorstatus er tilgjengelig.');
    if(summary.target!==null)notes.push('Grunnutvalg: '+summary.target+' aksjer; eksisterende posisjoner kan komme i tillegg.');
    if(summary.asof)notes.push('Status '+timeText(summary.asof)+' (Oslo).');
    text('mtUniverseNote',notes.join(' '));
  }
  function updateSymbolOptions(all) {
    const control=$('mtSymbol');if(!control)return;
    const names=new Map(all.map(item=>[item.symbol,item.market]));
    // A symbol opened from market discovery may be outside the bot's current list.
    if(state.symbol && !names.has(state.symbol))names.set(state.symbol,state.symbol.includes('/')?'CRYPTO':'STOCK');
    const entries=Array.from(names).sort((a,b)=>a[0].localeCompare(b[0],'en'));
    const key=JSON.stringify(entries);
    if(key!==state.symbolOptionsKey){
      const placeholder=make('option','','Velg symbol …');placeholder.value='';placeholder.disabled=true;
      const allOption=make('option','','Alle');allOption.value='__all__';
      const options=[placeholder,allOption];
      for(const [market,label] of [['STOCK','Aksjer / ETF'],['CRYPTO','Krypto']]){
        const group=make('optgroup');group.label=label;
        for(const [symbol,kind] of entries)if(kind===market){
          const option=make('option','',symbol);option.value=symbol;group.append(option);
        }
        if(group.children.length)options.push(group);
      }
      replace(control,options);state.symbolOptionsKey=key;
    }
    // Rebuilding a native select clears any option not present in its list.
    // Synchronize from the actual chart selection, not the current filter.
    const selected=state.allSelected?'__all__':state.symbol;
    if(control.value!==selected)control.value=selected;
  }
  function renderAllResults(all) {
    if(!state.allSelected)return;
    const now=Date.now(),rows=[];
    for(const item of sortRows(all,'results')){
      const model=pnlModel(item.row,now),row=make('tr');
      const name=make('th','',item.symbol);name.setAttribute('scope','row');
      const realized=make('td',model.realized.className,model.realized.text);
      const opened=make('td',model.open.className,model.open.text);
      realized.title=model.realized.detail;opened.title=model.open.detail;
      row.append(name,make('td','',item.market==='CRYPTO'?'Krypto':'Aksje / ETF'),realized,opened);rows.push(row);
    }
    replace($('mtAllRows'),rows);
    text('mtAllSummary',rows.length?
      rows.length+' symboler i appen · Verifisert resultatgrunnlag per symbol. Realisert brutto siste 7 dager; åpne resultater fra meglersnapshot. Ukjent, utdatert og ufullstendig vises uten å beregne en misvisende totalsum.':
      'Venter på symbolliste og verifisert resultatgrunnlag.');
  }
  function showAllView(enabled) {
    state.allSelected=enabled;
    if($('mtSingleChart'))$('mtSingleChart').hidden=enabled;
    if($('mtAllResults'))$('mtAllResults').hidden=!enabled;
    for(const id of ['mtInterval','mtSma','mtBands','mtRsi','mtMacd'])if($(id))$(id).disabled=enabled;
  }
  function renderWatchlist() {
    if(!state.opened)return;
    const all=rowValues(state.status), rows=sortRows(filterRows(all,$('mtFilter')?.value,$('mtSearch')?.value),$('mtSort')?.value);
    renderUniverseSummary(all);scheduleStatusExpiry(all);text('mtListCount','Viser '+rows.length+' av '+all.length+' symboler');
    const list=$('mtWatchlist'), elements=[];
    const focused=list?.contains(document.activeElement)?document.activeElement?.dataset?.symbol:null;
    for(const item of rows){
      const button=make('button','mtWatchItem');button.type='button';button.dataset.symbol=item.symbol;
      button.setAttribute('aria-pressed',String(item.symbol===state.symbol));
      const heading=make('span','mtWatchRow'), symbol=make('strong','',item.symbol);
      heading.append(symbol,make('span','mtWatchPrice',price(item.row.price)));
      const model=pnlModel(item.row), realized=make('span','mtWatchMeta '+model.realized.className,model.realized.label+': '+model.realized.text);
      realized.title=model.realized.detail;
      const opened=make('span','mtWatchMeta '+model.open.className,model.open.label+': '+model.open.text);opened.title=model.open.detail;
      const score=number(item.row.debug?.intel_score), spread=number(item.row.debug?.spread_bps);
      const membership=item.active===true && item.configured?'Aktivt aksjeutvalg':item.configured?'Botens univers':'Kontoposisjon / historikk';
      const badge=make('span','mtWatchMembership',membership+(item.row.configured_only?' · status mangler':''));
      const meta=make('span','mtWatchMeta',(item.market==='CRYPTO'?'Krypto':'Aksje / ETF')+' · score '+pretty(score,1)+' · spread '+pretty(spread,1)+' bp');
      button.append(heading,badge,realized,opened,meta);button.addEventListener('click',()=>select(item.symbol));elements.push(button);
    }
    if(!elements.length)elements.push(make('p','mtMuted',all.length?'Ingen symboler passer filteret.':'Symbollisten er ikke tilgjengelig ennå.'));
    replace(list,elements);
    if(focused)elements.find(element=>element.dataset?.symbol===focused)?.focus({preventScroll:true});
    updateSymbolOptions(all);renderAllResults(all);
  }
  function freshSnapshot(position) {
    if(!position || !['OK','FLAT'].includes(position.state))return false;
    const at=Date.parse(position.asof||''),age=Date.now()-at;
    return Number.isFinite(at) && age>=0 && age<=15000;
  }
  function displayedPosition(row=currentRow()) {
    const chart=state.data?.position,p=row?.pnl;
    const rowAt=Date.parse(p?.open_asof||''),chartAt=Date.parse(chart?.asof||'');
    // The main dashboard polls faster than the price chart. Prefer its
    // newer authoritative snapshot, including an explicit unknown state.
    const useRow=p && ((Number.isFinite(rowAt) && (!Number.isFinite(chartAt)||rowAt>=chartAt)) ||
      (!['OK','FLAT'].includes(p.open_state) && Number.isFinite(Date.parse(state.status?.last_update||'')) &&
        (!Number.isFinite(chartAt)||Date.parse(state.status.last_update)>=chartAt)));
    return useRow?{state:p.open_state,asof:p.open_asof,qty:p.open_state==='FLAT'?0:row.pos_qty,
      avg_entry:row.avg_entry,unrealized_usd:p.unrealized_usd,unrealized_pct:p.unrealized_pct}:chart;
  }
  function renderPosition() {
    const node=$('mtPosition');if(!node)return;
    if(!state.symbol){replace(node,[make('p','mtMuted',state.allSelected?'Alle symboler – se resultatoversikten.':'Velg et symbol for å se posisjon og resultat.')]);return;}
    const previousDetails=Array.from(node.children).find(child=>child.tagName==='DETAILS');
    const restoreFocus=previousDetails?.contains(document.activeElement);
    const children=[make('h3','',state.symbol+' · PAPER')], row=currentRow(),p=row?.pnl;
    const position=displayedPosition(row),fresh=freshSnapshot(position);
    const model=pnlModel({pnl:{...p,open_state:fresh?position.state:(position?.asof?'STALE':'UNAVAILABLE'),
      open_asof:position?.asof,unrealized_usd:fresh?position.unrealized_usd:null,
      unrealized_pct:fresh?position.unrealized_pct:null}});
    for(const part of [model.realized,model.open]){
      const line=make('p','mtPositionLine');line.title=part.detail;
      line.append(make('span','',part.label+': '),make('strong',part.className,part.text));children.push(line);
    }
    const qty=fresh?number(position.qty):null, avg=fresh?number(position.avg_entry):null;
    if(fresh && qty!==null && qty!==0)children.push(make('p','mtMuted','Antall '+pretty(qty,8)+' · snitt '+price(avg)+' USD'));
    else if(position && !fresh)children.push(make('p','mtMuted','Posisjonssnapshot er utdatert eller utilgjengelig.'));
    if(position?.asof)children.push(make('small','mtMuted','Meglersnapshot '+timeText(position.asof)+' · norsk tid'));
    const coverage=state.data?.coverage,notes=[];
    if(fresh && position.state==='FLAT')notes.push(make('p','mtMuted','Ingen åpen beholdning å beskytte i siste meglersnapshot.'));
    else if(coverage)notes.push(make('p','mtMuted',currentLevels().length>1 && fresh?
      'Prislinjer viser verifiserte nivåer i siste meglersnapshot. Listen over åpne ordrer kan være ufullstendig.':
      'Stop- og limitordrer kan ikke bekreftes i dette utsnittet. Ingen linje betyr ikke at posisjonen mangler beskyttelse.'));
    if(model.realized.text==='Ufullstendig')notes.push(make('p','mtMuted',model.realized.detail));
    let summary=null;
    if(notes.length){
      const details=make('details','mtPositionDetails');details.open=previousDetails?.open===true;
      summary=make('summary','','Datagrunnlag og forklaringer');
      details.append(summary,...notes);children.push(details);
    }
    replace(node,children);
    if(restoreFocus && summary)summary.focus({preventScroll:true});
  }
  function renderFills() {
    const rows=[];
    for(const marker of state.markers.slice().sort((a,b)=>b.fill_epoch-a.fill_epoch)){
      const tr=make('tr'),meta=state.status?.symbol_pnl;
      const current=freshAt(marker.pnl_asof,600000) && (!meta ||
        (meta.status==='OK' && Date.parse(meta.asof||'')<=Date.parse(marker.pnl_asof||'')));
      const gross=current?number(marker.realized_gross_usd):null;
      [timeText(marker.fill_epoch),marker.side==='buy'?'Kjøp':'Salg',pretty(marker.qty,8),price(marker.price)].forEach((value,index)=>{
        tr.append(make('td',index===1?'mtMuted':'',value));
      });
      const pnl=make('td',gross===null?'mtMuted':gross>0?'pos':gross<0?'neg':'',
        marker.side==='buy'?'—':gross===null?'Ikke avstemt':(window.TradingSymbolPnl?.money(gross)||pretty(gross,6)));
      pnl.title='Realisert brutto FIFO for denne utførelsen, når fullstendig grunnlag er bekreftet. Ikke netto etter gebyrer.';
      tr.append(pnl);rows.push(tr);
    }
    const available=state.data?.coverage?.marker_history_available===true;
    const pending=['fill_archive_sync_pending','fill_archive_stale','fill_archive_unavailable','fill_correction_unresolved']
      .some(code=>state.data?.warnings?.includes(code));
    if(!rows.length){
      const message=!state.data?'Utførelser vises når pris- og handelsgrunnlaget er hentet.':
        !available || pending?'Handelsgrunnlaget er utilgjengelig eller avventer synkronisering. Utførelser i dette utsnittet er ukjent.':
        'Ingen utførelser funnet i det innleste handelsarkivet for grafens tidsutsnitt. Arkivet kan være ufullstendig.';
      const tr=make('tr'),cell=make('td','mtMuted',message);cell.colSpan=5;tr.append(cell);rows.push(tr);
    }
    replace($('mtFills'),rows);text('mtCount',!available && !state.markers.length?'(ukjent)':'('+state.markers.length+' viste · maks '+MAX_MARKERS+')');
  }
  const warningText={
    live_chart_cache_unavailable:'Siste lokale kurser kunne ikke leses.',
    local_chart_archive_unavailable:'Det lokale kursarkivet er ikke tilgjengelig.',
    fill_archive_unavailable:'Handelsarkivet kunne ikke leses. Kjøp/salg-markører kan mangle.',
    fill_archive_sync_pending:'Handelsarkivet avventer synkronisering. Kjøp/salg-markører kan mangle.',
    fill_archive_stale:'Handelsarkivet er utdatert. Nyere eller korrigerte utførelser kan mangle.',
    fill_correction_unresolved:'Arkivet inneholder en uklar handelskorreksjon. Berørte utførelser er utelatt.',
    fill_markers_partial:'Utvalget av markører er begrenset. Flere utførelser kan finnes i perioden.',
    fill_records_invalid:'Ugyldige utførelser er utelatt fra grafen.',
    market_data_not_configured:'Markedsdata er ikke konfigurert for denne visningen.',
    chart_resource_budget:'Grafen er midlertidig begrenset for å beskytte serverressursene.',
    chart_api_budget:'Botens kursforespørsler har prioritet. Grafen venter på ledig kapasitet.',
    chart_api_budget_unavailable:'Budsjettet for kursforespørsler kan ikke bekreftes. Ny kurshenting er satt på pause.',
    chart_memory_pressure:'Ny kurshenting er satt på pause fordi serverminnet er høyt.',
    chart_refresh_limited:'Kurshenting er begrenset. Et tidligere utsnitt vises.',
    market_data_invalid:'Ugyldige kurser ble avvist.',
    market_data_unavailable:'Meglerens markedsdata er midlertidig utilgjengelige.',
    chart_service_unavailable:'Grafserveren er midlertidig utilgjengelig.',
    cached_chart_fallback:'Et tidligere kursutsnitt vises fordi nye kurser ikke kunne hentes.',
    chart_busy:'En annen graf lastes. Et tidligere kursutsnitt vises.',
    local_chart_partial_history:'Grafen bruker det tilgjengelige lokale kursutdraget. Indikatorer trenger nok prisbarer før de kan vises.',
    local_chart_aggregated:'Prisbarene er samlet fra botens eksisterende minuttdata uten nye markedsdataforespørsler.',
    local_chart_gaps:'Ufullstendige intervaller i de lokale kursdataene er utelatt. Manglende prisbarer er ikke fylt inn.',
    local_chart_timeframe_unavailable:'Tidsintervallet i det lokale kursutdraget kunne ikke bekreftes.',
    chart_provider_rate_limited:'Dataleverandøren har bedt om en kort pause. Grafen prøver automatisk igjen.'
  };
  function renderMetadata() {
    const data=state.data;if(!data)return;
    const coverage=data.coverage||{}, source=data.source||{}, sourceLabel=String(source.label||'Ukjent kilde').slice(0,160);
    const session=String(data.market_session||'Ukjent').slice(0,30);
    text('mtSource',sourceLabel+(source.fallback?' · reservekilde':'')+' · '+state.interval+' · '+state.bars.length+'/'+MAX_BARS+' barer · tidssone Europe/Oslo');
    const notes=[];
    if(data.refresh_failed)notes.push('Oppdateringen av kursene er satt på pause. Forrige verifiserte prisutsnitt beholdes, og posisjonslinjene er skjult.');
    const closed=data.market==='STOCK' && session==='CLOSED';
    if(!data.refresh_failed && closed)notes.push('Aksjemarkedet er stengt. Siste tilgjengelige prisbar: '+timeText(data.last_bar_at)+'.');
    else if(!data.refresh_failed && data.stale)notes.push('Siste prisbar er '+timeText(data.last_bar_at)+'. Kursene er eldre enn intervallet tilsier.');
    if(coverage.history_complete===false)notes.push('Begrenset tidsutsnitt. Dette er ikke hele pris- eller handelshistorikken.');
    if(number(coverage.invalid_bars)>0)notes.push(pretty(coverage.invalid_bars,0)+' ugyldige prisbarer er utelatt.');
    if(number(coverage.invalid_fills)>0 || number(coverage.markers_omitted)>0)notes.push('Noen utførelser kan ikke plasseres sikkert og er utelatt fra grafen.');
    if(coverage.marker_asof)notes.push('Handelsarkiv sist synkronisert '+timeText(coverage.marker_asof)+' (Oslo).');
    if(coverage.marker_history_available!==true)notes.push('Dekningen i handelsarkivet er ukjent. Fravær av markører betyr ikke at ingen handler er utført.');
    for(const code of (Array.isArray(data.warnings)?data.warnings:[]).slice(0,12))if(warningText[code] && !notes.includes(warningText[code]))notes.push(warningText[code]);
    notes.push('Grafen viser opptil '+MAX_BARS+' prisbarer og de siste '+MAX_MARKERS+' plasserbare utførelsene i perioden. Markører er utførte handler, ikke signaler.');
    notes.push('Indikatorer beregnes fra det viste utsnittet og starter på nytt etter uventede hull i kursdataene.');
    if(state.bars.length)notes.push('Prisutsnitt: '+timeText(state.bars[0].time)+' – '+timeText(state.bars[state.bars.length-1].time)+' (Oslo).');
    const alert=Boolean(data.refresh_failed || (data.stale && !closed) ||
      number(coverage.invalid_bars)>0 || number(coverage.invalid_fills)>0 ||
      (data.warnings||[]).some(code=>!['local_chart_aggregated','local_chart_partial_history','fill_markers_partial'].includes(code)));
    if($('mtWarnings'))$('mtWarnings').className='mtWarnings'+(alert?' mtWarningsAlert':'');
    text('mtWarnings',notes.join(' '));
    setStatus((closed?'Aksjemarked stengt':data.stale?'Historiske/eldre kurser':'Kurser oppdatert')+' · siste bar '+timeText(data.last_bar_at)+' · marked '+session+' · '+state.markers.length+' utførelser'+(data.cached?' · mellomlagret':''));
  }
  function chartOptions(element,height) {
    return {
      width:Math.max(240,Math.floor(element.clientWidth||800)),height:Math.max(80,Math.floor(element.clientHeight||height)),
      layout:{background:{type:'solid',color:'#061522'},textColor:'#a9c5d8',fontFamily:'Inter, system-ui, sans-serif',fontSize:11,attributionLogo:true},
      grid:{vertLines:{color:'#102738'},horzLines:{color:'#102738'}},
      crosshair:{mode:0},rightPriceScale:{borderColor:'#294355'},
      timeScale:{borderColor:'#294355',timeVisible:state.interval!=='1d',secondsVisible:false,
        tickMarkFormatter:(time,type)=>{
          if(typeof time!=='number')return '';
          if(type===0)return osloYear.format(new Date(time*1000));
          return state.interval==='1d' || type<=2?osloDay.format(new Date(time*1000)):osloClock.format(new Date(time*1000));
        }},
      localization:{locale:'nb-NO',timeFormatter:time=>typeof time==='number'?timeText(time):''},
      handleScroll:true,handleScale:true
    };
  }
  function disposeCharts() {
    if(state.levelTimer!==null){window.clearTimeout(state.levelTimer);state.levelTimer=null;}
    if(state.observer){state.observer.disconnect();state.observer=null;}
    window.removeEventListener('resize',resizeCharts);
    if(state.markerPlugin){try{state.markerPlugin.detach();}catch(_){}state.markerPlugin=null;}
    for(const item of state.charts){try{item.chart.remove();}catch(_){}}
    state.charts=[];state.series=null;state.priceLines=[];state.levelKey='';
    ['mtPriceChart','mtRsiChart','mtMacdChart'].forEach(id=>{const node=$(id);if(node)node.replaceChildren();});
  }
  function resizeCharts() {
    if(!active())return;
    for(const item of state.charts){
      if(item.element.hidden)continue;
      item.chart.applyOptions({width:Math.max(240,Math.floor(item.element.clientWidth||800)),
        height:Math.max(80,Math.floor(item.element.clientHeight||item.height))});
    }
  }
  function makeCharts() {
    if(state.series || !active())return;
    const L=window.LightweightCharts;if(!L?.createChart)throw new Error('library_unavailable');
    const main=$('mtPriceChart'),rsi=$('mtRsiChart'),macd=$('mtMacdChart');
    if(!main || !rsi || !macd)throw new Error('chart_markup_missing');
    for(const [element,height] of [[main,360],[rsi,120],[macd,140]]){
      const chart=L.createChart(element,chartOptions(element,height));state.charts.push({chart,element,height});
    }
    const [p,r,m]=state.charts.map(item=>item.chart);
    const line=(chart,color,extra={})=>chart.addSeries(L.LineSeries,{color,lineWidth:1,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false,...extra});
    const candles=p.addSeries(L.CandlestickSeries,{upColor:'#15b79b',downColor:'#ed6478',wickUpColor:'#15b79b',wickDownColor:'#ed6478',borderVisible:false,priceLineVisible:true});
    candles.priceScale().applyOptions({scaleMargins:{top:0.08,bottom:0.24}});
    const volume=p.addSeries(L.HistogramSeries,{priceFormat:{type:'volume'},priceScaleId:'volume',priceLineVisible:false,lastValueVisible:false});
    volume.priceScale().applyOptions({scaleMargins:{top:0.82,bottom:0}});
    state.series={candles,volume,sma20:line(p,'#f3c962'),sma50:line(p,'#579bfa'),
      bandUpper:line(p,'#827ddd'),bandLower:line(p,'#827ddd'),rsi:line(r,'#c29bff',{lineWidth:2}),
      macd:line(m,'#60a9ff'),signal:line(m,'#f2b951'),
      histogram:m.addSeries(L.HistogramSeries,{priceLineVisible:false,lastValueVisible:false})};
    for(const value of [30,70])state.series.rsi.createPriceLine({price:value,color:'#53637b',lineWidth:1,lineStyle:2,axisLabelVisible:true,title:''});
    state.series.histogram.createPriceLine({price:0,color:'#53637b',lineWidth:1,lineStyle:2,axisLabelVisible:false,title:''});
    state.markerPlugin=L.createSeriesMarkers(candles,[]);
    for(const item of state.charts){
      item.chart.timeScale().subscribeVisibleLogicalRangeChange(range=>{
        if(!range || state.rangeBusy || !state.opened)return;
        state.rangeBusy=true;
        try{for(const other of state.charts)if(other!==item)other.chart.timeScale().setVisibleLogicalRange(range);}
        finally{state.rangeBusy=false;}
      });
    }
    p.subscribeCrosshairMove(event=>{
      const bar=typeof event.time==='number'?state.bars.find(row=>row.time===event.time):state.bars[state.bars.length-1];
      renderOhlc(bar);
    });
    if(typeof window.ResizeObserver==='function'){
      state.observer=new window.ResizeObserver(resizeCharts);for(const item of state.charts)state.observer.observe(item.element);
    }else window.addEventListener('resize',resizeCharts);
  }
  function renderOhlc(bar) {
    text('mtOhlc',bar?timeText(bar.time)+' · O '+price(bar.open)+'  H '+price(bar.high)+'  L '+price(bar.low)+'  C '+price(bar.close)+' USD · volum '+pretty(bar.volume,4):'Ingen verifiserte prisbarer.');
  }
  function currentLevels() {
    const position=displayedPosition(),chart=state.data?.position;
    if(!freshSnapshot(position) || position.state!=='OK' ||
      number(position.qty)!==number(chart?.qty))return [];
    const avg=number(position.avg_entry),prior=number(chart?.avg_entry);
    if(avg!==null && prior!==null && avg!==prior)return [];
    return visibleLevels(state.data);
  }
  function renderLevels() {
    const series=state.series?.candles;if(!series)return;
    const levels=currentLevels();
    const key=levels.length?JSON.stringify([state.symbol,state.data.position.asof,levels.map(level=>[level.kind,level.price,level.order_status,level.remaining_qty])]):'';
    if(key===state.levelKey)return;
    if(state.levelTimer!==null){window.clearTimeout(state.levelTimer);state.levelTimer=null;}
    for(const line of state.priceLines)series.removePriceLine(line);state.priceLines=[];
    state.levelKey=key;
    if(!levels.length)return;
    const remaining=15001-(Date.now()-Date.parse(state.data.position.asof));
    state.levelTimer=window.setTimeout(()=>{state.levelTimer=null;renderLevels();renderPosition();},Math.max(1,remaining));
    const colors={entry:'#b6c6d8',stop:'#f0828e',target:'#55d9ae'};
    const labels={entry:'Snitt inngang',stop:'Meglerens stopordre',target:'Meglerens limitordre'};
    for(const level of levels){
      const value=number(level?.price);
      const line=series.createPriceLine({price:value,color:colors[level.kind],lineWidth:1,lineStyle:2,
        axisLabelVisible:true,title:labels[level.kind]+(level.kind!=='entry'?' · '+pretty(level.remaining_qty,6)+' stk':'')});state.priceLines.push(line);
    }
  }
  function renderCharts() {
    if(!state.series || !active())return;
    const s=state.series, data=indicators(state.bars,state.interval,state.data?.market);
    const last=state.bars[state.bars.length-1]?.close;
    const precision=last>=100?2:last>=1?4:last>=0.01?6:8;
    const priceFormat={type:'price',precision,minMove:10**-precision};
    for(const name of ['candles','sma20','sma50','bandUpper','bandLower','macd','signal','histogram'])s[name].applyOptions({priceFormat});
    s.candles.setData(state.bars.map(({time,open,high,low,close})=>({time,open,high,low,close})));
    s.volume.setData(state.bars.map(bar=>bar.volume===null?{time:bar.time}:{time:bar.time,value:bar.volume,
      color:bar.close>=bar.open?'#16b69d66':'#eb647766'}));
    for(const name of ['sma20','sma50','bandUpper','bandLower','rsi','macd','signal','histogram'])s[name].setData(data[name]);
    s.sma20.applyOptions({visible:!!$('mtSma')?.checked});s.sma50.applyOptions({visible:!!$('mtSma')?.checked});
    s.bandUpper.applyOptions({visible:!!$('mtBands')?.checked});s.bandLower.applyOptions({visible:!!$('mtBands')?.checked});
    if($('mtRsiChart'))$('mtRsiChart').hidden=!$('mtRsi')?.checked;
    if($('mtMacdChart'))$('mtMacdChart').hidden=!$('mtMacd')?.checked;
    state.markerPlugin.setMarkers(state.markers.map(item=>({
      time:item.time,position:item.side==='buy'?'belowBar':'aboveBar',color:item.side==='buy'?'#24deb7':'#ff8295',
      shape:item.side==='buy'?'arrowUp':'arrowDown',text:(item.side==='buy'?'Kjøp ':'Salg ')+pretty(item.qty,6)+' @ '+price(item.price)
    })));
    renderLevels();renderOhlc(state.bars[state.bars.length-1]);resizeCharts();
    if(state.fit && state.bars.length){state.charts[0].chart.timeScale().fitContent();state.fit=false;}
  }
  function clearData() {
    if(state.levelTimer!==null){window.clearTimeout(state.levelTimer);state.levelTimer=null;}
    state.levelKey='';
    state.data=null;state.bars=[];state.markers=[];
    if(state.series){
      for(const series of Object.values(state.series))series.setData([]);
      state.markerPlugin?.setMarkers([]);
      for(const line of state.priceLines)state.series.candles.removePriceLine(line);state.priceLines=[];
    }
    text('mtOhlc','');text('mtSource','');text('mtWarnings','');setAlternative(null);renderFills();renderPosition();
  }
  function setAlternative(data) {
    const count=number(data?.available_bars),enabled=state.interval!=='1m' &&
      Array.isArray(data?.available_intervals) && data.available_intervals.includes('1m') && Number.isInteger(count) && count>0 && count<=MAX_BARS;
    const node=$('mtAlternative');if(node)node.hidden=!enabled;
    text('mtAlternativeNote',enabled?'Boten har '+count+' verifiserte minuttbarer. Det er ikke nok sammenhengende data til dette intervallet ennå.':'');
  }
  const errors={
    ...warningText,
    invalid_symbol:'Velg et gyldig aksjesymbol eller kryptopar fra listen.',
    invalid_interval:'Velg et gyldig tidsintervall.',
    paper_only_required:'Denne grafvisningen er bare tilgjengelig i PAPER-modus.',
    unsupported_chart_market:'Grafvisningen støtter aksjer og krypto; dette instrumentet støttes ikke.',
    no_market_data:'Ingen verifiserte kurser er tilgjengelige for dette symbolet og intervallet.',
    chart_busy:'En annen graf lastes allerede. Prøv igjen om litt.',
    unauthorized:'Økten er utløpt. Logg inn i appen på nytt.',
    library_unavailable:'Grafbiblioteket kunne ikke lastes. Prøv Oppdater.'
  };
  const transientErrors=new Set(['chart_busy','chart_api_budget','chart_api_budget_unavailable','chart_memory_pressure',
    'chart_resource_budget','chart_refresh_limited','chart_provider_rate_limited','market_data_unavailable']);
  async function refresh(manual) {
    if(!active() || !state.symbol)return;
    const remaining=cooldownRemaining();
    if(remaining>0){
      const message='Grafen prøver automatisk igjen om '+waitText(remaining)+'.';
      setStatus(message);if(!state.bars.length)setEmpty(message);schedule(remaining);return;
    }
    cancelTimer();abortChart();
    const request=state.request, selection=state.selection, symbol=state.symbol, interval=state.interval;
    const controller=new AbortController();state.chartAbort=controller;
    const valid=()=>active() && selection===state.selection && request===state.request && !controller.signal.aborted;
    if($('mtRefresh'))$('mtRefresh').disabled=true;
    let nextDelay=REFRESH_MS;
    setStatus('Henter '+symbol+' · '+interval+' …');
    if(!state.bars.length)setEmpty('Laster verifiserte kurser …');
    try{
      await library();if(!valid())return;makeCharts();
      const response=await window.fetch('/api/market-chart?symbol='+encodeURIComponent(symbol)+'&interval='+encodeURIComponent(interval),
        {method:'GET',credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{Accept:'application/json'}});
      if(!valid())return;
      if(response.status===401)throw new Error('unauthorized');
      let data;
      try{data=await response.json();}
      catch(_){
        const temporary=response.status===429 || response.status>=500;
        const error=new Error(temporary?'chart_service_unavailable':'market_data_invalid');
        error.temporary=temporary;error.retryMs=retryDelay(response.headers?.get?.('Retry-After'),response.status===429?60000:15000);
        throw error;
      }
      if(!valid())return;
      if(!response.ok || !data || data.ok!==true){
        const error=new Error(typeof data?.error==='string'?data.error:'market_data_unavailable');
        error.temporary=response.status===429 || response.status>=500;
        error.available=data;
        const header=response.headers?.get?.('Retry-After');
        error.retryMs=retryDelay(data?.retry_after_sec??header,response.status===429?60000:15000);
        throw error;
      }
      if(data.paper!==true)throw new Error('paper_only_required');
      if(symbolName(data.symbol,data.market)!==symbol || data.interval!==interval)throw new Error('market_data_invalid');
      const bars=normalizeCandles(data.candles), markers=normalizeMarkers(data.markers,bars);
      state.data={...data,candles:undefined,markers:undefined};state.bars=bars;state.markers=markers;
      setCooldown(0);setAlternative(null);
      renderCharts();renderMetadata();renderPosition();renderFills();
      setEmpty(bars.length?'':'Ingen verifiserte prisbarer i dette utsnittet.');
    }catch(error){
      if(!valid() || error?.name==='AbortError')return;
      const message=errors[error?.message]||'Grafen kunne ikke oppdateres. Prøv igjen om litt.';
      const temporary=error?.temporary || transientErrors.has(error?.message) || error?.name==='TypeError';
      if(temporary){
        nextDelay=error.retryMs||15000;setCooldown(nextDelay);
        const retry='Nytt forsøk automatisk om '+waitText(nextDelay)+'.';
        if(state.data && state.bars.length){
          // Historical candles/executions remain useful; position/order levels
          // cannot inherit freshness from a failed request.
          state.data={...state.data,stale:true,cached:true,refresh_failed:true,position:{...state.data.position,state:'UNAVAILABLE'},
            warnings:Array.from(new Set([...(state.data.warnings||[]),'cached_chart_fallback']))};
          renderLevels();renderMetadata();renderPosition();renderFills();setEmpty('');
          setStatus(message+' Viser forrige verifiserte kursutsnitt. '+retry,true);
        }else{clearData();setEmpty(message+' '+retry);setStatus(message+' '+retry,true);}
        setAlternative(error.available);
      }else{
        setCooldown(0);clearData();setEmpty(message);setStatus(message,true);
        if(['unauthorized','paper_only_required','invalid_symbol','invalid_interval','unsupported_chart_market'].includes(error?.message))nextDelay=null;
      }
    }finally{
      if(request===state.request){state.chartAbort=null;if($('mtRefresh'))$('mtRefresh').disabled=!state.symbol;if(nextDelay!==null)schedule(nextDelay);}
    }
  }
  function select(value) {
    if(value==='__all__'){
      state.selection++;abortChart();cancelTimer();state.symbol='';
      showAllView(true);clearData();disposeCharts();
      if($('mtRefresh'))$('mtRefresh').disabled=true;
      if($('mtTradingView'))$('mtTradingView').hidden=true;
      if($('mtSymbol'))$('mtSymbol').removeAttribute('aria-invalid');
      renderWatchlist();return;
    }
    // A stock typed while viewing crypto is still a stock; only an exact known
    // watchlist match may supply market metadata to canonicalisation.
    const match=rowValues(state.status).find(item=>item.symbol.replace('/','')===String(value||'').trim().toUpperCase().replace('/',''));
    const symbol=match?.symbol || symbolName(value);
    if(!symbol){setStatus(errors.invalid_symbol,true);if($('mtSymbol'))$('mtSymbol').setAttribute('aria-invalid','true');return;}
    if($('mtSymbol'))$('mtSymbol').removeAttribute('aria-invalid');
    if(symbol===state.symbol && (state.data || state.chartAbort)){updateSymbolOptions(rowValues(state.status));return;}
    showAllView(false);
    state.selection++;abortChart();cancelTimer();state.symbol=symbol;state.fit=true;clearData();savePrefs();
    const anchor=$('mtTradingView');if(anchor){anchor.href=publicLink(symbol);anchor.target='_blank';anchor.rel='noopener noreferrer';anchor.hidden=false;}
    renderWatchlist();refresh(true);
  }
  function selectInterval(interval) {
    if(!INTERVALS[interval] || interval===state.interval)return;
    state.interval=interval;if($('mtInterval'))$('mtInterval').value=interval;
    state.selection++;state.fit=true;abortChart();clearData();savePrefs();
    for(const item of state.charts)item.chart.applyOptions({timeScale:{timeVisible:interval!=='1d'}});
    refresh(true);
  }
  async function ensureStatus() {
    if(state.status || !active())return;
    if(state.statusAbort)state.statusAbort.abort();
    const controller=new AbortController();state.statusAbort=controller;
    try{
      const response=await window.fetch('/api/status?compact=1',{method:'GET',credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{Accept:'application/json'}});
      if(!response.ok || controller.signal.aborted || !state.opened)return;
      const data=await response.json();if(controller.signal.aborted || !state.opened)return;
      // A concurrent normal dashboard refresh is newer than this initial fallback.
      if(!state.status)updateStatus(data);
    }catch(_){}finally{if(state.statusAbort===controller)state.statusAbort=null;}
  }
  function updateStatus(status) {
    if(!status || typeof status!=='object')return;
    state.status=status;
    if(state.opened){renderWatchlist();renderPosition();renderLevels();renderFills();}
  }
  function visibleFocusables() {
    const overlay=$('mtOverlay');if(!overlay)return [];
    return Array.from(overlay.querySelectorAll('button:not([disabled]),input:not([disabled]),select:not([disabled]),a[href],iframe,[tabindex="0"],summary'))
      .filter(element=>!element.hidden && element.getClientRects().length>0);
  }
  function keydown(event) {
    if(!state.opened)return;
    if(event.key==='Escape'){event.preventDefault();close();return;}
    if(event.key!=='Tab')return;
    const elements=visibleFocusables();if(!elements.length){event.preventDefault();$('mtOverlay')?.focus();return;}
    const first=elements[0],last=elements[elements.length-1],focus=document.activeElement;
    if(event.shiftKey && (focus===first || !$('mtOverlay').contains(focus))){event.preventDefault();last.focus();}
    else if(!event.shiftKey && (focus===last || !$('mtOverlay').contains(focus))){event.preventDefault();first.focus();}
  }
  function bind() {
    if(state.bound)return;state.bound=true;
    $('mtClose')?.addEventListener('click',close);
    $('mtOverlay')?.addEventListener('click',event=>{if(event.target===$('mtOverlay'))close();});
    $('mtRefresh')?.addEventListener('click',()=>refresh(true));
    $('mtSymbol')?.addEventListener('change',()=>select($('mtSymbol').value));
    $('mtInterval')?.addEventListener('change',()=>selectInterval($('mtInterval').value));
    $('mtOneMinute')?.addEventListener('click',()=>{if(!$('mtAlternative')?.hidden)selectInterval('1m');});
    for(const id of ['mtSma','mtBands','mtRsi','mtMacd'])$(id)?.addEventListener('change',()=>{savePrefs();renderCharts();});
    for(const id of ['mtSearch','mtFilter','mtSort'])$(id)?.addEventListener(id==='mtSearch'?'input':'change',renderWatchlist);
    $('mtFullscreen')?.addEventListener('click',async()=>{
      try{
        if(document.fullscreenElement){await document.exitFullscreen();}
        else if($('mtOverlay')?.requestFullscreen)await $('mtOverlay').requestFullscreen();
        else setStatus('Fullskjerm støttes ikke her. Grafen kan fortsatt brukes i overlayet.');
        resizeCharts();
      }catch(_){setStatus('Nettleseren tillot ikke fullskjerm.');}
    });
    document.addEventListener('keydown',keydown);
    document.addEventListener('visibilitychange',()=>{
      if(!state.opened)return;
      if(document.hidden){cancelTimer();cancelStatusTimer();abortChart();if(state.statusAbort)state.statusAbort.abort();if($('mtRefresh'))$('mtRefresh').disabled=!state.symbol;}
      else {ensureStatus();renderWatchlist();renderPosition();renderLevels();refresh(false);}
    });
    if(typeof window.MutationObserver==='function' && $('mtChartWorkspace')){
      state.paneObserver=new window.MutationObserver(()=>{
        if(!state.opened)return;
        if(!active()){cancelTimer();abortChart();if($('mtRefresh'))$('mtRefresh').disabled=!state.symbol;}
        else {ensureStatus();resizeCharts();if(!state.chartAbort)refresh(false);}
      });
      state.paneObserver.observe($('mtChartWorkspace'),{attributes:true,attributeFilter:['hidden']});
    }
  }
  function open(value) {
    if(!$('mtOverlay'))return;
    window.TradingMarketViews?.show('chart');
    bind();
    if(state.opened){if(value)select(value);$('mtSymbol')?.focus();return;}
    const preferred=prefs();
    state.previousFocus=document.activeElement;state.previousOverflow=document.body.style.overflow;
    state.opened=true;state.selection++;state.fit=true;$('mtOverlay').hidden=false;document.body.style.overflow='hidden';
    state.interval=preferred.interval;if($('mtInterval'))$('mtInterval').value=state.interval;
    for(const [id,key] of [['mtSma','sma'],['mtBands','bands'],['mtRsi','rsi'],['mtMacd','macd']])if($(id))$(id).checked=preferred[key];
    if($('mtRsiChart'))$('mtRsiChart').hidden=!preferred.rsi;if($('mtMacdChart'))$('mtMacdChart').hidden=!preferred.macd;
    state.symbol='';showAllView(false);clearData();
    setStatus('Velg et symbol for å hente kursgrafen.');
    setEmpty('Velg et symbol i nedtrekksmenyen for å se grafen.');
    if($('mtRefresh'))$('mtRefresh').disabled=true;
    if($('mtTradingView'))$('mtTradingView').hidden=true;
    if($('mtSymbol'))$('mtSymbol').removeAttribute('aria-invalid');
    renderWatchlist();ensureStatus();
    if(value)select(value);
    $('mtSymbol')?.focus();
  }
  function close() {
    if(!state.opened)return;
    state.opened=false;state.selection++;cancelTimer();cancelStatusTimer();abortChart();
    if(state.statusAbort){state.statusAbort.abort();state.statusAbort=null;}
    if(document.fullscreenElement===$('mtOverlay') && document.exitFullscreen)document.exitFullscreen().catch(()=>{});
    disposeCharts();state.data=null;state.bars=[];state.markers=[];
    $('mtOverlay').hidden=true;document.body.style.overflow=state.previousOverflow;
    if($('mtRefresh'))$('mtRefresh').disabled=!state.symbol;
    const restore=state.previousFocus;state.previousFocus=null;
    if(restore && document.contains(restore) && typeof restore.focus==='function')restore.focus();
  }
  window.TradingMarketTerminal={open,close,updateStatus};
  window.openMarketTerminal=open;
})();
