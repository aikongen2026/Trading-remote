/* Browser-only, one-time secure pairing. Never log, store, or echo secrets. */
(function(root) {
"use strict";
function parseToken(raw) {
 if (typeof raw !== "string" || raw.length > 16000) throw new Error("For stor eller ugyldig autorisasjon.");
 const value = JSON.parse(raw.trim());
 if (!value || Array.isArray(value) || typeof value !== "object" ||
     !["access_token","refresh_token","expiry"].every(k => typeof value[k] === "string" && value[k] && value[k].length <= 8192))
   throw new Error("Autorisasjonen mangler token eller utløpstid.");
 return value;
}
function summary(data) {
 const r = data?.rclone || {};
 const g = data?.graph || {};
 const destination = typeof data?.destination === "string" ? data.destination : "Ikke konfigurert";
 if (r.connected === true) return "Serverkobling: TILKOBLET\nMappe: " + destination
   + "\nSiste verifiserte backup: " + (r.last_success_utc || "Ingen ennå")
   + "\nSist verifisert arkiv: " + (r.archive_last_success_utc || "Ingen ennå")
   + "\nBackupfeil: " + (r.last_error || "Ingen registrert");
 if (g.configured && g.connected) return "Microsoft Graph-kobling: TILKOBLET\nMappe: " + (g.destination || destination)
   + "\nSiste verifiserte backup: " + (g.last_success_utc || "Ingen ennå")
   + "\nSiste backupforsøk: " + (g.last_attempt_utc || "Ingen")
   + "\nFeil: " + (g.last_error || "Ingen registrert");
 return "Direkte skyforbindelse: IKKE TILKOBLET (helt normalt med Windows-backup)\nMappe: " + destination
   + "\nDenne statusen er uavhengig av PC-ens OneDrive-synkronisering.";
}
function evidenceStatus(data) {
 const phase=String(data?.phase||"idle");
 if (phase==="idle") return "Ingen backupjobb kjører nå på Render. Dette beviser ikke om filen finnes på PC-en.";
 if (phase==="blocked" && data.error==="backup_deferred_equity_session") return "Backup er utsatt for at PAPER-tradingen ikke skal bli treg. Automatisk Windows-backup kan hente en kopi utenfor amerikansk aksjehandel. Ingen data er slettet.";
 if (phase==="error" && data.error==="EVIDENCE_CREDENTIAL_PATTERN_BLOCKED") return "Backup blokkert av sikkerhetskontrollen: databasen inneholder mulig sensitiv informasjon. Ingen passord eller nøkler blir eksportert. Ingen data er slettet.";
 if (phase==="error"||phase==="blocked") return "Backup kunne ikke fullføres: "+String(data.error||"ukjent feil")+
   "\nIngen tradingdata er slettet. Ikke start flere forsøk før feilen er undersøkt.";
 if (phase==="ready") return "Backuparkivet er ferdig bygget på Render og klart for sikker nedlasting til PC-en.\nStørrelse: "+(Number.isFinite(data.size_bytes)?Math.round(data.size_bytes/1048576)+" MiB":"ukjent");
 if (phase==="downloading") return "Backupen lastes ned fra Render. Kontroller at ZIP-filen kommer frem til OneDrive-mappen og synkroniseres ferdig.";
 if (phase==="building") {
  const parts=["Backupen bygges på Render."];
  if (Number.isFinite(data.elapsed_seconds))parts.push("Tid brukt: "+Math.floor(data.elapsed_seconds/60)+" min "+Math.floor(data.elapsed_seconds%60)+" sek.");
  if (data.stage)parts.push("Fase: "+String(data.stage));
  if (data.database)parts.push("Database: "+String(data.database));
  if (Number.isFinite(data.database_pages_percent))parts.push("Denne databasens kopiering: "+data.database_pages_percent+" %");
  parts.push("Dette er ikke OneDrive-synkroniseringsstatus.");
  return parts.join("\n");
 }
 return "Render rapporterer ukjent backupstatus. Ingen fullført sikkerhetskopi er verifisert.";
}
if (typeof module !== "undefined" && module.exports) {
 module.exports={parseToken,summary,evidenceStatus};return;
}
const dom=root.document;
const byId=id=>dom.getElementById(id);
async function refresh() {
 const element=byId("serverStatus");
 try {
  const response=await fetch("/api/report-storage",{credentials:"same-origin",cache:"no-store"});
  if (!response.ok) throw new Error("Status utilgjengelig.");
  element.textContent=summary(await response.json());
 } catch {
  element.textContent="Serverstatus kunne ikke hentes. Ingen backup kan bekreftes.";
 }
} 
async function refreshBackup() {
 const element=byId("backupJobStatus");
 if (!element) return;
 try {
  const response=await fetch("/api/evidence-backup/status",{credentials:"same-origin",cache:"no-store"});
  if (!response.ok) throw new Error("Backupstatus utilgjengelig");
  element.textContent=evidenceStatus(await response.json());
 } catch {
  element.textContent="Kan ikke hente backupstatus. Ingen ferdig arkiv er bekreftet.";
 }
}
dom.addEventListener("DOMContentLoaded",()=>{
 const graphForm=byId("graphAppForm");
 graphForm?.addEventListener("submit",async event=>{
  event.preventDefault();
  const button=byId("graphConnectButton"),out=byId("graphSetupResult");
  button.disabled=true;
  out.textContent="Lagrer konfigurasjonen sikkert på Render …";
  const token=byId("graphClientSecret").value;
  const password=byId("graphPass").value;
  try {
   const response=await fetch("/api/onedrive/graph-app",{
    method:"POST",credentials:"same-origin",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Setup-Password":password},
    body:JSON.stringify({
     client_id:byId("graphClientId").value.trim(),
     client_secret:token,tenant:byId("graphTenant").value.trim()||"organizations"
    })
   });
   const value=await response.json();
   if(!response.ok||value.ok!==true)throw new Error(value.error||"setup_failed");
   out.textContent="Appen er lagret. Åpner Microsoft for din godkjenning …";
   root.location.assign("/onedrive/backup");
  }catch(err){out.textContent="Kunne ikke lagre appregistreringen: "+(err.message||"ukjent feil")+
   ". Kontroller Client ID, Client secret, passord og appregistreringen.";}
  finally {
   byId("graphClientSecret").value="";byId("graphPass").value="";
   button.disabled=false;
  }
 });
 async function refreshGraph() {
  const elem=byId("graphStatus");
  try {
   const r=await fetch("/api/onedrive/graph-status",{credentials:"same-origin",cache:"no-store"});
   if(!r.ok)throw new Error("status_error");
   const s=await r.json();
   elem.textContent=s.connected?
    "Microsoft er koblet til.\nSiste verifiserte OneDrive-backup: "+(s.last_success_utc||"INGEN ENNÅ")+
    "\nSiste backupforsøk: "+(s.last_attempt_utc||"ingen")+
    "\nSiste feil: "+(s.last_error||"ingen registrert")+
    "\nUtsatt fordi: "+(s.deferred_reason||"ikke utsatt")+
    "\nAntall databaser i verifisert backup: "+(s.files_verified||0):
    s.configured?"Microsoft-appen er registrert. Klikk «Godkjenn OneDrive hos Microsoft».":
    "Appregistrering mangler på Render. Gjennomfør trinnene under én gang.";
  }catch{elem.textContent="Appstatus utilgjengelig. Ingen OneDrive-forbindelse kan bekreftes.";}
 }
 refreshGraph();
 byId("refreshStatus").addEventListener("click",refresh);
 byId("refreshJobStatus")?.addEventListener("click",refreshBackup);
 byId("oneDrivePairForm").addEventListener("submit",async event=>{
  event.preventDefault(); const button=byId("connectButton"),feedback=byId("pairResult"),
  tokenInput=byId("oneDriveToken"),passwordInput=byId("dashboardPass");
  button.disabled=true; feedback.textContent="Kontrollerer tilkoblingen på serveren …";
  try {
   const token=parseToken(tokenInput.value);
   const password=passwordInput.value;
   const response=await fetch("/api/onedrive/pair",{
    method:"POST",credentials:"same-origin",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Setup-Password":password},
    body:JSON.stringify({token})
   });
   const result=await response.json();
   if (!response.ok || result.ok !== true) throw new Error("Tilkobling avvist. Kontroller token, passord og OneDrive-tilgang.");
   feedback.textContent="OneDrive-servertilkoblingen er verifisert. Bakgrunnsbackup er startet; kontroller verifisert backup-tidspunkt før gamle filer fjernes.";
   await refresh();
  } catch (e) {feedback.textContent=e instanceof SyntaxError ? "Lim inn bare gyldig JSON fra rclone." : (e.message || "Tilkobling mislyktes.");}
  finally {tokenInput.value="";passwordInput.value="";button.disabled=false;}
 });
 refresh();
 refreshBackup();
 root.setInterval?.(()=>{if(dom.visibilityState!=="hidden")refreshBackup();},20000);
});
})(typeof window !== "undefined" ? window : globalThis);
