"use client";

import { useSyncExternalStore } from "react";
import { ApiError, api, errorMessage } from "./api";
import { formatDuration, isActive } from "./format";
import { MAX_BATCH_LINKS, pickFormat, type Quality } from "./links";
import type { AnalysisResult, ApiErrorBody, DownloadResult, Job } from "./types";

/**
 * The list of pasted links and the queue that works through it.
 *
 * Each link is analyzed, then downloaded at the chosen quality. Only as many links run at
 * once as the server allows this visitor (their max_pending_jobs); the rest wait their turn.
 * All running jobs are polled with one request, so a long list doesn't use up the API rate
 * limit. The store lives outside React, so a batch keeps going while the visitor looks at
 * other pages, and is gone after a reload (finished downloads are still in History).
 */

export type Phase = "waiting" | "analyzing" | "downloading" | "done" | "failed";

export interface BatchItem {
  key: string;
  url: string;
  phase: Phase;
  analysis: Job<AnalysisResult> | null;
  download: Job<DownloadResult> | null;
  /** Why the link stopped, when phase is "failed". */
  error: ApiErrorBody | null;
  /** Short-lived status, such as waiting for a free slot. */
  note: string | null;
}

export interface BatchState {
  items: BatchItem[];
  quality: Quality;
  pollError: string | null;
}

export interface AddResult {
  added: number;
  duplicates: number;
  /** Links that didn't fit because the list is full. */
  leftover: string[];
}

type Slot = "analysis" | "download";
interface Waiter {
  key: string;
  slot: Slot;
  resolve: (job: Job | null) => void;
}

const POLL_MS = 2000;
const MAX_STATUS_IDS = 50; // matches the server's limit
const MAX_WAITS = 60; // "too busy" answers in a row before a link gives up (several minutes)
const QUALITY_KEY = "vd.batch-quality";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
const EMPTY: BatchState = { items: [], quality: "best", pollError: null };

class BatchStore {
  private state: BatchState = EMPTY;
  private listeners = new Set<() => void>();
  private running = new Set<string>();
  private waiters = new Map<string, Waiter>(); // by job id
  private pollTimer: ReturnType<typeof setTimeout> | null = null;
  private pollFailures = 0;
  private concurrency = 1;
  private seq = 0;
  private qualityLoaded = false;

  subscribe = (fn: () => void) => {
    this.listeners.add(fn);
    if (!this.qualityLoaded) this.loadQuality();
    return () => {
      this.listeners.delete(fn);
    };
  };

  getSnapshot = () => this.state;

  setConcurrency = (n: number) => {
    this.concurrency = Math.max(1, Math.floor(n) || 1);
    this.pump();
  };

  setQuality = (quality: Quality) => {
    this.set({ quality });
    try {
      localStorage.setItem(QUALITY_KEY, quality);
    } catch {
      // Storage blocked (private window): the choice just isn't remembered.
    }
  };

  /** Queue links that aren't already in the list. */
  add = (urls: string[]): AddResult => {
    const have = new Set(this.state.items.map((i) => i.url));
    const fresh = [...new Set(urls)].filter((u) => !have.has(u));
    const unfinished = this.state.items.filter((i) => i.phase !== "done" && i.phase !== "failed").length;
    const take = fresh.slice(0, Math.max(0, MAX_BATCH_LINKS - unfinished));
    const items: BatchItem[] = take.map((url) => ({
      key: `link-${++this.seq}`, url, phase: "waiting", analysis: null, download: null, error: null, note: null,
    }));
    if (items.length) this.set({ items: [...this.state.items, ...items] });
    this.pump();
    return { added: take.length, duplicates: urls.length - fresh.length, leftover: fresh.slice(take.length) };
  };

  retry = (key: string) => {
    if (!this.item(key) || this.running.has(key)) return;
    this.update(key, { phase: "waiting", analysis: null, download: null, error: null, note: null });
    this.pump();
  };

  /** Take a link off the list, stopping its job if it can still be stopped. */
  remove = (key: string) => {
    const it = this.item(key);
    if (!it) return;
    this.set({ items: this.state.items.filter((i) => i.key !== key) });
    for (const [id, w] of this.waiters) {
      if (w.key === key) {
        this.waiters.delete(id);
        w.resolve(null);
      }
    }
    const job = [it.download, it.analysis].find((j) => j && isActive(j.status));
    if (job) void api(`/api/jobs/${job.id}/cancel`, { method: "POST" }).catch(() => {});
  };

  clearFinished = () => {
    this.set({ items: this.state.items.filter((i) => i.phase !== "done" && i.phase !== "failed") });
  };

  /** Follow a download started from a link's details (a different resolution). */
  track = (key: string, job: Job<DownloadResult>) => {
    if (!this.item(key)) return;
    this.update(key, { phase: "downloading", download: job, error: null, note: null });
    void this.watch(key, "download", job).then((done) => {
      if (done && this.item(key)) this.finish(key, done);
    });
  };

  // ---- internals ----

  private loadQuality() {
    this.qualityLoaded = true;
    try {
      const saved = localStorage.getItem(QUALITY_KEY);
      if (saved === "best" || saved === "1080" || saved === "720" || saved === "480") this.set({ quality: saved });
    } catch {
      // Storage blocked: keep the default.
    }
  }

  private set(patch: Partial<BatchState>) {
    this.state = { ...this.state, ...patch };
    this.listeners.forEach((fn) => fn());
  }

  private item(key: string) {
    return this.state.items.find((i) => i.key === key);
  }

  private update(key: string, patch: Partial<BatchItem>) {
    if (!this.item(key)) return;
    this.set({ items: this.state.items.map((i) => (i.key === key ? { ...i, ...patch } : i)) });
  }

  private fail(key: string, error: ApiErrorBody) {
    this.update(key, { phase: "failed", error, note: null });
  }

  private finish(key: string, job: Job) {
    if (job.status === "completed") this.update(key, { phase: "done", error: null, note: null });
    else this.fail(key, job.error ?? { code: "failed", message: "The download failed." });
  }

  /** Start waiting links while there are free slots. */
  private pump() {
    for (const it of this.state.items) {
      if (this.running.size >= this.concurrency) return;
      if (it.phase === "waiting" && !this.running.has(it.key)) void this.run(it.key);
    }
  }

  private async run(key: string) {
    this.running.add(key);
    try {
      await this.process(key);
    } catch (e) {
      this.fail(key, { code: "internal_error", message: errorMessage(e) });
    } finally {
      this.running.delete(key);
      this.pump();
    }
  }

  private async process(key: string) {
    const url = this.item(key)?.url;
    if (!url) return;
    this.update(key, { phase: "analyzing", error: null, note: null });
    const queued = await this.submit(key, () => api<Job<AnalysisResult>>("/api/media/analyze", { body: { url } }));
    if (!queued) return;
    this.update(key, { analysis: queued });
    const analysis = await this.watch(key, "analysis", queued);
    if (!analysis) return;
    if (analysis.status !== "completed" || !analysis.result) return this.finish(key, analysis);

    const r = analysis.result;
    if (r.too_long) {
      return this.fail(key, { code: "too_long", message: `This video is ${formatDuration(r.duration)} long. ` +
        `The limit is ${formatDuration(r.max_duration_seconds)}.` });
    }
    if (r.is_live) return this.fail(key, { code: "live_content", message: "Live streams can't be downloaded while they're live." });
    const format = pickFormat(r.formats, this.state.quality);
    if (!format) return this.fail(key, { code: "no_formats", message: "No downloadable video was found in this post." });

    this.update(key, { phase: "downloading" });
    const download = await this.submit(key, () => api<Job<DownloadResult>>("/api/media/download", {
      body: { analysis_job_id: analysis.id, format_id: format.format_id },
    }));
    if (!download) return;
    this.update(key, { download });
    const done = await this.watch(key, "download", download);
    if (done) this.finish(key, done);
  }

  /** Create a job, waiting and asking again while the server says it's busy or rate-limited. */
  private async submit<R>(key: string, call: () => Promise<Job<R>>): Promise<Job<R> | null> {
    for (let attempt = 0; ; attempt++) {
      if (!this.item(key)) return null;
      try {
        const job = await call();
        if (!this.item(key)) {
          // Removed while the request was on its way: don't leave the job running.
          if (isActive(job.status)) void api(`/api/jobs/${job.id}/cancel`, { method: "POST" }).catch(() => {});
          return null;
        }
        this.update(key, { note: null });
        return job;
      } catch (e) {
        if (!this.item(key)) return null;
        if (e instanceof ApiError && e.status === 429 && attempt < MAX_WAITS) {
          const seconds = e.retryAfter ?? (e.code === "server_busy" ? 15 : 5);
          this.update(key, {
            note: e.code === "rate_limited" ? `Pausing for the site's rate limit · ${seconds}s`
              : e.code === "server_busy" ? "The server is busy · trying again shortly"
              : "Waiting for a free slot",
          });
          await sleep(seconds * 1000);
          continue;
        }
        this.fail(key, e instanceof ApiError ? { code: e.code, message: e.message } : { code: "network", message: errorMessage(e) });
        return null;
      }
    }
  }

  /** Resolves with the job once it finishes, or null if the link was removed first. */
  private watch<R>(key: string, slot: Slot, job: Job<R>): Promise<Job<R> | null> {
    if (!isActive(job.status)) return Promise.resolve(job);
    return new Promise((resolve) => {
      this.waiters.set(job.id, { key, slot, resolve: resolve as (j: Job | null) => void });
      this.schedulePoll();
    });
  }

  private schedulePoll(delay = POLL_MS) {
    if (this.pollTimer !== null || this.waiters.size === 0) return;
    this.pollTimer = setTimeout(() => {
      this.pollTimer = null;
      void this.poll();
    }, delay);
  }

  private async poll() {
    const ids = [...this.waiters.keys()].slice(0, MAX_STATUS_IDS);
    if (ids.length === 0) return;
    let delay = POLL_MS;
    try {
      const query = ids.map((id) => `ids=${encodeURIComponent(id)}`).join("&");
      const { items } = await api<{ items: Job[] }>(`/api/jobs/status?${query}`);
      this.pollFailures = 0;
      if (this.state.pollError) this.set({ pollError: null });
      const byId = new Map(items.map((j) => [j.id, j]));
      for (const id of ids) {
        const w = this.waiters.get(id);
        if (!w) continue; // removed while we were asking
        const job = byId.get(id);
        if (!job) {
          this.waiters.delete(id);
          this.fail(w.key, { code: "not_found", message: "This job no longer exists. Try again." });
          w.resolve(null);
          continue;
        }
        this.update(w.key, w.slot === "analysis"
          ? { analysis: job as Job<AnalysisResult> }
          : { download: job as Job<DownloadResult> });
        if (!isActive(job.status)) {
          this.waiters.delete(id);
          w.resolve(job);
        }
      }
    } catch (e) {
      this.pollFailures += 1;
      delay = e instanceof ApiError && e.retryAfter ? e.retryAfter * 1000
        : Math.min(15000, POLL_MS * (1 + this.pollFailures));
      this.set({ pollError: errorMessage(e) });
    }
    this.schedulePoll(delay);
  }
}

export const batch = new BatchStore();

export function useBatch(): BatchState {
  return useSyncExternalStore(batch.subscribe, batch.getSnapshot, () => EMPTY);
}
