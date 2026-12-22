import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "./api";
import { loadCatalog } from "./catalog-loader";
import type { components } from "./schema";

type Page = components["schemas"]["FareCatalogPage"];
const stamp = "2026-01-01T00:00:00+00:00";
const SNAPSHOT = "a".repeat(64);
function fixture(count = 1000): Page {
  return {
    task_id: "task",
    run_id: "run",
    departure_date: "2026-02-01",
    offset: 0,
    limit: 100,
    total: count,
    snapshot: SNAPSHOT,
    sources: [
      {
        source: "Ct",
        status: "full",
        observed_at: stamp,
        offer_count: Math.min(count, 500),
        truncated: false,
      },
      ...(count > 500
        ? [
            {
              source: "EzTravel" as const,
              status: "full" as const,
              observed_at: stamp,
              offer_count: count - 500,
              truncated: false,
            },
          ]
        : []),
    ],
    offers: Array.from({ length: count }, (_, ordinal) => ({
      source: ordinal < 500 ? "Ct" : "EzTravel",
      ordinal: ordinal % 500,
      observed_at: stamp,
      price_minor: 100,
      kind: "direct",
    })),
  };
}
const args = (signal = new AbortController().signal, scope?: "all" | "direct" | "connecting") =>
  ["task", "run", "2026-02-01", 7, signal, scope] as const;
function serve(page: Page, mutate?: (part: Page, offset: number) => void) {
  return vi
    .spyOn(api, "catalog")
    .mockImplementation(async (_id, _run, _day, _version, offset) => {
      const part = structuredClone({
        ...page,
        offset,
        offers: page.offers.slice(offset, offset + 100),
      });
      mutate?.(part, offset);
      return part;
    });
}
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
describe("loadCatalog", () => {
  it("loads 1000 tied fares in ten sequential pages with snapshot and scope options", async () => {
    const spy = serve(fixture());
    const result = await loadCatalog(...args(new AbortController().signal, "all"));
    expect(result.offers).toHaveLength(1000);
    expect(result.offers.map((o) => o.ordinal)).toEqual(
      Array.from({ length: 1000 }, (_, i) => i % 500),
    );
    expect(spy).toHaveBeenCalledTimes(10);
    expect(spy.mock.calls.map((c) => [c[3], c[4], c[6]])).toEqual(
      Array.from({ length: 10 }, (_, i) => [
        7,
        i * 100,
        { limit: 100, snapshot: i === 0 ? undefined : SNAPSHOT, scope: "all" },
      ]),
    );
  });
  it("supports independent concurrent reads", async () => {
    serve(fixture(201));
    const [a, b] = await Promise.all([
      loadCatalog(...args()),
      loadCatalog(...args()),
    ]);
    expect(a.offers).toHaveLength(201);
    expect(b).toEqual(a);
    expect(b.offers).not.toBe(a.offers);
  });
  it.each(["status", "pruned", "snapshot", "duplicate", "order", "count"])(
    "rejects changed %s",
    async (kind) => {
      serve(fixture(201), (page, offset) => {
        if (offset !== 100) return;
        if (kind === "status") page.sources[0].status = "partial";
        if (kind === "pruned") page.sources[0].status = "pruned";
        if (kind === "snapshot") page.snapshot = "b".repeat(64);
        if (kind === "duplicate") page.offers[0].ordinal = 0;
        if (kind === "order") page.offers[0].price_minor = 1;
        if (kind === "count") page.total--;
      });
      await expect(loadCatalog(...args())).rejects.toThrow();
    },
  );
  it("compares source metadata independent of JSON property key order", async () => {
    serve(fixture(150), (page, offset) => {
      if (offset === 100) {
        const s = page.sources[0];
        page.sources = [
          {
            truncated: s.truncated,
            offer_count: s.offer_count,
            observed_at: s.observed_at,
            status: s.status,
            source: s.source,
          },
        ];
      }
    });
    expect((await loadCatalog(...args())).offers).toHaveLength(150);
  });
  it.each([
    ["oversize catalog", (p: Page) => { p.total = 1001; }],
    ["excess source count", (p: Page) => { p.sources[0].offer_count = 501; }],
    ["unknown status", (p: Page) => { (p.sources[0] as { status: string }).status = "bogus"; }],
    ["summary_only with count", (p: Page) => {
      p.sources[0] = { source: "Ct", status: "summary_only", observed_at: stamp, offer_count: 1, truncated: false };
    }],
    ["missing with count", (p: Page) => {
      p.sources[0] = { source: "Ct", status: "missing", observed_at: null, offer_count: 0, truncated: false };
    }],
    ["pruned with null count", (p: Page) => {
      p.sources[0] = { source: "Ct", status: "pruned", observed_at: stamp, offer_count: null, truncated: false };
    }],
    ["full marked truncated", (p: Page) => { p.sources[0].truncated = true; }],
    ["truncated unmarked", (p: Page) => { p.sources[0].status = "truncated"; p.sources[0].truncated = false; }],
    ["leading-zero price", (p: Page) => { (p.offers[0] as { price_minor: unknown }).price_minor = "0100"; }],
    ["array price", (p: Page) => { (p.offers[0] as { price_minor: unknown }).price_minor = [100]; }],
    ["int64 overflow", (p: Page) => { p.offers[0].price_minor = "9223372036854775808"; }],
    ["oversize price", (p: Page) => { p.offers[0].price_minor = "1".repeat(1000); }],
    ["zero string price", (p: Page) => { (p.offers[0] as { price_minor: unknown }).price_minor = "0"; }],
    ["invalid snapshot", (p: Page) => { p.snapshot = "not-a-hash"; }],
  ])("rejects %s", async (_label, mutate) => {
    const page = fixture(1);
    mutate(page);
    serve(page);
    await expect(loadCatalog(...args())).rejects.toThrow();
  });
  it("preserves the int64 price limit without rounding", async () => {
    const page = fixture(1);
    page.offers[0].price_minor = "9223372036854775807";
    serve(page);
    expect(await loadCatalog(...args())).toEqual(page);
  });
  it("propagates catalog_snapshot_changed without returning partial results", async () => {
    serve(fixture(201), (_page, offset) => {
      if (offset) throw new ApiError(409, "conflict", "catalog_snapshot_changed");
    });
    await expect(loadCatalog(...args())).rejects.toMatchObject({
      status: 409,
      code: "catalog_snapshot_changed",
    });
  });
  it("rejects when aborted during a page read", async () => {
    const controller = new AbortController();
    const spy = serve(fixture(201), (_page, offset) => {
      if (!offset) controller.abort();
    });
    await expect(loadCatalog(...args(controller.signal))).rejects.toMatchObject(
      { name: "AbortError" },
    );
    expect(spy).toHaveBeenCalledTimes(1);
  });
  it("aborts on overall timeout when page 2 stalls", async () => {
    vi.useFakeTimers();
    const page = fixture(201);
    vi.spyOn(api, "catalog").mockImplementation(async (_id, _run, _day, _version, offset) => {
      if (offset === 100) return new Promise(() => {});
      return structuredClone({ ...page, offset, offers: page.offers.slice(offset, offset + 100) });
    });
    const promise = loadCatalog(...args());
    const assertion = expect(promise).rejects.toMatchObject({ name: "TimeoutError" });
    await vi.advanceTimersByTimeAsync(30_000);
    await assertion;
  });
  it("accepts empty and summary-only sources", async () => {
    const page = fixture(0);
    page.sources = [
      {
        source: "Ct",
        status: "summary_only",
        observed_at: stamp,
        offer_count: null,
        truncated: false,
      },
    ];
    serve(page);
    expect((await loadCatalog(...args())).offers).toEqual([]);
  });
  it.each([null, stamp])("keeps the other source when a missing source was observed at %s", async (observed_at) => {
    const page = fixture(101);
    page.sources.push({ source: "EzTravel", status: "missing", observed_at, offer_count: null, truncated: false });
    serve(page);
    expect(await loadCatalog(...args())).toEqual(page);
  });
  it("keeps previously truncated pruned counts out of the offered total", async () => {
    const page = fixture(101);
    page.sources.push({ source: "EzTravel", status: "pruned", observed_at: stamp, offer_count: 500, truncated: true });
    serve(page);
    expect(await loadCatalog(...args())).toEqual(page);
  });
  it("rejects known kinds outside the requested scope but preserves legacy unknowns", async () => {
    const page = fixture(2);
    page.sources[0].status = "partial";
    page.offers[1].kind = "unknown";
    serve(page);
    expect(await loadCatalog(...args(undefined, "direct"))).toEqual(page);
    await expect(loadCatalog(...args(undefined, "connecting"))).rejects.toThrow();
  });
  it("allows scope-filtered counts below unfiltered source offer_count", async () => {
    const page = fixture(1);
    page.sources[0].offer_count = 3;
    serve(page);
    const result = await loadCatalog(...args(new AbortController().signal, "direct"));
    expect(result.offers).toHaveLength(1);
    await expect(loadCatalog(...args(new AbortController().signal, "all"))).rejects.toThrow();
  });
});
