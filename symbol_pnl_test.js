const assert = require('node:assert/strict');
const pnl = require('./static/symbol-pnl.js');
const now=Date.parse('2026-12-01T18:00:10Z');
const stamp='2026-12-01T18:00:00Z';
const model=value=>pnl.model({realized_asof:stamp,open_asof:stamp,...value},now);

// Realized and unrealized are different amounts; a closed row still shows loss.
const closed = model({realized_state:'OK',realized_gross_usd:-12.5,window_days:7,closed_count:2,open_state:'FLAT'});
assert.equal(closed.realized.value,-12.5);
assert.equal(closed.realized.className,'neg');
assert.equal(closed.realized.text,'−12,50 USD');
assert.equal(closed.open.text,'Ingen posisjon');
assert.equal(closed.open.value,null);

const mixed = model({realized_state:'OK',realized_gross_usd:45,open_state:'OK',unrealized_usd:-8.25,unrealized_pct:-0.025});
assert.equal(mixed.realized.text,'+45,00 USD');
assert.equal(mixed.realized.className,'pos');
assert.equal(mixed.open.text,'−8,25 USD');
assert.match(mixed.open.detail,/−2,50 %/);

// Known break-even is zero; absence of evidence is never coerced to zero.
assert.equal(model({realized_state:'OK',realized_gross_usd:0,open_state:'OK',unrealized_usd:'0'}).realized.text,'0,00 USD');
for(const missing of [null,undefined,'',false,[],{},NaN,Infinity]){
  assert.equal(pnl.amount(missing),null);
  assert.equal(model({realized_state:'OK',realized_gross_usd:missing}).realized.text,'Ukjent');
}
assert.equal(model({realized_state:'NO_CLOSED_TRADES',realized_gross_usd:0}).realized.text,'Ingen avsluttede');
assert.equal(model({realized_state:'PENDING',realized_gross_usd:123}).realized.text,'Venter på historikk');
assert.equal(model({realized_state:'PENDING',realized_gross_usd:123}).realized.value,null);

// A profitable matched subset cannot masquerade as the complete result.
const partial = model({realized_state:'INCOMPLETE',realized_gross_usd:500,matched_gross_usd:500});
assert.equal(partial.realized.text,'Ufullstendig');
assert.equal(partial.realized.value,null);
assert.equal(partial.realized.className,'symbolPnlUnknown');
assert.equal(model({open_state:'STALE',unrealized_usd:100}).open.text,'Utdatert');
assert.equal(model({open_state:'UNAVAILABLE',unrealized_usd:100}).open.value,null);

// Frozen status files age out in the browser, including a previously flat row.
const ago=seconds=>new Date(now-seconds*1000).toISOString();
assert.equal(model({open_state:'OK',unrealized_usd:2,open_asof:ago(30)}).open.value,2);
assert.equal(model({open_state:'OK',unrealized_usd:2,open_asof:ago(31)}).open.text,'Utdatert');
assert.equal(model({open_state:'FLAT',open_asof:ago(31)}).open.text,'Utdatert');
assert.equal(model({realized_state:'OK',realized_gross_usd:2,realized_asof:ago(660)}).realized.value,2);
assert.equal(model({realized_state:'OK',realized_gross_usd:2,realized_asof:ago(661)}).realized.text,'Utdatert');
assert.equal(model({realized_state:'NO_CLOSED_TRADES',realized_asof:ago(661)}).realized.text,'Utdatert');
for(const asof of [null,undefined,'invalid','2026-12-01',ago(-1)]){
  const unverified=model({realized_state:'OK',realized_gross_usd:8,realized_asof:asof,open_state:'OK',unrealized_usd:9,open_asof:asof});
  assert.equal(unverified.realized.value,null);
  assert.equal(unverified.open.value,null);
  assert.equal(unverified.realized.className,'symbolPnlUnknown');
  assert.equal(unverified.open.className,'symbolPnlUnknown');
}

// Do not round a small real crypto loss to a visually profitable/neutral zero.
assert.equal(pnl.money(-0.001),'−<0,01 USD');
assert.equal(pnl.money(0.001),'+<0,01 USD');
assert.equal(pnl.percent(0.05),'+5,00 %');

const unsafe = pnl.render({window_days:'<script>',realized_state:'<img src=x onerror=alert(1)>',realized_gross_usd:'<svg>',realized_asof:'" onmouseover="alert(1)',open_state:'<script>',unrealized_usd:'<img>'});
assert.ok(!unsafe.includes('<script'));
assert.ok(!unsafe.includes('<img'));
assert.ok(!unsafe.includes('onmouseover'));
assert.ok(!unsafe.includes('NaN'));
assert.ok(!unsafe.includes('Infinity'));
assert.match(unsafe,/Realisert 7 d/);
assert.match(pnl.render({realized_state:'OK',realized_gross_usd:1,realized_asof:stamp},now),/Gebyrer er ikke trukket fra/);
assert.match(pnl.status({status:'OK',asof:stamp},now),/Handelshistorikk avstemt.*norsk tid/);
assert.match(pnl.status({status:'OK',asof:ago(661)},now),/utdatert/);
assert.match(pnl.status({status:'PENDING'}),/Avventer avstemming/);
assert.match(pnl.status({status:'UNAVAILABLE'}),/utilgjengelig/);
assert.match(pnl.status({status:'OK'}),/hvert femte minutt/);
assert.ok(!pnl.status({status:'<img>',asof:'<script>'}).includes('<'));

// Exercise the actual dashboard renderer: the inserted result cell must match
// the header order and keep a closed, loss-making symbol visible when flat.
const fs = require('node:fs');
const vm = require('node:vm');
const source=fs.readFileSync('./control_server.py','utf8');
const renderer=source.slice(source.indexOf('function renderSymbols('),source.indexOf('function renderOrders(o){'));
const rows=[];
const body={innerHTML:'',appendChild:row=>rows.push(row)};
const statusNode={textContent:''};
const context={window:{TradingSymbolPnl:{render:row=>pnl.render(row,now),status:meta=>pnl.status(meta,now)}},document:{getElementById:id=>id==='symbolPnlStatus'?statusNode:body,createElement:()=>({dataset:{},innerHTML:''})},safeHtml:x=>String(x??''),fmt:x=>x??'-',filterSymbols:()=>{}};
vm.createContext(context);
vm.runInContext(renderer,context);
context.renderSymbols({AAPL:{market:'STOCK',pos_qty:0,action:'HOLD',pnl:{realized_state:'OK',realized_gross_usd:-12.5,open_state:'FLAT',realized_asof:stamp,open_asof:stamp}}},{status:'PENDING'});
assert.equal(rows.length,1);
assert.match(statusNode.textContent,/Avventer avstemming/);
const cells=[...rows[0].innerHTML.matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g)];
assert.equal(cells.length,14);
assert.match(cells[12][1],/−12,50 USD/);
assert.match(cells[12][1],/Ingen posisjon/);
assert.equal(cells[13][1],'');
const header=source.match(/<table class="symbolsTable"[^>]*><thead><tr>(.*?)<\/tr>/)[1];
assert.equal((header.match(/<th\b/g)||[]).length,14);
assert.ok(header.indexOf('Handling')<header.indexOf('Gevinst/tap'));
assert.ok(header.indexOf('Gevinst/tap')<header.indexOf('Feil'));
assert.ok(source.indexOf('src="/static/symbol-pnl.js')<source.indexOf('function renderSymbols('));
console.log('Symbol P/L: gains, losses, closed/open positions, unknown basis, precision and unsafe inputs passed.');
