import {
  Activity,
  Bot,
  Boxes,
  Braces,
  Calendar,
  Compass,
  Cpu,
  Database,
  GitBranch,
  Heart,
  KeyRound,
  Layers,
  LayoutDashboard,
  Lock,
  MessageSquare,
  Network,
  PackageSearch,
  PlayCircle,
  Radio,
  Search,
  Terminal,
  Users,
  Workflow,
} from "lucide-react";
import { clsx } from "clsx";
import { type PageId, useUIState } from "../state";

export interface NavItem {
  id: PageId;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

export interface NavSection {
  title: string;
  items: NavItem[];
}

/**
 * Single source of truth for the app's navigable pages. The sidebar renders
 * it grouped; the command palette (Ctrl/Cmd+K) flattens it into jump targets.
 * Exported so a new page can never appear in one surface and not the other.
 */
export const SECTIONS: NavSection[] = [
  {
    title: "Home",
    items: [{ id: "dashboard", label: "Dashboard", icon: LayoutDashboard }],
  },
  {
    // Code-first mode (keboola/cli#1065): the read-only team view of the
    // sync tree `kbagent serve` runs in. Not project-scoped: the tree names
    // its project.
    title: "Code first",
    items: [{ id: "team", label: "Team", icon: Users }],
  },
  {
    title: "Manage",
    items: [
      { id: "projects", label: "Projects", icon: Boxes },
      { id: "branches", label: "Branches", icon: GitBranch },
      { id: "tokens", label: "Tokens", icon: KeyRound },
      { id: "doctor", label: "Doctor", icon: Heart },
      { id: "changelog", label: "Changelog", icon: Activity },
    ],
  },
  {
    title: "Browse",
    items: [
      { id: "configs", label: "Configs", icon: Braces },
      { id: "components", label: "Components", icon: PackageSearch },
      { id: "storage", label: "Storage", icon: Database },
      { id: "stream", label: "Data Streams", icon: Radio },
      { id: "jobs", label: "Jobs", icon: PlayCircle },
      { id: "search", label: "Search", icon: Search },
    ],
  },
  {
    title: "Develop",
    items: [
      { id: "workspaces", label: "SQL Workspaces", icon: Terminal },
      { id: "flows", label: "Flows", icon: Workflow },
      { id: "schedules", label: "Schedules", icon: Calendar },
      { id: "data-apps", label: "Data Apps", icon: Cpu },
    ],
  },
  {
    title: "Insights",
    items: [
      // Lineage page has both "Sharing graph" + "Deep lineage" tabs --
      // the standalone Sharing entry would be a duplicate.
      { id: "lineage", label: "Lineage", icon: Network },
      // Semantic layer ("metastore") sits under Insights with Lineage:
      // both are about understanding the data, not editing it. The
      // page itself supports full CRUD on metrics / datasets /
      // relationships / constraints / glossary plus the workflow
      // operations (validate, export, diff, promote, import, build).
      { id: "semantic-layer", label: "Semantic Layer", icon: Database },
    ],
  },
  {
    title: "AI / Tools",
    items: [
      { id: "localai", label: "Local AI", icon: MessageSquare },
      { id: "agents", label: "Agent Tasks", icon: Bot },
    ],
  },
  {
    title: "Admin",
    items: [
      { id: "org", label: "Org Setup", icon: Layers },
      { id: "members", label: "Members", icon: Compass },
      { id: "encrypt", label: "Encrypt", icon: Lock },
    ],
  },
];

/**
 * Pages reachable from the command palette but deliberately absent from the
 * sidebar: the cross-project views are entered through the "All projects"
 * button on their per-project sibling, so a second permanent nav entry would
 * only duplicate it. The palette still needs them as jump targets.
 */
export const PALETTE_ONLY_PAGES: NavItem[] = [
  { id: "jobs-all", label: "All Jobs (all projects)", icon: PlayCircle },
  { id: "tokens-all", label: "All Tokens (all projects)", icon: KeyRound },
];

/**
 * While a cross-project page is open, its per-project sibling stays
 * highlighted in the sidebar -- the palette-only pages have no row of their
 * own, and a nav with nothing lit reads as broken.
 */
const ACTIVE_ALIASES: Partial<Record<PageId, PageId>> = {
  "jobs-all": "jobs",
  "tokens-all": "tokens",
};

export function Sidebar() {
  const { page, setPage } = useUIState();
  return (
    <aside className="w-56 shrink-0 border-r border-zinc-200 bg-white/80 backdrop-blur p-3 overflow-y-auto dark:border-zinc-900 dark:bg-zinc-950/60">
      <div className="px-2 py-3 mb-3 border-b border-zinc-200 dark:border-zinc-900">
        <div className="flex items-center gap-2">
          <div className="w-2 h-2 rounded-full bg-keboola animate-pulse" />
          <span className="text-keboola font-bold tracking-wider text-sm">kbagent</span>
          <span className="text-zinc-500 text-xs dark:text-zinc-600">// NERD UI</span>
        </div>
        <div className="text-zinc-500 text-[10px] mt-1">Keboola kernel + UI</div>
      </div>
      <nav className="space-y-4">
        {SECTIONS.map((section) => (
          <div key={section.title}>
            <div className="text-[10px] uppercase tracking-widest text-zinc-500 px-2 mb-1 dark:text-zinc-600">
              {section.title}
            </div>
            <ul className="space-y-0.5">
              {section.items.map((item) => {
                const Icon = item.icon;
                const active = page === item.id || ACTIVE_ALIASES[page] === item.id;
                return (
                  <li key={item.id}>
                    <button
                      type="button"
                      onClick={() => setPage(item.id)}
                      className={clsx(
                        "w-full flex items-center gap-2 px-2 py-1.5 rounded text-left text-sm transition-colors",
                        active
                          ? "bg-keboola/10 text-keboola border border-keboola/30"
                          : "text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900 border border-transparent dark:text-zinc-400 dark:hover:bg-zinc-900 dark:hover:text-zinc-100",
                      )}
                    >
                      <Icon className="w-3.5 h-3.5" />
                      <span>{item.label}</span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>
    </aside>
  );
}
