(function(){
'use strict';
var data=null,mode='week';
var COL={aksjer:'#3de3ff',etf:'#b08cff',krypto:'#ffb347',spy:'#9aa7b4'};
var NAME={aksjer:'Trend aksjer',etf:'Trend ETF',krypto:'Trend krypto',spy:'SPY kjøp og hold'};
function $(id){return document.getElementById(id)}
function num(v,d){return v==null||isNaN(v)?'-':Number(v).toFixed(d==null?2:d)}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function bars(rows,key,unit){
  if(!rows||!rows.length)return '<div class="empty">Ikke nok data ennå.</div>';
  var W=640,H=220,pl=44,pb=34,pt=10,n=rows.length;
  var vals=rows.map(function(r){return Number(r[key])||0});
  var mx=Math.max.apply(null,vals.concat([0])),mn=Math.min.apply(null,vals.concat([0]));
  if(mx===mn){mx+=1;mn-=1}
  var y=function(v){return pt+(mx-v)/(mx-mn)*(H-pt-pb)};
  var bw=Math.max(4,(W-pl-8)/n-4),s='<svg viewBox="0 0 '+W+' '+H+'" role="img">';
  s+='<line x1="'+pl+'" x2="'+W+'" y1="'+y(0)+'" y2="'+y(0)+'" stroke="#5b6b7a"/>';
  s+='<text x="2" y="'+(y(mx)+10)+'" fill="#9aa7b4" font-size="10">'+num(mx,0)+unit+'</text>';
  s+='<text x="2" y="'+y(mn)+'" fill="#9aa7b4" font-size="10">'+num(mn,0)+unit+'</text>';
  rows.forEach(function(r,i){
    var v=vals[i],x=pl+i*((W-pl-8)/n)+2,y0=y(0),y1=y(v);
    s+='<rect x="'+x+'" y="'+Math.min(y0,y1)+'" width="'+bw+'" height="'+Math.max(1,Math.abs(y1-y0))+'" fill="'+(v>=0?'#2ecc71':'#ff5d5d')+'"><title>'+esc(r.period)+': '+num(v)+unit+'</title></rect>';
    if(n<=14||i%Math.ceil(n/12)===0)s+='<text x="'+(x+bw/2)+'" y="'+(H-pb+14)+'" fill="#9aa7b4" font-size="9" text-anchor="middle">'+esc(String(r.period).slice(-7))+'</text>';
  });
  return s+'</svg>';
}
function lines(chart){
  var keys=Object.keys(chart).filter(function(k){return chart[k]&&chart[k].length>1});
  if(!keys.length)return '<div class="empty">Skyggesammenligningen trenger minst to dager med data.</div>';
  var all=[],days={};
  keys.forEach(function(k){chart[k].forEach(function(p){all.push(p[1]);days[p[0]]=1})});
  var ds=Object.keys(days).sort(),W=640,H=220,pl=44,pb=26,pt=10;
  var mx=Math.max.apply(null,all.concat([100])),mn=Math.min.apply(null,all.concat([100]));
  if(mx===mn){mx+=1;mn-=1}
  var x=function(d){return pl+ds.indexOf(d)/Math.max(1,ds.length-1)*(W-pl-8)};
  var y=function(v){return pt+(mx-v)/(mx-mn)*(H-pt-pb)};
  var s='<svg viewBox="0 0 '+W+' '+H+'" role="img"><line x1="'+pl+'" x2="'+W+'" y1="'+y(100)+'" y2="'+y(100)+'" stroke="#5b6b7a" stroke-dasharray="3 3"/>';
  s+='<text x="2" y="'+(y(mx)+10)+'" fill="#9aa7b4" font-size="10">'+num(mx,1)+'</text><text x="2" y="'+y(mn)+'" fill="#9aa7b4" font-size="10">'+num(mn,1)+'</text>';
  s+='<text x="'+pl+'" y="'+(H-6)+'" fill="#9aa7b4" font-size="9">'+esc(ds[0])+'</text><text x="'+W+'" y="'+(H-6)+'" fill="#9aa7b4" font-size="9" text-anchor="end">'+esc(ds[ds.length-1])+'</text>';
  keys.forEach(function(k){
    var pts=chart[k].map(function(p){return x(p[0]).toFixed(1)+','+y(p[1]).toFixed(1)}).join(' ');
    s+='<polyline fill="none" stroke="'+COL[k]+'" stroke-width="'+(k==='spy'?2.2:1.8)+'" points="'+pts+'"/>';
  });
  $('perfLegend').innerHTML=keys.map(function(k){return '<span><i style="background:'+COL[k]+'"></i>'+NAME[k]+'</span>'}).join('');
  return s+'</svg>';
}
function render(){
  if(!data)return;
  var acc=data.account||{},tr=data.trend||{};
  var rows=(mode==='week'?acc.weekly:acc.monthly)||[];
  $('perfAccountChart').innerHTML=acc.available?bars(rows,'pnl_usd',' $'):'<div class="empty">Venter på Alpaca-historikk.</div>';
  $('perfTrendChart').innerHTML=lines(tr.chart||{});
  var src=(mode==='week'?tr.weekly:tr.monthly)||{};
  var periods={};
  Object.keys(src).forEach(function(k){(src[k]||[]).forEach(function(r){(periods[r.period]=periods[r.period]||{})[k]=r.ret_pct})});
  var ps=Object.keys(periods).sort().slice(-12).reverse();
  var h='<table><thead><tr><th>Periode</th><th>Trend aksjer</th><th>Trend ETF</th><th>Trend krypto</th><th>SPY</th></tr></thead><tbody>';
  h+=ps.map(function(p){var r=periods[p];return '<tr><td>'+esc(p)+'</td>'+['aksjer','etf','krypto','spy'].map(function(k){return '<td>'+(r[k]==null?'-':num(r[k])+' %')+'</td>'}).join('')+'</tr>'}).join('');
  $('perfTrendTable').innerHTML=ps.length?h+'</tbody></table>':'';
  $('perfWeek').setAttribute('aria-pressed',mode==='week');$('perfMonth').setAttribute('aria-pressed',mode==='month');
}
function load(){
  fetch('/api/performance',{cache:'no-store'}).then(function(r){if(r.status===401){return null}return r.json()}).then(function(d){
    if(!d||!d.ok){$('perfStatus').textContent='Utilgjengelig';return}
    data=d;var tr=d.trend||{},rp=tr.return_pct||{};
    $('perfStatus').textContent=tr.days?('Skygge: aksjer '+num(rp.aksjer)+' % mot SPY '+num(rp.spy)+' % (siden '+(tr.since||'-')+')'):'Skygge starter snart';
    var ex=d.explain||{};if(ex.realized)$('perfExRealized').textContent=ex.realized;if(ex.unrealized)$('perfExUnreal').textContent=ex.unrealized;
    var u=d.unrealized||{};$('perfUnrealNow').textContent=u.positions?('Urealisert nå: '+num(u.usd)+' $ på '+u.positions+' åpne posisjoner. '+(ex.where||'')):(ex.where||'Ingen åpne posisjoner.');
    var st=d.study;if(st)$('perfStudy').textContent=st.title+': '+st.rows.map(function(r){return r.name+' '+num(r.annual_pct,1)+' %/år (maks fall '+num(r.max_drawdown_pct,1)+' %)'}).join(' · ')+'. '+st.note;
    render();
  }).catch(function(){var e=$('perfStatus');if(e)e.textContent='Utilgjengelig'});
}
function init(){
  if(!$('perfCard'))return;
  $('perfWeek').onclick=function(){mode='week';render()};
  $('perfMonth').onclick=function(){mode='month';render()};
  load();setInterval(function(){if(!document.hidden)load()},300000);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
