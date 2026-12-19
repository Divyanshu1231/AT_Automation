import json
import asyncio
import time
"""Form-filling logic for the Airtable *interface/shared form* (password protected).

Built from the real DOM seen in screenshots:
  * every question is a  <div data-testid="stackedLabel">  (label on first line)
  * text questions       -> <textarea>/<input> inside it
  * single/multi select  -> <div role="combobox" data-testid="autocomplete-button">
                            click opens a popup with an input placeholder "Find an option"
                            and coloured option chips; multi-select has
                            <ul aria-label="Selected options"> and a "+" combobox button
  * file questions       -> "Drop files here or click to browse"
  * required fields      -> bottom message "Some required fields are empty: <list>"
                            and the Submit button stays disabled
"""
import re
import difflib
from pathlib import Path

CONTAINER = '[data-testid="stackedLabel"]'
SEARCH = 'input[placeholder*="find an option" i]'


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def val(row, aliases, exclude=None):
    """First non-empty CSV value whose column matches one of the aliases."""
    cols = {norm(c): c for c in row.index}
    for a in aliases:
        k = norm(a)
        if k in cols:
            v = str(row[cols[k]] or "").strip()
            if v:
                return v
    for a in aliases:
        k = norm(a)
        for kk, c in cols.items():
            if k and k in kk and not (exclude and re.search(exclude, kk)):
                v = str(row[c] or "").strip()
                if v:
                    return v
    return ""


# key, regex on normalised form label, CSV column aliases, exclude regex for loose column match
RULES = [
    ("recruiter", r"^recruiter", ["Recruiter Name", "Recruiter"], None),
    ("edited_cv", r"edited (resume|cv)", ["Edited Resume/CV", "Edited Resume", "Edited CV"], None),
    ("original_cv", r"original (resume|cv)", ["Original CV", "Original Resume", "Resume Path", "CV Path"], r"edited"),
    ("name", r"name of candidate|candidate name|doctor name|^(full )?name$",
     ["Name of Candidates", "Candidate Name", "Doctor Name", "Full Name", "Name"], r"recruiter|vacancy|job"),
    ("email", r"\bemail|\bmail id", ["Email ID", "Email", "Mail ID"], None),
    ("mobile", r"mobile|phone|contact", ["Mobile No", "Mobile Number", "Mobile", "Phone Number", "Phone", "Contact Number", "Contact"], None),
    ("notice", r"notice", ["Notice Period", "Notice"], None),
    ("qualification", r"qualification|education", ["Qualification", "Education"], None),
    ("job", r"job title|specialis|specializ", ["Job title and Specialisation", "Job Title", "Specialisation", "Specialization"], None),
    ("state", r"\bstate\b", ["Preferred Location State", "Preferred State", "State"], None),
    ("city", r"location|city", ["Preferred Location City", "Preferred Location", "Current Location", "Location", "City"], r"state"),
    ("vacancy", r"vacancy|reference code", ["Vacancy Reference Code", "Vacancy Code", "Vacancy"], None),
    ("experience", r"experience", ["Total Experience", "Experience"], None),
    ("skills", r"skill", ["Key skills", "Skills"], None),
]
# value from the web-form UI that overrides (True) or is only a default for (False) the CSV
UI_DEFAULTS = {"recruiter": True, "qualification": True, "job": True}


def clean_mobile(v):
    v = str(v or "").strip()
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?[eE]\+?[0-9]+", v):       # Excel scientific: 9.87654E+09
        try:
            from decimal import Decimal
            v = str(int(Decimal(v)))
        except Exception:
            pass
    v = re.sub(r"\.0+$", "", v)
    v = re.sub(r"^\+?00(\d{1,3})[-\s]", r"+\1-", v.strip())      # +0091-93368... / 0091-93368... -> +91-93368...
    return v.strip()


def find_mobile(row):
    """Last resort: any column that looks like a phone column, or a column full of 10-digit numbers."""
    for c in row.index:
        if re.search(r"mob|phone|contact|whats ?app|cell|\bno\b|number|tel", norm(c)) and not re.search(r"notice|vacancy|code|ref", norm(c)):
            v = clean_mobile(row[c])
            if v:
                return v
    for c in row.index:
        v = clean_mobile(row[c])
        if re.fullmatch(r"(\+?91[\s-]?)?[6-9]\d{9}", v):
            return v
    return ""


MOBILE_ALIASES = ["Mobile No", "Mobile Number", "Mobile", "Phone Number", "Phone", "Contact Number", "Contact"]


def parse_mobile(raw):
    """Return (10_digit_number, None) for an Indian mobile, or ("", reason) for foreign / invalid / missing."""
    s = clean_mobile(raw)
    if not s:
        return "", "no mobile number"
    digits = re.sub(r"\D", "", s)
    plus = s.startswith("+")
    if s.startswith("00"):
        plus, digits = True, digits[2:]
    if plus:
        if digits.startswith("91") and len(digits) == 12:
            digits = digits[2:]
        else:
            return "", f"foreign number ({s})"
    else:
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
    if not re.fullmatch(r"[6-9]\d{9}", digits):
        return "", f"invalid mobile number ({s})"
    return digits, None


def get_mobile(row):
    """(10_digit, error) for a CSV row."""
    return parse_mobile(clean_mobile(val(row, MOBILE_ALIASES)) or find_mobile(row))


def _job_options():
    try:
        return set(json.loads((Path(__file__).parent / "static" / "job_options.json").read_text(encoding="utf-8")))
    except Exception:
        return set()


JOB_OPTIONS = _job_options()
# only clear words in the DESIGNATION count (never free text), and only if the option really exists in the form's list
JOB_RULES = [(r"emergency|casualty", "EMERGENCY MEDICINE"), (r"patholog", "PATHOLOGY"), (r"ophthal", "OPHTHALMOLOGY"),
             (r"dermat", "DERMATOLOGY"), (r"orthop", "Orthopaedics"), (r"radiolog", "Radiologist"),
             (r"anaesth|anesth", "Anesthesialogist"), (r"gynae|gynec|obstet", "Gynaecologist"),
             (r"family (physician|medicine)", "Family Medicine"), (r"psychiatr", "PSYCHIATRY"),
             (r"nephrolog", "Nephrologist"), (r"neurolog", "NEUROLOGY"), (r"\bent\b|otorhino", "ENT"),
             (r"cardiolog", "Clinical Cardiologist(Non Invasive )"), (r"^\s*medical officer", "Medical Officer")]


def infer_job(row):
    t = val(row, ["Current Designation", "Designation"]).lower()
    for rx, opt in JOB_RULES:
        if re.search(rx, t):
            return opt if (not JOB_OPTIONS or opt in JOB_OPTIONS) else ""
    return ""


def clean_notice(v):
    v = re.sub(r"^\s*Notice\s*:\s*", "", str(v or "").split("\u2022")[0]).strip()
    return re.sub(r"^Typically available in\s*", "", v, flags=re.I).rstrip(". ").strip()


def clean_qualification(v):
    v = str(v or "").strip()
    return "Others" if v.lower() == "other" else ("" if v.lower() in ("none", "nan", "-") else v)


def preferred_city(row, fallback):
    m = re.search(r"Preferred Location\s*:\s*(.+)$", val(row, ["Notice Period", "Notice"]))
    loc = (m.group(1) if m else fallback) or ""
    return re.sub(r"\bOther\s+", "", loc).strip()


def resolve(key, aliases, exclude, row, ui):
    csv_v = val(row, aliases, exclude)
    ui_v = (ui or {}).get(key, "")
    if key == "notice":
        csv_v = clean_notice(csv_v)
    elif key == "qualification":
        csv_v = clean_qualification(csv_v)
    elif key == "city":
        csv_v = preferred_city(row, csv_v)
    elif key == "job" and not csv_v:
        csv_v = infer_job(row)
    v = (ui_v or csv_v) if UI_DEFAULTS.get(key) else (csv_v or ui_v)
    if key == "mobile":
        v = parse_mobile(clean_mobile(v) or find_mobile(row))[0]      # only the 10-digit number goes into the form
    if key == "email":
        v = re.sub(r"\s+", "", v or "")
        v = re.sub(r"@(gmail|yahoo|hotmail|outlook)\.co\.com$", r"@\1.com", v, flags=re.I)   # gmail.co.com -> gmail.com
    return v


def match_rule(label):
    n = norm(label)
    for key, rx, aliases, exclude in RULES:
        if re.search(rx, n):
            return key, aliases, exclude
    return None, None, None


# ---------------------------------------------------------------- password
async def form_visible(page):
    try:
        return await page.locator(CONTAINER).first.is_visible()
    except Exception:
        return False


async def unlock(page, pw, timeout=45000):
    await dismiss_cookies(page)
    try:                                                   # visible password box OR visible form, whichever comes first
        await page.wait_for_selector(f'input[type="password"], {CONTAINER}', state="visible", timeout=timeout)
    except Exception:
        raise RuntimeError("Form questions did not load (slow network or wrong link)")
    p = page.locator('input[type="password"]')
    if await p.count() and await p.first.is_visible() and not await form_visible(page):
        await p.first.fill(pw)
        b = page.get_by_role("button", name=re.compile("enter|submit|continue", re.I))
        if await b.count():
            await b.first.click()
        else:
            await p.first.press("Enter")
        for _ in range(int(timeout / 400)):                # wait until the form appears (no fixed sleep)
            if await form_visible(page):
                break
            body = (await page.locator("body").inner_text())[:1000]
            if re.search("incorrect password|wrong password", body, re.I):
                raise RuntimeError("Airtable rejected the password")
            await page.wait_for_timeout(400)
        else:
            raise RuntimeError("Form questions did not load after entering the password")
    await dismiss_cookies(page)


async def dismiss_cookies(page):
    """The Transcend 'Cookie Preferences' banner sits on top of the Submit button - remove it."""
    for name in (r"reject all", r"^\s*agree\s*$"):
        for target in [page] + list(page.frames[1:]):
            try:
                b = target.get_by_role("button", name=re.compile(name, re.I))
                if await b.count() and await b.first.is_visible():
                    await b.first.click(timeout=3000)
                    await page.wait_for_timeout(500)
                    break
            except Exception:
                pass
    try:   # last resort: delete the banner so it can never intercept clicks
        await page.evaluate("""() => document.querySelectorAll(
            '#transcend-shadow-root, [id*=transcend i], iframe[src*=transcend i]').forEach(e => e.remove())""")
    except Exception:
        pass


async def form_submitted(page):
    """True ONLY when Airtable really shows a confirmation. Errors / crashed / blank pages are NOT success."""
    try:
        if page.is_closed():
            return False
        body = (await page.locator("body").inner_text())[:3000]
        if re.search(r"thank you|has been submitted|response (has been )?(recorded|submitted)|submit another", body, re.I):
            return True
        # custom confirmation text: form questions gone AND the page still shows real, non-error content
        if await page.locator(CONTAINER).count() == 0 and len(body.strip()) > 20 \
                and not re.search(r"something went wrong|error|try again|crash|not found", body, re.I):
            return True
        return False
    except Exception:
        return False      # page crashed / context lost -> do NOT claim success


async def click_submit(page, debug_dir=None):
    """Click Submit, trying several methods, and verify that the form really got submitted."""
    await dismiss_cookies(page)
    btn = page.get_by_role("button", name=re.compile(r"^\s*submit\s*$", re.I)).last
    if not await btn.count():
        raise RuntimeError("Submit button not found")
    await btn.scroll_into_view_if_needed()
    for _ in range(12):                                   # wait until Airtable enables it
        if await btn.is_enabled():
            break
        await page.wait_for_timeout(300)
    if not await btn.is_enabled():
        raise RuntimeError("Submit stays disabled")

    async def m_click():
        await btn.click(timeout=4000)

    async def m_mouse():
        bb = await btn.bounding_box()
        await page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)

    async def m_force():
        await btn.click(force=True, timeout=3000)

    async def m_js():
        await btn.evaluate("e => e.click()")

    async def m_keyboard():
        await btn.focus()
        await page.keyboard.press("Enter")

    async def m_requestsubmit():
        await btn.evaluate("e => { const f = e.closest('form'); if (f && f.requestSubmit) f.requestSubmit(e); else e.click(); }")

    tried = []
    for name, fn in (("click", m_click), ("mouse", m_mouse), ("force", m_force),
                     ("js", m_js), ("enter-key", m_keyboard), ("requestSubmit", m_requestsubmit)):
        try:
            await fn()
            tried.append(name)
            polls = 30 if len(tried) == 1 else 16        # 15 s after the 1st click (avoid double submit), 8 s later
        except Exception:
            tried.append(f"{name}(err)")
            polls = 8                                      # a click that raised may still have submitted (page changed)
        for _ in range(polls):
            if await form_submitted(page):
                return name
            await page.wait_for_timeout(500)
    msg = ""
    try:
        msg = (await page.locator("body").inner_text())[-400:].replace("\n", " | ")
    except Exception:
        pass
    if debug_dir:
        try:
            Path(debug_dir).mkdir(exist_ok=True)
            await page.screenshot(path=str(Path(debug_dir) / "submit_failed.png"), full_page=True)
        except Exception:
            pass
    bad = []
    try:     # which fields does Airtable itself mark as invalid ("field is required" / "invalid")?
        bad = await page.locator(CONTAINER).evaluate_all("""els => els.filter(e => /is required|invalid|must be|not valid/i.test(e.innerText || ''))
            .map(e => ((e.innerText || '').split('\\n').map(x => x.trim()).filter(Boolean).find(l => l !== '*') || '?').slice(0, 40))""")
    except Exception:
        pass
    who = ("INVALID/REQUIRED FIELD(S): " + ", ".join(bad) + " | ") if bad else ""
    raise RuntimeError(f"{who}Submit clicked ({tried[0]}...) but form not submitted. Page bottom says: {msg[-160:]}")


# ---------------------------------------------------------------- scanning
SCAN_JS = """els => els.map((el, i) => {
  const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
  const label = (lines.find(l => l !== '*') || '').replace(/\\s*\\*+$/, '').trim();
  const txt = el.querySelector('textarea, input:not([type=file]):not([type=hidden])');
  return {
    i, label,
    file: !!el.querySelector('input[type=file]') || /click to browse|drop files/i.test(el.innerText || ''),
    combo: !!el.querySelector('[role=combobox]'),
    multi: !!el.querySelector('[aria-label="Selected options"]'),
    text: !!txt,
    pre: el.querySelectorAll('[aria-label="Selected options"] li').length > 0
         || !!(txt && (txt.value || '').trim()),
    req: /\\*/.test((lines[0]||'') + (lines[1]||'')) || !!el.querySelector('[aria-description*="Required" i]')
  };
})"""

# Tags every option leaf in the open dropdown with data-bf-i and returns their text.
OPTIONS_JS = """(sel) => {
  document.querySelectorAll('[data-bf-i]').forEach(e => e.removeAttribute('data-bf-i'));
  const inp = [...document.querySelectorAll('input')].find(
      i => i.offsetParent !== null && /find an option/i.test(i.placeholder || ''));
  if (!inp) return [];
  let root = inp.parentElement;
  while (root && root !== document.body && !(root.innerText || '').trim()) root = root.parentElement;
  if (!root) return [];
  const out = [];
  root.querySelectorAll('*').forEach(e => {
    if (e.children.length === 0 && e !== inp && e.offsetParent !== null) {
      const t = (e.textContent || '').trim();
      if (t) { e.setAttribute('data-bf-i', String(out.length)); out.push(t); }
    }
  });
  return out;
}"""


def choose(options, value):
    v = value.strip()
    lv = v.lower()
    for test in (lambda o: o == v,
                 lambda o: o.lower() == lv,
                 lambda o: o.lower().startswith(lv),
                 lambda o: lv in o.lower()):
        for i, o in enumerate(options):
            if test(o):
                return i
    low = [o.lower() for o in options]
    m = difflib.get_close_matches(lv, low, n=1, cutoff=0.8)   # handles typos like Anesthesialogist
    return low.index(m[0]) if m else None


SCROLL_JS = """(reset) => {
  const inp = [...document.querySelectorAll('input')].find(
      i => i.offsetParent !== null && /find an option/i.test(i.placeholder || ''));
  if (!inp) return false;
  let root = inp.parentElement;
  while (root && root !== document.body && !(root.innerText || '').trim()) root = root.parentElement;
  if (!root) return false;
  const sc = [root, ...root.querySelectorAll('*')].find(e => {
    const o = getComputedStyle(e).overflowY;
    return (o === 'auto' || o === 'scroll') && e.scrollHeight > e.clientHeight + 2;
  });
  if (!sc) return false;
  const before = sc.scrollTop;
  sc.scrollTop = reset ? 0 : before + sc.clientHeight * 0.8;
  return sc.scrollTop !== before;
}"""


def strict(options, value):
    v = value.strip()
    for test in (lambda o: o == v, lambda o: o.lower() == v.lower()):
        for i, o in enumerate(options):
            if test(o):
                return i
    return None


async def pick_option(page, container, value):
    combo = container.locator('[role="combobox"]').last      # "+" button for multi-select
    await combo.scroll_into_view_if_needed()
    await combo.click()
    search = page.locator(SEARCH)
    try:
        await search.first.wait_for(state="visible", timeout=5000)
    except Exception:
        raise RuntimeError("dropdown did not open")
    idx, options = None, []
    for q in dict.fromkeys([value, value[:4]]):
        await search.first.fill(q)
        await page.wait_for_timeout(200)
        for _ in range(12):                                     # wait until the filtered list is there
            if await page.evaluate(OPTIONS_JS, SEARCH):
                break
            await page.wait_for_timeout(100)
        await page.evaluate(SCROLL_JS, True)                    # back to top of the list
        for _ in range(40):                                     # long lists are scrolled (virtualised)
            options = await page.evaluate(OPTIONS_JS, SEARCH)
            idx = strict(options, value)                        # exact match anywhere in the list wins
            if idx is not None or not await page.evaluate(SCROLL_JS, False):
                break
            await page.wait_for_timeout(120)
        if idx is not None:
            break
        await page.evaluate(SCROLL_JS, True)
        await page.wait_for_timeout(150)
        options = await page.evaluate(OPTIONS_JS, SEARCH)
        idx = choose(options, value)                            # loose / typo match on the first page
        if idx is not None:
            break
    if idx is None:
        await page.keyboard.press("Escape")
        raise RuntimeError(f'option "{value}" not found in dropdown')
    await page.locator(f'[data-bf-i="{idx}"]').first.click()
    await page.wait_for_timeout(200)
    if await search.count() and await search.first.is_visible():
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(80)
    return options[idx]


async def upload(page, container, path):
    """Hand the file to Airtable (fast). Returns a coroutine-function that waits until the file name shows up."""
    inputs = container.locator("input[type=file]")
    if await inputs.count():
        await inputs.first.set_input_files(str(path))
    else:
        async with page.expect_file_chooser(timeout=8000) as fc:
            await container.get_by_text(re.compile("click to browse|drop files", re.I)).first.click()
        await (await fc.value).set_files(str(path))

    async def wait_done():
        try:
            await container.get_by_text(Path(path).name).first.wait_for(timeout=12000)
        except Exception:
            await page.wait_for_timeout(1000)
    return wait_done


async def missing_required(page):
    body = await page.locator("body").inner_text()
    m = re.search(r"Some required fields are empty:?\s*(.*?)(?:Clear form|Submit|$)", body, re.S)
    if not m:
        return []
    return [l.strip(" •\t") for l in m.group(1).splitlines() if l.strip(" •\t")]


def _known_options():
    import json
    known = set()
    for name in ("job_options.json", "qualification_options.json"):
        try:
            known.update(o.lower() for o in json.load(open(Path(__file__).parent / "static" / name, encoding="utf-8")))
        except Exception:
            pass
    return known


KNOWN_OPTIONS = _known_options()


def split_multi(v):
    """Split a multi-select cell. ; and | always split. A part that is a known option (e.g. 'X ray, MRI technician')
    is kept whole; otherwise commas split too, except inside brackets like 'International (DHA, MOH)'."""
    out = []
    for part in re.split(r"\s*[;|]\s*", v):
        part = part.strip()
        if not part:
            continue
        if part.lower() in KNOWN_OPTIONS:
            out.append(part)
        else:
            out += [p.strip() for p in re.split(r",(?![^()]*\))", part) if p.strip()]
    return out


def _load_options(name):
    import json
    try:
        return json.load(open(Path(__file__).parent / "static" / name, encoding="utf-8"))
    except Exception:
        return []


QUAL_OPTIONS = _load_options("qualification_options.json")


def map_qualification(value):
    """Map a qualification cell (UI ticks or CSV text) to real dropdown options.
    Returns (parts, missed): parts = option names to select, missed = values that are not in the dropdown."""
    parts, missed = [], []
    squash = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    for p in split_multi(value):
        hit = None
        for test in (lambda o: o == p,                       # exact, case-sensitive (BAMS != bams)
                     lambda o: o.lower() == p.lower(),
                     lambda o: squash(o) == squash(p)):       # B.H.M.S == BHMS
            hit = next((o for o in QUAL_OPTIONS if test(o)), None)
            if hit:
                break
        if not hit and QUAL_OPTIONS:
            m = difflib.get_close_matches(p.lower(), [o.lower() for o in QUAL_OPTIONS], n=1, cutoff=0.88)
            hit = next((o for o in QUAL_OPTIONS if m and o.lower() == m[0]), None)
        if hit:
            if hit not in parts:
                parts.append(hit)
        elif not QUAL_OPTIONS:
            parts.append(p)                                  # no list available: try the text as typed
        else:
            missed.append(p)
    return parts, missed


# ---------------------------------------------------------------- one row
async def fill_form(page, row, ui):
    """Fill the open form. Returns (filled_labels, warnings)."""
    containers = page.locator(CONTAINER)
    info = await containers.evaluate_all(SCAN_JS)
    filled, warns, timings, kept = [], [], [], []
    pending = []                                   # uploads running in the background while other fields are filled
    info = sorted(info, key=lambda x: not x["file"])   # file fields first -> uploads start immediately
    for it in info:
        label = it["label"]
        _t = time.monotonic()
        _cb = (ui or {}).get("progress")
        key, aliases, exclude = match_rule(label)
        if key:
            value = resolve(key, aliases, exclude, row, ui)
        else:   # unknown question: use a CSV column with the same name, if any
            value = val(row, [label]) if label else ""
        # Do not blindly skip a pre-selected combo. The Airtable UI can expose
        # an empty/placeholder selection container, and the dashboard defaults
        # (job/qualification) still need to be applied to the real form.
        # Text fields that are genuinely pre-filled are kept unchanged.
        if it.get("pre") and not it["file"] and not it["combo"]:
            kept.append(label)
            continue
        if not value:
            if it.get("pre") and it["combo"]:
                kept.append(label)
            elif it.get("req"):
                warns.append(f'{label}: REQUIRED, no CSV column or dashboard default for it')
            continue
        c = containers.nth(it["i"])
        if _cb:
            _cb(f"filling '{label[:30]}'")
        try:
            if it["file"]:
                f = Path(value.strip().strip('"')).expanduser()
                if not f.exists() and (ui or {}).get("cv_dir"):      # server mode: match by file name in uploaded CVs
                    base = re.split(r"[\\/]", value.strip().strip('"'))[-1].lower()
                    hit = [p for p in Path(ui["cv_dir"]).glob("*") if p.name.lower() == base]
                    f = hit[0] if hit else f
                if not f.exists():
                    warns.append(f'{label}: file not found ({f})')
                    continue
                pending.append(await upload(page, c, f))
            elif it["combo"]:
                # These Airtable questions are configured as multi-selects. Do not
                # rely only on the presence of an existing <ul>: Airtable may not
                # render that list until the first option is selected.
                is_multi_target = key in ("job", "qualification") or it["multi"]
                if key == "qualification":
                    parts, missed = map_qualification(value)
                    if missed:
                        warns.append(f'{label}: not in dropdown -> {", ".join(missed)}')
                else:
                    parts = split_multi(value) if is_multi_target else [value]

                def clean_chip(text):
                    text = re.sub(r"\\s*[×x✕✖]\\s*$", "", str(text or ""), flags=re.I)
                    return norm(text)

                async def selected_values():
                    # Airtable's selected multi-select values are rendered as li
                    # elements under this accessible list.
                    try:
                        raw = await c.locator('[aria-label="Selected options"] li').all_inner_texts()
                    except Exception:
                        raw = []
                    return {clean_chip(t) for t in raw if clean_chip(t)}

                have = await selected_values()
                for part in parts:
                    if clean_chip(part) in have:
                        continue
                    chosen = await pick_option(page, c, part)
                    await page.wait_for_timeout(350)
                    have = await selected_values()
                    if clean_chip(part) not in have and clean_chip(chosen) not in have:
                        raise RuntimeError(
                            f'{label}: clicked "{part}" but Airtable did not show it as selected; '
                            f'visible selections: {", ".join(sorted(have)) or "none"}'
                        )
            elif it["text"]:
                box = c.locator("textarea, input:not([type=file]):not([type=hidden])").first
                await box.scroll_into_view_if_needed()
                await box.fill(value)
                if (await box.input_value()) != value:      # React ignored fill -> type like a human
                    await box.click()
                    await page.keyboard.press("Control+A")
                    await page.keyboard.type(value, delay=20)
                await box.press("Tab")        # blur so Airtable re-validates required fields
                await page.wait_for_timeout(40)
            else:
                continue
            filled.append(label)
            timings.append((time.monotonic() - _t, label))
        except Exception as e:
            warns.append(f"{label}: {str(e)[:120]}")
            timings.append((time.monotonic() - _t, label))
    if pending:
        _t = time.monotonic()
        if (ui or {}).get("progress"):
            ui["progress"]("waiting for CV upload to finish")
        await asyncio.gather(*(w() for w in pending), return_exceptions=True)
        timings.append((time.monotonic() - _t, "upload wait"))
    fill_form.last_kept = ", ".join(k[:25] for k in kept)
    slow = sorted(timings, reverse=True)[:3]
    fill_form.last_timing = ", ".join(f"{l[:25]} {t:.0f}s" for t, l in slow)
    return filled, warns
