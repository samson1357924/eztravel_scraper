import { api } from "./api";
import type { components } from "./schema";

type Page = components["schemas"]["FareCatalogPage"];

/** Load a complete bounded snapshot; never return a partially assembled catalog. */
export async function loadCatalog(
  id: string,
  run: string,
  day: string,
  version: number,
  signal: AbortSignal,
): Promise<Page> {
  const fail = (): never => {
    throw new Error("Catalog changed or is invalid");
  };
  const checkAbort = () => {
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  };
  let first: Page | undefined;
  const offers: Page["offers"] = [];
  const seen = new Set<string>();
  for (let offset = 0; offset < 1000; offset += 100) {
    checkAbort();
    const page = await api.catalog(id, run, day, version, offset, signal, 100);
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
      !Array.isArray(page.sources) ||
      !Array.isArray(page.offers)
    )
      fail();
    if (!first) first = page;
    else if (
      page.total !== first.total ||
      JSON.stringify(page.sources) !== JSON.stringify(first.sources)
    )
      fail();
    if (page.offers.length !== Math.min(100, page.total - offset)) fail();
    for (const offer of page.offers) {
      const source = page.sources.find((s) => s.source === offer.source);
      if (
        !source ||
        !["full", "partial", "truncated"].includes(source.status) ||
        offer.observed_at !== source.observed_at ||
        !Number.isSafeInteger(offer.ordinal) ||
        offer.ordinal < 0
      )
        fail();
      const key = `${offer.source}:${offer.ordinal}`;
      if (seen.has(key)) fail();
      seen.add(key);
      const previous = offers.at(-1);
      if (
        !/^\d+$/.test(String(offer.price_minor)) ||
        (typeof offer.price_minor === "number" &&
          !Number.isSafeInteger(offer.price_minor)) ||
        BigInt(offer.price_minor) <= 0n ||
        BigInt(offer.price_minor) > 9223372036854775807n ||
        source?.offer_count == null ||
        offer.ordinal >= source!.offer_count!
      )
        fail();
      if (previous) {
        const a = BigInt(previous.price_minor),
          b = BigInt(offer.price_minor);
        if (
          a > b ||
          (a === b &&
            (previous.source > offer.source ||
              (previous.source === offer.source &&
                previous.ordinal >= offer.ordinal)))
        )
          fail();
      }
      offers.push(offer);
    }
    if (offers.length === page.total) break;
  }
  if (!first || offers.length !== first.total) return fail();
  const names = new Set<string>();
  let count = 0;
  if (first.sources.length < 1 || first.sources.length > 2) fail();
  for (const source of first.sources) {
    if (!["Ct", "EzTravel"].includes(source.source) || names.has(source.source))
      fail();
    names.add(source.source);
    if (["full", "partial", "truncated"].includes(source.status)) {
      if (
        !Number.isInteger(source.offer_count) ||
        source.offer_count! < 0 ||
        source.offer_count! > 500
      )
        fail();
      count += source.offer_count!;
      if (
        offers.filter((o) => o.source === source.source).length !==
        source.offer_count
      )
        fail();
    }
  }
  if (count !== first.total) fail();
  checkAbort();
  return { ...first, offers };
}
