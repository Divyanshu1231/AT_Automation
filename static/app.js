const form = document.getElementById("form"), btn = document.getElementById("start");
const $ = id => document.getElementById(id);
const stopBtn = document.createElement("button");
stopBtn.type = "button"; stopBtn.textContent = "■ Stop"; stopBtn.hidden = true;
stopBtn.style.cssText = "margin:8px 0;padding:8px 18px;border:0;border-radius:8px;background:#dc2626;color:#fff;font-weight:600;cursor:pointer";
stopBtn.onclick = async () => {
  if (!jobId || !confirm("Stop this job? Candidates already submitted stay submitted.")) return;
  stopBtn.disabled = true; stopBtn.textContent = "Stopping…";
  try { await fetch("/api/stop/" + jobId, { method: "POST" }); } catch (_) {}
  schedule(0);
};
$("count").after(stopBtn);
let jobId = null, timer = null, fails = 0, busy = false;

function setIdle() {
  stopBtn.hidden = true;
  btn.disabled = false;
  btn.textContent = "Start another CSV";
}

function stopPolling() {
  clearTimeout(timer);
  timer = null;
  jobId = null;
  try { localStorage.removeItem("at_job"); } catch (_) {}
}

function schedule(ms) {
  clearTimeout(timer);
  if (jobId) timer = setTimeout(poll, ms);
}

function render(d) {
  $("state").textContent = d.status;
  $("count").textContent = `${d.done}/${d.total} · Success ${d.success} · Failed ${d.failed}${d.skipped ? " · Skipped " + d.skipped : ""}`;
  $("bar").style.width = (d.total ? 100 * d.done / d.total : 0) + "%";
  const l = $("logs");
  const stick = l.scrollTop + l.clientHeight >= l.scrollHeight - 30;   // only auto-scroll if already at bottom
  l.textContent = d.logs.join("\n");
  if (stick) l.scrollTop = l.scrollHeight;
}

async function poll() {
  if (!jobId || busy) return;
  busy = true;
  try {
    const ctrl = new AbortController();
    const to = setTimeout(() => ctrl.abort(), 15000);               // never hang forever
    const r = await fetch("/api/status/" + jobId, { cache: "no-store", signal: ctrl.signal });
    clearTimeout(to);
    if (r.status === 404) {                                         // server restarted -> job lost
      $("state").textContent = "lost";
      $("logs").textContent += "\n⚠ Server restarted, so this job's progress was lost. Forms already submitted are kept; re-upload only the remaining candidates.";
      stopPolling(); setIdle();
      return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    fails = 0;
    render(d);
    if (["completed", "error", "interrupted", "stopped"].includes(d.status)) { stopPolling(); setIdle(); return; }
    schedule(1500);
  } catch (err) {
    fails++;                                                        // network sleep / server waking up: back off and retry quietly
    $("state").textContent = `reconnecting… (${fails})`;
    schedule(Math.min(2000 * fails, 15000));
  } finally {
    busy = false;
  }
}

function track(id) {
  jobId = id; fails = 0;
  try { localStorage.setItem("at_job", id); } catch (_) {}
  $("progress").classList.remove("hidden");
  btn.disabled = true; btn.textContent = "Running…";
  stopBtn.hidden = false; stopBtn.disabled = false; stopBtn.textContent = "■ Stop";
  poll();
}

// when laptop wakes / tab comes back / internet returns -> poll immediately
const wake = () => { if (jobId) { busy = false; fails = 0; schedule(0); } };
document.addEventListener("visibilitychange", () => { if (!document.hidden) wake(); });
window.addEventListener("online", wake);
window.addEventListener("focus", wake);

const errBox = document.createElement("p");
errBox.hidden = true; errBox.style.cssText = "background:#fee2e2;color:#991b1b;padding:8px 12px;border-radius:8px;margin:8px 0;font-size:14px";
btn.before(errBox);

function clearPanel() {                      // never show an OLD job while a new file is starting
  stopPolling();
  $("progress").classList.add("hidden");
  $("state").textContent = ""; $("logs").textContent = ""; $("count").textContent = ""; $("bar").style.width = "0%";
  stopBtn.hidden = true; errBox.hidden = true;
}

form.onsubmit = async e => {
  e.preventDefault();
  clearPanel();
  btn.disabled = true; btn.textContent = "Starting…";
  const d = new FormData(form);
  d.set("submit_records", $("submitRecords").checked ? "true" : "false");
  try {
    const r = await fetch("/api/start", { method: "POST", body: d }), x = await r.json();
    if (!r.ok) throw Error(x.error);
    track(x.job_id);
    $("logs").textContent = `File: ${x.csv} | ${x.total} rows | ${x.valid} with a valid mobile number`;
    form.querySelectorAll('input[type=file]').forEach(i => { try { i.value = ""; } catch (_) {} });
  } catch (err) {
    errBox.textContent = "✗ " + err.message; errBox.hidden = false;
    alert(err.message);
    btn.disabled = false; btn.textContent = "Start filling forms";
  }
};

// RESET: stop every job on the server, clear the queue and this page
const resetBtn = document.createElement("button");
resetBtn.type = "button"; resetBtn.textContent = "⟲ Reset";
resetBtn.style.cssText = "margin-top:8px;padding:10px 18px;border:1px solid #cbd5e1;border-radius:8px;background:#fff;color:#334155;font-weight:600;cursor:pointer;width:100%";
btn.after(resetBtn);
resetBtn.onclick = async () => {
  if (!confirm("Reset: server par chal rahi SABHI jobs stop ho jayengi aur queue/purani files saaf ho jayengi.\nJo candidates submit ho chuke hain wo safe rehte hain.\n\nContinue?")) return;
  const wipe = confirm("Kya 'submitted candidates ki yaad' (ledger) bhi mita dein?\n\nOK = mita do (purane candidates dobara enter ho sakte hain)\nCancel = rehne do (recommended)");
  resetBtn.disabled = true; resetBtn.textContent = "Resetting…";
  try {
    const fd = new FormData(); fd.set("clear_memory", wipe ? "true" : "false");
    const r = await fetch("/api/reset", { method: "POST", body: fd }), x = await r.json();
    stopPolling();
    $("progress").classList.add("hidden");
    $("logs").textContent = ""; $("count").textContent = ""; $("bar").style.width = "0%";
    form.reset(); stopBtn.hidden = true;
    btn.disabled = false; btn.textContent = "Start filling forms";
    notice.hidden = true;
    alert("Reset ho gaya. " + x.stopped + " job(s) stop hui." + (x.memory_cleared ? " Ledger bhi saaf." : ""));
  } catch (e) { alert("Reset fail: " + e.message); }
  resetBtn.disabled = false; resetBtn.textContent = "⟲ Reset";
};

// warn if jobs are already running on the server (they hold the browser slots, a new job would wait behind them)
const notice = document.createElement("p");
notice.hidden = true; notice.style.cssText = "background:#fef3c7;color:#92400e;padding:8px 12px;border-radius:8px;margin:8px 0;font-size:14px";
btn.before(notice);
async function checkRunning() {
  try {
    const r = await (await fetch("/api/jobs", { cache: "no-store" })).json();
    if (r.running && !jobId) { notice.textContent = "⚠ Server par " + r.running + " job pehle se chal rahi hai - naya job uske baad chalega. Nayi file ke liye pehle Reset dabao."; notice.hidden = false; }
    else notice.hidden = true;
  } catch (_) {}
}
checkRunning(); setInterval(checkRunning, 10000);

// page refreshed while a job was running -> resume
(async () => {                              // resume only a job that is STILL running; forget finished/stopped/lost ones silently
  try {
    const saved = localStorage.getItem("at_job");
    if (!saved) return;
    const r = await fetch("/api/status/" + saved, { cache: "no-store" });
    const d = r.ok ? await r.json() : null;
    if (d && !["completed", "error", "interrupted", "stopped"].includes(d.status)) track(saved);
    else localStorage.removeItem("at_job");
  } catch (_) {}
})();
