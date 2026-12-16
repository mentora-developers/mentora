-- Drops student_memories.quest_id, the last Quest leftover
-- (20261216_retire_quest.sql cleared it and kept the column, because
-- recall_memories returned it). Nothing in the app reads or writes it.
--
-- recall_memories loses quest_id from its result. Postgres cannot change a
-- function's return type in place, so it is dropped and recreated with the
-- same body otherwise (taken from the live definition), and its grants are
-- set again: the service role only, as before. save_student_memories keeps
-- its signature and stops writing the column; an old caller that still sends
-- quest_id in a row has it ignored.

BEGIN;

DROP FUNCTION IF EXISTS public.recall_memories(uuid, extensions.vector, text, integer, double precision, integer, integer, double precision, double precision, text, timestamp with time zone);

CREATE OR REPLACE FUNCTION public.recall_memories(p_user_id uuid, p_embedding vector, p_query text, p_limit integer DEFAULT 5, p_min_similarity double precision DEFAULT 0.30, p_text_min_matches integer DEFAULT 2, p_rrf_k integer DEFAULT 60, p_recency_weight double precision DEFAULT 0.10, p_recency_days double precision DEFAULT 45, p_exclude_key text DEFAULT NULL::text, p_now timestamp with time zone DEFAULT now())
 RETURNS TABLE(id uuid, body text, context text, source text, created_at timestamp with time zone, similarity double precision, matched integer, score double precision)
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  WITH q AS (
    SELECT DISTINCT lex
    FROM unnest(tsvector_to_array(to_tsvector('english'::regconfig, coalesce(p_query, '')))) AS lex
  ),
  nq AS (
    SELECT count(*)::int AS n FROM q
  ),
  mine AS (
    SELECT m.id, m.body, m.context, m.source, m.created_at, m.lexemes,
           (1 - (m.embedding OPERATOR(extensions.<=>) p_embedding))::float8 AS similarity,
           (1 + p_recency_weight
                * exp(-greatest(0, extract(epoch FROM (p_now - m.created_at))::float8 / 86400.0)
                      / p_recency_days))::float8 AS fresh
    FROM public.student_memories m
    WHERE m.user_id = p_user_id
      AND (p_exclude_key IS NULL OR m.dedupe_key <> p_exclude_key)
  ),
  total AS (
    SELECT count(*)::float8 AS n FROM mine
  ),
  df AS (
    SELECT q.lex, count(*)::float8 AS df
    FROM q JOIN mine m ON q.lex = ANY (m.lexemes)
    GROUP BY q.lex
  ),
  hits AS (
    SELECT m.id, count(*)::int AS matched, sum(ln(1 + total.n / df.df))::float8 AS tscore
    FROM mine m
    JOIN df ON df.lex = ANY (m.lexemes)
    CROSS JOIN total
    GROUP BY m.id
  ),
  ranked AS (
    SELECT m.id, m.body, m.context, m.source, m.created_at, m.similarity,
           coalesce(h.matched, 0) AS matched,
           row_number() OVER (ORDER BY m.similarity * m.fresh DESC, m.created_at DESC, m.id) AS vrank,
           CASE WHEN h.id IS NULL THEN NULL
                ELSE row_number() OVER (ORDER BY h.tscore * m.fresh DESC NULLS LAST, m.created_at DESC, m.id)
           END AS trank
    FROM mine m
    LEFT JOIN hits h ON h.id = m.id
  )
  SELECT r.id, r.body, r.context, r.source, r.created_at, r.similarity, r.matched,
         (1.0::float8 / (p_rrf_k + r.vrank) + coalesce(1.0::float8 / (p_rrf_k + r.trank), 0))::float8 AS score
  FROM ranked r
  CROSS JOIN nq
  WHERE r.similarity >= p_min_similarity
     OR (p_text_min_matches > 0 AND r.matched > 0 AND r.matched >= least(p_text_min_matches, nq.n))
  ORDER BY score DESC, r.created_at DESC, r.id
  LIMIT greatest(1, least(coalesce(p_limit, 5), 20));
$function$;

REVOKE ALL ON FUNCTION public.recall_memories(uuid, extensions.vector, text, integer, double precision, integer, integer, double precision, double precision, text, timestamp with time zone) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.recall_memories(uuid, extensions.vector, text, integer, double precision, integer, integer, double precision, double precision, text, timestamp with time zone) TO service_role;

CREATE OR REPLACE FUNCTION public.save_student_memories(p_user_id uuid, p_rows jsonb, p_started timestamp with time zone, p_keep integer DEFAULT 1500)
 RETURNS boolean
 LANGUAGE plpgsql
 SET search_path TO ''
AS $function$
BEGIN
  PERFORM 1 FROM public.profiles
   WHERE id = p_user_id AND memory_enabled
     AND (memory_cleared_at IS NULL OR memory_cleared_at <= p_started)
   FOR SHARE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;

  INSERT INTO public.student_memories
    (user_id, body, context, source, dedupe_key, embedding, embedding_model, created_at)
  SELECT p_user_id, r ->> 'body', coalesce(r ->> 'context', ''), r ->> 'source',
         r ->> 'dedupe_key',
         (r ->> 'embedding')::extensions.vector(1536), r ->> 'embedding_model',
         coalesce((r ->> 'created_at')::timestamptz, now())
    FROM jsonb_array_elements(p_rows) AS r
  ON CONFLICT (user_id, dedupe_key) DO NOTHING;

  -- Keep the newest p_keep; the oldest go.
  DELETE FROM public.student_memories
   WHERE id IN (SELECT id FROM public.student_memories WHERE user_id = p_user_id
                 ORDER BY created_at DESC, id DESC OFFSET greatest(p_keep, 0));
  RETURN true;
END;
$function$;

ALTER TABLE public.student_memories DROP COLUMN IF EXISTS quest_id;

NOTIFY pgrst, 'reload schema';

COMMIT;
