import { expect, it } from "vitest"
import type { Task } from "./api"
import { localMinute, observationEstimate, expired, parseDate, scheduleLabel, schedulePreview, validJitterBounds } from "./schedule"
import { stamp } from "./format"

const now = new Date("2028-02-29T15:30:00Z")
const task = {
  spec:{timezone:"Asia/Taipei", enabled:true, end_date:"2028-02-29", interval_minutes:60},
  next_run_at:null,
} as Task

it("expires after the final local day, retaining a last manual slot", () => {
  const {spec} = task
  expect(expired(spec,now)).toBe(false)
  expect(schedulePreview(spec,task,now)).toContain("無後續排程")
  const midnight = new Date("2028-02-29T16:00:00Z")
  expect(expired(spec,midnight)).toBe(true)
  expect(expired({...spec, timezone:"America/New_York"},midnight)).toBe(false)
  expect(schedulePreview(spec,task,midnight)).toContain("出發日已過")
  expect(schedulePreview({...spec,end_date:null},task,midnight)).toContain("即可排程")
})

it("previews interval changes, final-day clipping, extensions and disabled schedules", () => {
  const {spec} = task
  expect(schedulePreview({...spec,interval_minutes:120},task,now)).toContain("無後續排程")
  const later = {...spec,end_date:"2028-03-02",interval_minutes:120}
  expect(schedulePreview(later,task,now)).toContain("即可排程")
  expect(schedulePreview({...later,enabled:false},task,now)).toContain("已停用")
  const active = {...task,spec:later,next_run_at:"2028-02-29T16:30:00Z"}
  expect(schedulePreview(later,active,now)).toContain("保留原排程")
  expect(schedulePreview(spec,active,now)).toContain("無後續排程")
  expect(schedulePreview({...later,interval_minutes:5},active,now))
    .toContain("儲存後 5 分鐘，約 " + stamp("2028-02-29T15:35:00Z",true))
  expect(schedulePreview({...later,interval_minutes:180},active,now))
    .toContain(stamp("2028-02-29T18:30:00Z",true))
})

it("labels expired, disabled, valid, pre-upgrade stale, and invalid next_run_at", () => {
  const { spec } = task
  expect(parseDate(null)).toBeNull()
  expect(parseDate("not-a-date")).toBeNull()
  expect(parseDate("2028-02-29T16:30:00Z")?.toISOString()).toBe("2028-02-29T16:30:00.000Z")

  expect(scheduleLabel({ spec, next_run_at: "2028-02-29T16:30:00Z" }, now)).toBe("無後續排程")
  expect(scheduleLabel({ spec, next_run_at: "bad-date" }, now)).toBe("無後續排程")
  const validSpec = { ...spec, end_date: "2028-03-02" }
  expect(scheduleLabel({ spec: validSpec, next_run_at: "2028-02-29T16:30:00Z" }, now))
    .toBe("下次 " + stamp("2028-02-29T16:30:00Z", true))
  expect(scheduleLabel({ spec: { ...validSpec, enabled: false }, next_run_at: "2028-02-29T16:30:00Z" }, now))
    .toBe("排程已停用")
  expect(scheduleLabel({ spec, next_run_at: null }, new Date("2028-02-29T16:00:00Z")))
    .toBe("出發日已過")
})

it("handles pre-upgrade stale slots, invalid dates, null rolling slots, and unknown timezones in preview", () => {
  const staleTask = { ...task, next_run_at: "2028-02-29T16:30:00Z" } as Task
  expect(schedulePreview(task.spec, staleTask, now)).toContain("無後續排程")
  expect(schedulePreview({ ...task.spec, end_date: "2028-03-02" }, staleTask, now)).toContain("即可排程")

  const invalidDueTask = { ...task, next_run_at: "not-a-date" } as Task
  expect(schedulePreview(task.spec, invalidDueTask, now)).toContain("即可排程")

  const rollingPaused = {
    spec: { timezone: "Asia/Taipei", enabled: true, end_date: null, interval_minutes: 60 },
    next_run_at: null,
  } as Task
  expect(schedulePreview(rollingPaused.spec, rollingPaused, now)).toContain("即可排程")

  expect(schedulePreview({ ...task.spec, timezone: "Mars/Olympus" }, task, now)).toBe("請確認任務時區。")
})

it("estimates observation days by local departure day with nearest rounding and a seven-day cap", () => {
  const estimate = (day:string) => observationEstimate(day,"Asia/Taipei",new Date("2031-12-31T16:00Z"))
  expect(estimate("2032-01-05")).toBe(0)
  expect(estimate("2032-01-06")).toBe(1)
  expect(observationEstimate("2032-01-06","Asia/Taipei",new Date("2032-01-01T04:00Z"))).toBe(0)
  expect(estimate("2032-02-06")).toBe(4)
  expect(estimate("2032-12-31")).toBe(7)
  expect(estimate("")).toBeNull()
})

it("round trips browser-local expiry minutes", () => {
  const iso = "2032-03-10T18:37:00.000Z"
  expect(new Date(localMinute(iso)).toISOString()).toBe(iso)
  expect(localMinute(null)).toBe("")
})

it("does not present an unswept promotion slot as the next normal run", () => {
  const promotion = {
    start_at:"2028-02-29T14:00:00Z", end_at:now.toISOString(), timezone:"Asia/Taipei", interval_minutes:5,
  }
  const spec = {...task.spec, promotion}
  const early = {spec, next_run_at:"2028-02-29T14:05:00Z"}
  expect(scheduleLabel(early, now)).toBe("促銷已結束，待背景服務核對排程")
  expect(scheduleLabel(early, new Date(promotion.start_at))).toContain("下次")
  expect(scheduleLabel({spec, next_run_at:promotion.end_at}, now)).toContain("下次")
})


it("shows the scheduled instant and possible jitter window", () => {
  const spec = {...task.spec, end_date:"2028-03-02", interval_minutes:30,
    schedule_jitter_enabled:true, schedule_jitter_ratio:0.025, schedule_jitter_max_seconds:120}
  const due = "2028-02-29T16:30:00Z"
  const label = scheduleLabel({spec, next_run_at:due}, now)
  expect(label).toContain("下次原訂 ")
  expect(label).toContain(":00")
  expect(label).toContain(":15")
  expect(label).toContain(":45")
})

it("uses the promotion interval for the jitter window", () => {
  const spec = {...task.spec, end_date:"2028-03-02", interval_minutes:60,
    schedule_jitter_enabled:true, schedule_jitter_ratio:0.025, schedule_jitter_max_seconds:120,
    promotion:{start_at:"2028-02-29T16:00:00Z", end_at:"2028-02-29T17:00:00Z", timezone:"Asia/Taipei", interval_minutes:30}}
  const label = scheduleLabel({spec, next_run_at:"2028-02-29T16:30:00Z"}, now)
  expect(label).toContain(":15")
  expect(label).toContain(":45")
  expect(label).toContain("實際範圍可能較窄")
})

it("uses normal cadence at the exclusive promotion end boundary", () => {
  const spec = {...task.spec, end_date:"2028-03-02", interval_minutes:60,
    schedule_jitter_enabled:true, schedule_jitter_ratio:0.025, schedule_jitter_max_seconds:120,
    promotion:{start_at:"2028-02-29T16:00:00Z", end_at:"2028-02-29T17:00:00Z", timezone:"Asia/Taipei", interval_minutes:30}}
  const label = scheduleLabel({spec, next_run_at:"2028-02-29T17:00:00Z"}, now)
  const localTime = new Intl.DateTimeFormat("zh-TW", {
    hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23",
  })
  expect(label).toContain(localTime.format(new Date("2028-02-29T16:58:30Z")))
  expect(label).toContain(localTime.format(new Date("2028-02-29T17:01:30Z")))
  expect(label).not.toContain("促銷期間實際範圍可能較窄")
})

it("labels an immediate initial slot without a jitter window or promise of immediate dispatch", () => {
  const spec = {...task.spec, end_date:"2028-03-02", schedule_jitter_enabled:true,
    schedule_jitter_ratio:0.025, schedule_jitter_max_seconds:120}
  const initial_due_at = "2028-02-29T15:30:00Z"
  const edited = {spec, next_run_at:initial_due_at, initial_due_at, updated_at:"2028-02-29T15:30:01Z"}
  const label = scheduleLabel(edited, now)
  expect(label).toContain("首輪免偏移")
  expect(label).toContain("5 分鐘")
  expect(label).not.toContain("可能時間")
  expect(scheduleLabel({...edited, next_run_at:"2028-03-01T00:00:00Z"}, now)).toContain("可能時間")
  const calendar = {...spec, mode:"calendar" as const}
  expect(scheduleLabel({...edited, spec:calendar}, now)).toContain("60 分鐘")
  expect(schedulePreview({...task.spec, end_date:"2028-03-02"}, undefined, now)).toContain("仍受最短間隔限制")
})

it("does not infer an initial slot from the last edit time", () => {
  const spec = {...task.spec, end_date:"2028-03-02", schedule_jitter_enabled:true,
    schedule_jitter_ratio:0.025, schedule_jitter_max_seconds:120}
  const updated_at = "2028-02-29T15:30:00.000001Z"
  const ordinary = {spec, next_run_at:updated_at, updated_at}
  expect(scheduleLabel(ordinary, now)).toContain("可能時間")
  expect(scheduleLabel({...ordinary, initial_due_at:null}, now)).toContain("可能時間")
  expect(scheduleLabel({...ordinary, initial_due_at:"2028-02-29T15:30:00.000002Z"}, now)).toContain("可能時間")
})

it("validates jitter bounds even when either switch is disabled", () => {
  expect(validJitterBounds(0.025,120,1,1.5)).toBe(true)
  expect(validJitterBounds(0.26,120,1,1.5)).toBe(false)
  expect(validJitterBounds(0.025,-1,1,1.5)).toBe(false)
  expect(validJitterBounds(0.025,120,5,4)).toBe(false)
  expect(validJitterBounds(0.025,120,0.7,1.5)).toBe(false)
})
