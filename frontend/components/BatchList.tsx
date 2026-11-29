"use client";

import { useState } from "react";
import { AnalysisView } from "@/components/AnalysisView";
import { JobProgress } from "@/components/JobProgress";
import { Alert, Badge, Button, LinkButton, Spinner } from "@/components/ui";
import { fileUrl } from "@/lib/api";
import { PLATFORM_LABEL, formatBytes, formatDuration, isActive, timeUntil } from "@/lib/format";
import type { FormatOption } from "@/lib/types";
import { batch, type BatchItem } from "@/lib/useBatch";

// Links the server turned down outright: trying the same link again can't help.
const FINAL_ERRORS = new Set([
  "unsupported_site", "invalid_url", "invalid_scheme", "invalid_port", "ip_literal", "blocked_host",
  "blocked_address", "too_long", "live_content", "no_formats",
]);

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export function BatchList({ items, pollError }: { items: BatchItem[]; pollError: string | null }) {
  const ready = items.filter((i) => i.phase === "done" && i.download?.result && timeUntil(i.download.result.expires_at) !== "expired");
  const failed = items.filter((i) => i.phase === "failed").length;
  const working = items.filter((i) => i.phase !== "done" && i.phase !== "failed").length;
  const [saving, setSaving] = useState(false);

  // One file at a time, a moment apart, so the browser treats them as separate downloads.
  const saveAll = async () => {
    setSaving(true);
    for (const it of ready) {
      const a = document.createElement("a");
      a.href = fileUrl(it.download!.result!.media_file_id, true);
      a.download = "";
      document.body.appendChild(a);
      a.click();
      a.remove();
      await sleep(700);
    }
    setSaving(false);
  };

  const summary = [
    `${ready.length} of ${items.length} ready`,
    working > 0 && `${working} in progress`,
    failed > 0 && `${failed} didn't work`,
  ].filter(Boolean).join(" · ");

  return (
    <section aria-labelledby="batch-title" className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 id="batch-title" className="text-sm font-semibold uppercase tracking-wide text-muted">Your links</h2>
          <p className="mt-0.5 text-sm text-muted" aria-live="polite">{summary}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          {ready.length > 1 && (
            <Button onClick={saveAll} loading={saving} className="h-9 px-3">Save all ({ready.length})</Button>
          )}
          {ready.length + failed > 0 && (
            <Button variant="secondary" onClick={batch.clearFinished} className="h-9 px-3">Clear finished</Button>
          )}
        </div>
      </div>
      {ready.length > 1 && (
        <p className="text-xs text-faint">Your browser may ask once to allow this site to download several files.</p>
      )}
      {pollError && <Alert tone="warn">Can&apos;t check progress right now: {pollError} Retrying…</Alert>}
      <ul className="space-y-3">
        {items.map((it) => <BatchRow key={it.key} item={it} startOpen={items.length === 1} />)}
      </ul>
    </section>
  );
}

function BatchRow({ item, startOpen }: { item: BatchItem; startOpen: boolean }) {
  const [open, setOpen] = useState(startOpen);
  const result = item.analysis?.status === "completed" ? item.analysis.result : null;
  const file = item.download?.status === "completed" ? item.download.result : null;
  const expired = file != null && timeUntil(file.expires_at) === "expired";
  const platform = result?.platform ?? item.analysis?.platform ?? null;
  const chosen = (item.download?.options?.format as FormatOption | undefined)?.format_id;

  return (
    <li className="rounded-3xl border border-cream/10 bg-surface/75 p-3 shadow-[0_20px_50px_-30px_rgba(0,0,0,.6)] backdrop-blur-sm sm:p-4">
      <div className="flex items-start gap-3">
        <div className="aspect-[4/5] w-16 shrink-0 overflow-hidden rounded-xl bg-surface-2 sm:aspect-video sm:w-28">
          {result?.thumbnail_file_id ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={fileUrl(result.thumbnail_file_id)} alt="" className="h-full w-full object-cover" />
          ) : (
            <div className="grid h-full place-items-center text-faint">
              {item.phase === "analyzing" ? <Spinner /> : <span aria-hidden>▶</span>}
            </div>
          )}
        </div>

        <div className="min-w-0 flex-1 space-y-1.5">
          <div className="flex items-start gap-2">
            <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
              {platform && <Badge tone="info">{PLATFORM_LABEL[platform] ?? platform}</Badge>}
              {result?.duration != null && <Badge>{formatDuration(result.duration)}</Badge>}
              {result?.entry_count != null && result.entry_count > 1 && <Badge tone="warn">1 of {result.entry_count} in post</Badge>}
            </div>
            <button type="button" onClick={() => batch.remove(item.key)} aria-label="Remove this link" title="Remove"
                    className="-mr-1 -mt-1 grid size-8 shrink-0 place-items-center rounded-lg text-lg leading-none text-muted hover:bg-surface-3 hover:text-fg">
              ×
            </button>
          </div>
          {result?.title ? (
            <>
              <p className="truncate text-sm font-medium">{result.title}</p>
              <p className="truncate text-xs text-faint">{item.url}</p>
            </>
          ) : (
            <p className="truncate text-sm text-muted">{item.url}</p>
          )}

          <RowStatus item={item} />

          {(file || item.phase === "failed" || result) && (
            <div className="flex flex-wrap gap-2 pt-1">
              {file && !expired && (
                <LinkButton href={fileUrl(file.media_file_id, true)} variant="primary" download className="h-9 px-3">Save MP4</LinkButton>
              )}
              {item.phase === "failed" && !FINAL_ERRORS.has(item.error?.code ?? "") && (
                <Button variant="secondary" className="h-9 px-3" onClick={() => batch.retry(item.key)}>Try again</Button>
              )}
              {expired && (
                <Button variant="secondary" className="h-9 px-3" onClick={() => batch.retry(item.key)}>Download again</Button>
              )}
              {result && item.analysis && (
                <Button variant="secondary" className="h-9 px-3" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
                  {open ? "Hide details" : "Caption & options"}
                </Button>
              )}
            </div>
          )}
        </div>
      </div>

      {open && result && item.analysis && (
        <div className="mt-4 border-t border-cream/10 pt-4">
          <AnalysisView analysisJob={item.analysis} result={result} initialFormatId={chosen}
                        onDownload={(job) => batch.track(item.key, job)}
                        downloadJob={item.download} downloadPollError={null} />
        </div>
      )}
    </li>
  );
}

function RowStatus({ item }: { item: BatchItem }) {
  const job = item.phase === "downloading" ? item.download : item.phase === "analyzing" ? item.analysis : null;
  const note = item.note && <p className="text-xs text-warn">{item.note}</p>;

  if (item.phase === "waiting") return <p className="text-xs text-muted">Waiting for its turn</p>;
  if (item.phase === "analyzing" || item.phase === "downloading") {
    if (!job || !isActive(job.status)) {
      return (
        <div className="space-y-1">
          <p className="flex items-center gap-2 text-xs text-muted">
            <Spinner className="size-3" />
            {item.phase === "analyzing" ? "Starting" : "Starting the download"}
          </p>
          {note}
        </div>
      );
    }
    return <div className="space-y-1"><JobProgress job={job} />{note}</div>;
  }
  if (item.phase === "done") {
    const file = item.download?.result;
    if (!file) return null;
    const expired = timeUntil(file.expires_at) === "expired";
    return (
      <p className={expired ? "text-xs text-muted" : "text-xs text-ok"}>
        {expired ? "Expired and deleted from the server." : (
          <>Ready · {file.width}×{file.height} · {formatBytes(file.size_bytes)}{!file.has_audio && " · no audio in source"} ·
            deleted {timeUntil(file.expires_at)}</>
        )}
      </p>
    );
  }
  if (item.error?.code === "cancelled") return <p className="text-xs text-muted">Cancelled.</p>;
  return <p className="text-xs text-bad break-words">{item.error?.message ?? "That didn't work."}</p>;
}
