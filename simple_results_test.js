const assert=require('node:assert/strict');
const pnl=require('./static/symbol-pnl.js');
global.TradingSymbolPnl=pnl;
const view=require('./static/simple-results.js');
function row(value,closed=1,qty=0,open=null){return {pos_qty:qty,pnl:{window_days:7,realized_state:'OK',realized_gross_usd:value,realized_asof:new Date().toISOString(),closed_count:closed,open_state:qty?'OK':'FLAT',unrealized_usd:open,open_asof:new Date().toISOString()}}}
const meta={status:'OK',asof:new Date().toISOString()};
let m=view.collect({ABC:row(5),DEF:row(-2)},meta);assert.equal(m.knownRealized,3);assert.equal(m.incomplete,0);assert.equal(m.entries.length,2);
m=view.collect({ABC:row(5),DEF:{pos_qty:0,pnl:{realized_state:'INCOMPLETE',closed_count:1}}},meta);assert.equal(m.incomplete,1);
m=view.collect({ABC:row(5),DEF:row(-2)}, {status:'PENDING'});assert.equal(m.metaOk,false);
m=view.collect({OPEN:row(null,0,2,12)},meta);assert.equal(m.open,1);assert.equal(m.knownOpen,12);assert.equal(m.entries[0].realized,null);
m=view.collect({STALE:{pos_qty:0,pnl:{realized_state:'OK',realized_gross_usd:12,realized_asof:'2020-01-01T00:00:00Z',closed_count:1}}},meta);assert.equal(m.entries.length,0);assert.equal(m.incomplete,1);
assert.match(view.cash(-2),/USD/);console.log('simple results tests passed');

// A successful fetch is not complete reconciliation. Keep verified amounts
// visible as a named subtotal and never sum omitted/unknown history as total.
const now=Date.parse('2026-12-12T12:00:01Z');
const stamp='2026-12-12T12:00:00Z';
function fixture(value){return {market:'STOCK',pos_qty:0,pnl:{window_days:7,
  realized_state:'OK',realized_gross_usd:value,realized_asof:stamp,closed_count:1,
  open_state:'FLAT',open_asof:stamp}};}
const baseMeta={status:'OK',asof:stamp,realized_value_rows:2,incomplete_rows:0,report_incomplete_rows:0,history_rows_omitted:0,positions_status:'OK',open_positions_count:0,open_unverified_rows:0};
const nodes={simpleTotals:{innerHTML:''},simpleBars:{innerHTML:'',querySelectorAll:()=>[]},
  simpleResultsFoot:{textContent:''},simpleResultsStatus:{textContent:'',dataset:{}}};
global.document={getElementById:id=>nodes[id]||null};
const complete={ABC:fixture(5),DEF:fixture(-2)};
view.update(complete,baseMeta,now);
assert.match(nodes.simpleTotals.innerHTML,/\+3,00 USD/);
assert.match(nodes.simpleTotals.innerHTML,/Realisert bruttoresultat/);
assert.equal(nodes.simpleResultsStatus.dataset.state,'OK');
const partial={...baseMeta,incomplete_rows:3,history_rows_omitted:2,reason:'CRYPTO_FEE_SCOPE_INCOMPLETE'};
view.update(complete,partial,now);
assert.match(nodes.simpleTotals.innerHTML,/Avstemt delsum/);
assert.match(nodes.simpleTotals.innerHTML,/\+3,00 USD/);
assert.equal(nodes.simpleResultsStatus.dataset.state,'INCOMPLETE');
assert.match(nodes.simpleResultsStatus.textContent,/3.*ufullstendig/);
assert.match(nodes.simpleResultsStatus.textContent,/2.*utelatt/);
assert.doesNotMatch(nodes.simpleResultsFoot.textContent,/^Handelshistorikk oppdatert\./);
view.update(complete,{...baseMeta,realized_value_rows:3},now);
assert.equal(nodes.simpleResultsStatus.dataset.state,'INCOMPLETE');
view.update(complete,{...baseMeta,asof:'2026-12-12T11:00:00Z'},now);
assert.equal(nodes.simpleResultsStatus.dataset.state,'UNAVAILABLE');
assert.doesNotMatch(nodes.simpleTotals.innerHTML,/\+3,00 USD/);
view.update({},baseMeta,now);
assert.equal(nodes.simpleResultsStatus.dataset.state,'INCOMPLETE');
view.update({},{...baseMeta,realized_value_rows:0},now);
assert.equal(nodes.simpleResultsStatus.dataset.state,'OK');
const source=require('node:fs').readFileSync('./control_server.py','utf8');
const panel=source.slice(source.indexOf('aria-label="Enkel resultatoversikt"'),source.indexOf('<details class="ordersDetails">',source.indexOf('aria-label="Enkel resultatoversikt"')));
assert.match(panel,/<details[^>]*id="simpleResultsPanel"[^>]*>\s*<summary[^>]*>[\s\S]*id="simpleResultsStatus"[\s\S]*?<\/summary>[\s\S]*id="simpleTotals"[\s\S]*id="simpleAdvanced"[\s\S]*?<\/details>\s*<\/details>/);

// The inner technical status must not contradict the outer summary.
assert.match(pnl.status(partial,now),/ufullstendig/i);
assert.doesNotMatch(pnl.status(partial,now),/^Handelshistorikk avstemt/);
view.update(complete,{...baseMeta,positions_status:'STALE',open_positions_count:null,open_unverified_rows:null},now);
assert.match(nodes.simpleResultsStatus.textContent,/Åpent resultat.*uavklart/i);
assert.equal(nodes.simpleResultsStatus.dataset.state,'INCOMPLETE');
assert.match(nodes.simpleTotals.innerHTML,/Realisert bruttoresultat/);
const {report_incomplete_rows,...legacy}=baseMeta;
view.update(complete,legacy,now);
assert.equal(nodes.simpleResultsStatus.dataset.state,'INCOMPLETE');

// Dagssammendrag
{const a=view.collect({ABC:fixture(5),DEF:fixture(-2)},baseMeta,now);const t=view.summarize(a).join(' ');
assert.match(t,/Resultat siste 7 dager/);assert.match(t,/Best: ABC/);assert.match(t,/Svakest: DEF/);
const b=view.summarize(view.collect({},{status:'PENDING'},now)).join(' ');assert.match(b,/ikke bekreftet/);}
console.log('daily summary tests passed');
