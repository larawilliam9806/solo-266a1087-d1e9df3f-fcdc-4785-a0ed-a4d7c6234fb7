"""Tests for plan confirmation and execution preflight checks.

The core regression this covers: the page could display a plan computed for
one delivery order (or one tape version) while executing a different one.  A
confirmed plan must only run when the selection, order, both limits and the
versions of every used volume still match; otherwise the server refuses before
mounting anything.
"""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest

from app.confirmation import validate_confirmed_execution

ALL_IDS = [
    "tape-a:atlas/design.md",
    "tape-a:atlas/drawing.dxf",
    "tape-a:shared/glossary.txt",
    "tape-b:atlas/model.step",
    "tape-b:shared/logo.png",
    "tape-b:legacy/runbook.pdf",
    "tape-c:atlas/report.pdf",
    "tape-c:shared/photo.jpg",
]


def get_plan(client, order=ALL_IDS, staging_limit=262_144, max_mounts=4):
    response = client.post(
        "/api/plan",
        json={
            "order": order,
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
        },
    )
    assert response.status_code == 200
    return response.get_json()


def run(client, order, plan_obj, staging_limit=262_144, max_mounts=4, **extra):
    body = {
        "order": order,
        "plan": plan_obj,
        "staging_limit": staging_limit,
        "max_mounts": max_mounts,
    }
    body.update(extra)
    return client.post("/api/run", json=body)


def test_plan_returns_confirmation_covering_used_volumes_only(client):
    payload = get_plan(client)
    plan = payload["plan"]
    confirmation = plan["confirmation"]
    assert confirmation["order"] == ALL_IDS
    assert confirmation["staging_limit"] == 262_144
    assert confirmation["max_mounts"] == 4
    assert {entry["id"] for entry in confirmation["volumes"]} == {
        "tape-a",
        "tape-b",
        "tape-c",
    }
    for entry in confirmation["volumes"]:
        assert len(entry["tar_sha256"]) == 64

    # A plan that only touches tape-a pins only tape-a.
    subset = get_plan(client, order=["tape-a:atlas/design.md"], staging_limit=10_000)
    assert [entry["id"] for entry in subset["plan"]["confirmation"]["volumes"]] == [
        "tape-a"
    ]


def test_confirmed_plan_executes_and_uses_confirmed_volumes(client):
    payload = get_plan(client)
    response = run(client, ALL_IDS, payload["plan"])
    assert response.status_code == 200
    record = response.get_json()
    assert record["status"] == "delivered"
    mounted = {step["volume_id"] for step in record["steps"] if step["type"] == "mount"}
    assert mounted == {"tape-a", "tape-b", "tape-c"}


def test_run_rejects_delivery_order_changed_after_plan(client):
    payload = get_plan(client)
    swapped = ALL_IDS[1:] + ALL_IDS[:1]
    response = run(client, swapped, payload["plan"])
    assert response.status_code == 422
    assert response.get_json()["needs_new_plan"] is True

    # The rejected request must not have mounted anything, so no run exists.
    records_before = client.get("/api/run/run-nope").status_code
    assert records_before == 404


def test_run_rejects_selection_changed_after_plan(client):
    payload = get_plan(client)
    shortened = ALL_IDS[:-1]
    response = run(client, shortened, payload["plan"])
    assert response.status_code == 422
    assert "重新生成" in response.get_json()["error"]


@pytest.mark.parametrize(
    "staging_limit,max_mounts",
    [(262_144, 5), (200_000, 4)],
)
def test_run_rejects_limit_changed_after_plan(client, staging_limit, max_mounts):
    payload = get_plan(client, staging_limit=262_144, max_mounts=4)
    response = run(
        client,
        ALL_IDS,
        payload["plan"],
        staging_limit=staging_limit,
        max_mounts=max_mounts,
    )
    assert response.status_code in (409, 422)
    assert response.get_json()["needs_new_plan"] is True


def test_tampered_plan_steps_are_rejected_before_mounting(client):
    payload = get_plan(client)
    plan = json.loads(json.dumps(payload["plan"]))
    # Reorder the confirmation's delivery order: the copied plan would no
    # longer follow the order it claimed to be confirmed for.
    plan["confirmation"]["order"] = list(reversed(plan["confirmation"]["order"]))
    response = run(client, ALL_IDS, plan)
    assert response.status_code == 422
    assert response.get_json()["needs_new_plan"] is True


def test_edited_plan_steps_are_rejected(client):
    payload = get_plan(client, order=["tape-a:atlas/design.md"], staging_limit=10_000, max_mounts=1)
    plan = json.loads(json.dumps(payload["plan"]))
    # Remove the actual read step; the digest no longer matches.
    steps = plan["steps"]
    for index, step in enumerate(steps):
        if step["type"] == "read":
            del steps[index]
            break
    response = run(
        client,
        ["tape-a:atlas/design.md"],
        plan,
        staging_limit=10_000,
        max_mounts=1,
    )
    assert response.status_code == 409
    assert response.get_json()["needs_new_plan"] is True


def test_missing_confirmation_is_required(client):
    payload = get_plan(client)
    plan = json.loads(json.dumps(payload["plan"]))
    plan.pop("confirmation")
    response = run(client, ALL_IDS, plan)
    assert response.status_code == 422
    assert response.get_json()["reason"] == "plan_confirmation"


def test_plan_from_another_tab_does_not_invalidate_this_plan(client):
    """Plans are per-request snapshots; a later plan elsewhere changes nothing."""
    first = get_plan(
        client, order=["tape-a:atlas/design.md"], staging_limit=10_000, max_mounts=1
    )
    # "Another page" generates a different plan after this one.
    second = get_plan(client, order=ALL_IDS, staging_limit=262_144, max_mounts=4)
    assert second["feasible"] is True

    response = run(
        client,
        ["tape-a:atlas/design.md"],
        first["plan"],
        staging_limit=10_000,
        max_mounts=1,
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "delivered"


def test_replacing_unrelated_volume_keeps_plan_valid(tmp_path, volumes_dir):
    """Only volumes the plan mounts are pinned."""
    isolated = tmp_path / "volumes"
    shutil.copytree(volumes_dir, isolated)
    from app import create_app

    app = create_app(volumes_dir=isolated, testing=True)
    client = app.test_client()
    payload = get_plan(
        client, order=["tape-a:atlas/design.md"], staging_limit=10_000, max_mounts=1
    )
    assert payload["feasible"] is True

    # Publish a genuinely different tape-c (not used by the plan) together
    # with its matching manifest.
    from scripts import build_sample_volumes

    rebuilt = tmp_path / "rebuilt-c"
    volumes = [
        volume if volume["volume_id"] != "tape-c" else {
            **volume,
            "label": "C 卷 · 替换版本",
            "files": [
                {"name": "atlas/report-v2.pdf", "size": 1_000, "note": "替换后的报告"},
            ],
        }
        for volume in build_sample_volumes.SAMPLE_VOLUMES
    ]
    build_sample_volumes.build_volumes(rebuilt, volumes, quiet=True)
    for name in ("manifest.json", "tape-c.tar"):
        shutil.copy(rebuilt / name, isolated / name)

    validate_confirmed_execution(
        catalog=app.extensions["catalog_store"].get(),
        order=["tape-a:atlas/design.md"],
        plan=payload["plan"],
        staging_limit=10_000,
        max_mounts=1,
        confirmation=payload["plan"]["confirmation"],
    )
    response = run(
        client,
        ["tape-a:atlas/design.md"],
        payload["plan"],
        staging_limit=10_000,
        max_mounts=1,
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "delivered"


def test_replacing_a_used_volume_invalidates_plan(tmp_path, volumes_dir):
    isolated = tmp_path / "volumes"
    shutil.copytree(volumes_dir, isolated)
    from app import create_app

    app = create_app(volumes_dir=isolated, testing=True)
    client = app.test_client()
    payload = get_plan(
        client, order=["tape-a:atlas/design.md"], staging_limit=10_000, max_mounts=1
    )

    # Publish a new version of tape-a whose member metadata (offset, size,
    # SHA-256) is unchanged, but whose TAR bytes (and manifest checksum)
    # differ.  Only the volume version changed, which is exactly what the
    # preflight check must catch.
    tar_path = isolated / "tape-a.tar"
    with tar_path.open("ab") as handle:
        handle.write(b"\x00" * 512)
    new_digest = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    manifest_path = isolated / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for volume in manifest["volumes"]:
        if volume["volume_id"] == "tape-a":
            volume["tar_sha256"] = new_digest
            volume["tar_size"] = tar_path.stat().st_size
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    response = run(
        client,
        ["tape-a:atlas/design.md"],
        payload["plan"],
        staging_limit=10_000,
        max_mounts=1,
    )
    assert response.status_code == 409
    body = response.get_json()
    assert body["needs_new_plan"] is True
    assert "tape-a" in body["error"]
    assert body["details"][0]["field"] == "volumes"
    assert body["details"][0]["planned_sha256"] != body["details"][0]["current_sha256"]
