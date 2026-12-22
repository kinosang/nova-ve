"""Integration and unit tests for wireless domain persistence, authorization, and post-save sync."""

import asyncio
import copy
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.request_context import CREDENTIAL_SCOPE_KEY
from app.routers import labs, ws as ws_router
from app.schemas.user import UserRead
from app.services import api_tokens, audit_service, lab_authoring, lab_edits, secret_vault, wireless
from app.services.folder_service import FolderService
from app.services.lab_service import LabService
from app.services.link_service import link_service
from app.services.runtime import wifi_domain
from app.services.template_service import TemplateError, TemplateService, invalidate_template_cache
from app.services.ws_hub import ws_hub

LAB = "Shared/wireless-test.json"
LAB_ID = "wireless-lab-1"


def _admin_user() -> UserRead:
    return UserRead(
        username="admin",
        name="Admin",
        role="admin",
        email="admin@example.com",
        folder="/",
        cpu=-1,
        ram=-1,
    )


def _plain_user(username: str = "alice") -> UserRead:
    return UserRead(
        username=username,
        name=username.title(),
        role="user",
        email=f"{username}@example.com",
        folder=f"/{username}",
        cpu=-1,
        ram=-1,
    )


def _write_radio_profile(root, name, *, inputs, seed, receive="guest", frequency=None, framing=None):
    root.mkdir(parents=True, exist_ok=True)
    codec = {
        "kind": "ethernet", "format": "sample", "ethertype": 0x88B5,
        "header_length": 14, "frequency": {"source": "endpoint"}, "check_beacon": True,
        **(framing or {}),
    }
    profile = {
        "transport": "ethernet", "attachment": "ethernet", "receive": receive, "codec": codec,
        "inputs": inputs, "seed": seed,
    }
    if frequency is not None:
        profile["default_frequency"] = frequency
    (root / f"{name}@1.json").write_text(json.dumps(profile), encoding="utf-8")


def _write_radio_template(qemu_dir, name, ethernet, declarations):
    source = qemu_dir / f"{name}.yml"
    # JSON is valid YAML; writing objects avoids hand-built declaration fragments.
    source.write_text(json.dumps({
        "type": "qemu", "name": name, "ethernet": ethernet,
        "extras": {"wireless_endpoints": declarations},
    }), encoding="utf-8")
    return source


def _write_templates(templates_dir) -> None:
    qemu_dir = templates_dir / "qemu"
    qemu_dir.mkdir(parents=True)
    for name, channel_fields in (
        ("configurable-channel", {"channel": "${channel}"}),
        ("configurable-network", {}),
    ):
        _write_radio_template(qemu_dir, name, 1, [
            {"id": "radio0", "profile": "template:config@1", "interface_index": 0},
        ])
        root = qemu_dir / name / "wireless_profiles"
        seed = {"renderer": "files", "trigger": "ssid", "files": {"radio.json": "radio.in"}}
        _write_radio_profile(root, "config", frequency=2412, inputs=["ssid", "channel", "security", "psk"], seed=seed)
        resource = {"network": "${ssid}", "security": "${security}", **channel_fields}
        (root / "radio.in").write_text(json.dumps(resource), encoding="utf-8")

    _write_radio_template(qemu_dir, "dual-radio", 4, [
        {"id": "radio0", "profile": "template:fixed@1", "interface_index": 2, "frequency": 5745},
        {"id": "radio1", "profile": "template:fixed@1", "interface_index": 3, "frequency": 2412},
    ])
    _write_radio_profile(
        qemu_dir / "dual-radio" / "wireless_profiles", "fixed",
        receive="fixed", inputs=[], seed={"renderer": "none"},
    )
    _write_radio_template(qemu_dir, "guest-radio", 2, [
        {"id": "radio0", "profile": "template:guest@1", "interface_index": 1},
    ])
    _write_radio_profile(
        qemu_dir / "guest-radio" / "wireless_profiles", "guest",
        inputs=[], seed={"renderer": "none"}, framing={
            "header_length": 16, "frequency": {"source": "channel", "offset": 14, "size": 2, "endian": "little"},
            "check_beacon": False,
        },
    )
    invalidate_template_cache()


def _node(node_id: int, name: str, template: str, ethernet: int = 1, *, left: int = 100, top: int = 100, **extra) -> dict:
    return {
        "id": node_id,
        "name": name,
        "type": "qemu",
        "template": template,
        "image": f"{template}-1.0",
        "console": "telnet",
        "second_console": None,
        "status": 0,
        "delay": 0,
        "cpu": 1,
        "ram": 1024,
        "ethernet": ethernet,
        "left": left,
        "top": top,
        "icon": "Router.png",
        "width": "0",
        "config": False,
        "config_list": [],
        "sat": 0,
        "computed_sat": 0,
        "interfaces": [
            {"index": i, "name": f"eth{i}", "planned_mac": None, "port_position": None}
            for i in range(ethernet)
        ],
        "extras": {"uuid": f"uuid-{node_id}", "firstmac": f"50:00:00:00:00:{node_id:02x}"},
        **extra,
    }


def _lab_doc(*, lab_id: str = LAB_ID, revision: int = 1, include_wireless_key: bool = True, **extra) -> dict:
    doc = {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "Wireless Lab", "author": "Tester", "revision": revision, "last_node_id": 10},
        "viewport": {"x": 0.0, "y": 0.0, "zoom": 1.0},
        "nodes": {
            "7": _node(7, "AP1", "configurable-channel", ethernet=1, left=100, top=100),
            "8": _node(8, "STA1", "configurable-network", ethernet=1, left=220, top=100),
            "9": _node(9, "Dual Radio", "dual-radio", ethernet=4, left=300, top=100),
            "10": _node(10, "Station", "guest-radio", ethernet=2, left=420, top=100),
        },
        "networks": {"1": {"id": 1, "name": "LAN", "type": "linux_bridge", "left": 0, "top": 0, "config": {}}},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
        "textobjects": [],
        "lineobjects": [],
        "pictures": [],
        "tasks": [],
        "configsets": {},
    }
    if include_wireless_key:
        doc["wireless_domains"] = []
    doc.update(extra)
    return doc


@pytest.fixture
def env(tmp_path, monkeypatch):
    instance_id = tmp_path / "instance_id"
    instance_id.write_text("test-wireless", encoding="utf-8")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance_id))

    labs_dir = tmp_path / "labs"
    labs_dir.mkdir()
    templates_dir = tmp_path / "templates"
    _write_templates(templates_dir)
    user_templates_dir = tmp_path / "user_templates"
    user_templates_dir.mkdir()
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    tmp_work = tmp_path / "tmp"
    tmp_work.mkdir()

    settings = get_settings()
    monkeypatch.setattr(settings, "LABS_DIR", labs_dir)
    monkeypatch.setattr(settings, "TEMPLATES_DIR", templates_dir)
    monkeypatch.setattr(settings, "USER_TEMPLATES_DIR", user_templates_dir)
    monkeypatch.setattr(settings, "IMAGES_DIR", images_dir)
    monkeypatch.setattr(settings, "BASE_DATA_DIR", data_dir)
    monkeypatch.setattr(settings, "TMP_DIR", tmp_work)

    async def unregistered(*_args, **_kwargs):
        return None

    monkeypatch.setattr(LabService, "get_lab_by_filename", unregistered)
    monkeypatch.setattr(labs, "_node_is_running", lambda _data, _nid: False)
    monkeypatch.setattr(audit_service, "record_batch", AsyncMock())

    published: list[tuple[str, str, dict, dict]] = []

    async def capture_publish(lab_id, event_type, payload, **kwargs):
        published.append((lab_id, event_type, payload, kwargs))

    monkeypatch.setattr(ws_hub, "publish", capture_publish)

    wireless._sync_locks.clear()
    wireless._latest_sync_revision.clear()
    wireless._sync_errors.clear()

    monkeypatch.setattr(wifi_domain, "sync_domains", lambda _lab, _rev: {})
    monkeypatch.setattr(wifi_domain, "domain_status", lambda _lab: {})
    monkeypatch.setattr(wifi_domain, "cleanup_lab", lambda _lab: None)

    def write_lab(doc: dict | None = None, rel_path: str = LAB) -> None:
        target = labs_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc or _lab_doc(), indent=2), encoding="utf-8")

    return SimpleNamespace(
        labs_dir=labs_dir,
        templates_dir=templates_dir,
        data_dir=data_dir,
        published=published,
        write_lab=write_lab,
    )


@pytest_asyncio.fixture
async def client(env, monkeypatch):
    async def fake_db():
        yield AsyncMock()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, _admin_user)
    monkeypatch.setitem(app.dependency_overrides, get_db, fake_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def _read_lab(env, rel_path: str = LAB) -> dict:
    return json.loads((env.labs_dir / rel_path).read_text(encoding="utf-8"))


# --- Unit validation & template endpoint tests --------------------------------


def test_validate_domains_rejects_duplicate_membership_across_domains(env):
    """Integration: validate_domains enforces exclusive (node_id, endpoint) membership across domains."""
    lab = _lab_doc()
    domain = {
        "id": "floor1",
        "name": "Floor 1",
        "mode": "fixed",
        "meters_per_unit": 0.1,
        "members": [{"node_id": 7, "endpoint": "radio0"}],
    }
    with pytest.raises(ValueError, match="already"):
        wireless.validate_domains(lab, [domain, dict(domain, id="floor2", name="Floor 2")])


def test_validate_domains_rejects_invalid_endpoints_names_scales_and_cross_host(env):
    """Integration: validate_domains rejects unknown endpoints, duplicate names, invalid scales, and cross-host members."""
    lab = _lab_doc()

    with pytest.raises(ValueError, match="endpoint"):
        wireless.validate_domains(
            lab,
            [{"id": "d1", "name": "D1", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 7, "endpoint": "radio99"}]}],
        )

    with pytest.raises(ValueError, match="already in use"):
        wireless.validate_domains(
            lab,
            [
                {"id": "d1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1, "members": []},
                {"id": "d2", "name": "floor 1", "mode": "fixed", "meters_per_unit": 0.1, "members": []},
            ],
        )

    for bad_scale in (0, -0.5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="meters_per_unit"):
            wireless.validate_domains(
                lab,
                [{"id": "d1", "name": "D1", "mode": "distance", "meters_per_unit": bad_scale, "members": []}],
            )

    cross_host_lab = _lab_doc()
    cross_host_lab["nodes"]["7"]["placement_host_id"] = "host-a"
    cross_host_lab["nodes"]["8"]["placement_host_id"] = "host-b"
    with pytest.raises(ValueError, match="compute hosts"):
        wireless.validate_domains(
            cross_host_lab,
            [{"id": "d1", "name": "D1", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 7, "endpoint": "radio0"}, {"node_id": 8, "endpoint": "radio0"}]}],
        )


def test_new_peer_pin_supersedes_a_historical_assignment_without_a_holder(env):
    lab = _lab_doc()
    for node_id in ("7", "8"):
        lab["nodes"][node_id].update(assigned_host_id="host-a", placement_host_id="host-b")
    lab["nodes"]["7"]["assigned_host_id"] = "host-b"
    domains = [{"id": "rf", "name": "RF", "members": [
        {"node_id": nid, "endpoint": "radio0"} for nid in (7, 8)
    ]}]
    assert wireless.validate_domains(lab, domains)[0]["members"] == domains[0]["members"]
    lab["nodes"]["8"]["placement_host_id"] = "host-c"
    with pytest.raises(ValueError, match="compute hosts"):
        wireless.validate_domains(lab, domains)


def test_multi_radio_endpoints_and_ethernet_interface_bounds(env):
    """Integration: separate radios can join distinct domains on their declared Ethernet interfaces."""
    lab = _lab_doc()

    eps = wireless.available_endpoints(lab)["9"]
    assert [(ep["id"], ep["profile"], ep["attachment"], ep["interface_index"], ep["frequency"]) for ep in eps] == [
        ("radio0", "template:fixed@1", "ethernet", 2, 5745),
        ("radio1", "template:fixed@1", "ethernet", 3, 2412),
    ]

    validated = wireless.validate_domains(
        lab,
        [
            {
                "id": "band-5g",
                "name": "5 GHz",
                "mode": "fixed",
                "meters_per_unit": 0.1,
                "members": [
                    {"node_id": 9, "endpoint": "radio0"},
                    {"node_id": 10, "endpoint": "radio0"},
                ],
            },
            {
                "id": "band-2g",
                "name": "2.4 GHz",
                "mode": "fixed",
                "meters_per_unit": 0.1,
                "members": [{"node_id": 9, "endpoint": "radio1"}],
            },
        ],
    )
    assert len(validated) == 2
    resolved = wireless.members(
        {**lab, "wireless_domains": validated},
        9,
    )
    assert [(m["domain_id"], m["endpoint"], m["interface_index"], m["frequency"]) for m in resolved] == [
        ("band-5g", "radio0", 2, 5745),
        ("band-2g", "radio1", 3, 2412),
    ]

    # Shrinking ethernet below NIC3 makes radio1 invalid.
    lab["nodes"]["9"]["ethernet"] = 3
    lab["nodes"]["9"]["interfaces"] = lab["nodes"]["9"]["interfaces"][:3]
    assert [e["id"] for e in wireless.endpoints(lab["nodes"]["9"])] == ["radio0"]
    with pytest.raises(ValueError, match="interface index 3"):
        wireless.validate_domains(lab, validated)


@pytest.fixture
def wasm_radio(env):
    from wasmtime import wat2wasm

    qemu_dir = env.templates_dir / "qemu"
    root = qemu_dir / "sample" / "wireless_profiles"
    root.mkdir(parents=True)
    module = bytes(wat2wasm("""
        (module (memory (export "memory") 1 1)
            (func (export "buffer") (result i32) i32.const 0)
            (func (export "event") (param i32 i32 i32) (result i32) i32.const 0))
    """))
    (root / "sample.wasm").write_bytes(module)
    for name, attachment, properties in (
        ("serial", "virtio-serial", {"ports": ["control", "frames"]}),
        ("other", "virtio-serial", {"ports": ["frames"]}),
        ("ethernet", "ethernet", {}),
    ):
        (root / f"{name}@1.json").write_text(json.dumps({
            "transport": "wasm",
            "attachment": attachment,
            "receive": "guest",
            "codec": {"kind": "wasm", "module": "sample.wasm", "abi": 1, **properties},
            "inputs": [],
            "seed": {"renderer": "none"},
        }), encoding="utf-8")
    return qemu_dir


@pytest.mark.asyncio
async def test_two_port_wasm_serial_endpoint_is_public_without_role_or_module_data(client, env, wasm_radio):
    _write_radio_template(wasm_radio, "sample", 0, [
        {"id": "radio", "profile": "template:serial@1"},
    ])
    lab = _lab_doc(wireless_domains=[{
        "id": "rf", "name": "RF", "members": [{"node_id": 7, "endpoint": "radio"}],
    }])
    lab["nodes"] = {"7": _node(7, "Sample", "sample", ethernet=0)}
    env.write_lab(lab)

    response = await client.get(f"/api/labs/{LAB}/wireless")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["code"] == 200
    available, = payload["data"]["available"]["7"]
    member, = wireless.members(lab, 7)
    assert member["codec"]["ports"] == ["control", "frames"]
    assert "role" not in member
    assert wireless.reserved_interfaces(lab, 7) == {}
    assert available == {
        "id": "radio", "profile": "template:serial@1", "profile_digest": member["profile_digest"],
        "transport": "wasm", "attachment": "virtio-serial", "receive": "guest",
        "inputs": [], "seed_trigger": None, "required_inputs": [],
    }
    assert payload["data"]["wireless_domains"][0]["members"] == [{"node_id": 7, "endpoint": "radio"}]
    assert "sample.wasm" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_wireless_module_validation_keeps_the_event_loop_responsive(
    client, env, wasm_radio, monkeypatch, method,
):
    from app.services.runtime import wifi_wasm

    _write_radio_template(wasm_radio, "sample", 0, [
        {"id": "radio", "profile": "template:serial@1"},
    ])
    domains = [{"id": "rf", "name": "RF", "members": [{"node_id": 7, "endpoint": "radio"}]}]
    lab = _lab_doc(wireless_domains=domains)
    lab["nodes"] = {"7": _node(7, "Sample", "sample", ethernet=0)}
    env.write_lab(lab)
    loop = asyncio.get_running_loop()
    validate = wifi_wasm.validate_module
    acknowledged = []

    def wait_for_loop(data):
        ready = threading.Event()
        loop.call_soon_threadsafe(ready.set)
        acknowledged.append(ready.wait(timeout=3))
        validate(data)

    monkeypatch.setattr(wifi_wasm, "validate_module", wait_for_loop)
    options = {"json": {"wireless_domains": domains}} if method == "PUT" else {}
    response = await client.request(method, f"/api/labs/{LAB}/wireless", **options)
    assert response.json()["code"] == 200, response.text
    assert response.json()["data"]["available"]["7"][0]["transport"] == "wasm"
    assert acknowledged and all(acknowledged)


def test_wasm_serial_port_collisions_fail_across_joined_domains(wasm_radio):
    _write_radio_template(wasm_radio, "sample", 0, [
        {"id": "radio", "profile": "template:serial@1"},
        {"id": "other", "profile": "template:other@1"},
    ])
    lab = _lab_doc(wireless_domains=[
        {"id": name, "name": name, "members": [{"node_id": 7, "endpoint": endpoint}]}
        for name, endpoint in [("first", "radio"), ("second", "other")]
    ])
    lab["nodes"] = {"7": _node(7, "Sample", "sample", ethernet=0)}
    with pytest.raises(ValueError, match="serial port.*frames"):
        wireless.members(lab, 7)


@pytest.mark.parametrize("profile", ["template:serial@1", "builtin:vwifi-ath9k@1"])
def test_joined_radio_keeps_mac_ordinal_when_unjoined_module_is_absent(wasm_radio, profile):
    from app.services.runtime import wifi_seed

    root = wasm_radio / "sample" / "wireless_profiles"
    unjoined = json.loads((root / "ethernet@1.json").read_text(encoding="utf-8"))
    unjoined["codec"]["module"] = "unjoined.wasm"
    (root / "ethernet@1.json").write_text(json.dumps(unjoined), encoding="utf-8")
    sidecar = root / "unjoined.wasm"
    sidecar.write_bytes((root / "sample.wasm").read_bytes())
    _write_radio_template(wasm_radio, "sample", 2, [
        {"id": "hidden", "profile": "template:ethernet@1", "interface_index": 1},
        {"id": "unjoined", "profile": "template:ethernet@1", "interface_index": 0},
        {"id": "radio", "profile": profile},
    ])
    lab = _lab_doc(wireless_domains=[{
        "id": "rf", "name": "RF", "members": [{"node_id": 7, "endpoint": "radio"}],
    }])
    node = lab["nodes"]["7"] = _node(7, "Sample", "sample")
    assert [ep["id"] for ep in wireless.endpoints(node)] == ["unjoined", "radio"]
    complete_mac = wifi_seed.endpoint_mac(lab, 7, "radio")

    sidecar.unlink()
    endpoint, = wireless.endpoints(node, only={"radio"})
    assert (endpoint["id"], endpoint["endpoint_index"]) == ("radio", 1)
    selected = wireless.members(lab, 7)
    assert [(ep["endpoint"], ep["endpoint_index"]) for ep in selected] == [("radio", 1)]
    assert wifi_seed.validate_wireless_macs(lab, members=selected) == {(7, "radio"): complete_mac}
    assert wireless.reserved_interfaces(lab, 7) == {}
    with pytest.raises(ValueError, match="module"):
        wireless.endpoints(node)
    lab["wireless_domains"][0]["members"].append({"node_id": 7, "endpoint": "unjoined"})
    with pytest.raises(ValueError, match="module"):
        wireless.members(lab, 7)


def test_hidden_missing_wasm_does_not_hide_visible_wireless_radios(wasm_radio):
    root = wasm_radio / "sample" / "wireless_profiles"
    hidden = json.loads((root / "ethernet@1.json").read_text(encoding="utf-8"))
    hidden["codec"]["module"] = "hidden.wasm"
    (root / "ethernet@1.json").write_text(json.dumps(hidden), encoding="utf-8")
    sidecar = root / "hidden.wasm"
    sidecar.write_bytes((root / "sample.wasm").read_bytes())
    _write_radio_template(wasm_radio, "sample", 2, [
        {"id": "hidden", "profile": "template:ethernet@1", "interface_index": 1},
        {"id": "radio", "profile": "template:serial@1"},
    ])
    lab = _lab_doc(wireless_domains=[{
        "id": "rf", "name": "RF", "members": [{"node_id": 7, "endpoint": "hidden"}],
    }], nodes={"7": _node(7, "Sample", "sample")})
    with pytest.raises(ValueError, match="requires interface index 1"):
        wireless.members(lab, 7)

    sidecar.unlink()
    visible, = wireless.available_endpoints(lab)["7"]
    assert (visible["id"], visible["attachment"]) == ("radio", "virtio-serial")
    with pytest.raises(ValueError, match="module"):
        wireless.members(lab, 7)


def test_domain_validation_keeps_processor_metadata_without_module_bytes(wasm_radio):
    _write_radio_template(wasm_radio, "sample", 0, [
        {"id": "radio", "profile": "template:serial@1"},
    ])
    domains = [{"id": "rf", "name": "RF", "members": [
        {"node_id": node_id, "endpoint": "radio"} for node_id in (7, 8)
    ]}]
    lab = _lab_doc(
        wireless_domains=domains,
        nodes={str(node_id): _node(node_id, "Sample", "sample", ethernet=0) for node_id in (7, 8)},
    )
    endpoint_cache = {}
    wireless.validate_domains(lab, domains, endpoints_by_node=endpoint_cache)
    assert set(endpoint_cache) == {7, 8}
    member, = wireless.members(lab, 7)
    assert member["_wasm"] == (wasm_radio / "sample" / "wireless_profiles" / "sample.wasm").read_bytes()
    for endpoints in endpoint_cache.values():
        endpoint = endpoints["radio"]
        assert endpoint["profile_digest"] == member["profile_digest"]
        assert endpoint["codec"] == member["codec"]
        assert "_wasm" not in endpoint


@pytest.mark.parametrize(("profile", "declaration"), [
    ("serial", {"interface_index": 0}),
    ("ethernet", {}),
])
def test_wasm_attachment_enforces_ethernet_interface_ownership(wasm_radio, profile, declaration):
    _write_radio_template(wasm_radio, "sample", 1, [
        {"id": "radio", "profile": f"template:{profile}@1", **declaration},
    ])
    with pytest.raises(ValueError, match="interface_index"):
        wireless.endpoints(_node(7, "Sample", "sample"))


def test_available_endpoints_expose_when_seed_inputs_are_required(env):
    available = wireless.available_endpoints(_lab_doc())
    assert {
        node_id: (available[node_id][0]["seed_trigger"], available[node_id][0]["required_inputs"])
        for node_id in ("7", "8", "9")
    } == {"7": ("ssid", ["channel", "security"]), "8": ("ssid", ["security"]), "9": (None, [])}


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({}, r"\.profile"),
        ({"transport": "ethernet"}, r"unsupported field\(s\): transport"),
        ({"transport": "vwifi-ath9k", "profile": "builtin:vwifi-ath9k@1"}, r"unsupported field\(s\): transport"),
        ({"profile": "builtin:vwifi-ath9k@1", "role": "ap"}, r"unsupported field\(s\): role"),
        ({"profile": "builtin:vwifi-ath9k@1", "inputs": ["ssid"]}, r"unsupported field\(s\): inputs"),
        ({"profile": "builtin:vwifi-ath9k@1", "seed": {"renderer": "none"}}, r"unsupported field\(s\): seed"),
    ],
)
def test_wireless_declaration_requires_profile_and_rejects_inline_overrides(env, fields, error):
    _write_radio_template(env.templates_dir / "qemu", "invalid", 1, [{"id": "radio0", **fields}])
    with pytest.raises(TemplateError, match=error):
        TemplateService().list_templates("qemu")


@pytest.mark.parametrize("payload", [{"ssid": "Guest"}, {"clear_psk": True}])
def test_radio_only_profile_rejects_inputs_before_membership_is_saved(env, payload):
    lab = _lab_doc()
    domains = [{
        "id": "radio",
        "name": "Radio",
        "members": [{"node_id": 9, "endpoint": "radio0", **payload}],
    }]
    field, = payload
    with pytest.raises(ValueError, match=field):
        wireless.validate_domains(lab, domains)


@pytest.mark.asyncio
async def test_running_mode_only_put_preserves_dormant_fields_without_rendering_them(client, env, monkeypatch):
    stale = {"node_id": 9, "endpoint": "radio0", "ssid": "Old SSID", "channel": 6, "security": "open"}
    domain = {"id": "radio", "name": "Radio", "mode": "fixed", "members": [stale]}
    env.write_lab(_lab_doc(wireless_domains=[domain]))
    wireless.set_psk(LAB_ID, 9, "radio0", "ExistingSecret123")
    monkeypatch.setattr(labs, "_node_is_running", lambda _data, nid: nid == 9)

    request = {**domain, "mode": "distance", "members": [{"node_id": 9, "endpoint": "radio0"}]}
    res = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": [request]})
    assert res.status_code == 200, res.text
    saved = _read_lab(env)
    assert saved["wireless_domains"][0]["mode"] == "distance"
    assert saved["wireless_domains"][0]["members"] == [{**stale, "psk_saved": True}]
    assert wireless.get_psk(LAB_ID, 9, "radio0") == "ExistingSecret123"
    member, = wireless.members(saved, 9)
    assert not {"ssid", "channel", "security", "psk_saved"} & member.keys()

    request["members"][0]["ssid"] = "New SSID"
    res = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": [request]})
    assert res.status_code == 422, res.text
    assert _read_lab(env) == saved


def test_clone_preserves_legacy_dormant_radio_values_without_credentials(env):
    stale = {"node_id": 9, "endpoint": "radio0", "ssid": "Old SSID", "channel": 6}
    source = _lab_doc(wireless_domains=[
        {"id": "radio", "name": "Radio", "members": [{**stale, "psk_saved": True}]},
    ])

    clone, _ = lab_authoring.build_clone(
        source, lab_id="0a17bd9e-cfb3-44fe-a203-26018c7d8099", name="Clone", user=_admin_user(),
        allow_external=True,
    )

    assert clone["wireless_domains"][0]["members"] == [stale]
    member, = wireless.members(clone, 9)
    assert not {"ssid", "channel", "psk_saved"} & member.keys()


@pytest.mark.parametrize(
    "stored_member",
    [{"node_id": "7", "endpoint": "radio0"}, {"node_id": True, "endpoint": "radio0"},
     {"node_id": 8, "endpoint": "../radio"}, {"node_id": 8, "endpoint": "radio0", "role": "sta"}, "7:radio0"],
)
def test_member_lookup_rejects_malformed_stored_memberships_before_skipping(env, stored_member):
    lab = _lab_doc(wireless_domains=[{"id": "radio", "name": "Radio", "members": [stored_member]}])
    with pytest.raises(ValueError, match="member"):
        wireless.members(lab, 7)


def test_radio_only_endpoint_round_trips_psk_metadata_without_accepting_secrets(env):
    raw = [{"id": "radio", "name": "Radio", "members": [{"node_id": 9, "endpoint": "radio0"}]}]
    lab = _lab_doc(wireless_domains=copy.deepcopy(raw))
    wireless.set_psk(LAB_ID, 9, "radio0", "ExistingSecret123")
    endpoints_by_node = {}
    normalized = wireless.validate_domains(lab, raw, endpoints_by_node=endpoints_by_node)
    changes, _ = wireless.prepare_vault_changes(
        LAB_ID, lab["wireless_domains"], normalized, raw, endpoints_by_node=endpoints_by_node,
    )
    assert changes == {}
    assert normalized[0]["members"][0]["psk_saved"] is True

    lab["wireless_domains"] = normalized
    assert wireless.validate_domains(lab, normalized)[0]["members"][0]["psk_saved"] is True
    member, = wireless.members(lab, 9)
    assert "psk_saved" not in member
    with pytest.raises(ValueError, match="clear_psk"):
        wireless.validate_domains(lab, [{
            "id": "radio", "name": "Radio",
            "members": [{"node_id": 9, "endpoint": "radio0", "clear_psk": True}],
        }])


def test_saved_psk_metadata_does_not_count_as_a_radio_reconfiguration():
    old = [{"id": "radio", "members": [{"node_id": 7, "endpoint": "radio0", "psk_saved": True}]}]
    new = [{"id": "radio", "members": [{"node_id": 7, "endpoint": "radio0"}]}]
    assert wireless.membership_changed_nodes(old, new, new) == set()

    clear = copy.deepcopy(new)
    clear[0]["members"][0]["clear_psk"] = True
    assert wireless.membership_changed_nodes(old, new, clear) == {7}


def test_ethernet_profiles_publish_distinct_receive_and_codec_rules(env):
    lab = _lab_doc(wireless_domains=[{
        "id": "radio", "name": "Radio",
        "members": [{"node_id": 9, "endpoint": "radio0"}, {"node_id": 10, "endpoint": "radio0"}],
    }])
    fixed, = wireless.members(lab, 9)
    guest, = wireless.members(lab, 10)
    assert (fixed["receive"], fixed["frequency"], fixed["codec"]) == (
        "fixed", 5745, {
            "kind": "ethernet", "format": "sample", "ethertype": 0x88B5, "header_length": 14,
            "frequency": {"source": "endpoint"}, "check_beacon": True,
        },
    )
    assert (guest["receive"], guest["codec"]) == (
        "guest", {
            "kind": "ethernet", "format": "sample", "ethertype": 0x88B5, "header_length": 16,
            "frequency": {"source": "channel", "offset": 14, "size": 2, "endian": "little"}, "check_beacon": False,
        },
    )


def test_validate_domains_rejects_wired_link_overlap(env):
    """Integration: Ethernet wireless endpoint cannot share a physical interface with a wired link."""
    lab = _lab_doc()
    lab["links"] = [
        {"id": "lnk_001", "from": {"node_id": 9, "interface_index": 2}, "to": {"network_id": 1}},
    ]
    with pytest.raises(ValueError, match="wired link"):
        wireless.validate_domains(
            lab,
            [{"id": "band-5g", "name": "5 GHz", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 9, "endpoint": "radio0"}]}],
        )


def _declare_dependency_profile(env, scope, *, raw=False):
    template_path = _write_radio_template(env.templates_dir / "qemu", "managed-radio", 4, [
        {"id": "radio0", "profile": f"{scope}:config@1", "interface_index": 0},
    ])
    root = (
        get_settings().IMAGES_DIR / "qemu" / "managed-radio-1"
        if scope == "image" else template_path.with_suffix("")
    ) / "wireless_profiles"
    filename = "radio.cfg" if raw else "radio.json"
    seed = {"renderer": "files", "trigger": "ssid", "files": {filename: "radio.in"}}
    _write_radio_profile(root, "config", frequency=2412, inputs=["ssid", "channel", "security", "psk"], seed=seed)
    resource = (
        "network=${ssid}\nchannel=${channel}\nkey=${psk}\n" if raw
        else '{"network":"${ssid}","channel":"${channel}","key":"${psk}"}'
    )
    (root / "radio.in").write_text(resource, encoding="utf-8")
    doc = _lab_doc()
    doc["nodes"]["7"] = _node(7, "AP", "managed-radio", ethernet=4, image="managed-radio-1")
    env.write_lab(doc)


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"psk": "Replacement123"}, "channel"),
        ({"channel": 6, "security": "open"}, "WPA2"),
        ({"channel": 6, "ssid": 'bad"value'}, "raw seed input"),
    ],
)
@pytest.mark.asyncio
async def test_files_profile_put_refuses_invalid_activation_before_lab_or_vault_writes(client, env, inputs, message):
    _declare_dependency_profile(env, "template", raw=True)
    wireless.set_psk(LAB_ID, 7, "radio0", "ExistingSecret123")
    baseline = _read_lab(env)

    member = {"node_id": 7, "endpoint": "radio0", "ssid": "Network", "security": "wpa2", **inputs}
    res = await client.put(
        f"/api/labs/{LAB}/wireless",
        json={"wireless_domains": [{"id": "radio", "name": "Radio", "members": [member]}]},
    )

    assert res.status_code == 422, res.text
    assert message in res.json()["message"]
    assert _read_lab(env) == baseline
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "ExistingSecret123"


@pytest.mark.parametrize("scope", ["template", "image"])
@pytest.mark.asyncio
async def test_managed_files_profiles_require_a_real_wpa2_passphrase(client, env, scope):
    _declare_dependency_profile(env, scope)
    member = {
        "node_id": 7, "endpoint": "radio0", "ssid": "Network",
        "channel": 6, "security": "wpa2", "psk_saved": True,
    }
    payload = {"wireless_domains": [{"id": "radio", "name": "Radio", "members": [member]}]}
    missing = await client.put(f"/api/labs/{LAB}/wireless", json=payload)
    assert missing.status_code == 422, missing.text
    assert "passphrase" in missing.json()["message"]
    assert _read_lab(env)["wireless_domains"] == []

    wireless.set_psk(LAB_ID, 7, "radio0", "ExistingSecret123")
    saved = await client.put(f"/api/labs/{LAB}/wireless", json=payload)
    assert saved.status_code == 200, saved.text
    public, = saved.json()["data"]["available"]["7"]
    assert public["seed_trigger"] == "ssid"
    assert public["required_inputs"] == ["channel", "security", "psk"]

    member["clear_psk"] = True
    clearing = await client.put(f"/api/labs/{LAB}/wireless", json=payload)
    assert clearing.status_code == 422, clearing.text
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "ExistingSecret123"


def test_fixed_ethernet_endpoint_rejects_an_in_band_frequency_without_a_beacon_channel(env):
    source = env.templates_dir / "qemu" / "dual-radio.yml"
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["extras"]["wireless_endpoints"][0]["frequency"] = 5746
    source.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="frequency.*802.11 channel"):
        wireless.endpoints(_lab_doc()["nodes"]["9"])


@pytest.mark.parametrize(
    ("declaration", "error"),
    [
        ({"profile": "builtin:vwifi-ath9k@1", "interface_index": 0}, "only valid for Ethernet"),
        ({"profile": "template:fixed@1", "interface_index": 5}, "exceeds template ethernet"),
    ],
)
def test_template_service_rejects_invalid_wireless_interface_declarations(env, declaration, error):
    _write_radio_template(env.templates_dir / "qemu", "invalid", 2, [{"id": "radio0", **declaration}])
    with pytest.raises(TemplateError, match=error):
        TemplateService().list_templates("qemu")


# --- HTTP API, concurrency, auth, deletion, and reverse constraints ----------


@pytest.mark.asyncio
async def test_put_wireless_persists_with_if_match_and_rejects_stale_revision(client, env):
    """Integration: PUT /wireless persists at matching revision and returns 412 on stale If-Match without overwriting."""
    env.write_lab()

    first_domains = [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "fixed",
            "meters_per_unit": 0.1,
            "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "open"}],
        }
    ]
    res1 = await client.put(
        f"/api/labs/{LAB}/wireless",
        headers={"If-Match": "1"},
        json={"wireless_domains": first_domains},
    )
    assert res1.status_code == 200, res1.text
    body1 = res1.json()
    assert body1["data"]["revision"] == 2
    assert body1["data"]["wireless_domains"][0]["members"][0]["ssid"] == "LabNet"
    assert "7" in body1["data"]["available"]

    # Second write using stale revision 1 must fail with 412 and leave first write intact.
    res_stale = await client.put(
        f"/api/labs/{LAB}/wireless",
        headers={"If-Match": "1"},
        json={"wireless_domains": [{"id": "floor2", "name": "Floor 2", "mode": "fixed", "meters_per_unit": 0.2, "members": []}]},
    )
    assert res_stale.status_code == 412
    assert res_stale.json()["revision"] == 2

    loaded = await client.get(f"/api/labs/{LAB}/wireless")
    assert loaded.status_code == 200
    assert loaded.json()["data"]["revision"] == 2
    assert [d["id"] for d in loaded.json()["data"]["wireless_domains"]] == ["floor1"]


@pytest.mark.asyncio
async def test_get_lab_exposes_domains_for_file_and_db_labs_without_rewriting_legacy(client, env, monkeypatch):
    """Integration: GET /labs/{path} returns wireless_domains and revision for both file-only and DB-backed labs without mutating legacy files."""
    legacy_doc = _lab_doc(revision=5, include_wireless_key=False)
    env.write_lab(legacy_doc)
    raw_before = (env.labs_dir / LAB).read_bytes()

    file_only = await client.get(f"/api/labs/{LAB}")
    assert file_only.status_code == 200
    assert file_only.json()["data"]["wireless_domains"] == []
    assert file_only.json()["data"]["revision"] == 5
    assert (env.labs_dir / LAB).read_bytes() == raw_before

    # DB-registered lab path
    fake_row = SimpleNamespace(
        id=LAB_ID,
        filename=LAB,
        name="Wireless Lab",
        path=f"/{LAB}",
        owner="admin",
        author="Tester",
        description="",
        body="",
        version="0",
        scripttimeout=300,
        countdown=0,
        linkwidth="1",
        grid=True,
        lock=False,
    )

    async def registered(*_args, **_kwargs):
        return fake_row

    monkeypatch.setattr(LabService, "get_lab_by_filename", registered)
    db_res = await client.get(f"/api/labs/{LAB}")
    assert db_res.status_code == 200
    assert db_res.json()["data"]["wireless_domains"] == []
    assert db_res.json()["data"]["revision"] == 5


@pytest.mark.asyncio
async def test_wireless_routes_enforce_lab_authorization(env, monkeypatch):
    """Integration: unauthorized user receives 403 on GET and PUT /wireless."""
    private_path = "bob/private.json"
    env.write_lab(_lab_doc(), rel_path=private_path)

    async def fake_db():
        yield AsyncMock()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: _plain_user("alice"))
    monkeypatch.setitem(app.dependency_overrides, get_db, fake_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        get_res = await http.get(f"/api/labs/{private_path}/wireless")
        put_res = await http.put(
            f"/api/labs/{private_path}/wireless",
            json={"wireless_domains": []},
        )

    assert get_res.status_code == 403
    assert put_res.status_code == 403


@pytest.mark.asyncio
async def test_non_empty_domain_requires_removing_members_first(client, env):
    """Integration: deleting a non-empty domain directly returns 409; emptying members first then deleting succeeds."""
    env.write_lab()
    domain = {
        "id": "floor1",
        "name": "Floor 1",
        "mode": "fixed",
        "meters_per_unit": 0.1,
        "members": [{"node_id": 7, "endpoint": "radio0"}],
    }
    res1 = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": [domain]})
    assert res1.status_code == 200

    res_del = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": []})
    assert res_del.status_code == 409
    assert res_del.json()["reason"] == "domain_not_empty"

    res_empty = await client.put(
        f"/api/labs/{LAB}/wireless",
        json={"wireless_domains": [{**domain, "members": []}]},
    )
    assert res_empty.status_code == 200

    res_final = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": []})
    assert res_final.status_code == 200
    assert res_final.json()["data"]["wireless_domains"] == []


@pytest.mark.asyncio
async def test_running_member_blocks_membership_change_but_allows_mode_and_scale_change(client, env, monkeypatch):
    """Integration: running members block membership/radio config edits (409) while allowing mode and scale updates."""
    env.write_lab()
    initial = [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "fixed",
            "meters_per_unit": 0.1,
            "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Open", "channel": 6, "security": "open"}],
        }
    ]
    assert (await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": initial})).status_code == 200

    monkeypatch.setattr(labs, "_node_is_running", lambda _data, nid: nid == 7)

    # Adding node 8 is allowed (node 8 is stopped), but changing node 7's SSID or removing node 7 is refused.
    change_ssid = copy.deepcopy(initial)
    change_ssid[0]["members"][0]["ssid"] = "Changed"
    res_ssid = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": change_ssid})
    assert res_ssid.status_code == 409
    assert res_ssid.json()["reason"] == "node_running"

    remove_running = copy.deepcopy(initial)
    remove_running[0]["members"] = []
    res_rm = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": remove_running})
    assert res_rm.status_code == 409
    assert res_rm.json()["reason"] == "node_running"

    # Switching mode and meters_per_unit while node 7 is running succeeds.
    switch_mode = copy.deepcopy(initial)
    switch_mode[0]["mode"] = "distance"
    switch_mode[0]["meters_per_unit"] = 0.25
    res_mode = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": switch_mode})
    assert res_mode.status_code == 200
    assert res_mode.json()["data"]["wireless_domains"][0]["mode"] == "distance"
    assert res_mode.json()["data"]["wireless_domains"][0]["meters_per_unit"] == 0.25


@pytest.mark.asyncio
async def test_node_delete_and_batch_edit_clear_wireless_memberships_and_secrets(client, env, monkeypatch):
    """Integration: deleting a node (via DELETE /nodes or POST /edits) removes its domain memberships and PSK secrets."""
    env.write_lab()
    monkeypatch.setattr(labs, "_remove_runtime", AsyncMock(return_value=None))
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())

    @asynccontextmanager
    async def no_exclusive(*_args):
        yield

    monkeypatch.setattr(labs.cluster_service, "exclusive", no_exclusive)
    domains = [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "fixed",
            "meters_per_unit": 0.1,
            "members": [
                {"node_id": 7, "endpoint": "radio0", "ssid": "LabNet", "channel": 6, "security": "wpa2", "psk": "SecretPass123"},
                {"node_id": 8, "endpoint": "radio0", "ssid": "LabNet", "security": "wpa2", "psk": "SecretPass123"},
            ],
        }
    ]
    res = await client.put(f"/api/labs/{LAB}/wireless", json={"wireless_domains": domains})
    assert res.status_code == 200
    saved_doc = _read_lab(env)
    assert "SecretPass123" not in json.dumps(saved_doc)
    assert saved_doc["wireless_domains"][0]["members"][0]["psk_saved"] is True
    assert secret_vault.get_secret(wireless.secret_name(LAB_ID, 7, "radio0"), env.data_dir) == "SecretPass123"

    # Delete node 7 via HTTP DELETE /nodes/7
    del_res = await client.delete(f"/api/labs/{LAB}/nodes/7")
    assert del_res.status_code == 200, del_res.text
    after_del = _read_lab(env)
    assert [m["node_id"] for m in after_del["wireless_domains"][0]["members"]] == [8]
    assert secret_vault.get_secret(wireless.secret_name(LAB_ID, 7, "radio0"), env.data_dir) is None

    # Delete node 8 via batch edit remove.nodes
    batch = lab_edits.LabEditBatch(
        expected_revision=after_del["meta"]["revision"],
        expected_lab_id=LAB_ID,
        remove={"nodes": [{"node_id": 8, "name": "STA1"}]},
    )
    outcome, _ = await lab_edits.apply_edit(LAB, batch, user=_admin_user())
    assert outcome.result["diff"]["removed"]["nodes"] == [{"id": 8, "name": "STA1"}]
    after_batch = _read_lab(env)
    assert after_batch["wireless_domains"][0]["members"] == []
    assert secret_vault.get_secret(wireless.secret_name(LAB_ID, 8, "radio0"), env.data_dir) is None


@pytest.mark.asyncio
async def test_reverse_constraints_block_wired_links_and_ethernet_shrink(client, env):
    """Integration: link creation, batch edits, and node ethernet shrink cannot violate wireless Ethernet reservations."""
    env.write_lab()
    res = await client.put(
        f"/api/labs/{LAB}/wireless",
        json={
            "wireless_domains": [
                {
                    "id": "band-5g",
                    "name": "5 GHz",
                    "mode": "fixed",
                    "meters_per_unit": 0.1,
                    "members": [{"node_id": 9, "endpoint": "radio0"}],
                }
            ]
        },
    )
    assert res.status_code == 200

    # Wired link onto reserved NIC2 of node 9 must fail.
    with pytest.raises(ValueError, match="wireless domain"):
        await link_service.create_link(LAB, {"node_id": 9, "interface_index": 2}, {"network_id": 1})

    # Batch edit adding wired link onto reserved NIC2 must fail.
    rev = _read_lab(env)["meta"]["revision"]
    edit_res = await client.post(
        f"/api/labs/{LAB}/edits?mode=apply",
        json={
            "expected_revision": rev,
            "add": {
                "links": [
                    {
                        "ref": "l1",
                        "from": {"node_id": 9, "interface_index": 2},
                        "to": {"network_id": 1},
                    }
                ]
            },
        },
    )
    assert edit_res.status_code == 422
    assert "interface index 2" in edit_res.text or "wired link" in edit_res.text

    # Shrinking ethernet on node 9 below NIC2 (ethernet=2 -> indices 0,1) must be refused.
    shrink_res = await client.put(
        f"/api/labs/{LAB}/nodes/9",
        json={"ethernet": 2},
    )
    assert shrink_res.json()["code"] == 409
    assert shrink_res.json()["reason"] == "wireless_conflict"


def test_clone_strips_psk_and_recomputes_identity(env):
    """Integration: build_clone copies wireless_domains cleanly, strips both psk and psk_saved independently, and uses fresh identity."""
    clone_uuid = "11111111-1111-4111-8111-111111111111"
    source = _lab_doc()
    source["wireless_domains"] = [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "distance",
            "meters_per_unit": 0.2,
            "members": [
                {
                    "node_id": 7,
                    "endpoint": "radio0",
                    "ssid": "Network",
                    "channel": 6,
                    "security": "wpa2",
                    "psk": "SourceSecret1",
                    "psk_saved": True,
                }
            ],
        }
    ]
    cloned, stripped = lab_authoring.build_clone(
        source,
        lab_id=clone_uuid,
        name="Cloned Wireless",
        user=_admin_user(),
        allow_external=True,
    )
    assert cloned["id"] == clone_uuid
    assert cloned["wireless_domains"] == [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "distance",
            "meters_per_unit": 0.2,
            "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Network", "channel": 6, "security": "wpa2"}],
        }
    ]
    assert "wireless_domains.floor1.7.radio0.psk" in stripped
    assert "wireless_domains.floor1.7.radio0.psk_saved" in stripped


# --- Task 6 backend: post-save runtime sync, ordering, and failure recovery --


@pytest.mark.asyncio
async def test_put_layout_syncs_only_when_distance_member_position_changes(client, env, monkeypatch):
    """Integration: PUT /layout triggers sync_domains only after saving a moved distance-mode member, never on fixed mode or zoom."""
    env.write_lab(
        _lab_doc(
            wireless_domains=[
                {
                    "id": "floor1",
                    "name": "Floor 1",
                    "mode": "fixed",
                    "meters_per_unit": 0.1,
                    "members": [{"node_id": 7, "endpoint": "radio0"}],
                }
            ]
        )
    )
    sync_calls: list[tuple[dict, int]] = []
    monkeypatch.setattr(
        wifi_domain,
        "sync_domains",
        lambda lab, rev: (sync_calls.append((copy.deepcopy(lab), rev)) or {"7:radio0": {"transport": True, "frames": 0, "revision": rev}}),
    )
    monkeypatch.setattr(
        wifi_domain,
        "domain_status",
        lambda lab: {"7:radio0": {"transport": True, "frames": 3, "signal_dbm": -42, "last_frame_at": 1700000000.0, "revision": lab["meta"]["revision"]}},
    )

    # 1. Fixed mode move -> no sync_domains call.
    res_fixed = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "1"},
        json={"nodes": [{"id": 7, "left": 150, "top": 100}]},
    )
    assert res_fixed.status_code == 200
    assert sync_calls == []
    assert "wireless_status" not in res_fixed.json()["data"]

    # 2. Switch to distance mode -> PUT /wireless calls sync_domains.
    res_mode = await client.put(
        f"/api/labs/{LAB}/wireless",
        headers={"If-Match": "2"},
        json={
            "wireless_domains": [
                {
                    "id": "floor1",
                    "name": "Floor 1",
                    "mode": "distance",
                    "meters_per_unit": 0.1,
                    "members": [{"node_id": 7, "endpoint": "radio0"}],
                }
            ]
        },
    )
    assert res_mode.status_code == 200
    assert len(sync_calls) == 1
    assert sync_calls[-1][1] == 3
    sync_calls.clear()

    # 3. Viewport zoom/pan only -> no sync_domains call.
    res_zoom = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "3"},
        json={"viewport": {"x": 50.0, "y": 25.0, "zoom": 1.5}},
    )
    assert res_zoom.status_code == 200
    assert sync_calls == []

    # 4. Non-member node move (node 8 is not a member) -> no sync_domains call.
    res_other = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "4"},
        json={"nodes": [{"id": 8, "left": 333, "top": 100}]},
    )
    assert res_other.status_code == 200
    assert sync_calls == []

    # 5. Distance member node 7 move -> sync_domains called once with saved position and new revision 5.
    res_move = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "5"},
        json={"nodes": [{"id": 7, "left": 260, "top": 180}]},
    )
    assert res_move.status_code == 200
    assert len(sync_calls) == 1
    synced_lab, synced_rev = sync_calls[0]
    assert synced_rev == 6
    assert (synced_lab["nodes"]["7"]["left"], synced_lab["nodes"]["7"]["top"]) == (260, 180)
    assert res_move.json()["data"]["wireless_status"] == {"7:radio0": {"transport": True, "frames": 0, "revision": 6}}


@pytest.mark.asyncio
async def test_stale_sync_revision_not_applied(env, monkeypatch):
    """Unit: wireless.sync_runtime ignores an older revision after a newer revision has been dispatched."""
    applied: list[int] = []
    monkeypatch.setattr(
        wifi_domain,
        "sync_domains",
        lambda _lab, rev: (applied.append(rev) or {"7:radio0": {"transport": True, "frames": 0, "revision": rev}}),
    )
    monkeypatch.setattr(
        wifi_domain,
        "domain_status",
        lambda _lab: {"7:radio0": {"transport": True, "frames": 0, "revision": applied[-1] if applied else 0}},
    )

    snap5 = _lab_doc(revision=5)
    snap4 = _lab_doc(revision=4)
    await wireless.sync_runtime(snap5, 5)
    status_after_stale = await wireless.sync_runtime(snap4, 4)
    assert applied == [5]
    assert status_after_stale["7:radio0"]["revision"] == 5


@pytest.mark.asyncio
async def test_sync_failure_preserves_layout_and_recovers_with_latest_snapshot(client, env, monkeypatch):
    """Integration: runtime sync failure preserves saved layout, surfaces error status, and clears it on next successful sync."""
    env.write_lab(
        _lab_doc(
            revision=1,
            wireless_domains=[
                {
                    "id": "floor1",
                    "name": "Floor 1",
                    "mode": "distance",
                    "meters_per_unit": 0.1,
                    "members": [{"node_id": 7, "endpoint": "radio0"}],
                }
            ],
        )
    )

    applied: list[int] = []
    fail_next = {"flag": False}

    def sync_domains(lab: dict, rev: int) -> dict:
        if fail_next["flag"]:
            raise RuntimeError("Wireless medium control request timed out")
        applied.append(rev)
        return {
            "7:radio0": {
                "transport": True,
                "frames": 5,
                "signal_dbm": -48,
                "last_frame_at": 1700000100.0,
                "signal_source": "vwifi",
                "revision": rev,
            }
        }

    def domain_status(lab: dict) -> dict:
        last_rev = applied[-1] if applied else 0
        return {
            "7:radio0": {
                "transport": True,
                "frames": 5,
                "signal_dbm": -48,
                "last_frame_at": 1700000100.0,
                "signal_source": "vwifi",
                "revision": last_rev,
            }
        }

    monkeypatch.setattr(wifi_domain, "sync_domains", sync_domains)
    monkeypatch.setattr(wifi_domain, "domain_status", domain_status)

    # First layout save succeeds cleanly at revision 2.
    res_init = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "1"},
        json={"nodes": [{"id": 7, "left": 300, "top": 200}]},
    )
    assert res_init.status_code == 200
    assert res_init.json()["data"]["wireless_status"]["7:radio0"]["revision"] == 2

    # Next layout save fails during runtime sync: new coordinates still persist on disk at rev 3.
    fail_next["flag"] = True
    res_fail = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "2"},
        json={"nodes": [{"id": 7, "left": 400, "top": 250}]},
    )
    assert res_fail.status_code == 200
    assert _read_lab(env)["nodes"]["7"]["left"] == 400
    fail_status = res_fail.json()["data"]["wireless_status"]["7:radio0"]
    assert "Wireless medium control request timed out" in fail_status["error"]
    assert fail_status["revision"] == 2

    # GET /wireless also reports the unsynced error until a newer snapshot succeeds.
    get_res = await client.get(f"/api/labs/{LAB}/wireless")
    assert get_res.status_code == 200
    assert "Wireless medium control request timed out" in get_res.json()["data"]["status"]["7:radio0"]["error"]

    # Recover on the next save with latest snapshot at rev 4.
    fail_next["flag"] = False
    res_ok = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "3"},
        json={"nodes": [{"id": 7, "left": 450, "top": 250}]},
    )
    assert res_ok.status_code == 200
    ok_status = res_ok.json()["data"]["wireless_status"]["7:radio0"]
    assert "error" not in ok_status
    assert ok_status["revision"] == 4
    assert ok_status["signal_source"] == "vwifi"


@pytest.mark.asyncio
async def test_wireless_token_permissions_and_session_only_psk(env, monkeypatch):
    """Integration: PAT routes enforce labs:read / labs:write, lab_prefix, and effective session-only PSK mutations."""
    env.write_lab()
    wireless.set_psk(LAB_ID, 7, "radio0", "ExistingSecret1")
    doc = _read_lab(env)
    doc["wireless_domains"] = [
        {
            "id": "floor1",
            "name": "Floor 1",
            "mode": "fixed",
            "meters_per_unit": 0.1,
            "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk_saved": True}],
        }
    ]
    env.write_lab(doc)

    read_only = api_tokens.PatPrincipal(
        user=_admin_user(),
        id=api_tokens.uuid.uuid4(),
        scopes=frozenset({api_tokens.SCOPE_LABS_READ}),
        lab_prefix="Shared",
        prefix="nova_pat_readonly",
    )
    assert api_tokens.rest_access_denial(read_only, "GET", "/api/labs/{lab_path:path}/wireless", {"lab_path": LAB}) is None
    denial = api_tokens.rest_access_denial(read_only, "PUT", "/api/labs/{lab_path:path}/wireless", {"lab_path": LAB})
    assert denial is not None and denial["reason"] == "insufficient_scope"

    outside = api_tokens.PatPrincipal(
        user=_admin_user(),
        id=api_tokens.uuid.uuid4(),
        scopes=frozenset({api_tokens.SCOPE_LABS_READ, api_tokens.SCOPE_LABS_WRITE}),
        lab_prefix="other/folder",
        prefix="nova_pat_scoped",
    )
    prefix_denial = api_tokens.rest_access_denial(outside, "PUT", "/api/labs/{lab_path:path}/wireless", {"lab_path": LAB})
    assert prefix_denial is not None and prefix_denial["reason"] == "lab_prefix_restricted"

    async def fake_db():
        yield AsyncMock()

    async def pat_user(request: Request):
        request.scope[CREDENTIAL_SCOPE_KEY] = "nova_pat_write"
        return _admin_user()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, pat_user)
    monkeypatch.setitem(app.dependency_overrides, get_db, fake_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # Updating mode or adding a member without touching saved PSK succeeds.
        res_ok = await http.put(
            f"/api/labs/{LAB}/wireless",
            json={
                "wireless_domains": [
                    {
                        "id": "floor1",
                        "name": "Floor 1",
                        "mode": "distance",
                        "meters_per_unit": 0.1,
                        "members": [
                            {"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2"},
                            {"node_id": 8, "endpoint": "radio0"},
                        ],
                    }
                ]
            },
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["data"]["wireless_domains"][0]["members"][0]["psk_saved"] is True

        # Submitting psk, switching security to open, or removing member with saved PSK is refused.
        for bad_member in (
            [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk": "Secret123"}],
            [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "open"}],
            [{"node_id": 8, "endpoint": "radio0"}],
        ):
            res_denied = await http.put(
                f"/api/labs/{LAB}/wireless",
                json={
                    "wireless_domains": [
                        {
                            "id": "floor1",
                            "name": "Floor 1",
                            "mode": "distance",
                            "meters_per_unit": 0.1,
                            "members": bad_member,
                        }
                    ]
                },
            )
            assert res_denied.status_code == 403
            assert res_denied.json()["reason"] == "session_required"
            assert wireless.get_psk(LAB_ID, 7, "radio0") == "ExistingSecret1"


def test_psk_rejects_control_chars_length_and_outer_whitespace(env):
    """Unit: PSK validation enforces 8-63 printable ASCII bytes without outer whitespace while permitting quotes."""
    wireless.set_psk(LAB_ID, 7, "radio0", 'pass"quote\'1')
    assert wireless.get_psk(LAB_ID, 7, "radio0") == 'pass"quote\'1'

    for bad_psk in ("short7!", "x" * 64, " leading8", "trailing8 ", "line1\nline2", "tab\there1"):
        with pytest.raises(ValueError, match="Wireless PSK"):
            wireless.set_psk(LAB_ID, 7, "radio0", bad_psk)


def test_files_profile_ssid_requires_declared_dependencies_and_enforces_bounds(env):
    """Integration: a files seed activates on SSID and enforces its dependencies and UTF-8 limit."""
    lab = _lab_doc()

    validated = wireless.validate_domains(
        lab,
        [
            {
                "id": "floor1",
                "name": "Floor 1",
                "mode": "fixed",
                "meters_per_unit": 0.1,
                "members": [{"node_id": 7, "endpoint": "radio0"}, {"node_id": 8, "endpoint": "radio0"}],
            }
        ],
    )
    assert validated[0]["members"] == [{"node_id": 7, "endpoint": "radio0"}, {"node_id": 8, "endpoint": "radio0"}]

    with pytest.raises(ValueError, match="channel"):
        wireless.validate_domains(
            lab,
            [{"id": "floor1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "security": "open"}]}],
        )
    with pytest.raises(ValueError, match="security"):
        wireless.validate_domains(
            lab,
            [{"id": "floor1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6}]}],
        )

    member = {"node_id": 8, "endpoint": "radio0", "ssid": "Net"}
    domain = {"id": "floor1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1, "members": [member]}
    with pytest.raises(ValueError, match="security"):
        wireless.validate_domains(lab, [domain])

    member["security"] = "open"
    assert wireless.validate_domains(lab, [domain])[0]["members"] == [
        {"node_id": 8, "endpoint": "radio0", "ssid": "Net", "security": "open"},
    ]

    # 11 CJK characters take 33 UTF-8 bytes.
    with pytest.raises(ValueError, match="32 UTF-8 bytes"):
        wireless.validate_domains(
            lab,
            [{"id": "floor1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 8, "endpoint": "radio0", "ssid": "无" * 11, "security": "open"}]}],
        )


def test_ethernet_radio_rejects_reserved_management_nic(env):
    lab = _lab_doc()
    lab["nodes"]["9"]["extras"]["mgmt_access"] = "true"
    lab["nodes"]["9"]["extras"]["mgmt_nic_position"] = "manual"
    lab["nodes"]["9"]["extras"]["mgmt_nic_index"] = 2
    with pytest.raises(ValueError, match="management NIC"):
        wireless.validate_domains(
            lab,
            [{"id": "band-5g", "name": "5 GHz", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 9, "endpoint": "radio0"}]}],
        )


def test_oversized_scale_string_links_and_imported_members_validation(env):
    """Unit: huge meters_per_unit raises ValueError, string link endpoints block reservation, and members() validates imports."""
    lab = _lab_doc()
    with pytest.raises(ValueError, match="meters_per_unit"):
        wireless.validate_domains(
            lab,
            [{"id": "d1", "name": "D1", "mode": "distance", "meters_per_unit": 10**400, "members": []}],
        )

    lab["links"] = [{"id": "lnk_1", "from": {"node_id": "9", "interface_index": "2"}, "to": {"network_id": "1"}}]
    with pytest.raises(ValueError, match="wired link"):
        wireless.validate_domains(
            lab,
            [{"id": "band-5g", "name": "5 GHz", "mode": "fixed", "meters_per_unit": 0.1,
              "members": [{"node_id": 9, "endpoint": "radio0"}]}],
        )

    imported = _lab_doc(
        wireless_domains=[
            {"id": "d1", "name": "D1", "mode": "fixed", "meters_per_unit": 0.1, "members": [{"node_id": 7, "endpoint": "radio0"}]},
            {"id": "d2", "name": "D2", "mode": "fixed", "meters_per_unit": 0.1, "members": [{"node_id": 7, "endpoint": "radio0"}]},
        ]
    )
    with pytest.raises(ValueError, match="already"):
        wireless.members(imported, 7)


@pytest.mark.asyncio
async def test_put_wireless_rolls_back_vault_on_save_failure(client, env, monkeypatch):
    """Integration: a failed lab.save() during PUT /wireless restores previous PSK vault secrets."""
    env.write_lab()
    wireless.set_psk(LAB_ID, 7, "radio0", "InitialKey1")

    monkeypatch.setattr(LabService, "write_lab_json_static", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await client.put(
            f"/api/labs/{LAB}/wireless",
            headers={"If-Match": "1"},
            json={
                "wireless_domains": [
                    {
                        "id": "floor1",
                        "name": "Floor 1",
                        "mode": "fixed",
                        "meters_per_unit": 0.1,
                        "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk": "UpdatedKey9"}],
                    }
                ]
            },
        )
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "InitialKey1"


@pytest.mark.asyncio
async def test_put_wireless_rolls_back_partial_vault_writes_on_second_credential_failure(client, env, monkeypatch):
    """Integration: a failure on the second vault write compensates already-applied credentials and leaves lab JSON unchanged."""
    env.write_lab()
    wireless.set_psk(LAB_ID, 7, "radio0", "InitialKey1")

    real_set_secret = secret_vault.set_secret
    attempts = {"count": 0}

    def fail_on_second(name, value, base_dir=None):
        attempts["count"] += 1
        if attempts["count"] == 2:
            raise secret_vault.SecretVaultError("vault write failed")
        return real_set_secret(name, value, base_dir)

    monkeypatch.setattr(secret_vault, "set_secret", fail_on_second)

    with pytest.raises(secret_vault.SecretVaultError, match="vault write failed"):
        await client.put(
            f"/api/labs/{LAB}/wireless",
            headers={"If-Match": "1"},
            json={
                "wireless_domains": [
                    {
                        "id": "floor1",
                        "name": "Floor 1",
                        "mode": "fixed",
                        "meters_per_unit": 0.1,
                        "members": [
                            {"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk": "UpdatedKey9"},
                            {"node_id": 8, "endpoint": "radio0", "ssid": "Net", "security": "wpa2", "psk": "SecondKey22"},
                        ],
                    }
                ]
            },
        )

    assert _read_lab(env)["meta"]["revision"] == 1
    assert _read_lab(env)["wireless_domains"] == []
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "InitialKey1"
    assert wireless.get_psk(LAB_ID, 8, "radio0") is None


@pytest.mark.asyncio
async def test_put_wireless_cancellation_during_commit_completes_atomically(client, env, monkeypatch):
    """Integration: cancelling PUT /wireless while saving completes the shielded vault + lab.json transaction without drift."""
    env.write_lab()
    entered = threading.Event()
    release = threading.Event()
    real_write = LabService.write_lab_json_static

    def blocking_write(filename, data, *, bump_revision=True):
        entered.set()
        assert release.wait(timeout=5)
        return real_write(filename, data, bump_revision=bump_revision)

    monkeypatch.setattr(LabService, "write_lab_json_static", blocking_write)

    task = asyncio.create_task(
        client.put(
            f"/api/labs/{LAB}/wireless",
            headers={"If-Match": "1"},
            json={
                "wireless_domains": [
                    {
                        "id": "floor1",
                        "name": "Floor 1",
                        "mode": "fixed",
                        "meters_per_unit": 0.1,
                        "members": [
                            {"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk": "CancelSafe1"},
                        ],
                    }
                ]
            },
        )
    )
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    saved = _read_lab(env)
    assert saved["meta"]["revision"] == 2
    assert saved["wireless_domains"][0]["members"][0]["psk_saved"] is True
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "CancelSafe1"


@pytest.mark.asyncio
async def test_legacy_topology_put_validates_converted_links(client, env):
    """Integration: PUT /topology with empty links[] rejects legacy topology entries wiring a wireless-reserved NIC."""
    env.write_lab(
        _lab_doc(
            wireless_domains=[
                {"id": "band-5g", "name": "5 GHz", "mode": "fixed", "meters_per_unit": 0.1,
                 "members": [{"node_id": 9, "endpoint": "radio0"}]}
            ]
        )
    )
    res = await client.put(
        f"/api/labs/{LAB}/topology",
        json=[
            {
                "type": "ethernet",
                "source": "node9",
                "source_interfaceId": 2,
                "destination": "network1",
                "destination_interfaceId": "network",
                "network_id": 1,
            }
        ],
    )
    assert res.status_code == 422
    assert "wired link" in res.json()["message"]
    assert _read_lab(env)["links"] == []


@pytest.mark.asyncio
async def test_get_lab_returns_revision_zero_when_missing(client, env, monkeypatch):
    """Integration: GET /labs/{path} exposes revision 0 on unedited labs without meta.revision."""
    doc = _lab_doc()
    doc["meta"].pop("revision", None)
    env.write_lab(doc)

    res_file = await client.get(f"/api/labs/{LAB}")
    assert res_file.status_code == 200
    assert res_file.json()["data"]["revision"] == 0

    fake_row = SimpleNamespace(
        id=LAB_ID, filename=LAB, name="Wireless Lab", path=f"/{LAB}", owner="admin",
        author="Tester", description="", body="", version="0", scripttimeout=300,
        countdown=0, linkwidth="1", grid=True, lock=False,
    )

    async def registered(*_args, **_kwargs):
        return fake_row

    monkeypatch.setattr(LabService, "get_lab_by_filename", registered)
    res_db = await client.get(f"/api/labs/{LAB}")
    assert res_db.status_code == 200
    assert res_db.json()["data"]["revision"] == 0


@pytest.mark.asyncio
async def test_batch_edit_and_node_update_sync_moved_distance_members(client, env, monkeypatch):
    """Integration: batch layout edits and PUT /nodes/{id} position updates trigger runtime sync for distance-mode members."""
    env.write_lab(
        _lab_doc(
            revision=1,
            wireless_domains=[
                {"id": "floor1", "name": "Floor 1", "mode": "distance", "meters_per_unit": 0.1,
                 "members": [{"node_id": 7, "endpoint": "radio0"}]}
            ],
        )
    )
    synced: list[tuple[int, int, int]] = []
    monkeypatch.setattr(
        wifi_domain,
        "sync_domains",
        lambda lab, rev: (
            synced.append((rev, lab["nodes"]["7"]["left"], lab["nodes"]["7"]["top"]))
            or {"7:radio0": {"transport": True, "frames": 0, "revision": rev}}
        ),
    )

    batch = lab_edits.LabEditBatch(
        expected_revision=1,
        layout={"nodes": [{"id": 7, "left": 320, "top": 140}]},
    )
    await lab_edits.apply_edit(LAB, batch, user=_admin_user())
    assert synced == [(2, 320, 140)]

    res_node = await client.put(f"/api/labs/{LAB}/nodes/7", json={"left": 410, "top": 220})
    assert res_node.status_code == 200
    assert synced == [(2, 320, 140), (3, 410, 220)]


@pytest.mark.asyncio
async def test_runtime_status_returns_error_when_domain_status_also_fails(client, env, monkeypatch):
    """Integration: when sync_domains and domain_status both fail, layout saves and GET /wireless still return error status."""
    env.write_lab(
        _lab_doc(
            revision=1,
            wireless_domains=[
                {"id": "floor1", "name": "Floor 1", "mode": "distance", "meters_per_unit": 0.1,
                 "members": [{"node_id": 7, "endpoint": "radio0"}]}
            ],
        )
    )
    monkeypatch.setattr(wifi_domain, "sync_domains", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("host down")))
    monkeypatch.setattr(wifi_domain, "domain_status", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("agent unreachable")))

    res_layout = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "1"},
        json={"nodes": [{"id": 7, "left": 350, "top": 150}]},
    )
    assert res_layout.status_code == 200
    assert _read_lab(env)["nodes"]["7"]["left"] == 350
    assert "host down" in res_layout.json()["data"]["wireless_status"]["7:radio0"]["error"]

    res_get = await client.get(f"/api/labs/{LAB}/wireless")
    assert res_get.status_code == 200
    assert "host down" in res_get.json()["data"]["status"]["7:radio0"]["error"]


@pytest.mark.asyncio
async def test_folder_delete_cleans_wireless_on_commit_and_preserves_on_rollback(env, monkeypatch):
    """Integration: FolderService.delete_folder cleans wireless runtime/secrets on commit and preserves them on rollback."""
    folder_lab = "Target/sub-wireless.json"
    env.write_lab(
        _lab_doc(
            wireless_domains=[
                {"id": "floor1", "name": "Floor 1", "mode": "fixed", "meters_per_unit": 0.1,
                 "members": [{"node_id": 7, "endpoint": "radio0", "security": "wpa2", "psk_saved": True}]}
            ]
        ),
        rel_path=folder_lab,
    )
    wireless.set_psk(LAB_ID, 7, "radio0", "FolderSecret1")

    cleaned: list[str] = []
    monkeypatch.setattr(wifi_domain, "cleanup_lab", lambda data: cleaned.append(data["id"]))

    with pytest.raises(RuntimeError, match="db abort"):
        async with FolderService.delete_folder("Target"):
            raise RuntimeError("db abort")
    assert cleaned == []
    assert (env.labs_dir / folder_lab).is_file()
    assert wireless.get_psk(LAB_ID, 7, "radio0") == "FolderSecret1"

    async with FolderService.delete_folder("Target"):
        pass
    assert cleaned == [LAB_ID]
    assert not (env.labs_dir / "Target").exists()
    assert wireless.get_psk(LAB_ID, 7, "radio0") is None


@pytest.mark.asyncio
async def test_ws_wireless_and_layout_events_carry_identity_and_replay(client, env, monkeypatch):
    """Integration: wireless_updated and layout_updated publish with lab identity, replay via ws_hub, and deliver directly to _Subscriber."""
    env.write_lab()
    ws_hub._labs.clear()
    monkeypatch.setattr(ws_hub, "publish", ws_hub.__class__.publish.__get__(ws_hub))

    sent: list[dict] = []
    fake_socket = SimpleNamespace(
        send_json=AsyncMock(side_effect=lambda payload: sent.append(payload)),
        close=AsyncMock(),
    )
    subscriber = ws_router._Subscriber(fake_socket, None, LAB, LAB_ID)
    assert await ws_hub.subscribe(LAB, subscriber, after_seq=0, identity=LAB_ID) is True

    res_w = await client.put(
        f"/api/labs/{LAB}/wireless",
        headers={"If-Match": "1"},
        json={
            "wireless_domains": [
                {
                    "id": "floor1",
                    "name": "Floor 1",
                    "mode": "distance",
                    "meters_per_unit": 0.1,
                    "members": [{"node_id": 7, "endpoint": "radio0", "ssid": "Net", "channel": 6, "security": "wpa2", "psk": "SocketSecret1"}],
                }
            ]
        },
    )
    assert res_w.status_code == 200

    res_l = await client.put(
        f"/api/labs/{LAB}/layout",
        headers={"If-Match": "2"},
        json={"nodes": [{"id": 7, "left": 240, "top": 120}]},
    )
    assert res_l.status_code == 200

    replay, needs_resnap = ws_hub.replay_since(LAB, 0, identity=LAB_ID, require_identity=True)
    assert needs_resnap is False
    assert [ev.type for ev in replay] == ["wireless_updated", "layout_updated"]
    assert all(ev.identity == LAB_ID and ev.rev == LAB_ID for ev in replay)
    assert replay[0].payload["revision"] == 2
    assert replay[1].payload["revision"] == 3
    assert "SocketSecret1" not in json.dumps(replay[0].payload)

    queued = [subscriber.pending.get_nowait(), subscriber.pending.get_nowait()]
    assert [item["type"] for item in queued] == ["wireless_updated", "layout_updated"]


@pytest.mark.asyncio
async def test_delete_lab_cleans_wireless_runtime_and_secrets(env, monkeypatch):
    """Integration: LabService.delete_lab_file triggers wireless cleanup and deletes stored PSK secrets."""
    doc = _lab_doc(
        wireless_domains=[
            {
                "id": "floor1",
                "name": "Floor 1",
                "mode": "fixed",
                "meters_per_unit": 0.1,
                "members": [{"node_id": 7, "endpoint": "radio0", "security": "wpa2", "psk_saved": True}],
            }
        ]
    )
    env.write_lab(doc)
    wireless.set_psk(LAB_ID, 7, "radio0", "LabSecret99")

    cleaned: list[str] = []
    monkeypatch.setattr(wifi_domain, "cleanup_lab", lambda data: cleaned.append(data["id"]))
    monkeypatch.setattr("app.services.lab_service._cleanup_lab_node_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr("app.services.lab_service._cleanup_lab_network_runtime", lambda *_a, **_k: None)

    await LabService.delete_lab_file(LAB)
    assert cleaned == [LAB_ID]
    assert secret_vault.get_secret(wireless.secret_name(LAB_ID, 7, "radio0"), env.data_dir) is None
