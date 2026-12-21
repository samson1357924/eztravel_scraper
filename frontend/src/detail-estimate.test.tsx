import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { DetailEstimate, ScopeHistoryTime } from "./TaskEditor"
import { RunStatus } from "./Runs"
import type { Run } from "./api"

it("distinguishes an empty scope from records with unknown observation times", () => {
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt={null} total={0}/>)).toBe("尚無紀錄")
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt={null} total={2}/>)).toBe("觀測時間不明")
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt="2027-06-01T00:00:00Z" total={2}/>)).toMatch(/2027\/.* 起/)
})

it("flags both deadline and shared budget pressure for two sources over 62 days", () => {
  const health = {daily_limit:800, daily_used:760, blocked:false}
  const html = renderToStaticMarkup(<DetailEstimate pairs={124} interval={60} health={health}/>)
  expect(html).toContain("每日約 2976 筆")
  expect(html).toContain("剩餘 40 筆")
  expect(html).toContain("300 秒約可查 100 筆")
  expect(html).toContain("可能無法在一輪內查完")
  expect(html).toContain("不會觸發「區間最低」提醒")
})

it("distinguishes loading health from unavailable ledger and respects blocked state", () => {
  const loadingHtml = renderToStaticMarkup(<DetailEstimate pairs={10} interval={1440} health={undefined}/>)
  expect(loadingHtml).not.toContain("warning")
  expect(loadingHtml).not.toContain("額度未知")

  const health = {daily_limit:800, daily_used:null, blocked:true}
  const html = renderToStaticMarkup(<DetailEstimate pairs={100} interval={1440} health={health}/>)
  expect(html).toContain("今日共享額度未知")
  expect(html).toContain('class="warning"')
  expect(html).toContain("暫停對外查詢")
  expect(html).not.toContain("可能無法在一輪內查完")
})

it("handles NaN interval safely without rendering NaN", () => {
  const html = renderToStaticMarkup(<DetailEstimate pairs={10} interval={Number.NaN} health={{daily_limit:800, daily_used:0, blocked:false}}/>)
  expect(html).not.toContain("NaN")
  expect(html).toContain("每日約 240 筆")
})

it("only shows unfinished detail pairs when a timeout interrupted collection", () => {
  const run = {id:"abc",snapshot:{mode:"detail"}, status:"partial", error:"timeout", completed:30, planned:124} as Run
  expect(renderToStaticMarkup(<RunStatus run={run}/>)).toContain("94 筆未完成")
  expect(renderToStaticMarkup(<RunStatus run={{...run, completed:124}}/>)).not.toContain("輪替")
  expect(renderToStaticMarkup(<RunStatus run={{...run, snapshot:{...run.snapshot, mode:"calendar"}}}/>)).not.toContain("輪替")
})

it("distinguishes an exhausted budget from a detail provider or ledger failure", () => {
  const run = {id:"abc",snapshot:{mode:"detail"}, status:"failed", error:"provider"} as Run
  expect(renderToStaticMarkup(<RunStatus run={run}/>)).toContain("查價來源或本機帳本無法使用")
  expect(renderToStaticMarkup(<RunStatus run={{...run, error:"budget"}}/>)).toContain("請求額度受限")
  expect(renderToStaticMarkup(<RunStatus run={{...run, snapshot:{...run.snapshot, mode:"calendar"}}}/>)).not.toContain("帳本")
})

it("separates run-level stops from source failures without displaying raw errors", () => {
  const run = {id:"abc", snapshot:{mode:"detail"}, status:"failed", completed:2, planned:2} as Run
  const html = renderToStaticMarkup(<RunStatus run={run}/>)
  expect(html).toContain("各來源結果請見票價歷史")
  expect(html).toContain("舊設定或已移出目前範圍的資料可能無法顯示")
  expect(html).toContain("全部來源核對輪次")
  expect(html).not.toContain("本輪停止")
  expect(renderToStaticMarkup(<RunStatus run={{...run,error:"rate_limited"}}/>)).toContain("本輪停止 · 查詢頻率受限")
  expect(renderToStaticMarkup(<RunStatus run={{...run,error:"secret" as Run["error"]}}/>)).not.toContain("secret")
})

it("distinguishes the general budget pause from a full stop", () => {
  const html = renderToStaticMarkup(<DetailEstimate pairs={5} interval={60} health={{
    daily_limit:800, daily_used:720, blocked:true, pause_reasons:["general_budget"],
  }}/>)
  expect(html).toContain("剩餘額度僅供通知補查")
  expect(html).not.toContain("暫停對外查詢")
})
