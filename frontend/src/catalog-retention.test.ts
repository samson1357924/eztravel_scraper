import { expect, it } from "vitest"
import { ApiError } from "./api"
import {
  formatUtcCutoff,
  normalizeDaysInput,
  retentionErrorMessage,
} from "./CatalogRetention"

it("normalizes leading-zero retention day inputs and rejects invalid values", () => {
  expect(normalizeDaysInput("007")).toBe("7")
  expect(normalizeDaysInput("7")).toBe("7")
  expect(normalizeDaysInput("3650")).toBe("3650")
  expect(normalizeDaysInput("")).toBe("")
  for (const bad of ["0", "0000", "3651", "-1", "7.5", "invalid"]) {
    expect(normalizeDaysInput(bad)).toBeNull()
  }
})

it("formats retention cutoffs with explicit UTC timezone label", () => {
  expect(formatUtcCutoff("2029-12-02T00:00:00+00:00")).toBe("2029-12-02 00:00:00 UTC")
  expect(formatUtcCutoff("2029-12-02T00:00:00.123456+00:00")).toBe("2029-12-02 00:00:00.123456 UTC")
  expect(formatUtcCutoff("2029-12-02T00:00:00Z")).toBe("2029-12-02 00:00:00 UTC")
})

it("instructs operators to stop retrying when retention is blocked", () => {
  const blocked = retentionErrorMessage(
    new ApiError(503, "fallback", "catalog_retention_blocked"),
    "preview",
  )
  expect(blocked).toContain("請勿重試")
  expect(blocked).toContain("完整性")
  expect(blocked).toContain("備份")
  expect(blocked).not.toContain("重新讀取")

  expect(
    retentionErrorMessage(new ApiError(409, "fallback", "catalog_retention_blocked"), "prune"),
  ).toContain("重新讀取")
  expect(
    retentionErrorMessage(new ApiError(500, "fallback", "catalog_retention_blocked"), "preview"),
  ).toBe("無法預覽清理，請重新讀取。")
  expect(retentionErrorMessage(new Error("boom"), "preview")).toBe("無法預覽清理，請重新讀取。")
})

it("distinguishes temporary database failures from damaged data", () => {
  const message = retentionErrorMessage(new ApiError(503, "fallback", "catalog_retention_busy"), "prune")
  expect(message).toContain("稍後")
  expect(message).toContain("部分完成")
  expect(message).toContain("重新預覽")
  expect(message).not.toContain("請勿重試")
})

it("does not recommend retrying an unidentified retention failure", () => {
  for (const action of ["save", "preview", "prune"] as const) {
    const message = retentionErrorMessage(new ApiError(503, "fallback"), action)
    expect(message).toContain("暫停清理")
    expect(message).not.toContain("重新讀取")
  }
})

it("warns of partial completion on storage errors", () => {
  const message = retentionErrorMessage(new ApiError(503, "fallback", "catalog_retention_storage"), "prune")
  expect(message).toContain("磁碟空間")
  expect(message).toContain("一部分")
  expect(message).not.toContain("稍後重新")
})
