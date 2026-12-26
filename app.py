"""
Decepticon Quest - Selenium browser inside a Streamlit page.

Pick Chrome / Edge / Brave / Firefox, browse any URL in a live "window"
embedded in the page (click, type, scroll, back/forward), and save the page
as HTML (raw source), MHTML (single-file, Chromium browsers) or PNG.

Run:  streamlit run app.py
"""

from __future__ import annotations

import datetime as dt
import io
import os
import platform
import re
import shutil
from pathlib import Path
from urllib.parse import urlparse

import streamlit as st
import streamlit.components.v1 as components
from PIL import Image
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.keys import Keys

try:
    from streamlit_image_coordinates import streamlit_image_coordinates
except ImportError:  # click-through is optional
    streamlit_image_coordinates = None

SAVE_DIR = Path(__file__).parent / "saved_pages"
BROWSERS = ["Chrome", "Edge", "Brave", "Firefox"]
IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"

# ----------------------------------------------------------------------------
# Browser binary discovery
# ----------------------------------------------------------------------------

def _first_existing(paths: list[str]) -> str | None:
    for p in paths:
        if p and Path(os.path.expandvars(p)).exists():
            return os.path.expandvars(p)
    return None


def find_brave() -> str | None:
    env = os.environ.get("BRAVE_PATH")
    if env and Path(env).exists():
        return env
    return _first_existing([
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/usr/bin/brave-browser",
        "/usr/bin/brave",
        "/snap/bin/brave",
    ]) or shutil.which("brave-browser") or shutil.which("brave")


def linux_chromium() -> tuple[str | None, str | None]:
    """Chromium + chromedriver as installed by apt (e.g. Streamlit Cloud)."""
    binary = shutil.which("chromium") or shutil.which("chromium-browser")
    driver = shutil.which("chromedriver")
    return binary, driver


# ----------------------------------------------------------------------------
# Driver factory
# ----------------------------------------------------------------------------

def _chromium_args(opts, headless: bool, width: int, height: int):
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument(f"--window-size={width},{height}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--force-device-scale-factor=1")
    opts.add_argument("--hide-scrollbars")
    return opts


def create_driver(browser: str, headless: bool, width: int, height: int):
    """Create a WebDriver. Selenium >= 4.6 auto-downloads matching drivers
    (Selenium Manager), so no manual chromedriver/geckodriver setup is needed."""
    if browser == "Chrome":
        opts = _chromium_args(webdriver.ChromeOptions(), headless, width, height)
        service = None
        if IS_LINUX and not shutil.which("google-chrome"):
            binary, drv = linux_chromium()
            if binary:
                opts.binary_location = binary
            if drv:
                service = webdriver.ChromeService(executable_path=drv)
        return webdriver.Chrome(options=opts, service=service)

    if browser == "Edge":
        opts = _chromium_args(webdriver.EdgeOptions(), headless, width, height)
        return webdriver.Edge(options=opts)

    if browser == "Brave":
        binary = find_brave()
        if not binary:
            raise RuntimeError(
                "Brave not found. Install Brave or set the BRAVE_PATH environment "
                "variable to brave.exe."
            )
        opts = _chromium_args(webdriver.ChromeOptions(), headless, width, height)
        opts.binary_location = binary
        return webdriver.Chrome(options=opts)

    if browser == "Firefox":
        opts = webdriver.FirefoxOptions()
        if headless:
            opts.add_argument("-headless")
        opts.add_argument(f"--width={width}")
        opts.add_argument(f"--height={height}")
        drv = webdriver.Firefox(options=opts)
        drv.set_window_size(width, height)
        return drv

    raise ValueError(f"Unknown browser {browser}")


def is_chromium(browser: str) -> bool:
    return browser in ("Chrome", "Edge", "Brave")


# ----------------------------------------------------------------------------
# Session helpers
# ----------------------------------------------------------------------------

ss = st.session_state
ss.setdefault("driver", None)
ss.setdefault("browser_name", None)
ss.setdefault("history", [])
ss.setdefault("last_click", None)
ss.setdefault("error", None)


def stop_driver():
    if ss.driver is not None:
        try:
            ss.driver.quit()
        except Exception:
            pass
    ss.driver = None
    ss.browser_name = None


def normalize_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
        # Looks like a domain? otherwise treat as a search query.
        if " " in raw or "." not in raw:
            from urllib.parse import quote_plus
            return f"https://duckduckgo.com/?q={quote_plus(raw)}"
        raw = "https://" + raw
    return raw


def safe(action, *args, **kwargs):
    """Run a driver action and surface errors instead of crashing the app."""
    try:
        return action(*args, **kwargs)
    except WebDriverException as e:
        ss.error = f"{type(e).__name__}: {e.msg or e}"
    except Exception as e:  # noqa: BLE001
        ss.error = f"{type(e).__name__}: {e}"
    return None


def record_history():
    d = ss.driver
    try:
        url = d.current_url
        title = d.title
    except Exception:
        return
    if not ss.history or ss.history[-1]["url"] != url:
        ss.history.append({"url": url, "title": title or url,
                           "time": dt.datetime.now().strftime("%H:%M:%S")})


def slug_for(url: str) -> str:
    host = urlparse(url).netloc or "page"
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"{host}_{stamp}")


def html_with_base(source: str, url: str) -> str:
    """Inject <base href> so relative CSS/images resolve when opened offline
    or rendered in the in-page HTML view."""
    base = f'<base href="{url}">'
    if re.search(r"<head[^>]*>", source, re.I):
        return re.sub(r"(<head[^>]*>)", r"\1" + base, source, count=1, flags=re.I)
    return base + source


def capture_mhtml(driver) -> bytes | None:
    try:
        res = driver.execute_cdp_cmd("Page.captureSnapshot", {"format": "mhtml"})
        return res["data"].encode("utf-8")
    except Exception:
        return None


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------

st.set_page_config(page_title="Decepticon Quest Browser", page_icon="🌐", layout="wide")
st.markdown(
    """
    <style>
      .block-container {padding-top: 1.2rem;}
      div[data-testid="stImage"] img, iframe {border: 1px solid #8884; border-radius: 6px;}
    </style>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.header("🌐 Browser engine")
    browser = st.selectbox("Browser", BROWSERS, index=0)
    headless = st.toggle("Headless (required on hosted servers)", value=True)
    c1, c2 = st.columns(2)
    width = c1.number_input("Width", 640, 2560, 1280, step=10)
    height = c2.number_input("Height", 480, 1600, 800, step=10)

    b1, b2 = st.columns(2)
    if b1.button("▶ Start", use_container_width=True, type="primary"):
        stop_driver()
        with st.spinner(f"Launching {browser}…"):
            try:
                ss.driver = create_driver(browser, headless, int(width), int(height))
                ss.browser_name = browser
                ss.error = None
            except Exception as e:  # noqa: BLE001
                ss.error = f"Could not start {browser}: {e}"
    if b2.button("■ Stop", use_container_width=True):
        stop_driver()

    if ss.driver:
        st.success(f"{ss.browser_name} running")
    else:
        st.info("No browser running")

    st.divider()
    st.subheader("History")
    if ss.history:
        for i, h in enumerate(reversed(ss.history[-25:])):
            if st.button(f"{h['time']} · {h['title'][:40]}", key=f"hist_{i}",
                         help=h["url"], use_container_width=True) and ss.driver:
                safe(ss.driver.get, h["url"])
        if st.button("Clear history"):
            ss.history = []
            st.rerun()
    else:
        st.caption("Nothing yet.")

st.title("Decepticon Quest · Selenium Browser")

driver = ss.driver
if driver is None:
    st.info("Choose a browser in the sidebar and press **▶ Start**.")
    if ss.error:
        st.error(ss.error)
    st.stop()

# --- Address bar ---------------------------------------------------------
with st.form("nav", clear_on_submit=False, border=False):
    a, b = st.columns([10, 1])
    current = safe(lambda: driver.current_url) or ""
    url_in = a.text_input("URL", value="" if current.startswith("data:") else current,
                          placeholder="Type a URL or search terms…",
                          label_visibility="collapsed")
    go = b.form_submit_button("Go", use_container_width=True, type="primary")
if go and url_in:
    with st.spinner("Loading…"):
        safe(driver.get, normalize_url(url_in))

# --- Toolbar -------------------------------------------------------------
t = st.columns(8)
if t[0].button("◀ Back", use_container_width=True):
    safe(driver.back)
if t[1].button("Forward ▶", use_container_width=True):
    safe(driver.forward)
if t[2].button("⟳ Reload", use_container_width=True):
    safe(driver.refresh)
if t[3].button("⬆ Top", use_container_width=True):
    safe(driver.execute_script, "window.scrollTo(0,0)")
if t[4].button("▲ Up", use_container_width=True):
    safe(driver.execute_script, "window.scrollBy(0,-window.innerHeight*0.8)")
if t[5].button("▼ Down", use_container_width=True):
    safe(driver.execute_script, "window.scrollBy(0,window.innerHeight*0.8)")
if t[6].button("⬇ Bottom", use_container_width=True):
    safe(driver.execute_script, "window.scrollTo(0,document.body.scrollHeight)")
t[7].button("📷 Refresh view", use_container_width=True)  # just reruns

# --- Keyboard ------------------------------------------------------------
with st.expander("⌨ Type into the focused field (click a field in the view first)"):
    with st.form("typing", clear_on_submit=True, border=False):
        k1, k2, k3 = st.columns([7, 2, 2])
        text = k1.text_input("Text", label_visibility="collapsed",
                             placeholder="Text to type…")
        send = k2.form_submit_button("Type", use_container_width=True)
        send_enter = k3.form_submit_button("Type + Enter ⏎", use_container_width=True)
    if send or send_enter:
        keys = text + (Keys.ENTER if send_enter else "")
        safe(lambda: ActionChains(driver).send_keys(keys).perform())
    kk = st.columns(5)
    for col, (label, key) in zip(kk, [("Enter", Keys.ENTER), ("Tab", Keys.TAB),
                                       ("Backspace", Keys.BACKSPACE), ("Esc", Keys.ESCAPE),
                                       ("Page Down", Keys.PAGE_DOWN)]):
        if col.button(label, key=f"key_{label}", use_container_width=True):
            safe(lambda k=key: ActionChains(driver).send_keys(k).perform())

if ss.error:
    st.error(ss.error)
    ss.error = None

# --- Grab state after all actions ----------------------------------------
record_history()
title = safe(lambda: driver.title) or ""
cur_url = safe(lambda: driver.current_url) or ""
png = safe(driver.get_screenshot_as_png)
vp = safe(driver.execute_script, "return [window.innerWidth, window.innerHeight];") or [width, height]

st.caption(f"**{title or 'Untitled'}** — {cur_url}")

view_tab, html_tab, links_tab, save_tab = st.tabs(
    ["🖥 Live window", "📄 Rendered HTML", "🔗 Links", "💾 Save page"])

with view_tab:
    if png is None:
        st.warning("Could not capture the browser window.")
    elif streamlit_image_coordinates is None:
        st.image(png, use_container_width=True)
        st.caption("Install `streamlit-image-coordinates` to enable click-through.")
    else:
        img = Image.open(io.BytesIO(png))
        display_w = min(img.width, 1200)
        click = streamlit_image_coordinates(img, width=display_w, key="viewport")
        st.caption("Click anywhere on the window to click that spot in the real browser.")
        if click and (click.get("x"), click.get("y"), click.get("unix_time")) != ss.last_click:
            ss.last_click = (click.get("x"), click.get("y"), click.get("unix_time"))
            shown_w = click.get("width") or display_w
            scale = vp[0] / shown_w
            x, y = int(click["x"] * scale), int(click["y"] * scale)

            def _click():
                ac = ActionChains(driver)
                ac.w3c_actions.pointer_action.move_to_location(x, y)
                ac.w3c_actions.pointer_action.click()
                ac.perform()

            safe(_click)
            st.rerun()

with html_tab:
    st.caption("The page source rendered directly in this page (scripts may be limited; "
               "use the Live window for full fidelity).")
    src = safe(lambda: driver.page_source) or ""
    components.html(html_with_base(src, cur_url), height=int(height), scrolling=True)

with links_tab:
    links = safe(driver.execute_script, """
        return Array.from(document.querySelectorAll('a[href]'))
          .map(a => [ (a.innerText || a.title || a.href).trim().slice(0,90), a.href ])
          .filter(l => l[1].startsWith('http')).slice(0, 300);
    """) or []
    q = st.text_input("Filter links", placeholder="filter…")
    shown = [l for l in links if q.lower() in (l[0] + l[1]).lower()] if q else links
    st.caption(f"{len(shown)} of {len(links)} links")
    for i, (txt, href) in enumerate(shown[:150]):
        if st.button(txt or href, key=f"lnk_{i}", help=href):
            safe(driver.get, href)
            st.rerun()

with save_tab:
    slug = slug_for(cur_url)
    src = safe(lambda: driver.page_source) or ""
    html_bytes = html_with_base(src, cur_url).encode("utf-8")
    to_disk = st.checkbox(f"Also save a copy on the server in `{SAVE_DIR.name}/`", value=True)

    c1, c2, c3 = st.columns(3)
    c1.download_button("⬇ HTML (page source)", html_bytes, f"{slug}.html",
                       "text/html", use_container_width=True)
    mhtml = capture_mhtml(driver) if is_chromium(ss.browser_name) else None
    if mhtml:
        c2.download_button("⬇ MHTML (complete, single file)", mhtml, f"{slug}.mhtml",
                           "multipart/related", use_container_width=True)
    else:
        c2.button("MHTML (Chromium only)", disabled=True, use_container_width=True)
    full_png = None
    if ss.browser_name == "Firefox":
        full_png = safe(driver.get_full_page_screenshot_as_png)
    c3.download_button("⬇ Screenshot PNG", full_png or png or b"", f"{slug}.png",
                       "image/png", use_container_width=True, disabled=not (full_png or png))

    if to_disk and st.button("💾 Save to server folder"):
        SAVE_DIR.mkdir(exist_ok=True)
        (SAVE_DIR / f"{slug}.html").write_bytes(html_bytes)
        if mhtml:
            (SAVE_DIR / f"{slug}.mhtml").write_bytes(mhtml)
        if png:
            (SAVE_DIR / f"{slug}.png").write_bytes(full_png or png)
        st.success(f"Saved to {SAVE_DIR / slug}.*")

    if SAVE_DIR.exists():
        files = sorted(SAVE_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if files:
            st.markdown("**Saved on server**")
            for f in files[:20]:
                st.download_button(f"{f.name}  ({f.stat().st_size // 1024} KB)",
                                   f.read_bytes(), f.name, key=f"saved_{f.name}")
