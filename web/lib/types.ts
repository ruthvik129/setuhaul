// Types for the SetuHaul HTTP API. Source of truth: .omc/plans/autopilot-impl.md section 3.

export type Role = "driver" | "coordinator";
export type Me = { role: Role; id: string; name: string; facility_id?: string };
export type Health = { ok: boolean; llm_mode: string; llm_configured?: boolean; now: string; now_hhmm: string; demo: boolean };
export type OtpRequestResult = { sent: boolean; demo_code?: string };

export type Warning = { code?: string; text: string };

export type Option = {
  slot_id: string;
  dock_id?: string;
  dock_code: string;
  start: string;
  end: string;
  start_hhmm: string;
  end_hhmm: string;
  score?: number;
  breakdown?: { label: string; value: number }[];
  needs_approval: boolean;
  approval_reason?: string | null;
  warnings?: Warning[];
  why: string;
};

export type Msg = {
  id: string;
  from: "agent" | "driver" | "operations" | "system";
  ts?: string;
  hhmm: string;
  kind: "text" | "options" | "pick_load" | "handoff";
  text: string;
  options?: Option[];
  offer_id?: string;
  as_of_hhmm?: string;
};

export type Strip = {
  shipment_id: string;
  route: string;
  dock_code: string | null;
  slot_text: string | null;
  status: string;
  cancelled: boolean;
};

export type LoadRow = { shipment_id: string; order_reference?: string; route: string; slot_text: string | null; status: string };

export type StatusBox = "CONFIRMED" | "PENDING" | "WITH COORDINATOR" | "NO BOOKING" | "CANCELLED" | "ESCALATED";

export type TurnResult = {
  thread_id: string;
  stage: string;
  messages: Msg[];
  new_message_ids: string[];
  strip: Strip | null;
  shipments: LoadRow[];
  chips: string[];
  status_box: StatusBox;
  active_offer_id: string | null;
  /** Armed by code after a typed choice ("book option 2"); booking happens only on YES or the Confirm tap. */
  pending_confirmation?: PendingConfirmation | null;
  llm_mode: string;
};

export type PendingConfirmation = { token: string; dock_code: string; start_hhmm: string; end_hhmm: string; expires_hhmm: string };

export type DriverAction =
  | { type: "book"; slot_id: string; offer_id: string }
  | { type: "select_shipment"; shipment_id: string }
  | { type: "contact_coordinator" }
  | { type: "confirm_booking"; token: string };

export type HolderStatus = "completed" | "in_progress" | "confirmed" | "pending" | "cancelled" | "no_show";

export type BoardSlot = {
  slot_id: string;
  dock_code: string;
  start: string;
  end: string;
  start_hhmm: string;
  end_hhmm: string;
  slot_status: string;
  block_reason: string | null;
  holder: {
    shipment_id: string; appointment_id: string; status: HolderStatus; priority: string;
    product: string; load_kg: number; dock_type: string;
  } | null;
};

export type Board = {
  facility: { id: string; name: string; open: string; close: string };
  day: string;
  now: string;
  now_hhmm: string;
  docks: { dock_id: string; code: string; type: string; max_kg: number; status: string }[];
  slots: BoardSlot[];
  dock_events: { dock_code: string; event_type: string; start: string; end: string; reason: string | null }[];
  waitlist: { shipment_id: string; priority: string; load: string; eta_hhmm: string; note: string }[];
};

export type CardFlag = { text: string; warn?: boolean };
export type CardAction = { id: string; label: string; primary?: boolean };
export type Candidate = {
  slot_id: string;
  dock_code: string;
  start_hhmm: string;
  end_hhmm: string;
  free?: boolean;
  holder?: { shipment_id: string; priority?: string; status?: string } | null;
  flags?: CardFlag[];
  approvable: boolean;
  not_approvable_reason?: string | null;
  fingerprint: string;
  minutes_gained?: number | null;
  minutes_lost?: number | null;
};

export type CardKind =
  | "NO_FEASIBLE_SLOT" | "APPROVAL_REQUIRED" | "BOOKING_INVALIDATED" | "AGENT_FAILURE"
  | "SAFETY" | "DRIVER_REQUEST" | "STALLED_REQUEST" | "REPLAN_PROPOSAL";

// Facility scheduler (CP-SAT re-plan). A plan is pencil until "Approve plan" commits it.
export type PlanMetrics = {
  waiting_min: number;
  priority_weighted_waiting: number;
  missed_promises: number;
  changes: number;
  unplaced: number;
  slots_used: number;
  slots_open: number;
  utilisation: number;
  objective: number;
};
export type PlanLine = {
  move_id: string;
  shipment_id: string;
  priority: string;
  dock_code: string;
  slot_id: string;
  start_hhmm: string;
  end_hhmm: string;
  status: "KEEP" | "MOVE" | "NEW" | "FIXED";
  from_slot_id?: string;
  from_dock_code?: string;
  from_hhmm?: string;
  ready_hhmm: string;
  waiting_min: number;
  minutes_vs_promise: number | null;
  reason: string;
  fingerprint: string | null;
};
export type Plan = {
  plan_id: string;
  facility_id: string;
  as_of: string;
  as_of_hhmm: string;
  solver: { status: "OPTIMAL" | "FEASIBLE" | "NO_SOLUTION"; wall_ms: number; objective: number | null };
  objective_text: string;
  baseline: PlanMetrics;
  greedy: PlanMetrics;
  plan: PlanMetrics;
  comparison: string;
  worthwhile: boolean;
  sequence: PlanLine[];
  moves: PlanLine[];
  unplaced: { shipment_id: string; priority?: string; reasons: string[] }[];
  call_to_dock: { shipment_id: string; dock_code: string; start_hhmm: string; reason: string }[];
};
export type ProposeResult = Plan & { card: Card | null; note: string | null };

/** Facts every card carries, whatever its kind (backend engine.case_header, built when the card is read). */
export type CaseHeader = {
  driver: { driver_id: string | null; name: string | null; phone: string | null };
  thread_id: string | null;
  said: { text: string; hhmm: string } | null;
  messages: { from: string; hhmm: string; text: string }[];
  message_count: number;
  reason_code: string | null;
  suggested: string | null;
  load: {
    shipment_id: string; priority: "CRITICAL" | "HIGH" | "NORMAL" | "LOW"; product: string; load_kg: number;
    dock_type: string; customer: string; order_reference: string; status: string; at_gate: boolean; at_dock: boolean;
  } | null;
  asked: { arrival_hhmm: string; source: string; confidence: string; latest_finish_hhmm: string | null } | null;
  booking: { dock_code: string; start_hhmm: string; end_hhmm: string; status: string } | null;
  checked: { options: number; slots_rejected: number; reasons: string[] } | null;
};

export type Card = {
  case?: CaseHeader | null;
  card_id: string;
  slip_no: string;
  kind: CardKind | string;
  priority_code: "CRITICAL" | "HIGH" | "NORMAL" | "LOW";
  title: string;
  status: string;
  created_hhmm: string;
  shipment_id?: string | null;
  appointment_id?: string | null;
  payload: {
    facts?: string;
    flags?: CardFlag[];
    candidates?: Candidate[];
    actions?: CardAction[];
    focus_slot_ids?: string[];
    fallback_slot_id?: string | null;
    plan_id?: string;
    as_of_hhmm?: string;
    moves?: PlanLine[];
    unplaced?: Plan["unplaced"];
    metrics?: { baseline: PlanMetrics; greedy: PlanMetrics; plan: PlanMetrics };
    comparison?: string;
    last_refusal?: string;
    book_options?: BookOption[];
    book_as_of_hhmm?: string;
  };
};

/** A slot the card's truck can use now ("Book for driver"). needs_approval slots are shown but cannot be booked here. */
export type BookOption = {
  slot_id: string;
  dock_code: string;
  start_hhmm: string;
  end_hhmm: string;
  needs_approval: boolean;
  flags: CardFlag[];
};
export type BookOptions = { ignore_finish: boolean; as_of_hhmm: string; options: BookOption[] };

export type DecideBody = {
  action: string; candidate_slot_id?: string; fingerprint?: string; text?: string; move_ids?: string[];
  slot_id?: string; ignore_finish?: boolean;
};
export type DecideResult = {
  status: "COMMITTED" | "REFUSED" | "REFUSED_STALE" | "PENDING_APPROVAL" | "NOT_FOUND" | "FORBIDDEN";
  reason?: string;
  card?: Card;
  book_options?: BookOption[];
};

export type LogLine = { event_id: string; hhmm: string; kind: string; sim: boolean; text: string };

export type SimSummary = { racers: number; bookings: number; double_bookings: number; alternatives: number; escalations: number };
export type SimState = { running?: boolean; targets?: Record<string, number>; summary?: SimSummary | null };

export type SseEvent = {
  event_id: string;
  kind: string;
  ts: string;
  hhmm: string;
  facility_id?: string;
  sim?: boolean;
  payload: Record<string, unknown>;
};
