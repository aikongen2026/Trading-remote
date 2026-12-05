'use strict';
// A local research comparison never starts trading or changes a strategy.
let researchPollTimer = null;
let researchRequest = null, researchAbort = null, researchGeneration = 0;
let researchWatch = false, researchLoginRequired = false;
function stopResearchPolling() {
  clearTimeout(researchPollTimer); researchPollTimer = null; researchGeneration++;
  if (researchAbort) researchAbort.abort();
  researchAbort = null; researchRequest = null;
}
function researchCell(row, text) {
  const td = document.createElement('td'); td.textContent = text; row.appendChild(td);
}
async function showResearch(force = false) {
  researchWatch = true;
  if (document.hidden || researchLoginRequired) return;
  if (researchRequest) {
    if (!force) return researchRequest;
    await researchRequest;
  }
  if (document.hidden || researchLoginRequired) return;
  if (researchRequest) return researchRequest;
  clearTimeout(researchPollTimer); researchPollTimer = null;
  const controller = new AbortController(), generation = ++researchGeneration;
  researchAbort = controller;
  const current = () => !document.hidden && !controller.signal.aborted && generation === researchGeneration;
  const pending = (async () => {
    try {
      const response = await apiFetch('/api/research', {signal: controller.signal});
      if (!current() || !response.ok) return;
      const data = await response.json();
      if (!current()) return;
      renderResearch(data);
      if (data.busy) researchPollTimer = setTimeout(() => { researchPollTimer = null; showResearch(); }, 3000);
    } catch (error) {
      if (error?.name === 'AbortError' || !current()) return;
      if (error?.message === 'login_required') {
        researchLoginRequired = true; stopResearchPolling();
      }
      document.getElementById('researchState').textContent = error?.message === 'login_required' ?
        'Økten er utløpt. Logg inn i appen på nytt.' : 'Kunne ikke hente forskningsresultatet. Jobben fortsetter på serveren.';
    }
  })();
  researchRequest = pending;
  try { return await pending; }
  finally { if (researchRequest === pending) { researchRequest = null; researchAbort = null; } }
}
function renderResearch(data) {
  const output = document.getElementById('researchState');
  const body = document.getElementById('researchRows');
  if (data.busy) {
    output.textContent = 'Tester lokale prisdata. Ingen ordre sendes.';
    return;
  }
  if (data.error) { output.textContent = 'Testen kunne ikke fullføres: ' + data.error; return; }
  const results = data.results || {};
  const actual = data.realized_review || {};
  document.getElementById('researchActual').textContent = actual.available ?
    'Siste 7 dager: ' + actual.bot_closed_legs + ' avsluttede bot-deler, brutto ' + actual.bot_gross_usd.toFixed(2) + ' USD. Manuelt/uavklart: ' + actual.manual_or_unattributed_gross_usd.toFixed(2) + ' USD. Netto etter alle gebyrer er ikke verifisert.' :
    'Venter på lokal meglerhistorikk for å skille bot-handler fra manuelle posisjoner.';
  const symbols = results.symbols || {};
  body.replaceChildren();
  let shown = 0;
  for (const [symbol, report] of Object.entries(symbols)) {
    if (report.state === 'WAIT_HISTORY') {
      const tr = document.createElement('tr');
      for (const text of [symbol, 'Samler historikk', String(report.bars) + ' minuttbarer', '—', '—', '—']) researchCell(tr, text);
      body.appendChild(tr); continue;
    }
    const choice = report.selection || {};
    const summary = document.createElement('tr');
    for (const value of [symbol, choice.state === 'SHADOW_SHORTLIST_ONLY' ? 'Forskningskandidat: ' + choice.candidate.strategy : 'Ingen kvalifisert kandidat', String(report.bars) + ' minuttbarer', '—', '—', '—']) researchCell(summary, value);
    body.appendChild(summary);
    for (const model of report.models || []) {
      const tr = document.createElement('tr'), h = model.holdout;
      const labels = {sma_reference:'SMA-referanse',trend_pullback:'Trend + tilbakefall',donchian_breakout:'Donchian-brudd',range_reversion:'Sideveis marked'};
      const label = (labels[model.strategy] || model.strategy) + ' ' + model.timeframe_minutes + 'm / ' + (model.execution === 'market' ? 'marked' : 'limitmodell') + ' / ' + (model.exit_mode === 'fixed' ? 'fast mål' : 'ATR-trailing');
      for (const text of [symbol, label, !model.data_ready ? 'Samler historikk' + (model.required_hour_bars ? ' (' + model.completed_hour_bars + '/' + model.required_hour_bars + ' timer)' : '') : String(h.trades) + (model.sufficient_samples ? '' : ' (lite utvalg)'),
        h.net_expectancy_bps == null ? '—' : (h.net_expectancy_bps / 100).toFixed(3) + '%',
        h.profit_factor == null ? '—' : h.profit_factor.toFixed(2), h.max_drawdown_pct.toFixed(3) + '%']) researchCell(tr, text);
      body.appendChild(tr); shown++;
    }
  }
  output.textContent = shown ? 'Automatisk sammenligning hver 6. time. Én kandidat velges på utviklingsdata; siste 30 % evalueres separat. Ingen automatisk ordre eller strategibytte. ' + (results.updated_at || '') : 'Venter på nok sammenhengende historikk. Avgrenset historikkinnhenting følger lagrings- og trafikkbudsjettet.';
  const evidence = results.decision_evidence;
  if (evidence) {
    output.textContent += ' Læring fra registrerte beslutninger: ' + (evidence.state || 'ukjent') + '.';
    if (evidence.error) output.textContent += ' Årsak: '+evidence.error+'.';
    if (evidence.state === 'PARTIAL_EVIDENCE') output.textContent += ' Delvis innlest utvalg; ikke komplett dekning.';
    if (evidence.state === 'EVALUATED' || evidence.state === 'PARTIAL_EVIDENCE') {
      for (const market of ['STOCK','CRYPTO']) {
        const counts = (evidence.markets || {})[market] || {};
        const ceiling = (evidence.barrier_ceiling || {})[market] || {};
        const recent = (evidence.groups || {})[market + ':recent:15m:edge_blocked'];
        output.textContent += ' ' + (market === 'STOCK' ? 'Aksjer' : 'Krypto') + ': ' +
          (counts.fresh_candidates || 0) + ' ferske kandidatrader; ' +
          (counts.labeled_15m || 0) + '/' + (counts.selected_15m || 0) + ' målte 15m-observasjoner.';
        if (ceiling.geometry_samples) output.textContent += ' Modelltak: ' + ceiling.nonpositive_even_at_model_max + '/' + ceiling.geometry_samples + ' planer uten positiv beregnet EV selv ved maksimal P(opp).';
        if (recent && recent.labeled && recent.mean_net_mark_bps != null) output.textContent += ' Nylig avviste Edge-signaler: ' + recent.labeled + ' målte, gjennomsnittlig prisutfall minus kostnadsanslag ' + (recent.mean_net_mark_bps/100).toFixed(3) + ' %. Ikke utførte handler.';
      }
      if (evidence.sample_capped) output.textContent += ' Avgrenset utvalg av nyeste loggrader.';
      if (evidence.last_eligible_utc) output.textContent += ' Siste egnet registrering: ' + evidence.last_eligible_utc + '.';
    }
  }
  const paths=evidence?.recorded_plan_paths;
  if (paths?.state) {
    output.textContent += ' | Registrerte handelsplaner: '+paths.state+'; '+(paths.opportunities ?? 'ukjent')+' muligheter. Historiske prisscenarioer, ikke utførte handler.';
    const names={immediate_45m:'Neste minutt / 45m',immediate_15m:'Neste minutt / 15m',confirm_5m_45m:'5m bekreftelse / 45m'};
    for (const [key,m] of Object.entries(paths.variants || {})) {
      const tr=document.createElement('tr');
      for (const value of ['Krypto / journal',names[key] || key,(m.measured ?? 0)+' målt / '+(m.missing ?? 0)+' mangler / '+(m.skipped ?? 0)+' avstått',m.mean_net_bps==null?'—':(m.mean_net_bps/100).toFixed(3)+'%','—','—']) researchCell(tr,value);
      body.appendChild(tr);
    }
    if (paths.empirical) output.textContent += ' Empirisk gevinstmål/stopp/tidsavslutning: '+paths.empirical.state+'; validering '+(paths.empirical.validation_passed?'bestått for kalibrering':'ikke dokumentert')+'. Ingen automatisk aktivering.';
  }
  const ai=results.trading_ai_v6;
  if (ai && ai.version) {
    output.textContent += ' | Trading Intelligence V6: '+(ai.trained_models || 0)+' trenede skyggemodeller. '+(ai.asof || '')+'.';
    for (const [name,m] of Object.entries(ai.models || {})) {
      if (!m || typeof m !== 'object') continue;
      if (m.state === 'TRAINED_SHADOW') {
        output.textContent += ' '+name+': '+m.development+'/'+m.holdout+' utvikling/test; Brier '+m.brier+' mot '+m.baseline_brier+' referanse.';
      } else {
        output.textContent += ' '+name+': '+(m.state || 'UKJENT')+'; '+(m.samples ?? 'ukjent')+' eksempler.';
      }
      const drift=m.feature_support;
      if (drift?.features) {
        const top=Object.entries(drift.features).filter(([,v])=>v.holdout_outside_4sigma>0).sort((a,b)=>b[1].holdout_outside_4sigma-a[1].holdout_outside_4sigma).slice(0,3);
        if (top.length) output.textContent += ' Modellavvik: '+top.map(([k,v])=>k+' '+v.holdout_outside_4sigma+'/'+drift.holdout+(v.development_constant?' (konstant under trening)':'')).join(', ')+'.';
      }
      const challenger=m.technical_challenger;
      if (challenger) {
        output.textContent += ' Teknisk utfordrer: '+(challenger.state || 'UKJENT')+'; '+(challenger.samples ?? 'ukjent')+' eksempler.';
        if (challenger.state==='TRAINED_SHADOW') {
          output.textContent += ' Brier '+(challenger.brier ?? 'ukjent')+' mot egen referanse '+(challenger.baseline_brier ?? 'ukjent')+'.';
          if (challenger.feature_support?.outside_any != null) output.textContent += ' '+challenger.feature_support.outside_any+'/'+challenger.holdout+' utenfor treningsområdet.';
          else output.textContent += ' Støtteområde ikke rapportert.';
          output.textContent += ' Kan ha annet datagrunnlag enn full modell. Ingen automatisk aktivering.';
        }
      }
      const payoff=m.payoff_validation;
      if (payoff?.development_policy && payoff.policies?.payoff_supported) output.textContent += ' Kostnadsrobust kandidat: '+payoff.policies.payoff_supported.selected+'/'+payoff.common_labeled+' testobservasjoner; '+payoff.outside_support_count+' utenfor vanlig treningsområde. Forskningsresultat, ikke utførte handler.';
      for (const [baseline,c] of Object.entries(m.strategy_comparison?.comparisons || {})) output.textContent += ' '+baseline+': '+c.common_labeled+' felles utfall, AI '+c.ai.selected+' mot '+c.baseline.selected+' valgt; '+c.state+'.';
    }
    if (ai.knowledge?.report_available) output.textContent += ' Læringsrapport koblet til.';
    if (ai.knowledge?.library) output.textContent += ' Kunnskapsbank '+ai.knowledge.library.version+': '+ai.knowledge.library.source_count+' kilder og '+ai.knowledge.library.rule_count+' forskningsregler.';
  }
  if (results.ai_error) output.textContent += ' Ny AI-trening utsatt; forrige modell beholdt.';
  const independent=data.independent_market_learning;
  const history=ai?.independent_market_history;
  if (independent?.version) {
    const storageLabel={PERSISTENT_SQLITE:'Permanent SQLite-arkiv',ARCHIVE_PENDING:'Arkiv ikke bekreftet',VOLATILE_RAM_ONLY:'Midlertidig RAM'};
    output.textContent += ' | Uavhengig markedslæring: '+independent.state+'; '+(independent.completed_windows ?? 0)+' fullførte 30m-vinduer, '+(independent.missing_input_symbols ?? 0)+' manglende instrumenter. '+(storageLabel[independent.storage] || 'Lagringsstatus ukjent')+'. Ingen ordretilgang.';
    if (independent.archived_completed_windows != null) output.textContent += ' '+independent.archived_completed_windows+' permanent arkiverte vinduer.';
    if (independent.archive_error) output.textContent += ' Arkivfeil: '+independent.archive_error+'.';
    const labels={cash:'Kontant',always_long:'Fast referanse',multihorizon:'Flertrend',trend:'Trend',range_reversal:'Sidelengs',recovery:'Trendvending',learned:'Lært regime',bot_positive:'Botens positive signal (virtuelt)'};
    for (const [name,m] of Object.entries(independent.results || {})) {
      const tr=document.createElement('tr');
      for (const text of ['Krypto / 30m',labels[name] || name,m.measured+'/'+m.selected+' målt'+(m.missing?' (mangler '+m.missing+')':''),
        m.mean_net_bps==null?'—':(m.mean_net_bps/100).toFixed(3)+'%',
        '—',m.closed_window_drawdown_bps==null?'—':(m.closed_window_drawdown_bps/100).toFixed(3)+'%']) researchCell(tr,text);
      body.appendChild(tr);
    }
    for (const [reason,m] of Object.entries(independent.rejected_signal_scenarios || {})) output.textContent += ' Avvist '+reason+': '+m.measured+'/'+m.observations+' målte, '+m.positive+' positive etter scenario-kostnader.';
  }
  if (history?.state) output.textContent += ' Historikk i lagret AI-rapport: '+history.state+', '+(history.common_slots ?? 0)+' felles vinduer, validering '+(history.validation_passed?'bestått':'ikke dokumentert')+'.';
  const archiveHistory=results.independent_market_archive;
  if (archiveHistory?.state) {
    output.textContent += ' Nyeste arkivanalyse: '+archiveHistory.state+'; '+(archiveHistory.common_slots ?? 'ukjent')+' felles vinduer.';
    if (Number.isFinite(archiveHistory.span_days)) output.textContent += ' '+archiveHistory.span_days.toFixed(2)+' dager faktisk datadekning (maks '+(archiveHistory.requested_days ?? 'ukjent')+' dager).';
    output.textContent += ' Validering '+(archiveHistory.validation_passed?'bestått':'ikke dokumentert')+'.';
  }
  const sup=data.ai_supervisor;
  if (sup?.asof) {
    output.textContent += ' AI-kontroll '+sup.asof+'. '+(sup.alerts || []).join(', ')+'.';
    if (sup.prospective) output.textContent += ' Forhåndsregistrert AI-test: '+(sup.prospective.rows || 0)+' vurderinger; '+(sup.prospective.outcomes?.MEASURED || 0)+' målte. '+sup.prospective.state+'.';
    if (sup.fitted_model_version) output.textContent += ' Trent modell '+sup.fitted_model_version+'; alder '+(sup.model_age_hours ?? 'ukjent')+' timer.';
    for (const [market,p] of Object.entries(sup.predictions || {})) {
      if (p.eligible_for_features) output.textContent += ' '+market+' komplette modellvariabler '+p.complete_features+'/'+p.eligible_for_features+'; modellvurdert '+p.scored+'.';
      if (p.payoff_policy_scored) output.textContent += ' '+market+': '+p.payoff_buffer_candidates+'/'+p.payoff_policy_scored+' kandidater etter ekstra kostnadsbuffer og modellområde.';
      const top=Object.entries(p.outside_by_feature || {}).filter(([,n])=>n>0).sort((a,b)=>b[1]-a[1]).slice(0,3);
      if (top.length) output.textContent += ' '+market+' avvik per variabel: '+top.map(([k,n])=>k+' '+n+'/'+p.scored).join(', ')+'.';
      const missing=Object.entries(p.missing_by_feature || {}).filter(([,n])=>n>0).sort((a,b)=>b[1]-a[1]).slice(0,3);
      if (missing.length) output.textContent += ' Manglende variabler: '+missing.map(([k,n])=>k+' '+n).join(', ')+'.';
    }
    for (const rec of (sup.recommendations || []).slice(0,30)) output.textContent += ' '+rec.id+': '+rec.action;
  }
  const pilot=data.paper_ai_stock_pilot;
  if (pilot?.requested) output.textContent += ' AI PAPER aksjer: '+pilot.mode+'; kjop '+pilot.entry_readiness+'; salg '+pilot.exit_readiness+'; maks 1 aksje per ny handel, eksisterende vern beholdt. Ingen gammel kjopsfallback.';
  const storage=data.storage_measurement;
  if (storage) output.textContent += ' Render-disk: '+(storage.state_used_bytes/1048576).toFixed(1)+' MiB brukt, '+storage.remaining_mb+' MiB innenfor sikkerhetsbudsjett; fysisk ledig '+storage.physical_free_mb+' MiB. Målt '+storage.measured_at_utc+'.';
  const archive=data.archive_relay;
  if (archive) output.textContent += ' Kryptert arkiv: '+(archive.last_transfer?.state || 'ikke overført ennå')+'. Tilbakelesing '+(archive.remote_readback_verified?'bekreftet':'ikke bekreftet')+'. Ingen automatisk sletting.';
  const trial=data.half_hour_trial;
  if (trial?.state) {
    output.textContent += ' 30-min AI-prøve (virtuell, ingen meglerordre): '+trial.state+'.';
    for (const [name,p] of Object.entries(trial.portfolios || {})) output.textContent += ' '+name+': '+p.entries+' innganger, '+p.closed+' målte, '+p.net_usd_on_100_per_trade+' USD hypotetisk netto, '+p.unmeasured+' ukjente.';
  }
  const d = results.edge_diagnostics;
  if (d) output.textContent += ' Kryptovurderinger med positiv beregnet nettofordel: ' + d.crypto_positive_net_ev + '/' + d.crypto_observations + (d.sample_limited ? ' (siste 10 000 loggrader).' : '.');
}
let researchWasHidden = document.hidden;
document.addEventListener('visibilitychange', () => {
  const hidden = document.hidden;
  if (hidden === researchWasHidden) return;
  researchWasHidden = hidden;
  if (hidden) stopResearchPolling();
  else if (researchWatch && !researchLoginRequired) showResearch();
});
async function runResearch() {
  const button = document.getElementById('researchRun'); button.disabled = true;
  try {
    const response = await apiFetch('/api/research/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'test_failed');
    await showResearch(true);
  } catch (error) {
    document.getElementById('researchState').textContent = error.message === 'research_cooldown' ? 'Kan testes én gang hvert 15. minutt. Forrige resultat beholdes.' : 'Kunne ikke starte testen: ' + error.message;
  } finally { button.disabled = false; }
}
