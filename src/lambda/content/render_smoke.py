"""
End-to-end smoke test of the render argv builders against a REAL ffmpeg.

Not part of the pytest suite (CI's pytest env has no ffmpeg). Run inside the
render container by the PR Check `content-render-image` job, and locally:

    FFMPEG_PATH=/path/to/ffmpeg CONTENT_FONT_FILE=/path/to/font.ttf \
        python -m content.render_smoke

Synthesises inputs with lavfi (test pattern image + clip, sine-tone
"voiceover" and music), renders every output format with and without a
music bed, and checks dimensions / codecs / duration. Exits non-zero on any
failure.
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
                                           ["First line of the voiceover, wrapped", "Second line: 100% {literal} text"])):
        caps.append((render.writeText(p(f"cap_{i}.txt"), render.wrapText(text, render.CAPTION_WRAP)), s, e))

    for music in (p("music.mp3"), None):
        out = p("reel_music.mp4" if music else "reel_nomusic.mp4")
        render.run(render.reelArgv(listFile, voices, caps, total, out, musicPath=music))
        _expect(out, render.REEL_W, render.REEL_H, codec="h264", audio="aac")
        got = render.probeDuration(out)
        assert abs(got - total) < 0.25, f"{out}: duration {got}, want {total}"

    head = render.writeText(p("head.txt"), render.wrapText("A heading that is long enough to wrap", render.HEADING_WRAP))
    body = render.writeText(p("body.txt"), render.wrapText("Body copy with 50% {braces} and: colons.", render.BODY_WRAP))
    for name, bg, w, h in (
        ("slide.jpg", {"type": "image", "path": p("img.jpg")}, render.POST_W, render.POST_H),
        ("image_color.jpg", {"type": "color"}, render.POST_W, render.POST_H),
        ("story.jpg", {"type": "video", "path": p("clip.mp4")}, render.STORY_W, render.STORY_H),
    ):
        top, blocks = render.textBlocks("x\nx", "y", w, h, head, body)
        render.run(render.stillArgv(bg, w, h, blocks, p(name), boxTop=top))
        _expect(p(name), w, h, codec="mjpeg")
    print("render smoke: all outputs OK")


if __name__ == "__main__":
    main()
