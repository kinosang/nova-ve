"""Integration tests for wireless area writes through the lab API."""

import pytest

from app.config import get_settings
from app.routers import labs
from app.services import wireless
from app.services.runtime import wifi_domain
from tests.test_wireless_domains import LAB, LAB_ID, _lab_doc, _read_lab
from tests.test_wireless_domains import client, env  # noqa: F401 - fixtures


BASE = f"/api/labs/{LAB}"
AREA = {"left": 600, "top": 100, "width": 100, "height": 60}
AUTO_STATION = {"node_id": 10, "endpoint": "radio0", "auto": True}


def _domain(area=AREA, *, members=()):
    return {
        "id": "floor",
        "name": "Floor",
        "mode": "fixed",
        "meters_per_unit": 0.1,
        "area": area,
        "members": list(members),
    }


@pytest.mark.asyncio
async def test_wireless_geometry_change_reconciles_supported_node(client, env):
    env.write_lab()
    area = {**AREA, "left": 450}
    created = await client.put(f"{BASE}/wireless", headers={"If-Match": "1"}, json={
        "wireless_domains": [_domain(area)],
    })
    assert created.status_code == 200, created.text
    assert created.json()["revision"] == 2
    assert created.json()["data"]["wireless_domains"] == [_domain(area, members=[AUTO_STATION])]
    assert _read_lab(env)["wireless_domains"] == [_domain(area, members=[AUTO_STATION])]

    resized = await client.put(f"{BASE}/wireless", headers={"If-Match": "2"}, json={
        "wireless_domains": [_domain(AREA, members=[AUTO_STATION])],
    })
    assert resized.status_code == 200, resized.text
    assert resized.json()["revision"] == 3
    assert resized.json()["data"]["wireless_domains"] == [_domain()]
    assert _read_lab(env)["wireless_domains"] == [_domain()]


@pytest.mark.asyncio
async def test_wireless_area_saves_geometry_with_notice_for_starting_node(client, env, monkeypatch):
    env.write_lab()
    monkeypatch.setattr(labs.cluster_service, "_starting", {(LAB_ID, 10)})
    area = {**AREA, "left": 450}

    response = await client.put(f"{BASE}/wireless", headers={"If-Match": "1"}, json={
        "wireless_domains": [_domain(area)],
    })
    assert response.status_code == 200, response.text
    assert [notice["node_id"] for notice in response.json()["data"]["area_notices"]] == [10]
    assert response.json()["data"]["wireless_domains"] == [_domain(area)]
    assert _read_lab(env)["wireless_domains"] == [_domain(area)]


@pytest.mark.asyncio
async def test_layout_saves_positions_and_auto_membership_at_same_revision(client, env, monkeypatch):
    env.write_lab(_lab_doc(wireless_domains=[_domain()]))
    runtime_snapshots = []

    def sync(lab, revision):
        runtime_snapshots.append((revision, lab["nodes"]["10"]["left"], lab["wireless_domains"]))
        return {"10:radio0": {"transport": False, "frames": 0, "revision": revision}}

    monkeypatch.setattr(wifi_domain, "sync_domains", sync)
    for old_revision, left, members in [(1, 550, [AUTO_STATION]), (2, 420, [])]:
        response = await client.put(f"{BASE}/layout", headers={"If-Match": str(old_revision)}, json={
            "nodes": [{"id": 10, "left": left}],
        })
        assert response.status_code == 200, response.text
        revision = old_revision + 1
        expected = [_domain(members=members)]
        saved = _read_lab(env)
        assert saved["meta"]["revision"] == response.json()["revision"] == revision
        assert saved["nodes"]["10"]["left"] == left
        assert saved["wireless_domains"] == response.json()["data"]["wireless_domains"] == expected
        assert runtime_snapshots[-1] == (revision, left, expected)
        events = {kind: (path, payload, kwargs) for path, kind, payload, kwargs in env.published[-2:]}
        assert events["layout_updated"][1]["revision"] == revision
        path, payload, kwargs = events["wireless_updated"]
        assert path == LAB
        assert kwargs["identity"] == LAB_ID
        assert payload["revision"] == revision
        assert payload["wireless_domains"] == expected
        assert payload["status"]["10:radio0"]["revision"] == revision
    assert len(runtime_snapshots) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["starting", "running"])
async def test_layout_moves_active_node_without_detaching_its_auto_member(client, env, monkeypatch, state):
    doc = _lab_doc(wireless_domains=[_domain(members=[AUTO_STATION])])
    doc["nodes"]["10"]["left"] = 550
    env.write_lab(doc)
    if state == "starting":
        monkeypatch.setattr(labs.cluster_service, "_starting", {(LAB_ID, 10)})
    else:
        monkeypatch.setattr(labs, "_node_is_running", lambda _data, node_id: node_id == 10)

    response = await client.put(f"{BASE}/layout", headers={"If-Match": "1"}, json={
        "nodes": [{"id": 10, "left": 420}],
    })
    assert response.status_code == 200, response.text
    notices = response.json()["data"]["area_notices"]
    assert [notice["node_id"] for notice in notices] == [10]
    assert "run" in notices[0]["reason"].lower() or "start" in notices[0]["reason"].lower()
    assert "wireless_domains" not in response.json()["data"]
    saved = _read_lab(env)
    assert saved["nodes"]["10"]["left"] == 420
    assert saved["wireless_domains"] == [_domain(members=[AUTO_STATION])]
    assert [event[1] for event in env.published] == ["layout_updated"]


@pytest.mark.asyncio
async def test_layout_keeps_unmarked_auto_member_when_vault_is_unreadable(client, env):
    domain = _domain(members=[AUTO_STATION])
    doc = _lab_doc(wireless_domains=[domain])
    doc["nodes"]["10"]["left"] = 550
    env.write_lab(doc)
    wireless.set_psk(LAB_ID, 10, "radio0", "StoredPassphrase")
    vault = get_settings().BASE_DATA_DIR / "secrets" / "vault.enc"
    vault.write_bytes(b"unreadable")
    response = await client.put(f"{BASE}/layout", headers={"If-Match": "1"}, json={
        "nodes": [{"id": 10, "left": 420}],
    })
    assert response.status_code == 200, response.text
    notice, = response.json()["data"]["area_notices"]
    assert notice["node_id"] == 10 and "vault" in notice["reason"]
    assert _read_lab(env)["wireless_domains"] == [domain]
    assert vault.read_bytes() == b"unreadable"


@pytest.mark.asyncio
async def test_layout_keeps_secret_bearing_auto_member_and_vault_entry(client, env):
    area = {**AREA, "left": 150}
    member = {"node_id": 7, "endpoint": "radio0", "ssid": "Test", "channel": 6, "security": "wpa2", "auto": True}
    env.write_lab(_lab_doc(wireless_domains=[_domain(area, members=[member])]))
    psk = "AreaSecret123"
    wireless.set_psk(LAB_ID, 7, "radio0", psk)

    response = await client.put(f"{BASE}/layout", headers={"If-Match": "1"}, json={
        "nodes": [{"id": 7, "left": 500}],
    })
    assert response.status_code == 200, response.text
    assert [notice["node_id"] for notice in response.json()["data"]["area_notices"]] == [7]
    assert _read_lab(env)["wireless_domains"] == [_domain(area, members=[member])]
    assert wireless.get_psk(LAB_ID, 7, "radio0") == psk
    assert psk not in response.text


@pytest.mark.asyncio
async def test_removing_wireless_area_preserves_running_membership_and_vault(client, env, monkeypatch):
    member = {"node_id": 7, "endpoint": "radio0", "ssid": "Test", "channel": 6, "security": "wpa2", "psk_saved": True}
    domain = _domain({**AREA, "left": 150}, members=[{**member, "auto": True}])
    env.write_lab(_lab_doc(wireless_domains=[domain]))
    psk = "AreaSecret123"
    wireless.set_psk(LAB_ID, 7, "radio0", psk)
    monkeypatch.setattr(labs, "_node_is_running", lambda _data, node_id: node_id == 7)
    submitted = {key: value for key, value in domain.items() if key != "area"}

    response = await client.put(f"{BASE}/wireless", headers={"If-Match": "1"}, json={
        "wireless_domains": [submitted],
    })
    assert response.status_code == 200, response.text
    expected = [{**submitted, "members": [member]}]
    assert response.json()["data"]["wireless_domains"] == expected
    assert _read_lab(env)["wireless_domains"] == expected
    assert wireless.get_psk(LAB_ID, 7, "radio0") == psk
    _, kind, payload, _ = env.published[-1]
    assert kind == "wireless_updated"
    assert payload["wireless_domains"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{"If-Match": "0"}, {"If-Match": "1", "X-Nova-Lab-Id": "replaced-lab"}])
async def test_stale_area_layout_leaves_positions_and_members_unchanged(client, env, headers):
    env.write_lab(_lab_doc(wireless_domains=[_domain()]))
    before = _read_lab(env)

    response = await client.put(f"{BASE}/layout", headers=headers, json={"nodes": [{"id": 10, "left": 550}]})
    assert response.status_code == 412, response.text
    assert _read_lab(env) == before
    assert env.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [{"area": {**AREA, "width": 0}}, {"members": [False]}])
async def test_wireless_area_rejects_malformed_payload_before_any_mutation(client, env, field):
    env.write_lab()
    before = _read_lab(env)

    response = await client.put(f"{BASE}/wireless", headers={"If-Match": "1"}, json={
        "wireless_domains": [{**_domain({**AREA, "left": 450}), **field}],
    })
    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "invalid_wireless_domains"
    assert _read_lab(env) == before
    assert env.published == []


@pytest.mark.asyncio
async def test_invalid_layout_does_not_save_earlier_node_movement(client, env):
    env.write_lab(_lab_doc(wireless_domains=[_domain()]))
    before = _read_lab(env)

    response = await client.put(f"{BASE}/layout", json={
        "nodes": [{"id": 10, "left": 550}, {"id": 9, "top": "invalid"}],
    })
    assert response.status_code == 422, response.text
    assert _read_lab(env) == before
    assert env.published == []


@pytest.mark.asyncio
async def test_layout_wireless_validation_failure_does_not_save_movement(client, env):
    unavailable = {
        "id": "legacy",
        "name": "Unavailable radio",
        "members": [{"node_id": 9, "endpoint": "old-radio"}],
    }
    env.write_lab(_lab_doc(wireless_domains=[_domain(), unavailable]))
    before = _read_lab(env)

    response = await client.put(f"{BASE}/layout", json={"nodes": [{"id": 10, "left": 550}]})
    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "invalid_wireless_domains"
    assert "old-radio" in response.json()["message"]
    assert _read_lab(env) == before
    assert env.published == []


@pytest.mark.asyncio
async def test_layout_viewport_and_final_unchanged_position_do_not_reconcile(client, env):
    area = {**AREA, "left": 450}
    env.write_lab(_lab_doc(wireless_domains=[_domain(area)]))

    for body in (
        {"viewport": {"zoom": 1.5}},
        {"nodes": [{"id": 10, "left": 550}, {"id": 10, "left": 420}]},
    ):
        response = await client.put(f"{BASE}/layout", json=body)
        assert response.status_code == 200, response.text
        assert not {"wireless_domains", "wireless_status", "area_notices"} & response.json()["data"].keys()
        assert _read_lab(env)["wireless_domains"] == [_domain(area)]
    assert _read_lab(env)["nodes"]["10"]["left"] == 420
    assert [event[1] for event in env.published] == ["layout_updated", "layout_updated"]
