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

form.onsubmit = async e => {
  e.preventDefault();
  btn.disabled = true; btn.textContent = "Starting…";
  const d = new FormData(form);
  d.set("submit_records", $("submitRecords").checked ? "true" : "false");
  try {
    const r = await fetch("/api/start", { method: "POST", body: d }), x = await r.json();
    if (!r.ok) throw Error(x.error);
    track(x.job_id);
    form.querySelectorAll('input[type=file]').forEach(i => { try { i.value = ""; } catch (_) {} });
  } catch (err) {
    alert(err.message);
    btn.disabled = false; btn.textContent = "Start filling forms";
  }
};

// optional "old CSV(s) already entered" field: those rows are skipped, only the new file's candidates are entered
(function () {
  const lab = document.createElement("label");
  lab.innerHTML = 'Purani CSV (jo pehle ho chuki hai) <i>(optional - inke candidates skip honge)</i><input type="file" name="skip_files" accept=".csv" multiple>';
  btn.before(lab);
})();

// page refreshed while a job was running -> resume
try { const saved = localStorage.getItem("at_job"); if (saved) track(saved); } catch (_) {}
