"use client";

import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { useMe } from "@/components/AppShell";
import { BatchList } from "@/components/BatchList";
import { EXAMPLE_URL, Hero, useBrandCycle } from "@/components/Hero";
import { IconArrow } from "@/components/Icons";
import { Alert } from "@/components/ui";
import { MAX_BATCH_LINKS, QUALITIES, extractLinks, type Quality } from "@/lib/links";
import { minutes, useSiteInfo } from "@/lib/site";
import { batch, useBatch, type AddResult } from "@/lib/useBatch";

export default function DashboardPage() {
  const [text, setText] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const { items, quality, pollError } = useBatch();
  const me = useMe();
  const found = extractLinks(text);

  // Run as many links at once as the server allows this visitor.
  useEffect(() => {
    if (me) batch.setConcurrency(me.limits.max_pending_jobs);
  }, [me]);

  const listRef = useRef<HTMLDivElement>(null);
  const queue = (links: string[]): AddResult | null => {
    setFormError(null);
    setNotice(null);
    if (links.length === 0) {
      setFormError("No links found. Paste links that start with https://, one per line or separated by spaces.");
      return null;
    }
    const res = batch.add(links);
    const skipped = [
      res.duplicates > 0 && `${res.duplicates} already in your list`,
      res.leftover.length > 0 && `${res.leftover.length} left in the box: up to ${MAX_BATCH_LINKS} links can wait at once`,
    ].filter(Boolean);
    if (skipped.length) setNotice(`Added ${res.added} · ${skipped.join(" · ")}`);
    if (res.added > 0) requestAnimationFrame(() => listRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
    return res;
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const res = queue(found);
    if (res) setText(res.leftover.join("\n"));
  };

  // Cmd/Ctrl+Enter submits; plain Enter adds a new line for the next link.
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      e.currentTarget.form?.requestSubmit();
    }
  };

  // Links shared to the site (phone share sheet, bookmarklet, ?url=…) start right away.
  const autoStarted = useRef(false);
  useEffect(() => {
    if (autoStarted.current || !me) return;
    const params = new URLSearchParams(window.location.search);
    const shared = extractLinks([params.get("url"), params.get("text")].filter(Boolean).join("\n"));
    if (shared.length === 0) return;
    autoStarted.current = true;
    window.history.replaceState(null, "", "/");
    queue(shared);
    // queue only uses setters and the batch store, so running once per visitor is right.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [me]);

  const linksInput = useRef<HTMLTextAreaElement>(null);
  const paste = async () => {
    try {
      const clip = (await navigator.clipboard.readText()).trim();
      if (clip) setText((t) => (t.trim() ? `${t.trimEnd()}\n${clip}` : clip));
      linksInput.current?.focus();
    } catch {
      setFormError("Your browser blocked clipboard access. Long-press the box and paste instead.");
    }
  };

  const [brand, pickBrand] = useBrandCycle(text.length > 0);

  return (
    <>
      <Hero brand={brand} headline="Save any video"
            onPickBrand={(b) => { pickBrand(b); linksInput.current?.focus(); }}>
        <form onSubmit={submit}
              className="w-full rounded-[1.75rem] bg-cream p-3 text-cream-ink shadow-[0_30px_60px_-25px_rgba(10,15,5,.8)] sm:p-4">
          <label htmlFor="links" className="sr-only">Video links, one per line</label>
          <div className="relative">
            <textarea id="links" ref={linksInput} rows={3} value={text}
                      placeholder={`${EXAMPLE_URL[brand]}\nPaste one link or many, one per line`}
                      autoComplete="off" autoCapitalize="none" spellCheck={false}
                      onChange={(e) => setText(e.target.value)} onKeyDown={onKeyDown}
                      className="block min-h-[6.5rem] w-full resize-y rounded-2xl border border-cream-ink/15 bg-white/70 py-3 pl-4 pr-20 text-base leading-snug text-cream-ink placeholder:text-cream-ink/40 focus:border-cream-ink/40 focus:outline-none focus:ring-2 focus:ring-cream-ink/15" />
            <button type="button" onClick={paste}
                    className="absolute right-1.5 top-1.5 h-9 rounded-xl px-3 text-xs font-semibold text-cream-ink/70 hover:bg-cream-ink/10 hover:text-cream-ink">
              Paste
            </button>
          </div>
          <div className="mt-2.5 flex items-center gap-2">
            <label htmlFor="quality" className="shrink-0 text-xs font-medium text-cream-ink/70">Quality</label>
            <select id="quality" value={quality} onChange={(e) => batch.setQuality(e.target.value as Quality)}
                    className="h-10 min-w-0 flex-1 rounded-xl border border-cream-ink/15 bg-white/70 px-2.5 text-sm text-cream-ink focus:border-cream-ink/40 focus:outline-none focus:ring-2 focus:ring-cream-ink/15">
              {QUALITIES.map((q) => <option key={q.value} value={q.value}>{q.label}</option>)}
            </select>
            <span className="shrink-0 text-xs tabular-nums text-cream-ink/60" aria-live="polite">
              {found.length === 1 ? "1 link" : `${found.length} links`}
            </span>
          </div>
          <button type="submit"
                  className="mt-2.5 flex h-12 w-full items-center justify-center gap-2 rounded-2xl bg-ink text-sm font-semibold text-cream shadow-[0_8px_20px_-8px_rgba(0,0,0,.6)] transition-colors hover:bg-black disabled:opacity-60">
            {found.length > 1 ? `Download ${found.length} videos` : "Download video"}
            <IconArrow className="size-4" />
          </button>
          {me && (
            <p className="mt-2.5 text-center text-[11px] text-cream-ink/60">
              Up to {minutes(me.limits.max_duration_seconds)} · {me.limits.max_filesize_mb} MB each ·{" "}
              {me.limits.max_pending_jobs} at a time · files deleted after {minutes(me.limits.retention_minutes * 60)}
            </p>
          )}
        </form>
        {formError && <div className="mt-3 w-full"><Alert>{formError}</Alert></div>}
        {notice && <div className="mt-3 w-full"><Alert tone="info">{notice}</Alert></div>}
      </Hero>

      <div ref={listRef} className="mx-auto w-full max-w-5xl scroll-mt-6 space-y-6 px-4 pb-10 sm:px-8">
        {items.length > 0 ? <BatchList items={items} pollError={pollError} /> : <HowItWorks />}
      </div>
    </>
  );
}

function HowItWorks() {
  const site = useSiteInfo();
  const g = site?.guest_limits;
  const faq: [string, string][] = [
    ["Which sites work?", `${(site?.platforms ?? ["X / Twitter", "Instagram", "Facebook", "TikTok", "YouTube", "Reddit"]).join(", ")}. Support varies: platforms change often, and some videos can't be fetched without logging in.`],
    ["Can I download several videos at once?", `Yes. Paste up to ${MAX_BATCH_LINKS} links at a time, from any mix of these sites, one per line or separated by spaces.${g ? ` ${g.max_pending_jobs} download at once and the rest wait their turn.` : ""} Keep this tab open until they're done.`],
    ["Why did a video fail?", "Private, login-only, age-restricted, members-only and DRM-protected videos can't be downloaded. Sometimes a platform is temporarily rate-limiting us. Wait a few minutes and try again."],
    ["How long are my files kept?", g ? `Downloads and edits are deleted from the server after ${minutes(g.retention_minutes * 60)}. Your list of past downloads stays in this browser for ${site?.history_days} days.` : "Files are deleted automatically after a short time."],
    ["Do I need an account?", "No. Your files are private to this browser. Nobody else can see them."],
    ["Is there a limit?", g ? `Videos up to ${minutes(g.max_duration_seconds)} and ${g.max_filesize_mb} MB, and ${g.max_pending_jobs} jobs at a time. Editing works for videos up to ${minutes(g.process_max_duration_seconds)}.` : "Yes, to keep the site fast for everyone."],
    ["Can I use downloaded videos however I like?", "Only if you own them or have the creator's permission. Respect copyright and the platform's terms."],
  ];
  return (
    <div className="space-y-6">
      <div className="grid gap-3 sm:grid-cols-3">
        {[
          ["1. Paste your links", "One link or a whole list, from any mix of sites. You can also share a post straight to this site from your phone."],
          ["2. Pick a quality", "Best available, or a maximum resolution for smaller files. Audio is always included."],
          ["3. Save the MP4s", "Save each video or all of them at once, copy captions, or add your watermark and convert to 9:16 in Edit."],
        ].map(([t, d]) => (
          <div key={t} className="rounded-3xl bg-cream p-5 text-cream-ink shadow-[0_20px_40px_-25px_rgba(0,0,0,.7)]">
            <p className="font-display text-2xl">{t}</p>
            <p className="mt-1 text-sm text-cream-ink/70">{d}</p>
          </div>
        ))}
      </div>
      <section aria-labelledby="faq" id="faq" className="scroll-mt-6">
        <h2 id="faq" className="mb-3 text-sm font-semibold uppercase tracking-wide text-muted">Questions</h2>
        <div className="divide-y divide-cream/10 rounded-3xl border border-cream/10 bg-surface/75 backdrop-blur-sm">
          {faq.map(([q, a]) => (
            <details key={q} className="group px-4 py-3">
              <summary className="cursor-pointer list-none text-sm font-medium marker:hidden">
                <span className="mr-2 inline-block text-faint transition-transform group-open:rotate-90">›</span>{q}
              </summary>
              <p className="mt-2 pl-4 text-sm text-muted">{a}</p>
            </details>
          ))}
        </div>
      </section>
    </div>
  );
}
