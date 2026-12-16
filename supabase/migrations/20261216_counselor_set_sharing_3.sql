-- Retiring Quest, step 0 (applied before the code ships).
--
-- The new frontend calls set_sharing with three switches (college list,
-- portfolio, essays); the old one sends a fourth, p_quest. PostgREST picks a
-- function by its argument names, so this adds the three-argument version
-- beside the old one: old and new browser tabs both work through the deploy.
-- 20261216_retire_quest.sql then drops the four-argument version along with
-- share_quest. Until then, the three-argument call leaves share_quest as it is.
--
-- Additive only, and safe to run twice.

BEGIN;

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

NOTIFY pgrst, 'reload schema';

COMMIT;
