// Match the raw URL before decoding. URL normalization would hide credentials,
// dot segments or explicit ports that are outside the supported link format.
export function parseFareLink(link: string) {
  if (link.length > 2048 || /[\s#\\]/.test(link)) return null
  const parts = /^https:\/\/flight\.eztravel\.com\.tw\/tickets-oneway-([a-zA-Z]{3,4})-([a-zA-Z]{3,4})\/?\?(.+)$/.exec(link)
  if (!parts) return null
  const origin = parts[1].toUpperCase()
  const destination = parts[2].toUpperCase()
  if (origin === destination) return null
  const fixed = new Map(Object.entries({
    adults:"1", children:"0", infants:"0", airline:"", cabintype:"any", dport:"", aport:"", searchbox:"t",
  }))
  const args = new URLSearchParams(parts[3])
  for (const [key, value] of args) {
    if (args.getAll(key).length !== 1) return null
    if (key !== "outbounddate" && key !== "direct" && fixed.get(key) !== value) return null
  }
  const direct = args.get("direct")
  if (direct !== "true" && direct !== "false") return null
  const date = /^(\d{2})\/(\d{2})\/([1-9]\d{3})$/.exec(args.get("outbounddate") ?? "")
  if (!date) return null
  const day = [date[3], date[2], date[1]].join("-")
  if (!Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0,10) !== day) return null
  return { origin, destination, day, direct:direct === "true" }
}
