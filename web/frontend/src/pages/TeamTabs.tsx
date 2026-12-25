import { ExternalLink } from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";
import type { PillTone } from "../components/PillList";
import { Drawer } from "../components/Drawer";
import { DataTable } from "../components/Table";
import {
  NO_FILTER,
  applyLabel,
  distinct,
  filterChanges,
  formatAge,
  personTimeline,
  sortPeople,
  type Change,
  type ChangeFilter,
  type ChangeRef,
  type PeopleSort,
  type Person,
  type TeamOverview,
} from "../teamView";

/** People and Changes tabs of the PR-mode team view (see `Team.tsx`). */

const TONE_CLASS: Record<PillTone, string> = {
  default: "nerd-pill",
  green: "nerd-pill-green",
  amber: "nerd-pill-amber",
  red: "nerd-pill-red",
};

export function Pill({ tone = "default", title, children }: { tone?: PillTone; title?: string; children: ReactNode }) {
  return (
    <span className={TONE_CLASS[tone]} title={title}>
      {children}
    </span>
  );
}

/** An outbound link (GitHub / Keboola): opens in a new tab, never in the SPA. */
export function ExtLink({ url, children }: { url: string; children: ReactNode }) {
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer"
      onClick={(e) => e.stopPropagation()}
      className="text-keboola hover:underline inline-flex items-center gap-0.5"
    >
      {children}
      <ExternalLink className="w-3 h-3" />
    </a>
  );
}

function PrLinks({ refs, empty = "—" }: { refs: { number: number; url: string | null }[]; empty?: string }) {
  if (!refs.length) return <span className="text-zinc-400 dark:text-zinc-600">{empty}</span>;
  return (
    <span className="flex flex-wrap gap-x-2">
      {refs.map((r) => (r.url ? <ExtLink key={r.number} url={r.url}>#{r.number}</ExtLink> : <span key={r.number}>#{r.number}</span>))}
    </span>
  );
}

function prRefs(refs: { pr: number; url: string | null }[]) {
  return refs.map((r) => ({ number: r.pr, url: r.url }));
}

// --------------------------------------------------------------------------
// People
// --------------------------------------------------------------------------

const SORTS: { id: PeopleSort; label: string }[] = [
  { id: "name", label: "Name" },
  { id: "open", label: "Working on now" },
  { id: "shipped", label: "Shipped" },
  { id: "reviews", label: "Reviews done" },
  { id: "attention", label: "Items needing attention" },
];

export function PeopleTab({
  data,
  selected,
  onSelect,
}: {
  data: TeamOverview;
  selected: string | null;
  onSelect: (login: string | null) => void;
}) {
  const [sort, setSort] = useState<PeopleSort>("name");
  const people = useMemo(() => sortPeople(data.people, sort, data.attention), [data, sort]);
  const current = data.people.find((p) => p.login === selected) ?? null;
  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2 text-xs text-zinc-500">
        <label htmlFor="people-sort">Sort by</label>
        <select id="people-sort" className="nerd-input text-xs" value={sort} onChange={(e) => setSort(e.target.value as PeopleSort)}>
          {SORTS.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
        </select>
        <span>
          Period: last {data.window.days} days. People come from pull requests, reviews and OWNERS.yml. Click a person for their timeline.
        </span>
      </div>
      <DataTable<Person>
        rows={people}
        rowKey={(p) => p.login}
        onRowClick={(p) => onSelect(p.login)}
        emptyMessage="Nobody worked in this tree in the period."
        columns={[
          {
            header: "Person",
            cell: (p) => (
              <div>
                <div className="font-bold">{p.name ?? p.login}</div>
                <div className="text-xs text-zinc-500">
                  @{p.login} {p.bot ? <Pill>automation</Pill> : null}
                </div>
              </div>
            ),
          },
          { header: "Teams", cell: (p) => <span className="text-xs">{p.teams.join(", ") || "—"}</span> },
          {
            header: "Working on now",
            cell: (p) => <PrLinks refs={p.open} empty="nothing open" />,
          },
          {
            header: "Shipped",
            cell: (p) => (
              <div className="text-xs space-y-1">
                <PrLinks refs={p.shipped} empty="nothing merged" />
                {p.services.length || p.areas.length ? (
                  <div className="text-zinc-500">{(p.services.length ? p.services : p.areas).join(", ")}</div>
                ) : null}
              </div>
            ),
          },
          {
            header: "How it went",
            cell: (p) => (
              <div className="flex flex-wrap gap-1">
                {Object.entries(p.outcomes).map(([status, n]) => {
                  const a = applyLabel(status);
                  return (
                    <Pill key={status} tone={a.tone}>
                      {a.label}: {n}
                    </Pill>
                  );
                })}
                {p.job_failures.length ? (
                  <Pill tone="amber" title="Jobs that failed on a configuration version from their PR. A possible link, not blame.">
                    job failures after (possible link): {p.job_failures.length}
                  </Pill>
                ) : null}
              </div>
            ),
          },
          {
            header: "Reviews / merges",
            cell: (p) => (
              <div className="text-xs space-y-1">
                <PrLinks refs={prRefs(p.reviews)} empty="no review" />
                {p.merged_for_others.length ? (
                  <div className="text-zinc-500">
                    merged for others: <PrLinks refs={p.merged_for_others} />
                  </div>
                ) : null}
              </div>
            ),
          },
          {
            header: "Drift / direct write",
            cell: (p) => (
              <div className="text-xs space-y-1">
                <PrLinks refs={p.drift} empty="no drift" />
                {p.direct_writes.length ? <Pill tone="amber">direct write: {p.direct_writes.length}</Pill> : null}
              </div>
            ),
          },
        ]}
      />
      <Drawer
        open={!!current}
        title={current ? `${current.name ?? current.login} (@${current.login})` : ""}
        subtitle={current ? `Last ${data.window.days} days, newest first` : undefined}
        onClose={() => onSelect(null)}
        wide
      >
        {current ? <Timeline person={current} /> : null}
      </Drawer>
    </div>
  );
}

function Timeline({ person }: { person: Person }) {
  const events = personTimeline(person);
  if (!events.length) return <div className="text-sm text-zinc-500">No activity in the period.</div>;
  return (
    <ol className="space-y-2 text-sm">
      {events.map((e, i) => (
        <li key={i} className="flex items-start gap-3 border-b border-zinc-100 dark:border-zinc-900 pb-2">
          <span className="text-xs text-zinc-500 w-36 shrink-0 font-mono">{e.at ? new Date(e.at).toLocaleString() : "—"}</span>
          <Pill tone={e.tone}>{e.tag}</Pill>
          <span className="flex-1">{e.url ? <ExtLink url={e.url}>{e.what}</ExtLink> : e.what}</span>
        </li>
      ))}
    </ol>
  );
}

// --------------------------------------------------------------------------
// Changes: PR -> apply receipt -> config versions -> jobs
// --------------------------------------------------------------------------

function Select({ label, value, options, onChange }: { label: string; value: string; options: string[]; onChange: (v: string) => void }) {
  return (
    <label className="flex items-center gap-1 text-xs text-zinc-500">
      {label}
      <select className="nerd-input text-xs" value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">all</option>
        {options.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
    </label>
  );
}

function stateText(c: Change | ChangeRef): string {
  if (c.state === "OPEN") {
    if (c.draft) return "draft";
    if (c.checks === "failing") return "checks failing";
    return c.review_decision === "APPROVED" ? "approved" : "in review";
  }
  return c.state.toLowerCase();
}

export function ChangesTab({ data }: { data: TeamOverview }) {
  const [f, setF] = useState<ChangeFilter>(NO_FILTER);
  const rows = filterChanges(data.changes, f);
  const set = (k: keyof ChangeFilter) => (v: string) => setF({ ...f, [k]: v });
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-3 items-center">
        <Select label="Person" value={f.person} options={distinct(data.people.map((p) => p.login))} onChange={set("person")} />
        <Select label="Team" value={f.team} options={distinct(data.changes.flatMap((c) => c.teams))} onChange={set("team")} />
        <Select label="Area" value={f.area} options={distinct(data.changes.flatMap((c) => c.areas))} onChange={set("area")} />
        <Select label="Risk" value={f.risk} options={distinct([...data.changes.map((c) => c.risk), "none"])} onChange={set("risk")} />
        <Select label="Kind" value={f.kind} options={["change", "drift", "other"]} onChange={set("kind")} />
        <span className="text-xs text-zinc-500">
          {rows.length} of {data.changes.length} pull requests
        </span>
      </div>
      <DataTable<Change>
        rows={rows}
        rowKey={(c) => String(c.number)}
        emptyMessage="No pull request matches."
        columns={[
          {
            header: "Pull request",
            cell: (c) => (
              <div>
                {c.url ? <ExtLink url={c.url}>#{c.number}</ExtLink> : `#${c.number}`} <span>{c.title}</span>
                {c.scope === "unknown" ? (
                  <Pill tone="amber" title="Its changed files could not be read; it may not touch this tree.">
                    scope unknown
                  </Pill>
                ) : null}
                <div className="text-xs text-zinc-500 mt-0.5">
                  {c.author ?? "unknown"}
                  {c.ui_changed_by.length ? ` · changed in Keboola UI by ${c.ui_changed_by.join(", ")}` : ""}
                  {c.merged_by && c.merged_by !== c.author ? ` · merged by ${c.merged_by}` : ""}
                  {c.reviews.length ? ` · reviewed by ${distinct(c.reviews.map((r) => r.login)).join(", ")}` : ""}
                </div>
              </div>
            ),
          },
          {
            header: "Kind / risk",
            cell: (c) => (
              <div className="flex flex-wrap gap-1">
                <Pill tone={c.kind === "drift" ? "amber" : "default"}>{c.kind}</Pill>
                {c.risk ? <Pill tone={c.risk === "destructive" ? "red" : "default"}>{c.risk}</Pill> : null}
              </div>
            ),
          },
          {
            header: "Area / team",
            cell: (c) => <span className="text-xs">{[...c.areas, ...c.services].join(", ") || "—"}</span>,
          },
          {
            header: "State",
            cell: (c) => (
              <div className="text-xs">
                <div>{stateText(c)}</div>
                <div className="text-zinc-500">{(c.merged_at ?? c.closed_at ?? c.created_at ?? "").slice(0, 16).replace("T", " ")}</div>
                {c.state === "OPEN" ? <div className="text-zinc-500">age {formatAge(c.age_days)}</div> : null}
              </div>
            ),
          },
          { header: "Apply", cell: (c) => <ApplyCell change={c} /> },
          {
            header: "Config versions",
            cell: (c) => (
              <ul className="text-xs space-y-0.5">
                {(c.apply?.configs ?? []).map((v) => (
                  <li key={`${v.component_id}/${v.config_id}`}>
                    {v.url ? <ExtLink url={v.url}>{v.path.split("/").pop()}</ExtLink> : v.path}{" "}
                    <span className="text-zinc-500">
                      v{v.version_before ?? "new"} → v{v.version ?? "?"}
                    </span>
                    {v.error ? <Pill tone="red">{v.error}</Pill> : null}
                  </li>
                ))}
                {!c.apply?.configs.length ? <span className="text-zinc-400 dark:text-zinc-600">—</span> : null}
              </ul>
            ),
          },
          {
            header: "Jobs after",
            cell: (c) =>
              c.jobs_after.length ? (
                <div className="flex flex-col gap-1 text-xs">
                  {c.jobs_after.map((j) => (
                    <span key={j.job_id} title={j.message ?? undefined}>
                      {j.url ? <ExtLink url={j.url}>job {j.job_id}</ExtLink> : `job ${j.job_id}`}{" "}
                      <Pill tone="amber">failed, possible link</Pill>
                    </span>
                  ))}
                </div>
              ) : (
                <span className="text-zinc-400 dark:text-zinc-600 text-xs">no failure</span>
              ),
          },
        ]}
      />
    </div>
  );
}

function ApplyCell({ change }: { change: Change }) {
  const apply = change.apply;
  if (!apply) return <span className="text-zinc-400 dark:text-zinc-600 text-xs">not merged</span>;
  const a = applyLabel(apply.status);
  return (
    <div className="text-xs space-y-0.5">
      <Pill tone={a.tone}>{a.label}</Pill>
      {apply.receipt ? (
        <div className="text-zinc-500 font-mono" title={apply.source === "keboola_record" ? "Keboola's record of the last apply" : ".keboola/receipts"}>
          {apply.source === "keboola_record" ? "record " : "receipt "}
          {apply.receipt.slice(0, 16)}
        </div>
      ) : null}
      {apply.coalesced_with?.length ? <div className="text-zinc-500">with #{apply.coalesced_with.join(", #")}</div> : null}
      {apply.run_url ? <ExtLink url={apply.run_url}>apply run</ExtLink> : null}
    </div>
  );
}
