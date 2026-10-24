"""Unit tests for content classification and persona generation."""

from app.content_classifier import (
    classify_content_heuristic,
    context_from_category,
)


def test_classify_educational_course():
    transcript = (
        "Welcome to this Python tutorial course. Today I will show you how to code a full application. "
        "First, click on the button and install the dependencies. Next, define a function."
    )
    ctx = classify_content_heuristic(transcript, gender="male")
    assert ctx.category == "online_course"
    assert ctx.recommended_voice == "Charon"
    assert "آموزشی" in ctx.tone_and_style
    # Anti-exaggeration instructions must be present
    assert "Strictly avoid exaggerated" in ctx.director_notes
    assert "CRITICAL" in ctx.director_notes

    # Female check
    ctx_f = classify_content_heuristic(transcript, gender="female")
    assert ctx_f.category == "online_course"
    assert ctx_f.recommended_voice == "Kore"


def test_classify_standup_comedy():
    transcript = (
        "So I was at the airport yesterday, haha, what a hilarious crowd! "
        "The comedian told the funniest joke and everyone burst into laughter. Punchline was insane."
    )
    ctx = classify_content_heuristic(transcript, gender="male")
    assert ctx.category == "standup_comedy"
    assert ctx.recommended_voice == "Puck"
    assert "طنز" in ctx.tone_and_style

    ctx_f = classify_content_heuristic(transcript, gender="female")
    assert ctx_f.recommended_voice == "Aoede"


def test_classify_tech_review():
    transcript = (
        "In this video we are unboxing the new smartphone. Let's examine the specs, the camera quality, "
        "battery life, processor performance, and whether the price is worth it."
    )
    ctx = classify_content_heuristic(transcript, gender="male")
    assert ctx.category == "tech_review"
    assert ctx.recommended_voice in ("Charon", "Puck")


def test_classify_documentary():
    transcript = (
        "In the early eighteenth century, humanity witnessed a dramatic shift in world history. "
        "Ancient civilizations battled across continents as the earth and its species evolved."
    )
    ctx = classify_content_heuristic(transcript, gender="male")
    assert ctx.category == "documentary"
    assert ctx.recommended_voice == "Fenrir"
    assert "مستند" in ctx.tone_and_style


def test_manual_category_override():
    ctx = context_from_category("comedy", gender="male")
    assert ctx.category == "standup_comedy"
    assert ctx.recommended_voice == "Puck"

    ctx_doc = context_from_category("documentary", gender="female")
    assert ctx_doc.category == "documentary"
    assert ctx_doc.recommended_voice == "Kore"


def test_video_context_to_voice_profile():
    ctx = context_from_category("online_course", gender="male")
    profile = ctx.to_voice_profile("custom-profile")
    assert profile.id == "custom-profile"
    assert profile.voice_name == "Charon"
    assert "CRITICAL: Strictly avoid exaggerated" in profile.director_notes
