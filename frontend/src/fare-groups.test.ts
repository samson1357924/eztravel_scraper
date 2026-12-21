import { expect, it } from "vitest"
import type { components } from "./schema"
import { checkedBaggage, fareGroups, fareOptions, farePage } from "./fare-groups"

type Offer = components["schemas"]["CatalogOffer"]
const first = {
  departure_city: "TPE",
  departure_airport: "TSA",
  arrival_city: "AAA",
  arrival_airport: "AAA",
  airline: "XA",
  flight_number: "XA1",
  departure: "2028-01-01T10:00:00",
  arrival: "2028-01-01T13:00:00",
  stop_count: 0,
}
const second = {
  ...first,
  departure_city: "AAA",
  departure_airport: "AAA",
  arrival_city: "BBB",
  arrival_airport: "BBB",
  airline: "XB",
  flight_number: "XB2",
  departure: "2028-01-01T15:00:00",
  arrival: "2028-01-02T01:00:00",
  transfer_minutes: 120,
}
function offer(ordinal: number, extra: Partial<Offer> = {}): Offer {
  return {
    ordinal,
    source: "Ct",
    price_minor: 100,
    observed_at: "2027-01-01T00:00:00Z",
    kind: "connecting",
    itinerary: { kind: "connecting", legs: [first, second] },
    ...extra,
  }
}
const sources: components["schemas"]["CatalogSource"][] = [
  { source: "Ct", status: "partial", offer_count: 3, observed_at: null, truncated: false },
  { source: "EzTravel", status: "full", offer_count: 1, observed_at: null, truncated: false },
]
it("retains terms, computes coverage after filtering and compares exact prices", () => {
  const a = offer(1, { price_minor: "9007199254740993", checked_baggage: true })
  const b = offer(2, { price_minor: "9007199254740992", checked_baggage: false })
  const c = offer(1, { ...b, source: "EzTravel", refundable: true, checked_baggage: true, ordinal: 1 })
  const rows = [a, c, b]
  const [group] = fareGroups(rows, sources, {}, "price-desc")
  expect(group.offers).toEqual([b, c, a])
  expect(group.representative).toBe(b)
  expect(group.coverage).toBe("mixed")
  expect(fareGroups(rows, sources, { baggage: "yes" })[0].representative).toBe(c)
  expect(fareGroups(rows, sources, { source: "EzTravel" })[0].coverage).toBe("full")
  expect(fareGroups(rows, sources, { baggage: "no" })[0].coverage).toBe("candidate")
  expect(fareGroups(rows, [])[0].coverage).toBe("candidate")
})
it("keeps conflicts and codes unknown", () => {
  const rows = [
    offer(1, { baggage_code: 0 }),
    offer(2, { checked_baggage: false, baggage_evidence: "conflict" }),
    offer(3),
  ]
  expect(rows.map(checkedBaggage)).toEqual(["unknown", "unknown", "unknown"])
  expect(fareGroups(rows, [], { baggage: "no" })).toEqual([])
})
it("matches every leg airline and actual endpoints, separating differing and incomplete legs", () => {
  const rows = [
    offer(1),
    ...[{ flight_number: "XB3" }, { stop_count: 1 }, { flight_number: null }, { flight_number: null }].map(
      (patch, i) =>
        offer(i + 2, { itinerary: { kind: "connecting", legs: [first, { ...second, ...patch }] } }),
    ),
  ]
  expect(fareOptions(rows)).toEqual({ airlines: ["XA", "XB"], origins: ["TSA"], destinations: ["BBB"] })
  expect(
    fareGroups(rows, [], { origin: "TSA", destination: "BBB", airline: "XB", kind: "connecting" }),
  ).toHaveLength(5)
  expect(fareGroups(rows, [], { origin: "TPE" })).toEqual([])
})
it("uses local departure and final arrival dates and puts missing times last", () => {
  const rows = [
    offer(1),
    offer(2, {
      kind: "unknown",
      itinerary: null,
      flight: { departure: "2028-01-01T11:00:00+09:00", arrival: "2028-01-01T23:30:00" },
    }),
    offer(3, { kind: "unknown", itinerary: null }),
    offer(4, { kind: "unknown", itinerary: null }),
  ]
  for (const sort of ["departure-asc", "arrival-desc"] as const)
    expect(fareGroups(rows, [], {}, sort).map((g) => g.representative.ordinal)).toEqual([1, 2, 3, 4])
  for (const sort of ["departure-desc", "arrival-asc"] as const)
    expect(fareGroups(rows, [], {}, sort).map((g) => g.representative.ordinal)).toEqual([2, 1, 3, 4])
})
it("pages 1000 ties without loss under reordered input", () => {
  const rows = Array.from({ length: 1000 }, (_, i) => offer(i + 1, { kind: "unknown", itinerary: null }))
  const groups = fareGroups(rows, [])
  const reversed = fareGroups(rows.reverse(), [])
  const keys = Array.from({ length: 40 }, (_, i) => farePage(i % 2 ? groups : reversed, i + 1, 25).items)
    .flat()
    .map((g) => g.key)
  expect(new Set(keys).size).toBe(1000)
  expect(keys).toEqual(groups.map((g) => g.key))
  expect(farePage([], 40, 25)).toEqual({ items: [], page: 1, pages: 1 })
})
it("uses saved weights and respects independent checked baggage evidence", () => {
  expect(checkedBaggage(offer(1, { baggage_kg: 20 }))).toBe("yes")
  expect(checkedBaggage(offer(2, { baggage_kg: 20, baggage_evidence: "conflict" }))).toBe("unknown")
  expect(
    checkedBaggage(
      offer(3, { checked_baggage: false, baggage_evidence: "tag", condition_status: "conflict" }),
    ),
  ).toBe("no")
})
