# Content Studio render/generate Lambda (JIN-12): Python 3.13 Lambda base +
# static ffmpeg/ffprobe + one caption font. Build context is src/lambda/
# (only content/ and common/ are copied). Built and pushed by
# null_resource.contentRenderImage in infra/content_generate.tf, tagged with
# a hash of this file + content/**/*.py + common/**/*.py, and smoke-tested in
# PR Check (job content-render-image runs content/render_smoke.py inside it).

# Static, self-contained ffmpeg 7.1 build (libx264, aac, freetype/drawtext).
FROM mwader/static-ffmpeg:7.1 AS ffmpeg

# Caption font from Debian's fonts-dejavu-core (known path, free licence).
FROM debian:bookworm-slim AS fonts
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

FROM public.ecr.aws/lambda/python:3.13
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=fonts /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf /opt/fonts/caption.ttf
COPY common/ ${LAMBDA_TASK_ROOT}/common/
COPY content/ ${LAMBDA_TASK_ROOT}/content/
ENV FFMPEG_PATH=/usr/local/bin/ffmpeg \
    FFPROBE_PATH=/usr/local/bin/ffprobe \
    CONTENT_FONT_FILE=/opt/fonts/caption.ttf
CMD ["content.generate.handler"]
