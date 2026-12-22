import type { components } from "./schema"

type Offer = components["schemas"]["CatalogOffer"]
type Source = components["schemas"]["CatalogSource"]
type Baggage = "yes" | "no" | "unknown"

export interface FareFilters {
  kind?: Offer["kind"] | ""
  source?: Offer["source"] | ""
  airline?: string
  origin?: string
  destination?: string
  baggage?: Baggage | ""
}
export type FareSort = `${"price" | "departure" | "arrival"}-${"asc" | "desc"}`
export interface FareGroup {
  key: string
  offers: Offer[]
  representative: Offer
  coverage: "full" | "mixed" | "mixed_truncated" | "partial_truncated" | "truncated" | "candidate"
}

// A carry-on disagreement need not invalidate independently checked baggage.
export function baggageConflict(o: Pick<Offer, "baggage_evidence" | "condition_status">) {
  const confirmed = o.baggage_evidence === "detail" || o.baggage_evidence === "tag"
  return o.baggage_evidence === "conflict" || (o.condition_status === "conflict" && !confirmed)
}

export function checkedBaggage(o: Pick<Offer, "baggage_evidence" | "condition_status" | "baggage_kg" | "checked_baggage">): Baggage {
  if (baggageConflict(o)) return "unknown"
  if ((o.baggage_kg ?? 0) > 0) return o.checked_baggage === false ? "unknown" : "yes"
  if (o.checked_baggage == null) return "unknown"
  return o.checked_baggage ? "yes" : "no"
}

function attributes(o: Offer) {
  const legs = o.itinerary?.legs ?? []
  const carriers = legs.length ? legs.map((l) => l.airline) : [o.flight?.airline]
  return {
    airlines: carriers.filter((s): s is string => !!s),
    hasUnknownAirline: carriers.length === 0 || carriers.some((s) => !s),
    origin: legs[0]?.departure_airport,
    destination: legs.at(-1)?.arrival_airport,
  }
}

export function fareOptions(offers: readonly Offer[]) {
  const rows = offers.map(attributes)
  const sorted = (items: (string | undefined)[], includeUnknown: boolean) => {
    const values = [...new Set(items.filter((s): s is string => !!s))].sort()
    return includeUnknown ? [...values, "unknown"] : values
  }
  return {
    airlines: sorted(rows.flatMap((r) => r.airlines), rows.some((r) => r.hasUnknownAirline)),
    origins: sorted(rows.map((r) => r.origin), rows.some((r) => !r.origin)),
    destinations: sorted(rows.map((r) => r.destination), rows.some((r) => !r.destination)),
  }
}

function canonicalFlightNumber(airline: string, flightNumber: string): string {
  // Numeric carrier codes can also be the leading digits of an unprefixed flight.
  if (!/[A-Z]/.test(airline) || !flightNumber.startsWith(airline)) return flightNumber
  const number = flightNumber.slice(airline.length)
  return /^\d{1,4}[A-Z]?$/.test(number) ? number : flightNumber
}

function identity(o: Offer) {
  const legs = o.itinerary?.legs
  // Source and ordinal uniquely identify an offer within this catalog.
  // Legs with stop_count > 0 omit intermediate stop identities, so keep them separate.
  if (
    !legs?.length ||
    o.kind === "unknown" ||
    o.itinerary?.kind !== o.kind ||
    legs.some(
      (l, i) =>
        !l.airline ||
        !l.flight_number ||
        !l.departure_airport ||
        !l.arrival_airport ||
        !l.departure ||
        !l.arrival ||
        l.stop_count == null ||
        l.stop_count > 0 ||
        (i > 0 && l.transfer_minutes == null),
    )
  )
    return JSON.stringify([o.source, o.ordinal])
  return JSON.stringify([
    o.kind,
    legs.map((l, i) => [
      l.departure_airport,
      l.arrival_airport,
      l.airline,
      canonicalFlightNumber(l.airline!, l.flight_number!),
      l.departure,
      l.arrival,
      l.stop_count,
      ...(i > 0 ? [l.transfer_minutes] : []),
    ]),
  ])
}

function compare(a: string | bigint, b: string | bigint) {
  return a < b ? -1 : a > b ? 1 : 0
}

function price(a: Offer, b: Offer) {
  return compare(BigInt(a.price_minor), BigInt(b.price_minor))
}

// Compare local calendar values including rollover days without converting to UTC.
function local(o: Offer, field: "departure" | "arrival") {
  const legs = o.itinerary?.legs
  const time = legs?.length
    ? field === "departure"
      ? legs[0].departure
      : legs.at(-1)?.arrival
    : o.flight?.[field]
  return time?.match(/^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?/)?.[0].padEnd(19, ":00")
}

export function fareGroups(
  offers: readonly Offer[],
  sources: readonly Source[],
  filters: FareFilters = {},
  sort: FareSort = "price-asc",
): FareGroup[] {
  const buckets = new Map<string, Offer[]>()
  for (const o of offers) {
    const a = attributes(o)
    const matchAirline = !filters.airline
      ? true
      : filters.airline === "unknown"
        ? a.hasUnknownAirline
        : a.airlines.includes(filters.airline)
    const matchOrigin = !filters.origin
      ? true
      : filters.origin === "unknown"
        ? !a.origin
        : a.origin === filters.origin
    const matchDestination = !filters.destination
      ? true
      : filters.destination === "unknown"
        ? !a.destination
        : a.destination === filters.destination
    if (
      (filters.kind && filters.kind !== o.kind) ||
      (filters.source && filters.source !== o.source) ||
      !matchAirline ||
      !matchOrigin ||
      !matchDestination ||
      (filters.baggage && checkedBaggage(o) !== filters.baggage)
    )
      continue
    const key = identity(o)
    const bucket = buckets.get(key)
    if (bucket) bucket.push(o)
    else buckets.set(key, [o])
  }
  const full = new Set(sources.filter((s) => s.status === "full" && !s.truncated).map((s) => s.source))
  const truncated = new Set(sources.filter((s) => s.status === "truncated" || s.truncated).map((s) => s.source))
  const groups: FareGroup[] = Array.from(buckets, ([key, offers]) => {
    offers.sort((a, b) => price(a, b) || compare(a.source, b.source) || a.ordinal - b.ordinal)
    const fullCount = offers.filter((o) => full.has(o.source)).length
    const hasTruncated = offers.some((o) => truncated.has(o.source))
    const hasPartial = offers.some((o) => !full.has(o.source) && !truncated.has(o.source))
    const coverage: FareGroup["coverage"] =
      fullCount === offers.length
        ? "full"
        : fullCount > 0
          ? hasTruncated
            ? "mixed_truncated"
            : "mixed"
          : hasTruncated
            ? hasPartial
              ? "partial_truncated"
              : "truncated"
            : "candidate"
    return {
      key,
      offers,
      representative: offers[0],
      coverage,
    }
  })
  const direction = sort.endsWith("asc") ? 1 : -1
  return groups.sort((a, b) => {
    const x = a.representative,
      y = b.representative
    if (sort.startsWith("price")) return direction * price(x, y) || compare(a.key, b.key)
    const field = sort.startsWith("departure") ? "departure" : "arrival"
    const left = local(x, field),
      right = local(y, field)
    if (!!left !== !!right) return left ? -1 : 1
    return direction * compare(left ?? "", right ?? "") || price(x, y) || compare(a.key, b.key)
  })
}

export function farePage(groups: readonly FareGroup[], page: number, pageSize: number) {
  const pages = Math.max(1, Math.ceil(groups.length / pageSize))
  page = Math.min(pages, Math.max(1, page))
  return { items: groups.slice((page - 1) * pageSize, page * pageSize), page, pages }
}
