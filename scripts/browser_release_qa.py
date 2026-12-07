"""Fresh browser matrix for current standalone, hosted and individual-plan targets."""
from __future__ import annotations

import functools
import json
import re
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from playwright.sync_api import sync_playwright
import css_audit
import evidence
import fixed_bars
import top_bar_tools
import qa_matrix
import reading_floor
import shot_review_qa
import sun_panel_qa

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "CURRENT_BROWSER_QA.json"
# X05: every page that ships, whose stylesheets the browser is asked about.
STYLED = [*sorted((ROOT / "dist/canon6d_sota_hosted").rglob("*.html")), ROOT / "index.html", ROOT / "field_card.html",
          *sorted((ROOT / "plans").glob("plan_*.html"))]
# Every artefact this matrix actually loads, fingerprinted into the report.
AUDITED = list(dict.fromkeys([
    ROOT / "index.html",
    ROOT / "dist/canon6d_sota_hosted/index.html",
    ROOT / "field_card.html",
    ROOT / "dist/canon6d_sota_hosted/field_card.html",
    ROOT / "data/plans.json",
    *sorted((ROOT / "plans").glob("plan_*.html")),
    *sorted((ROOT / "dist/canon6d_sota_hosted/plans").glob("plan_*.html")),
    ROOT / "dist/canon6d_sota_hosted/sw.js",
    ROOT / "dist/canon6d_sota_hosted/assets/hosted.css",
    *STYLED,
]))
results = []
SLIDER_TENTHS = "e=>[0.1,0.9].map(f=>String(Math.round(+e.min+f*(e.max-e.min))))"
# Y21: where a plan's «Mostrando:» block wraps under the plan's name, its text starts where the name starts.
SHOWING_MISALIGNED = """(plans)=>plans.flatMap(p=>{selectPlan(p);
const label=[...document.querySelectorAll('#plan-detail-content div')].find(d=>d.textContent.trim()==='Mostrando:');
const box=label.parentElement,name=box.parentElement.querySelector('h3'),range=document.createRange();range.selectNodeContents(label);
const text=range.getBoundingClientRect(),n=name.getBoundingClientRect();
return box.getBoundingClientRect().top>=n.bottom-1&&Math.abs(text.left-n.left)>1?[[p,Math.round(text.left),Math.round(n.left)]]:[]})"""


def record(name, passed, detail=""):
    results.append({"name": name, "pass": bool(passed), "detail": detail})
    if not passed:
        raise AssertionError(f"{name}: {detail}")


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        # No HTTP caching: otherwise Chromium's heuristic freshness answers
        # "offline" requests from its disk cache and the worker is never tested.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


# Settle every image on load or error (a cache miss offline ends in error), then
# list the ones without pixels. decode() alone can reject on a slow load.
DECODE_ALL = """async()=>{const xs=[...document.querySelectorAll('.shot-card img')];xs.forEach(x=>x.loading='eager');
await Promise.all(xs.map(x=>x.complete?null:new Promise(done=>{x.addEventListener('load',done,{once:true});x.addEventListener('error',done,{once:true});setTimeout(done,20000)})));
return xs.filter(x=>!x.naturalWidth).map(x=>x.src.split('/').pop())}"""
# The worker keys every copy by its revision (path?__rev=…), so compare paths, not URLs.
WARMED = """async()=>{let n=0;for(const k of await caches.keys()){for(const r of await (await caches.open(k)).keys()){if(new URL(r.url).pathname.endsWith('.webp'))n++}}
return n>=20&&!!(await caches.match(location.href,{ignoreSearch:true}))}"""


def wait_until(page, predicate: str, timeout_s: float = 30.0) -> None:
    """Poll an async predicate. page.wait_for_function treats a returned Promise
    as truthy and returns at once (checked against Playwright 1.55), so a
    predicate that reads the Cache API must be awaited through page.evaluate."""
    deadline = time.monotonic() + timeout_s
    while not page.evaluate(predicate):
        if time.monotonic() > deadline:
            raise TimeoutError(f"still false after {timeout_s:.0f} s: {predicate[:80]}")
        page.wait_for_timeout(250)


# Z03: a heading never splits a word across lines, at any width of the matrix. The blind
# comparison of 21 Nov 2026 saw the techniques page's title break «fotogra-fía» at 1440 px: the
# challenge pages hyphenated their 6rem titles, and the browser did so wherever it filled a line.
SPLIT_WORDS = r"""()=>{const out=[];for(const h of document.querySelectorAll('h1,h2')){
const walk=document.createTreeWalker(h,NodeFilter.SHOW_TEXT);let n;while((n=walk.nextNode())){const re=/[\p{L}\p{N}]{4,}/gu;let m;
while((m=re.exec(n.data))){const r=document.createRange();r.setStart(n,m.index);r.setEnd(n,m.index+m[0].length);
const tops=new Set([...r.getClientRects()].filter(x=>x.width>0).map(x=>Math.round(x.top)));if(tops.size>1)out.push(h.tagName+' '+m[0])}}}return out}"""
HEADING_PAGES = ("index.html", "challenges/arquitectura-en-foco/index.html", "challenges/arquitectura-en-foco/wiki-tecnicas.html",
                 "challenges/arquitectura-en-foco/field-card.html", "challenges/arquitectura-en-foco/iphone-maps.html")


def headings_kept_whole(browser):
    for path in HEADING_PAGES:
        for width, height in qa_matrix.REQUIRED_VIEWPORTS:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto((ROOT / "dist/canon6d_sota_hosted" / path).as_uri(), wait_until="load", timeout=60000)
            split = page.evaluate(SPLIT_WORDS)
            record(f"{path} {width} headings keep their words whole", not split, split[:8])
            page.close()


# Z07: a bar that stays on screen while the page scrolls (sticky or fixed, at least 60 % of the
# screen wide, with text) is opaque or blurs what passes under it. Three of four blind raters of
# 21 Nov 2026 read the challenge pages' 96 % opaque section bar as ghosted card text.
SEE_THROUGH_BARS = r"""()=>[...document.querySelectorAll('body *')].filter(e=>{const s=getComputedStyle(e),r=e.getBoundingClientRect();
return (s.position==='sticky'||s.position==='fixed')&&e.checkVisibility()&&r.height>0&&r.width>=0.6*innerWidth&&e.textContent.trim()})
.map(e=>{const s=getComputedStyle(e),m=s.backgroundColor.match(/rgba?\(([^)]+)\)/),a=m?(m[1].split(/[ ,\/]+/).filter(Boolean)[3]??'1'):'1';
return {bar:e.tagName+(e.id?'#'+e.id:''),background:s.backgroundColor,alpha:parseFloat(a),blur:s.backdropFilter}})
.filter(x=>x.alpha<1&&(!x.blur||x.blur==='none'))"""
BAR_PAGES = HEADING_PAGES + ("field_card.html", "plans/plan_a.html")


def bars_hide_what_scrolls_under_them(browser):
    for path in BAR_PAGES:
        for width, height in qa_matrix.REQUIRED_VIEWPORTS:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto((ROOT / "dist/canon6d_sota_hosted" / path).as_uri(), wait_until="load", timeout=60000)
            page.evaluate("scrollTo(0, 1500)")
            see_through = page.evaluate(SEE_THROUGH_BARS)
            record(f"{path} {width} bars hide what scrolls under them", not see_through, see_through[:4])
            page.close()


def hosted_plan_offline(browser):
    """U05: a hosted plan page visited once works offline, both subjects, all ten diagrams."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT / "dist/canon6d_sota_hosted")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    page.goto(f"http://127.0.0.1:{server.server_address[1]}/plans/plan_a.html", wait_until="load", timeout=60000)
    page.wait_for_function("navigator.serviceWorker.controller!==null", timeout=30000)
    wait_until(page, WARMED, 30)
    # Stop the server rather than emulate offline: Chromium's offline emulation
    # does not reach requests the service worker makes, so it cannot fail.
    server.shutdown()
    server.server_close()
    page.reload(wait_until="load")
    record("hosted plan_a offline after one visit: page itself", "plan-orientation" in page.content())
    for subject in ("human", "dog"):
        page.evaluate("s=>setVariant(s)", subject)
        missing = page.evaluate(DECODE_ALL)
        count = page.locator(".shot-card img").count()
        record(f"hosted plan_a offline after one visit: {subject} diagrams decode", count == 10 and not missing, missing)
    context.close()


PANEL_FLOOR = """(panel)=>{const small=[],tiny=[];for(const e of document.querySelectorAll(panel+', '+panel+' *')){const r=e.getBoundingClientRect();
if(!r.width||!r.height)continue;if([...e.childNodes].some(n=>n.nodeType===3&&n.textContent.trim())&&parseFloat(getComputedStyle(e).fontSize)<12)small.push(e.tagName);
if(e.matches('summary,button,a')&&(r.width<44||r.height<44))tiny.push(e.textContent.trim().slice(0,20))}return {small,tiny}}"""


def error_log(browser):
    """X04: failures on a plan page reach the home page's log, cleaned, and nothing is sent."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT / "dist/canon6d_sota_hosted")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    context = browser.new_context(viewport={"width": 390, "height": 844})
    sent = []
    context.on("request", lambda request: sent.append(request.method + " " + request.url))
    plan = context.new_page()
    plan.goto(base + "plans/plan_b.html?token=secreto#x", wait_until="networkidle", timeout=60000)
    sent.clear()
    # Both fire after evaluate returns: Playwright would otherwise await the rejected promise itself.
    plan.evaluate("setTimeout(()=>{throw new Error('prueba del registro https://example.org/a?clave=1')},0);"
                  "setTimeout(()=>{Promise.reject(new Error('promesa de prueba'))},0)")
    plan.wait_for_timeout(500)
    record("error log: a thrown error and a rejected promise send no request", sent == [], sent)
    home = context.new_page()
    home.goto(base, wait_until="load", timeout=60000)
    home.locator("#diag > summary").click()
    items = home.locator("#diag-list li").all_inner_texts()
    record("error log: the home page lists both, with the page they came from",
           len(items) == 2 and all("/plans/plan_b.html" in item for item in items)
           and any("prueba del registro https://example.org/a" in item for item in items), items)
    stored = home.evaluate("localStorage.getItem('focalruta-errores-v1')")
    record("error log: no query string, fragment or browser identity is kept",
           not re.search(r"secreto|clave|token|Mozilla|HeadlessChrome", stored), stored)
    record("error log: the report link carries the log to a new GitHub issue",
           (home.locator("#diag-report").get_attribute("href") or "").startswith("https://github.com/PillB/focalruta/issues/new?")
           and "promesa de prueba" in parse_qs(urlsplit(home.locator("#diag-report").get_attribute("href")).query)["body"][0])
    floor = home.evaluate(PANEL_FLOOR, "#diag")
    record("error log: 12 px text and 44 px controls in the open panel", not floor["small"] and not floor["tiny"], floor)
    # Without a clipboard (an older browser, a page opened from a file) «Copiar» did nothing at all
    # (red team on PR #21, F7): it now says so and selects the log, ready to copy by hand.
    home.evaluate("Object.defineProperty(navigator,'clipboard',{value:undefined,configurable:true})")
    home.locator("#diag-copy").click()
    said, selected = home.locator("#diag-copy").inner_text().strip(), home.evaluate("String(getSelection())")
    record("error log: without a clipboard, «Copiar» says so and selects the log",
           said == "Selecciona y copia el texto" and "promesa de prueba" in selected, [said, selected[:80]])
    home.locator("#diag-clear").click()
    kept = home.locator("#diag-list li").count()
    home.locator("#diag-clear").click()
    record("error log: clearing takes a second tap", kept == 2 and home.locator("#diag-list li").count() == 0
           and home.locator("#diag-empty").is_visible(), kept)
    context.close()
    server.shutdown()


NOTICE = "#offline-notice"
# The home page's own stylesheet, as the page applied it: the copy served under another
# path resolved it under that path and got nothing.
LANDED = """(base)=>({path:location.pathname+location.search,
rules:[...document.styleSheets].filter(s=>s.href&&s.href.startsWith(base+'assets/hosted.css')).map(s=>{try{return s.cssRules.length}catch(e){return -1}})})"""
# The last one is well formed but no page of the site: Pages is case-sensitive, so its link
# would lead nowhere (red team on PR #21, F6).
FORGED = ("javascript:alert(1)", "//example.org/x.html", "<img src=x onerror=alert(1)>.html", "../../x.html", "plans/plan_c.html#x",
          "plans/PLAN_C.html")


def unsaved_page_offline(browser):
    """Live check of 56a6e97, M7: offline, a page never saved opens the home page, which says
    which page it was and links back to it and to the field card; a forged name shows nothing."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT / "dist/canon6d_sota_hosted")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"
    context = browser.new_context(viewport={"width": 320, "height": 640})
    page = context.new_page()
    shown = []
    for forged in FORGED:
        page.goto(base + "index.html?sin-conexion=" + quote(forged, safe=""), wait_until="domcontentloaded", timeout=60000)
        if page.locator(NOTICE).is_visible():
            shown.append([forged, page.evaluate("s=>[...document.querySelectorAll(s+' a')].map(a=>a.href)", NOTICE)])
    record("offline notice: a forged page name shows nothing", not shown, shown)
    page.goto(base, wait_until="load", timeout=60000)
    page.wait_for_function("navigator.serviceWorker.controller!==null", timeout=30000)
    # A real cut, as in U05: Chromium's offline emulation does not reach the worker's own requests.
    server.shutdown()
    server.server_close()
    for path, name in (("plans/plan_c.html", "el plan C"), ("challenges/arquitectura-en-foco/wiki-tecnicas.html", "«wiki-tecnicas»")):
        page.goto(base + path, wait_until="load", timeout=60000)
        landed = page.evaluate(LANDED, base)
        record(f"offline: {path}, never saved, opens the styled home page", landed["path"] == "/index.html"
               and len(landed["rules"]) == 1 and landed["rules"][0] > 100, landed)
        notice = page.locator(NOTICE)
        said = notice.inner_text() if notice.is_visible() else None
        links = page.evaluate("s=>[...document.querySelectorAll(s+' a')].map(a=>a.href)", NOTICE)
        record(f"offline: the home page says {name} was not saved, with links back to it and to the field card",
               bool(said) and name in said and links == [base + path, base + "field_card.html"], [said, links])
        floor = page.evaluate(PANEL_FLOOR, NOTICE)
        fits = page.evaluate("s=>{const n=document.querySelector(s),d=document.documentElement;"
                             "return !!n&&n.scrollWidth<=n.clientWidth&&d.scrollWidth<=d.clientWidth}", NOTICE)
        record(f"offline notice for {path} at 320 px: 12 px text, 44 px controls, nothing past the edge",
               bool(said) and not floor["small"] and not floor["tiny"] and fits, [floor, fits])
    context.close()


# V19: each dialog opened from the button a reader would press keeps the rest of the
# page out of reach while open (a native modal, or everything else inert), then, closed
# with Escape, hands focus back to that button and leaves nothing on the page inert.
DIALOGS = (
    ("session", "button[onclick='openSessionRun()']:visible", "#session-run-dialog"),
    ("field card", "button[onclick='openFieldCard()']:visible", "#field-card-modal"),
    ("shot", "#plan-detail-content button[onclick^='openModal(']:visible", "#shot-modal"),
)
FOCUS_INSIDE = "(d)=>{const m=document.querySelector(d);return !!m&&m.contains(document.activeElement)}"
AFTER_ESCAPE = """(d)=>{const m=document.querySelector(d);return {closed:!(m.open||m.classList.contains('fc-modal-open')),
back:document.activeElement?.dataset.qaTrigger==='1',inert:[...document.querySelectorAll('[inert]')].map(e=>e.id||e.tagName)}}"""
# Blocked: the dialog is :modal, or every other child of <body> is inert.
BLOCKS_THE_REST = """(d)=>{const m=document.querySelector(d),rest=[...document.body.children].filter(el=>!el.contains(m)&&!['SCRIPT','STYLE','TEMPLATE'].includes(el.tagName));
return {modal:m.matches(':modal'),rest_inert:rest.every(el=>el.inert)}}"""
# Where Tab leaves focus: outside the dialog counts only if it lands on the page, not the browser.
FOCUS_ESCAPED = "(d)=>{const m=document.querySelector(d),a=document.activeElement;return !!a&&a!==document.body&&!m.contains(a)?(a.id||a.tagName):''}"
TABS = 30


def keeps_the_rest_out_of_reach(page, dialog):
    blocked = page.evaluate(BLOCKS_THE_REST, dialog)
    escaped = []
    for _ in range(TABS):
        page.keyboard.press("Tab")
        escaped.append(page.evaluate(FOCUS_ESCAPED, dialog))
    escaped = sorted({e for e in escaped if e})
    return (blocked["modal"] or blocked["rest_inert"]) and not escaped, {**blocked, "tab_reached": escaped}


# Focus is inside the dialog in the task that opened it, as showModal() does: a dialog
# that moves focus a task later leaves a moment with focus behind it, and a check that
# reads focus right after the click (CI run 39275854658, the field card).
FOCUS_ON_OPEN = "(b,d)=>{b.click();return document.querySelector(d).contains(document.activeElement)}"


def dialogs_give_focus_back(page, target_name):
    for name, trigger, dialog in DIALOGS:
        button = page.locator(trigger).first
        record(f"{target_name} {name} dialog has focus in the task that opens it", button.evaluate(FOCUS_ON_OPEN, dialog))
        page.keyboard.press("Escape")
        button.evaluate("b=>{document.querySelectorAll('[data-qa-trigger]').forEach(x=>delete x.dataset.qaTrigger);b.dataset.qaTrigger='1'}")
        button.click()
        record(f"{target_name} {name} dialog takes focus from its button", page.evaluate(FOCUS_INSIDE, dialog))
        record(f"{target_name} {name} dialog keeps the rest of the page out of reach while open",
               *keeps_the_rest_out_of_reach(page, dialog))
        page.keyboard.press("Escape")
        after = page.evaluate(AFTER_ESCAPE, dialog)
        record(f"{target_name} {name} dialog closes on Escape and gives focus back", after["closed"] and after["back"] and not after["inert"], after)


def stylesheets_kept(browser):
    """X05: the browser keeps every declaration and selector the site ships (css_audit.py)."""
    sheets = {}
    for path in STYLED:
        for name, text in css_audit.page_css(path):
            sheets.setdefault(text, f"{path.relative_to(ROOT).as_posix()} · {name}")
    page = browser.new_page()
    for text, label in sheets.items():
        dropped = page.evaluate(css_audit.DROPPED, css_audit.checkable(css_audit.parse(text)))
        record(f"{label}: the browser keeps every declaration and selector", not dropped["declarations"] and not dropped["selectors"], dropped)
    page.close()


def card_in_its_dialog(context, home: str):
    page = context.new_page()
    page.goto((ROOT / home).as_uri(), wait_until="load", timeout=60000)
    page.evaluate("openFieldCard()")
    return page


def home_card_looks_like_the_card(browser):
    """X05 and V05: the home page's card is drawn like the card's own page, in each palette."""
    for home, card in (("index.html", "field_card.html"), ("dist/canon6d_sota_hosted/index.html", "dist/canon6d_sota_hosted/field_card.html")):
        for palette in ("light", "dark", "night"):
            context = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark" if palette == "dark" else "light")
            own = context.new_page()
            own.goto((ROOT / card).as_uri(), wait_until="load", timeout=60000)
            embedded = card_in_its_dialog(context, home)
            if palette == "night":
                own.locator(".fc-opts summary").click()  # Z10: the night screen waits behind «Opciones»
                own.locator("#fc-night").check()
                embedded.locator("#field-card-modal .fc-opts summary").click()
                embedded.locator("#field-card-modal #fc-night").check()
            differences = css_audit.card_differences(own.evaluate(css_audit.CARD_LOOK, ".fc-app"),
                                                     embedded.evaluate(css_audit.CARD_LOOK, "#field-card-modal .fc-app"))
            record(f"{home} {palette}: the card in the dialog looks like {card}", not differences, differences[:12])
            context.close()


# V18 with a reader's own gear: lens names as long as real ones, which a select
# sizes itself to (red team, second pass on PR #20). 375 px is the iPhone SE and mini.
LONG_GEAR = {"body": "apsc_canon", "iso": 12800, "lenses": [
    {"name": "Zoom de kit 18–55 mm f/3.5–5.6", "min": 18, "max": 55, "wide": 3.5, "tele": 5.6},
    {"name": "Teleobjetivo de viaje 70–300 mm f/4.5–6.3 con estabilizador", "min": 70, "max": 300, "wide": 4.5, "tele": 6.3}]}
LONG_GEAR_WIDTHS = (320, 375)


def long_gear_page(browser, width, path):
    context = browser.new_context(viewport={"width": width, "height": 640})
    context.add_init_script(f"try{{localStorage.setItem('focalruta-equipo-v1',{json.dumps(json.dumps(LONG_GEAR))})}}catch(e){{}}")
    page = context.new_page()
    page.goto((ROOT / path).as_uri(), wait_until="load", timeout=60000)
    return context, page


def field_card_floor(page) -> dict:
    page.evaluate("document.querySelectorAll('details').forEach(d=>d.open=true)")
    return {"cut": page.evaluate(reading_floor.CUT_OFF, ""), "numbers": reading_floor.numbers_in(page.evaluate(reading_floor.SHOWN_WORDS, ""))}


def record_long_gear(path, width, floor):
    record(f"{path} {width} with long lens names: nothing cut off", not floor["cut"], floor["cut"][:12])
    # V20: the "Con tu equipo" lines are written only for a reader's own gear.
    record(f"{path} {width} with your own gear: numbers written the Peruvian way", not floor["numbers"], floor["numbers"][:12])


def nothing_cut_with_long_gear(browser):
    for width in LONG_GEAR_WIDTHS:
        for path in ("index.html", "dist/canon6d_sota_hosted/index.html"):
            context, page = long_gear_page(browser, width, path)
            record_long_gear(path, width, reading_floor.audit_home(page))
            context.close()
    for path in ("dist/canon6d_sota_hosted/field_card.html", *[f"dist/canon6d_sota_hosted/plans/plan_{x}.html" for x in qa_matrix.PLAN_LETTERS]):
        context, page = long_gear_page(browser, LONG_GEAR_WIDTHS[0], path)
        floor = reading_floor.audit_plan_page(page) if "plans/" in path else field_card_floor(page)
        record_long_gear(path, LONG_GEAR_WIDTHS[0], floor)
        context.close()


def bars_at(browser, url: str, width: int, height: int, home: bool, text: int = 16) -> dict:
    """X07 at one size: what stays on screen, focus going forward and back, in-page links, the address of a
    section and back and forward between two, an id inside a section from the other side of the Sujeto/Hora
    bar where the bars stay (P1), Tab and Shift+Tab across a bar and onto a control just
    under it, and dialogs from a bar; on the home page also a reader's own scroll during a jump, and X08, the
    top bar's tools and focus in it.

    `text` is the reader's default text size in px (Chrome's Large is 20, Very large 24)."""
    context = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
    page = context.new_page()
    if text != 16:
        context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": text}})
    found = {}
    runs = [("stays", lambda: fixed_bars.what_stays(page, width, height, home, text)),
            ("forward", lambda: fixed_bars.tab_through(page, "Tab")),
            ("back", lambda: fixed_bars.tab_through(page, "Shift+Tab")),
            ("jumps", lambda: fixed_bars.jumps(page)),
            ("address", lambda: fixed_bars.address(page, url)),
            ("hash", lambda: fixed_bars.address_changes(page)),
            ("tab", lambda: fixed_bars.tab_in_bars_leaves_page_still(page, fixed_bars.MOTION if text == 16 else ("reduce",)))]
    if fixed_bars.has_room(width, height, text):
        runs.append(("free", lambda: fixed_bars.free_spots_leave_page_still(page)))
        if text == 16:
            runs.append(("inner", lambda: fixed_bars.inner_addresses(page)))
    if text == 16:
        runs.append(("room", lambda: fixed_bars.room_follows_bars(page)))
    if home and text == 16:
        runs.append(("still", lambda: fixed_bars.dialogs_leave_page_still(page)))
        runs.append(("tools", lambda: top_bar_tools.tools_in_view(page, width)))
    if home:
        runs.append(("top focus", lambda: top_bar_tools.focus_in_top_bar(page)))
        runs.append(("kept", lambda: fixed_bars.reader_scroll_kept(page)))
        runs.append(("up", lambda: top_bar_tools.up_button_respects_reduced_motion(page)))
    for kind, run in runs:
        page.goto(url, wait_until="load", timeout=60000)
        found[kind] = run()
    context.close()
    return found


# The reader's default text, larger (Chrome's Large and Very large), at sizes where the
# Sujeto/Hora bar wraps if the bars stay (red team N11: 641-660 px wide at 20 px, up to 769 at
# 24) and at sizes with room for the larger bars.
LARGER_TEXT = ((20, 650, 800), (24, 700, 800), (20, 1024, 768), (24, 1280, 800))


def bars_on_screen(browser):
    """X07 (N9) and X08 (N10): on the home page, standalone and hosted, and on every plan page, at every size."""
    pages = [("standalone", ROOT / "index.html", True), ("hosted", ROOT / "dist/canon6d_sota_hosted/index.html", True),
             *[(f"plan_{x}", ROOT / f"dist/canon6d_sota_hosted/plans/plan_{x}.html", False) for x in qa_matrix.PLAN_LETTERS]]
    names = {"stays": "only what has room stays on screen", "forward": "focus going forward is never behind a bar",
             "back": "focus going back is never behind a bar", "jumps": "links in the bars land clear of them",
             "address": "opening the page at a section's address lands it clear of the bars",
             "hash": "changing only the section in the address, and going back and forward, lands it clear of the bars",
             "inner": "changing the address to an id inside a section, from the other side of the Sujeto/Hora bar, lands it clear of the bars",
             "still": "a dialog opened from a bar that stays closes with the page still",
             "room": "the room kept for the bars follows their whole box",
             "tab": "Tab and Shift+Tab across a bar and back into it leave the page still",
             "free": "Tab and Shift+Tab onto a control just under what stays leave the page still",
             "kept": "a scroll of the reader's own during a jump is kept",
             "tools": "the top bar's tools are whole on screen where there is no bottom bar",
             "top focus": "focus in the top bar lands on a control whole in view",
             "up": "with motion reduced, the ↑ button goes to the top at once"}
    for name, path, home in pages:
        wrong = {kind: {} for kind in names if home or kind not in ("still", "tools", "top focus", "kept", "up")}
        for width, height in qa_matrix.REQUIRED_VIEWPORTS:
            for kind, problems in bars_at(browser, path.as_uri(), width, height, home).items():
                if problems:
                    wrong[kind][f"{width}x{height}"] = problems[:6]
        for kind in wrong:
            record(f"{name} {names[kind]}", not wrong[kind], wrong[kind])
        larger = {}
        for text, width, height in LARGER_TEXT:
            problems = {kind: found[:6] for kind, found in bars_at(browser, path.as_uri(), width, height, home, text).items() if found}
            if problems:
                larger[f"{text}px {width}x{height}"] = problems
        record(f"{name} with larger text, only what has room stays, nothing is behind a bar or cut off in the top bar "
               "and Tab across a bar or onto a control just under it leaves the page still", not larger, larger)


# Y26: on the home pages, the links in the bars followed with the processor slowed twelve times, at the
# sizes where the old hold left sections off on it: very large text on a laptop, default text on a desktop and a phone
# (9 of 9 runs failed before the fix, `Y26_slow_jumps_red.txt`). Plan pages have no sections drawn late.
SLOW_SIZES = ((24, 1280, 800), (16, 1440, 900), (16, 390, 844))


def jumps_on_a_slow_processor(browser):
    for name, path in (("standalone", ROOT / "index.html"), ("hosted", ROOT / "dist/canon6d_sota_hosted/index.html")):
        wrong = {}
        for text, width, height in SLOW_SIZES:
            context = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
            page = context.new_page()
            if text != 16:
                context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": text}})
            page.goto(path.as_uri(), wait_until="load", timeout=60000)
            found = fixed_bars.jumps_on_a_slow_processor(page)
            if found:
                wrong[f"{text}px {width}x{height}"] = found[:6]
            context.close()
        record(f"{name} on a processor slowed {fixed_bars.SLOW_CPU} times, links in the bars land clear of them once still",
               not wrong, wrong)


with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True, args=["--no-sandbox"], **qa_matrix.browser_options())
    targets = {
        "standalone": ROOT / "index.html",
        "hosted": ROOT / "dist/canon6d_sota_hosted/index.html",
    }
    for target_name, target in targets.items():
        for width, height in qa_matrix.REQUIRED_VIEWPORTS:
            page = browser.new_page(viewport={"width": width, "height": height})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(target.as_uri(), wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(150)
            record(f"{target_name} {width} no overflow", page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"))
            misaligned = page.evaluate(SHOWING_MISALIGNED, [f"plan_{letter}" for letter in qa_matrix.PLAN_LETTERS])
            record(f"{target_name} {width} Y21 a wrapped «Mostrando» starts under the plan's name", not misaligned, misaligned)
            record(f"{target_name} {width} no page errors", not errors, errors)
            page.close()

        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(target.as_uri(), wait_until="domcontentloaded", timeout=60000)
        for plan in [f"plan_{letter}" for letter in qa_matrix.PLAN_LETTERS]:
            for subject in ("human", "dog"):
                for slot in ("day", "afternoon", "night"):
                    count = page.evaluate("([p,s,t])=>{selectPlan(p);setVariant(s);setTime(t);return document.querySelectorAll('#plan-detail-content .shot-card').length}", [plan, subject, slot])
                    record(f"{target_name} {plan}/{subject}/{slot} ten cards", count == 10, count)
                    image_count = page.locator("#plan-detail-content .shot-card img").count()
                    record(f"{target_name} {plan}/{subject}/{slot} ten diagrams", image_count == 10, image_count)
        motion = []
        for mode in ("freeze", "pan", "ghost", "trails", "paint", "zoom"):
            page.locator(f'[data-motion="{mode}"]').click()
            # A tenth and nine tenths of the slider's travel, read from it: since Y02 its steps are the dial's.
            low_at, high_at = page.locator("#motion-shutter").evaluate(SLIDER_TENTHS)
            page.locator("#motion-shutter").fill(low_at)
            low = page.locator("#motion-span").inner_text()
            page.locator("#motion-shutter").fill(high_at)
            high = page.locator("#motion-span").inner_text()
            motion.append([mode, low, high])
            record(f"{target_name} motion {mode} differential", low != high, [low, high])
        before = page.locator("#comp-pos").inner_text()
        page.locator("#comp-stage").focus()
        page.keyboard.press("ArrowLeft")
        record(f"{target_name} composition keyboard", before != page.locator("#comp-pos").inner_text())
        page.evaluate("openSessionRun()")
        record(f"{target_name} Session Run modal", page.locator("#session-run-dialog").evaluate("e=>e.open"))
        page.keyboard.press("Escape")
        page.evaluate("openFieldCard()")
        inert = page.evaluate("[...document.body.children].filter(e=>e.id!=='field-card-modal'&&!['SCRIPT','STYLE'].includes(e.tagName)).every(e=>e.inert)")
        record(f"{target_name} Field Card inert", inert)
        page.keyboard.press("Escape")
        page.evaluate("openModal('plan_f','F10')")
        record(f"{target_name} shot detail modal", page.locator("#shot-modal").evaluate("e=>e.open"))
        page.keyboard.press("Escape")
        dialogs_give_focus_back(page, target_name)
        record(f"{target_name} ZIP link resolves", page.locator('a[href="downloads/canon6d_photo_planner_assets.zip"]').first.evaluate("a=>new URL(a.href).protocol==='file:'"))
        record(f"{target_name} interaction errors", not errors, errors)
        page.close()

        sun_panel_qa.check(browser, target.as_uri(), record, f"{target_name} sun")
        shot_review_qa.check(browser, target.as_uri(), record, f"{target_name} review")

        # V10-V12: the reading floor, at every size in the matrix, in every state a reader reaches.
        for width, height in qa_matrix.REQUIRED_VIEWPORTS:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(target.as_uri(), wait_until="load", timeout=60000)
            floor = reading_floor.audit_home(page)
            record(f"{target_name} {width} no text under 12 px", not floor["small"], floor["small"][:12])
            record(f"{target_name} {width} every control at least 44 px", not floor["tiny"], floor["tiny"][:12])
            record(f"{target_name} {width} interface in Spanish", not floor["english"], floor["english"])
            record(f"{target_name} {width} numbers written the Peruvian way", not floor["numbers"], floor["numbers"][:12])
            record(f"{target_name} {width} session and shot dialogs open", not floor["unreached"], floor["unreached"])
            record(f"{target_name} {width} nothing cut off at the edges", not floor["cut"], floor["cut"][:12])
            page.close()

    narrow = browser.new_page(viewport={"width": 320, "height": 640})
    narrow.goto((ROOT / "dist/canon6d_sota_hosted/field_card.html").as_uri(), wait_until="load", timeout=60000)
    narrow.evaluate("document.querySelectorAll('details').forEach(d=>d.open=true)")
    cut = narrow.evaluate(reading_floor.CUT_OFF, "")
    record("field_card 320 nothing cut off at the edges", not cut, cut[:12])
    narrow.close()
    for letter in qa_matrix.PLAN_LETTERS:
        narrow = browser.new_page(viewport={"width": 320, "height": 640})
        narrow.goto((ROOT / f"dist/canon6d_sota_hosted/plans/plan_{letter}.html").as_uri(), wait_until="domcontentloaded", timeout=60000)
        cut = reading_floor.audit_plan_page(narrow)["cut"]
        record(f"plan_{letter} 320 nothing cut off at the edges", not cut, cut[:12])
        narrow.close()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto((ROOT / f"plans/plan_{letter}.html").as_uri(), wait_until="domcontentloaded", timeout=60000)
        for subject in ("human", "dog"):
            for slot in ("day", "afternoon", "night"):
                page.evaluate("([s,t])=>{setVariant(s);setTime(t)}", [subject, slot])
                record(f"plan_{letter} {subject}/{slot} ten cards", page.locator(".shot-card").count() == 10)
        record(f"plan_{letter} correction panel", "35.8 × 23.9 mm" in (page.locator("details").text_content() or ""))
        floor = reading_floor.audit_plan_page(page)
        record(f"plan_{letter} no text under 12 px", not floor["small"], floor["small"][:12])
        record(f"plan_{letter} every control at least 44 px", not floor["tiny"], floor["tiny"][:12])
        record(f"plan_{letter} interface in Spanish", not floor["english"], floor["english"])
        record(f"plan_{letter} numbers written the Peruvian way", not floor["numbers"], floor["numbers"][:12])
        record(f"plan_{letter} no overflow", page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"))
        record(f"plan_{letter} no errors", not errors, errors)
        page.close()
    nothing_cut_with_long_gear(browser)
    headings_kept_whole(browser)
    bars_hide_what_scrolls_under_them(browser)
    hosted_plan_offline(browser)
    unsaved_page_offline(browser)
    error_log(browser)
    stylesheets_kept(browser)
    home_card_looks_like_the_card(browser)
    bars_on_screen(browser)
    jumps_on_a_slow_processor(browser)
    browser.close()

report = {"passed": all(item["pass"] for item in results), "checks": len(results),
          "viewports": [list(viewport) for viewport in qa_matrix.REQUIRED_VIEWPORTS],
          "failures": [item for item in results if not item["pass"]], "results": results}
evidence.write_report(OUT, report, AUDITED)
print(json.dumps({"passed": report["passed"], "checks": report["checks"], "failures": report["failures"]}, ensure_ascii=False, indent=2))
