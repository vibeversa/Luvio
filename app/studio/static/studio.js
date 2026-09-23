/**
 * youtube-dub Studio UI - Phase 1 Controller
 * Implements job creation, browser-native file upload, media inspection with
 * TTS quota warning, job history browsing, and real-time polling.
 */

const PIPELINE_STAGES = [
  { id: "SOURCE_READY", name: "Source Audio & Media", desc: "Validate video, extract audio track, detect voice" },
  { id: "TRANSCRIBED", name: "Speech-to-Text", desc: "Transcribe source audio with word timestamps" },
  { id: "SEGMENTED", name: "Segmentation & Context", desc: "Segment words and classify content context / vibe" },
  { id: "TRANSLATED", name: "Whole-Script Translation", desc: "Translate segments into Persian with context tone" },
  { id: "TTS_PARTIAL", name: "Speech Synthesis", desc: "Generate neural Persian voice chunks" },
  { id: "ALIGNED", name: "Audio Alignment", desc: "Transcribe target audio & align segment audio boundaries" },
  { id: "TIMED", name: "Timing & Collision Fitting", desc: "Detect overlong segments and fit durations" },
  { id: "MIXED", name: "Audio Mixing & Ducking", desc: "Onset placement, vocal isolation, background ducking" },
  { id: "RENDERED", name: "Final Video Render", desc: "Stream-copy video and mux final Persian audio" },
  { id: "COMPLETED", name: "Completed", desc: "Verified final.mp4 artifact ready" },
];

let activeJobId = null;
let activeEventSource = null;
let pollTimer = null;
let currentTrack = "final";
const POLL_INTERVAL_MS = 2500;

let waveformInstance = null;
let timelineInstance = null;
let currentSegments = [];
let filterFlaggedOnly = false;

document.addEventListener("DOMContentLoaded", () => {
  initUI();
  loadJobHistory();
});

function initUI() {
  const form = document.getElementById("job-form");
  const btnPick = document.getElementById("btn-pick-file");
  const btnInspect = document.getElementById("btn-inspect");
  const inputPath = document.getElementById("input-path");
  const btnRefresh = document.getElementById("btn-refresh-jobs");
  const btnPause = document.getElementById("btn-pause-job");
  const btnResume = document.getElementById("btn-resume-job");
  const btnCancel = document.getElementById("btn-cancel-job");

  // Media Player track buttons (Phase 2)
  const tabDubbed = document.getElementById("tab-dubbed");
  const tabMixed = document.getElementById("tab-mixed");
  const tabSource = document.getElementById("tab-source");

  if (tabDubbed) tabDubbed.addEventListener("click", () => loadMediaTrack("final", "output/final.mp4"));
  if (tabMixed) tabMixed.addEventListener("click", () => loadMediaTrack("mixed", "mix/mixed.wav"));
  if (tabSource) tabSource.addEventListener("click", () => loadMediaTrack("source", "source/audio.wav"));

  // Pick file button (browser-native picker + upload; opens instantly in-page)
  if (btnPick && inputPath) {
    const pickLabel = btnPick.innerHTML;
    let fileInput = document.getElementById("file-upload-input");
    if (!fileInput) {
      fileInput = document.createElement("input");
      fileInput.type = "file";
      fileInput.id = "file-upload-input";
      fileInput.accept = "video/*,.mp4,.mkv,.mov,.avi,.webm,.ts,.m4v";
      fileInput.style.display = "none";
      document.body.appendChild(fileInput);
    }
    const setBusy = (text) => {
      btnPick.disabled = true;
      btnPick.innerHTML = text;
    };
    const setIdle = () => {
      btnPick.disabled = false;
      btnPick.innerHTML = pickLabel;
    };
    const uploadStatus = document.getElementById("upload-status");
    const setStatus = (text) => {
      if (uploadStatus) uploadStatus.textContent = text || "";
    };
    const failUpload = (message) => {
      console.error("File upload error:", message);
      setStatus("Upload failed: " + message);
      alert(
        "Could not upload the selected file: " +
          message +
          "\nYou can type the full video path manually instead."
      );
    };

    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      // Reset so picking the same file twice still fires change.
      fileInput.value = "";
      if (!file) {
        // User cancelled the browser dialog: nothing to do, no hang.
        console.info("File picker cancelled by user");
        return;
      }
      console.info(`Uploading ${file.name} (${file.size} bytes) to /api/upload`);
      setStatus(`Uploading ${file.name}...`);
      const xhr = new XMLHttpRequest();
      setBusy("Uploading... 0%");
      xhr.open("POST", "/api/upload?filename=" + encodeURIComponent(file.name));
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) {
          const pct = Math.round((e.loaded / e.total) * 100);
          btnPick.innerHTML = `Uploading... ${pct}%`;
          setStatus(`Uploading ${file.name}... ${pct}%`);
        } else {
          btnPick.innerHTML = "Uploading...";
          setStatus(`Uploading ${file.name}...`);
        }
      };
      xhr.onload = () => {
        try {
          console.info(`Upload response: HTTP ${xhr.status} ${xhr.responseText.slice(0, 300)}`);
          let data = {};
          try {
            data = JSON.parse(xhr.responseText || "{}");
          } catch (parseErr) {
            throw new Error(`Server returned status ${xhr.status} with unreadable body`);
          }
          if (xhr.status < 200 || xhr.status >= 300) {
            throw new Error(data.error || `Upload failed (HTTP ${xhr.status})`);
          }
          if (data.error) {
            throw new Error(data.error);
          }
          if (data.path) {
            inputPath.value = data.path;
            inputPath.dispatchEvent(new Event("input", { bubbles: true }));
            inputPath.dispatchEvent(new Event("change", { bubbles: true }));
            inputPath.focus();
            setStatus(`Uploaded ${file.name} (${data.size || file.size} bytes)`);
            console.info(`Source path set to: ${data.path}`);
            inspectMedia(data.path);
          } else {
            throw new Error("Server did not return a file path");
          }
        } catch (err) {
          failUpload(err && err.message ? err.message : String(err));
        } finally {
          setIdle();
        }
      };
      xhr.onerror = () => {
        failUpload("Network error during upload");
        setIdle();
      };
      xhr.onabort = () => {
        setIdle();
      };
      xhr.ontimeout = () => {
        failUpload("Upload timed out");
        setIdle();
      };
      xhr.send(file);
    });

    btnPick.addEventListener("click", () => {
      // Must call synchronously in the user gesture or browsers block it.
      fileInput.click();
    });
  }

  // Manual input path change
  if (inputPath) {
    inputPath.addEventListener("change", () => {
      const val = inputPath.value.trim();
      if (val) {
        inspectMedia(val);
      }
    });
  }

  if (btnInspect && inputPath) {
    btnInspect.addEventListener("click", () => {
      const val = inputPath.value.trim();
      if (val) inspectMedia(val);
    });
  }

  // Submit new job
  if (form) {
    form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-start-job");
    btn.disabled = true;

    const sourceLangEl = document.getElementById("source-lang-select");
    const targetLangEl = document.getElementById("target-lang-select");

    const payload = {
      input_path: inputPath.value.trim(),
      output_path: document.getElementById("output-path").value.trim() || null,
      source_language: sourceLangEl ? sourceLangEl.value : "auto",
      target_language: targetLangEl ? targetLangEl.value : "fa",
      voice: document.getElementById("voice-select").value,
      gender: document.getElementById("gender-select").value,
      context: document.getElementById("context-select").value,
      vocal_removal: document.getElementById("vocal-removal-select").value,
      bed_db: parseFloat(document.getElementById("bed-db").value) || -28.0,
      dialogue_db: parseFloat(document.getElementById("dialogue-db").value) || 4.0,
      mute_speech: document.getElementById("mute-speech").checked,
      resume: document.getElementById("resume-job-check").checked,
    };

    try {
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (res.ok && data.job) {
        selectJob(data.job.job_id);
        loadJobHistory();
      } else {
        alert("Failed to start job: " + (data.error || "Unknown error"));
      }
    } catch (err) {
      console.error("Start job error:", err);
      alert("Error starting job: " + err.message);
    } finally {
      btn.disabled = false;
    }
    });
  }

  // Refresh job list
  if (btnRefresh) btnRefresh.addEventListener("click", loadJobHistory);

  // Pause job
  if (btnPause) {
    btnPause.addEventListener("click", async () => {
      if (!activeJobId) return;
      try {
        btnPause.disabled = true;
        await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/pause`, { method: "POST" });
        pollJobStatus(activeJobId);
        loadJobHistory();
      } catch (err) {
        console.error("Pause job error:", err);
      } finally {
        btnPause.disabled = false;
      }
    });
  }

  // Resume job
  if (btnResume) {
    btnResume.addEventListener("click", async () => {
      if (!activeJobId) return;
      try {
        btnResume.disabled = true;
        await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/resume`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        pollJobStatus(activeJobId);
        loadJobHistory();
      } catch (err) {
        console.error("Resume job error:", err);
      } finally {
        btnResume.disabled = false;
      }
    });
  }

  // Cancel job
  if (btnCancel) {
    btnCancel.addEventListener("click", async () => {
      if (!activeJobId) return;
      if (!confirm(`Cancel running job ${activeJobId}?`)) return;
      try {
        await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/cancel`, { method: "POST" });
        pollJobStatus(activeJobId);
        loadJobHistory();
      } catch (err) {
        console.error("Cancel job error:", err);
      }
    });
  }

  // Initialize Timeline & Waveform visualizers (Phase 4a)
  const video = document.getElementById("studio-video");
  if (window.StudioWaveform) {
    waveformInstance = new StudioWaveform("waveform-canvas", "waveform-container", "waveform-playhead");
    if (video) waveformInstance.attachVideo(video);
  }
  if (window.StudioTimeline) {
    timelineInstance = new StudioTimeline("timeline-track", "timeline-playhead", {
      onSelectSegment: (seg) => {
        highlightAndScrollSegmentCard(seg.id);
      },
    });
    if (video) timelineInstance.attachVideo(video);
  }

  const btnFilterFlagged = document.getElementById("btn-filter-flagged");
  if (btnFilterFlagged) {
    btnFilterFlagged.addEventListener("click", () => {
      filterFlaggedOnly = !filterFlaggedOnly;
      btnFilterFlagged.textContent = filterFlaggedOnly ? "Show All Segments" : "Show Flagged Only";
      renderTranscriptInspector(currentSegments);
    });
  }
}

/**
 * Pre-flight media inspection & TTS quota evaluation
 */
async function inspectMedia(filePath) {
  const card = document.getElementById("media-inspection-card");
  const warnBanner = document.getElementById("quota-warning-banner");
  const warnText = document.getElementById("quota-warning-text");

  try {
    const res = await fetch(`/api/inspect?path=${encodeURIComponent(filePath)}`);
    if (!res.ok) {
      card.style.display = "none";
      return;
    }
    const data = await res.json();

    document.getElementById("inspect-duration").textContent = `${data.duration_seconds}s`;
    document.getElementById("inspect-video-codec").textContent = `video: ${data.video_codec || "unknown"}`;
    document.getElementById("inspect-audio-codec").textContent = `audio: ${data.audio_codec || "unknown"}`;
    document.getElementById("inspect-calls").textContent = `est calls: ~${data.quota_plan?.estimated_api_calls || 0}`;

    // Surfacing TTS quota warning if fallback chunks exist
    if (data.quota_plan?.warning) {
      warnText.textContent = data.quota_plan.warning;
      warnBanner.style.display = "flex";
    } else {
      warnBanner.style.display = "none";
    }

    card.style.display = "block";
  } catch (err) {
    console.error("Media inspection error:", err);
    card.style.display = "none";
  }
}

/**
 * Fetch and render job history sidebar
 */
async function loadJobHistory() {
  try {
    const res = await fetch("/api/jobs");
    const data = await res.json();
    const listEl = document.getElementById("job-history-list");
    const countEl = document.getElementById("jobs-count");

    const jobs = data.jobs || [];
    countEl.textContent = jobs.length;

    if (jobs.length === 0) {
      listEl.innerHTML = '<div class="empty-state">No jobs found</div>';
      return;
    }

    listEl.innerHTML = jobs
      .map((job) => {
        const isActive = job.job_id === activeJobId ? "active" : "";
        const filename = job.input_path ? job.input_path.split(/[\\/]/).pop() : "media";
        const dateStr = job.updated_at ? new Date(job.updated_at * 1000).toLocaleTimeString() : "";
        const durSec = job.source_duration_ms ? (job.source_duration_ms / 1000).toFixed(1) + "s" : "";
        const statusClass = `status-${(job.status || "idle").toLowerCase()}`;

        return `
          <div class="job-item ${isActive}" onclick="selectJob('${job.job_id}')">
            <div class="job-item-header">
              <span class="job-item-id">${job.job_id}</span>
              <span class="status-pill ${statusClass}">${job.status}</span>
            </div>
            <div class="job-item-meta">
              <span>${filename} (${durSec})</span>
              <span>${dateStr}</span>
            </div>
          </div>
        `;
      })
      .join("");

    // If no active job is selected, auto-select the latest job
    if (!activeJobId && jobs.length > 0) {
      selectJob(jobs[0].job_id);
    }
  } catch (err) {
    console.error("Error loading job history:", err);
  }
}

/**
 * Select a job to inspect and connect via SSE (with polling fallback)
 */
function selectJob(jobId) {
  activeJobId = jobId;
  renderInitialStepper();
  document.getElementById("active-job-title").textContent = jobId;
  document.getElementById("monitor-controls").style.display = "flex";

  // Re-highlight history list
  document.querySelectorAll(".job-item").forEach((el) => {
    el.classList.remove("active");
  });

  // Reset media player src for new job
  const video = document.getElementById("studio-video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  document.getElementById("media-player-section").style.display = "none";

  loadJobSegments(jobId);

  // Connect SSE with automatic snapshot & fallback
  connectSSE(jobId);
}

/**
 * Connect to SSE stage stream with snapshot-then-stream reconnect semantics
 */
function connectSSE(jobId) {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }

  const indicator = document.getElementById("stream-indicator");
  indicator.className = "stream-indicator";
  indicator.innerHTML = '<span class="dot-blink"></span> Live SSE';

  try {
    activeEventSource = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);

    // 1. Initial snapshot event
    activeEventSource.addEventListener("snapshot", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (payload.data) {
          updateJobView(payload.data);
        }
      } catch (err) {
        console.error("Error parsing snapshot event:", err);
      }
    });

    // 2. Stage completion transition
    activeEventSource.addEventListener("stage_completed", (e) => {
      try {
        pollJobStatus(jobId);
        loadJobHistory();
      } catch (err) {
        console.error("Error parsing stage_completed event:", err);
      }
    });

    // 2b. Stage / job paused transition
    activeEventSource.addEventListener("stage_paused", (e) => {
      try {
        pollJobStatus(jobId);
        loadJobHistory();
      } catch (err) {
        console.error("Error parsing stage_paused event:", err);
      }
    });

    activeEventSource.addEventListener("job_paused", (e) => {
      try {
        pollJobStatus(jobId);
        loadJobHistory();
      } catch (err) {
        console.error("Error parsing job_paused event:", err);
      }
    });

    // 3. Stage failure transition
    activeEventSource.addEventListener("stage_failed", (e) => {
      try {
        pollJobStatus(jobId);
        loadJobHistory();
      } catch (err) {
        console.error("Error parsing stage_failed event:", err);
      }
    });

    // 4. Segment updated transition
    activeEventSource.addEventListener("segment_updated", (e) => {
      loadJobSegments(jobId);
    });

    // 5. Manual override added transition
    activeEventSource.addEventListener("manual_override_added", (e) => {
      loadJobSegments(jobId);
      pollJobStatus(jobId);
    });

    // 6. Stages invalidated transition
    activeEventSource.addEventListener("stages_invalidated", (e) => {
      pollJobStatus(jobId);
    });

    // Reconnection & Error handling: Fall back gracefully to polling
    activeEventSource.onerror = (err) => {
      indicator.className = "stream-indicator polling";
      indicator.innerHTML = '<span class="dot-blink"></span> Polling live';

      if (!pollTimer) {
        pollJobStatus(jobId);
        pollTimer = setInterval(() => pollJobStatus(jobId), POLL_INTERVAL_MS);
      }
    };
  } catch (err) {
    indicator.className = "stream-indicator polling";
    indicator.innerHTML = '<span class="dot-blink"></span> Polling live';
    pollJobStatus(jobId);
    pollTimer = setInterval(() => pollJobStatus(jobId), POLL_INTERVAL_MS);
  }
}

/**
 * Load media track into the HTML5 video/audio player using Range Requests
 */
function loadMediaTrack(trackKey, displayName) {
  if (!activeJobId) return;
  currentTrack = trackKey;

  const video = document.getElementById("studio-video");
  const trackNameEl = document.getElementById("player-track-name");

  // Update tabs
  document.querySelectorAll(".media-track-tabs .tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.track === trackKey);
  });

  const mediaUrl = `/media/${encodeURIComponent(activeJobId)}/${encodeURIComponent(trackKey)}`;
  video.src = mediaUrl;
  video.load();
  if (trackNameEl) {
    trackNameEl.textContent = displayName || trackKey;
  }
  if (waveformInstance) {
    waveformInstance.loadAudio(mediaUrl);
  }
}

/**
 * Play a specific artifact clicked from the verified artifacts list
 */
function playMediaArtifact(relPath) {
  if (!activeJobId) return;
  const playerSec = document.getElementById("media-player-section");
  playerSec.style.display = "block";
  loadMediaTrack(relPath, relPath);
  playerSec.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/**
 * Poll job status and update the UI
 */
async function pollJobStatus(jobId) {
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (!res.ok) return;
    const data = await res.json();
    const job = data.job;
    if (!job) return;

    updateJobView(job);

    // If job finished and polling fallback was active, stop polling
    if (!job.is_running && (job.status === "COMPLETED" || job.status === "FAILED") && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  } catch (err) {
    console.error("Poll status error:", err);
  }
}

/**
 * Update monitor view with fresh job snapshot
 */
function updateJobView(job) {
  const badge = document.getElementById("active-job-badge");
  const sub = document.getElementById("active-job-sub");
  const errBanner = document.getElementById("job-error-banner");
  const errText = document.getElementById("job-error-text");
  const btnPause = document.getElementById("btn-pause-job");
  const btnResume = document.getElementById("btn-resume-job");
  const btnCancel = document.getElementById("btn-cancel-job");

  // Status badge
  const isRunning = job.is_running;
  const isPaused = job.status === "PAUSED";
  const isCompleted = job.status === "COMPLETED";
  const isFailed = job.status === "FAILED";
  const isCancelled = job.status === "CANCELLED";

  badge.textContent = isRunning ? "Running" : (isPaused ? "Paused" : job.status);
  badge.className = `status-pill status-${isRunning ? "running" : (job.status || "idle").toLowerCase()}`;

  const dur = job.source_duration_ms ? (job.source_duration_ms / 1000).toFixed(1) + "s" : "-";
  sub.textContent = `Input: ${job.input_path || "N/A"} • Duration: ${dur} • Lang: ${job.source_language || "auto"} → ${job.target_language || "fa"}`;

  // Error banner
  if ((isFailed || job.error) && !isPaused) {
    errBanner.style.display = "block";
    errText.textContent = job.error || "An unknown error occurred.";
  } else {
    errBanner.style.display = "none";
  }

  // Monitor buttons visibility
  if (isRunning) {
    if (btnPause) btnPause.style.display = "inline-flex";
    if (btnResume) btnResume.style.display = "none";
    if (btnCancel) btnCancel.style.display = "inline-flex";
  } else if (isPaused) {
    if (btnPause) btnPause.style.display = "none";
    if (btnResume) btnResume.style.display = "inline-flex";
    if (btnCancel) btnCancel.style.display = "inline-flex";
  } else if (isFailed || isCancelled) {
    if (btnPause) btnPause.style.display = "none";
    if (btnResume) btnResume.style.display = "inline-flex";
    if (btnCancel) btnCancel.style.display = "none";
  } else {
    if (btnPause) btnPause.style.display = "none";
    if (btnResume) btnResume.style.display = "none";
    if (btnCancel) btnCancel.style.display = "none";
  }

  // Update Stepper
  const completedSet = new Set(job.completed_stages || []);
  const currentStatus = job.status;
  const isFailed = job.status === "FAILED";

  const stepperEl = document.getElementById("stage-stepper");
  stepperEl.innerHTML = PIPELINE_STAGES.map((stage, idx) => {
    let stateClass = "pending";
    let icon = "○";

    if (completedSet.has(stage.id)) {
      stateClass = "completed";
      icon = "✓";
    } else if (isFailed && job.failed_stage === stage.id) {
      stateClass = "failed";
      icon = "✕";
    } else if (isRunning && currentStatus === stage.id) {
      stateClass = "in-progress";
      icon = "⟳";
    } else if (isRunning && !completedSet.has(stage.id)) {
      const firstIncomplete = PIPELINE_STAGES.find((s) => !completedSet.has(s.id));
      if (firstIncomplete && firstIncomplete.id === stage.id) {
        stateClass = "in-progress";
        icon = "⟳";
      }
    }

    return `
      <div class="step-card ${stateClass}">
        <div class="step-icon">${icon}</div>
        <div class="step-content">
          <div class="step-title">${idx + 1}. ${stage.name} (${stage.id})</div>
          <div class="step-desc">${stage.desc}</div>
        </div>
      </div>
    `;
  }).join("");

  // Media Player Display & Setup (Phase 2)
  const artifacts = job.artifacts || {};
  const playerSec = document.getElementById("media-player-section");
  const video = document.getElementById("studio-video");
  const tabDubbed = document.getElementById("tab-dubbed");
  const tabMixed = document.getElementById("tab-mixed");
  const tabSource = document.getElementById("tab-source");

  const hasFinal = Boolean(artifacts.final);
  const hasMixed = Boolean(artifacts.mixed);
  const hasSource = Boolean(artifacts.audio);

  if (hasFinal || hasMixed || hasSource) {
    playerSec.style.display = "block";
    tabDubbed.style.display = hasFinal ? "inline-block" : "none";
    tabMixed.style.display = hasMixed ? "inline-block" : "none";
    tabSource.style.display = hasSource ? "inline-block" : "none";

    // Auto-load track if video element has no active source
    if (!video.getAttribute("src")) {
      if (hasFinal) {
        loadMediaTrack("final", "output/final.mp4");
      } else if (hasMixed) {
        loadMediaTrack("mixed", "mix/mixed.wav");
      } else if (hasSource) {
        loadMediaTrack("source", "source/audio.wav");
      }
    }
  } else {
    playerSec.style.display = "none";
  }

  // Update Artifacts List with clickable media items
  const artEl = document.getElementById("artifacts-list");
  const entries = Object.entries(artifacts);

  if (entries.length === 0) {
    artEl.innerHTML = '<span class="dim">No artifacts verified yet</span>';
  } else {
    artEl.innerHTML = entries
      .map(([k, v]) => {
        const isMedia = v.endsWith(".mp4") || v.endsWith(".wav") || v.endsWith(".mkv");
        const clickAttr = isMedia ? `onclick="playMediaArtifact('${v}')"` : "";
        const clickClass = isMedia ? "clickable" : "";
        const playBadge = isMedia ? '<span style="color:var(--accent);margin-right:4px;">▶</span>' : "";
        return `
          <div class="artifact-pill ${clickClass}" ${clickAttr} title="${isMedia ? 'Click to play in Studio player' : ''}">
            <span class="key">${playBadge}${k}</span>
            <span class="val">${v}</span>
          </div>
        `;
      })
      .join("");
  }

  // Sync segments with active job monitor
  if (job.job_id === activeJobId) {
    loadJobSegments(job.job_id, job.source_duration_ms);
  }
}

/**
 * Render empty stepper before first status fetch
 */
function renderInitialStepper() {
  const stepperEl = document.getElementById("stage-stepper");
  stepperEl.innerHTML = PIPELINE_STAGES.map((stage, idx) => `
    <div class="step-card pending">
      <div class="step-icon">○</div>
      <div class="step-content">
        <div class="step-title">${idx + 1}. ${stage.name} (${stage.id})</div>
        <div class="step-desc">${stage.desc}</div>
      </div>
    </div>
  `).join("");
}

/**
 * Fetch segments and update timeline + transcript inspector
 */
async function loadJobSegments(jobId, durationMs) {
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/segments`);
    if (!res.ok) return;
    const data = await res.json();
    currentSegments = data.segments || [];

    const timelineWaveformSec = document.getElementById("timeline-waveform-section");
    const timelineBadge = document.getElementById("timeline-status-badge");

    if (currentSegments.length > 0) {
      if (timelineWaveformSec) timelineWaveformSec.style.display = "block";
      if (timelineBadge) timelineBadge.textContent = `${currentSegments.length} Segments`;

      if (timelineInstance) {
        timelineInstance.setSegments(currentSegments, durationMs);
      }
      if (waveformInstance) {
        waveformInstance.setSegments(currentSegments, durationMs);
      }
    } else {
      if (timelineWaveformSec) timelineWaveformSec.style.display = "none";
    }

    renderTranscriptInspector(currentSegments);
  } catch (err) {
    console.error("Error loading job segments:", err);
  }
}

/**
 * Render the side-by-side Transcript & Alignment Inspector (Phase 4b)
 */
function renderTranscriptInspector(segments) {
  const container = document.getElementById("transcript-inspector-section");
  const listEl = document.getElementById("transcript-segments-list");
  const countBadge = document.getElementById("inspector-count-badge");
  const lowConfBadge = document.getElementById("low-conf-badge");
  const btnFilterFlagged = document.getElementById("btn-filter-flagged");

  if (!container || !listEl) return;

  if (!segments || segments.length === 0) {
    container.style.display = "none";
    return;
  }

  container.style.display = "block";
  countBadge.textContent = `${segments.length} Segments`;

  // Count flagged segments (conf < 0.50 without override, or action regenerate/rewrite)
  const lowConfCount = segments.filter(
    (s) => s.alignment_confidence !== null && s.alignment_confidence !== undefined && s.alignment_confidence < 0.50 && !s.manual_override
  ).length;

  if (lowConfBadge) {
    if (lowConfCount > 0) {
      lowConfBadge.style.display = "inline-block";
      lowConfBadge.textContent = `⚠ ${lowConfCount} Low Conf`;
    } else {
      lowConfBadge.style.display = "none";
    }
  }

  if (btnFilterFlagged) {
    const hasAnyFlagged = segments.some(
      (s) => (s.alignment_confidence !== null && s.alignment_confidence < 0.50) || (s.timing_outcome && s.timing_outcome.action !== "accept" && s.timing_outcome.action !== "fit")
    );
    btnFilterFlagged.style.display = hasAnyFlagged ? "inline-block" : "none";
  }

  let displaySegments = segments;
  if (filterFlaggedOnly) {
    displaySegments = segments.filter(
      (s) => (s.alignment_confidence !== null && s.alignment_confidence < 0.50 && !s.manual_override) ||
             (s.timing_outcome && (s.timing_outcome.action === "regenerate" || s.timing_outcome.action === "rewrite"))
    );
  }

  // Preserve user edits if currently editing a textarea
  const activeTextarea = document.activeElement && document.activeElement.classList.contains("target-text-editor")
    ? document.activeElement
    : null;
  const activeSegId = activeTextarea ? activeTextarea.dataset.segId : null;
  const activeValue = activeTextarea ? activeTextarea.value : null;

  listEl.innerHTML = displaySegments.map((s) => {
    const startS = (s.start_ms / 1000).toFixed(2);
    const endS = (s.end_ms / 1000).toFixed(2);
    const durS = ((s.end_ms - s.start_ms) / 1000).toFixed(2);

    const hasOverride = !!s.manual_override;
    const conf = s.alignment_confidence;
    const isLowConf = conf !== null && conf !== undefined && conf < 0.50;
    const timing = s.timing_outcome;

    let cardClass = "segment-card";
    if (hasOverride) cardClass += " is-approved";
    else if (isLowConf) cardClass += " is-flagged";

    // Badges
    const badgesHtml = [];

    // 1. Manual override
    if (hasOverride) {
      const origConf = s.manual_override.original_confidence != null ? s.manual_override.original_confidence.toFixed(2) : "N/A";
      badgesHtml.push(`<span class="badge badge-approved" title="Manual audit approved by ${s.manual_override.approved_by || 'user'}: ${s.manual_override.reason || ''}">⚡ Manually Approved (conf: ${origConf})</span>`);
    } else if (conf !== null && conf !== undefined) {
      if (isLowConf) {
        badgesHtml.push(`<span class="badge badge-danger badge-pulse" title="Below threshold MIN_ALIGNMENT_CONFIDENCE (0.50)">⚠ Alignment confidence: ${conf.toFixed(2)}</span>`);
      } else {
        badgesHtml.push(`<span class="badge badge-success" title="Alignment confidence score">✓ Confidence: ${conf.toFixed(2)}</span>`);
      }
    }

    // 2. Timing outcome
    if (timing) {
      if (timing.action === "regenerate") {
        badgesHtml.push(`<span class="badge badge-danger" title="Overlong >20%: requires TTS chunk regeneration">🔄 Action: Regenerate</span>`);
      } else if (timing.action === "rewrite") {
        badgesHtml.push(`<span class="badge badge-warning" title="Overlong 10-20%: requires Flash-Lite translation rewrite">✏ Action: Rewrite</span>`);
      } else if (timing.action === "atempo") {
        const ratio = timing.ratio ? timing.ratio.toFixed(2) : "1.05";
        badgesHtml.push(`<span class="badge badge-info" title="Local atempo stretch applied">⏱ Atempo ${ratio}x</span>`);
      } else {
        badgesHtml.push(`<span class="badge badge-success" title="Source vs target timing fits safely (≤5%)">✓ Timing: Fit</span>`);
      }
    }

    // 3. Chunk
    const cid = s.chunk_id || "chunk-001";
    const cCount = s.chunk_segment_count || 1;
    badgesHtml.push(`<span class="badge" title="TTS Chunk covering this segment">Chunk #${cid} (${cCount} segs)</span>`);

    const currentText = (s.id === activeSegId && activeValue !== null) ? activeValue : (s.target_text || "");

    return `
      <div class="${cardClass}" id="segment-card-${s.id}" data-id="${s.id}">
        <div class="segment-card-header">
          <div class="flex-align-gap">
            <span class="segment-id-tag">Segment #${s.id}</span>
            <span class="segment-time-tag">[${startS}s → ${endS}s] (${durS}s)</span>
          </div>
          <div class="segment-badges">
            ${badgesHtml.join("")}
          </div>
        </div>
        <div class="segment-grid">
          <div class="source-box">
            <span class="box-label">English Source Transcript</span>
            <div class="source-text-content" dir="ltr">${escapeHtml(s.source_text || "")}</div>
          </div>
          <div class="target-box">
            <span class="box-label">Persian Target Translation (Editable)</span>
            <textarea
              class="target-text-editor"
              id="editor-${s.id}"
              dir="rtl"
              rows="3"
              data-seg-id="${s.id}"
              data-chunk-id="${cid}"
              data-chunk-count="${cCount}"
              data-original="${escapeHtml(s.target_text || "")}"
              oninput="handleSegmentInput('${s.id}')"
            >${escapeHtml(currentText)}</textarea>
            <div class="chunk-quota-callout" id="quota-callout-${s.id}" style="display:none;">
              <span>⚠️</span>
              <span class="quota-msg">Editing this segment invalidates Chunk #${cid} (${cCount} segments) and will consume 1 TTS quota call on resume.</span>
            </div>
          </div>
        </div>
        <div class="segment-card-actions">
          ${isLowConf && !hasOverride ? `
            <button
              type="button"
              class="btn btn-sm btn-approve-alignment"
              id="btn-override-${s.id}"
              onclick="handleApproveAlignment('${s.id}')"
              title="Audit this segment and accept the alignment past the quality gate"
            >
              ⚡ Approve &amp; Continue
            </button>
          ` : ""}
          <button
            type="button"
            class="btn btn-sm btn-primary btn-save-segment"
            id="btn-save-${s.id}"
            onclick="handleSaveSegment('${s.id}')"
            disabled
          >
            Save Translation
          </button>
          <button
            type="button"
            class="btn btn-sm btn-ghost btn-seek-segment"
            onclick="handleSeekSegment(${s.start_ms})"
          >
            ▶ Play Segment
          </button>
        </div>
      </div>
    `;
  }).join("");

  // Restore focus if active
  if (activeSegId) {
    const restored = document.getElementById(`editor-${activeSegId}`);
    if (restored) {
      restored.focus();
      handleSegmentInput(activeSegId);
    }
  }
}

/**
 * Handle input in Persian target textarea: show quota impact and enable Save
 */
function handleSegmentInput(segId) {
  const editor = document.getElementById(`editor-${segId}`);
  const saveBtn = document.getElementById(`btn-save-${segId}`);
  const callout = document.getElementById(`quota-callout-${segId}`);
  if (!editor || !saveBtn || !callout) return;

  const original = editor.dataset.original || "";
  const current = editor.value;
  const isChanged = original.trim() !== current.trim();

  saveBtn.disabled = !isChanged;
  callout.style.display = isChanged ? "flex" : "none";
}

/**
 * Save edited translation text with targeted chunk invalidation
 */
async function handleSaveSegment(segId) {
  if (!activeJobId) return;
  const editor = document.getElementById(`editor-${segId}`);
  const saveBtn = document.getElementById(`btn-save-${segId}`);
  const callout = document.getElementById(`quota-callout-${segId}`);
  if (!editor || !saveBtn) return;

  const newText = editor.value.trim();
  saveBtn.disabled = true;
  saveBtn.textContent = "Saving...";

  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_text: newText }),
    });
    const data = await res.json();
    if (res.ok && data.updated) {
      editor.dataset.original = newText;
      if (callout) callout.style.display = "none";
      saveBtn.textContent = "Saved ✓";
      setTimeout(() => {
        saveBtn.textContent = "Save Translation";
      }, 2000);
      loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } else {
      alert("Failed to save translation: " + (data.error || "Unknown error"));
      saveBtn.disabled = false;
      saveBtn.textContent = "Save Translation";
    }
  } catch (err) {
    console.error("Save segment error:", err);
    alert("Error saving translation: " + err.message);
    saveBtn.disabled = false;
    saveBtn.textContent = "Save Translation";
  }
}

/**
 * Manual override ("Approve & Continue") for low-confidence alignment gate
 */
async function handleApproveAlignment(segId) {
  if (!activeJobId) return;
  const reason = prompt(
    "Enter approval note for manifest audit record (optional):",
    "Audited in Studio player - speech pronunciation acceptable"
  );
  if (reason === null) return; // User cancelled prompt

  const btn = document.getElementById(`btn-override-${segId}`);
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Approving...";
  }

  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}/override`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: reason || "Audited in Studio player" }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } else {
      alert("Failed to record manual override: " + (data.error || "Unknown error"));
      if (btn) {
        btn.disabled = false;
        btn.textContent = "⚡ Approve & Continue";
      }
    }
  } catch (err) {
    console.error("Override alignment error:", err);
    alert("Error recording override: " + err.message);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "⚡ Approve & Continue";
    }
  }
}

/**
 * Seek player to segment start timestamp and play
 */
function handleSeekSegment(startMs) {
  const video = document.getElementById("studio-video");
  if (video) {
    video.currentTime = startMs / 1000;
    video.play().catch(() => {});
  }
}

/**
 * Highlight segment card and scroll into view when clicked on timeline
 */
function highlightAndScrollSegmentCard(segId) {
  document.querySelectorAll(".segment-card").forEach((card) => {
    card.classList.toggle("is-selected", card.dataset.id === segId);
  });
  const targetCard = document.getElementById(`segment-card-${segId}`);
  if (targetCard) {
    targetCard.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

/**
 * Escape HTML to prevent injection
 */
function escapeHtml(str) {
  if (!str) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

