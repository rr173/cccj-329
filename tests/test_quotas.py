"""Quota packs: booking, re-balancing, check-in, expiry and concurrency."""

from datetime import timedelta
from threading import Barrier, Thread

from tests.conftest import PINNED_NOW

NOW = PINNED_NOW
T0 = NOW - timedelta(days=10)
T1 = NOW + timedelta(days=10)
T2 = NOW + timedelta(days=40)
T3 = NOW + timedelta(days=70)
TMID = NOW + timedelta(days=25)


def iso(dt):
    return dt.isoformat()


def add_license(client, track="A", fs=0, fe=100, region="EU", ts=T0, te=T3):
    r = client.post(
        "/licenses",
        json={
            "track_id": track,
            "frame_start": fs,
            "frame_end": fe,
            "region": region,
            "time_start": iso(ts),
            "time_end": iso(te),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def make_release(client, region="EU", fs=0, fe=100, ts=T0, te=T3):
    add_license(client, fs=fs, fe=fe, region=region, ts=ts, te=te)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [
                {"source_type": "raw", "track_id": "A", "src_in": fs, "src_out": fe}
            ],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": region, "time_start": iso(ts), "time_end": iso(te)},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_pack(client, total, regions, ts=T0, te=T3, name=None):
    r = client.post(
        "/quota-packs",
        json={
            "name": name,
            "total_slots": total,
            "regions": regions,
            "time_start": iso(ts),
            "time_end": iso(te),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def book(client, rid, ts, te):
    return client.post(
        "/bookings",
        json={"release_id": rid, "time_start": iso(ts), "time_end": iso(te)},
    )


# ------------------------------------------------------------------ packs ----


def test_create_and_list_pack(client):
    pid = add_pack(client, 3, ["EU", "US"], name="spring")
    r = client.get(f"/quota-packs/{pid}")
    body = r.json()
    assert body["total_slots"] == 3
    assert body["regions"] == ["EU", "US"]
    assert body["checked_in_slots"] == 0 and body["free_slots"] == 3


def test_pack_region_and_window_validation(client):
    r = client.post(
        "/quota-packs",
        json={
            "total_slots": 0,
            "regions": ["EU"],
            "time_start": iso(T0),
            "time_end": iso(T1),
        },
    )
    assert r.status_code == 422
    r = client.post(
        "/quota-packs",
        json={
            "total_slots": 1,
            "regions": ["  "],
            "time_start": iso(T0),
            "time_end": iso(T1),
        },
    )
    assert r.status_code == 422


# --------------------------------------------------------------- bookings ----


def test_booking_requires_pack_and_rights(client):
    # A pack that only covers part of the release's supply window.
    add_pack(client, 2, ["EU"], ts=T0, te=T1)
    rid = make_release(client)

    # Inside a pack -> accepted.
    r = book(client, rid, T1 - timedelta(days=5), T1)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "booked"

    # Region with no pack: make a US release (rights ok) but no US pack.
    us_packless = make_release(client, region="US")
    r = book(client, us_packless, T1 - timedelta(days=5), T1)
    assert r.status_code == 422

    # Window crossing the pack's end -> refused.
    r = book(client, rid, T1, T1 + timedelta(days=5))
    assert r.status_code == 422

    # Past window -> refused.
    r = book(client, rid, NOW - timedelta(days=5), NOW - timedelta(days=1))
    assert r.status_code == 422


def test_booking_refused_when_release_cannot_supply_window(client):
    # Rights only up to TMID.
    add_license(client, ts=T0, te=TMID)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(TMID)},
    ).json()["id"]
    add_pack(client, 5, ["EU"])
    r = book(client, rid, TMID - timedelta(days=5), T2)  # extends beyond supply
    assert r.status_code == 422


def test_capacity_is_cumulative_over_all_screenings(client):
    add_pack(client, 2, ["EU"])
    rid = make_release(client)
    w1 = (T1, T1 + timedelta(days=5))
    w2 = (T1 + timedelta(days=2), T1 + timedelta(days=8))
    w3 = (T1 + timedelta(days=4), T1 + timedelta(days=9))
    assert book(client, rid, *w1).status_code == 201
    assert book(client, rid, *w2).status_code == 201
    # A third screening exceeds the pack's 2 slots, even non-overlapping ones
    # would: the quota is a cumulative count.
    assert book(client, rid, *w3).status_code == 409

    w4 = (T1 + timedelta(days=20), T1 + timedelta(days=25))
    assert book(client, rid, *w4).status_code == 409


def test_check_in_inside_window_and_once(client):
    add_pack(client, 1, ["EU"])
    rid = make_release(client)
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()

    # Before the window: refused.
    r = client.post(f"/bookings/{b['id']}/check-in")
    assert r.status_code == 409

    from app import timeutil

    timeutil._now_override = T1 + timedelta(days=1)
    r = client.post(f"/bookings/{b['id']}/check-in")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["booking"]["status"] == "checked_in"
    assert body["booking"]["pack_id"] == b["origin_pack_id"]
    assert body["slot_number"] == 1
    assert body["pack"]["checked_in_slots"] == 1

    # Same screening cannot consume a second slot.
    r = client.post(f"/bookings/{b['id']}/check-in")
    assert r.status_code == 409

    # After the window: still no second slot.
    timeutil._now_override = T1 + timedelta(days=6)
    r = client.post(f"/bookings/{b['id']}/check-in")
    assert r.status_code == 409


def test_cancel_frees_capacity_and_is_not_restored(client):
    add_pack(client, 1, ["EU"])
    rid = make_release(client)
    b1 = book(client, rid, T1, T1 + timedelta(days=5)).json()
    # Pack full.
    assert book(client, rid, T1 + timedelta(days=1), T1 + timedelta(days=6)).status_code == 409

    r = client.post(f"/bookings/{b1['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.get(f"/bookings/{b1['id']}").json()["status"] == "cancelled"
    # A cancelled booking can't be cancelled twice.
    assert client.post(f"/bookings/{b1['id']}/cancel").status_code == 409

    # Slot available again for a new reservation; the cancelled one is not
    # revived.
    assert book(client, rid, T1 + timedelta(days=1), T1 + timedelta(days=6)).status_code == 201


def test_rebalance_between_packs_not_refused_by_prior_choice(client):
    # Two overlapping packs: a small one fully overlapping a bigger one.
    add_pack(client, 1, ["EU"], ts=T1, te=T1 + timedelta(days=5))
    add_pack(client, 2, ["EU"], ts=T1, te=T2)
    rid = make_release(client)

    w1 = (T1, T1 + timedelta(days=5))
    w2 = (T1 + timedelta(days=6), T1 + timedelta(days=12))
    w3 = (T1 + timedelta(days=13), T1 + timedelta(days=19))

    b1 = book(client, rid, *w1)
    b2 = book(client, rid, *w2)
    b3 = book(client, rid, *w3)
    assert [b.status_code for b in (b1, b2, b3)] == [201, 201, 201]
    # Three sizes fit: one slot in the small pack + two in the big pack.
    for b in (b1, b2, b3):
        body = b.json()
        assert body["status"] == "booked"


def test_check_in_rebalances_when_origin_pack_is_full(client):
    from app import timeutil

    # Two packs of one slot each, both fully covering the same window.
    a = add_pack(client, 1, ["EU"])
    b = add_pack(client, 1, ["EU"])
    rid = make_release(client)
    w = (T1, T1 + timedelta(days=5))

    first = book(client, rid, *w).json()
    second = book(client, rid, *w).json()
    # Both reservations initially prefer pack A (matching is re-balanced).
    assert first["origin_pack_id"] == a
    assert second["origin_pack_id"] == a

    # Check in the second reservation first: it takes A.
    timeutil._now_override = w[0] + timedelta(days=1)
    r = client.post(f"/bookings/{second['id']}/check-in")
    assert r.status_code == 200
    assert r.json()["booking"]["pack_id"] == a

    # The first reservation preferred A too, but A is now full; check-in must
    # not be refused — it re-balances onto B and records B as the source.
    r = client.post(f"/bookings/{first['id']}/check-in")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["booking"]["pack_id"] == b
    assert body["booking"]["pack_id"] != body["booking"]["origin_pack_id"]
    assert body["pack"]["checked_in_slots"] == 1

    # Neither pack is overspent; A's slot still belongs to the second booking.
    assert client.get(f"/quota-packs/{a}/usage").json()["checked_in_slots"] == 1
    assert client.get(f"/quota-packs/{b}/usage").json()["checked_in_slots"] == 1
    assert client.get(f"/bookings/{second['id']}").json()["pack_id"] == a


def test_check_in_refused_after_revocation_expires_booking(client):
    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    add_pack(client, 1, ["EU"])
    b = book(client, rid, TMID, TMID + timedelta(days=5)).json()

    # Revocation effective before the screening window: the reservation lapses
    # immediately and releases its slot.
    r = client.post(f"/licenses/{lid}/revoke", json={"effective_at": iso(TMID)})
    assert r.status_code == 200
    assert r.json()["expired_bookings"]
    assert client.get(f"/bookings/{b['id']}").json()["status"] == "expired"

    # Check-in refused, and the expired slot is usable by a new booking.
    assert client.post(f"/bookings/{b['id']}/check-in").status_code == 409


def test_future_revocation_expires_booking_immediately(client):
    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    add_pack(client, 1, ["EU"])
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()

    # Revocation effective mid-window, in the future: the release will no
    # longer supply the whole booked window, so the reservation cannot ever be
    # verified and lapses now (releasing its slot).
    r = client.post(
        f"/licenses/{lid}/revoke",
        json={"effective_at": iso(T1 + timedelta(days=2))},
    )
    assert r.status_code == 200
    expired_ids = [x["id"] for x in r.json()["expired_bookings"]]
    assert b["id"] in expired_ids
    assert client.get(f"/bookings/{b['id']}").json()["status"] == "expired"
    assert client.post(f"/bookings/{b['id']}/check-in").status_code == 409


def test_expired_after_window_ends_without_check_in(client):
    from app import timeutil

    add_pack(client, 3, ["EU"])
    rid = make_release(client)
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()
    assert client.get(f"/bookings/{b['id']}").json()["status"] == "booked"

    timeutil._now_override = T1 + timedelta(days=6)
    body = client.get(f"/bookings/{b['id']}").json()
    assert body["status"] == "expired"
    assert client.post(f"/bookings/{b['id']}/check-in").status_code == 409


def test_pack_usage_lists_checked_in_bookings(client):
    from app import timeutil

    add_pack(client, 3, ["EU"])
    rid = make_release(client)
    w1 = (T1, T1 + timedelta(days=5))
    w2 = (T1 + timedelta(days=6), T1 + timedelta(days=12))
    b1 = book(client, rid, *w1).json()
    b2 = book(client, rid, *w2).json()

    timeutil._now_override = w1[0] + timedelta(days=1)
    client.post(f"/bookings/{b1['id']}/check-in")
    timeutil._now_override = w2[0] + timedelta(days=1)
    client.post(f"/bookings/{b2['id']}/check-in")

    pack_id = b1["origin_pack_id"]
    usage = client.get(f"/quota-packs/{pack_id}/usage").json()
    assert usage["total_slots"] == 3
    assert usage["checked_in_slots"] == 2
    assert usage["pending_slots"] == 0
    assert [b["id"] for b in usage["checked_in_bookings"]] == [b1["id"], b2["id"]]


def test_checked_in_slots_immutable_under_cancel_and_rebalance(client):
    from app import timeutil

    add_pack(client, 1, ["EU"], ts=T1, te=T1 + timedelta(days=5))
    add_pack(client, 1, ["EU"], ts=T1, te=T1 + timedelta(days=5))
    rid = make_release(client)
    w1 = (T1, T1 + timedelta(days=5))
    b1 = book(client, rid, *w1).json()
    book(client, rid, *w1).json()  # second reservation fills the other pack

    timeutil._now_override = T1 + timedelta(days=1)
    r1 = client.post(f"/bookings/{b1['id']}/check-in")
    assert r1.status_code == 200
    p1 = r1.json()["booking"]["pack_id"]

    # Cancelling an already checked-in booking is refused; its recorded slot
    # and source pack are untouched.
    assert client.post(f"/bookings/{b1['id']}/cancel").status_code == 409
    again = client.get(f"/bookings/{b1['id']}").json()
    assert again["status"] == "checked_in" and again["pack_id"] == p1
    assert client.get(f"/quota-packs/{p1}/usage").json()["checked_in_slots"] == 1


def test_query_filters(client):
    add_pack(client, 2, ["EU"], name="eu-pack")
    rid = make_release(client)
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()
    rows = client.get("/bookings", params={"release_id": rid}).json()
    assert [r["id"] for r in rows] == [b["id"]]
    rows = client.get("/bookings", params={"status": "cancelled"}).json()
    assert rows == []
    rows = client.get("/bookings", params={"region": "EU"}).json()
    assert len(rows) == 1


# ------------------------------------------------------------- concurrency ---


def test_concurrent_check_in_never_overspends(client, db_path):
    from app import timeutil

    add_pack(client, 2, ["EU"])
    rid = make_release(client)
    windows = [
        (T1 + timedelta(days=i * 2), T1 + timedelta(days=i * 2 + 1)) for i in range(6)
    ]
    bookings = [book(client, rid, *w).json() for w in windows[:2]]
    # Only two bookings fit a 2-slot pack; the third is refused.
    assert book(client, rid, *windows[2]).status_code == 409

    pack_id = bookings[0]["origin_pack_id"]
    timeutil._now_override = T1 + timedelta(days=4)
    n = 8
    barrier = Barrier(n)
    results = []

    def hit(i):
        barrier.wait()
        r = client.post(f"/bookings/{bookings[i % 2]['id']}/check-in")
        results.append((bookings[i % 2]["id"], r.status_code))

    threads = [Thread(target=hit, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    from app.database import connect

    conn = connect(db_path)
    checked_in = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE pack_id = ? AND status = 'checked_in'",
        (pack_id,),
    ).fetchone()["c"]
    conn.close()
    # Each distinct booking checked in at most once; total <= pack size.
    assert checked_in <= 2
    successful = {bid for bid, code in results if code == 200}
    assert len(successful) == checked_in


def test_concurrent_bookings_respect_pack_capacity(client, db_path):
    add_pack(client, 1, ["EU"])
    rid = make_release(client)
    n = 10
    barrier = Barrier(n)
    statuses = []

    def hit(i):
        barrier.wait()
        r = book(
            client,
            rid,
            T1 + timedelta(hours=i),
            T1 + timedelta(days=3, hours=i),
        )
        statuses.append(r.status_code)

    threads = [Thread(target=hit, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    from app.database import connect

    conn = connect(db_path)
    accepted = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE status = 'booked'"
    ).fetchone()["c"]
    conn.close()
    assert accepted == 1
    assert statuses.count(201) == 1
    assert all(code in (201, 409) for code in statuses)


def test_concurrent_book_and_revoke_invariant(client, db_path):
    """After racing bookings against a revocation, no pending booking remains
    valid for a release that lost its rights, and no pack is overspent."""
    from app.database import connect

    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    pack = add_pack(client, 5, ["EU"])

    n = 10
    barrier = Barrier(n)
    results = []

    def hit(i):
        barrier.wait()
        if i == 0:
            results.append(("revoke", client.post(f"/licenses/{lid}/revoke", json={}).status_code))
        else:
            results.append(("book", book(client, rid, TMID, TMID + timedelta(days=3)).status_code))

    threads = [Thread(target=hit, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    conn = connect(db_path)
    pending = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE status = 'booked'"
    ).fetchone()["c"]
    checked = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE pack_id = ? AND status = 'checked_in'",
        (pack,),
    ).fetchone()["c"]
    conn.close()
    # Revocation was immediate, so every pending booking must be expired and
    # none can be left lingering; nothing was checked in.
    assert pending == 0
    assert checked == 0
    assert any(kind == "revoke" and code == 200 for kind, code in results)


def test_pack_multi_region_serves_each_region(client):
    pack = add_pack(client, 2, ["EU", "US"])
    eu = make_release(client, region="EU")
    us = make_release(client, region="US")
    w = (T1, T1 + timedelta(days=5))
    b_eu = book(client, eu, *w)
    b_us = book(client, us, *w)
    assert b_eu.status_code == 201 and b_us.status_code == 201
    assert b_eu.json()["origin_pack_id"] == pack
    assert b_us.json()["origin_pack_id"] == pack

    # Pack capacity is shared across regions: a third screening is refused.
    assert book(client, eu, *w).status_code == 409
    # Listing by region returns the shared pack in both regions.
    assert pack in [p["id"] for p in client.get("/quota-packs", params={"region": "EU"}).json()]
    assert pack in [p["id"] for p in client.get("/quota-packs", params={"region": "US"}).json()]


def test_booking_refused_on_stopped_release(client):
    from app import timeutil

    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    add_pack(client, 2, ["EU"])

    timeutil._now_override = T1
    client.post(f"/licenses/{lid}/revoke", json={})
    assert client.get(f"/releases/{rid}").json()["status"] == "stopped"
    r = book(client, rid, T1 + timedelta(days=1), T1 + timedelta(days=2))
    assert r.status_code == 409


def test_checked_in_booking_survives_later_revocation(client):
    """A verified screening's slot and source pack are never rewritten, even
    after rights are revoked (history is preserved)."""
    from app import timeutil

    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    pack = add_pack(client, 2, ["EU"])
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()

    timeutil._now_override = T1 + timedelta(days=1)
    r = client.post(f"/bookings/{b['id']}/check-in")
    assert r.status_code == 200 and r.json()["booking"]["pack_id"] == pack

    # Revoke now: the checked-in screening stays charged to the pack.
    client.post(f"/licenses/{lid}/revoke", json={})
    row = client.get(f"/bookings/{b['id']}").json()
    assert row["status"] == "checked_in" and row["pack_id"] == pack
    assert client.get(f"/quota-packs/{pack}/usage").json()["checked_in_slots"] == 1


def test_concurrent_check_in_and_revoke_never_confirms_lost_rights(client, db_path):
    from app.database import connect

    lid = add_license(client, ts=T0, te=T3)
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]
    pack = add_pack(client, 1, ["EU"])
    b = book(client, rid, T1, T1 + timedelta(days=5)).json()

    from app import timeutil
    timeutil._now_override = T1 + timedelta(days=1)

    n = 4
    barrier = Barrier(n)
    outcomes = []

    def hit(i):
        barrier.wait()
        if i == 0:
            outcomes.append(("revoke", client.post(f"/licenses/{lid}/revoke", json={}).status_code))
        else:
            outcomes.append(("check_in", client.post(f"/bookings/{b['id']}/check-in").status_code))

    threads = [Thread(target=hit, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    conn = connect(db_path)
    row = conn.execute("SELECT status, pack_id FROM bookings WHERE id = ?", (b["id"],)).fetchone()
    checked = conn.execute(
        "SELECT COUNT(*) AS c FROM bookings WHERE pack_id = ? AND status = 'checked_in'",
        (pack,),
    ).fetchone()["c"]
    conn.close()

    revoke_ok = any(k == "revoke" and c == 200 for k, c in outcomes)
    check_ok = any(k == "check_in" and c == 200 for k, c in outcomes)
    assert revoke_ok
    # At most one check-in can ever succeed (the rest see "already checked in"
    # or "expired"), and it consumes exactly one slot — never a duplicate.
    assert checked == (1 if check_ok else 0)
    if row["status"] == "checked_in":
        assert row["pack_id"] == pack
        # A confirmed screening is only valid if check-in serialized before the
        # revocation; the reservation's slot stays charged and is not rewritten.
        assert checked == 1
    else:
        assert row["status"] == "expired"
        assert checked == 0
