/* ==========================================================================
   studio_destructive_guard.js — fail-closed interceptor for destructive calls
   ==========================================================================

   HARD RULE (not a suggestion): any manual or scripted verification of a
   destructive Studio action — cancel, delete, or anything else that erases job
   data — MUST run against a job created in a temporary/throwaway --job-dir.
   Never point a destructive verification at real job data on disk. A real
   delete is irreversible: `StudioApplication.delete_job()` hard-unlinks the
   job directory, the source video and the rendered output, and `Path.unlink()`
   does not go to the Recycle Bin.

   This file exists because that rule was broken once already: a verification
   script armed a `fetch` stub expecting to intercept `POST .../cancel` and
   `POST .../delete`, then clicked a real Delete button. The actual endpoint is
   `DELETE /api/jobs/<id>`, which matched no pattern, so the request fell
   through the stub untouched and a real job was destroyed.

   The guard therefore never falls through. Every request is matched against an
   explicit list the caller must supply:

     - matches `expect`      -> intercepted, recorded, NEVER sent
     - matches `passthrough` -> sent normally (read-only traffic only)
     - matches neither       -> THROWS before touching the network

   Because the caller has to enumerate the traffic it expects, a destructive
   call with an unexpected shape fails the verification loudly instead of
   quietly reaching the server. That is the whole point: fail closed, not open.

   Usage (browser, e.g. pasted into DevTools or injected over CDP):

     installDestructiveGuard({
       expect: [/\/api\/jobs\/[^/]+\/cancel$/, /\/api\/jobs\/[^/]+$/],
       passthrough: [/^\/api\//, /^\/media\//],
       onIntercept: (r) => console.log("blocked", r.method, r.url),
     });

   `passthrough` exists for read-only traffic the page needs (polling, media
   range requests) and is deliberately powerless over destructive requests: a
   destructive call is either intercepted by `expect` or refused. There is no
   third outcome in which it reaches the network.
     // ...drive the UI...
     __destructiveGuard.records;   // what was blocked
     __destructiveGuard.disarm();  // restore the originals

   Plain ES2018, no build step, no dependencies. Runs unchanged in a browser
   and under Node, so the test suite can exercise it directly.
   ========================================================================== */

(function (scope) {
  "use strict";

  /* Destructive = a method that can erase state, or a write to a path that
     erases state. Classified *before* pattern matching, and destructive
     requests are resolved before `passthrough` is ever consulted, so no
     pattern list can be used to wave one through. */
  const DESTRUCTIVE_METHODS = ["DELETE", "PUT", "PATCH"];

  function isDestructive(method, url) {
    if (DESTRUCTIVE_METHODS.indexOf(String(method || "GET").toUpperCase()) !== -1) {
      return true;
    }
    const u = String(url || "");
    if (/\/cancel(\?|$)/i.test(u)) return true;
    if (/\/delete(\?|$)/i.test(u)) return true;
    if (/\/segments\/[^/]+\/(regenerate|override)(\?|$)/i.test(u)) return true;
    return false;
  }

  function toMatcher(pattern) {
    if (pattern instanceof RegExp) return pattern;
    if (typeof pattern === "string") {
      // Strings are matched as substrings, so callers can pass a literal path
      // fragment without thinking about escaping.
      return new RegExp(pattern.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    }
    throw new Error(
      "studio_destructive_guard: patterns must be RegExp or string, got " + typeof pattern
    );
  }

  function compile(patterns, label) {
    const list = patterns || [];
    if (!Array.isArray(list)) {
      throw new Error("studio_destructive_guard: " + label + " must be an array of patterns");
    }
    return list.map(toMatcher);
  }

  function matchesAny(compiled, method, url) {
    for (let i = 0; i < compiled.length; i += 1) {
      // Patterns are stateless by default; `g`/`y` would make .test() alternate
      // between matches and misses, so the flag is stripped.
      compiled[i].lastIndex = 0;
      if (compiled[i].test(url)) return true;
    }
    return false;
  }

  function describe(method, url) {
    return String(method || "GET").toUpperCase() + " " + url;
  }

  function install(options) {
    if (scope.__destructiveGuard && scope.__destructiveGuard.armed) {
      throw new Error(
        "studio_destructive_guard: a guard is already armed. Call " +
        "__destructiveGuard.disarm() before installing another."
      );
    }

    const opts = options || {};
    if (opts.strict === false) {
      throw new Error(
        "studio_destructive_guard: strict:false is not supported. This guard " +
        "is fail-closed by construction; unmatched requests always throw."
      );
    }
    if (!opts.expect || opts.expect.length === 0) {
      throw new Error(
        "studio_destructive_guard: `expect` is required. List every request " +
        "the verification expects to intercept, so an unexpected destructive " +
        "call throws instead of reaching the server."
      );
    }

    const expect = compile(opts.expect, "expect");
    const passthrough = compile(opts.passthrough, "passthrough");
    const onIntercept = typeof opts.onIntercept === "function" ? opts.onIntercept : null;

    const records = [];
    const transports = [];

    /* One decision point, shared by every transport, so no transport can drift
       into a more permissive rule than the others.

       Order matters and is the whole safety property:
         1. `expect`      -> intercepted, never sent
         2. destructive   -> ALWAYS refused, whatever else matches
         3. `passthrough` -> sent
         4. otherwise     -> refused

       Step 2 sits above `passthrough` deliberately. An earlier version checked
       `passthrough` first, so a broad `passthrough: [/^\/api\//]` quietly let
       `DELETE /api/jobs/<id>` through to the server — the exact fail-open
       behaviour this guard exists to prevent. */
    function classify(method, url) {
      const target = String(url);
      if (matchesAny(expect, method, target)) return "intercept";
      if (isDestructive(method, target)) return "refuse";
      if (matchesAny(passthrough, method, target)) return "pass";
      return "refuse";
    }

    function refuse(method, url) {
      const destructive = isDestructive(method, url);
      const err = new Error(
        "studio_destructive_guard REFUSED an unlisted request: " + describe(method, url) + "\n" +
        (destructive
          ? "  This request is DESTRUCTIVE and was not sent. A destructive request is " +
            "either intercepted by `expect` or refused — `passthrough` cannot allow it.\n"
          : "  This request was not sent.\n") +
        "  Add it to `expect` (to intercept it) or `passthrough` (to allow it) " +
        "only if that is genuinely intended. A destructive verification must " +
        "run against a throwaway --job-dir, never real job data."
      );
      err.name = "DestructiveGuardRefused";
      err.code = "DESTRUCTIVE_GUARD_REFUSED";
      err.destructive = destructive;
      err.method = String(method || "GET").toUpperCase();
      err.url = String(url);
      throw err;
    }

    // ---- fetch ----------------------------------------------------------
    const originalFetch = typeof scope.fetch === "function" ? scope.fetch : null;
    if (originalFetch) {
      scope.fetch = function guardedFetch(input, init) {
        let url;
        let method;
        if (typeof input === "string" || (scope.URL && input instanceof scope.URL)) {
          url = String(input);
          method = (init && init.method) || "GET";
        } else if (input && typeof input === "object") {
          url = String(input.url);
          method = input.method || (init && init.method) || "GET";
        } else {
          url = String(input);
          method = (init && init.method) || "GET";
        }

        const verdict = classify(method, url);
        if (verdict === "refuse") refuse(method, url);
        if (verdict === "pass") return originalFetch.call(scope, input, init);

        const record = { transport: "fetch", method: String(method).toUpperCase(), url, at: new Date().toISOString() };
        records.push(record);
        if (onIntercept) onIntercept(record);
        // Intercepted requests are answered locally and never forwarded, so a
        // verification can drive a destructive UI path with no server contact.
        return Promise.resolve(
          new Response(JSON.stringify({ ok: true, intercepted: true, by: "destructive-guard" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        );
      };
      transports.push("fetch");
    }

    // ---- XMLHttpRequest -------------------------------------------------
    const XHR = scope.XMLHttpRequest;
    let originalOpen = null;
    if (XHR && XHR.prototype && typeof XHR.prototype.open === "function") {
      originalOpen = XHR.prototype.open;
      XHR.prototype.open = function guardedOpen(method, url) {
        const verdict = classify(method, url);
        if (verdict === "refuse") refuse(method, url);
        if (verdict === "intercept") {
          const record = { transport: "xhr", method: String(method).toUpperCase(), url: String(url), at: new Date().toISOString() };
          records.push(record);
          if (onIntercept) onIntercept(record);
        }
        return originalOpen.apply(this, arguments);
      };
      transports.push("xhr");
    }

    // ---- navigator.sendBeacon -------------------------------------------
    const nav = scope.navigator;
    let originalBeacon = null;
    if (nav && typeof nav.sendBeacon === "function") {
      originalBeacon = nav.sendBeacon;
      nav.sendBeacon = function guardedBeacon(url, data) {
        const verdict = classify("POST", url);
        if (verdict === "refuse") refuse("POST", url);
        if (verdict === "intercept") {
          const record = { transport: "beacon", method: "POST", url: String(url), at: new Date().toISOString() };
          records.push(record);
          if (onIntercept) onIntercept(record);
          return true;
        }
        return originalBeacon.call(nav, url, data);
      };
      transports.push("beacon");
    }

    const restore = function restore() {
      if (originalFetch) scope.fetch = originalFetch;
      if (XHR && originalOpen) XHR.prototype.open = originalOpen;
      if (nav && originalBeacon) nav.sendBeacon = originalBeacon;
      scope.__destructiveGuard = undefined;
    };

    const api = {
      armed: true,
      records,
      transports,
      expect: opts.expect.slice(),
      passthrough: (opts.passthrough || []).slice(),
      disarm: restore,
    };
    scope.__destructiveGuard = api;
    return api;
  }

  scope.installDestructiveGuard = install;
  scope.studioDestructiveGuard = { install: install, isDestructive: isDestructive };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { install: install, isDestructive: isDestructive };
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
