/* Ordinary-Django authentication presentation. APIs and middleware own authentication. */
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else {
    root.JTHAuthPages = api;
    if (root.document.readyState === 'loading') root.document.addEventListener('DOMContentLoaded', () => api.mount(root));
    else api.mount(root);
  }
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const CONTINUE = '/auth/continue/';
  const ACTIONS = Object.freeze({password: '/api/auth/login', totp: '/api/auth/mfa/verify',
    recovery: '/api/auth/mfa/verify', email: '/api/auth/mfa/email/verify'});
  const MESSAGES = Object.freeze({
    invalid_credentials: 'That username and password were not accepted. Check them and try again.',
    mfa_invalid_code: 'That code was not accepted. Enter the current code from your authenticator.',
    mfa_locked: 'Verification is locked. Contact the person who administers your account.',
    mfa_session_expired: 'This sign-in attempt expired. Start a fresh sign-in.',
    authentication_required: 'Your session is no longer available. Start a fresh sign-in.',
    mfa_not_enrolled: 'Authenticator setup is required. Check your sign-in state for the next step.',
    csrf_failed: 'The security check failed. Check your sign-in state before submitting again.',
    throttled: 'Too many attempts. Follow the server retry guidance before trying again.',
    mfa_method_not_allowed: 'Emailed verification is not available for this sign-in. Check your sign-in state for eligible methods.',
    email_code_wait: 'A code was requested recently. Follow the server retry guidance, or enter a code you already received.',
    email_code_invalid: 'That emailed code was not accepted or has expired. Check it, or explicitly request a new code when allowed.',
    email_code_send_failed: 'The email could not be sent. Check your sign-in state before trying again.',
    email_codes_not_enabled: 'Emailed verification is not enabled for this account. Check your available methods.',
    email_codes_unavailable: 'Emailed verification is unavailable. Check your available methods.'
  });

  function createController({action, client, onState, clearSensitive, navigate}) {
    if (!Object.hasOwn(ACTIONS, action)) throw new Error('Unsupported authentication form');
    let busy = false, blocked = false, closed = false, generation = 0;
    function emit(value) { onState(Object.freeze(value)); }
    function ready() { emit({phase: 'ready', message: '', code: '', status: 0, retryAfter: null}); }
    ready();

    async function submit(values) {
      if (busy || blocked || closed) return;
      let body;
      if (action === 'password' && typeof values?.username === 'string' && values.username.trim()
          && typeof values.password === 'string' && values.password) {
        body = {username: values.username, password: values.password};
      } else if (action === 'totp' && typeof values?.code === 'string' && /^[0-9]{6}$/.test(values.code.trim())) {
        body = {code: values.code.trim()};
      } else if (['recovery', 'email'].includes(action) && typeof values?.code === 'string' && values.code.trim()) {
        body = {code: values.code}; // Format, normalization and acceptance belong to the existing API.
      }
      values = undefined;
      if (!body) {
        clearSensitive();
        emit({phase: 'error', code: 'validation_error', status: 0, retryAfter: null,
          message: action === 'password' ? 'Enter your username and password.' : action === 'recovery'
            ? 'Enter a saved recovery code.' : action === 'email' ? 'Enter the emailed verification code.' : 'Enter the six-digit authenticator code.'});
        return;
      }
      return run(ACTIONS[action], body);
    }

    async function run(path, body, sending = false) {
      if (busy || blocked || closed) return;
      busy = true;
      const current = ++generation;
      const operation = sending ? 'send' : 'verify';
      emit({phase: 'busy', operation, message: sending ? 'Requesting a verification email…' : 'Submitting securely…', code: '', status: 0, retryAfter: null});
      try {
        const pending = client.request(path, {method: 'POST', body});
        body = undefined;
        clearSensitive();
        const response = await pending;
        if (closed || current !== generation) return;
        if (response?.status !== 200) throw {kind: 'protocol'};
        if (sending) {
          emit({phase: 'sent', operation, message: 'A code was sent to the confirmed email address for your account.', code: '', status: response.status, retryAfter: null});
          return;
        }
        blocked = true;
        emit({phase: 'checking', message: 'Checking your sign-in state…', code: '', status: response.status, retryAfter: null});
        navigate(CONTINUE); // Never interpret JSON flags as permission to enter /app/.
      } catch (error) {
        if (closed || current !== generation) return;
        const code = typeof error?.code === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(error.code) ? error.code : 'request_failed';
        const status = Number.isInteger(error?.status) ? error.status : 0;
        const retryAfter = typeof error?.retryAfter === 'string' ? error.retryAfter : null;
        const uncertain = ['network', 'timeout', 'cancelled', 'protocol', 'server'].includes(error?.kind) || status >= 500;
        blocked = uncertain || ['csrf_failed', 'mfa_locked', 'mfa_session_expired', 'authentication_required', 'mfa_not_enrolled',
          'mfa_method_not_allowed', 'email_codes_not_enabled', 'email_codes_unavailable'].includes(code);
        emit({phase: blocked ? 'blocked' : 'error', operation, code, status, retryAfter,
          message: uncertain ? 'The outcome is uncertain. The request may have reached the server. Check sign-in state before trying again.'
            : code === 'mfa_invalid_code' && action === 'recovery' ? 'That recovery code was not accepted. Check a saved, unused code and try again.'
            : MESSAGES[code] || 'The request was rejected. Check your sign-in state or try again deliberately.'});
      } finally {
        body = undefined;
        clearSensitive();
        if (current === generation) busy = false;
      }
    }
    async function stop() {
      if (closed || !busy) { clearSensitive(); return; }
      ++generation;
      busy = false;
      blocked = true;
      clearSensitive();
      emit({phase: 'blocked', code: 'aborted', status: 0, retryAfter: null,
        message: 'Stopped waiting. The request may already have reached the server. Check sign-in state before trying again.'});
      await client.cancel();
    }
    async function abandon() {
      if (closed) return;
      closed = true;
      ++generation;
      clearSensitive();
      emit({phase: 'left', message: '', code: '', status: 0, retryAfter: null});
      await client.dispose();
    }
    return Object.freeze({submit, stop, abandon,
      sendEmail() { return action === 'email' ? run('/api/auth/mfa/email/send', {}, true) : Promise.reject(new Error('Unsupported authentication action')); },
      hidden() { return busy ? stop() : (clearSensitive(), Promise.resolve()); }});
  }

  function mount(env) {
    const doc = env.document, form = doc.getElementById('auth-form');
    if (!form) {
      env.addEventListener('pageshow', event => { if (event.persisted) env.location.replace(CONTINUE); });
      return;
    }
    const fields = doc.getElementById('auth-fields'), status = doc.getElementById('auth-status'),
      error = doc.getElementById('auth-error'), meta = doc.getElementById('auth-error-meta'),
      recheck = doc.getElementById('auth-recheck'), cancel = doc.getElementById('auth-cancel'),
      password = doc.getElementById('password'), toggle = doc.getElementById('password-toggle'),
      sendForm = doc.getElementById('email-send-form'), sendButton = doc.getElementById('email-send');
    const inputs = [...form.querySelectorAll('input')];
    function clearSensitive() {
      inputs.filter(input => input.name !== 'username').forEach(input => { input.value = ''; });
      if (password) password.type = 'password';
      if (toggle) { toggle.textContent = 'Show'; toggle.setAttribute('aria-pressed', 'false'); }
    }
    if (!env.JTHAuthClient || env.JTH_GATEWAY || env.JTH_GATEWAY_LOGIN || env.jthGatewaySession) {
      error.textContent = 'This form is unavailable. Use sign-in help or the existing interface.';
      return;
    }
    let controller;
    try {
      controller = createController({action: form.dataset.authAction, client: env.JTHAuthClient.createClient(),
        navigate: path => env.location.replace(path), clearSensitive,
        onState(state) {
          fields.disabled = ['busy', 'blocked', 'checking', 'left'].includes(state.phase);
          if (sendButton) sendButton.disabled = fields.disabled;
          if (sendForm) sendForm.setAttribute('aria-busy', String(state.phase === 'busy' && state.operation === 'send'));
          form.setAttribute('aria-busy', String(state.phase === 'busy'));
          cancel.hidden = state.phase !== 'busy';
          const failed = ['error', 'blocked'].includes(state.phase);
          status.textContent = failed ? '' : state.message;
          error.textContent = failed ? state.message : '';
          error.dataset.code = failed ? state.code : '';
          error.dataset.httpStatus = failed ? String(state.status) : '';
          meta.dataset.retryAfter = failed ? state.retryAfter || '' : '';
          meta.textContent = failed && state.retryAfter
            ? (/^\d+$/.test(state.retryAfter) ? 'Wait at least ' + state.retryAfter + ' seconds before trying again.'
              : 'Wait until ' + state.retryAfter + ' before trying again.') : '';
          recheck.hidden = !failed;
          inputs.forEach(input => input.setAttribute('aria-invalid', String(failed && state.phase === 'error' && state.operation !== 'send')));
          // Live regions announce outcomes; never move focus on app switching or replies.
        }});
    } catch (_) {
      fields.disabled = true;
      error.textContent = 'This form could not start. Reload the page or read sign-in help.';
      return;
    }
    form.addEventListener('submit', event => {
      event.preventDefault();
      const values = {};
      inputs.forEach(input => { values[input.name] = input.value; });
      void controller.submit(values);
    });
    sendForm?.addEventListener('submit', event => { event.preventDefault(); void controller.sendEmail(); });
    toggle?.addEventListener('click', () => {
      const showing = password.type === 'password';
      password.type = showing ? 'text' : 'password';
      toggle.textContent = showing ? 'Hide' : 'Show';
      toggle.setAttribute('aria-pressed', String(showing));
    });
    cancel.addEventListener('click', () => { void controller.stop(); });
    doc.addEventListener('visibilitychange', () => { if (doc.hidden) void controller.hidden(); });
    env.addEventListener('pagehide', () => {
      inputs.forEach(input => { input.value = ''; });
      void controller.abandon();
    });
    env.addEventListener('pageshow', event => {
      if (event.persisted) {
        inputs.forEach(input => { input.value = ''; });
        void controller.abandon();
        env.location.replace(CONTINUE);
      }
    });
  }
  return Object.freeze({createController, mount});
});
