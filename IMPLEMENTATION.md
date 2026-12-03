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
> Block check-in for trainees whose `trainee_status` is "Offer Awaited". Independent of F1/F2.

| # | Step | Status | Commit |
|---|------|--------|--------|
| 1 | Add `FIELD_TRAINEE_STATUS` and `TRAINEE_STATUS_PLACED = "Offer Awaited"` to `config.py` | ⬜ Not Started | — |
| 2 | Add `trainee_status TEXT` column to `student_cache` with migration guard | ⬜ Not Started | — |
| 3 | In student sync / cache-update path, read and persist `trainee_status` | ⬜ Not Started | — |
| 4 | In `/api/verify`, before face matching, check `trainee_status`; if "Offer Awaited", return 403 with placement message | ⬜ Not Started | — |
| 5 | In gap-fill / 6am sync, exclude placed trainees from Zoho batch fetch | ⬜ Not Started | — |

**F5 Status: ⬜ Not Started**

---

## F3 · Trainer & co-trainer attendance (Face App side)
> Trainers and co-trainers can mark their own attendance via a separate mode on the same widget. Largest module — broken into 4 phases.

### Phase A — Data model
| # | Step | Status | Commit |
|---|------|--------|--------|
| 1 | Add `FIELD_TRAINER_ID`, `FIELD_TRAINER_NAME`, `FIELD_TRAINER_PHOTO`, `FIELD_CO_TRAINER_ID`, `FIELD_CO_TRAINER_NAME` to `config.py` | ⬜ Not Started | — |
| 2 | Create `trainer_cache` table: `trainer_id PK, name, batch_id, role (trainer/co-trainer), embedding BLOB, has_embedding INT, updated_at` | ⬜ Not Started | — |
| 3 | Create `trainer_checkin` table: `id, trainer_id, batch_id, checkin_time, checkout_time, checkin_lat, checkin_lng` | ⬜ Not Started | — |

### Phase B — Sync
| # | Step | Status | Commit |
|---|------|--------|--------|
| 4 | Add `get_trainers_for_batch(batch_id)` to `zoho_api.py` — fetches trainer + co-trainer from LEAP batch record | ⬜ Not Started | — |
| 5 | Add `sync_trainers()` function that runs alongside existing student sync, populating `trainer_cache` | ⬜ Not Started | — |
| 6 | Add `save_trainer_embedding()` to `attendance_queue.py`, mirroring `save_local_embedding()` | ⬜ Not Started | — |

### Phase C — Face matching & check-in
| # | Step | Status | Commit |
|---|------|--------|--------|
| 7 | Add `/api/verify-trainer` endpoint in `app.py` — same flow as `/api/verify` but matches against `trainer_cache` and writes to `trainer_checkin` | ⬜ Not Started | — |
| 8 | Respect F1/F2 distance gate for trainers too | ⬜ Not Started | — |

### Phase D — Frontend
| # | Step | Status | Commit |
|---|------|--------|--------|
| 9 | Add "Trainer" mode toggle on `static/index.html`; when selected, POST goes to `/api/verify-trainer` | ⬜ Not Started | — |
| 10 | Add trainer admin view: list of trainers per batch, enrolment status, re-enrol option | ⬜ Not Started | — |

**F3 Status: ⬜ Not Started**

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
F1 ✅ → F2 ✅ → F5 ⬜ → F3 (A→B→C→D) ⬜ → test → push to main
F7 and F6 are LEAP-only and can run in parallel
```

---

## Overall Progress
| Feature | Status |
|---------|--------|
| F1 Distance gate | ✅ Complete |
| F2 Exception flag | ✅ Complete |
| F5 Placed trainee block | ⬜ Not Started |
| F3 Trainer attendance | ⬜ Not Started |
| F7 Trainer dashboards | ⏭️ LEAP-only |
| F6 Off-site / absence | ⏭️ LEAP-only |
