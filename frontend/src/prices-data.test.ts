import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import Prices from "./Prices"
import { describe, expect, it, vi } from "vitest"
import type { CalendarRow, Task, TaskSpec } from "./api"
import { addDays, firstDay, intervalLabel, money } from "./format"
import { best, booking, calendarView, dayInfo, hasCoverageGap, isStale, monthDays, shiftMonth } from "./prices-data"

const quote: CalendarRow = {
  id: "a",task_id: "task",run_id:"run",origin:"TPE",destination:"KIX",source:"Ct",mode:"detail",
  departure_date:"2028-02-29",observed_at:"2027-12-01T00:00:00Z",currency:"TWD",verified:true,
  status:"price",price_minor:402005,low_minor:300000,complete:true,
}

describe("calendar", () => {
  it("keeps cents exact through display and comparison across the safe integer boundary", () => {
    expect(money(1)).toBe("0.01")
    expect(money(Number.MAX_SAFE_INTEGER)).toBe("90,071,992,547,409.91")
    expect(money("9223372036854775807")).toBe("92,233,720,368,547,758.07")
    const amounts = ["9223372036854775807", "9223372036854775806", "9999999999999999"]
    const rows = amounts.map(price_minor => ({...quote, price_minor}))
    expect(best(rows.slice(0,2))).toBe(rows[1])
    expect(best(rows)).toBe(rows[2])
    expect(best([...rows,quote])).toBe(quote)
  })
  it("checks inclusive calendar and detail freshness separately", () => {
    const time = Date.parse(quote.observed_at)
    expect(isStale(quote,60,time + 3600000)).toBe(false)
    expect(isStale(quote,60,time + 3600001)).toBe(true)
    expect(isStale(quote,60,time - 1)).toBe(true)
    const calendar: CalendarRow = {...quote,mode:"calendar"}
    expect(isStale(calendar,60,time + 7 * 86400000)).toBe(false)
    expect(isStale(calendar,60,time + 7 * 86400000 + 1)).toBe(true)
  })
  it("marks expired rows without mutating history and ignores synthetic timestamps", () => {
    const fresh: CalendarRow = {...quote,source:"EzTravel",price_minor:500000,observed_at:"2027-12-01T02:00:00Z"}
    const missing: CalendarRow = {...quote,id:"missing:1:Ct:2028-03-01",departure_date:"2028-03-01",
      status:"missing",price_minor:null,complete:false,observed_at:"2027-12-01T02:10:00Z"}
    const now = Date.parse(missing.observed_at)
    const view = calendarView([quote,fresh,missing],60,"2028-02-28",now)
    expect(view.stale).toBe(1)
    expect(view.updated).toBe(fresh.observed_at)
    expect(view.low).toBe(fresh)
    const rows = view.days.get(quote.departure_date)!
    expect(dayInfo(rows,2).label).toBe("5,000*")
    expect(dayInfo([rows[0]],1).label).toBe("過期*")
    expect(rows[0].low_minor).toBe(quote.low_minor)
    expect(quote.price_minor).toBe(402005)
    expect(calendarView([missing],60,"2028-02-28",now).updated).toBeNull()
    expect(calendarView([fresh],60,"2028-03-01",now).low).toBeUndefined()
    expect(calendarView([fresh],60,null,now).low).toBeUndefined()
  })
  it("counts distinct sources on each day and notices an absent date", () => {
    const days = new Map([[quote.departure_date, [quote,quote]]])
    expect(hasCoverageGap(days,"2028-02-29","2028-02-29",2)).toBe(true)
    expect(dayInfo([quote,quote],2).label).toContain("*")
    days.set(quote.departure_date,[quote,{...quote,source:"EzTravel"}])
    expect(hasCoverageGap(days,"2028-02-29","2028-02-29",2)).toBe(false)
    expect(hasCoverageGap(days,"2028-02-29","2028-03-01",2)).toBe(true)
  })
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

it("marks only upcoming lowest fares when the task zone has crossed midnight", () => {
  vi.useFakeTimers()
  const client = new QueryClient()
  try {
    const now = "2028-02-28T16:01:00Z"
    vi.setSystemTime(new Date(now))
    const start = "2028-02-28", end = "2028-02-29"
    const task = {id:"task",version:1,spec:{
      origin:"TPE",destination:"KIX",mode:"detail",sources:["Ct"],enabled:false,
      timezone:"Asia/Taipei",interval_minutes:60,start_date:start,end_date:end,
    }} as Task
    client.setQueryData(["calendar",task.id,start,end,"1,,"], [
      {...quote, departure_date:start, observed_at:now, id:"yesterday"},
      {...quote, departure_date:end, observed_at:now},
    ])
    const html = renderToStaticMarkup(createElement(QueryClientProvider, {client},
      createElement(Prices,{task,start,end})))
    expect(html).toContain("排程已停用")
    expect(html).toContain('class="day" aria-label="2028-02-28 4,020.05"')
    expect(html).toContain('class="day low" aria-label="2028-02-29 4,020.05 區間最低"')
  } finally {
    client.clear()
    vi.useRealTimers()
  }
})
