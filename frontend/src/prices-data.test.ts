import { OfferCards } from "./History"
import { parseFareLink } from "./fare-import"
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
  it("detects absent dates and missing sources across leap day", () => {
    const days = new Map([[quote.departure_date, [quote]]])
    expect(hasCoverageGap(days, "2028-02-29", "2028-03-01", 1)).toBe(true)
    days.set("2028-03-01", [{...quote, departure_date: "2028-03-01"}])
    expect(hasCoverageGap(days, "2028-02-29", "2028-03-01", 1)).toBe(false)
    expect(hasCoverageGap(days, "2028-02-29", "2028-03-01", 2)).toBe(true)
    days.set(quote.departure_date, [{...quote, complete: false}])
    expect(hasCoverageGap(days, "2028-02-29", "2028-03-01", 1)).toBe(true)
  })
  it("does not let duplicate rows from one source mask a missing source", () => {
    const duplicate: CalendarRow = {...quote, id: "b"}
    const otherDay: CalendarRow[] = [
      {...quote, departure_date: "2028-03-01"},
      {...quote, id: "d", departure_date: "2028-03-01", source: "EzTravel"},
    ]
    const covered = new Map([[quote.departure_date, [quote, duplicate]], ["2028-03-01", otherDay]])
    // Two rows on 2028-02-29 are both from Ct, so EzTravel is still missing.
    expect(hasCoverageGap(covered, "2028-02-29", "2028-03-01", 2)).toBe(true)
    covered.set(quote.departure_date, [quote, {...quote, id: "c", source: "EzTravel"}])
    expect(hasCoverageGap(covered, "2028-02-29", "2028-03-01", 2)).toBe(false)
  })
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
  it("formats zero, whole, fractional, and negative minor units", () => {
    expect(money(0)).toBe("0")
    expect(money(400000)).toBe("4,000")
    expect(money(400010)).toBe("4,000.10")
    expect(money(-50)).toBe("-0.50")
    expect(money(-105)).toBe("-1.05")
  })
  it("checks inclusive calendar and detail freshness with minor clock-skew tolerance", () => {
    const time = Date.parse(quote.observed_at)
    expect(isStale(quote,60,time + 3600000)).toBe(false)
    expect(isStale(quote,60,time + 3600001)).toBe(true)
    expect(isStale(quote,60,time - 500)).toBe(false)
    expect(isStale(quote,60,time - 60000)).toBe(false)
    expect(isStale(quote,60,time - 60001)).toBe(true)
    expect(isStale(quote,60,time - 5 * 60000)).toBe(true)
    const calendar: CalendarRow = {...quote,mode:"calendar"}
    expect(isStale(calendar,60,time + 7 * 86400000)).toBe(false)
    expect(isStale(calendar,60,time + 7 * 86400000 + 1)).toBe(true)
  })
  it("allows minor clock skew in updated while flagging far-future timestamps", () => {
    const time = Date.parse(quote.observed_at)
    const slightFuture = calendarView([quote], 60, "2028-02-28", time - 500)
    expect(slightFuture.stale).toBe(0)
    expect(slightFuture.updated).toBe(quote.observed_at)
    expect(slightFuture.low).toBe(quote)
    const farFuture = calendarView([quote], 60, "2028-02-28", time - 5 * 60000)
    expect(farFuture.stale).toBe(1)
    expect(farFuture.updated).toBeNull()
    expect(farFuture.low).toBeUndefined()
  })
  it("preserves past-date review prices without counting them as stale or interval low", () => {
    const pastRow: CalendarRow = {...quote, departure_date:"2028-02-27", observed_at:"2027-11-01T00:00:00Z"}
    const now = Date.parse("2028-02-28T00:00:00Z")
    const view = calendarView([pastRow], 60, "2028-02-28", now)
    expect(view.stale).toBe(0)
    expect(view.low).toBeUndefined()
    const dayRows = view.days.get("2028-02-27")!
    expect(dayRows[0].price_minor).toBe(402005)
    expect(dayInfo(dayRows, 1).label).toBe("4,020.05")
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
    expect(parseFareLink(booking("TPE","KIX","2028-02-29"))).toEqual({origin:"TPE", destination:"KIX", day:"2028-02-29", direct:false})
    expect(parseFareLink(booking("TPE","KIX","2028-02-29", true))?.direct).toBe(true)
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

function renderPrices(rows: CalendarRow[], opts?: {start?:string, end?:string, sources?:string[], now?:string}) {
  vi.useFakeTimers()
  const client = new QueryClient()
  try {
    const now = opts?.now ?? "2028-02-28T00:00:00Z"
    vi.setSystemTime(new Date(now))
    const start = opts?.start ?? "2028-02-28"
    const end = opts?.end ?? "2028-02-28"
    const sources = opts?.sources ?? ["Ct"]
    const task = {id:"task",version:1,spec:{
      origin:"TPE",destination:"KIX",mode:"detail",sources,enabled:true,
      timezone:"UTC",interval_minutes:60,start_date:start,end_date:end,
    }} as Task
    client.setQueryData(["calendar",task.id,start,end,"1,,"], rows)
    return renderToStaticMarkup(createElement(QueryClientProvider, {client},
      createElement(Prices,{task,start,end})))
  } finally {
    client.clear()
    vi.useRealTimers()
  }
}

it("separates stale-only, missing-source, combined, and empty-task warnings in Prices", () => {
  const freshNow = "2028-02-28T02:00:00Z"
  const staleRow: CalendarRow = {
    ...quote, departure_date:"2028-02-28", observed_at:"2028-02-28T00:00:00Z", verified:false,
  }
  const staleOnly = renderPrices([staleRow], {now: freshNow})
  expect(staleOnly).toContain("1 筆資料過期或時間異常")
  expect(staleOnly).toContain("目前無符合條件的票價")
  expect(staleOnly).not.toContain("部分日期或來源資料缺漏")
  expect(staleOnly).not.toContain("含未驗證票價。")

  const missingSource = renderPrices([
    {...quote, departure_date:"2028-02-28", observed_at:freshNow, complete:true},
  ], {sources:["Ct", "EzTravel"], now: freshNow})
  expect(missingSource).toContain("部分日期或來源資料缺漏")
  expect(missingSource).not.toContain("過期或時間異常")

  const incompleteOnly = renderPrices([
    {...quote, departure_date:"2028-02-28", observed_at:freshNow, complete:false},
  ], {now: freshNow})
  expect(incompleteOnly).toContain("尚無完整票價")
  expect(incompleteOnly).toContain("部分日期或來源資料缺漏")

  const both = renderPrices([staleRow], {sources:["Ct", "EzTravel"], now: freshNow})
  expect(both).toContain("1 筆資料過期或時間異常")
  expect(both).toContain("部分日期或來源資料缺漏")

  const empty = renderPrices([], {sources:["Ct", "EzTravel"], now: freshNow})
  expect(empty).toContain("尚無票價紀錄")
  expect(empty).not.toContain("部分日期或來源資料缺漏")
  expect(empty).not.toContain("過期或時間異常")

  const pastReview = renderPrices([
    {...quote, departure_date:"2028-02-27", observed_at:"2028-02-27T00:00:00Z"},
  ], {start:"2028-02-27", end:"2028-02-27", now: freshNow})
  expect(pastReview).toContain("4,020.05")
  expect(pastReview).toContain("已過出發日的紀錄僅供回顧")
  expect(pastReview).toContain("目前無符合條件的票價")
  expect(pastReview).not.toContain("筆資料過期或時間異常")
  expect(pastReview).not.toContain("部分日期或來源資料缺漏")
})

it("links direct searches and shows the precise difference with matching flight details", () => {
  expect(booking("TPE","BKI","2027-01-25",true)).toContain("outbounddate=25%2F01%2F2027&direct=true")
  const row: CalendarRow = {
    ...quote, departure_date:"2028-02-28", observed_at:"2028-02-28T00:00:00Z",
    price_minor:"9223372036854775807",low_minor:"9223372036854775806",
    flight:{airline:"AK",flight_number:"AK123",departure:"2028-02-28T10:00:00",arrival:"2028-02-28T12:00:00"},
  }
  const html = renderPrices([row])
  expect(html).toContain("比歷史最低高 0.01")
  expect(html).toContain("AK123")
  expect(html).not.toContain("AK AK123")
  expect(html).toContain("起飛 2028-02-28 10:00:00")
  expect(html).toContain("抵達 2028-02-28 12:00:00")
  expect(renderPrices([{...row,low_minor:null}])).toContain("尚無歷史基準")
  expect(renderPrices([{...row,low_minor:row.price_minor}])).toContain("持平歷史最低")
  expect(renderPrices([{...row,flight:null}])).toContain("無單段航班摘要")
  for (const invalid of [{...row,complete:false},{...row,observed_at:"2028-02-26T00:00:00Z"}]) {
    const markup = renderPrices([invalid])
    expect(markup).toContain("目前無可比較票價")
    expect(markup).not.toContain("AK123")
  }
})

describe("historical offer comparison", () => {
  it("keeps same-flight variants and never infers terms from opaque codes", () => {
    const offer = {
      price_minor:"9007199254740993", source:"Ct" as const, observed_at:quote.observed_at,
      flight:{flight_number:"XX123"}, baggage_code:3,
    }
    const html = renderToStaticMarkup(createElement(OfferCards,{comparison:{
      task_id:"a",run_id:"b",departure_date:quote.departure_date,direct_only:true,
      complete:false, sources:["Ct","EzTravel"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"}, offers:[
        offer,
        {...offer, overseas:true, refundable:false, tax_included:true, baggage_kg:20,
          change_currency:"TWD",change_fee_minor:12000,ticketing_minutes:1440},
      ],
    }}))
    expect(html).toContain("90,071,992,547,409.93")
    expect(html.match(/XX123/g)).toHaveLength(2)
    for (const label of ["起飛 未知","抵達 未知","缺少 EzTravel","含稅狀態未知","供應商未知","託運未知","海外供應商","不可退票","託運 20 kg","改票費 TWD 120 起","付款後 24 小時出票"]) {
      expect(html).toContain(label)
    }
    expect(html).not.toContain("3 kg")
  })
})

it("keeps baggage, time restrictions, service fees and unknowns on their own offer", () => {
  const html = renderToStaticMarkup(createElement(OfferCards, {comparison:{
    task_id:"a",run_id:"b",departure_date:quote.departure_date,direct_only:true,
    complete:true, sources:["Ct"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"}, offers:[{
      source:"Ct", observed_at:quote.observed_at, price_minor:450000,
      change_tag:"USD30起", refundable:true, refund_tag:"TWD200",
      baggage:[{segment:1, sequence:0, passenger:"child", carry_on:"1件", combined_kg:7}],
      penalties:[
        {kind:"change", usage:"全程未使用", period:"起飛前24小時或之前", passenger:"adult", allowed:true, fee:"USD30/人"},
        {kind:"service", service_for:"change", fee:"TWD400"},
        {kind:"refund", allowed:false, restriction:"不可退票及退稅", passenger:"infant"},
        {kind:"change", allowed:true},
      ],
    }],
  }}))
  for (const label of ["行李與退改明細", "航段 1 · 兒童 · 序號 0", "託運 未知 · 手提 1件 · 個人物品 未知",
    "手提與個人物品合計上限 7 kg", "改票費 USD30起", "可退票 · 退票費 TWD200", "全程未使用 · 成人 · 起飛前24小時或之前",
    "改票 USD30/人", "改票服務費 TWD400", "嬰兒 · 時段未知", "不可退票及退稅", "可改票 · 費用未知"]) {
    expect(html).toContain(label)
  }
})

it("renders each connection with local times, transfers and stops without inventing a flight", () => {
  const html = renderToStaticMarkup(createElement(OfferCards, {comparison:{
    task_id:"a",run_id:"b",departure_date:quote.departure_date,direct_only:false,
    complete:true, sources:["Ct"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"}, offers:[{
      source:"Ct", observed_at:quote.observed_at, price_minor:450000,
      itinerary:{kind:"connecting",legs:[
        {departure_city:"TYO", departure_airport:"NRT", arrival_city:"KUL", arrival_airport:"KUL",
          departure:"2028-02-29T17:00:00+09:00", arrival:"2028-02-29T23:00:00+08:00",
          stop_count:1,airline:"XX",flight_number:"XX56"},
        {departure_city:"KUL", departure_airport:"KUL", arrival_city:"BKI", arrival_airport:"BKI",
          departure:"2028-03-01T01:30:00+08:00", arrival:"2028-03-01T04:00:00+08:00",
          stop_count:0,transfer_minutes:150,airline:"XA"},
      ]},
    }],
  }}))
  for (const value of ["TYO（NRT）", "XX56", "經停 1 次", "KUL 轉機等待 150 分鐘", "航段 2 · XA · 班號未提供",
    "2028-02-29 17:00:00+09:00", "2028-03-01 01:30:00+08:00"]) expect(html).toContain(value)
  expect(html.indexOf("XX56")).toBeLessThan(html.indexOf("班號未提供"))
})

it("shows the actual Songshan airport for a verified direct Taipei city offer", () => {
  const html = renderToStaticMarkup(createElement(OfferCards, {comparison:{
    task_id:"a", run_id:"b", departure_date:quote.departure_date, direct_only:true,
    complete:true, sources:["Ct"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"}, offers:[{
      source:"Ct", observed_at:quote.observed_at, price_minor:450000,
      itinerary:{kind:"direct", legs:[{
        departure_city:"TPE", departure_airport:"TSA", arrival_city:"TYO", arrival_airport:"HND",
        departure:"2028-02-29T09:00:00+08:00", arrival:"2028-02-29T13:00:00+09:00",
        stop_count:0, airline:"XX", flight_number:"XX56",
      }]},
    }],
  }}))
  expect(html).toContain("直飛 · 各地當地時間")
  expect(html).toContain("起飛 TPE（TSA）")
  expect(html).toContain("抵達 TYO（HND）")
})

it("keeps unverified codes, conflicting evidence and missing penalties separate", () => {
  const common = {source:"Ct" as const, observed_at:quote.observed_at, price_minor:420000}
  const html = renderToStaticMarkup(createElement(OfferCards, {comparison:{
    task_id:"a",run_id:"b",departure_date:quote.departure_date,direct_only:true,
    complete:true, sources:["Ct"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"},
    offers:[
      {...common, condition_status:"unmatched", baggage_code:0},
      {...common, condition_status:"conflict", baggage_code:3, baggage_evidence:"conflict", baggage_kg:30,
        baggage:[{segment:1, passenger:"adult", carry_on:"1件", combined_kg:7}], penalties_status:"unavailable"},
      {...common, condition_status:"partial", baggage_code:1, checked_baggage:false, baggage_evidence:"detail",
        penalties_status:"failed", refundable:false},
    ],
  }}))
  for (const label of ["無法配對相同報價", "清單代碼 0 不代表重量或權益", "託運未知 · 證據衝突",
    "手提 1件", "合計上限 7 kg", "退改補查 · 未取得更多資料", "不含免費託運 · 航段明細",
    "退改補查 · 補查失敗", "不可退票", "改票費未知"]) expect(html).toContain(label)
  expect(html).not.toContain("託運 30 kg")
})

it("preserves a known restriction when the penalty lookup adds only baggage", () => {
  const html = renderToStaticMarkup(createElement(OfferCards, {comparison:{
    task_id:"a", run_id:"b", departure_date:quote.departure_date, direct_only:true,
    complete:true, sources:["Ct"], covered_sources:["Ct"], received_sources:["Ct"], candidates:[], source_status:{Ct:"complete"},
    offers:[{source:"Ct", observed_at:quote.observed_at, price_minor:420000, refundable:false,
      baggage_kg:20, condition_status:"partial", penalties_status:"unavailable"}],
  }}))
  for (const label of ["不可退票", "託運 20 kg", "退改補查 · 未取得更多資料"]) expect(html).toContain(label)
  expect(html).not.toContain("供應商未提供")
})
