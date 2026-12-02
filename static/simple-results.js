/* Compact, read-only results based ONLY on broker-reconciled per-symbol P/L. */
(function(root){
'use strict';
const helper=()=>root.TradingSymbolPnl||null;
const escapeHtml=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num=v=>helper()?.amount(v)??(typeof v==='number'&&Number.isFinite(v)?v:null);
const cash=v=>{if(v===null)return 'Ukjent';const prefix=v>0?'+':v<0?'−':'';return prefix+Math.abs(v).toLocaleString('nb-NO',{minimumFractionDigits:2,maximumFractionDigits:2})+' USD';};
function collect(symbols,meta,now=Date.now()){
 const entries=[];let incomplete=0,closed=0,knownRealized=0,open=0,knownOpen=0,openMissing=0;
 const rows=symbols&&typeof symbols==='object'?symbols:{};
 for(const [symbol,row] of Object.entries(rows)){
   const p=row?.pnl||{},m=helper()?.model(p,now);
   const state=String(p.realized_state||'UNAVAILABLE').toUpperCase();
   const closedCount=num(p.closed_count);
   const hadClosed=closedCount!==null&&closedCount>0;
   const realized=m?.realized?.value??null;
   const openVal=m?.open?.value??null;
   const quantity=num(row.pos_qty);
   if(hadClosed||state==='OK'||state==='INCOMPLETE'){
     closed++;
     if(realized===null)incomplete++;
     else knownRealized+=realized;
   }
   if(quantity!==null&&quantity!==0){
     open++;
     if(openVal===null)openMissing++;
     else knownOpen+=openVal;
   }
   if(realized!==null||openVal!==null){
      entries.push({symbol,realized,open:openVal,closed:hadClosed||state==='OK',position:quantity!==null&&quantity!==0});
   }
 }
 entries.sort((a,b)=>(b.realized??-Infinity)-(a.realized??-Infinity)||a.symbol.localeCompare(b.symbol));
 const status=helper()?.status(meta,now)||'Historikk ikke bekreftet';
 const metaOk=String(meta?.status||'').toUpperCase()==='OK'
   && Number.isFinite(Date.parse(meta?.asof||''))&&Date.parse(meta.asof)<=now&&now-Date.parse(meta.asof)<=660000;
 return {entries,closed,incomplete,knownRealized,open,knownOpen,openMissing,status,metaOk};
}
function update(symbols,meta,now=Date.now()){
 const totals=root.document?.getElementById('simpleTotals');
 const bars=root.document?.getElementById('simpleBars');
 const foot=root.document?.getElementById('simpleResultsFoot');
 if(!totals||!bars)return;
 const a=collect(symbols,meta,now);
 const safeSum=a.metaOk&&a.closed>0&&a.incomplete===0;
 const realized=safeSum?a.knownRealized:null;
 const openSum=a.open>0&&a.openMissing===0?a.knownOpen:null;
 const tile=(title,value,sub,cls='')=>'<div class="simpleTile"><div class="simpleTileLabel">'+escapeHtml(title)+'</div><strong class="'+cls+'">'+escapeHtml(value)+'</strong><small>'+escapeHtml(sub)+'</small></div>';
 totals.innerHTML=tile('Solgte aksjer · 7 dager',safeSum?cash(realized):'Ikke komplett',safeSum?'Realisert bruttoresultat, før gebyrer':a.closed?'Ufullstendig eller utdatert historikk':'Ingen verifiserte salg',safeSum?(realized>0?'simpleGood':realized<0?'simpleBad':''):'')
   +tile('Aksjer som er åpne',a.open+' posisjon'+(a.open===1?'':'er'),openSum===null?'Verdi ikke oppdatert':cash(openSum)+' i løpende gevinst/tap')
   +tile('Resultater med datagrunnlag',a.entries.filter(x=>x.realized!==null).length+' aksjer',a.incomplete?'Ufullstendige: '+a.incomplete:'Kun verifiserte beløp');
 const known=a.entries.filter(x=>x.realized!==null).sort((x,y)=>Math.abs(y.realized)-Math.abs(x.realized));
 const display=known.slice(0,12),max=Math.max(0.01,...display.map(x=>Math.abs(x.realized)));
 bars.innerHTML=display.length?display.map(x=>{
   const positive=x.realized>0,negative=x.realized<0;
   const width=Math.max(1,Math.round(Math.abs(x.realized)/max*100));
   return '<div class="simpleBarRow"><button type="button" data-simple-chart="'+escapeHtml(x.symbol)+'" title="Åpne graf for '+escapeHtml(x.symbol)+'">'+escapeHtml(x.symbol)+'</button><div class="simpleBarTrack"><div class="simpleBarFill '+(positive?'simpleGreen':negative?'simpleRed':'simpleNeutral')+'" style="width:'+width+'%"></div></div><b class="'+(positive?'simpleGood':negative?'simpleBad':'')+'">'+escapeHtml(cash(x.realized))+'</b></div>';
 }).join(''):'<p class="simpleNoResults">Ingen verifiserte salgsresultater å tegne ennå. Kjøp og signaler alene er ikke gevinst.</p>';
 bars.querySelectorAll('[data-simple-chart]').forEach(button=>button.addEventListener('click',()=>root.openMarketTerminal?.(button.dataset.simpleChart)));
 if(foot)foot.textContent=(a.metaOk?'Handelshistorikk oppdatert. ':'Handelshistorikk er ikke fersk eller komplett. ')
 +'Grønn/rød graf er realisert P/L på Alpaca PAPER-kontoen (inkl. eventuelle manuelle handler), ikke bare botens egne handler. '
 +'Åpne posisjoner og ufullstendige beregninger holdes utenfor stolpene. Visningen viser de 12 største kjente utslagene.';
}
const api={collect,update,cash};
if(typeof module!=='undefined'&&module.exports)module.exports=api;
else root.TradingSimpleResults=api;
})(typeof window!=='undefined'?window:globalThis);
