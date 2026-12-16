-- Drops the "living profile" (20260610_living_profile.sql): a background
-- re-synthesis of the student, refreshed once profiles.living_events_since_sync
-- passed a threshold. Only award_axis_points ever raised that counter, and it
-- went with Scorecard in 20261216_retire_quest.sql, so the refresh could never
-- fire again. Nothing read living_profile; no student has one stored, and no
-- function, view or policy refers to these columns (checked 2026-12-16).
--
-- Apply after the backend without app/nodes/memory/ is live.

BEGIN;

ALTER TABLE public.profiles
  DROP COLUMN IF EXISTS living_profile,
  DROP COLUMN IF EXISTS living_synced_at,
  DROP COLUMN IF EXISTS living_events_since_sync;

NOTIFY pgrst, 'reload schema';

COMMIT;
