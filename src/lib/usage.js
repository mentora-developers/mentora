export const LIMITS = {
  chat: 8,
  research: 2,
  portfolio_upload: 2,
  resume_export: 1,
}

export async function fetchUsage(supabase) {
  const { data } = await supabase
    .from('usage_tracking')
    .select('chat_messages_used, research_queries_used, portfolio_uploads_used, resume_exports_used')
    .maybeSingle()
  return data ?? { chat_messages_used: 0, research_queries_used: 0, portfolio_uploads_used: 0, resume_exports_used: 0 }
}
