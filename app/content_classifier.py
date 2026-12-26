"""Content and context classifier for video dubbing.

Analyzes transcribed text to detect video genre (e.g. online course,
standup comedy, tech review, documentary) and generates context-aware
voice selections, tailored Persian audio profiles, anti-exaggeration
director notes, and translation directives.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from app.domain.models import VoiceProfile
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import DEFAULT_BATCH_TTS_MODEL, DEFAULT_CLASSIFIER_MODEL

logger = logging.getLogger("app.content_classifier")

CLASSIFIER_MODEL_ID = DEFAULT_CLASSIFIER_MODEL
DEFAULT_TTS_MODEL_ID = DEFAULT_BATCH_TTS_MODEL
MODEL_ID = CLASSIFIER_MODEL_ID

# Recognized categories
VALID_CATEGORIES = (
    "online_course",
    "standup_comedy",
    "tech_review",
    "documentary",
    "storytelling",
    "casual_vlog",
)

CATEGORY_ALIASES = {
    "course": "online_course",
    "tutorial": "online_course",
    "education": "online_course",
    "educational": "online_course",
    "comedy": "standup_comedy",
    "standup": "standup_comedy",
    "humor": "standup_comedy",
    "tech": "tech_review",
    "review": "tech_review",
    "doc": "documentary",
    "documentary": "documentary",
    "story": "storytelling",
    "narrative": "storytelling",
    "vlog": "casual_vlog",
}


@dataclass
class VideoContext:
    category: str
    summary: str
    target_audience: str
    tone_and_style: str
    recommended_voice: str
    audio_profile: str
    director_notes: str
    translation_instruction: str
    speaker_vibe: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_voice_profile(
        self,
        profile_id: str = "context-matched",
        speaker_vibe: str | None = None,
        voice_override: str | None = None,
    ) -> VoiceProfile:
        vibe = speaker_vibe or self.speaker_vibe
        notes = self.director_notes
        if vibe and "EMOTIONAL SYNC" not in notes:
            notes = f"EMOTIONAL SYNC & VIBE: Inherit the original speaker's emotional vibe ({vibe}). {notes}"
        audio_prof = self.audio_profile
        if vibe and vibe not in audio_prof:
            audio_prof = f"{audio_prof} Inheriting speaker vibe: {vibe}."
        rec_voice = voice_override or self.recommended_voice
        return VoiceProfile(
            id=profile_id,
            model=DEFAULT_TTS_MODEL_ID,
            voice_name=rec_voice,
            audio_profile=audio_prof,
            scene=f"{self.category.replace('_', ' ').title()} Persian dubbing.",
            director_notes=notes,
            vibe=vibe,
        )


def _category_defaults(category: str, gender: str = "male") -> VideoContext:
    gender = "female" if gender.lower() == "female" else "male"

    if category == "standup_comedy":
        rec_voice = "Puck" if gender == "male" else "Aoede"
        return VideoContext(
            category="standup_comedy",
            summary="Comedy and entertainment performance.",
            target_audience="General entertainment audience seeking humor.",
            tone_and_style="طنز محاوره‌ای، پویا، سرگرم‌کننده و دارای ریتم کمیک",
            recommended_voice=rec_voice,
            audio_profile=(
                f"Witty and engaging Iranian Persian {gender} speaker, lively and expressive, "
                "with natural comedic timing and authentic Persian colloquial phrasing."
            ),
            director_notes=(
                f"Speak as an authentic, witty native Iranian Persian {gender} entertainer. "
                "Conversational, punchy, and engaging. "
                "CRITICAL: Avoid cartoonish or childish exaggeration; use natural Persian comedic inflection. "
                "Maintain dynamic rhythm and lively delivery."
            ),
            translation_instruction=(
                "Adapt comedy, jokes, cultural references, and timing naturally into colloquial Persian humor "
                "(طنز محاوره‌ای روان و شیرین). Maintain comedic rhythm and punchlines."
            ),
        )
    elif category == "tech_review":
        rec_voice = "Charon" if gender == "male" else "Aoede"
        return VideoContext(
            category="tech_review",
            summary="Technology product review or discussion.",
            target_audience="Tech enthusiasts and consumers.",
            tone_and_style="بررسی تخصصی و محاوره‌ای روزمره، مسلط، صمیمی و شفاف",
            recommended_voice=rec_voice,
            audio_profile=(
                f"Modern Iranian Persian {gender} tech reviewer, 25-35, articulate, enthusiastic and grounded."
            ),
            director_notes=(
                f"Speak as a modern, knowledgeable Iranian Persian {gender} tech creator. "
                "Conversational, clear, articulate, and friendly. "
                "CRITICAL: Strictly avoid theatrical, cartoonish, or television commercial inflections. "
                "Maintain grounded conversational pacing."
            ),
            translation_instruction=(
                "Use modern colloquial Persian for tech reviews (محاوره‌ای روان و امروزی). "
                "Preserve technical terms and specifications accurately."
            ),
        )
    elif category == "documentary":
        rec_voice = "Fenrir" if gender == "male" else "Kore"
        return VideoContext(
            category="documentary",
            summary="Documentary, historical, or scientific narrative.",
            target_audience="General audience seeking in-depth knowledge.",
            tone_and_style="مستند، وزین، شمرده، باوقار و عمیق",
            recommended_voice=rec_voice,
            audio_profile=(
                f"Authoritative and resonant Iranian Persian {gender} documentary narrator, mature, steady and articulate."
            ),
            director_notes=(
                f"Speak as a dignified, articulate Iranian Persian {gender} documentary narrator. "
                "Steady, solemn, deep, and measured pacing. "
                "CRITICAL: Avoid overly dramatic theatrical melodrama. Keep delivery grounded and articulate."
            ),
            translation_instruction=(
                "Use dignified, articulate narration phrasing (لحن مستند و وزین). "
                "Maintain solemnity, clarity, and precision."
            ),
        )
    elif category == "storytelling":
        rec_voice = "Charon" if gender == "male" else "Kore"
        return VideoContext(
            category="storytelling",
            summary="Narrative storytelling, personal experience, or audiobook.",
            target_audience="Listeners engaged in narrative storytelling.",
            tone_and_style="روایی، گرم، گیرا، صمیمانه و داستان‌گویی ملایم",
            recommended_voice=rec_voice,
            audio_profile=(
                f"Warm and expressive Iranian Persian {gender} storyteller, gentle pacing, captivating and authentic."
            ),
            director_notes=(
                f"Speak as an engaging Iranian Persian {gender} storyteller. "
                "Warm, immersive, and gentle. "
                "CRITICAL: Strictly avoid exaggerated theatricality. Use natural storytelling cadence."
            ),
            translation_instruction=(
                "Use warm, captivating narrative Persian phrasing suited for storytelling (لحن روایی و داستانی)."
            ),
        )
    elif category == "casual_vlog":
        rec_voice = "Charon" if gender == "male" else "Kore"
        return VideoContext(
            category="casual_vlog",
            summary="Casual vlog or conversational lifestyle video.",
            target_audience="Followers and viewers of lifestyle/vlog content.",
            tone_and_style="گفتگوی روزمره، خودمانی، خودمانی و صمیمی",
            recommended_voice=rec_voice,
            audio_profile=(f"Friendly Iranian Persian {gender} vlogger, casual, authentic and warm."),
            director_notes=(
                f"Speak naturally as a friendly Iranian Persian {gender} vlogger. "
                "Conversational, relaxed, and warm. "
                "CRITICAL: Strictly avoid exaggerated or artificial commercial inflections."
            ),
            translation_instruction=("Use casual everyday spoken Persian (محاوره‌ای صمیمی و طبیعی)."),
        )
    else:  # online_course (default)
        rec_voice = "Charon" if gender == "male" else "Kore"
        return VideoContext(
            category="online_course",
            summary="Educational course, software tutorial, or instructional walkthrough.",
            target_audience="Students and learners seeking practical skills.",
            tone_and_style="آموزشی، شمرده، صمیمی، متین و بدون اغراق تئاتری",
            recommended_voice=rec_voice,
            audio_profile=(
                f"Knowledgeable Iranian Persian {gender} instructor, 30-40, calm, articulate, patient and encouraging."
            ),
            director_notes=(
                f"Speak naturally as an articulate, patient native Iranian Persian {gender} instructor. "
                "Instructive, calm, clear, confident, and polite. "
                "CRITICAL: Strictly avoid exaggerated, theatrical, cartoonish, or television commercial inflections. "
                "Do not sound like an over-excited radio announcer. Speak smoothly and steadily at an instructional pace."
            ),
            translation_instruction=(
                "Use clear, instructive, polite spoken Persian (محاوره‌ای مؤدبانه و روشن). "
                "Preserve standard technical terms accurately. Maintain instructional clarity."
            ),
        )


def context_from_category(category_name: str, gender: str = "male") -> VideoContext:
    cat = (category_name or "online_course").strip().lower()
    cat = CATEGORY_ALIASES.get(cat, cat)
    if cat not in VALID_CATEGORIES:
        cat = "online_course"
    return _category_defaults(cat, gender=gender)


def classify_content_heuristic(transcript_text: str, gender: str = "male") -> VideoContext:
    """Classify video content using keyword heuristics (fast & offline)."""
    text = transcript_text.lower()

    # Comedy patterns
    comedy_keywords = [
        "joke",
        "jokes",
        "funny",
        "laugh",
        "laughter",
        "comedian",
        "comedy",
        "standup",
        "stand-up",
        "haha",
        "hilarious",
        "punchline",
        "crowd",
    ]
    comedy_score = sum(1 for w in comedy_keywords if re.search(rf"\b{w}\b", text))

    # Educational / tutorial patterns
    edu_keywords = [
        "tutorial",
        "learn",
        "how to",
        "step",
        "guide",
        "course",
        "lesson",
        "click",
        "button",
        "screen",
        "code",
        "install",
        "function",
        "software",
        "example",
        "feature",
        "tips",
        "tricks",
        "today i will show",
        "in this video",
    ]
    edu_score = sum(1 for w in edu_keywords if re.search(rf"\b{w}\b", text))

    # Tech review patterns
    tech_keywords = [
        "review",
        "unboxing",
        "specs",
        "camera",
        "battery",
        "display",
        "processor",
        "price",
        "vs",
        "worth it",
        "smartphone",
        "laptop",
        "device",
    ]
    tech_score = sum(1 for w in tech_keywords if re.search(rf"\b{w}\b", text))

    # Documentary patterns
    doc_keywords = [
        "history",
        "century",
        "ancient",
        "war",
        "discovery",
        "planet",
        "earth",
        "species",
        "universe",
        "scientist",
        "evolution",
        "civilization",
        "decade",
    ]
    doc_score = sum(1 for w in doc_keywords if re.search(rf"\b{w}\b", text))

    # Storytelling patterns
    story_keywords = ["story", "once upon", "suddenly", "remember", "life", "journey", "memory"]
    story_score = sum(1 for w in story_keywords if re.search(rf"\b{w}\b", text))

    scores = {
        "standup_comedy": comedy_score * 2.5,  # higher weight for comedy terms
        "documentary": doc_score * 1.5,
        "tech_review": tech_score * 1.2,
        "storytelling": story_score * 1.0,
        "online_course": edu_score * 1.0 + 0.5,  # slight bias to tutorial
    }

    best_cat = max(scores, key=scores.get)
    if scores[best_cat] <= 1:
        best_cat = "online_course"

    logger.info("Heuristic content classification: %s (scores=%s)", best_cat, scores)
    return _category_defaults(best_cat, gender=gender)


def classify_content_gemini(
    transcript_text: str,
    api_key: str | Sequence[str] | ApiKeyPool,
    gender: str = "male",
    model: str = CLASSIFIER_MODEL_ID,
) -> VideoContext:
    """Classify video content and generate persona via Gemini Flash."""
    from google import genai
    from google.genai import types

    from app.errors import is_429_or_quota_error

    key_pool = ApiKeyPool.ensure(api_key)

    # Take first ~800 words to keep request lean and fast
    words = transcript_text.split()
    snippet = " ".join(words[:800])

    prompt = (
        "Analyze the following video transcript and classify its content genre for a Persian dubbing pipeline.\n"
        f"Detected speaker gender is: {gender}.\n"
        "Categories to choose from:\n"
        "1. 'online_course': Tutorial, coding, software how-to, education, technical instruction.\n"
        "2. 'standup_comedy': Standup comedy, funny monologue, satirical humor, entertainment.\n"
        "3. 'tech_review': Gadget review, hardware unboxing, consumer tech advice.\n"
        "4. 'documentary': History, science, nature documentary, formal investigative report.\n"
        "5. 'storytelling': Narrative story, personal memoir, audiobook.\n"
        "6. 'casual_vlog': Daily vlog, casual lifestyle chat.\n\n"
        "CRITICAL RULES FOR PERSIAN VOICE & PERSONA:\n"
        "- The Persian voice must sound natural and authentic to Iranian Persian listeners.\n"
        "- Strictly avoid exaggerated, theatrical, or cartoonish delivery.\n"
        "- Recommended voice must be one of: 'Charon', 'Puck', 'Fenrir' (for male), or 'Kore', 'Aoede' (for female).\n"
        "- For online_course, prefer 'Charon' (male) or 'Kore' (female).\n"
        "- For standup_comedy, prefer 'Puck' (male) or 'Aoede' (female).\n"
        "- For documentary, prefer 'Fenrir' (male) or 'Kore' (female).\n\n"
        "Return ONLY a JSON object matching this schema:\n"
        "{\n"
        '  "category": "online_course"|"standup_comedy"|"tech_review"|"documentary"|"storytelling"|"casual_vlog",\n'
        '  "summary": "1 sentence topic summary",\n'
        '  "target_audience": "...",\n'
        '  "tone_and_style": "Persian description of tone (e.g. آموزشی، شمرده، صمیمی)",\n'
        '  "recommended_voice": "Charon"|"Puck"|"Fenrir"|"Kore"|"Aoede",\n'
        '  "audio_profile": "Authentic Iranian Persian [male/female] speaker persona...",\n'
        '  "director_notes": "Conversational, articulate, calm [male/female] voice. Natural Iranian Persian pronunciation. CRITICAL: Avoid exaggerated or theatrical intonations.",\n'
        '  "translation_instruction": "Guidance for translation style into Persian (e.g. use colloquial tech terms, or adapt comedy jokes)"\n'
        "}\n\n"
        f"TRANSCRIPT SNIPPET:\n{snippet}"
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
                contents=[prompt],
                config=config,
            )
            key_pool.set_current_key(key)
            break
        except Exception as e:
            if is_429_or_quota_error(e) and key_idx < len(keys_to_try) - 1:
                next_key = keys_to_try[key_idx + 1]
                key_pool.set_current_key(next_key)
                logger.warning(
                    "Content classification with model %s failed: 429 rate limit. Switching to next API key (%s)...",
                    model,
                    key_pool.mask_key(next_key),
                )
                continue
            raise

    from app.translation.providers.gemini_flash import extract_json, response_text

    data = extract_json(response_text(response))

    category = str(data.get("category", "online_course")).strip().lower()
    if category not in VALID_CATEGORIES:
        category = CATEGORY_ALIASES.get(category, "online_course")

    rec_voice = str(data.get("recommended_voice", "")).strip()
    if not rec_voice:
        rec_voice = "Charon" if gender == "male" else "Kore"

    # Default baseline for fallback fields
    defaults = _category_defaults(category, gender=gender)

    return VideoContext(
        category=category,
        summary=str(data.get("summary", defaults.summary)),
        target_audience=str(data.get("target_audience", defaults.target_audience)),
        tone_and_style=str(data.get("tone_and_style", defaults.tone_and_style)),
        recommended_voice=rec_voice,
        audio_profile=str(data.get("audio_profile", defaults.audio_profile)),
        director_notes=str(data.get("director_notes", defaults.director_notes)),
        translation_instruction=str(data.get("translation_instruction", defaults.translation_instruction)),
    )


def classify_video_content(
    transcript_text: str,
    api_key: str | Sequence[str] | ApiKeyPool | None = None,
    gender: str = "male",
    manual_category: str | None = None,
    model: str = "gemini-3.5-flash",
) -> VideoContext:
    """Main classification entry point. Supports manual category, Gemini API, or heuristic."""
    if manual_category and manual_category.lower() != "auto":
        logger.info("Using manually specified video category: %s", manual_category)
        return context_from_category(manual_category, gender=gender)

    has_key = bool(api_key.strip()) if isinstance(api_key, str) else bool(api_key)
    if has_key:
        try:
            ctx = classify_content_gemini(transcript_text, api_key=api_key, gender=gender, model=model)
            logger.info(
                "Gemini content classification: category=%s, voice=%s, tone=%s",
                ctx.category,
                ctx.recommended_voice,
                ctx.tone_and_style,
            )
            return ctx
        except Exception as exc:
            logger.warning("Gemini content classification failed (%s), falling back to heuristic", exc)

    return classify_content_heuristic(transcript_text, gender=gender)
