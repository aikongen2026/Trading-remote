/* External code isolation and iframe lifetime. No external network. */
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const {widgetUrl,config}=require('./static/market-screener.js');
const source=widgetUrl();
assert.equal(new URL(source).origin,'https://www.tradingview-widget.com');
assert.equal(new URL(source).pathname,'/embed-widget/screener/');
assert.equal(config.market,'america');
assert.ok(!/account|position|api.key|token|authorization/i.test(source));
const nodes={},observers=[];
for(const id of ['mtOverlay','mtExternal','mtExternalPanel','mtExternalHost','mtChartWorkspace','mtExternalStatus']) {
  nodes[id]={hidden:id==='mtOverlay'||id==='mtExternalPanel',children:[],attributes:{},events:{},
    replaceChildren(...children){this.children=children;},
    setAttribute(key,value){this.attributes[key]=value;},
    addEventListener(name,fn){this.events[name]=fn;}};
}
const document={getElementById:id=>nodes[id],createElement:tag=>({tagName:tag,attributes:{},setAttribute(key,value){this.attributes[key]=value;}})};
vm.runInNewContext(fs.readFileSync('./static/market-screener.js','utf8'),{
  window:{},document,MutationObserver:class {constructor(fn){observers.push(fn);}observe(){}}
});
assert.equal(nodes.mtExternalHost.children.length,0,'No iframe or remote code on dashboard load');
nodes.mtExternal.events.click();assert.equal(nodes.mtExternalHost.children.length,0,'Closed dialog cannot load widget');
nodes.mtOverlay.hidden=false;nodes.mtExternal.events.click();
assert.equal(nodes.mtExternalHost.children.length,1);
const frame=nodes.mtExternalHost.children[0];
assert.equal(frame.tagName,'iframe');assert.equal(frame.referrerPolicy,'no-referrer');
assert.ok(frame.attributes.sandbox.includes('allow-scripts'));
assert.equal(frame.src,source);assert.ok(!frame.srcdoc,'No external code executes with app origin');
assert.equal(nodes.mtChartWorkspace.hidden,true);
nodes.mtExternal.events.click();
assert.equal(nodes.mtExternalHost.children.length,0,'Returning to chart disposes external work');
assert.equal(nodes.mtChartWorkspace.hidden,false);
nodes.mtExternal.events.click();nodes.mtOverlay.hidden=true;observers[0]();
assert.equal(nodes.mtExternalHost.children.length,0,'Closing overlay disposes the widget');
assert.equal(nodes.mtChartWorkspace.hidden,false);
assert.equal(nodes.mtExternal.attributes['aria-expanded'],'false');
console.log('market_screener_test: isolation, lazy loading and disposal passed');
