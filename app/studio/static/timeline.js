/**
 * youtube-dub Studio UI - Interactive Segment Timeline (Phase 4a)
 * Renders proportional segment blocks with honest timing outcomes,
 * alignment confidence warnings, manual approval badges, and playhead sync.
 */

class StudioTimeline {
  constructor(trackId, playheadId, options = {}) {
    this.track = document.getElementById(trackId);
    this.playhead = document.getElementById(playheadId);
    this.options = options;

    this.videoEl = null;
    this.segments = [];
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
    }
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
    const blocks = this.track.querySelectorAll(".timeline-segment-block");
    blocks.forEach((el) => {
      if (el.dataset.id === segmentId) {
        el.classList.add("is-selected");
      } else {
        el.classList.remove("is-selected");
      }
    });
  }

  _formatTime(ms) {
    const totalS = Math.floor(ms / 1000);
    const m = Math.floor(totalS / 60);
    const s = totalS % 60;
    const remMs = Math.floor(ms % 1000);
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(remMs).padStart(3, "0").slice(0, 1)}`;
  }

  _onTimeUpdate() {
    if (!this.videoEl || !this.playhead) return;
    const curMs = this.videoEl.currentTime * 1000;
    const totalMs = this.totalDurationMs || (this.videoEl.duration * 1000) || 1;
    const pct = Math.max(0, Math.min(100, (curMs / totalMs) * 100));
    this.playhead.style.left = `${pct}%`;

    // Highlight currently playing segment block
    if (this.track) {
      const blocks = this.track.querySelectorAll(".timeline-segment-block");
      blocks.forEach((el) => {
        const start = parseFloat(el.dataset.start);
        const end = parseFloat(el.dataset.end);
        if (curMs >= start && curMs < end) {
          el.classList.add("is-active-playing");
        } else {
          el.classList.remove("is-active-playing");
        }
      });
    }
  }

  render() {
    if (!this.track) return;
    this.track.innerHTML = "";

    if (!this.segments || this.segments.length === 0) {
      this.track.innerHTML = `<div class="timeline-empty dim">No segments to display</div>`;
      return;
    }

    const totalMs = this.totalDurationMs || 60000;

    this.segments.forEach((seg, idx) => {
      const startMs = seg.start_ms || 0;
      const endMs = seg.end_ms || startMs + 1000;
      const durMs = Math.max(endMs - startMs, 500);

      const leftPct = (startMs / totalMs) * 100;
      const widthPct = Math.max(0.8, (durMs / totalMs) * 100);

      const block = document.createElement("div");
      block.className = "timeline-segment-block";
      block.dataset.id = seg.id;
      block.dataset.start = String(startMs);
      block.dataset.end = String(endMs);
      block.style.left = `${leftPct}%`;
      block.style.width = `${widthPct}%`;

      if (seg.id === this.selectedSegmentId) {
        block.classList.add("is-selected");
      }

      // Determine outcome badge and color class
      let statusClass = "block-fit";
      let badgeLabel = seg.id;
      let outcomeDesc = "Fit cleanly";

      const hasOverride = !!seg.manual_override;
      const conf = seg.alignment_confidence;
      const isLowConf = conf !== null && conf !== undefined && conf < 0.50;
      const timing = seg.timing_outcome || (seg.timing ? {
        action: seg.timing.action,
        ratio: seg.timing.forced_ratio || (seg.timing.action === "atempo" && seg.timing.source_ms ? seg.timing.target_ms / seg.timing.source_ms : 1.0),
      } : null);

      if (hasOverride) {
        statusClass = "block-approved";
        badgeLabel = `⚡ ${seg.id}`;
        outcomeDesc = `Manually Approved (${conf ? conf.toFixed(2) : "Override"})`;
      } else if (isLowConf) {
        statusClass = "block-warning";
        badgeLabel = `⚠ ${conf.toFixed(2)}`;
        outcomeDesc = `Low alignment confidence: ${conf.toFixed(2)}`;
      } else if (timing) {
        if (timing.action === "regenerate") {
          statusClass = "block-regenerate";
          badgeLabel = `🔄 Regen`;
          outcomeDesc = "Flagged for TTS regeneration (overlong >20%)";
        } else if (timing.action === "rewrite") {
          statusClass = "block-rewrite";
          badgeLabel = `✏ Rewrite`;
          outcomeDesc = "Flagged for text rewrite (overlong 10-20%)";
        } else if (timing.action === "atempo") {
          statusClass = "block-atempo";
          const ratioStr = timing.ratio ? timing.ratio.toFixed(2) : "1.05";
          badgeLabel = `⏱ ${ratioStr}x`;
          outcomeDesc = `Atempo stretch applied: ${ratioStr}x`;
        } else {
          statusClass = "block-fit";
          badgeLabel = `✓ ${seg.id}`;
          outcomeDesc = "Timing fit as-is within safe bounds (≤5%)";
        }
      } else if (seg.status === "ALIGNED" || seg.status === "SYNTHESIZED" || seg.status === "TIMED") {
        statusClass = "block-fit";
        badgeLabel = seg.id;
      }

      block.classList.add(statusClass);

      block.innerHTML = `
        <div class="block-content">
          <span class="block-id">${badgeLabel}</span>
        </div>
      `;

      // Accessible tooltip with full metrics
      const tooltip = [
        `Segment: ${seg.id}`,
        `Span: ${this._formatTime(startMs)} → ${this._formatTime(endMs)} (${(durMs / 1000).toFixed(1)}s)`,
        `Outcome: ${outcomeDesc}`,
        conf !== null && conf !== undefined ? `Alignment confidence: ${conf.toFixed(2)}` : null,
        seg.chunk_id ? `Chunk: #${seg.chunk_id}` : null,
      ].filter(Boolean).join("\n");

      block.title = tooltip;

      // Click: seek player and trigger callback
      block.addEventListener("click", (e) => {
        e.stopPropagation();
        this.selectSegment(seg.id);
        if (this.videoEl) {
          this.videoEl.currentTime = startMs / 1000;
        }
        if (typeof this.options.onSelectSegment === "function") {
          this.options.onSelectSegment(seg);
        }
      });

      this.track.appendChild(block);
    });
  }
}

window.StudioTimeline = StudioTimeline;
