import { api, type FareScope } from "./api";
import type { components } from "./schema";

type Page = components["schemas"]["FareCatalogPage"];
type CatalogSource = Page["sources"][number];

const CATALOG_TIMEOUT_MS = 30_000;
const SNAPSHOT_PATTERN = /^[0-9a-f]{64}$/;
const PRICE_STRING_PATTERN = /^[1-9][0-9]{0,18}$/;
const MAX_INT64 = 9223372036854775807n;
const SOURCE_NAMES = new Set<CatalogSource["source"]>(["Ct", "EzTravel"]);
const SOURCE_STATUSES = new Set<CatalogSource["status"]>([
  "full",
  "partial",
  "truncated",
  "summary_only",
  "pruned",
  "missing",
]);
const OFFER_STATUSES = new Set<CatalogSource["status"]>([
  "full",
  "partial",
  "truncated",
]);

function abortError(signal: AbortSignal): unknown {
  return signal.reason ?? new DOMException("Aborted", "AbortError");
}

function parsePositiveMinor(value: unknown): bigint | null {
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value <= 0) return null;
    return BigInt(value);
  }
  if (typeof value === "string") {
    if (!PRICE_STRING_PATTERN.test(value)) return null;
    const parsed = BigInt(value);
    if (parsed > MAX_INT64) return null;
    return parsed;
  }
  return null;
}

function sameSources(a: Page["sources"], b: Page["sources"]): boolean {
  if (a.length !== b.length) return false;
  return a.every((left, index) => {
    const right = b[index];
    return (
      left.source === right.source &&
      left.status === right.status &&
      left.observed_at === right.observed_at &&
      left.offer_count === right.offer_count &&
      left.truncated === right.truncated
    );
  });
}

function validateSources(sources: Page["sources"], fail: () => never): void {
  if (sources.length < 1 || sources.length > 2) fail();
  const names = new Set<string>();
  for (const source of sources) {
    if (
      !source ||
      !SOURCE_NAMES.has(source.source) ||
      names.has(source.source) ||
      !SOURCE_STATUSES.has(source.status) ||
      typeof source.truncated !== "boolean" ||
      (source.observed_at !== null && typeof source.observed_at !== "string")
    ) {
      fail();
    }
    names.add(source.source);
    if (source.status === "missing") {
      // A failed search has an observation time even when no list was saved.
      if (source.offer_count !== null || source.truncated) fail();
    } else if (source.status === "summary_only") {
      if (
        source.offer_count !== null ||
        source.truncated !== false ||
        source.observed_at === null
      ) {
        fail();
      }
    } else {
      if (
        source.observed_at === null ||
        !Number.isInteger(source.offer_count) ||
        source.offer_count! < 0 ||
        source.offer_count! > 500
      ) {
        fail();
      }
      if (source.status === "truncated" && !source.truncated) fail();
      if (
        (source.status === "full" || source.status === "partial") &&
        source.truncated
      ) {
        fail();
      }
    }
  }
}

async function raceAbort<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) throw abortError(signal);
  let onAbort!: () => void;
  const aborted = new Promise<never>((_, reject) => {
    onAbort = () => reject(abortError(signal));
    signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    return await Promise.race([promise, aborted]);
  } finally {
    signal.removeEventListener("abort", onAbort);
  }
}

/** Load a complete bounded snapshot; never return a partially assembled catalog. */
export async function loadCatalog(
  id: string,
  run: string,
  day: string,
  version: number,
  signal: AbortSignal,
  scope?: FareScope,
): Promise<Page> {
  function fail(): never {
    throw new Error("Catalog changed or is invalid");
  }
  const controller = new AbortController();
  const onCallerAbort = () => controller.abort(abortError(signal));
  if (signal.aborted) throw abortError(signal);
  signal.addEventListener("abort", onCallerAbort, { once: true });
  const timer = setTimeout(() => {
    controller.abort(new DOMException("Catalog load timed out", "TimeoutError"));
  }, CATALOG_TIMEOUT_MS);
  const checkAbort = () => {
    if (controller.signal.aborted) throw abortError(controller.signal);
  };
  try {
    const scopeFiltered = scope === "direct" || scope === "connecting";
    let first: Page | undefined;
    let firstSnapshot: string | undefined;
    const offers: Page["offers"] = [];
    const seen = new Set<string>();
    const countsBySource = new Map<CatalogSource["source"], number>();
    for (let offset = 0; offset < 1000; offset += 100) {
      checkAbort();
      const page = await raceAbort(
        api.catalog(id, run, day, version, offset, controller.signal, {
          limit: 100,
          snapshot: offset === 0 ? undefined : firstSnapshot,
          scope,
        }),
        controller.signal,
      );
      checkAbort();
      if (
        page.task_id !== id ||
        page.run_id !== run ||
        page.departure_date !== day ||
        page.offset !== offset ||
        page.limit !== 100 ||
        !Number.isInteger(page.total) ||
        page.total < 0 ||
        page.total > 1000 ||
        typeof page.snapshot !== "string" ||
        !SNAPSHOT_PATTERN.test(page.snapshot) ||
        !Array.isArray(page.sources) ||
        !Array.isArray(page.offers)
      ) {
        fail();
      }
      if (!first) {
        validateSources(page.sources, fail);
        first = page;
        firstSnapshot = page.snapshot;
      } else if (
        page.total !== first.total ||
        page.snapshot !== first.snapshot ||
        !sameSources(page.sources, first.sources)
      ) {
        fail();
      }
      if (page.offers.length !== Math.min(100, page.total - offset)) fail();
      for (const offer of page.offers) {
        const source = page.sources.find((s) => s.source === offer.source);
        if (
          !source ||
          !OFFER_STATUSES.has(source.status) ||
          // Dedicated legacy searches may lack itinerary evidence.
          (scopeFiltered && offer.kind !== scope && offer.kind !== "unknown") ||
          offer.observed_at !== source.observed_at ||
          !Number.isSafeInteger(offer.ordinal) ||
          offer.ordinal < 0
        ) {
          fail();
        }
        const key = `${offer.source}:${offer.ordinal}`;
        if (seen.has(key)) fail();
        seen.add(key);
        const amount = parsePositiveMinor(offer.price_minor);
        if (
          amount === null ||
          source.offer_count == null ||
          offer.ordinal >= source.offer_count
        ) {
          fail();
        }
        const previous = offers.at(-1);
        if (previous) {
          const prevAmount = parsePositiveMinor(previous.price_minor)!;
          if (
            prevAmount > amount ||
            (prevAmount === amount &&
              (previous.source > offer.source ||
                (previous.source === offer.source &&
                  previous.ordinal >= offer.ordinal)))
          ) {
            fail();
          }
        }
        countsBySource.set(
          offer.source,
          (countsBySource.get(offer.source) ?? 0) + 1,
        );
        offers.push(offer);
      }
      if (offers.length === page.total) break;
    }
    if (!first || offers.length !== first.total) return fail();
    let expectedTotal = 0;
    for (const source of first.sources) {
      if (OFFER_STATUSES.has(source.status)) {
        const loaded = countsBySource.get(source.source) ?? 0;
        expectedTotal += source.offer_count!;
        if (scopeFiltered ? loaded > source.offer_count! : loaded !== source.offer_count!) {
          fail();
        }
      }
    }
    if (scopeFiltered ? offers.length > expectedTotal : expectedTotal !== first.total) {
      fail();
    }
    checkAbort();
    return { ...first, offers };
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", onCallerAbort);
  }
}
