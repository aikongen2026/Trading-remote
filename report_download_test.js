/* Exercise report download flow with native streaming-shaped test doubles.
 * No real network, browser folder or service is accessed. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('./static/report-download.js', 'utf8');
const key = 'tradingbot-analysis-job';
const tick = () => new Promise(resolve => setImmediate(resolve));
const json = (data, status=200) => ({ok:status>=200 && status<300,status,json:async()=>data});
const ready = (extra={}) => ({phase:'ready',id:'synthetic/job',days:3,filename:'synthetic.zip',size_bytes:5,...extra});

async function harness(options={}) {
  const messages=[], links=[], requests=[], store=new Map();
  if(options.savedJob)store.set(key,options.savedJob);
  const elements={};
  for(const id of ['analysisStatus','analysisStorage','analysisFolder','analysisDownload','exportDays']) {
    let text='';
    elements[id]={disabled:false,value:id==='exportDays'?'3':'',
      get textContent(){return text},
      set textContent(value){text=String(value);if(id==='analysisStatus')messages.push(text)}
    };
  }
  const document={
    getElementById:id=>elements[id]||null,
    createElement:tag=>{
      assert.equal(tag,'a');
      const link={href:'',download:'',click(){links.push({href:this.href,download:this.download})},remove(){this.removed=true}};
      return link;
    },
    body:{appendChild:()=>{}}
  };
  const window={};
  if(options.folder)window.showDirectoryPicker=async()=>options.folder;
  const fetch=async(url,init={})=>{
    requests.push({url,init});
    assert.equal(init.credentials,'same-origin');
    assert.equal(init.cache,'no-store');
    if(url==='/api/report-storage')return json({connected:!!options.cloudConnected,reports_uploaded_by_server:false});
    if(options.fetch)return options.fetch(url,init,{elements,messages,requests});
    throw new Error('Unexpected request '+url);
  };
  const context={window,document,fetch,sessionStorage:{getItem:k=>store.get(k)||null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)},
    setTimeout:callback=>{setImmediate(callback);return 1}, Date, Uint8Array, console};
  vm.createContext(context);
  vm.runInContext(source,context,{filename:'report-download.js'});
  await tick();await tick();
  return {window,elements,messages,links,requests,store};
}

function folderDouble({permission='granted',existing=false,writableError=false,writeError=false}={}) {
  const writes=[], removed=[], calls=[];
  let closed=false, aborted=false, writing=false, created=false;
  const writable={
    async write(chunk){
      assert.equal(writing,false,'One write at a time');writing=true;writes.push(chunk);
      await tick();writing=false;
      if(writeError)throw new Error('synthetic local disk full');
    },
    async close(){closed=true},async abort(){aborted=true}
  };
  const folder={name:'Lagring',async queryPermission(){calls.push('queryPermission');return permission},
    async requestPermission(){calls.push('requestPermission');return permission},
    async getFileHandle(name,opts){
      calls.push(opts?.create?'createFile':'checkExisting');
      if(!opts?.create && !existing){const error=new Error('absent');error.name='NotFoundError';throw error}
      if(opts?.create)created=true;
      return {async createWritable(){calls.push('createWritable');if(writableError)throw new Error('synthetic write access error');return writable}};
    },
    async removeEntry(name){removed.push(name)}
  };
  return {folder,writes,removed,calls,get closed(){return closed},get aborted(){return aborted},get writing(){return writing},get created(){return created}};
}

function streamDouble(chunks,{state,readErrorAt=-1}={}) {
  let index=0,cancelled=false;
  return {ok:true,
    body:{getReader:()=>({async read(){
      if(state)assert.equal(state.writing,false,'Read must respect disk-write backpressure');
      if(index===readErrorAt)throw new Error('synthetic interrupted network');
      return index<chunks.length?{done:false,value:chunks[index++]}:{done:true};
    },async cancel(){cancelled=true}})},
    blob(){throw new Error('ZIP must never be buffered into a Blob')},
    arrayBuffer(){throw new Error('ZIP must never be buffered into an ArrayBuffer')},
    get cancelled(){return cancelled}
  };
}

async function testNormalDownloadPollsThenNavigatesWithoutBufferingZip() {
  let polls=0,starts=0;
  const h=await harness({fetch:async(url,init,{elements})=>{
    if(url==='/api/analysis/start'){
      starts++;
      assert.equal(init.method,'POST');assert.deepEqual(JSON.parse(init.body),{days:3});
      assert.equal(elements.analysisDownload.disabled,true);
      return json({phase:'building',id:'synthetic/job',days:3},202);
    }
    assert.equal(url,'/api/analysis/status?job=synthetic%2Fjob');
    return json(++polls===1?{phase:'building',id:'synthetic/job',days:3}:ready());
  }});
  await Promise.all([h.window.downloadAnalysis(),h.window.downloadAnalysis()]);
  assert.equal(starts,1);assert.equal(polls,2);
  assert.deepEqual(h.links,[{href:'/api/export?job=synthetic%2Fjob',download:'synthetic.zip'}]);
  assert.equal(h.requests.filter(r=>r.url.startsWith('/api/export')).length,0);
  assert.match(h.messages.at(-1),/nedlastingen er startet/);
  assert.ok(!h.messages.some(text=>text.startsWith('Lagret:')));
  assert.equal(h.store.has(key),false);
  assert.equal(h.elements.analysisDownload.disabled,false);
}

async function testMemoryDenialAndFailedBuildNeverDownloadOrClaimSaved() {
  for(const denied of [json({error:'MEMORY_HEADROOM_LOW'},503),json({phase:'error',error:'report_build_failed',id:'failed'})]){
    const h=await harness({fetch:async url=>{assert.equal(url,'/api/analysis/start');return denied}});
    await h.window.downloadAnalysis();
    assert.equal(h.links.length,0);
    assert.equal(h.requests.filter(r=>r.url.startsWith('/api/export')).length,0);
    assert.ok(!h.messages.some(text=>text.startsWith('Lagret:')));
    assert.equal(h.elements.analysisDownload.disabled,false);
    assert.match(h.messages.at(-1),/arbeidsminne|ikke bygges/);
  }
}

async function testAuthFailureIsExplainedAndDoesNotStartDownload() {
  const h=await harness({fetch:async()=>json({error:'login_required'},401)});
  await h.window.downloadAnalysis();
  assert.match(h.messages.at(-1),/Logg inn på nytt/);
  assert.equal(h.links.length,0);
}

async function testLocalFolderStreamsWithBackpressureAndOnlyClaimsLocalSave() {
  const state=folderDouble();
  const chunks=[new Uint8Array([80,75]),new Uint8Array([1,2,3])];
  const stream=streamDouble(chunks,{state});
  const h=await harness({folder:state.folder,fetch:async url=>url==='/api/analysis/start'?json(ready()):stream});
  await h.window.chooseReportFolder();
  assert.match(h.elements.analysisStorage.textContent,/Lagringsmappe på denne PC-en: Lagring/);
  await h.window.downloadAnalysis();
  assert.equal(state.writes.length,2);
  assert.equal(state.writes[0],chunks[0]);assert.equal(state.writes[1],chunks[1]);
  assert.equal(state.closed,true);assert.equal(state.aborted,false);
  assert.equal(h.links.length,0);
  assert.ok(h.messages.some(text=>/Overf.rer.*synthetic.zip.*Lagring/.test(text)),'Show actual transfer phase and destination');
  assert.match(h.messages.at(-1),/Lagret: synthetic.zip i Lagring.*Hvis mappen ligger i OneDrive.*synkronisering av PC-en/);
  assert.ok(!h.messages.at(-1).includes('lastet opp'));
  assert.equal(h.store.has(key),false);
}

async function testInterruptedOrShortDownloadAbortsAndDeletesOnlyPartialOutput() {
  for(const readErrorAt of [-1,1]){
    const state=folderDouble();
    const stream=streamDouble([new Uint8Array([80,75])],{state,readErrorAt});
    const h=await harness({folder:state.folder,fetch:async url=>url==='/api/analysis/start'?json(ready()):stream});
    await h.window.chooseReportFolder();await h.window.downloadAnalysis();
    assert.equal(state.closed,false);assert.equal(state.aborted,true);
    assert.equal(stream.cancelled,true);
    assert.deepEqual(state.removed,['synthetic.zip']);
    assert.ok(!h.messages.some(text=>text.startsWith('Lagret:')));
    assert.equal(h.elements.analysisDownload.disabled,false);
  }
}

async function testExistingOutputIsNeverOverwrittenOrDeleted() {
  const state=folderDouble({existing:true});
  const h=await harness({folder:state.folder,fetch:async url=>{assert.equal(url,'/api/analysis/start');return json(ready())}});
  await h.window.chooseReportFolder();await h.window.downloadAnalysis();
  assert.equal(state.created,false);assert.equal(state.writes.length,0);
  assert.equal(state.removed.length,0);
  assert.match(h.messages.at(-1),/ikke overskrevet/);
}

async function testWritableCreationFailureCleansNewEmptyFile() {
  const state=folderDouble({writableError:true});
  const h=await harness({folder:state.folder,fetch:async url=>{assert.equal(url,'/api/analysis/start');return json(ready())}});
  await h.window.chooseReportFolder();await h.window.downloadAnalysis();
  assert.equal(state.created,true);
  assert.deepEqual(state.removed,['synthetic.zip']);
  assert.ok(!h.messages.some(text=>text.startsWith('Lagret:')));
}

async function testLocalDiskWriteFailureCancelsNetworkAndRemovesPartialFile() {
  const state=folderDouble({writeError:true});
  const stream=streamDouble([new Uint8Array([80,75]),new Uint8Array([1,2,3])],{state});
  const h=await harness({folder:state.folder,fetch:async url=>url==='/api/analysis/start'?json(ready()):stream});
  await h.window.chooseReportFolder();await h.window.downloadAnalysis();
  assert.equal(stream.cancelled,true);assert.equal(state.aborted,true);
  assert.equal(state.closed,false);assert.equal(state.writes.length,1);
  assert.deepEqual(state.removed,['synthetic.zip']);
  assert.ok(!h.messages.some(text=>text.startsWith('Lagret:')));
}

async function testFolderPermissionDenialUsesOrdinaryDownloadWithoutWritingFolder() {
  const state=folderDouble({permission:'denied'});
  const h=await harness({folder:state.folder,fetch:async url=>{
    assert.equal(url,'/api/analysis/start');return json(ready());
  }});
  await h.window.chooseReportFolder();await h.window.downloadAnalysis();
  assert.ok(state.calls.includes('requestPermission'));
  assert.equal(h.requests.filter(r=>r.url==='/api/analysis/start').length,1);
  assert.equal(state.created,false);
  assert.equal(state.writes.length,0);
  assert.equal(h.links.length,1);
  assert.match(h.messages.at(-1),/nedlastingen er startet/);
}

async function testServerElapsedTimeSurvivesReload() {
  const h=await harness({savedJob:'existing',fetch:async url=>{
    assert.equal(url,'/api/analysis/status?job=existing');
    return json(ready({id:'existing'}));
  }});
  // Reload starts from the stored job rather than starting another report.
  const h2=await harness({fetch:async url=>url==='/api/analysis/start'?
    json({phase:'building',id:'elapsed-job',days:3,elapsed_seconds:125,stage:'DECISION_JOURNAL'},202):
    json(ready({id:'elapsed-job'}))});
  await h2.window.downloadAnalysis();
  assert.ok(h2.messages.some(text=>/125 sekunder/.test(text)));
  assert.equal(h.links.length,1);
}

async function testReloadResumesExistingJobWithoutStartingAnotherReport() {
  const h=await harness({savedJob:'existing',fetch:async url=>{
    assert.equal(url,'/api/analysis/status?job=existing');
    return json(ready({id:'existing'}));
  }});
  await tick();
  assert.equal(h.requests.filter(r=>r.url==='/api/analysis/start').length,0);
  assert.equal(h.links.length,1);
  assert.equal(h.links[0].href,'/api/export?job=existing');
  assert.equal(h.store.has(key),false);
}

async function testUnsupportedPickerKeepsOrdinaryDownloadAvailable() {
  const h=await harness({cloudConnected:true});
  assert.match(h.elements.analysisStorage.textContent,/Skybackup er tilkoblet.*nedlastingsmappe/);
  await h.window.chooseReportFolder();
  assert.match(h.messages.at(-1),/Lagre som.*OneDrive/);
  assert.equal(h.elements.analysisDownload.disabled,false);
}

(async()=>{
  const tests=[testNormalDownloadPollsThenNavigatesWithoutBufferingZip,
    testMemoryDenialAndFailedBuildNeverDownloadOrClaimSaved,testAuthFailureIsExplainedAndDoesNotStartDownload,
    testLocalFolderStreamsWithBackpressureAndOnlyClaimsLocalSave,testInterruptedOrShortDownloadAbortsAndDeletesOnlyPartialOutput,
    testExistingOutputIsNeverOverwrittenOrDeleted,testWritableCreationFailureCleansNewEmptyFile,
    testLocalDiskWriteFailureCancelsNetworkAndRemovesPartialFile,testFolderPermissionDenialUsesOrdinaryDownloadWithoutWritingFolder,testServerElapsedTimeSurvivesReload,
    testReloadResumesExistingJobWithoutStartingAnotherReport,testUnsupportedPickerKeepsOrdinaryDownloadAvailable];
  for(const test of tests){await test();console.log('PASS '+test.name)}
  console.log(tests.length+' report download regressions passed.');
})().catch(error=>{console.error(error);process.exitCode=1});
