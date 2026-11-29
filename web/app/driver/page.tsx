"use client";

/*
 * Driver chat for the signed-in driver's own shipments. All state comes from the API.
 *
 *   GET /api/driver/state ─► TurnResult { messages, strip, shipments, chips, status_box, active_offer_id }
 *   text / chip ───────────► POST /api/driver/message ─► TurnResult
 *   Book / pick a load ────► POST /api/driver/action  ─► TurnResult
 *   Confirm booking ───────► POST /api/driver/action {type:"confirm_booking", token} (only when the server armed
 *                            pending_confirmation after a typed choice; the server books, never this page)
 *
 * Only the offer named by active_offer_id can be booked. The client never decides what is feasible.
 * If a request takes longer than 8 s the typing dots become the coordinator-handoff bubble (the
 * server's answer replaces it when it arrives).
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { LogOut, SendHorizontal } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { useEvents } from "@/lib/useEvents";
import { useMe } from "@/lib/useMe";
import type { DriverAction, LoadRow, Msg, StatusBox, TurnResult } from "@/lib/types";
import s from "./driver.module.css";

// A turn is three model calls in a row (read, decide, reply), so 10-25 s is normal. The page never guesses a failure:
// when a turn really fails the server itself replies with the hand-off text and opens the coordinator card.
const SLOW_MS = 8000;
const SLOW_TEXT = "Still checking the dock chart for you…";

const STATUS_STYLE: Record<StatusBox, string> = {
  CONFIRMED: "confirmed",
  PENDING: "pending",
  "WITH COORDINATOR": "pending",
  "NO BOOKING": "completed",
  CANCELLED: "cancelled",
  ESCALATED: "pending",
};

function statusStyle(label: string) {
  return STATUS_STYLE[label as StatusBox] ?? "pending";
}

export default function Driver() {
  const router = useRouter();
  const { me, error: meError } = useMe("driver");
  const [turn, setTurn] = useState<TurnResult | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [local, setLocal] = useState<Msg[]>([]);
  const [inflight, setInflight] = useState(false);
  const [slow, setSlow] = useState(false);
  const [inking, setInking] = useState(false);
  const [picker, setPicker] = useState(false);
  const [today, setToday] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const busy = useRef(false);
  const prevStatus = useRef<string | null>(null);

  const apply = useCallback((t: TurnResult) => {
    if (prevStatus.current && prevStatus.current !== "CONFIRMED" && t.status_box === "CONFIRMED") {
      setInking(true);
      setTimeout(() => setInking(false), 260);
    }
    prevStatus.current = t.status_box;
    setTurn(t);
    setLocal([]);
    setLoadError(null);
    setUnavailable(false);
  }, []);

  const refetch = useCallback(async () => {
    if (busy.current) return;
    try {
      const next = await api.driverState();
      if (!busy.current) apply(next); // a send started meanwhile: its reply is newer
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) router.replace("/");
      else {
        setUnavailable(e instanceof ApiError && e.status === 503);
        setLoadError(e instanceof Error ? e.message : "Can't load your chat.");
      }
    }
  }, [apply, router]);

  useEffect(() => {
    if (!me) return;
    refetch();
    api.health().then((h) => setToday(h.now), () => undefined);
  }, [me, refetch]);

  // Retry the first load while the API is down.
  useEffect(() => {
    if (!me || turn || !loadError) return;
    const t = setInterval(refetch, 5000);
    return () => clearInterval(t);
  }, [me, turn, loadError, refetch]);

  const { paused } = useEvents(me ? "/api/events?sim=0" : null, () => { refetch(); }, refetch);

  useEffect(() => { end.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [turn, local, inflight, slow]);

  async function run(call: () => Promise<TurnResult>, echo?: string) {
    if (busy.current) return;
    busy.current = true;
    setInflight(true);
    setSlow(false);
    setSendError(null);
    if (echo) setLocal([{ id: `local-${Date.now()}`, from: "driver", hhmm: "", kind: "text", text: echo }]);
    const timer = setTimeout(() => setSlow(true), SLOW_MS);
    try {
      apply(await call());
      setPicker(false);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) router.replace("/");
      else {
        setLocal([]);
        setSendError(e instanceof Error ? e.message : "That did not send. Try again.");
      }
    } finally {
      clearTimeout(timer);
      busy.current = false;
      setInflight(false);
      setSlow(false);
    }
  }

  function send(text: string) {
    const t = text.trim();
    if (!t || busy.current) return;
    setDraft("");
    run(() => api.driverMessage(t), t);
  }

  const act = (action: DriverAction, echo?: string) => run(() => api.driverAction(action), echo);

  function chip(c: string) {
    if (/coordinator/i.test(c) && turn && (turn.status_box === "CANCELLED" || !turn.strip)) act({ type: "contact_coordinator" }, c);
    else send(c);
  }

  async function signOut() {
    try { await api.logout(); } catch { /* the cookie expires on its own */ }
    router.replace("/");
  }

  if (meError) return <div className={s.boot}><p className={s.err} role="alert">{meError}</p></div>;
  if (!me) return <div className={s.boot} aria-busy="true" />;

  const strip = turn?.strip ?? null;
  const loads = turn?.shipments ?? [];
  const choosing = loads.length >= 2 && (!strip || picker);
  const statusBox = turn?.status_box;
  const msgs = [...(turn?.messages ?? []), ...local];
  const pending = !inflight ? turn?.pending_confirmation ?? null : null;

  return (
    <div className={s.app}>
      <header className={s.bar}>
        <span className={s.word}>SetuHaul</span>
        <span className={s.who}>{me.name}</span>
        <button className={s.out} onClick={signOut} aria-label="Sign out"><LogOut size={18} aria-hidden /></button>
      </header>
      {paused && <p className={s.live} role="status">Reconnecting. New replies may be late.</p>}

      <section className={s.strip} aria-label="Your shipment" aria-busy={!turn}>
        {!turn ? (
          <div className={s.skelRow} aria-hidden>
            <span className={s.skel} />
            <span className={s.skel} style={{ width: "40%" }} />
          </div>
        ) : choosing ? (
          <LoadPicker loads={loads} onPick={(l) => act({ type: "select_shipment", shipment_id: l.shipment_id }, l.shipment_id)} onClose={strip ? () => setPicker(false) : undefined} />
        ) : strip && strip.cancelled ? (
          <div className={s.cancelled}>
            <span><span className="holder" data-status="cancelled">{strip.shipment_id} · CANCELLED{today ? ` ${shortDate(today)}` : ""}</span></span>
            <span className={s.dest}>{strip.route}</span>
          </div>
        ) : strip ? (
          <>
            <div>
              <span className={s.ship}>{strip.shipment_id}</span>
              <span className={s.dest}>{strip.route}</span>
            </div>
            <div className={s.slot}>
              <span className={s.slotText}>{strip.dock_code && strip.slot_text ? `Dock ${strip.dock_code} · ${strip.slot_text}` : "No slot yet"}</span>
              <span className={`holder ${inking ? "inking" : ""}`} data-status={statusStyle(statusBox ?? "")}>{statusBox}</span>
            </div>
            {loads.length >= 2 && <button className={s.link} onClick={() => setPicker(true)}>Switch load</button>}
          </>
        ) : (
          <div className={s.cancelled}>
            <span className={s.nothing}>No active shipment today</span>
            <button className={s.ghost} onClick={() => act({ type: "contact_coordinator" }, "Contact coordinator")} disabled={inflight}>Contact coordinator</button>
          </div>
        )}
      </section>

      <main className={s.thread} aria-live="polite">
        {loadError && !turn && <p className={s.fail} role="alert">{loadError}{unavailable ? "" : " Trying again."}</p>}
        {msgs.map((m) => (
          <Bubble key={m.id} m={m} active={turn?.active_offer_id ?? null} disabled={inflight}
            onBook={(slotId, offerId, label) => act({ type: "book", slot_id: slotId, offer_id: offerId }, label)} />
        ))}
        {inflight && (
          <p className={s.typing} role="status" aria-label={slow ? SLOW_TEXT : "SetuHaul is typing"}>
            <span /><span /><span />{slow && <em className={s.slowText}>{SLOW_TEXT}</em>}
          </p>
        )}
        <div ref={end} />
      </main>

      {sendError && <p className={s.err} role="alert">{sendError}</p>}

      <footer className={s.composer}>
        {pending && (
          <button className={s.confirm} onClick={() => act({ type: "confirm_booking", token: pending.token }, `Confirm booking ${pending.dock_code} ${pending.start_hhmm}`)}>
            Confirm booking {pending.dock_code} {pending.start_hhmm}
            <small>until {pending.expires_hhmm}</small>
          </button>
        )}
        {!inflight && (turn?.chips.length ?? 0) > 0 && (
          <div className={s.chips}>
            {turn?.chips.map((c) => <button key={c} className={s.chip} onClick={() => chip(c)}>{c}</button>)}
          </div>
        )}
        <form className={s.form} onSubmit={(e) => { e.preventDefault(); send(draft); }}>
          <label htmlFor="msg" className="visually-hidden">Message</label>
          <input id="msg" className={s.input} value={draft} onChange={(e) => setDraft(e.target.value)}
            placeholder={turn?.stage === "NEW" || !turn ? "Tell us what happened" : "Reply here"} autoComplete="off" />
          <button className={s.send} disabled={!draft.trim() || inflight} aria-label="Send"><SendHorizontal size={20} aria-hidden /></button>
        </form>
      </footer>
    </div>
  );
}

function shortDate(iso: string) {
  const m = iso.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return "";
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${Number(m[3])} ${months[Number(m[2]) - 1]}`;
}

function LoadPicker({ loads, onPick, onClose }: { loads: LoadRow[]; onPick: (l: LoadRow) => void; onClose?: () => void }) {
  return (
    <div>
      <div className={s.pickHead}>
        <h2 className={s.pickTitle}>Which load is this about?</h2>
        {onClose && <button className={s.link} onClick={onClose}>Close</button>}
      </div>
      <ul className={s.rows}>
        {loads.map((l) => (
          <li key={l.shipment_id}>
            <button className={s.row} onClick={() => onPick(l)}>
              <span className={s.rowShip}>{l.shipment_id}</span>
              <span className={s.rowRoute}>{l.route}</span>
              <span className="holder" data-status={statusStyle(l.status)}>{l.status}</span>
              <span className={s.rowSlot}>{l.slot_text ?? "No slot yet"}</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Bubble({ m, active, disabled, onBook }: {
  m: Msg; active: string | null; disabled: boolean; onBook: (slotId: string, offerId: string, label: string) => void;
}) {
  if (m.kind === "options" && m.options) {
    const live = !!m.offer_id && m.offer_id === active && !disabled;
    return (
      <div className={s.options}>
        <div className={s.optHead}><span>Options</span>{m.as_of_hhmm && <span className={s.asOf}>as of {m.as_of_hhmm}</span>}</div>
        {m.text && <p className={s.sys} style={{ padding: "8px 12px", textAlign: "left" }}>{m.text}</p>}
        {m.options.map((o) => (
          <div key={o.slot_id} className={s.opt}>
            <span className={s.optDock}>{o.dock_code}</span>
            <span className={s.optBody}>
              <b>{o.start_hhmm}–{o.end_hhmm}</b>
              <small>{o.why}</small>
              {o.needs_approval && <em>Needs coordinator approval{o.approval_reason ? `: ${o.approval_reason}` : ""}</em>}
            </span>
            <button className={s.book} disabled={!live} onClick={() => onBook(o.slot_id, m.offer_id as string, `Book ${o.dock_code} ${o.start_hhmm}`)}>Book</button>
          </div>
        ))}
      </div>
    );
  }
  const cls = m.from === "driver" ? s.driver : m.from === "operations" ? s.ops : m.from === "system" ? s.sys : s.agent;
  return <p className={cls}>{m.text}</p>;
}
