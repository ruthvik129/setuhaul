"use client";

/*
 * Coordinator workspace. Everything shown comes from the API; the chart changes only when the server says so.
 *
 *   ┌ bar: wordmark · Chart | Log · as-of clock · Simulate · chime · ? · sign out ┐
 *   ├ amendments (440px) ──────────┬ allotment chart: docks x time, holders as spans ┤
 *   │ cards, candidates, actions    │ now-line, focus outline on the berth being decided │
 *   │ waitlist                      │ "Jaipur DC · Tue 4 Aug · Prepared 10:42 · Live"   │
 *   └───────────────────────────────┴──────────────────────────────────────────────────┘
 *
 *   GET board / cards / log  <- refetched (debounced) on every SSE event, and on reconnect
 *   POST cards/{id}/decide   -> COMMITTED: holders ink in | REFUSED(_STALE): pencil reverts, reason inline
 *   POST schedule/propose    -> facility re-plan (CP-SAT): a REPLAN_PROPOSAL card whose moves are pencilled on the
 *                               chart (dashed at the target, source outlined) until "Approve plan" inks them
 *   SSE down                 -> "Live updates paused", clock pencil, every decision button held
 *
 * Keys: J / K move between cards, Enter expands, "?" lists shortcuts. Decisions are Tab + Enter only.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useRouter } from "next/navigation";
import { Check, CircleAlert, FlaskConical, LogOut, RotateCcw, Shuffle, Truck, Volume2, VolumeX } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { useEvents } from "@/lib/useEvents";
import { useMe } from "@/lib/useMe";
import type { Board, BoardSlot, BookOption, Candidate, Card, CaseHeader, LogLine, PlanMetrics, SimState, SimSummary, SseEvent } from "@/lib/types";
import s from "./coordinator.module.css";

const REPLY_KINDS = new Set(["NO_FEASIBLE_SLOT", "AGENT_FAILURE", "SAFETY", "DRIVER_REQUEST", "STALLED_REQUEST"]);
const DEFAULT_START = 8 * 60;
const DEFAULT_END = 22 * 60;
const SKELETON_DOCKS = ["D1", "D2", "D3", "D4", "D5", "D6"];
const MUTE_KEY = "setuhaul.mute";
const METRIC_ROWS: { key: keyof PlanMetrics; label: string; pct?: boolean }[] = [
  { key: "waiting_min", label: "Waiting (min)" },
  { key: "missed_promises", label: "Missed promises" },
  { key: "changes", label: "Changes to told bookings" },
  { key: "unplaced", label: "Trucks without a slot" },
  { key: "utilisation", label: "Dock use", pct: true },
];

function minutesOf(t: string | undefined | null): number | null {
  const m = t?.match(/(\d{1,2}):(\d{2})/);
  return m ? Number(m[1]) * 60 + Number(m[2]) : null;
}

const pad = (n: number) => String(n).padStart(2, "0");
const shipLabel = (id: string) => id.replace(/^SHP/, "");
const typeLabel = (t: string) => t.charAt(0) + t.slice(1).toLowerCase();

function chime() {
  try {
    const Ctor = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctor) return;
    const ctx = new Ctor();
    const gain = ctx.createGain();
    gain.connect(ctx.destination);
    gain.gain.setValueAtTime(0.0001, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.12, ctx.currentTime + 0.03);
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.7);
    [880, 660].forEach((f, i) => {
      const o = ctx.createOscillator();
      o.type = "sine";
      o.frequency.value = f;
      o.connect(gain);
      o.start(ctx.currentTime + i * 0.22);
      o.stop(ctx.currentTime + i * 0.22 + 0.4);
    });
    setTimeout(() => ctx.close(), 1500);
  } catch {
    /* audio is optional */
  }
}

type SimView = { running: boolean; contested: Record<string, number>; summary: SimSummary | null };

export default function Coordinator() {
  const router = useRouter();
  const { me, error: meError } = useMe("coordinator");
  const [board, setBoard] = useState<Board | null>(null);
  const [cards, setCards] = useState<Card[] | null>(null);
  const [log, setLog] = useState<LogLine[]>([]);
  const [offline, setOffline] = useState(false);
  const [view, setView] = useState<"chart" | "log">("chart");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [newIds, setNewIds] = useState<Set<string>>(new Set());
  const [busyId, setBusyId] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<Record<string, string>>({});
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [replyText, setReplyText] = useState<Record<string, string>>({});
  const [replySent, setReplySent] = useState<string | null>(null);
  const [overlay, setOverlay] = useState<Record<string, { shipment: string }>>({});
  const [inking, setInking] = useState<Set<string>>(new Set());
  const [flash, setFlash] = useState<Set<string>>(new Set());
  const [muted, setMuted] = useState(false);
  const [help, setHelp] = useState(false);
  const [sim, setSim] = useState<SimView | null>(null);
  const [lastUpdate, setLastUpdate] = useState<string | null>(null);
  const [proposing, setProposing] = useState(false);
  const [planNote, setPlanNote] = useState<string | null>(null);
  const [unchecked, setUnchecked] = useState<Record<string, Set<string>>>({});

  const simRef = useRef(false);
  const prevBoard = useRef<Board | null>(null);
  const seen = useRef<Set<string> | null>(null);
  const mutedRef = useRef(false);
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const articles = useRef<Record<string, HTMLElement | null>>({});
  const focusAfter = useRef<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const scrolled = useRef(false);

  useEffect(() => {
    try { const m = localStorage.getItem(MUTE_KEY) === "1"; setMuted(m); mutedRef.current = m; } catch { /* no storage: sound stays on */ }
  }, []);

  const guard = useCallback((e: unknown) => {
    if (e instanceof ApiError && e.status === 401) router.replace("/");
  }, [router]);

  const loadBoard = useCallback(async () => {
    try {
      const b = await api.board(simRef.current);
      const prev = prevBoard.current;
      if (prev) {
        const before = new Map(prev.slots.map((x) => [x.slot_id, x.holder]));
        const changed = b.slots.filter((x) => x.holder?.status === "confirmed" && (before.get(x.slot_id)?.status !== "confirmed" || before.get(x.slot_id)?.shipment_id !== x.holder.shipment_id)).map((x) => x.slot_id);
        if (changed.length) {
          setInking((cur) => new Set([...cur, ...changed]));
          setTimeout(() => setInking((cur) => { const n = new Set(cur); changed.forEach((k) => n.delete(k)); return n; }), 260);
        }
      }
      prevBoard.current = b;
      setBoard(b);
      setLastUpdate(b.now_hhmm);
      setOffline(false);
    } catch (e) {
      guard(e);
      setOffline(true);
    }
  }, [guard]);

  const loadCards = useCallback(async () => {
    try {
      const { cards: list } = await api.cards();
      const open = list.filter((c) => c.status === "OPEN");
      if (seen.current === null) {
        seen.current = new Set(open.map((c) => c.card_id));
      } else {
        const fresh = open.filter((c) => !seen.current?.has(c.card_id));
        if (fresh.length) {
          fresh.forEach((c) => seen.current?.add(c.card_id));
          setNewIds((cur) => new Set([...cur, ...fresh.map((c) => c.card_id)]));
          const critical = fresh.filter((c) => c.priority_code === "CRITICAL");
          if (critical.length) {
            if (!mutedRef.current) chime();
            const slots = critical.flatMap((c) => [...(c.payload.focus_slot_ids ?? []), ...(c.payload.candidates?.map((x) => x.slot_id) ?? [])]);
            setFlash(new Set(slots));
            setTimeout(() => setFlash(new Set()), 2400);
          }
        }
      }
      setCards(list);
    } catch (e) {
      guard(e);
      setOffline(true);
    }
  }, [guard]);

  const loadLog = useCallback(async () => {
    try { setLog((await api.log()).lines); } catch (e) { guard(e); }
  }, [guard]);

  const refresh = useCallback(() => Promise.all([loadBoard(), loadCards(), loadLog()]).then(() => undefined), [loadBoard, loadCards, loadLog]);

  const scheduleRefresh = useCallback(() => {
    clearTimeout(refreshTimer.current);
    refreshTimer.current = setTimeout(() => { refresh(); }, 250);
  }, [refresh]);

  useEffect(() => {
    if (!me) return;
    refresh();
    return () => clearTimeout(refreshTimer.current);
  }, [me, refresh]);

  // While the API is unreachable keep trying; the skeleton or last chart stays on screen.
  useEffect(() => {
    if (!me || !offline) return;
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, [me, offline, refresh]);

  const onEvent = useCallback((ev: SseEvent) => {
    if (ev.kind === "sim.race_start") {
      const targets = (ev.payload.targets ?? {}) as Record<string, number>;
      setSim((cur) => ({ running: true, contested: targets, summary: cur?.summary ?? null }));
    } else if (ev.kind === "sim.summary") {
      setSim((cur) => ({ running: false, contested: cur?.contested ?? {}, summary: ev.payload as unknown as SimSummary }));
    }
    scheduleRefresh();
  }, [scheduleRefresh]);

  const { paused, lastHhmm } = useEvents(me ? `/api/events?sim=${sim ? 1 : 0}` : null, onEvent, refresh);
  const held = paused || offline;
  const shownLast = lastHhmm ?? lastUpdate;

  // While a simulation runs, poll its state in case an SSE frame is missed.
  useEffect(() => {
    if (!sim?.running) return;
    const t = setInterval(async () => {
      try {
        const st: SimState = await api.simState();
        setSim((cur) => cur && {
          running: st.running ?? cur.running,
          contested: st.targets ?? cur.contested,
          summary: st.summary ?? cur.summary,
        });
        loadBoard();
      } catch { /* the next tick tries again */ }
    }, 1500);
    return () => clearInterval(t);
  }, [sim?.running, loadBoard]);

  async function startSim() {
    try {
      simRef.current = true;
      setView("chart");
      setSim({ running: true, contested: {}, summary: null });
      await api.simStampede(10);
      loadBoard();
    } catch (e) {
      guard(e);
      simRef.current = false;
      setSim(null);
      setOffline(true);
    }
  }

  async function endSim() {
    try { await api.simEnd(); } catch (e) { guard(e); }
    simRef.current = false;
    setSim(null);
    refresh();
  }

  const openCards = useMemo(() => (cards ?? []).filter((c) => c.status === "OPEN"), [cards]);
  const resolvedCount = (cards?.length ?? 0) - openCards.length;
  const selId = openCards.find((c) => c.card_id === selectedId)?.card_id ?? openCards[0]?.card_id ?? null;

  const select = useCallback((id: string) => {
    setSelectedId(id);
    setExpanded((cur) => new Set(cur).add(id));
    setNewIds((cur) => { if (!cur.has(id)) return cur; const n = new Set(cur); n.delete(id); return n; });
  }, []);

  // The first card is the top amendment and starts open.
  useEffect(() => { if (selId) select(selId); }, [selId, select]);

  useEffect(() => {
    document.title = newIds.size ? `(${newIds.size}) SetuHaul` : "SetuHaul Dock Desk";
    return () => { document.title = "SetuHaul Dock Desk"; };
  }, [newIds]);

  useEffect(() => {
    if (focusAfter.current && focusAfter.current === selId) {
      articles.current[selId]?.focus();
      focusAfter.current = null;
    }
  }, [selId, cards]);

  function candidateOf(card: Card): Candidate | undefined {
    const list = card.payload.candidates ?? [];
    return list.find((c) => c.slot_id === picked[card.card_id]) ?? list.find((c) => c.approvable) ?? list[0];
  }

  const focusSlots = useMemo(() => {
    const card = openCards.find((c) => c.card_id === selId);
    const set = new Set<string>();
    if (!card) return set;
    (card.payload.focus_slot_ids ?? []).forEach((x) => set.add(x));
    if (card.payload.fallback_slot_id) set.add(card.payload.fallback_slot_id);
    const cand = candidateOf(card);
    if (cand) set.add(cand.slot_id);
    return set;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openCards, selId, picked]);

  // A selected re-plan card pencils its chosen moves onto the chart: target dashed, source outlined.
  const planView = useMemo(() => {
    const card = openCards.find((c) => c.card_id === selId);
    const targets: Record<string, string> = {};
    const sources = new Set<string>();
    if (!card || card.kind !== "REPLAN_PROPOSAL") return { targets, sources };
    const off = unchecked[card.card_id];
    (card.payload.moves ?? []).filter((m) => !off?.has(m.move_id)).forEach((m) => {
      targets[m.slot_id] = m.shipment_id;
      if (m.from_slot_id) sources.add(m.from_slot_id);
    });
    return { targets, sources };
  }, [openCards, selId, unchecked]);

  async function proposePlan() {
    if (proposing) return;
    setProposing(true);
    setPlanNote(null);
    try {
      const r = await api.proposePlan();
      if (r.card) {
        setUnchecked((cur) => { const n = { ...cur }; delete n[r.card!.card_id]; return n; });
        select(r.card.card_id);
      } else {
        setPlanNote(r.note ?? "Current schedule is already the best found.");
      }
      await refresh();
    } catch (e) {
      guard(e);
      setPlanNote(e instanceof Error ? e.message : "The re-plan could not run.");
    } finally {
      setProposing(false);
    }
  }

  async function decide(card: Card, action: string, extra: { cand?: Candidate; text?: string; moveIds?: string[]; slotId?: string; ignoreFinish?: boolean } = {}) {
    if (busyId) return;
    setBusyId(card.card_id);
    setReplySent(null);
    setRefusal((r) => { const n = { ...r }; delete n[card.card_id]; return n; });
    if (action === "approve_move" && extra.cand && card.shipment_id) setOverlay({ [extra.cand.slot_id]: { shipment: card.shipment_id } });
    const idx = openCards.findIndex((c) => c.card_id === card.card_id);
    const neighbour = openCards[idx + 1]?.card_id ?? openCards[idx - 1]?.card_id ?? null;
    try {
      const r = await api.decide(card.card_id, {
        action,
        candidate_slot_id: extra.cand?.slot_id,
        fingerprint: extra.cand?.fingerprint,
        text: extra.text,
        move_ids: action === "approve_plan" ? extra.moveIds : undefined,
        slot_id: extra.slotId,
        ignore_finish: action === "book_for_driver" ? !!extra.ignoreFinish : undefined,
      });
      setOverlay({});
      if (r.status === "COMMITTED") {
        if (action === "reply") {
          setReplyText((t) => ({ ...t, [card.card_id]: "" }));
          setReplySent(card.card_id);
        } else if (neighbour) {
          focusAfter.current = neighbour;
          setSelectedId(neighbour);
        }
      } else {
        const reason = r.reason ?? (r.status === "FORBIDDEN" ? "This card belongs to another facility." : "Not committed.");
        setRefusal((cur) => ({ ...cur, [card.card_id]: reason }));
        if (r.card) setCards((cur) => cur?.map((c) => (c.card_id === r.card?.card_id ? r.card : c)) ?? cur);
      }
      await refresh();
    } catch (e) {
      guard(e);
      setOverlay({});
      setRefusal((cur) => ({ ...cur, [card.card_id]: e instanceof Error ? e.message : "Not committed." }));
    } finally {
      setBusyId(null);
    }
  }

  function toggleMute() {
    const m = !muted;
    setMuted(m);
    mutedRef.current = m;
    try { localStorage.setItem(MUTE_KEY, m ? "1" : "0"); } catch { /* preference not saved */ }
  }

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "Escape") return setHelp(false);
      if (e.key === "?") return setHelp((h) => !h);
      if (e.key === "j" || e.key === "k") {
        if (!openCards.length) return;
        const i = Math.max(0, openCards.findIndex((c) => c.card_id === selId));
        const next = openCards[Math.min(openCards.length - 1, Math.max(0, i + (e.key === "j" ? 1 : -1)))];
        select(next.card_id);
        articles.current[next.card_id]?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openCards, selId, select]);

  // Geometry of the chart in minutes.
  const geo = useMemo(() => {
    let a = minutesOf(board?.facility.open) ?? DEFAULT_START;
    let z = minutesOf(board?.facility.close) ?? DEFAULT_END;
    board?.slots.forEach((x) => {
      a = Math.min(a, minutesOf(x.start_hhmm) ?? a);
      z = Math.max(z, minutesOf(x.end_hhmm) ?? z);
    });
    a = Math.floor(a / 60) * 60;
    z = Math.ceil(z / 60) * 60;
    return { a, z, span: z - a, hours: Array.from({ length: (z - a) / 60 }, (_, i) => a / 60 + i) };
  }, [board]);

  const nowMin = minutesOf(board?.now_hhmm);
  const nowFrac = nowMin === null ? null : Math.min(1, Math.max(0, (nowMin - geo.a) / geo.span));

  // On a narrow screen the chart opens scrolled to the now-line.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el || nowFrac === null || scrolled.current || view !== "chart") return;
    scrolled.current = true;
    if (el.scrollWidth > el.clientWidth) el.scrollLeft = Math.max(0, el.scrollWidth * nowFrac - el.clientWidth / 2);
  }, [nowFrac, view]);

  async function signOut() {
    try { await api.logout(); } catch { /* the cookie expires on its own */ }
    router.replace("/");
  }

  async function resetDemo() {
    if (!window.confirm("Reset the demo to the 10:42 starting state? Every booking made in this session is discarded.")) return;
    try { await api.reset(); scrolled.current = false; seen.current = null; prevBoard.current = null; await refresh(); } catch (e) { guard(e); setOffline(true); }
  }

  if (meError) return <div className={s.boot}><p className={s.paused} role="alert">{meError}</p></div>;
  if (!me) return <div className={s.boot} aria-busy="true" />;

  const loading = !board;
  const dockRows = board ? board.docks.map((d) => ({ code: d.code, label: `${typeLabel(d.type)} · ${d.max_kg / 1000}t` })) : SKELETON_DOCKS.map((c) => ({ code: c, label: "" }));
  const header = board ? `${board.facility.name} · ${board.day} · Prepared ${board.now_hhmm} · ${held ? "Paused" : "Live"}` : "Preparing today's chart…";

  return (
    <div className={s.shell} data-sim={sim ? "on" : "off"}>
      <header className={s.bar}>
        <span className={s.word}>SetuHaul</span>
        <nav className={s.tabs} aria-label="Views">
          <button className={s.tab} aria-current={view === "chart" ? "page" : undefined} onClick={() => setView("chart")}>Chart</button>
          <button className={s.tab} aria-current={view === "log" ? "page" : undefined} onClick={() => setView("log")}>
            Log{log.length ? <span className={s.count}>{log.length}</span> : null}
          </button>
        </nav>
        <span className={s.clock} data-paused={held || loading ? "y" : undefined}>
          {loading ? "Loading…" : <>as of <b>{board.now_hhmm}</b></>}
        </span>
        {sim ? (
          <button className={s.simOn} onClick={endSim} disabled={sim.running}>
            <RotateCcw size={16} aria-hidden /> {sim.running ? "Simulation running" : "End simulation"}
          </button>
        ) : (
          <button className={s.simBtn} onClick={startSim} disabled={loading || held}><FlaskConical size={16} aria-hidden /> <span className={s.long}>Run simulation</span><span className={s.short}>Simulate</span></button>
        )}
        <button className={s.iconBtn} onClick={toggleMute} aria-pressed={muted} aria-label={muted ? "Unmute chime" : "Mute chime"}>
          {muted ? <VolumeX size={18} aria-hidden /> : <Volume2 size={18} aria-hidden />}
        </button>
        <button className={s.iconBtn} onClick={() => setHelp((h) => !h)} aria-expanded={help} aria-label="Keyboard shortcuts">?</button>
        <button className={s.out} onClick={signOut} aria-label="Sign out"><LogOut size={18} aria-hidden /></button>
      </header>

      {help && (
        <div className={s.help} role="dialog" aria-label="Keyboard shortcuts">
          <h2>Shortcuts</h2>
          <dl>
            <dt>J / K</dt><dd>Next / previous card</dd>
            <dt>Enter</dt><dd>Expand or collapse the focused card</dd>
            <dt>Tab, Enter</dt><dd>Reach and press Keep or Approve. Approve is never a single key.</dd>
            <dt>?</dt><dd>Show or hide this list</dd>
          </dl>
        </div>
      )}

      {held && (
        <div className={s.paused} role="status">
          {paused
            ? <><b>Live updates paused.</b> Last update {shownLast ?? "unknown"}. Reconnecting…</>
            : <><b>Can&apos;t reach the dock service.</b> {loading ? "Retrying…" : `Showing the chart as of ${shownLast ?? "the last update"}. Retrying…`}</>}
        </div>
      )}

      {sim && (
        <div className={s.simBanner} role="status">
          <b>Simulation</b> on a copy of today&apos;s chart with synthetic trucks. Nothing here reaches drivers.
          <span className={s.simSummary}>
            {sim.summary
              ? `${sim.summary.racers} trucks raced. ${sim.summary.bookings} bookings, ${sim.summary.double_bookings} double bookings, ${sim.summary.alternatives} offered alternatives, ${sim.summary.escalations} escalated.`
              : "Racing…"}
          </span>
        </div>
      )}

      <main className={s.main}>
        <section className={s.queue} aria-labelledby="amd-title" aria-busy={loading}>
          <div className={s.qHead}>
            <h1 id="amd-title" className={s.h1}>Amendments to approve</h1>
            <span className={s.qCount}>{cards ? `${openCards.length} open` : ""}</span>
          </div>

          {!cards ? (
            <div className={s.list} aria-hidden><div className={s.skelCard} /><div className={s.skelCard} /></div>
          ) : openCards.length === 0 ? (
            <div className={s.empty}>
              <Check size={20} aria-hidden />
              <p><b>Nothing waits on you.</b> New amendments appear here when a critical truck asks for a berth, a truck has no feasible slot, or a rule needs your approval.</p>
            </div>
          ) : (
            <ol className={s.list}>
              {openCards.map((c) => (
                <li key={c.card_id}>
                  <CardView
                    card={c} selected={selId === c.card_id} open={expanded.has(c.card_id)} isNew={newIds.has(c.card_id)}
                    busy={busyId === c.card_id} locked={!!busyId || held || !!sim} paused={held}
                    refusal={refusal[c.card_id]} cand={candidateOf(c)} unchecked={unchecked[c.card_id]}
                    onToggleMove={(id) => setUnchecked((cur) => { const n = new Set(cur[c.card_id]); if (n.has(id)) n.delete(id); else n.add(id); return { ...cur, [c.card_id]: n }; })} replyText={replyText[c.card_id] ?? ""} replySent={replySent === c.card_id}
                    articleRef={(el) => { articles.current[c.card_id] = el; }}
                    onSelect={() => select(c.card_id)}
                    onToggle={() => setExpanded((cur) => { const n = new Set(cur); if (n.has(c.card_id)) n.delete(c.card_id); else n.add(c.card_id); return n; })}
                    onPick={(slotId) => setPicked((cur) => ({ ...cur, [c.card_id]: slotId }))}
                    onReplyText={(t) => setReplyText((cur) => ({ ...cur, [c.card_id]: t }))}
                    onDecide={(action, extra) => decide(c, action, extra)}
                    onReview={() => { setRefusal((cur) => { const n = { ...cur }; delete n[c.card_id]; return n; }); refresh(); }}
                  />
                </li>
              ))}
            </ol>
          )}

          <h2 className={s.h2}>Waiting for a berth</h2>
          <ul className={s.wait}>
            {(board?.waitlist ?? []).map((w) => (
              <li key={w.shipment_id}><span className={s.mono}>{w.shipment_id}</span><span>{w.load}</span><span className={s.mono}>ETA {w.eta_hhmm}</span><small>{w.note}</small></li>
            ))}
            {board && board.waitlist.length === 0 && <li><small>No active load is without a booking.</small></li>}
          </ul>
        </section>

        {view === "chart" ? (
          <section className={s.chartWrap} aria-labelledby="chart-title" data-paused={held ? "y" : undefined}>
            <div className={s.chartHead}>
              <h1 id="chart-title" className={s.h1}>Dock allotment chart</h1>
              <button type="button" className={`${s.keep} ${s.planBtn}`} onClick={proposePlan} disabled={loading || held || !!sim || proposing}>
                <Shuffle size={16} aria-hidden /> {proposing ? "Planning…" : "Propose re-plan"}
              </button>
              <ul className={s.key} aria-label="Key">
                <li><span className="holder" data-status="confirmed">1003</span> Confirmed</li>
                <li><span className="holder" data-status="pending">1013</span> Pending</li>
                <li><span className="holder" data-status="cancelled">1008</span> Cancelled</li>
                <li><span className="holder" data-status="in_progress"><Truck size={11} strokeWidth={2.5} aria-hidden />1002</span> At dock</li>
                <li><span className="holder" data-status="completed"><Check size={11} strokeWidth={3} aria-hidden />1001</span> Done</li>
                <li><span className={s.focusKey} /> Under decision</li>
                <li><span className="holder" data-status="pending">1005</span> Proposed</li>
              </ul>
            </div>
            <p className={s.printed} data-paused={held ? "y" : undefined}>{header}</p>
            {planNote && <p className={s.planNote} role="status">{planNote}</p>}
            <div className={s.scroll} ref={scroller}>
              <div className={s.chart} role="table" aria-label="Docks by time" aria-busy={loading}
                style={{ ["--n" as string]: geo.hours.length, ["--now" as string]: nowFrac ?? 0 }}>
                <div role="row" className={s.row}>
                  <span role="columnheader" className={s.corner}>Dock</span>
                  <div className={s.hours}>
                    {geo.hours.map((h) => <span role="columnheader" key={h} className={s.hour}>{pad(h)}</span>)}
                  </div>
                </div>
                {dockRows.map((d) => (
                  <div role="row" key={d.code} className={s.row}>
                    <span role="rowheader" className={s.dock}>{d.code}{d.label && <small>{d.label}</small>}</span>
                    <div role="cell" className={`${s.track} ${loading ? s.skelTrack : ""}`}>
                      {board && <DockTrack board={board} code={d.code} geo={geo} focus={focusSlots} flash={flash} inking={inking} overlay={overlay} sim={sim} plan={planView} />}
                    </div>
                  </div>
                ))}
                {nowFrac !== null && board && <span className={s.now} aria-hidden><span>{board.now_hhmm}</span></span>}
              </div>
            </div>
            <p className={s.foot}>Times are Asia/Kolkata.</p>
          </section>
        ) : (
          <section className={s.chartWrap} aria-labelledby="log-title">
            <h1 id="log-title" className={s.h1}>Today&apos;s log</h1>
            {log.length === 0 ? (
              <p className={s.logEmpty}>Bookings, decisions and simulation results land here with the time they committed.</p>
            ) : (
              <ol className={s.log}>
                {log.map((l) => (
                  <li key={l.event_id} data-sim={l.sim ? "y" : undefined}><span className={s.mono}>{l.hhmm}</span>{l.sim && <span className={s.simTag}>Simulation</span>}<span>{l.text}</span></li>
                ))}
              </ol>
            )}
            {resolvedCount > 0 && <p className={s.foot}>{resolvedCount} recent amendment{resolvedCount > 1 ? "s" : ""} resolved.</p>}
            <button className={s.reset} onClick={resetDemo} disabled={held}>Reset demo data</button>
          </section>
        )}
      </main>
    </div>
  );
}

type Geo = { a: number; z: number; span: number };
type TipFacts = { shipment: string; proposed: boolean; slot: string; priority: string | null; product: string | null; load: string | null; status: string };

function DockTrack({ board, code, geo, focus, flash, inking, overlay, sim, plan }: {
  board: Board; code: string; geo: Geo; focus: Set<string>; flash: Set<string>; inking: Set<string>;
  overlay: Record<string, { shipment: string }>; sim: SimView | null;
  plan: { targets: Record<string, string>; sources: Set<string> };
}) {
  const pos = (from: string, to: string) => {
    const a = minutesOf(from);
    const b = minutesOf(to);
    if (a === null || b === null) return null;
    return { left: `${((a - geo.a) / geo.span) * 100}%`, width: `${((b - a) / geo.span) * 100}%` };
  };
  const [tip, setTip] = useState<{ id: string; x: number; y: number; below: boolean; lines: TipFacts } | null>(null);
  const tipEl = useRef<HTMLElement | null>(null);
  const showTip = (el: HTMLElement, id: string, lines: TipFacts) => {
    tipEl.current = el;
    const r = el.getBoundingClientRect();
    const below = r.top < 150;
    setTip({ id, x: Math.min(Math.max(r.left + r.width / 2, 130), window.innerWidth - 130), y: below ? r.bottom : r.top, below, lines });
  };
  const hideTip = (id: string) => setTip((c) => (c && c.id === id ? null : c));
  useEffect(() => {
    if (!tip) return;
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setTip(null); };
    const follow = () => { if (tipEl.current) showTip(tipEl.current, tip.id, tip.lines); };
    window.addEventListener("keydown", esc);
    window.addEventListener("scroll", follow, true);
    window.addEventListener("resize", follow);
    return () => { window.removeEventListener("keydown", esc); window.removeEventListener("scroll", follow, true); window.removeEventListener("resize", follow); };
  }, [tip]);
  const factsFor = (x: BoardSlot, shipment: string, proposed: boolean): TipFacts => {
    const known = board.slots.find((b) => b.holder?.shipment_id === shipment)?.holder;
    const wait = board.waitlist.find((w) => w.shipment_id === shipment);
    const h = x.holder?.shipment_id === shipment ? x.holder : known;
    return {
      shipment, proposed, slot: `${code} ${x.start_hhmm}–${x.end_hhmm}`,
      priority: h?.priority ?? wait?.priority ?? null,
      product: h?.product ?? null,
      load: h ? `${kg(h.load_kg)} · ${h.dock_type ?? "unknown"} dock` : wait?.load ?? null,
      status: proposed ? "proposed" : x.holder!.status.replace("_", " "),
    };
  };
  const events = board.dock_events.filter((e) => e.dock_code === code && e.event_type !== "CAPACITY_REDUCTION");
  const covered = (slot: BoardSlot) => {
    const m = minutesOf(slot.start_hhmm);
    return m !== null && events.some((e) => (minutesOf(e.start) ?? 1e9) <= m && m < (minutesOf(e.end) ?? -1));
  };
  return (
    <>
      {tip && typeof document !== "undefined" && createPortal(
        <div id={`tip-${tip.id}`} role="tooltip" className={s.tip} data-below={tip.below ? "y" : undefined} style={{ left: tip.x, top: tip.y }}>
          <div className={s.tipHead}>
            <span className={s.data}>{tip.lines.shipment}</span>
            {tip.lines.priority && <span className={s.loadPrio} data-p={tip.lines.priority}>{tip.lines.priority}</span>}
            <span className={s.tipStatus}>{tip.lines.status}</span>
          </div>
          <dl className={s.tipFacts}>
            {tip.lines.product && (<><dt>Load</dt><dd>{tip.lines.product}</dd></>)}
            {tip.lines.load && (<><dt>Weight</dt><dd>{tip.lines.load}</dd></>)}
            <dt>Slot</dt><dd><span className={s.data}>{tip.lines.slot}</span></dd>
          </dl>
        </div>, document.body)}
      {events.map((e, i) => {
        const p = pos(e.start, e.end);
        return p ? (
          <span key={`ev${i}`} className={s.hatch} style={p} title={e.reason ?? e.event_type}>
            <span className={s.block}>{e.event_type === "MAINTENANCE" ? "MAINT" : e.event_type.replace("_", " ")}</span>
          </span>
        ) : null;
      })}
      {board.slots.filter((x) => x.dock_code === code).map((x) => {
        const p = pos(x.start_hhmm, x.end_hhmm);
        if (!p) return null;
        const over = overlay[x.slot_id] ?? (plan.targets[x.slot_id] ? { shipment: plan.targets[x.slot_id] } : undefined);
        const holder = x.holder;
        const race = sim?.running ? sim.contested[x.slot_id] : undefined;
        const blocked = !holder && x.slot_status !== "OPEN" && !covered(x);
        return (
          <span key={x.slot_id} className={s.slot} style={p}
            data-focus={focus.has(x.slot_id) ? "y" : undefined} data-flash={flash.has(x.slot_id) ? "y" : undefined}
            data-race={race && !holder ? "y" : undefined}
            data-source={plan.sources.has(x.slot_id) && !plan.targets[x.slot_id] ? "y" : undefined}
            aria-label={`${code} ${x.start_hhmm} ${holder ? `${holder.shipment_id} ${holder.status.replace("_", " ")}` : blocked ? x.block_reason ?? "blocked" : "free"}`}>
            {blocked && <span className={s.hatch} style={{ left: 0, width: "100%" }}><span className={s.block}>{x.block_reason ?? x.slot_status}</span></span>}
            {over ? (
              <span className="holder" data-status="pending" tabIndex={0} aria-describedby={tip?.id === x.slot_id ? `tip-${x.slot_id}` : undefined}
                onMouseEnter={(e) => showTip(e.currentTarget, x.slot_id, factsFor(x, over.shipment, true))} onMouseLeave={() => hideTip(x.slot_id)}
                onFocus={(e) => showTip(e.currentTarget, x.slot_id, factsFor(x, over.shipment, true))} onBlur={() => hideTip(x.slot_id)}>{shipLabel(over.shipment)}</span>
            ) : holder ? (
              <span className={`holder ${inking.has(x.slot_id) ? "inking" : ""}`} data-status={holder.status} tabIndex={0}
                aria-describedby={tip?.id === x.slot_id ? `tip-${x.slot_id}` : undefined}
                onMouseEnter={(e) => showTip(e.currentTarget, x.slot_id, factsFor(x, holder.shipment_id, false))} onMouseLeave={() => hideTip(x.slot_id)}
                onFocus={(e) => showTip(e.currentTarget, x.slot_id, factsFor(x, holder.shipment_id, false))} onBlur={() => hideTip(x.slot_id)}>
                {holder.status === "completed" && <Check size={11} strokeWidth={3} aria-hidden />}
                {holder.status === "in_progress" && <Truck size={11} strokeWidth={2.5} aria-hidden />}
                {shipLabel(holder.shipment_id)}
              </span>
            ) : race ? (
              <span className="holder" data-status="pending">×{race}</span>
            ) : null}
          </span>
        );
      })}
    </>
  );
}

const WHO: Record<string, string> = { driver: "Driver", agent: "SetuHaul", operations: "Coordinator", system: "Notice", warehouse: "Warehouse" };
const kg = (n: number | null | undefined) => (typeof n === "number" ? `${n.toLocaleString("en-IN")} kg` : "weight unknown");

/** Always visible: how critical the LOAD is (not the card's urgency), who, and the driver's own last words. */
function CaseLine({ c }: { c: CaseHeader }) {
  return (
    <div className={s.caseLine}>
      {c.load && <span className={s.loadPrio} data-p={c.load.priority}>Load {c.load.priority}</span>}
      <span className={s.caseWho}>{c.driver.name ?? c.driver.driver_id}</span>
      {c.said && <q className={s.caseSaid}>{c.said.text}</q>}
    </div>
  );
}

/** Expanded: the hand-off record as a reservation-chart sheet, then the conversation. */
function CaseSheet({ c, cardId }: { c: CaseHeader; cardId: string }) {
  const l = c.load;
  return (
    <div className={s.case} onClick={(e) => e.stopPropagation()}>
      <dl className={s.caseSheet}>
        <dt>Driver</dt>
        <dd>{c.driver.name}{c.driver.phone && <> · <a href={`tel:${c.driver.phone}`} className={s.data}>{c.driver.phone}</a></>}</dd>
        {l && (<>
          <dt>Load</dt>
          <dd><span className={s.data}>{l.shipment_id}</span> · {l.product}, {kg(l.load_kg)}, {l.dock_type.toLowerCase()} dock · {l.customer}
            {(l.at_dock || l.at_gate) && <> · {l.at_dock ? "at dock" : "through the gate"}</>}</dd>
        </>)}
        {c.said && (<>
          <dt>Said at <span className={s.data}>{c.said.hhmm}</span></dt>
          <dd><q>{c.said.text}</q></dd>
        </>)}
        {c.asked && (<>
          <dt>Working with</dt>
          <dd>Arrival <span className={s.data}>{c.asked.arrival_hhmm}</span> ({c.asked.source}, {c.asked.confidence.toLowerCase()} confidence)
            {" · "}{c.asked.latest_finish_hhmm ? <>finish by <span className={s.data}>{c.asked.latest_finish_hhmm}</span></> : "no finish limit known"}</dd>
        </>)}
        {l && (<>
          <dt>Booking</dt>
          <dd>{c.booking
            ? <><span className={s.data}>{c.booking.dock_code} {c.booking.start_hhmm}–{c.booking.end_hhmm}</span> ({c.booking.status.toLowerCase().replace(/_/g, " ")})</>
            : "None"}</dd>
        </>)}
        {c.checked && (<>
          <dt>Checked</dt>
          <dd>{c.checked.options} option{c.checked.options === 1 ? "" : "s"} fit, {c.checked.slots_rejected} slots ruled out
            {c.checked.reasons.length > 0 && <>: {c.checked.reasons.join("; ")}</>}</dd>
        </>)}
        {c.suggested && (<>
          <dt>Suggested</dt>
          <dd>{c.suggested}</dd>
        </>)}
      </dl>
      {c.messages.length > 0 && (
        <details className={s.convo}>
          <summary>Conversation ({c.message_count} message{c.message_count === 1 ? "" : "s"}{c.message_count > c.messages.length ? `, last ${c.messages.length}` : ""})</summary>
          <ol className={s.convoList} aria-label={`Conversation for ${cardId}`}>
            {c.messages.map((m, i) => (
              <li key={i} data-from={m.from}>
                <span className={s.convoMeta}><span className={s.data}>{m.hhmm}</span> {WHO[m.from] ?? m.from}</span>
                <span>{m.text}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </div>
  );
}

/** "Book for driver": the slots this truck can use now. Only the driver's finish-by time can be waived (when the
 *  driver agreed by phone); dock type, weight, dock events and approval rules are always checked by the server. */
function BookForDriver({ card, locked, busy, refusal, onBook }: {
  card: Card; locked: boolean; busy: boolean; refusal?: string; onBook: (slotId: string, ignoreFinish: boolean) => void;
}) {
  const [ignore, setIgnore] = useState(false);
  const [wide, setWide] = useState<BookOption[] | null>(null);
  const [slotId, setSlotId] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const asOf = card.payload.book_as_of_hhmm;
  useEffect(() => {
    if (!ignore) { setWide(null); return; }
    let live = true;
    api.bookOptions(card.card_id, true)
      .then((r) => { if (live) { setWide(r.options); setErr(null); } })
      .catch((e) => { if (live) setErr(e instanceof Error ? e.message : "Could not load the options."); });
    return () => { live = false; };
  }, [ignore, card.card_id, asOf, refusal]);
  const options = (ignore ? wide : card.payload.book_options) ?? [];
  const chosen = options.find((o) => o.slot_id === slotId && !o.needs_approval);
  const gid = `bk-${card.card_id}`;
  return (
    <div className={s.book} onClick={(e) => e.stopPropagation()}>
      <p className={s.candLabel} id={`${gid}-l`}>Book for driver</p>
      <label className={s.bookIgnore}>
        <input type="checkbox" checked={ignore} disabled={locked} onChange={(e) => { setIgnore(e.target.checked); setSlotId(null); }} />
        Driver agreed to finish later (ignore finish-by time)
      </label>
      {err && <p className={s.flag} data-warn="y" role="alert"><CircleAlert size={14} aria-hidden />{err}</p>}
      {options.length === 0 ? (
        <p className={s.bookEmpty}>{ignore && wide === null ? "Loading…" : "No slot fits this truck right now."}</p>
      ) : (
        <ul className={s.cands} role="radiogroup" aria-labelledby={`${gid}-l`}>
          {options.map((o) => (
            <li key={o.slot_id}>
              <button type="button" role="radio" aria-checked={slotId === o.slot_id} className={s.cand} disabled={locked || o.needs_approval}
                onClick={() => setSlotId(o.slot_id)}>
                <span className={s.candTop}>
                  <span className={s.candSlot}>{o.dock_code} {o.start_hhmm}–{o.end_hhmm}</span>
                  {o.needs_approval && <span className={s.candHolder}>Needs approval, cannot be booked here</span>}
                </span>
                {o.flags.map((f) => (
                  <span key={f.text} className={s.flag} data-warn={f.warn ? "y" : undefined}>{f.warn && <CircleAlert size={14} aria-hidden />}{f.text}</span>
                ))}
              </button>
            </li>
          ))}
        </ul>
      )}
      <button type="button" className={s.approve} style={{ marginTop: 10, marginLeft: 0 }} disabled={locked || !chosen}
        onClick={() => chosen && onBook(chosen.slot_id, ignore)}>
        {busy ? "Booking…" : "Book for driver"}
      </button>
    </div>
  );
}

function CardView({ card, selected, open, isNew, busy, locked, paused, refusal, cand, unchecked, replyText, replySent, articleRef, onSelect, onToggle, onPick, onToggleMove, onReplyText, onDecide, onReview }: {
  card: Card; selected: boolean; open: boolean; isNew: boolean; busy: boolean; locked: boolean; paused: boolean;
  refusal?: string; cand?: Candidate; unchecked?: Set<string>; replyText: string; replySent: boolean;
  articleRef: (el: HTMLElement | null) => void;
  onSelect: () => void; onToggle: () => void; onPick: (slotId: string) => void; onToggleMove: (moveId: string) => void;
  onReplyText: (t: string) => void;
  onDecide: (action: string, extra?: { cand?: Candidate; text?: string; moveIds?: string[]; slotId?: string; ignoreFinish?: boolean }) => void; onReview: () => void;
}) {
  const p = card.payload;
  const flags = p.flags ?? [];
  const cands = p.candidates ?? [];
  const actions = (p.actions ?? []).filter((a) => a.id !== "reply" && a.id !== "book_for_driver");
  const canBook = (p.actions ?? []).some((a) => a.id === "book_for_driver") && p.book_options !== undefined;
  const canReply = REPLY_KINDS.has(card.kind);
  const primary = actions.find((a) => a.primary) ?? actions[actions.length - 1];
  const others = actions.filter((a) => a !== primary);
  const needsCand = (id: string) => id === "approve_move";
  const moves = p.moves ?? [];
  const chosen = moves.filter((m) => !unchecked?.has(m.move_id)).map((m) => m.move_id);
  const metrics = p.metrics;
  const disabledFor = (id: string) => locked || (needsCand(id) && !cand?.approvable) || (id === "approve_plan" && chosen.length === 0);
  const extraFor = (id: string) => (id === "approve_plan" ? { moveIds: chosen } : { cand });

  return (
    <article
      ref={articleRef} className={s.amd} data-focus={selected} tabIndex={0} data-open={open}
      onClick={onSelect} onFocus={onSelect}
      onKeyDown={(e) => { if (e.key === "Enter" && e.target === e.currentTarget) { e.preventDefault(); onToggle(); } }}
    >
      <div className={s.amdTop}>
        <span className={s.no}>{card.slip_no}</span>
        <span className={s.prio} data-p={card.priority_code}>{card.priority_code}</span>
        {isNew && <span className={s.newTag}>NEW</span>}
        <span className={s.slip}>{card.created_hhmm}</span>
      </div>
      <h2 className={s.amdTitle}>{card.title}</h2>
      {card.case && <CaseLine c={card.case} />}
      {open && p.facts && <p className={s.facts}>{p.facts}</p>}
      {open && card.case && <CaseSheet c={card.case} cardId={card.card_id} />}
      {flags.length > 0 && (
        <ul className={s.flags} aria-label="Facts to weigh">
          {(open ? flags : flags.slice(0, 1)).map((f) => (
            <li key={f.text} className={s.flag} data-warn={f.warn ? "y" : undefined}>
              {f.warn && <CircleAlert size={14} aria-hidden />}{f.text}
            </li>
          ))}
        </ul>
      )}

      {open && cands.length > 0 && (
        <>
          <p className={s.candLabel} id={`cl-${card.card_id}`}>Choose a berth</p>
          <ul className={s.cands} role="radiogroup" aria-labelledby={`cl-${card.card_id}`}>
            {cands.map((c) => (
              <li key={c.slot_id}>
                <button type="button" role="radio" aria-checked={cand?.slot_id === c.slot_id} className={s.cand}
                  onClick={(e) => { e.stopPropagation(); onPick(c.slot_id); }}>
                  <span className={s.candTop}>
                    <span className={s.candSlot}>{c.dock_code} {c.start_hhmm}–{c.end_hhmm}</span>
                    <span className={s.candHolder}>{c.holder ? `held by ${c.holder.shipment_id}${c.holder.priority ? ` (${c.holder.priority})` : ""}` : "free"}</span>
                    {(c.minutes_gained != null || !!c.minutes_lost) && (
                      <span className={s.candDelta}>
                        {c.minutes_gained != null ? `+${c.minutes_gained} min` : ""}{c.minutes_lost ? `${c.minutes_gained != null ? " / " : ""}-${c.minutes_lost} min` : ""}
                      </span>
                    )}
                  </span>
                  {!c.approvable && !(c.flags ?? []).some((f) => f.text === c.not_approvable_reason) && <span className={s.flag} data-warn="y"><CircleAlert size={14} aria-hidden />{c.not_approvable_reason ?? "Cannot be approved"}</span>}
                  {(c.flags ?? []).map((f) => (
                    <span key={f.text} className={s.flag} data-warn={f.warn ? "y" : undefined}>{f.warn && <CircleAlert size={14} aria-hidden />}{f.text}</span>
                  ))}
                </button>
              </li>
            ))}
          </ul>
        </>
      )}

      {open && metrics && (
        <table className={s.metrics}>
          <caption className="visually-hidden">Before and after this re-plan</caption>
          <thead><tr><th scope="col">Measure</th><th scope="col">Now</th><th scope="col">Plan</th></tr></thead>
          <tbody>
            {METRIC_ROWS.map((r) => {
              const fmt = (v: number) => (r.pct ? `${Math.round(v * 100)}%` : String(v));
              return <tr key={r.key}><th scope="row">{r.label}</th><td>{fmt(metrics.baseline[r.key])}</td><td>{fmt(metrics.plan[r.key])}</td></tr>;
            })}
          </tbody>
        </table>
      )}

      {open && moves.length > 0 && (
        <>
          <p className={s.candLabel}>Changes in this plan ({chosen.length} of {moves.length} chosen)</p>
          <ul className={s.moves} onClick={(e) => e.stopPropagation()}>
            {moves.map((m) => {
              const on = !unchecked?.has(m.move_id);
              return (
                <li key={m.move_id}>
                  <label className={s.move} data-on={on ? "y" : undefined}>
                    <input type="checkbox" checked={on} onChange={() => onToggleMove(m.move_id)} disabled={locked} />
                    <span className={s.moveTop}>
                      <span className={s.candSlot}>{m.shipment_id}</span>
                      <span className={s.candHolder}>{m.from_dock_code ? `${m.from_dock_code} ${m.from_hhmm} → ` : "new → "}{m.dock_code} {m.start_hhmm}</span>
                      <span className={s.candDelta}>{m.priority}</span>
                    </span>
                    <span className={s.moveWhy}>{m.reason}</span>
                  </label>
                </li>
              );
            })}
          </ul>
        </>
      )}

      {open && canBook && (
        <BookForDriver card={card} locked={locked} busy={busy} refusal={refusal}
          onBook={(slotId, ignoreFinish) => onDecide("book_for_driver", { slotId, ignoreFinish })} />
      )}

      {refusal && (
        <p className={`${s.flag} ${s.refuse}`} data-warn="y" role="alert" style={{ marginTop: 12 }}>
          <CircleAlert size={14} aria-hidden />{refusal}
        </p>
      )}

      {open && canReply && (
        <div className={s.reply} style={{ marginTop: 12 }} onClick={(e) => e.stopPropagation()}>
          <label htmlFor={`r-${card.card_id}`} className={s.candLabel} style={{ marginTop: 0 }}>Reply to the driver</label>
          <textarea id={`r-${card.card_id}`} value={replyText} onChange={(e) => onReplyText(e.target.value)} />
          <button type="button" className={s.keep} disabled={locked || !replyText.trim()} onClick={() => onDecide("reply", { text: replyText.trim() })}>
            {busy ? "Sending…" : "Send reply"}
          </button>
          {replySent && <span className={s.sent}>Sent. The card stays open until you resolve it.</span>}
        </div>
      )}

      <div className={s.acts} onClick={(e) => e.stopPropagation()}>
        {others.map((a) => (
          <button key={a.id} className={s.keep} onClick={() => onDecide(a.id, extraFor(a.id))} disabled={disabledFor(a.id)}>{a.label}</button>
        ))}
        {primary && (
          <button
            className={s.approve} data-review={refusal ? "y" : undefined}
            onClick={() => (refusal ? onReview() : onDecide(primary.id, extraFor(primary.id)))}
            disabled={refusal ? paused : disabledFor(primary.id)}
          >
            {paused ? "Reconnect to commit" : busy ? "Committing…" : refusal ? "Review again" : primary.label}
          </button>
        )}
      </div>
    </article>
  );
}
