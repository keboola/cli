/**
 * Types and pure helpers of the PR-mode team view (`GET /pr-mode/overview`,
 * keboola/cli#1065, owner decision D9). React-free so the rules are unit tested
 * (`teamView.test.ts`).
 *
 * The view answers WHO works on WHAT and how it turned out. It never measures
 * effort and never ranks people: the people list is sorted by a column the
 * reader picks, never by a score. A source or control that could not be read
 * is "unknown", and unknown is never shown green.
 */
import type { PillTone } from "./components/PillList";

export type Status = "ok" | "warn" | "fail" | "unknown";

export interface Link {
  label: string;
  url: string | null;
}

export interface Source {
  name: string;
  label: string;
  status: Status;
  detail: string;
}

export interface Control {
  name: string;
  label: string;
  status: Status;
  message: string | null;
  fix: string | null;
  url: string | null;
}

export interface AttentionItem {
  kind: string;
  severity: "high" | "medium" | "low";
  title: string;
  links: Link[];
  people: string[];
  age_days?: number | null;
  pr?: number;
  configs?: { component_id: string; path: string }[];
}

export interface ConfigVersion {
  component_id: string;
  config_id: string;
  path: string;
  change_type: string | null;
  version_before: number | null;
  version: number | null;
  error: string | null;
  team: string | null;
  service: string | null;
  url: string | null;
}

export interface Apply {
  status: string;
  receipt: string | null;
  source?: string;
  coalesced_with?: number[];
  finished_at?: string | null;
  state_persisted?: boolean | null;
  recovery_required?: boolean;
  run_url: string | null;
  configs: ConfigVersion[];
}

export interface JobAfter {
  job_id: string;
  component_id: string;
  config_id: string;
  config_version: number | null;
  created: string | null;
  message: string | null;
  url: string | null;
  possible_link: boolean;
  pr?: number;
}

export interface Change {
  number: number;
  title: string;
  url: string | null;
  author: string | null;
  author_name: string | null;
  author_bot: boolean;
  state: "OPEN" | "MERGED" | "CLOSED";
  draft: boolean;
  kind: "change" | "drift" | "other";
  labels: string[];
  risk: string | null;
  areas: string[];
  created_at: string | null;
  merged_at: string | null;
  closed_at: string | null;
  merged_by: string | null;
  review_decision: string | null;
  reviews: { login: string; state: string; submitted_at: string }[];
  review_requests: string[];
  checks: string;
  age_days: number | null;
  apply: Apply | null;
  teams: string[];
  services: string[];
  jobs_after: JobAfter[];
  /** Who changed Keboola outside git, for a Drift PR (every author its title names). */
  ui_changed_by: string[];
  /** `unknown` when the PR's changed files could not be read (tree in a subdirectory). */
  scope?: string;
}

export interface ChangeRef {
  number: number;
  title: string;
  url: string | null;
  kind: string;
  state: string;
  risk: string | null;
  areas: string[];
  teams: string[];
  services: string[];
  age_days: number | null;
  created_at: string | null;
  merged_at: string | null;
  checks: string;
  review_decision: string | null;
  draft: boolean;
  apply_status: string | null;
  roles?: string[];
}

export interface DirectWrite {
  time: string;
  command: string | null;
  reason: string | null;
  user: string | null;
  outcome: string | null;
  login: string | null;
  follow_up_pr: number | null;
  follow_up_url: string | null;
}

export interface Person {
  login: string;
  name: string | null;
  bot: boolean;
  teams: string[];
  open: ChangeRef[];
  shipped: ChangeRef[];
  reviews: { pr: number; url: string | null; state: string; submitted_at: string; title: string }[];
  drift: ChangeRef[];
  /** PRs this person merged for someone else: a role, not shipping. */
  merged_for_others: ChangeRef[];
  direct_writes: DirectWrite[];
  job_failures: JobAfter[];
  outcomes: Record<string, number>;
  areas: string[];
  services: string[];
}

export interface TeamOverview {
  available: boolean;
  reason?: string;
  cached?: boolean;
  as_of: string;
  directory: string;
  repository: string | null;
  repository_url: string | null;
  base_branch: string;
  project: { alias: string; id: number; name: string | null; ui_url: string } | null;
  window: { days: number; from: string; to: string };
  coverage: string;
  sources: Source[];
  controls: Control[];
  attention: AttentionItem[];
  people: Person[];
  changes: Change[];
  direct_writes: DirectWrite[];
  unowned_configs: { component_id: string; path: string }[] | null;
  warnings: { code: string; message: string }[];
}

export interface TeamReport {
  available: boolean;
  reason?: string;
  as_of: string;
  markdown: string | null;
}

/** Status pill tone. Unknown is amber, never green. */
export function statusTone(status: string): PillTone {
  switch (status) {
    case "ok":
      return "green";
    case "fail":
      return "red";
    default:
      return "amber";
  }
}

/** Apply outcomes: what each status word means to a reader, and its tone. */
export const APPLY_LABELS: Record<string, { label: string; tone: PillTone }> = {
  ok: { label: "applied", tone: "green" },
  recovered: { label: "recovered", tone: "green" },
  no_receipt: { label: "apply ran, no receipt", tone: "default" },
  pending: { label: "applying", tone: "default" },
  running: { label: "applying", tone: "default" },
  partial: { label: "partially applied", tone: "red" },
  failed: { label: "apply failed", tone: "red" },
  run_failed: { label: "apply run failed", tone: "red" },
  started: { label: "apply unfinished", tone: "red" },
  not_applied: { label: "not applied", tone: "red" },
  not_applicable: { label: "no apply needed", tone: "default" },
  unknown: { label: "unknown", tone: "amber" },
};

export function applyLabel(status: string | null | undefined): { label: string; tone: PillTone } {
  if (!status) return { label: "—", tone: "default" };
  return APPLY_LABELS[status] ?? { label: status, tone: "amber" };
}

export const SEVERITY_TONE: Record<AttentionItem["severity"], PillTone> = {
  high: "red",
  medium: "amber",
  low: "default",
};

export interface ChangeFilter {
  person: string;
  team: string;
  area: string;
  risk: string;
  kind: string;
}

export const NO_FILTER: ChangeFilter = { person: "", team: "", area: "", risk: "", kind: "" };

/** A change involves a person as author, reviewer, merger or the one who changed Keboola. */
export function involves(change: Change, login: string): boolean {
  return (
    change.author === login ||
    change.merged_by === login ||
    change.ui_changed_by.includes(login) ||
    change.reviews.some((r) => r.login === login)
  );
}

export function filterChanges(changes: Change[], f: ChangeFilter): Change[] {
  return changes.filter(
    (c) =>
      (!f.person || involves(c, f.person)) &&
      (!f.team || c.teams.includes(f.team)) &&
      (!f.area || c.areas.includes(f.area)) &&
      (!f.risk || (c.risk ?? "none") === f.risk) &&
      (!f.kind || c.kind === f.kind),
  );
}

/** Distinct, sorted values for a filter dropdown. */
export function distinct(values: (string | null | undefined)[]): string[] {
  return [...new Set(values.filter((v): v is string => !!v))].sort((a, b) => a.localeCompare(b));
}

export type PeopleSort = "name" | "open" | "shipped" | "reviews" | "attention";

/**
 * Order people by the column the reader chose. Ties (and the default) go by
 * name, so the order never implies a rank; automation accounts come last.
 */
export function sortPeople(people: Person[], by: PeopleSort, attention: AttentionItem[]): Person[] {
  const flagged = (p: Person) => attention.filter((a) => a.people.includes(p.login)).length;
  const key: Record<PeopleSort, (p: Person) => number> = {
    name: () => 0,
    open: (p) => p.open.length,
    shipped: (p) => p.shipped.length,
    reviews: (p) => p.reviews.length,
    attention: flagged,
  };
  return [...people].sort(
    (a, b) =>
      Number(a.bot) - Number(b.bot) ||
      key[by](b) - key[by](a) ||
      (a.name ?? a.login).localeCompare(b.name ?? b.login),
  );
}

export interface TimelineEvent {
  at: string;
  what: string;
  url: string | null;
  tone: PillTone;
  tag: string;
}

/** A person's period as one dated list, newest first. Every event links to its source. */
export function personTimeline(person: Person): TimelineEvent[] {
  const events: TimelineEvent[] = [];
  for (const c of person.open) {
    events.push({ at: c.created_at ?? "", what: `#${c.number} ${c.title}`, url: c.url, tone: "default", tag: "opened" });
  }
  for (const c of person.shipped) {
    const a = applyLabel(c.apply_status);
    events.push({ at: c.merged_at ?? "", what: `#${c.number} ${c.title} (${a.label})`, url: c.url, tone: a.tone, tag: "merged" });
  }
  for (const r of person.reviews) {
    events.push({ at: r.submitted_at, what: `#${r.pr} ${r.title} (${r.state.toLowerCase()})`, url: r.url, tone: "default", tag: "review" });
  }
  for (const d of person.drift) {
    events.push({ at: d.merged_at ?? d.created_at ?? "", what: `#${d.number} ${d.title} (${(d.roles ?? []).join(", ")})`, url: d.url, tone: "amber", tag: "drift" });
  }
  for (const c of person.merged_for_others) {
    events.push({ at: c.merged_at ?? "", what: `#${c.number} ${c.title} (merged for someone else)`, url: c.url, tone: "default", tag: "merged for" });
  }
  for (const g of person.direct_writes) {
    events.push({ at: g.time, what: `${g.command}: ${g.reason}`, url: g.follow_up_url, tone: g.follow_up_pr ? "default" : "amber", tag: "direct write" });
  }
  for (const j of person.job_failures) {
    events.push({ at: j.created ?? "", what: `job ${j.job_id} failed after #${j.pr} (possible link)`, url: j.url, tone: "amber", tag: "job" });
  }
  return events.sort((a, b) => b.at.localeCompare(a.at));
}

/** "3.5 d" / "5 h" for an age in days. */
export function formatAge(days: number | null | undefined): string {
  if (days == null) return "—";
  if (days < 1) return `${Math.max(1, Math.round(days * 24))} h`;
  return `${days.toFixed(days < 10 ? 1 : 0)} d`;
}

export const PERIODS = [7, 28, 90] as const;
export const DEFAULT_PERIOD = 28;

export interface TeamSel {
  tab: string;
  person: string | null;
  days: number;
}

/**
 * The Team page's `?sel=`: `[<days>d/]<tab>[/<login>]`, e.g. `90d/report` or
 * `people/padak`. A missing or unsupported period falls back to 28 days, so
 * links shared before the period was in the URL still open.
 */
export function parseTeamSel(sel: string | null): TeamSel {
  const parts = (sel ?? "").split("/").filter((p) => p !== "");
  let days = DEFAULT_PERIOD;
  const m = /^(\d+)d$/.exec(parts[0] ?? "");
  if (m) {
    parts.shift();
    const n = Number(m[1]);
    if ((PERIODS as readonly number[]).includes(n)) days = n;
  }
  return { tab: parts[0] ?? "attention", person: parts[1] ?? null, days };
}

export function buildTeamSel(s: TeamSel): string | null {
  const parts: string[] = [];
  if (s.days !== DEFAULT_PERIOD) parts.push(`${s.days}d`);
  if (s.tab !== "attention" || s.person) parts.push(s.tab);
  if (s.person) parts.push(s.person);
  return parts.length ? parts.join("/") : null;
}
