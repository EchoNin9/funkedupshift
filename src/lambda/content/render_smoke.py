"""
End-to-end smoke test of the render argv builders against a REAL ffmpeg.

Not part of the pytest suite (CI's pytest env has no ffmpeg). Run inside the
render container by the PR Check `content-render-image` job, and locally:

    FFMPEG_PATH=/path/to/ffmpeg CONTENT_FONT_FILE=/path/to/font.ttf \
        python -m content.render_smoke

Synthesises inputs with lavfi (test pattern image + clip, mono sine-tone
"voiceover" like Polly's, and a mono and a STEREO 48 kHz music bed),
renders every output format with and without a music bed, and checks
dimensions / codecs / duration / channel layout. Text goes through the same
layoutCaption / layoutStill as the worker, with maximum-length inputs.
Exits non-zero on any failure.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from content import render  # noqa: E402


def _ff(*args):
    render.run([render.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", *args])


def _info(path):
    proc = subprocess.run([render.FFMPEG, "-hide_banner", "-i", path], capture_output=True, text=True, check=False)
    return proc.stderr


def _expect(path, w, h, codec=None, audio=None):
    info = _info(path)
    m = re.search(r"Video: (\w+).*?, (\d+)x(\d+)", info)
    assert m, f"{path}: no video stream\n{info}"
    assert (int(m.group(2)), int(m.group(3))) == (w, h), f"{path}: got {m.group(2)}x{m.group(3)}, want {w}x{h}"
    if codec:
        assert m.group(1) == codec, f"{path}: codec {m.group(1)}, want {codec}"
    if audio:
        assert re.search(rf"Audio: {audio}", info), f"{path}: no {audio} audio\n{info}"
    print(f"ok  {os.path.basename(path)}  {w}x{h}")


def main():
    work = tempfile.mkdtemp(prefix="render-smoke-")
    p = lambda name: os.path.join(work, name)  # noqa: E731

    _ff("-f", "lavfi", "-i", "testsrc=s=1600x900:d=1", "-frames:v", "1", "-update", "1", p("img.jpg"))
    _ff("-f", "lavfi", "-i", "testsrc=s=720x1280:r=30:d=2", "-pix_fmt", "yuv420p", "-c:v", "libx264", p("clip.mp4"))
    voices = []
    for i, f in enumerate((440, 660)):
        _ff("-f", "lavfi", "-i", f"sine=frequency={f}:duration=1.5", "-c:a", "libmp3lame", p(f"vo_{i}.mp3"))
        voices.append(p(f"vo_{i}.mp3"))
    _ff("-f", "lavfi", "-i", "sine=frequency=220:duration=2", "-c:a", "libmp3lame", p("music.mp3"))
    # Owner-uploaded beds are usually stereo 44.1/48 kHz while Polly is mono 22/24 kHz.
    _ff("-f", "lavfi", "-i", "sine=frequency=330:duration=2:sample_rate=48000", "-f", "lavfi",
        "-i", "sine=frequency=440:duration=2:sample_rate=48000",
        "-filter_complex", "[0:a][1:a]amerge=inputs=2[a]", "-map", "[a]", "-ac", "2", "-c:a", "aac", p("music_stereo.m4a"))
    # Polly-like voice: mono 24 kHz MP3.
    _ff("-f", "lavfi", "-i", "sine=frequency=550:duration=1.2:sample_rate=24000", "-ac", "1", "-c:a", "libmp3lame",
        p("vo_mono.mp3"))

    durations = [render.probeDuration(v) for v in voices]
    total, segs = render.planReel(durations, [2.0, 2.0, 1.0])
    sources = [{"type": "image", "path": p("img.jpg")}, {"type": "video", "path": p("clip.mp4")}, {"type": "color"}]
    segPaths = []
    for i, (src, d) in enumerate(zip(sources, segs)):
        out = p(f"seg_{i}.mp4")
        render.run(render.segmentArgv(src, d, out))
        segPaths.append(out)
    listFile = render.writeText(p("segments.txt"), render.concatList(segPaths))
    caps = []
    for i, ((s, e), text) in enumerate(zip(render.captionTimings(durations, total),
                                           ["First line of the voiceover, wrapped", "Second line: 100% {literal} text " * 9])):
        wrapped, size, y = render.layoutCaption(text)
        caps.append((render.writeText(p(f"cap_{i}.txt"), wrapped), s, e, size, y))

    for name, music, vo in (
        ("reel_music.mp4", p("music.mp3"), voices),
        ("reel_nomusic.mp4", None, voices),
        ("reel_stereo_bed_mono_voice.mp4", p("music_stereo.m4a"), [p("vo_mono.mp3")]),
    ):
        out = p(name)
        vTotal = total if vo is voices else render.planReel([render.probeDuration(v) for v in vo], [2.0])[0]
        render.run(render.reelArgv(listFile, vo, caps[:len(vo)], vTotal, out, musicPath=music))
        _expect(out, render.REEL_W, render.REEL_H, codec="h264", audio="aac")
        assert re.search(r"Audio: aac.*stereo", _info(out)), f"{out}: audio is not stereo\n{_info(out)}"
        got = render.probeDuration(out)
        assert abs(got - vTotal) < 0.25, f"{out}: duration {got}, want {vTotal}"

    heading = "A HEADING THAT IS LONG ENOUGH TO WRAP " * 3  # ~120 chars, all caps
    body = "Body copy with 50% {braces} and: colons. " * 15   # ~600 chars
    for name, bg, w, h, hs, b in (
        ("slide.jpg", {"type": "image", "path": p("img.jpg")}, render.POST_W, render.POST_H,
         render.HEADING_FONT_SIZE, body),
        ("image_color.jpg", {"type": "color"}, render.POST_W, render.POST_H, render.HEADING_FONT_SIZE, "Short body"),
        ("story.jpg", {"type": "video", "path": p("clip.mp4")}, render.STORY_W, render.STORY_H,
         render.STORY_FONT_SIZE, ""),
    ):
        layout = render.layoutStill(heading, b, w, h, headingSize=hs)
        blocks = [(render.writeText(p(f"{name}-{role}.txt"), text), size, y) for role, text, size, y in layout["blocks"]]
        render.run(render.stillArgv(bg, w, h, blocks, p(name), boxTop=layout["top"]))
        _expect(p(name), w, h, codec="mjpeg")
    print("render smoke: all outputs OK")


if __name__ == "__main__":
    main()
