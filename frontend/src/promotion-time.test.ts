import { expect, it } from "vitest"
import { promotionInstant, promotionMinute } from "./promotion-time"

const taipei = "Asia/Taipei"
const eastern = "America/New_York"

it.each([
  [taipei, "2028-03-01T00:00", "2028-02-29T16:00:00.000Z"],
  ["Asia/Kathmandu", "2028-03-01T00:00", "2028-02-29T18:15:00.000Z"],
  [eastern, "2026-03-08T03:00", "2026-03-08T07:00:00.000Z"],
])("round trips a wall minute in %s", (zone, local, utc) => {
  expect(promotionInstant(local, zone)).toBe(utc)
  expect(promotionMinute(utc, zone)).toBe(local)
})

it("rejects skipped and repeated minutes", () => {
  expect(promotionInstant("2026-03-08T02:30", eastern)).toBeNull()
  expect(promotionInstant("2026-11-01T01:30", eastern)).toBeNull()
  expect(promotionInstant("2026-04-05T01:45", "Australia/Lord_Howe")).toBeNull()
})

it("keeps the second occurrence and original precision until edited", () => {
  const original = "2026-11-01T01:30:43.123456-05:00"
  const local = promotionMinute(original, eastern)
  expect(local).toBe("2026-11-01T01:30")
  expect(promotionInstant(local, eastern, original)).toBe("2026-11-01T06:30:43.123456Z")
  expect(promotionInstant("2026-11-01T01:31", eastern, original)).toBeNull()
  expect(promotionInstant("2026-11-01T02:00", eastern, original)).toBe("2026-11-01T07:00:00.000Z")
})

it("rejects invalid calendar values, missing offsets and invalid zones", () => {
  for (const local of ["", "2026-02-29T12:00", "2026-01-01T24:00"]) {
    expect(promotionInstant(local, taipei)).toBeNull()
    expect(promotionMinute(local + "Z", taipei)).toBe("")
  }
  const local = "2026-01-01T00:00"
  expect(promotionMinute(local, taipei)).toBe("")
  for (const zone of ["", "Invalid/Zone", "+08:00"]) {
    expect(promotionInstant(local, zone)).toBeNull()
    expect(promotionMinute(local + "Z", zone)).toBe("")
  }
})
