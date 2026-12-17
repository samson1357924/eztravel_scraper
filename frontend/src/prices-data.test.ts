import { describe, expect, it, vi } from "vitest"
import type { CalendarRow, TaskSpec } from "./api"
import { addDays, firstDay, intervalLabel, money } from "./format"
import { best, booking, dayInfo, monthDays, shiftMonth } from "./prices-data"

const quote: CalendarRow = {
  id: "a",task_id: "task",run_id:"run",origin:"TPE",destination:"KIX",source:"Ct",mode:"detail",
  departure_date:"2028-02-29",observed_at:"2027-12-01T00:00:00Z",currency:"TWD",verified:true,
  status:"price",price_minor:402005,low_minor:300000,complete:true,
}

describe("calendar", () => {
  it("calculates a current low from complete prices, excluding candidates and historical lows", () => {
    const candidate: CalendarRow = {...quote,source:"EzTravel",complete:false,price_minor:200000}
    expect(best([candidate, quote])).toEqual(quote)
    expect(dayInfo([candidate, quote],2)).toEqual({amount:402005,label:"4,020.05*"})
    expect(dayInfo([candidate],1)).toEqual({amount:undefined,label:"2,000*"})
    expect(dayInfo([quote],2).label).toEqual("4,020.05*")
  })
  it("distinguishes sold out from no observations", () => {
    const soldOut:CalendarRow = {...quote,status:"sold_out",price_minor:null}
    expect(best([soldOut])).toBeUndefined()
    expect(dayInfo([soldOut],1).label).toEqual("售完")
    expect(dayInfo([],1).label).toEqual("—")
    expect(money(null)).toEqual("—")
  })
  it("uses calendar dates over leap days, DST changes and year boundaries", () => {
    expect(monthDays("2028-02-01")).toHaveLength(29)
    expect(addDays("2028-02-29",1)).toEqual("2028-03-01")
    expect(addDays("2028-03-12",1)).toEqual("2028-03-13")
    expect(shiftMonth("2028-01-31",-1)).toEqual("2027-12-01")
  })
  it("uses the task timezone for rolling dates", () => {
    vi.useFakeTimers()
    try {
      vi.setSystemTime(new Date("2026-12-31T16:00:00Z"))
      expect(firstDay({timezone:"Asia/Taipei"} as TaskSpec)).toEqual("2027-01-01")
      expect(firstDay({timezone:"America/New_York"} as TaskSpec)).toEqual("2026-12-31")
      expect(firstDay({start_date:"2027-01-05"} as TaskSpec)).toEqual("2027-01-05")
    } finally {
      vi.useRealTimers()
    }
  })
  it("does not guess a rolling date for an unsupported server timezone", () => {
    expect(firstDay({timezone:"localtime"} as TaskSpec)).toBeNull()
    expect(firstDay({timezone:"Factory"} as TaskSpec)).toBeNull()
    expect(firstDay({timezone:"Factory",start_date:"2027-01-05"} as TaskSpec)).toEqual("2027-01-05")
  })
  it("keeps month navigation and rolling dates within four-digit years", () => {
    expect(shiftMonth("0001-01-01",-1)).toBeNull()
    expect(shiftMonth("9999-12-01",1)).toBeNull()
    expect(monthDays("0001-01-01")[0]).toEqual("0001-01-01")
    expect(monthDays("9999-12-01").at(-1)).toEqual("9999-12-31")
    expect(addDays("9999-12-31",1)).toBeNull()
  })
  it("uses the provider day-month-year link format", () => {
    expect(booking("TPE","KIX","2028-02-29")).toEqual("https://flight.eztravel.com.tw/tickets-oneway-tpe-kix/?outbounddate=29%2F02%2F2028")
  })
  it("only shortens exact intervals", () => {
    expect(intervalLabel(90)).toEqual("每 90 分鐘")
    expect(intervalLabel(120)).toEqual("每 2 小時")
    expect(intervalLabel(1440)).toEqual("每天")
    expect(intervalLabel(2880)).toEqual("每 2 天")
  })
})
