import { NextResponse, type NextRequest } from "next/server";

// AgentCore demo deployment: the API sits behind a public Lambda URL that only accepts requests carrying this key.
// Unset (local development) adds nothing.
export function middleware(request: NextRequest) {
  const key = process.env.SETUHAUL_PROXY_KEY;
  if (!key) return NextResponse.next();
  const headers = new Headers(request.headers);
  headers.set("x-setuhaul-proxy", key);
  return NextResponse.next({ request: { headers } });
}

export const config = { matcher: "/api/:path*" };
