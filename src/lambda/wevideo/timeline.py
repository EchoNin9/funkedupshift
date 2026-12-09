"""
WeVideo timeline XML builder + raw-XML guard.

Format taken from WeVideo's "Programmatic video creation" guide
(https://www.wevideo.com/documentation/docs/guides/video-creation):

    <timeline version="1">
      <layers>
        <layer> <video src=".." duration="3000"/> <image src=".." duration="5000"/> </layer>
        <layer> <audio src=".." duration="30000"/> </layer>
      </layers>
    </timeline>

  * durations are milliseconds; items inside a layer play sequentially
  * the FIRST layer paints on top; background audio goes in a later layer
  * every src must be a publicly reachable HTTPS URL (we pass presigned S3 GETs)

Our project model is deliberately simple: visual clips (video/image) in their
listed order on one layer, audio clips in order on a second layer underneath.
Anything fancier (text, transitions, filters) goes through the raw
`timelineXml` override.
"""
import re
from xml.sax.saxutils import escape

MAX_RAW_XML_BYTES = 200 * 1024

_FORBIDDEN_RAW = re.compile(r"<!\s*(DOCTYPE|ENTITY)|<\?xml-stylesheet", re.IGNORECASE)


class TimelineError(ValueError):
    pass


def buildTimelineXml(clips):
    """clips: ordered list of {"kind": video|image|audio, "src": https URL, "durationMs": int}."""
    visual, audio = [], []
    for c in clips:
        kind = c.get("kind")
        if kind not in ("video", "image", "audio"):
            raise TimelineError(f"unsupported clip kind: {kind!r}")
        src = str(c.get("src") or "")
        if not src.startswith("https://"):
            raise TimelineError("clip src must be an https URL")
        duration = int(c.get("durationMs"))
        if duration <= 0:
            raise TimelineError("clip duration must be positive")
        attr = escape(src, {'"': "&quot;"})
        el = f'<{kind} src="{attr}" duration="{duration}"/>'
        (audio if kind == "audio" else visual).append(el)
    if not visual and not audio:
        raise TimelineError("timeline has no clips")

    layers = []
    if visual:
        layers.append("<layer>" + "".join(visual) + "</layer>")
    if audio:
        layers.append("<layer>" + "".join(audio) + "</layer>")
    return '<timeline version="1"><layers>' + "".join(layers) + "</layers></timeline>"


def validateRawTimelineXml(xml):
    """Minimal checks on a user-supplied timeline. We never parse it ourselves
    (WeVideo does), but still refuse DOCTYPE/ENTITY declarations so nothing
    XXE-shaped is ever forwarded, and cap the size. Returns the stripped XML."""
    if not isinstance(xml, str):
        raise TimelineError("timelineXml must be a string")
    xml = xml.strip()
    if not xml:
        raise TimelineError("timelineXml is empty")
    if len(xml.encode("utf-8")) > MAX_RAW_XML_BYTES:
        raise TimelineError(f"timelineXml exceeds {MAX_RAW_XML_BYTES // 1024} KB")
    if _FORBIDDEN_RAW.search(xml):
        raise TimelineError("timelineXml may not contain DOCTYPE/ENTITY declarations")
    if not re.match(r"^(<\?xml[^>]*\?>\s*)?<timeline[\s>]", xml):
        raise TimelineError("timelineXml must have a <timeline> root element")
    return xml
