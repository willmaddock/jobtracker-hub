"""Template UI real Chromium checks using temporary users/DB/media/browser profile only.

Runs with backend/venv/bin/python, no added packages. Screenshots/results remain
in a new temporary artifacts directory. All owned processes/data are cleaned up.
"""
import argparse
import base64
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlencode, urlsplit


ROOT = Path(__file__).resolve().parents[2]


class CDP:
    def __init__(self, url):
        parsed = urlsplit(url)
        self.sock = socket.create_connection(("127.0.0.1", parsed.port), timeout=15)
        self.identifier = 0
        self.exceptions = []
        self.frames = []
        self.capture_frames = False
        self.history_events = []
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parsed.path} HTTP/1.1\r\nHost: 127.0.0.1:{parsed.port}\r\n"
                           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        headers = b""
        while b"\r\n\r\n" not in headers:
            headers += self.exact(1)
        if b"101" not in headers:
            raise RuntimeError("CDP handshake failed")

    def exact(self, count):
        data = b""
        while len(data) < count:
            part = self.sock.recv(count - len(data))
            if not part:
                raise RuntimeError("CDP closed")
            data += part
        return data

    def send(self, method, params=None):
        self.identifier += 1
        data = json.dumps({"id": self.identifier, "method": method, "params": params or {}}).encode()
        mask = os.urandom(4)
        header = bytes([129, 128 | len(data)]) if len(data) < 126 else bytes([129, 254]) + struct.pack("!H", len(data))
        self.sock.sendall(header + mask + bytes(value ^ mask[i % 4] for i, value in enumerate(data)))
        return self.identifier

    def command(self, method, params=None):
        request_id = self.send(method, params)
        while True:
            prefix = self.exact(2)
            length = prefix[1] & 127
            if length == 126:
                length = struct.unpack("!H", self.exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self.exact(8))[0]
            if prefix[1] & 128:
                raise RuntimeError("Unexpected masked CDP reply")
            reply = json.loads(self.exact(length))
            if reply.get('method') in ('Page.frameNavigated', 'Page.backForwardCacheNotUsed'):
                self.history_events.append({'event': reply['method'], 'data': reply['params']})
            if reply.get('method') == 'Page.screencastFrame':
                if self.capture_frames:
                    self.frames.append(reply['params'])
                self.send('Page.screencastFrameAck', {'sessionId': reply['params']['sessionId']})
            if reply.get("method") == "Runtime.exceptionThrown":
                self.exceptions.append(reply["params"])
            if reply.get("id") == request_id:
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]

    def evaluate(self, expression):
        result = self.command("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        return result["result"].get("value")

    def wait(self, expression):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if self.evaluate("document.readyState === 'complete' && (" + expression + ")"):
                return
            time.sleep(.04)
        raise AssertionError("Browser deadline: " + expression)

    def navigate(self, url):
        self.command('Page.bringToFront')
        self.command("Page.navigate", {"url": url})
        self.wait("location.href === " + json.dumps(url) + " && document.readyState === 'complete'")

    def key(self, name, shift=False):
        codes = {"Tab": 9, "Enter": 13, "Escape": 27, "ArrowRight": 39, "ArrowLeft": 37}
        for kind in ("keyDown", "keyUp"):
            self.command("Input.dispatchKeyEvent", {"type": kind, "key": name, "code": name,
                                                    "windowsVirtualKeyCode": codes[name], "modifiers": 8 if shift else 0,
                                                    **({"text": "\r"} if name == "Enter" and kind == "keyDown" else {})})

    def click(self, selector):
        point = self.evaluate("(()=>{let e=document.querySelector(" + json.dumps(selector) + ");"
                              "if(!e)throw new Error('Missing click target');e.scrollIntoView({block:'nearest'});"
                              "let r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()")
        for kind in ("mousePressed", "mouseReleased"):
            self.command("Input.dispatchMouseEvent", {"type": kind, "button": "left", "clickCount": 1, **point})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", default="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    args = parser.parse_args()
    if not Path(args.chrome).is_file():
        raise SystemExit("Specify an existing Chrome/Chromium binary with --chrome; no dependencies are installed.")
    artifacts = Path(tempfile.mkdtemp(prefix="jth-ui01-browser-"))
    processes, handles, browsers, results = [], [], [], []
    print("ARTIFACTS " + str(artifacts), flush=True)

    def check(name, expression, browser, concealed=False):
        browser.command('Page.bringToFront')
        if not concealed:
            browser.wait("!document.querySelector('script[data-private-actor]') || document.documentElement.hasAttribute('data-private-ready')")
        passed = bool(browser.evaluate(expression))
        results.append({"name": name, "passed": passed})
        print(("PASS " if passed else "FAIL ") + name, flush=True)
        if not passed:
            raise AssertionError(name)

    def shot(browser, name, required=None, full_page=False):
        browser.command('Page.bringToFront')
        browser.wait("!document.querySelector('script[data-private-actor]') || document.documentElement.hasAttribute('data-private-ready')")
        if required:
            browser.wait(required)
            check(name + " required capture state is visible", required, browser)
        options = {"format": "png"}
        if full_page:
            metrics = browser.command('Page.getLayoutMetrics')
            # captureScreenshot clip uses device-independent coordinates. At
            # actual page zoom these differ from cssContentSize; CSS dimensions
            # alone cropped the right/bottom of otherwise correctly laid-out pages.
            size = metrics['contentSize']
            options.update(captureBeyondViewport=True,
                           clip={"x": 0, "y": 0, "width": size['width'], "height": size['height'], "scale": 1})
        data = browser.command("Page.captureScreenshot", options)["data"]
        png = base64.b64decode(data)
        (artifacts / (name + ".png")).write_bytes(png)
        if full_page and name.startswith('ui07a-') and 'zoom200' in name:
            capture = {'layout': metrics, 'png_width': int.from_bytes(png[16:20], 'big'),
                       'png_height': int.from_bytes(png[20:24], 'big')}
            (artifacts / (name + '-capture.json')).write_text(json.dumps(capture, indent=2))
            check(name + ' full-page capture covers the measured zoomed page',
                  json.dumps(capture['png_width'] >= round(size['width']) and
                             capture['png_height'] >= round(size['height'])), browser)

    account_open = """(()=>{
        const panel=document.querySelector('#account-panel'), rect=panel.getBoundingClientRect();
        return document.querySelector('.account-disclosure').open && !panel.hidden &&
            document.querySelector('#account-trigger').getAttribute('aria-expanded')==='true' &&
            getComputedStyle(panel).visibility==='visible' && rect.width>0 && rect.height>0 &&
            rect.top>=0 && rect.bottom<=innerHeight && rect.left>=0 && rect.right<=innerWidth &&
            panel.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2));
    })()"""

    def kanban_contrast(browser, theme):
        # Read rendered foreground and nearest opaque surface, including nested
        # count/card/select text. Stage borders are decorative, not text colors.
        samples = browser.evaluate(r"""(()=>{
            const rgb=value=>value.match(/[\d.]+/g).map(Number);
            const luminance=color=>rgb(color).slice(0,3).map(v=>{
                v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;
            }).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
            return [...document.querySelectorAll('.ch,.ch b,.drop,.kc a b,.kc small,.kc select')].map(el=>{
                let surface=el;
                while(surface && (rgb(getComputedStyle(surface).backgroundColor)[3]??1)===0)
                    surface=surface.parentElement;
                const color=getComputedStyle(el).color, background=getComputedStyle(surface).backgroundColor;
                const a=luminance(color),b=luminance(background);
                return {selector:el.className||el.tagName,text:el.innerText||el.value,color,background,
                    ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
            });
        })()""")
        (artifacts / ("kanban-contrast-" + theme + ".json")).write_text(json.dumps(samples, indent=2))
        check(theme + " Kanban ordinary text contrast is at least 4.5:1",
              json.dumps(bool(samples) and all(sample["ratio"] >= 4.5 for sample in samples)), browser)
        check(theme + " contrast coverage includes empty columns and all stage labels/counts",
              "document.querySelectorAll('.ch').length===6 && document.querySelectorAll('.ch b').length===6 && !!document.querySelector('.drop')",
              browser)
        print(f"CONTRAST {theme} minimum {min(sample['ratio'] for sample in samples):.4f}:1", flush=True)

    def start_fixture(label="fixture", extra_args=()):
        log_path = artifacts / (label + ".log")
        server_log = open(log_path, "wb")
        handles.append(server_log)
        server = subprocess.Popen([sys.executable, "-B", str(ROOT / "tests/frontend/serve_template_uiux.py"), *extra_args],
                                  cwd=ROOT, stdout=server_log, stderr=server_log,
                                  env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"})
        processes.append(server)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            lines = log_path.read_text().splitlines()
            ready = next((line for line in lines if line.startswith("READY ")), None)
            if ready:
                base = json.loads(ready[6:])["origin"]
                return base, json.load(urllib.request.urlopen(base + "/__fixture/info/"))
            if server.poll() is not None:
                raise RuntimeError("Fixture failed: " + "\n".join(lines))
            time.sleep(.1)
        raise RuntimeError("Disposable fixture startup deadline")

    try:
        with tempfile.TemporaryDirectory(prefix="jth-ui01-profile-") as temporary, ExitStack() as cleanup:
            origin, info = start_fixture()
            profile = Path(temporary)
            chrome_log = open(artifacts / "chrome.log", "wb")
            handles.append(chrome_log)
            chrome = subprocess.Popen([args.chrome, "--headless=new", "--disable-gpu", "--no-first-run",
                                       "--no-default-browser-check", "--disable-background-networking", "--disable-sync",
                                       "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                                       "--remote-debugging-port=0", "--user-data-dir=" + str(profile), "about:blank"],
                                      stdout=chrome_log, stderr=chrome_log)
            processes.append(chrome)
            # Stop Chrome before TemporaryDirectory removes a profile it still writes.
            def stop_chrome():
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait()
            cleanup.callback(stop_chrome)
            deadline = time.monotonic() + 15
            while not (profile / "DevToolsActivePort").exists():
                if chrome.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Isolated Chrome startup failed")
                time.sleep(.1)
            port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])

            def tab(debug_port=None):
                target = json.load(urllib.request.urlopen(urllib.request.Request(
                    f"http://127.0.0.1:{debug_port or port}/json/new?about:blank", method="PUT")))
                browser = CDP(target["webSocketDebuggerUrl"])
                browsers.append(browser)
                browser.command("Page.enable")
                browser.command("Runtime.enable")
                browser.command("Network.enable")
                browser.command("Network.setBlockedURLs", {"urls": ["https://*"]})
                browser.command("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "light"}]})
                return browser

            def viewport(browser, width, height=1000):
                browser.command("Emulation.setDeviceMetricsOverride", {"width": width, "height": height,
                                                                       "deviceScaleFactor": 1, "mobile": False})
                # Let matchMedia breakpoint handlers settle before interacting.
                browser.evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")

            def login(browser, username="ui01-demo"):
                browser.navigate(origin + "/")
                status = browser.evaluate("(async()=>{let c=await(await fetch('/api/auth/csrf')).json();"
                                          "return(await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json',"
                                          "'X-CSRFToken':c.csrfToken},body:JSON.stringify({username:" + json.dumps(username) +
                                          ",password:'disposable-ui01-password'})})).status})()")
                if status != 200:
                    raise AssertionError("Fixture login " + str(status))

            first = tab()
            viewport(first, 1440)
            login(first)
            url = origin + f"/app/w/{info['workspace']}/pipeline/"
            second_url = origin + f"/app/w/{info['second']}/pipeline/"
            first.navigate(url)
            check("Pipeline and shared landmarks render", "!!document.querySelector('#main-content .split') && !!document.querySelector('[aria-label=Breadcrumb]')", first)
            check("Only owned workspace links are present", "!document.body.innerText.includes('PRIVATE EXCLUDED') && document.querySelectorAll('#workspace-panel nav a').length===" + str(info['owned_workspace_count'])+" && document.querySelectorAll('#workspace-panel a').length==="+str(info['owned_workspace_count']+1)+" && document.querySelector('.workspace-manage-link').getAttribute('href')==='/app/workspaces/?workspace="+str(info['workspace'])+"'", first)
            check("Account has supported profile/preferences links and one existing sign-out action", "document.querySelectorAll('#account-panel a[href^=\"/app/account/\"]').length===2 && !!document.querySelector('#account-panel a[href^=\"/app/account/profile/\"]') && !!document.querySelector('#account-panel a[href^=\"/app/account/preferences/\"]') && document.querySelectorAll('form[action=\"/app/sign-out/\"]').length===1 && !document.querySelector('a[href*=\"/account/security/\"]')", first)
            shot(first, "desktop-light")
            first.evaluate("document.querySelector('#account-trigger').focus()")
            first.key("Enter")
            first.wait("document.querySelector('#account-trigger').getAttribute('aria-expanded')==='true'")
            check("Keyboard opening moves focus into account disclosure", "document.querySelector('#account-panel').contains(document.activeElement)", first)
            first.key("Escape")
            check("Escape dismisses and restores trigger focus", "document.activeElement.id==='account-trigger' && !document.querySelector('.account-disclosure').open", first)
            first.click("#account-trigger")
            first.key("Tab", shift=True)
            check("Shift-Tab leaves disclosure through its trigger", "document.activeElement.id==='account-trigger' && !document.querySelector('.account-disclosure').open", first)
            first.click("#account-trigger")
            first.evaluate("document.querySelector('.sign-out').focus()")
            first.key("Tab")
            check("Tab leaves disclosure without trapping page focus", "!document.querySelector('.account-disclosure').open && !document.querySelector('#account-panel').contains(document.activeElement)", first)
            first.click("#workspace-trigger")
            check("Workspace disclosure has visible current-workspace indication", "!!document.querySelector('#workspace-panel [aria-current=page]')", first)
            first.click("#account-trigger")
            check("Opening account dismisses workspace disclosure", "!document.querySelector('.workspace-disclosure').open && document.querySelector('.account-disclosure').open", first)
            first.click("h1")
            check("Outside pointer dismisses disclosure", "!document.querySelector('.account-disclosure').open", first)
            first.click("#nav-collapse")
            first.click("#workspace-trigger")
            check("Collapsed rail retains accessible names", "document.querySelector('#nav-collapse').getAttribute('aria-label')==='Expand sidebar' && !!document.querySelector('.ni[aria-label=Applications]')", first)
            ax = first.command("Accessibility.getFullAXTree")["nodes"]
            names = [node.get("name", {}).get("value") for node in ax if not node.get("ignored")]
            check("Chromium accessibility tree names collapsed controls", json.dumps(
                "Applications" in names and "Expand sidebar" in names and "Choose workspace. Current workspace: 2026 Job Search" in names), first)
            check("Workspace panel escapes collapsed sidebar clipping", "(()=>{let p=document.querySelector('#workspace-panel'),r=p.getBoundingClientRect();return r.width>250&&r.left>=0&&r.right<=innerWidth&&p.contains(document.elementFromPoint(r.right-20,r.y+30))})()", first)
            shot(first, "desktop-collapsed-workspaces")
            first.key("Escape")
            first.navigate(url)
            check("Collapse preference survives reload", "document.body.classList.contains('collapsed')", first)
            first.click("#nav-collapse")

            second = tab()
            viewport(second, 1440)
            second.navigate(second_url)
            check("Second tab uses second workspace", "document.body.innerText.includes('SECOND WORKSPACE ONLY') && !document.body.innerText.includes('Northstar Analytics')", second)
            check("Original tab remains bound to first workspace", "document.body.innerText.includes('Northstar Analytics') && !document.body.innerText.includes('SECOND WORKSPACE ONLY')", first)
            first.command("Page.bringToFront")
            first.click("#workspace-trigger")
            first.click(f'#workspace-panel a[href="/app/w/{info["second"]}/pipeline/"]')
            first.wait("location.href===" + json.dumps(second_url))
            check("Existing workspace links navigate correctly", "document.querySelector('#workspace-trigger').getAttribute('aria-label').includes('Research & product')", first)
            first.navigate(url)

            first.click("#account-trigger")
            first.click('[data-theme-set="dark"]')
            check("Explicit Dark theme applies", "document.documentElement.dataset.theme==='dark' && document.querySelector('[data-theme-set=dark]').checked", first)
            second.wait("document.documentElement.dataset.theme==='dark'")
            check("Appearance preference updates other tabs without changing workspace", "document.body.innerText.includes('SECOND WORKSPACE ONLY')", second)
            first.key("Escape")
            shot(first, "desktop-dark")
            first.navigate(url)
            check("Dark preference survives reload", "document.documentElement.dataset.theme==='dark'", first)
            first.command("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "light"}]})
            check("Explicit theme overrides system", "document.documentElement.dataset.theme==='dark'", first)
            first.click("#account-trigger")
            first.click('[data-theme-set="system"]')
            check("System theme follows current light OS", "document.documentElement.dataset.theme==='light' && document.documentElement.dataset.themePreference==='system'", first)
            first.command("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark"}]})
            first.wait("document.documentElement.dataset.theme==='dark'")
            check("System theme responds to OS change without reload", "document.querySelector('[data-theme-set=system]').checked", first)
            first.click('[data-theme-set="light"]')
            first.key("Escape")

            viewport(first, 390, 844)
            first.wait("document.querySelector('#app-sidebar').inert")
            check("Mobile navigation is hidden and removed from keyboard traversal", "document.querySelector('#app-sidebar').inert && document.querySelector('#app-main').getBoundingClientRect().top===0", first)
            check("Mobile Pipeline has no page-wide horizontal overflow", "document.documentElement.scrollWidth<=innerWidth", first)
            shot(first, "mobile-light")
            first.evaluate("document.querySelector('.title').textContent='LongRoleWithoutSpaces'.repeat(12)")
            check("Long unbroken role text cannot widen mobile page", "document.documentElement.scrollWidth<=innerWidth", first)
            first.click("#mobile-nav-toggle")
            check("Drawer focuses navigation and makes main content inert", "document.querySelector('#app-main').inert && document.activeElement.hasAttribute('data-nav-close') && document.querySelector('#app-sidebar').getAttribute('aria-modal')==='true'", first)
            first.evaluate("document.querySelector('.side .ni[aria-label=\"Browse by Section\"]').focus()")
            first.key("Tab")
            check("Drawer wraps Tab at last control", "document.activeElement.classList.contains('brand')", first)
            first.key("Tab", shift=True)
            check("Drawer wraps Shift-Tab at first control", "document.activeElement.getAttribute('aria-label')==='Browse by Section'", first)
            shot(first, "mobile-navigation")
            first.click("#workspace-trigger")
            check("Mobile workspace panel stays within viewport", "(()=>{let r=document.querySelector('#workspace-panel').getBoundingClientRect();return r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight})()", first)
            drawer_names = [node.get("name", {}).get("value") for node in first.command("Accessibility.getFullAXTree")["nodes"] if not node.get("ignored")]
            check("Modal drawer owns accessible workspace links", json.dumps(
                any(name and "Research & product" in name for name in drawer_names)), first)
            first.key("Escape")
            check("Disclosure Escape returns to drawer trigger", "document.activeElement.id==='workspace-trigger' && document.body.classList.contains('nav-open')", first)
            first.key("Escape")
            check("Drawer Escape restores header focus and page interaction", "document.activeElement.id==='mobile-nav-toggle' && !document.querySelector('#app-main').inert", first)
            first.click("#mobile-nav-toggle")
            first.command("Input.dispatchMouseEvent", {"type": "mousePressed", "button": "left", "clickCount": 1, "x": 375, "y": 400})
            first.command("Input.dispatchMouseEvent", {"type": "mouseReleased", "button": "left", "clickCount": 1, "x": 375, "y": 400})
            check("Scrim dismisses drawer", "!document.body.classList.contains('nav-open')", first)
            first.click("#account-trigger")
            viewport(first, 1024)
            first.wait("!document.querySelector('.account-disclosure').open")
            check("Breakpoint change restores account disclosure focus", "document.activeElement.id==='account-trigger'", first)
            viewport(first, 390, 844)
            first.click("#mobile-nav-toggle")
            viewport(first, 1024)
            first.wait("!document.querySelector('#app-main').inert")
            check("Drawer-to-desktop transition restores navigation focus", "document.activeElement.id==='nav-collapse' && !document.querySelector('#app-sidebar').inert", first)
            viewport(first, 390, 844)
            first.wait("document.querySelector('#app-sidebar').inert && !document.querySelector('.account-disclosure').open")
            first.click("#account-trigger")
            first.wait(account_open)
            first.click('[data-theme-set="dark"]')
            check("Mobile account panel has keyboard focus", "document.querySelector('#account-panel').contains(document.activeElement)", first)
            shot(first, "mobile-dark-account", required=account_open)
            first.key("Escape")
            check("Mobile account Escape dismisses and restores trigger focus", "!document.querySelector('.account-disclosure').open && document.querySelector('#account-panel').hidden && document.activeElement.id==='account-trigger'", first)
            first.key("Enter")
            first.wait(account_open)
            check("Mobile account reopens by keyboard with focus inside", "document.querySelector('#account-panel').contains(document.activeElement)", first)
            first.key("Escape")
            for width in (320, 768, 1024):
                viewport(first, width, 900)
                first.wait("document.documentElement.clientWidth===" + str(width))
                check(f"Responsive layout contains content at {width}px", "document.documentElement.scrollWidth<=innerWidth", first)
            viewport(first, 1440)

            query_url = origin + f"/app/w/{info['query_workspace']}/pipeline/"
            query_ids = info['query_apps']

            def query_check(name, *, q, statuses, view="list", sort="company", archived="1", selected=None):
                expected = {"q": q, "status": statuses, "view": view, "sort": sort,
                            "archived": archived, "selected": str(selected) if selected is not None else None}
                actual = first.evaluate("(()=>{let p=new URLSearchParams(location.search);return {q:p.get('q')||'',"
                                        "status:p.getAll('status'),view:p.get('view'),sort:p.get('sort'),"
                                        "archived:p.get('archived'),selected:p.get('selected')}})()")
                check(name, json.dumps(actual == expected), first)

            for term in ("&", "+", "#", "%", "München", "東京", info['query_term']):
                params = {"q": term, "status": ["applied", "interviewing"], "sort": "company",
                          "archived": "1", "view": "list", "selected": query_ids[1]}
                first.navigate(query_url + "?" + urlencode(params, doseq=True))
                check("Literal search renders matching List rows: " + term,
                      "document.querySelectorAll('.row').length===2 && document.querySelector('#search-input').value===" + json.dumps(term), first)
                first.click('.tog a:not(.on)')
                first.wait("document.readyState==='complete' && !!document.querySelector('.kb')")
                query_check("Special query and repeated filters survive List to Kanban: " + term,
                            q=term, statuses=params['status'], view="kanban", selected=query_ids[1])
                ids = first.evaluate("[...document.querySelectorAll('.kc')].map(e=>Number(e.dataset.id)).sort((a,b)=>a-b)")
                check("List and Kanban contain identical filtered IDs: " + term, json.dumps(ids == sorted(query_ids[:2])), first)
                first.click('.tog a:not(.on)')
                first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
                query_check("Special query and selection survive Kanban to List: " + term,
                            q=term, statuses=params['status'], selected=query_ids[1])

            # Submit the existing header form, then use real sort/archive controls.
            first.evaluate("(()=>{let input=document.querySelector('#search-input');input.value='R&D';input.focus()})()")
            first.key("Enter")
            first.wait("document.readyState==='complete' && new URLSearchParams(location.search).get('q')==='R&D'")
            query_check("Header search submission preserves repeated filters and selection",
                        q="R&D", statuses=["applied", "interviewing"], selected=query_ids[1])
            first.evaluate("(()=>{let input=document.querySelector('#search-input');input.value=" + json.dumps(info['query_term']) + ";input.focus()})()")
            first.key("Enter")
            first.wait("document.readyState==='complete' && new URLSearchParams(location.search).get('q')===" + json.dumps(info['query_term']))
            query_check("Header search safely submits combined reserved characters and Unicode",
                        q=info['query_term'], statuses=["applied", "interviewing"], selected=query_ids[1])
            first.evaluate("(()=>{let s=document.querySelector('#sort-select');s.value='quiet';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
            first.wait("document.readyState==='complete' && new URLSearchParams(location.search).get('sort')==='quiet'")
            query_check("Sorting preserves special query, repeated filters, archive and selection",
                        q=info['query_term'], statuses=["applied", "interviewing"], sort="quiet", selected=query_ids[1])
            first.click('input[type=checkbox][name=archived]')
            first.wait("document.readyState==='complete' && !new URLSearchParams(location.search).has('archived')")
            query_check("Archive checkbox preserves other query state",
                        q=info['query_term'], statuses=["applied", "interviewing"], sort="quiet", archived=None, selected=query_ids[1])
            first.click('.chip[aria-label="Add rejected filter"]')
            first.wait("document.readyState==='complete' && new URLSearchParams(location.search).getAll('status').length===3")
            check("Archived card remains excluded despite matching status", "document.querySelectorAll('.row').length===2", first)
            first.click('input[type=checkbox][name=archived]')
            first.wait("document.readyState==='complete' && document.querySelectorAll('.row').length===3")
            query_check("Archived inclusion restores matching card and retains repeated filters",
                        q=info['query_term'], statuses=["applied", "interviewing", "rejected"], sort="quiet", selected=query_ids[1])

            first.click('#account-trigger')
            first.click('[data-theme-set="light"]')
            first.key("Escape")
            shot(first, "ui02-desktop-list")
            first.click('.tog a:not(.on)')
            first.wait("document.readyState==='complete' && !!document.querySelector('.kb')")
            shot(first, "ui02-desktop-kanban")
            viewport(first, 390, 844)
            check("Filtered Kanban keeps mobile overflow inside board", "document.documentElement.scrollWidth<=innerWidth", first)
            shot(first, "ui02-mobile-kanban")
            first.click(f'.kc[data-id="{query_ids[0]}"] a')
            first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
            query_check("Opening a Kanban card preserves filters and selects that application",
                        q=info['query_term'], statuses=["applied", "interviewing", "rejected"], sort="quiet", selected=query_ids[0])
            check("Activity label reflects reset reference rather than application date",
                  "document.querySelector('.row[aria-current]').textContent.includes('0d since activity reset') && document.querySelector('.dg').textContent.includes('Days since activity reset')", first)
            shot(first, "ui02-mobile-list")
            viewport(first, 1440)

            for invalid in ("bogus", "-1", "0", "999999999999999999999999", str(info['applications'][0])):
                first.navigate(query_url + "?" + urlencode({"view": "kanban", "selected": invalid}))
                check("Invalid or other-workspace selection is removed from generated state: " + invalid,
                      "!document.querySelector('.search input[name=selected]') && [...document.querySelectorAll('.kc a:not(.application-detail-link)')].every(a=>new URL(a.href).pathname===location.pathname) && [...document.querySelectorAll('.kc .application-detail-link')].every(a=>{const card=a.closest('.kc'),u=new URL(a.href);return u.pathname==='/app/w/" + str(info['query_workspace']) + "/applications/'+card.dataset.id+'/' && u.searchParams.get('selected')===card.dataset.id}) && !document.querySelector('.stack')", first)
                first.click('.tog a:not(.on)')
                first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
                check("Invalid selection safely falls back to an available List row: " + invalid,
                      "!document.body.innerText.includes('Northstar Analytics') && !!document.querySelector('.row[aria-current]')", first)
            first.navigate(query_url + "?" + urlencode({"q": "No matching query & + # % 東京", "selected": query_ids[0]}))
            check("Filtered-empty differs from empty workspace and removes unavailable selection",
                  "!!document.querySelector('[data-empty-state=filtered]') && !document.querySelector('.search input[name=selected]') && !document.body.innerText.includes('No applications yet.')", first)
            shot(first, "ui02-filtered-empty")
            first.click('.empty a[href]:last-child')
            first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
            check("Clear filters restores available rows without changing workspace",
                  "document.querySelectorAll('.row').length===3 && !new URLSearchParams(location.search).has('q') && location.pathname===" + json.dumps(urlsplit(query_url).path), first)
            first.navigate(origin + f"/app/w/{info['empty_workspace']}/pipeline/")
            check("Empty workspace is honestly distinguished", "!!document.querySelector('[data-empty-state=workspace]') && document.body.innerText.includes('No applications yet.')", first)
            first.navigate(origin + f"/app/w/{info['archived_workspace']}/pipeline/")
            check("Archive-only empty state offers existing inclusion filter", "!!document.querySelector('[data-empty-state=archived]') && document.body.innerText.includes('All applications are archived.')", first)
            first.click('.empty a')
            first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
            check("Show archived link reveals existing archived application", "document.body.innerText.includes('Archived fixture company') && new URLSearchParams(location.search).get('archived')==='1'", first)
            first.navigate(query_url)
            check("Query navigation leaves original tab/workspace data isolated",
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.filter(a=>a.workspace===" + str(info['query_workspace']) + ").every(a=>!a.next_action&&!a.manual_status))", first)
            first.click('#account-trigger')
            first.click('[data-theme-set="dark"]')
            first.key("Escape")

            outside_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.filter(a=>a.workspace!==" + str(info['workspace']) + "))")
            first.navigate(url + "?q=Northstar&sort=company")
            check("Existing search and sort still select expected application", "document.querySelectorAll('.row').length===1 && document.querySelector('#search-input').value==='Northstar' && document.querySelector('#sort-select').value==='company'", first)
            first.evaluate("(()=>{let s=document.querySelector('.actions select[name=status]');s.value='interviewing';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
            first.wait("document.readyState==='complete' && document.querySelector('.actions select[name=status]')?.value==='interviewing'")
            check("Existing manual-status form still submits", "document.querySelector('.pill').innerText==='Interviewing'", first)
            first.click('form[action$="/follow-up/"] button')
            first.wait("document.body.innerText.includes('Follow up')")
            first.click('form[action$="/reset-clock/"] button')
            first.wait("document.body.innerText.includes('Activity reset')")
            check("Existing follow-up/reset forms still work", "document.body.innerText.includes('Follow up') && document.body.innerText.includes('Activity reset')", first)
            first.navigate(url + "?view=kanban")
            moved_id = first.evaluate("document.querySelector('.kc').getAttribute('data-id')")
            first.evaluate("(()=>{let s=document.querySelector('.kc select');s.value='rejected';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
            first.wait("document.readyState==='complete' && !!document.querySelector('.col[data-status=rejected] .kc[data-id=\"" + moved_id + "\"]')")
            check("Existing Kanban movement retains board view", "location.search.includes('view=kanban') && !!document.querySelector('.kb')", first)
            for theme in ("light", "dark"):
                first.click("#account-trigger")
                first.click(f'[data-theme-set="{theme}"]')
                first.key("Escape")
                first.wait("document.documentElement.dataset.theme===" + json.dumps(theme))
                kanban_contrast(first, theme)
                shot(first, "desktop-" + theme + "-kanban")
            check("Pipeline actions do not affect another workspace", "fetch('/__fixture/state/').then(r=>r.json()).then(x=>JSON.stringify(x.applications.filter(a=>a.workspace!==" + str(info["workspace"]) + "))===" + json.dumps(json.dumps(outside_before, separators=(',', ':'))) + ")", first)
            viewport(first, 390, 844)
            check("Kanban overflow stays inside board on mobile", "document.documentElement.scrollWidth<=innerWidth && document.querySelector('.kb').scrollWidth>document.querySelector('.kb').clientWidth", first)
            shot(first, "mobile-kanban")
            first.command("Page.navigate", {"url": origin + "/__fixture/feedback/"})
            first.wait("document.readyState==='complete' && !!document.querySelector('[role=alert]')")
            check("Feedback is announced and escaped", "document.querySelector('[role=alert]').textContent.includes('<script>') && !document.querySelector('.shell-messages script') && !!document.querySelector('.shell-message[role=status]')", first)

            # UI-04A: existing production reads against disposable detail fixtures.
            detail_root = origin + f"/app/w/{info['detail_workspace']}/applications/"
            detail_params = {"view": 'kanban', "sort": 'quiet', "q": info['query_term'],
                             "status": ['ghosted', 'applied'], "archived": '1',
                             "selected": info['detail_app']}
            detail_query = urlencode(detail_params, doseq=True)
            detail_url = detail_root + f"{info['detail_app']}/?" + detail_query
            detail_results = origin + f"/app/w/{info['detail_workspace']}/pipeline/?" + detail_query
            domain_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            viewport(first, 1440)
            first.navigate(detail_results)
            first.evaluate("document.querySelector('.application-detail-link').focus()")
            first.key('Enter')
            first.wait("location.href===" + json.dumps(detail_url))
            check('UI04A keyboard opens full detail from Kanban',
                  "!!document.querySelector('.application-detail') && !document.querySelector('.kb') && document.querySelector('h1').textContent.includes('Senior Research Analyst')", first)
            check('UI04A notes/history are complete, escaped and use the existing status projection',
                  "document.querySelectorAll('.application-summary .tl li').length===10 && document.querySelector('.application-notes').textContent.includes('<script>') && !document.querySelector('.application-notes script') && document.querySelector('.status-origin').textContent==='Manual override' && document.querySelector('.application-summary .pill').textContent==='Ghosted' && !!document.querySelector('.application-archive-note')", first)
            check('UI04A back and breadcrumb retain the original encoded query state',
                  "document.querySelector('.detail-back').href===" + json.dumps(detail_results) + " && [...document.querySelectorAll('.breadcrumbs a')].some(a=>a.textContent==='Applications'&&a.href===" + json.dumps(detail_results) + ")", first)
            check('UI04A only the existing account sign-out form is present',
                  "document.querySelectorAll('form').length===1 && document.querySelector('form').action.endsWith('/app/sign-out/') && !document.querySelector('select[name=status],input[name=notes],button[data-action=edit]')", first)
            for theme in ['light', 'dark']:
                first.click('#account-trigger')
                first.click(f'[data-theme-set="{theme}"]')
                first.key('Escape')
                check('UI04A detail theme and account Escape/focus: ' + theme,
                      "document.documentElement.dataset.theme===" + json.dumps(theme) + " && document.activeElement.id==='account-trigger'", first)
                shot(first, 'ui04a-desktop-' + theme, full_page=True)
            first.evaluate("document.querySelector('.detail-back').focus()")
            first.key('Tab')
            check('UI04A keyboard reaches List results with a visible focus outline',
                  "document.activeElement.textContent==='List results' && getComputedStyle(document.activeElement).outlineStyle==='solid'", first)
            first.key('Enter')
            first.wait("document.readyState==='complete' && !!document.querySelector('.split')")
            query_check('UI04A detail-to-List retains search, repeated statuses, sort and archive',
                        q=info['query_term'], statuses=['ghosted', 'applied'], view='list',
                        sort='quiet', selected=info['detail_app'])
            first.click('.application-detail-link')
            first.wait("!!document.querySelector('.application-detail')")
            check('UI04A List entry retains List return context',
                  "new URL(document.querySelector('.detail-back').href).searchParams.get('view')==='list'", first)
            for width in [390, 320]:
                viewport(first, width, 844)
                check('UI04A narrow detail layout fits ' + str(width),
                      "document.documentElement.scrollWidth<=innerWidth && document.querySelector('.application-facts').getBoundingClientRect().right<=innerWidth", first)
                check('UI04A narrow breadcrumbs stay clear of the account control at ' + str(width),
                      "(()=>{const a=document.querySelector('#account-trigger').getBoundingClientRect(),b=document.querySelector('.breadcrumb-current').getBoundingClientRect();return b.right<a.left&&b.left>=0})()", first)
                first.click('#mobile-nav-toggle')
                first.key('Escape')
                check('UI04A mobile drawer restores header focus at ' + str(width),
                      "document.activeElement.id==='mobile-nav-toggle' && !document.querySelector('#app-main').inert", first)
                shot(first, 'ui04a-mobile-dark-' + str(width), full_page=True)
            first.click('#account-trigger')
            first.click('[data-theme-set=light]')
            first.key('Escape')
            shot(first, 'ui04a-mobile-light', full_page=True)
            first.evaluate("document.querySelector('h1').textContent='LongRole'.repeat(80)")
            check('UI04A long unbroken role cannot widen the page',
                  "document.documentElement.scrollWidth<=innerWidth", first)
            first.navigate(detail_root + str(info['sparse_app']) + '/')
            check('UI04A absent notes, history and dates have honest empty states',
                  "document.body.innerText.includes('No notes have been added.') && document.body.innerText.includes('No status changes recorded yet.') && document.querySelector('.application-facts').textContent.includes('Unknown')", first)
            for record in [info['foreign_app'], info['trashed_detail_app'], 999999]:
                first.navigate(detail_root + str(record) + '/')
                check('UI04A missing/foreign/trashed records return a non-disclosing 404: ' + str(record),
                      "fetch(location.href).then(r=>r.status===404 && document.querySelector('h1').textContent==='Application unavailable' && !document.body.innerText.includes('PRIVATE EXCLUDED COMPANY') && !document.body.innerText.includes('TRASHED DETAIL EXCLUDED'))", first)
            shot(first, 'ui04a-unavailable')
            first.navigate(detail_url + '&selected=' + str(info['foreign_app']))
            check('UI04A foreign selected parameter cannot replace the owned route',
                  "new URL(document.querySelector('.detail-back').href).searchParams.get('selected')===" + json.dumps(str(info['detail_app'])) + " && !document.body.innerText.includes('PRIVATE EXCLUDED COMPANY')", first)
            check('UI04A detail and missing-record reads preserve all domain state',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint===" + json.dumps(domain_before) + ")", first)
            viewport(first, 1440)
            first.navigate(url)

            # UI-04B uses native HTML submissions and the real creation authority.
            create_url = origin + f"/app/w/{info['creation_workspace']}/applications/new/"
            create_query = '?' + urlencode({'view': 'kanban', 'sort': 'quiet', 'q': info['query_term'],
                                             'status': ['applied', 'ghosted'], 'archived': '1'}, doseq=True)
            create_results = origin + f"/app/w/{info['creation_workspace']}/pipeline/" + create_query
            first.navigate(create_results)
            first.evaluate("document.querySelector('.new-application-link').focus()")
            first.key('Enter')
            first.wait("!!document.querySelector('.creation-form')")
            check('UI04B Pipeline keyboard entry retains encoded return context',
                  "document.querySelector('.detail-back').href===" + json.dumps(create_results), first)
            creation_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.length)")
            check('UI04B accessible form offers backend-supported fields and owned categories',
                  "['company','role_label','status','category_id'].every(n=>{const x=document.querySelector('[name='+n+']');return x&&document.querySelector('label[for='+x.id+']')&&x.getAttribute('aria-describedby')}) && !document.body.innerText.includes('PRIVATE EXCLUDED CATEGORY') && !document.querySelector('[name=notes],[name=date_applied],[name=section]')", first)
            first.click('.creation-form button[type=submit]')
            first.wait("!!document.querySelector('.creation-errors')")
            check('UI04B required-field error is linked, announced and correctly marked',
                  "document.querySelector('.creation-errors').getAttribute('role')==='alert' && document.querySelector('#id_company').getAttribute('aria-invalid')==='true' && !!document.querySelector('#id_company_errors').textContent.trim() && document.activeElement.id==='creation-errors'", first)
            check('UI04B invalid form creates no application',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.length===" + str(creation_before) + ")", first)
            first.evaluate("document.querySelector('a[href=\"#id_company\"]').focus()")
            first.key('Enter')
            check('UI04B error link gives keyboard focus to the company field',
                  "document.activeElement.id==='id_company'", first)
            for theme in ['light', 'dark']:
                first.click('#account-trigger')
                first.click(f'[data-theme-set="{theme}"]')
                first.key('Escape')
                check('UI04B creation form follows ' + theme + ' theme',
                      "document.documentElement.dataset.theme===" + json.dumps(theme), first)
                shot(first, 'ui04b-desktop-' + theme, full_page=True)
            for width in [390, 320]:
                viewport(first, width, 844)
                check('UI04B narrow validation layout and controls fit ' + str(width),
                      "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.creation-field input,.creation-field select')].every(x=>x.getBoundingClientRect().width>100&&x.getBoundingClientRect().height>=44&&x.getBoundingClientRect().right<=innerWidth)", first)
                first.click('#mobile-nav-toggle')
                first.key('Escape')
                check('UI04B mobile drawer restores keyboard focus ' + str(width),
                      "document.activeElement.id==='mobile-nav-toggle'", first)
                shot(first, 'ui04b-mobile-dark-' + str(width), full_page=True)
            first.click('#account-trigger')
            first.click('[data-theme-set=light]')
            first.key('Escape')
            shot(first, 'ui04b-mobile-light', full_page=True)
            viewport(first, 1440)
            create_company = 'Native R&D + C# 50% München 東京'
            first.evaluate("document.querySelector('#id_company').value=" + json.dumps(create_company) + ";document.querySelector('#id_role_label').value='Research Engineer';document.querySelector('#id_status').value='applied';document.querySelector('#id_category_id').value=" + json.dumps(str(info['creation_category'])) + ";window.nativeSubmission=new URLSearchParams(new FormData(document.querySelector('.creation-form'))).toString();true")
            native_submission = first.evaluate('window.nativeSubmission')
            # This fixture body contains only fictional application data, CSRF and an opaque request reference.
            first.click('.creation-form button[type=submit]')
            first.wait("!!document.querySelector('.application-detail')")
            created_path = first.evaluate('location.pathname')
            check('UI04B successful native creation reaches UI04A detail with correct fields',
                  "document.querySelector('h1').textContent==='Research Engineer' && document.querySelector('.application-facts').textContent.includes(" + json.dumps(create_company) + ") && document.querySelector('.status-origin').textContent==='Manual override'", first)
            check('UI04B creation-to-detail preserves repeated filters and encoded navigation',
                  "(()=>{const u=new URL(document.querySelector('.detail-back').href);return u.pathname===" + json.dumps(urlsplit(create_results).path) + "&&u.searchParams.get('q')===" + json.dumps(info['query_term']) + "&&u.searchParams.getAll('status').join(',')==='applied,ghosted'&&u.searchParams.get('view')==='kanban'&&u.searchParams.get('archived')==='1'&&u.searchParams.get('selected')===location.pathname.split('/').filter(Boolean).at(-1)})()", first)
            check('UI04B deliberate identical submission replay returns the same application',
                  "fetch(" + json.dumps(create_url + create_query) + ",{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:" + json.dumps(native_submission) + "}).then(r=>r.status===200&&new URL(r.url).pathname===" + json.dumps(created_path) + ")", first)
            check('UI04B repeated submission allocates exactly one application',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.length===" + str(creation_before + 1) + ")", first)
            first.navigate(create_url + create_query)
            first.evaluate("document.querySelector('#id_company').value=" + json.dumps(create_company) + ";document.querySelector('#id_role_label').value='Research Engineer';true")
            first.click('.creation-form button[type=submit]')
            first.wait("!!document.querySelector('.creation-duplicates')")
            check('UI04B duplicate warning requires explicit separate-application confirmation',
                  "document.querySelector('.creation-duplicates').textContent.includes('Nothing has been merged or created') && !!document.querySelector('button[value=confirm]') && !document.querySelector('.creation-field') && document.querySelector('.creation-duplicates a').pathname===" + json.dumps(created_path), first)
            check('UI04B duplicate warning has not created a second application',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.length===" + str(creation_before + 1) + ")", first)
            check('UI04B duplicate candidate detail link retains the original result filters',
                  "(()=>{const u=new URL(document.querySelector('.creation-duplicates a').href);return u.searchParams.get('q')===" + json.dumps(info['query_term']) + "&&u.searchParams.getAll('status').join(',')==='applied,ghosted'&&u.searchParams.get('view')==='kanban'})()", first)
            shot(first, 'ui04b-duplicate-warning', full_page=True)
            first.evaluate("document.querySelector('button[value=confirm]').focus()")
            first.key('Enter')
            first.wait("!!document.querySelector('.application-detail')")
            check('UI04B deliberate duplicate continuation creates a distinct application',
                  "location.pathname!==" + json.dumps(created_path) + " && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.applications.length===" + str(creation_before + 2) + ")", first)
            first.navigate(create_url)
            first.evaluate("document.querySelector('#id_company').value='<img src=x onerror=window.creationInjected=true>';document.querySelector('#id_status').appendChild(new Option('Invalid','invalid'));document.querySelector('#id_status').value='invalid';true")
            first.click('.creation-form button[type=submit]')
            first.wait("!!document.querySelector('.creation-errors')")
            check('UI04B backend validation keeps unsafe input escaped and marks status errors',
                  "!window.creationInjected && !document.querySelector('.creation-form img') && document.querySelector('#id_company').value.startsWith('<img') && document.querySelector('#id_status').getAttribute('aria-invalid')==='true' && document.querySelector('#id_status_errors').textContent.includes('Unknown status')", first)
            check('UI04B native creation without CSRF is rejected without an allocation',
                  "fetch(" + json.dumps(create_url) + ",{method:'POST',body:new URLSearchParams({company:'Must not allocate',request_key:'no_csrf_request_12345'})}).then(r=>r.status===403)", first)
            check('UI04B foreign workspace creation page is refused',
                  "fetch(" + json.dumps(origin + f"/app/w/{info['private']}/applications/new/") + ").then(r=>r.status===404)", first)
            first.navigate(url)

            # UI-04C.2 native editing; all writes target the dedicated fixture app.
            edit_path = f"/app/w/{info['edit_workspace']}/applications/{info['edit_app']}/edit/"
            edit_detail = origin + f"/app/w/{info['edit_workspace']}/applications/{info['edit_app']}/"
            edit_query = create_query + '&selected=' + str(info['edit_app'])
            edit_url = origin + edit_path + edit_query
            edit_api = f"/api/workspaces/{info['edit_workspace']}/applications/{info['edit_app']}/"
            first.navigate(edit_detail + create_query)
            first.evaluate("document.querySelector('.application-edit-link').focus()")
            first.key('Enter')
            first.wait("!!document.querySelector('.edit-form')")
            check('UI04C2 keyboard detail entry keeps the return query',
                  "location.href===" + json.dumps(edit_url) + " && document.querySelector('.edit-detail-back').href===" + json.dumps(edit_detail + edit_query), first)
            check('UI04C2 editable fields are associated and lifecycle controls excluded',
                  "['notes','next_action','next_action_date','status_action','manual_status','date_action','date_applied'].every(n=>{const e=document.querySelector('[name='+n+']');return e&&!!document.querySelector('label[for='+e.id+']')&&!!e.getAttribute('aria-describedby')}) && !document.querySelector('[name=company],[name=role_label],[name=archived],[name=snoozed_until],[name=activity_override],[name=category_id]')", first)
            check('UI04C2 form discloses the existing privacy reload draft limitation',
                  "document.querySelector('.edit-draft-notice').textContent.includes('Switching tabs') && document.querySelector('.edit-draft-notice').textContent.includes('discard your edits')", first)
            first.evaluate("document.querySelector('#id_next_action_date').type='text';document.querySelector('#id_next_action_date').value='invalid-date';document.querySelector('#id_notes').value='Retained validation draft';true")
            first.click('button[value=save]')
            first.wait("!!document.querySelector('#edit-feedback')")
            check('UI04C2 validation retains draft and focuses linked accessible errors',
                  "document.querySelector('#id_notes').value==='Retained validation draft' && document.querySelector('#id_next_action_date').value==='invalid-date' && document.querySelector('#id_next_action_date').getAttribute('aria-invalid')==='true' && !!document.querySelector('a[href=\"#id_next_action_date\"]') && document.activeElement.id==='edit-feedback'", first)
            first.evaluate("document.querySelector('a[href=\"#id_next_action_date\"]').focus()")
            first.key('Enter')
            check('UI04C2 error link focuses the date field', "document.activeElement.id==='id_next_action_date'", first)
            for theme in ['light', 'dark']:
                first.click('#account-trigger')
                first.click(f'[data-theme-set="{theme}"]')
                first.key('Escape')
                check('UI04C2 editing supports theme and disclosure focus ' + theme,
                      "document.documentElement.dataset.theme===" + json.dumps(theme) + " && document.activeElement.id==='account-trigger'", first)
                shot(first, 'ui04c2-desktop-' + theme, full_page=True)
            for width in [390,320]:
                viewport(first,width,844)
                check('UI04C2 narrow form controls fit ' + str(width),
                      "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.creation-field input,.creation-field textarea,.creation-field select')].every(e=>e.getBoundingClientRect().right<=innerWidth&&e.getBoundingClientRect().height>=44)", first)
                shot(first,'ui04c2-mobile-dark-'+str(width),full_page=True)
            first.click('#account-trigger');first.click('[data-theme-set=light]');first.key('Escape')
            shot(first,'ui04c2-mobile-light',full_page=True)
            viewport(first,1440)
            first.evaluate("document.querySelector('#id_next_action_date').value='';document.querySelector('#id_notes').value='Native edit saved notes';document.querySelector('#id_next_action').value='Call fictional recruiter';true")
            first.click('button[value=save]')
            first.wait("!!document.querySelector('.application-detail')")
            check('UI04C2 successful native edit returns to detail and preserves query state',
                  "document.querySelector('.application-notes').textContent==='Native edit saved notes' && location.search.includes('status=applied&status=ghosted') && new URL(location.href).searchParams.get('q')===" + json.dumps(info['query_term']),first)
            check('UI04C2 explicit next-action date clear preserves automatic application date mode',
                  "fetch("+json.dumps(edit_api)+").then(r=>r.json()).then(x=>x.override.next_action_date===null&&x.override.date_applied_mode==='automatic')",first)
            # Load B, then foreground A with a fresh document. The background writer
            # uses the existing API; no privacy guard or concealed DOM is bypassed.
            editor_b=tab();viewport(editor_b,1440);editor_b.navigate(edit_url)
            b_revision=editor_b.evaluate("document.querySelector('[name=expected_revision]').value")
            first.navigate(edit_url)
            a_revision=first.evaluate("document.querySelector('[name=expected_revision]').value")
            check('UI04C2 two editor documents loaded the same revision',json.dumps(a_revision==b_revision),first)
            first.evaluate("document.querySelector('#id_notes').value='My retained stale draft';true")
            changed=editor_b.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();const r=await fetch("+json.dumps(edit_api+'override/')+",{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify({expected_revision:"+b_revision+",notes:'Newer saved value from second editor'})});return r.status})()")
            if changed!=200:raise AssertionError('Second disposable editor did not save')
            first.click('button[value=save]')
            first.wait("!!document.querySelector('.edit-feedback[data-error-code=stale_revision]')")
            check('UI04C2 stale save preserves attempted values and original revision',
                  "document.querySelector('#id_notes').value==='My retained stale draft' && document.querySelector('[name=expected_revision]').value==="+json.dumps(a_revision)+" && !document.querySelector('button[value=save]') && document.querySelector('.edit-current').textContent.includes('Newer saved value from second editor')",first)
            check('UI04C2 stale save did not overwrite the newer value',
                  "fetch("+json.dumps(edit_api)+").then(r=>r.json()).then(x=>x.override.notes==='Newer saved value from second editor')",first)
            shot(first,'ui04c2-conflict',full_page=True)
            first.click('button[value=review]')
            first.wait("!!document.querySelector('.edit-current') && document.readyState==='complete'")
            check('UI04C2 inline review retains draft without adopting a fresh revision',
                  "document.querySelector('#id_notes').value==='My retained stale draft' && document.querySelector('[name=expected_revision]').value==="+json.dumps(a_revision),first)
            first.click('button[value=prepare]')
            first.wait("!!document.querySelector('#id_review_confirmed_errors').textContent.trim()")
            check('UI04C2 fresh preparation requires deliberate review acknowledgment',
                  "!document.querySelector('button[value=save]') && document.querySelector('#id_review_confirmed').getAttribute('aria-invalid')==='true'",first)
            first.click('#id_review_confirmed');first.click('button[value=prepare]')
            first.wait("!!document.querySelector('button[value=save]')")
            check('UI04C2 preparation changes only the revision and does not save the draft',
                  "document.querySelector('#id_notes').value==='My retained stale draft' && document.querySelector('[name=expected_revision]').value!=="+json.dumps(a_revision)+" && fetch("+json.dumps(edit_api)+").then(r=>r.json()).then(x=>x.override.notes==='Newer saved value from second editor')",first)
            first.click('button[value=save]')
            first.wait("!!document.querySelector('.application-detail')")
            check('UI04C2 separate deliberate save applies the reviewed draft',
                  "document.querySelector('.application-notes').textContent==='My retained stale draft'",first)
            first.navigate(edit_url)
            first.evaluate("document.querySelector('#id_status_action').value='manual';document.querySelector('#id_manual_status').value='interviewing';document.querySelector('#id_date_action').value='manual';document.querySelector('#id_date_applied').value='2026-01-02';true")
            first.click('button[value=save]');first.wait("!!document.querySelector('.application-detail')")
            check('UI04C2 explicit manual status and date use existing history and derivation',
                  "fetch("+json.dumps(edit_api)+").then(r=>r.json()).then(x=>x.override.manual_status==='interviewing'&&x.override.date_applied==='2026-01-02'&&x.override.date_applied_mode==='manual'&&x.override.date_applied_source===null)",first)
            first.navigate(edit_url)
            first.evaluate("document.querySelector('#id_status_action').value='automatic';document.querySelector('#id_date_action').value='clear';document.querySelector('#id_notes').value='';true")
            first.click('button[value=save]');first.wait("!!document.querySelector('.application-detail')")
            check('UI04C2 explicit clearing and automatic status preserve backend semantics',
                  "fetch("+json.dumps(edit_api)+").then(r=>r.json()).then(x=>x.override.notes===''&&x.override.manual_status===null&&x.override.date_applied_mode==='suppressed')",first)
            check('UI04C2 foreign and trashed edit routes remain non-disclosing',
                  "Promise.all(["+json.dumps(origin+f"/app/w/{info['private']}/applications/{info['foreign_app']}/edit/")+","+json.dumps(origin+f"/app/w/{info['detail_workspace']}/applications/{info['trashed_detail_app']}/edit/")+"].map(u=>fetch(u).then(r=>r.status===404))).then(x=>x.every(Boolean))",first)
            first.navigate(url)

            # UI-05A: a dedicated, read-only queue and contextual existing detail/edit links.
            attention_path = f"/app/w/{info['attention_workspace']}/attention/"
            attention_url = origin + attention_path
            viewport(first, 1440)
            attention_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            first.navigate(attention_url)
            check('UI05A uses the supported shell and active attention navigation',
                  "document.querySelector('h1').textContent==='Follow-ups & attention' && document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Needs Attention' && document.querySelector('.breadcrumbs').textContent.includes('Follow-ups')", first)
            check('UI05A authoritative queue excludes archived snoozed future trashed and foreign records',
                  "document.querySelectorAll('.attention-item').length===3 && !['UPCOMING EXCLUDED','ARCHIVED ATTENTION EXCLUDED','SNOOZED ATTENTION EXCLUDED','TRASHED ATTENTION EXCLUDED','PRIVATE EXCLUDED'].some(s=>document.body.innerText.includes(s))", first)
            check('UI05A priority puts due quiet application first and displays existing reasons',
                  "document.querySelector('.attention-item').dataset.applicationId==="+json.dumps(str(info['attention_both']))+" && document.querySelector('.attention-item .attention-reasons').textContent.includes('Action due') && document.querySelector('.attention-item .attention-reasons').textContent.includes('Quiet activity')", first)
            check('UI05A missing next action and job title have helpful text',
                  "document.body.innerText.includes('No next action set.') && document.body.innerText.includes('Job title not provided')", first)
            check('UI05A action descriptions are escaped and never execute',
                  "!window.attentionInjected && !document.querySelector('.attention-item script') && document.querySelector('[data-application-id=\""+str(info['attention_due'])+"\"] .attention-next-action').textContent.includes('<script>')", first)
            check('UI05A filter controls have programmatic labels and a status group',
                  "['search-input','attention-reason','attention-sort'].every(id=>!!document.querySelector('label[for='+id+']')) && document.querySelector('.attention-statuses legend').textContent==='Application status'", first)
            check('UI05A provides a GET filter and no inline mutation forms',
                  "document.querySelector('.attention-filters').method==='get' && document.querySelectorAll('form[method=post]').length===1 && !document.querySelector('.attention-page [data-action]')", first)
            first.evaluate("document.querySelector('#search-input').focus()")
            first.key('Tab')
            check('UI05A keyboard reaches the attention reason in order',"document.activeElement.id==='attention-reason'",first)
            first.key('Tab')
            check('UI05A keyboard reaches sorting with visible focus',
                  "document.activeElement.id==='attention-sort' && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
            first.evaluate("document.querySelector('#search-input').value="+json.dumps(info['query_term'])+";document.querySelector('#attention-reason').value='due';document.querySelector('#attention-sort').value='company';document.querySelector('[name=status][value=applied]').checked=true;document.querySelector('[name=status][value=interviewing]').checked=true;true")
            first.click('.attention-filters button[type=submit]')
            first.wait("document.readyState==='complete' && new URLSearchParams(location.search).get('q')==="+json.dumps(info['query_term']))
            check('UI05A GET filtering preserves Unicode and repeated status context',
                  "document.querySelectorAll('.attention-item').length===1 && new URLSearchParams(location.search).getAll('status').length===2 && document.querySelector('#search-input').value==="+json.dumps(info['query_term']),first)
            first.evaluate("document.querySelector('.attention-links a').focus()")
            first.key('Enter');first.wait("!!document.querySelector('.application-detail')")
            check('UI05A detail backlink preserves scoped queue filters without a stale selection',
                  "(()=>{const u=new URL(document.querySelector('.detail-back').href),p=u.searchParams;return u.pathname==="+json.dumps(attention_path)+"&&p.get('origin')==='attention'&&p.get('attention')==='due'&&p.getAll('status').length===2&&!p.has('selected')})()",first)
            first.click('.application-edit-link');first.wait("!!document.querySelector('.edit-form')")
            check('UI05A existing edit page retains queue context and breadcrumb',
                  "new URLSearchParams(location.search).get('origin')==='attention' && document.querySelector('.breadcrumbs a[href*=\"/attention/\"]').textContent==='Follow-ups'",first)
            first.click('.edit-detail-back');first.wait("!!document.querySelector('.application-detail')")
            first.click('.detail-back');first.wait("!!document.querySelector('.attention-page')")
            check('UI05A detail edit and queue round trip retains the selected filters',
                  "document.querySelectorAll('.attention-item').length===1 && document.querySelector('#attention-sort').value==='company' && document.querySelector('#attention-reason').value==='due'",first)
            first.navigate(attention_url+'?q=No+matching+application')
            check('UI05A filtered empty state offers safe clearing',
                  "document.querySelector('#attention-empty-title').textContent==='No follow-ups match these filters' && !!document.querySelector('.attention-filter-actions a')",first)
            first.click('.attention-filter-actions a');first.wait("document.querySelectorAll('.attention-item').length===3")
            check('UI05A clearing filters restores the authority queue',
                  "!new URLSearchParams(location.search).has('q') && document.querySelector('#attention-sort').value==='priority'",first)
            for theme in ('light','dark'):
                first.click('#account-trigger');first.click('[data-theme-set="'+theme+'"]');first.key('Escape')
                check('UI05A queue uses shared '+theme+' appearance',
                      "document.documentElement.dataset.theme==="+json.dumps(theme)+" && document.documentElement.scrollWidth<=innerWidth",first)
                shot(first,'ui05a-desktop-'+theme,full_page=True)
            for width in [390,320]:
                viewport(first,width,844)
                check('UI05A narrow queue controls and rows fit '+str(width),
                      "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.attention-item,.attention-filters')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                shot(first,'ui05a-mobile-dark-'+str(width),full_page=True)
            viewport(first,1440)
            check('UI05A foreign workspace is non-disclosing and HEAD is read-only',
                  "Promise.all([fetch("+json.dumps(origin+f"/app/w/{info['private']}/attention/")+").then(r=>r.status===404),fetch("+json.dumps(attention_url)+",{method:'HEAD'}).then(async r=>r.status===200&&(await r.text())==='')]).then(x=>x.every(Boolean))",first)
            check('UI05A valid-CSRF mutation attempts remain unsupported',
                  "(async()=>{const c=await(await fetch('/api/auth/csrf')).json();return(await fetch("+json.dumps(attention_url)+",{method:'POST',headers:{'X-CSRFToken':c.csrfToken},body:new URLSearchParams({action:'snooze'})})).status===405})()",first)
            first.click('#workspace-trigger')
            first.click('#workspace-panel a[href^="/app/w/'+str(info['second'])+'/attention/"]')
            first.wait("location.pathname==="+json.dumps(f"/app/w/{info['second']}/attention/")+" && !!document.querySelector('.attention-page')")
            check('UI05A workspace switching keeps the queue and isolates its data',
                  "document.querySelector('#attention-empty-title').textContent==='No applications need attention' && !document.body.innerText.includes('Contact recruiter')",first)
            check('UI05A GET HEAD filtering and navigation leave business data unchanged',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(attention_before)+")",first)
            first.navigate(url)

            # UI-06B: bounded record metadata, never document browsing or mutation.
            browse_path = f"/app/w/{info['browse_workspace']}/browse/"
            browse_url = origin + browse_path
            viewport(first,1440)
            browse_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            first.navigate(browse_url)
            check('UI06B shell sidebar breadcrumb and eight section labels',
                  "document.querySelector('h1').textContent==='Browse by Section' && document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Browse by Section' && document.querySelector('.breadcrumbs').textContent.includes('Browse by Section') && document.querySelectorAll('.browse-section').length===8",first)
            first.evaluate("document.querySelector('.browse-section[aria-current=page]').focus()")
            check('UI06B current section retains a distinct external keyboard focus outline',
                  "(()=>{let e=document.activeElement,c=getComputedStyle(e);return e.matches('.browse-section[aria-current=page]') && c.outlineStyle!=='none' && parseFloat(c.outlineOffset)>0})()",first)
            check('UI06B canonical names preserve Network and Compliance',
                  "[...document.querySelectorAll('.browse-section>span:first-child')].map(e=>e.textContent).join('|')==='Applications|Credentials|Network|Resume library|Leads|Personal|Compliance|Misc'",first)
            check('UI06B escaped labels never execute markup',
                  "!window.browseInjected && !document.querySelector('.browse-record script') && document.querySelector('.browse-record h3').textContent.includes('<script>')",first)
            check('UI06B metadata contains no document names paths counts or unsupported actions',
                  "!['PRIVATE BROWSE FILENAME','never-open/','UNKNOWN BROWSE EXCLUDED','TRASHED BROWSE EXCLUDED','HIDDEN CATEGORY NAME'].some(s=>document.body.innerText.includes(s)) && !document.querySelector('.browse-page [href*=preview],.browse-page [href*=download],.browse-page input[type=search]') && document.querySelectorAll('.browse-page form[method=post]').length===0",first)
            check('UI06C Applications link only to the existing owned detail route with allowlisted Browse context',
                  "[...document.querySelectorAll('.browse-record a:not(.category-organize)')].every(a=>new URL(a.href).pathname==="+json.dumps(f"/app/w/{info['browse_workspace']}/applications/{info['browse_apps']['applications']}/")+" && new URL(a.href).search==='?origin=browse&section=applications') && document.querySelector('.category-organize').pathname==="+json.dumps(f"/app/w/{info['browse_workspace']}/records/{info['browse_apps']['applications']}/category/")+" && document.querySelector('.category-organize').search==='?origin=browse&section=applications'",first)
            first.click('.browse-record .btn');first.wait("!!document.querySelector('.application-detail')")
            check('UI06C owned detail returns to its Browse origin without granting new record access',
                  "new URL(document.querySelector('.detail-back').href).pathname==="+json.dumps(browse_path)+" && new URLSearchParams(location.search).get('origin')==='browse' && document.querySelector('.detail-back').textContent.includes('Back to Browse')",first)
            first.navigate(browse_url+'?section=personal')
            check('UI06B Personal has no content or misleading zero count before opt in',
                  "document.querySelector('.browse-empty h3').textContent==='Personal content is not included' && !document.querySelector('.browse-record') && document.querySelector('.browse-section[aria-current=page] .sub').textContent==='Not included' && !document.body.innerText.includes('Personal overview fixture')",first)
            first.evaluate("document.querySelector('[name=personal]').focus()")
            first.key('Tab')
            check('UI06B keyboard reaches deliberate filter submission with visible focus',
                  "document.activeElement.matches('.browse-filters button') && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
            first.click('[name=personal]');first.click('.browse-filters button')
            first.wait("!!document.querySelector('.browse-record') && new URLSearchParams(location.search).get('personal')==='1'")
            check('UI06B explicit opt in reveals Personal content and accurate count',
                  "document.querySelectorAll('.browse-record').length===1 && document.querySelector('.browse-section[aria-current=page] .sub').textContent==='1 record' && document.body.innerText.includes('Personal overview fixture')",first)
            first.click('[name=personal]');first.click('.browse-filters button')
            first.wait("!!document.querySelector('.browse-empty')")
            check('UI06B opt out withholds Personal again without implicit opt in',
                  "!new URLSearchParams(location.search).has('personal') && !document.body.innerText.includes('Personal overview fixture')",first)
            first.navigate(browse_url+'?section=credentials')
            check('UI06B category archive trash and section mismatch do not hide the live record',
                  "document.querySelectorAll('.browse-record').length===1 && document.body.innerText.includes('Credentials overview fixture')",first)
            check('UI06B other sections provide no unsupported detail or edit links',
                  "!document.querySelector('.browse-record a:not(.category-organize)') && document.body.innerText.includes('Record detail unavailable') && [...document.querySelectorAll('.browse-record .category-organize')].every(a=>a.pathname==="+json.dumps(f"/app/w/{info['browse_workspace']}/records/{info['browse_apps']['credentials']}/category/")+" && a.search==='?origin=browse&section=credentials')",first)
            first.click('[name=archived]');first.click('.browse-filters button')
            first.wait("new URLSearchParams(location.search).get('archived')==='1'")
            check('UI06B archive opt in changes rows and matching section count',
                  "document.querySelectorAll('.browse-record').length===2 && document.querySelector('.browse-section[aria-current=page] .sub').textContent==='2 records' && document.body.innerText.includes('ARCHIVED BROWSE FIXTURE')",first)
            first.evaluate("document.querySelector('.browse-section[href*=network]').focus()")
            first.key('Enter');first.wait("new URLSearchParams(location.search).get('section')==='network'")
            check('UI06B keyboard section navigation preserves archive state',
                  "new URLSearchParams(location.search).get('archived')==='1' && document.querySelectorAll('.browse-record').length===1",first)
            first.click('#workspace-trigger')
            first.click('#workspace-panel a[href^="/app/w/'+str(info['second'])+'/browse/"]')
            first.wait("location.pathname==="+json.dumps(f"/app/w/{info['second']}/browse/")+" && !!document.querySelector('.browse-page')")
            check('UI06B workspace switch preserves section and archive without leaking previous records',
                  "new URLSearchParams(location.search).get('section')==='network' && new URLSearchParams(location.search).get('archived')==='1' && document.querySelector('.browse-empty h3').textContent==='No records in this section' && !document.body.innerText.includes('Network overview fixture')",first)
            browse_tab = tab();viewport(browse_tab,1440);browse_tab.navigate(browse_url+'?section=leads')
            check('UI06B simultaneous tabs keep their route workspaces independent',
                  "location.pathname==="+json.dumps(f"/app/w/{info['second']}/browse/")+" && new URLSearchParams(location.search).get('section')==='network'",first)
            check('UI06B second tab keeps its own section and records',
                  "location.pathname==="+json.dumps(browse_path)+" && document.body.innerText.includes('Leads overview fixture') && !document.body.innerText.includes('SECOND WORKSPACE ONLY')",browse_tab)
            for key in ['network','resume_library','leads','compliance','misc']:
                first.navigate(browse_url+'?section='+key)
                check('UI06B '+key+' count matches visible metadata with no detail links',
                      "document.querySelectorAll('.browse-record').length===1 && document.querySelector('.browse-section[aria-current=page] .sub').textContent==='1 record' && !document.querySelector('.browse-record a:not(.category-organize)') && [...document.querySelectorAll('.browse-record .category-organize')].every(a=>a.pathname==="+json.dumps(f"/app/w/{info['browse_workspace']}/records/")+"+a.closest('[data-record-id]').dataset.recordId+'/category/' && new URLSearchParams(a.search).get('section')==="+json.dumps(key)+")",first)
            first.navigate(origin+f"/app/w/{info['empty_workspace']}/browse/")
            check('UI06B empty workspace has an explicit safe state',
                  "document.querySelector('.browse-empty h3').textContent==='No supported records available'",first)
            first.navigate(origin+f"/app/w/{info['archived_workspace']}/browse/")
            check('UI06B archived only state offers explicit inclusion',
                  "document.querySelector('.browse-empty h3').textContent==='Only archived records in this section' && !!document.querySelector('.browse-empty a[href*=archived]')",first)
            first.navigate(browse_url+'?section=custom-secret&next=https://outside.invalid/&archived=true&q=ignored')
            check('UI06B unknown classifications and malformed state normalize conservatively',
                  "document.querySelector('[name=section]').value==='applications' && !document.querySelector('[name=archived]').checked && ![...document.querySelectorAll('.browse-page a')].some(a=>a.href.includes('outside.invalid')||a.href.includes('custom-secret')) && !document.body.innerText.includes('UNKNOWN BROWSE EXCLUDED')",first)
            browse_ax = first.command('Accessibility.getFullAXTree')['nodes']
            check('UI06B accessibility tree exposes named section navigation and filter controls',
                  json.dumps(all(any(not node.get('ignored') and node.get('name',{}).get('value')==name for node in browse_ax)
                                 for name in ['Record sections','Include archived records','Include Personal content and counts','Apply filters'])),first)
            check('UI06B filter checkboxes have accessible names',
                  "[...document.querySelectorAll('.browse-filters input[type=checkbox]')].every(e=>e.closest('label')?.textContent.trim()) && document.querySelector('.browse-filters').method==='get'",first)
            for theme in ('light','dark'):
                first.click('#account-trigger');first.click('[data-theme-set="'+theme+'"]');first.key('Escape')
                check('UI06B '+theme+' theme fits the desktop viewport',
                      "document.documentElement.dataset.theme==="+json.dumps(theme)+" && document.documentElement.scrollWidth<=innerWidth",first)
                shot(first,'ui06b-desktop-'+theme,full_page=True)
            for width in [390,320]:
                viewport(first,width,844)
                check('UI06B narrow metadata controls fit '+str(width),
                      "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.browse-section,.browse-record,.browse-filters')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                check('UI06B narrow breadcrumb stays clear of the account trigger '+str(width),
                      "document.querySelector('.breadcrumbs').getBoundingClientRect().right<=document.querySelector('#account-trigger').getBoundingClientRect().left",first)
                shot(first,'ui06b-mobile-dark-'+str(width),full_page=True)
            viewport(first,1440)
            check('UI06B foreign workspace and HEAD retain security contracts',
                  "Promise.all([fetch("+json.dumps(origin+f"/app/w/{info['private']}/browse/")+").then(r=>r.status===404),fetch("+json.dumps(browse_url)+",{method:'HEAD'}).then(async r=>r.status===200&&(await r.text())==='')]).then(x=>x.every(Boolean))",first)
            check('UI06B valid CSRF does not enable mutation',
                  "(async()=>{let c=await(await fetch('/api/auth/csrf')).json();return(await fetch("+json.dumps(browse_url)+",{method:'POST',headers:{'X-CSRFToken':c.csrfToken}})).status===405})()",first)
            check('UI06B read navigation filters and HEAD leave domain state unchanged',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(browse_before)+")",first)

            # UI-06C: normalized return context survives native navigation and
            # existing validation/revision conflicts. Writes use disposable data.
            browse_detail_path = f"/app/w/{info['browse_workspace']}/applications/{info['browse_apps']['applications']}/"
            browse_edit_path = browse_detail_path + 'edit/'
            for archived, personal in [(False, False), (True, False), (False, True), (True, True)]:
                browse_query = '?section=applications' + ('&archived=1' if archived else '') + ('&personal=1' if personal else '')
                detail_query = '?origin=browse&' + browse_query[1:]
                first.navigate(browse_url + browse_query + '&next=https://outside.invalid/&selected=999')
                first.click('.browse-record .btn')
                first.wait("!!document.querySelector('.application-detail')")
                check('UI06C Detail normalizes return flags ' + str((archived, personal)),
                      "location.search==="+json.dumps(detail_query)+" && document.querySelector('.detail-back').getAttribute('href')==="+json.dumps(browse_path+browse_query)+" && document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Browse by Section' && ![...document.querySelectorAll('a')].some(a=>a.href.includes('outside.invalid'))",first)
                first.evaluate("document.querySelector('.application-edit-link').focus()")
                first.key('Enter');first.wait("!!document.querySelector('.edit-form')")
                check('UI06C keyboard Editing and Cancel retain return flags ' + str((archived, personal)),
                      "location.search==="+json.dumps(detail_query)+" && document.querySelector('.edit-detail-back').getAttribute('href')==="+json.dumps(browse_detail_path+detail_query)+" && document.querySelector('.creation-actions a:not(.edit-browse-back)').getAttribute('href')==="+json.dumps(browse_detail_path+detail_query)+" && document.querySelector('.edit-browse-back').getAttribute('href')==="+json.dumps(browse_path+browse_query),first)
                first.click('.creation-actions a:not(.edit-browse-back)');first.wait("!!document.querySelector('.application-detail')")
                first.click('.detail-back');first.wait("!!document.querySelector('.browse-page')")
                check('UI06C Back to Browse restores explicit visibility choices ' + str((archived, personal)),
                      "location.search==="+json.dumps(browse_query)+" && document.querySelector('[name=archived]').checked==="+json.dumps(archived)+" && document.querySelector('[name=personal]').checked==="+json.dumps(personal),first)
            check('UI06C read-only Detail Edit Cancel and Browse round trips preserve domain data',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(browse_before)+")",first)
            browse_query = '?section=applications&archived=1&personal=1'
            detail_query = '?origin=browse&' + browse_query[1:]
            first.navigate(origin + browse_edit_path + detail_query)
            first.evaluate("document.querySelector('#id_next_action_date').type='text';document.querySelector('#id_next_action_date').value='invalid';document.querySelector('#id_notes').value='UI06C retained draft';true")
            first.click('button[value=save]');first.wait("!!document.querySelector('#edit-feedback')")
            check('UI06C validation retains draft original revision and accessible Browse return',
                  "document.querySelector('#id_notes').value==='UI06C retained draft' && document.querySelector('#id_next_action_date').getAttribute('aria-invalid')==='true' && document.querySelector('.edit-browse-back').getAttribute('href')==="+json.dumps(browse_path+browse_query)+" && document.activeElement.id==='edit-feedback'",first)
            browse_revision = first.evaluate("document.querySelector('[name=expected_revision]').value")
            browse_api = f"/api/workspaces/{info['browse_workspace']}/applications/{info['browse_apps']['applications']}/override/"
            check('UI06C separate fixture write advances revision through the existing API',
                  "(async()=>{const c=await(await fetch('/api/auth/csrf')).json();return(await fetch("+json.dumps(browse_api)+",{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify({expected_revision:"+browse_revision+",notes:'UI06C newer saved notes'})})).status===200})()",first)
            first.evaluate("document.querySelector('#id_next_action_date').value='';true")
            first.click('button[value=save]');first.wait("!!document.querySelector('.edit-feedback[data-error-code=stale_revision]')")
            check('UI06C stale conflict preserves draft revision and Browse links without a save button',
                  "document.querySelector('#id_notes').value==='UI06C retained draft' && document.querySelector('[name=expected_revision]').value==="+json.dumps(browse_revision)+" && !document.querySelector('button[value=save]') && document.querySelector('.edit-current').textContent.includes('UI06C newer saved notes') && document.querySelector('.edit-browse-back').getAttribute('href')==="+json.dumps(browse_path+browse_query),first)
            before_prepare = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            first.click('#id_review_confirmed');first.click('button[value=prepare]')
            first.wait("!!document.querySelector('button[value=save]')")
            check('UI06C explicit conflict preparation retains Browse context and does not save',
                  "location.search==="+json.dumps(detail_query)+" && document.querySelector('#id_notes').value==='UI06C retained draft' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(before_prepare)+")",first)
            for theme in ['light', 'dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                viewport(first,320,844)
                first.evaluate("document.querySelector('.edit-browse-back').focus()")
                check('UI06C narrow keyboard Browse return remains usable in ' + theme,
                      "document.documentElement.scrollWidth<=innerWidth && document.activeElement.matches('.edit-browse-back') && getComputedStyle(document.activeElement).outlineStyle!=='none' && document.activeElement.getBoundingClientRect().right<=innerWidth",first)
            viewport(first,1440)
            first.click('button[value=save]');first.wait("!!document.querySelector('.application-detail')")
            check('UI06C deliberate save returns to Detail with the same Browse context',
                  "location.pathname==="+json.dumps(browse_detail_path)+" && location.search==="+json.dumps(detail_query)+" && document.querySelector('.application-notes').textContent==='UI06C retained draft'",first)
            first.click('.detail-back');first.wait("!!document.querySelector('.browse-page')")
            check('UI06C post-save Back to Browse restores section archive and Personal controls',
                  "location.pathname==="+json.dumps(browse_path)+" && location.search==="+json.dumps(browse_query)+" && document.querySelector('[name=personal]').checked && document.querySelector('[name=archived]').checked",first)
            first.navigate(origin + browse_detail_path + '?origin=browse&section=personal')
            first.click('.detail-back');first.wait("!!document.querySelector('.browse-page')")
            check('UI06C return to Personal never opts in implicitly',
                  "new URLSearchParams(location.search).get('section')==='personal' && !document.querySelector('[name=personal]').checked && document.querySelector('.browse-empty h3').textContent==='Personal content is not included' && !document.body.innerText.includes('Personal overview fixture')",first)
            first.navigate(url)

            # UI-07A metadata only. Storage methods in this disposable fixture
            # raise and record every attempt; no real files or services exist.
            documents_path = f"/app/w/{info['document_workspace']}/documents/"
            documents_url = origin + documents_path
            document_detail_path = documents_path + str(info['document']) + '/'
            document_detail_url = origin + document_detail_path
            documents_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            first.navigate(origin + f"/app/w/{info['document_workspace']}/pipeline/")
            first.click('.ni[aria-label="Document Library"]')
            first.wait("!!document.querySelector('.document-page')")
            check('UI07A sidebar reaches the native library with the correct workspace and breadcrumb',
                  "location.pathname==="+json.dumps(documents_path)+" && document.querySelector('h1').textContent==='Document Library' && document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Document Library' && document.querySelector('.breadcrumbs').textContent.includes('Document Library')",first)
            check('UI07A default library includes only live visible metadata with effective classification',
                  "document.querySelectorAll('.document-record').length===3 && document.querySelector('[data-document-id=\""+str(info['document'])+"\"]').textContent.includes('Cover letter') && document.querySelector('[data-document-id=\""+str(info['document'])+"\"]').textContent.includes('Manual correction') && !['PERSONAL LIBRARY ONLY','ARCHIVED LIBRARY ONLY','DIRECT TRASH LIBRARY ONLY','PARENT TRASH LIBRARY ONLY','FOREIGN LIBRARY ONLY','INCONSISTENT LIBRARY ONLY'].some(x=>document.body.innerText.includes(x))",first)
            check('UI07A document names are escaped and path-like display names omit directory components',
                  "!window.documentInjected && !document.querySelector('.document-record img') && document.querySelector('.document-page').textContent.includes('<img') && document.body.innerText.includes('Shown-name.pdf') && !document.body.innerText.includes('DO NOT DISCLOSE')",first)
            check('UI07A library provides metadata links without byte delivery or mutation controls',
                  "![...document.querySelectorAll('.document-page a')].some(a=>a.href.includes('DO-NOT-RESOLVE')||a.href.includes('internal-secret')||a.hasAttribute('download')) && !document.querySelector('.document-page iframe,.document-page embed,.document-page object,.document-page input[type=file],.document-page form[method=post]')",first)
            first.evaluate("document.querySelector('[data-document-id=\""+str(info['document'])+"\"] .document-open').focus()")
            first.key('Enter');first.wait("!!document.querySelector('.document-detail')")
            check('UI07A keyboard opens metadata detail with dates size type and supported association',
                  "location.pathname==="+json.dumps(document_detail_path)+" && document.querySelector('h1').textContent.includes('Résumé & references') && document.querySelector('.document-facts').textContent.includes('2048 bytes') && document.querySelector('.document-facts').textContent.includes('Evidence event recorded') && document.querySelector('.document-application').pathname==="+json.dumps(f"/app/w/{info['document_workspace']}/applications/{info['document_app']}/"),first)
            check('UI07A detail withholds storage references hashes extraction and unsupported actions',
                  "!['DO-NOT-RESOLVE','internal-secret',"+json.dumps('e'*64)+"].some(x=>document.body.innerText.includes(x)) && !document.querySelector('.document-detail iframe,.document-detail embed,.document-detail object,.document-detail [download],.document-detail input[type=file]') && ![...document.querySelectorAll('.document-detail a')].some(a=>/preview|download|delete|restore|upload/.test(a.href)) && document.querySelector('.document-rename').pathname==="+json.dumps(document_detail_path+'rename/')+" && document.querySelector('.document-classification').pathname==="+json.dumps(document_detail_path+'classification/'),first)
            first.click('.document-application');first.wait("!!document.querySelector('.application-detail')")
            check('UI07A association opens existing application detail without changing its navigation contract',
                  "document.body.innerText.includes('Document company') && new URL(document.querySelector('.detail-back').href).pathname.endsWith('/pipeline/')",first)
            first.navigate(documents_url)
            first.evaluate("document.querySelector('#document-search').value='Résumé & references';document.querySelector('#document-type').value='cover_letter';document.querySelector('[name=archived]').checked=true;document.querySelector('[name=personal]').checked=true;true")
            first.click('.document-filters button');first.wait("document.querySelectorAll('.document-record').length===1")
            check('UI07A search and effective type filters use authorized metadata',
                  "document.querySelector('.document-record').dataset.documentId==="+json.dumps(str(info['document']))+" && new URLSearchParams(location.search).get('q')==='Résumé & references' && new URLSearchParams(location.search).get('doc_type')==='cover_letter'",first)
            first.click('.document-open');first.wait("!!document.querySelector('.document-detail')")
            check('UI07A metadata back link preserves normalized search type archive and Personal state',
                  "(()=>{let u=new URL(document.querySelector('.document-back').href);return u.pathname==="+json.dumps(documents_path)+" && u.searchParams.get('q')==='Résumé & references' && u.searchParams.get('doc_type')==='cover_letter' && u.searchParams.get('archived')==='1' && u.searchParams.get('personal')==='1'})()",first)
            first.click('.document-back');first.wait("!!document.querySelector('.document-filters')")
            check('UI07A returning to the library restores the filter controls',
                  "document.querySelector('#document-search').value==='Résumé & references' && document.querySelector('#document-type').value==='cover_letter' && document.querySelector('[name=archived]').checked && document.querySelector('[name=personal]').checked",first)
            first.navigate(documents_url+'?personal=1&archived=1')
            check('UI07A explicit archive and Personal inclusion reveal only their authorized metadata',
                  "document.querySelectorAll('.document-record').length===5 && document.body.innerText.includes('PERSONAL LIBRARY ONLY') && document.body.innerText.includes('ARCHIVED LIBRARY ONLY') && !document.body.innerText.includes('TRASH LIBRARY ONLY')",first)
            first.click('[data-document-id="'+str(info['personal_document'])+'"] .document-open')
            first.wait("!!document.querySelector('.document-detail')")
            check('UI07A Personal detail retains explicit inclusion and no unsupported application destination',
                  "document.querySelector('h1').textContent==='PERSONAL LIBRARY ONLY.pdf' && new URLSearchParams(document.querySelector('.document-back').search).get('personal')==='1' && !document.querySelector('.document-application')",first)
            first.navigate(origin + documents_path + str(info['credential_document']) + '/')
            check('UI07A non-Applications association stays metadata only',
                  "document.body.innerText.includes('Certificates') && document.body.innerText.includes('Record detail unavailable for this section') && !document.querySelector('.document-application')",first)
            denied_documents = [info[key] for key in ['foreign_document','trashed_document','parent_trashed_document','inconsistent_document','personal_document']]
            check('UI07A foreign trashed inconsistent and non-included Personal document IDs fail without disclosure',
                  "Promise.all("+json.dumps(denied_documents+[999999])+".map(id=>fetch("+json.dumps(documents_path)+"+id+'/').then(async r=>r.status===404 && (await r.text()).includes('Document unavailable')))).then(x=>x.every(Boolean))",first)
            check('UI07A foreign workspace is denied and HEAD returns metadata headers without a body',
                  "Promise.all([fetch("+json.dumps(f"/app/w/{info['private']}/documents/")+").then(r=>r.status===404),fetch("+json.dumps(document_detail_path)+",{method:'HEAD'}).then(async r=>r.status===200&&(await r.text())===''&&r.headers.get('Cache-Control').includes('no-store'))]).then(x=>x.every(Boolean))",first)
            check('UI07A metadata POST is rejected even with valid CSRF',
                  "(async()=>{let c=await(await fetch('/api/auth/csrf')).json();return(await fetch("+json.dumps(document_detail_path)+",{method:'POST',headers:{'X-CSRFToken':c.csrfToken},body:new URLSearchParams({filename:'Must not rename'})})).status===405})()",first)
            first.navigate(documents_url+'?q=absent-name')
            check('UI07A filtered empty state is distinct and offers clear filters',
                  "document.querySelector('.document-empty h3').textContent==='No documents match these filters' && !!document.querySelector('.document-filters a')",first)
            first.navigate(origin+f"/app/w/{info['empty_workspace']}/documents/")
            check('UI07A empty workspace does not invent document records',
                  "document.querySelector('.document-empty h3').textContent==='No documents to show' && !document.querySelector('.document-record')",first)
            first.navigate(documents_url+'?doc_type=invalid&archived=true&personal=yes&next=https://outside.invalid/&workspace=999')
            check('UI07A invalid filters and return URLs do not propagate or enable private sections',
                  "document.querySelector('#document-type').value==='' && !document.querySelector('[name=personal]').checked && !document.querySelector('[name=archived]').checked && ![...document.querySelectorAll('.document-page a')].some(a=>a.href.includes('outside.invalid')||a.href.includes('workspace=999'))",first)
            first.navigate(documents_url+'?personal=1&archived=1')
            first.click('#workspace-trigger');first.click('#workspace-panel a[href^="/app/w/'+str(info['document_second'])+'/documents/"]')
            first.wait("location.pathname==="+json.dumps(f"/app/w/{info['document_second']}/documents/")+" && !!document.querySelector('.document-page')")
            check('UI07A workspace switching keeps visibility flags without exposing the previous workspace',
                  "document.body.innerText.includes('SECOND LIBRARY ONLY') && !document.body.innerText.includes('Résumé & references') && document.querySelector('[name=personal]').checked && document.querySelector('[name=archived]').checked",first)
            document_tab=tab();viewport(document_tab,1440);document_tab.navigate(documents_url)
            check('UI07A document tabs retain independent workspaces',
                  "location.pathname==="+json.dumps(f"/app/w/{info['document_second']}/documents/")+" && document.body.innerText.includes('SECOND LIBRARY ONLY')",first)
            check('UI07A second tab retains independent Personal visibility',
                  "location.pathname==="+json.dumps(documents_path)+" && !document.querySelector('[name=personal]').checked && !document.body.innerText.includes('PERSONAL LIBRARY ONLY')",document_tab)
            first.navigate(documents_url)
            ax=first.command('Accessibility.getFullAXTree')['nodes']
            check('UI07A accessibility tree names search classification and visibility controls',
                  json.dumps(all(any(not node.get('ignored') and node.get('name',{}).get('value')==name for node in ax)
                                 for name in ['Search names and associated records','Document type','Include archived applications','Include Personal content'])),first)
            for theme in ['light','dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                for width in [1440,390,320]:
                    viewport(first,width,900)
                    check('UI07A library controls and cards fit '+theme+' '+str(width),
                          "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.document-record,.document-filters input[type=search],.document-filters select')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                    first.evaluate("document.querySelector('#document-search').focus()")
                    first.key('Tab')
                    check('UI07A document type has visible keyboard focus '+theme+' '+str(width),
                          "document.activeElement.id==='document-type' && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
                    shot(first,'ui07a-library-'+theme+'-'+str(width),full_page=True)
                    first.navigate(document_detail_url)
                    check('UI07A metadata detail and long names fit '+theme+' '+str(width),
                          "document.documentElement.scrollWidth<=innerWidth && document.querySelector('.document-facts').getBoundingClientRect().right<=innerWidth",first)
                    shot(first,'ui07a-detail-'+theme+'-'+str(width),full_page=True)
                    first.navigate(documents_url)
            viewport(first,1440)
            check('UI07A all metadata navigation filtering and rejected writes preserve domain state and avoid storage',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(documents_before)+" && x.document_storage_attempts.length===0)",first)
            # UI-07B.2 uses a separate synthetic file. Only the existing service's
            # derivation may read its bytes; ordinary metadata reads remain guarded.
            mutation_path = f"/app/w/{info['mutation_workspace']}/documents/{info['mutation_document']}/"
            rename_url = origin + mutation_path + 'rename/'
            classification_url = origin + mutation_path + 'classification/'
            mutation_query = '?q=resume&doc_type=resume&archived=1&personal=1'
            first.navigate(rename_url + mutation_query)
            check('UI07B2 rename page exposes metadata fields safe context and honest stale-edit notice',
                  "document.querySelector('#id_new_filename').value==='resume.txt' && document.querySelector('.document-form').action==="+json.dumps(rename_url+mutation_query)+" && document.querySelector('.document-back').search==="+json.dumps(mutation_query)+" && document.body.innerText.includes('does not detect stale edits') && !document.querySelector('[name=expected_revision],input[type=file],iframe,embed,object')",first)
            mutation_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            check('UI07B2 GET and HEAD do not derive mutate or read storage',
                  "Promise.all([fetch(location.href,{method:'HEAD'}),fetch("+json.dumps(classification_url)+")]).then(rs=>rs.every(r=>r.status===200)).then(ok=>fetch('/__fixture/state/').then(r=>r.json()).then(x=>ok && x.domain_fingerprint==="+json.dumps(mutation_before)+" && x.document_derivations===0 && x.derivation_storage.length===0 && x.document_storage_attempts.length===0))",first)
            first.evaluate("document.querySelector('#id_new_filename').value='../invalid.txt';true")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('#document-errors')")
            check('UI07B2 filename errors retain input associate feedback and focus the error summary',
                  "document.querySelector('#id_new_filename').value==='../invalid.txt' && document.querySelector('#id_new_filename').getAttribute('aria-invalid')==='true' && document.querySelector('#id_new_filename').getAttribute('aria-describedby').split(' ').every(id=>document.getElementById(id)) && document.querySelector('#document-errors').getAttribute('role')==='alert' && document.activeElement.id==='document-errors'",first)
            first.click('#document-errors a');first.wait("document.activeElement.id==='id_new_filename'")
            check('UI07B2 error link gives keyboard users access to the retained field',
                  "getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
            first.evaluate("document.querySelector('#id_new_filename').value='cover-letter.txt';true")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('.document-detail')")
            check('UI07B2 successful rename returns to metadata with normalized filters',
                  "location.pathname==="+json.dumps(mutation_path)+" && location.search==="+json.dumps(mutation_query)+" && document.querySelector('h1').textContent==='cover-letter.txt' && document.querySelector('.document-facts').textContent.includes('Cover letter') && document.body.innerText.includes('Document renamed.')",first)
            check('UI07B2 changed rename derives once caches extraction and preserves bytes and identity',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.document_derivations===1 && x.document_extractions===1 && x.derivation_storage.filter(y=>y==='open').length===1 && x.document_bytes_unchanged && x.document_key_unchanged && x.document_storage_attempts.length===0)",first)
            first.click('.document-rename');first.wait("!!document.querySelector('#id_new_filename')")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('.document-detail')")
            check('UI07B2 repeat rename is an unchanged result without repeated derivation',
                  "document.body.innerText.includes('No changes were needed.') && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.document_derivations===1)",first)
            first.click('.document-classification');first.wait("!!document.querySelector('#id_doc_type_override')")
            check('UI07B2 correction distinguishes effective automatic and manual classification',
                  "document.querySelector('#id_doc_type_override').value==='__automatic__' && document.querySelector('.document-facts').textContent.includes('Automatic classification') && ![...document.querySelector('#id_doc_type_override').options].some(o=>o.value==='invented')",first)
            first.evaluate("document.querySelector('#id_doc_type_override').value='rejection_notice';true")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('.document-detail')")
            check('UI07B2 correction uses the native form and retains detected classification',
                  "document.querySelector('.document-facts').textContent.includes('Rejection notice') && document.querySelector('.document-facts').textContent.includes('Cover letter') && document.body.innerText.includes('Manual correction') && document.body.innerText.includes('Classification updated.')",first)
            first.click('.document-classification');first.wait("!!document.querySelector('#id_doc_type_override')")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('.document-detail')")
            check('UI07B2 repeat correction is a no-op without derivation',
                  "document.body.innerText.includes('No changes were needed.') && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.document_derivations===2)",first)
            first.click('.document-classification');first.wait("!!document.querySelector('#id_doc_type_override')")
            first.evaluate("document.querySelector('#id_doc_type_override').value='__automatic__';true")
            first.click('.document-form button[type=submit]');first.wait("!!document.querySelector('.document-detail')")
            check('UI07B2 explicit clear restores automatic classification without replacing bytes or rereading cached content',
                  "document.querySelector('.document-facts').textContent.includes('Cover letter') && document.body.innerText.includes('Automatic classification') && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.document_derivations===3 && x.derivation_storage.filter(y=>y==='open').length===1 && x.document_bytes_unchanged && x.document_key_unchanged && x.document_storage_attempts.length===0)",first)
            for theme in ['light','dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                for width in [1440,390,320]:
                    viewport(first,width,900)
                    for kind, target, selector in [('rename',rename_url,'#id_new_filename'),('classification',classification_url,'#id_doc_type_override')]:
                        first.navigate(target)
                        check('UI07B2 '+kind+' form fits '+theme+' '+str(width),
                              "document.documentElement.scrollWidth<=innerWidth && document.querySelector('.document-form').getBoundingClientRect().right<=innerWidth && document.querySelector("+json.dumps(selector)+").getBoundingClientRect().right<=innerWidth",first)
                        first.evaluate("document.querySelector("+json.dumps(selector)+").focus()")
                        first.key('Tab')
                        check('UI07B2 '+kind+' save has visible keyboard focus '+theme+' '+str(width),
                              "document.activeElement.matches('.document-form button[type=submit]') && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
                        ax=first.command('Accessibility.getFullAXTree')['nodes']
                        check('UI07B2 '+kind+' field has an accessible label '+theme+' '+str(width),
                              json.dumps(any(n.get('name',{}).get('value')==('Filename' if kind=='rename' else 'Classification correction') and n.get('role',{}).get('value') in ('textbox','combobox') for n in ax)),first)
                        # Keep fixed offscreen skip-link positioning out of the
                        # full-page overview; keyboard focus was asserted above.
                        first.evaluate('window.scrollTo(0,0)')
                        shot(first,'ui07b2-'+kind+'-'+theme+'-'+str(width),full_page=True)
            viewport(first,1440)
            # UI-08A: native organization, preserving canonical sections and the
            # existing category review/revision services. All data is disposable.
            categories_path = f"/app/w/{info['category_workspace']}/categories/"
            categories_url = origin + categories_path
            category_detail_url = categories_url + str(info['category_main']) + '/'
            category_member_url = category_detail_url + f"records/{info['category_app']}/organize/"
            category_edit_url = category_detail_url + 'edit/'
            category_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            first.navigate(origin + f"/app/w/{info['category_workspace']}/browse/")
            first.click('.browse-categories');first.wait("!!document.querySelector('.category-library')")
            check('UI08A Browse reaches workspace Categories without changing eight canonical sections',
                  "document.querySelector('h1').textContent==='Categories' && document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Categories' && document.querySelectorAll('.category-record').length===2 && !['PERSONAL ORGANIZATION','ARCHIVED ORGANIZATION','TRASH ORGANIZATION'].some(x=>document.querySelector('.category-records').textContent.includes(x))",first)
            first.evaluate("document.querySelector('[data-category-id=\""+str(info['category_main'])+"\"] .category-open').focus()")
            first.key('Enter');first.wait("!!document.querySelector('.category-detail')")
            check('UI08A category detail separates organizational section from visible member sections',
                  "document.querySelectorAll('.category-record').length===2 && document.body.innerText.includes('Organization section: Network') && document.body.innerText.includes('Record section: Credentials') && !['PERSONAL ORGANIZATION RECORD','ARCHIVED ORGANIZATION RECORD','TRASH ORGANIZATION RECORD'].some(x=>document.body.innerText.includes(x))",first)
            first.click('.category-application');first.wait("!!document.querySelector('.application-detail')")
            first.click('.application-category-link');first.wait("!!document.querySelector('.category-membership')")
            check('UI08A Application Detail opens revision-required membership with normalized Browse context',
                  "document.querySelector('[name=expected_revision]').value==='0' && document.querySelector('.membership-current').textContent.includes('Research & records') && document.querySelector('.membership-back').search==='?origin=browse&section=applications' && !document.querySelector('#id_confirmed').checked",first)
            first.navigate(categories_url+'?archived=1&personal=1')
            check('UI08A explicit archive and Personal inclusion reveals only live category metadata',
                  "document.querySelectorAll('.category-record').length===4 && document.querySelector('.category-records').textContent.includes('PERSONAL ORGANIZATION') && document.querySelector('.category-records').textContent.includes('ARCHIVED ORGANIZATION') && !document.querySelector('.category-records').textContent.includes('TRASH ORGANIZATION')",first)
            first.navigate(category_detail_url+'?archived=1&personal=1')
            check('UI08A explicit inclusion reveals archived and Personal members while retaining Trash exclusion',
                  "document.querySelectorAll('.category-record').length===4 && document.body.innerText.includes('PERSONAL ORGANIZATION RECORD') && !document.body.innerText.includes('TRASH ORGANIZATION RECORD')",first)
            first.navigate(category_edit_url)
            first.navigate(categories_url+'new/')
            check('UI08A organization GET navigation and forms preserve all domain rows including request intents',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(category_before)+" && x.document_storage_attempts.length===0)",first)
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('#category-errors')")
            check('UI08A required name feedback is accessible and focused',
                  "document.activeElement.id==='category-errors' && document.querySelector('#id_name').getAttribute('aria-invalid')==='true' && document.querySelector('#id_name').getAttribute('aria-describedby').split(' ').every(id=>document.getElementById(id))",first)
            first.evaluate("document.querySelector('#id_name').value='Browser category <b>';document.querySelector('#id_section').value='credentials';true")
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-detail')")
            created_category_url = first.evaluate('location.href')
            check('UI08A native create renders escaped name and honest empty member state',
                  "document.querySelector('h1').textContent==='Browser category <b>' && !document.querySelector('.category-detail h1 b') && document.body.innerText.includes('No associated records') && document.body.innerText.includes('Category saved.')",first)
            first.navigate(categories_url+'new/')
            first.evaluate("document.querySelector('#id_name').value='Research & records';true")
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-duplicates')")
            check('UI08A duplicate creation pauses for explicit same-key challenge confirmation',
                  "!!document.querySelector('[name=challenge]') && document.querySelector('.category-form button[type=submit]').value==='confirm' && document.body.innerText.includes('categories will stay separate') && !document.querySelector('#id_name')",first)
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-detail')")
            check('UI08A explicit duplicate continuation creates a separate category',
                  "location.href!=="+json.dumps(category_detail_url)+" && document.querySelector('h1').textContent==='Research & records' && document.body.innerText.includes('No associated records')",first)
            first.navigate(category_edit_url)
            first.evaluate("document.querySelector('#id_name').value='Renamed research';document.querySelector('#id_section').value='credentials';true")
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-detail')")
            check('UI08A category rename and section editing keep identity and member record sections',
                  "location.href==="+json.dumps(category_detail_url)+" && document.querySelector('h1').textContent==='Renamed research' && document.body.innerText.includes('Record section: Applications') && document.querySelectorAll('.category-record').length===2",first)
            first.navigate(category_member_url)
            first.evaluate("document.querySelector('#id_category_id').value="+json.dumps(str(info['category_other']))+";true")
            first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('#category-errors')")
            check('UI08A membership requires deliberate review and retains the selected destination',
                  "document.querySelector('#id_confirmed').getAttribute('aria-invalid')==='true' && document.querySelector('#id_category_id').value==="+json.dumps(str(info['category_other'])),first)
            first.click('#id_confirmed');first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-detail')")
            check('UI08A membership move returns to category context and removes only the relationship',
                  "location.href==="+json.dumps(category_detail_url)+" && !document.querySelector('[data-record-id=\""+str(info['category_app'])+"\"]') && document.querySelectorAll('.category-record').length===1",first)
            first.navigate(categories_url+str(info['category_other'])+'/')
            first.click('.category-organize');first.wait("!!document.querySelector('.category-membership')")
            first.evaluate("document.querySelector('#id_category_id').value='clear';true")
            first.click('#id_confirmed');first.click('.category-form button[type=submit]');first.wait("!!document.querySelector('.category-detail')")
            check('UI08A explicit clear preserves record discoverability through canonical Browse',
                  "document.body.innerText.includes('No associated records') && fetch("+json.dumps(origin+f"/app/w/{info['category_workspace']}/browse/")+").then(r=>r.text()).then(t=>t.includes('Fictional organization company'))",first)
            for theme in ['light','dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                for width in [1440,390,320]:
                    viewport(first,width,900)
                    for kind,target in [('library',categories_url),('detail',category_detail_url),('edit',category_edit_url),('membership',category_member_url)]:
                        first.navigate(target)
                        check('UI08A '+kind+' fits '+theme+' '+str(width),
                              "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.category-page input:not([type=hidden]),.category-page select,.category-page .btn')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                        if kind in ('edit','membership'):
                            selector='#id_name' if kind=='edit' else '#id_category_id'
                            first.evaluate("document.querySelector("+json.dumps(selector)+").focus()")
                            first.key('Tab')
                            check('UI08A '+kind+' keeps visible keyboard field order '+theme+' '+str(width),
                                  "document.activeElement.id==="+json.dumps('id_section' if kind=='edit' else 'id_confirmed')+" && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
                        first.evaluate('window.scrollTo(0,0)')
                        shot(first,'ui08a-'+kind+'-'+theme+'-'+str(width),full_page=True)
            viewport(first,1440)
            check('UI08A category writes never use document storage',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.document_storage_attempts.length===0 && x.document_bytes_unchanged && x.document_key_unchanged)",first)
            # UI-08B: company names are display groups over existing record IDs.
            # The native form uses unchanged API transport; no Manage/file payload.
            companies_path = f"/app/w/{info['company_workspace']}/companies/"
            companies_url = origin + companies_path
            company_detail_url = companies_url + f"records/{info['company_main']}/"
            company_alias_url = company_detail_url + 'alias/'
            company_before = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            company_invariants = first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_invariants_fingerprint)")
            first.navigate(origin+f"/app/w/{info['company_workspace']}/browse/")
            first.click('.browse-companies');first.wait("!!document.querySelector('.company-library')")
            check('UI08B Browse opens Companies with live display groups and separate attempt counts',
                  "document.querySelector('.ni[aria-current=page]').getAttribute('aria-label')==='Companies' && document.querySelectorAll('.company-record').length===4 && document.body.innerText.includes('2 included records') && document.body.innerText.includes('Fictional Acme Group') && !['PERSONAL COMPANY','ARCHIVED COMPANY','TRASH COMPANY','UNLINKED COMPANY'].some(x=>document.body.innerText.includes(x))",first)
            check('UI08B existing similarity suggestions remain advisory and metadata only',
                  "document.querySelector('.company-suggestion').textContent.includes('FICTIONAL, ACME') && document.body.innerText.includes('suggestions are advisory') && !document.querySelector('.company-page iframe,.company-page embed,.company-page input[type=file],.company-page [download]')",first)
            first.evaluate("document.querySelector('#company-search').value='acme group';true")
            first.click('.company-filters button');first.wait("document.querySelectorAll('.company-record').length===1")
            check('UI08B company search matches effective and original labels within visibility',
                  "new URLSearchParams(location.search).get('q')==='acme group' && document.querySelector('.company-record').textContent.includes('Fictional Acme')",first)
            first.evaluate("document.querySelector('.company-open').focus()")
            first.key('Enter');first.wait("!!document.querySelector('.company-detail')")
            check('UI08B keyboard opens associated attempts without inventing company identity or merging records',
                  "document.querySelectorAll('.company-record').length===2 && document.querySelectorAll('.company-original').length===2 && [...document.querySelectorAll('.company-original')].every(e=>e.textContent==='Fictional Acme') && document.querySelector('.company-back').search==='?q=acme+group'",first)
            first.click('.company-application');first.wait("!!document.querySelector('.application-detail')")
            first.click('.application-company-link');first.wait("!!document.querySelector('.company-detail')")
            check('UI08B Application Detail returns to a valid company group without implicit archive inclusion',
                  "location.href==="+json.dumps(company_detail_url)+" && !new URLSearchParams(location.search).has('archived')",first)
            first.navigate(companies_url+'?archived=1&personal=1')
            check('UI08B explicit visibility includes archived and Personal groups but excludes Trash and orphan aliases',
                  "document.querySelectorAll('.company-record').length===6 && document.body.innerText.includes('PERSONAL COMPANY DISPLAY') && document.body.innerText.includes('ARCHIVED COMPANY DISPLAY') && !document.body.innerText.includes('TRASH COMPANY DISPLAY') && !document.body.innerText.includes('UNLINKED COMPANY DISPLAY')",first)
            first.navigate(companies_url+f"records/{info['company_credential']}/")
            check('UI08B non-Application company associations offer Browse without unsupported detail routes',
                  "!document.querySelector('.company-application') && document.body.innerText.includes('Credentials') && !document.querySelector('.company-detail [href*=\"/applications/\"]')",first)
            first.navigate(companies_url+f"records/{info['company_spaced']}/alias/")
            check('UI08B unaddressable retained labels remain read only without silent trimming to another source',
                  "!!document.querySelector('.company-unavailable') && !document.querySelector('#company-alias-form') && document.body.innerText.includes('cannot address this retained label exactly')",first)
            first.navigate(company_alias_url)
            first.wait("!document.querySelector('.company-form button[value=set]').disabled")
            check('UI08B metadata navigation and alias form GETs preserve all domain state',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(company_before)+" && x.company_mutation_requests===0 && x.document_storage_attempts.length===0)",first)
            first.click('.company-form button[value=set]')
            check('UI08B no alias request occurs before explicit workspace-wide confirmation',
                  "document.activeElement.id==='id_confirmed' && document.querySelector('#id_confirmed').getAttribute('aria-invalid')==='true' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_mutation_requests===0)",first)
            first.evaluate("document.querySelector('#id_canonical').value='';true")
            first.click('#id_confirmed');first.click('.company-form button[value=set]')
            first.wait("document.querySelector('#id_canonical').getAttribute('aria-invalid')==='true'")
            check('UI08B API validation errors retain input and provide associated accessible feedback',
                  "document.querySelector('#id_canonical').value==='' && document.activeElement.id==='id_canonical' && document.querySelector('#id_canonical_errors').textContent.length>0 && document.querySelector('#id_canonical').getAttribute('aria-describedby').split(' ').every(id=>document.getElementById(id)) && !document.querySelector('.company-form button[value=set]').disabled",first)
            first.evaluate("let field=document.querySelector('#id_canonical');field.value='Fictional Browser Group';field.dispatchEvent(new Event('input',{bubbles:true}));true")
            check('UI08B correcting alias feedback never automatically resubmits or retains obsolete consent',
                  "!document.querySelector('#id_canonical').hasAttribute('aria-invalid') && !document.querySelector('#id_confirmed').checked && document.querySelector('#id_canonical_errors').textContent==='' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_mutation_requests===1)",first)
            first.click('#id_confirmed');first.click('.company-form button[value=set]');first.wait("!!document.querySelector('.company-detail')")
            check('UI08B one deliberate existing API save changes display only and preserves separate original labels',
                  "location.href==="+json.dumps(company_detail_url)+" && document.querySelector('h1').textContent==='Fictional Browser Group' && document.querySelectorAll('.company-record').length===2 && [...document.querySelectorAll('.company-original')].every(e=>e.textContent==='Fictional Acme') && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_mutation_requests===2 && x.company_invariants_fingerprint==="+json.dumps(company_invariants)+")",first)
            first.navigate(company_alias_url);first.wait("!document.querySelector('.company-form button[value=set]').disabled")
            first.evaluate("document.querySelector('#id_canonical').value='Fictional Acme';true")
            first.click('#id_confirmed');first.click('.company-form button[value=set]');first.wait("!!document.querySelector('.company-detail')")
            check('UI08B source-equals-canonical API no-op is displayed truthfully rather than claimed as alias removal',
                  "document.querySelector('h1').textContent==='Fictional Browser Group' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_mutation_requests===3)",first)
            first.navigate(company_alias_url);first.wait("!document.querySelector('.company-form button[value=remove]').disabled")
            first.click('#id_confirmed');first.click('.company-form button[value=remove]');first.wait("!!document.querySelector('.company-detail')")
            check('UI08B explicit alias removal restores original display without changing records categories documents or state',
                  "document.querySelector('h1').textContent==='Fictional Acme' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.company_mutation_requests===4 && x.company_invariants_fingerprint==="+json.dumps(company_invariants)+" && x.document_storage_attempts.length===0)",first)
            first.navigate(company_alias_url)
            ax=first.command('Accessibility.getFullAXTree')['nodes']
            check('UI08B alias fields expose accessible names',
                  json.dumps(all(any(n.get('name',{}).get('value')==name for n in ax) for name in ['Canonical display name','I reviewed this workspace-wide display change.'])),first)
            for theme in ['light','dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                for width in [1440,390,320]:
                    viewport(first,width,900)
                    for kind,target in [('library',companies_url),('detail',company_detail_url),('alias',company_alias_url)]:
                        first.navigate(target)
                        check('UI08B '+kind+' fits '+theme+' '+str(width),
                              "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.company-page input:not([type=hidden]),.company-page .btn')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                        if kind=='alias':
                            first.evaluate("document.querySelector('#id_canonical').focus()")
                            first.key('Tab')
                            check('UI08B alias confirmation has visible keyboard focus '+theme+' '+str(width),
                                  "document.activeElement.id==='id_confirmed' && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
                        first.evaluate('window.scrollTo(0,0)')
                        shot(first,'ui08b-'+kind+'-'+theme+'-'+str(width),full_page=True)
            viewport(first,1440)
            # UI-09A: the existing name-only APIs remain the sole workspace writers.
            workspace_overview = origin+'/app/workspaces/?workspace='+str(info['workspace'])
            workspace_before=first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint)")
            workspace_invariants=first.evaluate("fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.workspace_invariants_fingerprint)")
            second_location=second.evaluate('location.href')
            first.navigate(origin+f"/app/w/{info['workspace']}/pipeline/")
            first.click('#workspace-trigger');first.click('.workspace-manage-link');first.wait("!!document.querySelector('.workspace-library')")
            check('UI09A owned overview preserves explicit current workspace without revealing another owner',
                  "location.href==="+json.dumps(workspace_overview)+" && document.querySelectorAll('.workspace-record').length==="+str(info['owned_workspace_count'])+" && document.querySelector('.workspace-open[aria-current=true]').getAttribute('href')==='/app/w/"+str(info['workspace'])+"/pipeline/' && !document.body.innerText.includes('PRIVATE EXCLUDED WORKSPACE') && !document.querySelector('[href*=delete],[href*=transfer]')",first)
            check('UI09A overview and form reads do not mutate domain data or send workspace requests',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.domain_fingerprint==="+json.dumps(workspace_before)+" && x.workspace_mutation_requests===0)",first)
            first.evaluate("document.querySelector('.workspace-record[data-workspace-id=\""+str(info['second'])+"\"] .workspace-open').focus()")
            first.key('Enter');first.wait("location.pathname==='/app/w/"+str(info['second'])+"/pipeline/'")
            check('UI09A keyboard selection opens only the chosen owned workspace',
                  "document.body.innerText.includes('SECOND WORKSPACE ONLY') && !document.body.innerText.includes('Northstar Analytics')",first)
            check('UI09A selecting a workspace does not change another tab',json.dumps(second.evaluate('location.href')==second_location),first)
            first.navigate(workspace_overview);first.wait("!document.querySelector('#workspace-name-form button').disabled")
            first.click('#workspace-name-form button')
            check('UI09A confirmation is accessible and prevents any passive create request',
                  "document.activeElement.id==='id_confirmed' && document.querySelector('#id_confirmed').getAttribute('aria-invalid')==='true' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.workspace_mutation_requests===0)",first)
            first.click('#id_confirmed');first.click('#workspace-name-form button');first.wait("document.querySelector('#id_name').getAttribute('aria-invalid')==='true'")
            check('UI09A blank names use real server validation with associated errors and field focus',
                  "document.activeElement.id==='id_name' && document.querySelector('#id_name').getAttribute('aria-describedby').includes('id_name_errors') && !!document.querySelector('#id_name_errors').textContent && document.querySelector('#workspace-name-status').getAttribute('role')==='alert'",first)
            first.evaluate("document.querySelector('#id_name').value='Fictional browser workspace';document.querySelector('#id_name').dispatchEvent(new Event('input',{bubbles:true}));true")
            check('UI09A correcting a name clears obsolete feedback and consent without automatic submission',
                  "!document.querySelector('#id_name').hasAttribute('aria-invalid') && !document.querySelector('#id_confirmed').checked && document.querySelector('#id_name_errors').textContent==='' && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.workspace_mutation_requests===1)",first)
            first.click('#id_confirmed');first.evaluate("document.querySelector('#workspace-name-form button').focus()");first.key('Enter')
            first.wait("/^\\/app\\/w\\/[1-9]\\d*\\/pipeline\\/$/.test(location.pathname)")
            new_workspace=first.evaluate("Number(location.pathname.split('/')[3])")
            check('UI09A successful creation opens the returned owned workspace and retains an empty pipeline',
                  "document.querySelector('#workspace-trigger').textContent.includes('Fictional browser workspace') && !document.body.innerText.includes('Northstar Analytics') && fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.workspace_mutation_requests===2 && x.workspace_invariants_fingerprint==="+json.dumps(workspace_invariants)+")",first)
            first.navigate(workspace_overview);first.wait("!document.querySelector('#workspace-name-form button').disabled")
            first.evaluate("document.querySelector('#id_name').value='Fictional browser workspace';document.querySelector('#id_name').dispatchEvent(new Event('input',{bubbles:true}));true")
            first.click('#id_confirmed');first.click('#workspace-name-form button');first.wait("/^\\/app\\/w\\/[1-9]\\d*\\/pipeline\\/$/.test(location.pathname)")
            duplicate_workspace=first.evaluate("Number(location.pathname.split('/')[3])")
            check('UI09A deliberate duplicate names create separate stable workspace IDs',json.dumps(new_workspace!=duplicate_workspace),first)
            workspace_rename=origin+f'/app/workspaces/{new_workspace}/rename/?workspace='+str(info['workspace'])
            first.navigate(workspace_rename);first.wait("!document.querySelector('#workspace-name-form button').disabled")
            check('UI09A rename distinguishes the target from the retained selection and discloses last-write behavior',
                  "document.querySelector('#id_name').value==='Fictional browser workspace' && document.body.innerText.includes('saving replaces its current name') && document.querySelector('.workspace-review').getAttribute('href')==="+json.dumps('/app/workspaces/?workspace='+str(info['workspace'])),first)
            first.evaluate("document.querySelector('#id_name').value='Renamed browser workspace';document.querySelector('#id_name').dispatchEvent(new Event('input',{bubbles:true}));true")
            first.click('#id_confirmed');first.click('#workspace-name-form button');first.wait("location.href==="+json.dumps(workspace_overview))
            check('UI09A successful rename preserves original selection and does not rename the same-name workspace',
                  "document.querySelector('.workspace-record[data-workspace-id=\""+str(new_workspace)+"\"] h2').textContent==='Renamed browser workspace' && document.querySelector('.workspace-record[data-workspace-id=\""+str(duplicate_workspace)+"\"] h2').textContent==='Fictional browser workspace' && document.querySelector('.workspace-open[aria-current=true]').getAttribute('href')==='/app/w/"+str(info['workspace'])+"/pipeline/'",first)
            check('UI09A four explicit API attempts change only workspace rows, never child data or storage',
                  "fetch('/__fixture/state/').then(r=>r.json()).then(x=>x.workspace_mutation_requests===4 && x.workspace_invariants_fingerprint==="+json.dumps(workspace_invariants)+" && x.document_storage_attempts.length===0)",first)
            check('UI09A workspace name and confirmation have accessible names',json.dumps(
                any(n.get('role',{}).get('value')=='textbox' and n.get('name',{}).get('value')=='Workspace name' for n in first.command('Accessibility.getFullAXTree')['nodes']) and
                any(n.get('role',{}).get('value')=='checkbox' and n.get('name',{}).get('value')=='I reviewed this workspace change.' for n in first.command('Accessibility.getFullAXTree')['nodes'])),first)
            for theme in ['light','dark']:
                first.click('#account-trigger');first.click('[data-theme-set='+theme+']');first.key('Escape')
                for width in [1440,390,320]:
                    viewport(first,width,900)
                    for kind,target in [('library',workspace_overview),('rename',workspace_rename)]:
                        first.navigate(target)
                        check('UI09A '+kind+' fits '+theme+' '+str(width),
                              "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.workspace-page input:not([type=hidden]),.workspace-page .btn')].every(e=>e.getBoundingClientRect().right<=innerWidth)",first)
                        first.evaluate("document.querySelector('#id_name').focus()");first.key('Tab')
                        check('UI09A '+kind+' keeps visible keyboard confirmation '+theme+' '+str(width),
                              "document.activeElement.id==='id_confirmed' && getComputedStyle(document.activeElement).outlineStyle!=='none'",first)
                        first.evaluate('window.scrollTo(0,0)');shot(first,'ui09a-'+kind+'-'+theme+'-'+str(width),full_page=True)
            viewport(first,1440)
            first.navigate(url)  # Restore the original workspace for the account-menu regression below.

            profile_url = origin + f"/app/account/profile/?workspace={info['workspace']}"
            preferences_url = origin + f"/app/account/preferences/?workspace={info['workspace']}"
            viewport(first, 1440)
            first.evaluate("document.querySelector('#account-trigger').focus()")
            first.key("Enter")
            first.wait("document.activeElement.matches('#account-panel a[href*=\"/profile/\"]')")
            first.key("Enter")
            first.wait("document.readyState==='complete' && location.pathname==='/app/account/profile/'")
            check("Keyboard account-menu link opens own read-only profile with workspace context",
                  "document.querySelector('h1').textContent==='My profile' && document.querySelector('dl').textContent.includes('demo@example.test') && document.querySelector('dl').textContent.includes('ui01-demo') && new URLSearchParams(location.search).get('workspace')===" + json.dumps(str(info['workspace'])), first)
            check("Profile excludes other accounts and editing capabilities",
                  "!document.body.innerText.includes('PRIVATE EXCLUDED') && !document.querySelector('input[name=email],input[name=password],input[type=text]') && document.querySelectorAll('form').length===1", first)
            first.click('#account-trigger')
            first.click('[data-theme-set="light"]')
            first.key('Escape')
            shot(first, 'ui03-desktop-profile-light', required='innerWidth===1440 && innerHeight===1000')
            first.click('#account-trigger')
            first.click('#account-panel a[href*="/preferences/"]')
            first.wait("document.readyState==='complete' && location.pathname==='/app/account/preferences/'")
            check("Preferences names browser-local theme choices and current page",
                  "document.querySelector('.tog [aria-current=page]').textContent==='Preferences' && document.querySelectorAll('input[name=page-theme]').length===3 && document.body.innerText.includes('saved in this browser')", first)
            for theme in ('dark', 'light', 'system'):
                first.click(f'input[name=page-theme][value={theme}]')
                check('Preferences applies and synchronizes ' + theme + ' controls',
                      "document.documentElement.dataset.themePreference===" + json.dumps(theme) + " && [...document.querySelectorAll('[data-theme-set=" + theme + "]')].every(e=>e.checked)", first)
                first.navigate(preferences_url)
                check('Preferences persists ' + theme + ' across reload',
                      "document.querySelector('input[name=page-theme][value=" + theme + "]').checked && localStorage.getItem('jth-theme')===" + json.dumps(theme), first)
            first.command('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
            first.wait("document.documentElement.dataset.theme==='light'")
            first.command('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
            first.wait("document.documentElement.dataset.theme==='dark'")
            check('Preferences System follows live device appearance', "document.querySelector('input[name=page-theme][value=system]').checked", first)
            second.wait("document.documentElement.dataset.themePreference==='system'")
            check('Preferences updates another tab without changing its workspace', "document.body.innerText.includes('SECOND WORKSPACE ONLY')", second)
            first.command('Page.bringToFront')
            first.wait("document.documentElement.hasAttribute('data-private-ready')")
            first.evaluate("document.querySelector('input[name=page-theme][value=system]').focus()")
            first.key('ArrowRight')
            check('Preferences radio choices support keyboard arrows', "document.querySelector('input[name=page-theme][value=light]').checked && document.documentElement.dataset.theme==='light'", first)
            shot(first, 'ui03-desktop-preferences-light', required='innerWidth===1440 && innerHeight===1000')
            first.click('input[name=page-theme][value=dark]')
            shot(first, 'ui03-desktop-preferences-dark', required='innerWidth===1440 && innerHeight===1000')
            first.navigate(profile_url)
            shot(first, 'ui03-desktop-profile-dark', required='innerWidth===1440 && innerHeight===1000')
            viewport(first, 390, 844)
            for page, target in [('profile', profile_url), ('preferences', preferences_url)]:
                first.navigate(target)
                check('Mobile ' + page + ' has no horizontal overflow', "document.documentElement.scrollWidth<=innerWidth", first)
                shot(first, 'ui03-mobile-' + page + '-dark')
            first.click('input[name=page-theme][value=light]')
            shot(first, 'ui03-mobile-preferences-light')
            first.navigate(profile_url)
            shot(first, 'ui03-mobile-profile-light')
            first.click('#mobile-nav-toggle')
            check('Account pages reuse the accessible mobile drawer', "document.querySelector('#app-main').inert && document.querySelector('#app-sidebar').getAttribute('aria-modal')==='true'", first)
            first.key('Escape')
            check('Account drawer Escape restores header focus', "document.activeElement.id==='mobile-nav-toggle' && !document.querySelector('#app-main').inert", first)
            first.click('#account-trigger')
            first.key('Escape')
            check('Account page menu Escape restores avatar focus', "document.activeElement.id==='account-trigger' && !document.querySelector('.account-disclosure').open", first)
            check('Account pages reject authenticated writes using valid CSRF',
                  "(async()=>{let c=await(await fetch('/api/auth/csrf')).json();for(let p of ['/app/account/profile/','/app/account/preferences/']){let r=await fetch(p,{method:'POST',headers:{'X-CSRFToken':c.csrfToken,'Content-Type':'application/json'},body:JSON.stringify({email:'changed@example.test',theme:'dark'})});if(r.status!==405)return false}return(await(await fetch('/api/auth/me')).json()).username==='ui01-demo'})()", first)
            check('Foreign workspace is refused on both account pages',
                  "Promise.all(['/app/account/profile/','/app/account/preferences/'].map(p=>fetch(p+'?workspace=" + str(info['private']) + "').then(r=>r.status===404))).then(x=>x.every(Boolean))", first)
            first.navigate(url)
            check('Returning from account pages preserves existing Pipeline functionality', "!!document.querySelector('.split') && document.body.innerText.includes('Northstar Analytics') && !!document.querySelector('form[action$=\"/follow-up/\"]')", first)

            restricted = tab()
            viewport(restricted, 1440)
            restricted.command("Page.addScriptToEvaluateOnNewDocument", {"source": "Storage.prototype.getItem=function(){throw new Error('fixture storage blocked')};Storage.prototype.setItem=function(){throw new Error('fixture storage blocked')}"})
            restricted.navigate(url)
            restricted.click("#account-trigger")
            restricted.click('[data-theme-set="light"]')
            check("Shell works when browser storage is unavailable", "document.documentElement.dataset.theme==='light' && document.querySelector('.account-disclosure').open", restricted)
            restricted.navigate(preferences_url)
            restricted.click('input[name=page-theme][value=dark]')
            check('Preferences remains usable when browser storage is unavailable', "document.documentElement.dataset.theme==='dark' && document.querySelector('input[name=page-theme][value=dark]').checked", restricted)
            no_script = tab()
            viewport(no_script, 1440)
            no_script.command("Emulation.setScriptExecutionDisabled", {"value": True})
            no_script.navigate(url)
            check("Private shell fails closed without JavaScript", "getComputedStyle(document.querySelector('.shell')).display==='none' && document.querySelector('#private-history-status').innerText.includes('Enable JavaScript')", no_script, concealed=True)
            no_script.navigate(preferences_url)
            check('Preferences honestly explains JavaScript requirement without a write action', "document.body.innerText.includes('Enable JavaScript') && getComputedStyle(document.querySelector('.shell')).display==='none' && document.querySelectorAll('form').length===1", no_script, concealed=True)
            no_script.navigate(detail_url)
            check('UI04A detail retains default private concealment without JavaScript',
                  "getComputedStyle(document.querySelector('.shell')).display==='none' && !!document.querySelector('#private-history-status')", no_script, concealed=True)

            check("Sign out without CSRF is still rejected", "fetch('/app/sign-out/',{method:'POST'}).then(r=>r.status===403)", first)
            first.click("#account-trigger")
            first.click(".sign-out")
            first.wait("location.pathname==='/' && document.body.innerText.includes('signed-out fixture')")
            check("Existing account sign-out ends the session", "fetch('/app/').then(r=>r.url.endsWith('/?next=/app/'))", first)
            check('Anonymous account requests redirect to existing sign-in', "Promise.all(['/app/account/profile/','/app/account/preferences/'].map(p=>fetch(p).then(r=>new URL(r.url).pathname==='/'))).then(x=>x.every(Boolean))", first)
            check('UI04A anonymous detail requests redirect before exposing the record',
                  "fetch(" + json.dumps(detail_url) + ").then(r=>new URL(r.url).pathname==='/')", first)
            check('UI07A anonymous document pages redirect before exposing metadata',
                  "Promise.all(["+json.dumps(documents_path)+","+json.dumps(document_detail_path)+"].map(p=>fetch(p).then(r=>new URL(r.url).pathname==='/'))).then(x=>x.every(Boolean))",first)
            check('UI04B anonymous creation page redirects to existing authentication',
                  "fetch(" + json.dumps(create_url) + ").then(r=>new URL(r.url).pathname==='/')", first)
            check('UI04C2 anonymous edit page redirects without exposing records',
                  "fetch("+json.dumps(edit_url)+").then(r=>new URL(r.url).pathname==='/')",first)
            check('UI05A anonymous attention requests redirect before exposing data',
                  "fetch("+json.dumps(attention_url)+").then(r=>new URL(r.url).pathname==='/')",first)
            login(first, "ui01-empty")
            first.navigate(origin + "/app/")
            check("No-workspace page renders shell without creating data", "document.body.innerText.includes('No tracker yet') && document.querySelectorAll('#workspace-panel nav a').length===0 && document.querySelectorAll('#workspace-panel a').length===1 && document.querySelector('.workspace-manage-link').getAttribute('href')==='/app/workspaces/' && !document.querySelector('a[href*=\"/app/w/\"]')", first)
            shot(first, "mobile-no-workspace")
            first.navigate(origin+'/app/workspaces/')
            check('UI09A users without workspaces have native empty-state creation without implicit creation',
                  "!!document.querySelector('.workspace-empty') && document.querySelectorAll('.workspace-record').length===0 && !document.querySelector('a[href*=\"/app/w/\"]') && document.body.innerText.includes('No workspaces yet')",first)
            first.navigate(origin + '/app/account/profile/')
            check('Account pages work for users without a workspace', "document.querySelector('dl').textContent.includes('ui01-empty') && !document.querySelector('a[href*=\"/app/w/\"]')", first)
            login(first, 'ui01-private')
            first.navigate(origin + '/app/account/profile/')
            check('Changing account does not expose previous identity or workspaces', "document.querySelector('dl').textContent.includes('ui01-private') && !document.body.innerText.includes('demo@example.test') && !document.body.innerText.includes('2026 Job Search')", first)

            mfa_origin, mfa_info = start_fixture('fixture-mfa', ('--mfa-required',))
            guarded = tab()
            viewport(guarded, 1440)
            guarded.navigate(mfa_origin + '/')

            def mfa_post(path, body):
                return guarded.evaluate("(async()=>{let c=await(await fetch('/api/auth/csrf')).json();let r=await fetch(" + json.dumps(path) + ",{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify(" + json.dumps(body) + ")});return {status:r.status,body:r.status===204?null:await r.json()}})()")

            pending = mfa_post('/api/auth/login', {'username': mfa_info['mfa_user'], 'password': 'disposable-ui01-password'})
            check('Existing second-factor flow leaves account pages inaccessible',
                  json.dumps(pending['status'] == 200 and pending['body'].get('mfa_required') is True) + " && Promise.all(['/app/account/profile/','/app/account/preferences/'].map(p=>fetch(p).then(r=>new URL(r.url).pathname==='/'))).then(x=>x.every(Boolean))", guarded)
            check('UI04A pending MFA cannot read an owned detail page',
                  "fetch(" + json.dumps(mfa_info['mfa_detail_path']) + ").then(r=>new URL(r.url).pathname==='/')", guarded)
            check('UI07A pending MFA cannot read owned document metadata',
                  "Promise.all(["+json.dumps(mfa_info['mfa_document_path'])+","+json.dumps(mfa_info['mfa_document_path'].rsplit('/',2)[0]+'/')+"].map(p=>fetch(p).then(r=>new URL(r.url).pathname==='/'))).then(x=>x.every(Boolean))",guarded)
            check('UI04B pending MFA cannot reach the creation form',
                  "fetch(" + json.dumps(urlsplit(mfa_info['mfa_detail_path']).path.rsplit('/', 2)[0] + '/new/') + ").then(r=>new URL(r.url).pathname==='/')", guarded)
            check('UI04C2 pending MFA cannot read or submit an edit form',
                  "(async()=>{const c=await(await fetch('/api/auth/csrf')).json();const rs=await Promise.all([fetch("+json.dumps(mfa_info['mfa_detail_path']+'edit/')+"),fetch("+json.dumps(mfa_info['mfa_detail_path']+'edit/')+",{method:'POST',headers:{'X-CSRFToken':c.csrfToken},body:new URLSearchParams({expected_revision:'0',notes:'Must not write'})})]);return rs.every(r=>new URL(r.url).pathname==='/')})()",guarded)
            check('UI05A pending MFA cannot read its owned queue',
                  "fetch("+json.dumps(mfa_info['mfa_detail_path'].split('/applications/')[0]+'/attention/')+").then(r=>new URL(r.url).pathname==='/')",guarded)
            check('UI06B pending MFA cannot read owned Browse metadata',
                  "fetch("+json.dumps(mfa_info['mfa_detail_path'].split('/applications/')[0]+'/browse/')+").then(r=>new URL(r.url).pathname==='/')",guarded)
            verified = mfa_post('/api/auth/mfa/verify', {'code': mfa_info['recovery_code']})
            check('Existing MFA completion admits account pages',
                  json.dumps(verified['status'] == 200) + " && Promise.all(['/app/account/profile/','/app/account/preferences/'].map(p=>fetch(p).then(r=>r.status===200&&new URL(r.url).pathname===p))).then(x=>x.every(Boolean))", guarded)
            check('UI04A verified session can read its owned detail page',
                  "fetch(" + json.dumps(mfa_info['mfa_detail_path']) + ").then(async r=>r.status===200&&(await r.text()).includes('VERIFIED DETAIL ONLY'))", guarded)
            check('UI07A verified MFA admits only owned document metadata',
                  "fetch("+json.dumps(mfa_info['mfa_document_path'])+").then(async r=>r.status===200&&(await r.text()).includes('VERIFIED DOCUMENT ONLY'))",guarded)
            check('UI05A verified session can read its owned attention page',
                  "fetch("+json.dumps(mfa_info['mfa_detail_path'].split('/applications/')[0]+'/attention/')+").then(async r=>r.status===200&&(await r.text()).includes('Follow-ups &amp; attention'))",guarded)
            check('UI06B verified session can read its owned Browse page',
                  "fetch("+json.dumps(mfa_info['mfa_detail_path'].split('/applications/')[0]+'/browse/')+").then(async r=>r.status===200&&(await r.text()).includes('VERIFIED DETAIL ONLY'))",guarded)
            mfa_post('/api/auth/logout', {})
            enrollment = mfa_post('/api/auth/login', {'username': 'ui01-demo', 'password': 'disposable-ui01-password'})
            check('Enrollment-required session cannot read account pages',
                  json.dumps(enrollment['status'] == 200 and enrollment['body'].get('mfa_enrollment_required') is True) + " && Promise.all(['/app/account/profile/','/app/account/preferences/'].map(p=>fetch(p).then(r=>new URL(r.url).pathname==='/'))).then(x=>x.every(Boolean))", guarded)
            check('UI04A enrollment-required session cannot read application details',
                  "fetch(" + json.dumps(urlsplit(detail_url).path) + ").then(r=>new URL(r.url).pathname==='/')", guarded)
            check('UI05A enrollment-required session cannot read attention data',
                  "fetch("+json.dumps(f"/app/w/{mfa_info['attention_workspace']}/attention/")+").then(r=>new URL(r.url).pathname==='/')",guarded)
            check('UI06B enrollment required cannot read Browse metadata',
                  "fetch("+json.dumps(f"/app/w/{mfa_info['browse_workspace']}/browse/")+").then(r=>new URL(r.url).pathname==='/')",guarded)
            # A separate, temporary browser profile exercises genuine browser zoom,
            # rather than substituting pinch scaling or a narrow viewport.
            zoom_profile = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='jth-ui04a-zoom-')))
            (zoom_profile / 'Default').mkdir()
            (zoom_profile / 'Default' / 'Preferences').write_text(json.dumps({
                'partition': {'default_zoom_level': {'x': math.log(2) / math.log(1.2)}}}))
            zoom_log = open(artifacts / 'ui04a-zoom-chrome.log', 'wb')
            handles.append(zoom_log)
            zoom_chrome = subprocess.Popen([
                args.chrome, '--headless=new', '--disable-gpu', '--no-first-run',
                '--no-default-browser-check', '--disable-background-networking', '--disable-sync',
                '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
                '--remote-debugging-port=0', '--user-data-dir=' + str(zoom_profile), 'about:blank'],
                stdout=zoom_log, stderr=zoom_log)
            processes.append(zoom_chrome)
            def stop_zoom_chrome():
                zoom_chrome.terminate()
                try:
                    zoom_chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    zoom_chrome.kill()
                    zoom_chrome.wait()
            cleanup.callback(stop_zoom_chrome)
            deadline = time.monotonic() + 15
            while not (zoom_profile / 'DevToolsActivePort').exists():
                if zoom_chrome.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('Isolated zoom browser startup failed')
                time.sleep(.05)
            zoom_port = int((zoom_profile / 'DevToolsActivePort').read_text().splitlines()[0])
            zoomed = tab(zoom_port)
            login(zoomed)
            zoomed.navigate(detail_url)
            zoom_measurements = []
            for width in [1440, 780, 640]:
                zoomed.command('Emulation.setDeviceMetricsOverride', {
                    'width': width, 'height': 1688, 'deviceScaleFactor': 1, 'mobile': False})
                zoomed.evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
                measured = zoomed.evaluate("({innerWidth, dpr:devicePixelRatio, scale:visualViewport.scale, scrollWidth:document.documentElement.scrollWidth})")
                zoom_measurements.append(measured)
                check('UI04A actual 200% browser zoom is measured at width ' + str(width),
                      json.dumps(measured['dpr'] == 2 and measured['scale'] == 1
                                 and abs(measured['innerWidth'] - width/2) <= 1), zoomed)
                check('UI04A zoomed content stays inside the viewport at width ' + str(width),
                      json.dumps(measured['scrollWidth'] <= measured['innerWidth']), zoomed)
                zoomed.evaluate("document.querySelector('.detail-back').focus()")
                zoomed.key('Tab')
                check('UI04A zoom retains keyboard access to result navigation at width ' + str(width),
                      "document.activeElement.textContent==='List results'", zoomed)
                shot(zoomed, 'ui04a-zoom200-' + str(width))
                zoomed.navigate(create_url)
                check('UI04B creation form fits at measured 200% zoom at width ' + str(width),
                      "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.creation-form')", zoomed)
                zoomed.evaluate("document.querySelector('#id_company').focus()")
                zoomed.key('Tab')
                check('UI04B zoom preserves keyboard field order at width ' + str(width),
                      "document.activeElement.id==='id_role_label'", zoomed)
                shot(zoomed, 'ui04b-zoom200-' + str(width), full_page=True)
                zoomed.navigate(edit_url)
                check('UI04C2 editing fits measured 200% zoom at width '+str(width),
                      "devicePixelRatio===2&&document.documentElement.scrollWidth<=innerWidth&&!!document.querySelector('.edit-form')",zoomed)
                zoomed.evaluate("document.querySelector('#id_notes').focus()")
                zoomed.key('Tab')
                check('UI04C2 zoom preserves keyboard field order at width '+str(width),
                      "document.activeElement.id==='id_next_action'",zoomed)
                shot(zoomed,'ui04c2-zoom200-'+str(width),full_page=True)
                zoomed.navigate(attention_url)
                check('UI05A attention fits measured 200% zoom at width '+str(width),
                      "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.attention-page')",zoomed)
                zoomed.evaluate("document.querySelector('#search-input').focus()")
                zoomed.key('Tab')
                check('UI05A attention preserves keyboard access at 200% width '+str(width),
                      "document.activeElement.id==='attention-reason'",zoomed)
                shot(zoomed,'ui05a-zoom200-'+str(width),full_page=True)
                zoomed.navigate(browse_url)
                check('UI06B Browse fits measured actual 200% zoom at width '+str(width),
                      "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.browse-page')",zoomed)
                zoomed.evaluate("document.querySelector('[name=archived]').focus()")
                zoomed.key('Tab')
                check('UI06B zoom preserves keyboard filter order at width '+str(width),
                      "document.activeElement.name==='personal' && getComputedStyle(document.activeElement).outlineStyle!=='none'",zoomed)
                shot(zoomed,'ui06b-zoom200-'+str(width))
                zoomed.navigate(documents_url)
                check('UI07A library fits measured actual 200% zoom at width '+str(width),
                      "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.document-filters')",zoomed)
                zoomed.evaluate("document.querySelector('#document-search').focus()")
                zoomed.key('Tab')
                check('UI07A zoom preserves classification keyboard access at width '+str(width),
                      "document.activeElement.id==='document-type'",zoomed)
                shot(zoomed,'ui07a-library-zoom200-'+str(width),full_page=True)
                zoomed.navigate(document_detail_url)
                check('UI07A metadata detail fits measured actual 200% zoom at width '+str(width),
                      "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.document-facts')",zoomed)
                shot(zoomed,'ui07a-detail-zoom200-'+str(width),full_page=True)
                for kind, target in [('rename',rename_url),('classification',classification_url)]:
                    zoomed.navigate(target)
                    check('UI07B2 '+kind+' fits measured actual 200% zoom at width '+str(width),
                          "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && document.querySelector('.document-form').getBoundingClientRect().right<=innerWidth",zoomed)
                    zoomed.evaluate("document.querySelector('.document-form input:not([type=hidden]),.document-form select').focus()")
                    zoomed.key('Tab')
                    check('UI07B2 '+kind+' zoom retains visible keyboard save at width '+str(width),
                          "document.activeElement.matches('.document-form button[type=submit]') && getComputedStyle(document.activeElement).outlineStyle!=='none'",zoomed)
                    zoomed.evaluate('window.scrollTo(0,0)')
                    shot(zoomed,'ui07b2-'+kind+'-zoom200-'+str(width),full_page=True)
                for kind,target in [('library',categories_url),('edit',category_edit_url),('membership',category_member_url)]:
                    zoomed.navigate(target)
                    check('UI08A '+kind+' fits measured actual 200% zoom at width '+str(width),
                          "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.category-page')",zoomed)
                    if kind!='library':
                        zoomed.evaluate("document.querySelector("+json.dumps('#id_name' if kind=='edit' else '#id_category_id')+").focus()")
                        zoomed.key('Tab')
                        check('UI08A '+kind+' zoom retains keyboard access at width '+str(width),
                              "document.activeElement.id==="+json.dumps('id_section' if kind=='edit' else 'id_confirmed'),zoomed)
                    zoomed.evaluate('window.scrollTo(0,0)')
                    shot(zoomed,'ui08a-'+kind+'-zoom200-'+str(width),full_page=True)
                for kind,target in [('library',companies_url),('detail',company_detail_url),('alias',company_alias_url)]:
                    zoomed.navigate(target)
                    check('UI08B '+kind+' fits measured actual 200% zoom at width '+str(width),
                          "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.company-page')",zoomed)
                    if kind=='alias':
                        zoomed.evaluate("document.querySelector('#id_canonical').focus()")
                        zoomed.key('Tab')
                        check('UI08B alias keeps keyboard access at 200% width '+str(width),
                              "document.activeElement.id==='id_confirmed'",zoomed)
                    zoomed.evaluate('window.scrollTo(0,0)')
                    shot(zoomed,'ui08b-'+kind+'-zoom200-'+str(width),full_page=True)
                for kind,target in [('library',workspace_overview),('rename',workspace_rename)]:
                    zoomed.navigate(target)
                    check('UI09A '+kind+' fits measured actual 200% zoom at width '+str(width),
                          "devicePixelRatio===2 && document.documentElement.scrollWidth<=innerWidth && !!document.querySelector('.workspace-page')",zoomed)
                    zoomed.evaluate("document.querySelector('#id_name').focus()");zoomed.key('Tab')
                    check('UI09A '+kind+' keeps keyboard confirmation at 200% width '+str(width),
                          "document.activeElement.id==='id_confirmed'",zoomed)
                    zoomed.evaluate('window.scrollTo(0,0)');shot(zoomed,'ui09a-'+kind+'-zoom200-'+str(width),full_page=True)
                zoomed.navigate(detail_url)
            (artifacts / 'ui04a-zoom-measurements.json').write_text(json.dumps(zoom_measurements, indent=2))

            check("No uncaught JavaScript errors in enhanced fixture tabs", json.dumps(not any(b.exceptions for b in browsers)), first)
            print(f"TOTAL {len(results)} PASS {sum(r['passed'] for r in results)}", flush=True)
    finally:
        for browser in browsers:
            browser.sock.close()
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for handle in handles:
            handle.close()
        (artifacts / "results.json").write_text(json.dumps(results, indent=2))
        (artifacts / "browser-exceptions.json").write_text(json.dumps([b.exceptions for b in browsers], indent=2))


if __name__ == "__main__":
    main()
