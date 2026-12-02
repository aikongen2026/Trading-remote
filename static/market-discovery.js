/* Read-only view of the bot's bounded IEX discovery store. Filtering this table
 * does not change the scanner, trading configuration, or order eligibility. */
(function () {
  'use strict';
  const REFRESH_MS=60000,MAX_ROWS=100,QUOTE_MAX_AGE_MS=60000;
  const SORTS=new Set(['analysis_score','change_pct','dollar_volume','volume','spread_bps','price','symbol','observed_at']);
  const EXCHANGES=new Set(['','NASDAQ','NYSE','AMEX','ARCA','BATS','NYSEARCA','TXSE']);
  const FILTER_LIMITS=Object.freeze({min_price:[0,1000000],max_price:[0,1000000],min_change:[-100,100000],max_change:[-100,100000],min_volume:[0,1e12],min_dollar_volume:[0,1e15],max_spread_bps:[0,100000]});
  const DEFAULTS=Object.freeze({q:'',exchange:'',min_price:'',max_price:'',min_change:'',max_change:'',min_volume:'',min_dollar_volume:'',max_spread_bps:'',max_age_sec:'',sort:'analysis_score',order:'desc',limit:'50'});
  const INPUTS=Object.freeze({q:'mdSearch',exchange:'mdExchange',min_price:'mdMinPrice',max_price:'mdMaxPrice',min_change:'mdMinChange',max_change:'mdMaxChange',min_volume:'mdMinVolume',min_dollar_volume:'mdMinDollarVolume',max_spread_bps:'mdMaxSpread',max_age_sec:'mdMaxAge',sort:'mdSort',order:'mdOrder',limit:'mdLimit'});
  function number(value) {
    if(!['number','string'].includes(typeof value) || String(value).trim()==='' || String(value).length>128)return null;
    const n=Number(value);return Number.isFinite(n)?n:null;
  }
  function count(value) { const n=number(value);return Number.isInteger(n) && n>=0 && n<=1000000000?n:null; }
  function query(values={},offset=0) {
    const raw={...DEFAULTS,...values},params=new URLSearchParams();
    const q=String(raw.q||'').trim().slice(0,40);if(q)params.set('q',q);
    if(!EXCHANGES.has(raw.exchange))throw new Error('invalid_exchange');
    if(raw.exchange)params.set('exchange',raw.exchange);
    for(const key of ['min_price','max_price','min_change','max_change','min_volume','min_dollar_volume','max_spread_bps']){
      if(raw[key]===undefined || raw[key]===null || String(raw[key]).trim()==='')continue;
      const value=number(raw[key]);
      if(value===null || value<FILTER_LIMITS[key][0] || value>FILTER_LIMITS[key][1])throw new Error('invalid_filter');
      params.set(key,String(value));
    }
    for(const [low,high] of [['min_price','max_price'],['min_change','max_change']]){
      if(params.has(low) && params.has(high) && Number(params.get(low))>Number(params.get(high)))throw new Error('invalid_range');
    }
    const age=String(raw.max_age_sec)===''?null:number(raw.max_age_sec),limit=number(raw.limit);
    if((String(raw.max_age_sec)!=='' && ![300,900,3600,86400].includes(age)) || ![25,50,100].includes(limit))throw new Error('invalid_filter');
    if(!SORTS.has(raw.sort) || !['asc','desc'].includes(raw.order))throw new Error('invalid_sort');
    if(age!==null)params.set('max_age_sec',String(age));params.set('sort',raw.sort);params.set('order',raw.order);params.set('limit',String(limit));
    params.set('offset',String(Math.min(12000,Math.max(0,Math.floor(number(offset)||0)))));
    return '/api/market-discovery?'+params.toString();
  }
  function rows(raw) {
    if(!Array.isArray(raw))return [];
    const out=[],seen=new Set();
    for(const row of raw.slice(0,MAX_ROWS)){
      if(!row || typeof row!=='object')continue;
      const symbol=typeof row.symbol==='string'?row.symbol.trim().toUpperCase():'';
      if(!/^[A-Z][A-Z0-9.\-]{0,14}$/.test(symbol) || seen.has(symbol))continue;
      seen.add(symbol);
      const positive=key=>{const n=number(row[key]);return n!==null && n>=0?n:null;};
      out.push({symbol,name:typeof row.name==='string'?row.name.slice(0,160):'',
        exchange:typeof row.exchange==='string'?row.exchange.slice(0,24):'',price:positive('price')>0?positive('price'):null,
        change_pct:number(row.change_pct),volume:positive('volume'),dollar_volume:positive('dollar_volume'),
        spread_bps:positive('spread_bps'),analysis_score:number(row.analysis_score),
        eligible:row.eligible===true,candidate:row.candidate===true,fresh:row.fresh===true && row.price_source==='IEX_QUOTE_MID',
        observed_at:typeof row.observed_at==='string'?row.observed_at:null,
        quote_at:row.price_source==='IEX_QUOTE_MID' && typeof row.quote_at==='string'?row.quote_at:null,
        price_source:typeof row.price_source==='string'?row.price_source.slice(0,80):''});
    }
    return out;
  }
  function fresh(row,now=Date.now()) {
    const at=Date.parse(row?.quote_at||''),age=now-at;
    return row?.fresh===true && Number.isFinite(at) && age>=0 && age<=QUOTE_MAX_AGE_MS;
  }
  if(typeof module!=='undefined' && module.exports)module.exports={query,rows,number,count,fresh,DEFAULTS,MAX_ROWS};
  if(typeof window==='undefined' || typeof document==='undefined')return;
  const $=id=>document.getElementById(id),panel=$('mdPanel'),overlay=$('mtOverlay');
  if(!panel || !overlay)return;
  const state={view:'chart',values:{...DEFAULTS},offset:0,data:null,rows:[],lastUrl:'',lastAt:0,
    request:0,controller:null,timer:null,expiryTimer:null,retryAt:0,needsRefresh:false,blocked:''};
  const formatter=new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'});
  const text=(id,value)=>{const node=$(id);if(node)node.textContent=String(value??'');};
  const pretty=(value,precision=0)=>{const n=number(value);return n===null?'Ukjent':n.toLocaleString('nb-NO',{maximumFractionDigits:precision});};
  const date=value=>{const at=Date.parse(value||'');return Number.isFinite(at)?formatter.format(new Date(at)):'Ukjent';};
  const pct=value=>{const n=number(value);return n===null?'Ukjent':(n>0?'+':'')+pretty(n,2)+' %';};
  function make(tag,className,value) {const node=document.createElement(tag);if(className)node.className=className;if(value!==undefined)node.textContent=String(value);return node;}
  function active() { return !overlay.hidden && !panel.hidden && !document.hidden; }
  function cancelTimers() {
    if(state.timer!==null){window.clearTimeout(state.timer);state.timer=null;}
    if(state.expiryTimer!==null){window.clearTimeout(state.expiryTimer);state.expiryTimer=null;}
  }
  function stop() {
    cancelTimers();state.request++;
    if(state.controller){state.controller.abort();state.controller=null;}
    if($('mdRefresh'))$('mdRefresh').disabled=false;
  }
  function status(message,error=false) {text('mdStatus',message);if($('mdStatus'))$('mdStatus').dataset.state=error?'error':'info';}
  function schedule(delay=REFRESH_MS) {
    if(state.timer!==null)window.clearTimeout(state.timer);
    state.timer=null;if(!active())return;
    state.timer=window.setTimeout(()=>{state.timer=null;load(false);},Math.max(1000,delay,state.retryAt-Date.now()));
  }
  function scheduleExpiry() {
    if(state.expiryTimer!==null)window.clearTimeout(state.expiryTimer);state.expiryTimer=null;
    if(!active())return;
    const now=Date.now(),deadlines=state.rows.filter(row=>row.fresh).map(row=>Date.parse(row.quote_at||'')+QUOTE_MAX_AGE_MS+1).filter(at=>Number.isFinite(at) && at>now);
    if(deadlines.length)state.expiryTimer=window.setTimeout(()=>{state.expiryTimer=null;renderRows();},Math.max(1,Math.min(...deadlines)-now));
  }
  function show(view) {
    if(!['chart','discovery','external'].includes(view) || (overlay.hidden && view!=='chart'))return;
    state.view=view;
    for(const [name,id] of [['chart','mtChartWorkspace'],['discovery','mdPanel'],['external','mtExternalPanel']])if($(id))$(id).hidden=name!==view;
    for(const [name,id] of [['chart','mtChartTab'],['discovery','mtDiscoveryTab'],['external','mtExternal']]){
      $(id)?.setAttribute('aria-pressed',String(name===view));
      if(id==='mtExternal')$(id)?.setAttribute('aria-expanded',String(name===view));
    }
    sync();
  }
  window.TradingMarketViews={show,current:()=>state.view};
  function renderRows() {
    const target=$('mdRows');if(!target)return;
    const output=[];
    for(const row of state.rows){
      const tr=make('tr'),heading=make('td','mdIdentity'),button=make('button','mdSymbol',row.symbol);button.type='button';
      button.title='Åpne '+row.symbol+' i botens kursgraf';button.addEventListener('click',()=>window.TradingMarketTerminal?.open(row.symbol));
      heading.append(button,make('small','',row.name));tr.append(heading);
      const price=make('td','',pretty(row.price,4)),isFresh=fresh(row);
      price.title=row.price_source==='IEX_QUOTE_MID'?'Midtpunkt mellom kjøps- og salgskurs fra IEX.':'Kurs fra botens IEX-observasjon.';
      if(!isFresh)price.append(make('small','mdOld','Eldre / ukjent kurstid'));
      tr.append(price,make('td',row.change_pct===null?'':row.change_pct>0?'pos':row.change_pct<0?'neg':'',pct(row.change_pct)),
        make('td','',pretty(row.volume)),make('td','',pretty(row.dollar_volume)),make('td','',pretty(row.spread_bps,1)),make('td','',pretty(row.analysis_score,1)));
      const label=row.candidate?(isFresh?'Ekstra kandidat':'Kandidat · eldre kurs'):row.eligible && isFresh?'Oppfyller skannekrav':isFresh?'Observasjon':'Eldre observasjon';
      tr.append(make('td',row.candidate?'mdCandidate':'',label),make('td','',row.exchange||'Ukjent'));
      const observed=make('td','mdTimes',date(row.quote_at));observed.append(make('small','','Skannet '+date(row.observed_at)));tr.append(observed);output.push(tr);
    }
    if(!output.length){const tr=make('tr'),cell=make('td','mdEmpty',state.data?'Ingen observerte symboler passer de valgte filtrene. Ny skanning kan fortsatt være under oppbygging.':'Venter på verifiserte observasjoner.');cell.colSpan=10;tr.append(cell);output.push(tr);}
    target.replaceChildren(...output);scheduleExpiry();
  }
  function renderSummary() {
    const summary=state.data?.summary||{},parts=[];
    for(const [key,label] of [['catalog_count','aksjer i katalogen'],['scanned_24h','observert siste døgn'],['eligible_count','oppfyller skannekrav'],['core_count','i kjerneuniverset'],['selected_count','ekstra kandidater']]){
      const node=make('span','mdCount');node.append(make('strong','',pretty(count(summary[key]))),make('span','',label));parts.push(node);
    }
    $('mdCounts')?.replaceChildren(...parts);
    const shadow=summary.shadow||{},shadowNotes=[];
    for(const [key,label] of [['pending','avventer måling'],['measured_15m','målt etter 15 min'],['measured_60m','målt etter 60 min'],['missed','uten tilstrekkelig oppfølging']])shadowNotes.push(pretty(count(shadow[key]))+' '+label);
    if(number(shadow.mean_return_15m_pct)!==null || number(shadow.mean_return_60m_pct)!==null)shadowNotes.push('Gjennomsnittlig kursendring: '+pct(shadow.mean_return_15m_pct)+' etter 15 min / '+pct(shadow.mean_return_60m_pct)+' etter 60 min');
    text('mdShadow',shadowNotes.join(' · '));
    const coverage=['Kilde: Alpaca IEX. Siste skanning: '+date(summary.last_scan_at)+' (Oslo).'];
    if(summary.last_catalog_at)coverage.push('Katalog oppdatert '+date(summary.last_catalog_at)+'.');
    if(summary.catalog_truncated===true)coverage.push('Katalogen er avgrenset til '+pretty(summary.catalog_count)+' symboler; flere kan finnes hos Alpaca.');
    if(count(summary.batch_size)!==null)coverage.push('Opptil '+pretty(summary.batch_size)+' symboler per pulje.');
    if(number(summary.refresh_cycle_estimate_sec)>0)coverage.push('Anslått runde gjennom katalogen: '+pretty(summary.refresh_cycle_estimate_sec/60,1)+' minutter.');
    coverage.push('Oversikten leser lagrede data; visningsfiltrene starter ikke nye markedskall.');text('mdCoverage',coverage.join(' '));
    const total=count(state.data?.total),offset=count(state.data?.offset)??state.offset;
    text('mdPageCount',state.rows.length?'Viser '+(offset+1)+'–'+(offset+state.rows.length)+' av '+pretty(total)+' treff':'0 viste av '+pretty(total)+' treff');
    if($('mdPrevious'))$('mdPrevious').disabled=offset<=0 || !!state.controller;
    if($('mdNext'))$('mdNext').disabled=state.data?.has_more!==true || !!state.controller;
  }
  function render() {renderRows();renderSummary();}
  async function load(force) {
    if(!active())return;
    if(state.controller)return;
    if(state.blocked){status(state.blocked,true);return;}
    if(Date.now()<state.retryAt){status('Oversikten venter kort før neste forsøk. Tidligere observasjoner beholder sine opprinnelige tidspunkter.',true);schedule(state.retryAt-Date.now());return;}
    const url=query(state.values,state.offset);
    if(!force && state.data && state.lastUrl===url && Date.now()-state.lastAt<REFRESH_MS){render();schedule(REFRESH_MS-(Date.now()-state.lastAt));return;}
    if(state.timer!==null){window.clearTimeout(state.timer);state.timer=null;}
    const controller=new AbortController();state.controller=controller;
    const token=++state.request,valid=()=>active() && token===state.request && !controller.signal.aborted;
    if($('mdRefresh'))$('mdRefresh').disabled=true;renderSummary();status('Leser botens lagrede markedsobservasjoner …');
    try{
      const response=await window.fetch(url,{method:'GET',credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{Accept:'application/json'}});
      if(!valid())return;
      if(response.status===401)throw new Error('unauthorized');
      let data;try{data=await response.json();}catch(_){throw new Error('unavailable');}
      if(!valid())return;
      if(!response.ok || data?.ok!==true){
        const error=new Error(typeof data?.error==='string'?data.error:'unavailable');
        const retry=number(data?.retry_after_sec??response.headers?.get?.('Retry-After'));
        error.retryMs=retry===null?REFRESH_MS:Math.min(3600000,Math.max(1000,retry*1000));throw error;
      }
      if(!Array.isArray(data.rows) || count(data.total)===null)throw new Error('invalid_response');
      state.data={...data,rows:undefined};state.rows=rows(data.rows);state.lastUrl=url;state.lastAt=Date.now();state.retryAt=0;state.needsRefresh=false;
      render();
      const scannerState=String(data.summary?.state||'').toUpperCase();
      const messages={STARTING:'Skanneren bygger opp katalog og observasjoner i små puljer.',CATALOG_READY:'Katalogen er klar. Kursobservasjoner fylles inn i små puljer når aksjemarkedet er åpent.',
        DISABLED:'Markedsskanningen er deaktivert. Tidligere observasjoner beholder sine opprinnelige tidspunkter.',
        MARKET_CLOSED:'Aksjeskanningen venter på ordinær børssesjon. Katalog og tidligere observasjoner er tilgjengelige.',
        PAUSED:'Markedsskanningen er midlertidig satt på pause. Tidligere observasjoner beholder sine opprinnelige tidspunkter.'};
      const reasons={api_budget:'Botens øvrige kurs- og handelsforespørsler har prioritet.',api_budget_unavailable:'Tilgjengelig forespørselsbudsjett kan ikke bekreftes ennå.',
        memory_pressure:'Skanneren venter på ledig minne.',storage_capacity:'Skanneren venter på tilstrekkelig lagringsplass.',other_optional_work:'En annen bakgrunnsjobb fullføres først.',
        render_resource_budget:'Skanneren venter fordi appens eksisterende ressursgrense er nådd.',
        engine_status_stale:'Skanneren venter på fersk motorstatus.',paper_only_required:'Skanningen krever PAPER-modus.',provider_rate_limited:'Dataleverandørens forespørselsgrense respekteres.',
        source_unavailable:'Alpaca-data er midlertidig utilgjengelige.'};
      const message=messages[scannerState]||'Oversikten er oppdatert fra botens lagrede IEX-observasjoner. Klikk et symbol for å åpne grafen.';
      status(message+(scannerState==='PAUSED' && reasons[data.summary?.last_error]?' '+reasons[data.summary.last_error]:''));
    }catch(error){
      if(!valid() || error?.name==='AbortError')return;
      if(['unauthorized','paper_only_required'].includes(error?.message)){
        state.data=null;state.rows=[];state.lastUrl='';state.lastAt=0;render();
        state.needsRefresh=false;state.retryAt=Infinity;
        state.blocked=error.message==='unauthorized'?'Økten er utløpt. Logg inn i appen på nytt.':'Botens marked er bare tilgjengelig i PAPER-modus.';
        status(state.blocked,true);
      }else{
        state.retryAt=Date.now()+(error.retryMs||REFRESH_MS);state.needsRefresh=true;
        renderRows();
        status('Markedsoversikten kunne ikke oppdateres. '+(state.rows.length?'Forrige lagrede oversikt vises med opprinnelige tidspunkter. ':'')+'Nytt forsøk skjer automatisk.',true);
      }
    }finally{
      if(token===state.request){state.controller=null;if($('mdRefresh'))$('mdRefresh').disabled=false;renderSummary();if(Number.isFinite(state.retryAt))schedule();}
    }
  }
  function inputValues() {const values={};for(const [key,id] of Object.entries(INPUTS))values[key]=$(id)?.value??DEFAULTS[key];return values;}
  function putValues(values) {for(const [key,id] of Object.entries(INPUTS))if($(id))$(id).value=String(values[key]??DEFAULTS[key]);}
  function apply() {
    const values=inputValues();
    try{query(values,0);}catch(error){status(error.message==='invalid_range'?'Fra-verdien må være mindre enn eller lik til-verdien. Filtrene er ikke endret.':'Kontroller filterverdiene. Filtrene er ikke endret.',true);return;}
    stop();state.values=values;state.offset=0;state.data=null;state.rows=[];state.lastUrl='';state.lastAt=0;render();load(true);
  }
  function page(direction) {
    if(state.controller || !state.data || (direction>0 && !state.data.has_more))return;
    state.offset=Math.max(0,(count(state.data.offset)??state.offset)+direction*Number(state.values.limit));load(true);
  }
  function sync() {
    if(!active()){stop();return;}
    load(false);
  }
  putValues(DEFAULTS);
  for(const [id,view] of [['mtChartTab','chart'],['mtDiscoveryTab','discovery'],['mtExternal','external']])$(id)?.addEventListener('click',()=>show(view));
  $('mdFilters')?.addEventListener('submit',event=>{event.preventDefault();apply();});
  for(const id of ['mdSort','mdOrder','mdLimit'])$(id)?.addEventListener('change',apply);
  $('mdReset')?.addEventListener('click',()=>{putValues(DEFAULTS);apply();});
  $('mdRefresh')?.addEventListener('click',()=>load(true));
  $('mdPrevious')?.addEventListener('click',()=>page(-1));$('mdNext')?.addEventListener('click',()=>page(1));
  document.addEventListener('visibilitychange',sync);
  if(typeof window.MutationObserver==='function'){
    const observer=new window.MutationObserver(()=>{if(overlay.hidden && state.view!=='chart')show('chart');else sync();});
    observer.observe(overlay,{attributes:true,attributeFilter:['hidden']});observer.observe(panel,{attributes:true,attributeFilter:['hidden']});
  }
  show('chart');
})();
