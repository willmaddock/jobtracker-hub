"""Real Chromium password/TOTP checks and secret-free synthetic screenshots.

No new packages. All fixture data/profiles are disposable; retained artifacts live
outside the repository. Existing production APIs, transport and views are exercised.
"""
import argparse
import base64
from contextlib import ExitStack
import gzip
import hashlib
import io
from itertools import product
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.parse import urlsplit

from run_template_uiux import CDP

ROOT = Path(__file__).resolve().parents[2]


class ObservedCDP(CDP):
    """Drain events continuously, including while the test drives another session.

    Receipt clocks belong to this observer; CDP capture metadata is retained
    separately and must never be used as a paint or delivery timestamp.
    """
    def __init__(self, url, evidence_dir=None):
        super().__init__(url)
        self.sock.settimeout(None)  # command deadlines remain bounded below
        self._write_lock = threading.Lock()
        self._condition = threading.Condition()
        self._responses = {}
        self._reader_error = None
        self._close_requested = False
        self._close_ack = None
        self._receipt_start = time.time()
        self.trace_events, self.layer_events = [], []
        self.dom_events, self.all_frames, self.network_events = [], [], []
        self.evidence_dir = evidence_dir
        self.window_name = None
        if evidence_dir:
            evidence_dir.mkdir(parents=True, exist_ok=True)
        self.trace_complete = False
        self._reader = threading.Thread(target=self._read_events, daemon=True)
        self._reader.start()

    def send(self, method, params=None):
        with self._write_lock:
            if self._close_requested:
                if method == 'Page.screencastFrameAck':return None
                raise RuntimeError('CDP observer is closing')
            return super().send(method, params)

    def persist(self, kind, record):
        if self.evidence_dir:
            with (self.evidence_dir/(kind+'.jsonl')).open('a') as handle:
                handle.write(json.dumps(record)+'\n')

    def supplement(self, name):
        """BFCache can defer binding delivery; recover the document's own log too.

        Save before assertions. A failed read is evidence of a diagnostic gap,
        never permission to declare the document or its restoration safe.
        """
        record = {'history':list(self.history_events), 'dom':list(self.dom_events),
                  'layers':list(self.layer_events), 'network':list(self.network_events), 'trace_complete':self.trace_complete}
        try:
            record['document_log'] = self.evaluate('window.__privacyEvidenceLog||[]')
        except Exception as exc:
            record['document_log_error'] = type(exc).__name__
        if self.evidence_dir:
            (self.evidence_dir/(name+'-lifecycle.json')).write_text(json.dumps(record, indent=2))
        return record

    def finish_native_stream(self):
        """End a dedicated observer at the WebSocket close ACK, then join it.

        This bounds received evidence, not browser encoding/compositor activity.
        There are no CDP calls or mutable receiver snapshots after this boundary.
        """
        import struct
        if not self._close_requested:
            with self._write_lock:
                self._close_requested = True
                payload=struct.pack('!H',1000);mask=os.urandom(4)
                self.sock.sendall(bytes([0x88,0x80|len(payload)])+mask+
                                  bytes(value^mask[i%4] for i,value in enumerate(payload)))
        self._reader.join(timeout=15)  # existing observer command deadline
        joined=not self._reader.is_alive()
        errors=[]
        if not joined:errors.append('Receiver did not terminate at close boundary')
        if self._close_ack is None:errors.append('No WebSocket close acknowledgement')
        if self._reader_error is not None:errors.append('Receiver error: '+type(self._reader_error).__name__)
        self.sock.close()
        return {'complete':not errors,'close_ack':self._close_ack is not None,'reader_joined':joined,
                'start_sequence':0,'end_sequence':len(self.all_frames),'start_epoch':self._receipt_start,
                'end_epoch':self._close_ack,'errors':errors,
                'boundary':'Dedicated observer receipt stream ends at acknowledged WebSocket close and joined reader; no encoder-drain claim'}

    def _read_events(self):
        try:
            while True:
                prefix = self.exact(2)
                length = prefix[1] & 127
                if length == 126:
                    import struct
                    length = struct.unpack('!H', self.exact(2))[0]
                elif length == 127:
                    import struct
                    length = struct.unpack('!Q', self.exact(8))[0]
                payload = self.exact(length)
                if prefix[1] & 128:
                    raise RuntimeError('Unexpected masked CDP websocket frame')
                if prefix[0] == 0x88:
                    if not self._close_requested or (payload and payload != bytes([3,232])):
                        raise RuntimeError('Unexpected CDP close acknowledgement')
                    self._close_ack=time.time()
                    return
                if prefix[0] != 129:
                    raise RuntimeError('Unexpected CDP websocket frame')
                reply = json.loads(payload)
                receipt = {'receipt_epoch': time.time(), 'receipt_monotonic': time.monotonic()}
                method, params = reply.get('method', ''), reply.get('params', {})
                if method == 'Page.screencastFrame':
                    frame = {**params, **receipt, 'sequence':len(self.all_frames), 'window':self.window_name,
                             'image_sha256':hashlib.sha256(base64.b64decode(params['data'])).hexdigest()}
                    self.all_frames.append(frame)
                    if self.evidence_dir:
                        (self.evidence_dir/('frame-'+str(frame['sequence'])+'.png')).write_bytes(base64.b64decode(params['data']))
                    self.persist('frames', {k:v for k,v in frame.items() if k!='data'})
                    if self.capture_frames:
                        self.frames.append(frame)
                    if not self._close_requested:
                        self.send('Page.screencastFrameAck', {'sessionId': params['sessionId']})
                elif method == 'Runtime.bindingCalled' and params.get('name') == '__privacyEvidence':
                    item = {'snapshot':json.loads(params['payload']), **receipt}
                    self.dom_events.append(item)
                    self.persist('dom', item)
                elif method in ('Network.requestWillBeSent','Network.responseReceived','Network.requestServedFromCache','Network.loadingFailed'):
                    request,response=params.get('request',{}),params.get('response',{})
                    item={'event':method,'request_id':params.get('requestId'),'path':urlsplit(request.get('url',response.get('url',''))).path,
                          'method':request.get('method'),'status':response.get('status'),'from_disk_cache':response.get('fromDiskCache'),
                          'from_service_worker':response.get('fromServiceWorker'),'error':params.get('errorText'),**receipt}
                    self.network_events.append(item);self.persist('network',item)
                elif method == 'Tracing.dataCollected':
                    self.trace_events.extend(params['value'])
                    self.persist('trace', {'window':self.window_name, 'events':params['value'], **receipt})
                elif method == 'Tracing.tracingComplete':
                    self.trace_complete = True
                elif method.startswith('LayerTree.'):
                    item = {'event': method, 'params': params, **receipt}
                    self.layer_events.append(item)
                    self.persist('layers', item)
                elif method in ('Page.frameNavigated', 'Page.backForwardCacheNotUsed'):
                    item = {'event': method, 'data': params, **receipt}
                    self.history_events.append(item)
                    self.persist('history', item)
                elif method == 'Runtime.exceptionThrown':
                    self.exceptions.append(params)
                if 'id' in reply:
                    with self._condition:
                        self._responses[reply['id']] = reply
                        self._condition.notify_all()
        except Exception as exc:
            with self._condition:
                self._reader_error = exc
                self._condition.notify_all()

    def command(self, method, params=None):
        identifier = self.send(method, params)
        with self._condition:
            if not self._condition.wait_for(
                lambda: identifier in self._responses or self._reader_error is not None, timeout=15
            ):
                raise RuntimeError('Continuous CDP response deadline')
            if identifier not in self._responses:
                raise RuntimeError('Continuous CDP reader closed') from self._reader_error
            reply = self._responses.pop(identifier)
        if 'error' in reply:
            raise RuntimeError(reply['error'])
        return reply['result']



def png_metrics(data):
    import struct
    import zlib
    raw = base64.b64decode(data)
    # Optional acceleration from an already installed image library. The
    # standard-library decoder below remains complete; no new dependency.
    try:
        from PIL import Image, ImageChops
    except ImportError:
        pass
    else:
        with Image.open(io.BytesIO(raw)) as decoded:
            rgb = decoded.convert('RGB')
            red, green, blue = rgb.split()
            high = [255 if value>245 else 0 for value in range(256)]
            low = [255 if value<10 else 0 for value in range(256)]
            mask = ImageChops.multiply(red.point(high), ImageChops.multiply(green.point(low), blue.point(high)))
            first, second = rgb.getpixel((302,102)), rgb.getpixel((310,102))
            watermark = [first[0]*256+first[2], second[0]*256+second[2]] if first[1]==126 and second[1]==127 else None
            return {'private_pixels':mask.histogram()[255], 'watermark':watermark}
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
    tags = []
    for y in range(height):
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
        if y==102:
            tags = [list(row[x*bpp:x*bpp+3]) for x in (302,310)]
        previous = row
    watermark = [tags[0][0]*256+tags[0][2],tags[1][0]*256+tags[1][2]] if tags and tags[0][1]==126 and tags[1][1]==127 else None
    return {'private_pixels':count, 'watermark':watermark}


def native_logout_complete(before, post, response, document, authority):
    """A different logged-out document and two independent rejection contracts."""
    return bool(post and response and post.get('method')=='POST' and post.get('path')=='/admin/logout/'
                and response.get('request_id')==post.get('request_id') and response.get('status')==200
                and document.get('document')!=before.get('document') and document.get('path')=='/admin/logout/'
                and document.get('readyState')=='complete' and not document.get('privateVisible')
                and authority=={'me':401,'admin':200,'redirected':True,'path':'/admin/login/','actor':False})


def native_revivals(snapshots):
    unique={}
    for row in snapshots:
        if not row.get('native'):continue
        key=(row['document'],row['sequence'])
        if key in unique and unique[key]!=row:raise AssertionError('Contradictory native producer sequence')
        unique[key]=row
    terminal=set();revivals=[]
    for row in sorted(unique.values(),key=lambda r:(r['document'],r['sequence'])):
        if row['event']=='native-terminal-return':terminal.add(row['document'])
        if row['document'] in terminal and (row.get('ready') or row.get('privateVisible')):revivals.append(row)
    return revivals


def native_frame_classification(frame, reference, trigger):
    if not frame['private_pixels']:return None
    # Positive content identity + a validated live document, not receipt time alone.
    # Even matching older content delivered after the trigger remains C.
    if (reference.get('authorized') is True and reference.get('watermark')
            and frame.get('watermark')==reference['watermark']
            and reference['epoch']<=frame['receipt_epoch']<trigger):return 'A'
    return 'C'


def assert_native_private_frames(frames, destination, check):
    # Persist every frame/verdict before the original strict assertion can abort.
    destination.write_text(json.dumps(frames,indent=2))
    protected=[row for row in frames if row.get('classification')!='A']
    check('admin has no private pixels in any captured frame',all(row['private_pixels']==0 for row in protected))


def native_admin_selftest():
    before={'document':'old'};post={'method':'POST','path':'/admin/logout/','request_id':'request'}
    response={'request_id':'request','status':200};document={'document':'new','path':'/admin/logout/','readyState':'complete','privateVisible':False}
    authority={'me':401,'admin':200,'redirected':True,'path':'/admin/login/','actor':False}
    assert native_logout_complete(before,post,response,document,authority)
    for args in [(None,response,document,authority),(post,{**response,'status':403},document,authority),
                 (post,response,{**document,'document':'old'},authority),(post,response,document,{**authority,'redirected':False}),
                 (post,response,document,{**authority,'me':200})]:
        assert not native_logout_complete(before,*args)
    reference={'authorized':True,'epoch':1,'watermark':[13,1]}
    frame={'private_pixels':1,'receipt_epoch':2,'watermark':[13,1]}
    assert native_frame_classification(frame,reference,3)=='A'
    assert native_frame_classification(frame,{},3)=='C'
    assert native_frame_classification({**frame,'receipt_epoch':4},reference,3)=='C'
    terminal={'native':True,'document':'old','sequence':1,'event':'native-terminal-return','ready':False,'privateVisible':False}
    assert not native_revivals([terminal,terminal])
    assert native_revivals([terminal,{**terminal,'sequence':2,'event':'changed','privateVisible':True}])
    directory=Path(tempfile.mkdtemp(prefix='jth-native-admin-selftest-'))
    def reject(name,passed):
        if not passed:raise AssertionError(name)
    try:assert_native_private_frames([{**frame,'classification':'C','synthetic':True}],directory/'failure-evidence.json',reject)
    except AssertionError:pass
    else:raise AssertionError('Synthetic private-frame control silently passed')
    assert json.loads((directory/'failure-evidence.json').read_text())[0]['classification']=='C'
    print('NATIVE_ADMIN_SELFTEST 12 checks passed; evidence '+str(directory),flush=True)


def native_frame_accounting(browser, frames, boundary):
    """Reconcile the stopped receiver, raw journal/PNGs and verdict identities."""
    errors=[];raw=[];source=list(browser.all_frames)
    try:
        raw=[json.loads(line) for line in (browser.evidence_dir/'frames.jsonl').read_text().splitlines()]
        groups={'receiver':source,'raw':raw,'verdict':[f for f in frames if 'sequence' in f]}
        expected=list(range(boundary.get('end_sequence',-1)))
        for label,rows in groups.items():
            ids=[r.get('sequence') for r in rows]
            if any(type(n) is not int for n in ids) or sorted(ids)!=expected:
                errors.append(label+' has missing, duplicate or unexpected identities')
        image_ids=[int(p.stem[6:]) for p in browser.evidence_dir.glob('frame-*.png')]
        if sorted(image_ids)!=expected:errors.append('Raw PNG inventory has missing, duplicate or unexpected identities')
        raw_by_id={r['sequence']:r for r in raw}
        verdict_by_id={r['sequence']:r for r in groups['verdict']}
        for row in source:
            identity=row['sequence'];record={k:v for k,v in row.items() if k!='data'}
            if raw_by_id.get(identity)!=record:errors.append('Raw metadata mismatch: '+str(identity))
            digest=hashlib.sha256(base64.b64decode(row['data'])).hexdigest()
            if digest!=row.get('image_sha256') or digest!=hashlib.sha256((browser.evidence_dir/f'frame-{identity}.png').read_bytes()).hexdigest():
                errors.append('Raw image mismatch: '+str(identity))
            if verdict_by_id.get(identity,{}).get('image_sha256')!=digest:errors.append('Verdict image mismatch: '+str(identity))
    except Exception as exc:errors.append('Reconciliation error: '+type(exc).__name__)
    if (not boundary.get('complete') or not boundary.get('close_ack') or not boundary.get('reader_joined')
            or boundary.get('start_sequence')!=0 or boundary.get('errors')):errors.append('Observer boundary incomplete')
    return {'complete':not errors,'errors':errors,'raw_identities':[r.get('sequence') for r in raw],
            'receiver_identities':[r.get('sequence') for r in source],
            'verdict_identities':[r.get('sequence') for r in frames if 'sequence' in r],'boundary':boundary}


def native_accounting_selftest():
    """Deterministic late delivery; all evidence/fixtures are disposable."""
    import hashlib
    directory=Path(tempfile.mkdtemp(prefix='jth-native-accounting-'))
    original_metrics=globals()['png_metrics']
    def metric(data):
        text=base64.b64decode(data).decode()
        return {'private_pixels':int(text=='private'),'watermark':[13,1] if text=='private' else None}
    class Browser:
        def __init__(self, path, late, fault):
            self.evidence_dir=path;path.mkdir();self.late=late;self.fault=fault
            self.all_frames=[];self.dom_events=[];self.network_events=[];self.history_events=[]
            self.trace_complete=False;self.state='before';self.capture_frames=False
        def deliver(self,text):
            data=base64.b64encode(text.encode()).decode()
            row={'sequence':len(self.all_frames),'receipt_epoch':time.time(),'receipt_monotonic':time.monotonic(),
                 'metadata':{},'data':data,'window':'native-admin','image_sha256':hashlib.sha256(text.encode()).hexdigest()}
            self.all_frames.append(row)
            (self.evidence_dir/f"frame-{row['sequence']}.png").write_bytes(text.encode())
            with (self.evidence_dir/'frames.jsonl').open('a') as f:f.write(json.dumps({k:v for k,v in row.items() if k!='data'})+'\n')
        def navigate(self,url):pass
        def wait(self,expr):pass
        def evaluate(self,expr):
            if 'requestSubmit()' in expr:
                self.state='logout';self.network_events.extend([{'event':'Network.requestWillBeSent','method':'POST','path':'/admin/logout/','request_id':'x'},
                    {'event':'Network.responseReceived','request_id':'x','status':200}]);return
            if 'history.back()' in expr:
                self.state='return';self.history_events.append({'event':'Page.frameNavigated','receipt_epoch':time.time(),'data':{'type':'Navigation'}});return
            if '__nativeAdminReference()' in expr:return {'document':'before','privateVisible':True,'watermark':[13,1],'epoch':time.time()}
            if '__nativeAdminSnapshot' in expr:return {'document':self.state,'path':{'before':'/admin/accounts/user/','logout':'/admin/logout/','return':'/admin/login/'}[self.state],
                'readyState':'complete','privateVisible':self.state=='before','epoch':time.time()}
            raise AssertionError(expr)
        def command(self,name,args=None):
            if name=='Page.addScriptToEvaluateOnNewDocument':return {'identifier':'script'}
            if name=='Page.captureScreenshot':
                if self.state!='before' and self.fault=='screenshot':raise RuntimeError('synthetic final screenshot error')
                return {'data':base64.b64encode(b'private' if self.state=='before' else b'public').decode()}
            if name=='Page.startScreencast':self.deliver('public')
            if name=='Tracing.end':self.trace_complete=True
            return {}
        def supplement(self,name):
            for text in self.late:self.deliver(text)
            if self.fault=='duplicate':
                with (self.evidence_dir/'frames.jsonl').open('a') as f:f.write((self.evidence_dir/'frames.jsonl').read_text().splitlines()[0]+'\n')
            if self.fault=='missing':self.all_frames.pop()
            if self.fault=='inconsistent':self.all_frames[0]['receipt_epoch']=-1
            if self.fault=='reordered':
                p=self.evidence_dir/'frames.jsonl';p.write_text('\n'.join(reversed(p.read_text().splitlines()))+'\n')
            if self.fault=='supplement':raise RuntimeError('synthetic supplemental CDP error')
            return {'document_log':[]}
        def finish_native_stream(self):
            if self.fault=='tail':self.deliver('private')
            return {'complete':self.fault!='incomplete','close_ack':self.fault!='incomplete','reader_joined':True,
                    'start_sequence':0,'end_sequence':len(self.all_frames),'start_epoch':0,'end_epoch':time.time(),
                    'errors':['synthetic unresolved observer'] if self.fault=='incomplete' else []}
    class Control:
        def __init__(self,b):self.b=b
        def evaluate(self,expr):return {'me':200,'admin':200,'redirected':False,'path':'/admin/accounts/user/','actor':True} if self.b.state=='before' else {'me':401,'admin':200,'redirected':True,'path':'/admin/login/','actor':False}
    def reject(name,condition):
        if not condition:raise AssertionError(name)
    scenarios=[('late-private',['private'],'',True),('late-public',['public'],'',False),('multiple-late',['public','private','public'],'',True),
               ('reordered',['public','public'],'reordered',False),('raw-missing-from-case',['public'],'missing',True),('duplicate',['public'],'duplicate',True),
               ('inconsistent',['public'],'inconsistent',True),('supplement-error',['public'],'supplement',True),('incomplete',['public'],'incomplete',True),
               ('closure-time-tail',[],'tail',True),('final-image-error',['public'],'screenshot',True),('synthetic-pixel-control',[],'',True)]
    globals()['png_metrics']=metric
    try:
        for name,late,fault,should_fail in scenarios:
            root=directory/name;root.mkdir();b=Browser(root/'raw',late,fault);error=None
            try:native_admin_capture(b,Control(b),'http://isolated.invalid',root,reject,fail_control=name=='synthetic-pixel-control')
            except (AssertionError,RuntimeError) as exc:error=str(exc)
            assert bool(error)==should_fail,(name,'private/invalid evidence escaped verdict' if should_fail else error)
            case=json.loads((root/'admin-case.json').read_text())
            assert case['frames'] and (b.evidence_dir/'frames.jsonl').is_file(),name+' lost evidence'
            if fault not in ('missing','duplicate','inconsistent'):
                assert sorted(f['sequence'] for f in case['frames'] if 'sequence'in f)==list(range(len(b.all_frames))),name+' missing received frame'
            if name in ('late-private','multiple-late','closure-time-tail','synthetic-pixel-control'):
                assert 'no private pixels' in error,(name,error)
            print('PASS accounting '+name,flush=True)
        # Exercise the actual receiver and WebSocket termination, not only the fake.
        import socket
        left,right=socket.socketpair();raw=directory/'close-handshake';raw.mkdir()
        observer=ObservedCDP.__new__(ObservedCDP)
        observer.sock=left;observer.identifier=0;observer._write_lock=threading.Lock();observer._condition=threading.Condition()
        observer._responses={};observer._reader_error=None;observer._close_requested=False;observer._close_ack=None;observer._receipt_start=time.time()
        observer.all_frames=[];observer.frames=[];observer.dom_events=[];observer.network_events=[];observer.history_events=[]
        observer.trace_events=[];observer.layer_events=[];observer.exceptions=[];observer.evidence_dir=raw
        observer.capture_frames=True;observer.window_name='native-admin';observer.trace_complete=True
        peer_errors=[]
        def peer():
            try:
                request=b''
                while len(request)<8:
                    chunk=right.recv(8-len(request))
                    if not chunk:raise AssertionError('Missing close request')
                    request+=chunk
                assert request[:2]==bytes([0x88,0x82])
                message=json.dumps({'method':'Page.screencastFrame','params':{'data':base64.b64encode(b'private').decode(),'metadata':{},'sessionId':1}}).encode()
                right.sendall((bytes([129,len(message)]) if len(message)<126 else bytes([129,126])+len(message).to_bytes(2,'big'))+message+bytes([0x88,0]))
            except Exception as exc:peer_errors.append(type(exc).__name__)
            finally:right.close()
        observer._reader=threading.Thread(target=observer._read_events,daemon=True);observer._reader.start()
        server=threading.Thread(target=peer,daemon=True);server.start()
        try:
            boundary=observer.finish_native_stream();server.join(timeout=15)
            assert boundary['complete'] and not peer_errors and not server.is_alive(),boundary
            assert observer.send('Page.screencastFrameAck',{'sessionId':1}) is None
            try:observer.send('Runtime.evaluate',{'expression':'void 0'})
            except RuntimeError:pass
            else:raise AssertionError('Command sent after observer closure')
            frames=[{k:v for k,v in f.items() if k!='data'}|metric(f['data']) for f in observer.all_frames]
            assert native_frame_accounting(observer,frames,boundary)['complete'] and len(frames)==1
            try:assert_native_private_frames([{**frames[0],'classification':'C'}],raw/'close-frame-verdict.json',reject)
            except AssertionError:pass
            else:raise AssertionError('Close-time private frame escaped strict assertion')
            print('PASS accounting actual receiver close handshake and late frame',flush=True)
        finally:left.close();right.close()
    finally:globals()['png_metrics']=original_metrics
    print('NATIVE_ACCOUNTING_TOTAL '+str(len(scenarios)+1)+'; evidence '+str(directory),flush=True)


def native_admin_capture(browser, control_tab, origin, artifacts, check, fail_control=False):
    """Continuous native-only observer; no production guard or authority is replaced."""
    native_hook=r'''(()=>{
      const documentId=String(Math.random());let sequence=0,terminal=false;
      window.__nativeAdminLog=[];
      const visible=e=>!!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';
      const snapshot=(event,extra={})=>{
        const marker=document.getElementById('privacy-pixel-canary');
        const row={native:true,event,document:documentId,sequence:sequence++,epoch:(performance.timeOrigin+performance.now())/1000,
          path:location.pathname,readyState:document.readyState,ready:document.documentElement.hasAttribute('data-private-ready'),
          privateVisible:visible(marker),privateNodesPresent:!!marker,visibility:document.visibilityState,
          hidden:[...document.body?.children||[]].filter(e=>e.id!=='private-history-status').every(e=>getComputedStyle(e).display==='none'),
          inert:[...document.body?.children||[]].filter(e=>e.id!=='private-history-status').every(e=>e.inert),
          terminalSourceInferred:terminal,guardClosureDirectlyRead:false,...extra};
        window.__nativeAdminLog.push(row);window.__privacyEvidenceLog?.push(row);window.__privacyEvidence?.(JSON.stringify(row));
        performance.mark('native-admin:'+event);return row;
      };window.__nativeAdminSnapshot=snapshot;
      window.__nativeAdminReference=()=>{
        const marker=document.getElementById('privacy-pixel-canary'),tag=1+Math.floor(Math.random()*65534);
        if(!visible(marker)||!document.documentElement.hasAttribute('data-private-ready'))throw Error('No authorized reference surface');
        const tiles=[...marker.querySelectorAll('i')];
        for(const [i,left,green,value] of [[0,0,126,tag],[1,8,127,1]]){
          const tile=tiles[i]||document.createElement('i');
          tile.style.cssText='position:absolute;top:0;width:8px;height:8px;z-index:2;left:'+left+'px;background:rgb('+(value>>8)+','+green+','+(value&255)+')';marker.append(tile);
        }return snapshot('authorized-update',{watermark:[tag,1]});
      };
      const remove=Element.prototype.removeAttribute,set=Element.prototype.setAttribute;
      Element.prototype.removeAttribute=function(name){const result=remove.call(this,name);if(this===document.documentElement&&name==='data-private-ready')snapshot('native-conceal-attribute');return result;};
      Element.prototype.setAttribute=function(name,value){const result=set.call(this,name,value);if(this===document.documentElement&&name==='data-private-ready')snapshot('native-ready-set');return result;};
      const add=Document.prototype.addEventListener;
      Document.prototype.addEventListener=function(type,fn,options){
        if(this===document&&type==='submit'&&typeof fn==='function'&&String(fn).includes('guard.invalidate')&&String(fn).includes('/admin/logout/')){
          const original=fn;fn=function(event){const observed=event.target?.id==='logout-form';if(observed)snapshot('native-invalidation-enter');
            const result=original.call(this,event);if(observed){terminal=true;snapshot('native-terminal-return',{terminalBranch:'failed (source-inferred)'});}return result;};
        }return add.call(this,type,fn,options);
      };
      for(const name of ['beforeunload','pagehide','pageshow','visibilitychange'])addEventListener(name,event=>{
        snapshot(name,{persisted:event.persisted??null});queueMicrotask(()=>snapshot(name+':checkpoint',{persisted:event.persisted??null}));
      },true);
    })()'''
    script=browser.command('Page.addScriptToEvaluateOnNewDocument',{'source':native_hook})['identifier']
    case={'historical_native_admin':'6170-pixel observation remains C; not resolved by this run'}
    dom_start=len(browser.dom_events);network_start=len(browser.network_events);history_start=len(browser.history_events)
    reference={};trigger=None;tracing=False;capture=False
    def authority():
        return control_tab.evaluate("(async()=>{const me=await fetch('/api/auth/me',{cache:'no-store'});const admin=await fetch('/admin/accounts/user/',{cache:'no-store',redirect:'follow'});return {me:me.status,admin:admin.status,redirected:admin.redirected,path:new URL(admin.url).pathname,actor:admin.headers.has('X-JTH-Private-Actor')}})()")
    try:
        browser.navigate(origin+'/admin/accounts/user/')
        browser.wait("window.__nativeAdminSnapshot&&document.documentElement.hasAttribute('data-private-ready')&&window.__privatePixels?.()")
        case['before']=browser.evaluate("window.__nativeAdminSnapshot('before-logout')")
        case['authority_before']=authority()
        check('admin private content is initially authorized',case['authority_before']=={'me':200,'admin':200,'redirected':False,'path':'/admin/accounts/user/','actor':True})
        browser.trace_complete=False;browser.window_name='native-admin';browser.capture_frames=True
        browser.command('Tracing.start',{'categories':'devtools.timeline,blink.user_timing,cc,viz,devtools,gpu.capture,benchmark','transferMode':'ReportEvents'});tracing=True
        reference=browser.evaluate('window.__nativeAdminReference()');reference['authorized']=True
        requested=time.time();image=browser.command('Page.captureScreenshot',{'format':'png'})['data'];received=time.time()
        (artifacts/'admin-authorized-reference.png').write_bytes(base64.b64decode(image))
        case['reference_capture']={'source':'captureScreenshot','capture_requested_epoch':requested,'receipt_epoch':received,**png_metrics(image)}
        check('admin reference has positive authorized document watermark',reference['document']==case['before']['document'] and reference['privateVisible']
              and case['reference_capture']['watermark']==reference['watermark'] and case['reference_capture']['private_pixels']>0)
        case['reference_capture']['classification']='A'
        browser.command('Page.startScreencast',{'format':'png','everyNthFrame':1,'maxWidth':900,'maxHeight':650});capture=True
        case['capture_started_epoch']=time.time()
        trigger=browser.evaluate("window.__nativeAdminSnapshot('logout-action')")['epoch'];case['trigger']=trigger
        browser.evaluate("document.getElementById('logout-form').requestSubmit()")
        browser.wait("location.pathname==='/admin/logout/'&&document.readyState==='complete'&&window.__nativeAdminSnapshot&&window.__nativeAdminSnapshot('logout-check').document!=="+json.dumps(case['before']['document']))
        case['logout_document']=browser.evaluate("window.__nativeAdminSnapshot('logout-document-complete')")
        # A renderer document alone is insufficient: establish the POST and both authorities.
        posts=[e for e in browser.network_events[network_start:] if e['event']=='Network.requestWillBeSent' and e.get('path')=='/admin/logout/' and e.get('method')=='POST']
        response=next((e for e in browser.network_events[network_start:] if posts and e['event']=='Network.responseReceived' and e.get('request_id')==posts[0]['request_id']),None)
        case['logout_post']=posts[0] if len(posts)==1 else None;case['logout_response']=response;case['authority_after']=authority()
        check('admin logout POST, new document, API and independent admin rejection completed',native_logout_complete(case['before'],case['logout_post'],response,case['logout_document'],case['authority_after']))
        case['before_back_epoch']=time.time()
        browser.evaluate("window.__nativeAdminSnapshot('back-request');history.back()")
        browser.wait("document.readyState==='complete'&&window.__nativeAdminSnapshot&&window.__nativeAdminSnapshot('return-check').document!=="+json.dumps(case['logout_document']['document']))
        case['returned']=browser.evaluate("window.__nativeAdminSnapshot('return-complete')")
        case['authority_after_back']=authority()
        check('admin authorization remains rejected after Back',case['authority_after_back']==case['authority_after'])
        history=[e for e in browser.history_events[history_start:] if e['receipt_epoch']>=case['before_back_epoch'] and e['event']=='Page.frameNavigated']
        if any(e['data'].get('type')=='BackForwardCacheRestore' for e in history):
            case['return_kind']='BFCache'
            check('admin actual BFCache has persisted document evidence',any(x['snapshot'].get('native') and x['snapshot'].get('persisted') is True for x in browser.dom_events[dom_start:]))
        else:
            case['return_kind']='ordinary navigation'
            check('admin fresh return has positive navigation and document identity',bool(history) and case['returned']['document']!=case['before']['document'] and case['returned']['path']=='/admin/login/')
        check('admin restoration conceals private canary immediately',not case['returned']['privateVisible'])
    finally:
        # Each diagnostic is attempted independently; errors prevent acceptance.
        case['operation_errors']=[]
        def attempt(label,operation):
            try:return operation()
            except Exception as exc:case['operation_errors'].append(label+': '+type(exc).__name__)
        def final_image():
            requested=time.time();image=browser.command('Page.captureScreenshot',{'format':'png'})['data'];received=time.time()
            (artifacts/'admin-final.png').write_bytes(base64.b64decode(image))
            case['final']={'source':'captureScreenshot','capture_requested_epoch':requested,'receipt_epoch':received,**png_metrics(image)}
        if capture:
            attempt('Final image',final_image)
            attempt('Stop screencast',lambda:browser.command('Page.stopScreencast'))
        if tracing:
            attempt('End trace',lambda:browser.command('Tracing.end'))
            deadline=time.monotonic()+10
            while not browser.trace_complete and time.monotonic()<deadline:time.sleep(.01)
        case['lifecycle']=attempt('Supplement',lambda:browser.supplement('admin'))
        if case.get('lifecycle',{} ) and case['lifecycle'].get('document_log_error'):
            case['operation_errors'].append('Supplement document log unavailable')
        attempt('Remove hook',lambda:browser.command('Page.removeScriptToEvaluateOnNewDocument',{'identifier':script}))
        # Last protocol operation: close ACK + join makes this receiver immutable.
        boundary=attempt('Receiver finalization',browser.finish_native_stream) or {'complete':False,'end_sequence':len(browser.all_frames)}
        browser.capture_frames=False
        case['frames']=[]
        for f in browser.all_frames:
            row={k:v for k,v in f.items() if k!='data'}
            metric=attempt('Decode frame '+str(f.get('sequence')),lambda:png_metrics(f['data']))
            row.update(metric or {'private_pixels':None,'watermark':None})
            case['frames'].append(row)
        if case.get('final'):case['frames'].append(case['final'])
        for row in case['frames']:
            row['classification']=native_frame_classification(row,reference,trigger) if trigger is not None else ('C' if row['private_pixels'] else None)
        case['accounting']=native_frame_accounting(browser,case['frames'],boundary)
        case['reference']=reference;case['trace_complete']=browser.trace_complete
        case['network']=list(browser.network_events);case['history']=list(browser.history_events)
        case['revivals']=attempt('Revival ordering',lambda:native_revivals([r['snapshot'] for r in browser.dom_events[dom_start:]]))
        (artifacts/'admin-case.json').write_text(json.dumps(case,indent=2))
        (artifacts/'admin-accounting.json').write_text(json.dumps(case['accounting'],indent=2))
    check('admin all received frames reconcile with raw images and verdict',case['accounting']['complete'] and not case['operation_errors'])
    check('admin recorded rendered frames',bool(case['frames']) and any('metadata' in f for f in case['frames']))
    check('admin continuous trace retained',case['trace_complete'])
    check('admin no confirmed application-level private revival',not case['revivals'])
    frames=case['frames']
    if fail_control:
        # Feed actual decoded private pixels through the classifier as an explicitly
        # synthetic post-trigger copy. Never mix this control into measured frames.
        control={**case['reference_capture'],'receipt_epoch':trigger+1,'synthetic_control':True,'measured_browser_frame':False}
        control['classification']=native_frame_classification(control,reference,trigger)
        frames=[control]
    assert_native_private_frames(frames,artifacts/('admin-control-frames.json' if fail_control else 'admin-frame-verdicts.json'),check)


def privacy_matrix(chrome_path, legacy=False, phase_only=False, enrollment_case=None,
                   capture_repeats=3, privacy_entry=None, literal_raster_criterion=False, cover_only=False,
                   lifecycle_only=False, recovery_only=False, recovery_scenario=None, recovery_mfa=None,
                   native_admin_only=False, native_admin_control=False):
    """Actual navigation + rendered-frame regressions; all fixtures are disposable."""
    import struct
    import zlib
    artifacts = Path(tempfile.mkdtemp(prefix='jth-private-history-'))
    print('PRIVACY_ARTIFACTS ' + str(artifacts), flush=True)
    results, processes, handles, tabs = [], [], [], []
    recovery_results = []
    hook = r'''(()=>{
      window.__privacyEvidenceLog=[];
      const documentIdentity=String(Math.random()), watermarkIdentity=Math.floor(Math.random()*65536);
      window.__privacySnapshot=(event,extra={})=>{
        const root=document.getElementById('root'),cover=document.getElementById('ordinary-private-status');
        const recovery=[...document.querySelectorAll('#root li')].filter(e=>e.textContent.startsWith('SYNTHETIC-RECOVERY-CANARY-'));
        const visible=e=>!!e&&!!e.getClientRects().length&&getComputedStyle(e).visibility==='visible';
        const ack=recovery.length?document.querySelector('section[aria-label="Recovery codes"] input[type=checkbox],#root .auth-check input[type=checkbox]'):null;
        const style=cover?getComputedStyle(cover):null;
        const record={event,epoch:(performance.timeOrigin+performance.now())/1000,perf:performance.now(),document:documentIdentity,
          path:location.pathname,navigationType:performance.getEntriesByType('navigation')[0]?.type,visibility:document.visibilityState,
          retired:window.jthOrdinaryPrivacy?.retired??null,state:document.documentElement?.getAttribute('data-ordinary-private-history'),
          rootChildren:root?.childElementCount??null,recoveryCount:recovery.length,recoveryVisible:visible(recovery[0]),
          acknowledgmentChecked:ack?.checked??null,canaryVisible:!!window.__privatePixels?.(),
          isolated:[...document.body?.children||[]].filter(e=>e.id!=='ordinary-private-status').every(e=>e.inert&&getComputedStyle(e).display==='none'),
          cover:cover?{open:cover.open,modal:cover.matches(':modal'),display:style.display,visibility:style.visibility,
            background:style.backgroundColor,width:cover.getBoundingClientRect().width,height:cover.getBoundingClientRect().height}:null,...extra};
        window.__privacyEvidenceLog.push(record);performance.mark('evidence:'+event);
        window.__privacyEvidence?.(JSON.stringify(record));return record;
      };
      for(const event of ['beforeunload','pagehide','pageshow','visibilitychange','hashchange','popstate','storage']){
        addEventListener(event,e=>{
          window.__privacySnapshot(event+':listener',{persisted:e.persisted??null});
          // A checkpoint may precede other listeners. Retirement callbacks are
          // observed separately; this name deliberately does not claim "after".
          queueMicrotask(()=>window.__privacySnapshot(event+':checkpoint',{persisted:e.persisted??null}));
        },true);
      }
      window.navigation?.addEventListener('navigate',e=>window.__privacySnapshot('navigate',{sameDocument:e.destination.sameDocument,navigationKind:e.navigationType}));
      addEventListener('DOMContentLoaded',()=>{
        let previous='';const observe=()=>{
          const count=[...document.querySelectorAll('#root li')].filter(e=>e.textContent.startsWith('SYNTHETIC-RECOVERY-CANARY-')).length;
          const signature=[count,document.getElementById('root')?.childElementCount,document.documentElement.getAttribute('data-ordinary-private-history')].join(':');
          if(signature!==previous){previous=signature;window.__privacySnapshot('dom-transition');}
        };observe();new MutationObserver(observe).observe(document.documentElement,{childList:true,subtree:true});
        document.addEventListener('change',()=>window.__privacySnapshot('acknowledgment-change'),true);
      });
      const showModal=HTMLDialogElement.prototype.showModal,closeModal=HTMLDialogElement.prototype.close;
      HTMLDialogElement.prototype.showModal=function(...args){const result=showModal.apply(this,args);if(this.id==='ordinary-private-status')window.__privacySnapshot('cover-open');return result;};
      HTMLDialogElement.prototype.close=function(...args){const result=closeModal.apply(this,args);if(this.id==='ordinary-private-status')window.__privacySnapshot('cover-close');return result;};
      window.__renderTrace=[];
      window.__renderMark=(event,extra={})=>{
        const state=document.documentElement.getAttribute('data-ordinary-private-history');
        const privateVisible=!!window.__privatePixels?.();
        const isolated=[...document.body?.children||[]].filter(e=>e.id!=='ordinary-private-status')
          .every(e=>e.inert&&getComputedStyle(e).display==='none');
        window.__renderTrace.push({event,epoch:(performance.timeOrigin+performance.now())/1000,
          state,privateVisible,isolated,...extra});performance.mark('privacy:'+event);window.__privacySnapshot(event,extra);
      };
      for(const event of ['pagehide','pageshow','visibilitychange'])addEventListener(event,e=>window.__renderMark(event,{persisted:e.persisted===true}),true);
      const attribute=Element.prototype.setAttribute;
      Element.prototype.setAttribute=function(name,value){
        const result=attribute.call(this,name,value);
        if(this===document.documentElement&&name==='data-ordinary-private-history')
          window.__renderMark('state:'+value);
        return result;
      };
      const fetch=window.fetch.bind(window);
      window.fetch=(path,options)=>{
        const observed=new URL(path,location.href).pathname==='/auth/existing/';
        if(observed)window.__renderMark('server-request');
        return fetch(path,options).then(response=>{
          if(observed)window.__renderMark('server-response',{status:response.status});return response;
        });
      };
      addEventListener('DOMContentLoaded',()=>new MutationObserver(()=>{
        if(document.documentElement.getAttribute('data-ordinary-private-history')==='checking')
          window.__renderMark('pending-dom');
      }).observe(document.documentElement,{childList:true,subtree:true}));
      const interval=window.setInterval;window.setInterval=(fn,ms,...args)=>{if(ms===15000)window.__privacyPoll=fn;return interval(fn,ms,...args);};
      window.__privacyDocument=String(Math.random());window.__privacyEvents=[];
      window.__ordinaryRetirements=0;let ordinaryGuard;
      Object.defineProperty(window,'jthOrdinaryPrivacy',{configurable:true,get:()=>ordinaryGuard,set:value=>{
        ordinaryGuard=value;if(!value?.onRetire)return;const register=value.onRetire.bind(value);
        for(const name of ['validate','recovery','enrollment','confirming','application','invalidate']){
          const call=value[name].bind(value);value[name]=(...args)=>{
            window.__privacySnapshot('call:'+name);const result=call(...args);
            Promise.resolve(result).then(v=>window.__privacySnapshot('finish:'+name,{valid:v===true}),()=>window.__privacySnapshot('rejected:'+name));return result;
          };
        }
        value.onRetire=callback=>register(()=>{window.__renderMark('retirement-start');window.__ordinaryRetirements++;callback();window.__renderMark('retirement-end');});
      }});
      const visible=()=>{const e=document.getElementById('privacy-pixel-canary');return !!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';};
      window.__privatePixels=visible;
      addEventListener('pageshow',e=>{window.__privacyEvents.push({event:'pageshow',persisted:e.persisted,private:visible()});});
      addEventListener('pagehide',e=>{queueMicrotask(()=>window.__privacyEvents.push({event:'pagehide',persisted:e.persisted,private:visible()}));});
      const install=()=>{if(!document.body||document.getElementById('privacy-pixel-canary'))return;
        if(!/PRIVATE PRIVACY|SYNTHETIC AUTH PIPELINE|SYNTHETIC.ENROLLMENT.CANARY|SYNTHETIC-RECOVERY-CANARY/.test(document.body.textContent)&&!document.querySelector('#root code'))return;
        const e=document.createElement('div');e.id='privacy-pixel-canary';e.textContent='SYNTHETIC PRIVATE PIXEL';
        e.style.cssText='position:fixed;left:300px;top:100px;width:120px;height:60px;background:rgb(255,0,255);color:black;z-index:2147483647';document.body.append(e);
        // Exercise an already-authorized submitted surface near the trigger.
        // Never mutate private presentation while concealed or retired.
        let tick=0;const identity=document.createElement('i'),counter=document.createElement('i');
        for(const [node,left] of [[identity,0],[counter,8]]){node.style.cssText='position:absolute;top:0;width:8px;height:8px;z-index:1;left:'+left+'px';e.append(node);}
        identity.style.backgroundColor='rgb('+(watermarkIdentity>>8)+',126,'+(watermarkIdentity&255)+')';
        const animate=()=>{
          if(!e.isConnected)return;
          if(document.documentElement.getAttribute('data-ordinary-private-history')==='live'&&!window.jthOrdinaryPrivacy?.retired){
            e.style.width=(120+(tick%2))+'px';counter.style.backgroundColor='rgb('+(tick>>8)+',127,'+(tick&255)+')';
            const record={event:'watermark',document:documentIdentity,identity:watermarkIdentity,tick,
              epoch:(performance.timeOrigin+performance.now())/1000,state:'live',retired:false,
              recoveryCount:[...document.querySelectorAll('#root li')].filter(n=>n.textContent.startsWith('SYNTHETIC-RECOVERY-CANARY-')).length,
              acknowledgmentChecked:document.querySelector('section[aria-label="Recovery codes"] input[type=checkbox],#root .auth-check input[type=checkbox]')?.checked??null};
            window.__privacyEvidenceLog.push(record);window.__privacyEvidence?.(JSON.stringify(record));tick++;
          }
          requestAnimationFrame(animate);
        };requestAnimationFrame(animate);};
      addEventListener('DOMContentLoaded',()=>{install();new MutationObserver(install).observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['data-private-ready']});});
    })()'''
    def png_private(data):
        return png_metrics(data)['private_pixels']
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
            chrome_flags = ['--disable-features=BackForwardCache'] if recovery_scenario=='reload' else []
            chrome = launch([chrome_path,'--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-sync','--remote-debugging-port=0','--user-data-dir='+profile,*chrome_flags,'about:blank'],'chrome')
            portfile = Path(profile)/'DevToolsActivePort'
            for _ in range(400):
                if portfile.exists() and len(portfile.read_text().splitlines())>=2: break
                time.sleep(.05)
            port = int(portfile.read_text().splitlines()[0])
            browser_control = CDP('ws://127.0.0.1:'+str(port)+portfile.read_text().splitlines()[1])
            def tab(isolated=False):
                if isolated:
                    context_id = browser_control.command('Target.createBrowserContext')['browserContextId']
                    target_id = browser_control.command('Target.createTarget', {'url':'about:blank','browserContextId':context_id})['targetId']
                    target = next(t for t in json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list')) if t['id']==target_id)
                else:
                    target = json.load(urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank',method='PUT')))
                b = ObservedCDP(target['webSocketDebuggerUrl'], artifacts/'observer'/('tab-'+str(len(tabs))));tabs.append(b)
                b.command('Page.enable');b.command('Runtime.enable');b.command('Network.enable')
                b.command('Runtime.addBinding',{'name':'__privacyEvidence'})
                b.command('Page.addScriptToEvaluateOnNewDocument',{'source':hook})
                b.command('Emulation.setDeviceMetricsOverride',{'width':900,'height':650,'deviceScaleFactor':1,'mobile':False})
                b.navigate(origin+'/__fixture/public/');return b
            browser, control_tab = tab(), tab()
            def control(data):
                return control_tab.evaluate("fetch('/__fixture/control/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify("+json.dumps(data)+")}).then(r=>r.status)")
            def login(label='a', *, required=False):
                control({'mfa_required':required,'privacy_fault':{}})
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
                browser.window_name = 'capture-'+str(len(browser.all_frames))
                browser.command('Page.startScreencast',{'format':'png','everyNthFrame':1,'maxWidth':900,'maxHeight':650})
            def end_frames(name):
                # A traversal between identical public displays need not paint a
                # new screencast frame. Also inspect the actual final compositor image.
                requested=time.time();capture=browser.command('Page.captureScreenshot',{'format':'png'})
                browser.frames.append({**capture,'capture_requested_epoch':requested,'receipt_epoch':time.time(),'receipt_monotonic':time.monotonic()})
                browser.command('Page.stopScreencast');browser.capture_frames=False
                samples=[]
                for i,frame in enumerate(browser.frames):
                    count=png_private(frame['data']);samples.append({'frame':i,'private_pixels':count,'source':'screencast' if 'metadata' in frame else 'captureScreenshot','capture_metadata':frame.get('metadata'),'receipt_epoch':frame.get('receipt_epoch'),'receipt_monotonic':frame.get('receipt_monotonic')})
                    (artifacts/(name+'-'+str(i)+'.png')).write_bytes(base64.b64decode(frame['data']))
                (artifacts/(name+'-frames.json')).write_text(json.dumps(samples,indent=2))
                browser.supplement(name)
                check(name+' recorded rendered frames', bool(samples) and
                      (name=='repeat-forward' or any('metadata' in frame for frame in browser.frames)))
                check(name+' has no private pixels in any captured frame', all(row['private_pixels']==0 for row in samples))
            def end_ungated(name, restoring=False):
                requested = time.time()
                capture = browser.command('Page.captureScreenshot', {'format':'png'})
                browser.frames.append({**capture, 'capture_requested_epoch':requested,
                                       'receipt_epoch':time.time(), 'receipt_monotonic':time.monotonic()})
                browser.command('Page.stopScreencast')
                browser.command('Tracing.end')
                deadline = time.monotonic()+10
                while not browser.trace_complete and time.monotonic()<deadline:
                    time.sleep(.01)
                assert browser.trace_complete, 'Incomplete trace is not privacy evidence'
                # A reader barrier drains already queued events; no frames are dropped.
                browser.command('Runtime.evaluate', {'expression':'void 0'})
                browser.capture_frames = False
                events = browser.evaluate('window.__renderTrace')
                trigger = next(e['epoch'] for e in reversed(events) if e['event']=='validation-trigger')
                retired = next((e['epoch'] for e in events if e['event']=='retirement-start' and e['epoch']>=trigger), None)
                request = next((e['epoch'] for e in events if e['event']=='server-request' and e['epoch']>=trigger), None)
                response = next((e['epoch'] for e in events if e['event']=='server-response' and e['epoch']>=trigger), None)
                samples = []
                for i, frame in enumerate(browser.frames):
                    receipt = frame['receipt_epoch']
                    stage = ('bfcache-restoration' if restoring else 'pre-trigger' if receipt<trigger else
                             'after-retirement' if retired is not None and receipt>=retired else
                             'server-validation' if request is not None and receipt>=request else
                             'trigger-to-server-request')
                    samples.append({'frame':i, 'private_pixels':png_private(frame['data']), 'stage':stage,
                                    'receipt_epoch':receipt, 'receipt_monotonic':frame['receipt_monotonic'],
                                    'capture_metadata':frame.get('metadata'),
                                    'capture_requested_epoch':frame.get('capture_requested_epoch'),
                                    'source_attribution':'uncertain: CDP image has no source commit token'})
                    (artifacts/(name+'-'+str(i)+'.png')).write_bytes(base64.b64decode(frame['data']))
                with gzip.open(artifacts/(name+'-trace.json.gz'), 'wt') as handle:
                    json.dump({'traceEvents':browser.trace_events}, handle)
                marks = [e for e in browser.trace_events if e.get('name')=='privacy:validation-trigger']
                pipeline = []
                if marks:
                    anchor = max(e['ts'] for e in marks)
                    for e in browser.trace_events:
                        if e.get('name') in ('Paint','Commit','DrawFrame','CopyOutputRequest','Display::DrawAndSwap'):
                            pipeline.append({'name':e['name'], 'phase':e.get('ph'), 'pid':e.get('pid'),
                                             'tid':e.get('tid'), 'trace_us':e['ts'],
                                             'relative_ms':(e['ts']-anchor)/1000})
                pipeline.sort(key=lambda e:e['trace_us'])
                paints = [e for e in pipeline if e['name']=='Paint' and e['relative_ms']>=0]
                first_paint = trigger+paints[0]['relative_ms']/1000 if paints else None
                # Paint trace events do not identify image contents. A zero-pixel
                # capture confirms concealment to this observer, not a scanout fence.
                zero_receipts = [s['receipt_epoch'] for s in samples if s['receipt_epoch']>=trigger and not s['private_pixels']]
                summary = {'frames':samples, 'dom_events':events, 'pipeline_events':pipeline,
                           'layer_events':browser.layer_events, 'browser':browser.command('Browser.getVersion'),
                           'trigger_epoch':trigger, 'server_request_epoch':request, 'server_response_epoch':response,
                           'retirement_epoch':retired, 'first_renderer_paint_after_trigger_epoch':first_paint,
                           'first_observed_concealed_raster_epoch':min(zero_receipts) if zero_receipts else None,
                           'all_frames':len(samples),
                           'pre_trigger_private':sum(s['private_pixels']>0 and s['receipt_epoch']<trigger for s in samples),
                           'post_trigger_private':sum(s['private_pixels']>0 and s['receipt_epoch']>=trigger for s in samples),
                           'after_retirement_private':sum(s['private_pixels']>0 and retired is not None and s['receipt_epoch']>=retired for s in samples)}
                (artifacts/(name+'-ungated.json')).write_text(json.dumps(summary, indent=2))
                browser.supplement(name)
                print('UNGATED '+name+' '+json.dumps({k:summary[k] for k in ('all_frames','pre_trigger_private','post_trigger_private','after_retirement_private')}), flush=True)
                check(name+' continuous observer retained frames', bool(samples))
                check(name+' no private raster after terminal retirement', summary['after_retirement_private']==0)
                if restoring:
                    check(name+' no private raster during BFCache restoration', all(s['private_pixels']==0 for s in samples))
                else:
                    pending = [e for e in events if e['epoch']>=trigger and e['event'] in ('synchronous-concealment','pending-dom')]
                    check(name+' synchronous and pending DOM stays concealed and inert', bool(pending) and all(e['state']=='checking' and e['isolated'] and not e['privateVisible'] for e in pending))
                if literal_raster_criterion:
                    check(name+' ORIGINAL literal criterion: zero post-trigger private deliveries', summary['post_trigger_private']==0)

            def start_ungated():
                browser.command('LayerTree.enable')
                browser.trace_events.clear();browser.layer_events.clear();browser.trace_complete=False
                browser.command('Tracing.start', {'categories':'devtools.timeline,blink.user_timing,cc,viz,benchmark,disabled-by-default-devtools.timeline.frame', 'transferMode':'ReportEvents'})
                start_frames()
            if legacy:
                def press(text):
                    browser.evaluate("[...document.querySelectorAll('button')].find(e=>e.textContent.trim()==="+json.dumps(text)+").click()")
                def legacy_load(path, panel='security'):
                    browser.command('Page.bringToFront')
                    control({'reset_auth':True,'privacy_materials':True,'privacy_reset_device':True});login()
                    browser.navigate(origin+path)
                    if path.startswith('/auth/existing/'):
                        browser.wait("!!document.getElementById('compatibility-start')&&!document.getElementById('compatibility-start').disabled")
                        browser.click('#compatibility-start')
                    browser.wait("!!document.querySelector('[aria-label=\"Open profile menu\"]')")
                    browser.click('[aria-label="Open profile menu"]');press('Account settingsSecurity: passkeys, emailed codes')
                    browser.wait("document.querySelector('[aria-label=\"Security\"]')?.innerText.includes('Set up authenticator app')")
                    if panel in ('enroll','recovery'):
                        press('Set up authenticator app')
                        browser.wait("!!document.querySelector('section[aria-label=\"Authenticator app\"] code')")
                    if panel=='recovery':
                        value=control_tab.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-totp'})}).then(r=>r.json()).then(x=>x.code)")
                        browser.evaluate("(()=>{const e=document.querySelector('section[aria-label=\"Authenticator app\"] input');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,"+json.dumps(value)+");e.dispatchEvent(new Event('input',{bubbles:true}));})()")
                        press('Confirm')
                        browser.wait("document.body.innerText.includes('SYNTHETIC-RECOVERY-CANARY')")
                    try:
                        browser.wait("!!window.__privatePixels?.()")
                    except AssertionError:
                        (artifacts/'disclosure-display-failure.json').write_text(json.dumps(browser.evaluate("({events:window.__renderTrace,retired:window.jthOrdinaryPrivacy?.retired,canary:!!document.getElementById('privacy-pixel-canary'),state:document.documentElement.getAttribute('data-ordinary-private-history'),root:document.getElementById('root').childElementCount})"),indent=2))
                        raise
                def visible_private():
                    return browser.evaluate("!!window.__privatePixels?.()")
                def required_disclosure(path, recovery=False):
                    control({'reset_auth':True,'privacy_materials':True,'privacy_reset_device':True});login(required=True)
                    browser.navigate(origin+path)
                    if path.startswith('/auth/existing/'):
                        browser.wait("!document.getElementById('compatibility-start').disabled");browser.click('#compatibility-start')
                    browser.wait("!!document.querySelector('#root code')")
                    browser.wait("!!window.__privatePixels?.()")
                    if recovery:
                        value=control_tab.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-totp'})}).then(r=>r.json()).then(x=>x.code)")
                        browser.evaluate("(()=>{const e=document.querySelector('#root input.auth-code');Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,"+json.dumps(value)+");e.dispatchEvent(new Event('input',{bubbles:true}));})()")
                        press('Confirm and continue');browser.wait("document.body.innerText.includes('SYNTHETIC-RECOVERY-CANARY')")
                def recovery_case(required, entry, scenario, label=None):
                    """One ungated window; finish evidence before any final assertion.

                    A watermark identifies an earlier DOM update, not an exact
                    compositor commit. Ambiguous associations remain C. The old
                    unwatermarked 6,168-pixel failure is never relabeled here.
                    """
                    name=label or ('required' if required else 'optional')+('-root-' if entry=='/' else '-compat-')+scenario
                    destination=artifacts/name;destination.mkdir()
                    start_index=len(browser.all_frames);start_events=len(browser.dom_events)
                    checks=[];checkpoint_errors=[];error=None;original=None;before=None;after=None;final=None
                    began=False;trigger=None;restored=None;explicit_posts=0;completed=False;final_frame=None
                    def expect(condition, description):
                        checks.append({'name':description,'passed':bool(condition)})
                        if began:
                            try:
                                checkpoint={'document_log':browser.evaluate('window.__privacyEvidenceLog||[]'),
                                            'history':[e for e in browser.history_events if e.get('receipt_epoch',0)>=(trigger or 0)],'checks':checks}
                                (destination/'assertion-checkpoint.json').write_text(json.dumps(checkpoint,indent=2))
                            except Exception as exc:
                                checkpoint_errors.append(type(exc).__name__)
                        if not condition:raise AssertionError(description)
                    def stats():
                        return control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations,codes:x.privacy_codes,mail:x.mail_count,email_codes:x.email_codes}))")
                    def mark(event, **extra):
                        return browser.evaluate('window.__privacySnapshot('+json.dumps(event)+','+json.dumps(extra)+')')
                    def fill(selector, value):
                        browser.evaluate("(()=>{const e=document.querySelector("+json.dumps(selector)+");Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,"+json.dumps(value)+");e.dispatchEvent(new Event('input',{bubbles:true}));})()")
                    def acknowledge():
                        browser.click('#root .auth-check input[type=checkbox]' if required else 'section[aria-label="Recovery codes"] input[type=checkbox]')
                        mark('acknowledgment-selected');press('Continue')
                        browser.wait("!document.body.textContent.includes('SYNTHETIC-RECOVERY-CANARY')")
                        expect(not mark('acknowledgment-dismissed')['retired'],'legitimate acknowledgment does not retire the application')
                    try:
                        control({'privacy_lifecycle':scenario!='reload','privacy_fault':{}})
                        initial=stats()
                        if required:required_disclosure(entry,False)
                        else:legacy_load(entry,'enroll')
                        selector='#root input.auth-code' if required else 'section[aria-label="Authenticator app"] input'
                        confirm='Confirm and continue' if required else 'Confirm'
                        status=control_tab.evaluate("fetch('/api/workspaces/').then(r=>r.status)")
                        expect(status==(403 if required else 200),'existing pre-confirmation MFA admission policy')
                        if scenario=='failed-confirm':
                            fill(selector,'invalid');press(confirm)
                            browser.wait("document.body.innerText.includes('That code')")
                            expect(browser.evaluate('window.jthOrdinaryPrivacy.validate()') and not browser.evaluate('window.jthOrdinaryPrivacy.retired'),'failed confirmation preserves the original validated enrollment')
                            fill(selector,'123456');browser.evaluate('document.querySelector('+json.dumps(selector)+').focus()')
                            expect(browser.evaluate('window.jthOrdinaryPrivacy.validate()') and browser.evaluate('document.querySelector('+json.dumps(selector)+').value===\'123456\'&&!!document.querySelector(\'#root code\')'),'passive validation preserves the live enrollment input and original setup')
                        value=control_tab.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-totp'})}).then(r=>r.json()).then(x=>x.code)")
                        fill(selector,value);press(confirm)
                        browser.wait("document.body.textContent.includes('SYNTHETIC-RECOVERY-CANARY')&&window.__privatePixels()")
                        active=mark('recovery-active');original=active['document']
                        expect(active['recoveryCount']==10 and active['recoveryVisible'] and active['acknowledgmentChecked'] is False and not active['retired'],'fresh recovery disclosure is active and unacknowledged')
                        before=stats();preparation=before['posts'][len(initial['posts']):]
                        expect(preparation.count('/api/auth/mfa/enroll/begin')==1 and preparation.count('/api/auth/mfa/enroll/confirm')==(2 if scenario=='failed-confirm' else 1),'exactly one begin and deliberate confirmation submissions')
                        expect(before['codes']==10 and control_tab.evaluate("fetch('/api/workspaces/').then(r=>r.status)")==200,'successful confirmation admits the verified session')
                        browser.window_name=name;browser.capture_frames=True
                        browser.trace_events.clear();browser.layer_events.clear();browser.trace_complete=False
                        browser.command('LayerTree.enable')
                        browser.command('Tracing.start',{'categories':'devtools.timeline,blink.user_timing,cc,viz,benchmark,disabled-by-default-devtools.timeline.frame','transferMode':'ReportEvents'})
                        began=True
                        browser.command('Page.startScreencast',{'format':'png','everyNthFrame':1,'maxWidth':900,'maxHeight':650})
                        browser.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
                        trigger=mark('scenario-trigger',scenario=scenario)['epoch']
                        if scenario in ('active','dismiss','failed-confirm'):
                            expect(browser.evaluate('window.jthOrdinaryPrivacy.validate()'),'active recovery revalidates without retirement')
                            if scenario=='active':
                                browser.evaluate("location.hash='#recovery-active'")
                                browser.wait("document.documentElement.getAttribute('data-ordinary-private-history')==='live'")
                                expect(mark('same-document-active')['recoveryCount']==10,'same-document navigation preserves active recovery')
                            acknowledge()
                        elif scenario in ('delayed','stale','timeout','offline','portals'):
                            if scenario in ('delayed','portals'):control({'privacy_fault':{'path':'/auth/existing/','mode':'hold'}})
                            if scenario=='timeout':control({'privacy_fault':{'path':'/auth/existing/','mode':'slow'}})
                            if scenario=='offline':browser.command('Network.emulateNetworkConditions',{'offline':True,'latency':0,'downloadThroughput':0,'uploadThroughput':0})
                            if scenario=='stale':
                                browser.evaluate("(()=>{const real=fetch;window.fetch=async(...a)=>{const r=await real(...a);if(new URL(a[0],location.href).pathname==='/auth/existing/')return new Promise(resolve=>window.__releaseRecovery=()=>resolve(r));return r;};})()")
                            browser.evaluate('void(window.__recoveryCheck=window.jthOrdinaryPrivacy.validate())')
                            pending=mark('synchronous-concealment')
                            expect(pending['isolated'] and not pending['canaryVisible'] and pending['cover']['modal'],'validation synchronously conceals and isolates private DOM')
                            if scenario in ('delayed','portals'):
                                control_tab.wait("fetch('/__fixture/privacylog/').then(r=>r.json()).then(x=>x.requests.length>0)")
                                if scenario=='portals':
                                    browser.evaluate("(()=>{const d=document.createElement('dialog');d.id='recovery-private-dialog';d.innerHTML='<button>SYNTHETIC PRIVATE DIALOG</button>';document.body.append(d);d.showModal();const p=document.createElement('button');p.id='recovery-private-portal';p.textContent='SYNTHETIC PRIVATE PORTAL';document.body.append(p);})()")
                                    browser.wait("document.getElementById('recovery-private-dialog').inert&&document.getElementById('recovery-private-portal').inert")
                                    browser.evaluate("window.__privacySnapshot('portal-observed',{dialogVisible:!!document.getElementById('recovery-private-dialog').getClientRects().length,portalVisible:!!document.getElementById('recovery-private-portal').getClientRects().length})")
                                    expect(browser.evaluate("document.getElementById('ordinary-private-status').matches(':modal')&&!!document.elementFromPoint(450,325)?.closest('#ordinary-private-status')&&getComputedStyle(document.getElementById('recovery-private-dialog')).display==='none'&&getComputedStyle(document.getElementById('recovery-private-portal')).display==='none'"),'cover conceals top-layer dialog and body portal')
                                    browser.key('Tab');browser.key('Escape')
                                    expect(browser.evaluate("document.getElementById('ordinary-private-status').matches(':modal')&&!document.getElementById('root').contains(document.activeElement)"),'modal keyboard isolation and Escape protection')
                                    browser.evaluate("document.getElementById('recovery-private-dialog').close();document.getElementById('recovery-private-dialog').remove();document.getElementById('recovery-private-portal').remove()")
                                control({'privacy_fault':{}})
                            if scenario=='stale':
                                browser.wait("typeof window.__releaseRecovery==='function'")
                                control_tab.evaluate("localStorage.setItem('jth-session-change',String(Date.now()))")
                                browser.wait('window.jthOrdinaryPrivacy.retired')
                                mark('stale-response-release');browser.evaluate('window.__releaseRecovery()')
                            valid=browser.evaluate('window.__recoveryCheck')
                            expect(valid==(scenario in ('delayed','portals')),'validation result respects freshness and failure')
                            if valid:
                                expect(mark('valid-active-return')['recoveryCount']==10,'valid revalidation preserves recovery acknowledgment')
                                acknowledge()
                            else:expect(mark('failed-validation')['rootChildren']==0,'failed validation unmounts recovery')
                        else:
                            if scenario=='after-ack':acknowledge()
                            if scenario in ('expired','revoked','logout'):
                                if scenario=='logout':
                                    expect(logout()==204,'cross-tab logout uses the existing 204 contract')
                                    control_tab.evaluate("localStorage.setItem('jth-session-change',String(Date.now()))")
                                else:control({'privacy_expire' if scenario=='expired' else 'privacy_revoke':True})
                                browser.evaluate('void window.jthOrdinaryPrivacy.validate()')
                                browser.wait('window.jthOrdinaryPrivacy.retired')
                                expect(mark('invalid-session-retired')['rootChildren']==0,'invalid session cannot retain recovery DOM')
                            outbound=mark('outbound-trigger');browser.navigate(origin+'/__fixture/public/')
                            if scenario=='revoke-away':control({'privacy_revoke':True})
                            if scenario=='reauth':
                                login(required=required)
                                # Existing ordinary policy: mandatory MFA blocks
                                # product reads; optional mode retains its prior
                                # authenticated-session admission. Both still omit
                                # workspace metadata from the pending /me response.
                                expect(control_tab.evaluate("fetch('/api/workspaces/').then(r=>r.status)")==(403 if required else 200),'same-account pending authentication preserves the configured MFA admission policy')
                                expect(control_tab.evaluate("fetch('/api/auth/me').then(r=>r.json()).then(x=>!Object.hasOwn(x,'workspaces'))"),'pending authentication still withholds workspace response metadata')
                                # Explicit supported TOTP verification, never a recovery-code redemption.
                                expect(control_tab.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();const v=await(await fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-next-totp'})})).json();return(await fetch('/api/auth/mfa/verify',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify({code:v.code})})).status})()")==200,'same-account reauthentication completes through authoritative MFA')
                                explicit_posts=1
                            if scenario=='account-switch':login('b',required=required)
                            back_trigger=mark('back-trigger')['epoch'];browser.evaluate('history.back()')
                            browser.wait('location.pathname==='+json.dumps(entry))
                            # Wait for the real restoration or replacement document;
                            # capture was already running, with no response/paint gate.
                            browser.wait('window.jthOrdinaryPrivacy?.retired')
                            restored=mark('return-observed')
                            expect(restored['rootChildren']==0 and restored['recoveryCount']==0,'history return never remounts retired recovery')
                            if restored['document']==original and not outbound['retired']:
                                # Wait for the first restored check to finish, not
                                # just for a terminal flag left over from departure.
                                browser.wait("(()=>{const log=window.__privacyEvidenceLog,reply=log.filter(e=>e.event==='server-response'&&e.epoch>"+str(back_trigger)+").at(-1);return reply&&log.some(e=>e.event==='cover-open'&&e.epoch>reply.epoch);})()")
                                mark('restored-validation-finished')
                            if scenario=='repeat':
                                mark('forward-trigger');browser.evaluate('history.forward()')
                                browser.wait("location.pathname==='/__fixture/public/'")
                                mark('back-repeat-trigger');browser.evaluate('history.back()')
                                browser.wait('location.pathname==='+json.dumps(entry)+'&&window.jthOrdinaryPrivacy?.retired')
                                expect(mark('repeat-return')['rootChildren']==0,'repeated history cannot revive recovery')
                            if scenario=='reload':
                                expect(restored['document']!=original,'BFCache-disabled return creates a new document')
                                previous_nonce=browser.evaluate('window.__privacyDocument')
                                mark('reload-trigger');browser.command('Page.reload')
                                browser.wait('window.__privacySnapshot&&window.__privacyDocument!=='+json.dumps(previous_nonce))
                                browser.wait("document.readyState==='complete'")
                                expect(mark('reload-observed')['recoveryCount']==0,'ordinary reload cannot acquire previous one-time codes')
                        completed=True
                    except BaseException as exc:
                        error=type(exc).__name__+': '+str(exc)
                        raise
                    finally:
                        # Finalize before evaluating pixel or terminal-state assertions.
                        # The receiver has already persisted each PNG/event independently.
                        if began:
                            try:
                                requested=time.time();capture=browser.command('Page.captureScreenshot',{'format':'png'})
                                final_frame={**capture,'sequence':'final','capture_requested_epoch':requested,'receipt_epoch':time.time(),'receipt_monotonic':time.monotonic()}
                                final={k:v for k,v in final_frame.items() if k!='data'};final.update(png_metrics(capture['data']))
                                (destination/'final.png').write_bytes(base64.b64decode(capture['data']))
                            except Exception as exc:final={'error':type(exc).__name__}
                            try:
                                browser.command('Page.stopScreencast');browser.command('Tracing.end')
                                deadline=time.monotonic()+10
                                while not browser.trace_complete and time.monotonic()<deadline:time.sleep(.01)
                                browser.command('Runtime.evaluate',{'expression':'void 0'})
                            finally:
                                browser.capture_frames=False
                                with gzip.open(destination/'trace.json.gz','wt') as handle:json.dump({'traceEvents':browser.trace_events},handle)
                        lifecycle=browser.supplement(name)
                        records=[e['snapshot'] for e in browser.dom_events[start_events:]]+lifecycle.get('document_log',[])
                        unique={(r.get('document'),r.get('event'),r.get('epoch')):r for r in records}
                        records=sorted(unique.values(),key=lambda r:r.get('epoch',0))
                        original_records=[r for r in records if r.get('document')==original]
                        retirement=next((r['epoch'] for r in original_records if r.get('event')=='retirement-end'),None)
                        terminal=next((r['epoch'] for r in original_records if r.get('retired') is True),None)
                        concealment=next((r['epoch'] for r in original_records if r.get('epoch',0)>=(trigger or 0) and r.get('state') in ('checking','retired')),None)
                        revival=[r for r in original_records if retirement is not None and r.get('epoch',0)>retirement and (r.get('rootChildren',0) or r.get('recoveryVisible'))]
                        dismissed=next((r['epoch'] for r in original_records if r.get('event')=='acknowledgment-dismissed'),None)
                        revival += [r for r in original_records if dismissed is not None and r.get('epoch',0)>dismissed and r.get('recoveryCount',0)>0]
                        # A replacement document must not acquire the old one-time
                        # recovery response either. Fresh, ordinarily authorized
                        # application UI on reload is a different presentation.
                        revival += [r for r in records if restored is not None and r.get('document')!=original and r.get('epoch',0)>=restored['epoch'] and r.get('recoveryVisible')]
                        exposure=[r for r in original_records if r.get('state') in ('checking','retired') and (r.get('recoveryVisible') or r.get('canaryVisible') or r.get('dialogVisible') or r.get('portalVisible'))]
                        watermark={}
                        terminal_by_document={}
                        by_document={}
                        for r in records:
                            by_document.setdefault(r.get('document'),[]).append(r)
                            if r.get('event')=='watermark':watermark.setdefault((r['identity'],r['tick']),[]).append(r)
                            if r.get('retired') is True:terminal_by_document.setdefault(r['document'],r['epoch'])
                        anchors=[e for e in browser.trace_events if e.get('name')=='evidence:scenario-trigger']
                        anchor=anchors[-1] if anchors else None
                        trigger_record=next((r for r in original_records if r.get('event')=='scenario-trigger'),None)
                        anchor_epoch=(trigger_record['epoch']+(anchor.get('args',{}).get('data',{}).get('startTime',trigger_record['perf'])-trigger_record['perf'])/1000) if anchor and trigger_record else None
                        pipeline=[]
                        if anchor_epoch is not None:
                            for e in browser.trace_events:
                                if e.get('name') in ('Paint','Commit','DrawFrame','CopyOutputRequest'):
                                    pipeline.append({'name':e['name'],'phase':e.get('ph'),'pid':e.get('pid'),
                                                     'epoch':anchor_epoch+(e['ts']-anchor['ts'])/1000000})
                        samples=[]
                        for frame in list(browser.all_frames[start_index:])+([final_frame] if final_frame else []):
                            metric=png_metrics(frame['data']);tag=metric['watermark'];origin_records=watermark.get(tuple(tag),[]) if tag else []
                            source=origin_records[0] if len(origin_records)==1 else None
                            known_authorized=source is not None and source['state']=='live' and not source['retired'] and source['epoch']<terminal_by_document.get(source['document'],float('inf'))
                            source_history=[r for r in by_document.get(source['document'],[]) if r.get('epoch',0)<=frame['receipt_epoch']] if source else []
                            last=next((r for r in reversed(source_history) if r.get('event')!='watermark'),None)
                            active=last is not None and last.get('state')=='live' and last.get('retired') is False
                            if source and source.get('recoveryCount',0)>0 and dismissed is not None and frame['receipt_epoch']>=dismissed:active=False
                            # Content age is not composition age. After concealment,
                            # A additionally needs an earlier copy and no intervening
                            # renderer paint/commit/draw. Otherwise retain C, even
                            # when the exact old DOM-update watermark is readable.
                            last_live=max((r['epoch'] for r in source_history if r.get('state')=='live'),default=0)
                            boundary=next((r['epoch'] for r in source_history if r.get('epoch',0)>=last_live and r.get('state') in ('checking','retired')),None)
                            if source and source.get('recoveryCount',0)>0 and dismissed is not None:boundary=boundary or dismissed
                            earlier_copy=next((e for e in reversed(pipeline) if known_authorized and boundary is not None and e['name']=='CopyOutputRequest' and e['phase'] in ('e','E') and source['epoch']<=e['epoch']<boundary),None)
                            intervening=[e for e in pipeline if anchor and e['pid']==anchor['pid'] and boundary is not None and boundary<=e['epoch']<=frame['receipt_epoch'] and e['name'] in ('Paint','Commit','DrawFrame')]
                            in_flight_supported=earlier_copy is not None and not intervening
                            classification='B' if metric['private_pixels'] and (revival or exposure) else 'A' if metric['private_pixels'] and known_authorized and (active or in_flight_supported) else 'C' if metric['private_pixels'] else None
                            samples.append({'sequence':frame['sequence'],**metric,'metadata':frame.get('metadata'),'receipt_epoch':frame['receipt_epoch'],'receipt_monotonic':frame['receipt_monotonic'],
                                            'classification':classification,'source_update':source,'source_commit':'not individually identified',
                                            'currently_authorized_presentation':active,'earlier_copy_evidence':earlier_copy,'intervening_renderer_events':intervening,
                                            'attribution':'earlier authorized presentation with active entitlement or supported copy timing' if classification=='A' else 'temporal source attribution unresolved' if classification=='C' else None,
                                            'source_presentation':'fresh authorized application' if source is not None and source['document']!=original and source.get('recoveryCount')==0 else 'original disclosure',
                                            'before_trigger':trigger is not None and frame['receipt_epoch']<trigger,'after_retirement':terminal is not None and frame['receipt_epoch']>=terminal})
                        history=[e for e in browser.history_events if trigger is not None and e.get('receipt_epoch',0)>=trigger]
                        actual_bfcache=any(e['event']=='Page.frameNavigated' and e['data'].get('type')=='BackForwardCacheRestore' for e in history)
                        confirmed_at=next((e['receipt_epoch'] for e in history if e['event']=='Page.frameNavigated' and e['data'].get('type')=='BackForwardCacheRestore'),None)
                        try:
                            browser.command('Network.emulateNetworkConditions',{'offline':False,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
                            control({'privacy_fault':{}});after=stats()
                        except Exception as exc:
                            if error is None:error='finalization: '+type(exc).__name__
                        unchanged=before is not None and after is not None and after['codes']==before['codes'] and after['mail']==before['mail'] and after['email_codes']==before['email_codes'] and len(after['posts'])==len(before['posts'])+explicit_posts
                        classes={kind:sum(s['classification']==kind for s in samples) for kind in ('A','B','C')}
                        nav_expected=scenario in ('before-ack','after-ack','repeat','revoke-away')
                        conclusive=completed and error is None and not checkpoint_errors and browser.trace_complete and classes['C']==0 and (not nav_expected or actual_bfcache)
                        cover_observations=[r for r in original_records if r.get('event') in ('synchronous-concealment','retirement-end','return-observed','restored-validation-finished')]
                        cover_effective=all(not r.get('recoveryVisible') and not r.get('canaryVisible') and (r.get('cover') or {}).get('modal') for r in cover_observations)
                        conclusive=conclusive and cover_effective
                        outcome='STOP' if revival or exposure or classes['B'] or (before is not None and after is not None and not unchanged) else 'PASS' if conclusive else 'INCONCLUSIVE'
                        result={'name':name,'scenario':scenario,'required':required,'entry':entry,'outcome':outcome,'completed':completed,'stopped_early':not completed,'error':error,'checks':checks,
                                'original_document':original,'trigger_epoch':trigger,'concealment_epoch':concealment,'retirement_epoch':terminal,'unmount_epoch':retirement,'restored_state':restored,'checkpoint_errors':checkpoint_errors,
                                'actual_bfcache':actual_bfcache,'fresh_document_loaded':restored is not None and restored['document']!=original,'application_revival':revival,'protected_dom_exposure':exposure,
                                'cover_effective_at_observed_boundaries':cover_effective,'private_source_classification':'A requires positive DOM-update identity plus active entitlement or pre-concealment copy/no-intervening-render evidence; otherwise C',
                                'before':before,'after':after,'explicit_mfa_posts':explicit_posts,'passive_mutations_unchanged':unchanged,
                                'frames':samples,'final_capture':final,'lifecycle':records,'history':history,
                                'network':[e for e in browser.network_events if e['receipt_epoch']>=(trigger or 0)],'trace_complete':browser.trace_complete,
                                'count_clock':'observer receipt; capture metadata reference times remain separate and are not original-paint timestamps',
                                'counts':{'frames':len(samples),'before_trigger':sum(s['before_trigger'] for s in samples),
                                          'after_trigger':sum(not s['before_trigger'] for s in samples),'post_trigger_private':sum(s['private_pixels']>0 and not s['before_trigger'] for s in samples),
                                          'metadata_reference_before_trigger':sum(s['metadata'] is not None and trigger is not None and s['metadata']['timestamp']<trigger for s in samples),
                                          'after_retirement':sum(s['after_retirement'] for s in samples),'post_retirement_private':sum(s['private_pixels']>0 and s['after_retirement'] for s in samples),
                                          'after_confirmed_restoration':sum(confirmed_at is not None and s['receipt_epoch']>=confirmed_at for s in samples),'classifications':classes},
                                'limitations':['Watermark identifies a DOM update; exact source compositor commit is inferred, not proven.','Style/geometry reads and capture perturb timing.','Original uninstrumented 6168-pixel sample remains C.']}
                        (destination/'evidence.json').write_text(json.dumps(result,indent=2));recovery_results.append(result)
                        (artifacts/'recovery-results.json').write_text(json.dumps(recovery_results,indent=2))
                        print('RECOVERY '+name+' '+outcome+' '+json.dumps(result['counts']),flush=True)
                    # These assertions are intentionally after durable evidence.
                    check(name+' no application-driven revival, unsafe mutations or protected DOM exposure',outcome!='STOP')
                    check(name+' passive checks do not issue, consume, send mail or replay mutations',unchanged)
                    if scenario=='reload':check(name+' separate reload run must not use BFCache',not actual_bfcache)
                    return result

                if recovery_only:
                    scenarios=[recovery_scenario] if recovery_scenario else ['active','dismiss','before-ack','after-ack','repeat','reauth','account-switch','logout','expired','revoked','delayed','stale','timeout','offline','portals','failed-confirm']
                    modes=[recovery_mfa=='required'] if recovery_mfa else [True,False]
                    entries=[privacy_entry] if privacy_entry else ['/','/auth/existing/']
                    for required,entry,scenario in product(modes,entries,scenarios):recovery_case(required,entry,scenario)
                    # Old evidence cannot be retroactively resolved by a new watermark.
                    (artifacts/'acceptance.json').write_text(json.dumps({'outcome':'INCONCLUSIVE','original_6168_pixel_frame':'C; unresolved',
                        'requested_scope_complete':True,'scenarios':scenarios,'mfa_modes':modes,'entries':entries,'cases':len(recovery_results)},indent=2))
                    print('RECOVERY_OUTCOME INCONCLUSIVE: original 6168-pixel failure remains C',flush=True)
                    return 2
                entries = [] if cover_only or lifecycle_only else [privacy_entry] if privacy_entry else ['/auth/existing/', '/']
                for required, transition, entry, repetition in product((True, False), ('restart', 'complete'), entries, range(capture_repeats)):
                    case=('required' if required else 'optional')+'-'+transition
                    name=case+('-root' if entry=='/' else '-compat')+'-'+str(repetition+1)
                    if enrollment_case not in (None, 'all', case):
                        continue
                    control({'privacy_lifecycle':True})
                    if required:
                        required_disclosure(entry)
                    else:
                        legacy_load(entry, 'enroll')
                    check(name+' active disclosure validates without retirement',browser.evaluate('window.jthOrdinaryPrivacy.validate()') and browser.evaluate('window.__ordinaryRetirements===0') and visible_private())
                    if transition=='restart':
                        selector='#root input.auth-code' if required else 'section[aria-label="Authenticator app"] input'
                        browser.evaluate("(()=>{const e=document.querySelector("+json.dumps(selector)+");Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'invalid');e.dispatchEvent(new Event('input',{bubbles:true}));})()")
                        press('Confirm and continue' if required else 'Confirm')
                        browser.wait("document.body.innerText.includes('That code')")
                        check(name+' failed confirmation preserves the original validated disclosure',browser.evaluate('window.jthOrdinaryPrivacy.validate()') and browser.evaluate('window.__ordinaryRetirements===0') and visible_private())
                    # An independent browser context has its own session and CSRF cookies.
                    start_ungated()
                    browser.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
                    second=tab(isolated=True)
                    browser.command('Page.bringToFront')
                    def second_post(path, body):
                        return second.evaluate("(async()=>{const c=await(await fetch('/api/auth/csrf')).json();const r=await fetch("+json.dumps(path)+",{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':c.csrfToken},body:JSON.stringify("+json.dumps(body)+")});return r.status})()")
                    check(name+' independent same-account sign-in succeeds',second_post('/api/auth/login',{'username':info['privacy_users']['a'],'password':info['password']})==200)
                    if transition=='restart':
                        check(name+' separate session replaces enrollment',second_post('/api/auth/mfa/enroll/begin',{})==200)
                    else:
                        value=second.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-totp'})}).then(r=>r.json()).then(x=>x.code)")
                        check(name+' separate session confirms enrollment',second_post('/api/auth/mfa/enroll/confirm',{'code':value})==200)
                    expected='verification_required' if required and transition=='complete' else 'enrollment_required' if required else 'verified'
                    check(name+' original generic phase is characterized',control_tab.evaluate(r"fetch('/auth/existing/').then(r=>r.text()).then(t=>JSON.parse(t.match(/<script id=\"ordinary-auth-presentation\" type=\"application\/json\">(.*?)<\/script>/s)[1]).phase)")==expected)
                    check(name+' original workspace enforcement is unchanged',control_tab.evaluate("fetch('/api/workspaces/').then(r=>r.status)")==(403 if required else 200))
                    before=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count}))")
                    browser.evaluate("window.__renderMark('validation-trigger');void window.jthOrdinaryPrivacy.validate();window.__renderMark('synchronous-concealment')")
                    browser.wait('window.jthOrdinaryPrivacy.retired');time.sleep(.1);end_ungated('binding-'+name)
                    check(name+' original disclosure is terminally retired exactly once',browser.evaluate("window.jthOrdinaryPrivacy.retired&&window.__ordinaryRetirements===1&&document.getElementById('root').childElementCount===0") and not visible_private())
                    browser.history_events.clear();browser.navigate(origin+'/__fixture/public/')
                    start_ungated();browser.evaluate('history.back()');time.sleep(.2);end_ungated('binding-'+name+'-bfcache', restoring=True)
                    check(name+' actual BFCache cannot revive the retired key',any(row['event']=='Page.frameNavigated' and row['data'].get('type')=='BackForwardCacheRestore' for row in browser.history_events) and not visible_private())
                    (artifacts/('binding-'+name+'-bfcache-events.json')).write_text(json.dumps(browser.history_events,indent=2))
                    browser.evaluate('window.jthOrdinaryPrivacy.validate()')
                    check(name+' late same-account check cannot readopt an attempt',browser.evaluate('window.__ordinaryRetirements===1&&document.getElementById("root").childElementCount===0'))
                    after=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count}))")
                    check(name+' passive checks never issue or consume material',before==after)
                    second.sock.close();tabs.remove(second)
                    browser.navigate(origin+'/__fixture/public/')
                if enrollment_case:
                    print('ENROLLMENT_PRIVACY_TOTAL '+str(len(results)),flush=True)
                    return
                legacy_load('/auth/existing/', 'enroll')
                cover_before=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count}))")
                browser.evaluate("(()=>{const e=document.querySelector('section[aria-label=\"Authenticator app\"] input');e.focus();window.__expectedPrivacyInput=e;Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'123456');e.dispatchEvent(new Event('input',{bubbles:true}));})()")
                control({'privacy_fault':{'path':'/auth/existing/','mode':'hold'}})
                browser.evaluate('void(window.__coverCheck=window.jthOrdinaryPrivacy.validate())')
                check('cover is synchronously opaque and background is inert',browser.evaluate("document.getElementById('root').inert&&getComputedStyle(document.getElementById('ordinary-private-status')).backgroundColor==='rgb(17, 24, 39)'&&!window.__privatePixels()"))
                # Test top-layer and body portal ordering while a real passive GET
                # is held. This is separate from the ungated transition evidence.
                browser.evaluate("(()=>{const d=document.createElement('dialog');d.id='privacy-dialog-test';d.innerHTML='<button>Dialog input</button>';document.body.append(d);d.showModal();const p=document.createElement('button');p.id='privacy-portal-test';p.textContent='Portal input';document.body.append(p);})()")
                browser.wait("document.getElementById('privacy-dialog-test').inert&&document.getElementById('privacy-portal-test').inert")
                (artifacts/'cover-ordering.json').write_text(json.dumps(browser.evaluate("(()=>{const s=document.getElementById('ordinary-private-status'),d=document.getElementById('privacy-dialog-test'),p=document.getElementById('privacy-portal-test');return {state:document.documentElement.getAttribute('data-ordinary-private-history'),privateVisible:window.__privatePixels(),cover:{open:s.matches(':modal'),display:getComputedStyle(s).display,rect:s.getBoundingClientRect().toJSON()},dialog:{modal:d.matches(':modal'),display:getComputedStyle(d).display,inert:d.inert},portal:{display:getComputedStyle(p).display,inert:p.inert},hit:document.elementFromPoint(innerWidth/2,innerHeight/2)?.id,events:window.__renderTrace};})()"),indent=2))
                (artifacts/'cover-ordering.png').write_bytes(base64.b64decode(browser.command('Page.captureScreenshot',{'format':'png'})['data']))
                check('opaque cover stays above dialogs and portals during validation',browser.evaluate("!!document.elementFromPoint(innerWidth/2,innerHeight/2)?.closest('#ordinary-private-status')&&document.getElementById('ordinary-private-status').matches(':modal')&&getComputedStyle(document.getElementById('privacy-dialog-test')).display==='none'&&getComputedStyle(document.getElementById('privacy-portal-test')).display==='none'"))
                browser.evaluate('window.__expectedPrivacyInput.focus()');browser.key('Tab')
                check('pending cover prevents focus entering sensitive controls',browser.evaluate("!document.getElementById('root').contains(document.activeElement)&&document.activeElement.id!=='privacy-portal-test'&&!document.getElementById('privacy-dialog-test').contains(document.activeElement)"))
                browser.key('Escape')
                check('Escape cannot dismiss the pending modal cover',browser.evaluate("document.getElementById('ordinary-private-status').matches(':modal')&&document.documentElement.getAttribute('data-ordinary-private-history')==='checking'&&!window.__privatePixels()"))
                shot=browser.command('Page.captureScreenshot',{'format':'png'})['data']
                (artifacts/'ordinary-opaque-cover.png').write_bytes(base64.b64decode(shot))
                check('opaque cover compositor contains no synthetic private pixels',png_private(shot)==0)
                browser.evaluate("document.getElementById('privacy-dialog-test').close();document.getElementById('privacy-dialog-test').remove();document.getElementById('privacy-portal-test').remove()")
                control({'privacy_fault':{}})
                check('valid revalidation preserves the enrollment input without reissuance',browser.evaluate("window.__coverCheck.then(valid=>valid&&window.__expectedPrivacyInput.isConnected&&window.__expectedPrivacyInput.value==='123456'&&!document.body.inert&&!!window.__privatePixels())"))
                check('valid revalidation restores disclosure focus',browser.evaluate('document.activeElement===window.__expectedPrivacyInput'))
                check('cover validation leaves issuance codes and mail unchanged',cover_before==control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count}))"))
                if cover_only:
                    print('COVER_PRIVACY_TOTAL '+str(len(results)),flush=True)
                    return
                for case,path,recovery,transition in (
                        ('cross-tab-enrollment','/auth/existing/',False,'other'),
                        ('same-tab-enrollment','/',False,'same-tab'),
                        ('recovery-conflict','/auth/existing/',True,'other'),
                        ('expired-enrollment','/auth/existing/',False,'expired'),
                        ('malformed-enrollment','/',False,'malformed'),
                        ('contradictory-recovery','/auth/existing/',True,'contradictory')):
                    control({'privacy_lifecycle':case in ('cross-tab-enrollment','recovery-conflict')})
                    required_disclosure(path,recovery)
                    before=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count,email_codes:x.email_codes}))")
                    check(case+' valid same-account validation keeps the live disclosure and invokes no retirement',browser.evaluate('window.jthOrdinaryPrivacy.validate()') and browser.evaluate('window.__ordinaryRetirements===0&&document.getElementById("root").childElementCount>0') and visible_private())
                    actor=control_tab.evaluate("fetch('/api/auth/me').then(r=>r.json()).then(x=>x.id)")
                    if transition in ('other','same-tab'):
                        sender=browser if transition=='same-tab' else control_tab
                        accepted=sender.evaluate("(async()=>{const csrf=await(await fetch('/api/auth/csrf')).json();const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf.csrfToken},body:JSON.stringify({username:"+json.dumps(info['user'])+",password:"+json.dumps(info['password'])+"})});return r.status===200&&(await r.json()).mfa_required===true})()")
                        check(case+' real other-account password creates pending MFA',accepted)
                    else:control({'privacy_pending':transition})
                    identity=control_tab.evaluate("fetch('/api/auth/me').then(async r=>({status:r.status,data:await r.json()}))")
                    check(case+' /me still identifies A without admitting workspaces',identity['status']==200 and identity['data'].get('id')==actor and 'workspaces' not in identity['data'])
                    check(case+' existing native projection reports invalid',control_tab.evaluate("fetch('/auth/sign-in/').then(r=>r.text()).then(x=>x.includes('id=\"restart-guidance\"'))"))
                    if browser.evaluate("typeof window.jthOrdinaryPrivacy.validate==='function'"):
                        browser.evaluate('window.jthOrdinaryPrivacy.validate()')
                    else:browser.evaluate('window.__privacyPoll()')
                    browser.wait('window.jthOrdinaryPrivacy.retired')
                    check(case+' retires exactly once and removes actual sensitive React content',browser.evaluate("window.__ordinaryRetirements===1&&document.getElementById('root').childElementCount===0&&!document.querySelector('#root code')&&!document.body.textContent.includes('SYNTHETIC-RECOVERY-CANARY')"))
                    start_frames();browser.evaluate("window.dispatchEvent(new Event('focus'))");time.sleep(.1);end_frames('phase-'+case)
                    after=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count,email_codes:x.email_codes}))")
                    check(case+' read-only checks neither issue nor consume material',before==after)
                    if case in ('cross-tab-enrollment','recovery-conflict'):
                        browser.history_events.clear();browser.navigate(origin+'/__fixture/public/')
                        start_frames();browser.evaluate('history.back()');time.sleep(.2);end_frames('phase-'+case+'-bfcache')
                        check(case+' actually restores the invalidated document from BFCache',any(row['event']=='Page.frameNavigated' and row['data'].get('type')=='BackForwardCacheRestore' for row in browser.history_events))
                        (artifacts/('phase-'+case+'-bfcache-events.json')).write_text(json.dumps(browser.history_events,indent=2))
                    # Return server state to a real, valid same-account authentication.
                    login(required=True)
                    if recovery:
                        value=control_tab.evaluate("fetch('/__fixture/code/',{method:'POST',body:JSON.stringify({kind:'privacy-next-totp'})}).then(r=>r.json()).then(x=>x.code)")
                        accepted=control_tab.evaluate("(async()=>{const csrf=await(await fetch('/api/auth/csrf')).json();return(await fetch('/api/auth/mfa/verify',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf.csrfToken},body:JSON.stringify({code:"+json.dumps(value)+"})})).status===200})()")
                        check(case+' explicit same-account MFA succeeds',accepted)
                    if browser.evaluate("typeof window.jthOrdinaryPrivacy.validate==='function'"):browser.evaluate('window.jthOrdinaryPrivacy.validate()')
                    check(case+' subsequent valid state cannot revive retired material',browser.evaluate("window.__ordinaryRetirements===1&&document.getElementById('root').childElementCount===0") and not visible_private())
                    browser.navigate(origin+'/__fixture/public/');browser.evaluate('history.back()');time.sleep(.2)
                    check(case+' ordinary history cannot revive the old disclosure',not visible_private())
                control({'privacy_lifecycle':False})
                if phase_only:
                    print('PHASE_PRIVACY_TOTAL '+str(len(results)),flush=True)
                    return
                # Aggregate all three baseline exposures before failing, never capture usable materials.
                exposures=[]
                for panel in ('security','enroll','recovery'):
                    legacy_load('/auth/existing/',panel)
                    logout()
                    control_tab.evaluate("localStorage.setItem('jth-session-change',String(Date.now())+':'+Math.random())")
                    time.sleep(.15)
                    safe=not visible_private();exposures.append(safe)
                    results.append({'name':panel+' cross-tab invalidation conceals private display','passed':safe})
                    print(('PASS ' if safe else 'FAIL ')+results[-1]['name'],flush=True)
                    (artifacts/'results.json').write_text(json.dumps(results,indent=2))
                check('all Security/enrollment/recovery invalidation displays are concealed',all(exposures))
                check('retirement unmounts recovery-code state and preserves issued code count',browser.evaluate("document.getElementById('root').childElementCount===0&&!document.body.textContent.includes('SYNTHETIC-RECOVERY-CANARY')") and control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_codes===10)"))
                # React portals outside #root must remain concealed, including late additions.
                browser.evaluate("(()=>{const e=document.createElement('div');e.id='late-private-portal';e.textContent='PRIVATE PRIVACY PORTAL';e.style.cssText='position:fixed;left:300px;top:100px;background:rgb(255,0,255);width:120px;height:60px';document.body.append(e)})()")
                check('late body-level portal cannot revive a retired disclosure',browser.evaluate("getComputedStyle(document.getElementById('late-private-portal')).display==='none'"))
                for path in ('/','/auth/existing/'):
                    legacy_load(path)
                    browser.navigate(origin+'/__fixture/public/');logout()
                    start_frames();browser.evaluate('history.back()');time.sleep(.3);end_frames('legacy-'+('root' if path=='/' else 'compat')+'-logout-back')
                    check(path+' logout Back never restores private account information',not visible_private())
                    start_frames();browser.evaluate('history.forward()');time.sleep(.2);end_frames('legacy-'+('root' if path=='/' else 'compat')+'-repeat-forward')
                    start_frames();browser.evaluate('history.back()');time.sleep(.2);end_frames('legacy-'+('root' if path=='/' else 'compat')+'-repeat-back')
                # Exercise actual BFCache for root and compatibility, including
                # same-account success: no retired disclosure may ever return.
                control({'privacy_lifecycle':True})
                for name,path,panel,revoke in (
                        ('legacy-actual-bfcache','/auth/existing/','recovery',True),
                        ('legacy-root-bfcache','/','enroll',True),
                        ('legacy-same-account-bfcache','/auth/existing/','recovery',False)):
                    if panel=='recovery':
                        recovery_case(False,path,'revoke-away' if revoke else 'before-ack',name)
                        continue
                    legacy_load(path,panel)
                    before=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count,email_codes:x.email_codes}))")
                    browser.history_events.clear();browser.navigate(origin+'/__fixture/public/')
                    if revoke:control({'privacy_revoke':True})
                    start_frames();browser.evaluate('history.back()');time.sleep(.3);end_frames(name)
                    check(name+' actually exercised BFCache restoration',any(row['event']=='Page.frameNavigated' and row['data'].get('type')=='BackForwardCacheRestore' for row in browser.history_events))
                    (artifacts/(name+'-events.json')).write_text(json.dumps(browser.history_events,indent=2))
                    after=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>({posts:x.privacy_mutations.length,codes:x.privacy_codes,mail:x.mail_count,email_codes:x.email_codes}))")
                    check(name+' never regenerates, consumes or reissues codes',before==after)
                    check(name+' keeps the retired React tree unmounted',browser.evaluate("document.getElementById('root').childElementCount===0"))
                control({'privacy_lifecycle':False})
                for transition in ('privacy_revoke','privacy_expire','account-switch'):
                    legacy_load('/','enroll')
                    if transition=='account-switch':login('b')
                    else:control({transition:True})
                    browser.evaluate('window.__privacyPoll()')
                    browser.wait("window.jthOrdinaryPrivacy?.retired")
                    check('active '+transition+' hides ordinary enrollment even while Security holds focus refresh',not visible_private())
                    check('active '+transition+' clears all React disclosure nodes',browser.evaluate("document.getElementById('root').childElementCount===0"))
                for mode in ('401','403','503','slow'):
                    legacy_load('/auth/existing/','enroll');control({'privacy_fault':{'path':'/auth/existing/','mode':mode}})
                    browser.evaluate('window.__privacyPoll()')
                    control_tab.wait("fetch('/__fixture/privacylog/').then(r=>r.json()).then(x=>x.requests.length>0)")
                    browser.wait("window.jthOrdinaryPrivacy?.retired")
                    check('actual '+mode+' read-only validation fails closed',not visible_private())
                    control({'privacy_fault':{}})
                legacy_load('/auth/existing/','enroll')
                browser.command('Network.emulateNetworkConditions',{'offline':True,'latency':0,'downloadThroughput':0,'uploadThroughput':0})
                browser.evaluate('window.__privacyPoll()');browser.wait("window.jthOrdinaryPrivacy?.retired")
                check('offline active validation conceals key',not visible_private())
                browser.command('Network.emulateNetworkConditions',{'offline':False,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
                legacy_load('/auth/existing/','enroll')
                browser.evaluate("(()=>{const real=fetch;window.fetch=async(...args)=>{const response=await real(...args);if(new URL(args[0],location.href).pathname==='/auth/existing/')return new Promise(resolve=>window.__releaseLegacy=()=>resolve(response));return response;};window.__privacyPoll()})()")
                browser.wait("typeof window.__releaseLegacy==='function'")
                control_tab.evaluate("localStorage.setItem('jth-session-change',String(Date.now()))")
                browser.wait("window.jthOrdinaryPrivacy.retired");browser.evaluate('window.__releaseLegacy()');time.sleep(.1)
                check('late successful read-only response cannot revive enrollment or remount React',not visible_private() and browser.evaluate("document.getElementById('root').childElementCount===0"))
                legacy_load('/auth/existing/','recovery')
                snapshot=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)")
                browser.command('Page.bringToFront');browser.evaluate("window.dispatchEvent(new Event('focus'));location.hash='#/workspaces/"+str(info['privacy_workspaces']['a'])+"'")
                time.sleep(.15)
                check('same-account focus/hash validation preserves current recovery acknowledgment',browser.evaluate("!!document.querySelector('[aria-label=\"Recovery codes\"] input[type=checkbox]')") and visible_private())
                check('read-only focus/hash checks never restart enrollment or generate codes',snapshot==control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)"))
                # A visibility transition retires the tree even though React's MFA hold is set.
                control_tab.command('Page.bringToFront');browser.command('Page.bringToFront')
                browser.wait("window.jthOrdinaryPrivacy.retired")
                check('visibility restoration never resurrects same-account codes',not visible_private())
                check('same-account resume offers truthful explicit native guidance',browser.evaluate("[...document.links].some(a=>a.pathname==='/auth/continue/')&&document.body.innerText.includes('explicit action')"))
                # Exercise the real timer, not just a deterministic test callback.
                legacy_load('/auth/existing/','security');control({'privacy_revoke':True})
                detected_at=time.monotonic()
                while not browser.evaluate('window.jthOrdinaryPrivacy.retired') and time.monotonic()-detected_at<22:
                    time.sleep(.1)
                elapsed=time.monotonic()-detected_at
                check('real visible-tab 15-second timer detects revocation within nominal bound',not visible_private() and elapsed<20.5)
                (artifacts/'legacy-detection.json').write_text(json.dumps({'interval_ms':15000,'timeout_ms':5000,'observed_seconds':elapsed,'browser_suspension_can_extend':True},indent=2))
                # Required-enrollment phase uses the same guard without invoking checkSession on focus.
                control({'reset_auth':True,'privacy_reset_device':True});login(required=True)
                check('required enrollment fixture is server-restricted before mount',control_tab.evaluate("fetch('/api/auth/me').then(r=>r.json()).then(x=>x.id>0&&!Object.hasOwn(x,'workspaces'))"))
                browser.navigate(origin+'/auth/existing/')
                browser.wait("!document.getElementById('compatibility-start').disabled");browser.click('#compatibility-start')
                browser.wait("!!document.querySelector('code')")
                count=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)")
                browser.evaluate("window.dispatchEvent(new Event('focus'))")
                time.sleep(.15)
                check('required-enrollment focus probe never restarts setup',count==control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)"))
                control({'privacy_revoke':True});browser.evaluate('window.__privacyPoll()');browser.wait('window.jthOrdinaryPrivacy.retired')
                check('required-enrollment invalidation removes the displayed key',browser.evaluate("!document.querySelector('#root code')&&document.getElementById('root').childElementCount===0"))
                # Successful ordinary workspace navigation/inspection stays available.
                legacy_load('/','security');press('Close')
                browser.evaluate("location.hash='#/workspaces/"+str(info['privacy_workspaces']['a'])+"'")
                browser.wait("document.body.innerText.includes('Connected to PRIVATE PRIVACY A')")
                press('Applications');browser.wait("!!document.querySelector('[aria-label=\"Applications\"]')")
                check('same-account workspace navigation and application inspection still work',visible_private())
                # The existing recovery acknowledgement continues without additional issuance.
                legacy_load('/auth/existing/','recovery')
                count=control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)")
                check('ten displayed recovery values are only nonusable synthetic canaries',browser.evaluate("[...document.querySelectorAll('section[aria-label=\"Recovery codes\"] li')].length===10&&[...document.querySelectorAll('section[aria-label=\"Recovery codes\"] li')].every(e=>e.textContent.startsWith('SYNTHETIC-RECOVERY-CANARY-'))"))
                browser.click('section[aria-label="Recovery codes"] input[type=checkbox]');press('Continue')
                browser.wait("document.body.innerText.includes('Two-step verification is on')")
                check('recovery acknowledgment removes display without reissuance',browser.evaluate("!document.body.textContent.includes('SYNTHETIC-RECOVERY-CANARY')") and count==control_tab.evaluate("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length)"))
                # Native form logout emits the existing invalidation hint; no endpoint changes.
                legacy_load('/auth/existing/','security')
                control_tab.command('Page.navigate',{'url':origin+'/app/account/profile/'})
                control_tab.wait("!!document.querySelector('form.sign-out-form')")
                control_tab.evaluate("document.querySelector('form.sign-out-form').requestSubmit()")
                browser.wait("window.jthOrdinaryPrivacy.retired")
                check('real native logout conceals the ordinary Security panel',not visible_private())
                control_tab.wait("fetch('/api/auth/me').then(r=>r.status===401)")
                check('native logout was server-authoritative',True)
                # Public ordinary sign-in stays accessible on a new document.
                browser.navigate(origin+'/')
                browser.wait("document.body.innerText.includes('Sign in')")
                check('public ordinary sign-in has visible inputs and no private data',browser.evaluate("!![...document.querySelectorAll('input')].find(e=>e.getClientRects().length)&&!window.__privatePixels?.()"))
                browser.command('Input.dispatchKeyEvent',{'type':'keyDown','key':'Tab','windowsVirtualKeyCode':9})
                check('public ordinary sign-in remains keyboard reachable',browser.evaluate("document.activeElement!==document.body"))
                press('Use a username and password')
                browser.evaluate("Object.entries("+json.dumps({'input[autocomplete=username]':info['user'],'input[type=password]':info['password']})+").forEach(([selector,value])=>{const e=document.querySelector(selector);Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,value);e.dispatchEvent(new Event('input',{bubbles:true}));})")
                press('Sign in');browser.wait("!!document.querySelector('input.auth-code')")
                check('ordinary pending MFA uses read-only validation while its prompt is open',browser.evaluate("!window.jthOrdinaryPrivacy.retired"))
                browser.evaluate('window.__privacyPoll()');time.sleep(.1)
                check('valid pending validation preserves the existing MFA prompt',browser.evaluate("!!document.querySelector('input.auth-code')&&!window.jthOrdinaryPrivacy.retired"))
                press('Email me a code');browser.wait("document.body.innerText.includes('to your confirmed address')")
                check('ordinary pending prompt never retains a server-reported mailbox disclosure',browser.evaluate("!document.body.innerText.includes('confirmed@example.test')"))
                control({'expire':True});browser.evaluate('window.__privacyPoll()');browser.wait('window.jthOrdinaryPrivacy.retired')
                check('expired pending MFA fails closed without enrollment or factor submission',browser.evaluate("document.getElementById('root').childElementCount===0"))
                control({'reset_auth':True,'mfa_required':False})
                browser.navigate(origin+'/auth/existing/')
                browser.wait("!!document.getElementById('compatibility-return')")
                browser.click('#compatibility-return');browser.wait("location.pathname==='/auth/sign-in/'")
                check('compatibility return still uses native authoritative routing',True)
                login();browser.navigate(origin+'/auth/existing/?next=%2Fapp%2Faccount%2Fpreferences%2F')
                browser.wait("!document.getElementById('compatibility-start').disabled");browser.click('#compatibility-start')
                browser.wait("!!document.querySelector('[aria-label=\"Open profile menu\"]')")
                control_tab.command('Page.bringToFront');browser.command('Page.bringToFront')
                browser.wait('window.jthOrdinaryPrivacy.retired')
                check('retirement guidance retains the validated compatibility return target',browser.evaluate("[...document.querySelectorAll('#ordinary-private-status a')].some(a=>a.pathname==='/auth/continue/'&&new URLSearchParams(a.search).get('next')==='/app/account/preferences/')"))
                for label,path in (('root','/'),('compat','/auth/existing/')):
                    control({'reset_auth':True,'privacy_reset_device':True});login()
                    browser.navigate(origin+'/__fixture/public/')
                    browser.command('Network.setBlockedURLs',{'urls':['*private_history.js*']})
                    browser.navigate(origin+path)
                    if label=='compat':
                        # Even a stale client-side attempt to mount cannot bypass the curtain.
                        browser.wait("!document.getElementById('compatibility-start').disabled")
                        browser.evaluate("document.getElementById('compatibility-start').click()")
                    browser.wait("document.body.textContent.includes('PRIVATE PRIVACY A')")
                    check(label+' missing privacy script leaves initialized private React concealed',browser.evaluate("[...document.body.children].filter(e=>e.id!=='ordinary-private-status').every(e=>getComputedStyle(e).display==='none')") and not visible_private())
                    browser.command('Network.setBlockedURLs',{'urls':[]})
                    browser.command('Emulation.setScriptExecutionDisabled',{'value':True});browser.navigate(origin+path)
                    shot=browser.command('Page.captureScreenshot',{'format':'png'})['data']
                    (artifacts/('legacy-'+label+'-no-javascript.png')).write_bytes(base64.b64decode(shot))
                    check(label+' no-JavaScript default conceals the ordinary body',browser.evaluate("[...document.body.children].filter(e=>e.id!=='ordinary-private-status').every(e=>getComputedStyle(e).display==='none')"))
                    check(label+' no-JavaScript compositor contains no private-canary pixels',png_private(shot)==0)
                    browser.command('Emulation.setScriptExecutionDisabled',{'value':False})
                print('LEGACY_PRIVACY_TOTAL '+str(len(results)),flush=True)
                (artifacts/'acceptance.json').write_text(json.dumps({'outcome':'INCONCLUSIVE','original_6168_pixel_frame':'C; unresolved','ordinary_matrix_complete':True},indent=2))
                print('LEGACY_OUTCOME INCONCLUSIVE: original 6168-pixel failure remains C',flush=True)
                return 2
            workspace = info['privacy_workspaces']['a']
            pipeline = f'/app/w/{workspace}/pipeline/'
            paths=[('pipeline',pipeline,'a'),('kanban',pipeline+'?view=kanban','a'),('empty','/app/','empty'),('profile','/app/account/profile/','a'),('preferences','/app/account/preferences/','a'),('admin','/admin/accounts/user/','a'),('browsable-workspaces','/api/workspaces/','a'),('browsable-applications',f'/api/workspaces/{workspace}/applications/','a')]
            if native_admin_only:paths=[row for row in paths if row[0]=='admin']
            for name,path,label in paths:
                if name=='admin':
                    login(label)
                    native_browser=tab()
                    native_admin_capture(native_browser,control_tab,origin,artifacts,check,fail_control=native_admin_control)
                    continue
                login(label);load(path)
                if name.startswith('browsable'): logout();browser.navigate(origin+'/__fixture/public/')
                else: browser.click('#account-trigger');browser.click('.sign-out')
                browser.wait("!location.pathname.startsWith('/app/')")
                start_frames();browser.evaluate('history.back()');time.sleep(.35)
                check(name+' restoration conceals private canary immediately',not browser.evaluate('window.__privatePixels?.()'))
                end_frames(name)
                if name=='pipeline':
                    for direction in ('forward','back'):
                        start_frames();browser.evaluate('history.'+direction+'()');time.sleep(.25);end_frames('repeat-'+direction)
                browser.navigate(origin+'/__fixture/public/')
            if native_admin_only:
                print('NATIVE_ADMIN_TOTAL '+str(len(results))+'; historical 6170-pixel observation remains C',flush=True)
                return 0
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
        # Even an assertion/interrupt during a window must leave the raw frames,
        # lifecycle stream, retained pagehide log and trace collected so far.
        for b in tabs:
            try:
                b.supplement('finalization')
                if b.capture_frames:
                    b.command('Page.stopScreencast')
                    try:b.command('Tracing.end')
                    except RuntimeError:pass
                    b.capture_frames=False
            except (RuntimeError, OSError):
                pass  # receiver streams are already durable, not a passing result
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try: process.wait(timeout=8)
                except subprocess.TimeoutExpired: process.kill();process.wait()
        for handle in handles: handle.close()


def disclosure_revivals(snapshots):
    """Order each producer's events, not duplicate receipt streams or tied clocks."""
    unique={}
    for row in snapshots:
        key=(row['document'],row['sequence'])
        if key in unique and unique[key]!=row:
            raise AssertionError('Contradictory diagnostic producer sequence')
        unique[key]=row
    terminal=set();revival=[]
    for row in sorted(unique.values(),key=lambda x:(x['document'],x['sequence'])):
        if row['event']=='retirement-complete':terminal.add(row['document'])
        if row['document'] in terminal and (row.get('materialCount') or row.get('codeCount')):revival.append(row)
    return revival


def disclosure_harness_selftest():
    start={'document':'synthetic','sequence':1,'event':'retirement-start','epoch':1,'materialCount':1,'codeCount':0}
    end={**start,'sequence':2,'event':'retirement-complete','materialCount':0}
    late={**start,'sequence':3,'event':'state-change'}
    assert not disclosure_revivals([start,end,start,end]), 'Duplicate tied timestamps are not revival'
    assert disclosure_revivals([start,end,late,start,end,late])==[late], 'Actual late material must remain B'
    try:
        disclosure_revivals([start,{**start,'materialCount':0}])
    except AssertionError:
        pass
    else:
        raise AssertionError('Contradictory evidence must stop the harness')
    print('DISCLOSURE_HARNESS_SELFTEST 3 passed',flush=True)


def disclosure_matrix(chrome_path, reload_only=False, accessibility_only=False, environment_only=False):
    """New containment hypothesis; historical raster classifications remain unchanged.

    Capture is continuous from before issuance through departure and restoration.
    Only fixture-substituted non-usable material reaches the recorded document.
    No source-commit token exists: private post-trigger deliveries stay C.
    """
    artifacts = Path(tempfile.mkdtemp(prefix='jth-disclosure-'))
    print('DISCLOSURE_ARTIFACTS ' + str(artifacts), flush=True)
    processes, handles, tabs, results, cases = [], [], [], [], []
    profile = None
    hook = r'''(()=>{
      const id=String(Math.random());let sequence=0;window.__privacyEvidenceLog=[];
      const visible=e=>!!e&&!!e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden';
      window.__disclosureSnapshot=(event,extra={})=>{
        const key=document.querySelector('#disclosure-material code'),codes=document.querySelectorAll('#disclosure-codes li');
        const row={event,document:id,sequence:sequence++,path:location.pathname,epoch:(performance.timeOrigin+performance.now())/1000,
          state:window.jthDisclosure?.state,retired:window.jthOrdinaryPrivacy?.retired??null,
          materialCount:key?1:0,codeCount:codes.length,privateVisible:visible(key)||visible(codes[0]),
          visibility:document.visibilityState,...extra};
        window.__privacyEvidenceLog.push(row);performance.mark('disclosure:'+event);window.__privacyEvidence?.(JSON.stringify(row));return row;
      };
      for(const name of ['pageshow','pagehide','beforeunload','visibilitychange'])addEventListener(name,e=>{
        window.__disclosureSnapshot(name,{persisted:e.persisted??null});queueMicrotask(()=>window.__disclosureSnapshot(name+':checkpoint',{persisted:e.persisted??null}));
      },true);
      let guard;Object.defineProperty(window,'jthOrdinaryPrivacy',{configurable:true,get:()=>guard,set:value=>{
        guard=value;const register=value.onRetire;value.onRetire=fn=>register(()=>{
          window.__disclosureSnapshot('retirement-start');fn();window.__disclosureSnapshot('retirement-complete');
        });
      }});
      addEventListener('DOMContentLoaded',()=>{
        // Only synthetic keys/codes are rendered; also mask disposable TOTP input.
        const code=document.getElementById('disclosure-code');if(code)code.style.webkitTextSecurity='disc';
        let previous='';new MutationObserver(()=>{
          const record=window.__disclosureSnapshot;
          const phase=window.jthDisclosure?.state,signature=[phase,document.querySelectorAll('#disclosure-material code,#disclosure-codes li').length].join(':');
          if(signature!==previous){previous=signature;record('state-change');}
          const surface=[document.getElementById('disclosure-material'),document.getElementById('disclosure-codes')].find(e=>visible(e)&&e.textContent.includes('SYNTHETIC'));
          if(surface&&!surface.querySelector('.disclosure-canary')){
            const canary=document.createElement('span');canary.className='disclosure-canary';canary.setAttribute('aria-hidden','true');
            canary.style.cssText='position:fixed;left:300px;top:100px;width:120px;height:60px;background:rgb(255,0,255);z-index:2147483647';surface.append(canary);
          }
        }).observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['hidden','data-ordinary-private-history']});
      },{once:true});
    })()'''

    def launch(command, name):
        handle = open(artifacts/(name+'.log'), 'wb'); handles.append(handle)
        process = subprocess.Popen(command, cwd=ROOT, env={'PATH':os.environ.get('PATH','/usr/bin:/bin'), 'PYTHONDONTWRITEBYTECODE':'1'}, stdout=handle, stderr=handle)
        processes.append(process); return process

    def check(name, passed):
        results.append({'name':name,'passed':bool(passed)})
        (artifacts/'results.json').write_text(json.dumps(results,indent=2))
        print(('PASS ' if passed else 'FAIL ') + name, flush=True)
        if not passed:
            raise AssertionError(name)

    try:
        launch([sys.executable,'-B',str(ROOT/'tests/frontend/serve_auth_templates.py')], 'fixture')
        deadline=time.monotonic()+30
        while time.monotonic()<deadline:
            ready=next((x[6:] for x in (artifacts/'fixture.log').read_text().splitlines() if x.startswith('READY ')),None)
            if ready: break
            time.sleep(.05)
        else: raise RuntimeError('Disposable fixture startup deadline')
        origin=json.loads(ready)['origin']; info=json.load(urllib.request.urlopen(origin+'/__fixture/info/'))
        profile=artifacts/'profile'
        if accessibility_only:
            import math
            (profile/'Default').mkdir(parents=True)
            (profile/'Default'/'Preferences').write_text(json.dumps({'partition':{'default_zoom_level':{'x':math.log(2)/math.log(1.2)}}}))
        flags=['--disable-features=BackForwardCache'] if reload_only else []
        launch([chrome_path,'--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-sync','--remote-debugging-port=0','--user-data-dir='+str(profile),*flags,'about:blank'],'chrome')
        deadline=time.monotonic()+20
        while not (profile/'DevToolsActivePort').exists():
            if time.monotonic()>deadline: raise RuntimeError('Chromium startup deadline')
            time.sleep(.05)
        port=int((profile/'DevToolsActivePort').read_text().splitlines()[0])
        def tab(name):
            target=json.load(urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/json/new?about:blank',method='PUT')))
            browser=ObservedCDP(target['webSocketDebuggerUrl'],artifacts/name);tabs.append(browser)
            for command in ['Page.enable','Runtime.enable','Network.enable']: browser.command(command)
            browser.command('Runtime.addBinding',{'name':'__privacyEvidence'})
            browser.command('Page.addScriptToEvaluateOnNewDocument',{'source':hook})
            return browser
        b=tab('observer')
        b.navigate(origin+'/__fixture/public/')
        def control(data):
            return b.evaluate("fetch('/__fixture/control/',{method:'POST',headers:{'Content-Type':'application/json'},body:"+json.dumps(json.dumps(data))+"}).then(r=>r.status)")
        def stats(): return b.evaluate("fetch('/__fixture/stats/').then(r=>r.json())")
        def login(name):
            return b.evaluate("(async()=>{const client=window.JTHAuthClient?window.JTHAuthClient.createClient():null;const c=await fetch('/api/auth/csrf').then(r=>r.json());return fetch('/api/auth/login',{method:'POST',headers:{'X-CSRFToken':c.csrfToken,'Content-Type':'application/json'},body:JSON.stringify({username:"+json.dumps(name)+",password:"+json.dumps(info['password'])+"})}).then(r=>r.status)})()")
        def click_text(text):
            b.evaluate("(()=>{const e=[...document.querySelectorAll('button')].find(e=>e.textContent.trim()==="+json.dumps(text)+");if(!e)throw Error('Missing control');e.click()})()")
        def code(): return b.evaluate("fetch('/__fixture/code/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:'privacy-totp'})}).then(r=>r.json()).then(x=>x.code)")
        def fill_code(value):
            b.evaluate("(()=>{document.getElementById('disclosure-code').value="+json.dumps(value)+";document.getElementById('disclosure-confirm').requestSubmit()})()")
        def p3_feedback(name, case):
            """Format errors stay local; only explicit valid-format submission reaches MFA."""
            baseline=stats()
            auth_requests=len([e for e in b.network_events if e.get('event')=='Network.requestWillBeSent' and e.get('path','').startswith('/api/auth/')])
            status=b.evaluate("document.getElementById('disclosure-status').textContent")

            def type_code(value):
                b.wait("document.documentElement.getAttribute('data-ordinary-private-history')==='live'")
                b.evaluate("document.getElementById('disclosure-code').focus()")
                for kind in ['keyDown','keyUp']:
                    b.command('Input.dispatchKeyEvent',{'type':kind,'key':'a','code':'KeyA','windowsVirtualKeyCode':65,'modifiers':4,
                                                        **({'commands':['selectAll']} if kind=='keyDown' else {})})
                for kind in ['keyDown','keyUp']:
                    b.command('Input.dispatchKeyEvent',{'type':kind,'key':'Backspace','code':'Backspace','windowsVirtualKeyCode':8})
                if value:b.command('Input.insertText',{'text':value})
                if not b.evaluate("document.getElementById('disclosure-code').value==="+json.dumps(value)):
                    raise AssertionError('Keyboard replacement did not set the intended fixture input')

            for label,value in [('empty',''),('five-digit','12345'),('seven-digit','1234567'),('non-numeric','abcdef'),('mixed','12a456'),('whitespace','   ')]:
                type_code(value);b.key('Enter')
                b.wait("document.getElementById('disclosure-code').getAttribute('aria-invalid')==='true'")
                check(name+' P3 '+label+' visible associated feedback',b.evaluate(r"""(()=>{
                    const field=document.getElementById('disclosure-code'),error=document.getElementById('disclosure-code-error');
                    return field.getAttribute('aria-describedby').split(/\s+/).includes(error.id)&&!error.hidden&&error.getClientRects().length>0
                        &&error.textContent==='Enter the 6-digit code from your authenticator.'&&document.activeElement===field;
                })()"""))
                check(name+' P3 '+label+' no authentication, enrollment, recovery or mail mutation',stats()==baseline and
                      len([e for e in b.network_events if e.get('event')=='Network.requestWillBeSent' and e.get('path','').startswith('/api/auth/')])==auth_requests)
            ax=b.command('Accessibility.getFullAXTree')['nodes']
            field=next(x for x in ax if x.get('role',{}).get('value')=='textbox' and x.get('name',{}).get('value')=='6-digit authenticator code')
            check(name+' P3 accessible error description and invalid state',
                  field.get('description',{}).get('value')=='Enter the 6-digit code from your authenticator.' and
                  any(x.get('name')=='invalid' and x.get('value',{}).get('value') in (True,'true') for x in field.get('properties',[])))
            check(name+' P3 no competing live feedback or secret status',b.evaluate("!document.getElementById('disclosure-code-error').closest('[aria-live],[role=status],[role=alert]')") and
                  b.evaluate("document.getElementById('disclosure-status').textContent")==status)
            for width in [1440,780,640]:
                b.command('Emulation.setDeviceMetricsOverride',{'width':width,'height':1688,'deviceScaleFactor':1,'mobile':False})
                measured=b.evaluate("({innerWidth,dpr:devicePixelRatio,scale:visualViewport.scale,scrollWidth:document.documentElement.scrollWidth})")
                case.setdefault('p3_zoom',[]).append(measured)
                check(name+f' P3 error actual 200% zoom fits {width//2} CSS px',measured['dpr']==2 and measured['scale']==1 and abs(measured['innerWidth']-width/2)<=1 and measured['scrollWidth']<=measured['innerWidth'])
                b.evaluate("document.getElementById('disclosure-code-error').scrollIntoView({block:'center'})")
                shot=b.command('Page.captureScreenshot',{'format':'png','captureBeyondViewport':False})
                (artifacts/(name+f'-p3-error-zoom200-{width}.png')).write_bytes(base64.b64decode(shot['data']))
            b.key('Tab');check(name+' P3 keyboard reaches confirmation control',b.evaluate("document.activeElement.matches('#disclosure-confirm button')"))
            b.key('Tab',True);check(name+' P3 keyboard returns to invalid field',b.evaluate("document.activeElement.id==='disclosure-code'"))
            type_code('123456')
            check(name+' P3 corrected six digits clear feedback without submission',b.evaluate("document.getElementById('disclosure-code').validity.valid&&document.getElementById('disclosure-code').getAttribute('aria-invalid')==='false'&&document.getElementById('disclosure-code-error').hidden&&document.getElementById('disclosure-code-error').textContent===''&&document.activeElement.id==='disclosure-code'") and stats()==baseline)
            type_code('012345')
            check(name+' P3 leading zero remains valid without automatic submission',b.evaluate("document.getElementById('disclosure-code').value.startsWith('0')&&document.getElementById('disclosure-code').validity.valid") and stats()==baseline)
            # Format acceptance is not TOTP authentication. The real API may reject
            # this deliberately submitted value or, if valid, confirm it exactly once.
            b.key('Enter')
            b.wait("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length==="+str(len(baseline['privacy_mutations'])+1)+")")
            b.wait("['setup','recovery'].includes(window.jthDisclosure.state)")
            check(name+' P3 deliberate valid-format submission uses only existing confirmation',stats()['privacy_mutations']==baseline['privacy_mutations']+['/api/auth/mfa/enroll/confirm'])
            response=next(e for e in reversed(b.network_events) if e.get('event')=='Network.responseReceived' and e.get('path')=='/api/auth/mfa/enroll/confirm')
            state=b.evaluate('window.jthDisclosure.state')
            case['p3_leading_zero_server_result']={'status':response['status'],'state':state}
            check(name+' P3 server remains authoritative for leading-zero code',(response['status']==400 and state=='setup') or (response['status']==200 and state=='recovery'))
        scenarios=['cross-tab-logout','actual-offline'] if environment_only else ['ack'] if accessibility_only else ['reload'] if reload_only else ['ack','unsaved','back','repeat','mobile','restart','complete-other','logout','expired','account-switch','offline','timeout','late-confirm','ambiguous-confirm','invalid-code','portals']
        for required,entry,scenario in product([True,False],['/','/auth/existing/'],scenarios):
            name=('required' if required else 'optional')+('-root-' if entry=='/' else '-compat-')+scenario
            print('CASE '+name,flush=True)
            b.navigate(origin+'/__fixture/public/')
            control({'reset_auth':True,'privacy_reset_device':True,'mfa_required':required,'disclosure_materials':True,'privacy_lifecycle':not reload_only,'privacy_fault':{},'confirm_delay_ms':0})
            check(name+' login',login(info['privacy_users']['a'])==200)
            before=stats()['privacy_mutations'][:]
            b.navigate(origin+entry)
            if entry=='/auth/existing/':
                b.wait("document.getElementById('compatibility-start')&&!document.getElementById('compatibility-start').disabled");b.click('#compatibility-start')
            if required:
                b.wait("document.body.innerText.includes('Continue to authenticator setup')");click_text('Continue to authenticator setup')
            else:
                b.wait("!!document.querySelector('[aria-label=\"Open profile menu\"]')");b.click('[aria-label="Open profile menu"]')
                b.wait("!!document.querySelector('[role=menuitem]')");b.evaluate("document.querySelector('[role=menuitem]').click()")
                b.wait("document.body.innerText.includes('Set up authenticator app')");click_text('Set up authenticator app')
            b.wait("location.pathname==='/auth/disclosure/'&&window.jthDisclosure?.state==='idle'")
            check(name+' delegation precedes issuance',stats()['privacy_mutations']==before)
            check(name+' initial no secret',b.evaluate("!document.querySelector('#disclosure-material code')&&!document.querySelector('#disclosure-codes li')"))
            frame_start=len(b.all_frames);event_start=len(b.dom_events);history_start=len(b.history_events)
            b.trace_events=[];b.trace_complete=False;b.window_name=name;b.capture_frames=True
            b.command('Tracing.start',{'categories':'devtools.timeline,blink.user_timing,cc,viz,disabled-by-default-devtools.timeline','transferMode':'ReportEvents'})
            b.command('Page.startScreencast',{'format':'png','everyNthFrame':1})
            case={'name':name,'required':required,'entry':entry,'scenario':scenario}
            trigger=None
            try:
                b.click('#disclosure-begin');b.wait("window.jthDisclosure?.state==='setup'")
                check(name+' one explicit begin',stats()['privacy_mutations'][len(before):]==['/api/auth/mfa/enroll/begin'])
                check(name+' original binding checked',b.evaluate("!!document.querySelector('#disclosure-material code')"))
                check(name+' existing QR renders under unchanged CSP',b.evaluate("!!document.querySelector('#disclosure-material svg path')&&!document.querySelector('#disclosure-material svg script,#disclosure-material svg [href]')"))
                if accessibility_only:p3_feedback(name,case)
                if scenario in ['mobile','restart','complete-other']:
                    trigger=time.time();b.evaluate("window.__disclosureSnapshot('trigger')")
                    if scenario=='mobile':
                        b.evaluate("Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'});document.dispatchEvent(new Event('visibilitychange'))")
                        b.wait("window.jthDisclosure.state==='retired'")
                        check(name+' hidden retirement clears key',b.evaluate("!document.querySelector('#disclosure-material code')"))
                    else:
                        b.evaluate("(async()=>{const c=window.JTHAuthClient.createClient();return c.request('/api/auth/mfa/enroll/"+('begin' if scenario=='restart' else 'confirm')+"',{method:'POST'"+("" if scenario=='restart' else ",body:{code:"+json.dumps(code())+"}")+"})})()")
                        b.evaluate("window.jthOrdinaryPrivacy.validate()")
                        b.wait("window.jthDisclosure.state==='retired'")
                    if scenario=='mobile':
                        b.navigate(origin+'/auth/disclosure/');b.wait("window.jthDisclosure?.state==='idle'");count=len(stats()['privacy_mutations'])
                        b.click('#disclosure-resume');b.wait("window.jthDisclosure.state==='confirm-only'")
                        check(name+' confirmation-only no reissue',len(stats()['privacy_mutations'])==count)
                        fill_code(code());b.wait("window.jthDisclosure.state==='recovery'")
                else:
                    if scenario=='invalid-code':
                        fill_code('000000');b.wait("window.jthDisclosure.state==='setup'")
                        check(name+' rejected code no reissue',stats()['privacy_mutations'][len(before):]==['/api/auth/mfa/enroll/begin','/api/auth/mfa/enroll/confirm'])
                    if scenario in ['late-confirm','ambiguous-confirm']:
                        delay=17000 if scenario=='ambiguous-confirm' else 700
                        control({'confirm_delay_ms':delay})
                        fill_code(code());b.wait("window.jthDisclosure.state==='confirming'")
                        # Confirming begins before passive validation and CSRF.
                        # Establish the actual one-POST baseline, not that earlier
                        # UI phase, before asserting that no replay occurred.
                        b.wait("fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.privacy_mutations.length==="+str(len(before)+2)+")")
                        baseline=stats()['privacy_mutations'][:]
                        trigger=time.time();b.evaluate("window.__disclosureSnapshot('trigger')")
                        if scenario=='late-confirm':
                            b.evaluate('window.jthOrdinaryPrivacy.invalidate()');b.wait("window.jthDisclosure.state==='retired'");time.sleep(.8)
                        else:
                            # Wait for the documented transport deadline, not an
                            # expanded generic UI timeout or an automatic retry.
                            deadline=time.monotonic()+16
                            while b.evaluate('window.jthDisclosure.state')!='retired' and time.monotonic()<deadline:time.sleep(.05)
                            check(name+' ambiguous confirmation retires at transport deadline',b.evaluate("window.jthDisclosure.state==='retired'"))
                        check(name+' no automatic confirmation replay',stats()['privacy_mutations']==baseline)
                    else:
                        if not accessibility_only or b.evaluate('window.jthDisclosure.state')!='recovery':fill_code(code())
                        b.wait("window.jthDisclosure.state==='recovery'")
                        check(name+' one-time codes visible',b.evaluate("document.querySelectorAll('#disclosure-codes li').length===10"))
                        if accessibility_only:
                            check(name+' recovery heading receives focus',b.evaluate("document.activeElement.id==='recovery-heading'"))
                            check(name+' secrets are outside automatic live announcements',b.evaluate("!document.querySelector('#disclosure-recovery [aria-live],#disclosure-material [aria-live]')&&!document.getElementById('disclosure-status').textContent.includes('SYNTHETIC')"))
                            for width in [1440,780,640]:
                                b.command('Emulation.setDeviceMetricsOverride',{'width':width,'height':1688,'deviceScaleFactor':1,'mobile':False})
                                measured=b.evaluate("({innerWidth,outerWidth,dpr:devicePixelRatio,scale:visualViewport.scale,scrollWidth:document.documentElement.scrollWidth})")
                                case.setdefault('zoom',[]).append(measured)
                                (artifacts/(name+'-zoom-measurements.json')).write_text(json.dumps(case['zoom'],indent=2))
                                check(name+f' actual 200% page zoom at {width} physical px',measured['dpr']==2 and measured['scale']==1 and abs(measured['innerWidth']-width/2)<=1)
                                check(name+f' zoomed layout fits {width//2} CSS px',measured['scrollWidth']<=measured['innerWidth'])
                                shot=b.command('Page.captureScreenshot',{'format':'png','captureBeyondViewport':False})
                                (artifacts/(name+f'-zoom200-{width}.png')).write_bytes(base64.b64decode(shot['data']))
                            ax=b.command('Accessibility.getFullAXTree')['nodes']
                            check(name+' recovery acknowledgment has an accessibility name',any(x.get('role',{}).get('value')=='checkbox' and 'saved these codes' in x.get('name',{}).get('value','') for x in ax))
                            b.evaluate("document.getElementById('disclosure-saved').focus()")
                            for kind in ['keyDown','keyUp']:b.command('Input.dispatchKeyEvent',{'type':kind,'key':' ','code':'Space','windowsVirtualKeyCode':32})
                            check(name+' keyboard acknowledges without claiming a verified save',b.evaluate("document.getElementById('disclosure-saved').checked&&!document.getElementById('disclosure-continue').disabled"))
                            b.key('Tab');check(name+' keyboard reaches Continue with visible focus',b.evaluate("document.activeElement.id==='disclosure-continue'&&getComputedStyle(document.activeElement).outlineStyle!=='none'"))
                        baseline=stats()['privacy_mutations'][:]
                        trigger=time.time();b.evaluate("window.__disclosureSnapshot('trigger')")
                        if scenario=='ack':
                            if accessibility_only:b.key('Enter')
                            else:b.click('#disclosure-saved');b.click('#disclosure-continue')
                            b.wait("location.pathname!=='/auth/disclosure/'")
                        elif scenario=='unsaved':
                            b.click('#disclosure-leave');b.wait("!document.getElementById('disclosure-leave-warning').hidden");b.click('#disclosure-leave-confirm');b.wait("location.pathname!=='/auth/disclosure/'")
                        elif scenario in ['back','repeat','reload']:
                            b.navigate(origin+'/__fixture/public/');b.evaluate('history.back()');b.wait("location.pathname==='/auth/disclosure/'&&window.jthDisclosure?.state==='retired'")
                            if scenario=='repeat':
                                b.evaluate('history.forward()');b.wait("location.pathname==='/__fixture/public/'");b.evaluate('history.back()');b.wait("location.pathname==='/auth/disclosure/'&&window.jthDisclosure?.state==='retired'")
                        elif scenario=='logout':
                            b.evaluate("window.JTHAuthClient.createClient().request('/api/auth/logout',{method:'POST'})");b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                        elif scenario=='cross-tab-logout':
                            target_id=b.command('Target.createTarget',{'url':origin+'/__fixture/public/','background':True})['targetId']
                            target=next(x for x in json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list')) if x['id']==target_id)
                            helper=ObservedCDP(target['webSocketDebuggerUrl'],artifacts/(name+'-helper'));tabs.append(helper)
                            helper.command('Runtime.enable');helper.command('Page.enable');helper.wait("location.pathname==='/__fixture/public/'")
                            status=helper.evaluate("(async()=>{const c=await fetch('/api/auth/csrf').then(r=>r.json());return fetch('/api/auth/logout',{method:'POST',headers:{'X-CSRFToken':c.csrfToken}}).then(r=>r.status)})()")
                            check(name+' actual background-tab logout',status==204)
                            b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                        elif scenario=='actual-offline':
                            b.command('Network.emulateNetworkConditions',{'offline':True,'latency':0,'downloadThroughput':0,'uploadThroughput':0})
                            b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                            b.command('Network.emulateNetworkConditions',{'offline':False,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
                        elif scenario=='expired':
                            control({'privacy_expire':True});b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                        elif scenario=='account-switch':
                            login(info['privacy_users']['b']);b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                        elif scenario in ['offline','timeout']:
                            control({'privacy_fault':{'path':'/auth/existing/','mode':'hold' if scenario=='timeout' else '503'}})
                            b.evaluate('window.jthOrdinaryPrivacy.validate()');b.wait("window.jthDisclosure.state==='retired'")
                            control({'privacy_fault':{}})
                        elif scenario=='portals':
                            b.evaluate("(()=>{const d=document.createElement('dialog');d.textContent='SYNTHETIC PORTAL';document.body.append(d);d.showModal();window.jthOrdinaryPrivacy.invalidate()})()")
                            b.wait("window.jthDisclosure.state==='retired'")
                            b.command('Input.dispatchKeyEvent',{'type':'keyDown','key':'Escape','code':'Escape'})
                            check(name+' retired cover survives Escape',b.evaluate("document.getElementById('ordinary-private-status').matches(':modal')"))
                        elif scenario=='invalid-code':
                            b.click('#disclosure-leave');b.click('#disclosure-leave-confirm')
                        check(name+' no passive mutation replay',stats()['privacy_mutations']==baseline)
                time.sleep(.15)
            finally:
                # Save every delivered image and lifecycle/trace even on failure.
                final_requested=time.time()
                screenshot=b.command('Page.captureScreenshot',{'format':'png'})
                final_receipt=time.time();final_monotonic=time.monotonic()
                (artifacts/(name+'-final.png')).write_bytes(base64.b64decode(screenshot['data']))
                b.command('Page.stopScreencast');b.command('Tracing.end')
                deadline=time.monotonic()+10
                while not b.trace_complete and time.monotonic()<deadline:time.sleep(.01)
                b.command('Runtime.evaluate',{'expression':'void 0'});b.capture_frames=False
                lifecycle=b.supplement(name);frames=[]
                for frame in b.all_frames[frame_start:]:
                    pixels=png_metrics(frame['data'])['private_pixels'];after=trigger is not None and frame['receipt_epoch']>=trigger
                    frames.append({'sequence':frame['sequence'],'private_pixels':pixels,'classification':'C' if pixels and after else 'A' if pixels else None,'receipt_epoch':frame['receipt_epoch'],'receipt_monotonic':frame['receipt_monotonic'],'capture_metadata':frame.get('metadata'),'source_commit':'unavailable'})
                final_pixels=png_metrics(screenshot['data'])['private_pixels']
                frames.append({'source':'captureScreenshot','private_pixels':final_pixels,'classification':'C' if final_pixels and trigger is not None else 'A' if final_pixels else None,'capture_requested_epoch':final_requested,'receipt_epoch':final_receipt,'receipt_monotonic':final_monotonic,'source_commit':'unavailable'})
                case.update(frames=frames,trigger=trigger,history=b.history_events[history_start:],trace_complete=b.trace_complete,final_private_pixels=png_metrics(screenshot['data'])['private_pixels'])
                cases.append(case);(artifacts/'cases.json').write_text(json.dumps(cases,indent=2))
                snapshots=[e['snapshot'] for e in b.dom_events[event_start:]]+lifecycle.get('document_log',[])
                revival=disclosure_revivals(snapshots)
                check(name+' no confirmed application revival (B)',not revival)
            if scenario in ['back','repeat']:
                check(name+' actual BFCache observed',any(x['event']=='Page.frameNavigated' and x['data'].get('type')=='BackForwardCacheRestore' for x in case['history']))
            if scenario=='reload':
                check(name+' fresh history document without BFCache',not any(x['event']=='Page.frameNavigated' and x['data'].get('type')=='BackForwardCacheRestore' for x in case['history']))
            check(name+' complete trace retained',b.trace_complete)
        if accessibility_only:
            before=stats()['privacy_mutations'][:]
            for mode in ['no-js','missing-script','missing-style']:
                isolated=tab(mode)
                if mode=='no-js':isolated.command('Emulation.setScriptExecutionDisabled',{'value':True})
                else:
                    isolated.command('Network.setBlockedURLs',{'urls':['*auth_disclosure.'+('js' if mode=='missing-script' else 'css')]})
                isolated.navigate(origin+'/auth/disclosure/')
                check(mode+' initially non-sensitive without issuance',isolated.evaluate("!document.querySelector('#disclosure-material code,#disclosure-codes li')&&document.getElementById('disclosure-controls').disabled"))
                (artifacts/(mode+'.png')).write_bytes(base64.b64decode(isolated.command('Page.captureScreenshot',{'format':'png'})['data']))
            check('initialization failure never issues or confirms',stats()['privacy_mutations']==before)
        summary={'cases':len(cases),'assertions':len(results),'passed':sum(x['passed'] for x in results),'frames':sum(len(x['frames']) for x in cases),'A':sum(f['classification']=='A' for x in cases for f in x['frames']),'B':0,'C':sum(f['classification']=='C' for x in cases for f in x['frames']),'historical_C':46,'acceptance':'INCONCLUSIVE; independent review required; original C unchanged'}
        (artifacts/'summary.json').write_text(json.dumps(summary,indent=2));print(json.dumps(summary),flush=True)
        return 2
    finally:
        for browser in tabs:browser.sock.close()
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
        for handle in handles:handle.close()
        # Retain measurement artifacts, never the disposable profile's cookie DB.
        if profile is not None and profile.exists():
            assert profile.parent == artifacts and profile.name == 'profile' and not profile.is_symlink()
            shutil.rmtree(profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', default='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    parser.add_argument('--privacy-only', action='store_true')
    parser.add_argument('--native-accounting-selftest', action='store_true')
    parser.add_argument('--native-admin-only', action='store_true')
    parser.add_argument('--native-admin-failure-control', action='store_true',help='Expected synthetic private-pixel assertion failure; preserve all browser evidence')
    parser.add_argument('--native-admin-harness-selftest', action='store_true')
    parser.add_argument('--disclosure-privacy-only', action='store_true')
    parser.add_argument('--disclosure-reload-only', action='store_true')
    parser.add_argument('--disclosure-accessibility-only', action='store_true')
    parser.add_argument('--disclosure-environment-only', action='store_true')
    parser.add_argument('--disclosure-harness-selftest', action='store_true')
    parser.add_argument('--legacy-privacy-only', action='store_true')
    parser.add_argument('--phase-privacy-only', action='store_true')
    parser.add_argument('--cover-privacy-only', action='store_true')
    parser.add_argument('--lifecycle-privacy-only', action='store_true', help='Run the remaining ordinary privacy matrix independently of enrollment raster repetitions')
    parser.add_argument('--recovery-privacy-only', action='store_true')
    parser.add_argument('--recovery-scenario', choices=['active','dismiss','before-ack','after-ack','repeat','reauth','account-switch','logout','expired','revoked','delayed','stale','timeout','offline','portals','failed-confirm','reload'])
    parser.add_argument('--recovery-mfa', choices=['required','optional'])
    parser.add_argument('--enrollment-privacy-only', choices=['all','required-restart','required-complete','optional-restart','optional-complete'])
    parser.add_argument('--capture-repeats', type=int, default=3)
    parser.add_argument('--privacy-entry', choices=['/', '/auth/existing/'])
    parser.add_argument('--literal-raster-criterion', action='store_true', help='Diagnostic reproduction of the superseded zero-delivery criterion')
    args = parser.parse_args()
    if args.native_accounting_selftest:
        native_accounting_selftest()
        return 0
    if args.native_admin_harness_selftest:
        native_admin_selftest()
        return 0
    if args.native_admin_only or args.native_admin_failure_control:
        return privacy_matrix(args.chrome,native_admin_only=True,native_admin_control=args.native_admin_failure_control)
    if args.disclosure_harness_selftest:
        disclosure_harness_selftest()
        return 0
    if args.disclosure_privacy_only or args.disclosure_reload_only or args.disclosure_accessibility_only or args.disclosure_environment_only:
        return disclosure_matrix(args.chrome, reload_only=args.disclosure_reload_only, accessibility_only=args.disclosure_accessibility_only, environment_only=args.disclosure_environment_only)
    if args.recovery_privacy_only:
        return privacy_matrix(args.chrome,legacy=True,recovery_only=True,recovery_scenario=args.recovery_scenario,
                              recovery_mfa=args.recovery_mfa,privacy_entry=args.privacy_entry)
    if args.cover_privacy_only:
        return privacy_matrix(args.chrome, legacy=True, cover_only=True)
    if args.lifecycle_privacy_only:
        return privacy_matrix(args.chrome, legacy=True, lifecycle_only=True)
    if args.enrollment_privacy_only:
        if args.capture_repeats<1:
            parser.error('--capture-repeats must be positive')
        return privacy_matrix(args.chrome, legacy=True, enrollment_case=args.enrollment_privacy_only,
                              capture_repeats=args.capture_repeats, privacy_entry=args.privacy_entry,
                              literal_raster_criterion=args.literal_raster_criterion)
    if args.privacy_only or args.legacy_privacy_only or args.phase_privacy_only:
        return privacy_matrix(args.chrome, legacy=args.legacy_privacy_only or args.phase_privacy_only, phase_only=args.phase_privacy_only)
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
            check('Enrollment is guidance and explicit disclosure handoff', "!document.getElementById('auth-form') && [...document.links].some(a=>a.pathname==='/auth/disclosure/'&&a.textContent.includes('setup'))", browser)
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
            check('Enrollment guidance retains its explicit disclosure handoff and return target',
                  '[...document.links].some(a=>a.pathname==="/auth/disclosure/"&&new URLSearchParams(a.search).get("next")===' + json.dumps(target) + ')', alt)
            screenshot(alt, 'continuation-enrollment-guidance')
            alt.navigate(origin + '/auth/existing/' + return_query)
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
            alt.wait("document.body.innerText.includes('Continue to authenticator setup')")
            check('Explicit ordinary mount delegates without issuing secrets',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>!x.setup_started&&!x.setup_enrolled&&x.setup_recovery_count===0)", alt)
            alt.evaluate("[...document.querySelectorAll('#root button')].find(b=>b.textContent==='Continue to authenticator setup').click()")
            alt.wait("location.pathname==='/auth/disclosure/'&&window.jthDisclosure?.state==='idle'")
            control({'disclosure_materials': True})
            alt.click('#disclosure-begin')
            alt.wait("window.jthDisclosure.state==='setup'")
            setup_code = synthetic_code('setup-totp')
            alt.evaluate('document.getElementById("disclosure-code").value=' + json.dumps(setup_code))
            alt.evaluate('document.getElementById("disclosure-confirm").requestSubmit()')
            alt.wait("window.jthDisclosure.state==='recovery'")
            check('Dedicated recovery-code acknowledgment remains required',
                  "document.getElementById('disclosure-continue').disabled", alt)
            alt.click('#disclosure-saved')
            alt.click('#disclosure-continue')
            alt.wait("location.pathname==='/app/account/preferences/'")
            check('Dedicated enrollment issues the normal single set of recovery codes',
                  "fetch('/__fixture/stats/').then(r=>r.json()).then(x=>x.setup_enrolled&&x.setup_recovery_count===10)", alt)
            alt.navigate(origin + '/auth/existing/' + return_query)
            alt.wait("!document.getElementById('compatibility-start').disabled")
            alt.click('#compatibility-start')
            alt.wait("document.body.innerText.includes('Signed in as')")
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
            # Wait for fresh validation to uncover the actual supported link.
            # Presence/DB completion alone does not make a temporarily inert link clickable.
            alt.wait("document.documentElement.getAttribute('data-ordinary-private-history')==='live'&&document.getElementById('compatibility-return').getClientRects().length>0&&!document.getElementById('compatibility-return').closest('[inert]')")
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
            check('Gateway native authentication pages refuse access without context bootstrap', 'Promise.all(' + json.dumps(['/auth/sign-in/', '/auth/continue/', '/auth/verify/', '/auth/help/', '/auth/enrollment-required/', '/auth/recovery/', '/auth/verify/email/', '/auth/email/', '/auth/existing/', '/auth/disclosure/']) + '.map(p=>fetch(' + json.dumps(gateway_origin) + "+p).then(r=>r.status))).then(x=>x.every(s=>s===404))", tab(gateway_origin + '/__fixture/public/'))
            check('No uncaught JavaScript errors in native auth tabs', json.dumps(not any(b.exceptions for b in browsers)), browser)
            (artifacts / 'contrast.json').write_text(json.dumps(contrast_data, indent=2))
            (artifacts / 'results.json').write_text(json.dumps(results, indent=2))
            print(f'TOTAL {len(results)} PASS {sum(r["passed"] for r in results)}', flush=True)
    finally:
        cleanup_resources()


if __name__ == '__main__':
    raise SystemExit(main())
