import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import StopManagement, { remaining, Restriction } from "./StopManagement"

const flags = {history_available:true, wait_verified:false, releasable:false}

it("counts down from server time without wrapping at midnight", () => {
  expect(remaining("1970-01-02T01:02:03Z", 100)).toBe("25:02:03")
  expect(remaining("1970-01-01T00:00:00Z", 1)).toBe("00:00:00")
  const html = renderToStaticMarkup(<Restriction now={0} status={{...flags,
    kind:"cooldown", reason:"http_429", until:"1970-01-01T00:05:00Z",
  }}/>)
  expect(html).toContain("00:05:00")
  expect(html).toContain("HTTP 429")
})

it("distinguishes an active guard from an unverified stop", () => {
  expect(renderToStaticMarkup(<Restriction now={0} status={{...flags,kind:"in_flight"}}/>)).toContain("請等待請求結束")
  expect(renderToStaticMarkup(<Restriction now={0} status={{...flags,kind:"unknown"}}/>)).toContain("無法線上解除")
})

it("shows the known clear state when operation history is unavailable", () => {
  const client = new QueryClient()
  const render = (history_available: boolean) => {
    client.setQueryData(["stop"], {...flags,kind:"clear",history_available})
    return renderToStaticMarkup(<QueryClientProvider client={client}><StopManagement/></QueryClientProvider>)
  }
  try {
    const html = render(false)
    expect(html).toContain("目前沒有停查限制")
    expect(html).toContain("操作紀錄無法讀取")
    expect(html).not.toContain("人工解除停查")
    expect(render(true)).toBe("")
  } finally {
    client.clear()
  }
})

it("does not imply an expired historical wait authorizes release", () => {
  const html = renderToStaticMarkup(<Restriction now={1000} status={{...flags,
    kind:"blocked", reason:"http_403", until:"1970-01-01T00:00:00Z",
  }}/>)
  expect(html).toContain("無法線上解除")
  expect(html).not.toContain("等待期已滿")
})

it("distinguishes a local default from a provider deadline", () => {
  const render = (wait_source: "local" | "provider") =>
    renderToStaticMarkup(<Restriction now={0} status={{...flags,kind:"blocked",
      reason:"http_403", wait_verified:true, wait_source}}/>)
  expect(render("local")).toContain("本機預設等待 300 秒")
  expect(render("provider")).toContain("依服務方")
  expect(render("provider")).not.toContain("本機預設")
})

it("requires a verified wait, release permission and history for calendar access pages", () => {
  const client = new QueryClient()
  const render = (overrides: Partial<typeof flags> & {issued?: string | null; until?: string | null}) => {
    client.setQueryData(["stop"], {
      kind:"blocked", reason:"access_page", source:"EzTravel", revision:"current",
      issued:"2027-03-01T00:00:00Z", until:"2027-03-01T00:05:00Z", now:"2027-03-01T00:06:00Z",
      wait_source:"local", wait_verified:true, releasable:true, history_available:true, ...overrides,
    })
    return renderToStaticMarkup(<QueryClientProvider client={client}><StopManagement/></QueryClientProvider>)
  }
  try {
    const ready = render({})
    expect(ready).toContain("即時日曆收到存取驗證頁（HTTP 200） · 查詢來源 EzTravel")
    expect(ready).toContain("明細與即時日曆已一起停查")
    expect(ready).toContain("本機預設等待 300 秒")
    expect(ready).not.toContain("已依服務方")
    expect(ready).not.toContain("HTTP 403")
    expect(ready).toContain("人工解除停查")
    expect(ready).not.toContain("無法線上解除")
    expect(render({wait_verified:false})).toContain("無法線上解除")
    for (const override of [{wait_verified:false}, {history_available:false}, {releasable:false}, {issued:null}, {until:null}]) {
      expect(render(override)).not.toContain("人工解除停查")
    }
  } finally {
    client.clear()
  }
})

it("renders access_page provider wait, active countdown without release, null source, and action history", () => {
  const client = new QueryClient()
  try {
    client.setQueryData(["stop"], {
      kind:"blocked", reason:"access_page", source:null, revision:"current",
      issued:"2027-03-01T00:00:00Z", until:"2027-03-01T00:10:00Z", now:"2027-03-01T00:05:00Z",
      wait_source:"provider", wait_verified:true, releasable:false, history_available:true,
      actions:[{id:"0123456789abcdef0123456789abcdef", at:"2027-03-01T00:06:00Z", actor:"admin", reason:"access_page", result:"released"}],
    })
    const html = renderToStaticMarkup(<QueryClientProvider client={client}><StopManagement/></QueryClientProvider>)
    expect(html).toContain("即時日曆收到存取驗證頁（HTTP 200）")
    expect(html).not.toContain("查詢來源 null")
    expect(html).not.toContain("查詢來源")
    expect(html).toContain("已依服務方的 Retry-After 計算等待期限")
    expect(html).not.toContain("本機預設")
    expect(html).toContain("剩餘 00:05:00")
    expect(html).not.toContain("人工解除停查")
    expect(html).toContain("停查操作紀錄 · 最近 1 筆")
    expect(html).toContain("即時日曆收到存取驗證頁（HTTP 200） · 已備份並解除停查")
  } finally {
    client.clear()
  }
})

it("warns about immediate schedules without asking to stop the worker", () => {
  const html = renderToStaticMarkup(<Restriction now={0} status={{...flags,
    kind:"blocked", reason:"http_401", wait_verified:true,
    issued:"1970-01-01T00:00:00Z", until:"1970-01-01T00:05:00Z",
  }}/>)
  expect(html).toContain("解除後，到期排程可能立即執行。")
  expect(html).toContain("等待查價程序空閒")
  expect(html).not.toContain("停止 Worker")
})
