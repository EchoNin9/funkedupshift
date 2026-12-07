# Content Studio render/generate Lambda (JIN-12): Python 3.13 Lambda base +
# static ffmpeg/ffprobe + one caption font. Build context is src/lambda/
# (only content/ and common/ are copied). Built and pushed by
# null_resource.contentRenderImage in infra/content_generate.tf, tagged with
# a hash of this file + content/**/*.py + common/**/*.py, and smoke-tested in
# PR Check (job content-render-image runs content/render_smoke.py inside it).
#
# Base images are pinned by (multi-arch index) digest so a rebuild is
# reproducible; the tag is kept for readability. To update: resolve the new
# digest of the tag (e.g. `docker buildx imagetools inspect <image>:<tag>`),
# replace it here, and let PR Check's smoke test vet it.

# Static, self-contained ffmpeg 7.1 build (libx264, aac, freetype/drawtext).
FROM mwader/static-ffmpeg:7.1@sha256:a8090df5f5608daef387e1b2e93b98aaacb4d92153ad904e7d715c725724fca4 AS ffmpeg

# Caption font from Debian's fonts-dejavu-core (known path, free licence).
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS fonts
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

FROM public.ecr.aws/lambda/python:3.13@sha256:df46e6fc1ab066fb5503922cfed1b81745260bbcd9116c5a7bea6ea331763ceb
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=fonts /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf /opt/fonts/caption.ttf
COPY common/ ${LAMBDA_TASK_ROOT}/common/
COPY content/ ${LAMBDA_TASK_ROOT}/content/
ENV FFMPEG_PATH=/usr/local/bin/ffmpeg \
    FFPROBE_PATH=/usr/local/bin/ffprobe \
    CONTENT_FONT_FILE=/opt/fonts/caption.ttf
CMD ["content.generate.handler"]
