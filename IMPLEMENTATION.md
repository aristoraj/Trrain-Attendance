# Feature Implementation Tracker
**Branch:** `develop` → merge to `main` only when all features are complete

---

## Status Legend
- ✅ Done
- 🔄 In Progress
- ⬜ Not Started
- ⏭️ Skipped / LEAP-only (no code changes in this repo)

---

## F1 · Distance-based check-in restriction
> Block check-in if the trainee's device GPS is more than `CHECKIN_MAX_DISTANCE_M` metres from their centre. Fail open (allow) if coords are unavailable.

| # | Step | Status | Commit |
|---|------|--------|--------|
| 1 | Add `FIELD_CENTRE_LATITUDE` / `FIELD_CENTRE_LONGITUDE` to `config.py` | ✅ Done | `5629f40` |
| 2 | Add `lat REAL`, `lng REAL` columns to `centre_meta` with migration guard | ✅ Done | `6216b66` |
| 3 | Extend `upsert_centre_meta()` to accept and persist `lat`, `lng` | ✅ Done | `6216b66` |
| 4 | Read GPS in `get_user_centers()` and pass to `upsert_centre_meta()` | ✅ Done | `6216b66` |
| 5 | Add `haversine_metres()` pure-Python helper to `attendance_queue.py` | ✅ Done | `6216b66` |
| 6 | In `/api/verify`: run haversine after face match; block at `CHECKIN_MAX_DISTANCE_M`; fail open if centre coords missing | ✅ Done | `712208f` |
| 7 | Frontend (`static/index.html`): request geolocation on load; pass coords in every verify POST; show friendly error message | ✅ Done | — |
| — | Ensure `centre_id` is populated on all `student_cache` write paths | ✅ Done | `712208f` |
| — | 2am safety nets: backfill empty `centre_id` from Zoho + backfill missing GPS | ✅ Done | `712208f` |
| — | Simplify GPS gate error message (hide distance/limit from trainee) | ✅ Done | `712208f` |
| — | QA: fix PostgreSQL startup crash on invalid meta_json JSON | ✅ Done | `82b290c` |
| — | QA: fix GPS silently dropped when zone lookup fails | ✅ Done | `82b290c` |
| — | QA: fix env fallthrough on non-404 errors in `sync_centres_meta` | ✅ Done | `3ff67a0` |

**F1 Status: ✅ Complete**

---

## F2 · Temporary location override (exception flag)
> If a batch has an exception flag set in Zoho, skip the F1 distance check for all trainees in that batch.
> **Depends on F1 being complete first.**

| # | Step | Status | Commit |
|---|------|--------|--------|
| 1 | Add `FIELD_BATCH_EXCEPTION_FLAG` to `config.py` | ✅ Done | `1472509` |
| 2 | Add `exception_flag INTEGER DEFAULT 0` column to `batch_status` table with migration guard | ✅ Done | `1472509` |
| 3 | In `get_ongoing_batch_ids()`, read `FIELD_BATCH_EXCEPTION_FLAG` and store alongside each batch record (both main + fallback loops) | ✅ Done | `1472509` |
| 4 | In `save_batch_statuses()`, persist the flag into the `batch_status` row | ✅ Done | `1472509` |
| 5 | Add `get_exception_flag_for_student()` DB helper in `attendance_queue.py` | ✅ Done | `1472509` |
| 6 | In `/api/verify`, before haversine check, call `get_exception_flag_for_student()`; if True, skip F1 and log bypass | ✅ Done | `1472509` |

**F2 Status: ✅ Complete**

---

## F5 · Exclude placed trainees ("Offer Awaited")
> Block check-in for trainees whose status changes to "Offer Awaited".

| # | Step | Status | Commit |
|---|------|--------|--------|
| — | Zoho Creator webhook (same flow as dropout webhook) removes trainee from `student_cache` on status change — face match fails naturally, no code change needed in this repo | ✅ Done | Zoho Creator |

**F5 Status: ✅ Complete (handled via Zoho Creator webhook)**

---

## F3 · Trainer & co-trainer attendance (Face App side)
> Trainers and co-trainers can mark their own attendance via a separate mode on the same widget. Largest module — broken into 4 phases.

### Phase A — Data model
| # | Step | Status | Commit |
|---|------|--------|--------|
| 1 | 8 trainer constants added to `config.py` (env vars for form/report names, field names) | ✅ Done | pending |
| 2 | `trainer_cache` table: PK(trainer_id, batch_id), embedding BLOB, has_embedding, role, scope_key, centre_id | ✅ Done | pending |
| 3 | `trainer_checkin` table: UNIQUE(trainer_id, batch_id, attendance_date), checkin/checkout lat/lng/dist, zoho_record_id | ✅ Done | pending |

### Phase B — Sync
| # | Step | Status | Commit |
|---|------|--------|--------|
| 4 | `_parse_trainer_lookup()` in `zoho_api.py` — handles single dict or list from Zoho multi-select fields | ✅ Done | pending |
| 5 | `batch_info_out` extended with trainers/co_trainer_1/co_trainer_2 in both loops of `get_ongoing_batch_ids()` | ✅ Done | pending |
| 6 | `sync_trainers_for_scope()` — upserts all 3 trainer slots; optionally downloads & encodes photos | ✅ Done | pending |
| 7 | 12 DB helpers in `attendance_queue.py`: upsert, save embedding, load, get batches, checkin/checkout CRUD | ✅ Done | pending |
| 8 | `_trainer_scope_caches` dict + `_restore_trainer_caches_from_db()` wired to staggered startup in `app.py` | ✅ Done | pending |
| 9 | 2am `_run_batch_sync_inner()` calls `sync_trainers_for_scope` with `encode=False` to refresh metadata | ✅ Done | pending |
| 10 | 6 Zoho API helpers: `download_trainer_photo`, `post_trainer_attendance`, `patch_trainer_attendance`, `get_trainer_attendance_today`, `upload_trainer_checkin_photo` | ✅ Done | pending |

### Phase C — Backend endpoints
| # | Step | Status | Commit |
|---|------|--------|--------|
| 11 | `POST /api/verify-trainer` — face match, F1 GPS gate, single-batch or multi-batch response | ✅ Done | pending |
| 12 | `POST /api/record-trainer-checkin` — log to trainer_checkin, upload live-capture JPEG | ✅ Done | pending |
| 13 | `POST /api/admin/sync-trainers` — admin button: fetch all batches, encode missing photos, reload in-memory cache | ✅ Done | pending |

### Phase D — Frontend
| # | Step | Status | Commit |
|---|------|--------|--------|
| 14 | "Trainer" mode toggle on `static/index.html` — switches camera flow to trainer endpoints | 🔄 In Progress | — |
| 15 | Batch selection dropdown (shown when trainer assigned to >1 batch) | ⬜ Not Started | — |
| 16 | Trainer admin panel: "Sync Trainers" button calling `/api/admin/sync-trainers` | ⬜ Not Started | — |

**F3 Status: 🔄 In Progress (Phases A/B/C ✅ — Phase D remaining)**

---

## F7 · Trainer data in attendance dashboards
> LEAP / Zoho Creator only — no changes to this codebase.
> Requires F3 data flowing into Zoho records first.

| Step | Status |
|------|--------|
| Add Avg Trainer Attendance % column to Batchwise Attendance report in LEAP | ⏭️ LEAP-only |
| Pin trainer rows at top of Latest Trainee Attendance view | ⏭️ LEAP-only |

**F7 Status: ⏭️ LEAP-only — scope separately**

---

## F6 · Off-site attendance, absence flags & email reminders
> LEAP / Zoho Creator only — no changes to this codebase.

| Step | Status |
|------|--------|
| Off-site attendance form | ⏭️ LEAP-only |
| Absence colour flags | ⏭️ LEAP-only |
| Day-5 / day-10 email workflow | ⏭️ LEAP-only |

**F6 Status: ⏭️ LEAP-only — scope separately**

---

## Build Order
```
F1 ✅ → F2 ✅ → F5 ✅ → F3 (A✅→B✅→C✅→D🔄) → test → push to main
F7 and F6 are LEAP-only and can run in parallel
```

---

## Overall Progress
| Feature | Status |
|---------|--------|
| F1 Distance gate | ✅ Complete |
| F2 Exception flag | ✅ Complete |
| F5 Placed trainee block | ✅ Complete (Zoho webhook) |
| F3 Trainer attendance | 🔄 In Progress (Phase D — frontend remaining) |
| F7 Trainer dashboards | ⏭️ LEAP-only |
| F6 Off-site / absence | ⏭️ LEAP-only |
