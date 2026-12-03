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
 if (g.configured && g.connected) return "Microsoft Graph-kobling aktiv.\nMappe: " + destination
   + "\nSiste verifiserte backup: " + (g.last_success_utc || "Ingen ennå");
 return "Serverkobling: IKKE TILKOBLET\nMappe: " + destination
   + "\nRapporter fra PC-en er ikke automatisk serverbackup.";
}
if (typeof module !== "undefined" && module.exports) {
 module.exports={parseToken,summary};return;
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
dom.addEventListener("DOMContentLoaded",()=>{
 byId("refreshStatus").addEventListener("click",refresh);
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
});
})(typeof window !== "undefined" ? window : globalThis);
