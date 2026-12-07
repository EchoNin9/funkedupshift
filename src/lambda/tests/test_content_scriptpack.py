"""Script-pack schema (content/scriptpack.py): strict, pure validation."""
import copy

import pytest

from content import scriptpack
from content.models import ValidationError

MID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def pack(**over):
    p = {
        "angle": "Why the bassline matters",
        "reel": {
            "voiceover": [{"text": "Hook line.", "durationSec": 3}, {"text": "Payoff.", "durationSec": 4.5}],
            "shots": [{"description": "Close-up of hands", "durationSec": 4, "mediaId": MID},
                      {"description": "City at night", "durationSec": 5, "brollQuery": "city night"}],
        },
        "carousel": {"slides": [{"heading": "One", "body": "First"}, {"heading": "Two"}]},
        "image": {"heading": "Single", "body": "Copy", "mediaId": MID},
        "story": {"text": "Out now"},
        "caption": "New track out today.",
        "hashtags": ["#Funk", "music", "#funk"],
        "imagePrompts": ["a neon bass guitar"],
        "sonovidPrompt": "a dancing robot",
    }
    p.update(over)
    return p


def errorsOf(p):
    with pytest.raises(ValidationError) as ei:
        scriptpack.validateScriptPack(p)
    return ei.value.errors


def test_valid_pack_is_normalised():
    out = scriptpack.validateScriptPack(pack())
    assert out["hashtags"] == ["#funk", "#music"]  # normalised, deduped, order kept
    assert out["reel"]["shots"][0]["mediaId"] == MID
    assert out["reel"]["voiceover"][1]["durationSec"] == 4.5
    assert out["carousel"]["slides"][1] == {"heading": "Two", "body": ""}
    assert out["sonovidPrompt"] == "a dancing robot"
    assert scriptpack.referencedMediaIds(out) == [MID, MID]
    assert scriptpack.wantsSonovid(out)


def test_single_format_is_enough_and_optional_fields_default():
    out = scriptpack.validateScriptPack({"angle": "a", "story": {"text": "hi"}, "caption": "", "hashtags": []})
    assert set(out) == {"angle", "story", "caption", "hashtags", "imagePrompts"}
    assert out["imagePrompts"] == []
    assert not scriptpack.wantsSonovid(out)


def test_needs_at_least_one_format():
    errs = errorsOf({"angle": "a", "caption": "c", "hashtags": []})
    assert any("at least one of" in e for e in errs)


@pytest.mark.parametrize("missing", ["angle", "caption", "hashtags"])
def test_required_top_level_fields(missing):
    p = pack()
    del p[missing]
    assert any(missing in e for e in errorsOf(p))


def test_unknown_fields_rejected_at_every_level():
    p = pack(extra=1)
    p["reel"]["voiceover"][0]["voice"] = "x"
    p["carousel"]["slides"][0]["font"] = "y"
    p["story"]["bg"] = "z"
    errs = errorsOf(p)
    assert any("scriptPack: unknown field 'extra'" in e for e in errs)
    assert any("reel.voiceover[0]: unknown field 'voice'" in e for e in errs)
    assert any("carousel.slides[0]: unknown field 'font'" in e for e in errs)
    assert any("story: unknown field 'bg'" in e for e in errs)


def test_reel_over_60_seconds_rejected():
    p = pack()
    p["reel"]["voiceover"] = [{"text": "x", "durationSec": 31}, {"text": "y", "durationSec": 30}]
    assert any("at most 60s" in e for e in errorsOf(p))
    p = pack()
    p["reel"]["shots"] = [{"description": "x", "durationSec": 60}, {"description": "y", "durationSec": 1}]
    assert any("reel.shots total 61s" in e for e in errorsOf(p))


@pytest.mark.parametrize("bad", [0, 0.1, 61, "3", True, None, float("nan")])
def test_line_duration_bounds(bad):
    p = pack()
    p["reel"]["voiceover"][0]["durationSec"] = bad
    assert any("reel.voiceover[0].durationSec" in e for e in errorsOf(p))


def test_carousel_slide_count_1_to_10():
    p = pack(carousel={"slides": []})
    assert any("1-10 entries" in e for e in errorsOf(p))
    p = pack(carousel={"slides": [{"heading": str(i)} for i in range(11)]})
    assert any("1-10 entries (got 11)" in e for e in errorsOf(p))
    out = scriptpack.validateScriptPack(pack(carousel={"slides": [{"heading": str(i)} for i in range(10)]}))
    assert len(out["carousel"]["slides"]) == 10


def test_caption_limit_includes_hashtags():
    assert any("caption must be at most 2200" in e for e in errorsOf(pack(caption="x" * 2201)))
    # 2190-char caption + "\n\n#abcdefgh" (11) = 2201 -> over
    errs = errorsOf(pack(caption="x" * 2190, hashtags=["abcdefgh"]))
    assert any("caption plus hashtags" in e for e in errs)
    ok = scriptpack.validateScriptPack(pack(caption="x" * 2189, hashtags=["abcdefgh"]))
    assert len(scriptpack.captionWithHashtags(ok["caption"], ok["hashtags"])) == 2200


def test_hashtag_cap_30_after_dedupe():
    tags = [f"tag{i}" for i in range(30)] + ["#TAG0", "tag1"]  # duplicates don't count
    assert len(scriptpack.validateScriptPack(pack(hashtags=tags))["hashtags"]) == 30
    errs = errorsOf(pack(hashtags=[f"tag{i}" for i in range(31)]))
    assert any("at most 30" in e for e in errs)


@pytest.mark.parametrize("bad", ["", "#", "two words", "semi;colon", "a" * 101, 5, None])
def test_invalid_hashtags(bad):
    assert any("hashtags[0]" in e for e in errorsOf(pack(hashtags=[bad])))


def test_hashtag_normalisation():
    assert scriptpack.normalizeHashtag("  ##FunkyShift ") == "#funkyshift"
    assert scriptpack.normalizeHashtag("café_2026") == "#café_2026"


def test_oversized_strings_and_pack():
    assert any("angle must be at most 300" in e for e in errorsOf(pack(angle="x" * 301)))
    assert any("story.text must be at most 250" in e for e in errorsOf(pack(story={"text": "x" * 251})))
    big = pack(imagePrompts=["x" * 1000] * 10, caption="y" * 2000)
    big["reel"]["voiceover"] = [{"text": "z" * 300, "durationSec": 1} for _ in range(20)]
    big["carousel"]["slides"] = [{"heading": "h" * 120, "body": "b" * 600} for _ in range(10)]
    big["reel"]["shots"] = [{"description": "d" * 500, "durationSec": 1, "brollQuery": "q" * 100} for _ in range(30)]
    big["extraPadding"] = "p" * 40000
    errs = errorsOf(big)
    assert len(errs) == 1 and "limit is 65536" in errs[0]


def test_bad_media_id_and_types():
    p = pack(image={"heading": "x", "mediaId": "not-a-uuid"})
    assert any("image.mediaId" in e for e in errorsOf(p))
    assert errorsOf("nope") == ["script pack must be a JSON object."]
    assert any("reel must be an object" in e for e in errorsOf(pack(reel=[])))


def test_all_errors_reported_together():
    p = pack(angle="", caption=5, hashtags="x")
    errs = errorsOf(p)
    assert len(errs) >= 3


def test_input_not_mutated():
    p = pack()
    before = copy.deepcopy(p)
    scriptpack.validateScriptPack(p)
    assert p == before
