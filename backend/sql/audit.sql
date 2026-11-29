-- SetuHaul data audit (lane D). One query per finding. Run from the repo root:
--   sqlite3 -header backend/data/seed.db < backend/sql/audit.sql
-- Read-only: every statement is a SELECT. Rows under each finding were returned by running the query against
-- backend/data/seed.db. Timestamps are ISO-8601 text with +05:30 (Asia/Kolkata). The "demo clock" is 2026-08-04T10:42:00+05:30
-- (spec assumption 4), used only where a time-based rule needs a reference point.
-- Findings with no supporting rows are kept and marked "Dropped" so the drop is visible.


-- ==========================================================================
-- F01  Weight over dock limit (C1)
-- Shows: Bookings where the load is heavier than the dock's max_vehicle_weight_kg (C1).
-- Read: Supported. Two bookings break the dock limit: APT1005 (SHP1005, CONFIRMED, D3) and APT1014A (SHP1014, PENDING, D1). Assumes load_weight_kg is the vehicle load; gross-vs-load is an open assumption.
-- Rows returned against seed.db: 2
--   appointment_id | appointment_status | shipment_id | load_weight_kg | dock_code | max_vehicle_weight_kg | over_by_kg
--   APT1014A | PENDING_CONFIRMATION | SHP1014 | 21000 | D1 | 20000 | 1000
--   APT1005 | CONFIRMED | SHP1005 | 20500 | D3 | 20000 | 500
-- ==========================================================================
SELECT a.appointment_id, a.appointment_status, s.shipment_id, s.load_weight_kg,
       d.dock_code, d.max_vehicle_weight_kg, s.load_weight_kg - d.max_vehicle_weight_kg AS over_by_kg
FROM appointments a
JOIN shipments s ON s.shipment_id = a.shipment_id
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN docks d ON d.dock_id = sl.dock_id
WHERE a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  AND s.load_weight_kg > d.max_vehicle_weight_kg;

-- ==========================================================================
-- F02  Active booking overlapping a dock breakdown or maintenance window (C2)
-- Shows: Active bookings whose slot overlaps a BREAKDOWN, MAINTENANCE or MANUAL_BLOCK dock event (C2).
-- Read: Supported. SLOT-JAI-030 is still slot_status OPEN with APT1005 CONFIRMED, but DEVT001 (D3 hydraulic breakdown) runs 09:15 to 13:00. Checking slot_status alone misses it. Feasibility must read dock_status_events.
-- Rows returned against seed.db: 1
--   slot_id | dock_code | slot_start | slot_status | appointment_id | shipment_id | appointment_status | dock_event_id | event_type | event_from | event_to | reason
--   SLOT-JAI-030 | D3 | 09:00 | OPEN | APT1005 | SHP1005 | CONFIRMED | DEVT001 | BREAKDOWN | 09:15 | 13:00 | Hydraulic dock leveller failure
-- ==========================================================================
SELECT sl.slot_id, d.dock_code, substr(sl.slot_start_ts,12,5) AS slot_start,
       sl.slot_status, a.appointment_id, a.shipment_id, a.appointment_status,
       e.dock_event_id, e.event_type, substr(e.event_start_ts,12,5) AS event_from,
       substr(e.event_end_ts,12,5) AS event_to, e.reason
FROM appointments a
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN docks d ON d.dock_id = sl.dock_id
JOIN dock_status_events e ON e.dock_id = d.dock_id
WHERE a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  AND e.event_type IN ('BREAKDOWN','MAINTENANCE','MANUAL_BLOCK')
  AND julianday(sl.slot_start_ts) < julianday(e.event_end_ts)
  AND julianday(sl.slot_end_ts) > julianday(e.event_start_ts);

-- ==========================================================================
-- F03  v_slot_availability does not read dock events, weight or hours
-- Shows: v_slot_availability: what the view reports for slots that overlap a dock event.
-- Read: Supported. The view has no event column; it only looks at slot_status and whether an active appointment exists. SLOT-JAI-030 shows OCCUPIED, not 'breakdown'. Counterfactual run on a copy of seed.db with APT1005 cancelled: the view then shows SLOT-JAI-030 AVAILABLE during DEVT001. The view also does not read load weight or RULE005 (see F18). The BLOCKED rows are right only because the seed also set slot_status on those slots.
-- Rows returned against seed.db: 10
--   slot_id | dock_code | slot_start | availability_status | appointment_id | dock_event_id | event_type
--   SLOT-JAI-015 | D2 | 08:00 | OCCUPIED | APT1002 | DEVT003 | CAPACITY_REDUCTION
--   SLOT-JAI-016 | D2 | 09:00 | OCCUPIED | APT1004 | DEVT003 | CAPACITY_REDUCTION
--   SLOT-JAI-030 | D3 | 09:00 | OCCUPIED | APT1005 | DEVT001 | BREAKDOWN
--   SLOT-JAI-031 | D3 | 10:00 | BLOCKED | NULL | DEVT001 | BREAKDOWN
--   SLOT-JAI-032 | D3 | 11:00 | BLOCKED | NULL | DEVT001 | BREAKDOWN
--   SLOT-JAI-033 | D3 | 12:00 | BLOCKED | NULL | DEVT001 | BREAKDOWN
--   SLOT-JAI-067 | D5 | 18:00 | BLOCKED | NULL | DEVT002 | MAINTENANCE
--   SLOT-JAI-068 | D5 | 19:00 | BLOCKED | NULL | DEVT002 | MAINTENANCE
--   SLOT-JAI-069 | D5 | 20:00 | BLOCKED | NULL | DEVT002 | MAINTENANCE
--   SLOT-JAI-070 | D5 | 21:00 | BLOCKED | NULL | DEVT002 | MAINTENANCE
-- ==========================================================================
SELECT v.slot_id, v.dock_code, substr(v.slot_start_ts,12,5) AS slot_start,
       v.availability_status, v.appointment_id, e.dock_event_id, e.event_type
FROM v_slot_availability v
JOIN docks d ON d.dock_code = v.dock_code AND d.facility_id = v.facility_id
JOIN dock_status_events e ON e.dock_id = d.dock_id
WHERE julianday(v.slot_start_ts) < julianday(COALESCE(e.event_end_ts, '2999-01-01T00:00:00+05:30'))
  AND julianday(v.slot_end_ts) > julianday(e.event_start_ts)
ORDER BY v.slot_start_ts, v.dock_code;

-- ==========================================================================
-- F04  ETA conflicts: shipments.latest_eta_ts vs v_latest_eta vs eta_updates
-- Shows: ETA conflicts: shipments.latest_eta_ts vs v_latest_eta vs the newest eta_updates row.
-- Read: Partly dropped. For all 21 shipments the view's effective ETA equals shipments.latest_eta_ts, so there is no value conflict. The two rows listed have latest_eta_ts EARLIER than original_eta_ts (SHP1001, SHP1003: early arrivals). The column name 'latest' does not mean 'latest-dated'; treat it as a derived copy, not a source.
-- Rows returned against seed.db: 2
--   shipment_id | original_eta_ts | shipments_latest_eta | view_effective_eta | eta_source | eta_confidence | eta_rows | eta_sources
--   SHP1001 | 2026-08-04T07:50:00+05:30 | 2026-08-04T07:35:00+05:30 | 2026-08-04T07:35:00+05:30 | DRIVER_DECLARED | HIGH | 1 | 1
--   SHP1003 | 2026-08-04T08:50:00+05:30 | 2026-08-04T08:20:00+05:30 | 2026-08-04T08:20:00+05:30 | DRIVER_DECLARED | HIGH | 1 | 1
-- ==========================================================================
SELECT s.shipment_id, s.original_eta_ts, s.latest_eta_ts AS shipments_latest_eta,
       v.effective_eta_ts AS view_effective_eta, v.eta_source, v.eta_confidence,
       (SELECT COUNT(*) FROM eta_updates e WHERE e.shipment_id = s.shipment_id) AS eta_rows,
       (SELECT COUNT(DISTINCT e.source_type) FROM eta_updates e WHERE e.shipment_id = s.shipment_id) AS eta_sources
FROM shipments s
JOIN v_latest_eta v ON v.shipment_id = s.shipment_id
WHERE s.latest_eta_ts IS NOT v.effective_eta_ts
   OR julianday(s.latest_eta_ts) < julianday(s.original_eta_ts)
ORDER BY s.shipment_id;

-- ==========================================================================
-- F04b  ETA source precedence: which sources exist in eta_updates
-- Shows: Which ETA sources exist in eta_updates (source precedence test).
-- Read: Dropped as a precedence test. All 12 eta_updates rows are DRIVER_DECLARED. There are no OPERATIONS_OVERRIDE or WAREHOUSE_ESTIMATE rows, so 'latest row wins regardless of source' cannot be exercised on this seed. Kept as an unknown.
-- Rows returned against seed.db: 1
--   source_type | rows_in_eta_updates | created_after_10_42
--   DRIVER_DECLARED | 12 | 1
-- ==========================================================================
SELECT source_type, COUNT(*) AS rows_in_eta_updates,
       SUM(CASE WHEN created_at > '2026-08-04T10:42:00+05:30' THEN 1 ELSE 0 END) AS created_after_10_42
FROM eta_updates
GROUP BY source_type
ORDER BY source_type;

-- ==========================================================================
-- F05  Pending warehouse confirmations older than the 30-minute rule
-- Shows: Pending warehouse confirmations checked against the 30-minute rule at the 10:42 demo clock.
-- Read: Supported. Both pending bookings are past the 30-minute rule (booked 70 and 50 minutes earlier) and 18 minutes before slot start. Both are still PENDING_CONFIRMATION in the table, so nothing has run the expiry yet. The result depends on the demo clock (see F17).
-- Rows returned against seed.db: 2
--   appointment_id | shipment_id | slot_id | slot_start | booked_at | age_min_at_10_42 | min_to_slot_start | rule_status | appointment_status
--   APT1013A | SHP1013 | SLOT-JAI-018 | 11:00 | 2026-08-04T09:32:00+05:30 | 70 | 18 | EXPIRED | PENDING_CONFIRMATION
--   APT1014A | SHP1014 | SLOT-JAI-004 | 11:00 | 2026-08-04T09:52:00+05:30 | 50 | 18 | EXPIRED | PENDING_CONFIRMATION
-- ==========================================================================
SELECT a.appointment_id, a.shipment_id, sl.slot_id, substr(sl.slot_start_ts,12,5) AS slot_start,
       a.booked_at,
       ROUND((julianday('2026-08-04T10:42:00+05:30') - julianday(a.booked_at)) * 1440) AS age_min_at_10_42,
       ROUND((julianday(sl.slot_start_ts) - julianday('2026-08-04T10:42:00+05:30')) * 1440) AS min_to_slot_start,
       CASE WHEN julianday(a.booked_at) + 30/1440.0 <= julianday('2026-08-04T10:42:00+05:30')
              OR julianday(sl.slot_start_ts) - 30/1440.0 <= julianday('2026-08-04T10:42:00+05:30')
            THEN 'EXPIRED' ELSE 'LIVE' END AS rule_status,
       a.appointment_status
FROM appointments a
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
WHERE a.appointment_status = 'PENDING_CONFIRMATION'
ORDER BY a.booked_at;

-- ==========================================================================
-- F06  Failed or unanswered operational messages on bookings (OM004)
-- Shows: Operational messages on pending bookings, and any FAILED message (OM004).
-- Read: Supported. Neither pending booking has a warehouse reply (OM001 SENT, OM002 QUEUED). OM004 FAILED on APT1015A, which is CONFIRMED. A status-only check would read APT1015A as confirmed. Rule: a FAILED or unanswered message never confirms a booking.
-- Rows returned against seed.db: 3
--   operational_message_id | shipment_id | appointment_id | appointment_status | channel | recipient_address | delivery_status | sent_at | warehouse_replies
--   OM001 | SHP1014 | APT1014A | PENDING_CONFIRMATION | EMAIL | neha.bansal@setuhaul.example | SENT | 2026-08-04T09:52:00+05:30 | 0
--   OM002 | SHP1013 | APT1013A | PENDING_CONFIRMATION | EMAIL | neha.bansal@setuhaul.example | QUEUED | 2026-08-04T09:32:00+05:30 | 0
--   OM004 | SHP1015 | APT1015A | CONFIRMED | EMAIL | night.shift@setuhaul.example | FAILED | 2026-08-04T16:25:00+05:30 | 0
-- ==========================================================================
SELECT o.operational_message_id, o.shipment_id, o.appointment_id, a.appointment_status,
       o.channel, o.recipient_address, o.delivery_status, o.sent_at,
       (SELECT COUNT(*) FROM operational_messages r
          WHERE r.reply_to_message_id = o.operational_message_id) AS warehouse_replies
FROM operational_messages o
LEFT JOIN appointments a ON a.appointment_id = o.appointment_id
WHERE a.appointment_status = 'PENDING_CONFIRMATION'
   OR o.delivery_status <> 'DELIVERED'
ORDER BY o.operational_message_id;

-- ==========================================================================
-- F07  Duplicate driver message delivered as two threads
-- Shows: The same driver message delivered twice in two different threads.
-- Read: Supported, with a correction to the plan. MSG001 (THR001) and MSG015 (THR009) have identical text and the same driver, 62 seconds apart, with different external IDs (wa-9001, wa-9009). Only the second is flagged is_duplicate = 1. The plan's '60 seconds, same text' window misses this by 2 seconds. Keying idempotency on thread_id would also miss it, because the retry opened a new thread.
-- Rows returned against seed.db: 1
--   first_id | first_thread | first_ts | first_ext_id | second_id | second_thread | second_ts | second_ext_id | second_flagged | gap_seconds
--   MSG001 | THR001 | 2026-08-04T09:34:00+05:30 | wa-9001 | MSG015 | THR009 | 2026-08-04T09:35:02+05:30 | wa-9009 | 1 | 62
-- ==========================================================================
SELECT m1.chat_message_id AS first_id, m1.thread_id AS first_thread, m1.message_ts AS first_ts,
       m1.external_message_id AS first_ext_id,
       m2.chat_message_id AS second_id, m2.thread_id AS second_thread, m2.message_ts AS second_ts,
       m2.external_message_id AS second_ext_id, m2.is_duplicate AS second_flagged,
       ROUND((julianday(m2.message_ts) - julianday(m1.message_ts)) * 86400) AS gap_seconds
FROM chat_messages m1
JOIN chat_messages m2
  ON m1.message_text = m2.message_text
 AND m1.sender_type = 'DRIVER' AND m2.sender_type = 'DRIVER'
 AND m1.chat_message_id < m2.chat_message_id;

-- ==========================================================================
-- F07b  Duplicate driver_exceptions.dedupe_key and whether the schema forbids it
-- Shows: driver_exceptions rows that share a dedupe_key, and whether the schema enforces the key.
-- Read: Supported. Two rows share DRV006-SHP1006-20260804-0934 (EXC001 NEEDS_INFORMATION, EXC009 DUPLICATE). The key is stored but has no unique index (unique_index_on_dedupe_key = 0), so the database accepted the second row. Enforcement must be in code, or add a unique index.
-- Rows returned against seed.db: 1
--   dedupe_key | rows_with_key | rows_with_key_detail | unique_index_on_dedupe_key
--   DRV006-SHP1006-20260804-0934 | 2 | EXC001 THR001 NEEDS_INFORMATION ; EXC009 THR009 DUPLICATE | 0
-- ==========================================================================
SELECT dedupe_key, COUNT(*) AS rows_with_key,
       group_concat(exception_id || ' ' || thread_id || ' ' || exception_status, ' ; ') AS rows_with_key_detail,
       (SELECT COUNT(*) FROM sqlite_master
          WHERE type = 'index' AND tbl_name = 'driver_exceptions' AND sql LIKE '%dedupe_key%') AS unique_index_on_dedupe_key
FROM driver_exceptions
WHERE dedupe_key IS NOT NULL
GROUP BY dedupe_key
HAVING COUNT(*) > 1;

-- ==========================================================================
-- F08  Drivers with more than one active shipment (DRV004)
-- Shows: Drivers with more than one active shipment (active = not COMPLETED or CANCELLED).
-- Read: Supported, and wider than the single case. Four drivers have two active shipments: DRV003, DRV004, DRV006, DRV007. Shipment choice is needed for four drivers, not only DRV004.
-- Rows returned against seed.db: 4
--   driver_id | active_shipments | active_list
--   DRV003 | 2 | SHP1003 WAITING; SHP1018 ASSIGNED
--   DRV004 | 2 | SHP1004 WAITING; SHP1020 ASSIGNED
--   DRV006 | 2 | SHP1006 IN_TRANSIT; SHP1021 ASSIGNED
--   DRV007 | 2 | SHP1007 IN_TRANSIT; SHP1016 IN_TRANSIT
-- ==========================================================================
SELECT s.driver_id, COUNT(*) AS active_shipments,
       group_concat(s.shipment_id || ' ' || s.current_status, '; ') AS active_list
FROM shipments s
WHERE s.current_status NOT IN ('COMPLETED','CANCELLED')
GROUP BY s.driver_id
HAVING COUNT(*) > 1
ORDER BY s.driver_id;

-- ==========================================================================
-- F09  Chat threads with no shipment link (THR010)
-- Shows: Chat threads with no shipment link.
-- Read: Supported. Only THR010 (DRV004) has no shipment. The agent asked which of the two loads was meant (MSG017). Its exception EXC010 also has no shipment.
-- Rows returned against seed.db: 1
--   thread_id | driver_id | thread_status | thread_intent | messages
--   THR010 | DRV004 | WAITING_FOR_DRIVER | UNKNOWN | 2
-- ==========================================================================
SELECT t.thread_id, t.driver_id, t.thread_status, t.thread_intent,
       COUNT(m.chat_message_id) AS messages
FROM chat_threads t
LEFT JOIN chat_messages m ON m.thread_id = t.thread_id
WHERE t.shipment_id IS NULL
GROUP BY t.thread_id;

-- ==========================================================================
-- F10  Cancelled, no-show or rejected appointments still marked current
-- Shows: Cancelled, no-show, rejected or completed appointments, and whether any is still marked current.
-- Read: Dropped as a finding: 0 rows marked PROBLEM. Every cancelled or no-show row has is_current = 0. APT1001 is COMPLETED and current, which the partial index allows. The schema does not force is_current = 0 on cancelled rows (CHECK allows 0 or 1), so the engine must keep that rule itself.
-- Rows returned against seed.db: 6
--   appointment_id | shipment_id | appointment_status | is_current | cancellation_reason | verdict
--   APT1001 | SHP1001 | COMPLETED | 1 | NULL | ok
--   APT1008 | SHP1008 | CANCELLED | 0 | Customer cancelled receipt | ok
--   APT1012A | SHP1012 | CANCELLED | 0 | Driver ETA moved beyond slot | ok
--   APT1016A | SHP1016 | CANCELLED | 0 | Heavy vehicle ETA moved beyond slot | ok
--   APT1018 | SHP1018 | NO_SHOW | 0 | NULL | ok
--   APT1019 | SHP1019 | CANCELLED | 0 | Shipment cancelled | ok
-- ==========================================================================
SELECT a.appointment_id, a.shipment_id, a.appointment_status, a.is_current,
       a.cancellation_reason,
       CASE WHEN a.is_current = 1 AND a.appointment_status IN ('CANCELLED','NO_SHOW','REJECTED')
            THEN 'PROBLEM' ELSE 'ok' END AS verdict
FROM appointments a
WHERE a.appointment_status IN ('CANCELLED','NO_SHOW','REJECTED','COMPLETED')
   OR a.is_current = 0
ORDER BY a.appointment_id;

-- ==========================================================================
-- F10b  Shipments with more than one current active appointment
-- Shows: Shipments with more than one current active appointment.
-- Read: Dropped: 0 rows. The partial unique index ux_current_active_appointment_per_shipment already blocks this. Kept as a regression check.
-- Rows returned against seed.db: 0
--   shipment_id | current_active_appointments
-- ==========================================================================
SELECT a.shipment_id, COUNT(*) AS current_active_appointments
FROM appointments a
WHERE a.is_current = 1 AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
GROUP BY a.shipment_id
HAVING COUNT(*) > 1;

-- ==========================================================================
-- F11  Reefer loads after 18:30 at Jaipur (SHP1015)
-- Shows: Reefer docks at Jaipur: slots starting at or after the SHP1015 ETA (18:30).
-- Read: Supported. SHP1015 needs a reefer dock (RULE003), and D5 is the only reefer dock at Jaipur. Every slot that starts after 18:30 on D5 is BLOCKED (DEVT002 maintenance 18:00 to 22:00). Zero feasible reefer slots. This is the seeded no-slot escalation case.
-- Rows returned against seed.db: 3
--   slot_id | dock_code | dock_type | slot_start | slot_end | slot_status | block_reason | availability_status
--   SLOT-JAI-068 | D5 | REEFER | 19:00 | 20:00 | BLOCKED | Refrigeration power maintenance | BLOCKED
--   SLOT-JAI-069 | D5 | REEFER | 20:00 | 21:00 | BLOCKED | Refrigeration power maintenance | BLOCKED
--   SLOT-JAI-070 | D5 | REEFER | 21:00 | 22:00 | BLOCKED | Refrigeration power maintenance | BLOCKED
-- ==========================================================================
SELECT sl.slot_id, d.dock_code, d.dock_type, substr(sl.slot_start_ts,12,5) AS slot_start,
       substr(sl.slot_end_ts,12,5) AS slot_end, sl.slot_status, sl.block_reason,
       v.availability_status
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
JOIN v_slot_availability v ON v.slot_id = sl.slot_id
WHERE d.facility_id = 'FAC-JAI-01'
  AND d.supports_refrigerated = 1
  AND julianday(sl.slot_start_ts) >= julianday('2026-08-04T18:30:00+05:30')
ORDER BY sl.slot_start_ts;

-- ==========================================================================
-- F12  Slot length per dock (irregular-length hypothesis)
-- Shows: Slot length per dock, to test the 'irregular D6 lengths' hypothesis.
-- Read: Refined. The hypothesis is not supported as stated. Each dock has one slot length: 60 minutes everywhere except D6 (Jaipur heavy dock), which is 90 minutes. Slot length varies by dock, not within a dock. The engine must read each slot's own length.
-- Rows returned against seed.db: 9
--   facility_id | dock_code | dock_type | slot_minutes | slots
--   FAC-GGN-01 | D1 | STANDARD | 60 | 9
--   FAC-GGN-01 | D2 | STANDARD | 60 | 9
--   FAC-GGN-01 | D3 | REEFER | 60 | 9
--   FAC-JAI-01 | D1 | STANDARD | 60 | 14
--   FAC-JAI-01 | D2 | STANDARD | 60 | 14
--   FAC-JAI-01 | D3 | STANDARD | 60 | 14
--   FAC-JAI-01 | D4 | STANDARD | 60 | 14
--   FAC-JAI-01 | D5 | REEFER | 60 | 14
--   FAC-JAI-01 | D6 | HEAVY | 90 | 9
-- ==========================================================================
SELECT f.facility_id, d.dock_code, d.dock_type,
       ROUND((julianday(sl.slot_end_ts) - julianday(sl.slot_start_ts)) * 1440) AS slot_minutes,
       COUNT(*) AS slots
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
JOIN facilities f ON f.facility_id = d.facility_id
GROUP BY f.facility_id, d.dock_code, d.dock_type, slot_minutes
ORDER BY f.facility_id, d.dock_code, slot_minutes;

-- ==========================================================================
-- F12b  Overlapping slot windows on the same dock
-- Shows: Overlapping slot windows on the same dock (different slot rows).
-- Read: Dropped: 0 rows. No two slot rows overlap on one dock. The schema only blocks exact duplicates (UNIQUE dock, start, end), so overlap would not be stopped by the schema.
-- Rows returned against seed.db: 0
--   dock_code | slot_a | a_start | a_end | slot_b | b_start | b_end
-- ==========================================================================
SELECT d.dock_code, a.slot_id AS slot_a, a.slot_start_ts AS a_start, a.slot_end_ts AS a_end,
       b.slot_id AS slot_b, b.slot_start_ts AS b_start, b.slot_end_ts AS b_end
FROM appointment_slots a
JOIN appointment_slots b ON a.dock_id = b.dock_id AND a.slot_id < b.slot_id
JOIN docks d ON d.dock_id = a.dock_id
WHERE julianday(a.slot_start_ts) < julianday(b.slot_end_ts)
  AND julianday(b.slot_start_ts) < julianday(a.slot_end_ts);

-- ==========================================================================
-- F13  Timestamps not in +05:30
-- Shows: Timestamp strings that do not end in +05:30.
-- Read: Dropped: 0 values. All non-null values in the 33 checked timestamp columns use +05:30. Timestamps are text, so the engine must parse them, not sort them as text across offsets.
-- Rows returned against seed.db: 1
--   timestamp_columns_checked | values_checked | values_not_plus_0530
--   33 | 618 | 0
-- ==========================================================================
SELECT COUNT(*) AS timestamp_columns_checked,
       SUM(non_null_values) AS values_checked,
       SUM(not_plus_0530) AS values_not_plus_0530
FROM (
 SELECT 'shipments.planned_departure_ts' AS column_name, COUNT(planned_departure_ts) AS non_null_values, SUM(CASE WHEN planned_departure_ts IS NOT NULL AND planned_departure_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'shipments.actual_departure_ts' AS column_name, COUNT(actual_departure_ts) AS non_null_values, SUM(CASE WHEN actual_departure_ts IS NOT NULL AND actual_departure_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'shipments.original_eta_ts' AS column_name, COUNT(original_eta_ts) AS non_null_values, SUM(CASE WHEN original_eta_ts IS NOT NULL AND original_eta_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'shipments.latest_eta_ts' AS column_name, COUNT(latest_eta_ts) AS non_null_values, SUM(CASE WHEN latest_eta_ts IS NOT NULL AND latest_eta_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'shipments.created_at' AS column_name, COUNT(created_at) AS non_null_values, SUM(CASE WHEN created_at IS NOT NULL AND created_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'shipments.updated_at' AS column_name, COUNT(updated_at) AS non_null_values, SUM(CASE WHEN updated_at IS NOT NULL AND updated_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM shipments
 UNION ALL
 SELECT 'appointment_slots.slot_start_ts' AS column_name, COUNT(slot_start_ts) AS non_null_values, SUM(CASE WHEN slot_start_ts IS NOT NULL AND slot_start_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointment_slots
 UNION ALL
 SELECT 'appointment_slots.slot_end_ts' AS column_name, COUNT(slot_end_ts) AS non_null_values, SUM(CASE WHEN slot_end_ts IS NOT NULL AND slot_end_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointment_slots
 UNION ALL
 SELECT 'appointment_slots.created_at' AS column_name, COUNT(created_at) AS non_null_values, SUM(CASE WHEN created_at IS NOT NULL AND created_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointment_slots
 UNION ALL
 SELECT 'appointments.booked_at' AS column_name, COUNT(booked_at) AS non_null_values, SUM(CASE WHEN booked_at IS NOT NULL AND booked_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointments
 UNION ALL
 SELECT 'appointments.confirmed_at' AS column_name, COUNT(confirmed_at) AS non_null_values, SUM(CASE WHEN confirmed_at IS NOT NULL AND confirmed_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointments
 UNION ALL
 SELECT 'appointments.cancelled_at' AS column_name, COUNT(cancelled_at) AS non_null_values, SUM(CASE WHEN cancelled_at IS NOT NULL AND cancelled_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointments
 UNION ALL
 SELECT 'appointments.updated_at' AS column_name, COUNT(updated_at) AS non_null_values, SUM(CASE WHEN updated_at IS NOT NULL AND updated_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM appointments
 UNION ALL
 SELECT 'dock_status_events.event_start_ts' AS column_name, COUNT(event_start_ts) AS non_null_values, SUM(CASE WHEN event_start_ts IS NOT NULL AND event_start_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM dock_status_events
 UNION ALL
 SELECT 'dock_status_events.event_end_ts' AS column_name, COUNT(event_end_ts) AS non_null_values, SUM(CASE WHEN event_end_ts IS NOT NULL AND event_end_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM dock_status_events
 UNION ALL
 SELECT 'dock_status_events.created_at' AS column_name, COUNT(created_at) AS non_null_values, SUM(CASE WHEN created_at IS NOT NULL AND created_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM dock_status_events
 UNION ALL
 SELECT 'eta_updates.declared_eta_ts' AS column_name, COUNT(declared_eta_ts) AS non_null_values, SUM(CASE WHEN declared_eta_ts IS NOT NULL AND declared_eta_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM eta_updates
 UNION ALL
 SELECT 'eta_updates.created_at' AS column_name, COUNT(created_at) AS non_null_values, SUM(CASE WHEN created_at IS NOT NULL AND created_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM eta_updates
 UNION ALL
 SELECT 'facility_checkins.gate_in_ts' AS column_name, COUNT(gate_in_ts) AS non_null_values, SUM(CASE WHEN gate_in_ts IS NOT NULL AND gate_in_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.yard_queue_enter_ts' AS column_name, COUNT(yard_queue_enter_ts) AS non_null_values, SUM(CASE WHEN yard_queue_enter_ts IS NOT NULL AND yard_queue_enter_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.dock_in_ts' AS column_name, COUNT(dock_in_ts) AS non_null_values, SUM(CASE WHEN dock_in_ts IS NOT NULL AND dock_in_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.unload_start_ts' AS column_name, COUNT(unload_start_ts) AS non_null_values, SUM(CASE WHEN unload_start_ts IS NOT NULL AND unload_start_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.unload_end_ts' AS column_name, COUNT(unload_end_ts) AS non_null_values, SUM(CASE WHEN unload_end_ts IS NOT NULL AND unload_end_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.gate_out_ts' AS column_name, COUNT(gate_out_ts) AS non_null_values, SUM(CASE WHEN gate_out_ts IS NOT NULL AND gate_out_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.updated_at' AS column_name, COUNT(updated_at) AS non_null_values, SUM(CASE WHEN updated_at IS NOT NULL AND updated_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM facility_checkins
 UNION ALL
 SELECT 'chat_threads.opened_at' AS column_name, COUNT(opened_at) AS non_null_values, SUM(CASE WHEN opened_at IS NOT NULL AND opened_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM chat_threads
 UNION ALL
 SELECT 'chat_threads.closed_at' AS column_name, COUNT(closed_at) AS non_null_values, SUM(CASE WHEN closed_at IS NOT NULL AND closed_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM chat_threads
 UNION ALL
 SELECT 'chat_messages.message_ts' AS column_name, COUNT(message_ts) AS non_null_values, SUM(CASE WHEN message_ts IS NOT NULL AND message_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM chat_messages
 UNION ALL
 SELECT 'driver_exceptions.reported_at' AS column_name, COUNT(reported_at) AS non_null_values, SUM(CASE WHEN reported_at IS NOT NULL AND reported_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM driver_exceptions
 UNION ALL
 SELECT 'driver_exceptions.declared_eta_ts' AS column_name, COUNT(declared_eta_ts) AS non_null_values, SUM(CASE WHEN declared_eta_ts IS NOT NULL AND declared_eta_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM driver_exceptions
 UNION ALL
 SELECT 'driver_exceptions.earliest_acceptable_ts' AS column_name, COUNT(earliest_acceptable_ts) AS non_null_values, SUM(CASE WHEN earliest_acceptable_ts IS NOT NULL AND earliest_acceptable_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM driver_exceptions
 UNION ALL
 SELECT 'driver_exceptions.latest_acceptable_ts' AS column_name, COUNT(latest_acceptable_ts) AS non_null_values, SUM(CASE WHEN latest_acceptable_ts IS NOT NULL AND latest_acceptable_ts NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM driver_exceptions
 UNION ALL
 SELECT 'operational_messages.sent_at' AS column_name, COUNT(sent_at) AS non_null_values, SUM(CASE WHEN sent_at IS NOT NULL AND sent_at NOT LIKE '%+05:30' THEN 1 ELSE 0 END) AS not_plus_0530 FROM operational_messages
);

-- ==========================================================================
-- F14  Facility contact with missing email (CON005)
-- Shows: Facility contacts with no email address.
-- Read: Supported. CON005 (Gurugram night-shift coordinator, 'Vacant Position') has no email. Night-shift escalation for Gurugram has no named person or address.
-- Rows returned against seed.db: 1
--   contact_id | facility_id | contact_role | contact_name | email | phone | active_flag
--   CON005 | FAC-GGN-01 | NIGHT_SHIFT_COORDINATOR | Vacant Position | <missing> | +91-124-5001209 | 1
-- ==========================================================================
SELECT contact_id, facility_id, contact_role, contact_name,
       COALESCE(NULLIF(TRIM(email), ''), '<missing>') AS email, phone, active_flag
FROM facility_contacts
WHERE email IS NULL OR TRIM(email) = '';

-- ==========================================================================
-- F15  Expected unload longer than the booked slot
-- Shows: Active bookings whose expected unload is longer than the slot they occupy.
-- Read: Supported. Four bookings run 10 to 15 minutes past the slot: APT1002 (in progress), APT1005, APT1009, APT1014A. The slot is a start window, not a full-duration block (assumption 5). Overruns are a consequence to report, not a booking rule.
-- Rows returned against seed.db: 4
--   appointment_id | appointment_status | shipment_id | dock_code | expected_unload_min | slot_minutes | overrun_min
--   APT1005 | CONFIRMED | SHP1005 | D3 | 75 | 60 | 15
--   APT1009 | CONFIRMED | SHP1009 | D4 | 75 | 60 | 15
--   APT1014A | PENDING_CONFIRMATION | SHP1014 | D1 | 75 | 60 | 15
--   APT1002 | IN_PROGRESS | SHP1002 | D2 | 70 | 60 | 10
-- ==========================================================================
SELECT a.appointment_id, a.appointment_status, s.shipment_id, d.dock_code,
       s.expected_unload_min, ROUND((julianday(sl.slot_end_ts) - julianday(sl.slot_start_ts)) * 1440) AS slot_minutes,
       s.expected_unload_min - ROUND((julianday(sl.slot_end_ts) - julianday(sl.slot_start_ts)) * 1440) AS overrun_min
FROM appointments a
JOIN shipments s ON s.shipment_id = a.shipment_id
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN docks d ON d.dock_id = sl.dock_id
WHERE a.is_current = 1 AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  AND s.expected_unload_min > ROUND((julianday(sl.slot_end_ts) - julianday(sl.slot_start_ts)) * 1440)
ORDER BY overrun_min DESC;

-- ==========================================================================
-- F16  Current bookings that start before the effective ETA plus confidence buffer
-- Shows: Current active bookings that start before the effective ETA plus the confidence buffer (0 / 15 / 30 minutes).
-- Read: Supported, with a split. APT1004 and APT1005 are trucks already at the gate: history, not planning errors. The other five are real conflicts: APT1006 (80 minutes before its 11:20 ETA), APT1013A (LOW ETA, buffer pushes earliest start to 11:30), APT1014A (25 minutes before ETA), APT1017 (LOW ETA, 45 minutes), APT1015A (90 minutes before 18:30). A feasibility check would reject all five.
-- Rows returned against seed.db: 7
--   appointment_id | appointment_status | shipment_id | dock_code | slot_start | effective_eta_ts | eta_source | eta_confidence | buffer_min | start_minus_eta_min
--   APT1004 | CONFIRMED | SHP1004 | D2 | 09:00 | 2026-08-04T09:20:00+05:30 | DRIVER_DECLARED | HIGH | 0 | -20
--   APT1005 | CONFIRMED | SHP1005 | D3 | 09:00 | 2026-08-04T09:05:00+05:30 | DRIVER_DECLARED | HIGH | 0 | -5
--   APT1006 | CONFIRMED | SHP1006 | D4 | 10:00 | 2026-08-04T11:20:00+05:30 | DRIVER_DECLARED | HIGH | 0 | -80
--   APT1013A | PENDING_CONFIRMATION | SHP1013 | D2 | 11:00 | 2026-08-04T11:00:00+05:30 | DRIVER_DECLARED | LOW | 30 | 0
--   APT1014A | PENDING_CONFIRMATION | SHP1014 | D1 | 11:00 | 2026-08-04T11:25:00+05:30 | DRIVER_DECLARED | HIGH | 0 | -25
--   APT1017 | CONFIRMED | SHP1017 | D1 | 12:00 | 2026-08-04T12:45:00+05:30 | DRIVER_DECLARED | LOW | 30 | -45
--   APT1015A | CONFIRMED | SHP1015 | D5 | 17:00 | 2026-08-04T18:30:00+05:30 | DRIVER_DECLARED | HIGH | 0 | -90
-- ==========================================================================
SELECT a.appointment_id, a.appointment_status, s.shipment_id, d.dock_code,
       substr(sl.slot_start_ts,12,5) AS slot_start, v.effective_eta_ts, v.eta_source, v.eta_confidence,
       CASE v.eta_confidence WHEN 'LOW' THEN 30 WHEN 'MEDIUM' THEN 15 ELSE 0 END AS buffer_min,
       ROUND((julianday(sl.slot_start_ts) - julianday(v.effective_eta_ts)) * 1440) AS start_minus_eta_min
FROM appointments a
JOIN shipments s ON s.shipment_id = a.shipment_id
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN docks d ON d.dock_id = sl.dock_id
JOIN v_latest_eta v ON v.shipment_id = a.shipment_id
WHERE a.is_current = 1 AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  AND julianday(sl.slot_start_ts) < julianday(v.effective_eta_ts)
      + (CASE v.eta_confidence WHEN 'LOW' THEN 30 WHEN 'MEDIUM' THEN 15 ELSE 0 END) / 1440.0
ORDER BY sl.slot_start_ts;

-- ==========================================================================
-- F17  Rows timestamped after the 10:42 demo clock
-- Shows: Recorded events (not scheduled times) dated after the 10:42 demo clock.
-- Read: Supported as a data question. Eight event columns hold values after 10:42, up to 16:30 (SHP1015 escalation at 16:24 to 16:30, NO_SHOW at 12:35 for APT1018). So the snapshot is not all in the past at 10:42. Which clock the system uses is an open question for the client.
-- Rows returned against seed.db: 8
--   column_name | rows_after_10_42 | latest_value
--   appointments.updated_at | 2 | 2026-08-04T16:30:00+05:30
--   chat_messages.message_ts | 2 | 2026-08-04T16:24:08+05:30
--   chat_threads.opened_at | 1 | 2026-08-04T16:24:00+05:30
--   driver_exceptions.reported_at | 1 | 2026-08-04T16:24:00+05:30
--   eta_updates.created_at | 1 | 2026-08-04T16:25:00+05:30
--   operational_messages.sent_at | 1 | 2026-08-04T16:25:00+05:30
--   shipments.actual_departure_ts | 1 | 2026-08-04T12:20:00+05:30
--   shipments.updated_at | 2 | 2026-08-04T16:30:00+05:30
-- ==========================================================================
SELECT column_name, rows_after_10_42, latest_value
FROM (
 SELECT 'shipments.created_at' AS column_name, SUM(CASE WHEN julianday(created_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(created_at) AS latest_value FROM shipments
 UNION ALL
 SELECT 'shipments.updated_at' AS column_name, SUM(CASE WHEN julianday(updated_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(updated_at) AS latest_value FROM shipments
 UNION ALL
 SELECT 'shipments.actual_departure_ts' AS column_name, SUM(CASE WHEN julianday(actual_departure_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(actual_departure_ts) AS latest_value FROM shipments
 UNION ALL
 SELECT 'appointments.booked_at' AS column_name, SUM(CASE WHEN julianday(booked_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(booked_at) AS latest_value FROM appointments
 UNION ALL
 SELECT 'appointments.confirmed_at' AS column_name, SUM(CASE WHEN julianday(confirmed_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(confirmed_at) AS latest_value FROM appointments
 UNION ALL
 SELECT 'appointments.cancelled_at' AS column_name, SUM(CASE WHEN julianday(cancelled_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(cancelled_at) AS latest_value FROM appointments
 UNION ALL
 SELECT 'appointments.updated_at' AS column_name, SUM(CASE WHEN julianday(updated_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(updated_at) AS latest_value FROM appointments
 UNION ALL
 SELECT 'dock_status_events.created_at' AS column_name, SUM(CASE WHEN julianday(created_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(created_at) AS latest_value FROM dock_status_events
 UNION ALL
 SELECT 'eta_updates.created_at' AS column_name, SUM(CASE WHEN julianday(created_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(created_at) AS latest_value FROM eta_updates
 UNION ALL
 SELECT 'facility_checkins.gate_in_ts' AS column_name, SUM(CASE WHEN julianday(gate_in_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(gate_in_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.yard_queue_enter_ts' AS column_name, SUM(CASE WHEN julianday(yard_queue_enter_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(yard_queue_enter_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.dock_in_ts' AS column_name, SUM(CASE WHEN julianday(dock_in_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(dock_in_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.unload_start_ts' AS column_name, SUM(CASE WHEN julianday(unload_start_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(unload_start_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.unload_end_ts' AS column_name, SUM(CASE WHEN julianday(unload_end_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(unload_end_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.gate_out_ts' AS column_name, SUM(CASE WHEN julianday(gate_out_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(gate_out_ts) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'facility_checkins.updated_at' AS column_name, SUM(CASE WHEN julianday(updated_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(updated_at) AS latest_value FROM facility_checkins
 UNION ALL
 SELECT 'chat_threads.opened_at' AS column_name, SUM(CASE WHEN julianday(opened_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(opened_at) AS latest_value FROM chat_threads
 UNION ALL
 SELECT 'chat_threads.closed_at' AS column_name, SUM(CASE WHEN julianday(closed_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(closed_at) AS latest_value FROM chat_threads
 UNION ALL
 SELECT 'chat_messages.message_ts' AS column_name, SUM(CASE WHEN julianday(message_ts) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(message_ts) AS latest_value FROM chat_messages
 UNION ALL
 SELECT 'driver_exceptions.reported_at' AS column_name, SUM(CASE WHEN julianday(reported_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(reported_at) AS latest_value FROM driver_exceptions
 UNION ALL
 SELECT 'operational_messages.sent_at' AS column_name, SUM(CASE WHEN julianday(sent_at) > julianday('2026-08-04T10:42:00+05:30') THEN 1 ELSE 0 END) AS rows_after_10_42, MAX(sent_at) AS latest_value FROM operational_messages
)
WHERE rows_after_10_42 > 0
ORDER BY column_name;

-- ==========================================================================
-- F18  Jaipur slots starting at or after the 21:00 last-start rule (RULE005)
-- Shows: Jaipur slots starting at or after the RULE005 last-start time (21:00), read from facility_rules.
-- Read: Supported. Four slots at or after 21:00 show AVAILABLE in the view (SLOT-JAI-014, 028, 042, 056). The view has no RULE005 check. These need manual approval under RULE005. SLOT-JAI-070 is blocked by maintenance.
-- Rows returned against seed.db: 5
--   slot_id | dock_code | slot_start | availability_status | appointment_id
--   SLOT-JAI-014 | D1 | 21:00 | AVAILABLE | NULL
--   SLOT-JAI-028 | D2 | 21:00 | AVAILABLE | NULL
--   SLOT-JAI-042 | D3 | 21:00 | AVAILABLE | NULL
--   SLOT-JAI-056 | D4 | 21:00 | AVAILABLE | NULL
--   SLOT-JAI-070 | D5 | 21:00 | BLOCKED | NULL
-- ==========================================================================
SELECT v.slot_id, v.dock_code, substr(v.slot_start_ts,12,5) AS slot_start,
       v.availability_status, v.appointment_id
FROM v_slot_availability v
WHERE v.facility_id = 'FAC-JAI-01'
  AND substr(v.slot_start_ts,12,5) >= (
        SELECT r.rule_value FROM facility_rules r
        WHERE r.facility_id = 'FAC-JAI-01' AND r.rule_type = 'LAST_NEW_START_TIME' AND r.active_flag = 1)
ORDER BY v.slot_start_ts, v.dock_code;

-- ==========================================================================
-- F19  Facility rule coverage (R4): rules and reefer docks per facility
-- Shows: Facility rule coverage (R4): active rules and reefer docks per facility.
-- Read: Supported, with a correction. Gurugram has one rule (no-show grace) and no reefer-only rule, but it has one reefer dock (D3). The design text said Gurugram has a 'no reefer rule'; the data has no rule row either way. Gurugram reefer behaviour is an open question.
-- Rows returned against seed.db: 2
--   facility_id | facility_name | active_rules | reefer_only_rules | reefer_docks | rule_types
--   FAC-GGN-01 | SetuHaul Gurugram Cross-Dock | 1 | 0 | 1 | NO_SHOW_GRACE_MIN
--   FAC-JAI-01 | SetuHaul Jaipur Distribution Centre | 5 | 1 | 1 | CHECKIN_EARLY_LIMIT_MIN, NO_SHOW_GRACE_MIN, REEFER_DOCK_REQUIRED, HEAVY_DOCK_REQUIRED_KG, LAST_NEW_START_TIME
-- ==========================================================================
SELECT f.facility_id, f.facility_name,
       (SELECT COUNT(*) FROM facility_rules r WHERE r.facility_id = f.facility_id AND r.active_flag = 1) AS active_rules,
       (SELECT COUNT(*) FROM facility_rules r WHERE r.facility_id = f.facility_id
          AND r.rule_type = 'REEFER_DOCK_REQUIRED') AS reefer_only_rules,
       (SELECT COUNT(*) FROM docks d WHERE d.facility_id = f.facility_id AND d.supports_refrigerated = 1) AS reefer_docks,
       (SELECT group_concat(r.rule_type, ', ') FROM facility_rules r WHERE r.facility_id = f.facility_id) AS rule_types
FROM facilities f
ORDER BY f.facility_id;

-- ==========================================================================
-- F20  Contested standard-dock window 10:00-13:00 at Jaipur (R1)
-- Shows: Standard docks at Jaipur, 10:00 to 13:00: who holds each slot, and whether the dock weight limit fits a 21,000 kg load.
-- Read: Context for the stampede target (R1) and the priority case (P1). Free and weight-compatible standard slots after SHP1014's 11:25 ETA are D2 12:00 and D4 12:00. D1 11:00 (APT1014A) fails the weight limit and the ETA. D4 11:00 is held by SHP1009 (CRITICAL). Only weight, dock type and holder are checked here, not events or 75-minute unload fit.
-- Rows returned against seed.db: 12
--   slot_start | dock_code | max_vehicle_weight_kg | fits_21000_kg | slot_status | appointment_id | shipment_id | appointment_status | priority_code
--   10:00 | D1 | 20000 | no | OPEN | APT1007 | SHP1007 | CONFIRMED | NORMAL
--   10:00 | D2 | 25000 | yes | OPEN | NULL | NULL | NULL | NULL
--   10:00 | D3 | 20000 | no | BLOCKED | NULL | NULL | NULL | NULL
--   10:00 | D4 | 25000 | yes | OPEN | APT1006 | SHP1006 | CONFIRMED | HIGH
--   11:00 | D1 | 20000 | no | OPEN | APT1014A | SHP1014 | PENDING_CONFIRMATION | CRITICAL
--   11:00 | D2 | 25000 | yes | OPEN | APT1013A | SHP1013 | PENDING_CONFIRMATION | NORMAL
--   11:00 | D3 | 20000 | no | BLOCKED | NULL | NULL | NULL | NULL
--   11:00 | D4 | 25000 | yes | OPEN | APT1009 | SHP1009 | CONFIRMED | CRITICAL
--   12:00 | D1 | 20000 | no | OPEN | APT1017 | SHP1017 | CONFIRMED | LOW
--   12:00 | D2 | 25000 | yes | OPEN | NULL | NULL | NULL | NULL
--   12:00 | D3 | 20000 | no | BLOCKED | NULL | NULL | NULL | NULL
--   12:00 | D4 | 25000 | yes | OPEN | NULL | NULL | NULL | NULL
-- ==========================================================================
SELECT substr(sl.slot_start_ts,12,5) AS slot_start, d.dock_code, d.max_vehicle_weight_kg,
       CASE WHEN d.max_vehicle_weight_kg >= 21000 THEN 'yes' ELSE 'no' END AS fits_21000_kg,
       sl.slot_status, a.appointment_id, a.shipment_id, a.appointment_status, s.priority_code
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
LEFT JOIN appointments a ON a.slot_id = sl.slot_id AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
LEFT JOIN shipments s ON s.shipment_id = a.shipment_id
WHERE d.facility_id = 'FAC-JAI-01'
  AND d.dock_type = 'STANDARD'
  AND julianday(sl.slot_start_ts) >= julianday('2026-08-04T10:00:00+05:30')
  AND julianday(sl.slot_start_ts) < julianday('2026-08-04T13:00:00+05:30')
ORDER BY sl.slot_start_ts, d.dock_code;

-- ==========================================================================
-- F21  Slots outside facility opening hours
-- Shows: Slots outside facility opening hours.
-- Read: Dropped: 0 rows. Every slot sits inside its facility's opening hours.
-- Rows returned against seed.db: 0
--   slot_id | facility_id | dock_code | slot_start | slot_end | open_time | close_time
-- ==========================================================================
SELECT sl.slot_id, f.facility_id, d.dock_code, substr(sl.slot_start_ts,12,5) AS slot_start,
       substr(sl.slot_end_ts,12,5) AS slot_end, f.open_time, f.close_time
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
JOIN facilities f ON f.facility_id = d.facility_id
WHERE substr(sl.slot_start_ts,12,5) < f.open_time
   OR substr(sl.slot_end_ts,12,5) > f.close_time;
