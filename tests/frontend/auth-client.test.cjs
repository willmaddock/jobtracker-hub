/* No network or real credentials: actual browser module, deterministic fetch/clock. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../backend/web/static/web/auth_client.js'), 'utf8');
const ORIGIN = 'https://auth.example.test';
const TOKEN_A = 'a'.repeat(64), TOKEN_B = 'B'.repeat(64);
const PASSWORD = 'PASSWORD-CANARY', CODE = 'CODE-CANARY', CHALLENGE = 'CHALLENGE-CANARY';
const tick = () => new Promise(resolve => setImmediate(resolve));
const plain = value => JSON.parse(JSON.stringify(value));
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return {promise, resolve, reject}; };
function reply(status = 200, data = {}, headers = {}) {
  return new Response(status === 204 ? null : JSON.stringify(data), {status, headers: {'Content-Type': 'application/json', ...headers}});
}
function fixture(handler, flags = {}) {
  const calls = [], timers = new Map(); let id = 0;
  const forbidden = () => { throw new Error('Unexpected logging or persistence'); };
  const env = {location: {origin: ORIGIN}, URL, AbortController, TextDecoder,
    setTimeout(fn, ms) { timers.set(++id, {fn, ms}); return id; },
    clearTimeout(key) { timers.delete(key); },
    console: {log: forbidden, warn: forbidden, error: forbidden, debug: forbidden, info: forbidden},
    navigator: {sendBeacon: forbidden}, analytics: forbidden,
    fetch(url, options) {
      const call = {url, options: {...options, headers: {...options.headers}}};
      calls.push(call);
      return handler ? handler(url, options, calls.length) : Promise.resolve(reply(200,
        url.endsWith('/csrf') ? {csrfToken: TOKEN_A} : {mfa_required: true, email_code_available: false}));
    }, ...flags};
  for (const name of ['localStorage', 'sessionStorage', 'indexedDB']) Object.defineProperty(env, name, {get: forbidden});
  const context = {window: env, module: {exports: {}}};
  vm.runInNewContext(source, context, {filename: 'auth_client.js'});
  const api = context.module.exports;
  return {api, client: api.createClient(), env, calls, timers,
    expire() { assert.equal(timers.size, 1); [...timers.values()][0].fn(); }};
}

test('GET uses exact absolute same-origin URL, session cookies and no cache/redirects', async () => {
  const f = fixture();
  const result = await f.client.request('/api/auth/options');
  assert.deepEqual(plain(result), {status: 200, data: {mfa_required: true, email_code_available: false}, retryAfter: null});
  assert.equal(f.calls.length, 1);
  const {url, options} = f.calls[0];
  assert.equal(url, ORIGIN + '/api/auth/options');
  for (const [key, value] of Object.entries({method: 'GET', credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error'})) assert.equal(options[key], value);
  assert.deepEqual(options.headers, {Accept: 'application/json'});
  assert.equal(options.body, undefined);
  assert.equal(options.signal instanceof AbortSignal, true);
  assert.equal(f.timers.size, 0);
});

test('disclosure opt-in binds only the successful begin response and preserves default envelopes', async () => {
  const binding = 'ed1.' + 'a'.repeat(64);
  const f = fixture(url => Promise.resolve(reply(200, url.endsWith('/csrf') ? {csrfToken:TOKEN_A} : {secret:'SYNTHETIC'}, {'X-JTH-Enrollment-Disclosure':binding})));
  const issued = await f.client.request('/api/auth/mfa/enroll/begin', {withEnrollmentDisclosure:true});
  assert.equal(issued.enrollmentDisclosure, binding);
  assert.equal((await f.client.request('/api/auth/mfa/enroll/begin')).enrollmentDisclosure, undefined);
  for (const p of ['/api/auth/me','/api/auth/mfa/enroll/confirm','/api/auth/login']) {
    await assert.rejects(f.client.request(p,{withEnrollmentDisclosure:true}), {code:'invalid_request'});
  }
  for (const header of ['', 'ed1.'+'g'.repeat(64), 'ed1.'+'a'.repeat(63), 'other']) {
    const bad = fixture(url=>Promise.resolve(reply(200,url.endsWith('/csrf')?{csrfToken:TOKEN_A}:{secret:'SYNTHETIC'}, {'X-JTH-Enrollment-Disclosure':header})));
    await assert.rejects(bad.client.request('/api/auth/mfa/enroll/begin',{withEnrollmentDisclosure:true}),{code:'unexpected_response'});
  }
});

test('exact endpoint allowlist rejects origins, URL normalization, queries and unsupported APIs', async () => {
  const f = fixture();
  for (const endpoint of ['https://evil.example/api/auth/login', ORIGIN + '/api/auth/login', '//evil.example/api/auth/login',
    'javascript:alert(1)', 'data:application/json,{}', '/api/auth/login?password=' + PASSWORD, '/api/auth/login#code',
    '/api/auth/login/', '/api/auth/../auth/login', '/api//auth/login', '/api/auth/%6cogin', '/api/auth/login\n',
    '/api\\auth\\login', '/api/auth/login\u0000', '/api/auth/login;anything', '/api/account/mfa/email/',
    '/api/workspaces/', '/api/auth/password/reset', '/api/gateway/context', new URL(ORIGIN + '/api/auth/login'), null, 12]) {
    await assert.rejects(f.client.request(endpoint), {code: 'invalid_request', status: 0});
  }
  assert.equal(f.calls.length, 0);
});

test('caller cannot override method, endpoint, credentials, headers or CSRF', async () => {
  const f = fixture();
  for (const options of [{method: 'GET'}, {method: 'post'}, {method: 'PUT'}, {url: '//evil.example'},
    {headers: {'X-CSRFToken': PASSWORD}}, {credentials: 'include'}, {mode: 'cors'}, {redirect: 'follow'},
    {csrfToken: PASSWORD}, {timeoutMs: 0}, null, [], {signal: {}}, {body: PASSWORD}]) {
    await assert.rejects(f.client.request('/api/auth/login', options), {code: 'invalid_request'});
  }
  await assert.rejects(f.client.request('/api/auth/me', {body: {password: PASSWORD}}), {code: 'invalid_request'});
  for (const config of [{baseUrl: 'https://evil.example'}, {origin: 'https://evil.example'}, {timeoutMs: 0},
    {timeoutMs: Infinity}, {timeoutMs: 60001}, {timeoutMs: 1.5}, {fetchImpl: null}, []]) {
    assert.throws(() => f.api.createClient(config), {code: 'invalid_request'});
  }
  assert.equal(f.calls.length, 0);
});

test('every POST bootstraps CSRF and picks up server token changes without a cache', async () => {
  let boots = 0;
  const f = fixture(url => Promise.resolve(reply(200, url.endsWith('/csrf') ? {csrfToken: ++boots === 1 ? TOKEN_A : TOKEN_B} : {mfa_required: true})));
  await f.client.request('/api/auth/login', {body: {username: 'A&B+#%你好', password: PASSWORD}});
  await f.client.request('/api/auth/mfa/verify', {body: {code: CODE}});
  assert.deepEqual(f.calls.map(c => new URL(c.url).pathname), ['/api/auth/csrf', '/api/auth/login', '/api/auth/csrf', '/api/auth/mfa/verify']);
  assert.equal(f.calls[1].options.headers['X-CSRFToken'], TOKEN_A);
  assert.equal(f.calls[3].options.headers['X-CSRFToken'], TOKEN_B);
  assert.equal(f.calls[1].options.headers['Content-Type'], 'application/json');
  assert.equal(f.calls[1].options.body, JSON.stringify({username: 'A&B+#%你好', password: PASSWORD}));
  for (const call of f.calls) {
    assert.equal(call.options.credentials, 'same-origin');
    assert.equal(call.options.headers.Cookie, undefined);
    assert.equal(call.options.headers['X-JTH-Context'], undefined);
  }
  assert.equal(f.timers.size, 0);
});

test('payload is captured before CSRF acquisition and is never placed in the URL', async () => {
  const boot = deferred();
  const f = fixture(url => url.endsWith('/csrf') ? boot.promise : Promise.resolve(reply()));
  const body = {username: 'original', password: PASSWORD};
  const pending = f.client.request('/api/auth/login', {body});
  body.username = 'changed'; body.password = 'changed';
  boot.resolve(reply(200, {csrfToken: TOKEN_A}));
  await pending;
  assert.equal(f.calls[1].options.body, JSON.stringify({username: 'original', password: PASSWORD}));
  assert.equal(f.calls[1].url, ORIGIN + '/api/auth/login');
  assert.equal(JSON.stringify(f.client), '{}');
});

test('CSRF bootstrap failures and malformed tokens never dispatch credentials', async () => {
  for (const data of [{}, {csrfToken: null}, {csrfToken: ''}, {csrfToken: PASSWORD}, {csrfToken: 'a'.repeat(63)}, {csrfToken: '\r\n' + TOKEN_A}]) {
    const f = fixture(() => Promise.resolve(reply(200, data)));
    await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'unexpected_response', status: 200});
    assert.equal(f.calls.length, 1);
  }
  const f = fixture(() => Promise.resolve(reply(403, {code: 'csrf_failed'})));
  await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'csrf_failed', kind: 'csrf', status: 403});
  assert.equal(f.calls.length, 1);
});

test('CSRF rejection is not replayed; only a new explicit request acquires a new token', async () => {
  let boots = 0, submits = 0;
  const f = fixture(url => Promise.resolve(url.endsWith('/csrf') ? reply(200, {csrfToken: ++boots === 1 ? TOKEN_A : TOKEN_B})
    : ++submits === 1 ? reply(403, {code: 'csrf_failed', detail: PASSWORD}) : reply(200, {mfa_required: true})));
  await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'csrf_failed', status: 403});
  assert.equal(f.calls.length, 2);
  await tick(); assert.equal(f.calls.length, 2);
  await f.client.request('/api/auth/login', {body: {password: 'new-explicit-submission'}});
  assert.equal(f.calls.length, 4);
  assert.equal(f.calls[3].options.headers['X-CSRFToken'], TOKEN_B);
});

test('HTTP status and existing stable identifiers survive with safe error messages', async () => {
  for (const [status, code, kind] of [[400, 'validation_error', 'http'], [401, 'invalid_credentials', 'http'],
    [401, 'authentication_required', 'unauthenticated'], [401, 'mfa_session_expired', 'session_expired'],
    [403, 'csrf_failed', 'csrf'], [403, 'mfa_method_not_allowed', 'authorization'],
    [403, 'mfa_locked', 'authorization'], [429, 'throttled', 'throttled'],
    [429, 'email_code_wait', 'throttled'], [502, 'email_code_send_failed', 'server'], [500, 'csrf_failed', 'server']]) {
    const f = fixture(() => Promise.resolve(reply(status, {code, detail: PASSWORD, traceback: CHALLENGE, password: [CODE]})));
    const error = await f.client.request('/api/auth/me').then(() => assert.fail('HTTP failure resolved'), e => e);
    assert.equal(error instanceof f.api.AuthClientError, true);
    assert.equal(error.code, code); assert.equal(error.status, status); assert.equal(error.kind, kind);
    for (const secret of [PASSWORD, CODE, CHALLENGE]) assert.equal((String(error) + error.stack + JSON.stringify(error)).includes(secret), false);
    assert.equal(error.details, undefined); assert.equal(error.data, undefined); assert.equal(error.cause, undefined);
    assert.equal(f.calls.length, 1);
  }
});

test('unrecognized or malformed server error identifiers cannot echo sensitive data', async () => {
  for (const code of [PASSWORD, {secret: CODE}, null, 42, ['csrf_failed'], 'validation_error\n' + CODE]) {
    const f = fixture(() => Promise.resolve(reply(400, {code, detail: PASSWORD, non_field_errors: [CHALLENGE]})));
    await assert.rejects(f.client.request('/api/auth/me'), e => e.code === 'request_failed' && e.status === 400
      && !JSON.stringify(e).includes(PASSWORD) && !e.message.includes(CHALLENGE));
  }
});

test('Retry-After is a validated raw server hint with no timer or automatic retry', async () => {
  for (const header of ['0', '60', 'Wed, 21 Oct 2037 07:28:00 GMT']) {
    const f = fixture(() => Promise.resolve(reply(429, {code: 'throttled', retry_after: 999}, {'Retry-After': header})));
    await assert.rejects(f.client.request('/api/auth/me'), e => e.status === 429 && e.retryAfter === header);
    assert.equal(f.timers.size, 0); assert.equal(f.calls.length, 1);
  }
  for (const header of [PASSWORD, '-5', '1.5', '1e9', '<script>alert(1)</script>', '9'.repeat(80)]) {
    const f = fixture(() => Promise.resolve(reply(429, {code: 'throttled'}, {'Retry-After': header})));
    await assert.rejects(f.client.request('/api/auth/me'), {retryAfter: null, status: 429});
  }
  const f = fixture(() => Promise.resolve(new Response('<html>traceback</html>', {status: 429, headers: {'Content-Type': 'text/html', 'Retry-After': '30'}})));
  await assert.rejects(f.client.request('/api/auth/me'), {code: 'unexpected_response', status: 429, retryAfter: '30'});
});

test('malformed, empty, wrong-type and oversized responses fail without body disclosure', async () => {
  const responses = [
    () => new Response('<html>' + PASSWORD, {status: 500, headers: {'Content-Type': 'text/html'}}),
    () => new Response('{bad ' + CODE, {status: 200, headers: {'Content-Type': 'application/json'}}),
    () => new Response('', {status: 200, headers: {'Content-Type': 'application/json'}}),
    () => new Response('{}', {status: 200}),
    ...[null, [], 42, PASSWORD].map(data => () => reply(200, data)),
    () => reply(200, {}, {'Content-Length': '262145'}),
    () => reply(200, {huge: 'x'.repeat(262144)})
  ];
  for (const make of responses) {
    const f = fixture(() => Promise.resolve(make()));
    await assert.rejects(f.client.request('/api/auth/me'), e => e.code === 'unexpected_response'
      && [200, 500].includes(e.status) && !e.message.includes(PASSWORD) && !JSON.stringify(e).includes(CODE));
    assert.equal(f.calls.length, 1); assert.equal(f.calls[0].options.signal.aborted, true);
  }
  const invalidUtf8 = new Uint8Array([123, 34, 120, 34, 58, 34, 255, 34, 125]);
  const f = fixture(() => Promise.resolve(new Response(invalidUtf8, {headers: {'Content-Type': 'application/json'}})));
  await assert.rejects(f.client.request('/api/auth/me'), {code: 'unexpected_response', status: 200});
});

test('only logout accepts the existing 204 empty success contract', async () => {
  const f = fixture(url => Promise.resolve(url.endsWith('/csrf') ? reply(200, {csrfToken: TOKEN_A}) : reply(204)));
  assert.deepEqual(plain(await f.client.request('/api/auth/logout')), {status: 204, data: null, retryAfter: null});
  await assert.rejects(f.client.request('/api/auth/me'), {code: 'unexpected_response', status: 204});
});

test('redirect and opaque mock responses are rejected even if fetch ignores redirect:error', async () => {
  for (const changed of [{redirected: true}, {type: 'opaque'}, {type: 'opaqueredirect'}, {url: 'https://evil.example/api/auth/me'},
    {url: ORIGIN + '/api/auth/login'}, {status: 0}]) {
    const f = fixture(() => {
      const response = reply();
      for (const [key, value] of Object.entries(changed)) Object.defineProperty(response, key, {value});
      return Promise.resolve(response);
    });
    await assert.rejects(f.client.request('/api/auth/me'), {code: 'unexpected_response'});
    assert.equal(f.calls.length, 1);
  }
});

test('network errors, including unsafe submission uncertainty, never retain raw exception text', async () => {
  for (const failBootstrap of [false, true]) {
    const f = fixture(url => {
      if (url.endsWith('/csrf') && !failBootstrap) return Promise.resolve(reply(200, {csrfToken: TOKEN_A}));
      throw new Error(PASSWORD + CODE + CHALLENGE);
    });
    await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), e =>
      e.code === 'network_error' && e.kind === 'network' && e.status === 0 && !e.message.includes(PASSWORD) && e.cause === undefined);
    assert.equal(f.calls.length, failBootstrap ? 1 : 2);
  }
});

test('invalid fetch objects and failed body streams are safely classified without raw exceptions', async () => {
  for (const value of [null, {}, {status: 200}, {status: 401, headers: {get: null}}]) {
    const f = fixture(() => Promise.resolve(value));
    await assert.rejects(f.client.request('/api/auth/me'), {code: 'unexpected_response', kind: 'protocol'});
    assert.equal(f.calls.length, 1);
  }
  const f = fixture(() => Promise.resolve(new Response(new ReadableStream({start(controller) {
    controller.error(new Error(PASSWORD + CHALLENGE));
  }}), {status: 401, headers: {'Content-Type': 'application/json'}})));
  await assert.rejects(f.client.request('/api/auth/me'), e => e.code === 'network_error' && e.kind === 'network'
    && e.status === 401 && !e.message.includes(PASSWORD) && e.cause === undefined);
  assert.equal(f.calls.length, 1);
});

test('pre-cancelled signals do not fetch or propagate sensitive abort reasons', async () => {
  const f = fixture(), controller = new AbortController();
  controller.abort(PASSWORD);
  await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}, signal: controller.signal}),
    e => e.code === 'aborted' && e.kind === 'cancelled' && !JSON.stringify(e).includes(PASSWORD));
  assert.equal(f.calls.length, 0);
});

test('cancelling a stalled CSRF bootstrap prevents a late credential dispatch', async () => {
  const boot = deferred();
  const f = fixture(url => url.endsWith('/csrf') ? boot.promise : Promise.resolve(reply()));
  const controller = new AbortController();
  const task = f.client.request('/api/auth/login', {body: {password: PASSWORD}, signal: controller.signal});
  const rejected = assert.rejects(task, {code: 'aborted', kind: 'cancelled'});
  controller.abort(CODE);
  await rejected;
  boot.resolve(reply(200, {csrfToken: TOKEN_A})); await tick();
  assert.equal(f.calls.length, 1); assert.equal(f.calls[0].options.signal.aborted, true);
  assert.equal(f.timers.size, 0);
});

test('duplicate and competing submissions are blocked before reading sensitive payloads', async () => {
  const held = deferred();
  const f = fixture(() => held.promise);
  const first = f.client.request('/api/auth/me');
  let reads = 0;
  const body = {get password() { reads++; return PASSWORD; }};
  await assert.rejects(f.client.request('/api/auth/login', {body}), {code: 'request_in_progress', kind: 'busy'});
  await assert.rejects(f.client.request('/api/auth/me'), {code: 'request_in_progress'});
  await assert.rejects(f.client.request('/api/auth/logout'), {code: 'request_in_progress'});
  assert.equal(reads, 0); assert.equal(f.calls.length, 1);
  held.resolve(reply()); await first;
  assert.equal(f.timers.size, 0);
});

test('double submission during either CSRF acquisition or credential delivery creates one POST', async () => {
  const boot = deferred(), submitted = deferred();
  const f = fixture(url => url.endsWith('/csrf') ? boot.promise : submitted.promise);
  const task = f.client.request('/api/auth/login', {body: {password: PASSWORD}});
  await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'request_in_progress'});
  assert.equal(f.calls.length, 1);
  boot.resolve(reply(200, {csrfToken: TOKEN_A})); await tick();
  assert.equal(f.calls.length, 2);
  await assert.rejects(f.client.request('/api/auth/mfa/verify', {body: {code: CODE}}), {code: 'request_in_progress'});
  submitted.resolve(reply(200, {mfa_required: true})); await task;
  assert.equal(f.calls.length, 2); assert.equal(f.timers.size, 0);
});

test('cancel then replace suppresses delayed old success and old authentication failure', async () => {
  for (const status of [200, 401, 403, 500]) {
    const held = deferred();
    const f = fixture((url, options, count) => count === 1 ? held.promise : Promise.resolve(reply(200, {current: true})));
    const old = f.client.request('/api/auth/me');
    const rejected = assert.rejects(old, {code: 'aborted'});
    await f.client.cancel(); await rejected;
    assert.deepEqual(plain((await f.client.request('/api/auth/options')).data), {current: true});
    held.resolve(reply(status, {old: true, code: 'authentication_required'})); await tick();
    assert.equal(f.calls.length, 2); assert.equal(f.timers.size, 0);
  }
});

test('delayed body cannot leak an earlier response after cancellation and replacement', async () => {
  let body, cancelled = 0;
  const stream = new ReadableStream({start(controller) { body = controller; controller.enqueue(new TextEncoder().encode('{"old":')); }, cancel() { cancelled++; }});
  const f = fixture((url, options, count) => Promise.resolve(count === 1 ? new Response(stream, {headers: {'Content-Type': 'application/json'}}) : reply(200, {current: true})));
  const old = f.client.request('/api/auth/me');
  const rejected = assert.rejects(old, {code: 'aborted'});
  await tick(); await f.client.cancel(); await rejected;
  assert.equal(cancelled, 1);
  assert.deepEqual(plain((await f.client.request('/api/auth/options')).data), {current: true});
  assert.throws(() => body.enqueue(new TextEncoder().encode('true}')));
  assert.equal(f.timers.size, 0);
});

test('one bounded deadline covers bootstrap, fetch and response-body reading without retries', async () => {
  for (const phase of ['csrf', 'submit', 'body']) {
    const held = deferred(); let cancelled = 0;
    const f = fixture(url => {
      if (url.endsWith('/csrf')) return phase === 'csrf' ? held.promise : Promise.resolve(reply(200, {csrfToken: TOKEN_A}));
      if (phase === 'submit') return held.promise;
      return Promise.resolve(new Response(new ReadableStream({cancel() { cancelled++; }}), {headers: {'Content-Type': 'application/json'}}));
    });
    const pending = f.client.request('/api/auth/login', {body: {password: PASSWORD}});
    const rejected = assert.rejects(pending, {code: 'timeout', kind: 'timeout'});
    await tick();
    assert.equal([...f.timers.values()][0].ms, 15000);
    f.expire(); await rejected; await tick();
    assert.equal(f.calls.length, phase === 'csrf' ? 1 : 2);
    assert.equal(f.calls.at(-1).options.signal.aborted, true);
    assert.equal(f.timers.size, 0);
    if (phase === 'body') assert.equal(cancelled, 1);
    held.resolve(reply(200, {csrfToken: TOKEN_A})); await tick();
    assert.equal(f.calls.length, phase === 'csrf' ? 1 : 2);
  }
});

test('cancellation cleanup removes external listeners and allows new requests', async () => {
  const f = fixture(), controller = new AbortController();
  let adds = 0, removes = 0;
  const signal = {get aborted() { return controller.signal.aborted; }, addEventListener(...args) { adds++; controller.signal.addEventListener(...args); },
    removeEventListener(...args) { removes++; controller.signal.removeEventListener(...args); }};
  await f.client.request('/api/auth/me', {signal});
  assert.equal(adds, 1); assert.equal(removes, 1);
  controller.abort();
  await f.client.request('/api/auth/options');
  assert.equal(f.calls.length, 2);
});

test('dispose cancels work and permanently prevents new requests', async () => {
  const held = deferred(), f = fixture(() => held.promise);
  const task = f.client.request('/api/auth/me');
  const rejected = assert.rejects(task, {code: 'aborted'});
  await f.client.dispose(); await rejected;
  await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'client_disposed'});
  await f.client.cancel(); await f.client.dispose();
  assert.equal(f.calls.length, 1); assert.equal(f.timers.size, 0);
  held.resolve(reply()); await tick();
});

test('all supported submission contracts issue exactly one POST and never choose a factor', async () => {
  const routes = ['/api/auth/login', '/api/auth/logout', '/api/auth/email/start', '/api/auth/email/verify',
    '/api/auth/mfa/verify', '/api/auth/mfa/enroll/begin', '/api/auth/mfa/enroll/confirm',
    '/api/auth/mfa/email/send', '/api/auth/mfa/email/verify', '/api/auth/mfa/passkey/options', '/api/auth/mfa/passkey/verify'];
  for (const status of [200, 400, 401, 403, 429, 503]) {
    for (const route of routes) {
      const f = fixture(url => Promise.resolve(url.endsWith('/csrf') ? reply(200, {csrfToken: TOKEN_A})
        : reply(status, {code: 'mfa_method_not_allowed', mfa_required: true, passkey_available: true, email_code_available: false})));
      const task = f.client.request(route, {body: {code: CODE}});
      if (status === 200) await task;
      else await assert.rejects(task, {status, code: 'mfa_method_not_allowed'});
      await tick();
      assert.equal(f.calls.length, 2); assert.equal(f.calls[1].url, ORIGIN + route);
      assert.equal(f.calls[1].options.method, 'POST'); assert.equal(f.timers.size, 0);
    }
  }
});

test('success data is returned without inventing verified identity or retaining one-time secrets', async () => {
  const payload = {mfa_required: true, mfa_enrollment_required: true, email_code_available: false,
    secret: CHALLENGE, recovery_codes: [CODE]};
  const f = fixture(() => Promise.resolve(reply(200, payload)));
  const result = await f.client.request('/api/auth/me');
  assert.deepEqual(plain(result.data), payload);
  assert.equal(result.verified, undefined); assert.equal(result.authenticated, undefined);
  assert.deepEqual(Object.keys(f.client).sort(), ['cancel', 'dispose', 'request']);
  assert.equal(JSON.stringify(f.client), '{}');
  assert.equal(Object.isFrozen(f.client), true); assert.equal(Object.isFrozen(result), true);
});

test('known gateway environments refuse dispatch and do not adopt context or issue gateway credentials', async () => {
  for (const flags of [{JTH_GATEWAY: true}, {JTH_GATEWAY_LOGIN: true}, {jthGatewaySession: {}}]) {
    const f = fixture(null, flags);
    await assert.rejects(f.client.request('/api/auth/login', {body: {password: PASSWORD}}), {code: 'unsupported_context'});
    assert.equal(f.calls.length, 0);
  }
  const boot = deferred(), f = fixture(() => boot.promise);
  const pending = f.client.request('/api/auth/login', {body: {password: PASSWORD}});
  f.env.JTH_GATEWAY = true;
  boot.resolve(reply(200, {csrfToken: TOKEN_A}));
  await assert.rejects(pending, {code: 'unsupported_context'});
  assert.equal(f.calls.length, 1);
});

test('browser-global loading is passive and uses no logging, storage, analytics or DOM controllers', async () => {
  const f = fixture();
  vm.runInNewContext(source, {window: f.env}, {filename: 'auth_client.js'});
  assert.deepEqual(Object.keys(f.env.JTHAuthClient).sort(), ['AuthClientError', 'createClient']);
  assert.equal(f.calls.length, 0);
  const client = f.env.JTHAuthClient.createClient();
  await client.request('/api/auth/login', {body: {password: PASSWORD, code: CODE}});
  await client.dispose();
  assert.equal(JSON.stringify(client), '{}');
});

test('invalid JSON request bodies never dispatch or include secrets in serialization errors', async () => {
  const f = fixture(), body = {password: PASSWORD}; body.self = body;
  await assert.rejects(f.client.request('/api/auth/login', {body}), e => e.code === 'invalid_request' && !e.message.includes(PASSWORD));
  await assert.rejects(f.client.request('/api/auth/login', {body: {toJSON() { throw new Error(CODE); }}}),
    e => e.code === 'invalid_request' && e.cause === undefined && !e.message.includes(CODE));
  assert.equal(f.calls.length, 0);
});
