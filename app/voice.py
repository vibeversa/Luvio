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

logger = logging.getLogger("app.voice")

MODEL_ID = "gemini-3.1-flash-tts-preview"

# Voice Profiles Registry
VOICE_PROFILES: dict[str, VoiceProfile] = {
    # Defaults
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

GEMINI_PREBUILT_VOICES = {
    "charon": ("Charon", "male"),
    "puck": ("Puck", "male"),
    "fenrir": ("Fenrir", "male"),
    "orus": ("Orus", "male"),
    "kore": ("Kore", "female"),
    "aoede": ("Aoede", "female"),
    "zephyr": ("Zephyr", "female"),
    "leda": ("Leda", "female"),
}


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
    model: str = "gemini-3.5-flash",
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
