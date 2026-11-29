import type {
  Board, BookOptions, Card, DecideBody, DecideResult, DriverAction, Health, LogLine, Me, OtpRequestResult, Plan, ProposeResult, SimState,
  TurnResult,
} from "./types";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function detailOf(body: unknown, fallback: string): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d) && d.length && typeof d[0] === "object" && d[0] && "msg" in d[0]) return String((d[0] as { msg: unknown }).msg);
  }
  return fallback;
}

function csrfToken(): string | null {
  if (typeof document === "undefined") return null;
  const m = document.cookie.split("; ").find((c) => c.startsWith("sh_csrf="));
  return m ? decodeURIComponent(m.slice("sh_csrf=".length)) : null;
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  const unsafe = (init?.method ?? "GET").toUpperCase() !== "GET";
  const csrf = unsafe ? csrfToken() : null;
  try {
    return await fetch(path, {
      credentials: "include",
      ...init,
      headers: { ...(init?.body ? { "Content-Type": "application/json" } : {}), ...(csrf ? { "X-CSRF-Token": csrf } : {}), ...init?.headers },
    });
  } catch {
    throw new ApiError(0, "Can't reach SetuHaul right now. Check your connection and try again.");
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let res = await send(path, init);
  let body: unknown = await res.json().catch(() => null);
  const unsafe = (init?.method ?? "GET").toUpperCase() !== "GET";
  if (res.status === 403 && unsafe && /csrf/i.test(detailOf(body, ""))) {
    // The CSRF token is missing or stale: fetch a fresh one once and retry once.
    const fresh = await send("/api/auth/csrf");
    if (fresh.ok) {
      res = await send(path, init);
      body = await res.json().catch(() => null);
    }
  }
  if (!res.ok) throw new ApiError(res.status, detailOf(body, `Something went wrong (${res.status}).`));
  return body as T;
}

const post = <T>(path: string, data?: unknown) => call<T>(path, { method: "POST", body: data === undefined ? undefined : JSON.stringify(data) });

export function newId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }
}

export const api = {
  health: () => call<Health>("/api/health"),
  otpRequest: (phone: string) => post<OtpRequestResult>("/api/auth/otp/request", { phone }),
  otpVerify: (phone: string, code: string) => post<Me>("/api/auth/otp/verify", { phone, code }),
  me: () => call<Me>("/api/auth/me"),
  logout: () => post<unknown>("/api/auth/logout"),
  driverState: () => call<TurnResult>("/api/driver/state"),
  driverMessage: (text: string) => post<TurnResult>("/api/driver/message", { text, client_message_id: newId() }),
  driverAction: (action: DriverAction) => post<TurnResult>("/api/driver/action", { ...action, client_message_id: newId() }),
  board: (sim: boolean) => call<Board>(`/api/coord/board?sim=${sim ? 1 : 0}`),
  cards: () => call<{ cards: Card[] }>("/api/coord/cards"),
  decide: (cardId: string, body: DecideBody) => post<DecideResult>(`/api/coord/cards/${encodeURIComponent(cardId)}/decide`, body),
  bookOptions: (cardId: string, ignoreFinish: boolean) =>
    call<BookOptions>(`/api/coord/cards/${encodeURIComponent(cardId)}/book-options?ignore_finish=${ignoreFinish ? 1 : 0}`),
  log: () => call<{ lines: LogLine[] }>("/api/coord/log"),
  proposePlan: () => post<ProposeResult>("/api/coord/schedule/propose"),
  latestPlan: () => call<Plan | null>("/api/coord/schedule/latest"),
  simStampede: (n: number) => post<{ sim_id: string }>("/api/coord/sim/stampede", { n }),
  simState: () => call<SimState>("/api/coord/sim/state"),
  simEnd: () => post<unknown>("/api/coord/sim/end"),
  reset: () => post<unknown>("/api/coord/reset"),
};
