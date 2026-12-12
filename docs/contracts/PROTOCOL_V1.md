# Dual-service control protocol v1

Normative Slice A1 contract for `docs/MASTER_PLAN_V2.md`. Python and Rust
ControlAuthority implementations MUST execute the same vectors in Slice A3.
This document specifies future behavior; it does not assert current compliance.
All operations are atomic and serialized against one server monotonic clock.

## Startup ownership

`HONGWAI_MODE=standalone|stack` is fixed before startup and immutable thereafter.
An invalid value fails startup. No runtime switch or silent backend failover is allowed.

| Capability | standalone | stack |
|---|---|---|
| ControlAuthority, boot epoch, generations, arm/disarm/locks | Python | Director only |
| PresentationRouter, explicit native/html selection, deck identity | Python | Director only; Python has no usable local executor |
| HTML bridge, ACKs and observations | Python HtmlPptManager | Director only |
| Native PowerPoint | Python PPTManager | Director-owned persistent STA COM worker |
| Keyword-only merged timeline | Python, local observations | Python, Director observations and terminal receipts |
| Python manual/control APIs | Local authority | HTTP 503, direct caller to Director; zero local execution |
| Automatic IR | Python authority, then SerialManager | Director arbitration and mark_executing grant, then Recognition serial send and result report |
| Director unavailable | Not applicable | All automatic actions fail closed; no cached authorization or local fallback |

Recognition may send IR only inside the granted short `max_send_ms` window, bounded
by the execution deadline. A grant is single-use, never an authorization for retry.
The timeline calls `commit_hit()` only after `completed`; `unknown` is unconfirmed.
Remote sender screen IDs (`remote_display`) never identify local physical outputs.
No sender keyboard/mouse control or unrelated remote administration is permitted.

## Authentication and browser boundary

There are exactly four credential roles. A role is derived from credentials,
never from a caller-controlled proposal field. Credentials remain in protected
runtime memory/environment, never URLs, diagnostics, receipts or logs.

| Role | Transport | Allowed | Forbidden |
|---|---|---|---|
| `operator` | Same-origin login to Host-only HttpOnly; SameSite=Strict cookie, or loopback Authorization: Bearer `<operator_token>`; Origin allowlist | Director console, manual proposals, source/layout/output configuration, previews, observations/receipts, arm/disarm/lock/resume, hotkey device administration | Credentials in URLs/logs; supervisor-only session rotation |
| `supervisor` | Loopback Authorization: Bearer `<supervisor_token>`, no Origin | POST /api/control/disarm; POST /api/control/recognition_session/rotate; GET /health; GET /ready | Arm, manual actions, business configuration, every other route |
| `recognition` | Loopback Authorization: Bearer `<recognition_token>`, no Origin; bound to active session | GET /api/control/fence; POST /api/control/watch; POST /api/proposals (source=auto only); POST /api/actions/{action_id}/result for owned executing action; GET /api/observations/*; GET /api/actions/*; GET /health | Manual proposals, arm/disarm/lock/resume, rotate, configuration |
| `bridge` | Dedicated `<bridge_token>` in first JSON frame after /ws/ppt_bridge connection, within 5000 ms | Only bridge WS commands and hello/status/ack messages | Every /api/* route; operator-token fallback |

All unlisted role/route combinations return 403. Missing/invalid credentials
return 401. Authentication/authorization precedes authority operations. Result
ownership is also checked against the authenticated reporter session; a payload
cannot impersonate another session. Supervisor disarms then rotates when replacing
Recognition (each call has its own generation increment). Recognition credentials
are rebound to the new session; the replaced process cannot obtain new fences.

### Windows companion extension

The [Windows hotkey contract](HOTKEY_V1.md) defines a separate pinned TLS listener.
Its device credentials grant no role on the control or deck origins. The
operator can read `GET /api/hotkeys`, change the listener, pair, configure and
revoke devices, and clear the hotkey pause through the loopback desk. Paired
senders may request only a configured TV2 selection, TV3 step or hotkey
pause/resume. The Director builds the manual proposal internally and enforces
the device deadline and replay window before dispatch.

Recognition posts its last `boot_epoch`, `recognition_session_id` and
`target_generations` to `/api/control/watch`. The response contains the current
tuple, immediately on change or after a bounded wait. Only a separate fence
request can authorize future audio. Previously captured evidence keeps its
original tuple. Reconnection compares the entire tuple again.

Console origin is `http://127.0.0.1:35890`; read-only deck origin is
`http://localhost:35891`. Validate Host against the configured listener allowlist,
and Origin as an exact scheme/host/port tuple, never a suffix or reflected value.
The console cookie has Path=/, no Domain attribute (Host-only), HttpOnly and
SameSite=Strict; HTTPS deployments also require Secure. Login must be same-origin.
The cookie belongs to the console **host**, not its port.

RFC 6265 section 8.5: ports isolate origins but do not isolate cookies. Using
different hosts as above provides Host-only cookie isolation; using 127.0.0.1 on
both ports does not. SameSite is not a substitute for Origin checks. The :35891
static server ignores Cookie headers and never reflects, records or forwards them,
sets no control cookie, and exposes no /api/* control route. The :35890 HTTP APIs
reject deck Origin with 403 before credential processing, even with a valid cookie
or bearer token. Other HTTP/WS entries use the strict console Origin allowlist;
absent Origin is allowed only for the explicit loopback bearer flows above.
Only /ws/ppt_bridge permits the configured deck Origin, with dedicated first-frame
bridge authentication: `{"type":"auth","token":"<bridge_token>"}`. It must not
treat an ambient operator cookie as bridge authentication.

## Authority state and fencing

Targets are exactly `program`, `layout`, `presentation`, `ir`. Each starts at
generation 0, unlocked, unsuppressed, with observed_state=null. Startup is disarmed;
the initial recognition_session_id is null until Supervisor rotates it. A fresh
boot_epoch is generated on each authority restart; epochs, sessions and fence IDs
are opaque identifiers, not credentials. Production IDs are server-issued.

Every `arm()` AND `disarm()` increments ALL four generations by one, including
repeated calls with no boolean change. Neither rewrites an existing receipt.
`rotate_recognition_session()` installs a fresh session, invalidates ALL previously
issued fences and prior session identity, and disarms with ONE increment to all
four generations. It does not roll back EXECUTING actions.

`manual_lock(target)` increments only that target generation and sets its lock.
`manual_override(target, suppress_ms)` increments only that generation and sets
suppress_until_ms=max(previous, now_ms+suppress_ms) when suppress_ms>0.
`resume_auto(target)` clears the operator lock and suppression without incrementing generation.
The stack reports the individual `locks` fields `operator`, `supervisor` and
`hotkey_pause`. The legacy `locked` field is their logical OR. Toggling the
hotkey pause increments both program and presentation generations once per
change. It preserves all other locks, suppression and arming. Only an admitted
manual program selection advances `program.manual_generation`. The sender
sees that counter as `program_manual_generation` and supplies its frozen
value as `expected_manual_generation` on a cut.
Suppression is active iff now_ms < suppress_until_ms. Lock and suppression restrict
AUTO only. Accepted MANUAL submit increments only its target generation once,
bypasses disarm/lock/suppression/fences/TTL/dedup, and does not itself clear gates.
Replay/conflict never increments generations. AUTO acceptance does not increment.

`issue_fence(ttl_ms)` requires active session and ttl_ms>0 and returns exactly:
`{boot_epoch, recognition_session_id, fence_id, target_generations, issued_at_ms,
expires_at_ms}`. target_generations contains all four targets; issued_at_ms is
server now_ms and expires_at_ms=issued_at_ms+ttl_ms. Store this record server-side.
Issuing is allowed while disarmed. A fence is reusable within its lifetime but
does not grant permission to execute or override generations. Proposal identity
must agree with the stored fence, including expected_generation for its target;
a caller cannot refresh an old fence by editing its generation. If current
generation differs, apply the ordered generation checks below first; if only
the stored fence generation differs, reject `stale_generation` as well.

## Proposal validation and receipts

`submit` takes request_id, target, source (`auto` or `manual`), action_kind,
desired_state, and for AUTO utterance_id, ttl_ms, capture_age_ms, boot_epoch,
recognition_session_id, fence_id, expected_generation. IDs are nonempty strings;
ttl_ms and capture_age_ms are signed integer milliseconds; expected_generation
is a nonnegative integer. Missing capture_age_ms/ttl_ms or malformed types are
schema errors (`invalid_proposal`) before arbitration. Missing/null strict fence
fields are arbitration failures, not schema errors. source/target are enums.
Use integer-only JSON values (no floats) for v1 desired/observed states, with
objects, arrays, strings, booleans and null also allowed.

Before arbitration, consult request_id across the boot lifetime. Identical payload
(all submitted semantic fields, structurally compared, ignoring object key order)
returns the SAME current receipt/action_id, without re-executing or refreshing any
deadline/dedup entry. Different payload returns `rejected/request_id_conflict`,
without modifying the original receipt. Receipt storage/index retention must not
permit a retained request_id to execute twice. Callers query after transport errors
instead of blindly retrying next/prev or IR.

For a new valid AUTO proposal, the first failing check wins, in this exact order:

1. `disarmed`: armed is false.
2. `target_locked`: target lock is set.
3. `manual_suppressed`: target suppression is active.
4. `missing_fence_fields`: in strict_fencing=true (mandatory in stack), any of
   boot_epoch, recognition_session_id, fence_id, expected_generation is missing/null.
5. `stale_boot_epoch`: supplied epoch differs from current epoch.
6. `stale_recognition_session`: supplied session differs from current session.
7. `unknown_fence`: ID is absent from server registry or stored identity does not
   match supplied epoch/session; otherwise `fence_expired` iff now_ms > expires_at_ms.
8. `stale_generation` if expected_generation < current, `invalid_generation` if
   expected_generation > current; then enforce the fence's target generation.
9. `expired`: ttl_ms <= 0 or capture_age_ms < 0 or capture_age_ms > ttl_ms.
   Submission requires ttl_ms>0, 0<=capture_age_ms<=ttl_ms AND
   now_ms<=fence.expires_at_ms. The last condition is already checked at step 7.
   Do NOT add time since fence issuance to capture_age_ms at submit.
10. `duplicate_utterance_action`: canonical key already exists before its deadline.

For standalone non-strict compatibility, omitted fence fields skip their respective
checks; supplied fields are still checked. Stack never uses this compatibility.
Dedup key is `(utterance_id, target, action_kind, canonical_desired_state)`.
Canonical JSON sorts object keys recursively, ignores object insertion order,
preserves array order and JSON types, with no whitespace; string values are exact
(no Unicode normalization). Dedup applies only to nonempty utterance_id on accepted
AUTO submissions. Entry lives on [accepted_at_ms, accepted_at_ms+dedup_ttl_ms).
Failure, unknown, rejection before execution, or receipt eviction never clears it.
Rejected submissions do not reserve dedup keys. Source/session/request_id are not
part of the dedup key. Vectors use ASCII keys to avoid Unicode ordering ambiguity.

Statuses on wire are lowercase: accepted, rejected, executing, completed, failed,
unknown. Success reason is the empty string. A rejected submit creates a receipt
with current target generation; an accepted receipt freezes its admission
generation and owner recognition_session_id (null for manual). Query/replay returns
that generation even if current authority generation has changed.

`mark_executing(action_id)` requires ACCEPTED and is the irreversible commitment
point for both AUTO and MANUAL. For AUTO recheck, in order: disarmed, target_locked,
manual_suppressed, stale_recognition_session, fence_expired, stale_generation,
expired. Session rotation is checked before the invalidated stored fence; retain
the admitted fence record for deadline checks. Generation must still equal the
admitted generation. Expired means elapsed now_ms-submitted_at_ms+capture_age_ms >
ttl_ms (and ttl_ms>0, capture_age_ms>=0). Equal deadlines are valid. On failure set
REJECTED and append `_before_execute` to the reason. MANUAL bypasses these AUTO
checks, including generation changes, but still requires ACCEPTED. On success set
EXECUTING, exec_deadline_ms=now_ms+exec_timeout_ms. No executor side effect may
precede this transition. Repeated mark_executing returns `invalid_action_state`
without execution. Unknown action ID returns `action_not_found`.

`report_result(action_id, reporter_session_id, outcome, reason, observed_state)`:
only the authenticated owning recognition_session_id frozen in an AUTO receipt may
report, even if a subsequent rotation has replaced the current session. Such an
old session has only this narrow in-flight reporting permission, never new work.
Wrong owner returns `forbidden_reporter` before state checks; a non-EXECUTING
receipt returns `invalid_action_state`. Both leave the receipt unchanged. Outcomes
are only completed/failed/unknown. MANUAL is completed by its trusted internal
executor, never this Recognition endpoint. Disarm/lock/rotation after commitment
does not cancel a physical command. `expire_inflight(now_ms)` changes EXECUTING
receipts with now_ms > exec_deadline_ms to UNKNOWN, reason `execution_timeout`;
at equality they remain EXECUTING. Result handling first expires timed-out work,
so a late report cannot overwrite UNKNOWN. No automatic retry follows UNKNOWN.

## Observation and query schemas

`GET /api/observations/presentation` returns:

```json
{"backend":null,"deck_id":null,"obs_seq":0,"connection_epoch":0,"page":null,"step":null,"connected":false}
```

backend is null/native/html, deck_id is null or stable backend-specific identity,
obs_seq is a nonnegative strictly increasing sequence per new observation within
a boot, connection_epoch increments on reconnect/backend/deck replacement, page
is null or one-based integer, step null or nonnegative integer, connected boolean.
Disconnected snapshots preserve last known values as historical, never as fresh
confirmation. Never substitute desired_state for observed_state. Explicit backend
selection is required; HTML loss freezes control rather than falling back to COM.

`GET /api/actions/{action_id}` returns 200 with an ActionReceipt, or 404
`{"reason":"action_not_found"}`. A receipt has action_id, request_id, boot_epoch,
recognition_session_id, target, source, action_kind, generation, status, reason,
submitted_at_ms, updated_at_ms, executing_at_ms (null until execution),
exec_deadline_ms (null until execution), observed_state (null until observed).
POST /api/proposals returns that receipt; a conflict returns 409 without replacing
the original. GET /api/actions?request_id=... supports recovery by request_id.
Result reporting is POST /api/actions/{action_id}/result. Reports with non-null
observed_state attach actual evidence to receipt and target; observations may also
arrive independently. Neither acceptance nor desired_state changes observations.
Observation updates never increment target generations.

## Shared vector execution format

`control_authority_vectors.json` is a normative data-only suite, not an A1 runtime
implementation test. A3 Python and Rust adapters must execute every step and assert
every expect field. No expressions, substitutions, sleeps, randomness or hardware.
Each scenario creates fresh state from init, now_ms=0, session=null, generations=0.
Each step has op, now_ms (absolute nondecreasing fake server time), args, expect.
Test injection supplies literal recognition_session_id on rotate, fence_id on
issue_fence and action_id on submit; production generates these server-side.
These strings are identifiers, never tokens. A submit replay's injected action_id
is a harness output allocation hint, excluded from semantic payload comparison;
the adapter must return the original receipt ID. No proposal defaults are implicit.

Operations: arm, disarm, rotate_recognition_session, issue_fence, manual_lock,
manual_override, resume_auto, submit, mark_executing, report_result,
expire_inflight, update_observed_state, get_receipt, snapshot.
Every expect includes exact status, reason, generation (ALL FOUR CURRENT target
generations), armed and recognition_session_id (CURRENT authority session).
Administrative/read success uses status=ok, reason="". Receipt operations use
receipt status/reason; optional receipt_generation asserts its frozen generation.
Operation errors use status=rejected and their error reason, without overwriting
the receipt. Optional action_id, observed_state, fence, locked and receipts fields
assert returned action ID, target observations, issued record, all target locks,
or a map of action IDs to exact status/reason, respectively. snapshot observed_state
is a four-target map; update_observed_state returns its target observation.
expire_inflight uses ok and asserts affected receipts via receipts; get_receipt
uses receipt status/reason and returns its observed_state. A null observation is
explicit. Comparisons are structural; JSON object member order is irrelevant.
No vector step implicitly authenticates HTTP; roles in this document are enforced
by transport tests in later slices. Rotation steps represent Supervisor calls.
