/* Read-only world analysis. Missing evidence never becomes a positive signal. */
(function () {
  'use strict';
  const sourceNames = {
    alpaca_news: 'Alpaca nyhetsstrøm', alpaca_news_rest: 'Alpaca nyhetsoppslag',
    gdelt: 'GDELT', sec: 'SEC selskapsmeldinger', treasury: 'US Treasury',
    fed: 'Federal Reserve – renter', fed_all: 'Federal Reserve', fed_speeches: 'Fed – taler',
    bls: 'BLS arbeidsmarked', eia: 'EIA energi', ecb: 'ECB', ecb_world: 'ECB nyheter',
    norges_bank: 'Norges Bank', boe: 'Bank of England', rba: 'Reserve Bank of Australia',
    statcan: 'Statistics Canada', noaa: 'NOAA', usgs: 'USGS',
    guardian_world: 'The Guardian – verden', guardian_business: 'The Guardian – økonomi',
    dw_world: 'DW – verden', cnbc_world: 'CNBC – verden', cnbc_top: 'CNBC – økonomi',
    stock_stream: 'Aksjekurser', crypto_stream: 'Kryptokurser', crypto_analysis: 'Kryptoanalyse',
    daily_factors: 'Daglige markedsfaktorer', market_regime: 'Markedsregime', market_context_sip: 'Markedsfond – forsinket SIP',
    bls_calendar: 'BLS kalender', eia_calendar: 'EIA kalender', fomc_calendar: 'FOMC kalender'
  };
  const sectorNames = {ENERGY:'Energi', TECH:'Teknologi', BANKS:'Bank', AIRLINES:'Flyselskaper',
    DEFENSE:'Forsvar', MATERIALS:'Råvarer og materialer', CONSUMER_DISCRETIONARY:'Syklisk forbruk',
    RATES:'Lange renter / obligasjoner', GOLD:'Gull'};
  const kindNames = {context:'Bakgrunn', deescalation:'Nedtrapping', escalation:'Konflikt',
    supply_disruption:'Tilbudsforstyrrelse', supply_cut:'Produksjonskutt', demand_down:'Svakere etterspørsel',
    demand_up:'Sterkere etterspørsel', oil_supply_cut:'Produksjonskutt', oil_supply_up:'Økt oljetilbud',
    oil_demand_down:'Svakere oljeetterspørsel', refinery_disruption:'Raffineri / drivstoff',
    inflation:'Inflasjon', rate_hike:'Renteøkning', rate_cut:'Rentekutt', tariffs:'Handel og toll',
    bank_stress:'Bankuro', crypto_hack:'Kryptosikkerhet', crypto_adoption:'Kryptoadopsjon',
    supply_increase:'Økt tilbud', supply_decrease:'Redusert tilbud', refining_disruption:'Raffineri / drivstoff',
    demand_increase:'Økt etterspørsel', demand_decrease:'Svakere etterspørsel', easing:'Lavere renter',
    tightening:'Strammere pengepolitikk', trade_restriction:'Handelsbegrensning', defense_spending:'Forsvarsutgifter', crypto_risk:'Kryptorisiko'};
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const numeric = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
  const percent = value => numeric(value) ? (Number(value)>0?'+':'')+(Number(value)*100).toFixed(2)+' %' : 'Utilgjengelig';
  function localTime(value) {
    if (!value) return 'Ikke registrert';
    if (/^\d{4}-\d{2}-\d{2}$/.test(String(value))) return value+' (tid ikke oppgitt)';
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return 'Ukjent tidspunkt';
    return date.toLocaleString('nb-NO',{timeZone:'Europe/Oslo',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'});
  }
  function elapsed(value, now) {
    const stamp = new Date(value || '').getTime();
    if (!Number.isFinite(stamp) || stamp > now+120000) return null;
    return Math.max(0, (now-stamp)/1000);
  }
  function cryptoQuoteFresh(row, now) {
    if (!row || row.fresh!==true) return false;
    const at=Date.parse(row.quote_asof);
    const explicit=Object.prototype.hasOwnProperty.call(row,'quote_fresh_limit_sec');
    const limit=explicit?row.quote_fresh_limit_sec:30;
    if (typeof limit!=='number'||!Number.isFinite(limit)||limit<=0||!Number.isFinite(at)) return false;
    const age=(now-at)/1000;
    return age>=(explicit?-2:0)&&age<=limit;
  }
  function cryptoReturnFresh(row, now) {
    const age=elapsed(row.return_asof,now);
    return row.return_state==='OK'&&age!==null&&age<=120&&Date.parse(row.return_asof)<=now;
  }
  function ageText(seconds) {
    if (seconds == null) return 'alder ukjent';
    if (seconds < 60) return 'under ett minutt';
    if (seconds < 3600) return Math.floor(seconds/60)+' min';
    return (seconds/3600).toFixed(1)+' t';
  }
  function usWeekend(now) {
    const day=new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',weekday:'short'}).format(new Date(now));
    return day==='Sat'||day==='Sun';
  }
  function sourceDescription(key, raw, diagnostics, now=Date.now()) {
    const d = diagnostics || {}, status = String(raw || 'UNKNOWN'), state = String(d.state || '');
    let level='unknown', label='Venter på kontroll';
    if (/CONTACT_REQUIRED|CONFIG_REQUIRED|CONFIGURATION_REQUIRED/.test(status+' '+state)) {
      level='warn'; label='Mangler kontaktoppsett – må konfigureres';
    } else if (/^RETRYING/.test(status) || state==='RETRYING') {
      // One timeout right after a recent success: a blip, retried automatically.
      level='neutral'; label='Ett tidsavbrudd – nytt forsøk planlagt (siste innhenting lyktes nylig)';
    } else if (key==='market_context_sip' && status==='DEGRADED:NO_CONTEXT_BARS' && state==='EMPTY' &&
               Number(d.http_status)===200 && !d.error && usWeekend(now)) {
      level='neutral'; label='Ingen forsinkede markedsdata i helgen (normalt)';
    } else if (/DEGRADED|ERR|FAILED|UNAVAILABLE/.test(status+' '+state)) {
      level='warn';
      const coverage=status.match(/QUOTE_COVERAGE:(\d+)\/(\d+)/);
      const quiet=Array.isArray(d.stale_symbols)&&d.stale_symbols.length?' ('+d.stale_symbols.join(', ')+')':'';
      if (coverage&&Number(coverage[2])-Number(coverage[1])===1) {
        // Alpaca sends a crypto quote only when the price changes, so one
        // quiet coin often has no quote in the last 30 s. Normal, not a fault.
        level='neutral'; label='Ferske kurser: '+coverage[1]+' av '+coverage[2]+' – én rolig mynt uten ny kurs siste 30 sek'+quiet+' (normalt)';
      }
      else if (coverage) label='Ferske kurser: '+coverage[1]+' av '+coverage[2]+' – delvis dekning'+quiet;
      else if (Number(d.http_status)===403 || /(?:^|:)403(?:$|:)/.test(status)) label='Tilgang avvist (403)';
      else if (Number(d.http_status)===429 || /(?:^|:)429(?:$|:)/.test(status)) label='Kvotegrense (429) – venter';
      else if (/Timeout/.test(status+' '+d.error)) label='Kilden svarte ikke i tide';
      else if (d.error_code) label=/BUDGET/.test(d.error_code)?'Svar overskred ressursgrensen':'Kildeformat eller innhold ikke godkjent';
      else label=d.http_status?'Kilden svarte HTTP '+d.http_status:'Kilde utilgjengelig';
    } else if (/^OK_DELAYED/.test(status)) {
      level='ok'; label='Historiske SIP-data hentet (forsinket)';
    } else if (d.publication_precision==='DATE' && numeric(d.fresh_items) && Number(d.fresh_items)===0) {
      level='neutral'; label='Kontrollert – ingen meldinger siste to kalenderdager';
    } else if (state==='NO_RECENT_ITEMS') {
      level='neutral'; label='Svar mottatt – ingen ferske saker';
    } else if (state==='EMPTY') {
      level='neutral'; label='Gyldig svar uten daterte saker';
    } else if (state==='UNCHANGED' || d.cached) {
      level='ok'; label='Kontrollert – uendret innhold';
    } else if (/CONNECTED/.test(status)) {
      level='ok'; label='Strøm tilkoblet';
    } else if (/^OK|REST_OK/.test(status) || state==='OK') {
      level='ok'; label='Siste innhenting lyktes';
    }
    return {key, name:sourceNames[key]||key, raw:status, diagnostics:d, level, label};
  }
  function model(intelligence, now=Date.now()) {
    const ii=intelligence||{}, w=ii.world||{}, coverage=w.coverage||{};
    const health={...(w.source_health||{}),...(ii.source_health||{})};
    const diagnostics={...(w.source_diagnostics||{}),...(ii.source_diagnostics||{})};
    // Render the coverage and cards from the same timestamp and limits.
    // Preserve other provider error states and never turn a rejected quote fresh.
    const crypto=w.crypto||{}, rows=Object.values(crypto.market||{}), total=crypto.configured_count;
    if (Number.isInteger(total)&&total>0&&rows.length>0&&rows.length<=total&&
        /^(OK|DEGRADED:(QUOTE|BAR)_COVERAGE:\d+\/\d+)$/.test(String(health.crypto_analysis||''))) {
      const fresh=rows.filter(row=>cryptoQuoteFresh(row,now)).length;
      const names=Object.entries(crypto.market||{}).filter(([,row])=>!cryptoQuoteFresh(row,now))
        .map(([sym])=>String(sym).replace(/\/?USD$/,'')).slice(0,7);
      diagnostics.crypto_analysis={...(diagnostics.crypto_analysis||{}),stale_symbols:names};
      const complete=rows.filter(row=>cryptoReturnFresh(row,now)).length;
      health.crypto_analysis=fresh!==total?'DEGRADED:QUOTE_COVERAGE:'+fresh+'/'+total:
        complete!==total?'DEGRADED:BAR_COVERAGE:'+complete+'/'+total:'OK';
    }
    const sources=Object.keys({...health,...diagnostics}).sort().map(key=>sourceDescription(key,health[key],diagnostics[key],now));
    const age=elapsed(w.asof,now), interval=Number(w.interval_sec)||600;
    const stale=age===null || age>Math.max(interval*1.5,900);
    const events=Array.isArray(w.events)?w.events.slice(0,12):[];
    const relevant=coverage.relevant_events ?? events.filter(e=>e.kind!=='context'&&!e.url_conflict).length;
    const issues=sources.filter(s=>s.level==='warn');
    return {w,coverage,events,relevant,sources,issues,age,stale,interval,now};
  }
  function link(url,label) {
    try { const u=new URL(url); if (u.protocol==='https:'||u.protocol==='http:') return '<a href="'+esc(u.href)+'" target="_blank" rel="noopener noreferrer">'+esc(label)+'</a>'; } catch (_) {}
    return '';
  }
  function periodLabel(row) {
    const window=row.reaction_window||row.return_window||{};
    if (numeric(window.minutes) && Number(window.minutes)>0) return Number(window.minutes).toFixed(0)+' min';
    if (typeof row.reaction_period==='object' && numeric(row.reaction_period?.minutes)) return Number(row.reaction_period.minutes).toFixed(0)+' min';
    return 'siste tilgjengelige 5-minuttersbarer';
  }
  function marketReading(w,symbol,row,value,now) {
    const context=w.market_context?.rows?.[symbol];
    if (context && numeric(context.return)) {
      const age=elapsed(context.asof,now);
      if (age!==null && Date.parse(context.asof)<=now) {
        const label=context.state==='CURRENT' && age<=900?'Siste målte '+String(context.feed||'').toUpperCase():
          context.state==='SIP_DELAYED' && age<=2700?'SIP – forsinket markedsinfo (ikke ordrekurs)':
          'Siste målte – utdatert ('+String(context.feed||'').toUpperCase()+')';
        return {value:context.return,label,asof:context.asof,period:periodLabel({return_window:context.window})};
      }
    }
    const asof=row.market_asof||row.asof;
    const age=elapsed(asof,now);
    const fresh=numeric(value)&&age!==null&&age<=900&&Date.parse(asof)<=now;
    return {value:fresh?value:null,label:fresh?'Siste målte kurs':'Mangler ferskt kursgrunnlag',asof,period:periodLabel(row)};
  }
  function evidenceLabel(event) {
    if (event.url_conflict || event.evidence_status==='URL_CONFLICT') return 'Motstridende kildelenke – utelatt fra signal';
    if (event.corroborated) return 'Flere opphav – ikke en garanti for riktighet';
    if (Number(event.primary_sources)>0 || Number(event.source_types?.OFFICIAL_PRIMARY)>0) return 'Primærkilde – én kilde';
    return 'Én kilde – ikke uavhengig bekreftet';
  }
  function render(intelligence, doc, now) {
    doc=doc || document;
    const m=model(intelligence,now), w=m.w;
    const set=(id,content,html=false)=>{const el=doc.getElementById(id);if(el)el[html?'innerHTML':'textContent']=content;};
    const status=doc.getElementById('worldStatus');
    const mc=w.market_context?.coverage;
    const marketCoverage=mc?' Markedsfond: '+mc.current+' aktuelle, '+mc.delayed+' forsinket, '+mc.historical+' utdaterte, '+mc.missing+' mangler.':'';
    if (status) status.className='worldNotice '+(m.stale?'worldWarn':(m.issues.length||w.market_fresh===false||(mc&&(mc.delayed||mc.historical||mc.missing)))?'worldPartial':'');
    set('worldStatus',(m.stale?'Analysen venter eller er forsinket. ':'Siste analyse ')+localTime(w.asof)+
      ' · '+ageText(m.age)+' siden · planlagt hvert '+Math.round(m.interval/60)+' minutt. Tidspunkter vises i norsk tid.'+(w.market_fresh===false?' Markedskurser er utdaterte eller ufullstendige. Nyhetsinnhenting og kursdekning kontrolleres separat.':'')+marketCoverage);
    const confirmed=m.coverage.corroborated_events ?? m.events.filter(e=>e.corroborated).length;
    set('worldCoverage','<div class="worldMetric"><span>Relevante hendelser</span><b>'+esc(m.relevant)+'</b></div>'+
      '<div class="worldMetric"><span>Hendelser med flere opphav</span><b>'+esc(confirmed)+'</b></div>'+
      '<div class="worldMetric"><span>Kilder med feil / oppsettbehov</span><b>'+m.issues.length+'</b></div>',true);
    set('worldExplanation',m.relevant===0?'Ingen relevante verdenshendelser i det mottatte grunnlaget fra siste 24 timer. Sektorscore 0 betyr manglende retningsgrunnlag, og sier ikke at markedet er risikofritt.':
      'Hendelser fra siste 24 timer. Nyhetsscoren viser en vurdert retning. Kursendringen viser hva sektorens fond faktisk har gjort i perioden. De kan peke hver sin vei; samvariasjon beviser ikke årsak.');
    const sectors=Object.entries(w.sectors||{}).map(([key,row])=>{
      const n=Number(row.evidence_events)||0;
      const evidence=String(row.evidence_status||'');
      const note=(!n && (evidence==='NO_EVENT_EVIDENCE'||Number(row.hypothesis)===0))?'Ingen retningsgrunnlag':row.benchmark_scope==='BROAD_INDUSTRIAL_PROXY'?'Bredt industrifond – bekrefter ikke denne sektoren':row.reaction_confirmed?'Retning samsvarer med kursen':'Avventer samsvar / mer belegg';
      const read=marketReading(w,row.benchmark,row,row.reaction,m.now);
      return '<article class="worldSector"><h4>'+esc(sectorNames[key]||key)+'</h4><div class="worldSectorNumbers"><span>Nyhetsscore <b>'+esc(row.hypothesis??'Ukjent')+'</b></span><span>Kurs <b class="'+(Number(read.value)>0?'worldPositive':Number(read.value)<0?'worldNegative':'')+'">'+esc(percent(read.value))+'</b></span></div><p>'+esc(note)+'</p><small>'+esc(read.label)+' · '+esc(row.benchmark||'')+' · '+esc(read.period)+' · til '+esc(localTime(read.asof))+'</small></article>';
    });
    set('worldSectors',sectors.join('')||'<p>Venter på sektorgrunnlag.</p>',true);
    set('worldEvents',m.events.map(e=>{
      const articles=Array.isArray(e.source_articles)?e.source_articles:[];
      const links=e.url_conflict?'':articles.length?articles.slice(0,3).map(a=>link(a.url,a.publisher||a.origin||a.source||'Kilde')).filter(Boolean).join(' · '):link(e.url,'Åpne kilden');
      return '<article class="worldEvent"><div class="worldEventMeta">'+esc(kindNames[e.kind]||e.kind||'Bakgrunn')+' · '+esc(localTime(e.published_at))+'</div><h4>'+esc(e.headline)+'</h4><p>'+esc(evidenceLabel(e))+' · '+esc(e.independent_sources??1)+' opphav</p><div>'+links+'</div></article>';
    }).join('')||'<p>Ingen ferske hendelser med gyldig publiseringstid er tilgjengelige.</p>',true);
    set('worldSources',m.sources.map(s=>{
      const d=s.diagnostics;
      const windowLabel=numeric(d.fresh_window_days)?d.fresh_window_days+' kalenderdager':(d.fresh_window_hours??48)+' t';
      let counts=d.kind==='CALENDAR'?(d.calendar_events??'?')+' kalenderhendelser':
        d.kind==='MARKET_CONTEXT'?(d.covered_symbols??'?')+' av '+(d.requested_symbols??'?')+' fond med målte perioder':
        d.kind==='LIVE_DATA'?(d.covered_symbols??'?')+' av '+(d.requested_symbols??'?')+' symboler med data':
        numeric(d.fetched_items)?d.fetched_items+' lest / '+(d.fresh_items??'?')+' innen '+windowLabel+' / '+(d.accepted_items??0)+' nye':'Antall ikke rapportert';
      return '<div class="worldSource"><div><strong>'+esc(s.name)+'</strong><span class="worldSourceState '+(s.level==='warn'?'worldNegative':'')+'">'+esc(s.label)+'</span></div><div>'+esc(counts)+'<br><small>Sist lyktes: '+esc(localTime(d.last_success_at))+(d.kind==='CALENDAR'?' · neste hendelse: '+esc(localTime(d.next_event_at)):d.kind==='MARKET_CONTEXT'||d.kind==='LIVE_DATA'?'':' · nyeste sak: '+esc(localTime(d.latest_published_at)))+'</small>'+(d.next_retry_at?'<br><small>Neste forsøk tidligst '+esc(localTime(d.next_retry_at))+'</small>':'')+'<details class="worldRaw"><summary>Teknisk status</summary>'+esc(s.raw)+(d.error_code?' · '+esc(d.error_code):'')+(d.transport?' · '+esc(d.transport):'')+'</details></div></div>';
    }).join(''),true);
    set('worldSourceSummary','Kildestatus · '+m.sources.length+' datakilder · '+m.issues.length+' trenger oppfølging');
    set('worldProxies',Object.entries(w.proxies||{}).map(([symbol,p])=>{
      const read=marketReading(w,symbol,p,p.return,m.now);
      return '<div class="worldProxy"><strong>'+esc(symbol)+' · '+esc(p.underlying)+'</strong><b>'+esc(percent(read.value))+'</b><small>'+esc(read.label)+' · '+esc(read.period)+' · '+esc(localTime(read.asof))+'</small><small>ETF · '+esc(p.data_label)+'</small></div>';
    }).join(''),true);
    const crypto=w.crypto||{}, cryptoRows=Object.entries(crypto.market||{});
    const configured=numeric(crypto.configured_count)?Number(crypto.configured_count):null;
    const countLabel=configured===null?cryptoRows.length+' vist':cryptoRows.length+' av '+configured+' konfigurerte';
    const cards=cryptoRows.map(([s,row])=>{
      const quoteFresh=cryptoQuoteFresh(row,m.now), returnFresh=cryptoReturnFresh(row,m.now);
      const value=returnFresh?percent(row.return_15m):'Utilgjengelig';
      const reason=returnFresh?'15 min sluttkurs · '+localTime(row.return_asof):
        row.return_state==='OK'?'Utdatert 15-minuttersgrunnlag':'Mangler minuttbarer ('+(numeric(row.completed_bars)?Number(row.completed_bars):0)+'/16)';
      return '<div class="worldProxy"><strong>'+esc(s)+'</strong><b>'+esc(value)+' / 15 min</b><small>'+esc(reason)+'</small><small>'+(quoteFresh?'Fersk kurs':'Utdatert eller ukjent kurs')+' · spread '+(quoteFresh&&numeric(row.spread_bps)?Number(row.spread_bps).toFixed(1):'ukjent')+' bp · '+esc(localTime(row.quote_asof))+' · '+esc(row.quote_source==='ENGINE_CACHE'?'Handelsmotorens kurscache':row.quote_source==='STREAM'?'Strøm':'Kilde ukjent')+'</small></div>';
    }).join('');
    set('worldCrypto','<p>'+esc(countLabel)+' kryptopar · kursanalyse, ikke kjøpssignal.</p>'+(cards||'<p>Venter på kryptodata.</p>'),true);
    const discovery=w.crypto_discovery||{};
    const full=discovery.full_catalog||{};
    const discoveryRows=Array.isArray(discovery.rows)?discovery.rows.slice(0,64):[];
    const discoveryAge=elapsed(discovery.asof,m.now);
    const discoveryFresh=discoveryAge!==null && discoveryAge<=Number(discovery.interval_sec||1800)+120 && Date.parse(discovery.asof)<=m.now;
    const observedNum=(n,places=1)=>numeric(n)?Number(n).toFixed(places):'Ukjent';
    const discoveryState={RESEARCH_ELIGIBLE:'Forskningskandidat',LOW_TRADE_ACTIVITY:'Lav faktisk handelsaktivitet',
      WIDE_SPREAD:'Bred spread',TRADE_EVIDENCE_UNKNOWN:'Ukjent handelsvolum eller antall',MISSING_BARS:'Ufullstendig kursgrunnlag',MISSING_QUOTE:'Mangler fersk quote ved observasjon',STABLECOIN_CONTEXT:'Stablecoin – separat kontekst'};
    const paired=discovery.paired_results||{};
    const policies=['trend','range_reversal','recovery','multihorizon'];
    const pairedText=policies.map(p=>{const wide=paired[p]||{},core=paired['core_'+p]||{};return '<small>'+esc(p)+' · utvidet: '+esc(observedNum(wide.mean_net_bps))+' bp ('+esc(wide.measured??0)+') · dagens univers: '+esc(observedNum(core.mean_net_bps))+' bp ('+esc(core.measured??0)+')</small>';}).join('<br>');
    const allRows=Array.isArray(full.rows)?full.rows.slice(0,256):[];
    const allContext=allRows.length?'<p><strong>'+esc(full.catalog_count)+' kryptopar totalt</strong> · '+esc(full.usd_count)+' USD-par · '+esc(full.cross_count)+' valutakryss · '+esc(full.quote_attempted_count)+' kursforespurt · '+esc(full.fresh_quotes)+' ferske ved observasjon · '+esc(full.complete_bars)+' komplette kursvinduer. '+esc(localTime(full.asof))+' · '+esc(full.state)+(full.restored_from_archive===true?' · Gjenopprettet arkivobservasjon – ikke ny skanning':'')+'</p>'+
      '<details><summary>Alle kryptopar – separat analyse uten ordreautoritet</summary>'+allRows.map(r=>'<div class="worldProxy"><strong>'+esc(r.symbol)+'</strong><small>Spread ved observasjon '+esc(observedNum(r.quote?.spread_bps))+' bp · 15 min '+esc(observedNum(r.return_15m_bps))+' bp</small><small>60 min: '+esc(observedNum(r.trades_60m,0))+' handler · '+esc(observedNum(r.turnover_quote_60m,2))+' '+esc(r.quote_currency)+' omsatt</small></div>').join('')+'</details>':'';
    const deferredStates=['RESOURCE_DEFERRED','ARCHIVE_DEFERRED'];
    const isDeferred=deferredStates.some(k=>String(discovery.state||'').startsWith(k))||String(discovery.state||'').startsWith('DEFERRED');
    const discoveryStateText=isDeferred?'Satt på pause for å spare ressurser (minne, disk eller datatrafikk). Forskningen går automatisk videre når det er ledig kapasitet. Dette påvirker ikke handel.':
      (discovery.state?'Status: '+discovery.state:'Venter på første skanning.');
    set('worldCryptoDiscovery',allContext+'<p>'+(numeric(discovery.catalog_count)?esc(discovery.catalog_count)+' USD-par i katalog':'Antall USD-par ikke kjent ennå')+' · '+esc(discovery.scanned_count??0)+' undersøkt · '+esc(discovery.eligible_count??0)+' forskningskandidater. Ingen ordreautoritet. '+esc(discoveryStateText)+'</p>'+
      '<p>'+esc(discoveryFresh?'Siste observasjon '+localTime(discovery.asof):'Utdatert eller ukjent observasjon')+' · '+esc(discovery.completed_windows??0)+' avsluttede forskningsvinduer ('+esc(discovery.partial_input_windows??0)+' med deldekning). Tall er bid/ask-scenarioer, ikke handler.</p>'+
      '<p>'+esc(discovery.paired_windows??0)+' matchede vinduer for utvidet mot dagens univers. Ingen validert strategiendring.<br>'+pairedText+'</p>'+
      discoveryRows.map(r=>'<div class="worldProxy"><strong>'+esc(r.symbol)+' · '+(r.configured?'aktivt univers':'forskning')+'</strong><b>'+esc(discoveryState[r.state]||r.state||'Ukjent')+'</b>'+
      '<small>Ved observasjon: spread '+esc(observedNum(r.quote?.spread_bps))+' bp · anslått tur/retur '+esc(observedNum(r.roundtrip_cost_bps))+' bp</small>'+
      '<small>60 min: '+esc(observedNum(r.trades_60m,0))+' handler · USD '+esc(observedNum(r.turnover_usd_60m,0))+' omsatt</small>'+
      '<small>Netto referanseutfall '+esc(observedNum(r.mean_net_mark_bps))+' bp · '+esc(r.measured??0)+' målt / '+esc(r.missing_outcomes??0)+' mangler'+(r.sample_floor_met?' · minimum utvalg nådd, ikke validert':' · utilstrekkelig utvalg')+'</small></div>').join(''),true);
    const upcoming=(w.calendar||[]).filter(e=>/^\d{4}-\d{2}-\d{2}$/.test(e.at||'')?e.at>=new Date(m.now).toISOString().slice(0,10):new Date(e.at).getTime()>=m.now-3600000).slice(0,10);
    set('worldCalendar',upcoming.map(e=>'<li><time>'+esc(localTime(e.at))+'</time><span>'+esc(e.name)+' · '+esc(e.source||'Kilde ikke registrert')+'</span></li>').join('')||'<li>Ingen kommende kalenderhendelser er tilgjengelige.</li>',true);
    set('worldDatedContext',(w.dated_context||[]).slice(0,10).map(e=>{
      const key=String(e.source||'').toLowerCase()==='us treasury'?'treasury':String(e.source||'').toLowerCase();
      const src=m.sources.find(s=>s.key===key);
      return '<article class="worldEvent"><div class="worldEventMeta">'+esc(sourceNames[key]||e.source||'Offisiell kilde')+' · Publisert '+esc(localTime(e.published_at))+'</div><h4>'+esc(e.title||e.headline)+'</h4><p>Sist kontrollert med gyldig svar: '+esc(localTime(src?.diagnostics?.last_success_at))+' · '+esc(src?.label||'Kildestatus ukjent')+'</p>'+link(e.url,'Åpne kilden')+'</article>';
    }).join('')||'<p>Ingen slike meldinger er tilgjengelige fra siste vellykkede innhenting.</p>',true);
  }
  const api={render,model,sourceDescription,percent,periodLabel,localTime,link,evidenceLabel,cryptoQuoteFresh};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  else window.TradingWorldPanel=api;
})();
