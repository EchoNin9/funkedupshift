import React, { useRef, useState } from "react";
import type { Draft, DraftMedia } from "./api";

/* Format-aware media preview for a draft. Media URLs are presigned (~1h);
 * reloading the page refreshes them. */

const frameCls = "relative w-full overflow-hidden rounded-md bg-black";
const mediaCls = "h-full w-full object-contain";

function isVideo(m: DraftMedia): boolean {
  return m.mimeType.startsWith("video/");
}

const MediaItem: React.FC<{ media: DraftMedia; alt: string }> = ({ media, alt }) =>
  isVideo(media) ? (
    <video className={mediaCls} src={media.url} controls playsInline preload="metadata" />
  ) : (
    <img className={mediaCls} src={media.url} alt={alt} loading="lazy" />
  );

const NoMedia: React.FC = () => (
  <div className="flex aspect-[4/5] w-full items-center justify-center rounded-md bg-surface-3 text-sm text-text-tertiary">
    No media
  </div>
);

const Carousel: React.FC<{ media: DraftMedia[] }> = ({ media }) => {
  const stripRef = useRef<HTMLDivElement>(null);
  const [index, setIndex] = useState(0);

  const goTo = (i: number) => {
    const strip = stripRef.current;
    if (!strip) return;
    const next = Math.max(0, Math.min(media.length - 1, i));
    strip.scrollTo({ left: next * strip.clientWidth, behavior: "smooth" });
    setIndex(next);
  };

  const onScroll = () => {
    const strip = stripRef.current;
    if (!strip || !strip.clientWidth) return;
    setIndex(Math.round(strip.scrollLeft / strip.clientWidth));
  };

  return (
    <div className="space-y-2">
      <div className={`${frameCls} aspect-[4/5]`}>
        <div
          ref={stripRef}
          onScroll={onScroll}
          className="flex h-full w-full snap-x snap-mandatory overflow-x-auto"
          aria-label={`Carousel, ${media.length} slides`}
        >
          {media.map((m, i) => (
            <div key={m.key} className="h-full w-full flex-none snap-center">
              <MediaItem media={m} alt={`Slide ${i + 1} of ${media.length}`} />
            </div>
          ))}
        </div>
        {media.length > 1 && (
          <>
            <button
              type="button"
              onClick={() => goTo(index - 1)}
              disabled={index === 0}
              className="absolute left-2 top-1/2 -translate-y-1/2 rounded-full bg-black/60 px-2.5 py-1 text-white disabled:opacity-30"
              aria-label="Previous slide"
            >
              ‹
            </button>
            <button
              type="button"
              onClick={() => goTo(index + 1)}
              disabled={index >= media.length - 1}
              className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full bg-black/60 px-2.5 py-1 text-white disabled:opacity-30"
              aria-label="Next slide"
            >
              ›
            </button>
          </>
        )}
      </div>
      {media.length > 1 && (
        <div className="flex justify-center gap-1.5">
          {media.map((m, i) => (
            <button
              key={m.key}
              type="button"
              onClick={() => goTo(i)}
              className={`h-2 w-2 rounded-full ${i === index ? "bg-accent-500" : "bg-surface-3"}`}
              aria-label={`Go to slide ${i + 1}`}
              aria-current={i === index}
            />
          ))}
        </div>
      )}
    </div>
  );
};

const DraftPreview: React.FC<{ draft: Draft }> = ({ draft }) => {
  const media = draft.media ?? [];
  const first = media[0];
  if (!first) return <NoMedia />;

  switch (draft.format) {
    case "CAROUSEL":
      return <Carousel media={media} />;
    case "REELS":
      return (
        <div className={`${frameCls} mx-auto aspect-[9/16] max-w-[18rem]`}>
          <MediaItem media={first} alt="Reel" />
        </div>
      );
    case "STORIES":
      return (
        <div className={`${frameCls} mx-auto aspect-[9/16] max-w-[18rem]`}>
          <MediaItem media={first} alt="Story" />
          {draft.storyText && (
            <p className="pointer-events-none absolute inset-x-3 top-1/2 -translate-y-1/2 rounded bg-black/50 px-3 py-2 text-center text-base font-semibold text-white">
              {draft.storyText}
            </p>
          )}
        </div>
      );
    case "IMAGE":
    default:
      return (
        <div className={`${frameCls} aspect-[4/5]`}>
          <MediaItem media={first} alt="Post image" />
        </div>
      );
  }
};

export default DraftPreview;
