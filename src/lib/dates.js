// Every date from the API is a calendar date ("2026-09-23") in the student's
// own zone. new Date("2026-09-23") would read it as UTC midnight, which is the
// evening before anywhere in the US, so parse the parts instead.

export function parseDay(iso) {
  if (!iso) return null;
  const [y, m, d] = String(iso).slice(0, 10).split("-").map(Number);
  return new Date(y, m - 1, d);
}

export function formatDay(iso, { weekday = true } = {}) {
  const d = parseDay(iso);
  if (!d) return "";
  return d.toLocaleDateString("en-US", {
    ...(weekday ? { weekday: "short" } : {}), month: "short", day: "numeric",
  });
}
