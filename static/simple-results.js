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
   const quantity=num(row?.pos_qty);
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
 const asof=typeof meta?.asof==='string'&&/^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/.test(meta.asof)?Date.parse(meta.asof):NaN;
 const metaOk=String(meta?.status||'').toUpperCase()==='OK'
   && Number.isFinite(asof)&&asof<=now&&now-asof<=660000;
 const knownCount=entries.filter(x=>x.realized!==null).length;
 const count=v=>Number.isInteger(v)&&v>=0?v:null;
 const reportedKnown=count(meta?.realized_value_rows);
 const reportedIncomplete=count(meta?.incomplete_rows);
 const reportIncomplete=count(meta?.report_incomplete_rows);
 const omitted=count(meta?.history_rows_omitted);
 const missing=Math.max(incomplete,reportedIncomplete??0,reportIncomplete??0);
 const full=metaOk&&Boolean(helper())&&reportedKnown===knownCount&&reportedIncomplete!==null
   &&reportIncomplete!==null&&omitted===0&&missing===0&&!meta?.reason&&meta?.reconciliation_state!=='INCOMPLETE';
 const coverageState=!metaOk?'UNAVAILABLE':full?'OK':'INCOMPLETE';
 const openComplete=meta?.positions_status==='OK'&&count(meta?.open_positions_count)===open
   &&count(meta?.open_unverified_rows)===0&&openMissing===0;
 return {entries,closed,incomplete,knownRealized,open,knownOpen,openMissing,status,metaOk,
   knownCount,missing,omitted,coverageState,openComplete};
}
// Dagssammendrag på enkelt norsk. Bygger kun på avstemte tall fra collect().
function summarize(a){
 const lines=[];
 const known=a.metaOk?a.entries.filter(x=>x.realized!==null):[];
 if(!a.metaOk){lines.push('Resultatene er ikke bekreftet akkurat nå. Venter på ferske tall fra Alpaca.');}
 else if(!known.length){lines.push('Ingen avsluttede handler med bekreftet resultat de siste 7 dagene.');}
 else{
   const sum=a.knownRealized;
   lines.push('Resultat siste 7 dager: '+cash(sum)+(sum>0?' (i pluss).':sum<0?' (i minus).':' (omtrent null).')+(a.coverageState==='OK'?'':' Delsum – ikke alt er avstemt ennå.'));
   const best=[...known].sort((x,y)=>y.realized-x.realized)[0];
   const worst=[...known].sort((x,y)=>x.realized-y.realized)[0];
   if(best&&best.realized>0)lines.push('Best: '+best.symbol+' ('+cash(best.realized)+').');
   if(worst&&worst.realized<0)lines.push('Svakest: '+worst.symbol+' ('+cash(worst.realized)+').');
 }
 if(a.openComplete){
   lines.push(a.open>0?'Åpne posisjoner: '+a.open+(a.knownOpen!==null?' med løpende '+cash(a.knownOpen)+'.':'.'):'Ingen åpne posisjoner nå.');
 }else{lines.push('Åpne posisjoner er ikke avstemt ennå.');}
 lines.push('Hva skjedde: '+(known.length?known.length+' symboler har avsluttede handler'+(a.missing?', '+a.missing+' mangler fullt grunnlag':'')+'.':'boten venter på gode nok signaler og tar ikke handler uten dem.'));
 return lines;
}
function update(symbols,meta,now=Date.now()){
 const daily=root.document?.getElementById('dailySummaryBody');
 if(daily){try{daily.innerHTML=summarize(collect(symbols,meta,now)).map(l=>'<p>'+escapeHtml(l)+'</p>').join('');}catch(e){}}
 const totals=root.document?.getElementById('simpleTotals');
 const bars=root.document?.getElementById('simpleBars');
 const foot=root.document?.getElementById('simpleResultsFoot');
 if(!totals||!bars)return;
 const a=collect(symbols,meta,now);
 const statusNode=root.document?.getElementById('simpleResultsStatus');
 const full=a.coverageState==='OK';
 const haveSubtotal=a.metaOk&&a.knownCount>0;
 const realized=haveSubtotal?a.knownRealized:null;
 let coverageText=!a.metaOk?'Avstemming utilgjengelig eller utdatert':
   full?'Resultatgrunnlag avstemt':
   'Regnskap ufullstendig · '+a.missing+' ufullstendige symboler'+
   (a.omitted===null?' · ukjent raddekning':a.omitted>0?' · '+a.omitted+' utelatte rader':'')+
   ' · avstemt delsum, ikke samlet resultat';
 if(!a.openComplete)coverageText+=' · Åpent resultat uavklart';
 if(statusNode){statusNode.textContent=coverageText;
   statusNode.dataset.state=full&&!a.openComplete?'INCOMPLETE':a.coverageState;}
 const openSum=a.open>0&&a.openComplete?a.knownOpen:null;
 const tile=(title,value,sub,cls='')=>'<div class="simpleTile"><div class="simpleTileLabel">'+escapeHtml(title)+'</div><strong class="'+cls+'">'+escapeHtml(value)+'</strong><small>'+escapeHtml(sub)+'</small></div>';
 totals.innerHTML=tile(full?'Realisert · 7 dager':'Avstemt delsum · 7 dager',
   haveSubtotal?cash(realized):full?'Ingen avsluttede':'Ikke komplett',
   full?'Realisert bruttoresultat, før gebyrer':haveSubtotal?'Kun kjente bruttoresultater, ikke kontototal':'Avventer verifisert grunnlag',
   haveSubtotal?(realized>0?'simpleGood':realized<0?'simpleBad':''):'')
   +tile('Åpne posisjoner',a.openComplete?a.open+' posisjon'+(a.open===1?'':'er'):'Ikke avstemt',
     openSum===null?(a.openComplete?'Ingen åpne posisjoner':'Verdi ikke oppdatert'):cash(openSum)+' i løpende gevinst/tap')
   +tile('Resultater med datagrunnlag',(a.metaOk?a.knownCount:0)+' symboler',a.missing?'Ufullstendige: '+a.missing:full?'Kun verifiserte beløp':'Dekning ikke komplett');
 const known=a.metaOk?a.entries.filter(x=>x.realized!==null).sort((x,y)=>Math.abs(y.realized)-Math.abs(x.realized)):[];
 const display=known.slice(0,12),max=Math.max(0.01,...display.map(x=>Math.abs(x.realized)));
 bars.innerHTML=display.length?display.map(x=>{
   const positive=x.realized>0,negative=x.realized<0;
   const width=Math.max(1,Math.round(Math.abs(x.realized)/max*100));
   return '<div class="simpleBarRow"><button type="button" data-simple-chart="'+escapeHtml(x.symbol)+'" title="Åpne graf for '+escapeHtml(x.symbol)+'">'+escapeHtml(x.symbol)+'</button><div class="simpleBarTrack"><div class="simpleBarFill '+(positive?'simpleGreen':negative?'simpleRed':'simpleNeutral')+'" style="width:'+width+'%"></div></div><b class="'+(positive?'simpleGood':negative?'simpleBad':'')+'">'+escapeHtml(cash(x.realized))+'</b></div>';
 }).join(''):'<p class="simpleNoResults">Ingen verifiserte salgsresultater å tegne ennå. Kjøp og signaler alene er ikke gevinst.</p>';
 bars.querySelectorAll('[data-simple-chart]').forEach(button=>button.addEventListener('click',()=>root.openMarketTerminal?.(button.dataset.simpleChart)));
 if(foot)foot.textContent=coverageText+'. '
 +'Grønn/rød graf er realisert P/L på Alpaca PAPER-kontoen (inkl. eventuelle manuelle handler), ikke bare botens egne handler. '
 +'Åpne posisjoner og ufullstendige beregninger holdes utenfor stolpene. Visningen viser de 12 største kjente utslagene. Beløpene er før gebyrer.';
}
const api={collect,update,cash,summarize};
if(typeof module!=='undefined'&&module.exports)module.exports=api;
else root.TradingSimpleResults=api;
})(typeof window!=='undefined'?window:globalThis);
