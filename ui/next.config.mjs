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
        destination: "http://127.0.0.1:8000/chat",
      },
      {
        source: "/chatkit",
        destination: "http://127.0.0.1:8000/chatkit",
      },
      {
        source: "/chatkit/:path*",
        destination: "http://127.0.0.1:8000/chatkit/:path*",
      },
    ];
  },
};

export default nextConfig;
