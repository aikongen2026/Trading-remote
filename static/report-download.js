/* Reports use small polling responses and stream to disk; no ZIP Blob in RAM. */
(function () {
  'use strict';
  let busy = false;
  let folder = null;
  const stateKey = 'tradingbot-analysis-job';
  const el = id => document.getElementById(id);
  const message = text => { if (el('analysisStatus')) el('analysisStatus').textContent = text; };
  const errors = {
    heavy_work_in_progress: 'En annen analyse eller sikkerhetskopi pågår. Prøv igjen om litt.',
    export_in_progress: 'En rapport bygges allerede. Vent til den er ferdig.',
    another_report_in_progress: 'En rapport for en annen periode bygges allerede. Vent til den er ferdig.',
    REPORT_MEMORY_PRESSURE: 'Rapporten ble stoppet før minnet ble fullt. Prøv igjen når belastningen er lavere.',
    MEMORY_HEADROOM_LOW: 'For lite ledig arbeidsminne akkurat nå. Ingen rapport startet. Prøv igjen om litt.',
    MEMORY_PRESSURE: 'For lite ledig arbeidsminne akkurat nå. Ingen rapport startet. Prøv igjen om litt.',
    MEMORY_STATUS_UNAVAILABLE: 'Minnekontrollen er utilgjengelig. Rapporten er satt på vent for å beskytte driften.',
    REPORT_TEMPORARY_SPACE_LOW: 'For lite midlertidig plass til hele rapporten. Kildedataene er beholdt.',
    report_temporary_space_low: 'For lite midlertidig plass til hele rapporten. Kildedataene er beholdt.',
    REPORT_ROW_TOO_LARGE: 'En historikkpost er for stor til trygg rapportbygging. Ingen ufullstendig rapport lastes ned.',
    report_expired: 'Rapporten er utløpt eller tjenesten har startet på nytt. Start en ny rapport.',
    report_build_failed: 'Rapporten kunne ikke bygges. Ingen ufullstendig rapport lastes ned.',
    report_download_failed: 'Overføringen mislyktes. Prøv å laste ned samme rapport igjen.',
    report_download_incomplete: 'Overføringen ble avbrutt før hele filen var lagret. Prøv samme rapport igjen.',
    report_not_ready: 'Rapporten overføres i en annen fane eller er ikke ferdig ennå.',
    report_status_unavailable: 'Rapportstatus er midlertidig utilgjengelig. Jobben kan fortsatt pågå.',
    login_required: 'Logg inn på nytt før du lager rapporten.',
    folder_permission: 'Tilgang til valgt mappe mangler. Velg OneDrive-mappen på nytt.',
    existing_file: 'En fil med samme navn finnes allerede. Den ble ikke overskrevet.'
  };
  const errorText = code => errors[code] || 'Rapporten kunne ikke fullføres. Prøv igjen; kildedataene er beholdt.';

  async function savedFolder(value) {
    if (!window.indexedDB) return null;
    return new Promise((resolve, reject) => {
      const opening = indexedDB.open('tradingbot-report-folder', 1);
      opening.onupgradeneeded = () => opening.result.createObjectStore('settings');
      opening.onerror = () => reject(opening.error);
      opening.onsuccess = () => {
        const db = opening.result;
        const tx = db.transaction('settings', value ? 'readwrite' : 'readonly');
        const req = value ? tx.objectStore('settings').put(value, 'folder') : tx.objectStore('settings').get('folder');
        let result = null;
        req.onsuccess = () => { result = value || req.result || null; };
        tx.oncomplete = () => { db.close(); resolve(result); };
        tx.onerror = () => { db.close(); reject(tx.error); };
      };
    });
  }

  function showFolder() {
    if (!el('analysisStorage')) return;
    if (folder) {
      el('analysisStorage').textContent = 'Lagringsmappe på denne PC-en: ' + folder.name +
        '. Velg OneDrive – Straye AS / AI / TR bots / Lagring for synkronisering til OneDrive.';
      el('analysisFolder').textContent = 'Bytt rapportmappe';
    }
  }

  window.chooseReportFolder = async function () {
    if (busy) return;
    if (typeof window.showDirectoryPicker !== 'function') {
      message('Denne nettleseren støtter vanlig nedlasting. Velg «Lagre som» og OneDrive – Straye AS / AI / TR bots / Lagring.');
      return;
    }
    try {
      folder = await window.showDirectoryPicker({id: 'tradingbot-reports', mode: 'readwrite'});
      try { await savedFolder(folder); } catch (_) { /* Session selection still works. */ }
      showFolder();
      message('Mappen er valgt. Nye rapporter lagres her. Hvis mappen ligger i OneDrive, håndterer OneDrive-programmet synkroniseringen.');
    } catch (e) {
      if (e.name !== 'AbortError') message('Mappen kunne ikke velges. Du kan fortsatt laste ned rapporten på vanlig måte.');
    }
  };

  async function jsonRequest(url, options) {
    const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', ...options});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'report_build_failed');
    return data;
  }

  const stages = {PREPARING:'Klargjør',BROKER_HISTORY:'Henter meglerhistorikk',
    DECISION_JOURNAL:'Leser beslutningshistorikk',TRADE_DIAGNOSTICS:'Analyserer handler',
    MARKET_PATHS:'Henter historiske kursbaner',RUNTIME_AUDIT:'Leser kurs- og driftsarkiv',
    SHADOW_HISTORY:'Leser AI-trening',BROKER_ARCHIVE:'Leser ordrearkiv',
    ZIP_WRITING:'Komprimerer ZIP',VERIFYING:'Kontrollerer filen'};
  const mb = bytes => (bytes / (1024*1024)).toFixed(1) + ' MiB';

  async function saveReady(job) {
    const url = '/api/export?job=' + encodeURIComponent(job.id);
    if (folder) {
      if (await folder.queryPermission({mode: 'readwrite'}) !== 'granted') throw new Error('folder_permission');
      try {
        await folder.getFileHandle(job.filename);
        throw new Error('existing_file');
      } catch (e) {
        if (e.name !== 'NotFoundError') throw e;
      }
      let writable;
      let created = false;
      let bytes = 0;
      let reader;
      try {
        const target = await folder.getFileHandle(job.filename, {create: true});
        created = true;
        writable = await target.createWritable();
        const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store'});
        if (!response.ok || !response.body) throw new Error('report_download_failed');
        reader = response.body.getReader();
        let lastProgress=0;
        const progress=()=>message('Overfører ' + job.filename + ' til ' + folder.name +
          ': ' + mb(bytes) + ' av ' + mb(job.size_bytes) + ' (' +
          Math.min(100,Math.floor(100*bytes/Math.max(1,job.size_bytes))) + ' %).');
        progress();
        while (true) {
          const part = await reader.read();
          if (part.done) break;
          bytes += part.value.byteLength;
          await writable.write(part.value);
          if (Date.now()-lastProgress>=1000) { progress(); lastProgress=Date.now(); }
        }
        if (bytes !== job.size_bytes) throw new Error('report_download_incomplete');
        await writable.close();
        message('Lagret: ' + job.filename + ' i ' + folder.name + ' (' + mb(bytes) + '). Hvis mappen ligger i OneDrive, håndteres OneDrive-synkronisering av PC-en.');
      } catch (e) {
        if (reader) await reader.cancel().catch(() => {});
        if (writable) await writable.abort().catch(() => {});
        // This name was proved absent before creating the new temporary output.
        if (created) await folder.removeEntry(job.filename).catch(() => {});
        throw e;
      }
    } else {
      const link = document.createElement('a');
      link.href = url;
      link.download = job.filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      message('Rapporten er klar, og nedlastingen er startet. Velg OneDrive-mappen ved lagring.');
    }
    sessionStorage.removeItem(stateKey);
  }

  async function follow(job) {
    const started = Date.now();
    while (job.phase === 'building') {
      const stage=stages[job.stage] || 'Bygger rapport';
      const rows=Number.isFinite(job.rows_processed) ? ' · ' + job.rows_processed.toLocaleString('nb-NO') + ' bearbeidede poster' : '';
      message('Bygger rapport for ' + job.days + ' dager: ' + stage + rows + ' · ' +
        Math.floor((Date.now()-started)/1000) + ' sekunder. Filen lagres når den er klar.');
      await new Promise(resolve => setTimeout(resolve, 2500));
      job = await jsonRequest('/api/analysis/status?job=' + encodeURIComponent(job.id));
    }
    if (job.phase !== 'ready') throw new Error(job.error || 'report_build_failed');
    await saveReady(job);
  }

  function setBusy(value) {
    busy = value;
    for (const id of ['analysisDownload', 'analysisFolder', 'exportDays']) if (el(id)) el(id).disabled = value;
    if (el('analysisDownload')) el('analysisDownload').textContent = value ? 'KLARGJØR RAPPORT …' : '⇩ LAST NED ÉN AI-FIL';
  }

  window.downloadAnalysis = async function () {
    if (busy) return;
    setBusy(true);
    try {
      if (folder && await folder.queryPermission({mode: 'readwrite'}) !== 'granted') {
        if (await folder.requestPermission({mode: 'readwrite'}) !== 'granted') throw new Error('folder_permission');
      }
      const days = Math.max(1, Math.min(30, parseInt(el('exportDays').value, 10) || 7));
      message('Kontrollerer plass og arbeidsminne …');
      const job = await jsonRequest('/api/analysis/start', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({days})});
      sessionStorage.setItem(stateKey, job.id);
      await follow(job);
    } catch (e) {
      message(errorText(e.message));
    } finally { setBusy(false); }
  };

  (async function init() {
    try { folder = await savedFolder(); } catch (_) { /* No persistent folder permission. */ }
    if (folder) showFolder();
    else {
      try {
        const storage = await jsonRequest('/api/report-storage');
        if (el('analysisStorage')) el('analysisStorage').textContent =
          (storage.connected ? 'Skybackup er tilkoblet. ' : 'Automatisk skybackup er ikke tilkoblet. ') +
          'Rapporter lagres i nettleserens nedlastingsmappe inntil du velger en lokal OneDrive-mappe.';
      } catch (_) {
        if (el('analysisStorage')) el('analysisStorage').textContent = 'Velg en lokal OneDrive-mappe, eller bruk vanlig nedlasting. Skybackupstatus er utilgjengelig.';
      }
    }
    const jobId = sessionStorage.getItem(stateKey);
    if (jobId) {
      try {
        const job = await jsonRequest('/api/analysis/status?job=' + encodeURIComponent(jobId));
        if (job.phase === 'building' || job.phase === 'ready') {
          setBusy(true);
          await follow(job);
        } else sessionStorage.removeItem(stateKey);
      } catch (e) { message(errorText(e.message)); }
      finally { setBusy(false); }
    }
  })();
})();
