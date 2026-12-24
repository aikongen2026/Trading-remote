/* Read-only display of broker-backed profit/loss; signals never become P/L. */
(function () {
  'use strict';
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  }[c]));
  function amount(value) {
    if ((typeof value !== 'number' && typeof value !== 'string') || String(value).trim()==='') return null;
    const n=Number(value);
    return Number.isFinite(n)?n:null;
  }
  function money(value) {
    const n=amount(value);
    if(n===null)return 'Ukjent';
    const sign=n>0?'+':n<0?'−':'';
    if(n!==0 && Math.abs(n)<0.005)return sign+'<0,01 USD';
    return sign+Math.abs(n).toLocaleString('nb-NO',{minimumFractionDigits:2,maximumFractionDigits:2})+' USD';
  }
  function percent(value) {
    const n=amount(value);
    if(n===null)return '';
    const p=n*100, sign=p>0?'+':p<0?'−':'';
    if(p!==0 && Math.abs(p)<0.005)return sign+'<0,01 %';
    return sign+Math.abs(p).toLocaleString('nb-NO',{minimumFractionDigits:2,maximumFractionDigits:2})+' %';
  }
  function timestamp(value) {
    if(!value)return '';
    const d=new Date(value);
    return Number.isFinite(d.getTime())?d.toLocaleString('nb-NO',{timeZone:'Europe/Oslo',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}):'';
  }
  function color(value) {
    const n=amount(value);
    return n===null?'symbolPnlUnknown':n>0?'pos':n<0?'neg':'symbolPnlZero';
  }
  function freshness(value, now, maxAgeSeconds) {
    const at=typeof value==='string' && /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/.test(value)?Date.parse(value):NaN;
    if(!Number.isFinite(at) || !Number.isFinite(now) || at>now)return 'UNAVAILABLE';
    return now-at>maxAgeSeconds*1000?'STALE':'OK';
  }
  function hasResult(row) {
    const r=row && typeof row==='object'?row:{}, p=r.pnl||{};
    const qty=amount(r.pos_qty), count=amount(p.closed_count);
    return (qty!==null && qty!==0) || (count!==null && count>0)
      || ['OK','INCOMPLETE'].includes(p.realized_state) || p.open_state==='OK';
  }
  function sortedSymbols(symbols) {
    const rows=symbols && typeof symbols==='object'?symbols:{};
    const exitAt=row=>{const n=Date.parse(row?.pnl?.last_exit_at||'');return Number.isFinite(n)?n:0};
    return Object.keys(rows).sort((a,b)=>{
      const x=rows[a]||{}, y=rows[b]||{};
      return Number(hasResult(y))-Number(hasResult(x))
        || exitAt(y)-exitAt(x)
        || Number((amount(y.pos_qty)||0)!==0)-Number((amount(x.pos_qty)||0)!==0)
        || (x.market==='CRYPTO'?0:1)-(y.market==='CRYPTO'?0:1)
        || a.localeCompare(b);
    });
  }
  function model(pnl, now=Date.now()) {
    const p=pnl && typeof pnl==='object'?pnl:{};
    const days=Number.isInteger(p.window_days) && p.window_days>0 && p.window_days<=365?p.window_days:7;
    let realizedState=String(p.realized_state||'UNAVAILABLE').toUpperCase();
    let openState=String(p.open_state||'UNAVAILABLE').toUpperCase();
    if(['OK','NO_CLOSED_TRADES'].includes(realizedState)){
      const age=freshness(p.realized_asof,now,660);
      if(age!=='OK')realizedState=age;
    }
    if(['OK','FLAT'].includes(openState)){
      const oma=Number.isFinite(p.open_max_age_sec)&&p.open_max_age_sec>=30&&p.open_max_age_sec<=300?p.open_max_age_sec:30;
      const age=freshness(p.open_asof,now,oma);
      if(age!=='OK')openState=age;
    }
    const realizedAmount=realizedState==='OK'?amount(p.realized_gross_usd):null;
    const openAmount=openState==='OK'?amount(p.unrealized_usd):null;
    const realized={label:'Realisert '+days+' d',value:realizedAmount, text:money(realizedAmount),className:color(realizedAmount),
      detail:'Bruttoresultat på Alpaca-kontoen fra utførte handler de siste '+days+' dagene, inkludert manuelle handler. FIFO: eldste kjøp kobles mot salgene. Gebyrer er ikke trukket fra.'};
    const closedCount=amount(p.closed_count);
    realized.caption=realizedAmount===null?'':(realizedAmount>0?'Gevinst':realizedAmount<0?'Tap':'I null');
    if(closedCount!==null && Number.isInteger(closedCount) && closedCount>0 && ['OK','INCOMPLETE'].includes(realizedState)){
      realized.caption+=(realized.caption?' · ':'')+closedCount+' avslutning'+(closedCount===1?'':'er');
      realized.detail+=' '+closedCount+' utførelser lukket beholdning; én ordre kan ha flere delutførelser.';
    }
    if(realizedState==='NO_CLOSED_TRADES')realized.text='Ingen avsluttede';
    else if(realizedState==='PENDING'){
      realized.text='Venter på historikk';
      realized.detail='Venter på at utførte handler og posisjoner er avstemt.';
    }
    else if(realizedState==='STALE'){
      realized.text='Utdatert';
      realized.detail='Handelshistorikken er for gammel til å vise et oppdatert resultat for de siste sju dagene.';
    }
    else if(realizedState==='INCOMPLETE'){
      realized.text='Ufullstendig';
      realized.detail='Samlet resultat kan ikke beregnes fra det verifiserte handelsgrunnlaget.';
      const reasons={UNALLOCATED_CRYPTO_FEE:'Ufordelt kryptogebyr eller manglende meglerklassifisering.',
        MISSING_OPENING_COST_BASIS:'Inngangsgrunnlag mangler.',QUANTITY_OR_BASIS_ADJUSTMENT:'Beholdningsjustering må avklares.',
        EXECUTION_CORRECTION_UNRESOLVED:'Handelskorreksjon må avklares.',AMBIGUOUS_FILL_ORDER:'Rekkefølgen er uklar.',
        INVALID_FILL:'Ugyldig utførelse.',SHORT_BASIS_UNSUPPORTED:'Short-grunnlaget kan ikke avstemmes.',
        CONFLICTING_FILL_ID:'Motstridende utførelser.',UNSUPPORTED_INSTRUMENT_OR_CURRENCY:'Instrument eller valuta støttes ikke.'};
      const details=String(p.realized_reason||'').split(',').map(code=>Object.hasOwn(reasons,code)?reasons[code]:null).filter(Boolean);
      if(details.length)realized.detail+=' '+details.join(' ');
      realized.detail+=' Et delresultat vises ikke som samlet gevinst eller tap.';
    }else if(realizedAmount===null)realized.detail='Avventer verifisert handelshistorikk. Ingen gevinst eller tap er beregnet fra kjøps- og salgssignaler.';
    const realizedAt=timestamp(p.realized_asof);
    if(realizedAt)realized.detail+=' Historikk kontrollert '+realizedAt+' (norsk tid).';
    const open={label:'Åpen',value:openAmount,text:money(openAmount),className:color(openAmount),
      detail:'Urealisert gevinst eller tap på posisjonen som fortsatt er åpen, rapportert av Alpaca.'};
    open.caption=openAmount===null?'':amount(p.unrealized_pct)===null?'Urealisert':percent(p.unrealized_pct)+' · urealisert';
    if(openState==='FLAT'){
      open.text='Ingen posisjon';
      open.detail='Ingen åpen posisjon i siste bekreftede meglersnapshot.';
    }else if(openState==='STALE'){
      open.text='Utdatert';
      open.detail='Meglerdataene er ikke ferske nok til å vise et løpende resultat.';
    }else if(openAmount===null)open.detail='Åpent resultat er ikke tilgjengelig fra megleren.';
    else if(amount(p.unrealized_pct)!==null)open.detail+=' Avkastning på åpen posisjon: '+percent(p.unrealized_pct)+'.';
    const openAt=timestamp(p.open_asof);
    if(openAt)open.detail+=' Meglersnapshot '+openAt+' (norsk tid).';
    return {realized,open};
  }
  function render(pnl, now) {
    const m=model(pnl,now);
    return '<div class="symbolPnl">'+[m.realized,m.open].map(row=>
      '<div class="symbolPnlLine" title="'+escapeHtml(row.detail)+'"><span class="symbolPnlLabel">'+escapeHtml(row.label)+'</span><span class="symbolPnlValue"><strong class="'+row.className+'">'+escapeHtml(row.text)+'</strong>'+(row.caption?'<small class="symbolPnlDetail">'+escapeHtml(row.caption)+'</small>':'')+'</span></div>'
    ).join('')+'</div>';
  }
  function status(meta, now=Date.now()) {
    const m=meta && typeof meta==='object'?meta:{}, at=timestamp(m.asof);
    let state=String(m.status||'PENDING').toUpperCase();
    if(state==='OK')state=freshness(m.asof,now,660);
    const partial=state==='OK'&&(m.reconciliation_state==='INCOMPLETE'||Boolean(m.reason)
      ||[m.incomplete_rows,m.report_incomplete_rows,m.history_rows_omitted].some(n=>Number.isInteger(n)&&n>0));
    const label=state==='OK'?(partial?'Handelshistorikk hentet – regnskap ufullstendig':'Handelshistorikk avstemt'):state==='STALE'?'Handelshistorikk utdatert':state==='UNAVAILABLE'?'Handelshistorikk utilgjengelig':'Avventer avstemming av utførte handler';
    const closed=amount(m.realized_value_rows), opened=amount(m.open_value_rows), incomplete=amount(m.incomplete_rows);
    const counts=[];
    if(state==='OK' && closed!==null)counts.push(closed+' symboler med beregnet salgsresultat');
    if(opened!==null)counts.push(opened+' med åpent resultat');
    const allIncomplete=amount(m.report_incomplete_rows);
    const missing=Math.max(incomplete??0,allIncomplete??0);
    if(state==='OK' && missing>0)counts.push(missing+' med ufullstendig grunnlag');
    const omitted=amount(m.history_rows_omitted);
    if(state==='OK' && omitted>0)counts.push(omitted+' historikkrader utelatt');
    return label+(at?' · datagrunnlag '+at+' (norsk tid)':'')+(counts.length?' · '+counts.join(' · '):'')+'. Historikken oppdateres omtrent hvert femte minutt.';
  }
  const api={render,model,money,percent,amount,status,hasResult,sortedSymbols};
  if(typeof module!=='undefined' && module.exports)module.exports=api;
  else window.TradingSymbolPnl=api;
})();
