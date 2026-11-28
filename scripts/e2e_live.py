#!/usr/bin/env python3
"""End-to-end smoke test against a running uvicorn server (stdlib only)."""

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "http://127.0.0.1:8077"

# Windows are derived from the server's real clock: an "immediate" revocation
# then produces an uncovered instant at now rather than a scheduled stop.
_now = datetime.now(timezone.utc).replace(microsecond=0)
TS = (_now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
TM = (_now + timedelta(days=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
TE = (_now + timedelta(days=70)).strftime("%Y-%m-%dT%H:%M:%SZ")


def call(method, path, body=None, query=None):
    if query:
        path = path + "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def expect(label, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", label, detail)
    assert cond, detail


# 1. adjacent-frame licenses combine to cover frames 0..100
_, l1 = call("POST", "/licenses", {
    "track_id": "A", "frame_start": 0, "frame_end": 50, "region": "EU",
    "time_start": TS, "time_end": TE})
_, l2 = call("POST", "/licenses", {
    "track_id": "A", "frame_start": 50, "frame_end": 100, "region": "EU",
    "time_start": TS, "time_end": TE})
expect("two licenses created", l1["id"] and l2["id"])

# 2. base cut from raw, finalized
_, base = call("POST", "/versions", {
    "name": "base",
    "segments": [{"source_type": "raw", "track_id": "A", "src_in": 10, "src_out": 60}]})
s, base_f = call("POST", f"/versions/{base['id']}/finalize")
expect("base finalized", s == 200 and base_f["length_frames"] == 50)

# 3. composite reusing the same finalized segment twice + a sub-range
_, comp = call("POST", "/versions", {
    "name": "comp",
    "segments": [
        {"source_type": "edit", "source_version_id": base["id"], "src_in": 0, "src_out": 50},
        {"source_type": "edit", "source_version_id": base["id"], "src_in": 0, "src_out": 50},
        {"source_type": "edit", "source_version_id": base["id"], "src_in": 10, "src_out": 40},
    ]})
s, comp_f = call("POST", f"/versions/{comp['id']}/finalize")
expect("composite length 130", s == 200 and comp_f["length_frames"] == 130)
s, resolved = call("GET", f"/versions/{comp['id']}/resolved")
expect("resolved to 3 raw spans on track A",
       s == 200 and len(resolved["spans"]) == 3
       and all(sp["track_id"] == "A" for sp in resolved["spans"]))

# 4. region isolation: US has no rights
s, us_gaps = call("GET", f"/versions/{comp['id']}/gaps",
                  query={"region": "US", "time_start": TS, "time_end": TE})
expect("US coverage incomplete", s == 200 and us_gaps["complete"] is False
       and len(us_gaps["gaps"]) >= 1)

# 5. EU fully covered by adjacent licenses
s, eu_gaps = call("GET", f"/versions/{comp['id']}/gaps",
                  query={"region": "EU", "time_start": TS, "time_end": TE})
expect("EU coverage complete", s == 200 and eu_gaps["complete"] is True)

# 6. release refused for US, accepted for EU
s, _ = call("POST", "/releases", {
    "version_id": comp["id"], "region": "US", "time_start": TS, "time_end": TE})
expect("US release refused 422", s == 422)
s, rel = call("POST", "/releases", {
    "version_id": comp["id"], "region": "EU", "time_start": TS, "time_end": TE})
expect("EU release accepted", s == 201 and rel["status"] == "active")
rid = rel["id"]

# 7. immediate revocation of l1 -> stopped; every gap is located on the cut
# and on raw track A. The composite reuses base[10,60) three times, so l1
# (raw frames 0..50) leaves three 40-frame gaps at cut offsets 0, 50, 100.
s, rev = call("POST", f"/licenses/{l1['id']}/revoke", {"effective_at": None})
check = next(r for r in rev["rechecks"] if r["release_id"] == rid)
expect("release stopped after revocation", s == 200 and check["action"] == "stopped")
gap_offsets = [(g["edit_frame_start"], g["edit_frame_end"]) for g in check["gaps"]]
expect("three 40-frame gaps at cut offsets 0/50/100",
       gap_offsets == [(0, 40), (50, 90), (100, 130)], str(gap_offsets))
expect("every gap located on raw track A within frames 10..50",
       all(loc["track_id"] == "A" and loc["track_frame_start"] >= 10
           and loc["track_frame_end"] <= 50
           for g in check["gaps"] for loc in g["raw_locations"]))
s, rel_after = call("GET", f"/releases/{rid}")
expect("stopped release not servable",
       rel_after["status"] == "stopped" and rel_after["servable"] is False)
s, events = call("GET", f"/releases/{rid}/events")
expect("stop history retained", s == 200 and len(events) == 1)
# l2 untouched
s, l2_row = call("GET", f"/licenses/{l2['id']}")
expect("second license not revoked", l2_row["revoked_at"] is None)

# 8. replacement license -> fresh release accepted; old one stays stopped
call("POST", "/licenses", {
    "track_id": "A", "frame_start": 0, "frame_end": 50, "region": "EU",
    "time_start": TS, "time_end": TE})
s, rel2 = call("POST", "/releases", {
    "version_id": comp["id"], "region": "EU", "time_start": TS, "time_end": TE})
expect("re-scheduled release accepted", s == 201)
s, old = call("GET", f"/releases/{rid}")
expect("old release never auto-revived", old["status"] == "stopped")
s, new = call("GET", f"/releases/{rel2['id']}")
expect("new release active", new["status"] == "active")

# 8b. a future-effective revocation schedules a stop but keeps serving now
_, l3 = call("POST", "/licenses", {
    "track_id": "A", "frame_start": 0, "frame_end": 100, "region": "APAC",
    "time_start": TS, "time_end": TE})
s, rel3 = call("POST", "/releases", {
    "version_id": comp["id"], "region": "APAC", "time_start": TS, "time_end": TE})
expect("APAC release accepted", s == 201)
s, rev3 = call("POST", f"/licenses/{l3['id']}/revoke",
               {"effective_at": TM})
check3 = next(r for r in rev3["rechecks"] if r["release_id"] == rel3["id"])
expect("future revocation schedules stop without stopping now",
       s == 200 and check3["action"] == "scheduled_stop")
s, rel3_row = call("GET", f"/releases/{rel3['id']}")
expect("scheduled release still servable now",
       rel3_row["status"] == "active" and rel3_row["servable"] is True
       and rel3_row["scheduled_stop_at"] is not None)

# 9. validation rules
s, _ = call("POST", "/versions", {
    "name": "ghost",
    "segments": [{"source_type": "edit", "source_version_id": 99999,
                  "src_in": 0, "src_out": 5}]})
expect("reference to missing version -> 404", s == 404)
s, oob = call("POST", "/versions", {
    "name": "oob",
    "segments": [{"source_type": "edit", "source_version_id": base["id"],
                  "src_in": 0, "src_out": 999}]})
expect("out-of-bounds draft created (checked at finalize)", s == 201)
s, body = call("POST", f"/versions/{oob['id']}/finalize")
expect("finalize rejects out-of-bounds segment -> 400", s == 400, body)

# 10. half-open boundaries enforced by validation
s, _ = call("POST", "/licenses", {
    "track_id": "A", "frame_start": 5, "frame_end": 5, "region": "EU",
    "time_start": TS, "time_end": TE})
expect("empty frame range -> 422", s == 422)

# 11. quota packs + bookings + check-in (real clock: book a near-future
# screening and wait for its window to open so it can be verified).
import time

LATAM_TS = (_now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
LATAM_TE = (_now + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
_, l_latam = call("POST", "/licenses", {
    "track_id": "A", "frame_start": 0, "frame_end": 100, "region": "LATAM",
    "time_start": TS, "time_end": TE})
_, v_latam = call("POST", "/versions", {
    "name": "latam",
    "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]})
call("POST", f"/versions/{v_latam['id']}/finalize")
_, rel_latam = call("POST", "/releases", {
    "version_id": v_latam["id"], "region": "LATAM",
    "time_start": TS, "time_end": TE})
expect("LATAM release accepted", rel_latam["status"] == "active")

s, pack = call("POST", "/quota-packs", {
    "name": "latam-pack", "total_slots": 2, "regions": ["LATAM", "EU"],
    "time_start": (_now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "time_end": (_now + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")})
expect("quota pack created", s == 201 and pack["free_slots"] == 2, pack)

window_start = _now + timedelta(seconds=5)
window_end = _now + timedelta(days=2)
s, booking = call("POST", "/bookings", {
    "release_id": rel_latam["id"],
    "time_start": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "time_end": window_end.strftime("%Y-%m-%dT%H:%M:%SZ")})
expect("booking accepted", s == 201 and booking["status"] == "booked", booking)

# Check-in before its window opens is refused.
s, body = call("POST", f"/bookings/{booking['id']}/check-in")
expect("check-in before window -> 409", s == 409, body)

# Wait for the window, then verify inside it.
wait = (window_start - datetime.now(timezone.utc)).total_seconds() + 1
if wait > 0:
    time.sleep(wait)
s, checked = call("POST", f"/bookings/{booking['id']}/check-in")
expect("check-in inside window accepted", s == 200 and checked["booking"]["status"] == "checked_in",
       checked)
expect("check-in reports the consumed pack", checked["pack"]["id"] == pack["id"]
       and checked["pack"]["checked_in_slots"] == 1)
s, again = call("POST", f"/bookings/{booking['id']}/check-in")
expect("same screening cannot be charged twice -> 409", s == 409)

s, usage = call("GET", f"/quota-packs/{pack['id']}/usage")
expect("pack usage lists the verified screening",
       usage["checked_in_slots"] == 1
       and [b["id"] for b in usage["checked_in_bookings"]] == [booking["id"]])

# Cancellation of a verified screening is refused and the slot is preserved.
s, _ = call("POST", f"/bookings/{booking['id']}/cancel")
expect("cannot cancel a checked-in booking -> 409", s == 409)

# A second, unstarted booking can be cancelled, freeing its claim.
s, b2 = call("POST", "/bookings", {
    "release_id": rel_latam["id"],
    "time_start": (_now + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "time_end": (_now + timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")})
expect("second booking accepted (one slot left)", s == 201)
s, _ = call("POST", f"/bookings/{b2['id']}/cancel")
expect("pending booking cancelled", s == 200)
s, b2row = call("GET", f"/bookings/{b2['id']}")
expect("cancelled booking reported", b2row["status"] == "cancelled")

# Revocation invalidates unstarted bookings for that release immediately.
s, b3 = call("POST", "/bookings", {
    "release_id": rel_latam["id"],
    "time_start": (_now + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "time_end": (_now + timedelta(days=22)).strftime("%Y-%m-%dT%H:%M:%SZ")})
expect("third booking accepted (freed slot reused)", s == 201)
s, rev = call("POST", f"/licenses/{l_latam['id']}/revoke", {"effective_at": None})
expect("revocation expires the pending booking",
       b3["id"] in [x["id"] for x in rev["expired_bookings"]])
s, b3row = call("GET", f"/bookings/{b3['id']}")
expect("booking expired, not auto-restored", s == 200 and b3row["status"] == "expired")
s, _ = call("POST", f"/bookings/{b3['id']}/check-in")
expect("expired booking cannot be verified -> 409", s == 409)
s, usage = call("GET", f"/quota-packs/{pack['id']}/usage")
expect("checked-in slot survives revocation", usage["checked_in_slots"] == 1)

print("\nAll end-to-end assertions passed.")
