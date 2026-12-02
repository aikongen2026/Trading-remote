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
