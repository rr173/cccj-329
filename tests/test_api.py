"""End-to-end API tests for the distribution rights service."""

from datetime import datetime, timedelta, timezone

import pytest

from app.timeutil import parse_iso
from tests.conftest import PINNED_NOW


# All instants are relative to the pinned service clock (see conftest.py).
NOW = PINNED_NOW
T0 = NOW - timedelta(days=10)   # window started before now
T1 = NOW + timedelta(days=10)
T2 = NOW + timedelta(days=40)
T3 = NOW + timedelta(days=70)
TMID = NOW + timedelta(days=25)


def same_instant(actual: str, expected: datetime) -> bool:
    return parse_iso(actual) == expected.astimezone(timezone.utc)


def iso(dt):
    return dt.isoformat()


def add_license(client, track, fs, fe, region="EU", ts=T0, te=T3):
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


def create_version(client, name, segments):
    r = client.post("/versions", json={"name": name, "segments": segments})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def finalize(client, vid):
    r = client.post(f"/versions/{vid}/finalize")
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------- licenses -----


def test_half_open_validation(client):
    r = client.post(
        "/licenses",
        json={
            "track_id": "A",
            "frame_start": 10,
            "frame_end": 10,
            "region": "EU",
            "time_start": iso(T0),
            "time_end": iso(T1),
        },
    )
    assert r.status_code == 422
    r = client.post(
        "/licenses",
        json={
            "track_id": "A",
            "frame_start": 0,
            "frame_end": 5,
            "region": "EU",
            "time_start": iso(T1),
            "time_end": iso(T0),
        },
    )
    assert r.status_code == 422


def test_revocation_future_effective_keeps_current_rights(client):
    lid = add_license(client, "A", 0, 100)
    vid = create_version(
        client, "v1", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    )
    assert r.status_code == 201, r.text
    release_id = r.json()["id"]

    # Revocation effective in the future: supply continues now, but a
    # scheduled stop is recorded at the revocation instant.
    r = client.post(
        f"/licenses/{lid}/revoke", json={"effective_at": iso(T2)}
    )
    assert r.status_code == 200
    check = next(x for x in r.json()["rechecks"] if x["release_id"] == release_id)
    assert check["action"] == "scheduled_stop"
    assert same_instant(check["stopped_at"], T2)

    r = client.get(f"/releases/{release_id}")
    body = r.json()
    assert body["status"] == "active"
    assert body["servable"] is True
    assert same_instant(body["scheduled_stop_at"], T2)

    # If a replacement license arrives before the stop instant, the schedule
    # is cleared on the next re-check and the release stays fully active.
    add_license(client, "A", 0, 100, ts=T0, te=T3)
    r = client.post(f"/releases/{release_id}/recheck")
    assert r.json()["action"] == "kept"
    r = client.get(f"/releases/{release_id}")
    assert r.json()["scheduled_stop_at"] is None
    assert r.json()["servable"] is True


def test_revocation_past_effective_rejected(client):
    lid = add_license(client, "A", 0, 100)
    r = client.post(
        f"/licenses/{lid}/revoke",
        json={"effective_at": iso(NOW - timedelta(days=1))},
    )
    assert r.status_code == 422


def test_revoke_one_license_preserves_another(client):
    l1 = add_license(client, "A", 0, 50, ts=T0, te=T3)
    l2 = add_license(client, "A", 50, 100, ts=T0, te=T3)
    vid = create_version(
        client, "v1", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T1)},
    )
    assert r.status_code == 201
    release_id = r.json()["id"]

    # Immediate revocation: only frames 0..50 lose coverage, so the release
    # is stopped from the current instant while license 2 stays untouched.
    r = client.post(f"/licenses/{l1}/revoke", json={"effective_at": None})
    assert r.status_code == 200
    check = next(x for x in r.json()["rechecks"] if x["release_id"] == release_id)
    assert check["action"] == "stopped"
    # License 2 is untouched.
    r = client.get(f"/licenses/{l2}")
    assert r.json()["revoked_at"] is None
    # The stopped release keeps its history; gap points at frames 0..50.
    gap = check["gaps"][0]
    assert gap["edit_frame_start"] == 0 and gap["edit_frame_end"] == 50
    assert gap["raw_locations"][0]["track_id"] == "A"


# ------------------------------------------------------------- versions -----


def test_version_reference_and_multiple_uses(client):
    add_license(client, "A", 0, 100)
    base = create_version(
        client, "base", [{"source_type": "raw", "track_id": "A", "src_in": 10, "src_out": 60}]
    )
    finalize(client, base)
    # Reuse the same finalized segment twice, plus a sub-range once.
    vid = create_version(
        client,
        "composite",
        [
            {"source_type": "edit", "source_version_id": base, "src_in": 0, "src_out": 50},
            {"source_type": "edit", "source_version_id": base, "src_in": 0, "src_out": 50},
            {"source_type": "edit", "source_version_id": base, "src_in": 10, "src_out": 40},
        ],
    )
    out = finalize(client, vid)
    assert out["length_frames"] == 50 + 50 + 30
    r = client.get(f"/versions/{vid}/resolved")
    spans = r.json()["spans"]
    assert [(s["track_id"], s["track_frame_start"], s["track_frame_end"]) for s in spans] == [
        ("A", 10, 60),
        ("A", 10, 60),
        ("A", 20, 50),
    ]
    assert [s["edit_frame_start"] for s in spans] == [0, 50, 100]


def test_reject_nonexistent_draft_and_out_of_bounds(client):
    # Referencing a version that does not exist is rejected at creation.
    r = client.post(
        "/versions",
        json={
            "name": "bad",
            "segments": [
                {"source_type": "edit", "source_version_id": 999, "src_in": 0, "src_out": 5}
            ],
        },
    )
    assert r.status_code == 404

    good = create_version(
        client, "good", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 10}]
    )
    finalize(client, good)
    bad = create_version(
        client,
        "bad2",
        [{"source_type": "edit", "source_version_id": good, "src_in": 0, "src_out": 11}],
    )
    r = client.post(f"/versions/{bad}/finalize")
    assert r.status_code == 400

    draft = create_version(
        client, "draft", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 5}]
    )
    ref_draft = create_version(
        client,
        "ref-draft",
        [{"source_type": "edit", "source_version_id": draft, "src_in": 0, "src_out": 5}],
    )
    r = client.post(f"/versions/{ref_draft}/finalize")
    assert r.status_code == 400


def test_reject_recursive_reference_at_service_layer(client, db_path):
    """API ordering can't create cycles; exercise the detector directly."""
    from app import timeutil
    from app.database import connect, init_db, write_tx
    from app.edits import ServiceError, expand_version

    conn = connect(db_path)
    init_db(conn)
    now = timeutil.to_iso(timeutil.now_utc())
    with write_tx(conn):
        c1 = conn.execute(
            "INSERT INTO edit_versions (name, status, length_frames, created_at) "
            "VALUES ('c1','finalized', 5, ?)",
            (now,),
        ).lastrowid
        c2 = conn.execute(
            "INSERT INTO edit_versions (name, status, length_frames, created_at) "
            "VALUES ('c2','finalized', 5, ?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO edit_segments (version_id, position, source_type, "
            "source_version_id, src_in, src_out) VALUES (?,0,'edit',?,0,5)",
            (c1, c2),
        )
        conn.execute(
            "INSERT INTO edit_segments (version_id, position, source_type, "
            "source_version_id, src_in, src_out) VALUES (?,0,'edit',?,0,5)",
            (c2, c1),
        )
    with pytest.raises(ServiceError) as ei:
        expand_version(conn, c1)
    assert "recursive" in ei.value.message
    conn.close()


def test_finalized_content_is_immutable(client):
    add_license(client, "A", 0, 100)
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 20}]
    )
    finalize(client, vid)
    r = client.post(f"/versions/{vid}/finalize")
    assert r.status_code == 409


# ------------------------------------------------------------- coverage -----


def test_gaps_two_dimensional_frame_and_time(client):
    # License covers frames 0..50 for the whole window; frames 50..100 only
    # for the first half of the window.
    add_license(client, "A", 0, 50, ts=T0, te=T2)
    add_license(client, "A", 50, 100, ts=T0, te=TMID)
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.get(
        f"/versions/{vid}/gaps",
        params={"region": "EU", "time_start": iso(T0), "time_end": iso(T2)},
    )
    assert r.status_code == 200
    report = r.json()
    assert report["complete"] is False
    gap = report["gaps"][0]
    # Frame gap 50..100, time gap TMID..T2, located on the cut and on raw A.
    assert gap["edit_frame_start"] == 50 and gap["edit_frame_end"] == 100
    assert same_instant(gap["time_start"], TMID) and same_instant(gap["time_end"], T2)
    loc = gap["raw_locations"][0]
    assert loc["track_id"] == "A" and loc["track_frame_start"] == 50 and loc["track_frame_end"] == 100


def test_adjacent_and_overlapping_licenses_combine(client):
    add_license(client, "A", 0, 50, ts=T0, te=TMID)
    add_license(client, "A", 50, 100, ts=T0, te=TMID)  # adjacent frames
    add_license(client, "A", 0, 100, ts=TMID, te=T2)  # adjacent time window
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.get(
        f"/versions/{vid}/gaps",
        params={"region": "EU", "time_start": iso(T0), "time_end": iso(T2)},
    )
    assert r.json()["complete"] is True


def test_region_isolation(client):
    add_license(client, "A", 0, 100, region="EU")
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "US", "time_start": iso(T0), "time_end": iso(T1)},
    )
    assert r.status_code == 422


# ------------------------------------------------------------- releases -----


def test_release_lifecycle_stop_and_history(client):
    lid = add_license(client, "A", 0, 100, ts=T0, te=T3)
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    )
    assert r.status_code == 201
    rid = r.json()["id"]

    # Immediate revocation: supply stops from the current instant; earlier
    # legal screening history is preserved.
    r = client.post(f"/licenses/{lid}/revoke", json={"effective_at": None})
    assert r.status_code == 200
    check = next(x for x in r.json()["rechecks"] if x["release_id"] == rid)
    assert check["action"] == "stopped"
    assert same_instant(check["stopped_at"], NOW)

    # Query never presents the stopped version as served.
    r = client.get(f"/releases/{rid}")
    body = r.json()
    assert body["status"] == "stopped" and body["servable"] is False
    assert same_instant(body["stopped_at"], NOW)

    # History is retained as a stop event.
    r = client.get(f"/releases/{rid}/events")
    events = r.json()
    assert len(events) == 1 and same_instant(events[0]["stopped_at"], NOW)

    # A new license allows re-submitting the schedule as a fresh release;
    # the old stopped one does not auto-revive.
    add_license(client, "A", 0, 100, ts=T0, te=T3)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    )
    assert r.status_code == 201
    new_rid = r.json()["id"]
    assert new_rid != rid
    r = client.get(f"/releases/{rid}")
    assert r.json()["status"] == "stopped"
    r = client.get(f"/releases/{new_rid}")
    assert r.json()["status"] == "active"


def test_partial_revocation_kept_when_other_license_covers(client):
    l1 = add_license(client, "A", 0, 100, ts=T0, te=TMID)
    add_license(client, "A", 0, 100, ts=T0, te=T3)  # redundant full cover
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T2)},
    )
    rid = r.json()["id"]
    r = client.post(f"/licenses/{l1}/revoke", json={"effective_at": iso(T1)})
    check = next(x for x in r.json()["rechecks"] if x["release_id"] == rid)
    assert check["action"] == "kept"
    r = client.get(f"/releases/{rid}")
    assert r.json()["status"] == "active"


def test_gap_locations_across_nested_edit(client):
    # Cut: two spans from different tracks; license only covers track B.
    add_license(client, "B", 0, 30)
    vid = create_version(
        client,
        "v",
        [
            {"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 40},
            {"source_type": "raw", "track_id": "B", "src_in": 0, "src_out": 30},
        ],
    )
    finalize(client, vid)
    r = client.get(
        f"/versions/{vid}/gaps",
        params={"region": "EU", "time_start": iso(T0), "time_end": iso(T1)},
    )
    report = r.json()
    assert report["complete"] is False
    gap = report["gaps"][0]
    assert gap["edit_frame_start"] == 0 and gap["edit_frame_end"] == 40
    loc = gap["raw_locations"][0]
    assert loc["track_id"] == "A" and loc["track_frame_start"] == 0 and loc["track_frame_end"] == 40


def test_release_requires_finalized_version(client):
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 10}]
    )
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T1)},
    )
    assert r.status_code == 409


def test_scheduled_stop_transitions_when_time_reaches_it(client):
    from app import timeutil

    lid = add_license(client, "A", 0, 100, ts=T0, te=T3)
    vid = create_version(
        client, "v", [{"source_type": "raw", "track_id": "A", "src_in": 0, "src_out": 100}]
    )
    finalize(client, vid)
    rid = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    ).json()["id"]

    # Future revocation schedules a stop but keeps serving now.
    r = client.post(f"/licenses/{lid}/revoke", json={"effective_at": iso(T1)})
    check = next(x for x in r.json()["rechecks"] if x["release_id"] == rid)
    assert check["action"] == "scheduled_stop"
    assert client.get(f"/releases/{rid}").json()["servable"] is True

    # Once the clock reaches the scheduled instant, a plain read re-checks
    # coverage and the release is no longer served as active.
    timeutil._now_override = T1
    r = client.get(f"/releases/{rid}")
    body = r.json()
    assert body["status"] == "stopped"
    assert body["servable"] is False
    assert same_instant(body["stopped_at"], T1)

    # Even if the clock moves back / new licenses arrive, stopped releases
    # are never auto-revived.
    add_license(client, "A", 0, 100, ts=T0, te=T3)
    timeutil._now_override = T1 + timedelta(days=1)
    r = client.get(f"/releases/{rid}")
    assert r.json()["status"] == "stopped"
    # But a fresh schedule can be re-submitted and accepted.
    r = client.post(
        "/releases",
        json={"version_id": vid, "region": "EU", "time_start": iso(T0), "time_end": iso(T3)},
    )
    assert r.status_code == 201 and r.json()["servable"] is True
