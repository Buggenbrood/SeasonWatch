document.querySelector('#menu')?.addEventListener('click',()=>document.body.classList.toggle('toggle'))
document.querySelectorAll('[data-confirm]').forEach(f=>f.onsubmit=()=>confirm('Daten wirklich entfernen oder ersetzen?'))
const job = document.querySelector('#job')
if (job) {
 const time = iso => iso ? new Date(iso).toLocaleString('de-DE',{dateStyle:'short',timeStyle:'short'}) : '–'
 let running = job.textContent.includes('Prüfung 1 /') || document.querySelector('[role=status]')?.textContent.includes('Prüfung gestartet')
 const timer = setInterval(async () => {
  const res = await fetch('/job')
  if (!res.ok) return clearInterval(timer)
  const data = await res.json()
  job.textContent = data.progress+' · Zuletzt '+time(data.last)+' · Nächste Prüfung '+time(data.next)
  if (data.progress.startsWith('Prüfung ')) running = true
  else if (running) location.reload()
 }, 5000)
}
