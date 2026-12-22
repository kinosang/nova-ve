# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Image & template library API tests (#264).

Seeds a temp images/templates/labs tree and exercises the inventory,
checksum verify+cache, reference-guarded delete, and template edit
(shadow-edit for builtin templates) through the admin endpoints.
"""

import asyncio
import hashlib
import json
from io import BytesIO
from threading import Barrier
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.dependencies import get_current_admin
from app.services.audit_service import AuditEvent
from app.services.template_service import TemplateService


@pytest.fixture()
def lib_settings(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
    )
    for path in (
        settings.LABS_DIR,
        settings.IMAGES_DIR,
        settings.TMP_DIR,
        settings.TEMPLATES_DIR,
        settings.USER_TEMPLATES_DIR,
    ):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.services.image_library_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    return settings


def _seed_veos(settings):
    """A qemu template with one matching image dir + one non-matching."""
    templates = settings.TEMPLATES_DIR / "qemu"
    templates.mkdir(parents=True, exist_ok=True)
    (templates / "veos.yml").write_text(
        "type: qemu\nname: vEOS\ncpu: 1\nram: 2048\nethernet: 4\n"
        "console_type: telnet\nicon_type: router\ncpulimit: 1\n"
        "image_aliases:\n  - veos\n"
    )
    (templates / "vyos.yml").write_text(
        "type: qemu\nname: VyOS\ncpu: 1\nram: 1024\nethernet: 2\n"
        "console_type: telnet\nicon_type: router\ncpulimit: 1\n"
    )
    image_dir = settings.IMAGES_DIR / "qemu" / "veos"
    image_dir.mkdir(parents=True, exist_ok=True)
    content = b"fake-qcow2-bytes"
    (image_dir / "virtioa.qcow2").write_bytes(content)
    return image_dir / "virtioa.qcow2", hashlib.sha256(content).hexdigest()


def _seed_referencing_lab(settings):
    lab = {
        "schema": 2,
        "id": "arc-lab",
        "meta": {"name": "Arc Lab"},
        "nodes": {
            "1": {
                "id": 1,
                "name": "sw1",
                "type": "qemu",
                "template": "veos",
                "image": "veos",
            }
        },
    }
    (settings.LABS_DIR / "arc-lab.json").write_text(json.dumps(lab))


@pytest_asyncio.fixture()
async def client(lib_settings):
    admin = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")
    app.dependency_overrides[get_current_admin] = lambda: admin
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
    app.dependency_overrides.clear()


def _audited(audit_events, event):
    """Entries of one kind left by the test (#300: the autouse capture)."""
    return [entry for entry in audit_events if entry.event == event]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "filename"), [("qemu", "hda.qcow2"), ("iol", "disk.bin"), ("dynamips", "disk.image")])
async def test_upload_library_disk_without_template(client, lib_settings, audit_events, kind, filename):
    content = b"fixture disk contents"
    form = {"image_name": "appliance"} if kind == "qemu" else {}
    upload = await client.post(
        f"/api/library/images/{kind}", data=form, files={"image": (filename, content)},
    )
    assert upload.json()["code"] == 200
    image_name = form.get("image_name", "disk")
    path = lib_settings.IMAGES_DIR / kind / image_name / filename
    assert path.read_bytes() == content
    images = (await client.get("/api/library/images")).json()["data"]["images"]
    assert any(item["name"] == image_name and item["type"] == kind and item["files"] == [filename] for item in images)
    assert _audited(audit_events, "image.upload")[0].detail == {"image_type": kind, "bytes": len(content)}


@pytest.mark.asyncio
async def test_upload_library_disk_requires_unique_name(client, lib_settings, audit_events):
    root = lib_settings.IMAGES_DIR / "qemu"
    root.mkdir()
    loose_file = root / "fixture.iso"
    loose_file.write_bytes(b"original iso")
    target = "/api/library/images/qemu"
    upload = await client.post(target, files={"image": ("fixture.qcow2", b"new disk")})
    assert upload.json()["code"] == 409
    assert "rename the conflicting file" in upload.json()["message"]
    assert not (root / "fixture").exists()
    assert loose_file.read_bytes() == b"original iso"
    assert not _audited(audit_events, "image.upload")

    loose_file.rename(root / "rescue.iso")
    upload = await client.post(target, files={"image": ("fixture.qcow2", b"new disk")})
    assert upload.json()["code"] == 200
    add_media = await client.post(target, data={"image_name": "fixture"}, files={"image": ("boot.iso", b"boot")})
    assert add_media.json()["code"] == 200
    assert (root / "fixture" / "fixture.qcow2").read_bytes() == b"new disk"
    assert (root / "fixture" / "boot.iso").read_bytes() == b"boot"


@pytest.mark.asyncio
async def test_concurrent_library_upload_cannot_replace_existing_file(client, lib_settings, audit_events, monkeypatch):
    from app.services import template_service

    copyfileobj = template_service.shutil.copyfileobj
    both_uploads = Barrier(2)

    def copy(source, destination, length):
        both_uploads.wait(timeout=5)
        copyfileobj(source, destination, length)

    monkeypatch.setattr(template_service.shutil, "copyfileobj", copy)
    url = "/api/library/images/qemu"
    responses = await asyncio.gather(*(
        client.post(url, files={"image": ("fixture.qcow2", content)})
        for content in (b"first", b"second")
    ))
    assert sorted(response.json()["code"] for response in responses) == [200, 409]
    expected = b"first" if responses[0].json()["code"] == 200 else b"second"
    directory = lib_settings.IMAGES_DIR / "qemu" / "fixture"
    assert (directory / "fixture.qcow2").read_bytes() == expected
    assert list(directory.iterdir()) == [directory / "fixture.qcow2"]
    assert len(_audited(audit_events, "image.upload")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "image_name"), [("docker", "fixture"), ("qemu", "../escape")])
async def test_library_disk_upload_rejects_invalid_destination(client, lib_settings, kind, image_name):
    response = await client.post(
        f"/api/library/images/{kind}", data={"image_name": image_name}, files={"image": ("fixture.qcow2", b"disk")},
    )
    assert response.json()["code"] == 400
    assert list(lib_settings.IMAGES_DIR.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "field", "filename", "root"), [
    ("/api/library/images/qemu", "image", "fixture.qcow2", "IMAGES_DIR"),
    ("/api/library/templates/upload", "file", "fixture.zip", "USER_TEMPLATES_DIR"),
])
async def test_library_upload_rejects_non_admin_before_reading_body(
    lib_settings, monkeypatch, route, field, filename, root,
):
    from starlette.requests import Request

    from app.dependencies import get_current_user

    def unexpected_body(*args, **kwargs):
        pytest.fail("The upload body was read before administrator authorization.")

    monkeypatch.setattr(Request, "form", unexpected_body)
    monkeypatch.setattr(Request, "stream", unexpected_body)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username="user", role="editor")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post(route, files={field: (filename, b"fixture")})
        assert response.status_code == 403
        assert list(getattr(lib_settings, root).iterdir()) == []
    finally:
        app.dependency_overrides.pop(get_current_user)


@pytest.mark.asyncio
async def test_inventory_lists_images_with_size_and_references(client, lib_settings):
    image_file, _sha = _seed_veos(lib_settings)
    _seed_referencing_lab(lib_settings)

    response = await client.get("/api/library/images")

    assert response.status_code == 200
    images = response.json()["data"]["images"]
    veos = next(image for image in images if image["name"] == "veos")
    assert veos["type"] == "qemu"
    assert veos["size"] == image_file.stat().st_size
    assert veos["state"] == "available"
    assert veos["sha256"] is None  # never computed — checksums are lazy
    assert veos["referenced_by"][0]["lab"] == "arc-lab.json"
    assert veos["referenced_by"][0]["node"] == "sw1"


@pytest.mark.asyncio
async def test_same_named_images_keep_references_with_their_runtime(client, lib_settings):
    qemu_file, _ = _seed_veos(lib_settings)
    _seed_referencing_lab(lib_settings)
    iol_dir = lib_settings.IMAGES_DIR / "iol" / "veos"
    iol_dir.mkdir(parents=True)
    (iol_dir / "veos.bin").write_bytes(b"iol-image")
    templates = lib_settings.TEMPLATES_DIR / "iol"
    templates.mkdir()
    (templates / "fixture.yml").write_text(
        "type: iol\nname: IOL fixture\ncpu: 1\nram: 512\nethernet: 4\n"
        "console_type: telnet\nicon_type: router\nimage_aliases: [veos]\n"
    )

    response = await client.get("/api/library/images")
    images = {
        image["type"]: image
        for image in response.json()["data"]["images"]
        if image["name"] == "veos"
    }
    assert [item["lab"] for item in images["qemu"]["referenced_by"]] == ["arc-lab.json"]
    assert images["iol"]["referenced_by"] == []
    assert [(item["type"], item["key"]) for item in images["qemu"]["templates"]] == [("qemu", "veos")]
    assert [(item["type"], item["key"]) for item in images["iol"]["templates"]] == [("iol", "fixture")]

    blocked = await client.delete("/api/library/images/qemu/veos")
    assert blocked.json()["code"] == 409
    deleted = await client.delete("/api/library/images/iol/veos")
    assert deleted.json()["code"] == 200
    assert qemu_file.is_file()
    assert not iol_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type", ["iou", ""])
async def test_legacy_reference_still_protects_iol_image(client, lib_settings, node_type):
    iol_dir = lib_settings.IMAGES_DIR / "iol" / "veos"
    iol_dir.mkdir(parents=True)
    (iol_dir / "veos.bin").write_bytes(b"iol-image")
    lab = {"nodes": {"1": {"id": 1, "image": "veos"}}}
    if node_type:
        lab["nodes"]["1"]["type"] = node_type
    (lib_settings.LABS_DIR / "legacy.json").write_text(json.dumps(lab))

    response = await client.delete("/api/library/images/iol/veos")

    assert response.json()["code"] == 409
    assert response.json()["data"]["references"][0]["lab"] == "legacy.json"
    assert iol_dir.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "locator",
    [
        "shared-directory",
        "glob-backing",
        "iso-backing",
        "absolute-file",
        "file-link",
        "cross-file",
        "chained-directory",
    ],
)
async def test_delete_protects_the_resolved_image_file(client, lib_settings, locator):
    iol_dir = lib_settings.IMAGES_DIR / "iol" / "veos"
    iol_dir.mkdir(parents=True)
    if locator == "chained-directory":
        media_dir = lib_settings.IMAGES_DIR.parent / "other-storage"
        media_dir.mkdir()
        disk = media_dir / "hda.qcow2"
        intermediary = iol_dir / "alias"
        intermediary.symlink_to(media_dir, target_is_directory=True)
        qemu_dir = lib_settings.IMAGES_DIR / "qemu"
        qemu_dir.mkdir()
        (qemu_dir / "veos").symlink_to(intermediary, target_is_directory=True)
        node = {"type": "qemu", "image": "veos"}
    elif locator == "cross-file":
        disk = iol_dir / "actual.qcow2"
        alias_dir = lib_settings.IMAGES_DIR / "qemu" / "veos"
        alias_dir.mkdir(parents=True)
        (alias_dir / "hda.qcow2").symlink_to(disk)
        node = {"type": "qemu", "image": "veos"}
    elif locator == "shared-directory":
        disk = iol_dir / "hda.qcow2"
        qemu_dir = lib_settings.IMAGES_DIR / "qemu"
        qemu_dir.mkdir()
        (qemu_dir / "veos").symlink_to(iol_dir, target_is_directory=True)
        node = {"type": "qemu", "image": "veos"}
    elif locator in {"glob-backing", "iso-backing"}:
        disk = iol_dir / ("actual.iso" if locator == "iso-backing" else "actual.qcow2")
        alias_dir = lib_settings.IMAGES_DIR / "qemu" / "veos"
        alias_dir.mkdir(parents=True)
        if locator == "glob-backing":
            (alias_dir / "hda.qcow2").write_bytes(b"preferred-image")
            (alias_dir / "backing.qcow2").symlink_to(disk)
        else:
            (alias_dir / "cdrom.iso").symlink_to(disk)
        node = {"type": "qemu", "image": "veos"}
    else:
        disk = iol_dir / "veos.bin"
        node = {"type": "iou", "image": str(disk)}
    if locator == "file-link":
        media = lib_settings.IMAGES_DIR.parent / "original.bin"
        media.write_bytes(b"in-use-image")
        disk.symlink_to(media)
    else:
        disk.write_bytes(b"in-use-image")
    (lib_settings.LABS_DIR / "saved.json").write_text(json.dumps({"nodes": {"1": node}}))

    images = (await client.get("/api/library/images")).json()["data"]["images"]
    image = next(image for image in images if image["type"] == "iol")
    assert [ref["lab"] for ref in image["referenced_by"]] == ["saved.json"]
    response = await client.delete("/api/library/images/iol/veos")
    assert response.json()["code"] == 409
    assert disk.read_bytes() == b"in-use-image"


@pytest.mark.asyncio
@pytest.mark.parametrize("image_type, suffix", [("qemu", "qcow2"), ("iol", "bin")])
async def test_cyclic_disk_symlink_does_not_break_inventory(client, lib_settings, image_type, suffix):
    image_dir = lib_settings.IMAGES_DIR / image_type / "veos"
    image_dir.mkdir(parents=True)
    filename = f"disk.{suffix}"
    (image_dir / filename).symlink_to(filename)
    lab = {"nodes": {"1": {"name": "fixture", "type": image_type, "image": "veos"}}}
    (lib_settings.LABS_DIR / "saved.json").write_text(json.dumps(lab))

    images = (await client.get("/api/library/images")).json()["data"]["images"]
    image = next(image for image in images if image["type"] == image_type)
    assert image["state"] == "missing"
    assert [reference["node"] for reference in image["referenced_by"]] == ["fixture"]


@pytest.mark.asyncio
async def test_templates_list_with_matches_and_missing_state(client, lib_settings):
    _seed_veos(lib_settings)

    response = await client.get("/api/library/templates")

    assert response.status_code == 200
    templates = response.json()["data"]["templates"]
    veos = next(t for t in templates if t["key"] == "veos")
    assert [image["name"] for image in veos["images"]] == ["veos"]
    vyos = next(t for t in templates if t["key"] == "vyos")
    assert vyos["images"] == []  # explicit missing-image state


@pytest.mark.asyncio
@pytest.mark.parametrize("second_kind", ["flat", "directory"])
async def test_ambiguous_image_names_do_not_verify_or_delete(client, lib_settings, audit_events, second_kind):
    root = lib_settings.IMAGES_DIR / "qemu"
    root.mkdir(parents=True)
    first = root / "fixture.qcow2"
    first.write_bytes(b"first disk")
    if second_kind == "flat":
        second = root / "fixture.iso"
    else:
        (root / "fixture").mkdir()
        second = root / "fixture" / "hda.qcow2"
    second.write_bytes(b"second disk")

    verify = await client.post("/api/library/images/qemu/fixture/verify")
    assert verify.json()["code"] == 409
    assert "Rename a conflicting file or folder" in verify.json()["message"]
    assert not (lib_settings.TMP_DIR / "image-checksums.json").exists()

    delete = await client.delete("/api/library/images/qemu/fixture")
    assert delete.json()["code"] == 409
    assert delete.json()["message"] == verify.json()["message"]
    assert first.read_bytes() == b"first disk"
    assert second.read_bytes() == b"second disk"
    assert _audited(audit_events, "image.delete") == []

    entry = second if second_kind == "flat" else second.parent
    renamed = root / ("rescue.iso" if second_kind == "flat" else "rescue")
    entry.rename(renamed)
    verified = await client.post("/api/library/images/qemu/fixture/verify")
    assert verified.json()["code"] == 200
    assert verified.json()["data"]["file"] == first.name
    deleted = await client.delete("/api/library/images/qemu/rescue")
    assert deleted.json()["code"] == 200
    assert not renamed.exists()
    assert first.read_bytes() == b"first disk"


@pytest.mark.asyncio
async def test_verify_checksum_computes_and_caches(client, lib_settings):
    image_file, expected = _seed_veos(lib_settings)

    response = await client.post("/api/library/images/qemu/veos/verify")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["sha256"] == expected
    assert data["file"] == "virtioa.qcow2"

    # The cached value now flows through the inventory without recompute.
    images_response = await client.get("/api/library/images")
    veos = next(
        image
        for image in images_response.json()["data"]["images"]
        if image["name"] == "veos"
    )
    assert veos["sha256"] == expected


@pytest.mark.asyncio
async def test_cached_checksum_invalidated_by_mtime_change(client, lib_settings):
    image_file, expected = _seed_veos(lib_settings)

    await client.post("/api/library/images/qemu/veos/verify")

    # Rewrite the same content at a later mtime → cache entry stale.
    import os

    stat_before = image_file.stat()
    os.utime(image_file, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000))

    images_response = await client.get("/api/library/images")
    veos = next(
        image
        for image in images_response.json()["data"]["images"]
        if image["name"] == "veos"
    )
    assert veos["sha256"] is None


@pytest.mark.asyncio
async def test_delete_referenced_image_is_rejected(client, lib_settings, audit_events):
    _seed_veos(lib_settings)
    _seed_referencing_lab(lib_settings)

    response = await client.delete("/api/library/images/qemu/veos")

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 409
    assert payload["data"]["references"][0]["lab"] == "arc-lab.json"
    assert (lib_settings.IMAGES_DIR / "qemu" / "veos").exists()
    # Refused, so as far as the trail is concerned it never happened.
    assert _audited(audit_events, "image.delete") == []


@pytest.mark.asyncio
async def test_delete_unreferenced_image_removes_files(client, lib_settings, audit_events):
    _seed_veos(lib_settings)

    response = await client.delete("/api/library/images/qemu/veos")

    assert response.status_code == 200
    assert response.json()["code"] == 200
    assert not (lib_settings.IMAGES_DIR / "qemu" / "veos").exists()
    assert _audited(audit_events, "image.delete") == [
        AuditEvent(
            event="image.delete",
            actor="admin",
            target_type="image",
            target_id="qemu/veos",
            target_name="veos",
            detail={"image_type": "qemu"},
        )
    ]


@pytest.mark.asyncio
async def test_delete_docker_image_is_rejected(client, lib_settings):
    response = await client.delete("/api/library/images/docker/alpine:3.20")

    assert response.status_code == 200
    assert response.json()["code"] == 400
    assert "docker daemon" in response.json()["message"]


@pytest.mark.asyncio
async def test_patch_user_template_edits_in_place(client, lib_settings, audit_events):
    user_dir = lib_settings.USER_TEMPLATES_DIR
    (user_dir / "custom.yml").write_text(
        "type: qemu\nname: Custom\ncpu: 1\nram: 1024\nethernet: 2\n"
        "console_type: telnet\nicon_type: router\ncpulimit: 1\n"
    )

    response = await client.patch(
        "/api/library/templates/qemu/custom",
        json={"ram": 4096, "name": "Custom X"},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ram"] == 4096
    assert data["name"] == "Custom X"
    # Edited in place — no shadow copy.
    assert not (user_dir / "custom.yml").read_text().count("Custom X") == 2
    assert "ram: 4096" in (user_dir / "custom.yml").read_text()
    # #300: the trail carries what the edit changed, before → after.
    (event,) = _audited(audit_events, "template.update")
    assert event.actor == "admin"
    assert event.target_id == "qemu/custom"
    assert event.target_name == "Custom X"
    assert event.detail == {
        "template_type": "qemu",
        "changes": {
            "ram": {"from": 1024, "to": 4096},
            "name": {"from": "Custom", "to": "Custom X"},
        },
    }

    # Saving the very same values again changes nothing — and says nothing.
    audit_events.clear()
    await client.patch("/api/library/templates/qemu/custom", json={"ram": 4096})
    assert _audited(audit_events, "template.update") == []


@pytest.mark.asyncio
async def test_patch_builtin_template_writes_shadow(client, lib_settings, audit_events):
    _seed_veos(lib_settings)  # builtin veos.yml under TEMPLATES_DIR

    response = await client.patch(
        "/api/library/templates/qemu/veos",
        json={"ram": 8192, "image_aliases": ["veos", "arista"]},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ram"] == 8192
    assert data["image_aliases"] == ["veos", "arista"]

    shadow = lib_settings.USER_TEMPLATES_DIR / "veos.yml"
    assert shadow.exists()
    assert "ram: 8192" in shadow.read_text()
    # Builtin file untouched.
    assert "ram: 8192" not in (lib_settings.TEMPLATES_DIR / "qemu" / "veos.yml").read_text()

    (event,) = _audited(audit_events, "template.update")
    assert event.target_id == "qemu/veos"
    assert event.target_name == "vEOS"
    assert event.detail["changes"] == {
        "ram": {"from": 2048, "to": 8192},
        "image_aliases": {"from": ["veos"], "to": ["veos", "arista"]},
    }


@pytest.mark.asyncio
async def test_patch_template_round_trips_runtime_settings(client, lib_settings, audit_events):
    template_path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "appliance.json"
    template_path.parent.mkdir()
    template_path.write_text(json.dumps({
        "name": "Appliance",
        "description": "Original description",
        "ethernet": 2,
        "qemu_nic": "rtl8139",
        "extras": {"qemu_nic": "e1000", "custom_value": "preserve"},
        "capabilities": {"machine": "q35", "hotplug": True, "max_nics": 8},
    }))
    endpoint = "/api/library/templates/qemu/appliance"
    response = await client.patch(endpoint, json={
        "description": "Updated appliance",
        "icon_type": "switch",
        "cpulimit": 0,
        "ethernet": 3,
        "interface_naming": {"explicit": ["management", "uplink", "downlink"]},
        "capabilities": {"max_nics": 12},
        "extras": {"qemu_nic": "virtio-net-pci", "disk_bus": "sata"},
    })

    assert response.json()["code"] == 200
    info = (await client.get("/api/library/templates")).json()["data"]["templates"][0]
    assert info["description"] == "Updated appliance"
    assert info["icon_type"] == "switch"
    assert info["cpulimit"] == 0
    assert info["interface_naming"] == {"explicit": ["management", "uplink", "downlink"]}
    assert info["extras"] == {"disk_bus": "sata", "qemu_nic": "virtio-net-pci"}
    assert "qemu_nic" in {field["key"] for field in info["extras_schema"]}

    service = TemplateService()
    defaults = service.build_node_catalog()["templates"][0]
    assert defaults["capabilities"] == {"machine": "q35", "hotplug": True, "max_nics": 12}
    assert defaults["defaults"]["icon"] == "Switch.png"
    assert defaults["defaults"]["ethernet"] == 3
    assert defaults["defaults"]["cpulimit"] == 0
    assert defaults["defaults"]["extras"]["qemu_nic"] == "virtio-net-pci"
    assert defaults["defaults"]["extras"]["custom_value"] == "preserve"
    (updated,) = _audited(audit_events, "template.update")
    assert updated.detail["changed_engine_options"] == ["disk_bus", "qemu_nic"]
    assert "extras" not in updated.detail["changes"]

    before_invalid = template_path.read_bytes()
    invalid = await client.patch(endpoint, json={"ram": 4096, "capabilities": {"machine": "pc"}})
    assert invalid.json()["code"] == 422
    assert template_path.read_bytes() == before_invalid

    cleared = await client.patch(endpoint, json={
        "description": "",
        "interface_naming": None,
        "extras": {"qemu_nic": None},
    })
    assert cleared.json()["code"] == 200
    on_disk = json.loads(template_path.read_text())
    assert "qemu_nic" not in on_disk
    assert on_disk["extras"] == {"disk_bus": "sata", "custom_value": "preserve"}
    assert sorted(lib_settings.USER_TEMPLATES_DIR.rglob("*.yml")) == []
    assert service.template_extras("qemu", "appliance")["qemu_nic"] == "e1000"
    assert service.interface_naming("qemu", "appliance") == {}


@pytest.mark.asyncio
async def test_patch_template_setup_notes_round_trip_and_clear(client, lib_settings):
    template_path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "appliance.json"
    template_path.parent.mkdir()
    template_path.write_text(json.dumps({
        "name": "Appliance",
        "description": "Original description",
        "ethernet": 2,
        "setup_notes": "Connect em1 to em1.\nConfigure on the control plane.",
    }))
    endpoint = "/api/library/templates/qemu/appliance"

    info = (await client.get("/api/library/templates")).json()["data"]["templates"][0]
    assert info["setup_notes"] == "Connect em1 to em1.\nConfigure on the control plane."

    response = await client.patch(endpoint, json={"setup_notes": "Updated wiring.\nSecond line."})
    assert response.json()["code"] == 200
    assert response.json()["data"]["setup_notes"] == "Updated wiring.\nSecond line."
    info = (await client.get("/api/library/templates")).json()["data"]["templates"][0]
    assert info["setup_notes"] == "Updated wiring.\nSecond line."
    catalog = TemplateService().build_node_catalog()["templates"][0]
    assert catalog["setup_notes"] == "Updated wiring.\nSecond line."

    cleared = await client.patch(endpoint, json={"setup_notes": ""})
    assert cleared.json()["code"] == 200
    info = (await client.get("/api/library/templates")).json()["data"]["templates"][0]
    assert info["setup_notes"] == ""

    too_long = await client.patch(endpoint, json={"setup_notes": "x" * 4001})
    assert too_long.json()["code"] == 422
    info = (await client.get("/api/library/templates")).json()["data"]["templates"][0]
    assert info["setup_notes"] == ""


@pytest.mark.asyncio
async def test_create_template_with_setup_notes(client, lib_settings):
    payload = {
        "type": "qemu",
        "key": "noted-appliance",
        "name": "Noted appliance",
        "setup_notes": "Wire the pair first.\nThen power on.",
    }
    created = (await client.post("/api/library/templates", json=payload)).json()
    assert created["code"] == 200
    assert created["data"]["setup_notes"] == "Wire the pair first.\nThen power on."
    listed = (await client.get("/api/library/templates")).json()["data"]["templates"]
    assert listed[0]["setup_notes"] == "Wire the pair first.\nThen power on."
    path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "noted-appliance.yml"
    assert "Wire the pair first." in path.read_text()


@pytest.mark.asyncio
async def test_patch_qemu_machine_agrees_with_versioned_runtime_args(client, lib_settings):
    _seed_veos(lib_settings)
    builtin = lib_settings.TEMPLATES_DIR / "qemu" / "veos.yml"
    with builtin.open("a") as stream:
        stream.write("capabilities:\n  machine: pc\n  hotplug: false\nqemu_options: -machine type=pc-i440fx-8.2,accel=kvm -cpu host\n")
    endpoint = "/api/library/templates/qemu/veos"

    invalid = await client.patch(endpoint, json={"capabilities": {"machine": "q35"}})
    assert invalid.json()["code"] == 422
    assert "Extra QEMU args" in invalid.json()["message"]
    assert not (lib_settings.USER_TEMPLATES_DIR / "veos.yml").exists()

    valid = await client.patch(endpoint, json={
        "capabilities": {"machine": "q35", "hotplug": True},
        # #698 — a saved -machine must not repeat accel=: the runtime already
        # passes -machine …,accel=<kvm|tcg>. (The seeded builtin above still
        # carries accel=kvm and loads fine; only new saves are refused.)
        "extras": {"qemu_options": "-machine pc-q35-8.2 -cpu host"},
    })
    assert valid.json()["code"] == 200
    template = TemplateService().get_template("qemu", "veos")
    assert template.capabilities["machine"] == "q35"
    assert template.extras["qemu_options"] == "-machine pc-q35-8.2 -cpu host"


@pytest.mark.asyncio
async def test_template_save_rejects_qemu_options_qemu_rejects(client, lib_settings):
    """#698 — a template whose qemu_options QEMU rejects (``-accel=kvm``, or a
    ``-machine`` accel= repeat) gets a clear, template-naming error when
    saved, instead of failing only when a node from it is started."""
    endpoint = "/api/library/templates"

    bad = await client.post(endpoint, json={
        "type": "qemu", "key": "badaccel", "name": "Bad accel",
        "extras": {"qemu_options": "-accel=kvm -cpu host"},
    })
    assert bad.json()["code"] == 422
    assert "badaccel" in bad.json()["message"]
    assert "-accel=kvm" in bad.json()["message"]
    assert not (lib_settings.USER_TEMPLATES_DIR / "qemu" / "badaccel.yml").exists()

    pinned = await client.post(endpoint, json={
        "type": "qemu", "key": "pinnedaccel", "name": "Pinned accel",
        "extras": {"qemu_options": "-machine type=pc,accel=kvm -cpu host"},
    })
    assert pinned.json()["code"] == 422
    assert "accel=" in pinned.json()["message"]
    assert not (lib_settings.USER_TEMPLATES_DIR / "qemu" / "pinnedaccel.yml").exists()

    ok = await client.post(endpoint, json={
        "type": "qemu", "key": "goodpanorama", "name": "Good panorama",
        "extras": {"qemu_options": "-rtc base=utc -cpu host"},
    })
    assert ok.json()["code"] == 200

    # Editing qemu_options to pin accel= is refused the same way, and the
    # saved template is left untouched.
    path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "goodpanorama.yml"
    before = path.read_bytes()
    bad_patch = await client.patch(
        "/api/library/templates/qemu/goodpanorama",
        # type=q35 agrees with the template's default capabilities.machine, so
        # the machine-agreement check passes and the accel= repeat is what
        # gets refused.
        json={"extras": {"qemu_options": "-machine type=q35,accel=kvm -cpu host"}},
    )
    assert bad_patch.json()["code"] == 422
    assert "accel=" in bad_patch.json()["message"]
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_patch_image_wildcard_filters_picker_and_library_until_cleared(client, lib_settings):
    _seed_veos(lib_settings)
    for name in ("EDGE-1", "other-edge-1"):
        image = lib_settings.IMAGES_DIR / "qemu" / name
        image.mkdir()
        (image / "virtioa.qcow2").touch()
    endpoint = "/api/library/templates/qemu/veos"

    for aliases, expected in [(["edge-*"], {"EDGE-1", "veos"}), ([], {"veos"})]:
        saved = await client.patch(endpoint, json={"image_aliases": aliases})
        assert saved.json()["data"]["image_aliases"] == aliases
        listed = (await client.get("/api/library/templates")).json()["data"]["templates"]
        veos = next(template for template in listed if template["key"] == "veos")
        assert {image["name"] for image in veos["images"]} == expected
        assert set(TemplateService().list_images("qemu", "veos")) == expected


@pytest.mark.asyncio
async def test_user_template_inherits_builtin_aliases_until_explicitly_replaced(client, lib_settings):
    _seed_veos(lib_settings)
    shadow = lib_settings.USER_TEMPLATES_DIR / "qemu" / "veos.yml"
    shadow.parent.mkdir()
    shadow.write_text("name: Operator appliance\nram: 4096\n")
    endpoint = "/api/library/templates/qemu/veos"
    service = TemplateService()

    assert set(service.list_images("qemu", "veos")) == {"veos"}
    saved = await client.patch(endpoint, json={"description": "Operator settings"})
    assert saved.json()["data"]["image_aliases"] == ["veos"]
    assert "image_aliases" not in shadow.read_text()

    cleared = await client.patch(endpoint, json={"image_aliases": []})
    assert cleared.json()["data"]["image_aliases"] == []
    assert "image_aliases: []" in shadow.read_text()
    assert service.list_images("qemu", "veos") == {}


@pytest.mark.asyncio
async def test_builtin_edit_leaves_aliases_inherited_when_omitted(client, lib_settings):
    _seed_veos(lib_settings)
    endpoint = "/api/library/templates/qemu/veos"
    saved = await client.patch(endpoint, json={"name": "Operator appliance"})
    assert saved.json()["data"]["image_aliases"] == ["veos"]
    assert "image_aliases" not in (lib_settings.USER_TEMPLATES_DIR / "veos.yml").read_text()
    assert set(TemplateService().list_images("qemu", "veos")) == {"veos"}


@pytest.mark.asyncio
async def test_patch_template_rejects_invalid_fields(client, lib_settings):
    _seed_veos(lib_settings)

    # Pydantic's ge=1 rejects non-positive integers at request-validation
    # level → native FastAPI 422.
    response = await client.patch(
        "/api/library/templates/qemu/veos",
        json={"ram": 0},
    )
    assert response.status_code == 422

    # A well-typed but empty edit is rejected by the service with the
    # body-wrapped 422 shape.
    response = await client.patch("/api/library/templates/qemu/veos", json={})
    assert response.status_code == 200
    assert response.json()["code"] == 422


@pytest.mark.asyncio
async def test_patch_missing_template_returns_404(client, lib_settings):
    response = await client.patch(
        "/api/library/templates/qemu/ghost",
        json={"ram": 2048},
    )

    assert response.status_code == 200
    assert response.json()["code"] == 404


@pytest.mark.asyncio
async def test_create_and_delete_custom_template_without_removing_its_image(
    client, lib_settings, audit_events
):
    image = lib_settings.IMAGES_DIR / "qemu" / "custom-os-1"
    image.mkdir(parents=True)
    disk = image / "virtioa.qcow2"
    disk.touch()
    payload = {
        "type": "qemu",
        "key": "custom.os",
        "name": "Custom appliance",
        "cpu": 2,
        "image_aliases": ["custom-os-*"],
    }
    created = (await client.post("/api/library/templates", json=payload)).json()
    assert created["code"] == 200
    assert created["data"]["source"] == "user"
    assert created["data"]["cpu"] == 2
    assert set(TemplateService().list_images("qemu", "custom.os")) == {"custom-os-1"}
    path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "custom.os.yml"
    before_duplicate = path.read_bytes()
    duplicate = await client.post("/api/library/templates", json={**payload, "name": "Duplicate"})
    assert duplicate.json()["code"] == 409
    assert path.read_bytes() == before_duplicate

    endpoint = "/api/library/templates/qemu/custom.os"
    assert (await client.patch(endpoint, json={"ram": 3072})).json()["code"] == 200
    listed = (await client.get("/api/library/templates")).json()["data"]["templates"]
    assert listed[0]["source"] == "user"
    assert listed[0]["ram"] == 3072
    assert [entry["name"] for entry in listed[0]["images"]] == ["custom-os-1"]

    assert (await client.delete(endpoint)).json()["code"] == 200
    assert not path.exists()
    assert disk.is_file()
    assert (await client.delete(endpoint)).json()["code"] == 404
    assert _audited(audit_events, "template.create")[0].detail["via"] == "form"
    assert _audited(audit_events, "template.delete")[0].target_id == "qemu/custom.os"


@pytest.mark.asyncio
async def test_upload_yaml_reads_type_and_key_and_preserves_custom_settings(
    client, lib_settings, audit_events
):
    yaml_text = (
        "type: qemu\nname: Upload demo\nram: 2048\n"
        "image_aliases: [upload-demo-*]\n"
        "interface_naming: {explicit: [management, uplink]}\n"
        "extras: {disk_bus: sata, appliance_setting: keep-me}\n"
    )
    files = {"file": ("upload-demo.yaml", yaml_text, "application/yaml")}
    response = (await client.post("/api/library/templates/upload", files=files)).json()
    assert response["code"] == 200
    assert response["data"]["id"] == "upload-demo"
    template = TemplateService().get_template("qemu", "upload-demo")
    assert template.extras == {"disk_bus": "sata", "appliance_setting": "keep-me"}
    assert template.interface_naming == {"explicit": ["management", "uplink"]}
    assert template.image_aliases == ["upload-demo-*"]
    assert (lib_settings.USER_TEMPLATES_DIR / "qemu" / "upload-demo.yml").is_file()
    assert (await client.post("/api/library/templates/upload", files=files)).json()["code"] == 409
    assert _audited(audit_events, "template.create")[0].detail["via"] == "yaml"


_GENERIC_MODULE = bytes.fromhex(
    # One page; buffer() and event(kind, port, length) return zero.
    "0061736d01000000 010c026000017f60037f7f7f017f 0303020001 050401010101"
    " 071b03066d656d6f72790200066275666665720000056576656e740001"
    " 0a0b02040041000b040041000b"
)
_GENERIC_PROFILE = {
    "attachment": "virtio-serial",
    "transport": "wasm",
    "receive": "guest",
    "codec": {"kind": "wasm", "abi": 1, "module": "demo.wasm", "ports": ["frames", "control"]},
    "roles": {"ap": {"inputs": ["ssid"], "seed": {
        "renderer": "files", "trigger": "ssid", "files": {"radio.cfg": "radio.in"},
    }}},
}
_BUNDLE_TEMPLATE = (
    "type: qemu\nname: Generic radio\nethernet: 2\nimage_aliases: ['demo-*']\n"
    "extras:\n"
    "  disk_bus: sata\n"
    "  qemu_version: '99.1'\n"
    "  nested_virt: false\n"
    "  uuid: 87654321-1234-4234-8234-123456789abc\n"
    "  firstmac: '02:00:00:00:00:10'\n"
    "  wireless_endpoints:\n"
    "    - {id: radio, profile: 'template:demo@1', role: ap}\n"
)
_BUNDLE_UPLOAD = "/api/library/templates/upload"
_BUNDLE_DELETE = "/api/library/templates/qemu/generic-radio"


def _radio_bundle(*, template=_BUNDLE_TEMPLATE, overrides=None, key="generic-radio"):
    members = {
        f"{key}.yaml": template,
        "wireless_profiles/demo@1.json": json.dumps(_GENERIC_PROFILE),
        "wireless_profiles/demo.wasm": _GENERIC_MODULE,
        "wireless_profiles/radio.in": "network=${ssid}\n",
    }
    for name, data in (overrides or {}).items():
        if data is None:
            members.pop(name)
        else:
            members[name] = data
    archive = BytesIO()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return {"file": ("upload.zip", archive.getvalue(), "application/zip")}


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment", ["virtio-serial", "ethernet"])
async def test_uploaded_zip_discovers_generic_processor_without_registration(
    client, lib_settings, audit_events, attachment,
):
    from app.services import wireless

    if attachment == "ethernet":
        template = _BUNDLE_TEMPLATE.replace("role: ap}", "role: ap, interface_index: 1}")
        profile = {
            **_GENERIC_PROFILE, "attachment": "ethernet",
            "codec": {"kind": "wasm", "abi": 1, "module": "demo.wasm"},
        }
        files = _radio_bundle(template=template, overrides={
            "wireless_profiles/demo@1.json": json.dumps(profile),
        })
    else:
        files = _radio_bundle()
    assert TemplateService().list_templates("qemu") == {}
    response = (await client.post(_BUNDLE_UPLOAD, files=files)).json()
    assert response["code"] == 200, response
    assert response["data"]["id"] == "generic-radio"
    assert response["data"]["source"] == "user"
    assert _audited(audit_events, "template.create")[0].detail["via"] == "zip"
    definition = TemplateService().get_template("qemu", "generic-radio")
    assert definition.extras["disk_bus"] == "sata"
    assert definition.extras["qemu_version"] == "99.1"
    assert definition.extras["nested_virt"] is False
    assert definition.extras["firstmac"] == "02:00:00:00:00:10"
    assert definition.extras["uuid"] == "87654321-1234-4234-8234-123456789abc"

    node = {"type": "qemu", "template": "generic-radio", "image": "demo-1", "ethernet": 2}
    endpoint, = wireless.endpoints(node)
    assert endpoint["codec"]["sha256"] == hashlib.sha256(_GENERIC_MODULE).hexdigest()
    assert endpoint["seed"]["files"] == {"radio.cfg": "network=${ssid}\n"}
    lab = {"id": "sample", "nodes": {"1": node}, "wireless_domains": [
        {"id": "rf", "name": "Radio", "members": [{"node_id": 1, "endpoint": "radio"}]},
    ]}
    member, = wireless.members(lab, 1)
    assert member["_wasm"] == _GENERIC_MODULE
    public, = wireless.available_endpoints(lab)["1"]
    assert (public["id"], public["attachment"], public["transport"]) == ("radio", attachment, "wasm")
    if attachment == "ethernet":
        assert public["interface_index"] == 1
    else:
        assert "interface_index" not in public
    assert {"_wasm", "codec", "seed"}.isdisjoint(public)
    installed = lib_settings.USER_TEMPLATES_DIR / "qemu" / "generic-radio" / "wireless_profiles"
    assert (installed / "demo.wasm").read_bytes() == _GENERIC_MODULE


@pytest.mark.asyncio
async def test_documented_ethernet_bundle_uploads_and_resolves_second_nic(client):
    from app.services import wireless

    stream = BytesIO()
    with ZipFile(stream, "w") as bundle:
        bundle.writestr("sample-radio.yml", """\
type: qemu
name: Sample radio
image_aliases: [sample-radio]
cpu: 1
ram: 1024
ethernet: 2
console_type: telnet
extras:
  wireless_endpoints:
    - id: radio0
      profile: template:sample@1
      role: ap
      interface_index: 1
      frequency: 2437
""")
        bundle.writestr("wireless_profiles/sample@1.json", """{
  "attachment": "ethernet",
  "transport": "ethernet",
  "receive": "fixed",
  "codec": {
    "kind": "ethernet", "format": "sample", "ethertype": 34997,
    "header_length": 14, "frequency": {"source": "endpoint"},
    "check_beacon": true
  },
  "roles": {
    "ap": {"inputs": [], "seed": {"renderer": "none"}},
    "sta": {"inputs": [], "seed": {"renderer": "none"}}
  }
}""")
    files = {"file": ("sample-radio.zip", stream.getvalue(), "application/zip")}
    response = (await client.post(_BUNDLE_UPLOAD, files=files)).json()
    assert response["code"] == 200, response
    node = {"type": "qemu", "template": "sample-radio", "image": "sample-radio", "ethernet": 2}
    radio, = wireless.endpoints(node)
    assert (radio["attachment"], radio["interface_index"], radio["frequency"]) == ("ethernet", 1, 2437)
    assert radio["codec"]["ethertype"] == 0x88B5


@pytest.mark.asyncio
async def test_qemu_zip_upload_can_omit_wireless_profiles(client, lib_settings):
    stream = BytesIO()
    with ZipFile(stream, "w") as bundle:
        bundle.writestr("generic-radio.yml", "type: qemu\nname: Standalone appliance\n")
    files = {"file": ("upload.zip", stream.getvalue(), "application/zip")}
    response = (await client.post(_BUNDLE_UPLOAD, files=files)).json()
    assert response["code"] == 200, response
    assert TemplateService().get_template("qemu", "generic-radio").name == "Standalone appliance"
    assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 200
    assert list((lib_settings.USER_TEMPLATES_DIR / "qemu").iterdir()) == []


@pytest.mark.asyncio
async def test_bundle_upload_validates_and_discovers_assets_used_only_by_an_image_version(client):
    from app.services import wireless

    template = _BUNDLE_TEMPLATE + (
        "wireless_endpoint_versions:\n"
        "  - image_aliases: ['demo-2*']\n"
        "    wireless_endpoints:\n"
        "      - {id: alternate, profile: 'template:alternate@1', role: ap}\n"
    )
    profile = {**_GENERIC_PROFILE, "default_frequency": 2437}
    files = _radio_bundle(template=template, overrides={
        "wireless_profiles/alternate@1.json": json.dumps(profile),
    })
    response = (await client.post(_BUNDLE_UPLOAD, files=files)).json()
    assert response["code"] == 200, response
    node = {"type": "qemu", "template": "generic-radio", "ethernet": 2}

    for image, endpoint_id in [("demo-1", "radio"), ("demo-2-release", "alternate")]:
        endpoint, = wireless.endpoints({**node, "image": image})
        assert endpoint["id"] == endpoint_id
        if endpoint_id == "alternate":
            assert endpoint["frequency"] == 2437


@pytest.mark.asyncio
async def test_template_upload_bounds_stream_before_publishing_or_parsing(client, lib_settings):
    async def content():
        chunk = b"x" * (1024 * 1024)
        for _ in range(5):
            yield chunk
        pytest.fail("The upload consumed more of the request after reaching its size bound.")

    response = await client.post(
        _BUNDLE_UPLOAD,
        headers={"content-type": "multipart/form-data; boundary=template-archive"},
        content=content(),
    )
    assert response.json()["code"] == 413
    assert list(lib_settings.USER_TEMPLATES_DIR.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("template", "overrides", "error"), [
    (_BUNDLE_TEMPLATE, {"wireless_profiles/demo@1.json": None}, "declaration"),
    (_BUNDLE_TEMPLATE, {"wireless_profiles/demo.wasm": None}, "module"),
    (_BUNDLE_TEMPLATE, {"wireless_profiles/demo.wasm": b"invalid module"}, "module"),
    (_BUNDLE_TEMPLATE, {"wireless_profiles/radio.in": None}, "seed resource"),
    (_BUNDLE_TEMPLATE, {"wireless_profiles/unused.cfg": "value=unused\n"}, "unreferenced"),
    (_BUNDLE_TEMPLATE.replace("demo@1", "demo@2"), {}, "version @1"),
    (_BUNDLE_TEMPLATE.replace("role: ap}", "role: ap, interface_index: 0}"), {}, "only valid"),
    (_BUNDLE_TEMPLATE + "    - {id: spare, profile: 'template:demo@1', role: ap}\n", {}, "port"),
    (_BUNDLE_TEMPLATE + (
        "wireless_endpoint_versions:\n"
        "  - image_aliases: ['demo-2*']\n"
        "    wireless_endpoints:\n"
        "      - {id: replacement, profile: 'template:missing@1', role: ap}\n"
    ), {}, "template:missing@1"),
    ("type: docker\nname: Not QEMU\n", {}, "QEMU"),
    (_BUNDLE_TEMPLATE + "  qemu_options: '-debugcon stdio'\n", {}, "qemu_options"),
    (_BUNDLE_TEMPLATE + "  mgmt_access: true\n", {}, "mgmt_access"),
])
async def test_invalid_wireless_bundle_leaves_existing_managed_files_unchanged(
    client, lib_settings, audit_events, template, overrides, error,
):
    user_dir = lib_settings.USER_TEMPLATES_DIR
    qemu = user_dir / "qemu"
    qemu.mkdir()
    existing = qemu / "keep.yml"
    existing.write_bytes(b"type: qemu\nname: Keep\n")
    response = (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle(template=template, overrides=overrides))).json()
    assert response["code"] == 422, response
    assert error.lower() in response["message"].lower(), response
    assert set(qemu.iterdir()) == {existing}
    assert existing.read_bytes() == b"type: qemu\nname: Keep\n"
    assert _audited(audit_events, "template.create") == []


@pytest.mark.asyncio
async def test_bundle_publication_failure_withdraws_resources_and_allows_retry(client, lib_settings, monkeypatch):
    from app.services import image_library_service

    user_dir = lib_settings.USER_TEMPLATES_DIR
    qemu = user_dir / "qemu"
    qemu.mkdir()
    previous = qemu / "untouched.yml"
    previous.write_bytes(b"type: qemu\nname: Untouched\n")
    original_link = image_library_service.os.link

    def unavailable_link(source, target, *args, **kwargs):
        if target == qemu / "generic-radio.yml":
            installed = qemu / "generic-radio" / "wireless_profiles"
            assert (installed / "demo.wasm").read_bytes() == _GENERIC_MODULE
            assert set(TemplateService().list_templates("qemu")) == {"untouched"}
            raise PermissionError("publication write denied")
        return original_link(source, target, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(image_library_service.os, "link", unavailable_link)
        response = (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()

    assert response["code"] == 400, response
    assert set(qemu.iterdir()) == {previous}
    assert previous.read_bytes() == b"type: qemu\nname: Untouched\n"
    assert (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()["code"] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_target", [False, True])
async def test_bundle_temp_cleanup_failure_rolls_back_only_its_yaml(
    client, lib_settings, monkeypatch, replace_target,
):
    from pathlib import Path

    from app.services import image_library_service

    qemu = lib_settings.USER_TEMPLATES_DIR / "qemu"
    target = qemu / "generic-radio.yml"
    original_link = image_library_service.os.link
    original_unlink = Path.unlink
    linked_source = None
    replacement = b"type: qemu\nname: Operator replacement\n"

    def capture_link(source, destination, *args, **kwargs):
        nonlocal linked_source
        original_link(source, destination, *args, **kwargs)
        if destination == target:
            linked_source = source

    def fail_temp_unlink(path, *args, **kwargs):
        nonlocal linked_source
        if path == linked_source:
            linked_source = None
            assert target.stat().st_nlink == 2
            if replace_target:
                original_unlink(target)
                target.write_bytes(replacement)
            raise PermissionError("temporary link could not be removed")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(image_library_service.os, "link", capture_link)
        fault.setattr(Path, "unlink", fail_temp_unlink)
        response = (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()
    assert response["code"] == 400, response
    if replace_target:
        assert set(qemu.iterdir()) == {target}
        assert target.read_bytes() == replacement
        target.unlink()
    assert list(qemu.iterdir()) == []

    retry = (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()
    assert retry["code"] == 200, retry
    assert target.stat().st_nlink == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["radio.json", "radio.yml"])
async def test_bundle_asset_directory_is_not_loaded_as_a_template(client, key):
    files = _radio_bundle(key=key)
    for _ in range(2):
        created = (await client.post(_BUNDLE_UPLOAD, files=files)).json()
        assert created["code"] == 200, created
        assert list(TemplateService().list_templates("qemu")) == [key]
        assert (await client.delete(f"/api/library/templates/qemu/{key}")).json()["code"] == 200
        assert TemplateService().list_templates("qemu") == {}


@pytest.mark.asyncio
async def test_bundle_conflict_preserves_preexisting_attachment_directory(client, lib_settings):
    qemu = lib_settings.USER_TEMPLATES_DIR / "qemu"
    existing = qemu / "generic-radio" / "wireless_profiles" / "demo.wasm"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"operator-managed file")
    response = (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()
    assert response["code"] == 409, response
    assert existing.read_bytes() == b"operator-managed file"
    assert set(qemu.iterdir()) == {existing.parent.parent}


@pytest.mark.asyncio
async def test_delete_bundle_cleans_owned_assets_and_allows_same_key_upload(client, lib_settings):
    files = _radio_bundle()
    for _ in range(2):
        assert (await client.post(_BUNDLE_UPLOAD, files=files)).json()["code"] == 200
        assert (await client.post(_BUNDLE_UPLOAD, files=files)).json()["code"] == 409
        assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 200
        assert list((lib_settings.USER_TEMPLATES_DIR / "qemu").iterdir()) == []


@pytest.mark.asyncio
async def test_delete_bundle_preserves_unowned_assets_and_blocks_referenced_template(client, lib_settings):
    assert (await client.post(_BUNDLE_UPLOAD, files=_radio_bundle())).json()["code"] == 200
    profiles = lib_settings.USER_TEMPLATES_DIR / "qemu" / "generic-radio" / "wireless_profiles"
    extra = profiles / "operator-note.txt"
    extra.write_bytes(b"operator data")
    old_lab = lib_settings.LABS_DIR / "saved.json"
    old_lab.write_text(json.dumps({
        "meta": {"name": "Saved lab"},
        "nodes": {"1": {"id": 1, "name": "Radio", "type": "qemu", "template": "generic-radio"}},
    }))
    assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 409
    assert (profiles / "demo.wasm").read_bytes() == _GENERIC_MODULE

    old_lab.unlink()
    assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 200
    assert list(profiles.iterdir()) == [extra]
    assert extra.read_bytes() == b"operator data"
    assert "generic-radio" not in TemplateService().list_templates("qemu")


@pytest.mark.asyncio
async def test_bundle_delete_hides_staged_assets_and_restores_them_on_failure(client, lib_settings, monkeypatch):
    from pathlib import Path

    profile = {**_GENERIC_PROFILE, "roles": {"ap": {"inputs": ["ssid"], "seed": {
        "renderer": "files", "trigger": "ssid",
        "files": {"radio.json": "radio.json", "reserve.cfg": "reserve.in"},
    }}}}
    seed = b'{"type":"qemu","name":"Seed data","network":"${ssid}"}'
    files = _radio_bundle(overrides={
        "wireless_profiles/demo@1.json": json.dumps(profile),
        "wireless_profiles/radio.in": None,
        "wireless_profiles/radio.json": seed,
        "wireless_profiles/reserve.in": "network=${ssid}\n",
    })
    assert (await client.post(_BUNDLE_UPLOAD, files=files)).json()["code"] == 200
    qemu = lib_settings.USER_TEMPLATES_DIR / "qemu"
    profiles = qemu / "generic-radio" / "wireless_profiles"
    template_yaml = (qemu / "generic-radio.yml").read_bytes()
    original_rename = Path.rename

    def unavailable_asset(path, target):
        if path == profiles / "reserve.in":
            assert not (profiles / "radio.json").exists()
            assert TemplateService().list_templates("qemu") == {}
            raise PermissionError("resource is busy")
        return original_rename(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "rename", unavailable_asset)
        response = (await client.delete(_BUNDLE_DELETE)).json()
    assert response["code"] == 400, response
    assert (qemu / "generic-radio.yml").read_bytes() == template_yaml
    assert (profiles / "demo.wasm").read_bytes() == _GENERIC_MODULE
    assert (profiles / "radio.json").read_bytes() == seed
    assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 200
    assert list(qemu.iterdir()) == []
    assert (await client.post(_BUNDLE_UPLOAD, files=files)).json()["code"] == 200


@pytest.mark.asyncio
async def test_delete_single_yaml_does_not_clean_operator_managed_directory(client, lib_settings):
    qemu = lib_settings.USER_TEMPLATES_DIR / "qemu"
    manual = qemu / "generic-radio" / "wireless_profiles" / "operator-note.txt"
    manual.parent.mkdir(parents=True)
    manual.write_bytes(b"operator data")
    files = {"file": ("generic-radio.yml", b"type: qemu\nname: Manually managed\n")}
    assert (await client.post(_BUNDLE_UPLOAD, files=files)).json()["code"] == 200
    assert (await client.delete(_BUNDLE_DELETE)).json()["code"] == 200
    assert manual.read_bytes() == b"operator data"


@pytest.mark.parametrize(
    ("filename", "yaml_text"),
    [
        ("../outside.yml", "type: qemu"),
        ("wrong.txt", "type: qemu"),
        ("bad.yml", "type: ["),
        ("array.yml", "- type: qemu"),
        ("missing-type.yml", "name: No type"),
        ("bad-console.yml", "type: iol\nconsole_type: vnc"),
        ("bad-interfaces.yml", "type: qemu\ninterface_naming: {format: no-placeholder}"),
        ("recursive.yml", "type: qemu\nextras: &self {loop: *self}"),
        ("large.yml", "#" * (256 * 1024 + 1)),
    ],
)
@pytest.mark.asyncio
async def test_rejects_invalid_template_upload_without_writing_files(
    client, lib_settings, filename, yaml_text
):
    response = await client.post(
        "/api/library/templates/upload",
        files={"file": (filename, yaml_text, "application/yaml")},
    )
    assert response.json()["code"] == 422
    assert list(lib_settings.USER_TEMPLATES_DIR.rglob("*.yml")) == []


@pytest.mark.asyncio
async def test_create_and_upload_do_not_replace_shipped_templates(client, lib_settings):
    _seed_veos(lib_settings)
    endpoint = "/api/library/templates"
    form = {"type": "qemu", "key": "veos", "name": "Replacement"}
    files = {"file": ("veos.yml", "type: qemu\nname: Replacement\n")}
    assert (await client.post(endpoint, json=form)).json()["code"] == 409
    assert (await client.post(f"{endpoint}/upload", files=files)).json()["code"] == 409
    assert list(lib_settings.USER_TEMPLATES_DIR.rglob("*.yml")) == []
    assert TemplateService().get_template("qemu", "veos").name == "vEOS"


@pytest.mark.asyncio
async def test_delete_blocks_a_referenced_custom_template_without_requiring_an_image(
    client, lib_settings, audit_events
):
    path = lib_settings.USER_TEMPLATES_DIR / "custom.yml"
    path.write_text("type: qemu\nname: Custom\n")
    nested = lib_settings.LABS_DIR / "nested"
    nested.mkdir()
    (nested / "saved.json").write_text(json.dumps({
        "meta": {"name": "Saved lab"},
        "nodes": {"1": {"id": 1, "name": "Edge", "type": "qemu", "template": "custom"}},
    }))
    response = (await client.delete("/api/library/templates/qemu/custom")).json()
    assert response["code"] == 409
    assert response["data"]["references"][0]["lab_path"] == "/nested/saved.json"
    assert path.exists()
    assert _audited(audit_events, "template.delete") == []


@pytest.mark.asyncio
async def test_remove_override_reveals_builtin_and_blocks_deleting_shipped_template(
    client, lib_settings, audit_events
):
    _seed_veos(lib_settings)
    path = lib_settings.USER_TEMPLATES_DIR / "qemu" / "veos.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"name": "Operator settings", "ram": 4096}))
    endpoint = "/api/library/templates/qemu/veos"

    inventory = (await client.get("/api/library/templates")).json()["data"]["templates"]
    assert next(row for row in inventory if row["key"] == "veos")["source"] == "override"
    removed = (await client.delete(endpoint)).json()
    assert removed["code"] == 200
    assert removed["data"]["reverted"] is True
    assert not path.exists()
    assert (await client.delete(endpoint)).json()["code"] == 409
    inventory = (await client.get("/api/library/templates")).json()["data"]["templates"]
    veos = next(row for row in inventory if row["key"] == "veos")
    assert veos["source"] == "builtin"
    assert veos["name"] == "vEOS"
    assert _audited(audit_events, "template.delete")[0].detail["reverted_override"] is True


def test_symlinked_and_plain_named_qemu_media_keep_an_image_available(tmp_path, monkeypatch):
    from app.services.image_library_service import ImageLibraryService
    from app.services.template_service import TemplateService

    images_dir = tmp_path / "images"
    real_dir = tmp_path / "external"
    real_dir.mkdir(parents=True)
    real_disk = real_dir / "disk.qcow2"
    real_disk.write_bytes(b"QFI\xfb" + b"\x00" * 64)

    linked_dir = images_dir / "qemu" / "linked"
    linked_dir.mkdir(parents=True)
    (linked_dir / "cdrom.iso").symlink_to(real_disk)

    plain_dir = images_dir / "qemu" / "plain"
    plain_dir.mkdir(parents=True)
    (plain_dir / "a.qcow2").write_bytes(b"QFI\xfb" + b"\x00" * 64)

    empty_dir = images_dir / "qemu" / "empty"
    empty_dir.mkdir(parents=True)
    (empty_dir / "notes.txt").write_bytes(b"no media")

    svc = TemplateService()
    monkeypatch.setattr(svc, "images_dir", images_dir)
    assert svc._image_info(linked_dir, template_type="qemu") is not None
    assert svc._image_info(plain_dir, template_type="qemu") is not None
    assert svc._image_info(empty_dir, template_type="qemu") is None

    lib_svc = ImageLibraryService()
    monkeypatch.setattr(lib_svc, "images_dir", images_dir)
    scanned = {item["name"]: item for item in lib_svc._scan_filesystem_images()}
    assert scanned["linked"]["state"] == "available"
    assert scanned["plain"]["state"] == "available"
    assert scanned["empty"]["state"] == "missing"
