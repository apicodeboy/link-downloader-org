"use client";

import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { MCP_URL, useSiteInfo } from "@/lib/site";
import { mins } from "./LegalPage";
import { Badge, Card, CopyButton, Spinner } from "./ui";

type Status = "checking" | "online" | "offline";

/** Asks the public sign-in document, which answers without an account and reveals nothing private. */
function useConnectionStatus(): Status {
  const [status, setStatus] = useState<Status>("checking");
  useEffect(() => {
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), 10000);
    fetch("/.well-known/oauth-protected-resource/mcp", { signal: stop.signal, cache: "no-store" })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error())))
      .then((doc) => setStatus(doc?.resource ? "online" : "offline"))
      .catch(() => setStatus("offline"))
      .finally(() => clearTimeout(timer));
    return () => clearTimeout(timer);
  }, []);
  return status;
}

const TOOLS: [name: string, what: string][] = [
  ["download_video", "Save a video as MP4 with its original audio, from a link"],
  ["download_audio", "Make an audio-only M4A from a downloaded video"],
  ["batch_download, batch_status", "Download up to 10 links at once"],
  ["analyze_video, get_metadata", "Read the date, length, creator and resolutions"],
  ["get_caption", "Get the original caption, word for word"],
  ["job_status, media_info", "Follow progress and check the finished file"],
  ["create_upload_handoff", "Get a direct file link that works for about 10 minutes"],
  ["list_supported_platforms, health", "See what works right now"],
];

function Heading({ children }: { children: ReactNode }) {
  return <h2 className="font-display text-3xl text-cream">{children}</h2>;
}

function Steps({ children }: { children: ReactNode }) {
  return <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm leading-relaxed text-fg/90 marker:text-faint">{children}</ol>;
}

export function ConnectGuide() {
  const status = useConnectionStatus();
  const limits = useSiteInfo()?.guest_limits;
  return (
    <div className="space-y-10">
      <header className="space-y-4">
        <h1 className="font-display text-5xl leading-[1.02] text-cream sm:text-6xl">Use LinkDownloader from your AI app</h1>
        <p className="max-w-prose text-base leading-relaxed text-fg/90">
          Connect once, then ask Claude or ChatGPT to save a video for you. It runs on our server, so your computer
          can stay off.
        </p>
      </header>

      <Card>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm font-medium">Server address</p>
          <span role="status">
            {status === "checking" && <Badge><Spinner className="mr-1.5 size-3" /> Checking</Badge>}
            {status === "online" && <Badge tone="ok">Online</Badge>}
            {status === "offline" && <Badge tone="warn">Not available right now</Badge>}
          </span>
        </div>
        <div className="mt-3 flex flex-col gap-3 sm:flex-row sm:items-center">
          <code className="flex-1 select-all break-all rounded-xl border border-cream/15 bg-black/15 px-3 py-2.5 font-mono text-sm">{MCP_URL}</code>
          <CopyButton text={MCP_URL} label="Copy address" />
        </div>
        <p className="mt-3 text-sm leading-relaxed text-muted">
          You need a LinkDownloader account name and passphrase, which the site owner creates for you. You only type
          them on linkdownloader.org. The AI app never sees them.
        </p>
      </Card>

      <section>
        <Heading>Claude</Heading>
        <Steps>
          <li>Open Settings, then Connectors, and choose Add custom connector. This works in the phone app too.</li>
          <li>Name it LinkDownloader and paste the server address.</li>
          <li>Leave the sign-in method on Detect when connecting, then add it.</li>
          <li>Choose Connect. Sign in on the LinkDownloader page that opens.</li>
        </Steps>
      </section>

      <section>
        <Heading>ChatGPT and other apps</Heading>
        <Steps>
          <li>In ChatGPT on the web, add a custom MCP server. Whether you see this depends on your plan and workspace.</li>
          <li>Paste the server address and choose OAuth if it asks how to sign in.</li>
          <li>Sign in on the LinkDownloader page that opens.</li>
        </Steps>
        <p className="mt-3 text-sm leading-relaxed text-muted">
          Any app that supports remote MCP servers with OAuth can use the same address. The site owner may need to
          allow its return address first.
        </p>
      </section>

      <section>
        <Heading>What you can ask for</Heading>
        <dl className="mt-4 divide-y divide-cream/10 border-y border-cream/10">
          {TOOLS.map(([name, what]) => (
            <div key={name} className="grid gap-1 py-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)] sm:gap-6">
              <dt className="break-words font-mono text-[13px] text-cream">{name}</dt>
              <dd className="text-sm text-fg/90">{what}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section>
        <Heading>Limits</Heading>
        <ul className="mt-3 list-disc space-y-2 pl-5 text-sm leading-relaxed text-fg/90 marker:text-faint">
          <li>Only videos you own or have permission to use.</li>
          <li>Public posts only. Private, login-only, age-restricted, live and DRM-protected videos don&apos;t work.</li>
          {limits && (
            <li>
              Up to {mins(limits.max_duration_seconds)} minutes and {limits.max_filesize_mb} MB per video. Files are
              deleted after {limits.retention_minutes} minutes.
            </li>
          )}
          <li>Each account has a daily download limit. Nothing is ever posted to social media for you.</li>
        </ul>
      </section>

      <section>
        <Heading>For developers</Heading>
        <ul className="mt-3 list-disc space-y-2 pl-5 text-sm leading-relaxed text-fg/90 marker:text-faint">
          <li>Streamable HTTP, protocol versions 2025-03-26 to 2026-07-28. Stateless, JSON responses.</li>
          <li>OAuth 2.1 with PKCE (S256). A request without a token gets a 401 that points to the sign-in documents.</li>
          <li>Client ID metadata documents and dynamic registration both work. Clients are public, without a secret.</li>
          <li>Access tokens last an hour. Refresh tokens last 30 days and change each time they are used.</li>
        </ul>
      </section>
    </div>
  );
}
