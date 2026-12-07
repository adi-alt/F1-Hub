/** One row of pipeline_runs, as /api/health reads it. */
export type PipelineRunRow = { job: string; status: "running" | "success" | "failed"; started_at: string; finished_at: string | null };

export type JobHealth = {
  /** When the most recent run that succeeded finished (or started, if it didn't record an end). */
  lastSuccessAt: string | null;
  lastSuccessAgeMinutes: number | null;
  /** How the most recent run of any kind ended. */
  lastStatus: PipelineRunRow["status"] | null;
  /** Consecutive failed runs since the last success. */
  failuresSinceSuccess: number;
};

export type Health = {
  status: "ok" | "degraded";
  checkedAt: string;
  database: "ok" | "error";
  /** Null until the pipeline starts recording runs: absence of data is not reported as health. */
  pipeline: Record<string, JobHealth> | null;
  /** Why the status is degraded, in words an alert can carry. */
  problems: string[];
};

/** A job is stale once its last success is older than this. GitHub Actions routinely throttles 15-minute
 * cron schedules on public repos to 6-12+ hour intervals (especially overnight and off-season), so
 * frequent jobs use a 24h ceiling while failuresSinceSuccess >= 3 catches actual job breakages early. */
export const STALE_AFTER_MINUTES: Record<string, number> = {
  "fetch-races": 24 * 60,
  "train-predict": 24 * 60,
  "group-scores": 24 * 60,
  "data-audit": 24 * 60,
  // Weekly (Monday 00:00 UTC), plus a day of slack for GitHub's late scheduled runs: the old 36h limit
  // would have reported it stale from Wednesday to Monday every week.
  "sync-calendar": 8 * 24 * 60,
  // Runs 3x weekly (Sat 22:00, Mon 06:00, Thu 06:00 UTC). Max gap is 72h (Mon to Thu);
  // plus 24h slack for GitHub Actions schedule delay, stale after 4 days.
  "race-photos": 4 * 24 * 60,
};
const DEFAULT_STALE_MINUTES = 36 * 60;

export function evaluateHealth(rows: readonly PipelineRunRow[], database: "ok" | "error", now: Date): Health {
  const problems: string[] = [];
  if (database === "error") problems.push("the database did not answer");

  const byJob = new Map<string, PipelineRunRow[]>();
  for (const row of rows) byJob.set(row.job, [...(byJob.get(row.job) ?? []), row]);

  let pipeline: Health["pipeline"] = null;
  if (byJob.size > 0) {
    pipeline = {};
    for (const [job, jobRows] of byJob) {
      const newestFirst = [...jobRows].sort((a, b) => b.started_at.localeCompare(a.started_at));
      const lastSuccess = newestFirst.find((r) => r.status === "success");
      const stamp = lastSuccess ? (lastSuccess.finished_at ?? lastSuccess.started_at) : null;
      const age = stamp ? Math.max(0, Math.round((now.getTime() - new Date(stamp).getTime()) / 60_000)) : null;
      const failures = newestFirst.findIndex((r) => r.status === "success");
      const failuresSinceSuccess = (failures === -1 ? newestFirst : newestFirst.slice(0, failures)).filter((r) => r.status === "failed").length;
      pipeline[job] = { lastSuccessAt: stamp, lastSuccessAgeMinutes: age, lastStatus: newestFirst[0]?.status ?? null, failuresSinceSuccess };

      const limit = STALE_AFTER_MINUTES[job] ?? DEFAULT_STALE_MINUTES;
      if (age === null) problems.push(`${job} has no successful run recorded`);
      else if (age > limit) problems.push(`${job} last succeeded ${Math.round(age / 60)}h ago (limit ${Math.round(limit / 60)}h)`);
      if (failuresSinceSuccess >= 3) problems.push(`${job} has failed ${failuresSinceSuccess} times in a row`);
    }
  }
  return { status: problems.length ? "degraded" : "ok", checkedAt: now.toISOString(), database, pipeline, problems };
}

/** The jobs whose output readers see on the site (results, predictions, the calendar, league tables). */
export const USER_FACING_JOBS: Record<string, string> = {
  "fetch-races": "race results",
  "train-predict": "model predictions",
  "group-scores": "community league tables",
  "sync-calendar": "the race calendar",
};

/**
 * What the site-wide stale-data notice names (audit R-52): user-facing jobs whose last success is older than their
 * limit. Only actual staleness: a failure streak whose data is still within its limit, a database blip, or a job with
 * no runs recorded yet shows nothing - the notice must never cry wolf.
 */
export function staleData(health: Health): { job: string; label: string; ageHours: number }[] {
  if (!health.pipeline) return [];
  return Object.entries(health.pipeline)
    .filter(([job, h]) => USER_FACING_JOBS[job] && h.lastSuccessAgeMinutes !== null && h.lastSuccessAgeMinutes > (STALE_AFTER_MINUTES[job] ?? DEFAULT_STALE_MINUTES))
    .map(([job, h]) => ({ job, label: USER_FACING_JOBS[job], ageHours: Math.round((h.lastSuccessAgeMinutes ?? 0) / 60) }));
}
