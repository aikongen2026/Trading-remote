/* Direct rclone cloud backup pairing; no Microsoft app registration. */
(function(root){
"use strict";
function parseToken(raw) {
 if(typeof raw!=="string"||raw.length>16000)throw Error("Ugyldig autorisasjonslengde.");
 const t=JSON.parse(raw.trim());
 if(!t||Array.isArray(t)||typeof t!=="object"||!["access_token","refresh_token","expiry"].every(k=>typeof t[k]==="string"&&t[k].length>0&&t[k].length<=8192))
  throw Error("Rclone-autorisasjonen mangler felter.");
 return t;
}
function summary(data) {
 const r=data?.rclone||{},folder=r.destination||data?.destination||"AI/TR bots/Lagring";
 if(!r.connected)return "Direkte OneDrive: IKKE TILKOBLET\nLøsning: rclone på Render\nServer klar: "+(r.server_ready===false?"NEI – kontroll av Render nødvendig":"JA / ikke bekreftet")+"\nMappe: "+folder+
  "\nIngen sikkerhetskopi verifisert. Engangsgodkjenning mangler.";
 return "Direkte OneDrive: TILKOBLING REGISTRERT via rclone\nMappe: "+folder+
  "\nSiste verifiserte lese-/skrivetest: "+(r.pairing_verified_utc||"Ingen ennå")+
  "\nEldre automatisk rclone-backup: "+(r.automatic_backup_enabled===false?"AV – kryptert arkivjobb beholdt":"Ikke bekreftet")+
  "\nSiste bekreftede databasebackup: "+(r.last_success_utc||"Ingen ennå")+
  "\nSiste bekreftede arkivoverføring: "+(r.archive_last_success_utc||"Ingen ennå")+
  "\nArkiver flyttet: "+(r.archives_offloaded||0)+
  "\nSiste feil: "+(r.last_error||r.archive_error||"Ingen registrert")+
  "\nUtsatt fordi: "+(r.deferred_reason||"Ikke utsatt");
}
if(typeof module!=="undefined"&&module.exports){module.exports={parseToken,summary};return;}
const doc=root.document,el=id=>doc.getElementById(id);
async function refresh(){
 try{
  const r=await fetch("/api/report-storage",{credentials:"same-origin",cache:"no-store"});
  if(!r.ok)throw Error("status_missing");
  el("serverStatus").textContent=summary(await r.json());
 }catch{el("serverStatus").textContent="Status utilgjengelig. Ingen skybackup er bekreftet.";}
}
doc.addEventListener("DOMContentLoaded",()=>{
 el("refreshStatus").addEventListener("click",refresh);
 el("oneDrivePairForm").addEventListener("submit",async ev=>{
  ev.preventDefault();
  const button=el("connectButton"),msg=el("pairResult"),token=el("oneDriveToken"),pwd=el("dashboardPass");
  button.disabled=true;msg.textContent="Kontrollerer OneDrive-mappen på Render …";
  try{
   const data=parseToken(token.value);
   const resp=await fetch("/api/onedrive/pair",{method:"POST",credentials:"same-origin",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Setup-Password":pwd.value},body:JSON.stringify({token:data})});
   let out={};try{out=await resp.json();}catch{}
   if(!resp.ok||out.ok!==true)throw Error(String(out.error||"ikke_godkjent"));
   msg.textContent="Render har skrevet og kontrollert testfilen i OneDrive. Historikken er urørt. Dette er ikke en full backup eller aktiv læringsimport.";
   await refresh();
  }catch(e){msg.textContent="Tilkobling ikke bekreftet: "+(e instanceof SyntaxError?"Ugyldig JSON":(e.message||"ukjent feil"));}
  finally{token.value="";pwd.value="";button.disabled=false;}
 });
 refresh();root.setInterval?.(()=>{if(doc.visibilityState!=="hidden")refresh();},30000);
});
})(typeof window!=="undefined"?window:globalThis);