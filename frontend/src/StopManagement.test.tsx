import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { remaining, Restriction } from "./StopManagement"

it("counts down from server time without wrapping at midnight", () => {
  expect(remaining("1970-01-02T01:02:03Z", 100)).toBe("25:02:03")
  expect(remaining("1970-01-01T00:00:00Z", 1)).toBe("00:00:00")
  const html = renderToStaticMarkup(<Restriction now={0} status={{
    kind:"cooldown", reason:"http_429", until:"1970-01-01T00:05:00Z",
  }}/>)
  expect(html).toContain("00:05:00")
  expect(html).toContain("HTTP 429")
})

it("distinguishes an active guard from an unverified stop", () => {
  expect(renderToStaticMarkup(<Restriction now={0} status={{kind:"in_flight"}}/>)).toContain("請等待請求結束")
  expect(renderToStaticMarkup(<Restriction now={0} status={{kind:"unknown"}}/>)).toContain("無法線上解除")
})
