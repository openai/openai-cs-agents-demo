import type { NextConfig } from "next";

// Next embeds these rewrites at build time. Browser tests use a dedicated port.
const port = Number(process.env.DEMO_BACKEND_PORT ?? 8000);
const backend = new URL(process.env.CHATKIT_BACKEND_URL || `http://127.0.0.1:${port}`);
if (
  !["http:", "https:"].includes(backend.protocol) ||
  backend.username ||
  backend.password ||
  backend.search ||
  backend.hash
) {
  throw new Error(
    "CHATKIT_BACKEND_URL must be an HTTP(S) base URL without credentials, query or fragment",
  );
}
const base = backend.href.replace(/\/+$/, "");

const nextConfig = {
  devIndicators: false,
  // Keep next dev from creating or rewriting AGENTS.md in the checkout.
  agentRules: false,
  experimental: { agentUpgrade: false },
  async rewrites() {
    return ["/chat", "/chatkit", "/chatkit/:path*"].map((source) => ({
      source,
      destination: base + source,
    }));
  },
} satisfies NextConfig;

export default nextConfig;
