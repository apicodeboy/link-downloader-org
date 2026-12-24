import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { ConnectGuide } from "@/components/ConnectGuide";

export const metadata: Metadata = {
  title: "Connect an AI app",
  description: "Use LinkDownloader from Claude, ChatGPT and other AI apps that support MCP.",
};

export default function ConnectPage() {
  if (process.env.NEXT_PUBLIC_MCP_CONNECT !== "true") notFound();
  return <ConnectGuide />;
}
