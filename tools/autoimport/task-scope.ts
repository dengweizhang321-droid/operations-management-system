/** What one claimed task is responsible for (the `scope` field of the backend's
 * claim, backend/workflow/autoimport.py):
 * - `daily`: the day's own task. Only yesterday decides whether a daily source
 *   is complete; older missing days are reported, not fetched.
 * - `history`: the separate backfill task that fills those older days.
 * A claim without the field (an older backend) is a daily task. */
export const autoimportTaskScopeHeader = "x-teruisi-autoimport-scope";
export type AutoimportTaskScope = "daily" | "history";

export function parseAutoimportTaskScope(value: unknown): AutoimportTaskScope | null {
  if (value === undefined) return "daily";
  return value === "daily" || value === "history" ? value : null;
}
