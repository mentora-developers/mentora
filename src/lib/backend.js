const BASE = import.meta.env.VITE_LANGGRAPH_CHAT_URL;

/** Wake the backend. It sleeps when idle and takes a while to boot, so this is
 *  fired as the app loads: the boot then overlaps with the student signing in
 *  instead of starting when their first request is made. */
export function warmBackend() {
  if (!BASE) return;
  fetch(`${BASE}/health`, { mode: "no-cors" }).catch(() => {});
}
