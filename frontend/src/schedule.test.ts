import { expect, it } from "vitest"
import type { Task } from "./api"
import { expired, schedulePreview } from "./schedule"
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
