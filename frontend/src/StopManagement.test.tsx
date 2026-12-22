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
