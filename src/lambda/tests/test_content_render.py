"""ffmpeg argv construction (content/render.py) -- pure functions, no ffmpeg.
The same builders are exercised against a real ffmpeg by
content/render_smoke.py (PR Check `content-render-image` job)."""
import os
import string

import pytest

from content import render


def _after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_plan_reel_covers_voiceover_and_caps_at_60():
    total, segs = render.planReel([3.0, 4.0], [2, 2])
    assert total == pytest.approx(7.6)  # voice + tail beats the 4s shot list
    assert sum(segs) == pytest.approx(total) and segs[0] == pytest.approx(segs[1])
    total, segs = render.planReel([2.0], [10, 20])
    assert total == 30 and segs == [10, 20]
    total, segs = render.planReel([50.0, 20.0], [30, 30])
    assert total == 60.0 and sum(segs) == pytest.approx(60.0)


def test_caption_timings_end_to_end_and_clip():
    assert render.captionTimings([1.5, 2.0], 10) == [(0.0, 1.5), (1.5, 3.5)]
    assert render.captionTimings([40, 30, 5], 60) == [(0.0, 40.0), (40.0, 60.0)]


def test_segment_dimensions_and_sources():
    v = render.segmentArgv({"type": "video", "path": "/tmp/w/a.mp4"}, 2.5, "/tmp/w/s.mp4")
    assert v[:1] == [render.FFMPEG] and "-stream_loop" in v and _after(v, "-t") == "2.5"
    assert "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" in _after(v, "-vf")
    assert "-an" in v and _after(v, "-c:v") == "libx264"
    i = render.segmentArgv({"type": "image", "path": "/tmp/w/a.jpg"}, 3, "/tmp/w/s.mp4")
    assert _after(i, "-loop") == "1"
    c = render.segmentArgv({"type": "color"}, 1, "/tmp/w/s.mp4")
    assert _after(c, "-f") == "lavfi" and "s=1080x1920" in _after(c, "-i")


def test_reel_argv_dimensions_codecs_and_captions():
    argv = render.reelArgv("/tmp/w/list.txt", ["/tmp/w/v0.mp3", "/tmp/w/v1.mp3"],
                           [("/tmp/w/c0.txt", 0, 1.5), ("/tmp/w/c1.txt", 1.5, 3.25)], 3.85, "/tmp/w/reel.mp4",
                           fontFile="/opt/fonts/caption.ttf")
    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
    graph = _after(argv, "-filter_complex")
    assert graph.count("drawtext=") == 2
    assert "textfile=/tmp/w/c0.txt" in graph and "expansion=none" in graph
    assert "enable='between(t,0,1.5)'" in graph and "enable='between(t,1.5,3.25)'" in graph
    assert "fontfile=/opt/fonts/caption.ttf" in graph
    assert "[1:a][2:a]concat=n=2:v=0:a=1" in graph and "apad=whole_dur=3.85" in graph
    assert _after(argv, "-t") == "3.85"
    assert _after(argv, "-c:v") == "libx264" and _after(argv, "-pix_fmt") == "yuv420p"
    assert _after(argv, "-c:a") == "aac" and _after(argv, "-movflags") == "+faststart"
    maps = [argv[i + 1] for i, a in enumerate(argv) if a == "-map"]
    assert maps == ["[v]", "[vo]"]


def test_reel_argv_mixes_music_bed_under_voice():
    argv = render.reelArgv("/tmp/w/l.txt", ["/tmp/w/v0.mp3"], [], 5, "/tmp/w/o.mp4", musicPath="/tmp/w/m.mp3")
    assert argv[argv.index("/tmp/w/m.mp3") - 3:argv.index("/tmp/w/m.mp3")] == ["-stream_loop", "-1", "-i"]
    graph = _after(argv, "-filter_complex")
    assert f"[2:a]aresample=44100,{render._AUDIO_FMT},volume={render.MUSIC_VOLUME}[bed]" in graph
    assert f"aresample=44100,{render._AUDIO_FMT},apad=" in graph  # mono voice upmixed to match the bed
    assert "[vo][bed]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]" in graph
    assert "[0:v]null[v]" in graph  # no captions -> passthrough
    maps = [argv[i + 1] for i, a in enumerate(argv) if a == "-map"]
    assert maps == ["[v]", "[a]"]


def test_reel_argv_no_music_fallback_is_voice_only():
    argv = render.reelArgv("/tmp/w/l.txt", ["/tmp/w/v0.mp3"], [], 5, "/tmp/w/o.mp4", musicPath=None)
    graph = _after(argv, "-filter_complex")
    assert "amix" not in graph and "[bed]" not in graph and "-stream_loop" not in argv
    assert argv.count("-i") == 2  # segments + one voice line


def test_reel_needs_voice():
    with pytest.raises(ValueError):
        render.reelArgv("/tmp/w/l.txt", [], [], 5, "/tmp/w/o.mp4")


@pytest.mark.parametrize("w,h", [(1080, 1350), (1080, 1920)])
def test_still_dimensions_and_text(w, h):
    layout = render.layoutStill("Head line that wraps onto a second line here", "Body", w, h)
    blocks = [(f"/tmp/w/{role}.txt", size, y) for role, _, size, y in layout["blocks"]]
    argv = render.stillArgv({"type": "image", "path": "/tmp/w/bg.jpg"}, w, h, blocks, "/tmp/w/o.jpg",
                            boxTop=layout["top"])
    vf = _after(argv, "-vf")
    assert vf.startswith(f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}")
    assert "drawbox=" in vf and vf.count("drawtext=") == 2
    assert _after(argv, "-frames:v") == "1" and argv[-1] == "/tmp/w/o.jpg"
    assert blocks[1][2] > blocks[0][2]  # body below the heading


# --- text layout: everything stays inside the frame -------------------------------

WIDE = "WM"  # the widest glyphs of the font


def _assertInside(layoutBlocks, w, h, bottomPad, sidePad=render.SIDE_PAD, border=0):
    for _, text, size, y in layoutBlocks:
        lines = text.split("\n")
        for line in lines:
            assert render.textWidth(line, size) <= w - 2 * (sidePad + border), (line, size)
        assert y - border >= 0
        assert y + render.blockHeight(len(lines), size) + border <= h - bottomPad, (y, len(lines), size)


def _maxText(n, word="Mmmmmmm"):
    """n characters of realistic-but-wide text."""
    return ((word + " ") * (n // (len(word) + 1) + 1))[:n].strip()


@pytest.mark.parametrize("w,h,headingSize,heading,body", [
    # carousel slide / single image: 120-char heading + 600-char body (scriptpack maxima)
    (1080, 1350, render.HEADING_FONT_SIZE, _maxText(120).upper(), _maxText(600)),
    (1080, 1350, render.HEADING_FONT_SIZE, "W" * 120, "W" * 600),          # no spaces at all, widest glyph
    (1080, 1350, render.HEADING_FONT_SIZE, _maxText(120).upper(), ""),
    (1080, 1350, render.HEADING_FONT_SIZE, "Short", "Short body"),
    # story: 250-char text at the story font size
    (1080, 1920, render.STORY_FONT_SIZE, _maxText(250).upper(), ""),
    (1080, 1920, render.STORY_FONT_SIZE, "W" * 250, ""),
])
def test_still_layout_stays_inside_the_frame_for_max_inputs(w, h, headingSize, heading, body):
    layout = render.layoutStill(heading, body, w, h, headingSize=headingSize)
    assert layout["blocks"]
    _assertInside(layout["blocks"], w, h, render._bottomPad(h))
    assert layout["top"] >= int(h * render.STILL_MIN_TOP_RATIO)
    # heading never overlaps the body
    if len(layout["blocks"]) == 2:
        (_, ht, hs, hy), (_, _, _, by) = layout["blocks"]
        assert by >= hy + render.blockHeight(len(ht.split("\n")), hs)


def test_still_layout_keeps_full_size_when_it_fits_and_shrinks_or_truncates_when_not():
    small = render.layoutStill("Title", "A short body.", 1080, 1350)
    assert [b[2] for b in small["blocks"]] == [render.HEADING_FONT_SIZE, render.BODY_FONT_SIZE]
    assert small["top"] == int(1350 * render.STILL_TOP_RATIO)
    big = render.layoutStill(_maxText(120).upper(), _maxText(600), 1080, 1350)
    assert big["blocks"][0][2] < render.HEADING_FONT_SIZE  # shrunk
    huge = render.layoutStill("W" * 120, "W" * 600, 1080, 1350)
    assert huge["blocks"][-1][1].endswith(render.ELLIPSIS)  # body truncated as a last resort


def test_story_uses_the_story_font_size():
    layout = render.layoutStill("Out now", "", 1080, 1920, headingSize=render.STORY_FONT_SIZE)
    assert layout["blocks"][0][2] == render.STORY_FONT_SIZE


@pytest.mark.parametrize("text", [
    "Hook", _maxText(300), _maxText(300).upper(), "W" * 300, "Second line: 100% {literal} text",
])
def test_caption_layout_stays_inside_the_reel_frame(text):
    wrapped, size, y = render.layoutCaption(text)
    assert render.CAPTION_FONT_MIN <= size <= render.CAPTION_FONT_SIZE
    _assertInside([("cap", wrapped, size, y)], render.REEL_W, render.REEL_H, render.TALL_BOTTOM_PAD,
                  border=int(size * 0.3))


def test_caption_layout_short_line_sits_in_the_lower_third_at_full_size():
    wrapped, size, y = render.layoutCaption("Hook")
    assert (wrapped, size, y) == ("Hook", render.CAPTION_FONT_SIZE, int(render.REEL_H * render.CAPTION_TOP_RATIO))


def test_reel_argv_uses_caption_layout_size_and_position():
    argv = render.reelArgv("/tmp/w/l.txt", ["/tmp/w/v0.mp3"], [("/tmp/w/c0.txt", 0, 1, 50, 1200)], 2, "/tmp/w/o.mp4")
    graph = _after(argv, "-filter_complex")
    assert "fontsize=50" in graph and ":y=1200:" in graph and "boxborderw=15" in graph


def test_wrap_pixels_never_exceeds_width_and_keeps_words():
    lines = render.wrapPixels("the quick brown fox jumps over the lazy dog " * 5, 44, 500)
    assert all(render.textWidth(line, 44) <= 500 for line in lines)
    assert " ".join(lines).split() == ("the quick brown fox jumps over the lazy dog " * 5).split()
    assert render.wrapPixels("a\n\nb", 44, 500) == ["a", "", "b"]  # explicit paragraphs survive
    assert render.wrapPixels("", 44, 500) == []


def test_line_pitch_matches_drawtext_line_spacing():
    # drawtext advances by the font's line height + our line_spacing
    assert "line_spacing=18" in render._drawtext("/tmp/w/t.txt", 72, 0)
    assert render.blockHeight(1, 72) >= 72 * 1.164 + 18


_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


@pytest.mark.skipif(not os.path.exists(_FONT), reason="DejaVuSans-Bold not installed")
def test_advance_table_is_never_narrower_than_the_real_font():
    """The pixel estimate must be an upper bound of what FreeType renders."""
    from PIL import ImageFont
    font = ImageFont.truetype(_FONT, 100)
    samples = [string.printable.strip(), "THE QUICK BROWN FOX", "Wm" * 10, _maxText(80), "1234567890 %{}:"]
    for s in samples:
        assert render.textWidth(s, 100) >= font.getlength(s), s
def test_still_without_media_uses_colour_background():
    argv = render.stillArgv({"type": "color"}, 1080, 1350, [], "/tmp/w/o.jpg")
    assert _after(argv, "-f") == "lavfi" and "s=1080x1350" in _after(argv, "-i")
    assert "drawtext" not in _after(argv, "-vf")


@pytest.mark.parametrize("bad", ["/tmp/a b.txt", "/tmp/a:b.txt", "/tmp/a'b.txt", "/tmp/a,b", "/tmp/[x]"])
def test_unsafe_paths_never_reach_a_filter_graph(bad):
    with pytest.raises(ValueError):
        render.reelArgv("/tmp/l.txt", ["/tmp/v.mp3"], [(bad, 0, 1)], 2, "/tmp/o.mp4")
    with pytest.raises(ValueError):
        render.concatList([bad])


def test_wrap_text_and_duration_parse():
    assert render.wrapText("one two three four", 9) == "one two\nthree\nfour"
    assert render.parseFfmpegDuration("  Duration: 00:01:02.50, start") == pytest.approx(62.5)
    assert render.parseFfmpegDuration("nothing") is None


def test_run_reports_missing_binary():
    with pytest.raises(render.RenderError, match="not installed"):
        render.run(["/nonexistent/ffmpeg-binary", "-version"])
