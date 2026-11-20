"""Real Chromium password/TOTP checks and secret-free synthetic screenshots.

No new packages. All fixture data/profiles are disposable; retained artifacts live
outside the repository. Existing production APIs, transport and views are exercised.
"""
import argparse
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request

from run_template_uiux import CDP

ROOT = Path(__file__).resolve().parents[2]


def privacy_matrix(chrome_path):
    """Actual navigation + rendered-frame regressions; all fixtures are disposable."""
    import struct
    import zlib
    artifacts = Path(tempfile.mkdtemp(prefix='jth-private-history-'))
    print('PRIVACY_ARTIFACTS ' + str(artifacts), flush=True)
    results, processes, handles, tabs = [], [], [], []
    hook = r'''(()=>{
      const interval=window.setInterval;window.setInterval=(fn,ms,...args)=>{if(ms===15000)window.__privacyPoll=fn;return interval(fn,ms,...args);};
      window.__privacyDocument=String(Math.random());window.__privacyEvents=[];
      const visible=()=>{const e=document.getElementById('privacy-pixel-canary');return !!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';};
      window.__privatePixels=visible;
      addEventListener('pageshow',e=>{window.__privacyEvents.push({event:'pageshow',persisted:e.persisted,private:visible()});});
      addEventListener('pagehide',e=>{queueMicrotask(()=>window.__privacyEvents.push({event:'pagehide',persisted:e.persisted,private:visible()}));});
      const install=()=>{if(!document.body||document.getElementById('privacy-pixel-canary'))return;
        if(!/PRIVATE PRIVACY|SYNTHETIC AUTH PIPELINE/.test(document.body.textContent))return;
        const e=document.createElement('div');e.id='privacy-pixel-canary';e.textContent='SYNTHETIC PRIVATE PIXEL';
        e.style.cssText='position:fixed;left:300px;top:100px;width:120px;height:60px;background:rgb(255,0,255);color:black;z-index:2147483647';document.body.append(e);};
      addEventListener('DOMContentLoaded',()=>{install();new MutationObserver(install).observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['data-private-ready']});});
    })()'''
    def png_private(data):
        raw = base64.b64decode(data)
        pos, compressed = 8, bytearray()
        while pos < len(raw):
            length = struct.unpack('!I', raw[pos:pos+4])[0]
            kind, chunk = raw[pos+4:pos+8], raw[pos+8:pos+8+length]
            if kind == b'IHDR':
                width, height, depth, color, _, _, interlace = struct.unpack('!IIBBBBB', chunk)
                assert depth == 8 and color in (2, 6) and interlace == 0
            elif kind == b'IDAT':
                compressed.extend(chunk)
            pos += length + 12
        pixels = zlib.decompress(compressed)
        bpp, offset, count = (3 if color == 2 else 4), 0, 0
        stride = width * bpp
        previous = bytearray(stride)
        for _ in range(height):
            filter_kind = pixels[offset]
            row = bytearray(pixels[offset+1:offset+1+stride]);offset += stride + 1
            for x in range(stride):
                a, b = row[x-bpp] if x >= bpp else 0, previous[x]
                c = previous[x-bpp] if x >= bpp else 0
                if filter_kind == 1: row[x] = (row[x] + a) & 255
                elif filter_kind == 2: row[x] = (row[x] + b) & 255
                elif filter_kind == 3: row[x] = (row[x] + (a+b)//2) & 255
                elif filter_kind == 4:
                    p = a+b-c;distances = (abs(p-a), abs(p-b), abs(p-c))
                    row[x] = (row[x] + (a if distances[0] <= min(distances[1:]) else b if distances[1] <= distances[2] else c)) & 255
                elif filter_kind != 0: raise AssertionError('Unexpected PNG filter')
            count += sum(row[x] > 245 and row[x+1] < 10 and row[x+2] > 245 for x in range(0,stride,bpp))
            previous = row
        return count
    def check(name, condition):
        results.append({'name': name, 'passed': bool(condition)})
        print(('PASS ' if condition else 'FAIL ') + name, flush=True)
        (artifacts/'results.json').write_text(json.dumps(results, indent=2))
        if not condition: raise AssertionError(name)
    def launch(command, name):
        handle = open(artifacts/(name+'.log'),'wb');handles.append(handle)
        process = subprocess.Popen(command,cwd=ROOT,env={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'PYTHONDONTWRITEBYTECODE':'1'},stdout=handle,stderr=handle)
        processes.append(process);return process
    try:
        server = launch([sys.executable,'-B',str(ROOT/'tests/frontend/serve_auth_templates.py')],'fixture')
        for _ in range(600):
            lines = (artifacts/'fixture.log').read_text().splitlines()
            ready = next((line[6:] for line in lines if line.startswith('READY ')),None)
            if ready: break
            if server.poll() is not None: raise RuntimeError('Privacy fixture failed')
            time.sleep(.05)
        origin = json.loads(ready)['origin']
        info = json.load(urllib.request.urlopen(origin+'/__fixture/info/'))
        with tempfile.TemporaryDirectory(prefix='jth-private-profile-') as profile:
            chrome = launch([chrome_path,'--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-sync','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],'chrome')
            portfile = Path(profile)/'DevToolsActivePort'
            for _ in range(400):
                if portfile.exists(): break
                time.sleep(.05)
            port = int(portfile.read_text().splitlines()[0])
            def tab():
                target = json.load(urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank',method='PUT')))
                b = CDP(target['webSocketDebuggerUrl']);tabs.append(b)
                b.command('Page.enable');b.command('Runtime.enable');b.command('Network.enable')
                b.command('Page.addScriptToEvaluateOnNewDocument',{'source':hook})
                b.command('Emulation.setDeviceMetricsOverride',{'width':900,'height':650,'deviceScaleFactor':1,'mobile':False})
                b.navigate(origin+'/__fixture/public/');return b
            browser, control_tab = tab(), tab()
            def control(data):
                return control_tab.evaluate("fetch('/__fixture/control/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify("+json.dumps(data)+")}).then(r=>r.status)")
            def login(label='a'):
                control({'mfa_required':False,'privacy_fault':{}})
                status = control_tab.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();return (await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify({username:"+json.dumps(info['privacy_users'][label])+",password:"+json.dumps(info['password'])+"})})).status})()")
                assert status == 200
            def logout():
                return control_tab.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();return (await fetch('/api/auth/logout',{method:'POST',headers:{'X-CSRFToken':c.csrfToken}})).status})()")
            def load(path):
                browser.navigate(origin+path)
                browser.wait("!!document.getElementById('privacy-pixel-canary')")
                browser.wait("!document.querySelector('script[data-private-actor]')||document.documentElement.hasAttribute('data-private-ready')")
            def start_frames():
                browser.frames.clear();browser.capture_frames=True
                browser.command('Page.startScreencast',{'format':'png','everyNthFrame':1,'maxWidth':900,'maxHeight':650})
            def end_frames(name):
                # A traversal between identical public displays need not paint a
                # new screencast frame. Also inspect the actual final compositor image.
                browser.frames.append(browser.command('Page.captureScreenshot',{'format':'png'}))
                browser.command('Page.stopScreencast');browser.capture_frames=False
                samples=[]
                for i,frame in enumerate(browser.frames):
                    count=png_private(frame['data']);samples.append({'frame':i,'private_pixels':count,'source':'screencast' if 'metadata' in frame else 'captureScreenshot'})
                    if i<3 or count: (artifacts/(name+'-'+str(i)+'.png')).write_bytes(base64.b64decode(frame['data']))
                (artifacts/(name+'-frames.json')).write_text(json.dumps(samples,indent=2))
                check(name+' recorded rendered frames', bool(samples) and
                      (name=='repeat-forward' or any('metadata' in frame for frame in browser.frames)))
                check(name+' has no private pixels in any captured frame', all(row['private_pixels']==0 for row in samples))
            workspace = info['privacy_workspaces']['a']
            pipeline = f'/app/w/{workspace}/pipeline/'
            paths=[('pipeline',pipeline,'a'),('kanban',pipeline+'?view=kanban','a'),('empty','/app/','empty'),('profile','/app/account/profile/','a'),('preferences','/app/account/preferences/','a'),('admin','/admin/accounts/user/','a'),('browsable-workspaces','/api/workspaces/','a'),('browsable-applications',f'/api/workspaces/{workspace}/applications/','a')]
            for name,path,label in paths:
                login(label);load(path)
                if name=='admin': browser.evaluate("document.getElementById('logout-form').requestSubmit()")
                elif name.startswith('browsable'): logout();browser.navigate(origin+'/__fixture/public/')
                else: browser.click('#account-trigger');browser.click('.sign-out')
                browser.wait("!location.pathname.startsWith('/app/')")
                start_frames();browser.evaluate('history.back()');time.sleep(.35)
                check(name+' restoration conceals private canary immediately',not browser.evaluate('window.__privatePixels?.()'))
                end_frames(name)
                if name=='pipeline':
                    for direction in ('forward','back'):
                        start_frames();browser.evaluate('history.'+direction+'()');time.sleep(.25);end_frames('repeat-'+direction)
                browser.navigate(origin+'/__fixture/public/')
            # Real server revocation/expiry, preserving cookies, can exercise actual BFCache.
            for transition in ('privacy_revoke','privacy_expire','account-switch'):
                login();load(pipeline);browser.navigate(origin+'/__fixture/public/')
                if transition=='account-switch': logout();login('b')
                else: control({transition:True})
                start_frames();browser.evaluate('history.back()');time.sleep(.35)
                check(transition+' does not show the previous private document',not browser.evaluate('window.__privatePixels?.()'))
                end_frames(transition);browser.navigate(origin+'/__fixture/public/')
            # Isolate lifecycle protection from Chrome's no-store eviction
            # heuristics using a test-only response shim, never a production opt-out.
            login();control({'privacy_lifecycle':True});load(pipeline)
            browser.navigate(origin+'/__fixture/public/');control({'privacy_revoke':True})
            browser.history_events.clear();start_frames();browser.evaluate('history.back()');time.sleep(.3)
            browser.evaluate('document.readyState')
            (artifacts/'bfcache-lifecycle-events.json').write_text(json.dumps(browser.history_events,indent=2))
            check('lifecycle-only fixture exercised actual BFCache restoration',any(row['event']=='Page.frameNavigated' and row['data'].get('type')=='BackForwardCacheRestore' for row in browser.history_events))
            end_frames('actual-bfcache-revocation')
            check('actual BFCache revocation never reveals the old document',not browser.evaluate('window.__privatePixels?.()'))
            control({'privacy_lifecycle':False});browser.navigate(origin+'/__fixture/public/')
            # Actual fault responses must be consumed by the document check.
            for mode in ('slow','401','403','503'):
                login();load(pipeline);browser.navigate(origin+'/__fixture/public/')
                control({'privacy_fault':{'path':pipeline,'mode':mode}})
                start_frames();browser.evaluate('history.back()')
                control_tab.wait("fetch('/__fixture/privacylog/').then(r=>r.json()).then(x=>x.requests.length>0)")
                check(mode+' is an actual consumed GET fault',True)
                if mode=='slow': time.sleep(.4)
                check(mode+' keeps private pixels concealed',not browser.evaluate('window.__privatePixels?.()'))
                end_frames('fault-'+mode)
                control({'privacy_fault':{}});browser.navigate(origin+'/__fixture/public/')
            login();load(pipeline);control({'privacy_fault':{'path':pipeline,'mode':'slow'}})
            browser.evaluate('window.__privacyPoll()')
            browser.wait("document.getElementById('private-history-status')?.textContent.includes('could not')")
            check('actual active-check timeout fails closed',not browser.evaluate('window.__privatePixels?.()'))
            control({'privacy_fault':{}});browser.navigate(origin+'/__fixture/public/')
            login();load(pipeline);browser.navigate(origin+'/__fixture/public/')
            browser.command('Network.emulateNetworkConditions',{'offline':True,'latency':0,'downloadThroughput':0,'uploadThroughput':0})
            start_frames();browser.evaluate('history.back()');time.sleep(.35);end_frames('offline')
            check('offline restoration remains private',not browser.evaluate('window.__privatePixels?.()'))
            browser.command('Network.emulateNetworkConditions',{'offline':False,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
            browser.navigate(origin+'/__fixture/public/');login();load(pipeline)
            # Native form logout broadcasts invalidation while preserving real POST/CSRF.
            second=tab();second.navigate(origin+pipeline);second.wait("!!document.getElementById('privacy-pixel-canary')")
            browser.command('Page.bringToFront');browser.wait("document.documentElement.hasAttribute('data-private-ready')")
            browser.click('#account-trigger');browser.click('.sign-out');browser.wait("location.pathname==='/'")
            check('cross-tab case completed real server logout',control_tab.evaluate("fetch('/api/auth/me').then(r=>r.status)")==401)
            second.command('Page.bringToFront');time.sleep(.3)
            check('cross-tab native logout conceals the other private tab',not second.evaluate('window.__privatePixels?.()'))
            # Cache-policy-only boundary for direct JSON: retain payload/status and report history.
            login();browser.navigate(origin+'/api/workspaces/?format=json')
            headers=browser.evaluate("fetch(location.href).then(r=>({status:r.status,cache:r.headers.get('Cache-Control'),type:r.headers.get('Content-Type')}))")
            check('direct JSON keeps JSON/200 and private no-store policy',headers['status']==200 and 'application/json' in headers['type'] and 'no-store' in (headers['cache']or''))
            browser.navigate(origin+'/__fixture/public/');logout();browser.evaluate('history.back()');time.sleep(.3)
            residual=browser.evaluate("({private:!!window.__privatePixels?.(),events:window.__privacyEvents||[]})")
            (artifacts/'direct-json-residual.json').write_text(json.dumps(residual,indent=2))
            # Legitimate navigation keeps original query bytes and obtains a new document.
            browser.navigate(origin+'/__fixture/public/');login()
            target=pipeline+'?q=PRIVATE&status=unknown&status=drafted&view=kanban&sort=company&archived=1'
            load(target);old=browser.evaluate('window.__privacyDocument');browser.navigate(origin+'/__fixture/public/');browser.evaluate('history.back()')
            browser.wait('window.__privacyDocument!=='+json.dumps(old)+"&&!!window.__privatePixels?.()")
            check('authorized Back uses a fresh document and preserves query state',browser.evaluate('location.pathname+location.search')==target)
            # Initialization failures must not expose server-rendered private data.
            for surface,path in [('native',pipeline),('admin','/admin/accounts/user/'),('browsable','/api/workspaces/')]:
                for suffix in ('private_history.js','private_history.css'):
                    browser.navigate(origin+'/__fixture/public/');browser.command('Network.setBlockedURLs',{'urls':['*'+suffix+'*']});browser.navigate(origin+path);time.sleep(.2)
                    check(surface+' '+suffix+' failure leaves private content concealed',not browser.evaluate('window.__privatePixels?.()'))
                    browser.command('Network.setBlockedURLs',{'urls':[]})
                browser.command('Emulation.setScriptExecutionDisabled',{'value':True});browser.navigate(origin+path)
                data=browser.command('Page.captureScreenshot',{'format':'png'})['data']
                (artifacts/(surface+'-no-javascript.png')).write_bytes(base64.b64decode(data))
                check(surface+' no JavaScript conceals actual private body content',browser.evaluate("[...document.body.children].filter(e=>e.id!=='private-history-status').every(e=>getComputedStyle(e).display==='none')"))
                check(surface+' no JavaScript leaves no private marker pixels',png_private(data)==0)
                browser.command('Emulation.setScriptExecutionDisabled',{'value':False})
            print('PRIVACY_TOTAL '+str(len(results)),flush=True)
            for b in tabs:b.sock.close()
            chrome.terminate();chrome.wait(timeout=8)
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try: process.wait(timeout=8)
                except subprocess.TimeoutExpired: process.kill();process.wait()
        for handle in handles: handle.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', default='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    parser.add_argument('--privacy-only', action='store_true')
    args = parser.parse_args()
    if args.privacy_only:
        return privacy_matrix(args.chrome)
    artifacts = Path(tempfile.mkdtemp(prefix='jth-auth021-browser-'))
    print('ARTIFACTS ' + str(artifacts), flush=True)
    processes, handles, browsers, results = [], [], [], []

    def cleanup_resources():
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
        browsers.clear()
        processes.clear()
        handles.clear()

    def check(name, expression, browser):
        browser.command('Page.bringToFront')
        browser.wait("!document.querySelector('script[data-private-actor]') || document.documentElement.hasAttribute('data-private-ready')")
        passed = bool(browser.evaluate(expression))
        results.append({'name': name, 'passed': passed})
        print(('PASS ' if passed else 'FAIL ') + name, flush=True)
        if not passed:
            raise AssertionError(name)

    def fixture(gateway=False):
        log = open(artifacts / ('gateway-fixture.log' if gateway else 'ordinary-fixture.log'), 'wb')
        handles.append(log)
        command = [sys.executable, '-B', str(ROOT / 'tests/frontend/serve_auth_templates.py')]
        if gateway:
            command.append('--gateway')
        process = subprocess.Popen(command, cwd=ROOT, env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PYTHONDONTWRITEBYTECODE': '1'}, stdout=log, stderr=log)
        processes.append(process)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            content = Path(log.name).read_text()
            ready = next((line for line in content.splitlines() if line.startswith('READY ')), None)
            if ready:
                origin = json.loads(ready[6:])['origin']
                return origin, json.load(urllib.request.urlopen(origin + '/__fixture/info/'))
            if process.poll() is not None:
                raise RuntimeError('Fixture startup failed; see fixture log')
            time.sleep(.05)
        raise RuntimeError('Fixture startup deadline')

    def viewport(browser, width, height=960):
        browser.command('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': width < 741})

    def screenshot(browser, name):
        check(name + ' contains no password or usable code', "[...document.querySelectorAll('#password,#code')].every(e=>e.value==='')", browser)
        check(name + ' contains only empty or synthetic email input', "!document.getElementById('email') || document.getElementById('email').value==='' || document.getElementById('email').value.endsWith('@example.test')", browser)
        size = browser.command('Page.getLayoutMetrics')['cssContentSize']
        data = browser.command('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': True,
                                'clip': {'x': 0, 'y': 0, 'width': size['width'], 'height': size['height'], 'scale': 1}})['data']
        (artifacts / (name + '.png')).write_bytes(base64.b64decode(data))

    def fill(browser, values):
        browser.evaluate('Object.entries(' + json.dumps(values) + ').forEach(([id,value])=>{document.getElementById(id).value=value})')

    def submit(browser):
        browser.evaluate("document.getElementById('auth-form').requestSubmit()")

    def theme(browser, value):
        browser.click('[data-theme-set="' + value + '"]')
        browser.wait('document.documentElement.dataset.themePreference===' + json.dumps(value))

    def contrast(browser):
        samples = browser.evaluate(r"""(()=>{
          const rgb=x=>x.match(/[\d.]+/g).map(Number);
          const lum=c=>rgb(c).slice(0,3).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4}).reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
          return [...document.querySelectorAll('h1,h2,p,label,a,button,legend')].filter(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&e.textContent.trim()).map(e=>{
            let surface=e;while(surface&&(rgb(getComputedStyle(surface).backgroundColor)[3]??1)===0)surface=surface.parentElement;
            // The branding gradient uses its brightest stop as a conservative surface.
            let bg=e.closest('.auth-brand')?'rgb(26,65,128)':getComputedStyle(surface).backgroundColor;
            const fg=getComputedStyle(e).color,a=lum(fg),b=lum(bg);return {tag:e.tagName,ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
          });})()""")
        check('Visible ordinary text contrast is at least 4.5:1', json.dumps(bool(samples) and all(x['ratio'] >= 4.5 for x in samples)), browser)
        return samples

    try:
        with ExitStack() as resources:
            temporary = resources.enter_context(tempfile.TemporaryDirectory(prefix='jth-auth021-profile-'))
            # Stop profile writers before TemporaryDirectory cleanup, including on failures.
            resources.callback(cleanup_resources)
            origin, info = fixture()
            profile = Path(temporary)
            chrome_log = open(artifacts / 'chrome.log', 'wb')
            handles.append(chrome_log)
            chrome = subprocess.Popen([args.chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
                                       '--disable-background-networking', '--disable-sync', '--remote-debugging-port=0',
                                       '--user-data-dir=' + str(profile), 'about:blank'], stdout=chrome_log, stderr=chrome_log)
            processes.append(chrome)
            deadline = time.monotonic() + 20
            while not (profile / 'DevToolsActivePort').exists():
                if time.monotonic() > deadline:
                    raise RuntimeError('Chrome startup deadline')
                time.sleep(.05)
            port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])

            def tab(url, no_js=False, source=None):
                target = json.load(urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank', method='PUT')))
                browser = CDP(target['webSocketDebuggerUrl'])
                browsers.append(browser)
                browser.command('Page.enable')
                browser.command('Runtime.enable')
                if source:
                    browser.command('Page.addScriptToEvaluateOnNewDocument', {'source': source})
                if no_js:
                    browser.command('Emulation.setScriptExecutionDisabled', {'value': True})
                viewport(browser, 1440)
                browser.navigate(url)
                return browser

            browser = tab(origin + '/auth/sign-in/')
            browser.wait("document.getElementById('auth-fields').disabled===false")
            check('Dedicated shell has no application/sidebar or private workspace content', "!document.querySelector('#app-sidebar') && !document.body.innerText.includes('PRIVATE') && ![...document.scripts].some(x=>x.src.includes('shell.js'))", browser)
            check('No automatic CSRF or authentication requests on page load', "performance.getEntriesByType('resource').every(x=>!new URL(x.name).pathname.startsWith('/api/'))", browser)
            theme(browser, 'light')
            contrast_data = {'light': contrast(browser)}
            screenshot(browser, 'desktop-sign-in-light')
            theme(browser, 'dark')
            contrast_data['dark'] = contrast(browser)
            screenshot(browser, 'desktop-sign-in-dark')
            for width in (390, 320):
                viewport(browser, width, 844)
                for mode in ('light', 'dark'):
                    theme(browser, mode)
                    check(f'{width}px {mode} has no horizontal overflow', 'document.documentElement.scrollWidth<=innerWidth', browser)
                    screenshot(browser, f'mobile-{width}-sign-in-{mode}')
            viewport(browser, 1440)
            theme(browser, 'system')
            browser.command('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
            browser.wait("document.documentElement.dataset.theme==='dark'")
            check('System appearance follows operating-system changes', "localStorage.getItem('jth-theme')==='system'", browser)
            theme(browser, 'light')
            browser.evaluate("document.getElementById('username').focus()")
            browser.key('Tab')
            check('Keyboard moves from username to password', "document.activeElement.id==='password'", browser)
            browser.key('Tab')
            browser.key('Enter')
            check('Password visibility toggle is keyboard-operable with accessible state', "document.getElementById('password').type==='text' && document.getElementById('password-toggle').getAttribute('aria-pressed')==='true'", browser)
            fill(browser, {'username': info['user'], 'password': 'deliberately-wrong'})
            submit(browser)
            browser.wait("document.querySelector('#auth-error').dataset.code==='invalid_credentials'")
            check('Invalid credentials retain HTTP status and field associations', "document.querySelector('#auth-error').dataset.httpStatus==='401' && document.getElementById('password').getAttribute('aria-invalid')==='true' && document.getElementById('password').value===''", browser)
            screenshot(browser, 'invalid-credentials')
            contrast_data['error-light'] = contrast(browser)
            theme(browser, 'dark')
            contrast_data['error-dark'] = contrast(browser)
            theme(browser, 'light')
            fill(browser, {'username': info['user'], 'password': info['password']})
            submit(browser)
            try:
                browser.wait("location.pathname==='/auth/verify/' && !!document.getElementById('code') && document.getElementById('auth-fields').disabled===false")
            except AssertionError:
                print('AUTH_DIAGNOSTIC ' + json.dumps(browser.evaluate("({path:location.pathname,error:document.querySelector('#auth-error')?.textContent,meta:document.querySelector('#auth-error-meta')?.textContent,status:document.querySelector('#auth-status')?.textContent,disabled:document.querySelector('#auth-fields')?.disabled})")), flush=True)
                raise
            check('Password success re-evaluates server and reaches TOTP', "document.querySelector('#code').autocomplete==='one-time-code' && !document.body.innerText.includes('PRIVATE')", browser)
            screenshot(browser, 'desktop-totp')
            viewport(browser, 390, 844)
            screenshot(browser, 'mobile-totp')
            theme(browser, 'dark')
            screenshot(browser, 'mobile-totp-dark')
            theme(browser, 'light')
            viewport(browser, 320, 844)
            check('320px TOTP has no horizontal overflow', 'document.documentElement.scrollWidth<=innerWidth', browser)
            # Single-field pasted input and real existing factor API.
            code = browser.evaluate("fetch('/__fixture/code/',{method:'POST'}).then(r=>r.json()).then(x=>x.code)")
            fill(browser, {'code': '000000' if code != '000000' else '111111'})
            submit(browser)
            browser.wait("document.querySelector('#auth-error').dataset.code==='mfa_invalid_code'")
            check('Invalid TOTP remains retryable and clears its single field', "document.getElementById('code').value==='' && !document.getElementById('auth-fields').disabled", browser)
            screenshot(browser, 'invalid-totp')
            fill(browser, {'code': code})
            submit(browser)
            browser.wait("location.pathname.startsWith('/app/w/')")
            check('Existing middleware admits Pipeline only after actual TOTP completion', "document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')", browser)
            check('Verified direct sign-in navigation returns to existing application', "fetch('/auth/sign-in/').then(r=>new URL(r.url).pathname.startsWith('/app/w/'))", browser)
            browser.navigate(origin + '/auth/help/')
            check('Help has no invented reset or unsupported native factor routes', r"![...document.links].some(a=>/password\/reset|auth\/unsupported|auth\/passkey/.test(a.pathname))", browser)
            browser.evaluate('history.back()')
            browser.wait("location.pathname.startsWith('/app/w/')")
            check('Browser Back retains server-authorized application state', "document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')", browser)
            browser.navigate(origin + '/auth/help/')
            # End the verified fixture session using the existing protected endpoint.
            browser.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            browser.navigate(origin + '/auth/sign-in/')
            fill(browser, {'username': info['user'], 'password': info['password']})
            submit(browser)
            browser.wait("location.pathname==='/auth/verify/'")
            browser.evaluate("fetch('/__fixture/control/',{method:'POST',body:JSON.stringify({expire:true})})")
            browser.command('Page.navigate', {'url': origin + '/auth/continue/'})
            browser.wait("location.pathname==='/auth/sign-in/'")
            check('Expired pending sessions show safe restart guidance without loops', "!!document.getElementById('restart-guidance') && document.getElementById('password').value===''", browser)
            viewport(browser, 1440)
            screenshot(browser, 'expired-restart')
            fill(browser, {'username': info['setup_user'], 'password': info['password']})
            submit(browser)
            browser.wait("location.pathname==='/auth/enrollment-required/'")
            check('Enrollment is guidance and explicit ordinary-root handoff', "!document.getElementById('auth-form') && [...document.links].some(a=>a.pathname==='/auth/existing/'&&a.textContent.includes('setup'))", browser)
            screenshot(browser, 'enrollment-required')
            check('GET enrollment guidance did not start enrollment', "fetch('/api/auth/mfa/status').then(r=>r.json()).then(x=>!x.enrolled&&!x.verified)", browser)
            # The existing interface is a deliberate handoff, not new native enrollment.
            browser.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            browser.navigate(origin + '/auth/sign-in/')
            browser.evaluate("document.getElementById('password').value='synthetic-discard';window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
            browser.wait("!!document.getElementById('password') && document.getElementById('password').value==='' && document.getElementById('auth-fields').disabled===false")
            check('BFCache restoration rechecks state without replaying credentials', "location.pathname==='/auth/sign-in/' && performance.getEntriesByType('resource').every(x=>!new URL(x.name).pathname.startsWith('/api/'))", browser)
            nojs = tab(origin + '/auth/sign-in/', no_js=True)
            check('Without JavaScript the form stays disabled and explains requirements', "document.getElementById('auth-fields').disabled && document.querySelector('noscript')?.textContent.includes('require JavaScript')", nojs)
            delayed = tab(origin + '/auth/sign-in/', source="""(()=>{
                const real=window.fetch.bind(window);window.__authPosts=0;
                window.fetch=async(input,options)=>{
                    const response=await real(input,options);
                    if(new URL(input,location.href).pathname==='/api/auth/login'&&options?.method==='POST'){
                        window.__authPosts++;return new Promise(resolve=>{window.__releaseAuth=()=>resolve(response)});
                    }
                    return response;
                };
            })()""")
            delayed.wait("document.getElementById('auth-fields').disabled===false")
            fill(delayed, {'username': info['user'], 'password': info['password']})
            submit(delayed)
            delayed.wait("typeof window.__releaseAuth==='function'")
            delayed.click('#auth-cancel')
            delayed.evaluate('window.__releaseAuth()')
            check('Stopping a delayed response makes no rollback or success claim', "document.getElementById('auth-fields').disabled && document.getElementById('auth-error').textContent.includes('may already have reached') && location.pathname==='/auth/sign-in/' && window.__authPosts===1", delayed)
            delayed.click('#auth-recheck a')
            delayed.wait("location.pathname==='/auth/verify/' && !!document.getElementById('code')")
            check('Explicit state recheck observes accepted primary without replaying it', "document.getElementById('password')===null && document.getElementById('code').value===''", delayed)

            alt = tab(origin + '/auth/verify/')
            check('Password-primary offers supported recovery and emailed alternatives',
                  "[...document.links].some(a=>a.pathname==='/auth/recovery/') && [...document.links].some(a=>a.pathname==='/auth/verify/email/')", alt)

            def go(path):
                alt.navigate(origin + path)
                alt.wait("document.getElementById('auth-fields').disabled===false")

            def synthetic_code(kind):
                return alt.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:" + json.dumps(kind) + "})}).then(r=>r.json()).then(x=>x.code)")

            def control(values):
                alt.evaluate("fetch('/__fixture/control/',{method:'POST',body:JSON.stringify(" + json.dumps(values) + ")})")

            def sign_out_and_in():
                alt.navigate(origin + '/auth/help/')
                alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
                go('/auth/sign-in/')
                fill(alt, {'username': info['user'], 'password': info['password']})
                submit(alt)
                alt.wait("location.pathname==='/auth/verify/' && !!document.getElementById('code')")

            def alternative_screens(name):
                viewport(alt, 1440)
                for mode in ('light', 'dark'):
                    theme(alt, mode)
                    contrast_data[name + '-' + mode] = contrast(alt)
                    screenshot(alt, 'desktop-' + name + '-' + mode)
                viewport(alt, 390, 844)
                for mode in ('light', 'dark'):
                    theme(alt, mode)
                    check(name + ' 390px ' + mode + ' has no horizontal overflow', 'document.documentElement.scrollWidth<=innerWidth', alt)
                    screenshot(alt, 'mobile-' + name + '-' + mode)
                viewport(alt, 320, 844)
                theme(alt, 'light')
                check(name + ' 320px has no horizontal overflow', 'document.documentElement.scrollWidth<=innerWidth', alt)
                screenshot(alt, 'narrow-' + name)

            go('/auth/recovery/')
            alternative_screens('recovery')
            alt.evaluate("document.getElementById('code').focus()")
            alt.key('Tab')
            check('Recovery keyboard reaches the verify button with visible focus',
                  "document.activeElement.id==='auth-submit' && getComputedStyle(document.activeElement).outlineStyle!=='none'", alt)
            check('Recovery has no local code-format policy or regeneration action',
                  "!document.getElementById('code').hasAttribute('pattern') && !document.getElementById('code').hasAttribute('maxlength') && ![...document.querySelectorAll('button')].some(b=>/regenerat|show.*codes/i.test(b.textContent))", alt)
            fill(alt, {'code': 'not-a-saved-code'})
            submit(alt)
            alt.wait("document.querySelector('#auth-error').dataset.code==='mfa_invalid_code'")
            screenshot(alt, 'invalid-recovery')
            contrast_data['recovery-error-light'] = contrast(alt)
            theme(alt, 'dark')
            contrast_data['recovery-error-dark'] = contrast(alt)
            theme(alt, 'light')
            recovery = synthetic_code('recovery')
            fill(alt, {'code': recovery})
            submit(alt)
            alt.wait("location.pathname.startsWith('/app/w/')")
            check('Saved recovery code completes actual authentication into Pipeline', "document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')", alt)
            sign_out_and_in()
            go('/auth/recovery/')
            fill(alt, {'code': recovery})
            submit(alt)
            alt.wait("document.querySelector('#auth-error').dataset.code==='mfa_invalid_code'")
            check('Consumed recovery code cannot be replayed', "document.getElementById('code').value==='' && !document.getElementById('auth-fields').disabled", alt)

            go('/auth/verify/email/')
            alternative_screens('email-mfa')
            check('Email page and theme/view navigation never send a code automatically',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===0&&x.email_codes===0)", alt)
            check('Email destination is not client-editable and controls have associated feedback',
                  "!document.querySelector('input[type=email],input[name=email],input[name=address]') && document.getElementById('code').getAttribute('aria-describedby').includes('auth-error')", alt)
            alt.evaluate("document.getElementById('email-send').focus()")
            alt.key('Tab')
            check('Keyboard moves from send action to code field with visible focus', "document.activeElement.id==='code' && getComputedStyle(document.activeElement).outlineStyle!=='none'", alt)
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('confirmed email address')")
            check('Explicit request delivers only to pinned confirmed destination', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===1&&x.latest_to[0]==='confirmed@example.test')", alt)
            screenshot(alt, 'email-mfa-requested')
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-error').dataset.code==='email_code_wait'")
            check('Resend respects server Retry-After while existing-code entry remains enabled',
                  "!!document.getElementById('auth-error-meta').dataset.retryAfter && !document.getElementById('auth-fields').disabled && document.getElementById('code').getAttribute('aria-invalid')==='false'", alt)
            screenshot(alt, 'email-mfa-resend-limit')
            emailed = synthetic_code('email')
            control({'expire_email': True})
            fill(alt, {'code': emailed})
            submit(alt)
            alt.wait("document.getElementById('auth-error').dataset.code==='email_code_invalid'")
            screenshot(alt, 'expired-email-code')
            contrast_data['email-error-light'] = contrast(alt)
            theme(alt, 'dark')
            contrast_data['email-error-dark'] = contrast(alt)
            theme(alt, 'light')
            check('Expired email rejection never automatically requests another code', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===1)", alt)
            control({'age_email': True})
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('confirmed email address')")
            fill(alt, {'code': synthetic_code('email')})
            submit(alt)
            alt.wait("location.pathname.startsWith('/app/w/')")
            check('Eligible emailed MFA completes actual authentication into Pipeline', "document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')", alt)

            sign_out_and_in()
            go('/auth/verify/email/')
            control({'age_email': True})
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('confirmed email address')")
            old_email = synthetic_code('email')
            alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/email/start',{method:'POST',body:{email:" + json.dumps(info['primary_email']) + "}})")
            primary_code = synthetic_code('email')
            alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/email/verify',{method:'POST',body:{email:" + json.dumps(info['primary_email']) + ",code:" + json.dumps(primary_code) + "}})")
            fill(alt, {'code': old_email})
            submit(alt)
            alt.wait("document.getElementById('auth-error').dataset.code==='mfa_method_not_allowed'")
            check('Stale emailed page cannot verify a prior code after email-primary transition',
                  "document.getElementById('auth-fields').disabled && document.getElementById('email-send').disabled && document.getElementById('code').value==='';", alt)
            check('Disallowed verification neither consumes the issued code nor charges failures',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>!x.code_used&&x.code_attempts===0&&x.failed_attempts===0)", alt)
            alt.navigate(origin + '/auth/verify/')
            check('Email-primary hides emailed second factor while preserving recovery',
                  "![...document.links].some(a=>a.pathname==='/auth/verify/email/') && [...document.links].some(a=>a.pathname==='/auth/recovery/')", alt)
            alt.navigate(origin + '/auth/verify/email/')
            check('Unavailable emailed method is guidance without request or verification controls',
                  "document.body.innerText.includes('Verification is unavailable') && !document.getElementById('auth-form') && !document.getElementById('email-send-form')", alt)
            viewport(alt, 1440)
            screenshot(alt, 'email-mfa-unavailable')
            contrast_data['email-unavailable'] = contrast(alt)

            # Native primary email uses a hosted-policy fixture: existing accounts only.
            control({'reset_auth': True, 'age_primary': True})
            initial_primary = alt.evaluate("fetch('/__fixture/stats/').then(r=>r.json())")
            go('/auth/email/')
            check('Primary email page reads options without sending or acquiring CSRF',
                  "performance.getEntriesByType('resource').filter(x=>new URL(x.name).pathname.startsWith('/api/')).every(x=>new URL(x.name).pathname==='/api/auth/options')", alt)
            check('Primary page has no signup promises and both code steps have labels',
                  "!document.body.innerText.match(/sign up|create an account/i) && document.querySelector('label[for=email]') && !!document.querySelector('label[for=code]') && document.getElementById('email').autocomplete==='email' && document.getElementById('code').autocomplete==='one-time-code'", alt)
            alternative_screens('primary-email')
            theme(alt, 'system')
            alt.command('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
            alt.wait("document.documentElement.dataset.theme==='dark'")
            check('Primary appearance reuses browser-local System preference', "localStorage.getItem('jth-theme')==='system'", alt)
            theme(alt, 'light')
            alt.evaluate("document.getElementById('email').focus()")
            alt.key('Tab')
            check('Primary keyboard reaches explicit request with visible focus', "document.activeElement.id==='email-send' && getComputedStyle(document.activeElement).outlineStyle!=='none'", alt)
            alt.key('Tab')
            check('Primary keyboard reaches paste-friendly code input', "document.activeElement.id==='code'", alt)
            fill(alt, {'email': info['primary_email']})
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('If this address is eligible')")
            check('Native request delivers once to the supplied existing account', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===" + str(initial_primary['mail_count'] + 1) + "&&x.latest_to[0]===" + json.dumps(info['primary_email']) + ')', alt)
            screenshot(alt, 'primary-email-acknowledgment')
            viewport(alt, 1440)
            screenshot(alt, 'primary-email-verify-step')
            primary_code = synthetic_code('email')
            fill(alt, {'code': '000000' if primary_code != '000000' else '111111'})
            submit(alt)
            alt.wait("document.getElementById('auth-error').dataset.code==='email_code_invalid' && !document.getElementById('auth-fields').disabled")
            check('Invalid primary code charges one server guess without a new email', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.primary_attempts===1&&x.mail_count===" + str(initial_primary['mail_count'] + 1) + ')', alt)
            screenshot(alt, 'primary-email-invalid')
            contrast_data['primary-error-light'] = contrast(alt)
            theme(alt, 'dark')
            contrast_data['primary-error-dark'] = contrast(alt)
            theme(alt, 'light')
            control({'expire_primary': True})
            fill(alt, {'code': primary_code})
            submit(alt)
            alt.wait("document.getElementById('code').value==='' && !document.getElementById('auth-fields').disabled && document.getElementById('auth-error').dataset.code==='email_code_invalid'")
            check('Expired primary code is rejected without an extra guess', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.primary_attempts===1)", alt)
            screenshot(alt, 'primary-email-expired')
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-error').dataset.code==='email_code_wait'")
            check('Primary resend keeps Retry-After and existing-code entry available', "!!document.getElementById('auth-error-meta').dataset.retryAfter && !document.getElementById('auth-fields').disabled && document.getElementById('code').getAttribute('aria-invalid')==='false'", alt)
            screenshot(alt, 'primary-email-resend-limit')
            control({'age_primary': True})
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('If this address is eligible')")
            primary_code = synthetic_code('email')
            count_before_refresh = alt.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count)")
            alt.command('Page.reload')
            alt.wait("!!document.getElementById('email') && !document.getElementById('auth-fields').disabled")
            check('Refresh clears email/code and never requests another code', "document.getElementById('email').value==='' && document.getElementById('code').value==='' && fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===" + str(count_before_refresh) + ')', alt)
            fill(alt, {'email': info['primary_email'], 'code': primary_code})
            submit(alt)
            alt.wait("location.pathname==='/auth/verify/' && !!document.getElementById('code') && document.getElementById('auth-fields').disabled===false")
            check('Primary completion retains independent MFA and omits emailed second factor', "![...document.links].some(a=>a.pathname==='/auth/verify/email/') && fetch('/api/workspaces/').then(r=>r.status===401)", alt)
            go('/auth/recovery/')  # Recovery text belongs to its supported form, not the TOTP form.
            fill(alt, {'code': synthetic_code('recovery-next')})
            submit(alt)
            alt.wait("location.pathname.startsWith('/app/w/')")
            check('Primary email plus independent recovery reaches authorized Pipeline', "document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')", alt)
            alt.navigate(origin + '/auth/help/')
            alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            go('/auth/email/')
            fill(alt, {'email': info['primary_email'], 'code': primary_code})
            submit(alt)
            alt.wait("document.getElementById('auth-error').dataset.code==='email_code_invalid'")
            check('Consumed primary code cannot replay authentication', "location.pathname==='/auth/email/' && document.getElementById('code').value==='';", alt)
            fill(alt, {'email': 'unknown@example.test'})
            counts_before_unknown = alt.evaluate("fetch('/__fixture/stats/').then(r=>r.json())")
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('If this address is eligible')")
            check('Unknown address gets generic acknowledgment without account, workspace or email creation',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.user_count===" + str(counts_before_unknown['user_count']) + '&&x.workspace_count===' + str(counts_before_unknown['workspace_count']) + '&&x.mail_count===' + str(counts_before_unknown['mail_count']) + ')', alt)
            check('Primary secrets never enter storage or URLs', "![location.href,...Object.values(localStorage),...Object.values(sessionStorage)].some(x=>/synthetic@example|unknown@example|" + primary_code + "/.test(x))", alt)
            alt.evaluate("document.getElementById('email').value='synthetic@example.test';document.getElementById('code').value='discard';window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
            alt.wait("location.pathname==='/auth/sign-in/' && !!document.getElementById('password')")
            check('Primary BFCache restoration discards page state and performs only a server recheck', "performance.getEntriesByType('resource').every(x=>!new URL(x.name).pathname.startsWith('/api/'))", alt)
            go('/auth/email/')
            fill(alt, {'email': info['primary_email']})
            alt.navigate(origin + '/auth/help/')
            alt.evaluate('history.back()')
            alt.wait("(location.pathname==='/auth/email/' && !!document.getElementById('email') && document.getElementById('email').value==='') || location.pathname==='/auth/sign-in/'")
            check('Actual Back navigation never automatically reissues email', "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.mail_count===" + str(counts_before_unknown['mail_count']) + ')', alt)
            nojs_primary = tab(origin + '/auth/email/', no_js=True)
            check('Primary no-JavaScript guidance leaves both forms disabled', "document.getElementById('email').disabled && document.getElementById('email-send').disabled && document.getElementById('auth-fields').disabled && document.querySelector('noscript').textContent.includes('require JavaScript')", nojs_primary)
            control({'primary_enabled': False})
            alt.navigate(origin + '/auth/sign-in/')
            check('Disabled feature refuses its route and omits native navigation', "![...document.links].some(a=>a.pathname==='/auth/email/') && fetch('/auth/email/').then(r=>r.status===404)", alt)
            viewport(alt, 1440)
            screenshot(alt, 'primary-email-disabled')
            control({'primary_enabled': True, 'age_primary': True})
            primary_delayed = tab(origin + '/auth/email/', source="""(()=>{
                const real=window.fetch.bind(window);window.__primaryPosts=0;
                window.fetch=async(input,options)=>{
                    const response=await real(input,options);
                    if(new URL(input,location.href).pathname==='/api/auth/email/verify'&&options?.method==='POST'){
                        window.__primaryPosts++;return new Promise(resolve=>{window.__releasePrimary=()=>resolve(response)});
                    }return response;
                };
            })()""")
            primary_delayed.wait("!document.getElementById('auth-fields').disabled")
            fill(primary_delayed, {'email': info['setup_email']})
            primary_delayed.click('#email-send')
            primary_delayed.wait("document.getElementById('auth-status').textContent.includes('If this address is eligible')")
            fill(primary_delayed, {'code': synthetic_code('email')})
            submit(primary_delayed)
            primary_delayed.wait("typeof window.__releasePrimary==='function'")
            primary_delayed.click('#auth-cancel')
            primary_delayed.evaluate('window.__releasePrimary()')
            check('Delayed primary success cannot bypass cancellation or manufacture access', "document.getElementById('auth-fields').disabled && document.getElementById('auth-error').textContent.includes('may already have reached') && window.__primaryPosts===1 && location.pathname==='/auth/email/'", primary_delayed)
            primary_delayed.click('#auth-recheck a')
            primary_delayed.wait("location.pathname==='/auth/enrollment-required/'")
            check('Primary server recheck keeps enrollment-required users restricted', "fetch('/api/auth/me').then(r=>r.json()).then(x=>!Object.hasOwn(x,'workspaces'))", primary_delayed)
            # Optional MFA remains the existing server policy, not a local success flag.
            primary_delayed.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            control({'age_primary': True, 'mfa_required': False})
            go('/auth/email/')
            fill(alt, {'email': info['setup_email']})
            alt.click('#email-send')
            alt.wait("document.getElementById('auth-status').textContent.includes('If this address is eligible')")
            fill(alt, {'code': synthetic_code('email')})
            submit(alt)
            alt.wait("location.pathname.startsWith('/app/w/')")
            check('Optional-MFA primary completion still uses server-authorized application routing', "fetch('/api/auth/me').then(r=>r.json()).then(x=>x.username===" + json.dumps(info['setup_user']) + '&&Array.isArray(x.workspaces))', alt)
            control({'mfa_required': True})


            # Safe continuation remains explicit; root still serves the original interface.
            control({'reset_auth': True})
            alt.navigate(origin + '/auth/sign-in/?next=%2F%2Foutside.example%2F')
            alt.wait("!document.getElementById('auth-fields').disabled")
            check('Crafted return intent cannot produce an unsafe continuation or handoff link',
                  "document.getElementById('auth-content').dataset.authContinue==='/auth/continue/' && [...document.links].every(a=>a.origin===location.origin)", alt)
            target = '/app/account/preferences/'
            return_query = '?' + __import__('urllib.parse', fromlist=['urlencode']).urlencode({'next': target})
            alt.navigate(origin + '/auth/sign-in/' + return_query)
            alt.wait("!document.getElementById('auth-fields').disabled")
            check('Native return context is server-generated and contains no shared return pointer',
                  "new URL(document.getElementById('auth-content').dataset.authContinue,location.origin).pathname==='/auth/continue/' && !sessionStorage.getItem('next') && !localStorage.getItem('next')", alt)
            alt.click('a[href^="/auth/email/"]')
            alt.wait("location.pathname==='/auth/email/' && !document.getElementById('auth-fields').disabled")
            check('Method switch preserves the same canonical return intent',
                  'new URLSearchParams(location.search).get("next")===' + json.dumps(target), alt)
            alt.click('a[href^="/auth/sign-in/"]')
            alt.wait("location.pathname==='/auth/sign-in/' && !document.getElementById('auth-fields').disabled")
            fill(alt, {'username': info['setup_user'], 'password': info['password']})
            submit(alt)
            alt.wait("location.pathname==='/auth/enrollment-required/'")
            check('Enrollment guidance retains its explicit compatibility handoff and return target',
                  '[...document.links].some(a=>a.pathname==="/auth/existing/"&&new URLSearchParams(a.search).get("next")===' + json.dumps(target) + ')', alt)
            screenshot(alt, 'continuation-enrollment-guidance')
            alt.click('a[href^="/auth/existing/"]')
            alt.wait("location.pathname==='/auth/existing/' && !!document.getElementById('compatibility-start') && !document.getElementById('compatibility-start').disabled")
            check('Compatibility GET is passive until deliberate mounting of the existing interface',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>!x.setup_started&&!x.setup_enrolled&&x.setup_recovery_count===0)", alt)
            check('Compatibility return link is keyboard reachable',
                  "(()=>{document.getElementById('compatibility-start').focus();return document.activeElement.id==='compatibility-start'})()", alt)
            alt.key('Tab')
            check('Compatibility keyboard focus reaches the safe return link', "document.activeElement.id==='compatibility-return'", alt)
            viewport(alt, 390, 844)
            check('Compatibility landing has no horizontal overflow at 390px', 'document.documentElement.scrollWidth<=innerWidth', alt)
            contrast_data['compatibility-passive'] = contrast(alt)
            screenshot(alt, 'compatibility-passive-mobile')
            viewport(alt, 320, 844)
            check('Compatibility landing has no horizontal overflow at 320px', 'document.documentElement.scrollWidth<=innerWidth', alt)
            screenshot(alt, 'compatibility-passive-narrow')
            viewport(alt, 1440)
            screenshot(alt, 'compatibility-passive-desktop')
            alt.click('#compatibility-start')
            alt.wait("document.body.innerText.includes('Set up two-step verification') && !!document.querySelector('.auth-input.auth-code')")
            check('Explicit mount reuses real existing enrollment and does not issue recovery codes early',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.setup_started&&!x.setup_enrolled&&x.setup_recovery_count===0)", alt)
            setup_code = synthetic_code('setup-totp')
            alt.evaluate('(()=>{const input=document.querySelector(".auth-input.auth-code");Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(input,' + json.dumps(setup_code) + ');input.dispatchEvent(new Event("input",{bubbles:true}));})()')
            alt.evaluate('document.querySelector("#root form").requestSubmit()')
            alt.wait("document.body.innerText.includes('I have saved these codes')")
            check('Existing recovery-code acknowledgment remains required by the existing interface',
                  "[...document.querySelectorAll('#root button')].some(b=>b.textContent==='Continue'&&b.disabled)", alt)
            alt.click('#root input[type="checkbox"]')
            alt.evaluate("[...document.querySelectorAll('#root button')].find(b=>b.textContent==='Continue').click()")
            alt.wait("document.body.innerText.includes('Signed in as')")
            check('Existing enrollment issues the normal single set of recovery codes',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.setup_enrolled&&x.setup_recovery_count===10)", alt)
            alt.click('#root [aria-label="Open profile menu"]')
            alt.evaluate("[...document.querySelectorAll('#root button')].find(b=>b.textContent.startsWith('Account settings')).click()")
            alt.wait("!!document.querySelector('#root section[aria-label=Security]') && document.body.innerText.includes('Two-step verification is on')")
            check('Compatibility retains existing account-security and passkey interfaces',
                  "document.querySelector('#root section[aria-label=Security]').textContent.includes('Passkeys')", alt)
            alt.click('#compatibility-return')
            alt.wait("location.pathname==='/app/account/preferences/'")
            check('Enrollment returns deliberately to the validated native destination without a loop',
                  'document.body.innerText.includes("Preferences")', alt)
            # Target ownership is still authoritative: the setup account cannot access demo's workspace.
            check('Cross-account return target receives the existing ownership rejection',
                  "fetch('/auth/continue/?next='+encodeURIComponent('/app/w/" + str(info['workspace']) + "/pipeline/')).then(r=>r.status===404)", alt)
            # Empty-workspace fallback preserves the existing authenticated creation capability.
            alt.navigate(origin + '/auth/help/')
            alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            control({'mfa_required': False})
            go('/auth/sign-in/')
            fill(alt, {'username': info['empty_user'], 'password': info['password']})
            submit(alt)
            alt.wait("location.pathname==='/app/' && document.body.innerText.includes('No tracker yet')")
            check('Empty-workspace guidance exposes a supported handoff without creating a workspace',
                  "[...document.links].some(a=>a.pathname==='/auth/existing/') && fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.empty_workspaces===0)", alt)
            alt.click('a[href^="/auth/existing/"]')
            alt.wait("!!document.getElementById('compatibility-start') && !document.getElementById('compatibility-start').disabled")
            alt.click('#compatibility-start')
            alt.wait("document.body.innerText.includes('New workspace name')")
            alt.evaluate("(()=>{const input=document.querySelector('#root form input');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'Synthetic explicit workspace');input.dispatchEvent(new Event('input',{bubbles:true}));})()")
            alt.evaluate("document.querySelector('#root form').requestSubmit()")
            alt.wait("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.empty_workspaces===1)")
            alt.click('#compatibility-return')
            alt.wait("location.pathname.startsWith('/app/w/')")
            check('Existing owned-workspace creation returns to native Pipeline', "document.body.innerText.includes('Applications')", alt)
            check('Ordinary root binding is unchanged', "fetch('/').then(r=>r.text()).then(x=>x.includes('window.JTH_DJANGO = true;')&&!x.includes('id=\"compatibility-start\"'))", alt)

            # Record actual history restoration; never infer a privacy exposure from source.
            alt.navigate(origin + '/auth/help/')
            alt.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})")
            control({'mfa_required': True, 'history_phase': 'before-logout'})
            history_hook = """(()=>{
              window.__privacyPageshow=null;
              addEventListener('pageshow',event=>{
                const observation={persisted:event.persisted,private_visible:document.body.innerText.includes('SYNTHETIC AUTH PIPELINE'),path:location.pathname,navigation_type:performance.getEntriesByType('navigation')[0]?.type||''};
                window.__privacyPageshow=observation;
                fetch('/__fixture/history/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(observation),keepalive:true});
              });
            })()"""
            probe = tab(origin + '/auth/sign-in/', source=history_hook)
            probe.wait("!document.getElementById('auth-fields').disabled")
            fill(probe, {'username': info['user'], 'password': info['password']})
            submit(probe)
            probe.wait("location.pathname==='/auth/verify/' && !!document.getElementById('code') && !document.getElementById('auth-fields').disabled")
            probe.navigate(origin + '/auth/recovery/')
            probe.wait("!document.getElementById('auth-fields').disabled")
            fill(probe, {'code': synthetic_code('recovery-privacy')})
            submit(probe)
            probe.wait("document.body.innerText.includes('SYNTHETIC AUTH PIPELINE')")
            private_url = origin + '/app/w/' + str(info['workspace']) + '/pipeline/'
            probe.navigate(origin + '/app/account/preferences/')
            probe.navigate(private_url)
            probe.click('#account-trigger')
            probe.click('.sign-out')
            probe.wait("location.pathname==='/'")
            check('History diagnostic confirms authoritative logout before traversal', "fetch('/api/auth/me').then(r=>r.status===401)", probe)
            control({'history_phase': 'after-logout'})
            privacy = {'browser': probe.command('Browser.getVersion')['product'], 'root_cutover': False, 'observations': []}
            for direction in ('back', 'forward', 'back'):
                count = probe.evaluate("fetch('/__fixture/history/').then(r=>r.json()).then(x=>x.events.filter(e=>e.phase==='after-logout').length)")
                probe.evaluate('history.' + direction + '()')
                probe.wait("fetch('/__fixture/history/').then(r=>r.json()).then(x=>x.events.filter(e=>e.phase==='after-logout').length>" + str(count) + ')')
                observation = probe.evaluate("({path:location.pathname,private_visible:document.body.innerText.includes('SYNTHETIC AUTH PIPELINE'),pageshow:window.__privacyPageshow})")
                observation['direction'] = direction
                observation['api_status'] = probe.evaluate("fetch('/api/auth/me').then(r=>r.status)")
                privacy['observations'].append(observation)
                if observation['private_visible']:
                    screenshot(probe, 'history-private-restoration-' + str(len(privacy['observations'])))
            privacy['events'] = probe.evaluate("fetch('/__fixture/history/').then(r=>r.json()).then(x=>x.events)")
            privacy['exposure_confirmed'] = any(o['private_visible'] and o['api_status']==401 for o in privacy['observations'])
            privacy['actual_bfcache_observed'] = any(o.get('pageshow',{}).get('persisted') for o in privacy['observations'])
            (artifacts / 'history-privacy.json').write_text(json.dumps(privacy, indent=2))
            print('HISTORY_PRIVACY ' + json.dumps(privacy), flush=True)
            check('History privacy diagnostic recorded actual navigation and server admission',
                  json.dumps(all(o['api_status']==401 for o in privacy['observations'])), probe)

            gateway_origin, _ = fixture(gateway=True)
            # Empty 404 main-frame replies may be replaced by Chrome's error page.
            # Observe the real refusal over same-origin fetch from a public fixture.
            check('Gateway native authentication pages refuse access without context bootstrap', 'Promise.all(' + json.dumps(['/auth/sign-in/', '/auth/continue/', '/auth/verify/', '/auth/help/', '/auth/enrollment-required/', '/auth/recovery/', '/auth/verify/email/', '/auth/email/', '/auth/existing/']) + '.map(p=>fetch(' + json.dumps(gateway_origin) + "+p).then(r=>r.status))).then(x=>x.every(s=>s===404))", tab(gateway_origin + '/__fixture/info/'))
            check('No uncaught JavaScript errors in native auth tabs', json.dumps(not any(b.exceptions for b in browsers)), browser)
            (artifacts / 'contrast.json').write_text(json.dumps(contrast_data, indent=2))
            (artifacts / 'results.json').write_text(json.dumps(results, indent=2))
            print(f'TOTAL {len(results)} PASS {sum(r["passed"] for r in results)}', flush=True)
    finally:
        cleanup_resources()


if __name__ == '__main__':
    main()
