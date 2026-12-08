const assert = require('node:assert/strict');
const panel = require('./static/world-intelligence.js');
const now = Date.parse('2026-12-01T18:00:00Z');
const stamp = '2026-12-01T17:59:00Z';

const data = {
  source_health: {gdelt:'DEGRADED:ReadTimeout:BACKOFF_30M',sec:'CONFIG_REQUIRED:CONTACT_REQUIRED',fed:'OK:0',treasury:'OK_CONTEXT_DATE_ONLY:1'},
  source_diagnostics: {fed:{state:'OK',fetched_items:14,fresh_items:3,accepted_items:0,last_success_at:stamp},
    treasury:{state:'OK_CONTEXT_DATE_ONLY',fetched_items:20,fresh_items:1,accepted_items:1,fresh_window_days:2,latest_published_at:'2026-11-30'}},
  world:{asof:stamp,interval_sec:600,coverage:{relevant_events:0},events:[],sectors:{ENERGY:{hypothesis:0,reaction:null,evidence_events:0,evidence_status:'NO_EVENT_EVIDENCE'}}}
};
const model = panel.model(data,now);
assert.equal(model.stale,false);
assert.equal(model.issues.length,2);
assert.equal(model.sources.find(s=>s.key==='fed').level,'ok');
assert.match(model.sources.find(s=>s.key==='sec').label,/konfigureres/);
assert.match(model.sources.find(s=>s.key==='gdelt').label,/ikke i tide/);
assert.equal(panel.percent(null),'Utilgjengelig');
assert.equal(panel.percent(0),'0.00 %');
assert.equal(panel.percent(-0.0065),'-0.65 %');
assert.equal(panel.model({world:{asof:'2026-12-01T17:00:00Z'}},now).stale,true);
assert.equal(panel.model({world:{asof:'2026-12-01T19:00:00Z'}},now).stale,true);
assert.equal(panel.link('javascript:alert(1)','source'),'');
assert.equal(panel.periodLabel({reaction_window:{minutes:70}}),'70 min');
assert.match(panel.localTime('2026-12-09'),/tid ikke oppgitt/);
assert.match(panel.evidenceLabel({source_types:{OFFICIAL_PRIMARY:1}}),/Primærkilde/);

const nodes = new Map();
const doc = {getElementById:id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id)}};
data.world.events=[{headline:'<img src=x onerror=alert(1)>',kind:'context',url:'javascript:alert(1)',source_types:{OTHER_PUBLISHER:1},independent_sources:1},
  {headline:'Conflicting URL',kind:'context',url:'https://example.com/story',url_conflict:true,evidence_status:'URL_CONFLICT'}];
panel.render(data,doc,now);
assert.ok(!nodes.get('worldEvents').innerHTML.includes('<img'));
assert.ok(!nodes.get('worldEvents').innerHTML.includes('javascript:'));
assert.ok(!nodes.get('worldEvents').innerHTML.includes('href="https://example.com/story"'));
assert.match(nodes.get('worldEvents').innerHTML,/utelatt fra signal/);
assert.match(nodes.get('worldSources').innerHTML,/14 lest \/ 3 innen 48 t \/ 0 nye/);
assert.match(nodes.get('worldSources').innerHTML,/20 lest \/ 1 innen 2 kalenderdager \/ 1 nye/);
assert.match(nodes.get('worldExplanation').textContent,/manglende retningsgrunnlag/);
assert.match(nodes.get('worldSectors').innerHTML,/Utilgjengelig/);
console.log('World panel: source states, freshness, zero counts, periods, provenance and injection checks passed.');

data.world.crypto={configured_count:7,market:Object.fromEntries(['BTCUSD','ETHUSD','SOLUSD','XRPUSD','DOGEUSD','LINKUSD','AVAXUSD'].map(s=>[s,{fresh:true,quote_asof:stamp,spread_bps:2,return_15m:null,return_state:'MISSING_BARS',completed_bars:3}]))};
panel.render(data,doc,now);
assert.match(nodes.get('worldCrypto').innerHTML,/7 av 7/);
assert.match(nodes.get('worldCrypto').innerHTML,/AVAXUSD/);
assert.match(nodes.get('worldCrypto').innerHTML,/Mangler minuttbarer/);
assert.match(nodes.get('worldCrypto').innerHTML,/Utdatert eller ukjent kurs/);


data.world.crypto_discovery={asof:stamp,state:'OBSERVING',catalog_count:36,scanned_count:36,eligible_count:1,completed_windows:0,rows:[{symbol:'<img src=x>',configured:false,state:'LOW_TRADE_ACTIVITY',trades_60m:0,turnover_usd_60m:0,mean_net_mark_bps:null}]};
panel.render(data,doc,now);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/36 USD-par/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/Lav faktisk handelsaktivitet/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/0 handler/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/Ingen ordreautoritet/);
assert.ok(!nodes.get('worldCryptoDiscovery').innerHTML.includes('<img'));

assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/matchede vinduer/);


const staleQuotes=panel.sourceDescription('crypto_analysis','DEGRADED:QUOTE_COVERAGE:5/7',{});
assert.match(staleQuotes.label,/5 av 7/);
assert.equal(staleQuotes.level,'warn');
assert.match(panel.sourceDescription('usgs','DEGRADED:ValueError',{error_code:'USGS_FEED_UNVERIFIED'}).label,/format/);
assert.match(panel.sourceDescription('sec','DEGRADED:HTTPError',{http_status:403}).label,/Tilgang avvist/);
assert.match(panel.sourceDescription('gdelt','DEGRADED:HTTPError',{http_status:429}).label,/Kvotegrense/);
data.world.market_fresh=false;
panel.render(data,doc,now);
assert.match(nodes.get('worldStatus').textContent,/Markedskurser.*utdaterte eller ufullstendige/);
assert.match(nodes.get('worldSources').innerHTML,/Teknisk status/);


data.world.market_context={coverage:{current:0,delayed:1,historical:0,missing:1,total:2},
  rows:{XLE:{return:.012,asof:'2026-12-01T17:40:00Z',state:'SIP_DELAYED',feed:'sip',window:{minutes:55}}}};
data.world.proxies={XLE:{return:null,asof:'2026-11-30T20:00:00Z',underlying:'Energy',data_label:'ETF proxy'}};
data.world.sectors.ENERGY.benchmark='XLE';
data.world.dated_context=[{source:'US Treasury',title:'Official fixture',published_at:'2026-11-30',url:'https://home.treasury.gov/news/press-releases/fixture'}];
panel.render(data,doc,now);
assert.match(nodes.get('worldProxies').innerHTML,/1\.20 %/);
assert.match(nodes.get('worldProxies').innerHTML,/SIP.*forsinket/);
assert.match(nodes.get('worldSectors').innerHTML,/forsinket/);
assert.match(nodes.get('worldStatus').textContent,/1 forsinket/);
assert.match(nodes.get('worldDatedContext').innerHTML,/Publisert/);
assert.match(nodes.get('worldDatedContext').innerHTML,/Sist kontrollert/);


// Execute the actual quick panel, not a duplicate UI formatter.
const fs=require('node:fs'),vm=require('node:vm');
const dashboard=fs.readFileSync('./control_server.py','utf8');
const quickSource=dashboard.slice(dashboard.indexOf('function hudNavigate(target){'),
  dashboard.indexOf("document.addEventListener('keydown',event=>{if(event.key==='Escape')hudClose()});"));
function quickMarket(discovery,at=now) {
  const nodes=new Map(), doc={getElementById:id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id)}};
  const context={document:doc,window:{TradingWorldPanel:panel},safeHtml:s=>String(s??'').replace(/[<>&]/g,''),
    Date:class extends Date {static now(){return at;}},
    hudLatestStatus:{engine_state:'RUNNING',symbols:{'BTC/USD':{market:'CRYPTO',debug:{quote_fresh:true,bar_fresh:true}}},
      intelligence:{source_health:{crypto_stream:'CONNECTED:7/7'},world:{crypto_discovery:discovery}}}};
  vm.runInNewContext(quickSource+'\nhudNavigate("market");',context);
  return nodes.get('hudQuickBody').innerHTML;
}
const broad={asof:stamp,interval_sec:1800,state:'OBSERVING',catalog_count:36,configured_count:7,
  scanned_count:36,fresh_quotes:19,complete_bars:35,eligible_count:0,extra_eligible_count:0,
  quote_state_counts:{FRESH:19,STALE:12,MISSING:5},completed_windows:115};
let quick=quickMarket(broad);
assert.match(quick,/Kryptostrøm.*CONNECTED:7\/7/);
assert.match(quick,/Krypto: handelsunivers.*7/);
assert.match(quick,/Krypto: forskningskatalog.*36/);
assert.match(quick,/Krypto: sist undersøkt.*36 av 36/);
assert.match(quick,/Krypto: ferske kurser ved skann.*19 av 36/);
assert.match(quick,/Krypto: komplette kursbaner.*35 av 36/);
assert.match(quick,/Krypto: ekstra kandidater.*0/);
assert.match(quick,/115/);
quick=quickMarket({...broad,state:'RESOURCE_DEFERRED'},now+3600000);
assert.match(quick,/Utdatert/);
assert.match(quick,/RESOURCE_DEFERRED/);
quick=quickMarket(undefined);
assert.match(quick,/Krypto: forskningskatalog.*Ukjent/);
assert.doesNotMatch(quick,/36 av 36/);
console.log('Quick market panel: actual expanded research counts, historical coverage and unknowns passed.');
