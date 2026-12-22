// Next embeds these rewrites at build time. Keep browser tests on their own ports.
const backend = `http://127.0.0.1:${Number(process.env.DEMO_BACKEND_PORT ?? 8000)}`;

/** @type {import('next').NextConfig} */
const nextConfig = {
  devIndicators: false,
  // Keep next dev from creating or rewriting AGENTS.md in the checkout.
  agentRules: false,
  experimental: { agentUpgrade: false },
  // Proxy /chat requests to the backend server
  async rewrites() {
    return [
      {
        source: "/chat",
        destination: `${backend}/chat`,
      },
      {
        source: "/chatkit",
        destination: `${backend}/chatkit`,
      },
      {
        source: "/chatkit/:path*",
        destination: `${backend}/chatkit/:path*`,
      },
    ];
  },
};

export default nextConfig;
