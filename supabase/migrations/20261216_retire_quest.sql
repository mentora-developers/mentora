-- Retire Quest, and with it the parked Roadmap, Scorecard and the old
-- quest_items board. Plan: .claude/QUEST_RETIRE_PLAN.md, section 3.
--
-- APPLY ONLY AFTER the code that stops reading and writing these tables is
-- live on both Vercel and Render (the plan's "Order of operations"). Applied
-- earlier, the running backend would fail on every chat turn.
--   supabase db query --linked -f supabase/migrations/20261216_retire_quest.sql
-- (`supabase db push` does not work on this project.) Then re-run
-- supabase/tests/counselor_guard.sql and check information_schema and pg_proc.
--
-- Owner's decisions: drop now, no backup; check-in memories are deleted too.
--
-- What it does, in order:
--   1. Deletes the long-term memories that came from Quest (check-ins and
--      follow-up answers; dedupe_key 'checkin:<id>' / 'followup:<id>').
--   2. Cuts student_memories loose from quests: drops the foreign key
--      student_memories_quest_id_fkey and clears quest_id. The column stays,
--      because recall_memories() returns it and save_student_memories() writes
--      it; dropping it means rewriting both in step with the backend. The
--      source CHECK narrows to 'chat' alone (step 1 removed the rest).
--   3. Counselor: counselor_caseload(), counselor_student() and my_school()
--      lose their Quest section and the 'quest' sharing key; set_sharing goes
--      from (college_list, portfolio, quest, essays) to
--      (college_list, portfolio, essays). Everything else is unchanged.
--   4. Drops columns on tables that stay (their indexes, foreign keys and
--      column grants go with them):
--        outreach_contacts.quest_task_id, outreach_finds.quest_task_id,
--        finder_searches.quest_task_id, essays.quest_task_id,
--        interview_mocks.quest_task_id, chat_sessions.quest_id,
--        chat_sessions.roadmap_node_id, school_links.share_quest,
--        usage_tracking.quest_generations_used
--   5. check_and_increment_usage() keeps chat, research, portfolio_upload and
--      resume_export and the dev-email bypass; quest_gen, axis_boost,
--      roadmap_gen, phase_gen, node_expand and roadmap_reeval are gone (an
--      unknown feature counts as 0 used, as before). The refund is Python
--      (app/rate_limit.py refund_usage), so there is no SQL refund to change.
--   6. Drops the functions:
--        quest_complete_task, quest_answer_followup, quest_bump_usage,
--        quest_refund_usage (Quest); award_axis_points, revert_axis_points
--        (Scorecard, they write score_events). No roadmap_* function exists.
--   7. Drops the tables:
--        quest_nudges, quest_notes, quest_checkins, quest_tasks,
--        quest_milestones, quest_stats, quest_usage, quests,
--        quest_items, roadmap_tasks, roadmap_nodes, roadmaps, score_events
--      without CASCADE, so anything unexpected that still depends on them
--      stops the migration instead of being dropped with them.
--   8. Drops the pre-pivot leftovers on tables that stay:
--        profiles: quest_hours_per_week, quest_task_style, quest_difficulty,
--          quest_suggestions, quest_suggestions_at, quest_suggestions_key,
--          roadmap_hours_per_week, roadmap_task_style, roadmap_difficulty,
--          pre_roadmap_career, pre_roadmap_certainty, axis_scores,
--          scorecard_intro_seen
--        usage_tracking: quest_generations_used (step 4), axis_boosts_used,
--          roadmap_generations_used, phase_generations_used,
--          node_expansions_used, roadmap_reevals_used
--      Their CHECK constraints and defaults go with them. Before this
--      migration, the only functions that named them were
--      award_axis_points / revert_axis_points (dropped in step 6) and the old
--      check_and_increment_usage (replaced in step 5); no view, index or
--      policy uses them, and no code in src/, langgraph-service/ or the Edge
--      Functions reads them.
--
-- Checked against production on 2026-12-16 before writing: every foreign key
-- into these tables from a table that stays is removed in steps 2 and 4; no
-- view, trigger, publication, pg_cron job or policy on a kept table refers to
-- them; no function takes or returns their row types.
--
-- One transaction: it all lands or none of it does.

BEGIN;

-- Fail fast rather than queue behind a long query while holding locks that
-- would block every request behind us.
SET LOCAL lock_timeout = '5s';


-- ── 1. Quest's memories ──────────────────────────────────────────────────────
DELETE FROM public.student_memories
 WHERE dedupe_key LIKE 'checkin:%'
    OR dedupe_key LIKE 'followup:%'
    OR source IN ('checkin', 'followup');


-- ── 2. student_memories no longer points at quests ───────────────────────────
ALTER TABLE public.student_memories DROP CONSTRAINT IF EXISTS student_memories_quest_id_fkey;
UPDATE public.student_memories SET quest_id = NULL WHERE quest_id IS NOT NULL;

-- Only chat lines are kept now.
ALTER TABLE public.student_memories DROP CONSTRAINT IF EXISTS student_memories_source_check;
ALTER TABLE public.student_memories
  ADD CONSTRAINT student_memories_source_check CHECK (source IN ('chat'));


-- ── 3. Counselor: the same functions, without Quest ──────────────────────────

CREATE OR REPLACE FUNCTION public.counselor_caseload()
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_uid    UUID := auth.uid();
  v_school UUID;
  v_out    JSONB;
BEGIN
  IF v_uid IS NULL THEN
    RAISE EXCEPTION 'not_signed_in' USING ERRCODE = 'P0001';
  END IF;
  SELECT c.school_id INTO v_school FROM public.counselors c WHERE c.user_id = v_uid;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'not_counselor' USING ERRCODE = 'P0001';
  END IF;

  SELECT coalesce(jsonb_agg(t.entry ORDER BY t.sort_name, t.student_id), '[]'::jsonb)
    INTO v_out
    FROM (
      SELECT l.student_id,
             lower(coalesce(nullif(btrim(p.full_name), ''), 'Student')) AS sort_name,
             jsonb_build_object(
               'student_id', l.student_id,
               'name', coalesce(nullif(btrim(p.full_name), ''), 'Student'),
               'grade', p.grade_level,
               'graduation_year', p.graduation_year,
               'linked_at', l.linked_at,
               'is_demo', coalesce(p.is_demo, false),
               'sharing', jsonb_build_object(
                 'college_list', l.share_college_list,
                 'portfolio', l.share_portfolio,
                 'essays', l.share_essays),

               'college_list', CASE WHEN l.share_college_list THEN (
                 SELECT jsonb_build_object(
                          'reach',  count(*) FILTER (WHERE i.category = 'reach'),
                          'target', count(*) FILTER (WHERE i.category = 'target'),
                          'likely', count(*) FILTER (WHERE i.category = 'likely'),
                          'total',  count(*))
                   FROM public.college_list_items i
                  WHERE i.user_id = l.student_id) END,

               'portfolio', CASE WHEN l.share_portfolio THEN jsonb_build_object(
                 'activities', (SELECT count(*) FROM public.student_activities a WHERE a.user_id = l.student_id),
                 'awards',     (SELECT count(*) FROM public.student_awards w WHERE w.user_id = l.student_id),
                 'courses',    (SELECT count(*) FROM public.student_courses k WHERE k.user_id = l.student_id),
                 'has_gpa',    coalesce(p.gpa_unweighted IS NOT NULL OR p.gpa_weighted IS NOT NULL, false)) END,

               -- How far along, and nothing else: no title, school, prompt or text.
               'essays', CASE WHEN l.share_essays THEN jsonb_build_object(
                 'personal_statement', (
                   SELECT jsonb_build_object('status', e.status, 'word_count', e.word_count)
                     FROM public.essays e
                    WHERE e.user_id = l.student_id AND e.kind = 'personal_statement'
                    ORDER BY e.updated_at DESC, e.id DESC
                    LIMIT 1),
                 'supplements', (
                   SELECT count(*) FROM public.essays e
                    WHERE e.user_id = l.student_id AND e.kind = 'supplement'),
                 'supplements_done', (
                   SELECT count(*) FROM public.essays e
                    WHERE e.user_id = l.student_id AND e.kind = 'supplement' AND e.status = 'done')) END,

               'pending_requests', (
                 SELECT count(*) FROM public.meeting_requests r
                  WHERE r.student_id = l.student_id AND r.school_id = l.school_id AND r.status = 'pending'),
               'next_meeting_at', (
                 SELECT min(r.meeting_at) FROM public.meeting_requests r
                  WHERE r.student_id = l.student_id AND r.school_id = l.school_id
                    AND r.status = 'confirmed' AND r.meeting_at >= now())
             ) AS entry
        FROM public.school_links l
        LEFT JOIN public.profiles p ON p.id = l.student_id
       WHERE l.school_id = v_school
    ) t;

  RETURN v_out;
END;
$function$;


CREATE OR REPLACE FUNCTION public.counselor_student(p_student uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_uid        UUID := auth.uid();
  v_school     UUID;
  v_link       public.school_links%ROWTYPE;
  v_student    JSONB;
  v_portfolio  JSONB;
  v_college    JSONB;
  v_essays     JSONB;
  v_requests   JSONB;
BEGIN
  IF v_uid IS NULL THEN
    RAISE EXCEPTION 'not_signed_in' USING ERRCODE = 'P0001';
  END IF;
  SELECT c.school_id INTO v_school FROM public.counselors c WHERE c.user_id = v_uid;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'not_counselor' USING ERRCODE = 'P0001';
  END IF;

  SELECT l.* INTO v_link
    FROM public.school_links l
   WHERE l.student_id = p_student AND l.school_id = v_school;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'not_linked' USING ERRCODE = 'P0001';
  END IF;

  -- Always shared once linked: name, grade, graduation year.
  SELECT jsonb_build_object(
           'id', v_link.student_id,
           'name', coalesce(nullif(btrim(p.full_name), ''), 'Student'),
           'grade', p.grade_level,
           'graduation_year', p.graduation_year,
           'linked_at', v_link.linked_at)
    INTO v_student
    FROM (SELECT 1) one
    LEFT JOIN public.profiles p ON p.id = v_link.student_id;

  IF v_link.share_portfolio THEN
    SELECT jsonb_build_object(
             'gpa_unweighted', p.gpa_unweighted,
             'gpa_weighted', p.gpa_weighted,
             'gpa_scale', p.gpa_scale,
             'majors', CASE WHEN jsonb_typeof(p.candidate_majors) = 'array' THEN p.candidate_majors
                            ELSE '[]'::jsonb END,
             'test_scores', coalesce((
               SELECT jsonb_agg(jsonb_build_object(
                        'test_type', t.test_type, 'score', t.score, 'subject', t.subject, 'test_date', t.test_date)
                        ORDER BY t.test_type, t.subject NULLS FIRST, t.test_date DESC NULLS LAST, t.attempt DESC, t.id)
                 FROM public.student_test_scores t WHERE t.user_id = v_link.student_id), '[]'::jsonb),
             'courses', coalesce((
               SELECT jsonb_agg(jsonb_build_object(
                        'name', k.name, 'level', k.level, 'grade_level', k.grade_level, 'planned', k.planned)
                        ORDER BY k.order_index, k.created_at, k.id)
                 FROM public.student_courses k WHERE k.user_id = v_link.student_id), '[]'::jsonb),
             'activities', coalesce((
               SELECT jsonb_agg(jsonb_build_object(
                        'title', a.title, 'position', a.position, 'organization', a.organization,
                        'category', a.category, 'description', a.description, 'grade_levels', a.grade_levels,
                        'hours_per_week', a.hours_per_week, 'weeks_per_year', a.weeks_per_year)
                        ORDER BY a.order_index, a.created_at, a.id)
                 FROM public.student_activities a WHERE a.user_id = v_link.student_id), '[]'::jsonb),
             'awards', coalesce((
               SELECT jsonb_agg(jsonb_build_object(
                        'title', w.title, 'level', w.level, 'grade_level', w.grade_level, 'year', w.year,
                        'description', w.description)
                        ORDER BY w.order_index, w.created_at, w.id)
                 FROM public.student_awards w WHERE w.user_id = v_link.student_id), '[]'::jsonb))
      INTO v_portfolio
      FROM (SELECT 1) one
      LEFT JOIN public.profiles p ON p.id = v_link.student_id;
  END IF;

  IF v_link.share_college_list THEN
    SELECT jsonb_build_object('schools', coalesce(jsonb_agg(jsonb_build_object(
             'name', i.name, 'city', i.city, 'state', i.state, 'category', i.category,
             'category_source', i.category_source, 'admission_rate', i.admission_rate, 'net_price', i.net_price)
             ORDER BY CASE i.category WHEN 'reach' THEN 1 WHEN 'target' THEN 2 ELSE 3 END, lower(i.name), i.id),
           '[]'::jsonb))
      INTO v_college
      FROM public.college_list_items i
     WHERE i.user_id = v_link.student_id;
  END IF;

  IF v_link.share_essays THEN
    -- Five facts an essay: no title, school, prompt or text is selected at all.
    SELECT jsonb_build_object('essays', coalesce(jsonb_agg(jsonb_build_object(
             'kind', e.kind, 'status', e.status, 'word_count', e.word_count, 'word_limit', e.word_limit,
             'updated_at', e.updated_at)
             ORDER BY CASE e.kind WHEN 'personal_statement' THEN 1 ELSE 2 END, e.updated_at DESC, e.id),
           '[]'::jsonb))
      INTO v_essays
      FROM public.essays e
     WHERE e.user_id = v_link.student_id;
  END IF;

  -- What the student sent this counselor's school, whatever the switches say.
  SELECT coalesce(jsonb_agg(x.entry ORDER BY x.created_at DESC, x.id), '[]'::jsonb)
    INTO v_requests
    FROM (
      SELECT r.id, r.created_at,
             jsonb_build_object(
               'id', r.id, 'message', r.message, 'times', r.times, 'status', r.status,
               'meeting_at', r.meeting_at, 'counselor_note', r.counselor_note, 'created_at', r.created_at) AS entry
        FROM public.meeting_requests r
       WHERE r.student_id = v_link.student_id AND r.school_id = v_school
       ORDER BY r.created_at DESC, r.id
       LIMIT 20
    ) x;

  RETURN jsonb_build_object(
    'student', v_student,
    'sharing', jsonb_build_object(
      'college_list', v_link.share_college_list,
      'portfolio', v_link.share_portfolio,
      'essays', v_link.share_essays),
    'portfolio', v_portfolio,
    'college_list', v_college,
    'essays', v_essays,
    'requests', v_requests);
END;
$function$;


CREATE OR REPLACE FUNCTION public.my_school()
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_uid  UUID := auth.uid();
  v_link public.school_links%ROWTYPE;
BEGIN
  IF v_uid IS NULL THEN
    RAISE EXCEPTION 'not_signed_in' USING ERRCODE = 'P0001';
  END IF;

  SELECT l.* INTO v_link FROM public.school_links l WHERE l.student_id = v_uid;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;

  RETURN jsonb_build_object(
    'school', jsonb_build_object(
      'name', (SELECT s.name FROM public.schools s WHERE s.id = v_link.school_id)),
    'counselors', coalesce((
      SELECT jsonb_agg(c.display_name ORDER BY c.created_at, c.user_id)
        FROM public.counselors c WHERE c.school_id = v_link.school_id), '[]'::jsonb),
    'linked_at', v_link.linked_at,
    'sharing', jsonb_build_object(
      'college_list', v_link.share_college_list,
      'portfolio', v_link.share_portfolio,
      'essays', v_link.share_essays),
    'requests', coalesce((
      SELECT jsonb_agg(x.entry ORDER BY x.created_at DESC, x.id)
        FROM (
          SELECT r.id, r.created_at,
                 jsonb_build_object(
                   'id', r.id, 'message', r.message, 'times', r.times, 'status', r.status,
                   'meeting_at', r.meeting_at, 'counselor_note', r.counselor_note,
                   'created_at', r.created_at) AS entry
            FROM public.meeting_requests r
           WHERE r.student_id = v_uid AND r.school_id = v_link.school_id
           ORDER BY r.created_at DESC, r.id
           LIMIT 10
        ) x), '[]'::jsonb));
END;
$function$;


-- set_sharing loses its quest argument. A new signature is a new function, so
-- the old one is dropped (not left callable) and the grants are set again.
DROP FUNCTION IF EXISTS public.set_sharing(BOOLEAN, BOOLEAN, BOOLEAN, BOOLEAN);

CREATE OR REPLACE FUNCTION public.set_sharing(p_college_list boolean, p_portfolio boolean, p_essays boolean)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_uid UUID := auth.uid();
BEGIN
  IF v_uid IS NULL THEN
    RAISE EXCEPTION 'not_signed_in' USING ERRCODE = 'P0001';
  END IF;

  UPDATE public.school_links l
     SET share_college_list = coalesce(p_college_list, false),
         share_portfolio    = coalesce(p_portfolio, false),
         share_essays       = coalesce(p_essays, false)
   WHERE l.student_id = v_uid;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'not_linked' USING ERRCODE = 'P0001';
  END IF;

  RETURN public.my_school();
END;
$function$;

REVOKE ALL ON FUNCTION public.set_sharing(BOOLEAN, BOOLEAN, BOOLEAN) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.set_sharing(BOOLEAN, BOOLEAN, BOOLEAN) TO authenticated, service_role;


-- ── 4. Columns on tables that stay ───────────────────────────────────────────
-- Each drop takes its index (*_quest_task_idx, chat_sessions_quest_idx), its
-- foreign key and its column grants with it.
ALTER TABLE public.outreach_contacts DROP COLUMN IF EXISTS quest_task_id;
ALTER TABLE public.outreach_finds    DROP COLUMN IF EXISTS quest_task_id;
ALTER TABLE public.finder_searches   DROP COLUMN IF EXISTS quest_task_id;
ALTER TABLE public.essays            DROP COLUMN IF EXISTS quest_task_id;
ALTER TABLE public.interview_mocks   DROP COLUMN IF EXISTS quest_task_id;
ALTER TABLE public.chat_sessions     DROP COLUMN IF EXISTS quest_id,
                                     DROP COLUMN IF EXISTS roadmap_node_id;
ALTER TABLE public.school_links      DROP COLUMN IF EXISTS share_quest;
ALTER TABLE public.usage_tracking    DROP COLUMN IF EXISTS quest_generations_used;


-- ── 5. Lifetime limits: chat, research, portfolio upload, resume export ──────
-- Same body as before with the retired features' lines taken out. Grants are
-- kept by CREATE OR REPLACE.
CREATE OR REPLACE FUNCTION public.check_and_increment_usage(p_user_id uuid, p_feature text, p_limit integer)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
AS $function$
DECLARE
  current_count INT;
  user_email    TEXT;
  dev_emails    TEXT[] := ARRAY['app.mentora.ai@gmail.com', 'kwu.1600@gmail.com'];
BEGIN
  SELECT email INTO user_email FROM auth.users WHERE id = p_user_id;
  IF user_email = ANY(dev_emails) THEN
    RETURN jsonb_build_object('allowed', true, 'used', 0, 'limit', p_limit);
  END IF;

  INSERT INTO usage_tracking (user_id) VALUES (p_user_id) ON CONFLICT (user_id) DO NOTHING;

  SELECT CASE p_feature
    WHEN 'chat'             THEN chat_messages_used
    WHEN 'research'         THEN research_queries_used
    WHEN 'portfolio_upload' THEN portfolio_uploads_used
    WHEN 'resume_export'    THEN resume_exports_used
    ELSE 0
  END
  INTO current_count
  FROM usage_tracking WHERE user_id = p_user_id FOR UPDATE;

  IF current_count >= p_limit THEN
    RETURN jsonb_build_object('allowed', false, 'used', current_count, 'limit', p_limit);
  END IF;

  UPDATE usage_tracking SET
    chat_messages_used       = CASE WHEN p_feature = 'chat'             THEN chat_messages_used       + 1 ELSE chat_messages_used       END,
    research_queries_used    = CASE WHEN p_feature = 'research'         THEN research_queries_used    + 1 ELSE research_queries_used    END,
    portfolio_uploads_used   = CASE WHEN p_feature = 'portfolio_upload' THEN portfolio_uploads_used   + 1 ELSE portfolio_uploads_used   END,
    resume_exports_used      = CASE WHEN p_feature = 'resume_export'    THEN resume_exports_used      + 1 ELSE resume_exports_used      END,
    updated_at = now()
  WHERE user_id = p_user_id;

  RETURN jsonb_build_object('allowed', true, 'used', current_count + 1, 'limit', p_limit);
END;
$function$;


-- ── 6. Functions ─────────────────────────────────────────────────────────────
DROP FUNCTION IF EXISTS public.quest_complete_task(UUID, UUID, TEXT, BOOLEAN, DATE, BOOLEAN, BOOLEAN, INT, INT, INT);
DROP FUNCTION IF EXISTS public.quest_answer_followup(UUID, UUID, TEXT, INT);
DROP FUNCTION IF EXISTS public.quest_bump_usage(UUID, TEXT, TEXT, INT);
DROP FUNCTION IF EXISTS public.quest_refund_usage(UUID, TEXT, TEXT);
DROP FUNCTION IF EXISTS public.award_axis_points(UUID, TEXT, NUMERIC, TEXT, TEXT);
DROP FUNCTION IF EXISTS public.revert_axis_points(UUID, TEXT, NUMERIC, TEXT);


-- ── 7. Tables ────────────────────────────────────────────────────────────────
-- One statement per group, so foreign keys inside a group (and the
-- quest_items <-> roadmap_nodes cycle) need no CASCADE. Their policies,
-- indexes and triggers go with them.
DROP TABLE IF EXISTS
  public.quest_nudges,
  public.quest_notes,
  public.quest_checkins,
  public.quest_tasks,
  public.quest_milestones,
  public.quest_stats,
  public.quest_usage,
  public.quests;

DROP TABLE IF EXISTS
  public.roadmap_tasks,
  public.roadmap_nodes,
  public.roadmaps,
  public.quest_items,
  public.score_events;


-- ── 8. Pre-pivot leftovers on tables that stay ───────────────────────────────
ALTER TABLE public.profiles
  DROP COLUMN IF EXISTS quest_hours_per_week,
  DROP COLUMN IF EXISTS quest_task_style,
  DROP COLUMN IF EXISTS quest_difficulty,
  DROP COLUMN IF EXISTS quest_suggestions,
  DROP COLUMN IF EXISTS quest_suggestions_at,
  DROP COLUMN IF EXISTS quest_suggestions_key,
  DROP COLUMN IF EXISTS roadmap_hours_per_week,
  DROP COLUMN IF EXISTS roadmap_task_style,
  DROP COLUMN IF EXISTS roadmap_difficulty,
  DROP COLUMN IF EXISTS pre_roadmap_career,
  DROP COLUMN IF EXISTS pre_roadmap_certainty,
  DROP COLUMN IF EXISTS axis_scores,
  DROP COLUMN IF EXISTS scorecard_intro_seen;

ALTER TABLE public.usage_tracking
  DROP COLUMN IF EXISTS axis_boosts_used,
  DROP COLUMN IF EXISTS roadmap_generations_used,
  DROP COLUMN IF EXISTS phase_generations_used,
  DROP COLUMN IF EXISTS node_expansions_used,
  DROP COLUMN IF EXISTS roadmap_reevals_used;


-- PostgREST picks up the new set_sharing and forgets the dropped tables.
NOTIFY pgrst, 'reload schema';

COMMIT;
