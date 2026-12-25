import { describe, expect, it } from "vitest";
import {
  applyLabel,
  buildTeamSel,
  parseTeamSel,
  filterChanges,
  formatAge,
  NO_FILTER,
  personTimeline,
  sortPeople,
  statusTone,
  type AttentionItem,
  type Change,
  type Person,
} from "./teamView";

function change(number: number, over: Partial<Change> = {}): Change {
  return {
    number,
    title: `Change ${number}`,
    url: `https://github.com/acme/data/pull/${number}`,
    author: "alice",
    author_name: "Alice",
    author_bot: false,
    state: "MERGED",
    draft: false,
    kind: "change",
    labels: [],
    risk: "write",
    areas: ["other"],
    created_at: "2026-12-01T10:00:00Z",
    merged_at: "2026-12-02T10:00:00Z",
    closed_at: null,
    merged_by: "alice",
    review_decision: null,
    reviews: [],
    review_requests: [],
    checks: "passing",
    age_days: 2,
    apply: null,
    teams: ["analytics"],
    services: [],
    jobs_after: [],
    ui_changed_by: [],
    ...over,
  };
}

function person(login: string, over: Partial<Person> = {}): Person {
  return {
    login,
    name: login.toUpperCase(),
    bot: false,
    teams: [],
    open: [],
    shipped: [],
    reviews: [],
    drift: [],
    merged_for_others: [],
    direct_writes: [],
    job_failures: [],
    outcomes: {},
    areas: [],
    services: [],
    ...over,
  };
}

describe("statusTone", () => {
  it("never shows unknown as green", () => {
    expect(statusTone("ok")).toBe("green");
    expect(statusTone("unknown")).toBe("amber");
    expect(statusTone("warn")).toBe("amber");
    expect(statusTone("fail")).toBe("red");
  });
});

describe("applyLabel", () => {
  it("names apply outcomes and keeps unknown amber", () => {
    expect(applyLabel("ok")).toEqual({ label: "applied", tone: "green" });
    expect(applyLabel("not_applied").tone).toBe("red");
    expect(applyLabel("unknown").tone).toBe("amber");
    expect(applyLabel("something-new")).toEqual({ label: "something-new", tone: "amber" });
    expect(applyLabel(null).label).toBe("—");
  });
});

describe("filterChanges", () => {
  const changes = [
    change(1),
    change(2, { author: "github-actions", kind: "drift", risk: null, ui_changed_by: ["bob", "erin"], merged_by: "dave", teams: [] }),
    change(3, { author: "carol", reviews: [{ login: "alice", state: "APPROVED", submitted_at: "x" }], risk: "destructive" }),
  ];

  it("matches a person as author, reviewer or the one who changed Keboola", () => {
    expect(filterChanges(changes, { ...NO_FILTER, person: "alice" }).map((c) => c.number)).toEqual([1, 3]);
    expect(filterChanges(changes, { ...NO_FILTER, person: "bob" }).map((c) => c.number)).toEqual([2]);
    expect(filterChanges(changes, { ...NO_FILTER, person: "erin" }).map((c) => c.number)).toEqual([2]);
    expect(filterChanges(changes, { ...NO_FILTER, person: "dave" }).map((c) => c.number)).toEqual([2]);
  });

  it("filters by team, risk (none = no risk label) and kind", () => {
    expect(filterChanges(changes, { ...NO_FILTER, team: "analytics" }).map((c) => c.number)).toEqual([1, 3]);
    expect(filterChanges(changes, { ...NO_FILTER, risk: "none" }).map((c) => c.number)).toEqual([2]);
    expect(filterChanges(changes, { ...NO_FILTER, kind: "drift" }).map((c) => c.number)).toEqual([2]);
  });
});

describe("sortPeople", () => {
  const people = [
    person("zed", { shipped: [{} as never, {} as never] }),
    person("amy"),
    person("bot", { bot: true, shipped: [{} as never, {} as never, {} as never] }),
  ];
  const attention: AttentionItem[] = [
    { kind: "x", severity: "high", title: "t", links: [], people: ["amy"] },
  ];

  it("defaults to names, automation last", () => {
    expect(sortPeople(people, "name", attention).map((p) => p.login)).toEqual(["amy", "zed", "bot"]);
  });

  it("sorts by the chosen column, ties by name", () => {
    expect(sortPeople(people, "shipped", attention).map((p) => p.login)).toEqual(["zed", "amy", "bot"]);
    expect(sortPeople(people, "attention", attention).map((p) => p.login)).toEqual(["amy", "zed", "bot"]);
  });
});

describe("personTimeline", () => {
  it("lists every event newest first with its link", () => {
    const p = person("alice", {
      shipped: [{ number: 1, title: "A", url: "u1", merged_at: "2026-12-02T10:00:00Z", apply_status: "ok" } as never],
      reviews: [{ pr: 2, url: "u2", state: "APPROVED", submitted_at: "2026-12-03T10:00:00Z", title: "B" }],
      direct_writes: [
        { time: "2026-12-01T10:00:00+00:00", command: "flow update", reason: "outage", user: null, outcome: "ok", login: "alice", follow_up_pr: null, follow_up_url: null },
      ],
    });
    const events = personTimeline(p);
    expect(events.map((e) => e.tag)).toEqual(["review", "merged", "direct write"]);
    expect(events[1].what).toContain("(applied)");
    expect(events[2].tone).toBe("amber");
  });
});

describe("formatAge", () => {
  it("shows hours under a day", () => {
    expect(formatAge(0.25)).toBe("6 h");
    expect(formatAge(3.46)).toBe("3.5 d");
    expect(formatAge(null)).toBe("—");
  });
});

describe("team selection in the URL", () => {
  it("keeps the period with the tab and the timeline", () => {
    expect(parseTeamSel("90d/people/padak")).toEqual({ tab: "people", person: "padak", days: 90 });
    expect(buildTeamSel({ tab: "report", person: null, days: 7 })).toBe("7d/report");
    expect(buildTeamSel({ tab: "attention", person: null, days: 28 })).toBeNull();
  });

  it("falls back to 28 days for old or unsupported links", () => {
    expect(parseTeamSel("people/padak")).toEqual({ tab: "people", person: "padak", days: 28 });
    expect(parseTeamSel("45d/report")).toEqual({ tab: "report", person: null, days: 28 });
    expect(parseTeamSel(null)).toEqual({ tab: "attention", person: null, days: 28 });
  });

  it("round-trips", () => {
    for (const s of [{ tab: "people", person: "a", days: 90 }, { tab: "changes", person: null, days: 28 }]) {
      expect(parseTeamSel(buildTeamSel(s))).toEqual(s);
    }
  });
});

describe("personTimeline merges", () => {
  it("lists PRs merged for others", () => {
    const p = person("sam", {
      merged_for_others: [{ number: 5, title: "X", url: "u5", merged_at: "2026-12-02T10:00:00Z" } as never],
    });
    expect(personTimeline(p).map((e) => e.tag)).toEqual(["merged for"]);
  });
});
