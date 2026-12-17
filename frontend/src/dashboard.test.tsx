import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { PreviousRun } from "./Dashboard"
import type { Run } from "./api"

it("identifies an active old snapshot without attributing it to the current version", () => {
  const run = { task_version:1, status:"running", snapshot:{origin:"TPE",destination:"KIX",mode:"detail",sources:["Ct"]} } as unknown as Run
  const old = renderToStaticMarkup(<PreviousRun run={run} version={2}/>)
  expect(old).toContain("舊版本 1")
  expect(old).toContain("TPE → KIX")
  expect(old).toContain("請等待或取消")
  expect(renderToStaticMarkup(<PreviousRun run={run} version={1}/>)).toBe("")
})
