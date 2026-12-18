import { expect, it } from "vitest"
import type { Task } from "./api"
import { expired, parseDate, scheduleLabel, schedulePreview } from "./schedule"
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
