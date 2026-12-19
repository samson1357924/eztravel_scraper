import { expect, it } from "vitest"
import { parseFareLink } from "./fare-import"

const link = "https://flight.eztravel.com.tw/tickets-oneway-tpe-kix/?outbounddate=29%2F02%2F2032&dport=&aport=&adults=1&children=0&infants=0&direct=true&cabintype=any&airline="
it("previews one adult, any cabin and an explicit direct filter", () => {
  expect(parseFareLink(link)).toEqual({origin:"TPE",destination:"KIX",day:"2032-02-29",direct:true})
  expect(parseFareLink(link.replace("true","false"))?.direct).toBe(false)
})
it.each([
  ["2032","2031"],["https","http"],[".tw/",".tw.evil/"],[".tw/",".tw:443/"],
  ["flight.","user@flight."],["/tickets","/other/../tickets"],["kix","tpe"],
  ["adults=1","adults=2"],["children=0","children=1"],["airline=","airline=BR"],
  ["any","economy"],["true","true&%64irect=false"],["true","1"],["true","true#x"],
  ["direct=true","transfer=false"],["aport=","aport=KIX"],["true","true&extra="],
])("rejects changing %s to %s", (old, next) => {
  expect(parseFareLink(link.replace(old,next))).toBeNull()
})

it("allows the search box marker without changing criteria", () => {
  expect(parseFareLink(link + "&searchbox=t")).toEqual(parseFareLink(link))
})
it.each(["", "T", "f", "1", "t&searchbox=t", "t&%73earchbox=t", "t&airline=BR", "t&unsupported=1"])(
  "rejects invalid or repeated search box parameters %s", value => {
    expect(parseFareLink(link + "&searchbox=" + value)).toBeNull()
  },
)
