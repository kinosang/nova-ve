# SPDX-License-Identifier: Apache-2.0

"""Wireless launch identity shared by the controller and compute agent."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.services.cluster import artifacts
from app.services.cluster.protocol import ClusterError

PROTOCOL = "nova-v1"
_FIELDS = (
    "node_id", "domain_id", "mode", "meters_per_unit", "endpoint", "profile", "profile_digest",
    "role", "attachment", "transport", "receive", "interface_index", "endpoint_index", "frequency",
    "ssid", "channel", "security",
)


def intent(members: list[dict[str, Any]], host_id: str) -> dict[str, str]:
    entries = sorted(members, key=lambda member: (member["domain_id"], member["endpoint"]))
    encoded = json.dumps(
        [[member.get(field) for field in _FIELDS] for member in entries],
        separators=(",", ":"),
    ).encode()
    return {"protocol": PROTOCOL, "host_id": host_id, "digest": hashlib.sha256(encoded).hexdigest()}


def members_for_start(lab: dict[str, Any], node_id: int) -> list[dict[str, Any]]:
    from app.services import wireless

    try:
        return wireless.members(lab, node_id)
    except ValueError as exc:
        raise ClusterError("wireless_profile_mismatch", f"Cannot resolve wireless memberships: {exc}") from exc


def artifact_manifest(
    lab: dict[str, Any], node_id: int, members: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    from app.services import wireless_profiles
    from app.services.template_service import TemplateError, TemplateService

    endpoints: dict[int, set[str]] = {}
    for domain in lab["wireless_domains"]:
        for member in domain["members"]:
            endpoints.setdefault(member["node_id"], set()).add(member["endpoint"])

    expected = {member["endpoint"]: member["profile_digest"] for member in members}
    files: set[tuple[str, str]] = set()
    module_digests: dict[tuple[str, str], str] = {}
    service = TemplateService()
    try:
        for member_node_id, selected in endpoints.items():
            node = lab["nodes"][str(member_node_id)]
            image = node.get("image")
            template = service.get_template("qemu", node["template"])
            declarations = {ep["id"]: ep for ep in template.wireless_endpoints_for_image(image)}
            source = template._wireless_source
            if source is not None and source[0] == service.user_templates_dir:
                template_root, path = source
                files.add(("templates", path.relative_to(template_root).as_posix()))
            for endpoint in selected:
                if endpoint not in declarations:
                    raise ValueError("A selected endpoint is no longer declared.")
                declaration = declarations[endpoint]
                reference, role = declaration["profile"], declaration["role"]
                directory = service.wireless_profile_directory(template, image, reference)
                names: set[str] = set()
                rules = wireless_profiles.resolve(reference, role, directory, resources=names)
                if member_node_id == node_id and expected[endpoint] != rules["profile_digest"]:
                    raise ValueError("A selected wireless profile changed during start preparation.")
                if directory is None:
                    continue
                managed_root, parts = directory
                if managed_root == service.images_dir:
                    root = "images"
                elif managed_root == service.user_templates_dir:
                    root = "templates"
                else:
                    continue
                files.update((root, Path(*parts, name).as_posix()) for name in names)
                if rules["transport"] == "wasm":
                    codec = rules["codec"]
                    file = (root, Path(*parts, codec["module"]).as_posix())
                    digest = module_digests.setdefault(file, codec["sha256"])
                    if digest != codec["sha256"]:
                        raise ValueError("A shared wireless module changed while resolving profiles.")
        entries = artifacts.manifest(sorted(files), immutable=True)
    except (ValueError, OSError, TemplateError) as exc:
        raise ClusterError("wireless_profile_mismatch", "Cannot prepare the selected wireless artifacts.") from exc
    for entry in entries:
        digest = module_digests.get((entry["root"], entry["path"]))
        if digest is not None and entry["sha256"] != digest:
            raise ClusterError("wireless_profile_mismatch", "A selected wireless module changed during preparation.")
    return entries


def capability_refusal(caps: dict[str, Any], *, ath9k: bool = False) -> dict[str, str] | None:
    if caps.get("wireless") is not True:
        return {"reason": "wireless_unavailable",
                "message": "wireless simulation is not supported on this host."}
    if caps.get("wireless_protocol") != PROTOCOL:
        return {"reason": "wireless_protocol_unsupported",
                "message": "the compute agent must be upgraded to support this wireless protocol."}
    if ath9k and caps.get("wireless_ath9k") is not True:
        return {"reason": "wireless_ath9k_unavailable",
                "message": "the dedicated ath9k wireless QEMU is not available on this host."}
    return None


def needs_ath9k(members: list[dict[str, Any]]) -> bool:
    return any(member["attachment"] == "vwifi-ath9k" for member in members)


def domains_for_node(lab: dict[str, Any], node_id: int) -> list[dict[str, Any]]:
    domains = lab.get("wireless_domains")
    if not isinstance(domains, list):
        return []
    return [
        domain for domain in domains
        if isinstance(domain, dict) and isinstance(domain.get("members"), list) and any(
            isinstance(member, dict) and member.get("node_id") == node_id
            for member in domain["members"]
        )
    ]


def assert_same_host(lab: dict[str, Any], domains: list[dict[str, Any]], host_id: str) -> None:
    nodes = lab.get("nodes") or {}
    for domain in domains:
        for member in domain.get("members") or []:
            if not isinstance(member, dict):
                continue
            node_id = member.get("node_id")
            node = nodes.get(str(node_id)) or {}
            assigned = node.get("assigned_host_id") or node.get("placement_host_id")
            if assigned and assigned != host_id:
                raise ClusterError(
                    "wireless_cross_host",
                    f"Wireless member node {node_id} belongs to host {assigned!r}, not {host_id!r}.",
                )


def without_secrets(lab: dict[str, Any]) -> dict[str, Any]:
    domains = lab.get("wireless_domains")
    if not isinstance(domains, list) or not any(
        isinstance(member, dict) and ("psk" in member or "clear_psk" in member)
        for domain in domains if isinstance(domain, dict) and isinstance(domain.get("members"), list)
        for member in domain["members"]
    ):
        return lab
    from app.services import wireless

    return {**lab, "wireless_domains": wireless.sanitize_domains(domains)}
