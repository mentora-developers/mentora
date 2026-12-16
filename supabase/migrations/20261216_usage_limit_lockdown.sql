-- Locks down the lifetime usage limits.
--
-- check_and_increment_usage(p_user_id, p_feature, p_limit) is SECURITY
-- DEFINER and takes any user id, but anon and authenticated could execute it
-- (Postgres grants EXECUTE to PUBLIC by default), so any visitor with the
-- public key could spend, or exhaust, any student's chat and research
-- allowance through the API. Only the backend (service role) calls it
-- (app/rate_limit.py). It also had no fixed search_path. Now: the same body
-- with search_path '' and every name qualified, and EXECUTE for the service
-- role only.
--
-- usage_tracking: students read their own row (RLS "users read own usage",
-- used by src/lib/usage.js); every write is the backend's. anon and
-- authenticated held INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES and TRIGGER
-- (Supabase's default grant), kept harmless only by RLS having no write
-- policy, and TRUNCATE ignores RLS. Now: SELECT for authenticated only.
--
-- handle_new_user() (the auth.users insert trigger that makes the profile
-- row): SECURITY DEFINER with no fixed search_path, executable by anon and
-- authenticated. A trigger does not need EXECUTE to fire, so it is revoked,
-- and the search_path is fixed (its one table name is already qualified).

BEGIN;

CREATE OR REPLACE FUNCTION public.check_and_increment_usage(p_user_id uuid, p_feature text, p_limit integer)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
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

  INSERT INTO public.usage_tracking (user_id) VALUES (p_user_id) ON CONFLICT (user_id) DO NOTHING;

  SELECT CASE p_feature
    WHEN 'chat'             THEN chat_messages_used
    WHEN 'research'         THEN research_queries_used
    WHEN 'portfolio_upload' THEN portfolio_uploads_used
    WHEN 'resume_export'    THEN resume_exports_used
    ELSE 0
  END
  INTO current_count
  FROM public.usage_tracking WHERE user_id = p_user_id FOR UPDATE;

  IF current_count >= p_limit THEN
    RETURN jsonb_build_object('allowed', false, 'used', current_count, 'limit', p_limit);
  END IF;

  UPDATE public.usage_tracking SET
    chat_messages_used       = CASE WHEN p_feature = 'chat'             THEN chat_messages_used       + 1 ELSE chat_messages_used       END,
    research_queries_used    = CASE WHEN p_feature = 'research'         THEN research_queries_used    + 1 ELSE research_queries_used    END,
    portfolio_uploads_used   = CASE WHEN p_feature = 'portfolio_upload' THEN portfolio_uploads_used   + 1 ELSE portfolio_uploads_used   END,
    resume_exports_used      = CASE WHEN p_feature = 'resume_export'    THEN resume_exports_used      + 1 ELSE resume_exports_used      END,
    updated_at = now()
  WHERE user_id = p_user_id;

  RETURN jsonb_build_object('allowed', true, 'used', current_count + 1, 'limit', p_limit);
END;
$function$;

REVOKE ALL ON FUNCTION public.check_and_increment_usage(UUID, TEXT, INT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.check_and_increment_usage(UUID, TEXT, INT) TO service_role;

REVOKE ALL ON public.usage_tracking FROM anon;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON public.usage_tracking FROM authenticated;
GRANT SELECT ON public.usage_tracking TO authenticated;

ALTER FUNCTION public.handle_new_user() SET search_path = '';
REVOKE ALL ON FUNCTION public.handle_new_user() FROM PUBLIC, anon, authenticated;

NOTIFY pgrst, 'reload schema';

COMMIT;
