import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, Download, ExternalLink, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api } from "../api/client";
import { DetailTabs } from "../components/DetailTabs";
import { Empty, ErrorBox, Loading, PageTitle } from "../components/Empty";
import { useHashSelection } from "../useHashSelection";
import {
  PERIODS,
  SEVERITY_TONE,
  buildTeamSel,
  parseTeamSel,
  formatAge,
  statusTone,
  type AttentionItem,
  type Control,
  type TeamOverview,
  type TeamReport,
} from "../teamView";
import { ChangesTab, ExtLink, PeopleTab, Pill } from "./TeamTabs";

/**
 * Code-first team view (keboola/cli#1065, owner decision D9): the Head of
 * Data's command center for a code-first sync tree -- who works on what and
 * how it turned out. Read-only: every action is a link to GitHub or Keboola.
 *
 * `?sel=` holds the tab (`attention`, `people`, `changes`, `report`), and on
 * the people tab optionally `people/<login>` for an open timeline.
 */
const TABS = [
  { id: "attention", label: "Needs attention" },
  { id: "people", label: "People" },
  { id: "changes", label: "Changes" },
  { id: "report", label: "Report" },
];

export function TeamPage() {
  const [sel, setSel] = useHashSelection();
  const qc = useQueryClient();
  // The period lives in the URL with the tab and the timeline, so a shared
  // link opens the same window (see parseTeamSel).
  const { tab, person, days } = parseTeamSel(sel);
  const go = (next: Partial<{ tab: string; person: string | null; days: number }>) =>
    setSel(buildTeamSel({ tab, person, days, ...next }));
  const q = useQuery<TeamOverview>({
    queryKey: ["code-first", "overview", days],
    queryFn: () => api.get("/code-first/overview", { query: { days } }),
    staleTime: 60_000,
  });

  const refresh = async () => {
    const fresh = await api.get<TeamOverview>("/code-first/overview", { query: { days, refresh: true } });
    qc.setQueryData(["code-first", "overview", days], fresh);
    qc.invalidateQueries({ queryKey: ["code-first", "report", days] });
  };

  const d = q.data;
  return (
    <div className="space-y-4">
      <PageTitle
        title="Code first: team"
        description="Who works on what and how it turned out. No effort is measured and nobody is ranked; a failed job after a change is a possible link, not blame."
        actions={
          <>
            <div className="flex gap-1" role="group" aria-label="Period">
              {PERIODS.map((p) => (
                <button
                  key={p}
                  type="button"
                  className={`nerd-btn text-xs ${days === p ? "border-keboola text-keboola" : ""}`}
                  onClick={() => go({ days: p })}
                >
                  {p} days
                </button>
              ))}
            </div>
            <button type="button" className="nerd-btn flex items-center gap-1 text-xs" onClick={refresh}>
              <RefreshCw className="w-3 h-3" /> Read again
            </button>
          </>
        }
      />
      {q.isLoading ? <Loading label="reading GitHub, git and Keboola (a few seconds)" /> : null}
      {q.error ? <ErrorBox message={(q.error as Error).message} /> : null}
      {d && !d.available ? <Empty title="No code-first tree here" hint={d.reason} /> : null}
      {d && d.available ? (
        <>
          <Header data={d} />
          <DetailTabs tabs={TABS} active={tab} onChange={(id) => go({ tab: id, person: null })} />
          {tab === "attention" ? <AttentionTab data={d} /> : null}
          {tab === "people" ? (
            <PeopleTab
              data={d}
              selected={person}
              onSelect={(login) => go({ tab: "people", person: login })}
            />
          ) : null}
          {tab === "changes" ? <ChangesTab data={d} /> : null}
          {tab === "report" ? <ReportTab days={days} /> : null}
        </>
      ) : null}
    </div>
  );
}

function Header({ data }: { data: TeamOverview }) {
  const unknown = data.sources.filter((s) => s.status !== "ok");
  return (
    <div className="nerd-card text-xs space-y-2">
      <div className="flex flex-wrap gap-x-6 gap-y-1 text-zinc-600 dark:text-zinc-400">
        <span>
          Repository:{" "}
          {data.repository_url ? <ExtLink url={data.repository_url}>{data.repository}</ExtLink> : "unknown"}
        </span>
        <span>
          Project:{" "}
          {data.project ? (
            <ExtLink url={data.project.ui_url}>
              {data.project.name ?? data.project.alias} ({data.project.id})
            </ExtLink>
          ) : (
            "unknown"
          )}
        </span>
        <span>Tree: {data.directory}</span>
        <span>
          Period: {data.window.from.slice(0, 10)} – {data.window.to.slice(0, 10)}
        </span>
        <span>
          As of {new Date(data.as_of).toLocaleString()}
          {data.cached ? " (cached)" : ""}
        </span>
      </div>
      {unknown.length ? (
        <div className="flex flex-wrap gap-2 items-center">
          <span className="text-zinc-500">Not read (shown as unknown):</span>
          {unknown.map((s) => (
            <Pill key={s.name} tone="amber" title={s.detail}>
              {s.label}: {s.detail}
            </Pill>
          ))}
        </div>
      ) : (
        <div className="text-zinc-500">All {data.sources.length} sources read.</div>
      )}
      {data.warnings.length ? (
        <ul className="list-disc pl-5 text-amber-700 dark:text-neon-amber">
          {data.warnings.map((w, i) => (
            <li key={i}>
              <span className="font-mono">{w.code}</span>: {w.message}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function AttentionTab({ data }: { data: TeamOverview }) {
  const notOk = data.controls.filter((c) => c.status !== "ok").length;
  return (
    <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
      <div className="xl:col-span-2 space-y-2">
        <h2 className="text-sm font-bold text-zinc-700 dark:text-zinc-300">
          Work items ({data.attention.length})
        </h2>
        {data.attention.length === 0 ? (
          <Empty
            title="No work item needs attention in this period."
            hint={
              notOk
                ? `${notOk} control(s) on the right are not OK (failing, a warning, or unknown).`
                : "Every control on the right is OK."
            }
          />
        ) : (
          data.attention.map((a, i) => <AttentionCard key={i} item={a} />)
        )}
      </div>
      <div className="space-y-2">
        <h2 className="text-sm font-bold text-zinc-700 dark:text-zinc-300">Control health</h2>
        {data.controls.map((c) => (
          <ControlRow key={c.name} control={c} />
        ))}
        <p className="text-[11px] text-zinc-500">{data.coverage}</p>
      </div>
    </div>
  );
}

function AttentionCard({ item }: { item: AttentionItem }) {
  return (
    <div className="nerd-card flex items-start gap-3 py-3">
      <Pill tone={SEVERITY_TONE[item.severity]}>{item.severity}</Pill>
      <div className="flex-1 min-w-0">
        <div className="text-sm">{item.title}</div>
        <div className="text-xs text-zinc-500 mt-1 flex flex-wrap gap-x-4 gap-y-1">
          {item.age_days != null ? <span>age {formatAge(item.age_days)}</span> : null}
          {item.people.length ? <span>people: {item.people.join(", ")}</span> : null}
          {item.links.map((l, i) =>
            l.url ? (
              <ExtLink key={i} url={l.url}>
                {l.label}
              </ExtLink>
            ) : null,
          )}
        </div>
        {item.configs?.length ? (
          <details className="mt-1 text-xs">
            <summary className="cursor-pointer text-zinc-500">configurations</summary>
            <ul className="font-mono">
              {item.configs.map((c) => (
                <li key={c.path}>{c.path}</li>
              ))}
            </ul>
          </details>
        ) : null}
      </div>
    </div>
  );
}

function ControlRow({ control }: { control: Control }) {
  return (
    <div className="nerd-card py-2 text-xs">
      <div className="flex items-center justify-between gap-2">
        <span className="font-bold text-zinc-800 dark:text-zinc-200">{control.label}</span>
        <Pill tone={statusTone(control.status)}>{control.status.toUpperCase()}</Pill>
      </div>
      {control.message ? <div className="text-zinc-500 mt-1">{control.message}</div> : null}
      {control.fix ? <div className="font-mono text-[11px] text-zinc-500 mt-1 break-all">{control.fix}</div> : null}
      {control.url ? (
        <div className="mt-1">
          <ExtLink url={control.url}>last run</ExtLink>
        </div>
      ) : null}
    </div>
  );
}

function ReportTab({ days }: { days: number }) {
  const [raw, setRaw] = useState(false);
  const [copy, setCopy] = useState<"idle" | "copied" | "manual">("idle");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);
  const q = useQuery<TeamReport>({
    queryKey: ["code-first", "report", days],
    queryFn: () => api.get("/code-first/report", { query: { days } }),
    staleTime: 60_000,
  });
  if (q.isLoading) return <Loading />;
  if (q.error) return <ErrorBox message={(q.error as Error).message} />;
  const md = q.data?.markdown;
  if (!md) return <Empty title="No report" hint={q.data?.reason} />;
  // Like CopyJsonButton: no clipboard API (plain HTTP on a remote host) or a
  // refused write shows the Markdown source to copy by hand.
  const onCopy = () => {
    const clip = navigator.clipboard;
    if (!clip || typeof clip.writeText !== "function") {
      setCopy("manual");
      setRaw(true);
      return;
    }
    clip.writeText(md).then(
      () => {
        setCopy("copied");
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => setCopy("idle"), 2000);
      },
      () => {
        setCopy("manual");
        setRaw(true);
      },
    );
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([md], { type: "text/markdown" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `code-first-report-${days}d-${(q.data?.as_of ?? "").slice(0, 10)}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };
  return (
    <div className="space-y-2">
      <div className="flex gap-2">
        <button type="button" className="nerd-btn text-xs flex items-center gap-1" onClick={onCopy}>
          <Copy className="w-3 h-3" /> {copy === "copied" ? "Copied" : "Copy Markdown"}
        </button>
        <button type="button" className="nerd-btn text-xs flex items-center gap-1" onClick={download}>
          <Download className="w-3 h-3" /> Download .md
        </button>
        <button type="button" className="nerd-btn text-xs" onClick={() => setRaw(!raw)}>
          {raw ? "Rendered" : "Markdown source"}
        </button>
      </div>
      {copy === "manual" ? (
        <div className="text-xs text-amber-700 dark:text-neon-amber">
          The browser does not allow copying here: select the Markdown below and copy it by hand.
        </div>
      ) : null}
      {raw ? (
        <pre className="nerd-code whitespace-pre-wrap">{md}</pre>
      ) : (
        <div className="nerd-card markdown-body">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            // No remote content loads when the report opens: images (also one
            // smuggled in a PR title) are dropped, raw HTML is not rendered.
            disallowedElements={["img"]}
            skipHtml
            components={{
              a: ({ href, children }) => (
                <a href={href} target="_blank" rel="noreferrer" className="text-keboola hover:underline">
                  {children}
                  <ExternalLink className="w-3 h-3 inline ml-0.5" />
                </a>
              ),
            }}
          >
            {md}
          </ReactMarkdown>
        </div>
      )}
    </div>
  );
}
