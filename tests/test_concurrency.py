"""Concurrency tests for finalize / release / revocation interleavings.

Writers are serialized by SQLite's BEGIN IMMEDIATE lock. The invariant under
test: every release that succeeds had complete coverage at commit time, and a
later query never presents a stopped release as servable.
"""

from datetime import timedelta
from threading import Barrier, Thread

from tests.conftest import PINNED_NOW


NOW = PINNED_NOW
T0 = NOW - timedelta(days=10)
T1 = NOW + timedelta(days=10)
T2 = NOW + timedelta(days=40)


def iso(dt):
    return dt.isoformat()


def _make_finalized_cut(db_path):
    from app import timeutil
    from app.database import connect, init_db, write_tx
    from app.edits import create_version, finalize_version

    conn = connect(db_path)
    init_db(conn)
    now = timeutil.to_iso(timeutil.now_utc())
    with write_tx(conn):
        vid = create_version(
            conn,
            "cut",
            [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}],
            now,
        )
        finalize_version(conn, vid, now)
    conn.close()
    return vid


def test_concurrent_releases_against_single_revocation(db_path):
    from app import releases, timeutil
    from app.database import connect, init_db, write_tx
    from app.edits import ServiceError
    from app.licenses import add_license, revoke_license

    vid = _make_finalized_cut(db_path)
    now = timeutil.to_iso(timeutil.now_utc())
    conn = connect(db_path)
    init_db(conn)
    with write_tx(conn):
        lid = add_license(
            conn,
            {
                "track_id": "A",
                "frame_start": 0,
                "frame_end": 100,
                "region": "EU",
                "time_start": T0,
                "time_end": T2,
            },
            now,
        )
    conn.close()

    n = 8
    barrier = Barrier(n + 1)
    outcomes: list = []

    def worker(i):
        c = connect(db_path)
        init_db(c)
        barrier.wait()
        try:
            with write_tx(c):
                if i % 2 == 0:
                    result = releases.create_release(
                        c,
                        {
                            "version_id": vid,
                            "region": "EU",
                            "time_start": T0,
                            "time_end": T1,
                        },
                        timeutil.to_iso(timeutil.now_utc()),
                    )
                    outcomes.append(("released", result.release_id))
                else:
                    eff = revoke_license(c, lid, None, timeutil.now_utc())
                    rechecks = releases.recheck_after_revocation(
                        c, eff, timeutil.to_iso(timeutil.now_utc())
                    )
                    outcomes.append(("revoked", rechecks))
        except ServiceError as exc:
            outcomes.append(("refused", exc.status_code))
        finally:
            c.close()

    threads = [Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join(timeout=30)

    assert len(outcomes) == n
    # Exactly one revocation happened; the other revokers see 409, and any
    # release serialized after the revocation is refused with 422.
    revocations = [o for o in outcomes if o[0] == "revoked"]
    assert len(revocations) == 1
    refused = [o for o in outcomes if o[0] == "refused"]
    released = [o for o in outcomes if o[0] == "released"]
    assert {code for _, code in refused} <= {409, 422}
    # Four workers tried to revoke; one won, the other three got 409.
    assert sum(1 for _, code in refused if code == 409) == n // 2 - 1

    # Every release that won the lock before the revocation exists in the DB;
    # after the revocation re-check, all survivors with lost rights are
    # stopped. Re-open and verify no stopped release is servable.
    check = connect(db_path)
    rows = check.execute("SELECT * FROM releases ORDER BY id").fetchall()
    assert len(rows) == len(released)
    now_iso = timeutil.to_iso(timeutil.now_utc())
    for row in rows:
        refreshed = releases.refresh_release(check, row)
        if refreshed["status"] == "stopped":
            assert not releases.is_servable(refreshed, now_iso)
    # No active release may exist without coverage: the revoked license was
    # the only one, so every release must be stopped.
    active = check.execute(
        "SELECT COUNT(*) AS c FROM releases WHERE status = 'active'"
    ).fetchone()["c"]
    assert active == 0
    check.close()

    # The only acceptable refusals are "already revoked" (409) or
    # "coverage incomplete" (422) — never a silent partial success.
    assert all(code in (409, 422) for _, code in refused)
    # Releases before the revocation had full coverage; releases after it
    # were refused, so the counts add up.
    assert len(released) + sum(1 for _, c in refused if c == 422) == n // 2


def test_serial_invariant_release_then_revoke_then_query(db_path):
    from app import releases, timeutil
    from app.database import connect, init_db, write_tx
    from app.licenses import add_license, revoke_license

    vid = _make_finalized_cut(db_path)
    now = timeutil.to_iso(timeutil.now_utc())
    conn = connect(db_path)
    init_db(conn)
    with write_tx(conn):
        lid = add_license(
            conn,
            {
                "track_id": "A",
                "frame_start": 0,
                "frame_end": 100,
                "region": "EU",
                "time_start": T0,
                "time_end": T2,
            },
            now,
        )
        result = releases.create_release(
            conn,
            {"version_id": vid, "region": "EU", "time_start": T0, "time_end": T1},
            now,
        )
        rid = result.release_id
    with write_tx(conn):
        eff = revoke_license(conn, lid, None, timeutil.now_utc())
        rechecks = releases.recheck_after_revocation(
            conn, eff, timeutil.to_iso(timeutil.now_utc())
        )
    assert any(x["release_id"] == rid and x["action"] == "stopped" for x in rechecks)
    row = conn.execute("SELECT * FROM releases WHERE id = ?", (rid,)).fetchone()
    row = releases.refresh_release(conn, row)
    assert row["status"] == "stopped"
    assert not releases.is_servable(row, timeutil.to_iso(timeutil.now_utc()))
    conn.close()


def test_parallel_http_releases(client):
    """Concurrent HTTP calls: with full coverage all serialized txns succeed."""
    from threading import Barrier, Thread

    client.post(
        "/licenses",
        json={
            "track_id": "A",
            "frame_start": 0,
            "frame_end": 100,
            "region": "EU",
            "time_start": iso(T0),
            "time_end": iso(T2),
        },
    )
    vid = client.post(
        "/versions",
        json={
            "name": "cut",
            "segments": [
                {"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}
            ],
        },
    ).json()["id"]
    client.post(f"/versions/{vid}/finalize")

    n = 6
    barrier = Barrier(n)
    statuses = []

    def hit():
        barrier.wait()
        resp = client.post(
            "/releases",
            json={
                "version_id": vid,
                "region": "EU",
                "time_start": iso(T0),
                "time_end": iso(T1),
            },
        )
        statuses.append(resp.status_code)

    threads = [Thread(target=hit) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(set(statuses)) == [201]
    assert len(statuses) == n
