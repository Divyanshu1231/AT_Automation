from typing import List
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from playwright.async_api import async_playwright
import pandas as pd, asyncio, uuid, re, shutil, os, base64, secrets, json, hashlib
from fastapi import Request, Response

from filler import val, unlock, fill_form, missing_required, click_submit, CONTAINER, resolve, get_mobile

BASE = Path(__file__).parent
(BASE / "uploads").mkdir(exist_ok=True)
app = FastAPI(title="Airtable Bulk Form Filler")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
HEADLESS = os.getenv("HEADLESS", "0") == "1"        # Render/Docker: HEADLESS=1
APP_PASSWORD = os.getenv("APP_PASSWORD", "")        # protects the public URL (any username)
JOBS = {}
TASKS = {}       # running asyncio tasks, so a job can be stopped
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE / "uploads")))   # on Render set DATA_DIR=/data (persistent disk) so the ledger survives restarts
DATA_DIR.mkdir(parents=True, exist_ok=True)
LEDGER = DATA_DIR / "submitted_ledger.json"


def _ledger():
    try:
        return set(json.loads(LEDGER.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _ledger_add(key):
    try:
        k = _ledger(); k.add(key)
        LEDGER.write_text(json.dumps(sorted(k)), encoding="utf-8")
    except Exception:
        pass


NAME_ALIASES = ["Name of Candidates", "Candidate Name", "Doctor Name", "Full Name", "Name"]


SEEN = DATA_DIR / "seen_csvs.json"      # {file_hash: [candidate keys]} of every CSV uploaded so far
SKIP = {}                                # job id -> keys that were already in an EARLIER (different) CSV


def _seen():
    try:
        return json.loads(SEEN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _key(url, row, name):
    mob = re.sub(r"\D", "", str(resolve("mobile", ["Mobile No", "Mobile", "Phone", "Contact Number"], None, row, {})))[-10:]
    return hashlib.sha1(f"{url.split('?')[0]}|{name.lower().strip()}|{mob}".encode()).hexdigest()


KEEP_OPEN = []   # browsers left open in "review" mode so the filled tabs are not closed


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if APP_PASSWORD and request.url.path != "/healthz":
        ok = False
        h = request.headers.get("authorization", "")
        if h.lower().startswith("basic "):
            try:
                pw = base64.b64decode(h[6:]).decode().split(":", 1)[-1]
                ok = secrets.compare_digest(pw, APP_PASSWORD)
            except Exception:
                ok = False
        if not ok:
            return Response("Login required", 401, headers={"WWW-Authenticate": 'Basic realm="Bulk Form Filler"'})
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def home():
    html = (BASE / "templates/index.html").read_text(encoding="utf-8")
    for f in ("app.js", "style.css"):                 # ?v=<file time> -> browsers always fetch the newest file after a deploy
        try:
            v = int((BASE / "static" / f).stat().st_mtime)
        except Exception:
            v = 0
        html = html.replace(f"/static/{f}", f"/static/{f}?v={v}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.middleware("http")
async def no_stale_static(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/static/") and not request.url.path.endswith(".json"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def read_csv(path):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return pd.read_csv(path, dtype=str, encoding=enc).fillna("")
        except UnicodeDecodeError:
            continue
    raise ValueError("Could not decode CSV (save it as UTF-8)")


def mem_limit_mb():
    """Container RAM limit (cgroup v2/v1); None if unknown."""
    for f in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = Path(f).read_text().strip()
            if v.isdigit() and int(v) < 1 << 50:
                return int(v) // (1024 * 1024)
        except Exception:
            pass
    return None


MEM_MB = mem_limit_mb()
_want = max(1, int(os.getenv("CONCURRENCY", "2")))
# each headless Chromium needs ~600-700 MB with an Airtable page: never run more browsers than the RAM can hold
CONCURRENCY = min(_want, max(1, (MEM_MB or 4096) // 900))
_GLOBAL_SEM = None


def global_sem():
    """ONE pool of browser slots shared by every job (two people running at once must not double the Chromium count)."""
    global _GLOBAL_SEM
    if _GLOBAL_SEM is None:
        _GLOBAL_SEM = asyncio.Semaphore(CONCURRENCY)
    return _GLOBAL_SEM


JOBS_DIR = DATA_DIR / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)


def save_job(jid):
    try:
        j = {k: v for k, v in JOBS[jid].items() if k != "live"}
        (JOBS_DIR / f"{jid}.json").write_text(json.dumps(j), encoding="utf-8")
    except Exception:
        pass
JUNK = re.compile(r"transcend|segment\.(io|com)|google-analytics|googletagmanager|doubleclick|sentry|datadoghq|fullstory|hotjar|intercom|facebook\.net|linkedin\.com/px|clarity\.ms|mixpanel|amplitude|optimizely|stripe\.com|recaptcha", re.I)
BLOCK_ASSETS = os.getenv("BLOCK_ASSETS", "1") == "1"          # skip images/fonts/media = faster page load


async def run_job(jid, path, url, password, special, recname, submit, cv_dir=None, qual=""):
    job = JOBS[jid]
    job["status"] = "running"
    pw = await async_playwright().start()
    LEAN = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions", "--disable-background-networking",
            "--mute-audio", "--renderer-process-limit=1", "--disable-features=site-per-process,TranslateUI",
            "--js-flags=--max-old-space-size=192"]

    async def new_browser():
        """A fresh Chromium per candidate: all its memory is returned to the OS when it is closed (prevents OOM restarts)."""
        br = await pw.chromium.launch(headless=HEADLESS, args=LEAN)
        c = await br.new_context(viewport={"width": 1280, "height": 900})
        if BLOCK_ASSETS:
            async def _block(route):
                r = route.request
                if r.resource_type in ("image", "media", "font") or JUNK.search(r.url):
                    await route.abort()
                else:
                    await route.continue_()
            await c.route("**/*", _block)
        return br, c

    try:
        df = read_csv(path)
        persistent = os.path.ismount(str(DATA_DIR))
        job["logs"].append(f"CSV: {job.get('csv_name', path.name)} | {len(df)} rows | skipped as earlier-CSV: {len(SKIP.get(jid, ()))}")
        job["logs"].append(f"Memory: {len(_ledger())} submitted candidates, {len(_seen())} earlier CSV(s) remembered | persistent disk: {'YES' if persistent else 'NO'}")
        if not persistent:
            job["logs"].append("⚠ No persistent disk: every deploy/restart FORGETS old candidates, so an old CSV is entered again. Add a Render Disk (Mount path /data) and env DATA_DIR=/data.")
        n = CONCURRENCY if submit else 1                      # review mode keeps tabs open -> one by one
        job["logs"].append(("Mode: AUTO-SUBMIT ON" if submit else "Mode: AUTO-SUBMIT OFF -> only fills, tabs stay open")
                           + f" | {n} candidate(s) at a time | server RAM {MEM_MB or '?'} MB")
        if MEM_MB and MEM_MB < 1500:
            job["logs"].append(f"⚠ Server has only {MEM_MB} MB RAM: running 1 at a time and it may still restart. Upgrade the Render plan to Standard (2 GB) or run locally.")
        ui = {"job": special, "recruiter": recname, "qualification": qual, "cv_dir": str(cv_dir) if cv_dir else ""}
        sem = global_sem() if submit else asyncio.Semaphore(1)
        others = sum(1 for k, j in JOBS.items() if k != jid and j.get("status") == "running")
        if others:
            job["logs"].append(f"ℹ {others} other job(s) running: all jobs share {CONCURRENCY} browser slot(s), so yours waits its turn.")

        async def process(i, row):
            name = val(row, NAME_ALIASES, r"recruiter") or f"Row {i + 1}"
            mob, mob_err = get_mobile(row)
            if mob_err:                                       # foreign / invalid / missing number -> do not fill, do not submit
                job["logs"].append(f"↷ {name}: SKIPPED - {mob_err}")
                job["skipped"] = job.get("skipped", 0) + 1
                job["done"] += 1
                return
            key = _key(url, row, name)
            def step(msg):
                job.setdefault("live", {})[name] = f"{msg} ({asyncio.get_event_loop().time() - t_start:.0f}s)"
            t_start = asyncio.get_event_loop().time()
            if submit and key in SKIP.get(jid, ()):
                job["logs"].append(f"↷ {name}: skipped (already in an earlier CSV)")
                job["done"] += 1
                job["skipped"] = job.get("skipped", 0) + 1
                return
            if submit and key in _ledger():
                job["logs"].append(f"↷ {name}: skipped (already submitted earlier)")
                job["done"] += 1
                return
            t_start = asyncio.get_event_loop().time()
            step("waiting for a free browser slot")
            async with sem:
                t_start = asyncio.get_event_loop().time()
                step("starting browser")
                br, ctx = await new_browser()
                page = await ctx.new_page()
                step("opening form")
                keep_tab = not submit
                t0 = asyncio.get_event_loop().time()
                try:
                    for attempt in range(3):                 # slow first load on a server -> retry
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                            await unlock(page, password)
                            break
                        except Exception as e:
                            if attempt == 2 or "rejected the password" in str(e):
                                raise
                            await page.wait_for_timeout(1500)
                    t_load = asyncio.get_event_loop().time() - t0
                    step("form loaded, filling")
                    filled, warns = await fill_form(page, row, {**ui, "progress": step})
                    t_fill = asyncio.get_event_loop().time() - t0 - t_load
                    missing = await missing_required(page)
                    note = f"{len(filled)} fields filled | load {t_load:.0f}s, fill {t_fill:.0f}s (slowest: {getattr(fill_form, 'last_timing', '')}){' | kept pre-filled: ' + fill_form.last_kept if getattr(fill_form, 'last_kept', '') else ''}"
                    if warns:
                        note += " | ⚠ " + "; ".join(warns)
                    if missing:
                        note += " | required still empty: " + ", ".join(missing)
                    if submit:
                        if missing:
                            keep_tab = True
                            raise RuntimeError(note)
                        step("clicking Submit")
                        try:
                            how = await click_submit(page, str(BASE / 'debug'))
                        except Exception as e:
                            keep_tab = True
                            raise RuntimeError(f"{e} | " + note[:400])
                        _ledger_add(key)
                        job["logs"].append(f"✓ {name}: submitted (via {how}, {asyncio.get_event_loop().time() - t0:.0f}s) | {note}")
                    else:
                        job["logs"].append(f"✓ {name}: ready for review (tab left open) | {note}")
                    job["success"] += 1
                except Exception as e:
                    job["failed"] += 1
                    job["logs"].append(f"✗ {name}: {str(e)[:900]}")
                finally:
                    job.get("live", {}).pop(name, None)
                    if not keep_tab or HEADLESS:             # on the server never leave a failed browser open (memory leak)
                        try:
                            if not HEADLESS:                 # visible mode: let the user see the thank-you page for a moment
                                await page.wait_for_timeout(3000)
                            await page.close()
                        except Exception:
                            pass
                        try:
                            await br.close()
                        except Exception:
                            pass
                    elif submit is False:
                        KEEP_OPEN.append(br)
                    if not job.get("stopping"):
                        job["done"] += 1
                    save_job(jid)

        await asyncio.gather(*(process(i, row) for i, row in df.iterrows()))
        job["status"] = "completed"
    except asyncio.CancelledError:
        job["status"] = "stopped"
        job["logs"].append("■ Stopped by user. Candidates already submitted are kept; re-upload the same CSV later to continue (done ones are skipped).")
    except Exception as e:
        job["status"] = "error"
        job["logs"].append(str(e))
    finally:
        job["live"] = {}
        save_job(jid)
        if submit:
            await pw.stop()
        else:                       # review mode: keep playwright alive so the open windows stay usable
            KEEP_OPEN.append(pw)


@app.post("/api/start")
async def start(form_url: str = Form(...), form_password: str = Form(...), specialization: str = Form(""),
                recruiter_name: str = Form(""), submit_records: str = Form("false"), csv_file: UploadFile = File(...),
                qualification: List[str] = Form(default=[]), job_titles: List[str] = Form(default=[]), cv_files: List[UploadFile] = File(default=[])):
    if not form_url.startswith("https://airtable.com/"):
        return JSONResponse({"error": "Enter a valid Airtable form URL"}, 400)
    if not csv_file.filename.lower().endswith(".csv"):
        return JSONResponse({"error": "Upload a CSV file"}, 400)
    jid = str(uuid.uuid4())[:8]
    path = BASE / "uploads" / (jid + "_" + Path(csv_file.filename).name)
    with path.open("wb") as f:
        shutil.copyfileobj(csv_file.file, f)
    cv_dir = None
    real = [c for c in cv_files if c.filename]
    if real:                                           # CVs uploaded from the browser (needed on a server)
        cv_dir = BASE / "uploads" / (jid + "_cv")
        cv_dir.mkdir(exist_ok=True)
        for c in real:
            with (cv_dir / Path(c.filename.replace("\\", "/")).name).open("wb") as out:
                shutil.copyfileobj(c.file, out)
    try:
        df = read_csv(path)
    except Exception as e:
        return JSONResponse({"error": f"CSV read error: {e}"}, 400)
    if df.empty:
        return JSONResponse({"error": "CSV has no data rows"}, 400)
    bad = [get_mobile(r)[1] for _, r in df.iterrows()]
    n_ok = sum(1 for e in bad if not e)
    if n_ok == 0:
        why = next((e for e in bad if e), "no mobile number")
        return JSONResponse({"error": f"Is CSV mein ek bhi valid Indian mobile number nahi hai ({len(df)} rows, e.g. {why}). "
                                      f"Mobile No. form mein required hai. CSV ka phone column khali hai - export karte waqt numbers bhi nikalo."}, 400)
    JOBS[jid] = {"status": "queued", "total": len(df), "done": 0, "success": 0, "failed": 0, "logs": [],
                 "csv_name": Path(csv_file.filename).name}
    if n_ok < len(df):
        JOBS[jid]["logs"].append(f"ℹ {len(df) - n_ok} of {len(df)} rows have no valid 10-digit Indian mobile: they will be skipped.")
    # Automatic: candidates that were already in an EARLIER (different) CSV are not entered again.
    # Re-uploading the very same file (to continue after a stop/restart) is NOT treated as "earlier".
    fh = hashlib.sha1(path.read_bytes()).hexdigest()
    cur = set()
    for _, r2 in df.iterrows():
        nm = val(r2, NAME_ALIASES, r"recruiter")
        if nm and not get_mobile(r2)[1]:
            cur.add(_key(form_url, r2, nm))
    seen = _seen()
    earlier = set().union(*[set(v) for h, v in seen.items() if h != fh]) if seen else set()
    SKIP[jid] = cur & earlier
    seen[fh] = sorted(cur)
    try:
        SEEN.write_text(json.dumps(seen), encoding="utf-8")
    except Exception:
        pass
    if SKIP[jid]:
        JOBS[jid]["logs"].append(f"ℹ {len(SKIP[jid])} candidate(s) were already in an earlier CSV: they will be skipped, only new ones are entered.")
    TASKS[jid] = asyncio.create_task(run_job(jid, path, form_url, form_password,
                                "; ".join(j.strip() for j in job_titles if j.strip()) or specialization.strip(), recruiter_name.strip(),
                                True, cv_dir, "; ".join(q.strip() for q in qualification if q.strip())))   # always auto-submit (UI checkbox ignored)
    return {"job_id": jid, "total": len(df), "valid": n_ok, "csv": Path(csv_file.filename).name}


@app.get("/api/jobs")
async def jobs_overview():
    running = [k for k, t in TASKS.items() if not t.done()]
    return {"running": len(running), "ids": running}


@app.post("/api/reset")
async def reset(clear_memory: str = Form("false")):
    """Stop EVERY running job, empty the queue and forget old job state/uploads. Optionally also forget the submitted-ledger."""
    global _GLOBAL_SEM
    n = 0
    for jid, t in list(TASKS.items()):
        if not t.done():
            if jid in JOBS:
                JOBS[jid]["stopping"] = True
            t.cancel()
            n += 1
    await asyncio.sleep(1.0)                      # let cancelled jobs close their browsers
    JOBS.clear()
    TASKS.clear()
    _GLOBAL_SEM = None                            # fresh browser slots
    for f in JOBS_DIR.glob("*.json"):
        f.unlink(missing_ok=True)
    up = BASE / "uploads"
    for f in up.glob("*.csv"):
        f.unlink(missing_ok=True)
    for d in up.glob("*_cv"):
        shutil.rmtree(d, ignore_errors=True)
    if clear_memory == "true":
        LEDGER.unlink(missing_ok=True)
        SEEN.unlink(missing_ok=True)
    SKIP.clear()
    return {"stopped": n, "memory_cleared": clear_memory == "true"}


@app.post("/api/stop/{jid}")
async def stop(jid):
    t, job = TASKS.get(jid), JOBS.get(jid)
    if not job or not t:
        return JSONResponse({"error": "Job not found"}, 404)
    if t.done():
        return {"status": job["status"]}
    job["stopping"] = True
    job["logs"].append("… stopping (closing browsers)")
    t.cancel()
    return {"status": "stopping"}


@app.get("/api/status/{jid}")
async def status(jid):
    if jid not in JOBS:
        f = JOBS_DIR / f"{re.sub(r'[^0-9a-f]', '', jid)}.json"
        if not f.exists():
            return JSONResponse({"error": "Job not found"}, 404)
        j = json.loads(f.read_text(encoding="utf-8"))          # server restarted: show what was saved
        if j.get("status") not in ("completed", "error"):
            j["status"] = "interrupted"
            j["logs"] = j.get("logs", []) + ["⚠ Server restarted during this job. Re-upload the SAME CSV: candidates already submitted are skipped automatically."]
        return JSONResponse(j, headers={"Cache-Control": "no-store"})
    j = JOBS[jid]
    live = [f"⏳ {n}: {t}" for n, t in list(j.get("live", {}).items())]
    return JSONResponse({**j, "live": None, "logs": j["logs"][-300:] + live}, headers={"Cache-Control": "no-store"})
