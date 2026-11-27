"""Native upload Chromium regression, disposable accounts/storage/profile only."""
import argparse
import base64
import json
import math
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
    parser.add_argument('--f1-only', choices=['unicode', 'focus'], help='Focused F1 regression; default retains the complete existing matrix plus both F1 regressions')
    parser.add_argument('--chrome', default='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    args = parser.parse_args()
    artifacts = Path(tempfile.mkdtemp(prefix='jth-upload-browser-'))
    print('ARTIFACTS ' + str(artifacts), flush=True)
    results, processes, handles, tabs = [], [], [], []

    def check(name, condition, browser=None):
        passed = bool(browser.evaluate(condition)) if browser else bool(condition)
        results.append({'name': name, 'passed': passed})
        print(('PASS ' if passed else 'FAIL ') + name, flush=True)
        if not passed:
            if browser:
                (artifacts / 'failed-state.json').write_text(json.dumps(browser.evaluate("({status:document.querySelector('#upload-application-status')?.textContent,message:document.querySelector('#upload-status')?.textContent,links:[...document.querySelectorAll('#upload-current-documents a')].map(a=>a.pathname)})"), indent=2))
            raise AssertionError(name)

    def start(command, name, env=None):
        stream = open(artifacts / (name + '.log'), 'wb')
        handles.append(stream)
        proc = subprocess.Popen(command, cwd=ROOT, stdout=stream, stderr=stream, env=env)
        processes.append(proc)
        return proc

    def wait_file(path, proc):
        deadline = time.monotonic() + 30
        while not path.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('Disposable browser startup failed')
            time.sleep(.05)

    try:
        fixture = start([sys.executable, '-B', str(ROOT / 'tests/frontend/serve_upload_ui.py')], 'fixture',
                        {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PYTHONDONTWRITEBYTECODE': '1'})
        deadline = time.monotonic() + 30
        while True:
            lines = (artifacts / 'fixture.log').read_text().splitlines()
            ready = next((x[6:] for x in lines if x.startswith('READY ')), None)
            if ready:
                origin = json.loads(ready)['origin']
                break
            if fixture.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('Disposable fixture failed; inspect private fixture log')
            time.sleep(.05)
        info = json.load(urllib.request.urlopen(origin + '/__fixture/info/'))
        page = origin + f"/app/w/{info['workspace']}/applications/{info['application']}/documents/upload/"
        with tempfile.TemporaryDirectory(prefix='jth-upload-chrome-') as directory:
            def browser(zoom=False):
                profile = Path(directory) / ('zoom' if zoom else 'normal')
                profile.mkdir()
                if zoom:
                    (profile / 'Default').mkdir()
                    (profile / 'Default/Preferences').write_text(json.dumps({'partition': {'default_zoom_level': {'x': math.log(2) / math.log(1.2)}}}))
                chrome = start([args.chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
                    '--disable-background-networking', '--disable-sync', '--disable-background-timer-throttling',
                    '--disable-renderer-backgrounding', '--remote-debugging-port=0', '--user-data-dir=' + str(profile), 'about:blank'], 'chrome-' + profile.name)
                wait_file(profile / 'DevToolsActivePort', chrome)
                port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
                request = urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank', method='PUT')
                tab = CDP(json.load(urllib.request.urlopen(request))['webSocketDebuggerUrl'])
                tabs.append(tab)
                tab.command('Page.enable');tab.command('Runtime.enable');tab.command('Network.enable')
                tab.command('Network.setBlockedURLs', {'urls': ['https://*']})
                tab.navigate(origin + '/auth/sign-in/')
                login = tab.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();return(await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify({username:'upload-demo',password:'disposable-upload-fixture-only'})})).status})()")
                check('disposable browser login', login == 200)
                tab.navigate(page)
                tab.wait("!document.querySelector('#upload-files').disabled")
                return tab

            b = browser()
            b.command('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 1000, 'deviceScaleFactor': 1, 'mobile': False})
            b.click('#account-trigger');b.click('[data-theme-set="light"]');b.key('Escape')
            check('existing light theme applies to upload workspace', "document.documentElement.dataset.theme==='light'", b)

            def read_state():
                return json.load(urllib.request.urlopen(origin + '/__fixture/state/'))

            def request(path, body):
                return b.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();const r=await fetch(" + json.dumps(path) + ",{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify(" + json.dumps(body) + ")});return {status:r.status,data:await r.json()}})()")

            def select(names, drop=False):
                expression = "const dt=new DataTransfer();" + ''.join("dt.items.add(new File(['Fictional résumé text']," + json.dumps(name) + ",{type:'text/plain'}));" for name in names)
                if drop:
                    expression += "document.querySelector('#upload-dropzone').dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:dt}));"
                else:
                    expression += "const e=document.querySelector('#upload-files');e.files=dt.files;e.dispatchEvent(new Event('change',{bubbles:true}));"
                b.evaluate('(()=>{' + expression + '})()')

            def fresh():
                b.navigate(page);b.wait("!document.querySelector('#upload-files').disabled")

            def shot(tab, name):
                tab.evaluate('scrollTo(0,0)')
                data = tab.command('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': True})['data']
                (artifacts / (name + '.png')).write_bytes(base64.b64decode(data))

            def f1_unicode():
                # Virtual Files exercise backend metadata semantics independently
                # of an operating system's filesystem filename byte limits.
                cases = [('original-130', '😀' * 126 + '.txt'), ('ascii-255', 'a' * 251 + '.txt'),
                         ('bmp-255', '漢' * 251 + '.txt'), ('supplementary-204', '😀' * 200 + '.txt'),
                         ('mixed-255', 'a' * 125 + '😀' * 126 + '.txt'), ('combining-255', 'e\u0301' * 125 + 'x.txt')]
                for label, name in cases:
                    fresh();before = read_state();select([name])
                    check('F1 ' + label + ' selection retains exact filename', b.evaluate("document.querySelector('#upload-selection span').textContent.startsWith(" + json.dumps(name) + ")"))
                    b.click('#upload-submit')
                    b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing') || document.querySelector('#upload-status').textContent.includes('could not be confirmed')")
                    saved = read_state();batch_id = saved['batches'][-1]['id']
                    check('F1 ' + label + ' receipt is accepted without uncertain identity', "document.querySelector('#upload-status').textContent.includes('Waiting for server processing')", b)
                    check('F1 ' + label + ' creates one logical batch only', len(saved['batches']) == len(before['batches']) + 1)
                    fresh()
                    check('F1 ' + label + ' reload leaves valid upload controls usable', "!document.querySelector('#upload-files').disabled && !document.querySelector('#upload-selection').children.length", b)
                    b.evaluate("document.querySelector('#upload-recent button').focus()");b.key('Enter')
                    b.wait("!document.querySelector('#upload-check').disabled")
                    check('F1 saved recovery reads without resending original bytes', len(read_state()['batches']) == len(saved['batches']))
                    check('F1 saved recovery retains keyboard focus', "document.activeElement.id==='upload-status'", b)
                    check('F1 ' + label + ' shared publication succeeds', request('/__fixture/worker/', {'id': batch_id})['data']['state'] == 'succeeded')
                    b.click('#upload-check');b.wait("document.querySelector('#upload-status').textContent==='All files in this batch are published.' && !document.querySelector('#upload-check').disabled")
                    b.wait("[...document.querySelectorAll('#upload-current-documents a')].some(a=>a.textContent===" + json.dumps(name) + ")")
                    check('F1 ' + label + ' original filename identity survives publication', any(d['filename'] == name for d in read_state()['documents']))
                    b.click('#upload-check');b.wait("!document.querySelector('#upload-check').disabled")
                    check('F1 ' + label + ' reconciliation does not duplicate publication', len(read_state()['documents']) == len(before['documents']) + 1)
                    if label == 'original-130':
                        shot(b, 'f1-unicode-published');fresh();shot(b, 'f1-unicode-reloaded')
                fresh();count = len(read_state()['batches']);select(['😀' * 251 + '.txt'])
                # Valid code-point length is not permission to bypass Django's
                # separate multipart-header byte bound. Its rejection precedes
                # the upload service and must not reserve another intent.
                b.click('#upload-submit')
                b.wait("document.querySelector('#upload-status').textContent.includes('could not be safely displayed')")
                check('F1 existing multipart-header bound remains fail closed', len(read_state()['batches']) == count)
                fresh();count = len(read_state()['batches']);select(['😀' * 252 + '.txt'])
                check('F1 excessive code-point filename is rejected without another intent', "document.querySelector('#upload-files').getAttribute('aria-invalid')==='true' && document.querySelector('#upload-submit').disabled", b)
                check('F1 invalid filename initiates no batch', len(read_state()['batches']) == count)

            def f1_focus():
                def queued(label):
                    fresh();select([label + '.txt']);b.click('#upload-submit')
                    b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing') && !document.querySelector('#upload-cancel').disabled")
                    return read_state()['batches'][-1]['id']

                def cancel_key():
                    b.evaluate("document.querySelector('#upload-cancel').focus()");b.key('Enter')

                def terminal():
                    b.wait("document.querySelector('#upload-status').textContent.includes('Server cancellation confirmed') && !document.querySelector('#upload-new').disabled")

                queued('keyboard-cancel');cancel_key();terminal()
                check('F1 keyboard cancellation focuses visible stable status, never BODY', "document.activeElement.id==='upload-status' && document.activeElement.getClientRects().length>0 && !document.activeElement.closest('[inert],[hidden]')", b)
                shot(b, 'f1-keyboard-cancel-focus')
                b.key('Tab')
                check('F1 continued keyboard navigation remains in upload controls', "!!document.activeElement.closest('.upload-page') && document.activeElement.tagName!=='BODY'", b)
                stale = queued('stale-cancel');request('/__fixture/worker/', {'fault': 'bump-revision', 'id': stale});cancel_key()
                b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing') && !document.querySelector('#upload-cancel').disabled")
                check('F1 stale cancellation keeps nonterminal status focus', "document.activeElement.id==='upload-status' && document.querySelector('#upload-new').hidden", b)
                check('F1 stale cancellation does not claim terminal state', next(x for x in read_state()['batches'] if x['id'] == stale)['state'] == 'queued')
                b.click('#upload-cancel');terminal()
                failed = queued('failed-cancel');request('/__fixture/worker/', {'fault': 'reject-transition'});cancel_key()
                b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing') && !document.querySelector('#upload-cancel').disabled")
                check('F1 failed cancellation keeps appropriate focus without terminal destination', "document.activeElement.id==='upload-status' && document.querySelector('#upload-new').hidden", b)
                check('F1 failed cancellation leaves durable batch unchanged', next(x for x in read_state()['batches'] if x['id'] == failed)['state'] == 'queued')
                b.click('#upload-cancel');terminal()
                queued('delayed-cancel');request('/__fixture/worker/', {'fault': 'delay-transition'});cancel_key()
                b.wait("document.querySelector('#upload-status').textContent.includes('Requesting server cancellation')")
                check('F1 pending cancellation has stable nonterminal status focus', "document.activeElement.id==='upload-status' && document.querySelector('#upload-new').hidden", b)
                b.evaluate("document.querySelector('#upload-review').focus()");terminal()
                check('F1 delayed cancellation does not steal focus after user moves', "document.activeElement.id==='upload-review'", b)
                polling = queued('polling-focus');b.evaluate("document.querySelector('#upload-review').focus()")
                reads = len([x for x in read_state()['events'] if x['method'] == 'GET' and x['path'].endswith('/' + polling + '/')])
                b.wait("fetch('/__fixture/state/').then(r=>r.json()).then(s=>s.events.filter(x=>x.method==='GET'&&x.path.endsWith('/" + polling + "/')).length>" + str(reads) + ")")
                check('F1 automatic status update does not reset unrelated focus', "document.activeElement.id==='upload-review'", b)
                b.click('#upload-cancel');terminal()
                retried = queued('retry-focus');request('/__fixture/worker/', {'id': retried, 'fault': 'publication'});b.click('#upload-check')
                b.wait("!document.querySelector('#upload-retry').hidden && !document.querySelector('#upload-retry').disabled")
                b.evaluate("document.querySelector('#upload-retry').focus()");b.key('Enter')
                b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing') && !document.querySelector('#upload-cancel').disabled")
                check('F1 equivalent retry transition retains stable focus', "document.activeElement.id==='upload-status'", b)
                b.click('#upload-cancel');terminal();fresh()
                b.evaluate("document.querySelector('#upload-recent button').focus()");b.key('Enter')
                b.wait("!document.querySelector('#upload-check').disabled")
                check('F1 rebuilt saved-status control preserves keyboard destination', "document.activeElement.id==='upload-status'", b)
                queued('pointer-cancel');b.click('#upload-cancel');terminal()
                check('F1 pointer cancellation remains functional', "document.querySelector('#upload-status').textContent.includes('Server cancellation confirmed')", b)
                queued('retired-focus');request('/__fixture/worker/', {'fault': 'delay-transition'});cancel_key()
                b.wait("document.querySelector('#upload-status').textContent.includes('Requesting server cancellation')")
                b.evaluate("window.lateFocus=[];const focus=HTMLElement.prototype.focus;HTMLElement.prototype.focus=function(...args){lateFocus.push(this.id);return focus.apply(this,args)};dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
                b.evaluate("new Promise(resolve=>setTimeout(resolve,1250))")
                check('F1 retired interface receives no late focus or control revival', "lateFocus.length===0 && document.querySelector('#upload-files').disabled && document.querySelector('#upload-status').textContent.includes('closed')", b)
                fresh()

            if args.f1_only:
                (f1_unicode if args.f1_only == 'unicode' else f1_focus)()
                for proc in processes[1:]:
                    proc.terminate();proc.wait(timeout=10)
                print('COMPLETE focused F1 ' + args.f1_only + ' ' + str(len(results)) + ' assertions', flush=True)
                return

            check('metadata-only initial shell and accessible live feedback', "document.querySelector('#upload-status').getAttribute('aria-live')==='polite' && document.querySelector('#upload-files').getAttribute('aria-describedby').includes('upload-selection-error') && !document.querySelector('.upload-page a[href*=" + '"/media/"' + "]')", b)
            b.evaluate("document.querySelector('#upload-files').focus()")
            check('keyboard reaches native file picker with visible focus', "document.activeElement.id==='upload-files' && getComputedStyle(document.activeElement).outlineStyle!=='none'", b)
            # Actual native file-input assignment through CDP, followed by drop and remove.
            fixture_file = Path(directory) / 'picker.txt';fixture_file.write_text('Fictional picker bytes')
            root = b.command('DOM.getDocument')['root']['nodeId']
            node = b.command('DOM.querySelector', {'nodeId': root, 'selector': '#upload-files'})['nodeId']
            b.command('DOM.setFileInputFiles', {'nodeId': node, 'files': [str(fixture_file)]})
            check('native picker selection appears', "document.querySelector('#upload-selection').textContent.includes('picker.txt')", b)
            select(['drop.txt'], drop=True)
            check('drag-and-drop adds an independent file', "document.querySelectorAll('#upload-selection li').length===2", b)
            b.click('[data-remove-index="0"]')
            check('remove retains keyboard focus and remaining selection', "document.querySelectorAll('#upload-selection li').length===1 && document.activeElement.getAttribute('aria-label')==='Remove drop.txt'", b)
            b.click('[data-remove-index="0"]')
            select(['bad.exe'])
            check('client rejection announced and associated without request', "document.querySelector('#upload-files').getAttribute('aria-invalid')==='true' && document.querySelector('#upload-selection-error').textContent.includes('Choose PDF')", b)
            check('invalid selection created no batch', len(read_state()['batches']) == 0)
            select(['resume.txt', 'copy.txt'])
            check('corrected selection clears obsolete validation', "document.querySelector('#upload-files').getAttribute('aria-invalid')==='false'", b)
            # Observe native progress events independently of product code.
            b.evaluate("window.measured=[];const send=XMLHttpRequest.prototype.send;XMLHttpRequest.prototype.send=function(body){this.upload.addEventListener('progress',e=>measured.push({loaded:e.loaded,total:e.total,known:e.lengthComputable}));return send.call(this,body)}")
            b.evaluate("document.querySelector('#document-upload-form').requestSubmit();document.querySelector('#document-upload-form').requestSubmit()")
            b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing')")
            state = read_state();batch = state['batches'][0]['id']
            check('double submit creates exactly one accepted atomic batch', len(state['batches']) == 1 and len(state['documents']) == 0)
            check('submission leaves predictable status focus', "document.activeElement.id==='upload-status'", b)
            check('actual browser transfer measurements exist', "measured.some(e=>e.known&&e.loaded>0&&e.total>=e.loaded)", b)
            check('processing has no invented percentage or optimistic results', "!document.querySelector('#upload-progress').hasAttribute('value') && !document.querySelector('#upload-results').children.length", b)
            check('bounded disposable worker publishes through existing service', request('/__fixture/worker/', {'id': batch})['data']['state'] == 'succeeded')
            b.click('#upload-check');b.wait("document.querySelector('#upload-status').textContent==='All files in this batch are published.'")
            b.wait("document.querySelectorAll('#upload-current-documents [data-document-id]').length===2")
            state = read_state()
            check('equal bytes preserve distinct document identities and association', len({d['id'] for d in state['documents']}) == 2 and all(d['application_id'] == info['application'] for d in state['documents']))
            check('metadata refresh reflects derivation with no delivery URLs', "document.querySelector('#upload-application-status').textContent.includes('drafted') && [...document.querySelectorAll('#upload-current-documents a')].every(a=>/^\\/app\\/w\\/\\d+\\/documents\\/\\d+\\/$/.test(a.pathname))", b)
            shot(b, 'desktop-light-published')
            b.click('#upload-new');select(['needs-review.txt']);b.click('#upload-submit')
            b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing')")
            held = read_state()['batches'][-1]['id']
            check('fixture fault retains atomicity and explicit review state', request('/__fixture/worker/', {'id': held, 'fault': 'publication'})['data']['state'] == 'awaiting_action')
            b.click('#upload-check');b.wait("!document.querySelector('#upload-retry').hidden")
            b.click('#upload-retry');b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing')")
            check('explicit retry then shared worker succeeds', request('/__fixture/worker/', {'id': held})['data']['state'] == 'succeeded')
            b.click('#upload-check');b.wait("document.querySelector('#upload-status').textContent==='All files in this batch are published.'")
            b.click('#upload-new');select(['cancel.txt']);b.click('#upload-submit')
            b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing')")
            b.click('#upload-cancel');b.wait("document.querySelector('#upload-status').textContent.includes('Server cancellation confirmed')")
            check('durable cancellation does not publish selected bytes', len(read_state()['documents']) == 3)
            fresh();select(['invalid.docx'])
            b.click('#upload-submit');b.wait("document.querySelector('#upload-status').textContent.includes('server rejected')")
            check('server validates content despite allowed extension', len(read_state()['batches']) == 3 and len(read_state()['documents']) == 3)
            fresh()
            request('/__fixture/worker/', {'fault': 'next-response'})
            select(['uncertain.txt']);b.click('#upload-submit')
            b.wait("document.querySelector('#upload-status').textContent.includes('Waiting for server processing')")
            uncertain = read_state()['batches'][-1]['id']
            check('lost acceptance receipt reconciles original intent without repost', len(read_state()['batches']) == 4 and len(read_state()['documents']) == 3)
            fresh()
            check('reload loses original selection and does not resubmit', "!document.querySelector('#upload-selection').children.length && document.querySelector('#upload-submit').disabled", b)
            b.click('#upload-recent button');b.wait("!document.querySelector('#upload-cancel').hidden && !document.querySelector('#upload-cancel').disabled")
            check('saved activity is read-only recovery after reload', len(read_state()['batches']) == 4)
            b.click('#upload-cancel');b.wait("document.querySelector('#upload-status').textContent.includes('Server cancellation confirmed')")
            check('recovered batch cancellation has no publication', any(x['id'] == uncertain and x['state'] == 'cancelled' for x in read_state()['batches']) and len(read_state()['documents']) == 3)
            fresh();select(['retire.txt']);before = len(read_state()['events'])
            b.evaluate("dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
            check('page retirement clears selection and blocks stale controls', "document.querySelector('#upload-files').disabled && !document.querySelector('#upload-selection').children.length && document.querySelector('#upload-status').textContent.includes('closed')", b)
            b.evaluate("document.querySelector('#document-upload-form').requestSubmit()")
            check('retired page sends no mutation', len(read_state()['events']) == before)
            fresh()
            b.click('#account-trigger');b.click('[data-theme-set="dark"]');b.key('Escape')
            check('existing dark theme applies to upload workspace', "document.documentElement.dataset.theme==='dark'", b)
            b.command('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': False})
            check('narrow dark layout stays within viewport', "document.documentElement.scrollWidth<=innerWidth && document.querySelector('#upload-files').getBoundingClientRect().right<=innerWidth", b)
            shot(b, 'narrow-dark')
            z = browser(True)
            zooms = []
            for width in [1280, 640]:
                z.command('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 1000, 'deviceScaleFactor': 1, 'mobile': False})
                measured = z.evaluate('({width:innerWidth,dpr:devicePixelRatio,scale:visualViewport.scale,scroll:document.documentElement.scrollWidth})')
                zooms.append(measured)
                check('actual 200% browser zoom fits at width ' + str(width), measured['dpr'] == 2 and measured['scale'] == 1 and abs(measured['width'] - width/2) <= 1 and measured['scroll'] <= measured['width'])
                z.evaluate("document.querySelector('#upload-files').focus()")
                check('zoom preserves keyboard picker focus', "document.activeElement.id==='upload-files'", z)
                shot(z, 'zoom200-' + str(width))
            (artifacts / 'zoom.json').write_text(json.dumps(zooms, indent=2))
            f1_unicode();f1_focus()
            check('no uncaught browser exceptions', all(not t.exceptions for t in tabs))
            # Stop only owned disposable browsers before removing their profiles.
            for proc in processes[1:]:
                proc.terminate();proc.wait(timeout=10)
        print('COMPLETE ' + str(len(results)) + ' assertions', flush=True)
    finally:
        for tab in tabs:
            tab.sock.close()
        for proc in reversed(processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill();proc.wait()
        for stream in handles:
            stream.close()
        (artifacts / 'results.json').write_text(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
