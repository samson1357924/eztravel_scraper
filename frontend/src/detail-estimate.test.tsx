import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { DetailEstimate } from "./TaskEditor"
import { RunStatus } from "./Runs"
import type { Run } from "./api"

it("flags both deadline and shared budget pressure for two sources over 62 days", () => {
  const health = {daily_limit:800, daily_used:760, blocked:false}
  const html = renderToStaticMarkup(<DetailEstimate pairs={124} interval={60} health={health}/>)
  expect(html).toContain("每日約 2976 筆")
  expect(html).toContain("剩餘 40 筆")
  expect(html).toContain("300 秒約可查 100 筆")
  expect(html).toContain("可能無法在一輪內查完")
})

it("distinguishes unavailable ledger from zero usage and respects blocked state", () => {
  const health = {daily_limit:800, daily_used:null, blocked:true}
  const html = renderToStaticMarkup(<DetailEstimate pairs={100} interval={1440} health={health}/>)
  expect(html).toContain("額度未知")
  expect(html).toContain("暫停對外查詢")
  expect(html).not.toContain("可能無法在一輪內查完")
})

it("only shows unfinished detail pairs when a timeout interrupted collection", () => {
  const run = {snapshot:{mode:"detail"}, status:"partial", error:"timeout", completed:30, planned:124} as Run
  expect(renderToStaticMarkup(<RunStatus run={run}/>)).toContain("94 筆未完成")
  expect(renderToStaticMarkup(<RunStatus run={{...run, completed:124}}/>)).not.toContain("輪替")
  expect(renderToStaticMarkup(<RunStatus run={{...run, snapshot:{...run.snapshot, mode:"calendar"}}}/>)).not.toContain("輪替")
})
