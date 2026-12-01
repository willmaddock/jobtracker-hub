/* Django transport only. Legacy URLs are never adapted or retried here. */
(function (root) {
  "use strict";
  class ApiError extends Error {
    constructor(code, message, status = 0, details = null, context = null) {
      super(message); this.code = code; this.status = status;
      this.details = details; this.context = context;
    }
  }
  function decode(status, text, context) {
    let data = null;
    if (text) {
      try { data = JSON.parse(text); }
      catch (_) { throw new ApiError("unexpected_response", "Unexpected server response.", status, null, context); }
    }
    if (status < 200 || status >= 300) {
      const message = data && typeof data.detail === "string" ? data.detail : "Request failed. Check your input and try again.";
      throw new ApiError(data && data.code || "request_failed", message, status, data, context);
    }
    if (!text && status !== 204) throw new ApiError("unexpected_response", "Unexpected empty response.", status, null, context);
    return data;
  }
  function createClient({ context, fetchImpl = root.fetch.bind(root), xhrFactory = () => new root.XMLHttpRequest() }) {
    let csrf = null;
    function check(c) {
      if (!context.current(c)) throw new ApiError("stale_response", "This request belongs to an earlier view.", 0, null, c);
    }
    function pathCheck(path) {
      if (!/^\/api\/(?!\/)/.test(path) || /[\\#]/.test(path) || path.split("/").includes("..")) {
        throw new ApiError("invalid_request", "Expected a same-origin API path.");
      }
    }
    async function request(path, { method = "GET", body, captured = context.capture(), signal, withStatus = false, withEnrollmentDisclosure = false } = {}) {
      pathCheck(path); check(captured);
      if (withEnrollmentDisclosure && (path !== "/api/auth/mfa/enroll/begin" || method !== "POST" || withStatus
          || root.JTH_GATEWAY || root.JTH_GATEWAY_LOGIN || root.jthGatewaySession)) {
        throw new ApiError("invalid_request", "Enrollment disclosure is an ordinary-only begin response.");
      }
      const unsafe = !["GET", "HEAD", "OPTIONS"].includes(method);
      if (unsafe && !csrf) throw new ApiError("csrf_required", "Refresh authentication before trying again.");
      if (signal && signal.aborted) throw new ApiError("aborted", "Request canceled.", 0, null, captured);
      const payload = body === undefined ? undefined : JSON.stringify(body);
      const controller = new AbortController();
      const externalAbort = () => controller.abort();
      if (signal) signal.addEventListener("abort", externalAbort, {once:true});
      const release = !unsafe ? context.trackRead(() => controller.abort()) : () => {};
      const headers = { Accept: "application/json" };
      if (unsafe) headers["X-CSRFToken"] = csrf;
      if (payload !== undefined) headers["Content-Type"] = "application/json";
      try {
        const response = await fetchImpl(path, { method, headers, body: payload, credentials: "same-origin", cache: "no-store", signal: controller.signal, ...(withEnrollmentDisclosure ? {redirect:"manual"} : {}) });
        const read = async raw => {
          const text = await raw.text();
          check(captured);
          return decode(raw.status, text, captured);
        };
        // Decode before a gateway authentication transition can adopt its context.
        const guard = root.jthGatewaySession;
        const data = guard ? await guard.consume(response, read) : await read(response);
        if (withEnrollmentDisclosure) {
          const binding = response.headers?.get("X-JTH-Enrollment-Disclosure");
          const expected = root.location && new URL(path, root.location.origin).href;
          if (!expected || response.status !== 200 || response.redirected || response.url !== expected
              || typeof binding !== "string" || !/^ed1\.[0-9a-f]{64}$/.test(binding)) {
            throw new ApiError("unexpected_response", "Enrollment disclosure could not be verified.", response.status);
          }
          return {data, enrollmentDisclosure:binding};
        }
        return withStatus ? {status:response.status,data} : data;
      } catch (e) {
        check(captured);
        if (e instanceof ApiError) throw e;
        throw new ApiError(e.name === "AbortError" ? "aborted" : "network_error", unsafe ? "Connection lost. The change may have completed. Refresh before trying again." : "Connection failed. Try again.", 0, null, captured);
      } finally { release(); if (signal) signal.removeEventListener("abort", externalAbort); }
    }
    function safeId(value) {
      if (!Number.isSafeInteger(value) || value < 1) throw new ApiError("unsafe_identifier", "This identifier cannot be represented safely in this browser workflow.");
      return value;
    }
    function retainedPath(captured) {
      check(captured);
      if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
      return `/api/workspaces/${safeId(captured.workspace)}/retained-messages/`;
    }
    function reviewDisposition(reviewId, transition, {expectedRevision, captured = context.capture(), signal} = {}) {
      check(captured);
      if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
      const workspace = safeId(captured.workspace), id = safeId(reviewId);
      if (!Number.isSafeInteger(expectedRevision) || expectedRevision < 0 || !Number.isSafeInteger(expectedRevision + 1))
        throw new ApiError("unsafe_revision", "The disposition revision cannot be represented safely.");
      return request(`/api/workspaces/${workspace}/application-reviews/${id}/${transition}/`, {
        method:"POST", body:{expected_revision:expectedRevision}, captured, signal
      });
    }
    return {
      request,
      readRetainedMessages({after = null, captured = context.capture(), signal} = {}) {
        const path = retainedPath(captured), query = new URLSearchParams();
        if (after !== null) query.set("after", safeId(after));
        return request(path + (query.size ? "?" + query.toString() : ""), {captured, signal});
      },
      readRetainedReviewSource(sourceId, {captured = context.capture(), signal} = {}) {
        return request(retainedPath(captured) + safeId(sourceId) + "/", {captured, signal});
      },
      readRetainedExtractionEvidence(retainedMessageId, {cursor = null, captured = context.capture(), signal} = {}) {
        const path = retainedPath(captured) + safeId(retainedMessageId) + "/posting-extractions/";
        const query = new URLSearchParams();
        if (cursor !== null) {
          if (typeof cursor !== "string" || !cursor) throw new ApiError("invalid_request", "Invalid evidence navigation.");
          query.set("cursor", cursor);
        }
        return request(path + (query.size ? "?" + query.toString() : ""), {captured, signal});
      },
      readApplications({captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/applications/`, {captured, signal});
      },
      readApplication(applicationId, {captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/applications/${safeId(applicationId)}/`, {captured, signal});
      },
      readApplicationReviews({after = null, captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        const query = new URLSearchParams();
        if (after !== null) query.set("after", safeId(after));
        return request(`/api/workspaces/${safeId(captured.workspace)}/application-reviews/` + (query.size ? "?" + query.toString() : ""), {captured, signal});
      },
      readApplicationReview(reviewId, {captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/application-reviews/${safeId(reviewId)}/`, {captured, signal});
      },
      attachApplicationReview(reviewId, applicationId, {captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/application-reviews/${safeId(reviewId)}/attach/`, {
          method:"POST", body:{application_id:safeId(applicationId)}, captured, signal, withStatus:true
        });
      },
      dismissApplicationReview(reviewId, options = {}) { return reviewDisposition(reviewId, "dismiss", options); },
      restoreApplicationReview(reviewId, options = {}) { return reviewDisposition(reviewId, "restore", options); },
      readCategories({captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/categories/?show_archived=true`, {captured, signal});
      },
      readCategory(categoryId, {captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/categories/${safeId(categoryId)}/`, {captured, signal});
      },
      readCategoryApplications(categoryId, {captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${safeId(captured.workspace)}/categories/${safeId(categoryId)}/applications/?show_archived=true`, {captured, signal});
      },
      assignApplicationCategory(applicationId, {categoryId, expectedRevision, captured = context.capture(), signal} = {}) {
        check(captured);
        if (!captured.actor) throw new ApiError("workspace_required", "Select a workspace first.");
        const workspace = safeId(captured.workspace), id = safeId(applicationId);
        if (categoryId !== null) safeId(categoryId);
        if (!Number.isSafeInteger(expectedRevision) || expectedRevision < 0) throw new ApiError("unsafe_revision", "The membership revision cannot be represented safely.");
        return request(`/api/workspaces/${workspace}/applications/${id}/category/`, {
          method:"PUT", body:{category_id:categoryId, expected_revision:expectedRevision}, captured, signal
        });
      },
      clearCsrf() { csrf = null; },
      async bootstrap() {
        const result = await request("/api/auth/csrf");
        if (!result || typeof result.csrfToken !== "string") throw new ApiError("unexpected_response", "Missing CSRF token.");
        csrf = result.csrfToken;
      },
      // An explicit endpoint, not a generic legacy URL prefix adapter.
      readWorkspace(captured = context.capture()) {
        if (!captured.actor || !Number.isSafeInteger(captured.workspace) || captured.workspace < 1) throw new ApiError("workspace_required", "Select a workspace first.");
        return request(`/api/workspaces/${captured.workspace}/insights/`, { captured });
      },
      // Keep Safari's documented XHR multipart path. Browser sets the boundary.
      upload(path, form, captured = context.capture()) {
        pathCheck(path); check(captured);
        if (!csrf) return Promise.reject(new ApiError("csrf_required", "Refresh authentication before trying again."));
        return new Promise((resolve, reject) => {
          const xhr = xhrFactory();
          xhr.open("POST", path); xhr.timeout = 60000;
          xhr.setRequestHeader("Accept", "application/json");
          xhr.setRequestHeader("X-CSRFToken", csrf);
          const fail = (code, message) => { try { check(captured); reject(new ApiError(code, message, 0, null, captured)); } catch (e) { reject(e); } };
          xhr.onload = () => { try { check(captured); resolve(decode(xhr.status, xhr.responseText, captured)); } catch (e) { reject(e); } };
          xhr.onerror = xhr.ontimeout = () => fail("network_error", "Upload response unavailable. It may have completed; refresh before trying again.");
          xhr.onabort = () => fail("aborted", "Upload interrupted. It may have completed.");
          // Same-origin XHR sends session cookies by default.
          xhr.send(form);
        });
      },
    };
  }
  const api = { ApiError, createClient };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.JTHApi = api;
})(typeof window === "undefined" ? globalThis : window);
