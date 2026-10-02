/**
 * youtube-dub Studio — Segment Timeline & Fit Classification
 *
 * Fit classification is derived from the pipeline's own timing decisions in
 * app/media/timing.py, so nothing here is invented:
 *
 *   dev <= 5%   -> accept     -> good
 *   dev <= 10%  -> atempo     -> tight
 *   dev <= 20%  -> rewrite    -> overflow  (translation will not fit)
 *   dev >  20%  -> regenerate -> overflow  (TTS duration blew the window)
 *
 * A segment named in the job error, or with status FAILED, is always overflow.
 * A manually approved segment is reported as `approved` regardless of score.
 */

const TIMING_ACCEPT = 0.05;
const TIMING_GENTLE_ATEMPO = 0.10;
const TIMING_REWRITE = 0.20;

const FIT_META = {
  good: { label: "good", cls: "f-good", segCls: "seg-good", blockCls: "seg-good" },
  tight: { label: "tight", cls: "f-tight", segCls: "seg-tight", blockCls: "seg-tight" },
  overflow: { label: "overflow", cls: "f-overflow", segCls: "seg-overflow", blockCls: "seg-overflow" },
  failed: { label: "failed", cls: "f-overflow", segCls: "seg-failed", blockCls: "seg-failed" },
  approved: { label: "approved", cls: "f-approved", segCls: "seg-approved", blockCls: "seg-approved" },
  pending: { label: "pending", cls: "f-pending", segCls: "seg-pending", blockCls: "seg-pending" },
};

/**
 * Classify one segment's timing fit from real pipeline data.
 * @param {object} seg segment payload from /api/jobs/<id>/segments
 * @param {string[]} failedIds segment ids named in the job error string
 */
function classifySegmentFit(seg, failedIds) {
  if (!seg) return { key: "pending", ...FIT_META.pending, fromTiming: false, reason: "No data" };

  const failed = (failedIds || []).includes(seg.id);
  const status = String(seg.status || "").toLowerCase();
  const timing = seg.timing_outcome || seg.timing || null;
  const action = timing ? String(timing.action || "") : "";
  const conf = seg.alignment_confidence;

  if (failed || status === "failed") {
    return {
      key: "failed",
      ...FIT_META.failed,
      fromTiming: false,
      reason: failed ? "Named in the job failure" : "Segment status is FAILED",
    };
  }
  if (seg.manual_override) {
    return {
      key: "approved",
      ...FIT_META.approved,
      fromTiming: false,
      reason: "Manually approved past the alignment gate",
    };
  }

  if (action === "regenerate") {
    return {
      key: "overflow",
      ...FIT_META.overflow,
      fromTiming: true,
      reason: "TTS audio exceeds the segment window by more than 20%",
    };
  }
  if (action === "rewrite") {
    return {
      key: "overflow",
      ...FIT_META.overflow,
      fromTiming: true,
      reason: "Translation is 10–20% longer than the source window",
    };
  }
  if (action === "atempo") {
    const ratio = timing && timing.ratio ? Number(timing.ratio) : null;
    return {
      key: "tight",
      ...FIT_META.tight,
      fromTiming: true,
      reason: ratio ? `Locally tempo-stretched to ${ratio.toFixed(2)}x to fit` : "Locally tempo-stretched to fit",
    };
  }

  // No timing decision yet: fall back on how far the segment has progressed.
  const hasAudio = seg.target_audio_duration_ms != null || seg.has_audio;
  if (!action && !hasAudio && !seg.target_text) {
    return { key: "pending", ...FIT_META.pending, fromTiming: false, reason: "Not synthesised yet" };
  }
  // Classified by the alignment gate rather than by timing, so the timing action
  // must not be shown as the explanation — the two can disagree.
  if (conf != null && conf < 0.5) {
    return {
      key: "overflow",
      ...FIT_META.overflow,
      fromTiming: false,
      reason: `Alignment confidence ${conf.toFixed(2)} is below the 0.50 gate`,
    };
  }

  return { key: "good", ...FIT_META.good, fromTiming: true, reason: "Fits the source window within 5%" };
}

/** Human label for a timing action, using the real threshold semantics. */
function describeTimingAction(timing) {
  if (!timing) return null;
  const dev = timing.deviation != null ? Number(timing.deviation) : null;
  switch (String(timing.action)) {
    case "accept":
      return dev != null ? `Fits within 5% (deviation ${(dev * 100).toFixed(1)}%)` : "Fits within 5%";
    case "atempo":
      return timing.ratio ? `Tempo-stretched to ${Number(timing.ratio).toFixed(2)}x (5–10% over)` : "Tempo-stretched (5–10% over)";
    case "rewrite":
      return "Translation too long by 10–20% — rewrite required";
    case "regenerate":
      return "TTS audio over 20% too long — regenerate required";
    default:
      return null;
  }
}

function formatClockMs(ms) {
  if (ms == null) return "—";
  const totalS = Math.max(0, ms) / 1000;
  const m = Math.floor(totalS / 60);
  const s = totalS - m * 60;
  return `${m}:${s < 10 ? "0" : ""}${s.toFixed(1)}`;
}

/**
 * Source vs dubbed durations for one segment.
 *
 * srcMs is always known (the source window). tgtMs prefers the measured
 * alignment audio duration and falls back to the timing decision's target_ms,
 * so a dub duration shows as soon as TTS has produced audio.
 * diffMs = srcMs - tgtMs: negative means the dub overruns the window,
 * positive means headroom remains.
 */
function segmentTimingMs(seg) {
  if (!seg) return { srcMs: null, tgtMs: null, diffMs: null, hasDub: false };
  const srcMs =
    seg.source_duration_ms != null
      ? Number(seg.source_duration_ms)
      : (Number(seg.end_ms) || 0) - (Number(seg.start_ms) || 0);
  let tgtMs = null;
  if (seg.target_audio_duration_ms != null) {
    tgtMs = Number(seg.target_audio_duration_ms);
  } else if (seg.timing_outcome && seg.timing_outcome.target_ms != null) {
    tgtMs = Number(seg.timing_outcome.target_ms);
  } else if (seg.timing && seg.timing.target_ms != null) {
    tgtMs = Number(seg.timing.target_ms);
  }
  if (tgtMs != null && !isFinite(tgtMs)) tgtMs = null;
  const diffMs = tgtMs == null || !isFinite(srcMs) ? null : srcMs - tgtMs;
  return { srcMs, tgtMs, diffMs, hasDub: tgtMs != null };
}

/** "1.5s" or "—" when unknown. */
function formatSecMs(ms) {
  if (ms == null || !isFinite(Number(ms))) return "—";
  return `${(Number(ms) / 1000).toFixed(1)}s`;
}

/** "+0.3s" / "-0.3s" / "±0.0s" / "—". Sign follows src - dub. */
function formatDiffMs(diffMs) {
  if (diffMs == null || !isFinite(Number(diffMs))) return "—";
  const s = Number(diffMs) / 1000;
  if (Math.abs(s) < 0.05) return "±0.0s";
  const sign = s > 0 ? "+" : "";
  return `${sign}${s.toFixed(1)}s`;
}

/**
 * Colour key for a diff: overrun (dub longer) is negative/red, headroom is
 * positive/green, anything within 50ms reads as a clean fit.
 */
function diffTone(diffMs) {
  if (diffMs == null || !isFinite(Number(diffMs))) return "none";
  if (Number(diffMs) < -50) return "neg";
  if (Number(diffMs) > 50) return "pos";
  return "zero";
}

class StudioTimeline {
  constructor(trackId, playheadId, options = {}) {
    this.track = document.getElementById(trackId);
    this.playhead = document.getElementById(playheadId);
    this.ruler = options.rulerId ? document.getElementById(options.rulerId) : null;
    this.fitBar = options.fitBarId ? document.getElementById(options.fitBarId) : null;
    this.options = options;

    this.videoEl = null;
    this.segments = [];
    this.failedIds = [];
    this.totalDurationMs = 0;
    this.selectedSegmentId = null;

    this._onTimeUpdate = this._onTimeUpdate.bind(this);
  }

  attachVideo(videoEl) {
    if (this.videoEl) {
      this.videoEl.removeEventListener("timeupdate", this._onTimeUpdate);
    }
    this.videoEl = videoEl;
    if (this.videoEl) {
      this.videoEl.addEventListener("timeupdate", this._onTimeUpdate);
      this.playhead.classList.add("is-visible");
    }
  }

  setFailedSegments(ids) {
    this.failedIds = ids || [];
  }

  setSegments(segments, totalDurationMs) {
    this.segments = segments || [];

    if (totalDurationMs && totalDurationMs > 0) {
      this.totalDurationMs = totalDurationMs;
    } else if (this.segments.length > 0) {
      const maxEnd = Math.max(...this.segments.map((s) => s.end_ms || 0));
      this.totalDurationMs = Math.max(maxEnd, 1000);
    } else {
      this.totalDurationMs = (this.videoEl && this.videoEl.duration ? this.videoEl.duration * 1000 : 0) || 60000;
    }

    this.render();
  }

  selectSegment(segmentId) {
    this.selectedSegmentId = segmentId;
    if (!this.track) return;
    this.track.querySelectorAll(".timeline-segment-block").forEach((el) => {
      el.classList.toggle("is-selected", el.dataset.id === segmentId);
    });
  }

  _onTimeUpdate() {
    if (!this.videoEl || !this.playhead) return;
    const totalMs = this.totalDurationMs || (this.videoEl.duration * 1000) || 1;
    const pct = Math.max(0, Math.min(100, ((this.videoEl.currentTime * 1000) / totalMs) * 100));
    this.playhead.style.left = `${pct}%`;

    if (this.track) {
      this.track.querySelectorAll(".timeline-segment-block").forEach((el) => {
        const start = parseFloat(el.dataset.start);
        const end = parseFloat(el.dataset.end);
        const curMs = this.videoEl.currentTime * 1000;
        el.classList.toggle("is-active-playing", curMs >= start && curMs < end);
      });
    }
  }

  _renderRuler(totalMs) {
    if (!this.ruler) return;
    const ticks = 5;
    this.ruler.innerHTML = "";
    for (let i = 0; i < ticks; i++) {
      const label = (totalMs / 1000) * (i / (ticks - 1));
      const span = document.createElement("span");
      span.textContent = formatClockMs(label * 1000);
      this.ruler.appendChild(span);
    }
  }

  _renderFitBar() {
    if (!this.fitBar) return;
    const totalMs = this.totalDurationMs || 60000;
    this.fitBar.innerHTML = "";
    this.segments.forEach((seg) => {
      const fit = classifySegmentFit(seg, this.failedIds);
      const durMs = Math.max((seg.end_ms || 0) - (seg.start_ms || 0), 1);
      const bar = document.createElement("div");
      // Width matches the timeline block above so the two rows read as one chart.
      bar.className = `fb ${fit.cls}`;
      bar.style.width = `${Math.max(0.6, (durMs / totalMs) * 100)}%`;
      bar.title = `#${seg.id} — ${fit.label}: ${fit.reason}`;
      this.fitBar.appendChild(bar);
    });
  }

  render() {
    if (!this.track) return;
    this.track.innerHTML = "";

    if (!this.segments || this.segments.length === 0) {
      this.track.innerHTML = '<div class="timeline-empty">No segments to display</div>';
      if (this.fitBar) this.fitBar.innerHTML = "";
      return;
    }

    const totalMs = this.totalDurationMs || 60000;
    this._renderRuler(totalMs);
    this._renderFitBar();

    // Blocks are laid out proportionally against the source timeline.
    this.segments.forEach((seg) => {
      const startMs = seg.start_ms || 0;
      const endMs = seg.end_ms || startMs + 1000;
      const durMs = Math.max(endMs - startMs, 1);

      const leftPct = (startMs / totalMs) * 100;
      const widthPct = Math.max(0.6, (durMs / totalMs) * 100);

      const fit = classifySegmentFit(seg, this.failedIds);

      const block = document.createElement("div");
      block.className = `timeline-segment-block ${fit.blockCls}`;
      block.dataset.id = seg.id;
      block.dataset.start = String(startMs);
      block.dataset.end = String(endMs);
      block.style.left = `${leftPct}%`;
      block.style.width = `${widthPct}%`;
      block.tabIndex = 0;
      block.setAttribute("role", "button");

      if (seg.id === this.selectedSegmentId) block.classList.add("is-selected");

      const span = document.createElement("span");
      span.className = "block-id";
      span.textContent = seg.id;
      block.appendChild(span);

      const conf = seg.alignment_confidence;
      block.title = [
        `Segment ${seg.id}`,
        `Span: ${formatClockMs(startMs)} → ${formatClockMs(endMs)}`,
        `Fit: ${fit.label} — ${fit.reason}`,
        conf != null ? `Alignment confidence: ${Number(conf).toFixed(2)}` : null,
        seg.chunk_id ? `TTS chunk: ${seg.chunk_id}` : null,
      ].filter(Boolean).join("\n");

      block.addEventListener("click", (e) => {
        e.stopPropagation();
        this.selectSegment(seg.id);
        if (this.videoEl) this.videoEl.currentTime = startMs / 1000;
        if (typeof this.options.onSelectSegment === "function") this.options.onSelectSegment(seg);
      });
      block.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          block.click();
        }
      });

      this.track.appendChild(block);
    });
  }
}

window.StudioTimeline = StudioTimeline;
window.classifySegmentFit = classifySegmentFit;
window.describeTimingAction = describeTimingAction;
window.formatClockMs = formatClockMs;
window.segmentTimingMs = segmentTimingMs;
window.formatSecMs = formatSecMs;
window.formatDiffMs = formatDiffMs;
window.diffTone = diffTone;
window.FIT_META = FIT_META;
