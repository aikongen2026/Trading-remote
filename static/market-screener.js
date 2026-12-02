/* Official TradingView screener, loaded only on request in an isolated frame.
 * No account data or symbol holdings are passed to the external widget. */
(function () {
  'use strict';
  const config = Object.freeze({width:'100%',height:'100%',defaultColumn:'overview',
    defaultScreen:'general',market:'america',showToolbar:true,colorTheme:'dark',
    locale:'en',isTransparent:false});
  // This is the iframe URL produced by TradingView's official screener embed
  // script. Third-party code runs on its own origin, never in our dashboard.
  function widgetUrl() {
    const {locale,...settings}=config;
    return 'https://www.tradingview-widget.com/embed-widget/screener/?locale='+locale+
      '#'+encodeURIComponent(JSON.stringify({...settings,enableScrolling:true}));
  }
  if (typeof module !== 'undefined' && module.exports) module.exports={config,widgetUrl};
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  const overlay=document.getElementById('mtOverlay'),button=document.getElementById('mtExternal');
  const panel=document.getElementById('mtExternalPanel'),host=document.getElementById('mtExternalHost');
  const workspace=document.getElementById('mtChartWorkspace'),status=document.getElementById('mtExternalStatus');
  if (!overlay || !button || !panel || !host || !workspace) return;
  let opened=false;
  function close() {
    opened=false;
    host.replaceChildren(); // Stop the external iframe and its refresh work.
    panel.hidden=true;workspace.hidden=false;
    button.textContent='TradingView screener';button.setAttribute('aria-expanded','false');
    if(status)status.textContent='Lastes når du åpner denne fanen.';
  }
  function open() {
    if (overlay.hidden || opened) return;
    opened=true;workspace.hidden=true;panel.hidden=false;
    button.textContent='Tilbake til graf';button.setAttribute('aria-expanded','true');
    const frame=document.createElement('iframe');
    frame.title='TradingView Stock Screener';frame.referrerPolicy='no-referrer';
    frame.setAttribute('sandbox','allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox');
    frame.src=widgetUrl();
    host.replaceChildren(frame);
    if(status)status.textContent='TradingView leverer data og filtre i denne visningen. Hvis innholdet ikke lastes, bruk «Åpne hele screeneren». Kurser kan være forsinket.';
  }
  button.addEventListener('click',()=>opened?close():open());
  new MutationObserver(()=>{if(overlay.hidden && opened)close();}).observe(overlay,{attributes:true,attributeFilter:['hidden']});
})();
