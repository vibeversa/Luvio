/**
 * Luvio Studio — Dubbing Studio UI controller
 *
 * Plain ES2018, no build step. Renders three views (dashboard, job detail,
 * settings) from the existing read-only job/segment/config endpoints, and
 * drives the same actions the CLI exposes: start, pause, resume, force-stage
 * re-run, cancel, delete, segment regenerate, alignment override, and
 * translation edit.
 */

const POLL_INTERVAL_MS = 2500;

/* The real pipeline stages, in runner order (app/domain/enums.py STAGE_ORDER).
   `legend` feeds the sidebar, `short` the stepper, `slug` the step-dot colours. */
const PIPELINE_STAGES = [
  { id: "SOURCE_READY", name: "Source Audio & Media", short: "Source", slug: "source", desc: "Validate video, extract audio track, detect voice" },
  { id: "TRANSCRIBED", name: "Speech-to-Text", short: "Transcribe", slug: "transcribe", desc: "Transcribe source audio with word timestamps" },
  { id: "SEGMENTED", name: "Segmentation & Context", short: "Segment", slug: "segment", desc: "Segment words and classify content context / vibe" },
  { id: "TRANSLATED", name: "Whole-Script Translation", short: "Translate", slug: "translate", desc: "Translate segments into the target language with context tone" },
  { id: "TTS_PARTIAL", name: "Speech Synthesis", short: "TTS", slug: "tts", desc: "Generate neural target-language voice chunks" },
  { id: "ALIGNED", name: "Audio Alignment", short: "Align", slug: "align", desc: "Transcribe target audio and align segment boundaries" },
  { id: "TIMED", name: "Timing & Collision Fitting", short: "Time", slug: "time", desc: "Detect overlong segments and fit durations per segment" },
  { id: "MIXED", name: "Audio Mixing & Ducking", short: "Mix", slug: "mix", desc: "Onset placement, vocal isolation, background ducking" },
  { id: "RENDERED", name: "Final Video Render", short: "Render", slug: "render", desc: "Stream-copy video and mux the final audio" },
  { id: "COMPLETED", name: "Completed", short: "Done", slug: "done", desc: "Verified final artifact ready" },
];

const STAGE_IDS = PIPELINE_STAGES.map((s) => s.id);

/* Voice profiles mirrored from app/voice.py (refreshed live from /api/voices).
   Each entry carries gender, style, description, and recommended use cases so
   the user can pick accurately across all 30 Gemini TTS voices + Auto mode. */
let VOICE_OPTIONS = [
  { id: "auto", label: "Auto Match", voice_name: "Auto", gender: "auto", style: "Multi-speaker", hint: "detects each speaker and assigns a distinct matching voice when 2+ people speak", description: "Detects each speaker automatically and assigns a distinct matching voice profile when 2 or more people speak.", recommended_for: "Interviews, podcasts, multi-speaker videos", is_auto: true, is_generic: true },
  { id: "fa-narrator-01", label: "Default Narrator", voice_name: "Kore", gender: "auto", style: "Auto gender", hint: "the default profile — warm and clear", description: "Default narrator profile — warm, clear, and adjusted to the detected speaker gender.", recommended_for: "Single-speaker narration & explainers", isDefault: true, is_default: true, is_generic: true },
  { id: "fa-male-01", label: "Male Narrator", voice_name: "Charon", gender: "male", style: "Charon · Warm", hint: "calm, clear Persian male narrator", description: "Tuned Persian male narrator based on Charon — calm, clear, and grounded.", recommended_for: "Tech explainers, tutorials, narration" },
  { id: "fa-female-01", label: "Female Narrator", voice_name: "Kore", gender: "female", style: "Kore · Calm", hint: "calm, soothing Persian female narrator", description: "Tuned Persian female narrator based on Kore — calm, soothing, and articulate.", recommended_for: "Education, narration, calm explainers" },
  { id: "charon", label: "Charon", voice_name: "Charon", gender: "male", style: "Informative", description: "Authoritative, calm, and informative male voice with steady pacing.", recommended_for: "Tech reviews, documentaries, explainers" },
  { id: "puck", label: "Puck", voice_name: "Puck", gender: "male", style: "Upbeat", description: "Friendly, lively, and expressive conversational male voice.", recommended_for: "Comedy, vlogs, casual tutorials" },
  { id: "fenrir", label: "Fenrir", voice_name: "Fenrir", gender: "male", style: "Excitable", description: "Deep, bold, and energetic male voice with strong presence.", recommended_for: "Documentaries, trailers, storytelling" },
  { id: "orus", label: "Orus", voice_name: "Orus", gender: "male", style: "Firm", description: "Firm, confident, and composed male voice with crisp articulation.", recommended_for: "Courses, business, technical guides" },
  { id: "enceladus", label: "Enceladus", voice_name: "Enceladus", gender: "male", style: "Breathy", description: "Soft, breathy, and intimate male voice with gentle delivery.", recommended_for: "Calm stories, reflective narration" },
  { id: "iapetus", label: "Iapetus", voice_name: "Iapetus", gender: "male", style: "Clear", description: "Clear, direct, and balanced male voice that cuts through cleanly.", recommended_for: "News, explainers, product demos" },
  { id: "umbriel", label: "Umbriel", voice_name: "Umbriel", gender: "male", style: "Easy-going", description: "Relaxed, easy-going, and natural male voice for everyday speech.", recommended_for: "Podcasts, interviews, vlogs" },
  { id: "algieba", label: "Algieba", voice_name: "Algieba", gender: "male", style: "Smooth", description: "Smooth, polished, and velvety male voice with effortless flow.", recommended_for: "Audiobooks, essays, narration" },
  { id: "algenib", label: "Algenib", voice_name: "Algenib", gender: "male", style: "Gravelly", description: "Textured, gravelly, and mature male voice with distinct character.", recommended_for: "Character dialogue, dramatic narration" },
  { id: "rasalgethi", label: "Rasalgethi", voice_name: "Rasalgethi", gender: "male", style: "Informative", description: "Measured, informative, and articulate male voice for complex topics.", recommended_for: "Science, lectures, deep dives" },
  { id: "alnilam", label: "Alnilam", voice_name: "Alnilam", gender: "male", style: "Firm", description: "Steady, firm, and decisive male voice with clear authority.", recommended_for: "Announcements, briefings, tutorials" },
  { id: "schedar", label: "Schedar", voice_name: "Schedar", gender: "male", style: "Even", description: "Even-toned, neutral, and dependable male voice without heavy inflection.", recommended_for: "Documentation, e-learning, neutral dubs" },
  { id: "achird", label: "Achird", voice_name: "Achird", gender: "male", style: "Friendly", description: "Warm, approachable, and friendly male voice.", recommended_for: "How-to videos, community content" },
  { id: "zubenelgenubi", label: "Zubenelgenubi", voice_name: "Zubenelgenubi", gender: "male", style: "Casual", description: "Laid-back, casual, and conversational male voice.", recommended_for: "Reaction videos, informal chats" },
  { id: "sadachbia", label: "Sadachbia", voice_name: "Sadachbia", gender: "male", style: "Lively", description: "Lively, animated, and engaging male voice with crisp energy.", recommended_for: "Entertainment, gaming, upbeat explainers" },
  { id: "sadaltager", label: "Sadaltager", voice_name: "Sadaltager", gender: "male", style: "Knowledgeable", description: "Thoughtful, knowledgeable, and reassuring male educator voice.", recommended_for: "Courses, analysis, mentorship" },
  { id: "kore", label: "Kore", voice_name: "Kore", gender: "female", style: "Firm", description: "Firm, smooth, and soothing female voice with natural warmth.", recommended_for: "Courses, narration, calm explainers" },
  { id: "aoede", label: "Aoede", voice_name: "Aoede", gender: "female", style: "Breezy", description: "Bright, breezy, and articulate female voice with natural clarity.", recommended_for: "Lifestyle, tech reviews, vlogs" },
  { id: "zephyr", label: "Zephyr", voice_name: "Zephyr", gender: "female", style: "Bright", description: "Bright, light, and energetic female voice.", recommended_for: "Intros, marketing, upbeat tutorials" },
  { id: "leda", label: "Leda", voice_name: "Leda", gender: "female", style: "Youthful", description: "Youthful, fresh, and lively female voice.", recommended_for: "Stories, social shorts, dialogue" },
  { id: "callirrhoe", label: "Callirrhoe", voice_name: "Callirrhoe", gender: "female", style: "Easy-going", description: "Relaxed, easy-going, and natural female voice.", recommended_for: "Podcasts, interviews, casual explainers" },
  { id: "autonoe", label: "Autonoe", voice_name: "Autonoe", gender: "female", style: "Bright", description: "Crisp, bright, and confident female voice with clear diction.", recommended_for: "Presentations, demos, tutorials" },
  { id: "despina", label: "Despina", voice_name: "Despina", gender: "female", style: "Smooth", description: "Smooth, gentle, and pleasant female voice with calm rhythm.", recommended_for: "Audiobooks, essays, storytelling" },
  { id: "erinome", label: "Erinome", voice_name: "Erinome", gender: "female", style: "Clear", description: "Clear, focused, and poised female voice.", recommended_for: "E-learning, news, technical topics" },
  { id: "laomedeia", label: "Laomedeia", voice_name: "Laomedeia", gender: "female", style: "Upbeat", description: "Upbeat, cheerful, and expressive female voice.", recommended_for: "Entertainment, comedy, shorts" },
  { id: "achernar", label: "Achernar", voice_name: "Achernar", gender: "female", style: "Soft", description: "Soft, delicate, and soothing female voice.", recommended_for: "Calm narration, stories, wellness" },
  { id: "gacrux", label: "Gacrux", voice_name: "Gacrux", gender: "female", style: "Mature", description: "Mature, dignified, and steady female voice with gravitas.", recommended_for: "Documentaries, history, commentary" },
  { id: "pulcherrima", label: "Pulcherrima", voice_name: "Pulcherrima", gender: "female", style: "Forward", description: "Direct, forward, and expressive female voice.", recommended_for: "Talk shows, interviews, lively dialogue" },
  { id: "vindemiatrix", label: "Vindemiatrix", voice_name: "Vindemiatrix", gender: "female", style: "Gentle", description: "Gentle, empathetic, and calm female voice.", recommended_for: "Guided videos, warm narration" },
  { id: "sulafat", label: "Sulafat", voice_name: "Sulafat", gender: "female", style: "Warm", description: "Warm, rich, and welcoming female voice.", recommended_for: "Hosts, explainers, storytelling" },
];

let voiceFilter = "all";
let cfgVoiceFilter = "all";
let rerunVoiceFilter = "all";
let jobVoiceSearch = "";
let rerunVoiceSearch = "";
let cfgVoiceSearch = "";

/** Mirrors GENERIC_VOICE_REQUESTS in app/voice.py: requests that carry no
    specific voice choice, so the pipeline may resolve them from the detected
    speaker gender (or per-speaker detection in auto mode). */
const GENERIC_VOICE_REQUESTS = new Set([
  "", "auto", "default", "narrator", "fa-narrator-01", "male", "female",
]);

function voiceGenderLabel(gender) {
  if (gender === "male") return "Male";
  if (gender === "female") return "Female";
  return "Auto";
}

/** The one place the voice caption is produced — always from the live selection. */
function voiceCaption(voiceId) {
  const v = VOICE_OPTIONS.find((o) => o.id === voiceId);
  if (!v) return "";
  const desc = v.description || v.hint || "";
  if (v.is_auto || v.id === "auto") {
    return `${v.label} — ${desc} Best for: ${v.recommended_for || "multi-speaker videos"}.`;
  }
  const suffix = GENERIC_VOICE_REQUESTS.has(v.id)
    ? " Adjusted to the detected speaker gender."
    : "";
  const bestFor = v.recommended_for ? ` Best for: ${v.recommended_for}.` : "";
  return `${v.label} (${voiceGenderLabel(v.gender)}${v.style ? " · " + v.style : ""}) — ${desc}${bestFor}${suffix}`;
}

function renderVoiceDetailHtml(voiceId) {
  const v = VOICE_OPTIONS.find((o) => o.id === voiceId);
  if (!v) return "";
  const desc = v.description || v.hint || "";
  const badgeClass = v.gender === "male" ? "is-male" : v.gender === "female" ? "is-female" : "is-auto";
  const bestFor = v.recommended_for
    ? `<span class="voice-note-meta">Best for: ${escapeHtml(v.recommended_for)}</span>`
    : "";
  const autoNote = v.is_auto || v.id === "auto"
    ? `<span class="voice-note-auto">Multi-speaker aware: each detected character gets a distinct voice profile.</span>`
    : "";
  return (
    `<div class="voice-note-head">` +
    `<strong>${escapeHtml(v.label)}</strong>` +
    `<span class="voice-badge ${badgeClass}">${escapeHtml(voiceGenderLabel(v.gender))}</span>` +
    (v.style ? `<span class="voice-badge is-style">${escapeHtml(v.style)}</span>` : "") +
    (v.id !== v.label.toLowerCase() ? `<code class="voice-note-id">${escapeHtml(v.id)}</code>` : "") +
    `</div>` +
    `<div class="voice-note-desc">${escapeHtml(desc)}</div>` +
    (bestFor || autoNote ? `<div class="voice-note-foot">${bestFor}${autoNote}</div>` : "")
  );
}

const LANGUAGE_OPTIONS = [
  { id: "auto", label: "Auto Detect", native: "", keywords: "detect automatic" },
  { id: "en", label: "English", native: "English", keywords: "us uk" },
  { id: "fa", label: "Persian / Farsi", native: "فارسی", keywords: "iran farsi persian" },
  { id: "es", label: "Spanish", native: "Español", keywords: "espanol spain latam" },
  { id: "fr", label: "French", native: "Français", keywords: "francais france" },
  { id: "de", label: "German", native: "Deutsch", keywords: "germany" },
  { id: "ar", label: "Arabic", native: "العربية", keywords: "arab" },
  { id: "ru", label: "Russian", native: "Русский", keywords: "russia" },
  { id: "tr", label: "Turkish", native: "Türkçe", keywords: "turkiye turkey" },
  { id: "zh", label: "Chinese (Simplified)", native: "中文", keywords: "mandarin china cn hans" },
  { id: "zh-TW", label: "Chinese (Traditional)", native: "繁體中文", keywords: "taiwan hong kong hant" },
  { id: "ja", label: "Japanese", native: "日本語", keywords: "japan" },
  { id: "ko", label: "Korean", native: "한국어", keywords: "korea" },
  { id: "it", label: "Italian", native: "Italiano", keywords: "italy" },
  { id: "pt", label: "Portuguese", native: "Português", keywords: "brazil portugal" },
  { id: "hi", label: "Hindi", native: "हिन्दी", keywords: "india" },
  { id: "bn", label: "Bengali", native: "বাংলা", keywords: "bangla bangladesh" },
  { id: "ur", label: "Urdu", native: "اردو", keywords: "pakistan" },
  { id: "nl", label: "Dutch", native: "Nederlands", keywords: "netherlands holland" },
  { id: "pl", label: "Polish", native: "Polski", keywords: "poland" },
  { id: "uk", label: "Ukrainian", native: "Українська", keywords: "ukraine" },
  { id: "vi", label: "Vietnamese", native: "Tiếng Việt", keywords: "vietnam" },
  { id: "th", label: "Thai", native: "ไทย", keywords: "thailand" },
  { id: "id", label: "Indonesian", native: "Bahasa Indonesia", keywords: "indonesia" },
  { id: "ms", label: "Malay", native: "Bahasa Melayu", keywords: "malaysia" },
  { id: "fil", label: "Filipino / Tagalog", native: "Filipino", keywords: "philippines tagalog" },
  { id: "sv", label: "Swedish", native: "Svenska", keywords: "sweden" },
  { id: "no", label: "Norwegian", native: "Norsk", keywords: "norway" },
  { id: "da", label: "Danish", native: "Dansk", keywords: "denmark" },
  { id: "fi", label: "Finnish", native: "Suomi", keywords: "finland" },
  { id: "el", label: "Greek", native: "Ελληνικά", keywords: "greece" },
  { id: "he", label: "Hebrew", native: "עברית", keywords: "israel" },
  { id: "cs", label: "Czech", native: "Čeština", keywords: "czechia" },
  { id: "ro", label: "Romanian", native: "Română", keywords: "romania" },
  { id: "hu", label: "Hungarian", native: "Magyar", keywords: "hungary" },
  { id: "sk", label: "Slovak", native: "Slovenčina", keywords: "slovakia" },
  { id: "bg", label: "Bulgarian", native: "Български", keywords: "bulgaria" },
  { id: "hr", label: "Croatian", native: "Hrvatski", keywords: "croatia" },
  { id: "sr", label: "Serbian", native: "Српски", keywords: "serbia" },
  { id: "ca", label: "Catalan", native: "Català", keywords: "catalonia" },
  { id: "az", label: "Azerbaijani", native: "Azərbaycan", keywords: "azerbaijan azeri" },
  { id: "ka", label: "Georgian", native: "ქართული", keywords: "georgia" },
  { id: "hy", label: "Armenian", native: "Հայերեն", keywords: "armenia" },
  { id: "ta", label: "Tamil", native: "தமிழ்", keywords: "india sri lanka" },
  { id: "te", label: "Telugu", native: "తెలుగు", keywords: "india" },
  { id: "mr", label: "Marathi", native: "मराठी", keywords: "india" },
  { id: "pa", label: "Punjabi", native: "ਪੰਜਾਬੀ", keywords: "india pakistan" },
  { id: "sw", label: "Swahili", native: "Kiswahili", keywords: "africa" },
];

const CONTEXT_OPTIONS = ["auto", "tech", "course", "comedy", "documentary", "story", "vlog"];
const GENDER_OPTIONS = ["auto", "male", "female"];
const VOCAL_OPTIONS = ["auto", "demucs", "none"];
const STRATEGY_OPTIONS = ["balanced", "quality", "throughput"];

/* Mirrors app/config.py AppConfig defaults, used when /api/config is unreachable. */
const CLI_DEFAULTS = {
  defaults: { source_language: "en", target_language: "fa", default_voice: "fa-narrator-01", gender: "auto", context: "auto" },
  media: { bed_db: -28.0, dialogue_db: 4.0, vocal_removal: "auto", mute_speech: false },
};

/* ---------------------------------------------------------------- state -- */
let currentView = "dashboard";
let activeJobId = null;
let activeEventSource = null;
let pollTimer = null;
let currentTrack = "final";
let waveformInstance = null;
let timelineInstance = null;
let currentSegments = [];
let currentJob = null;
let allJobs = [];
let jobListFilter = "all"; // all | active | completed | failed | paused
let jobListSearch = "";
let jobListSort = "recent"; // recent | name | duration
let openCardMenuId = null;

let filterFlaggedOnly = false;
let expandAllState = false;
let expandedSegmentIds = new Set();
let activeJobFailedSegmentIds = [];
let serverReachable = true;
let liveMode = "idle"; // idle | sse | polling | offline
let settingsCache = null;
let selectedVoice = "fa-narrator-01";
let rerunJob = null;
let rerunVoice = "fa-narrator-01";
let rerunBaseline = null;
let rerunPreviewTimer = null;
let thumbObserver = null;
let downloadTimer = null;
let downloadSeconds = 0;
let isDownloading = false;
let downloadJobId = null;

/* --------------------------------------------------------------- helpers -- */
const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function icon(paths, extraClass = "") {
  return `<svg class="${extraClass}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`;
}

const ICONS = {
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"></rect><rect x="14" y="3" width="7" height="7" rx="1.5"></rect><rect x="3" y="14" width="7" height="7" rx="1.5"></rect><rect x="14" y="14" width="7" height="7" rx="1.5"></rect>',
  checkCircle: '<circle cx="12" cy="12" r="9"></circle><path d="M8.5 12.5l2.5 2.5 4.5-5"></path>',
  spinner: '<path d="M21 12a9 9 0 1 1-6.22-8.56"></path>',
  alert: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><path d="M12 9v4M12 17h.01"></path>',
  pause: '<circle cx="12" cy="12" r="9"></circle><path d="M10 9v6M14 9v6"></path>',
  x: '<circle cx="12" cy="12" r="9"></circle><path d="M15 9l-6 6M9 9l6 6"></path>',
  clock: '<circle cx="12" cy="12" r="9"></circle><path d="M12 7v5l3 2"></path>',
  film: '<rect x="2" y="4" width="20" height="16" rx="2"></rect><path d="M7 4v16M17 4v16M2 9h5M2 15h5M17 9h5M17 15h5"></path>',
  languages: '<path d="m5 8 6 6"></path><path d="m4 14 6-6 2-3"></path><path d="M2 5h12"></path><path d="M7 2h1"></path><path d="m22 22-5-10-5 10"></path><path d="M14 18h6"></path>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"></path>',
  mic: '<rect x="9" y="2" width="6" height="12" rx="3"></rect><path d="M5 11a7 7 0 0 0 14 0M12 18v4M8 22h8"></path>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"></path>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>',
  trash: '<polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>',
  play: '<polygon points="6 4 20 12 6 20 6 4"></polygon>',
  chevron: '<path d="M9 18l6-6-6-6"></path>',
  zap: '<path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"></path>',
  rotate: '<path d="M1 4v6h6M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path>',
  bolt: '<path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"></path>',
  more: '<circle cx="12" cy="5" r="1.5"></circle><circle cx="12" cy="12" r="1.5"></circle><circle cx="12" cy="19" r="1.5"></circle>',
};

/**
 * Normalise a job payload into one of the UI states.
 *
 * A manifest's `status` holds the *last completed stage*, not a lifecycle
 * word, so a job that is neither running nor finished but has progress is
 * "stopped" — resumable, and distinct from a job that never started.
 */
function jobState(job) {
  if (!job) return "pending";
  if (job.status === "COMPLETED") return "completed";
  if (job.status === "FAILED") return "failed";
  if (job.status === "PAUSED") return "paused";
  if (job.status === "CANCELLED") return "cancelled";
  if (job.status === "DOWNLOADING") return "running";
  if (job.is_running) return "running";
  if ((job.completed_stages || []).length > 0) return "stopped";
  return "pending";
}

const STATE_LABEL = {
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  paused: "Paused",
  stopped: "Stopped",
  cancelled: "Cancelled",
  pending: "Not started",
};

const STATE_ICON = {
  running: `<svg class="status-icon si-running" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">${ICONS.spinner}</svg>`,
  completed: `<svg class="status-icon si-completed" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.checkCircle}</svg>`,
  failed: `<svg class="status-icon si-failed" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.alert}</svg>`,
  paused: `<svg class="status-icon si-paused" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.pause}</svg>`,
  stopped: `<svg class="status-icon si-paused" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.pause}</svg>`,
  cancelled: `<svg class="status-icon si-cancelled" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.x}</svg>`,
  pending: `<svg class="status-icon si-pending" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${ICONS.clock}</svg>`,
};

function relativeTime(epochSeconds) {
  if (!epochSeconds) return "—";
  const deltaS = Math.floor(Date.now() / 1000 - epochSeconds);
  if (deltaS < 45) return "just now";
  if (deltaS < 3600) return `${Math.round(deltaS / 60)}m ago`;
  if (deltaS < 86400) return `${Math.round(deltaS / 3600)}h ago`;
  if (deltaS < 2592000) return `${Math.round(deltaS / 86400)}d ago`;
  return new Date(epochSeconds * 1000).toLocaleDateString();
}

function humanDuration(ms) {
  if (!ms) return "—";
  const totalS = ms / 1000;
  if (totalS < 60) return `${totalS.toFixed(1)}s`;
  const m = Math.floor(totalS / 60);
  const s = Math.round(totalS % 60);
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

function formatDurationBadge(ms) {
  if (!ms || ms <= 0) return "";
  const totalS = Math.round(ms / 1000);
  const h = Math.floor(totalS / 3600);
  const m = Math.floor((totalS % 3600) / 60);
  const s = totalS % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function displayJobTitle(raw) {
  const s = String(raw || "").trim();
  if (!s) return "Untitled";
  return s.replace(/_+/g, " ").replace(/\s+/g, " ").trim() || s;
}

function shortLangCode(code) {
  if (!code || code === "auto") return "AUTO";
  return String(code).split(/[-_]/)[0].toUpperCase();
}

function compactVoiceLabel(voice) {
  if (!voice) return { text: "", title: "" };
  const raw = String(voice).trim();
  const autoMatch = raw.match(/^Auto\s*\(([^)]+)\)$/i);
  if (autoMatch) {
    const names = autoMatch[1].split(",").map((s) => s.trim()).filter(Boolean);
    if (names.length > 2) {
      return { text: `Auto (${names[0]} +${names.length - 1})`, title: raw };
    }
    if (names.length === 1) {
      return { text: `Auto · ${names[0]}`, title: raw };
    }
  }
  return { text: raw, title: raw };
}

function basename(p) {
  return p ? String(p).split(/[\\/]/).pop() : "—";
}

/** Mirror of app.studio.application.sanitize_job_id for the job title field. */
function sanitizeJobName(raw) {
  let name = String(raw || "").split(/[\\/]/).pop().trim();
  name = name.replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_").replace(/^[.\s]+|[.\s]+$/g, "");
  name = name.replace(/\s+/g, "_");
  if (name.length > 96) name = name.slice(0, 96).replace(/[._]+$/, "");
  return name;
}

function languageName(code) {
  if (!code || code === "auto") return "Auto";
  const found = LANGUAGE_OPTIONS.find((l) => l.id === code);
  return found ? found.label : code.toUpperCase();
}

/** Extract a structured [ERROR_CODE] prefix from the real exception string. */
function parseError(raw) {
  const text = String(raw || "").trim();
  const m = text.match(/^\[([A-Z0-9_]+)\]\s*([\s\S]*)$/);
  if (m) return { code: m[1], message: m[2] || text };
  return { code: null, message: text };
}

/** Pull segment ids mentioned in a failure message, using the existing patterns. */
function extractSegmentIdsFromError(errorStr) {
  if (!errorStr) return [];
  const ids = new Set();
  let match;
  const p1 = /\b([A-Za-z0-9_-]+)\s*\(([0-9.]+)\)/g;
  while ((match = p1.exec(errorStr)) !== null) ids.add(match[1]);
  const p2 = /\b(?:for|segment|seg)[\s:]+([A-Za-z0-9_-]+)\b/gi;
  while ((match = p2.exec(errorStr)) !== null) ids.add(match[1]);
  const p3 = /\b(S\d{3,})\b/g;
  while ((match = p3.exec(errorStr)) !== null) ids.add(match[1]);
  return Array.from(ids);
}

function linkifySegmentErrorText(rawText) {
  let escaped = escapeHtml(rawText);
  return escaped.replace(/\b([A-Za-z0-9_-]+)\s*\(([0-9.]+)\)/g, (_full, segId) =>
    `<a href="#" class="err-seg-link" data-seg-link="${escapeHtml(segId)}">${escapeHtml(segId)}</a>`);
}

/** Which stages are done / current / failed for a given job. */
function stageProgress(job) {
  const done = new Set((job && job.completed_stages) || []);
  const skipped = new Set((job && job.skipped_stages) || []);
  const failedStage = job && job.failed_stage;
  const state = jobState(job);
  const activeIds = STAGE_IDS.filter((id) => !skipped.has(id));
  const currentId = activeIds.find((id) => !done.has(id)) || null;
  const doneCount = activeIds.filter((id) => done.has(id)).length;
  const total = activeIds.length || STAGE_IDS.length;
  return {
    done,
    skipped,
    failedStage,
    currentId,
    state,
    doneCount,
    percent: Math.round((doneCount / total) * 100),
  };
}

function toast(message, kind = "success") {
  const el = $("toast");
  if (!el) return;
  el.className = `toast is-${kind}`;
  el.innerHTML = `${icon(kind === "error" ? ICONS.alert : ICONS.checkCircle)}<span>${escapeHtml(message)}</span>`;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, kind === "error" ? 6000 : 3200);
}

/* ------------------------------------------------------------------ drawer -- */
function setDrawerOpen(open) {
  const shell = document.querySelector(".app-shell");
  const menuBtn = $("btn-menu");
  if (!shell) return;
  const shouldOpen = Boolean(open) && window.innerWidth <= 900;
  shell.classList.toggle("drawer-open", shouldOpen);
  if (menuBtn) menuBtn.setAttribute("aria-expanded", shouldOpen ? "true" : "false");
  const scroller = document.querySelector(".content-scroll");
  if (scroller) scroller.style.overflowY = shouldOpen ? "hidden" : "";
}

/* ----------------------------------------------------------- settings bar -- */
let settingsDirty = false;
function setSettingsDirty(dirty) {
  settingsDirty = Boolean(dirty);
  const bar = $("settings-save-bar");
  const dot = $("settings-dirty-dot");
  const label = $("settings-dirty-label");
  if (bar) bar.classList.toggle("is-dirty", settingsDirty);
  if (dot) dot.hidden = !settingsDirty;
  if (label) label.textContent = settingsDirty ? "Unsaved changes" : "All changes saved";
}

function initSettingsScrollspy() {
  const view = $("view-settings");
  const nav = $("settings-nav");
  if (!view || !nav) return;
  const links = Array.from(nav.querySelectorAll('a[href^="#"]'));
  const sections = links
    .map((a) => document.querySelector(a.getAttribute("href")))
    .filter(Boolean);
  const scroller = document.querySelector(".content-scroll") || window;
  const setActive = (id) => {
    links.forEach((a) => a.classList.toggle("is-active", a.getAttribute("href") === `#${id}`));
  };
  links.forEach((a) => {
    a.addEventListener("click", (e) => {
      const target = document.querySelector(a.getAttribute("href"));
      if (!target) return;
      e.preventDefault();
      target.scrollIntoView({ behavior: "smooth", block: "start" });
      setActive(target.id);
    });
  });
  if ("IntersectionObserver" in window && sections.length) {
    const visible = new Map();
    const obs = new IntersectionObserver(
      (entries) => {
        if (view.hidden) return;
        entries.forEach((en) => visible.set(en.target.id, en.intersectionRatio));
        let bestId = null;
        let bestRatio = 0;
        sections.forEach((sec) => {
          const r = visible.get(sec.id) || 0;
          if (r > bestRatio) { bestRatio = r; bestId = sec.id; }
        });
        if (bestId) setActive(bestId);
      },
      { root: scroller === window ? null : scroller, rootMargin: "-10% 0px -65% 0px", threshold: [0, 0.2, 0.5] }
    );
    sections.forEach((sec) => obs.observe(sec));
  }
}

/* ------------------------------------------------------------------ view -- */
function setView(name) {
  currentView = name;
  setDrawerOpen(false);
  ["dashboard", "job", "settings", "guide"].forEach((v) => {
    const el = $(`view-${v}`);
    if (el) el.hidden = v !== name;
  });
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.view === (name === "job" ? "dashboard" : name));
  });
  renderSidebarJobs();

  const headings = {
    dashboard: ["Dashboard", "Manage the local dubbing pipeline from source to final render"],
    job: ["Dubbing Job", "Live pipeline state, segment timing and recovery actions"],
    settings: ["Settings", "Models, media limits and pipeline defaults"],
    guide: ["User Guide", "Everything you need to dub a video, review the result, and manage your projects"],
  };
  const [title, sub] = headings[name] || headings.dashboard;
  $("page-title").textContent = title;
  $("page-subtitle").textContent = sub;
}

function setLive(mode) {
  liveMode = mode;
  const pill = $("live-pill");
  const label = $("live-label");
  if (!pill) return;
  pill.classList.remove("is-offline", "is-polling", "is-pulsing");
  if (mode === "offline") {
    pill.classList.add("is-offline");
    label.textContent = "offline";
  } else if (mode === "polling") {
    pill.classList.add("is-polling", "is-pulsing");
    label.textContent = "polling";
  } else {
    pill.classList.add("is-pulsing");
    label.textContent = "live";
  }
  $("system-state").textContent = mode === "offline" ? "unreachable" : "ready";
}

/* ------------------------------------------------------------- theme ----- */
const THEME_STORAGE_KEY = "luvio-theme";

function currentTheme() {
  const attr = document.documentElement && document.documentElement.dataset.theme;
  if (attr === "light" || attr === "dark") return attr;
  try {
    const stored = localStorage.getItem(THEME_STORAGE_KEY);
    if (stored === "light" || stored === "dark") return stored;
  } catch (e) {}
  return "dark";
}

function applyTheme(theme, persist = true) {
  const next = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch (e) {}
  }
  const btn = $("btn-theme-toggle");
  if (btn) {
    const isLight = next === "light";
    const label = isLight ? "Switch to dark theme" : "Switch to light theme";
    btn.title = label;
    btn.setAttribute("aria-label", label);
    btn.setAttribute("aria-pressed", String(isLight));
  }
  if (typeof waveformInstance !== "undefined" && waveformInstance && typeof waveformInstance.render === "function") {
    waveformInstance.render();
  }
}

function toggleTheme() {
  applyTheme(currentTheme() === "light" ? "dark" : "light", true);
}

/* -------------------------------------------------------------- boot ----- */
document.addEventListener("DOMContentLoaded", () => {
  applyTheme(currentTheme(), false);
  buildLanguageSelects();
  buildVoicePills();
  bindEvents();
  initVisualizers();
  initPlayerControls();
  setView(window.location.hash === "#guide" ? "guide" : "dashboard");
  loadSettings().finally(() => {
    applySettingsToJobForm();
    loadJobList();
  });
});

function sidebarJobMeta(job) {
  const p = stageProgress(job);
  const state = p.state;
  if (state === "completed") {
    return { text: "Completed", cls: "is-green" };
  }
  if (state === "failed") {
    const stage = PIPELINE_STAGES.find((s) => s.id === job.failed_stage);
    return { text: stage ? `Failed · ${stage.short}` : "Failed", cls: "is-red" };
  }
  if (state === "paused") {
    const stage = PIPELINE_STAGES.find((s) => s.id === p.currentId);
    return { text: stage ? `Paused · ${stage.short}` : "Paused", cls: "is-amber" };
  }
  if (state === "stopped") {
    const stage = PIPELINE_STAGES.find((s) => s.id === p.currentId);
    return { text: `${p.percent}% · ${stage ? stage.short : "Stopped"}`, cls: "is-amber" };
  }
  if (state === "running") {
    const stage = PIPELINE_STAGES.find((s) => s.id === p.currentId);
    return { text: `${p.percent}% · ${stage ? stage.short : "Starting"}`, cls: "is-amber" };
  }
  if (state === "cancelled") {
    return { text: "Cancelled", cls: "is-muted" };
  }
  return { text: "Not started", cls: "is-muted" };
}

function renderSidebarJobs() {
  const wrap = $("sidebar-jobs");
  const metaEl = $("sidebar-jobs-meta");
  if (!wrap) return;

  if (metaEl) {
    let runningCount = 0;
    let failedCount = 0;
    allJobs.forEach((j) => {
      const s = jobState(j);
      if (s === "running") runningCount++;
      else if (s === "failed") failedCount++;
    });
    metaEl.className = "sidebar-section-meta";
    if (runningCount > 0) {
      metaEl.textContent = `${runningCount} active`;
      metaEl.classList.add("is-amber");
    } else if (failedCount > 0) {
      metaEl.textContent = `${failedCount} failed`;
      metaEl.classList.add("is-red");
    } else {
      metaEl.textContent = "";
    }
  }

  if (!allJobs.length) {
    wrap.innerHTML = `<div class="sidebar-jobs-empty">No jobs yet</div>`;
    return;
  }

  wrap.innerHTML = allJobs.slice(0, 20).map((job) => {
    const state = jobState(job);
    const rawTitle = job.job_id || basename(job.input_path);
    const title = displayJobTitle(rawTitle);
    const meta = sidebarJobMeta(job);
    const isActive = currentView === "job" && job.job_id === activeJobId;
    return `
      <button type="button" class="sidebar-job-item${isActive ? " is-active" : ""}"
              data-sidebar-job="${escapeHtml(job.job_id)}"
              role="listitem"
              title="${escapeHtml(rawTitle)} — ${escapeHtml(meta.text)}">
        <span class="sidebar-job-icon">${STATE_ICON[state] || STATE_ICON.pending}</span>
        <span class="sidebar-job-body">
          <span class="sidebar-job-title">${escapeHtml(title)}</span>
          <span class="sidebar-job-sub ${meta.cls}">${escapeHtml(meta.text)}</span>
        </span>
      </button>`;
  }).join("");

  wrap.querySelectorAll("[data-sidebar-job]").forEach((btn) => {
    btn.addEventListener("click", () => selectJob(btn.dataset.sidebarJob));
  });
}

const LANGUAGE_SELECT_IDS = [
  "source-lang-select",
  "cfg-source-lang",
  "cfg-target-lang",
  "target-lang-select",
  "rerun-source-lang",
  "rerun-target-lang",
];

function findLanguageOption(langId) {
  return LANGUAGE_OPTIONS.find((l) => l.id === langId) || null;
}

function formatLanguageButtonHtml(langId) {
  const opt = findLanguageOption(langId);
  if (!opt) {
    return `<span class="lang-picker-value">${escapeHtml(langId || "Select language")}</span>`;
  }
  const codeHtml = opt.id !== "auto" ? `<span class="lang-picker-code">${escapeHtml(opt.id)}</span>` : "";
  return (
    `<span class="lang-picker-value">` +
    `<span>${escapeHtml(opt.label)}</span>` +
    codeHtml +
    `</span>`
  );
}

function closeAllLanguagePickers(exceptPicker = null) {
  document.querySelectorAll(".lang-picker.is-open").forEach((picker) => {
    if (picker === exceptPicker) return;
    picker.classList.remove("is-open");
    const trigger = picker.querySelector(".lang-picker-trigger");
    const panel = picker.querySelector(".lang-picker-panel");
    if (trigger) trigger.setAttribute("aria-expanded", "false");
    if (panel) panel.hidden = true;
  });
}

function syncLanguagePicker(elOrId) {
  const select = typeof elOrId === "string" ? $(elOrId) : elOrId;
  if (!select || !select._langPicker) return;
  const { triggerLabel, renderOptions } = select._langPicker;
  if (triggerLabel) triggerLabel.innerHTML = formatLanguageButtonHtml(select.value);
  if (renderOptions) renderOptions();
}

function syncAllLanguagePickers() {
  LANGUAGE_SELECT_IDS.forEach((id) => syncLanguagePicker(id));
}

function enhanceLanguageSelect(select) {
  if (!select || select._langPicker || !select.parentNode || typeof document.createElement !== "function") {
    return;
  }

  const picker = document.createElement("div");
  picker.className = "lang-picker";

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "lang-picker-trigger";
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");

  const triggerLabel = document.createElement("span");
  triggerLabel.className = "lang-picker-value";
  trigger.appendChild(triggerLabel);

  const chevronWrap = document.createElement("span");
  chevronWrap.innerHTML =
    `<svg class="lang-picker-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"></polyline></svg>`;
  if (chevronWrap.firstChild) trigger.appendChild(chevronWrap.firstChild);

  const panel = document.createElement("div");
  panel.className = "lang-picker-panel";
  panel.hidden = true;

  const search = document.createElement("input");
  search.type = "search";
  search.className = "input lang-picker-search";
  search.placeholder = "Search language or code…";
  search.autocomplete = "off";
  search.setAttribute("aria-label", "Search language");

  const list = document.createElement("div");
  list.className = "lang-picker-list";
  list.setAttribute("role", "listbox");

  const empty = document.createElement("div");
  empty.className = "lang-picker-empty";
  empty.textContent = "No languages match your search.";
  empty.hidden = true;

  panel.appendChild(search);
  panel.appendChild(list);
  panel.appendChild(empty);
  picker.appendChild(trigger);
  picker.appendChild(panel);

  select.classList.add("lang-select-native");
  select.setAttribute("tabindex", "-1");
  select.setAttribute("aria-hidden", "true");
  select.parentNode.insertBefore(picker, select.nextSibling);

  let activeIdx = -1;

  function filteredLanguages() {
    const q = search.value.trim().toLowerCase();
    if (!q) return LANGUAGE_OPTIONS;
    return LANGUAGE_OPTIONS.filter((l) => {
      const hay = `${l.id} ${l.label} ${l.native || ""} ${l.keywords || ""}`.toLowerCase();
      return hay.includes(q);
    });
  }

  function renderOptions() {
    const matches = filteredLanguages();
    list.innerHTML = "";
    empty.hidden = matches.length > 0;
    if (activeIdx >= matches.length) activeIdx = matches.length - 1;

    matches.forEach((l, idx) => {
      const optBtn = document.createElement("button");
      optBtn.type = "button";
      optBtn.className = "lang-picker-option";
      optBtn.setAttribute("role", "option");
      const isSelected = select.value === l.id;
      if (isSelected) optBtn.classList.add("is-selected");
      if (idx === activeIdx) optBtn.classList.add("is-active");
      optBtn.setAttribute("aria-selected", String(isSelected));

      const nativeHtml = l.native && l.native !== l.label
        ? `<span class="lang-picker-native">${escapeHtml(l.native)}</span>`
        : "";
      const codeHtml = l.id !== "auto"
        ? `<span class="lang-picker-code">${escapeHtml(l.id)}</span>`
        : "";
      optBtn.innerHTML =
        `<span class="lang-picker-option-main"><span>${escapeHtml(l.label)}</span>${nativeHtml}</span>` +
        codeHtml;

      optBtn.addEventListener("click", () => {
        choose(l.id);
      });
      list.appendChild(optBtn);
    });
  }

  function openPicker() {
    closeAllLanguagePickers(picker);
    picker.classList.add("is-open");
    trigger.setAttribute("aria-expanded", "true");
    panel.hidden = false;
    search.value = "";
    activeIdx = -1;
    renderOptions();
    setTimeout(() => {
      search.focus();
      const sel = list.querySelector(".is-selected");
      if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: "nearest" });
    }, 0);
  }

  function closePicker(returnFocus = false) {
    picker.classList.remove("is-open");
    trigger.setAttribute("aria-expanded", "false");
    panel.hidden = true;
    if (returnFocus) trigger.focus();
  }

  function choose(langId) {
    const changed = select.value !== langId;
    select.value = langId;
    triggerLabel.innerHTML = formatLanguageButtonHtml(langId);
    closePicker(true);
    if (changed) {
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  trigger.addEventListener("click", () => {
    if (panel.hidden) openPicker();
    else closePicker(false);
  });

  search.addEventListener("input", () => {
    activeIdx = 0;
    renderOptions();
  });

  search.addEventListener("keydown", (e) => {
    const matches = filteredLanguages();
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (matches.length) {
        activeIdx = Math.min(matches.length - 1, activeIdx + 1);
        renderOptions();
        const activeEl = list.querySelector(".is-active");
        if (activeEl && activeEl.scrollIntoView) activeEl.scrollIntoView({ block: "nearest" });
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (matches.length) {
        activeIdx = Math.max(0, activeIdx - 1);
        renderOptions();
        const activeEl = list.querySelector(".is-active");
        if (activeEl && activeEl.scrollIntoView) activeEl.scrollIntoView({ block: "nearest" });
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      const pick = matches[activeIdx >= 0 ? activeIdx : 0];
      if (pick) choose(pick.id);
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closePicker(true);
    }
  });

  select.addEventListener("change", () => {
    triggerLabel.innerHTML = formatLanguageButtonHtml(select.value);
  });

  select._langPicker = { picker, trigger, triggerLabel, panel, renderOptions, closePicker };
  triggerLabel.innerHTML = formatLanguageButtonHtml(select.value);
}

let infoTooltipEl = null;
let infoTooltipAnchor = null;

function initInfoTooltips() {
  if (typeof document.createElement !== "function" || !document.body) return;
  if (infoTooltipEl) return;

  infoTooltipEl = document.createElement("div");
  infoTooltipEl.className = "info-tooltip-popover";
  infoTooltipEl.setAttribute("role", "tooltip");
  infoTooltipEl.hidden = true;
  document.body.appendChild(infoTooltipEl);

  function hideTip() {
    if (!infoTooltipEl) return;
    infoTooltipEl.classList.remove("is-visible");
    infoTooltipEl.hidden = true;
    infoTooltipAnchor = null;
  }

  function showTip(anchor) {
    const text = anchor && anchor.getAttribute("data-tooltip");
    if (!text || !infoTooltipEl) return;
    infoTooltipAnchor = anchor;
    infoTooltipEl.textContent = text;
    infoTooltipEl.hidden = false;
    const rect = anchor.getBoundingClientRect();
    const tipRect = infoTooltipEl.getBoundingClientRect();
    const pad = 10;
    let left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(pad, Math.min(window.innerWidth - tipRect.width - pad, left));
    let top = rect.top - tipRect.height - 8;
    if (top < pad) top = rect.bottom + 8;
    infoTooltipEl.style.left = `${Math.round(left)}px`;
    infoTooltipEl.style.top = `${Math.round(top)}px`;
    infoTooltipEl.classList.add("is-visible");
  }

  document.addEventListener("mouseover", (e) => {
    const tip = e.target && e.target.closest ? e.target.closest(".info-tip") : null;
    if (tip) showTip(tip);
  });
  document.addEventListener("mouseout", (e) => {
    const tip = e.target && e.target.closest ? e.target.closest(".info-tip") : null;
    if (tip && tip === infoTooltipAnchor) hideTip();
  });
  document.addEventListener("focusin", (e) => {
    const tip = e.target && e.target.closest ? e.target.closest(".info-tip") : null;
    if (tip) showTip(tip);
  });
  document.addEventListener("focusout", (e) => {
    const tip = e.target && e.target.closest ? e.target.closest(".info-tip") : null;
    if (tip && tip === infoTooltipAnchor) hideTip();
  });
  document.addEventListener("click", (e) => {
    const tip = e.target && e.target.closest ? e.target.closest(".info-tip") : null;
    if (tip) {
      e.preventDefault();
      e.stopPropagation();
      if (infoTooltipAnchor === tip && infoTooltipEl && !infoTooltipEl.hidden) hideTip();
      else showTip(tip);
    } else if (infoTooltipAnchor) {
      hideTip();
    }
  });
  window.addEventListener("scroll", hideTip, true);
  window.addEventListener("resize", hideTip);
}

function buildLanguageSelects() {
  const opts = LANGUAGE_OPTIONS.map(
    (l) => `<option value="${l.id}">${escapeHtml(l.label)}${l.id !== "auto" ? ` (${l.id})` : ""}</option>`
  ).join("");
  LANGUAGE_SELECT_IDS.forEach((id) => {
    const el = $(id);
    if (el) {
      el.innerHTML = opts;
      enhanceLanguageSelect(el);
      syncLanguagePicker(el);
    }
  });

  // Only the stages a re-run can legitimately start from; COMPLETED and FAILED
  // are rejected server-side, and SOURCE_READY is included so a caller can ask
  // for a full rebuild even when nothing about the parameters changed.
  const fromStage = $("rerun-from-stage");
  if (fromStage) {
    fromStage.innerHTML =
      `<option value="">Auto (earliest change)</option>` +
      PIPELINE_STAGES.filter((s) => s.id !== "COMPLETED")
        .map((s) => `<option value="${s.id}">${escapeHtml(s.short)} — ${escapeHtml(s.name)}</option>`)
        .join("");
  }
}

function voicePillHtml(v) {
  const g = v.gender || "auto";
  const dotCls = g === "male" ? "is-male" : g === "female" ? "is-female" : "is-auto";
  const cls = v.is_auto || v.id === "auto" ? "pill voice-card pill-auto" : "pill voice-card";
  const title = `${v.label} (${voiceGenderLabel(g)}${v.style ? " · " + v.style : ""}) — ${v.description || v.hint || ""}`;
  return (
    `<button type="button" class="${cls}" data-voice="${escapeHtml(v.id)}" data-gender="${escapeHtml(g)}" aria-pressed="false" title="${escapeHtml(title)}">` +
    `<span class="voice-card-top">` +
    `<span class="voice-card-name">${escapeHtml(v.label)}</span>` +
    `<span class="voice-dot ${dotCls}" aria-hidden="true"></span>` +
    `</span>` +
    `<span class="voice-card-sub">${escapeHtml(v.style || voiceGenderLabel(g))}</span>` +
    `</button>`
  );
}

function updateVoiceFilterCounts(barSelector = "#voice-filter-bar") {
  const total = VOICE_OPTIONS.length;
  const autoCount = VOICE_OPTIONS.filter((v) => (v.gender || "auto") === "auto").length;
  const maleCount = VOICE_OPTIONS.filter((v) => v.gender === "male").length;
  const femaleCount = VOICE_OPTIONS.filter((v) => v.gender === "female").length;
  const labels = {
    all: `All (${total})`,
    auto: `Auto (${autoCount})`,
    male: `Male (${maleCount})`,
    female: `Female (${femaleCount})`,
  };
  document.querySelectorAll(`${barSelector} .voice-filter-btn`).forEach((b) => {
    const key = b.dataset.voiceFilter;
    if (labels[key]) b.textContent = labels[key];
  });
}

function filterVoicePills(barSelector, pillsSelector, filterValue, searchQuery, emptyId) {
  updateVoiceFilterCounts(barSelector);
  document.querySelectorAll(`${barSelector} .voice-filter-btn`).forEach((b) => {
    b.classList.toggle("is-active", b.dataset.voiceFilter === filterValue);
  });
  const q = (searchQuery || "").trim().toLowerCase();
  let visibleCount = 0;
  document.querySelectorAll(`${pillsSelector} .pill`).forEach((p) => {
    const g = p.dataset.gender || "auto";
    const matchesGender = filterValue === "all" || g === filterValue;
    let matchesQuery = true;
    if (q) {
      const v = VOICE_OPTIONS.find((o) => o.id === p.dataset.voice);
      const hay = v
        ? `${v.id} ${v.label} ${v.style || ""} ${v.description || ""} ${v.hint || ""} ${v.recommended_for || ""}`.toLowerCase()
        : (p.dataset.voice || "").toLowerCase();
      matchesQuery = hay.includes(q);
    }
    const show = matchesGender && matchesQuery;
    p.hidden = !show;
    if (show) visibleCount += 1;
  });
  const empty = $(emptyId);
  if (empty) empty.hidden = visibleCount > 0;
}

function applyVoiceFilter() {
  filterVoicePills("#voice-filter-bar", "#voice-pills", voiceFilter, jobVoiceSearch, "job-voice-empty");
}

function applyRerunVoiceFilter() {
  filterVoicePills("#rerun-voice-filter-bar", "#rerun-voice-pills", rerunVoiceFilter, rerunVoiceSearch, "rerun-voice-empty");
}

function applyCfgVoiceFilter() {
  filterVoicePills("#cfg-voice-filter-bar", "#cfg-voice-pills", cfgVoiceFilter, cfgVoiceSearch, "cfg-voice-empty");
}

function renderVoiceSummaryInto(elementId, voiceId) {
  const el = $(elementId);
  if (!el) return;
  const v = VOICE_OPTIONS.find((o) => o.id === voiceId) || VOICE_OPTIONS.find((o) => o.id === "fa-narrator-01") || VOICE_OPTIONS[0];
  if (!v) {
    el.textContent = voiceId || "Default Narrator";
    return;
  }
  const g = v.gender || "auto";
  const badgeClass = g === "male" ? "is-male" : g === "female" ? "is-female" : "is-auto";
  const desc = v.description || v.hint || "";
  el.innerHTML =
    `<span class="voice-picker-trigger-title">` +
    `<span>${escapeHtml(v.label)}</span>` +
    `<span class="voice-badge ${badgeClass}">${escapeHtml(voiceGenderLabel(g))}</span>` +
    (v.style ? `<span class="voice-badge is-style">${escapeHtml(v.style)}</span>` : "") +
    `</span>` +
    (desc ? `<span class="voice-picker-trigger-desc">${escapeHtml(desc)}</span>` : "");
}

function renderCfgVoiceSummary(voiceId) {
  renderVoiceSummaryInto("cfg-voice-summary", voiceId);
}

function setVoicePanelOpen(toggleId, panelId, searchId, open) {
  const toggle = $(toggleId);
  const panel = $(panelId);
  if (!toggle || !panel) return;
  panel.hidden = !open;
  toggle.setAttribute("aria-expanded", String(open));
  if (open) {
    const search = $(searchId);
    if (search) setTimeout(() => search.focus(), 0);
  }
}

function setCfgVoicePanelOpen(open) {
  setVoicePanelOpen("cfg-voice-toggle", "cfg-voice-panel", "cfg-voice-search", open);
}

function setJobVoicePanelOpen(open) {
  setVoicePanelOpen("job-voice-toggle", "job-voice-panel", "job-voice-search", open);
}

function setRerunVoicePanelOpen(open) {
  setVoicePanelOpen("rerun-voice-toggle", "rerun-voice-panel", "rerun-voice-search", open);
}

function buildVoicePills() {
  const pillsHtml = VOICE_OPTIONS.map(voicePillHtml).join("");
  const vp = $("voice-pills");
  if (vp) vp.innerHTML = pillsHtml;
  const cvp = $("cfg-voice-pills");
  if (cvp) cvp.innerHTML = pillsHtml;
  const rvp = $("rerun-voice-pills");
  if (rvp) {
    rvp.innerHTML = pillsHtml;
    rvp.querySelectorAll(".pill").forEach((p) => {
      p.addEventListener("click", () => selectRerunVoice(p.dataset.voice));
    });
  }
  applyVoiceFilter();
  applyCfgVoiceFilter();
  applyRerunVoiceFilter();
  selectVoice(selectedVoice);
  selectCfgVoice((settingsCache && settingsCache.defaults && settingsCache.defaults.default_voice) || "fa-narrator-01");
  selectRerunVoice(rerunVoice);
}

async function loadVoicesCatalog() {
  try {
    const res = await fetch("/api/voices");
    if (!res.ok) return;
    const data = await res.json();
    if (Array.isArray(data.voices) && data.voices.length > 0) {
      VOICE_OPTIONS = data.voices;
      buildVoicePills();
    }
  } catch (_err) {
    // Keep built-in fallback catalog
  }
}

function selectCfgVoice(voiceId) {
  const id = voiceId || "fa-narrator-01";
  document.querySelectorAll("#cfg-voice-pills .pill").forEach((p) => {
    const isSel = p.dataset.voice === id;
    p.classList.toggle("is-selected", isSel);
    p.setAttribute("aria-pressed", String(isSel));
  });
  renderCfgVoiceSummary(id);
}

function selectVoice(voiceId) {
  selectedVoice = voiceId;
  document.querySelectorAll("#voice-pills .pill").forEach((p) => {
    const isSel = p.dataset.voice === voiceId;
    p.classList.toggle("is-selected", isSel);
    p.setAttribute("aria-pressed", String(isSel));
  });
  renderVoiceSummaryInto("job-voice-summary", voiceId);
  const hintEl = $("voice-hint");
  if (hintEl) hintEl.innerHTML = renderVoiceDetailHtml(voiceId) || voiceCaption(voiceId);
  const sel = $("voice-pills") && $("voice-pills").querySelector("input, select");
  if (sel) sel.value = voiceId;
}

function initVisualizers() {
  const video = $("studio-video");
  if (window.StudioWaveform) {
    waveformInstance = new StudioWaveform("waveform-canvas", "waveform-container", "waveform-playhead");
    if (video) waveformInstance.attachVideo(video);
  }
  if (window.StudioTimeline) {
    timelineInstance = new StudioTimeline("timeline-track", "timeline-playhead", {
      rulerId: "timeline-ruler",
      fitBarId: "fit-bar",
      onSelectSegment: (seg) => { expandAndScrollToSegment(seg.id); },
    });
    if (video) timelineInstance.attachVideo(video);
  }
  if ("IntersectionObserver" in window) {
    thumbObserver = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          const v = entry.target;
          if (v.dataset.src && !v.getAttribute("src")) {
            v.src = v.dataset.src;
            thumbObserver.unobserve(v);
          }
        }
      });
    }, { rootMargin: "160px" });
  }
}

function bindEvents() {
  // --- navigation
  document.querySelectorAll(".nav-item").forEach((b) => {
    if (!b.dataset.view) return;
    b.addEventListener("click", () => {
      if (b.dataset.view === "settings") {
        setView("settings");
        loadSettings();
      } else if (b.dataset.view === "guide") {
        setView("guide");
      } else {
        setView("dashboard");
      }
    });
  });
  const mobileGuideBtn = $("btn-mobile-guide");
  if (mobileGuideBtn) mobileGuideBtn.addEventListener("click", () => setView("guide"));
  $("btn-back").addEventListener("click", () => setView("dashboard"));
  const themeBtn = $("btn-theme-toggle");
  if (themeBtn) themeBtn.addEventListener("click", toggleTheme);
  $("btn-refresh-jobs").addEventListener("click", (e) => {
    const btn = e.currentTarget;
    btn.classList.add("is-spinning");
    setTimeout(() => btn.classList.remove("is-spinning"), 600);
    loadJobList();
  });
  document.querySelectorAll("[data-open-modal]").forEach((b) => b.addEventListener("click", openModal));
  const topbarNewBtn = $("btn-topbar-new-job");
  if (topbarNewBtn) topbarNewBtn.addEventListener("click", openModal);

  // --- mobile drawer
  const menuBtn = $("btn-menu");
  if (menuBtn) {
    menuBtn.addEventListener("click", () => {
      const shell = document.querySelector(".app-shell");
      setDrawerOpen(!(shell && shell.classList.contains("drawer-open")));
    });
  }
  const drawerCloseBtn = $("btn-drawer-close");
  if (drawerCloseBtn) drawerCloseBtn.addEventListener("click", () => setDrawerOpen(false));
  const sidebarScrim = $("sidebar-scrim");
  if (sidebarScrim) sidebarScrim.addEventListener("click", () => setDrawerOpen(false));
  window.addEventListener("resize", () => {
    if (window.innerWidth > 900) setDrawerOpen(false);
  });

  // --- settings dirty tracking & scrollspy
  const settingsView = $("view-settings");
  if (settingsView) {
    settingsView.addEventListener("input", (e) => {
      if (e.target && e.target.matches("[data-field]")) setSettingsDirty(true);
    });
    settingsView.addEventListener("change", (e) => {
      if (e.target && e.target.matches("[data-field]")) setSettingsDirty(true);
    });
  }
  initSettingsScrollspy();

  // --- modal
  $("btn-new-job").addEventListener("click", openModal);
  $("btn-close-modal").addEventListener("click", closeModal);
  $("btn-cancel-modal").addEventListener("click", closeModal);
  $("new-job-modal").addEventListener("mousedown", (e) => {
    if (e.target === $("new-job-modal")) closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const shell = document.querySelector(".app-shell");
      if (shell && shell.classList.contains("drawer-open")) {
        setDrawerOpen(false);
        return;
      }
      if (document.querySelector(".lang-picker.is-open")) {
        closeAllLanguagePickers();
        return;
      }
      if ($("job-voice-panel") && !$("job-voice-panel").hidden) {
        setJobVoicePanelOpen(false);
        return;
      }
      if ($("rerun-voice-panel") && !$("rerun-voice-panel").hidden) {
        setRerunVoicePanelOpen(false);
        return;
      }
      if ($("cfg-voice-panel") && !$("cfg-voice-panel").hidden) {
        setCfgVoicePanelOpen(false);
        return;
      }
      if (!$("new-job-modal").hidden) closeModal();
      if (!$("rerun-modal").hidden) closeRerunModal();
      disarmConfirm();
    }
  });
  // A click anywhere outside the armed pair disarms it, so the confirmation
  // never lingers after the user has moved on.
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".is-confirming, .confirm-keep")) disarmConfirm();
    if (!e.target.closest(".lang-picker")) closeAllLanguagePickers();
    if (openCardMenuId && !e.target.closest(".job-card-menu-wrap")) {
      openCardMenuId = null;
      document.querySelectorAll(".job-card-popover").forEach((el) => { el.hidden = true; });
    }
  });
  initInfoTooltips();
  const searchInput = $("job-search");
  if (searchInput) {
    searchInput.addEventListener("input", (e) => {
      jobListSearch = e.target.value;
      renderJobList();
    });
  }
  const sortSelect = $("job-sort");
  if (sortSelect) {
    sortSelect.addEventListener("change", (e) => {
      jobListSort = e.target.value;
      renderJobList();
    });
  }
  document.querySelectorAll("#job-filter-chips .filter-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      jobListFilter = chip.dataset.filter || "all";
      document.querySelectorAll("#job-filter-chips .filter-chip").forEach((c) => {
        c.classList.toggle("is-active", c.dataset.filter === jobListFilter);
      });
      renderJobList();
    });
  });
  $("new-job-form").addEventListener("submit", submitNewJob);

  // --- re-run modal
  $("btn-close-rerun").addEventListener("click", closeRerunModal);
  $("btn-cancel-rerun").addEventListener("click", closeRerunModal);
  $("rerun-modal").addEventListener("mousedown", (e) => {
    if (e.target === $("rerun-modal")) closeRerunModal();
  });
  $("rerun-form").addEventListener("submit", submitRerun);
  $("rerun-mode").addEventListener("change", applyRerunMode);
  // The preview is what tells the user what a change costs, so refresh it on
  // every field change rather than only on submit.
  [
    "rerun-pipeline-mode",
    "rerun-source-lang",
    "rerun-target-lang",
    "rerun-gender",
    "rerun-context",
    "rerun-tts-strategy",
    "rerun-vocal-removal",
    "rerun-bed-db",
    "rerun-dialogue-db",
    "rerun-mute-speech",
    "rerun-from-stage",
    "rerun-output-path",
  ].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("change", refreshRerunPreview);
  });
  const rerunModeEl = $("rerun-pipeline-mode");
  if (rerunModeEl) rerunModeEl.addEventListener("change", syncRerunFormForPipelineMode);
  $("rerun-new-name").addEventListener("input", refreshRerunPreview);
  $("rerun-voice-pills").addEventListener("click", (e) => {
    if (e.target.closest(".pill")) {
      setRerunVoicePanelOpen(false);
      refreshRerunPreview();
    }
  });
  const rerunVoiceToggle = $("rerun-voice-toggle");
  if (rerunVoiceToggle) {
    rerunVoiceToggle.addEventListener("click", () => {
      const panel = $("rerun-voice-panel");
      setRerunVoicePanelOpen(panel ? panel.hidden : false);
    });
  }
  const rerunVoiceSearchInput = $("rerun-voice-search");
  if (rerunVoiceSearchInput) {
    rerunVoiceSearchInput.addEventListener("input", (e) => {
      rerunVoiceSearch = e.target.value;
      applyRerunVoiceFilter();
    });
  }
  const rerunFilterBar = $("rerun-voice-filter-bar");
  if (rerunFilterBar) {
    rerunFilterBar.addEventListener("click", (e) => {
      const btn = e.target.closest(".voice-filter-btn");
      if (!btn) return;
      rerunVoiceFilter = btn.dataset.voiceFilter || "all";
      applyRerunVoiceFilter();
    });
  }

  $("voice-pills").addEventListener("click", (e) => {
    const pill = e.target.closest(".pill");
    if (pill) {
      selectVoice(pill.dataset.voice);
      setJobVoicePanelOpen(false);
    }
  });
  const jobVoiceToggle = $("job-voice-toggle");
  if (jobVoiceToggle) {
    jobVoiceToggle.addEventListener("click", () => {
      const panel = $("job-voice-panel");
      setJobVoicePanelOpen(panel ? panel.hidden : false);
    });
  }
  const jobVoiceSearchInput = $("job-voice-search");
  if (jobVoiceSearchInput) {
    jobVoiceSearchInput.addEventListener("input", (e) => {
      jobVoiceSearch = e.target.value;
      applyVoiceFilter();
    });
  }
  const filterBar = $("voice-filter-bar");
  if (filterBar) {
    filterBar.addEventListener("click", (e) => {
      const btn = e.target.closest(".voice-filter-btn");
      if (!btn) return;
      voiceFilter = btn.dataset.voiceFilter || "all";
      applyVoiceFilter();
    });
  }
  loadVoicesCatalog();
  $("input-path").addEventListener("change", (e) => {
    if (e.target.value.trim()) inspectMedia(e.target.value.trim());
  });

  bindFileUpload();

  // --- job detail
  $("track-tabs").addEventListener("click", (e) => {
    const tab = e.target.closest(".track-tab");
    if (!tab) return;
    const key = tab.dataset.track;
    const info = resolvePlayerTrackInfo(currentJob, key);
    if (info) {
      loadMediaTrack(key, info.displayName, { mediaKey: info.mediaKey, audioOnly: info.audioOnly });
    }
  });
  $("btn-toggle-expand").addEventListener("click", () => {
    expandAllState = !expandAllState;
    if (expandAllState) currentSegments.forEach((s) => expandedSegmentIds.add(s.id));
    else expandedSegmentIds.clear();
    renderSegments();
  });
  $("btn-filter-flagged").addEventListener("click", () => {
    filterFlaggedOnly = !filterFlaggedOnly;
    renderSegments();
  });

  // --- settings
  const cfgVoiceToggle = $("cfg-voice-toggle");
  if (cfgVoiceToggle) {
    cfgVoiceToggle.addEventListener("click", () => {
      const panel = $("cfg-voice-panel");
      setCfgVoicePanelOpen(panel ? panel.hidden : false);
    });
  }
  const cfgVoiceFilterBar = $("cfg-voice-filter-bar");
  if (cfgVoiceFilterBar) {
    cfgVoiceFilterBar.addEventListener("click", (e) => {
      const btn = e.target.closest(".voice-filter-btn");
      if (!btn) return;
      cfgVoiceFilter = btn.dataset.voiceFilter || "all";
      applyCfgVoiceFilter();
    });
  }
  const cfgVoiceSearchInput = $("cfg-voice-search");
  if (cfgVoiceSearchInput) {
    cfgVoiceSearchInput.addEventListener("input", (e) => {
      cfgVoiceSearch = e.target.value || "";
      applyCfgVoiceFilter();
    });
  }
  $("cfg-voice-pills").addEventListener("click", (e) => {
    const pill = e.target.closest(".pill");
    if (!pill) return;
    if (settingsCache && settingsCache.defaults) {
      settingsCache.defaults.default_voice = pill.dataset.voice;
    }
    // Only move the selection — a full syncSettingsForm() here would discard
    // whatever the user has typed into the other fields.
    selectCfgVoice(pill.dataset.voice);
    setCfgVoicePanelOpen(false);
  });
  $("btn-save-settings").addEventListener("click", saveSettings);
  $("btn-reset-settings").addEventListener("click", loadSettings);
  if ($("btn-open-api-key-settings")) {
    $("btn-open-api-key-settings").addEventListener("click", () => {
      setView("settings");
      const input = $("cfg-google-api-key");
      if (input) input.focus();
    });
  }
  if ($("btn-toggle-api-key")) {
    $("btn-toggle-api-key").addEventListener("click", () => {
      const input = $("cfg-google-api-key");
      const btn = $("btn-toggle-api-key");
      if (!input || !btn) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.textContent = show ? "Hide" : "Show";
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.setAttribute("aria-label", show ? "Hide Google API key" : "Show Google API key");
    });
  }
  if ($("btn-save-api-key")) {
    $("btn-save-api-key").addEventListener("click", saveGoogleApiKey);
  }

  // Authentication mode switching in Settings
  const cfgAuthPills = $("cfg-auth-mode-pills");
  if (cfgAuthPills) {
    cfgAuthPills.addEventListener("click", (e) => {
      const pill = e.target.closest(".pill");
      if (!pill) return;
      document.querySelectorAll("#cfg-auth-mode-pills .pill").forEach((p) => {
        p.classList.toggle("is-selected", p === pill);
      });
      const mode = pill.dataset.authMode;
      const isBrowser = mode === "browser";
      if ($("cfg-auth-cookies-section")) $("cfg-auth-cookies-section").style.display = isBrowser ? "none" : "";
      if ($("cfg-auth-browser-section")) $("cfg-auth-browser-section").style.display = isBrowser ? "" : "none";
    });
  }

  const cfgBrowserPills = $("cfg-browser-pills");
  if (cfgBrowserPills) {
    cfgBrowserPills.addEventListener("click", (e) => {
      const pill = e.target.closest(".pill");
      if (!pill) return;
      document.querySelectorAll("#cfg-browser-pills .pill").forEach((p) => {
        p.classList.toggle("is-selected", p === pill);
      });
      if ($("cfg-cookies-from-browser")) {
        $("cfg-cookies-from-browser").value = pill.dataset.browser;
      }
    });
  }

  // Authentication mode switching in New Job modal
  const jobAuthPills = $("job-auth-mode-pills");
  if (jobAuthPills) {
    jobAuthPills.addEventListener("click", (e) => {
      const pill = e.target.closest(".pill");
      if (!pill) return;
      document.querySelectorAll("#job-auth-mode-pills .pill").forEach((p) => {
        p.classList.toggle("is-selected", p === pill);
      });
      const mode = pill.dataset.jobAuth;
      const isBrowser = mode === "browser";
      if ($("job-auth-cookies-row")) $("job-auth-cookies-row").style.display = isBrowser ? "none" : "";
      if ($("job-auth-browser-row")) $("job-auth-browser-row").style.display = isBrowser ? "" : "none";
    });
  }

  const jobBrowserPills = $("job-browser-pills");
  if (jobBrowserPills) {
    jobBrowserPills.addEventListener("click", (e) => {
      const pill = e.target.closest(".pill");
      if (!pill) return;
      document.querySelectorAll("#job-browser-pills .pill").forEach((p) => {
        p.classList.toggle("is-selected", p === pill);
      });
      if ($("job-cookies-from-browser")) {
        $("job-cookies-from-browser").value = pill.dataset.browser;
      }
    });
  }
}

function bindFileUpload() {
  const fileInput = $("file-upload-input");
  const btn = $("btn-pick-file");
  const inputPath = $("input-path");
  const status = $("upload-status");
  if (!fileInput || !btn) return;

  btn.addEventListener("click", () => fileInput.click());

  fileInput.addEventListener("change", () => {
    const file = fileInput.files && fileInput.files[0];
    fileInput.value = "";
    if (!file) return;

    const originalLabel = btn.innerHTML;
    const setBusy = (t) => { btn.disabled = true; btn.textContent = t; };
    const setIdle = () => { btn.disabled = false; btn.innerHTML = originalLabel; };
    const say = (t) => {
      if (!status) return;
      status.textContent = t;
      status.hidden = !t;
    };

    setBusy("Uploading… 0%");
    say(`Uploading ${file.name}…`);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload?filename=" + encodeURIComponent(file.name));
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = Math.round((e.loaded / e.total) * 100);
      btn.textContent = `Uploading… ${pct}%`;
      say(`Uploading ${file.name}… ${pct}%`);
    };
    xhr.onload = () => {
      try {
        const data = JSON.parse(xhr.responseText || "{}");
        if (xhr.status < 200 || xhr.status >= 300 || data.error) {
          throw new Error(data.error || `Upload failed (HTTP ${xhr.status})`);
        }
        if (!data.path) throw new Error("Server did not return a file path");
        inputPath.value = data.path;
        inputPath.dispatchEvent(new Event("change", { bubbles: true }));
        say(`Uploaded ${file.name} · server path ${data.path}`);
      } catch (err) {
        say(`Upload failed: ${err.message}. You can type the full local path instead.`);
        toast("Upload failed — type the path manually", "error");
      } finally {
        setIdle();
      }
    };
    xhr.onerror = () => { say("Network error during upload."); toast("Network error during upload", "error"); setIdle(); };
    xhr.ontimeout = () => { say("Upload timed out."); toast("Upload timed out", "error"); setIdle(); };
    xhr.onabort = setIdle;
    xhr.send(file);
  });
}

/* ------------------------------------------------------------- settings -- */
async function loadSettings() {
  try {
    const res = await fetch("/api/config");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    settingsCache = data.settings;
    syncSettingsForm();
    applySettingsToJobForm();
  } catch (err) {
    console.error("Settings load failed:", err);
    setSettingsStatus("Could not load settings from the server", "error");
  }
}

function syncSettingsForm() {
  if (!settingsCache) return;
  const m = settingsCache.models;
  const media = settingsCache.media;
  const def = settingsCache.defaults;
  const sys = settingsCache.system;

  const set = (id, value) => { const el = $(id); if (el) el.value = value; };
  set("cfg-transcribe-model", m.transcribe);
  set("cfg-translation-model", m.translation);
  set("cfg-tts-model", m.tts);
  set("cfg-repair-model", m.repair);
  set("cfg-translate-fallbacks", (m.translation_fallbacks || []).join(","));
  set("cfg-tts-fallbacks", (m.tts_fallbacks || []).join(","));
  set("cfg-subprocess-timeout", media.subprocess_timeout);
  set("cfg-max-duration", media.max_duration_seconds);
  set("cfg-chunk-ms", media.chunk_ms);
  set("cfg-bitrate", media.output_audio_bitrate);
  set("cfg-bed-db", media.bed_db);
  set("cfg-dialogue-db", media.dialogue_db);
  set("cfg-vocal-removal", media.vocal_removal);
  set("cfg-source-lang", def.source_language);
  set("cfg-target-lang", def.target_language);
  set("cfg-gender", def.gender);
  set("cfg-context", def.context);
  set("cfg-log-level", sys.log_level);
  $("cfg-mute-speech").checked = !!media.mute_speech;

  const ing = settingsCache.ingestion || {};
  set("cfg-cookies-path", ing.cookies_path || "");
  set("cfg-cookies-from-browser", ing.cookies_from_browser || "");

  const hasBrowser = Boolean(ing.cookies_from_browser);
  document.querySelectorAll("#cfg-auth-mode-pills .pill").forEach((p) => {
    p.classList.toggle("is-selected", hasBrowser ? p.dataset.authMode === "browser" : p.dataset.authMode === "cookies");
  });
  if ($("cfg-auth-cookies-section")) $("cfg-auth-cookies-section").style.display = hasBrowser ? "none" : "";
  if ($("cfg-auth-browser-section")) $("cfg-auth-browser-section").style.display = hasBrowser ? "" : "none";
  document.querySelectorAll("#cfg-browser-pills .pill").forEach((p) => {
    p.classList.toggle("is-selected", p.dataset.browser === ing.cookies_from_browser);
  });

  selectCfgVoice(def.default_voice || "fa-narrator-01");
  syncAllLanguagePickers();
  syncApiKeyStatus(settingsCache.api_key);
  setSettingsDirty(false);
}

function syncApiKeyStatus(apiKeyStatus) {
  const configured = !!(apiKeyStatus && apiKeyStatus.configured);
  const keyCount = (apiKeyStatus && Number.isFinite(apiKeyStatus.key_count)) ? apiKeyStatus.key_count : 0;
  const poolActive = !!(apiKeyStatus && apiKeyStatus.pool_active);
  const banner = $("api-key-banner");
  if (banner) {
    banner.hidden = configured;
    banner.style.display = configured ? "none" : "flex";
  }
  const statusEl = $("cfg-api-key-status");
  if (statusEl) {
    if (!configured) {
      statusEl.textContent = "Google API key is not configured. Add your key to enable job creation · stored in .env.";
    } else if (poolActive) {
      statusEl.textContent = `Multi-key pool active (${keyCount} effective key${keyCount === 1 ? "" : "s"}, values hidden). GOOGLE_API_KEYS takes precedence over the single key saved here · stored in .env.`;
    } else if (keyCount === 1) {
      statusEl.textContent = "1 key configured · value hidden · stored in .env. Enter a new key above to replace it.";
    } else {
      statusEl.textContent = `${keyCount} effective keys configured · values hidden · stored in .env. Enter a new key above to update GOOGLE_API_KEY.`;
    }
  }
}

function resetApiKeyMask() {
  const input = $("cfg-google-api-key");
  if (input) input.type = "password";
  const toggleBtn = $("btn-toggle-api-key");
  if (toggleBtn) {
    toggleBtn.textContent = "Show";
    toggleBtn.setAttribute("aria-pressed", "false");
    toggleBtn.setAttribute("aria-label", "Show Google API key");
  }
}

function setApiKeyFeedback(message, isError) {
  const el = $("cfg-api-key-feedback");
  if (!el) return;
  el.hidden = !message;
  el.textContent = message || "";
  el.style.color = isError ? "var(--danger, #ef4444)" : "var(--accent, #10b981)";
}

async function saveGoogleApiKey() {
  const input = $("cfg-google-api-key");
  const btn = $("btn-save-api-key");
  if (!input || !btn) return;
  const rawKey = input.value;
  if (!rawKey || !rawKey.trim()) {
    setApiKeyFeedback("Please enter a non-empty Google API key.", true);
    return;
  }
  btn.disabled = true;
  setApiKeyFeedback("Saving…", false);
  try {
    const res = await fetch("/api/config/api-key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: rawKey }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    // Clear input immediately and reset mask so the key never lingers in DOM state.
    input.value = "";
    resetApiKeyMask();
    if (settingsCache) settingsCache.api_key = data.api_key;
    syncApiKeyStatus(data.api_key);
    let msg;
    if (data.api_key && data.api_key.pool_active) {
      msg = `Saved to GOOGLE_API_KEY. Your active GOOGLE_API_KEYS pool still takes precedence (${data.api_key.key_count} effective keys configured; not yet verified against Google API).`;
    } else if (data.requires_restart) {
      msg = "Your API key has been saved. Restart Luvio to apply the new configuration.";
    } else {
      msg = "Google API key saved successfully. Applied immediately (not yet verified against Google API).";
    }
    setApiKeyFeedback(msg, false);
    toast("Google API key saved");
  } catch (err) {
    // Re-mask after a failed save so a revealed key does not stay exposed on screen.
    resetApiKeyMask();
    setApiKeyFeedback(err.message || "Could not save Google API key.", true);
  } finally {
    btn.disabled = false;
  }
}

function setSettingsStatus(message, kind) {
  const el = $("settings-status");
  if (!el) return;
  el.hidden = false;
  el.className = `save-toast${kind === "error" ? " is-error" : ""}`;
  el.textContent = message;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.hidden = true; }, 5000);
}

/** Collect the editable settings form into a flat, typed payload. */
function collectSettings() {
  // `mode` matters: bed/dialogue are fractional dB, the rest are whole numbers.
  const num = (id, mode) => {
    const raw = $(id).value.trim();
    if (raw === "") return null;
    return mode === "float" ? parseFloat(raw) : parseInt(raw, 10);
  };
  const list = (id) => $(id).value.split(",").map((s) => s.trim()).filter(Boolean);
  const voicePill = document.querySelector("#cfg-voice-pills .pill.is-selected");

  return {
    transcribe_model: $("cfg-transcribe-model").value.trim(),
    translation_model: $("cfg-translation-model").value.trim(),
    tts_model: $("cfg-tts-model").value.trim(),
    repair_model: $("cfg-repair-model").value.trim(),
    translation_fallbacks: list("cfg-translate-fallbacks"),
    tts_fallbacks: list("cfg-tts-fallbacks"),
    subprocess_timeout: num("cfg-subprocess-timeout", "int"),
    max_duration_seconds: num("cfg-max-duration", "int"),
    chunk_ms: num("cfg-chunk-ms", "int"),
    output_audio_bitrate: $("cfg-bitrate").value,
    bed_db: num("cfg-bed-db", "float"),
    dialogue_db: num("cfg-dialogue-db", "float"),
    vocal_removal: $("cfg-vocal-removal").value,
    mute_speech: $("cfg-mute-speech").checked,
    source_language: $("cfg-source-lang").value,
    target_language: $("cfg-target-lang").value,
    gender: $("cfg-gender").value,
    context: $("cfg-context").value,
    log_level: $("cfg-log-level").value,
    default_voice: voicePill ? voicePill.dataset.voice : "fa-narrator-01",
    cookies_path: $("cfg-cookies-path") ? $("cfg-cookies-path").value.trim() : "",
    cookies_from_browser: $("cfg-cookies-from-browser") ? $("cfg-cookies-from-browser").value.trim() : "",
  };
}

async function saveSettings() {
  const btn = $("btn-save-settings");
  btn.disabled = true;
  setSettingsStatus("Saving…", "success");
  try {
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: collectSettings() }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    settingsCache = data.settings;
    syncSettingsForm();
    applySettingsToJobForm();
    setSettingsStatus(`Saved to ${data.env_path}`, "success");
    toast("Configuration saved to .env");
  } catch (err) {
    setSettingsStatus(err.message, "error");
    toast(`Save failed: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

/** Pre-fill the New Job form from saved defaults, falling back to the CLI defaults. */
function applySettingsToJobForm() {
  // app/cli.py + app/config.py defaults, used when /api/config is unreachable so
  // the form is still usable and the voice caption still matches the selection.
  const d = settingsCache ? settingsCache.defaults : CLI_DEFAULTS.defaults;
  const media = settingsCache ? settingsCache.media : CLI_DEFAULTS.media;

  $("source-lang-select").value = d.source_language || "en";
  $("target-lang-select").value = d.target_language || "fa";
  $("gender-select").value = GENDER_OPTIONS.includes(d.gender) ? d.gender : "auto";
  $("context-select").value = CONTEXT_OPTIONS.includes(d.context) ? d.context : "auto";
  $("vocal-removal-select").value = VOCAL_OPTIONS.includes(media.vocal_removal) ? media.vocal_removal : "auto";
  $("bed-db").value = media.bed_db;
  $("dialogue-db").value = media.dialogue_db;
  $("mute-speech").checked = !!media.mute_speech;
  selectVoice(d.default_voice || "fa-narrator-01");
  syncJobFormForPipelineMode();
  syncLanguagePicker("source-lang-select");
  syncLanguagePicker("target-lang-select");
}

/* -------------------------------------------------------------- new job --- */
function openModal() {
  $("new-job-modal").hidden = false;
  $("new-job-error").hidden = true;
  setJobVoicePanelOpen(false);
  closeAllLanguagePickers();
  syncJobFormForPipelineMode();
  syncLanguagePicker("source-lang-select");
  syncLanguagePicker("target-lang-select");
  if (isDownloading && $("btn-start-job")) {
    $("btn-start-job").disabled = true;
  }
  setTimeout(() => {
    if ($("input-source-url")) $("input-source-url").focus();
    else if ($("input-path")) $("input-path").focus();
  }, 30);
}

function closeModal() {
  closeAllLanguagePickers();
  setJobVoicePanelOpen(false);
  $("new-job-modal").hidden = true;
}

async function submitNewJob(e) {
  e.preventDefault();
  const errEl = $("new-job-error");
  errEl.hidden = true;

  if (isDownloading) {
    errEl.textContent = "A download is currently in progress. Please wait or cancel.";
    errEl.hidden = false;
    return;
  }

  const inputPath = $("input-path") ? $("input-path").value.trim() : "";
  const sourceUrl = $("input-source-url") ? $("input-source-url").value.trim() : "";

  if (sourceUrl && inputPath) {
    errEl.textContent = "Provide either a source video path or a URL, not both.";
    errEl.hidden = false;
    return;
  }
  if (!sourceUrl && !inputPath) {
    errEl.textContent = "A source video path or a URL is required.";
    errEl.hidden = false;
    return;
  }

  const title = $("job-title-input").value.trim();
  const pipelineModeEl = $("pipeline-mode-select");
  const pipelineMode = pipelineModeEl ? pipelineModeEl.value : "regular";
  const payload = {
    output_path: $("output-path").value.trim() || null,
    // The title becomes the job directory name, so mirror the server's
    // sanitisation here to surface problems before the round-trip.
    job_id: title ? sanitizeJobName(title) : null,
    pipeline_mode: pipelineMode,
    source_language: $("source-lang-select").value,
    target_language: $("target-lang-select").value,
    voice: selectedVoice,
    gender: $("gender-select").value,
    context: $("context-select").value,
    vocal_removal: $("vocal-removal-select").value,
    tts_strategy: $("tts-strategy-select").value,
    bed_db: parseFloat($("bed-db").value),
    dialogue_db: parseFloat($("dialogue-db").value),
    mute_speech: $("mute-speech").checked,
    resume: $("resume-job-check").checked,
  };

  const jobAuthPill = document.querySelector("#job-auth-mode-pills .pill.is-selected");
  const isJobBrowser = jobAuthPill && jobAuthPill.dataset.jobAuth === "browser";
  const cookiesPath = $("job-cookies-path") ? $("job-cookies-path").value.trim() : "";
  const cookiesFromBrowser = $("job-cookies-from-browser") ? $("job-cookies-from-browser").value.trim() : "";
  if (isJobBrowser && cookiesFromBrowser) {
    payload.cookies_from_browser = cookiesFromBrowser;
  } else if (!isJobBrowser && cookiesPath) {
    payload.cookies_path = cookiesPath;
  }

  if (sourceUrl) {
    payload.source_url = sourceUrl;
  } else {
    payload.input_path = inputPath;
  }

  const btn = $("btn-start-job");
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = "Starting…";

  try {
    const res = await fetch("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.job) throw new Error(data.error || `HTTP ${res.status}`);
    closeModal();
    $("job-title-input").value = "";
    if ($("input-source-url")) $("input-source-url").value = "";
    $("new-job-form").reset();
    applySettingsToJobForm();
    toast(`Job ${data.job.job_id} started`);
    selectJob(data.job.job_id);
    loadJobList();
  } catch (err) {
    errEl.textContent = `Could not start job: ${err.message}`;
    errEl.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

/* ----------------------------------------------------- pipeline mode UX --- */
const PIPELINE_MODE_DESCRIPTIONS = {
  regular: "Regular uses dedicated batch STT, translation, and batch TTS for highest recitation fidelity and full segment editing.",
  live_segmented: "Live Segmented uses batch STT & word-level alignment with Live API TTS (subject to TPM, concurrency & session limits; translation shares project RPD).",
  live_translate: "Live Translate is continuous audio-to-audio translation. Global context and preset/mirrored voice are supported; per-segment editing is unavailable.",
};

function syncJobFormForPipelineMode() {
  const sel = $("pipeline-mode-select");
  if (!sel) return;
  const mode = sel.value || "regular";
  const hint = $("pipeline-mode-hint");
  const info = $("pipeline-mode-info");
  const notice = $("live-translate-notice");
  const ttsStrategy = $("tts-strategy-select");
  const genderSelect = $("gender-select");

  if (notice) notice.hidden = mode !== "live_translate";
  if (ttsStrategy) ttsStrategy.disabled = mode !== "regular";
  if (genderSelect) genderSelect.disabled = mode === "live_translate";

  const desc = PIPELINE_MODE_DESCRIPTIONS[mode] || PIPELINE_MODE_DESCRIPTIONS.regular;
  if (hint) hint.textContent = desc;
  if (info && info.setAttribute) info.setAttribute("data-tooltip", desc);
}

document.addEventListener("DOMContentLoaded", () => {
  const sel = $("pipeline-mode-select");
  if (sel) {
    sel.addEventListener("change", syncJobFormForPipelineMode);
    syncJobFormForPipelineMode();
  }
});

/* ------------------------------------------------------------- re-run job --- */
/**
 * Re-run an existing job with new parameters.
 *
 * The form is prefilled from the job's recorded parameters, so the common case
 * is "change one thing and press Re-run": anything left untouched is sent back
 * unchanged, and the server treats an unchanged value as a no-op rather than a
 * reason to redo the stage it feeds.
 */
function syncRerunFormForPipelineMode() {
  const sel = $("rerun-pipeline-mode");
  if (!sel) return;
  const mode = sel.value || "regular";
  const hint = $("rerun-pipeline-mode-hint");
  const info = $("rerun-pipeline-mode-info");
  const notice = $("rerun-live-translate-notice");
  const ttsStrategy = $("rerun-tts-strategy");
  const genderSelect = $("rerun-gender");

  if (notice) notice.hidden = mode !== "live_translate";
  if (ttsStrategy) ttsStrategy.disabled = mode !== "regular";
  if (genderSelect) genderSelect.disabled = mode === "live_translate";

  const desc = PIPELINE_MODE_DESCRIPTIONS[mode] || PIPELINE_MODE_DESCRIPTIONS.regular;
  if (hint) hint.textContent = desc;
  if (info && info.setAttribute) info.setAttribute("data-tooltip", desc);
}

function selectRerunVoice(voiceId) {
  rerunVoice = voiceId;
  document.querySelectorAll("#rerun-voice-pills .pill").forEach((p) => {
    const isSel = p.dataset.voice === voiceId;
    p.classList.toggle("is-selected", isSel);
    p.setAttribute("aria-pressed", String(isSel));
  });
  renderVoiceSummaryInto("rerun-voice-summary", voiceId);
  const hint = $("rerun-voice-hint");
  if (hint) hint.innerHTML = renderVoiceDetailHtml(voiceId) || voiceCaption(voiceId);
}

const MODE_HINTS = {
  rerun: "Re-running overwrites this job's rendered output and discards the stages your new settings invalidate.",
  duplicate: "A copy is made first and the re-run happens there. This job keeps its manifest, artifacts, source video and output file.",
};
const MODE_VERBS = { rerun: "Re-running", duplicate: "Duplicating" };
const MODE_BUTTONS = { rerun: "Re-run Job", duplicate: "Duplicate & Re-run" };

function rerunMode() {
  return $("rerun-mode").value === "duplicate" ? "duplicate" : "rerun";
}

function applyRerunMode() {
  const mode = rerunMode();
  const modeHint = $("rerun-mode-hint");
  if (modeHint) modeHint.textContent = MODE_HINTS[mode];
  const modeInfo = $("rerun-mode-info");
  if (modeInfo && modeInfo.setAttribute) modeInfo.setAttribute("data-tooltip", MODE_HINTS[mode]);
  $("rerun-name-field").hidden = mode !== "duplicate";
  $("btn-start-rerun").textContent = MODE_BUTTONS[mode];
  $("rerun-copy-slot").hidden = mode !== "duplicate";
  $("rerun-title").textContent = mode === "duplicate" ? "Duplicate Job" : "Re-run Job";
  refreshRerunPreview();
}

function openRerunModal(job, mode = "rerun") {
  rerunJob = job;
  const params = job.params || {};
  const media = CLI_DEFAULTS.media;
  $("rerun-error").hidden = true;
  $("rerun-preview").hidden = true;
  const summaryEl = $("rerun-summary");
  if (summaryEl) {
    summaryEl.textContent =
      `Change the settings for "${job.job_id}". Stages the new settings do not affect are reused from cache.`;
  }
  const badgeEl = $("rerun-job-badge");
  if (badgeEl) {
    badgeEl.textContent = job.job_id || "";
    badgeEl.title = job.job_id || "";
    badgeEl.hidden = !job.job_id;
  }

  $("rerun-pipeline-mode").value = pipelineMode(job);
  $("rerun-source-lang").value = params.source_language || job.source_language || "en";
  $("rerun-target-lang").value = params.target_language || job.target_language || "fa";
  $("rerun-gender").value = params.gender || "auto";
  $("rerun-context").value = params.context || "auto";
  $("rerun-tts-strategy").value = params.tts_strategy || "balanced";
  $("rerun-vocal-removal").value = params.vocal_removal || media.vocal_removal;
  $("rerun-bed-db").value = params.bed_db != null ? params.bed_db : media.bed_db;
  $("rerun-dialogue-db").value = params.dialogue_db != null ? params.dialogue_db : media.dialogue_db;
  $("rerun-mute-speech").checked = Boolean(params.mute_speech);
  $("rerun-output-path").value = params.output_path || job.output_path || "";
  $("rerun-from-stage").value = "";
  $("rerun-new-name").value = "";
  const adv = $("rerun-advanced-details");
  if (adv) adv.open = false;
  // Set from the button that opened the form, not hard-coded: resetting it here
  // would silently turn a Duplicate click back into a Re-run.
  $("rerun-mode").value = mode === "duplicate" ? "duplicate" : "rerun";
  rerunVoiceFilter = "all";
  rerunVoiceSearch = "";
  if ($("rerun-voice-search")) $("rerun-voice-search").value = "";
  applyRerunVoiceFilter();
  selectRerunVoice(params.voice || "fa-narrator-01");
  setRerunVoicePanelOpen(false);
  closeAllLanguagePickers();
  syncRerunFormForPipelineMode();
  syncLanguagePicker("rerun-source-lang");
  syncLanguagePicker("rerun-target-lang");

  // The baseline is what the form was *prefilled* with, i.e. what the job
  // already ran with. Only a departure from it is an override — this is the
  // same rule the CLI applies, where an unsupplied flag means "no opinion".
  // Without it every field would be sent, and on a job whose parameters were
  // never recorded the unchanged voice would look like a change and drag the
  // re-run all the way back to Segment.
  rerunBaseline = {
    pipeline_mode: $("rerun-pipeline-mode").value,
    source_language: $("rerun-source-lang").value,
    target_language: $("rerun-target-lang").value,
    voice: rerunVoice,
    gender: $("rerun-gender").value,
    context: $("rerun-context").value,
    tts_strategy: $("rerun-tts-strategy").value,
    vocal_removal: $("rerun-vocal-removal").value,
    bed_db: parseFloat($("rerun-bed-db").value),
    dialogue_db: parseFloat($("rerun-dialogue-db").value),
    mute_speech: Boolean($("rerun-mute-speech").checked),
    output_path: $("rerun-output-path").value.trim(),
  };

  $("rerun-modal").hidden = false;
  applyRerunMode();
  setTimeout(() => {
    const focusTarget = mode === "duplicate" ? $("rerun-new-name") : $("rerun-pipeline-mode");
    if (focusTarget) focusTarget.focus();
  }, 30);
}

function closeRerunModal() {
  closeAllLanguagePickers();
  setRerunVoicePanelOpen(false);
  $("rerun-modal").hidden = true;
  rerunJob = null;
  rerunBaseline = null;
  if (rerunPreviewTimer) clearTimeout(rerunPreviewTimer);
}

/** Only the fields the user actually moved away from the prefilled values. */
function rerunOverrides() {
  if (!rerunBaseline) return {};
  const out = {};
  const current = {
    pipeline_mode: $("rerun-pipeline-mode").value,
    source_language: $("rerun-source-lang").value,
    target_language: $("rerun-target-lang").value,
    voice: rerunVoice,
    gender: $("rerun-gender").value,
    context: $("rerun-context").value,
    tts_strategy: $("rerun-tts-strategy").value,
    vocal_removal: $("rerun-vocal-removal").value,
    bed_db: parseFloat($("rerun-bed-db").value),
    dialogue_db: parseFloat($("rerun-dialogue-db").value),
    mute_speech: Boolean($("rerun-mute-speech").checked),
    output_path: $("rerun-output-path").value.trim(),
  };
  for (const [key, value] of Object.entries(current)) {
    if (typeof value === "number" && Number.isNaN(value)) continue;
    if (value !== rerunBaseline[key]) out[key] = value;
  }
  return out;
}

function rerunRequestBody() {
  const mode = rerunMode();
  return {
    ...rerunOverrides(),
    from_stage: $("rerun-from-stage").value || null,
    ...(mode === "duplicate" ? { new_job_id: $("rerun-new-name").value.trim() || null } : {}),
  };
}

/** Ask the server which stages survive. The policy lives server-side only. */
async function refreshRerunPreview() {
  if (!rerunJob) return;
  const mode = rerunMode();
  const overrides = rerunOverrides();
  const fromStage = $("rerun-from-stage").value || "";
  if (rerunPreviewTimer) clearTimeout(rerunPreviewTimer);

  // Skip the preview call when nothing differs from the recorded run to avoid
  // an expected HTTP 400 noise request on modal open (QA defect M-2).
  if (Object.keys(overrides).length === 0 && !fromStage) {
    $("btn-start-rerun").disabled = true;
    $("rerun-error").textContent = "Change a setting, or pick a start stage, to re-run this job.";
    $("rerun-error").hidden = true;
    $("rerun-preview").hidden = true;
    return;
  }

  const jid = encodeURIComponent(rerunJob.job_id);
  const body = rerunRequestBody();
  rerunPreviewTimer = setTimeout(async () => {
    try {
      const res = await fetch(`/api/jobs/${jid}/${mode}-preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) {
        // Preserve genuine API errors rather than suppressing arbitrary 400s.
        $("btn-start-rerun").disabled = true;
        $("rerun-error").textContent = data.error || `HTTP ${res.status}`;
        $("rerun-error").hidden = false;
        $("rerun-preview").hidden = true;
        return;
      }
      $("rerun-error").hidden = true;
      $("btn-start-rerun").disabled = false;
      $("rerun-reuses").textContent = (data.reused_stages || []).map(shortStageName).join(" → ") || "nothing";
      $("rerun-stage").textContent = shortStageName(data.from_stage);
      if (mode === "duplicate") {
        $("rerun-copy-name").textContent = data.new_job_id || "—";
      }
      const lines = Object.entries(data.changed || {}).map(
        ([k, v]) => `${k}: ${v.from ?? "(unset)"} → ${v.to ?? "(unset)"}`
      );
      if (data.ignored_from_stage) {
        lines.push("The chosen start stage was later than a change requires, so the earlier stage was used.");
      }
      if (!lines.length) lines.push("No parameter changed — this re-runs the chosen stage as requested.");
      $("rerun-changes-text").textContent = lines.join(" · ");
      $("rerun-preview").hidden = false;
    } catch (err) {
      $("rerun-error").textContent = `Could not preview: ${err.message}`;
      $("rerun-error").hidden = false;
    }
  }, 250);
}

async function submitRerun(e) {
  e.preventDefault();
  if (!rerunJob) return;
  const errEl = $("rerun-error");
  errEl.hidden = true;

  const mode = rerunMode();
  const sourceId = rerunJob.job_id;
  const jid = encodeURIComponent(sourceId);
  const body = rerunRequestBody();

  const btn = $("btn-start-rerun");
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = mode === "duplicate" ? "Duplicating…" : "Re-running…";

  try {
    const res = await fetch(`/api/jobs/${jid}/${mode}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    closeRerunModal();
    const reused = (data.reused_stages || []).map(shortStageName).join(", ");
    if (mode === "duplicate") {
      toast(
        `Duplicated ${sourceId} as ${data.new_job_id}, re-running from ` +
        `${shortStageName(data.from_stage)}` + (reused ? ` — reused: ${reused}` : "")
      );
      selectJob(data.new_job_id);
    } else {
      toast(
        `Re-running ${sourceId} from ${shortStageName(data.from_stage)}` +
        (reused ? ` — reused: ${reused}` : "")
      );
      pollJobStatus(sourceId);
    }
    loadJobList();
  } catch (err) {
    errEl.textContent = `Could not ${mode === "duplicate" ? "duplicate" : "re-run"} job: ${err.message}`;
    errEl.hidden = false;
  } finally {
    btn.textContent = label;
    // Re-enabled by the next preview; a failed request must stay retryable.
    if (errEl.hidden) btn.disabled = false;
  }
}

async function inspectMedia(filePath) {
  const slot = $("inspect-slot");
  try {
    const modeEl = $("pipeline-mode-select");
    const mode = modeEl ? modeEl.value : "regular";
    const res = await fetch(
      `/api/inspect?path=${encodeURIComponent(filePath)}&pipeline_mode=${encodeURIComponent(mode)}`
    );
    if (!res.ok) { slot.hidden = true; return; }
    const data = await res.json();
    $("inspect-duration").textContent = `${data.duration_seconds}s`;
    $("inspect-video-codec").textContent = data.video_codec || "unknown";
    $("inspect-calls").textContent = `~${(data.quota_plan && data.quota_plan.estimated_api_calls) || 0}`;
    const warn = data.quota_plan && data.quota_plan.warning;
    $("quota-warning").hidden = !warn;
    if (warn) $("quota-warning-text").textContent = warn;
    slot.hidden = false;
  } catch (err) {
    console.error("Media inspection failed:", err);
    slot.hidden = true;
  }
}

/* ------------------------------------------------------------ dashboard --- */
async function loadJobList() {
  try {
    const res = await fetch("/api/jobs");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    setLive(liveMode === "offline" ? "idle" : liveMode);
    serverReachable = true;
    allJobs = data.jobs || [];
    renderStats();
    renderJobList();
  } catch (err) {
    console.error("Error loading jobs:", err);
    serverReachable = false;
    setLive("offline");
    $("job-list").innerHTML = '<div class="empty-state">Could not reach the local Studio server.</div>';
  }
}

function renderStats() {
  const counts = { total: allJobs.length, completed: 0, active: 0, failed: 0 };
  allJobs.forEach((j) => {
    const s = jobState(j);
    if (s === "completed") counts.completed++;
    else if (s === "running" || s === "queued") counts.active++;
    else if (s === "failed") counts.failed++;
  });

  const cards = [
    { key: "Total Jobs", value: counts.total, tone: "blue", ic: ICONS.grid },
    { key: "Completed", value: counts.completed, tone: "green", ic: ICONS.checkCircle },
    { key: "Active", value: counts.active, tone: "amber", ic: ICONS.spinner },
    { key: "Needs Attention", value: counts.failed, tone: "red", ic: ICONS.alert },
  ];

  $("stat-grid").innerHTML = cards.map((c) => `
    <div class="stat-card">
      <div class="stat-card-head">
        <div>
          <span class="label">${escapeHtml(c.key)}</span>
          <div class="stat-value" style="margin-top:9px;">${c.value}</div>
        </div>
        <div class="stat-icon tone-${c.tone}">${icon(c.ic)}</div>
      </div>
    </div>`).join("");

  $("nav-job-count").textContent = counts.total;
}

/** One segment of a horizontal step-dot bar, per real pipeline stage. */
function renderStepDots(job) {
  const p = stageProgress(job);
  const stageMeta = (id) => PIPELINE_STAGES.find((s) => s.id === id) || { short: id, name: id };
  const dots = STAGE_IDS.map((id) => {
    let cls = "";
    let statusText = "Pending";
    if (p.failedStage === id) { cls = "is-failed"; statusText = "Failed"; }
    else if (p.done.has(id)) { cls = "is-done"; statusText = "Completed"; }
    else if (p.skipped && p.skipped.has(id)) { cls = "is-skipped"; statusText = "Skipped"; }
    else if (p.state === "running" && id === p.currentId) { cls = "is-current"; statusText = "In progress"; }
    const label = `${stageMeta(id).name} — ${statusText}`;
    return `<span class="sd ${cls}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}"></span>`;
  }).join("");
  const isCompleted = p.state === "completed";
  const activeTotal = STAGE_IDS.filter((id) => !(p.skipped && p.skipped.has(id))).length || STAGE_IDS.length;
  const curStage = p.currentId ? stageMeta(p.currentId).short : "";
  const label = isCompleted
    ? (p.doneCount < activeTotal ? `${p.doneCount}/${activeTotal} verified` : `${p.doneCount}/${activeTotal} stages`)
    : p.failedStage
      ? `Stopped at ${stageMeta(p.failedStage).short}`
      : `${p.doneCount}/${activeTotal}${curStage ? " · " + curStage : ""}`;
  return `<div class="step-row${isCompleted ? " is-complete" : ""}"><div class="step-dots">${dots}</div><span class="step-label">${escapeHtml(label)}</span></div>`;
}

function jobStatusBadge(job) {
  const p = stageProgress(job);
  const state = p.state;
  if (state === "completed") {
    return `<span class="status-badge is-green">Completed</span>`;
  }
  if (state === "failed") {
    const stage = PIPELINE_STAGES.find((s) => s.id === job.failed_stage);
    return `<span class="status-badge is-red">Failed · ${escapeHtml(stage ? stage.short : job.failed_stage || "Error")}</span>`;
  }
  if (state === "paused") {
    const stage = PIPELINE_STAGES.find((s) => s.id === p.currentId);
    return `<span class="status-badge is-amber">Paused · ${escapeHtml(stage ? stage.short : "—")}</span>`;
  }
  if (state === "stopped") {
    return `<span class="status-badge is-slate">Stopped · ${p.percent}%</span>`;
  }
  if (state === "cancelled") {
    return `<span class="status-badge is-muted">Cancelled</span>`;
  }
  if (state === "running") {
    const stage = PIPELINE_STAGES.find((s) => s.id === p.currentId);
    return `<span class="status-badge is-blue">${p.percent}% · ${escapeHtml(stage ? stage.short : "Starting")}</span>`;
  }
  return `<span class="status-badge is-muted">Not started</span>`;
}

function jobStatusLine(job) {
  return jobStatusBadge(job);
}

/** A real cached JPEG frame from the input video when available (or rendered fallback), else a film tile. */
function renderThumb(job) {
  const hasMedia = Boolean(job.has_source_video || (job.artifacts && job.artifacts.final));
  const durBadge = formatDurationBadge(job.source_duration_ms);
  const durHtml = durBadge ? `<span class="job-thumb-dur">${escapeHtml(durBadge)}</span>` : "";
  if (!hasMedia) {
    return `<div class="job-thumb">${icon(ICONS.film)}${durHtml}</div>`;
  }
  const src = `/media/${encodeURIComponent(job.job_id)}/thumbnail`;
  return `<div class="job-thumb is-live">${icon(ICONS.film)}<img src="${src}" loading="lazy" decoding="async" alt="" aria-hidden="true">${durHtml}</div>`;
}

function matchesJobFilter(job, filter) {
  if (filter === "all") return true;
  const s = jobState(job);
  if (filter === "active") return s === "running" || s === "queued";
  if (filter === "paused") return s === "paused";
  if (filter === "stopped") return s === "stopped";
  if (filter === "completed") return s === "completed";
  if (filter === "failed") return s === "failed";
  if (filter === "cancelled") return s === "cancelled";
  return true;
}

function filteredSortedJobs() {
  const q = jobListSearch.trim().toLowerCase();
  const filtered = allJobs.filter((job) => {
    if (!matchesJobFilter(job, jobListFilter)) return false;
    if (!q) return true;
    const rawTitle = String(job.job_id || basename(job.input_path) || "").toLowerCase();
    const cleanTitle = displayJobTitle(rawTitle).toLowerCase();
    const voice = String(jobVoiceLabel(job) || "").toLowerCase();
    const langs = `${job.source_language || ""} ${job.target_language || ""} ${languageName(job.source_language)} ${languageName(job.target_language)}`.toLowerCase();
    return rawTitle.includes(q) || cleanTitle.includes(q) || voice.includes(q) || langs.includes(q);
  });

  const sorted = filtered.slice();
  if (jobListSort === "name") {
    sorted.sort((a, b) => displayJobTitle(a.job_id || basename(a.input_path)).localeCompare(displayJobTitle(b.job_id || basename(b.input_path))));
  } else if (jobListSort === "duration") {
    sorted.sort((a, b) => (b.source_duration_ms || 0) - (a.source_duration_ms || 0));
  } else {
    sorted.sort((a, b) => {
      const aRun = jobState(a) === "running" ? 1 : 0;
      const bRun = jobState(b) === "running" ? 1 : 0;
      if (aRun !== bRun) return bRun - aRun;
      return (b.updated_at || 0) - (a.updated_at || 0);
    });
  }
  return sorted;
}

function renderCardActions(job, state) {
  const jid = encodeURIComponent(job.job_id);
  const parts = [];
  if (state === "completed" && job.artifacts && job.artifacts.final) {
    const outName = basename(job.output_path) || `${job.job_id}_dubbed.mp4`;
    parts.push(`<a class="card-act-btn is-download" href="/media/${jid}/final" download="${escapeHtml(outName)}" title="Download dubbed video" aria-label="Download" data-card-stop>${icon(ICONS.download)}</a>`);
  } else if (state === "paused" || state === "stopped") {
    parts.push(`<button type="button" class="card-act-btn is-resume" data-card-act="resume" title="Resume job" aria-label="Resume">${icon(ICONS.play)}</button>`);
  } else if (state === "failed" || state === "cancelled") {
    parts.push(`<button type="button" class="card-act-btn is-retry" data-card-act="retry" title="Retry job" aria-label="Retry">${icon(ICONS.rotate)}</button>`);
  }
  const menuOpen = openCardMenuId === job.job_id;
  const dupDisabled = state === "running" ? " disabled" : "";
  parts.push(`
    <div class="job-card-menu-wrap" data-card-stop>
      <button type="button" class="card-act-btn" data-card-menu-toggle="${escapeHtml(job.job_id)}" title="More actions" aria-label="More actions" aria-expanded="${menuOpen ? "true" : "false"}">${icon(ICONS.more)}</button>
      <div class="job-card-popover" role="menu"${menuOpen ? "" : " hidden"}>
        <button type="button" class="popover-item" role="menuitem" data-card-act="duplicate"${dupDisabled}>${icon(ICONS.copy)}Duplicate&hellip;</button>
        <button type="button" class="popover-item is-danger" role="menuitem" data-card-act="delete">${icon(ICONS.trash)}Delete&hellip;</button>
      </div>
    </div>`);
  return `<div class="job-card-actions">${parts.join("")}</div>`;
}

function updateFilterChipCounts() {
  const counts = { all: allJobs.length, active: 0, paused: 0, stopped: 0, completed: 0, failed: 0, cancelled: 0 };
  allJobs.forEach((j) => {
    const s = jobState(j);
    if (s === "running" || s === "queued") counts.active++;
    else if (s === "paused") counts.paused++;
    else if (s === "stopped") counts.stopped++;
    else if (s === "completed") counts.completed++;
    else if (s === "failed") counts.failed++;
    else if (s === "cancelled") counts.cancelled++;
  });
  Object.entries(counts).forEach(([k, v]) => {
    const el = $(`fc-${k}`);
    if (el) el.textContent = v;
  });
}

function renderJobList() {
  renderSidebarJobs();
  updateFilterChipCounts();
  const toolbar = $("job-toolbar");
  const list = $("job-list");
  if (!allJobs.length) {
    if (toolbar) toolbar.hidden = true;
    // A first-run dashboard should say what the tool is for and offer the one
    // action that matters, rather than reporting an absence in a grey box.
    list.innerHTML = `
      <div class="empty-jobs">
        <div class="empty-jobs-icon">${icon(ICONS.film)}</div>
        <h3>No dubbing jobs yet</h3>
        <p>Start a job by pointing the studio at a video. It is transcribed, translated into Persian,
           dubbed with a neural voice, aligned to the original timing and muxed back into an MP4 —
           all locally on this machine.</p>
        <button type="button" class="btn btn-primary btn-lg" data-open-modal>
          ${icon(ICONS.film)}New Dubbing Job
        </button>
        <span class="empty-jobs-hint">Jobs are stored under the job directory and can be resumed at any time.</span>
      </div>`;
    // Created after bindEvents() ran, so the delegated opener is wired here.
    list.querySelectorAll("[data-open-modal]").forEach((b) => b.addEventListener("click", openModal));
    return;
  }

  if (toolbar) toolbar.hidden = false;
  const visibleJobs = filteredSortedJobs();
  if (!visibleJobs.length) {
    list.innerHTML = `
      <div class="empty-filtered">
        <p>No jobs match the current search or filter.</p>
        <button type="button" class="btn" id="btn-clear-job-filters">Clear filters</button>
      </div>`;
    const clearBtn = $("btn-clear-job-filters");
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        jobListFilter = "all";
        jobListSearch = "";
        const inp = $("job-search");
        if (inp) inp.value = "";
        document.querySelectorAll("#job-filter-chips .filter-chip").forEach((c) => {
          c.classList.toggle("is-active", c.dataset.filter === "all");
        });
        renderJobList();
      });
    }
    return;
  }

  list.innerHTML = visibleJobs.map((job) => {
    const state = jobState(job);
    const rawTitle = job.job_id || basename(job.input_path);
    const title = displayJobTitle(rawTitle);
    const srcLang = shortLangCode(job.source_language);
    const tgtLang = shortLangCode(job.target_language);
    const langTitle = `${languageName(job.source_language)} → ${languageName(job.target_language)}`;
    const voiceObj = compactVoiceLabel(jobVoiceLabel(job));
    const segCount = job.segment_count != null ? job.segment_count : null;
    const mode = pipelineMode(job);
    const modeLabel = mode !== "regular" ? pipelineModeLabel(mode) : "";
    const segOrMode = modeLabel && !segCount
      ? `<span class="m mode-chip">${icon(ICONS.zap)}${escapeHtml(modeLabel)}</span>`
      : segCount != null
        ? `<span class="m">${icon(ICONS.list)}${segCount} seg${segCount === 1 ? "" : "s"}</span>`
        : "";

    return `
      <article class="job-card state-${state}${job.job_id === activeJobId ? " is-active" : ""}" data-job="${escapeHtml(job.job_id)}"
               tabindex="0" role="button" aria-label="Open job ${escapeHtml(title)}">
        ${renderThumb(job)}
        <div class="job-body">
          <div class="job-head-line">
            <div class="job-title-row">
              ${STATE_ICON[state]}
              <span class="job-title" title="${escapeHtml(rawTitle)}">${escapeHtml(title)}</span>
            </div>
            <div class="job-right-meta">
              ${jobStatusBadge(job)}
              ${renderCardActions(job, state)}
            </div>
          </div>
          <div class="job-meta-row">
            <span class="m lang-chip" title="${escapeHtml(langTitle)}">${icon(ICONS.languages)}${escapeHtml(srcLang)} → ${escapeHtml(tgtLang)}</span>
            <span class="m" title="${job.updated_at ? escapeHtml(new Date(job.updated_at * 1000).toLocaleString()) : ""}">${escapeHtml(relativeTime(job.updated_at))}</span>
            ${segOrMode}
            ${voiceObj.text ? `<span class="m voice-meta" title="${escapeHtml(voiceObj.title)}">${icon(ICONS.mic)}${escapeHtml(voiceObj.text)}</span>` : ""}
          </div>
          ${renderStepDots(job)}
        </div>
      </article>`;
  }).join("");

  list.querySelectorAll(".job-thumb img").forEach((img) => {
    img.addEventListener("load", () => img.classList.add("is-loaded"));
    img.addEventListener("error", () => {
      const wrap = img.closest(".job-thumb");
      if (wrap) wrap.classList.remove("is-live");
      img.remove();
    });
  });

  list.querySelectorAll(".job-card").forEach((card) => {
    const jobId = card.dataset.job;
    const jobObj = allJobs.find((j) => j.job_id === jobId);
    const open = () => selectJob(jobId);
    card.addEventListener("click", (e) => {
      if (e.target.closest("[data-card-stop], [data-card-act]")) return;
      open();
    });
    card.addEventListener("keydown", (e) => {
      if (e.target.closest("[data-card-stop], [data-card-act]")) return;
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
    });
    card.querySelectorAll("[data-card-stop]").forEach((el) => {
      el.addEventListener("click", (e) => e.stopPropagation());
    });
    const menuBtn = card.querySelector("[data-card-menu-toggle]");
    if (menuBtn) {
      menuBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const nextOpen = openCardMenuId !== jobId;
        openCardMenuId = nextOpen ? jobId : null;
        list.querySelectorAll(".job-card-popover").forEach((p) => { p.hidden = true; });
        list.querySelectorAll("[data-card-menu-toggle]").forEach((b) => b.setAttribute("aria-expanded", "false"));
        if (nextOpen) {
          const pop = menuBtn.parentElement.querySelector(".job-card-popover");
          if (pop) pop.hidden = false;
          menuBtn.setAttribute("aria-expanded", "true");
        }
      });
    }
    card.querySelectorAll("[data-card-act]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (!jobObj) return;
        const act = btn.dataset.cardAct;
        openCardMenuId = null;
        const pop = card.querySelector(".job-card-popover");
        if (pop) pop.hidden = true;
        if (act === "resume" || act === "retry") {
          handleJobAction(act, jobObj);
        } else if (act === "duplicate") {
          openRerunModal(jobObj, "duplicate");
        } else if (act === "delete") {
          selectJob(jobId);
          setTimeout(() => {
            const delBtn = document.querySelector('#job-actions [data-action="delete"]');
            if (delBtn) openTypeConfirm(delBtn, jobObj);
          }, 120);
        }
      });
    });
  });
}

/* ----------------------------------------------------------- job detail --- */
function selectJob(jobId) {
  if (!jobId) return;
  activeJobId = jobId;
  // Reset per-job state so errors/segments from a previous job can never leak
  // into async callbacks before the new job's snapshot arrives (QA defect H-1).
  currentJob = null;
  activeJobFailedSegmentIds = [];
  expandedSegmentIds.clear();
  if (timelineInstance) timelineInstance.setFailedSegments([]);
  setView("job");
  renderJobList();

  const video = $("studio-video");
  if (video) { video.pause(); video.removeAttribute("src"); video.load(); }
  $("panel-player").hidden = true;
  $("panel-timeline").hidden = true;
  $("panel-segments").hidden = true;
  $("job-alert-slot").innerHTML = "";
  currentSegments = [];
  renderStepperPlaceholder();

  loadJobSegments(jobId);
  connectSSE(jobId);
}

function renderStepperPlaceholder() {
  $("pipeline-steps").innerHTML = "";
  $("pipeline-progress").style.width = "0%";
  $("pipeline-summary").textContent = "";
  $("job-title").textContent = "Loading…";
  $("job-id").textContent = "";
  $("job-meta").innerHTML = "";
  $("job-actions").innerHTML = "";
}

function startDownloadIndicator(jobId) {
  if (jobId && activeJobId && jobId !== activeJobId) return;
  if (isDownloading && downloadJobId === jobId) return;
  if (downloadTimer) {
    clearInterval(downloadTimer);
    downloadTimer = null;
  }
  isDownloading = true;
  downloadJobId = jobId;
  downloadSeconds = 0;
  const ind = $("download-indicator");
  if (ind) {
    ind.hidden = false;
    ind.textContent = `Downloading… (${downloadSeconds}s)`;
  }
  downloadTimer = setInterval(() => {
    downloadSeconds++;
    const el = $("download-indicator");
    if (el) {
      el.textContent = `Downloading… (${downloadSeconds}s)`;
    }
  }, 1000);

  const startBtn = $("btn-start-job");
  if (startBtn) startBtn.disabled = true;

  if (currentJob && (!jobId || currentJob.job_id === jobId)) {
    renderActions(currentJob, "running");
  }
}

function stopDownloadIndicator() {
  isDownloading = false;
  downloadJobId = null;
  if (downloadTimer) {
    clearInterval(downloadTimer);
    downloadTimer = null;
  }
  downloadSeconds = 0;
  const ind = $("download-indicator");
  if (ind) {
    ind.hidden = true;
    ind.textContent = "";
  }
  const startBtn = $("btn-start-job");
  if (startBtn) startBtn.disabled = false;
}

function connectSSE(jobId) {
  if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }

  setLive("sse");

  try {
    activeEventSource = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);

    const onChange = () => { pollJobStatus(jobId); loadJobList(); };

    activeEventSource.addEventListener("snapshot", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (payload.data) {
          if (payload.data.job_id && payload.data.job_id !== activeJobId) return;
          updateJobView(payload.data);
          if (payload.data.status === "DOWNLOADING") {
            startDownloadIndicator(payload.data.job_id);
          } else if (payload.data.status === "FAILED") {
            stopDownloadIndicator();
          }
        }
      } catch (err) { console.error("snapshot parse failed:", err); }
    });

    activeEventSource.addEventListener("download_started", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (!payload.job_id || payload.job_id === activeJobId) {
          startDownloadIndicator(payload.job_id || jobId);
        }
      } catch (_) {
        startDownloadIndicator(jobId);
      }
    });

    activeEventSource.addEventListener("download_completed", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (!payload.job_id || payload.job_id === activeJobId) {
          stopDownloadIndicator();
          onChange();
        }
      } catch (_) {
        stopDownloadIndicator();
        onChange();
      }
    });

    activeEventSource.addEventListener("job_failed", (e) => {
      stopDownloadIndicator();
      try {
        const payload = JSON.parse(e.data);
        if (payload.error && currentJob) {
          currentJob.status = "FAILED";
          currentJob.error = payload.error;
          updateJobView(currentJob);
        }
      } catch (_) { }
      onChange();
    });

    ["stage_completed", "stage_paused", "job_paused", "stage_failed", "stages_invalidated", "job_rerun"]
      .forEach((evt) => {
        activeEventSource.addEventListener(evt, (e) => {
          if (e && e.data) {
            try {
              const d = JSON.parse(e.data);
              if (d.type === "download_started" || d.event === "download_started") {
                startDownloadIndicator(d.job_id || jobId);
                return;
              }
              if (d.type === "download_completed" || d.event === "download_completed") {
                stopDownloadIndicator();
                onChange();
                return;
              }
              if (d.type === "job_failed" || d.event === "job_failed" || d.status === "FAILED" || (d.data && d.data.status === "FAILED")) {
                stopDownloadIndicator();
              }
            } catch (_) { }
          }
          onChange();
        });
      });
    // A re-run also rewrites project.json (target language, cleared target
    // text), so the segment list has to be re-read, not just the header.
    activeEventSource.addEventListener("job_rerun", () => loadJobSegments(jobId));
    // A duplicate is a new job, so the header/segment views must follow it.
    activeEventSource.addEventListener("job_duplicated", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (payload.job_id === activeJobId) {
          loadJobList();
          selectJob(payload.new_job_id);
        }
      } catch (err) { console.error("job_duplicated parse failed:", err); }
    });
    ["segment_updated", "manual_override_added"].forEach((evt) => {
      activeEventSource.addEventListener(evt, () => loadJobSegments(jobId));
    });
    activeEventSource.addEventListener("job_deleted", (e) => {
      try {
        const payload = JSON.parse(e.data);
        if (payload.job_id === activeJobId) { resetJobView(); loadJobList(); setView("dashboard"); }
      } catch (err) { console.error("job_deleted parse failed:", err); }
    });

    activeEventSource.onmessage = (e) => {
      if (e && e.data) {
        try {
          const d = JSON.parse(e.data);
          const t = d.type || d.event;
          if (t === "download_started") {
            startDownloadIndicator(d.job_id || jobId);
          } else if (t === "download_completed") {
            stopDownloadIndicator();
            onChange();
          } else if (t === "job_failed" || d.status === "FAILED" || (d.data && d.data.status === "FAILED")) {
            stopDownloadIndicator();
            if (d.data) updateJobView(d.data);
            else onChange();
          }
        } catch (_) { }
      }
    };

    activeEventSource.onerror = () => {
      setLive("polling");
      if (!pollTimer) {
        pollJobStatus(jobId);
        pollTimer = setInterval(() => pollJobStatus(jobId), POLL_INTERVAL_MS);
      }
    };
  } catch (err) {
    console.error("SSE connect failed:", err);
    setLive("polling");
    pollJobStatus(jobId);
    pollTimer = setInterval(() => pollJobStatus(jobId), POLL_INTERVAL_MS);
  }
}

async function pollJobStatus(jobId) {
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (!res.ok) return;
    const data = await res.json();
    if (!data.job || jobId !== activeJobId) return;
    updateJobView(data.job);
    if (!data.job.is_running && ["COMPLETED", "FAILED"].includes(data.job.status) && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
      loadJobList();
    }
  } catch (err) {
    console.error("Poll status failed:", err);
  }
}

function updateJobView(job) {
  currentJob = job;
  const state = jobState(job);
  const p = stageProgress(job);

  if (job.status === "DOWNLOADING") {
    startDownloadIndicator(job.job_id);
  } else if (job.status === "FAILED") {
    stopDownloadIndicator();
  } else if (job.status === "COMPLETED" || (job.completed_stages && job.completed_stages.length > 0)) {
    stopDownloadIndicator();
  }

  $("job-title").textContent = job.job_id || basename(job.input_path);
  $("job-id").textContent = basename(job.input_path);

  renderMetaChips(job, state);
  renderActions(job, state);
  renderAlert(job, state);
  renderStepper(job, p);
  renderPlayer(job);
  renderArtifacts(job);

  if (job.job_id === activeJobId) loadJobSegments(job.job_id, job.source_duration_ms);
}

/* ---- meta chips */
function pipelineMode(job) {
  return String((job && (job.pipeline_mode || (job.mode_meta && job.mode_meta.pipeline_mode))) || "regular")
    .trim()
    .toLowerCase();
}

function pipelineModeLabel(mode) {
  if (mode === "live_translate") return "Live Translate";
  if (mode === "live_segmented") return "Live Segmented";
  return "Regular";
}

function jobVoiceLabel(job) {
  const modeMeta = (job && job.mode_meta) || {};
  const liveAudio = modeMeta.live_translated_audio || {};
  const paramsVoice = String((job && job.params && job.params.voice) || "").trim().toLowerCase();
  const modelVoice = (job && job.models && job.models.voice) || null;
  const mode = pipelineMode(job);
  if (mode === "live_translate" && (liveAudio.voice_mode === "mirror" || paramsVoice === "auto")) {
    return "Auto Match";
  }
  const doneStages = (job && job.completed_stages) || [];
  if (paramsVoice === "auto" && (!modelVoice || modelVoice === "Kore") && !doneStages.includes("SEGMENTED")) {
    return "Auto Match";
  }
  return modelVoice || (paramsVoice === "auto" ? "Auto Match" : null);
}

function renderMetaChips(job, state) {
  const item = (ic, inner, opts = {}) => {
    const cls = ["meta-item", opts.className || ""].filter(Boolean).join(" ");
    const title = opts.title ? ` title="${escapeHtml(opts.title)}"` : "";
    return `<span class="${cls}"${title}>${icon(ic)}<span class="meta-item-body">${inner}</span></span>`;
  };
  const segCount = job.segment_count != null ? job.segment_count : currentSegments.length;
  const voice = jobVoiceLabel(job);
  const mode = pipelineMode(job);
  const isLiveMode = mode !== "regular";
  const modeIcon = mode === "regular" ? ICONS.grid : ICONS.zap;
  const normalizedState = state === "pending" ? "pending" : state;
  const updatedTitle = job.updated_at ? new Date(job.updated_at * 1000).toLocaleString() : "";

  const specs = [
    item(
      ICONS.languages,
      `<span class="meta-strong">${escapeHtml(languageName(job.source_language))}</span><span class="meta-arrow" aria-hidden="true">→</span><span class="meta-strong">${escapeHtml(languageName(job.target_language))}</span>`,
      { className: "meta-item-lang", title: "Source → target language" }
    ),
    item(
      modeIcon,
      `<span class="meta-strong">${escapeHtml(pipelineModeLabel(mode))}</span>`,
      { className: isLiveMode ? "meta-item-mode is-live" : "meta-item-mode", title: "Selected dubbing pipeline" }
    ),
    item(
      ICONS.clock,
      `<span class="meta-strong meta-num">${escapeHtml(humanDuration(job.source_duration_ms))}</span>`,
      { title: "Source duration" }
    ),
    item(
      ICONS.list,
      `<span class="meta-strong meta-num">${segCount}</span> <span class="meta-unit">segment${segCount === 1 ? "" : "s"}</span>`,
      { title: "Total segments" }
    ),
    voice
      ? item(
        ICONS.mic,
        `<span class="meta-strong">${escapeHtml(voice)}</span>`,
        { title: "Voice profile" }
      )
      : "",
  ].filter(Boolean).join("");

  $("job-meta").innerHTML = `
    <div class="job-meta-specs" role="group" aria-label="Job details">${specs}</div>
    <div class="job-meta-status" role="status" aria-live="polite">
      <span class="badge meta-status-badge badge-${normalizedState}">
        <span class="status-dot" aria-hidden="true"></span>
        ${escapeHtml(STATE_LABEL[state] || state)}
      </span>
      <span class="chip-rel"${updatedTitle ? ` title="Updated ${escapeHtml(updatedTitle)}"` : ""}>${escapeHtml(relativeTime(job.updated_at))}</span>
    </div>
  `;
}

/* ---- action buttons: only the actions this backend actually supports */

/**
 * Inline confirmation for the irreversible job actions.
 *
 * A native confirm() cannot be themed and drops light chrome into the middle of
 * the dark surface, so both actions confirm in place instead. They are not
 * equally dangerous, so they do not get the same friction:
 *
 *   cancel — recoverable. Re-arms its own button for a few seconds; a second
 *            click commits. Cancelling stops the pipeline but leaves every
 *            completed stage cached on disk, and the job can be resumed.
 *
 *   delete — unrecoverable. `delete_job()` hard-unlinks the job directory, the
 *            source video and the rendered output; there is no Recycle Bin and
 *            no undo. A mis-aimed click destroys paid API work and manual QA
 *            decisions, and no amount of *speed* on the user's part is an
 *            acceptable defence against that, so the user must type the job's
 *            exact id first. The browser-side guard in
 *            scripts/studio_destructive_guard.js covers scripted checks; this
 *            covers the human clicking the button.
 */

const CONFIRM_WINDOW_MS = 5000;
let confirmTimer = null;

/* The type-to-confirm rule itself lives in studio_delete_confirm.js so the
   suite can test the exact comparison that ships. It is loaded by index.html
   ahead of this file; these bindings keep the rest of the controller reading
   naturally, and the .d.ts-free fallback keeps the page working if the script
   ever fails to load rather than throwing on an undefined global. */
const jobDisplayId = window.studioDeleteConfirm
  ? window.studioDeleteConfirm.jobDisplayId
  : (job) => (job && (job.job_id || basename(job.input_path))) || "";
const deleteConfirmMatches = window.studioDeleteConfirm
  ? window.studioDeleteConfirm.deleteConfirmMatches
  : (typed, expected) => typeof typed === "string" && typed === String(expected);
/* Builds the confirmed delete URL. The server enforces the same exact-match
   rule independently, so this parameter is what makes the request legal — the
   client is not asking permission, it is supplying the proof the endpoint
   demands. Falling back to the same string keeps a missing script from turning
   every delete into a 400. */
const deleteUrl = window.studioDeleteConfirm
  ? window.studioDeleteConfirm.deleteUrl
  : (jobId, confirmation, action) => {
    const path = "/api/jobs/" + encodeURIComponent(jobId) + (action ? "/" + action : "");
    return path + "?confirm=" + encodeURIComponent(confirmation);
  };

/** Close any open inline confirmation, restoring every touched control. */
function disarmConfirm() {
  if (confirmTimer) { clearTimeout(confirmTimer); confirmTimer = null; }
  document.querySelectorAll(".is-confirming").forEach((btn) => {
    btn.classList.remove("is-confirming");
    btn.innerHTML = btn.dataset.idleHtml || btn.innerHTML;
    btn.title = btn.dataset.idleTitle || "";
    if (btn.dataset.idleLabel) btn.setAttribute("aria-label", btn.dataset.idleLabel);
    else btn.removeAttribute("aria-label");
    delete btn.dataset.idleHtml;
    delete btn.dataset.idleTitle;
    delete btn.dataset.idleLabel;
  });
  document.querySelectorAll(".confirm-keep").forEach((el) => el.remove());
  const panel = document.querySelector(".confirm-type-panel");
  if (panel) panel.remove();
  const field = document.querySelector(".confirm-type-field");
  if (field) {
    field.value = "";
    field.disabled = true;
  }
  const commit = document.querySelector("[data-confirm-commit]");
  if (commit) commit.disabled = true;
}

/** The lighter, two-step confirmation used by Cancel. */
function armConfirm(btn, label, title) {
  disarmConfirm();

  btn.dataset.idleHtml = btn.innerHTML;
  btn.dataset.idleTitle = btn.title || "";
  btn.dataset.idleLabel = btn.getAttribute("aria-label") || "";
  btn.classList.add("is-confirming");
  btn.innerHTML = `${icon(ICONS.alert)}${escapeHtml(label)}`;
  btn.title = title;
  btn.setAttribute("aria-label", label);

  const keep = document.createElement("button");
  keep.type = "button";
  keep.className = "confirm-keep";
  keep.textContent = "Keep";
  keep.title = "Dismiss — leave this job untouched";
  keep.addEventListener("click", disarmConfirm);
  btn.insertAdjacentElement("afterend", keep);

  confirmTimer = setTimeout(disarmConfirm, CONFIRM_WINDOW_MS);
  btn.focus();
}

/** Enable the commit button only on an exact match. */
function syncDeleteConfirmState(panel) {
  if (!panel) return;
  const field = panel.querySelector(".confirm-type-field");
  const commit = panel.querySelector("[data-confirm-commit]");
  const hint = panel.querySelector(".confirm-type-hint");
  if (!field || !commit) return;

  const expected = panel.dataset.confirmExpected || "";
  const typed = field.value;
  const matches = deleteConfirmMatches(typed, expected);

  commit.disabled = !matches;
  field.classList.toggle("is-match", matches);
  if (hint) {
    hint.textContent = matches
      ? "Match confirmed."
      : `Type ${expected} exactly to enable deletion.`;
    hint.classList.toggle("is-match", matches);
  }
}

/**
 * The heavier, type-to-confirm panel used by Delete.
 *
 * Rendered inline directly under the action row so the identifier, the warning
 * and the field are all in one place — the user never has to scroll up to find
 * what to type.
 */
function openTypeConfirm(btn, job) {
  disarmConfirm();

  const expected = jobDisplayId(job);
  const title = job.job_id || basename(job.input_path);
  const rows = (currentJob && currentJob.segment_count) || currentSegments.length || 0;

  btn.dataset.idleHtml = btn.innerHTML;
  btn.dataset.idleTitle = btn.title || "";
  btn.dataset.idleLabel = btn.getAttribute("aria-label") || "";
  btn.classList.add("is-confirming");
  btn.innerHTML = `${icon(ICONS.trash)}Delete`;
  btn.title = "Type the job name below to enable permanent deletion";
  btn.setAttribute("aria-label", "Delete job — confirmation required");

  const panel = document.createElement("div");
  panel.className = "confirm-type-panel";
  panel.dataset.confirmExpected = expected;
  panel.setAttribute("role", "group");
  panel.setAttribute("aria-label", "Confirm permanent deletion");
  const fieldId = `confirm-type-field-${expected}`;
  const hintId = `confirm-type-hint-${expected}`;
  panel.innerHTML = `
    <div class="confirm-type-head">
      <div class="confirm-type-icon" aria-hidden="true">${icon(ICONS.alert)}</div>
      <div class="confirm-type-head-copy">
        <div class="confirm-type-title">Permanently delete <b>${escapeHtml(title)}</b>?</div>
        <div class="confirm-type-sub">This removes the source video, dubbed output, and every transcript, translation, TTS chunk, and alignment file. This action cannot be undone.</div>
      </div>
    </div>
    <div class="confirm-type-body">
      <div class="confirm-type-label-row">
        <label class="confirm-type-label" for="${escapeHtml(fieldId)}">
          Type <code class="confirm-type-id" title="${escapeHtml(expected)}">${escapeHtml(expected)}</code> to confirm
        </label>
        <button type="button" class="confirm-copy-btn" data-confirm-copy title="Copy job ID to clipboard">${icon(ICONS.copy)}<span>Copy ID</span></button>
      </div>
      <div class="confirm-type-row">
        <input class="input confirm-type-field" id="${escapeHtml(fieldId)}"
               type="text" autocomplete="off" autocapitalize="off" autocorrect="off"
               spellcheck="false" placeholder="Type exact job ID here…"
               aria-describedby="${escapeHtml(hintId)}">
        <div class="confirm-type-actions">
          <button type="button" class="btn" data-confirm-cancel>Keep job</button>
          <button type="button" class="btn btn-danger" data-confirm-commit disabled>${icon(ICONS.trash)}Delete permanently</button>
        </div>
      </div>
      <div class="confirm-type-hint" id="${escapeHtml(hintId)}">Type ${escapeHtml(expected)} exactly to enable deletion.</div>
    </div>`;

  // Place full-width directly below the job header so the back button, title,
  // and action buttons are never squeezed inside the header grid.
  const header = btn.closest(".job-head");
  if (header && header.parentElement) {
    header.insertAdjacentElement("afterend", panel);
  } else {
    const host = btn.closest(".job-head-actions") || btn.parentElement;
    host.appendChild(panel);
  }

  const field = panel.querySelector(".confirm-type-field");
  const commit = panel.querySelector("[data-confirm-commit]");
  const cancel = panel.querySelector("[data-confirm-cancel]");
  const copyBtn = panel.querySelector("[data-confirm-copy]");

  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(expected);
        copyBtn.classList.add("is-copied");
        const span = copyBtn.querySelector("span");
        if (span) span.textContent = "Copied";
        setTimeout(() => {
          copyBtn.classList.remove("is-copied");
          if (span) span.textContent = "Copy ID";
        }, 1600);
      } catch (_err) {
        // Fallback: select the code element text so the user can Ctrl+C.
        const idEl = panel.querySelector(".confirm-type-id");
        if (idEl && window.getSelection) {
          const range = document.createRange();
          range.selectNodeContents(idEl);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
        }
      }
    });
  }

  field.addEventListener("input", () => syncDeleteConfirmState(panel));
  // Enter in the field commits, but only once the text matches exactly.
  field.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      if (!commit.disabled) commit.click();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      disarmConfirm();
    }
  });
  cancel.addEventListener("click", disarmConfirm);
  commit.addEventListener("click", () => {
    // Re-check at the point of firing, not only in the input handler: the
    // enabled attribute is a UI affordance, this is the actual gate.
    if (!deleteConfirmMatches(field.value, expected)) {
      syncDeleteConfirmState(panel);
      return;
    }
    disarmConfirm();
    handleJobAction("delete", job, field.value);
  });

  syncDeleteConfirmState(panel);
  field.focus();
}

/** One entry point for every action button in the job header. */
function onJobActionClick(btn, job) {
  const action = btn.dataset.action;
  if (action === "delete") {
    if (btn.classList.contains("is-confirming")) { btn.focus(); return; }
    openTypeConfirm(btn, job);
    return;
  }
  if (btn.classList.contains("is-confirming")) {
    disarmConfirm();
    handleJobAction(action, job);
    return;
  }
  if (action === "cancel") {
    if (isDownloading) {
      handleJobAction(action, job);
      return;
    }
    armConfirm(btn, "Confirm cancel?",
      `Cancels \"${job.job_id}\". Completed stages stay cached on disk. Click again to confirm, or press Escape.`);
    return;
  }
  if (action === "rerun" || action === "duplicate") {
    // Both discard stages and spend quota. A duplicate additionally forks the
    // job's media paths, so both take the two-click gate.
    const duplicating = action === "duplicate";
    armConfirm(
      btn,
      duplicating ? "Duplicate this job?" : "Re-run this job?",
      duplicating
        ? `Opens the duplicate form for \"${job.job_id}\". A new job is created and re-run; this one is left untouched.`
        : `Opens the re-run form for \"${job.job_id}\". The stages your new settings invalidate will be discarded and redone.`
    );
    return;
  }
  handleJobAction(action, job);
}

function renderActions(job, state) {
  const jid = encodeURIComponent(job.job_id);
  const btns = [];

  if (state === "running") {
    if (!isDownloading) {
      btns.push(`<button type="button" class="btn btn-warning" data-action="pause">${icon(ICONS.pause)}Pause</button>`);
    }
    btns.push(`<button type="button" class="btn btn-danger" data-action="cancel" id="btn-cancel-job">${icon(ICONS.x)}Cancel</button>`);
  } else if (state === "paused" || state === "stopped") {
    btns.push(`<button type="button" class="btn btn-success" data-action="resume">${icon(ICONS.play)}Resume</button>`);
    btns.push(`<button type="button" class="btn btn-danger" data-action="cancel">${icon(ICONS.x)}Cancel</button>`);
  } else if (state === "failed" || state === "cancelled") {
    btns.push(`<button type="button" class="btn btn-primary" data-action="retry">${icon(ICONS.rotate)}Retry</button>`);
    if (job.failed_stage) {
      btns.push(`<button type="button" class="btn btn-warning" data-action="retry-stage">${icon(ICONS.rotate)}Retry ${escapeHtml(shortStageName(job.failed_stage))}</button>`);
    }
  } else if (state === "completed") {
    const outName = basename(job.output_path) || `${job.job_id}_dubbed.mp4`;
    btns.push(`<a class="btn btn-success" data-action="download" href="/media/${jid}/final" download="${escapeHtml(outName)}">${icon(ICONS.download)}Download</a>`);
  }

  // Offered for every settled state, including completed — re-dubbing a finished
  // job into another language or voice is the main use for this. Never while the
  // job is already running: a re-run rewrites the manifest the run is reading.
  if (state !== "running") {
    btns.push(`<button type="button" class="btn" data-action="duplicate" title="Fork this job into a new one and re-run the copy. This job is left exactly as it is.">${icon(ICONS.copy)}Duplicate&hellip;</button>`);
    btns.push(`<button type="button" class="btn" data-action="rerun" title="Re-run with a different target language, voice, or other settings — reusing the stages those settings do not affect">${icon(ICONS.rotate)}Re-run&hellip;</button>`);
  }

  btns.push(`<button type="button" class="btn btn-danger btn-icon" data-action="delete" aria-label="Delete job" title="Delete this job and all its files">${icon(ICONS.trash)}</button>`);

  // A re-render replaces the buttons, so any armed confirmation goes with them.
  disarmConfirm();
  $("job-actions").innerHTML = btns.join("");
  $("job-actions").querySelectorAll("[data-action]").forEach((btn) => {
    // Keyboard activation (Enter/Space on a focused button) fires `click`, so
    // the same gate applies however the button was activated.
    btn.addEventListener("click", () => onJobActionClick(btn, job));
  });
}

function shortStageName(id) {
  const s = PIPELINE_STAGES.find((x) => x.id === id);
  return s ? s.short : id;
}

/**
 * @param {string} action
 * @param {object} job
 * @param {string} [confirmation] exact user-typed text, required for delete
 */
async function handleJobAction(action, job, confirmation) {
  const jid = encodeURIComponent(job.job_id);
  try {
    if (action === "pause") {
      await fetch(`/api/jobs/${jid}/pause`, { method: "POST" });
      toast("Job paused");
    } else if (action === "resume" || action === "retry") {
      await fetch(`/api/jobs/${jid}/resume`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
      });
      toast("Job resumed from its last completed stage");
    } else if (action === "retry-stage") {
      await fetch(`/api/jobs/${jid}/resume`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force_stage: job.failed_stage }),
      });
      toast(`Re-running from ${shortStageName(job.failed_stage)}`);
    } else if (action === "cancel") {
      // Reached only after the inline confirmation has been armed and clicked.
      await fetch(`/api/jobs/${jid}/cancel`, { method: "POST" });
      toast("Job cancelled");
    } else if (action === "rerun" || action === "duplicate") {
      // Reached only after the inline confirmation has been armed and clicked.
      // The form is prefilled from the job's recorded parameters; nothing is
      // sent to the server until it is submitted.
      openRerunModal(job, action);
      return;
    } else if (action === "delete") {
      // `confirmation` is the exact string typed in the panel, forwarded so
      // deleteJob() can re-verify it independently of the button's state.
      await deleteJob(job.job_id, confirmation);
      return;
    }
    pollJobStatus(job.job_id);
    loadJobList();
  } catch (err) {
    console.error(`${action} failed:`, err);
    toast(`${action} failed: ${err.message}`, "error");
  }
}

/* ---- failure alert */
function renderAlert(job, state) {
  const slot = $("job-alert-slot");

  // Clear any prior job's failed segment state whenever the rendered job is
  // not actively in a failed state with an error message (QA defect H-1).
  if (state !== "failed" || !job.error) {
    activeJobFailedSegmentIds = [];
    if (timelineInstance) timelineInstance.setFailedSegments([]);
  }

  // A cancelled job also carries an `error` string ("Cancelled by user"), but it
  // is not a pipeline failure — report it neutrally instead of as a red alert.
  if (state === "cancelled") {
    slot.innerHTML = job.error ? `
      <div class="alert alert-neutral">
        <div class="alert-icon neutral">${icon(ICONS.pause)}</div>
        <div class="alert-content">
          <div class="alert-title"><span>Job cancelled</span></div>
          <div class="alert-msg neutral-msg">${escapeHtml(parseError(job.error).message)}</div>
        </div>
      </div>` : "";
    return;
  }

  if (state !== "failed" || !job.error) { slot.innerHTML = ""; return; }

  const { code, message } = parseError(job.error);
  const stage = PIPELINE_STAGES.find((s) => s.id === job.failed_stage);
  const segIds = extractSegmentIdsFromError(job.error);
  activeJobFailedSegmentIds = segIds;
  if (timelineInstance) timelineInstance.setFailedSegments(segIds);

  const seg = segIds.length ? currentSegments.find((s) => s.id === segIds[0]) : null;
  const segRef = seg
    ? `<span class="alert-ref-label">Failed segment</span><span class="alert-ref-id">#${escapeHtml(seg.id)}</span><span class="alert-ref-sep">·</span><span>${escapeHtml(formatClockMs(seg.start_ms))} → ${escapeHtml(formatClockMs(seg.end_ms))}</span><span class="alert-ref-dur">(${escapeHtml(humanDuration(seg.end_ms - seg.start_ms))})</span>`
    : segIds.length ? `<span class="alert-ref-label">Failed segments</span><span class="alert-ref-id">${escapeHtml(segIds.map((s) => `#${s}`).join(", "))}</span>` : "";

  slot.innerHTML = `
    <div class="alert alert-error">
      <div class="alert-icon">${icon(ICONS.alert)}</div>
      <div class="alert-content">
        <div class="alert-title">
          <span>Pipeline failed at ${escapeHtml(stage ? stage.name : job.failed_stage || "unknown stage")}</span>
          ${code ? `<span class="error-code">${escapeHtml(code)}</span>` : ""}
        </div>
        <div class="alert-msg">${linkifySegmentErrorText(message)}</div>
        ${segRef ? `<div class="alert-ref">${segRef}</div>` : ""}
        <div class="alert-actions">
          ${seg ? `<button type="button" class="btn btn-warning" data-action="alert-regen" data-seg="${escapeHtml(seg.id)}">${icon(ICONS.rotate)}Regenerate ${escapeHtml(seg.id)}</button>` : ""}
          ${seg ? `<button type="button" class="btn btn-success" data-action="alert-approve" data-seg="${escapeHtml(seg.id)}">${icon(ICONS.checkCircle)}Accept alignment</button>` : ""}
          <button type="button" class="btn btn-primary" data-action="alert-retry">${icon(ICONS.rotate)}Retry ${escapeHtml(shortStageName(job.failed_stage))} stage</button>
        </div>
      </div>
    </div>`;

  slot.querySelector('[data-action="alert-retry"]').addEventListener("click", () => handleJobAction("retry-stage", job));
  const regen = slot.querySelector('[data-action="alert-regen"]');
  if (regen) regen.addEventListener("click", () => regenerateSegment(regen.dataset.seg));
  const approve = slot.querySelector('[data-action="alert-approve"]');
  if (approve) approve.addEventListener("click", () => approveAlignment(approve.dataset.seg));
  slot.querySelectorAll(".err-seg-link").forEach((a) => {
    a.addEventListener("click", (e) => { e.preventDefault(); expandAndScrollToSegment(a.dataset.segLink); });
  });
}

/* ---- pipeline stepper (vertical, Design 1 SUB-001) */
function renderStepper(job, p) {
  const wrap = $("pipeline-steps");
  const state = p.state;

  wrap.innerHTML = PIPELINE_STAGES.map((stage, i) => {
    let cls = "";
    let inner = `<span>${i + 1}</span>`;
    let statusLine = "Pending";
    let title = `${stage.name} — ${stage.desc}`;
    if (p.failedStage === stage.id) {
      cls = "is-failed";
      inner = icon(ICONS.alert);
      statusLine = "Failed at this stage";
    } else if (p.done.has(stage.id)) {
      cls = "is-done";
      inner = icon(ICONS.checkCircle);
      statusLine = "Complete · verified";
    } else if (p.skipped && p.skipped.has(stage.id)) {
      cls = "is-skipped";
      inner = `<span>—</span>`;
      statusLine = "Skipped in this mode";
      title = `${stage.name} — skipped in ${pipelineMode(job)} mode`;
    } else if (state === "running" && stage.id === p.currentId) {
      cls = "is-current";
      inner = "";
      statusLine = "In progress…";
    } else if ((state === "paused" || state === "stopped") && stage.id === p.currentId) {
      statusLine = state === "paused" ? "Paused here" : "Stopped here";
    }
    const label = stage.short;
    return `
      <div class="pstep ${cls}" title="${escapeHtml(title)}">
        <div class="pstep-marker"><div class="pstep-dot">${inner}</div></div>
        <div class="pstep-body">
          <div class="pstep-label">${escapeHtml(label)}</div>
          <div class="pstep-sub">${escapeHtml(statusLine)}</div>
        </div>
      </div>`;
  }).join("");

  const fill = $("pipeline-progress");
  fill.style.width = `${p.percent}%`;
  fill.className = `progress-fill${state === "failed" ? " is-failed" : state === "completed" ? " is-done" : ""}`;

  const summary = $("pipeline-summary");
  if (state === "completed") {
    const label = p.doneCount < p.total ? `${p.doneCount}/${p.total} verified` : `${p.doneCount}/${p.total} · Completed`;
    summary.innerHTML = `<span class="badge badge-completed">${label}</span>`;
  } else if (state === "failed") {
    summary.innerHTML = `<span class="badge badge-failed">Failed</span>`;
  } else if (state === "paused") {
    summary.innerHTML = `<span class="badge badge-warning">Paused</span>`;
  } else if (state === "stopped") {
    summary.innerHTML = `<span class="badge badge-stopped">Stopped · ${p.percent}%</span>`;
  } else if (state === "cancelled") {
    summary.innerHTML = `<span class="badge badge-cancelled">Cancelled</span>`;
  } else {
    summary.innerHTML = `<span class="badge badge-running">${p.percent}%</span>`;
  }
}

/* ---- media player */
const AUDIO_EXTENSIONS = /\.(wav|mp3|m4a|aac|ogg|opus|flac|wma)(?:[?#].*)?$/i;

function isAudioOnlyPath(name) {
  return Boolean(name && AUDIO_EXTENSIONS.test(String(name)));
}

function setPlayerAudioOnly(audioOnly) {
  const wrap = document.querySelector("#panel-player .player-wrap");
  if (wrap) wrap.classList.toggle("is-audio-only", Boolean(audioOnly));
  const fullBtn = $("pc-full");
  if (fullBtn) fullBtn.hidden = Boolean(audioOnly);
}

function resolvePlayerTrackInfo(job, tabKey) {
  const artifacts = (job && job.artifacts) || {};
  const inputPath = (job && job.input_path) || "";
  const inputIsVideo =
    job && typeof job.source_is_video === "boolean"
      ? job.source_is_video
      : !isAudioOnlyPath(inputPath);

  if (tabKey === "final") {
    const displayName = artifacts.final || "output/final.mp4";
    return {
      tabKey: "final",
      mediaKey: "final",
      displayName,
      audioOnly: !inputIsVideo || isAudioOnlyPath(displayName),
    };
  }
  if (tabKey === "mixed") {
    return {
      tabKey: "mixed",
      mediaKey: "mixed",
      displayName: artifacts.mixed || "mix/mixed.wav",
      audioOnly: true,
    };
  }
  if (tabKey === "source") {
    if (job && job.has_source_video) {
      return {
        tabKey: "source",
        mediaKey: "source_video",
        displayName: job.source_media_name || "source video",
        audioOnly: false,
      };
    }
    const fallbackName = artifacts.source_audio || artifacts.audio || "source/audio.wav";
    return {
      tabKey: "source",
      mediaKey: "source",
      displayName: fallbackName,
      audioOnly: true,
    };
  }
  return {
    tabKey,
    mediaKey: tabKey,
    displayName: tabKey,
    audioOnly: isAudioOnlyPath(tabKey),
  };
}

function renderPlayer(job) {
  const panel = $("panel-player");
  const artifacts = job.artifacts || {};
  const tracks = [
    ["final", Boolean(artifacts.final)],
    ["mixed", Boolean(artifacts.mixed)],
    ["source", Boolean(job.has_source_video || artifacts.source_audio || artifacts.audio)],
  ].filter(([, ok]) => ok);

  if (!tracks.length) { panel.hidden = true; return; }

  panel.hidden = false;
  const video = $("studio-video");
  document.querySelectorAll("#track-tabs .track-tab").forEach((t) => {
    t.hidden = !tracks.some(([k]) => k === t.dataset.track);
  });

  if (video && !video.getAttribute("src")) {
    const preferred = tracks.find(([k]) => k === "final") || tracks[0];
    const info = resolvePlayerTrackInfo(job, preferred[0]);
    loadMediaTrack(info.tabKey, info.displayName, { mediaKey: info.mediaKey, audioOnly: info.audioOnly });
  }
}

  function loadMediaTrack(trackKey, displayName, opts = {}) {
    if (!activeJobId) return;
    const mediaKey = opts.mediaKey || trackKey;
    const audioOnly = typeof opts.audioOnly === "boolean" ? opts.audioOnly : isAudioOnlyPath(displayName || mediaKey);
    currentTrack = trackKey;
    const video = $("studio-video");
    if (!video) return;

    document.querySelectorAll("#track-tabs .track-tab").forEach((t) => {
      t.classList.toggle("is-active", t.dataset.track === trackKey);
    });

    setPlayerAudioOnly(audioOnly);

    const url = `/media/${encodeURIComponent(activeJobId)}/${encodeURIComponent(mediaKey)}`;
    const ph = $("player-placeholder");
    if (ph) ph.hidden = true;
    video.hidden = false;
    video.dataset.expectedAudioOnly = audioOnly ? "1" : "0";
    video.src = url;
    video.load();
    $("player-track-name").textContent = displayName || trackKey;
    if (waveformInstance) waveformInstance.loadAudio(url);
  }

  function playMediaArtifact(relPath) {
    if (!activeJobId) return;
    $("panel-player").hidden = false;
    loadMediaTrack(relPath, relPath, { mediaKey: relPath, audioOnly: isAudioOnlyPath(relPath) });
    $("panel-player").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  /* ---- media player controls ----------------------------------------------
   * The native <video controls> bar renders light chrome that clashes with the
   * dark page, so the control surface is reimplemented here to match the design
   * system tokens. Keeps: play/pause, scrub, mute, speed, fullscreen. */
  const PLAYER_RATES = [1, 1.25, 1.5, 0.75];

  const PLAYER_GLYPHS = {
    play: '<path d="M8 5.14v13.72a1 1 0 0 0 1.54.84l10.28-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z" fill="currentColor" stroke="none"/>',
    pause: '<path d="M7 4h3.5v16H7zM13.5 4H17v16h-3.5z" fill="currentColor" stroke="none"/>',
    volumeOn: '<path d="M11 5L6.5 9H3v6h3.5L11 19V5z" fill="currentColor"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/>',
    volumeOff: '<path d="M11 5L6.5 9H3v6h3.5L11 19V5z" fill="currentColor"/><path d="M22 9l-5 6M17 9l5 6"/>',
    fullscreen: '<path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M3 16v3a2 2 0 0 0 2 2h3M16 21h3a2 2 0 0 0 2-2v-3"/>',
    fullscreenExit: '<path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M3 16h3a2 2 0 0 1 2 2v3M16 21v-3a2 2 0 0 1 2-2h3"/>',
  };

  function playerSvg(inner) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${inner}</svg>`;
  }

  function initPlayerControls() {
    const video = $("studio-video");
    const bar = $("player-controls");
    if (!video || !bar) return;

    const playBtn = $("pc-play");
    const timeEl = $("pc-time");
    const seek = $("pc-seek");
    const fill = $("pc-seek-fill");
    const buffer = $("pc-seek-buffer");
    const knob = $("pc-seek-knob");
    const muteBtn = $("pc-mute");
    const rateBtn = $("pc-rate");
    const fullBtn = $("pc-full");

    const fmt = (s) => {
      if (!isFinite(s) || s < 0) s = 0;
      const m = Math.floor(s / 60);
      return `${m}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
    };

    const paintProgress = () => {
      const d = video.duration || 0;
      const pct = d ? (video.currentTime / d) * 100 : 0;
      fill.style.width = `${pct}%`;
      knob.style.left = `${pct}%`;
      timeEl.textContent = `${fmt(video.currentTime)} / ${fmt(d)}`;
      seek.setAttribute("aria-valuenow", String(Math.round(pct)));
      seek.setAttribute("aria-valuetext", `${fmt(video.currentTime)} of ${fmt(d)}`);
    };

    const paintPlay = () => {
      const playing = !video.paused && !video.ended;
      playBtn.innerHTML = playerSvg(playing ? PLAYER_GLYPHS.pause : PLAYER_GLYPHS.play);
      playBtn.setAttribute("aria-label", playing ? "Pause" : "Play");
    };

    const paintMute = () => {
      const muted = video.muted || video.volume === 0;
      muteBtn.innerHTML = playerSvg(muted ? PLAYER_GLYPHS.volumeOff : PLAYER_GLYPHS.volumeOn);
      muteBtn.setAttribute("aria-label", muted ? "Unmute" : "Mute");
    };

    const paintFull = () => {
      const on = Boolean(document.fullscreenElement);
      fullBtn.innerHTML = playerSvg(on ? PLAYER_GLYPHS.fullscreenExit : PLAYER_GLYPHS.fullscreen);
      fullBtn.setAttribute("aria-label", on ? "Exit fullscreen" : "Fullscreen");
    };

    video.addEventListener("loadedmetadata", () => {
      const ph = $("player-placeholder");
      if (ph) ph.hidden = true;
      video.hidden = false;
      bar.hidden = false;
      if (video.dataset.expectedAudioOnly !== "1" && video.videoWidth === 0) {
        setPlayerAudioOnly(true);
      }
      paintProgress();
      paintPlay();
    });
    video.addEventListener("error", () => {
      const ph = $("player-placeholder");
      if (ph && video.getAttribute("src")) {
        video.hidden = true;
        ph.hidden = false;
      }
    });
    video.addEventListener("timeupdate", paintProgress);
    video.addEventListener("progress", () => {
      if (!video.duration || !video.buffered || !video.buffered.length) return;
      buffer.style.width = `${(video.buffered.end(video.buffered.length - 1) / video.duration) * 100}%`;
    });
    ["play", "pause", "ended", "emptied"].forEach((evt) => video.addEventListener(evt, paintPlay));
    ["volumechange", "loadeddata"].forEach((evt) => video.addEventListener(evt, paintMute));
    document.addEventListener("fullscreenchange", paintFull);

    const toggle = () => { if (video.paused) video.play().catch(() => { }); else video.pause(); };
    playBtn.addEventListener("click", toggle);
    video.addEventListener("click", toggle);
    video.addEventListener("dblclick", () => fullBtn.click());

    muteBtn.addEventListener("click", () => { video.muted = !video.muted; });

    rateBtn.addEventListener("click", () => {
      const i = PLAYER_RATES.indexOf(video.playbackRate);
      const next = PLAYER_RATES[(i + 1) % PLAYER_RATES.length] || 1;
      video.playbackRate = next;
      rateBtn.textContent = `${next}×`;
    });

    fullBtn.addEventListener("click", () => {
      const wrap = video.closest(".player-wrap");
      if (!wrap) return;
      if (document.fullscreenElement) document.exitFullscreen();
      else if (wrap.requestFullscreen) wrap.requestFullscreen().catch(() => { });
    });

    /* --- scrubbing: pointer drag plus keyboard, since there is no native bar --- */
    const seekToClientX = (clientX) => {
      const rect = seek.getBoundingClientRect();
      if (!rect.width) return;
      const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      if (video.duration) video.currentTime = ratio * video.duration;
    };
    let scrubbing = false;
    seek.addEventListener("pointerdown", (e) => {
      scrubbing = true;
      try { seek.setPointerCapture(e.pointerId); } catch (_) { /* older engines */ }
      seekToClientX(e.clientX);
      e.preventDefault();
    });
    seek.addEventListener("pointermove", (e) => { if (scrubbing) seekToClientX(e.clientX); });
    const endScrub = (e) => {
      if (!scrubbing) return;
      scrubbing = false;
      try { seek.releasePointerCapture(e.pointerId); } catch (_) { /* noop */ }
    };
    seek.addEventListener("pointerup", endScrub);
    seek.addEventListener("pointercancel", endScrub);

    seek.addEventListener("keydown", (e) => {
      const d = video.duration || 0;
      if (e.key === "ArrowRight") { video.currentTime = Math.min(d, video.currentTime + 5); e.preventDefault(); }
      else if (e.key === "ArrowLeft") { video.currentTime = Math.max(0, video.currentTime - 5); e.preventDefault(); }
      else if (e.key === "Home") { video.currentTime = 0; e.preventDefault(); }
      else if (e.key === "End" && d) { video.currentTime = d; e.preventDefault(); }
      else if (e.key === " " || e.key === "Enter") { toggle(); e.preventDefault(); }
    });

    paintFull();
    paintMute();
  }

  /* ---- artifacts */
  function renderArtifacts(job) {
    const entries = Object.entries(job.artifacts || {});
    $("artifacts-count").textContent = entries.length;
    $("artifacts-hint").textContent = entries.length
      ? `${entries.length} stage output${entries.length === 1 ? "" : "s"} re-confirmed on disk for this job.`
      : "Nothing verified on disk yet.";
    const list = $("artifacts-list");
    if (!entries.length) {
      list.innerHTML = "";
      return;
    }
    list.innerHTML = entries.map(([k, v]) => {
      const norm = String(v).replace(/\\/g, "/");
      const isMedia = /\.(mp4|wav|m4a|mp3|mkv)$/i.test(norm);
      return `<div class="artifact-pill${isMedia ? " clickable" : ""}"${isMedia ? ` data-media="${escapeHtml(norm)}"` : ""}>
      <span class="key">${escapeHtml(k)}</span>
      <span class="val">${escapeHtml(norm)}</span>
    </div>`;
    }).join("");
    list.querySelectorAll("[data-media]").forEach((el) => {
      el.addEventListener("click", () => playMediaArtifact(el.dataset.media));
    });
  }

  /* ---- segments */
  async function loadJobSegments(jobId, durationMs) {
    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/segments`);
      if (!res.ok || jobId !== activeJobId) return;
      const data = await res.json();
      if (jobId !== activeJobId) return;
      currentSegments = data.segments || [];

      const hasSegs = currentSegments.length > 0;
      $("panel-timeline").hidden = !hasSegs;
      $("panel-segments").hidden = !hasSegs;
      if (!hasSegs) { $("segment-list").innerHTML = ""; return; }

      $("timeline-count").textContent = `${currentSegments.length} segment${currentSegments.length === 1 ? "" : "s"}`;

      if (timelineInstance) {
        timelineInstance.setFailedSegments(activeJobFailedSegmentIds);
        timelineInstance.setSegments(currentSegments, durationMs);
      }
      if (waveformInstance) waveformInstance.setSegments(currentSegments, durationMs);

      renderSegments();
      // The failure alert can only name a segment once segments are loaded, so
      // re-render it now that currentSegments is populated.
      if (currentJob) renderAlert(currentJob, jobState(currentJob));
    } catch (err) {
      console.error("Error loading segments:", err);
    }
  }

  /**
   * What "flagged" means, in one place.
   *
   * The chip, the filter toggle and the on-screen definition all read this list,
   * so the number the user sees can never drift from the rows it filters.
   */
  const FLAGGED_FIT_KEYS = ["tight", "overflow", "failed"];

  function isFlagged(seg) {
    if (activeJobFailedSegmentIds.includes(seg.id)) return true;
    const fit = classifySegmentFit(seg, activeJobFailedSegmentIds);
    return FLAGGED_FIT_KEYS.includes(fit.key);
  }

  /** "tight 2 · overflow 1" for the states actually present in this job. */
  function flaggedBreakdown() {
    const counts = { tight: 0, overflow: 0, failed: 0 };
    currentSegments.forEach((seg) => {
      const key = classifySegmentFit(seg, activeJobFailedSegmentIds).key;
      if (FLAGGED_FIT_KEYS.includes(key)) counts[key] += 1;
    });
    return counts;
  }

  function renderSegments() {
    const list = $("segment-list");
    if (!currentSegments.length) return;

    $("segments-count").textContent = `${currentSegments.length}`;

    const flaggedCount = currentSegments.filter(isFlagged).length;
    const flaggedBadge = $("flagged-badge");
    flaggedBadge.hidden = flaggedCount === 0;
    flaggedBadge.textContent = `${flaggedCount} flagged`;

    // Define "flagged" where the chip is, rather than leaving the term to be
    // guessed from the badge colour.
    const breakdown = flaggedBreakdown();
    const parts = FLAGGED_FIT_KEYS.filter((k) => breakdown[k] > 0).map((k) => `${breakdown[k]} ${k}`);
    const definition = `Flagged = ${FLAGGED_FIT_KEYS.join(" + ")} timing fit`;
    const hint = $("segments-filter-hint");
    if (hint) {
      hint.textContent = flaggedCount
        ? `${definition} — ${flaggedCount} of ${currentSegments.length} segments: ${parts.join(", ")}.`
        : "Nothing flagged — every segment is a good or approved fit.";
    }
    const filterBtn = $("btn-filter-flagged");
    filterBtn.title = `${definition}. Toggles between the flagged rows and all ${currentSegments.length} segments.`;

    const showFilter = flaggedCount > 0;
    $("btn-filter-flagged").hidden = !showFilter;
    $("btn-filter-flagged").textContent = filterFlaggedOnly ? "Show all" : "Show flagged only";
    $("btn-toggle-expand").textContent = expandAllState ? "Collapse all" : "Expand all";
    const badge = $("flagged-badge");
    badge.title = `${definition}. Hover a segment row to see why it was classified that way.`;

    const visible = filterFlaggedOnly ? currentSegments.filter(isFlagged) : currentSegments;
    if (!visible.length) {
      list.innerHTML = '<div class="empty-state">No flagged segments in this job.</div>';
      return;
    }

    list.innerHTML = visible.map((seg) => renderSegmentRow(seg)).join("");

    list.querySelectorAll(".segment-head").forEach((head) => {
      head.addEventListener("click", () => toggleSegment(head.dataset.seg));
    });
    list.querySelectorAll("[data-seg-action]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const segId = btn.dataset.seg;
        const act = btn.dataset.segAction;
        if (act === "save") saveSegmentTranslation(segId);
        else if (act === "regenerate") regenerateSegment(segId);
        else if (act === "approve") approveAlignment(segId);
        else if (act === "play") seekToSegment(segId);
      });
    });
    list.querySelectorAll(".target-text-editor").forEach((ta) => {
      ta.addEventListener("input", () => onSegmentInput(ta.dataset.seg));
    });

    attachTruncationTooltips(list);
  }

  /**
   * Give a clipped segment preview a native tooltip carrying its full text.
   *
   * A tooltip on a row that already shows all of its text is noise, so the title
   * is only attached where the browser actually ellipsised the string. All the
   * measurements are read before any are written, so a long job costs one layout
   * pass rather than one per row.
   */
  function attachTruncationTooltips(list) {
    const previews = Array.from(list.querySelectorAll(".segment-preview"));
    const clipped = previews.map((el) => el.scrollWidth > el.clientWidth + 1);
    previews.forEach((el, i) => {
      if (clipped[i]) el.title = el.dataset.fullText || "";
    });
  }

  /**
   * How to show a segment's alignment confidence.
   *
   * A manually-approved segment never went through the confidence gate, so its
   * stored 0.00 is an artefact of the bypass rather than a measurement. Showing
   * it as a plain "0%" made it indistinguishable from a genuine low-confidence
   * failure, so it is suppressed and the reason carries the explanation instead.
   */
  function confidenceDisplay(seg, fit) {
    if (fit.key === "approved") {
      return {
        text: "—",
        title: "Not scored — this segment was manually approved past the alignment gate",
        muted: true,
        pct: null,
      };
    }
    const conf = seg.alignment_confidence;
    if (conf == null) return { text: "—", title: "No alignment confidence recorded yet", muted: true, pct: null };
    const pct = Math.round(Number(conf) * 100);
    const low = pct < 50;
    return {
      text: `${pct}%`,
      title: low ? `Alignment confidence ${pct}% — below the 50% gate` : "Alignment confidence",
      muted: false,
      pct,
    };
  }

  /**
   * A few-pixel bar that restates the confidence number as a proportion, tinted
   * with the row's own fit colour.
   *
   * It augments the percentage rather than replacing it: scanning a long list is
   * about spotting the outliers (a 0% that should read as alarming next to a
   * column of 100% bars), not about reading every value. Approved rows render
   * nothing, because their "—" means not scored rather than zero.
   */
  function confidenceGauge(seg, fit, conf) {
    if (conf.muted || conf.pct == null) return "";
    const width = Math.max(2, Math.min(100, conf.pct));
    return `<span class="conf-gauge g-${fit.key}" role="img"
                aria-label="Alignment confidence ${conf.pct} percent, ${fit.label} fit"
                title="Alignment confidence ${conf.pct}% — ${fit.label} fit: ${fit.reason}">
            <span class="conf-gauge-fill" style="width:${width}%"></span>
          </span>`;
  }

  function renderSegmentRow(seg) {
    const fit = classifySegmentFit(seg, activeJobFailedSegmentIds);
    const open = expandedSegmentIds.has(seg.id) || expandAllState;
    const conf = confidenceDisplay(seg, fit);
    const failing = fit.key === "failed";
    const action = describeTimingAction(seg.timing_outcome || seg.timing);
    const timing = window.segmentTimingMs ? window.segmentTimingMs(seg) : { srcMs: seg.end_ms - seg.start_ms, tgtMs: null, diffMs: null, hasDub: false };
    const tone = window.diffTone ? window.diffTone(timing.diffMs) : "none";
    const diffLabel = window.formatDiffMs ? window.formatDiffMs(timing.diffMs) : "—";
    const diffTitle = !timing.hasDub
      ? "No dubbed audio yet — dub duration unknown"
      : `Source ${window.formatSecMs ? window.formatSecMs(timing.srcMs) : ""} − dub ${window.formatSecMs ? window.formatSecMs(timing.tgtMs) : ""} = ${diffLabel} headroom`;

    const preview = seg.source_text || "(no source text)";

    return `
    <article class="segment-row${open ? " is-open" : ""}${failing || fit.key === "overflow" ? " is-flagged" : ""}"
             data-seg-row="${escapeHtml(seg.id)}" id="segment-${escapeHtml(seg.id)}">
      <button type="button" class="segment-head" data-seg="${escapeHtml(seg.id)}" aria-expanded="${open}">
        <span class="segment-idx">#${escapeHtml(seg.id)}</span>
        <span class="segment-status-dot ${fit.cls}"></span>
        <span class="segment-time">${escapeHtml(formatClockMs(seg.start_ms))}<span class="arrow">›</span>${escapeHtml(formatClockMs(seg.end_ms))}</span>
        <span class="segment-preview" data-full-text="${escapeHtml(preview)}">${escapeHtml(preview)}</span>
        <span class="segment-tail">
          ${timing.hasDub ? `<span class="seg-diff diff-${tone}" title="${escapeHtml(diffTitle)}">${escapeHtml(diffLabel)}</span>` : ""}
          <span class="segment-conf${conf.muted ? " is-muted" : ""}" title="${escapeHtml(conf.title)}">${conf.muted ? escapeHtml(conf.text) : `${icon(ICONS.checkCircle)}${escapeHtml(conf.text)}`}</span>
          ${confidenceGauge(seg, fit, conf)}
          <span class="badge badge-${fit.key === "failed" ? "failed" : fit.key}">${escapeHtml(fit.label)}</span>
          <span class="chevron">${icon(ICONS.chevron)}</span>
        </span>
      </button>
      ${open ? renderSegmentDetail(seg, fit, action, timing) : ""}
    </article>`;
  }

  function renderSegmentDetail(seg, fit, action, timing) {
    const conf = confidenceDisplay(seg, fit);
    const failing = fit.key === "failed";
    const isApproved = fit.key === "approved";
    const originalText = seg.target_text || "";
    // `timing` is the {srcMs,tgtMs,diffMs,hasDub} object from the row; accept a
    // legacy plain-ms number so older callers keep working.
    const tm = timing && typeof timing === "object" && "srcMs" in timing
      ? timing
      : { srcMs: Number(timing), tgtMs: null, diffMs: null, hasDub: false };
    const fmtSec = window.formatSecMs || ((ms) => (ms == null ? "—" : `${(ms / 1000).toFixed(1)}s`));
    const fmtDiff = window.formatDiffMs || (() => "—");
    const toneOf = window.diffTone || (() => "none");
    const tone = toneOf(tm.diffMs);
    const diffLabel = fmtDiff(tm.diffMs);
    const diffTitle = !tm.hasDub
      ? "No dubbed audio yet — the dub duration is unknown"
      : `Headroom = source − dub. Negative (red) means the dub overruns the window; positive (green) means it fits with room to spare.`;

    const metaItem = (ic, label, value) =>
      `<span class="sm">${icon(ic)}${escapeHtml(label)}: <b>${escapeHtml(value)}</b></span>`;

    const chunkNote = seg.chunk_id
      ? `TTS chunk <b>${escapeHtml(seg.chunk_id)}</b> (${seg.chunk_segment_count || 1} segments)`
      : "";

    return `
    <div class="segment-detail">
      <div class="segment-text-box segment-translation-box">
        <h4>Translated Text · ${escapeHtml(languageName(currentJob && currentJob.target_language))}</h4>
        <textarea class="textarea target-text-editor" dir="rtl" rows="3"
                  data-seg="${escapeHtml(seg.id)}"
                  data-original="${escapeHtml(originalText)}"
                  aria-label="Translated text for segment ${escapeHtml(seg.id)}">${escapeHtml(originalText)}</textarea>
        <div class="quota-callout" id="quota-${escapeHtml(seg.id)}" hidden>
          ${icon(ICONS.alert)}
          <span>Editing invalidates ${chunkNote} and will consume 1 TTS quota call on resume.</span>
        </div>
      </div>

      <div class="segment-meta-row">
        ${metaItem(ICONS.zap, "Status", String(seg.status || "—").replace(/_/g, " "))}
        ${metaItem(ICONS.bolt, "Confidence", conf.text)}
        ${isApproved
        ? `<span class="sm" title="No fit score applies — the alignment gate was bypassed">${icon(ICONS.checkCircle)}Fit: <b>not scored</b></span>`
        : metaItem(ICONS.checkCircle, "Fit", fit.label)}
        <span class="sm" title="Source window length (end − start)">${icon(ICONS.clock)}Source: <b>${escapeHtml(fmtSec(tm.srcMs))}</b></span>
        <span class="sm" title="${tm.hasDub ? "Measured dubbed-audio length" : "No dubbed audio yet"}">${icon(ICONS.mic)}Dub: <b>${escapeHtml(tm.hasDub ? fmtSec(tm.tgtMs) : "—")}</b></span>
        <span class="sm seg-diff-row" title="${escapeHtml(diffTitle)}">Diff: <b class="seg-diff diff-${tone}">${escapeHtml(diffLabel)}</b></span>
      </div>

      ${isApproved ? `
        <div class="segment-approval">
          ${icon(ICONS.checkCircle)}
          <div><b>Manually approved</b><br>${escapeHtml(fit.reason)} — the alignment confidence gate was bypassed for this
          segment, so no timing-fit score applies and the recorded confidence is not meaningful.</div>
        </div>` : `
        <p class="field-hint" style="margin-top:7px;">${escapeHtml(fit.reason)}${fit.fromTiming && action ? ` · ${escapeHtml(action)}` : ""}</p>`}

      ${failing ? `
        <div class="segment-error">
          ${icon(ICONS.alert)}
          <div><b>Segment Error</b><br>${escapeHtml(segmentErrorReason(seg, fit))}</div>
        </div>` : ""}

      <div class="segment-actions" role="group" aria-label="Segment recovery actions for ${escapeHtml(seg.id)}">
        ${failing ? `<button type="button" class="btn btn-success btn-sm" data-seg-action="approve" data-seg="${escapeHtml(seg.id)}"
            title="Accept the current alignment and continue past the confidence gate. Records a manual override — no re-synthesis, no quota cost.">${icon(ICONS.checkCircle)}Accept Alignment</button>` : ""}
        ${fit.key === "overflow" || failing ? `<button type="button" class="btn btn-warning btn-sm" data-seg-action="regenerate" data-seg="${escapeHtml(seg.id)}"
            title="Discard this segment's TTS audio so it is re-synthesised on resume. Costs 1 TTS quota call.">${icon(ICONS.rotate)}Regenerate</button>` : ""}
        <button type="button" class="btn btn-primary btn-sm" data-seg-action="save" data-seg="${escapeHtml(seg.id)}" disabled
            title="Save the edited translation above. Invalidates this segment's TTS chunk — it is re-synthesised on resume (1 TTS call).">${icon(ICONS.checkCircle)}Save Translation</button>
        <button type="button" class="btn btn-sm" data-seg-action="play" data-seg="${escapeHtml(seg.id)}"
            title="Play this segment's window (${escapeHtml(formatClockMs(seg.start_ms))} → ${escapeHtml(formatClockMs(seg.end_ms))}) in the preview player. Plays the dubbed video when available, else the source track; stops at the segment end.">${icon(ICONS.play)}Play Segment</button>
      </div>
      <p class="segment-actions-hint">${escapeHtml(segmentActionsHint(seg, fit))}</p>
    </div>`;
  }

  /**
   * One-line explanation of what the visible buttons actually do, so the row
   * never shows a bare verb. Mirrors the title attributes above.
   */
  function segmentActionsHint(seg, fit) {
    const failing = fit.key === "failed";
    if (failing) {
      return "Accept keeps the current audio and unblocks the pipeline · Regenerate discards the audio and re-synthesises it on resume (1 TTS call) · Save stores an edited translation first · Play previews this window.";
    }
    if (fit.key === "overflow") {
      return "Regenerate discards the overlong audio and re-synthesises it on resume (1 TTS call) · Save stores an edited translation first (also invalidates the chunk) · Play previews this window.";
    }
    if (fit.key === "approved") {
      return "Approved — the gate was bypassed. Save stores further translation edits (invalidates the chunk) · Play previews this window.";
    }
    return "Save stores an edited translation (invalidates the TTS chunk, 1 call on resume) · Play previews this window in the player above.";
  }

  function segmentErrorReason(seg, fit) {
    if (currentJob && currentJob.error) {
      const ids = extractSegmentIdsFromError(currentJob.error);
      if (ids.includes(seg.id)) return parseError(currentJob.error).message;
    }
    return `${fit.reason}.`;
  }

  function toggleSegment(segId) {
    if (expandedSegmentIds.has(segId)) expandedSegmentIds.delete(segId);
    else expandedSegmentIds.add(segId);
    renderSegments();
  }

  function expandAndScrollToSegment(segId) {
    if (filterFlaggedOnly) {
      const seg = currentSegments.find((s) => s.id === segId);
      if (!seg || !isFlagged(seg)) { filterFlaggedOnly = false; }
    }
    expandedSegmentIds.add(segId);
    renderSegments();
    if (timelineInstance) timelineInstance.selectSegment(segId);

    setTimeout(() => {
      const row = $(`segment-${segId}`);
      if (!row) return;
      row.scrollIntoView({ behavior: "smooth", block: "center" });
      row.classList.remove("is-targeted");
      void row.offsetWidth;
      row.classList.add("is-targeted");
      setTimeout(() => row.classList.remove("is-targeted"), 3200);
    }, 60);
  }

  function onSegmentInput(segId) {
    const ta = document.querySelector(`.target-text-editor[data-seg="${segId}"]`);
    if (!ta) return;
    const row = ta.closest(".segment-detail");
    if (!row) return;
    const changed = (ta.dataset.original || "").trim() !== ta.value.trim();
    const save = row.querySelector('[data-seg-action="save"]');
    if (save) save.disabled = !changed;
    const callout = row.querySelector(".quota-callout");
    if (callout) callout.hidden = !changed;
  }

  async function saveSegmentTranslation(segId) {
    const ta = document.querySelector(`.target-text-editor[data-seg="${segId}"]`);
    if (!ta || !activeJobId) return;
    const btn = ta.closest(".segment-detail").querySelector('[data-seg-action="save"]');
    const newText = ta.value.trim();
    btn.disabled = true;

    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_text: newText }),
      });
      const data = await res.json();
      if (!res.ok || !data.updated) throw new Error(data.error || `HTTP ${res.status}`);
      ta.dataset.original = newText;
      const callout = ta.closest(".segment-detail").querySelector(".quota-callout");
      if (callout) callout.hidden = true;
      toast(`Segment ${segId} saved — downstream stages invalidated`);
      await loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } catch (err) {
      console.error("Save segment failed:", err);
      toast(`Save failed: ${err.message}`, "error");
      btn.disabled = false;
    }
  }

  async function regenerateSegment(segId) {
    if (!activeJobId) return;
    if (!confirm(`Regenerate ${segId}? Its TTS chunk and alignment audio will be invalidated, then re-synthesised on resume.`)) return;
    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}/regenerate`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      toast(`Segment ${segId} invalidated (chunk ${data.chunk_id || "—"}) — resume to re-synthesise`);
      await loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } catch (err) {
      console.error("Regenerate failed:", err);
      toast(`Regenerate failed: ${err.message}`, "error");
    }
  }

  async function approveAlignment(segId) {
    if (!activeJobId) return;
    const reason = prompt("Approval note for the manifest audit record (optional):", "Audited in Studio player — pronunciation acceptable");
    if (reason === null) return;
    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(activeJobId)}/segments/${encodeURIComponent(segId)}/override`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: reason || "Audited in Studio player" }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      toast(`Alignment override recorded for ${segId}`);
      await loadJobSegments(activeJobId);
      pollJobStatus(activeJobId);
    } catch (err) {
      console.error("Override failed:", err);
      toast(`Override failed: ${err.message}`, "error");
    }
  }

  /* The stop-at-end listener for the last Play Segment, so pressing play on
     another row never leaves two listeners fighting over the pause point. */
  let segmentPlayStopHandler = null;

  function availableMediaTrack() {
    const artifacts = (currentJob && currentJob.artifacts) || {};
    if (artifacts.final) return ["final", "output/final.mp4"];
    if (artifacts.mixed) return ["mixed", "mix/mixed.wav"];
    if (artifacts.source_audio) return ["source", "source/audio.wav"];
    if (artifacts.audio) return ["source", "source/audio.wav"];
    return [null, null];
  }

  /** Isolated dub audio for one segment (fitted mix, else aligned TTS chunk). */
  function playIsolatedSegmentAudio(seg) {
    if (!activeJobId) return;
    // Keep the colon literal: the server matches `startswith("segment:")` on the
    // raw path, so encoding it to %3A would 404.
    const url = `/media/${encodeURIComponent(activeJobId)}/segment:${encodeURIComponent(seg.id)}`;
    try {
      const audio = new Audio(url);
      audio.play()
        .then(() => toast(`Playing ${seg.id} dub audio`))
        .catch(() => toast(`No playable audio for ${seg.id} yet — run TTS first`, "error"));
    } catch (err) {
      toast(`No playable audio for ${seg.id} yet — run TTS first`, "error");
    }
  }

  function seekToSegment(segId) {
    const seg = currentSegments.find((s) => s.id === segId);
    const video = $("studio-video");
    if (!seg || !video) return;
    const panel = $("panel-player");
    if (panel) panel.hidden = false;

    const startS = (Number(seg.start_ms) || 0) / 1000;
    const stopS = (Number(seg.end_ms) || 0) / 1000;

    if (segmentPlayStopHandler) {
      video.removeEventListener("timeupdate", segmentPlayStopHandler);
      segmentPlayStopHandler = null;
    }

    const playWindow = () => {
      const begin = () => {
        try {
          video.currentTime = startS;
        } catch (err) {
          toast(`Could not seek to ${seg.id}`, "error");
          return;
        }
        const stopAtEnd = () => {
          if (video.currentTime >= stopS - 0.05) {
            video.pause();
            video.removeEventListener("timeupdate", stopAtEnd);
            if (segmentPlayStopHandler === stopAtEnd) segmentPlayStopHandler = null;
          }
        };
        segmentPlayStopHandler = stopAtEnd;
        video.addEventListener("timeupdate", stopAtEnd);
        video.play()
          .then(() => {
            if (panel) panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
          })
          .catch(() => toast(`Could not play ${seg.id} — the preview media is not ready`, "error"));
      };

      // Metadata may not be there yet (src was just set): seeking before it
      // loads is silently ignored, which is why play appeared to do nothing.
      if (video.readyState >= 1 && isFinite(video.duration) && video.duration > 0) {
        begin();
      } else {
        const onMeta = () => {
          video.removeEventListener("loadedmetadata", onMeta);
          begin();
        };
        video.addEventListener("loadedmetadata", onMeta);
        const onErr = () => {
          video.removeEventListener("loadedmetadata", onMeta);
          playIsolatedSegmentAudio(seg);
        };
        video.addEventListener("error", onErr, { once: true });
      }
    };

    const hasSrc = Boolean(video.getAttribute("src") || video.currentSrc);
    if (!hasSrc) {
      const [trackKey, displayName] = availableMediaTrack();
      if (!trackKey) {
        playIsolatedSegmentAudio(seg);
        return;
      }
      loadMediaTrack(trackKey, displayName);
    }
    playWindow();
  }

  function resetJobView() {
    if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    disarmConfirm();
    stopDownloadIndicator();
    activeJobId = null;
    currentJob = null;
    currentSegments = [];
    activeJobFailedSegmentIds = [];
    const video = $("studio-video");
    if (video) { video.pause(); video.removeAttribute("src"); video.load(); }
    ["panel-player", "panel-timeline", "panel-segments"].forEach((id) => { $(id).hidden = true; });
    $("job-alert-slot").innerHTML = "";
    renderStepperPlaceholder();
  }

  async function deleteJob(jobId, confirmation) {
    // Defence in depth. The UI gate is the type-to-confirm panel, but this
    // function is the single funnel for deletion, so it refuses to run at all
    // unless the caller supplies the exact job id it is about to destroy.
    // A mistyped or empty string is refused here, whatever the caller believed.
    if (!deleteConfirmMatches(confirmation, jobId)) {
      console.error("deleteJob refused: confirmation does not exactly match the job id", {
        jobId, confirmation,
      });
      toast("Delete refused — the typed job name did not match exactly", "error");
      return;
    }

    if (activeJobId === jobId) resetJobView();

    try {
      // The confirmation is sent on the wire as well as checked in this function.
      // The UI gate is for the human; the parameter is for the endpoint, which
      // cannot tell a deliberate delete from a mis-aimed one.
      const url = deleteUrl(jobId, confirmation);
      let res = await fetch(url, { method: "DELETE" });
      if (!res.ok && [404, 405].includes(res.status)) {
        // Legacy POST alias. The confirmation is re-encoded for that path rather
        // than appended to `url`: the first "?" already started the query, so
        // stringing "/delete" onto the end would land inside the confirmation
        // value and corrupt it.
        res = await fetch(deleteUrl(jobId, confirmation, "delete"), { method: "POST" });
      }
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.error || res.statusText || `HTTP ${res.status}`);
      }
      const data = await res.json().catch(() => ({}));
      const n = data.details && Array.isArray(data.details.deleted_files) ? data.details.deleted_files.length : 0;
      toast(`Deleted ${jobId}${n ? ` (${n} files removed)` : ""}`);
      setView("dashboard");
      await loadJobList();
    } catch (err) {
      console.error("Delete failed:", err);
      toast(`Delete failed: ${err.message}`, "error");
    }
  }


