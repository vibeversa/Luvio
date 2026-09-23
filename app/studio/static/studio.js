/**
 * youtube-dub Studio UI - Phase 1 Controller
 * Implements job creation, native file selection, media inspection with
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
  const btnCancel = document.getElementById("btn-cancel-job");
  const btnResume = document.getElementById("btn-resume-job");

  // Media Player track buttons (Phase 2)
  const tabDubbed = document.getElementById("tab-dubbed");
  const tabMixed = document.getElementById("tab-mixed");
  const tabSource = document.getElementById("tab-source");

  if (tabDubbed) tabDubbed.addEventListener("click", () => loadMediaTrack("final", "output/final.mp4"));
  if (tabMixed) tabMixed.addEventListener("click", () => loadMediaTrack("mixed", "mix/mixed.wav"));
  if (tabSource) tabSource.addEventListener("click", () => loadMediaTrack("source", "source/audio.wav"));

  // Pick file button (native OS dialog)
  btnPick.addEventListener("click", async () => {
    try {
      btnPick.disabled = true;
      const res = await fetch("/api/pick-file", { method: "POST" });
      const data = await res.json();
      if (data.path) {
        inputPath.value = data.path;
        inspectMedia(data.path);
      }
    } catch (err) {
      console.error("File pick error:", err);
    } finally {
      btnPick.disabled = false;
    }
  });

  // Manual input path change
  inputPath.addEventListener("change", () => {
    const val = inputPath.value.trim();
    if (val) {
      inspectMedia(val);
    }
  });

  btnInspect.addEventListener("click", () => {
    const val = inputPath.value.trim();
    if (val) inspectMedia(val);
  });

  // Submit new job
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-start-job");
    btn.disabled = true;

    const payload = {
      input_path: inputPath.value.trim(),
      output_path: document.getElementById("output-path").value.trim() || null,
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

  // Refresh job list
  btnRefresh.addEventListener("click", loadJobHistory);

  // Cancel job
  btnCancel.addEventListener("click", async () => {
    if (!activeJobId) return;
    if (!confirm(`Cancel running job ${activeJobId}?`)) return;
    try {
      await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/cancel`, { method: "POST" });
      pollJobStatus(activeJobId);
    } catch (err) {
      console.error("Cancel job error:", err);
    }
  });

  // Resume job
  btnResume.addEventListener("click", async () => {
    if (!activeJobId) return;
    try {
      await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/resume`, { method: "POST" });
      pollJobStatus(activeJobId);
    } catch (err) {
      console.error("Resume job error:", err);
    }
  });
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

    // 3. Stage failure transition
    activeEventSource.addEventListener("stage_failed", (e) => {
      try {
        pollJobStatus(jobId);
        loadJobHistory();
      } catch (err) {
        console.error("Error parsing stage_failed event:", err);
      }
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
  const btnCancel = document.getElementById("btn-cancel-job");
  const btnResume = document.getElementById("btn-resume-job");

  // Status badge
  const isRunning = job.is_running;
  badge.textContent = isRunning ? "Running" : job.status;
  badge.className = `status-pill status-${isRunning ? "running" : job.status.toLowerCase()}`;

  const dur = job.source_duration_ms ? (job.source_duration_ms / 1000).toFixed(1) + "s" : "-";
  sub.textContent = `Input: ${job.input_path || "N/A"} • Duration: ${dur} • Lang: ${job.source_language} → ${job.target_language}`;

  // Error banner
  if (job.status === "FAILED" || job.error) {
    errBanner.style.display = "block";
    errText.textContent = job.error || "An unknown error occurred.";
    btnResume.style.display = "inline-block";
    btnCancel.style.display = "none";
  } else {
    errBanner.style.display = "none";
    btnResume.style.display = "none";
    btnCancel.style.display = isRunning ? "inline-block" : "none";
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
