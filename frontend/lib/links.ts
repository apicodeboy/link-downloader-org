import type { FormatOption } from "./types";

/** Most links that can wait in the list at once. Finished ones don't count. */
export const MAX_BATCH_LINKS = 25;

const LEADING = /^[(<[{"'“‘]+/;
const TRAILING = /[)>\]}"'”’.,;:!?…]+$/;
const WITH_SCHEME = /^https?:\/\/[^\s/]+\.[^\s]+/i;
// Pasted without https://, e.g. "youtu.be/abc" or "www.instagram.com/reel/…"
const BARE = /^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\/\S*/i;

/**
 * Every link in pasted text, in order, without repeats: one per line, separated by spaces
 * or commas, or inside a sentence ("look at this https://…!"). Words that aren't links are
 * ignored; the server decides which sites are supported.
 */
export function extractLinks(text: string): string[] {
  const seen = new Set<string>();
  const links: string[] = [];
  for (const raw of text.split(/\s+|,(?=(?:https?:\/\/|www\.))/i)) {
    const token = raw.replace(LEADING, "").replace(TRAILING, "");
    if (!WITH_SCHEME.test(token) && !BARE.test(token)) continue;
    if (seen.has(token)) continue;
    seen.add(token);
    links.push(token);
  }
  return links;
}

export type Quality = "best" | "1080" | "720" | "480";

export const QUALITIES: { value: Quality; label: string }[] = [
  { value: "best", label: "Best available" },
  { value: "1080", label: "Up to 1080p" },
  { value: "720", label: "Up to 720p" },
  { value: "480", label: "Up to 480p (smaller files)" },
];

/**
 * The offered format to download for a quality setting: the tallest one that doesn't go
 * over it, or the smallest one if every option is taller.
 */
export function pickFormat(formats: FormatOption[], quality: Quality): FormatOption | null {
  if (formats.length === 0) return null;
  const best = formats.find((f) => f.format_id === "best") ?? formats[0];
  if (quality === "best") return best;
  const max = Number(quality);
  const sized = formats.filter((f) => f.format_id !== "best" && f.height);
  const fits = sized.filter((f) => f.height! <= max).sort((a, b) => b.height! - a.height!);
  if (fits.length) return fits[0];
  return [...sized].sort((a, b) => a.height! - b.height!)[0] ?? best;
}
