/* Ordinary-Django authentication HTTP transport; not authentication authority.
 *
 * JTHAuthClient.createClient({timeoutMs = 15000}) exposes:
 *   request(exactPath, {method?, body?, signal?, withEnrollmentDisclosure?: true})
 *     -> {status, data, retryAfter, enrollmentDisclosure?}
 * The disclosure opt-in is allowed only for enrollment begin and validates the
 * ordinary-only header on that exact successful issuance response. Other return
 * envelopes and all endpoint/method restrictions remain unchanged.
 *   cancel() -> Promise<void> (abort and release the active request slot)
 *   dispose() -> Promise<void> (cancel and permanently close this instance)
 * fetchImpl is an optional trusted test/integration dependency, not a URL override.
 *
 * Methods are fixed by the allowlist. Every POST first acquires a fresh CSRF
 * token. Nothing is retried, including CSRF failures. One operation per instance
 * prevents duplicate/overlapping submissions. Controllers must await cancel()
 * before replacing an action and dispose() when abandoning their view.
 * Cancellation/timeouts cannot undo a request already accepted by the server.
 * A failed response may follow a completed submission; consult server authority
 * before deciding to submit again. No error triggers an automatic retry here.
 * This is not cross-tab, gateway, or server-session lineage protection.
 *
 * Returned data is the server's JSON, never a client claim of verified identity.
 * Success payloads may contain one-time enrollment/recovery material: callers
 * must keep it ephemeral and render it safely. This module persists/logs nothing,
 * retains no response cache, and never includes raw bodies/details in errors.
 * It cannot erase browser/network memory or references retained by callers.
 * Retry-After is a validated raw header hint, not a countdown or retry policy.
 */
(function (root, factory) {
  'use strict';
  const api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.JTHAuthClient = api;
})(typeof window === 'object' ? window : globalThis, function (root) {
  'use strict';
  const ROUTES = new Map([
    ['/api/auth/csrf', 'GET'], ['/api/auth/options', 'GET'], ['/api/auth/me', 'GET'],
    ['/api/auth/login', 'POST'], ['/api/auth/logout', 'POST'],
    ['/api/auth/email/start', 'POST'], ['/api/auth/email/verify', 'POST'],
    ['/api/auth/mfa/status', 'GET'], ['/api/auth/mfa/verify', 'POST'],
    ['/api/auth/mfa/enroll/begin', 'POST'], ['/api/auth/mfa/enroll/confirm', 'POST'],
    ['/api/auth/mfa/email/send', 'POST'], ['/api/auth/mfa/email/verify', 'POST'],
    ['/api/auth/mfa/passkey/options', 'POST'], ['/api/auth/mfa/passkey/verify', 'POST']
  ]);
  const SERVER_CODES = new Set([
    'invalid_credentials', 'csrf_failed', 'authentication_required', 'permission_denied',
    'validation_error', 'request_failed', 'not_found', 'method_not_allowed', 'parse_error',
    'not_acceptable', 'unsupported_media_type', 'throttled', 'mfa_required',
    'mfa_enrollment_required', 'mfa_session_expired', 'mfa_method_not_allowed',
    'mfa_invalid_code', 'mfa_locked', 'mfa_not_enrolled', 'mfa_not_started', 'mfa_already_enrolled',
    'email_signin_unavailable', 'email_invalid', 'email_code_send_failed', 'email_code_wait',
    'email_code_invalid', 'email_codes_unavailable', 'email_codes_not_enabled', 'email_address_missing',
    'passkeys_unavailable', 'passkey_not_registered', 'passkey_challenge_invalid',
    'passkey_invalid', 'passkey_limit_reached'
  ]);
  const MESSAGES = Object.freeze({
    request: 'The authentication request is not supported.',
    busy: 'An authentication request is already in progress.',
    cancelled: 'The request was cancelled. It may already have reached the server.',
    timeout: 'The request timed out. Check server state before submitting again.',
    network: 'Connection failed. Check server state before submitting again.',
    protocol: 'The server returned an unexpected response.',
    csrf: 'The security token was rejected. Refresh before submitting again.',
    session_expired: 'This sign-in attempt expired. Sign in again.',
    unauthenticated: 'Authentication is required.',
    authorization: 'This request is not allowed.',
    throttled: 'Too many requests. Check the server retry guidance.',
    server: 'The server could not complete the request.',
    http: 'The authentication request was rejected.'
  });
  const MAX_RESPONSE_BYTES = 262144;

  class AuthClientError extends Error {
    constructor(code, kind, status = 0, retryAfter = null) {
      super(MESSAGES[kind] || MESSAGES.http);
      this.name = 'AuthClientError';
      this.code = code;
      this.kind = kind;
      this.status = status;
      this.retryAfter = retryAfter;
    }
  }
  const invalid = () => new AuthClientError('invalid_request', 'request');
  const unexpected = status => new AuthClientError('unexpected_response', 'protocol', status);

  function retryHeader(response) {
    const value = response.headers.get('Retry-After');
    if (typeof value !== 'string' || value.length > 64) return null;
    const raw = value.trim();
    if (/^(0|[1-9]\d{0,9})$/.test(raw)) return raw;
    if (/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(raw)
        && Number.isFinite(Date.parse(raw))) return raw;
    return null;
  }

  function createClient(config = {}) {
    if (!config || typeof config !== 'object' || Array.isArray(config)
        || Object.keys(config).some(k => !['fetchImpl', 'timeoutMs'].includes(k))) throw invalid();
    const fetchImpl = config.fetchImpl === undefined ? root.fetch.bind(root) : config.fetchImpl;
    const timeoutMs = config.timeoutMs === undefined ? 15000 : config.timeoutMs;
    if (typeof fetchImpl !== 'function' || !Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 60000) throw invalid();
    let origin;
    try {
      const url = new root.URL(root.location.origin);
      if (!['http:', 'https:'].includes(url.protocol) || url.origin !== root.location.origin) throw invalid();
      origin = url.origin;
    } catch (_) { throw invalid(); }
    let active = null, serial = 0, disposed = false;

    function ordinary() {
      if (root.JTH_GATEWAY || root.JTH_GATEWAY_LOGIN || root.jthGatewaySession)
        throw new AuthClientError('unsupported_context', 'request');
    }
    function check(op) {
      if (op.reason) throw new AuthClientError(op.reason, op.reason === 'timeout' ? 'timeout' : 'cancelled', op.status);
      if (active !== op || serial !== op.serial) throw new AuthClientError('stale_response', 'cancelled');
      ordinary();
    }
    function stop(op, reason) {
      if (active !== op || op.reason) return;
      op.reason = reason;
      serial++;
      op.payload = undefined;
      op.controller.abort();
      if (op.reader) {
        try { Promise.resolve(op.reader.cancel()).catch(() => {}); } catch (_) { /* Best-effort resource cleanup. */ }
      }
      op.rejectStop(new AuthClientError(reason, reason === 'timeout' ? 'timeout' : 'cancelled', op.status));
    }

    async function json(response, op) {
      const type = response.headers.get('Content-Type') || '';
      if (!/^application\/(json|problem\+json)(\s*;|$)/i.test(type)) throw unexpected(response.status);
      const length = response.headers.get('Content-Length');
      if (length && /^\d+$/.test(length) && Number(length) > MAX_RESPONSE_BYTES) throw unexpected(response.status);
      if (!response.body || typeof response.body.getReader !== 'function') throw unexpected(response.status);
      const reader = response.body.getReader();
      op.reader = reader;
      let text = '', size = 0;
      const decoder = new root.TextDecoder('utf-8', {fatal: true});
      try {
        while (true) {
          check(op);
          const chunk = await reader.read();
          check(op);
          if (chunk.done) break;
          size += chunk.value.byteLength;
          if (size > MAX_RESPONSE_BYTES) throw unexpected(response.status);
          try { text += decoder.decode(chunk.value, {stream: true}); }
          catch (_) { throw unexpected(response.status); }
        }
        let data;
        try { text += decoder.decode(); data = JSON.parse(text); }
        catch (_) { throw unexpected(response.status); }
        if (!data || typeof data !== 'object' || Array.isArray(data)) throw unexpected(response.status);
        return data;
      } finally {
        op.reader = null;
        try { reader.releaseLock(); } catch (_) { /* A cancelled stream may already be released. */ }
      }
    }

    async function send(op, path, method, headers, body) {
      check(op);
      op.status = 0;
      const url = origin + path;
      let fetching;
      try {
        fetching = fetchImpl(url, {method, headers, body, credentials: 'same-origin',
          mode: 'same-origin', cache: 'no-store', redirect: 'error', signal: op.controller.signal});
      } finally { body = undefined; }
      const response = await fetching;
      check(op);
      if (!response || !Number.isInteger(response.status) || response.status < 200 || response.status > 599) throw unexpected(0);
      op.status = response.status;
      if (!response.headers || typeof response.headers.get !== 'function') throw unexpected(response.status);
      if (response.redirected || response.type === 'opaque' || response.type === 'opaqueredirect'
          || (response.url && response.url !== url)) throw unexpected(response.status);
      const retryAfter = retryHeader(response);
      if (response.status === 204) {
        if (path !== '/api/auth/logout') throw unexpected(204);
        return Object.freeze({status: 204, data: null, retryAfter});
      }
      let data;
      try { data = await json(response, op); }
      catch (error) {
        if (error instanceof AuthClientError) error.retryAfter = retryAfter;
        throw error;
      }
      check(op);
      if (response.status >= 300) {
        const code = SERVER_CODES.has(data.code) ? data.code : 'request_failed';
        const kind = response.status >= 500 ? 'server' : response.status === 429 ? 'throttled'
          : response.status === 403 && code === 'csrf_failed' ? 'csrf'
          : response.status === 401 && code === 'mfa_session_expired' ? 'session_expired'
          : response.status === 401 && code === 'authentication_required' ? 'unauthenticated'
          : response.status === 403 ? 'authorization' : 'http';
        throw new AuthClientError(code, kind, response.status, retryAfter);
      }
      if (op.disclosure && path === '/api/auth/mfa/enroll/begin') {
        const binding = response.headers.get('X-JTH-Enrollment-Disclosure');
        if (response.status !== 200 || typeof binding !== 'string' || !/^ed1\.[0-9a-f]{64}$/.test(binding)) throw unexpected(response.status);
        return Object.freeze({status: response.status, data, retryAfter, enrollmentDisclosure: binding});
      }
      return Object.freeze({status: response.status, data, retryAfter});
    }

    async function perform(op, path, method) {
      const headers = {Accept: 'application/json'};
      if (method === 'POST') {
        const csrf = await send(op, '/api/auth/csrf', 'GET', {Accept: 'application/json'});
        check(op);
        // The existing endpoint returns Django's 64-character masked token.
        if (typeof csrf.data.csrfToken !== 'string' || !/^[a-zA-Z0-9]{64}$/.test(csrf.data.csrfToken)) throw unexpected(csrf.status);
        headers['X-CSRFToken'] = csrf.data.csrfToken;
      }
      let payload = op.payload;
      op.payload = undefined;
      if (payload !== undefined) headers['Content-Type'] = 'application/json';
      const result = send(op, path, method, headers, payload);
      payload = undefined;
      return result;
    }

    async function request(path, options = {}) {
      if (disposed) throw new AuthClientError('client_disposed', 'request');
      ordinary();
      if (typeof path !== 'string' || !ROUTES.has(path) || !options || typeof options !== 'object' || Array.isArray(options)
          || Object.keys(options).some(k => !['method', 'body', 'signal', 'withEnrollmentDisclosure'].includes(k))) throw invalid();
      if (options.withEnrollmentDisclosure !== undefined && (options.withEnrollmentDisclosure !== true || path !== '/api/auth/mfa/enroll/begin')) throw invalid();
      const method = options.method === undefined ? ROUTES.get(path) : options.method;
      if (method !== ROUTES.get(path) || (method === 'GET' && options.body !== undefined)) throw invalid();
      if (active) throw new AuthClientError('request_in_progress', 'busy');
      const signal = options.signal;
      if (signal !== undefined && signal !== null && (typeof signal.aborted !== 'boolean'
          || typeof signal.addEventListener !== 'function' || typeof signal.removeEventListener !== 'function')) throw invalid();
      if (signal && signal.aborted) throw new AuthClientError('aborted', 'cancelled');
      let payload;
      try {
        if (options.body !== undefined) {
          if (!options.body || Object.prototype.toString.call(options.body) !== '[object Object]') throw invalid();
          payload = JSON.stringify(options.body);
          if (payload === undefined) throw invalid();
        }
      } catch (_) { throw invalid(); }
      const op = {serial: ++serial, controller: new root.AbortController(), reason: null, status: 0, payload, reader: null,
        disclosure: options.withEnrollmentDisclosure === true};
      payload = undefined;
      options = undefined;
      op.done = new Promise(resolve => { op.release = resolve; });
      const stopped = new Promise((_, reject) => { op.rejectStop = reject; });
      active = op;
      const abort = () => stop(op, 'aborted');
      if (signal) signal.addEventListener('abort', abort, {once: true});
      const timer = root.setTimeout(() => stop(op, 'timeout'), timeoutMs);
      if (signal && signal.aborted) abort();
      try {
        const result = await Promise.race([perform(op, path, method), stopped]);
        check(op);
        return result;
      } catch (error) {
        op.controller.abort();  // Close unread bodies on protocol/HTTP failures too.
        if (op.reason) throw new AuthClientError(op.reason, op.reason === 'timeout' ? 'timeout' : 'cancelled', op.status);
        if (error instanceof AuthClientError) throw error;
        throw new AuthClientError('network_error', 'network', op.status);
      } finally {
        root.clearTimeout(timer);
        if (signal) signal.removeEventListener('abort', abort);
        op.payload = undefined;
        if (op.reader) { try { Promise.resolve(op.reader.cancel()).catch(() => {}); } catch (_) { /* Cleanup only. */ } }
        op.reader = null;
        if (active === op) active = null;
        op.release();
      }
    }

    function cancel() {
      if (!active) return Promise.resolve();
      const op = active;
      stop(op, 'aborted');
      return op.done;
    }
    function dispose() { disposed = true; return cancel(); }
    return Object.freeze({request, cancel, dispose});
  }
  return Object.freeze({createClient, AuthClientError});
});
