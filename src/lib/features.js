/**
 * Feature flags: what a student can actually reach.
 *
 * College List (colleges) is the reach/target/likely list, built for the
 * college pivot rather than carried over from the career era.
 *
 * The daily-streak home and the parked career-era pages were retired on
 * 2026-12-16 and their code removed, so they have no flags. A key missing from
 * FEATURES reads as enabled (see isEnabled), so never test for a removed one.
 *
 * See .claude/COLLEGE_PIVOT.md and .claude/COLLEGE_LIST_PLAN.md.
 */
export const FEATURES = {
  colleges:  true,
  chat:      true,
  portfolio: true,
  // The Agents page: playful specialists, one registry entry each
  // (src/lib/agents/registry.js). The first is Beaker, the outreach pelican.
  agents:    true,
};

export const isEnabled = (key) => FEATURES[key] !== false;

/**
 * Where a returning student lands after login: the Agents hub, since the
 * agents are where the work gets done.
 */
export const HOME_PATH = "/agents";

/**
 * Where a student lands the moment onboarding finishes.
 *
 * The portfolio, not chat: it is the record everything else reasons from, so
 * the first thing a student should see is their own profile taking shape, and
 * anything the interview left thin is visible and fixable right there.
 */
export const POST_ONBOARDING_PATH = "/portfolio";
