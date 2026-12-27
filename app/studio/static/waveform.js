/**
 * Luvio Studio UI - Waveform Visualizer (Phase 4a)
 * Canvas-based audio waveform rendering with interactive playhead,
 * click-to-seek, and segment energy visualization.
 */

class StudioWaveform {
  constructor(canvasId, containerId, playheadId) {
    this.canvas = document.getElementById(canvasId);
    this.container = document.getElementById(containerId);
    this.playhead = document.getElementById(playheadId);
    this.ctx = this.canvas ? this.canvas.getContext("2d") : null;

    this.videoEl = null;
    this.audioBuffer = null;
    this.segments = [];
    this.totalDurationS = 0;
    this.audioCtx = null;

    this.peaks = null;
    this.numBars = 120;

    this._onResize = this._onResize.bind(this);
    this._onClick = this._onClick.bind(this);
    this._onTimeUpdate = this._onTimeUpdate.bind(this);

    if (this.canvas) {
      this.canvas.addEventListener("click", this._onClick);
      window.addEventListener("resize", this._onResize);
    }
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
    this.totalDurationS = totalDurationMs ? totalDurationMs / 1000 : 0;
    this.render();
  }

  async loadAudio(url, durationHintS) {
    if (durationHintS) this.totalDurationS = durationHintS;
    if (!url) {
      this.peaks = null;
      this.render();
      return;
    }

    try {
      if (!this.audioCtx) {
        const AudioContextClass = window.AudioContext || window.webkitAudioContext;
        if (AudioContextClass) this.audioCtx = new AudioContextClass();
      }
      if (this.audioCtx) {
        const resp = await fetch(url, { headers: { Range: "bytes=0-262143" } });
        if (resp.ok || resp.status === 206) {
          // If range request succeeds or partial audio buffer can be decoded
          const ab = await resp.arrayBuffer();
          try {
            const decoded = await this.audioCtx.decodeAudioData(ab.slice(0));
            this._extractPeaksFromAudioBuffer(decoded);
            this.render();
            return;
          } catch (e) {
            // Partial audio might not decode header cleanly; fall back to synthetic speech envelope
          }
        }
      }
    } catch (err) {
      console.debug("Audio waveform direct decode skipped, using segment energy envelope:", err);
    }

    // Fallback: generate realistic speech energy bars from segments
    this._generateSpeechEnvelope();
    this.render();
  }

  _extractPeaksFromAudioBuffer(audioBuffer) {
    const rawData = audioBuffer.getChannelData(0);
    const step = Math.floor(rawData.length / this.numBars);
    this.peaks = [];
    for (let i = 0; i < this.numBars; i++) {
      let min = 1.0;
      let max = -1.0;
      for (let j = 0; j < step; j++) {
        const datum = rawData[i * step + j];
        if (datum < min) min = datum;
        if (datum > max) max = datum;
      }
      this.peaks.push(Math.max(Math.abs(min), Math.abs(max)));
    }
  }

  _generateSpeechEnvelope() {
    this.peaks = [];
    const duration = this.totalDurationS || (this.videoEl ? this.videoEl.duration : 0) || 60;
    for (let i = 0; i < this.numBars; i++) {
      const timeS = (i / this.numBars) * duration;
      const inSpeech = this.segments.some((s) => {
        const start = (s.start_ms || 0) / 1000;
        const end = (s.end_ms || 0) / 1000;
        return timeS >= start && timeS <= end;
      });

      if (inSpeech) {
        // Natural speech modulation
        const seed = Math.sin(i * 12.7) * 43758.5453;
        const rand = seed - Math.floor(seed);
        const amp = 0.45 + rand * 0.5;
        this.peaks.push(amp);
      } else {
        // Background bed noise floor
        const seed = Math.sin(i * 3.3) * 12345.67;
        const rand = seed - Math.floor(seed);
        this.peaks.push(0.08 + rand * 0.08);
      }
    }
  }

  _onResize() {
    this.render();
  }

  _onClick(e) {
    if (!this.canvas || !this.videoEl) return;
    const rect = this.canvas.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const duration = this.videoEl.duration || this.totalDurationS || 0;
    if (duration > 0) {
      this.videoEl.currentTime = ratio * duration;
    }
  }

  _onTimeUpdate() {
    if (!this.videoEl || !this.playhead) return;
    const dur = this.videoEl.duration || this.totalDurationS;
    if (!dur || dur <= 0) return;
    const pct = Math.max(0, Math.min(100, (this.videoEl.currentTime / dur) * 100));
    this.playhead.style.left = `${pct}%`;
  }

  render() {
    if (!this.canvas || !this.ctx) return;

    const width = this.canvas.clientWidth || 600;
    const height = this.canvas.clientHeight || 66;
    const dpr = window.devicePixelRatio || 1;

    this.canvas.width = width * dpr;
    this.canvas.height = height * dpr;
    // setTransform (not scale) so repeated renders never accumulate DPR zoom.
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    this.ctx.clearRect(0, 0, width, height);

    if (!this.peaks || this.peaks.length === 0) {
      this._generateSpeechEnvelope();
    }

    const peaks = this.peaks;
    const barCount = peaks.length;
    const gap = 2;
    const barWidth = Math.max(1, (width - gap * (barCount - 1)) / barCount);
    const centerY = height / 2;

    for (let i = 0; i < barCount; i++) {
      const x = i * (barWidth + gap);
      const amp = peaks[i];
      const barHeight = Math.max(3, amp * (height * 0.85));
      const y = centerY - barHeight / 2;

      // Loud bars read as speech, quiet bars as the silent background bed.
      const loud = amp > 0.4;
      const grad = this.ctx.createLinearGradient(0, y, 0, y + barHeight);
      if (loud) {
        grad.addColorStop(0, "rgba(59, 130, 246, 0.30)");
        grad.addColorStop(0.5, "rgba(59, 130, 246, 0.85)");
        grad.addColorStop(1, "rgba(59, 130, 246, 0.30)");
      } else {
        grad.addColorStop(0, "rgba(107, 114, 128, 0.20)");
        grad.addColorStop(0.5, "rgba(107, 114, 128, 0.55)");
        grad.addColorStop(1, "rgba(107, 114, 128, 0.20)");
      }

      this.ctx.fillStyle = grad;
      this.ctx.beginPath();
      const radius = Math.min(barWidth / 2, 2);
      if (this.ctx.roundRect) {
        this.ctx.roundRect(x, y, barWidth, barHeight, radius);
      } else {
        this.ctx.rect(x, y, barWidth, barHeight);
      }
      this.ctx.fill();
    }

    // Baseline center rule
    const isLight = document.documentElement && document.documentElement.dataset.theme === "light";
    this.ctx.strokeStyle = isLight ? "rgba(15, 23, 42, 0.12)" : "rgba(255, 255, 255, 0.06)";
    this.ctx.lineWidth = 1;
    this.ctx.beginPath();
    this.ctx.moveTo(0, centerY);
    this.ctx.lineTo(width, centerY);
    this.ctx.stroke();
  }
}

window.StudioWaveform = StudioWaveform;
