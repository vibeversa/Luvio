"""Voice profiles, gender detection, and voice matching for dubbing.

Provides:
- Registry of tuned male and female VoiceProfiles.
- Automatic gender and voice characteristic detection via Gemini API.
- Local F0 (pitch) fallback for offline and fast local detection.
- Voice resolution by id, name, gender, or prebuilt Gemini voice name.
"""

from __future__ import annotations

import logging
import struct
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.domain.models import (
    DEFAULT_FEMALE_VOICE_PROFILE,
    DEFAULT_MALE_VOICE_PROFILE,
    VoiceProfile,
)
from app.errors import ConfigurationError
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import DEFAULT_BATCH_TTS_MODEL, DEFAULT_VOICE_DETECT_MODEL

logger = logging.getLogger("app.voice")

VOICE_DETECT_MODEL_ID = DEFAULT_VOICE_DETECT_MODEL
DEFAULT_TTS_MODEL_ID = DEFAULT_BATCH_TTS_MODEL
MODEL_ID = DEFAULT_TTS_MODEL_ID

# Voice Profiles Registry
VOICE_PROFILES: dict[str, VoiceProfile] = {
    # Defaults
    "auto": DEFAULT_FEMALE_VOICE_PROFILE,
    "default": DEFAULT_FEMALE_VOICE_PROFILE,
    "fa-male-01": DEFAULT_MALE_VOICE_PROFILE,
    "male": DEFAULT_MALE_VOICE_PROFILE,
    "fa-narrator-male": DEFAULT_MALE_VOICE_PROFILE,
    "charon": DEFAULT_MALE_VOICE_PROFILE,
    "fa-male-puck": VoiceProfile(
        id="fa-male-puck",
        model=MODEL_ID,
        voice_name="Puck",
        audio_profile="Engaging Iranian Persian male speaker, 25-35, friendly, lively and conversational.",
        scene="Spoken Persian video explainer.",
        director_notes=(
            "Conversational, friendly, articulate male voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonations. "
            "Do not sound like a television advertisement or cartoon. "
            "Maintain smooth, grounded conversational pacing and consistent speaker identity."
        ),
    ),
    "puck": VoiceProfile(
        id="fa-male-puck",
        model=MODEL_ID,
        voice_name="Puck",
        audio_profile="Engaging Iranian Persian male speaker, 25-35, friendly, lively and conversational.",
        scene="Spoken Persian video explainer.",
        director_notes=(
            "Conversational, friendly, articulate male voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonations. "
            "Do not sound like a television advertisement or cartoon. "
            "Maintain smooth, grounded conversational pacing and consistent speaker identity."
        ),
    ),
    "fa-male-fenrir": VoiceProfile(
        id="fa-male-fenrir",
        model=MODEL_ID,
        voice_name="Fenrir",
        audio_profile="Authoritative Iranian Persian male narrator, deep, mature, steady and grounded.",
        scene="Spoken Persian video narration.",
        director_notes=(
            "Deep, steady, authoritative, articulate male voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or dramatic radio-announcer intonations. "
            "Keep delivery calm, grounded, and clear. Maintain consistent speaker identity."
        ),
    ),
    "fenrir": VoiceProfile(
        id="fa-male-fenrir",
        model=MODEL_ID,
        voice_name="Fenrir",
        audio_profile="Authoritative Iranian Persian male narrator, deep, mature, steady and grounded.",
        scene="Spoken Persian video narration.",
        director_notes=(
            "Deep, steady, authoritative, articulate male voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or dramatic radio-announcer intonations. "
            "Keep delivery calm, grounded, and clear. Maintain consistent speaker identity."
        ),
    ),
    "fa-female-01": DEFAULT_FEMALE_VOICE_PROFILE,
    "female": DEFAULT_FEMALE_VOICE_PROFILE,
    "fa-narrator-female": DEFAULT_FEMALE_VOICE_PROFILE,
    "fa-narrator-01": DEFAULT_FEMALE_VOICE_PROFILE,
    "narrator": DEFAULT_FEMALE_VOICE_PROFILE,
    "kore": DEFAULT_FEMALE_VOICE_PROFILE,
    "fa-female-aoede": VoiceProfile(
        id="fa-female-aoede",
        model=MODEL_ID,
        voice_name="Aoede",
        audio_profile="Clear and bright Iranian Persian female speaker, articulate, confident and grounded.",
        scene="Spoken Persian video explainer.",
        director_notes=(
            "Bright, articulate, confident, clear female voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonations. "
            "Do not sound like a television advertisement or cartoon. "
            "Maintain smooth, grounded conversational pacing and consistent speaker identity."
        ),
    ),
    "aoede": VoiceProfile(
        id="fa-female-aoede",
        model=MODEL_ID,
        voice_name="Aoede",
        audio_profile="Clear and bright Iranian Persian female speaker, articulate, confident and grounded.",
        scene="Spoken Persian video explainer.",
        director_notes=(
            "Bright, articulate, confident, clear female voice. Natural native Iranian Persian delivery. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonations. "
            "Do not sound like a television advertisement or cartoon. "
            "Maintain smooth, grounded conversational pacing and consistent speaker identity."
        ),
    ),
}

GEMINI_PREBUILT_VOICES: dict[str, tuple[str, str]] = {
    "charon": ("Charon", "male"),
    "puck": ("Puck", "male"),
    "fenrir": ("Fenrir", "male"),
    "orus": ("Orus", "male"),
    "enceladus": ("Enceladus", "male"),
    "iapetus": ("Iapetus", "male"),
    "umbriel": ("Umbriel", "male"),
    "algieba": ("Algieba", "male"),
    "algenib": ("Algenib", "male"),
    "rasalgethi": ("Rasalgethi", "male"),
    "alnilam": ("Alnilam", "male"),
    "schedar": ("Schedar", "male"),
    "achird": ("Achird", "male"),
    "zubenelgenubi": ("Zubenelgenubi", "male"),
    "sadachbia": ("Sadachbia", "male"),
    "sadaltager": ("Sadaltager", "male"),
    "kore": ("Kore", "female"),
    "aoede": ("Aoede", "female"),
    "zephyr": ("Zephyr", "female"),
    "leda": ("Leda", "female"),
    "callirrhoe": ("Callirrhoe", "female"),
    "autonoe": ("Autonoe", "female"),
    "despina": ("Despina", "female"),
    "erinome": ("Erinome", "female"),
    "laomedeia": ("Laomedeia", "female"),
    "achernar": ("Achernar", "female"),
    "gacrux": ("Gacrux", "female"),
    "pulcherrima": ("Pulcherrima", "female"),
    "vindemiatrix": ("Vindemiatrix", "female"),
    "sulafat": ("Sulafat", "female"),
}

# Ordered preference pools when assigning distinct voices to multiple speakers
MULTI_SPEAKER_MALE_POOL: tuple[str, ...] = (
    "Charon",
    "Puck",
    "Fenrir",
    "Orus",
    "Iapetus",
    "Algieba",
    "Achird",
    "Schedar",
    "Rasalgethi",
    "Sadaltager",
    "Alnilam",
    "Enceladus",
    "Umbriel",
    "Algenib",
    "Zubenelgenubi",
    "Sadachbia",
)
MULTI_SPEAKER_FEMALE_POOL: tuple[str, ...] = (
    "Kore",
    "Aoede",
    "Zephyr",
    "Leda",
    "Callirrhoe",
    "Autonoe",
    "Despina",
    "Erinome",
    "Laomedeia",
    "Achernar",
    "Gacrux",
    "Pulcherrima",
    "Vindemiatrix",
    "Sulafat",
)

# Single-source-of-truth voice metadata served by /api/voices and used by UI.
VOICE_CATALOG: tuple[dict[str, object], ...] = (
    {
        "id": "auto",
        "label": "Auto Match",
        "voice_name": "Auto",
        "gender": "auto",
        "style": "Multi-speaker",
        "description": "Detects each speaker automatically and assigns a distinct matching voice profile when 2 or more people speak.",
        "recommended_for": "Interviews, podcasts, multi-speaker videos",
        "is_auto": True,
        "is_default": False,
        "is_generic": True,
    },
    {
        "id": "fa-narrator-01",
        "label": "Default Narrator",
        "voice_name": "Kore",
        "gender": "auto",
        "style": "Auto gender",
        "description": "Default narrator profile — warm, clear, and adjusted to the detected speaker gender.",
        "recommended_for": "Single-speaker narration & explainers",
        "is_auto": False,
        "is_default": True,
        "is_generic": True,
    },
    {
        "id": "fa-male-01",
        "label": "Male Narrator",
        "voice_name": "Charon",
        "gender": "male",
        "style": "Charon · Warm",
        "description": "Tuned Persian male narrator based on Charon — calm, clear, and grounded.",
        "recommended_for": "Tech explainers, tutorials, narration",
        "is_auto": False,
        "is_default": False,
        "is_generic": False,
    },
    {
        "id": "fa-female-01",
        "label": "Female Narrator",
        "voice_name": "Kore",
        "gender": "female",
        "style": "Kore · Calm",
        "description": "Tuned Persian female narrator based on Kore — calm, soothing, and articulate.",
        "recommended_for": "Education, narration, calm explainers",
        "is_auto": False,
        "is_default": False,
        "is_generic": False,
    },
    # --- Male Gemini prebuilt voices ---
    {
        "id": "charon",
        "label": "Charon",
        "voice_name": "Charon",
        "gender": "male",
        "style": "Informative",
        "description": "Authoritative, calm, and informative male voice with steady pacing.",
        "recommended_for": "Tech reviews, documentaries, explainers",
    },
    {
        "id": "puck",
        "label": "Puck",
        "voice_name": "Puck",
        "gender": "male",
        "style": "Upbeat",
        "description": "Friendly, lively, and expressive conversational male voice.",
        "recommended_for": "Comedy, vlogs, casual tutorials",
    },
    {
        "id": "fenrir",
        "label": "Fenrir",
        "voice_name": "Fenrir",
        "gender": "male",
        "style": "Excitable",
        "description": "Deep, bold, and energetic male voice with strong presence.",
        "recommended_for": "Documentaries, trailers, storytelling",
    },
    {
        "id": "orus",
        "label": "Orus",
        "voice_name": "Orus",
        "gender": "male",
        "style": "Firm",
        "description": "Firm, confident, and composed male voice with crisp articulation.",
        "recommended_for": "Courses, business, technical guides",
    },
    {
        "id": "enceladus",
        "label": "Enceladus",
        "voice_name": "Enceladus",
        "gender": "male",
        "style": "Breathy",
        "description": "Soft, breathy, and intimate male voice with gentle delivery.",
        "recommended_for": "Calm stories, reflective narration",
    },
    {
        "id": "iapetus",
        "label": "Iapetus",
        "voice_name": "Iapetus",
        "gender": "male",
        "style": "Clear",
        "description": "Clear, direct, and balanced male voice that cuts through cleanly.",
        "recommended_for": "News, explainers, product demos",
    },
    {
        "id": "umbriel",
        "label": "Umbriel",
        "voice_name": "Umbriel",
        "gender": "male",
        "style": "Easy-going",
        "description": "Relaxed, easy-going, and natural male voice for everyday speech.",
        "recommended_for": "Podcasts, interviews, vlogs",
    },
    {
        "id": "algieba",
        "label": "Algieba",
        "voice_name": "Algieba",
        "gender": "male",
        "style": "Smooth",
        "description": "Smooth, polished, and velvety male voice with effortless flow.",
        "recommended_for": "Audiobooks, essays, narration",
    },
    {
        "id": "algenib",
        "label": "Algenib",
        "voice_name": "Algenib",
        "gender": "male",
        "style": "Gravelly",
        "description": "Textured, gravelly, and mature male voice with distinct character.",
        "recommended_for": "Character dialogue, dramatic narration",
    },
    {
        "id": "rasalgethi",
        "label": "Rasalgethi",
        "voice_name": "Rasalgethi",
        "gender": "male",
        "style": "Informative",
        "description": "Measured, informative, and articulate male voice for complex topics.",
        "recommended_for": "Science, lectures, deep dives",
    },
    {
        "id": "alnilam",
        "label": "Alnilam",
        "voice_name": "Alnilam",
        "gender": "male",
        "style": "Firm",
        "description": "Steady, firm, and decisive male voice with clear authority.",
        "recommended_for": "Announcements, briefings, tutorials",
    },
    {
        "id": "schedar",
        "label": "Schedar",
        "voice_name": "Schedar",
        "gender": "male",
        "style": "Even",
        "description": "Even-toned, neutral, and dependable male voice without heavy inflection.",
        "recommended_for": "Documentation, e-learning, neutral dubs",
    },
    {
        "id": "achird",
        "label": "Achird",
        "voice_name": "Achird",
        "gender": "male",
        "style": "Friendly",
        "description": "Warm, approachable, and friendly male voice.",
        "recommended_for": "How-to videos, community content",
    },
    {
        "id": "zubenelgenubi",
        "label": "Zubenelgenubi",
        "voice_name": "Zubenelgenubi",
        "gender": "male",
        "style": "Casual",
        "description": "Laid-back, casual, and conversational male voice.",
        "recommended_for": "Reaction videos, informal chats",
    },
    {
        "id": "sadachbia",
        "label": "Sadachbia",
        "voice_name": "Sadachbia",
        "gender": "male",
        "style": "Lively",
        "description": "Lively, animated, and engaging male voice with crisp energy.",
        "recommended_for": "Entertainment, gaming, upbeat explainers",
    },
    {
        "id": "sadaltager",
        "label": "Sadaltager",
        "voice_name": "Sadaltager",
        "gender": "male",
        "style": "Knowledgeable",
        "description": "Thoughtful, knowledgeable, and reassuring male educator voice.",
        "recommended_for": "Courses, analysis, mentorship",
    },
    # --- Female Gemini prebuilt voices ---
    {
        "id": "kore",
        "label": "Kore",
        "voice_name": "Kore",
        "gender": "female",
        "style": "Firm",
        "description": "Firm, smooth, and soothing female voice with natural warmth.",
        "recommended_for": "Courses, narration, calm explainers",
    },
    {
        "id": "aoede",
        "label": "Aoede",
        "voice_name": "Aoede",
        "gender": "female",
        "style": "Breezy",
        "description": "Bright, breezy, and articulate female voice with natural clarity.",
        "recommended_for": "Lifestyle, tech reviews, vlogs",
    },
    {
        "id": "zephyr",
        "label": "Zephyr",
        "voice_name": "Zephyr",
        "gender": "female",
        "style": "Bright",
        "description": "Bright, light, and energetic female voice.",
        "recommended_for": "Intros, marketing, upbeat tutorials",
    },
    {
        "id": "leda",
        "label": "Leda",
        "voice_name": "Leda",
        "gender": "female",
        "style": "Youthful",
        "description": "Youthful, fresh, and lively female voice.",
        "recommended_for": "Stories, social shorts, dialogue",
    },
    {
        "id": "callirrhoe",
        "label": "Callirrhoe",
        "voice_name": "Callirrhoe",
        "gender": "female",
        "style": "Easy-going",
        "description": "Relaxed, easy-going, and natural female voice.",
        "recommended_for": "Podcasts, interviews, casual explainers",
    },
    {
        "id": "autonoe",
        "label": "Autonoe",
        "voice_name": "Autonoe",
        "gender": "female",
        "style": "Bright",
        "description": "Crisp, bright, and confident female voice with clear diction.",
        "recommended_for": "Presentations, demos, tutorials",
    },
    {
        "id": "despina",
        "label": "Despina",
        "voice_name": "Despina",
        "gender": "female",
        "style": "Smooth",
        "description": "Smooth, gentle, and pleasant female voice with calm rhythm.",
        "recommended_for": "Audiobooks, essays, storytelling",
    },
    {
        "id": "erinome",
        "label": "Erinome",
        "voice_name": "Erinome",
        "gender": "female",
        "style": "Clear",
        "description": "Clear, focused, and poised female voice.",
        "recommended_for": "E-learning, news, technical topics",
    },
    {
        "id": "laomedeia",
        "label": "Laomedeia",
        "voice_name": "Laomedeia",
        "gender": "female",
        "style": "Upbeat",
        "description": "Upbeat, cheerful, and expressive female voice.",
        "recommended_for": "Entertainment, comedy, shorts",
    },
    {
        "id": "achernar",
        "label": "Achernar",
        "voice_name": "Achernar",
        "gender": "female",
        "style": "Soft",
        "description": "Soft, delicate, and soothing female voice.",
        "recommended_for": "Calm narration, stories, wellness",
    },
    {
        "id": "gacrux",
        "label": "Gacrux",
        "voice_name": "Gacrux",
        "gender": "female",
        "style": "Mature",
        "description": "Mature, dignified, and steady female voice with gravitas.",
        "recommended_for": "Documentaries, history, commentary",
    },
    {
        "id": "pulcherrima",
        "label": "Pulcherrima",
        "voice_name": "Pulcherrima",
        "gender": "female",
        "style": "Forward",
        "description": "Direct, forward, and expressive female voice.",
        "recommended_for": "Talk shows, interviews, lively dialogue",
    },
    {
        "id": "vindemiatrix",
        "label": "Vindemiatrix",
        "voice_name": "Vindemiatrix",
        "gender": "female",
        "style": "Gentle",
        "description": "Gentle, empathetic, and calm female voice.",
        "recommended_for": "Guided videos, warm narration",
    },
    {
        "id": "sulafat",
        "label": "Sulafat",
        "voice_name": "Sulafat",
        "gender": "female",
        "style": "Warm",
        "description": "Warm, rich, and welcoming female voice.",
        "recommended_for": "Hosts, explainers, storytelling",
    },
)


def get_voice_catalog() -> list[dict[str, object]]:
    """Return a copy of the voice catalog metadata for UI/API consumers."""
    return [
        {
            "is_auto": False,
            "is_default": False,
            "is_generic": False,
            **entry,
        }
        for entry in VOICE_CATALOG
    ]


# Request strings that carry no specific voice choice: the narrator default, the
# bare gender words, and "auto". The pipeline is free to resolve these from
# speaker-gender detection and content classification. Every other request names
# a concrete profile and must survive both stages untouched.
GENERIC_VOICE_REQUESTS = frozenset({"", "auto", "default", "narrator", "fa-narrator-01", "male", "female"})


def is_generic_voice_request(name: str | None) -> bool:
    """True when a voice request does not name a specific profile.

    Used to decide whether gender detection and content classification may
    replace the resolved profile. This has to be asked of the *request string*,
    not the resolved profile: `resolve_voice()` maps several requests onto the
    same profile object (`male` and `fa-male-01` both yield `fa-male-01`), so
    the profile alone cannot say whether the user asked for that voice or just
    left the default in place.
    """
    return (name or "").strip().lower() in GENERIC_VOICE_REQUESTS


def resolve_voice(name: str, gender: str | None = None) -> VoiceProfile:
    """Look up a voice profile by id, alias, or prebuilt Gemini voice name."""
    clean = (name or "").strip().lower()

    # If an explicit gender is requested and the name is a generic alias or default
    if gender in ("male", "female") and clean in ("auto", "default", "narrator", "fa-narrator-01"):
        return DEFAULT_MALE_VOICE_PROFILE if gender == "male" else DEFAULT_FEMALE_VOICE_PROFILE

    if clean in VOICE_PROFILES:
        return VOICE_PROFILES[clean]

    # Check if name is a known Gemini prebuilt voice directly
    if clean in GEMINI_PREBUILT_VOICES:
        vname, g = GEMINI_PREBUILT_VOICES[clean]
        gender_word = "male" if g == "male" else "female"
        return VoiceProfile(
            id=f"fa-{clean}",
            model=MODEL_ID,
            voice_name=vname,
            audio_profile=f"Natural Iranian Persian {gender_word} narrator, clear and articulate.",
            scene="Technical educational YouTube video.",
            director_notes=(
                f"Conversational, calm, clear, confident {gender_word} voice. "
                "Natural Iranian Persian pronunciation. Maintain consistent speaker identity."
            ),
        )

    known = sorted(set(list(VOICE_PROFILES.keys()) + list(GEMINI_PREBUILT_VOICES.keys())))
    raise ConfigurationError(f"unknown voice {name!r} (known: {known})")


@dataclass
class VoiceCharacteristics:
    gender: str  # "male" | "female"
    pitch: str  # "low" | "medium" | "high"
    recommended_voice: str  # "Charon", "Puck", "Kore", etc.
    audio_profile: str
    director_notes: str
    confidence: float = 1.0
    vibe: str = ""
    energy_level: str = "moderate"

    def to_voice_profile(self, profile_id: str = "auto-detected") -> VoiceProfile:
        return VoiceProfile(
            id=profile_id,
            model=MODEL_ID,
            voice_name=self.recommended_voice,
            audio_profile=self.audio_profile,
            scene="Technical educational YouTube video.",
            director_notes=self.director_notes,
            vibe=self.vibe,
        )


def estimate_pitch_f0(audio_path: Path, max_duration_s: float = 30.0) -> tuple[float, str]:
    """Estimate median fundamental frequency (F0) from mono WAV.

    Returns (median_f0, 'male' | 'female').
    Human voice F0 ranges:
      Adult male: ~85 Hz to 180 Hz (median ~120 Hz)
      Adult female: ~165 Hz to 255 Hz (median ~210 Hz)
    Threshold: 165 Hz.
    """
    if not audio_path.exists():
        return 120.0, "male"

    with wave.open(str(audio_path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        max_frames = int(max_duration_s * rate)
        n = min(w.getnframes(), max_frames)
        raw = w.readframes(n)

    if width != 2 or channels != 1 or n == 0:
        return 120.0, "male"

    samples = list(struct.unpack(f"<{len(raw) // 2}h", raw[: (len(raw) // 2) * 2]))
    if not samples:
        return 120.0, "male"

    # Downsample / decimate to ~8 kHz for fast pure-Python autocorrelation
    decim = max(1, rate // 8000)
    sub_rate = rate // decim
    sub_samples = samples[::decim]

    frame_len = int(0.030 * sub_rate)
    step = int(0.200 * sub_rate)  # Sample every 200ms
    min_lag = max(1, int(sub_rate / 350))  # max 350 Hz
    max_lag = min(frame_len - 1, int(sub_rate / 75))  # min 75 Hz

    f0_estimates: list[float] = []

    for i in range(0, len(sub_samples) - frame_len, step):
        frame = sub_samples[i : i + frame_len]
        energy = sum(s * s for s in frame) / frame_len
        # Ignore silence (energy threshold)
        if energy < 200000:
            continue

        r0 = float(sum(s * s for s in frame))
        if r0 <= 0:
            continue

        best_lag = 0
        best_val = -1.0

        for lag in range(min_lag, max_lag + 1):
            r_lag = sum(frame[k] * frame[k + lag] for k in range(frame_len - lag))
            norm_r = r_lag / r0
            if norm_r > best_val:
                best_val = norm_r
                best_lag = lag

        # Strong harmonic peak
        if best_val > 0.45 and best_lag > 0:
            freq = sub_rate / float(best_lag)
            if 75.0 <= freq <= 350.0:
                f0_estimates.append(freq)
                if len(f0_estimates) >= 30:
                    break

    if not f0_estimates:
        return 120.0, "male"

    f0_estimates.sort()
    median_f0 = f0_estimates[len(f0_estimates) // 2]
    gender = "male" if median_f0 < 165.0 else "female"
    return median_f0, gender


def detect_speaker_voice_gemini(
    audio_path: Path,
    api_key: str | Sequence[str] | ApiKeyPool,
    model: str = VOICE_DETECT_MODEL_ID,
    target_language: str = "fa",
    max_duration_s: float = 30.0,
) -> VoiceCharacteristics:
    """Detect voice characteristics using Gemini multimodal audio analysis."""
    from google import genai
    from google.genai import types

    from app.errors import is_429_or_quota_error

    key_pool = ApiKeyPool.ensure(api_key)

    # Read a snippet of the audio to keep the request lightweight
    with wave.open(str(audio_path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        max_frames = int(max_duration_s * rate)
        n = min(w.getnframes(), max_frames)
        raw_pcm = w.readframes(n)

    # Encode snippet to mono 16-bit WAV bytes
    import io

    bio = io.BytesIO()
    with wave.open(bio, "wb") as out_w:
        out_w.setnchannels(channels)
        out_w.setsampwidth(width)
        out_w.setframerate(rate)
        out_w.writeframes(raw_pcm)
    wav_bytes = bio.getvalue()

    prompt = (
        f"Analyze the speaker's voice in this audio clip for a Persian ({target_language}) dubbing system. "
        "Determine the speaker's biological gender (male or female), pitch, and natural speaking style. "
        "Also capture the speaker's emotional vibe and energy level for emotional synchronization. "
        "Select the best matching Google Gemini TTS voice name from: "
        "['Charon', 'Puck', 'Fenrir', 'Kore', 'Aoede']. "
        "IMPORTANT GUIDELINES FOR PERSIAN DUBBING:\n"
        "- For male voices: Prefer 'Charon' (calm, warm, articulate, grounded educational/explainer) for most content; "
        "use 'Puck' for youthful/comedy/entertainment; use 'Fenrir' for authoritative/deep documentary.\n"
        "- For female voices: Prefer 'Kore' (calm, soothing, warm) or 'Aoede' (bright, clear).\n"
        "- The delivery must sound like an authentic native Persian speaker. Avoid words like 'hyper-enthusiastic' "
        "or 'dramatic' which cause exaggerated, cartoonish TTS delivery.\n"
        "Return ONLY a JSON object matching this schema: "
        '{"gender": "male"|"female", "pitch": "low"|"medium"|"high", "tone": "...", '
        '"vibe": "3-5 word description of speaker\'s emotional vibe and demeanor (e.g. calm and analytical, witty and playful, warm and reassuring)", '
        '"energy_level": "calm"|"moderate"|"high", '
        '"recommended_voice": "Charon"|"Puck"|"Fenrir"|"Kore"|"Aoede", '
        f'"audio_profile": "Authentic Iranian Persian [male/female] speaker matching original speaker\'s warmth, clarity and grounded personality...", '
        f'"director_notes": "Speak naturally as an articulate native Iranian Persian speaker. Conversational, calm, articulate, grounded [male/female] voice. CRITICAL: Strictly avoid exaggerated, theatrical, cartoonish, or overly dramatic intonations. Maintain smooth conversational pacing."}}'
    )

    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0.1,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    keys_to_try = key_pool.keys_starting_from_current()
    response = None
    for key_idx, key in enumerate(keys_to_try):
        try:
            client = genai.Client(api_key=key)
            response = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    prompt,
                ],
                config=config,
            )
            key_pool.set_current_key(key)
            break
        except Exception as e:
            if is_429_or_quota_error(e) and key_idx < len(keys_to_try) - 1:
                next_key = keys_to_try[key_idx + 1]
                key_pool.set_current_key(next_key)
                logger.warning(
                    "Voice detection with model %s failed: 429 rate limit. Switching to next API key (%s)...",
                    model,
                    key_pool.mask_key(next_key),
                )
                continue
            raise

    from app.translation.providers.gemini_flash import extract_json, response_text

    data = extract_json(response_text(response))

    gender = str(data.get("gender", "male")).strip().lower()
    if gender not in ("male", "female"):
        gender = "male"

    rec_voice = str(data.get("recommended_voice", "")).strip()
    if rec_voice.lower() not in GEMINI_PREBUILT_VOICES:
        rec_voice = "Charon" if gender == "male" else "Kore"

    vibe = str(data.get("vibe", "calm and articulate")).strip()
    energy_level = str(data.get("energy_level", "moderate")).strip()

    base_notes = str(
        data.get(
            "director_notes",
            f"Speak naturally as an articulate native Iranian Persian speaker. "
            f"Conversational, calm, clear, confident {gender} voice. "
            "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonations. "
            "Maintain natural Iranian Persian pacing.",
        )
    )
    if vibe and "EMOTIONAL SYNC" not in base_notes:
        director_notes = (
            f"EMOTIONAL SYNC & VIBE: Inherit the original speaker's vibe ({vibe}) "
            f"with {energy_level} energy level. {base_notes}"
        )
    else:
        director_notes = base_notes

    return VoiceCharacteristics(
        gender=gender,
        pitch=str(data.get("pitch", "medium")),
        tone=str(data.get("tone", "calm")),
        vibe=vibe,
        energy_level=energy_level,
        recommended_voice=rec_voice,
        audio_profile=str(
            data.get(
                "audio_profile",
                f"Authentic Iranian Persian {gender} speaker, clear, articulate, warm and grounded ({vibe}).",
            )
        ),
        director_notes=director_notes,
        confidence=0.95,
    )


def detect_speaker_voice(
    audio_path: Path,
    api_key: str | Sequence[str] | ApiKeyPool | None = None,
    model: str = "gemini-3.5-flash",
    target_language: str = "fa",
) -> VoiceProfile:
    """Detect voice characteristics and return a matched VoiceProfile.

    Uses Gemini API if api_key is available; falls back to local pitch F0 estimation.
    """
    has_key = bool(api_key.strip()) if isinstance(api_key, str) else bool(api_key)
    if has_key:
        try:
            chars = detect_speaker_voice_gemini(
                audio_path, api_key=api_key, model=model, target_language=target_language
            )
            logger.info(
                "Gemini voice detection: gender=%s, voice=%s, pitch=%s",
                chars.gender,
                chars.recommended_voice,
                chars.pitch,
            )
            return chars.to_voice_profile()
        except Exception as e:
            logger.warning("Gemini voice detection failed (%s), falling back to local F0 pitch", e)

    # Local fallback
    median_f0, gender = estimate_pitch_f0(audio_path)
    logger.info("Local F0 pitch detection: median_f0=%.1f Hz -> gender=%s", median_f0, gender)
    if gender == "male":
        rec_voice = "Charon" if median_f0 < 145 else "Puck"
        return VoiceProfile(
            id=f"auto-male-{rec_voice.lower()}",
            model=MODEL_ID,
            voice_name=rec_voice,
            audio_profile="Authentic Iranian Persian male speaker, 30-40, clear, warm, articulate and grounded.",
            scene="Spoken Persian video explainer.",
            director_notes=(
                "Speak naturally as an articulate native Iranian Persian speaker. "
                "Conversational, calm, clear, confident male voice. "
                "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonation. "
                "Maintain consistent speaker identity."
            ),
        )
    else:
        return VoiceProfile(
            id="auto-female-kore",
            model=MODEL_ID,
            voice_name="Kore",
            audio_profile="Authentic Iranian Persian female speaker, 30-40, calm, soothing, articulate and grounded.",
            scene="Spoken Persian video explainer.",
            director_notes=(
                "Speak naturally as an articulate native Iranian Persian speaker. "
                "Conversational, calm, clear, confident female voice. "
                "CRITICAL: Strictly avoid exaggerated, theatrical, or cartoonish intonation. "
                "Maintain consistent speaker identity."
            ),
        )


def _pick_distinct_voice(preferred: str, gender: str, used_voices: set[str]) -> str:
    """Return `preferred` if unused, else the next unused voice of matching gender."""
    if preferred and preferred.lower() not in {v.lower() for v in used_voices}:
        return preferred
    used_lower = {v.lower() for v in used_voices}
    pool = MULTI_SPEAKER_FEMALE_POOL if gender == "female" else MULTI_SPEAKER_MALE_POOL
    for candidate in pool:
        if candidate.lower() not in used_lower:
            return candidate
    # Fallback across both pools if a video has more speakers than one gender pool
    for candidate in (*MULTI_SPEAKER_MALE_POOL, *MULTI_SPEAKER_FEMALE_POOL):
        if candidate.lower() not in used_lower:
            return candidate
    return preferred or ("Kore" if gender == "female" else "Charon")


def extract_speaker_audio_snippet(
    audio_path: Path,
    segments: Sequence[object],
    speaker_id: str,
    out_path: Path,
    *,
    max_duration_s: float = 20.0,
) -> Path | None:
    """Concatenate up to `max_duration_s` of a speaker's segments into a mono WAV.

    Prefers segments that do not overlap other speakers so pitch and gender
    detection sees clean speech. Returns `None` if no frames could be extracted.
    """
    if not audio_path.exists():
        return None
    speaker_segs = [s for s in segments if getattr(s, "speaker_id", None) == speaker_id]
    if not speaker_segs:
        return None
    other_segs = [s for s in segments if getattr(s, "speaker_id", None) != speaker_id]

    def _overlaps_other(seg: object) -> bool:
        s0 = int(getattr(seg, "start_ms", 0))
        s1 = int(getattr(seg, "end_ms", 0))
        for o in other_segs:
            o0 = int(getattr(o, "start_ms", 0))
            o1 = int(getattr(o, "end_ms", 0))
            if s0 < o1 and o0 < s1:
                return True
        return False

    clean_segs = [s for s in speaker_segs if not _overlaps_other(s)]
    chosen = clean_segs if clean_segs else speaker_segs
    # Sort longest first to give the detector richer speech windows
    chosen = sorted(
        chosen,
        key=lambda s: int(getattr(s, "end_ms", 0)) - int(getattr(s, "start_ms", 0)),
        reverse=True,
    )

    chunks: list[bytes] = []
    with wave.open(str(audio_path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        total_frames = w.getnframes()
        max_frames = int(max_duration_s * rate)
        collected = 0
        for seg in chosen:
            if collected >= max_frames:
                break
            start_frame = max(0, int(int(getattr(seg, "start_ms", 0)) * rate / 1000))
            end_frame = min(total_frames, int(int(getattr(seg, "end_ms", 0)) * rate / 1000))
            if end_frame <= start_frame:
                continue
            take = min(end_frame - start_frame, max_frames - collected)
            w.setpos(start_frame)
            chunks.append(w.readframes(take))
            collected += take

    if not chunks:
        return None

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as out_w:
        out_w.setnchannels(channels)
        out_w.setsampwidth(width)
        out_w.setframerate(rate)
        out_w.writeframes(b"".join(chunks))
    return out_path


def detect_speaker_voices(
    audio_path: Path,
    segments: Sequence[object],
    *,
    api_key: str | Sequence[str] | ApiKeyPool | None = None,
    model: str = "gemini-3.5-flash",
    target_language: str = "fa",
    work_dir: Path | None = None,
) -> dict[str, VoiceProfile]:
    """Detect and assign distinct VoiceProfiles for each speaker in `segments`.

    When 2 or more speakers are present, slices each speaker's audio windows,
    detects characteristics via Gemini (with local F0 pitch fallback), and
    guarantees no two speakers share the same prebuilt voice name.
    """
    import tempfile

    seen_order: list[str] = []
    for seg in segments:
        spk = str(getattr(seg, "speaker_id", "") or "spk_1")
        if spk not in seen_order:
            seen_order.append(spk)

    if not seen_order:
        return {}

    if len(seen_order) == 1:
        profile = detect_speaker_voice(audio_path, api_key=api_key, model=model, target_language=target_language)
        return {seen_order[0]: profile}

    assigned: dict[str, VoiceProfile] = {}
    used_voices: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="luvio-speakers-") as tmp:
        snippet_dir = work_dir or Path(tmp)
        for spk in seen_order:
            snippet_path = snippet_dir / f"speaker-{spk}.wav"
            extracted = extract_speaker_audio_snippet(audio_path, segments, spk, snippet_path)
            source_for_detection = extracted if extracted is not None else audio_path
            profile = detect_speaker_voice(
                source_for_detection,
                api_key=api_key,
                model=model,
                target_language=target_language,
            )
            _, inferred_gender = GEMINI_PREBUILT_VOICES.get(profile.voice_name.lower(), (profile.voice_name, "male"))
            if "female" in (profile.audio_profile or "").lower():
                inferred_gender = "female"
            elif "male" in (profile.audio_profile or "").lower():
                inferred_gender = "male"

            chosen_name = _pick_distinct_voice(profile.voice_name, inferred_gender, used_voices)
            used_voices.add(chosen_name)
            assigned[spk] = VoiceProfile(
                id=f"auto-{spk}-{chosen_name.lower()}",
                model=profile.model or MODEL_ID,
                voice_name=chosen_name,
                audio_profile=profile.audio_profile,
                scene=profile.scene,
                director_notes=profile.director_notes,
                vibe=profile.vibe,
            )
            logger.info(
                "Multi-speaker auto voice assigned: speaker=%s -> voice=%s (gender=%s)",
                spk,
                chosen_name,
                inferred_gender,
            )

    return assigned
