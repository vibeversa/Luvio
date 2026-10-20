"""Node behavioral tests for the Studio URL ingestion UI.

Validates browser-side behavior of the New Job modal and SSE download lifecycle:
(a) URL-only submit sends {source_url} to /api/jobs and does not send file/path;
(b) URL + path (or URL + file) both set -> client-side block, no POST, visible error;
(c) neither set -> client-side block, no POST, visible error;
(d) download_started shows the indicator and the timer text advances after simulated ticks;
(e) download_completed hides the indicator;
(f) FAILED payload during download hides the indicator and shows the error text;
(g) Cancel button remains clickable during download and issues the cancel call.

All interactions are executed under Node with mock DOM, fetch, and EventSource.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
STUDIO_JS = REPO / "app" / "studio" / "static" / "studio.js"

NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is required to execute the browser-side rule")


def _write_payload(data: object) -> str:
    """Write a JSON payload to a per-run temp file and return its path."""
    fd, path = tempfile.mkstemp(prefix="_url_ui_payload_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


def _run_node(harness: str, *args: str) -> dict:
    """Run a Node harness with JSON payloads passed via a file."""
    assert NODE is not None
    with tempfile.TemporaryDirectory(prefix="_url_ui_tmp_") as tmp_dir:
        harness_path = Path(tmp_dir) / "harness.js"
        harness_path.write_text(harness, encoding="utf-8")
        try:
            proc = subprocess.run(
                [NODE, str(harness_path), *args],
                capture_output=True,
                text=True,
                timeout=60,
                cwd=str(REPO),
            )
        finally:
            for arg in args:
                if isinstance(arg, str) and arg.endswith(".json") and Path(arg).is_file():
                    try:
                        Path(arg).unlink(missing_ok=True)
                    except OSError:
                        pass
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


URL_HARNESS = textwrap.dedent(
    r"""
    const fs = require('fs');
    const vm = require('vm');

    const studioJsPath = process.argv[2];
    const payloadPath = process.argv[3];
    const req = JSON.parse(fs.readFileSync(payloadPath, 'utf8'));

    const elements = {};
    function getElem(id) {
      if (!elements[id]) {
        elements[id] = {
          id,
          value: '',
          textContent: '',
          innerHTML: '',
          hidden: false,
          disabled: false,
          checked: false,
          attributes: {},
          style: {},
          dataset: {},
          classList: {
            classes: new Set(),
            add(c) { this.classes.add(c); },
            remove(c) { this.classes.delete(c); },
            toggle(c, f) {
              if (f === undefined) {
                if (this.classes.has(c)) this.classes.delete(c);
                else this.classes.add(c);
              } else if (f) {
                this.classes.add(c);
              } else {
                this.classes.delete(c);
              }
            },
            contains(c) { return this.classes.has(c); },
          },
          listeners: {},
          addEventListener(type, cb) {
            this.listeners[type] = this.listeners[type] || [];
            this.listeners[type].push(cb);
          },
          dispatchEvent(evt) {
            (this.listeners[evt.type] || []).forEach(cb => cb(evt));
          },
          click() {
            this.dispatchEvent({ type: 'click', target: this, preventDefault() {} });
          },
          querySelector(sel) { return null; },
          querySelectorAll(sel) { return []; },
          setAttribute(k, v) { this.attributes[k] = v; },
          getAttribute(k) { return this.attributes[k]; },
          removeAttribute(k) { delete this.attributes[k]; },
          focus() {},
          reset() { this.value = ''; },
          closest(sel) { return null; },
          appendChild(child) {},
          insertAdjacentElement(pos, el) {},
          pause() {},
          load() {},
          play() {},
        };
      }
      return elements[id];
    }

    global.document = {
      getElementById: getElem,
      addEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: (tag) => getElem('created-' + tag + '-' + Math.random()),
    };
    global.window = global;
    global.window.studioDeleteConfirm = {
      jobDisplayId: (j) => (j && j.job_id) || '',
      deleteConfirmMatches: (a, b) => a === b,
      deleteUrl: (j, c, a) => '/api/jobs/' + j + (a ? '/' + a : '') + '?confirm=' + c,
    };

    let intervalCallbacks = [];
    global.setInterval = (cb, ms) => {
      const id = intervalCallbacks.length + 1;
      intervalCallbacks.push({ id, cb });
      return id;
    };
    global.clearInterval = (id) => {
      intervalCallbacks = intervalCallbacks.filter(x => x.id !== id);
    };

    const issuedFetches = [];
    global.fetch = async (url, opts = {}) => {
      issuedFetches.push({
        url,
        method: opts.method || 'GET',
        body: opts.body ? JSON.parse(opts.body) : null,
      });
      return {
        ok: true,
        status: 200,
        json: async () => ({
          job: { job_id: req.job_id || 'test-job', input_path: 'C:/test.mp4' },
          jobs: [],
          segments: [],
        }),
      };
    };

    class MockEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = {};
        MockEventSource.latest = this;
      }
      addEventListener(evt, cb) {
        this.listeners[evt] = this.listeners[evt] || [];
        this.listeners[evt].push(cb);
      }
      emit(evt, data) {
        (this.listeners[evt] || []).forEach(cb => cb({ data }));
      }
      close() {}
    }
    global.EventSource = MockEventSource;

    const code = fs.readFileSync(studioJsPath, 'utf8');
    vm.runInThisContext(code);

    (async () => {
      const out = {};
      const action = req.action;

      if (action === 'submit') {
        issuedFetches.length = 0;
        getElem('input-source-url').value = req.source_url || '';
        getElem('input-path').value = req.input_path || '';
        getElem('job-title-input').value = req.title || '';
        getElem('output-path').value = '';
        getElem('source-lang-select').value = 'en';
        getElem('target-lang-select').value = 'fa';
        getElem('gender-select').value = 'auto';
        getElem('context-select').value = 'auto';
        getElem('vocal-removal-select').value = 'auto';
        getElem('tts-strategy-select').value = 'balanced';
        getElem('bed-db').value = '-28';
        getElem('dialogue-db').value = '4';
        getElem('mute-speech').checked = false;
        getElem('resume-job-check').checked = false;

        await submitNewJob({ preventDefault() {} });

        const errEl = getElem('new-job-error');
        out.error_hidden = Boolean(errEl.hidden);
        out.error_text = errEl.textContent;
        out.fetches = issuedFetches.slice();
      } else if (action === 'sse_start_and_tick') {
        const jid = req.job_id || 'test-job-42';
        selectJob(jid);
        const es = MockEventSource.latest;
        es.emit('download_started', JSON.stringify({ job_id: jid }));

        const ind = getElem('download-indicator');
        out.indicator_initial_hidden = Boolean(ind.hidden);
        out.indicator_initial_text = ind.textContent;
        out.start_button_disabled = Boolean(getElem('btn-start-job').disabled);

        out.tick_texts = [];
        const tickCount = req.ticks || 3;
        for (let i = 0; i < tickCount; i++) {
          intervalCallbacks.forEach(x => x.cb());
          out.tick_texts.push(ind.textContent);
        }
      } else if (action === 'sse_complete') {
        const jid = req.job_id || 'test-job-42';
        selectJob(jid);
        const es = MockEventSource.latest;
        es.emit('download_started', JSON.stringify({ job_id: jid }));
        es.emit('download_completed', JSON.stringify({ job_id: jid }));

        const ind = getElem('download-indicator');
        out.indicator_hidden = Boolean(ind.hidden);
        out.indicator_text = ind.textContent;
        out.is_downloading = isDownloading;
      } else if (action === 'sse_failed') {
        const jid = req.job_id || 'test-job-42';
        selectJob(jid);
        const es = MockEventSource.latest;
        currentJob = { job_id: jid, status: 'DOWNLOADING', input_path: 'C:/test.mp4' };
        es.emit('download_started', JSON.stringify({ job_id: jid }));

        es.emit('job_failed', JSON.stringify({ job_id: jid, error: req.error || 'Download failed' }));

        const ind = getElem('download-indicator');
        out.indicator_hidden = Boolean(ind.hidden);
        out.is_downloading = isDownloading;
        const alertEl = getElem('job-alert-slot');
        out.alert_contains_error = alertEl.innerHTML.includes(req.error || 'Download failed');
        out.alert_html = alertEl.innerHTML;
      } else if (action === 'cancel_during_download') {
        const jid = req.job_id || 'test-job-42';
        selectJob(jid);
        const testJob = { job_id: jid, status: 'DOWNLOADING', input_path: 'C:/test.mp4' };
        updateJobView(testJob);
        const es = MockEventSource.latest;
        if (es) {
          es.emit('download_started', JSON.stringify({ job_id: jid }));
        }

        const cancelBtn = {
          id: 'btn-cancel-job',
          disabled: false,
          dataset: { action: 'cancel' },
          classList: { contains: () => false, add: () => {}, remove: () => {} },
          innerHTML: '',
          title: '',
        };

        issuedFetches.length = 0;
        onJobActionClick(cancelBtn, testJob);

        // Allow microtasks to complete fetch
        await new Promise(r => setTimeout(r, 10));

        out.cancel_disabled = cancelBtn.disabled;
        out.cancel_fetches = issuedFetches.map(f => f.method + ' ' + f.url);
      } else if (action === 'double_download_started') {
        const jid = req.job_id || 'test-job-42';
        selectJob(jid);
        const es = MockEventSource.latest;
        es.emit('download_started', JSON.stringify({ job_id: jid }));

        const ind = getElem('download-indicator');
        out.text_after_first = ind.textContent;
        out.active_intervals_after_first = intervalCallbacks.length;

        const advanceTicks = req.ticks || 3;
        for (let i = 0; i < advanceTicks; i++) {
          intervalCallbacks.forEach(x => x.cb());
        }
        out.text_after_advance = ind.textContent;

        // Emit download_started AGAIN for the same job
        es.emit('download_started', JSON.stringify({ job_id: jid }));
        out.text_after_second = ind.textContent;
        out.active_intervals_after_second = intervalCallbacks.length;

        // Advance intervals once more
        intervalCallbacks.forEach(x => x.cb());
        out.text_after_final_tick = ind.textContent;
      }

      console.log(JSON.stringify(out));
    })();
    """
)


@requires_node
def test_url_only_submit_sends_source_url_without_path() -> None:
    """(a) URL-only submit sends {source_url} to /api/jobs and does not send file/path."""
    payload = {
        "action": "submit",
        "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "input_path": "",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["error_hidden"] is True, f"submit showed unexpected error: {res['error_text']}"
    assert len(res["fetches"]) >= 1, f"expected at least 1 fetch, got {res['fetches']}"
    job_post = next((f for f in res["fetches"] if f["url"] == "/api/jobs" and f["method"] == "POST"), None)
    assert job_post is not None, f"no POST /api/jobs found in fetches: {res['fetches']}"
    assert job_post["body"]["source_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert "input_path" not in job_post["body"]
    assert "file" not in job_post["body"]


@requires_node
def test_url_and_path_both_set_blocks_submit_with_error() -> None:
    """(b) URL + path (or URL + file) both set -> client-side block, no POST, visible error."""
    payload = {
        "action": "submit",
        "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "input_path": "C:/videos/input.mp4",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["error_hidden"] is False, "submit should have displayed error"
    assert "either a source video path or a URL, not both" in res["error_text"]
    assert len(res["fetches"]) == 0, f"no POST should have been issued, got {res['fetches']}"


@requires_node
def test_neither_url_nor_path_blocks_submit_with_error() -> None:
    """(c) neither set -> client-side block, no POST, visible error."""
    payload = {
        "action": "submit",
        "source_url": "",
        "input_path": "",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["error_hidden"] is False, "submit should have displayed error"
    assert "A source video path or a URL is required" in res["error_text"]
    assert len(res["fetches"]) == 0, f"no POST should have been issued, got {res['fetches']}"


@requires_node
def test_download_started_shows_indicator_and_advances_timer() -> None:
    """(d) download_started shows the indicator and the timer text advances after simulated ticks."""
    payload = {
        "action": "sse_start_and_tick",
        "job_id": "test-job-42",
        "ticks": 3,
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["indicator_initial_hidden"] is False
    assert "Downloading" in res["indicator_initial_text"]
    assert "(0s)" in res["indicator_initial_text"]
    assert "(1s)" in res["tick_texts"][0]
    assert "(2s)" in res["tick_texts"][1]
    assert "(3s)" in res["tick_texts"][2]
    assert res["start_button_disabled"] is True


@requires_node
def test_download_completed_hides_indicator() -> None:
    """(e) download_completed hides the indicator."""
    payload = {
        "action": "sse_complete",
        "job_id": "test-job-42",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["indicator_hidden"] is True
    assert res["indicator_text"] == ""
    assert res["is_downloading"] is False


@requires_node
def test_failed_payload_during_download_hides_indicator_and_shows_error() -> None:
    """(f) FAILED payload during download hides the indicator and shows the error text."""
    payload = {
        "action": "sse_failed",
        "job_id": "test-job-42",
        "error": "Private video unavailable: check permissions",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["indicator_hidden"] is True
    assert res["is_downloading"] is False
    assert res["alert_contains_error"] is True


@requires_node
def test_cancel_button_clickable_during_download_and_issues_cancel() -> None:
    """(g) Cancel button remains clickable during download and issues the cancel call."""
    payload = {
        "action": "cancel_during_download",
        "job_id": "test-job-42",
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert res["cancel_disabled"] is False
    assert "POST /api/jobs/test-job-42/cancel" in res["cancel_fetches"]
    assert res["cancel_fetches"][0] == "POST /api/jobs/test-job-42/cancel"


@requires_node
def test_double_download_started_does_not_reset_timer_or_spawn_second_interval() -> None:
    """Same-job download_started repeated call is idempotent, keeping timer and single interval."""
    payload = {
        "action": "double_download_started",
        "job_id": "test-job-42",
        "ticks": 3,
    }
    res = _run_node(URL_HARNESS, str(STUDIO_JS), _write_payload(payload))
    assert "(0s)" in res["text_after_first"]
    assert "(3s)" in res["text_after_advance"]
    assert res["text_after_second"] == res["text_after_advance"]
    assert "(0s)" not in res["text_after_second"]
    assert "(4s)" in res["text_after_final_tick"]
    assert res["active_intervals_after_first"] == 1
    assert res["active_intervals_after_second"] == 1
