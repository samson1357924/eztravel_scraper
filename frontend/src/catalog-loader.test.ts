import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { loadCatalog } from "./catalog-loader";
import type { components } from "./schema";

type Page = components["schemas"]["FareCatalogPage"];
const stamp = "2026-01-01T00:00:00+00:00";
function fixture(count = 1000): Page {
  return {
    task_id: "task",
    run_id: "run",
    departure_date: "2026-02-01",
    offset: 0,
    limit: 100,
    total: count,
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
const args = (signal = new AbortController().signal) =>
  ["task", "run", "2026-02-01", 7, signal] as const;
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
afterEach(() => vi.restoreAllMocks());
describe("loadCatalog", () => {
  it("loads 1000 tied fares in ten sequential pages with the requested version", async () => {
    const spy = serve(fixture());
    const result = await loadCatalog(...args());
    expect(result.offers).toHaveLength(1000);
    expect(result.offers.map((o) => o.ordinal)).toEqual(
      Array.from({ length: 1000 }, (_, i) => i % 500),
    );
    expect(spy).toHaveBeenCalledTimes(10);
    expect(spy.mock.calls.map((c) => [c[3], c[4], c[6]])).toEqual(
      Array.from({ length: 10 }, (_, i) => [7, i * 100, 100]),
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
  it.each(["status", "pruned", "duplicate", "order", "count"])(
    "rejects changed %s",
    async (kind) => {
      serve(fixture(201), (page, offset) => {
        if (offset !== 100) return;
        if (kind === "status") page.sources[0].status = "partial";
        if (kind === "pruned") page.sources[0].status = "pruned";
        if (kind === "duplicate") page.offers[0].ordinal = 0;
        if (kind === "order") page.offers[0].price_minor = 1;
        if (kind === "count") page.total--;
      });
      await expect(loadCatalog(...args())).rejects.toThrow();
    },
  );
  it("propagates a page error without returning partial results", async () => {
    serve(fixture(201), (_page, offset) => {
      if (offset) throw new Error("pruned");
    });
    await expect(loadCatalog(...args())).rejects.toThrow("pruned");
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
});
