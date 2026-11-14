"""Real Chromium password/TOTP checks and secret-free synthetic screenshots.

No new packages. All fixture data/profiles are disposable; retained artifacts live
outside the repository. Existing production APIs, transport and views are exercised.
"""
import argparse
import base64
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', default='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    args = parser.parse_args()
    artifacts = Path(tempfile.mkdtemp(prefix='jth-auth021-browser-'))
    print('ARTIFACTS ' + str(artifacts), flush=True)
    processes, handles, browsers, results = [], [], [], []

    def check(name, expression, browser):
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
        data = browser.command('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': True})['data']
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
        with tempfile.TemporaryDirectory(prefix='jth-auth021-profile-') as temporary:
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
            check('Help has no invented reset or unsupported native factor routes', r"![...document.links].some(a=>/password\/reset|auth\/existing|auth\/passkey/.test(a.pathname))", browser)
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
            check('Enrollment is guidance and explicit ordinary-root handoff', "!document.getElementById('auth-form') && [...document.links].some(a=>a.pathname==='/'&&a.textContent.includes('setup'))", browser)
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
            gateway_origin, _ = fixture(gateway=True)
            # Empty 404 main-frame replies may be replaced by Chrome's error page.
            # Observe the real refusal over same-origin fetch from a public fixture.
            check('Gateway native authentication pages refuse access without context bootstrap', 'Promise.all(' + json.dumps(['/auth/sign-in/', '/auth/continue/', '/auth/verify/', '/auth/help/', '/auth/enrollment-required/', '/auth/recovery/', '/auth/verify/email/']) + '.map(p=>fetch(' + json.dumps(gateway_origin) + "+p).then(r=>r.status))).then(x=>x.every(s=>s===404))", tab(gateway_origin + '/__fixture/info/'))
            check('No uncaught JavaScript errors in native auth tabs', json.dumps(not any(b.exceptions for b in browsers)), browser)
            (artifacts / 'contrast.json').write_text(json.dumps(contrast_data, indent=2))
            (artifacts / 'results.json').write_text(json.dumps(results, indent=2))
            print(f'TOTAL {len(results)} PASS {sum(r["passed"] for r in results)}', flush=True)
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


if __name__ == '__main__':
    main()
