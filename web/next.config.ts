import type { NextConfig } from "next"

const staticExport = process.env.STATIC_EXPORT === "1"

const nextConfig: NextConfig = staticExport
  ? {
      output: "export",
      images: { unoptimized: true },
    }
  : {
      async rewrites() {
        return [
          { source: "/api/:path*", destination: "http://127.0.0.1:8080/api/:path*" },
          { source: "/health", destination: "http://127.0.0.1:8080/health" },
        ]
      },
    }

export default nextConfig
