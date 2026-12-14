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
const oneQuiet=panel.sourceDescription('crypto_analysis','DEGRADED:QUOTE_COVERAGE:6/7',{stale_symbols:['AVAX']});
assert.match(oneQuiet.label,/6 av 7/);assert.match(oneQuiet.label,/AVAX/);assert.match(oneQuiet.label,/normalt/);
assert.equal(oneQuiet.level,'neutral');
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

data.world.crypto_discovery.full_catalog={catalog_count:73,usd_count:36,cross_count:37,quote_attempted_count:73,fresh_quotes:28,complete_bars:45,asof:stamp,state:'OBSERVING',rows:[{symbol:'ETH/BTC',quote_currency:'BTC',turnover_quote_60m:0.5,return_15m_bps:-2,quote:null,trades_60m:2}]};
panel.render(data,doc,now);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/73 kryptopar totalt/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/ETH\/BTC/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/0\.50 BTC omsatt/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/Ingen ordreautoritet/);

// A restored historical observation retains its original time and scope.
data.world.crypto_discovery.full_catalog.restored_from_archive=true;
panel.render(data,doc,now);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/Gjenopprettet arkivobservasjon/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/ikke ny skanning/);
assert.match(nodes.get('worldCryptoDiscovery').innerHTML,/73 kryptopar totalt/);

{
  // Execute the actual inline HUD functions and existing status-refresh hook.
  // No browser network, timer, credentials or order path is involved.
  const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
  const source=fs.readFileSync(path.join(__dirname,'control_server.py'),'utf8');
  const begin=source.indexOf('let hudLatestStatus=null');
  const end=source.indexOf("document.addEventListener('keydown',event=>{if(event.key==='Escape')hudClose()});",begin);
  const hook=source.match(/if\(document\.hidden\)return;([^;]+;)const live=Boolean\(s\.auth_ok\)/);
  assert.ok(begin>=0&&end>begin&&hook,'HUD source and refresh hook');
  const selectedNode={};
  const selection={isCollapsed:true,anchorNode:selectedNode,focusNode:selectedNode};
  const hudNodes={
    hudQuickPanel:{hidden:true,scrollTop:0,contains:n=>n===selectedNode},
    hudQuickTitle:{textContent:''},hudQuickBody:{innerHTML:''}
  };
  const context=vm.createContext({
    document:{getElementById:id=>hudNodes[id]},
    window:{getSelection:()=>selection},safeHtml:String
  });
  vm.runInContext(source.slice(begin,end),context);
  const update=s=>{context.s=s;vm.runInContext(hook[1],context);};
  const stale={paper:true,auth_ok:true,crypto_24_7:true,engine_state:'RUNNING',armed:true,
    paused:false,kill:false,test_mode:false,
    symbols:{'AVAX/USD':{market:'CRYPTO',signal:-1,action:'QUOTE_STALE',debug:{quote_fresh:false,bar_fresh:true,quote_age_sec:null}}},
    intelligence:{source_health:{crypto_stream:'CONNECTED:7/7'},world:{crypto_discovery:{
      catalog_count:36,scanned_count:36,complete_bars:35,state:'RESTORED',asof:stamp}}}};
  update(stale);
  assert.equal(hudNodes.hudQuickPanel.hidden,true);
  vm.runInContext("hudNavigate('market')",context);
  assert.match(hudNodes.hudQuickBody.innerHTML,/kursalder ukjent/);
  assert.match(hudNodes.hudQuickBody.innerHTML,/36 \(kun USD\)/);
  assert.match(hudNodes.hudQuickBody.innerHTML,/PAPER aktiv/);
  hudNodes.hudQuickPanel.scrollTop=123;
  const fresh={...stale,symbols:{'AVAX/USD':{market:'CRYPTO',signal:0,action:'HOLD',debug:{quote_fresh:true,bar_fresh:true}}},
    intelligence:{...stale.intelligence,world:{crypto_discovery:{...stale.intelligence.world.crypto_discovery,
      full_catalog:{catalog_count:73,usd_count:36,cross_count:37,quote_attempted_count:73,
        complete_bars:51,asof:stamp,state:'OBSERVING',restored_from_archive:true}}}}};
  update(fresh);
  assert.match(hudNodes.hudQuickBody.innerHTML,/73 \(siste katalog\)/);
  assert.match(hudNodes.hudQuickBody.innerHTML,/RESTORED · OBSERVING/);
  assert.doesNotMatch(hudNodes.hudQuickBody.innerHTML,/kursalder ukjent/);
  assert.equal(hudNodes.hudQuickPanel.scrollTop,123);
  const before=hudNodes.hudQuickBody.innerHTML;
  selection.isCollapsed=false;
  update(stale);
  assert.equal(hudNodes.hudQuickBody.innerHTML,before);
  selection.isCollapsed=true;
  update(stale);
  assert.match(hudNodes.hudQuickBody.innerHTML,/kursalder ukjent/);
  vm.runInContext("hudClose()",context);
  update(fresh);
  assert.equal(hudNodes.hudQuickPanel.hidden,true);
  assert.match(hudNodes.hudQuickBody.innerHTML,/kursalder ukjent/);
  console.log('Market HUD: actual status hook refreshes open panel, preserves selection/scroll, leaves closed panel closed.');
}
