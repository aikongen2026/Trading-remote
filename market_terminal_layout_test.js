/* Real Chromium layout regression using production markup, CSS and JS.
 * No broker, external network, or new runtime dependency. */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawnSync}=require('node:child_process');
const assert=require('node:assert/strict');
const browser=['google-chrome','chromium','chromium-browser'].find(name=>spawnSync('which',[name]).status===0);
assert.ok(browser,'A Chromium browser is required for this layout regression');
const read=file=>fs.readFileSync(file,'utf8');
const css=[...read('control_server.py').matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)]
  .map(match=>match[1]).sort((a,b)=>b.length-a.length)[0]||'';
const template=read('templates/market-terminal.html').replace(/<link[^>]*>/g,'').replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'');
const exercise=() => {
  const failures=[],check=(value,message)=>{if(!value)failures.push(message);};
  const by=id=>document.getElementById(id),now=new Date().toISOString();
  const stocks=Array.from({length:75},(_,i)=>'T'+i);
  const symbols=Object.fromEntries(stocks.map(symbol=>[symbol,{market:'STOCK',pnl:{open_state:'FLAT',open_asof:now}}]));
  symbols['ETH/USD']={market:'CRYPTO',pnl:{open_state:'FLAT',open_asof:now,realized_state:'INCOMPLETE',
    realized_asof:now,realized_reason:'MISSING_OPENING_COST_BASIS,QUANTITY_OR_BASIS_ADJUSTMENT,SHORT_BASIS_UNSUPPORTED,UNALLOCATED_CRYPTO_FEE'}};
  const status={last_update:now,market_chart_universe:{stock_symbols:stocks,crypto_symbols:['ETH/USD'],asof:now},symbols};
  const api=window.TradingMarketTerminal,select=by('mtSymbol');
  api.updateStatus(status);
  api.open();
  check(select.tagName==='SELECT','Symbol control must be a native dropdown');
  check(select.value==='','Generic opening must not preselect a ticker');
  check(select.options && Array.from(select.options).some(o=>o.value==='ETH/USD'),'Crypto is selectable from the dropdown');
  select.value='__all__';select.dispatchEvent(new Event('change'));
  const allPanel=by('mtAllResults');
  check(!allPanel.hidden && by('mtSingleChart').hidden,'All displays the result table, not empty charts');
  check(by('mtAllRows').children.length===76,'All contains every listed stock and crypto symbol');
  check(allPanel.scrollWidth<=allPanel.clientWidth+1,'All table must fit the results panel');
  api.open('ETH/USD');
  check(allPanel.hidden && !by('mtSingleChart').hidden,'Single symbol restores original chart');
  check(select.value==='ETH/USD','The visible dropdown must identify the displayed chart');
  api.updateStatus(status);
  check(select.value==='ETH/USD','Polling cannot clear the selected symbol');
  const card=by('mtPosition'),note=document.querySelector('.mtSmallNote'),details=card.querySelector('details');
  if(details)details.open=true;
  const box=card.getBoundingClientRect();
  check(card.scrollHeight<=card.clientHeight+1,'Position card content overflows its allocated height');
  check(note.getBoundingClientRect().top>=box.bottom-1,'Help text overlaps the position card');
  for(const child of card.children) {
    const r=child.getBoundingClientRect();
    check(r.bottom<=box.bottom+1,'Position card child extends below its border');
  }
  check(card.textContent.includes('Inngangsgrunnlag mangler'),'Accounting uncertainty must remain available');
  api.open('ZZZ');
  api.updateStatus(status);
  check(select.value==='ZZZ','A screener symbol outside the current watchlist remains selected');
  api.close();
  document.body.setAttribute('data-layout-result',failures.length?failures.join(' | '):'passed');
};
const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'market-layout-'));
try {
  const file=path.join(tmp,'fixture.html');
  const safe=s=>s.replace(/<\/script/gi,'<\\/script');
  fs.writeFileSync(file,'<!doctype html><html><head><meta charset="utf-8"><style>'+css+'\n'+read('static/market-terminal.css')+
    '</style></head><body>'+template+'<script>window.LightweightCharts={};window.fetch=()=>new Promise(()=>{});</script>'+
    '<script>'+safe(read('static/symbol-pnl.js'))+'</script><script>'+safe(read('static/market-terminal.js'))+
    '</script><script>('+exercise.toString()+')();</script></body></html>');
  for(const size of ['1400,760','1024,650','600,800']){
    const run=spawnSync(browser,['--headless','--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--disable-background-networking',
      '--no-first-run','--window-size='+size,'--dump-dom','file://'+file],{encoding:'utf8',timeout:30000,maxBuffer:8*1024*1024});
    assert.equal(run.status,0,'Chromium failed at '+size+': '+String(run.stderr).slice(-1000));
    const result=run.stdout.match(/<body[^>]*data-layout-result="([^"]+)"/)?.[1];
    assert.equal(result,'passed',size+': '+(result||'fixture did not complete'));
  }
  console.log('market_terminal_layout_test: desktop, short viewport and mobile layout passed');
} finally {fs.rmSync(tmp,{recursive:true,force:true});}
