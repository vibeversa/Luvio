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

// Phase 7 UI/UX state
let activeJobFailedSegmentIds = [];
let lastAutoFilteredJobId = null;
let stepperDetailsExpanded = false;
let expandedSegmentIds = new Set();
let expandAllState = false;
let activeJobSnapshot = null;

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

  // Delete job
  const btnDelete = document.getElementById("btn-delete-job");
  if (btnDelete) {
    btnDelete.addEventListener("click", () => {
      if (activeJobId) {
        deleteJobDirectly(activeJobId);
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

  const btnToggleExpand = document.getElementById("btn-toggle-expand-all");
  if (btnToggleExpand) {
    btnToggleExpand.addEventListener("click", () => {
      expandAllState = !expandAllState;
      btnToggleExpand.textContent = expandAllState ? "Collapse All" : "Expand All";
      if (expandAllState) {
        currentSegments.forEach((s) => expandedSegmentIds.add(s.id));
      } else {
        expandedSegmentIds.clear();
      }
      renderTranscriptInspector(currentSegments);
    });
  }

  const btnToggleCompletedStages = document.getElementById("btn-toggle-completed-stages");
  if (btnToggleCompletedStages) {
    btnToggleCompletedStages.addEventListener("click", () => {
      stepperDetailsExpanded = !stepperDetailsExpanded;
      btnToggleCompletedStages.textContent = stepperDetailsExpanded ? "Collapse Completed" : "Show Details";
      if (activeJobSnapshot) {
        renderStepper(activeJobSnapshot);
      }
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
        const isResumable = !job.is_running && job.status !== "COMPLETED";

        const resumeBtnHtml = isResumable
          ? `
            <button
              type="button"
              class="btn btn-xs btn-history-resume"
              onclick="event.stopPropagation(); resumeJobDirectly('${job.job_id}')"
              title="Resume job ${job.job_id} directly"
            >
              <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <polygon points="5 3 19 12 5 21 5 3"/>
              </svg>
              Resume
            </button>
          `
          : "";

        const deleteBtnHtml = `
          <button
            type="button"
            class="btn btn-xs btn-history-delete"
            onclick="event.stopPropagation(); deleteJobDirectly('${job.job_id}')"
            title="Delete job ${job.job_id} and all files"
          >
            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline points="3 6 5 6 21 6"></polyline>
              <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
            </svg>
            Delete
          </button>
        `;

        return `
          <div class="job-item ${isActive}" onclick="selectJob('${job.job_id}')">
            <div class="job-item-header">
              <span class="job-item-id">${job.job_id}</span>
              <div class="job-item-header-actions">
                <span class="status-pill ${statusClass}">${job.status}</span>
                ${resumeBtnHtml}
                ${deleteBtnHtml}
              </div>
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
  const btnDelete = document.getElementById("btn-delete-job");
  if (btnDelete) btnDelete.style.display = "inline-flex";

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

    activeEventSource.addEventListener("job_deleted", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (payload.job_id === activeJobId) {
          resetActiveJobView();
          loadJobHistory();
        }
      } catch (err) {
        console.error("Error parsing job_deleted event:", err);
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
  activeJobSnapshot = job;
  const badge = document.getElementById("active-job-badge");
  const sub = document.getElementById("active-job-sub");
  const errBanner = document.getElementById("job-error-banner");
  const errText = document.getElementById("job-error-text");
  const jumpTargets = document.getElementById("job-error-jump-targets");
  const jumpButtons = document.getElementById("job-error-jump-buttons");
  const btnPause = document.getElementById("btn-pause-job");
  const btnResume = document.getElementById("btn-resume-job");
  const btnCancel = document.getElementById("btn-cancel-job");
  const btnDelete = document.getElementById("btn-delete-job");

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

  // Stage progress & caption under title (Phase 7.1.4)
  const totalStages = PIPELINE_STAGES.length;
  let stageIndex = -1;
  if (job.failed_stage) {
    stageIndex = PIPELINE_STAGES.findIndex((s) => s.id === job.failed_stage);
  }
  if (stageIndex === -1 && job.completed_stages) {
    stageIndex = job.completed_stages.length;
  }
  if (stageIndex === -1) {
    stageIndex = 0;
  }
  const stageNum = Math.min(totalStages, stageIndex + 1);
  const stageObj = PIPELINE_STAGES[stageIndex] || { name: job.failed_stage || "Stage " + stageNum };

  const captionEl = document.getElementById("active-job-caption");
  if (captionEl) {
    if (isFailed) {
      captionEl.style.display = "inline-flex";
      captionEl.className = "active-job-caption status-caption-failed";
      captionEl.innerHTML = `<span class="caption-icon">⚡</span> Failed at stage ${stageNum} of ${totalStages} (${stageObj.name}) — fixable, resume available`;
    } else if (isPaused) {
      captionEl.style.display = "inline-flex";
      captionEl.className = "active-job-caption status-caption-paused";
      captionEl.innerHTML = `<span class="caption-icon">⏸</span> Paused at stage ${stageNum} of ${totalStages} (${stageObj.name}) — resume available`;
    } else if (isRunning) {
      captionEl.style.display = "inline-flex";
      captionEl.className = "active-job-caption status-caption-running";
      captionEl.innerHTML = `<span class="dot-blink"></span> Running stage ${stageNum} of ${totalStages}: ${stageObj.name}...`;
    } else if (isCompleted) {
      captionEl.style.display = "inline-flex";
      captionEl.className = "active-job-caption status-caption-completed";
      captionEl.innerHTML = `<span class="caption-icon">✓</span> Completed all ${totalStages} pipeline stages — media ready`;
    } else {
      captionEl.style.display = "none";
    }
  }

  // Error banner & segment reference links (Phase 7.1.1 & 7.1.2)
  if ((isFailed || job.error) && !isPaused) {
    errBanner.style.display = "block";
    const rawError = job.error || "An unknown error occurred during pipeline execution.";
    activeJobFailedSegmentIds = extractSegmentIdsFromError(rawError);

    errText.innerHTML = linkifySegmentErrorText(rawError);

    if (activeJobFailedSegmentIds.length > 0 && jumpTargets && jumpButtons) {
      jumpTargets.style.display = "flex";
      jumpButtons.innerHTML = activeJobFailedSegmentIds.map((sid) => `
        <button type="button" class="btn btn-jump-to-seg" onclick="scrollToAndHighlightSegment('${sid}')" title="Scroll to and focus Segment #${sid}">
          🎯 Segment #${sid}
        </button>
      `).join("");
    } else if (jumpTargets) {
      jumpTargets.style.display = "none";
    }

    // Auto-enable "Show Flagged Only" filter on failed job (Phase 7.1.2)
    if (isFailed && lastAutoFilteredJobId !== job.job_id) {
      filterFlaggedOnly = true;
      lastAutoFilteredJobId = job.job_id;
      const btnFilter = document.getElementById("btn-filter-flagged");
      if (btnFilter) {
        btnFilter.textContent = "Show All Segments";
      }
    }
  } else {
    errBanner.style.display = "none";
    if (jumpTargets) jumpTargets.style.display = "none";
    activeJobFailedSegmentIds = [];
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
  if (btnDelete) btnDelete.style.display = "inline-flex";

  // Render Stepper with collapsible completed breadcrumbs (Phase 7.2)
  renderStepper(job);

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

  // Update Artifacts List with normalized forward-slash paths (Phase 7.5.2)
  const artEl = document.getElementById("artifacts-list");
  const artCount = document.getElementById("artifacts-count");
  const entries = Object.entries(artifacts);
  if (artCount) artCount.textContent = entries.length;

  if (entries.length === 0) {
    artEl.innerHTML = '<span class="dim">No artifacts verified yet</span>';
  } else {
    artEl.innerHTML = entries
      .map(([k, v]) => {
        const normPath = String(v).replace(/\\/g, "/");
        const isMedia = normPath.endsWith(".mp4") || normPath.endsWith(".wav") || normPath.endsWith(".mkv");
        const clickAttr = isMedia ? `onclick="playMediaArtifact('${normPath}')"` : "";
        const clickClass = isMedia ? "clickable" : "";
        const playBadge = isMedia ? '<span style="color:var(--accent);margin-right:4px;">▶</span>' : "";
        return `
          <div class="artifact-pill ${clickClass}" ${clickAttr} title="${isMedia ? 'Click to play in Studio player' : normPath}">
            <span class="key">${playBadge}${k}</span>
            <span class="val">${normPath}</span>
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
 * Render stepper with compact breadcrumb row for completed stages (Phase 7.2)
 */
function renderStepper(job) {
  const stepperEl = document.getElementById("stage-stepper");
  const toggleBtn = document.getElementById("btn-toggle-completed-stages");
  if (!stepperEl) return;

  const completedSet = new Set(job.completed_stages || []);
  const currentStatus = job.status;
  const isRunning = job.is_running;
  const isFailed = job.status === "FAILED";
  const isCompleted = job.status === "COMPLETED";

  const shouldCollapseBreadcrumbs = completedSet.size >= 3 && !isCompleted && !stepperDetailsExpanded;

  if (toggleBtn) {
    if (completedSet.size >= 3 && !isCompleted) {
      toggleBtn.style.display = "inline-flex";
      toggleBtn.textContent = stepperDetailsExpanded ? "Collapse Completed" : "Show All Stages";
    } else {
      toggleBtn.style.display = "none";
    }
  }

  let html = "";
  if (shouldCollapseBreadcrumbs) {
    const completedStages = PIPELINE_STAGES.filter((s) => completedSet.has(s.id));
    html += `
      <div class="completed-stages-breadcrumbs" title="Completed Stages (${completedStages.length})">
        ${completedStages.map((s) => {
          const originalIdx = PIPELINE_STAGES.findIndex((st) => st.id === s.id);
          return `<span class="breadcrumb-chip"><span class="chip-check">✓</span> ${originalIdx + 1}. ${s.name}</span>`;
        }).join("")}
      </div>
    `;
  }

  const remainingStages = shouldCollapseBreadcrumbs
    ? PIPELINE_STAGES.filter((s) => !completedSet.has(s.id))
    : PIPELINE_STAGES;

  html += remainingStages.map((stage) => {
    const idx = PIPELINE_STAGES.findIndex((s) => s.id === stage.id);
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

  stepperEl.innerHTML = html;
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
 * Render the side-by-side Transcript & Alignment Inspector (Phase 4b + Phase 7)
 */
function renderTranscriptInspector(segments) {
  const container = document.getElementById("transcript-inspector-section");
  const listEl = document.getElementById("transcript-segments-list");
  const countBadge = document.getElementById("inspector-count-badge");
  const lowConfBadge = document.getElementById("low-conf-badge");
  const btnFilterFlagged = document.getElementById("btn-filter-flagged");
  const btnToggleExpand = document.getElementById("btn-toggle-expand-all");

  if (!container || !listEl) return;

  if (!segments || segments.length === 0) {
    container.style.display = "none";
    return;
  }

  container.style.display = "block";
  countBadge.textContent = `${segments.length} Segments`;

  if (btnToggleExpand) {
    btnToggleExpand.style.display = segments.length > 0 ? "inline-block" : "none";
    btnToggleExpand.textContent = expandAllState ? "Collapse All" : "Expand All";
  }

  // Count flagged segments (conf < 0.50 without override, or action regenerate/rewrite, or named in active error)
  const lowConfCount = segments.filter(
    (s) =>
      (s.alignment_confidence !== null && s.alignment_confidence !== undefined && s.alignment_confidence < 0.50 && !s.manual_override) ||
      activeJobFailedSegmentIds.includes(s.id)
  ).length;

  if (lowConfBadge) {
    if (lowConfCount > 0) {
      lowConfBadge.style.display = "inline-block";
      lowConfBadge.textContent = `⚠ ${lowConfCount} Flagged`;
    } else {
      lowConfBadge.style.display = "none";
    }
  }

  if (btnFilterFlagged) {
    const hasAnyFlagged = segments.some(
      (s) =>
        (s.alignment_confidence !== null && s.alignment_confidence < 0.50) ||
        (s.timing_outcome && s.timing_outcome.action !== "accept" && s.timing_outcome.action !== "fit") ||
        activeJobFailedSegmentIds.includes(s.id)
    );
    btnFilterFlagged.style.display = hasAnyFlagged ? "inline-block" : "none";
    btnFilterFlagged.textContent = filterFlaggedOnly ? "Show All Segments" : "Show Flagged Only";
  }

  let displaySegments = segments;
  if (filterFlaggedOnly) {
    displaySegments = segments.filter(
      (s) =>
        (s.alignment_confidence !== null && s.alignment_confidence < 0.50 && !s.manual_override) ||
        (s.timing_outcome && (s.timing_outcome.action === "regenerate" || s.timing_outcome.action === "rewrite")) ||
        activeJobFailedSegmentIds.includes(s.id)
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
    const isFailingSeg = activeJobFailedSegmentIds.includes(s.id);
    const timing = s.timing_outcome;

    // Severity calculation (Phase 7.4.2)
    let severity = "fit";
    if (isFailingSeg || (isLowConf && !hasOverride)) {
      severity = "warning";
    } else if (hasOverride) {
      severity = "approved";
    } else if (timing && (timing.action === "regenerate" || timing.action === "rewrite")) {
      severity = "repair";
    } else if (timing && timing.action === "atempo") {
      severity = "atempo";
    } else if (conf !== null && conf !== undefined && conf < 0.70) {
      severity = "repair";
    }

    // Default collapse logic (Phase 7.4.1):
    // Reserve always-expanded cards for flagged, low-conf, failing, approved, or user-expanded segments
    const isAlwaysExpanded =
      isFailingSeg ||
      (isLowConf && !hasOverride) ||
      hasOverride ||
      (timing && (timing.action === "regenerate" || timing.action === "rewrite")) ||
      expandAllState ||
      expandedSegmentIds.has(s.id);
    const isCollapsed = !isAlwaysExpanded;

    let cardClass = `segment-card severity-${severity}`;
    if (hasOverride) cardClass += " is-approved";
    else if (isLowConf || isFailingSeg) cardClass += " is-flagged";
    if (isCollapsed) cardClass += " is-collapsed";

    // Badges
    const badgesHtml = [];
    if (hasOverride) {
      const origConf = s.manual_override.original_confidence != null ? s.manual_override.original_confidence.toFixed(2) : "N/A";
      badgesHtml.push(`<span class="badge badge-approved" title="Manual audit approved by ${s.manual_override.approved_by || 'user'}: ${s.manual_override.reason || ''}">⚡ Approved (${origConf})</span>`);
    } else if (conf !== null && conf !== undefined) {
      if (isLowConf || isFailingSeg) {
        badgesHtml.push(`<span class="badge badge-danger badge-pulse" title="Below threshold MIN_ALIGNMENT_CONFIDENCE (0.50)">⚠ Conf: ${conf.toFixed(2)}</span>`);
      } else {
        badgesHtml.push(`<span class="badge badge-success" title="Alignment confidence score">✓ Conf: ${conf.toFixed(2)}</span>`);
      }
    }

    if (timing) {
      if (timing.action === "regenerate") {
        badgesHtml.push(`<span class="badge badge-danger" title="Overlong >20%: requires TTS chunk regeneration">🔄 Action: Regenerate</span>`);
      } else if (timing.action === "rewrite") {
        badgesHtml.push(`<span class="badge badge-warning" title="Overlong 10-20%: requires Flash-Lite translation rewrite">✏ Action: Rewrite</span>`);
      } else if (timing.action === "atempo") {
        const ratio = timing.ratio ? timing.ratio.toFixed(2) : "1.05";
        badgesHtml.push(`<span class="badge badge-info" title="Local atempo stretch applied">⏱ Atempo ${ratio}x</span>`);
      } else {
        badgesHtml.push(`<span class="badge badge-success" title="Timing fits cleanly">✓ Fit</span>`);
      }
    }

    const cid = s.chunk_id || "chunk-001";
    const cCount = s.chunk_segment_count || 1;
    badgesHtml.push(`<span class="badge" title="TTS Chunk covering this segment">Chunk #${cid} (${cCount} segs)</span>`);

    const currentText = (s.id === activeSegId && activeValue !== null) ? activeValue : (s.target_text || "");

    // Collapsed single-line card rendering (Phase 7.4.1)
    if (isCollapsed) {
      return `
        <div class="${cardClass}" id="segment-card-${s.id}" data-id="${s.id}" onclick="toggleSegmentExpand('${s.id}')" title="Click to expand segment card">
          <div class="segment-card-compact-row">
            <div class="compact-id-group">
              <span class="severity-dot severity-${severity}"></span>
              <span class="segment-id-tag">#${s.id}</span>
              <span class="segment-time-tag">[${startS}s → ${endS}s]</span>
            </div>
            <div class="compact-preview-text">
              <span class="compact-source-snippet" title="${escapeHtml(s.source_text || '')}">${escapeHtml(s.source_text || '')}</span>
              <span class="compact-target-snippet" title="${escapeHtml(currentText)}">${escapeHtml(currentText)}</span>
            </div>
            <div class="compact-meta-group">
              ${conf !== null && conf !== undefined ? `<span class="badge badge-success">✓ ${conf.toFixed(2)}</span>` : ""}
              <span class="compact-chevron">▶</span>
            </div>
          </div>
        </div>
      `;
    }

    // Full editable card rendering
    return `
      <div class="${cardClass}" id="segment-card-${s.id}" data-id="${s.id}">
        ${isFailingSeg ? `
          <div class="failing-segment-alert">
            <span>⚠️ <strong>Failing segment:</strong> Low-confidence alignment caused pipeline stall. Accept alignment to proceed, or click Regenerate to re-synthesize.</span>
          </div>
        ` : ""}
        <div class="segment-card-header" onclick="toggleSegmentExpand('${s.id}')" style="cursor:pointer;" title="Click header to collapse/expand">
          <div class="flex-align-gap">
            <span class="severity-dot severity-${severity}"></span>
            <span class="segment-id-tag">Segment #${s.id}</span>
            <span class="segment-time-tag">[${startS}s → ${endS}s] (${durS}s)</span>
          </div>
          <div class="flex-align-gap">
            <div class="segment-badges">
              ${badgesHtml.join("")}
            </div>
            <span class="compact-chevron" style="transform:rotate(90deg);">▶</span>
          </div>
        </div>
        <div class="segment-grid">
          <div class="source-box">
            <div class="box-label-row">
              <span class="box-label">English Source Transcript</span>
              <span class="direction-badge dir-ltr">LTR</span>
            </div>
            <div class="source-text-content" dir="ltr">${escapeHtml(s.source_text || "")}</div>
          </div>
          <div class="target-box">
            <div class="box-label-row">
              <span class="box-label">Persian Target Translation</span>
              <span class="direction-badge dir-rtl">RTL</span>
            </div>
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
          ${(isLowConf || isFailingSeg) && !hasOverride ? `
            <button
              type="button"
              class="btn btn-sm btn-approve-alignment"
              id="btn-override-${s.id}"
              onclick="handleApproveAlignment('${s.id}')"
              title="Audit this segment and accept the alignment past the quality gate"
            >
              ⚡ Accept Alignment Anyway
            </button>
          ` : ""}
          ${(isLowConf || isFailingSeg) ? `
            <button
              type="button"
              class="btn btn-sm btn-regen-segment"
              id="btn-regen-${s.id}"
              onclick="handleRegenerateSegment('${s.id}')"
              title="Invalidate TTS chunk and alignment audio to re-synthesize this segment on resume"
            >
              🔄 Regenerate Alignment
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
 * Manual override ("Accept Alignment Anyway") for low-confidence alignment gate (Phase 7.1.3)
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
        btn.textContent = "⚡ Accept Alignment Anyway";
      }
    }
  } catch (err) {
    console.error("Override alignment error:", err);
    alert("Error recording override: " + err.message);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "⚡ Accept Alignment Anyway";
    }
  }
}

/**
 * Regenerate alignment for segment: invalidate chunk & downstream stages (Phase 7.1.3)
 */
async function handleRegenerateSegment(segId) {
  if (!activeJobId) return;
  const btn = document.getElementById(`btn-regen-${segId}`);
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Invalidating...";
  }

  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}/regenerate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      alert(`Segment #${segId} invalidated (chunk: ${data.chunk_id || 'TTS'}). Click Resume to re-synthesize and re-align.`);
      loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } else {
      alert("Failed to regenerate segment: " + (data.error || "Unknown error"));
      if (btn) {
        btn.disabled = false;
        btn.textContent = "🔄 Regenerate Alignment";
      }
    }
  } catch (err) {
    console.error("Regenerate segment error:", err);
    alert("Error regenerating segment: " + err.message);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔄 Regenerate Alignment";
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
  scrollToAndHighlightSegment(segId);
}

/**
 * Scroll directly to segment card with glowing pulse highlight (Phase 7.1.1)
 */
function scrollToAndHighlightSegment(segId) {
  if (!segId) return;

  // If currently filtering flagged only and this segment is not in current list, disable filter
  if (filterFlaggedOnly) {
    const isVisible = currentSegments.some(
      (s) =>
        s.id === segId && (
          (s.alignment_confidence !== null && s.alignment_confidence < 0.50 && !s.manual_override) ||
          (s.timing_outcome && (s.timing_outcome.action === "regenerate" || s.timing_outcome.action === "rewrite")) ||
          activeJobFailedSegmentIds.includes(s.id)
        )
    );
    if (!isVisible) {
      filterFlaggedOnly = false;
      const btnFilter = document.getElementById("btn-filter-flagged");
      if (btnFilter) btnFilter.textContent = "Show Flagged Only";
    }
  }

  // Ensure card is expanded
  expandedSegmentIds.add(segId);
  renderTranscriptInspector(currentSegments);

  setTimeout(() => {
    const card = document.getElementById(`segment-card-${segId}`);
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      card.classList.remove("segment-card-targeted");
      void card.offsetWidth; // trigger reflow
      card.classList.add("segment-card-targeted");
      setTimeout(() => {
        card.classList.remove("segment-card-targeted");
      }, 3200);
    }
  }, 60);
}

/**
 * Toggle collapsed / expanded state of segment card (Phase 7.4.1)
 */
function toggleSegmentExpand(segId) {
  if (expandedSegmentIds.has(segId)) {
    expandedSegmentIds.delete(segId);
  } else {
    expandedSegmentIds.add(segId);
  }
  renderTranscriptInspector(currentSegments);
}

/**
 * Resume job directly from Job History without opening first (Phase 7.5.3)
 */
async function resumeJobDirectly(jobId) {
  if (!jobId) return;
  try {
    selectJob(jobId);
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!res.ok) {
      const data = await res.json();
      alert("Resume failed: " + (data.error || "Unknown error"));
    }
    pollJobStatus(jobId);
    loadJobHistory();
  } catch (err) {
    console.error("Resume job error:", err);
    alert("Error resuming job: " + err.message);
  }
}

/**
 * Release media elements and playback locks
 */
function clearActiveJobMedia() {
  const video = document.getElementById("studio-video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
}

/**
 * Reset active job view and monitor back to clean idle state
 */
function resetActiveJobView() {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  activeJobId = null;
  activeJobSnapshot = null;
  activeJobFailedSegmentIds = [];

  const title = document.getElementById("active-job-title");
  if (title) title.textContent = "No Active Job";

  const badge = document.getElementById("active-job-badge");
  if (badge) {
    badge.className = "status-pill status-idle";
    badge.textContent = "Idle";
  }

  const sub = document.getElementById("active-job-sub");
  if (sub) sub.textContent = "Select a job from history or start a new dubbing job";

  const caption = document.getElementById("active-job-caption");
  if (caption) caption.style.display = "none";

  const controls = document.getElementById("monitor-controls");
  if (controls) controls.style.display = "none";

  const errBanner = document.getElementById("job-error-banner");
  if (errBanner) errBanner.style.display = "none";

  const playerSec = document.getElementById("media-player-section");
  if (playerSec) playerSec.style.display = "none";

  const timelineSec = document.getElementById("timeline-waveform-section");
  if (timelineSec) timelineSec.style.display = "none";

  const segCard = document.querySelector(".segment-editor-card");
  if (segCard) segCard.style.display = "none";

  const stepper = document.getElementById("stage-stepper");
  if (stepper) stepper.innerHTML = "";

  clearActiveJobMedia();
}

/**
 * Permanently delete a job and all associated files (source, output, cache)
 */
async function deleteJobDirectly(jobId) {
  if (!jobId) return;

  const confirmMsg =
    `Are you sure you want to permanently delete job "${jobId}"?\n\n` +
    `This will completely erase all data, including:\n` +
    `• Source video file\n` +
    `• Dubbed / target output video file\n` +
    `• All transcripts, translations, TTS chunks, alignments, and job files.`;

  if (!confirm(confirmMsg)) {
    return;
  }

  // If deleting the active job, immediately release media and video file locks
  if (activeJobId === jobId) {
    clearActiveJobMedia();
  }

  try {
    let res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, {
      method: "DELETE",
    });

    if (!res.ok && (res.status === 405 || res.status === 404)) {
      res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/delete`, {
        method: "POST",
      });
    }

    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      alert(`Delete failed: ${data.error || res.statusText || "Unknown error"}`);
      return;
    }

    if (activeJobId === jobId) {
      resetActiveJobView();
    }

    await loadJobHistory();
  } catch (err) {
    console.error("Delete job error:", err);
    alert("Error deleting job: " + err.message);
  }
}

/**
 * Extract segment IDs from pipeline error string (Phase 7.1.1)
 */
function extractSegmentIdsFromError(errorStr) {
  if (!errorStr) return [];
  const ids = new Set();
  const pattern1 = /\b([A-Za-z0-9_-]+)\s*\(([0-9.]+)\)/g;
  let match;
  while ((match = pattern1.exec(errorStr)) !== null) {
    ids.add(match[1]);
  }
  const pattern2 = /\b(?:for|segment|seg)[\s:]+([A-Za-z0-9_-]+)\b/gi;
  while ((match = pattern2.exec(errorStr)) !== null) {
    ids.add(match[1]);
  }
  const pattern3 = /\b(S\d{3,})\b/g;
  while ((match = pattern3.exec(errorStr)) !== null) {
    ids.add(match[1]);
  }
  return Array.from(ids);
}

/**
 * Linkify segment IDs in error banner text (Phase 7.1.1)
 */
function linkifySegmentErrorText(rawText) {
  if (!rawText) return "";
  let escaped = escapeHtml(rawText);
  return escaped.replace(/\b([A-Za-z0-9_-]+)\s*\(([0-9.]+)\)/g, (full, segId, conf) => {
    return `<a href="javascript:void(0)" class="err-seg-link" onclick="scrollToAndHighlightSegment('${segId}')" title="Scroll to and focus Segment #${segId}">${segId}(${conf})</a>`;
  });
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

