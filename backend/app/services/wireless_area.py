from __future__ import annotations

import math
import re
from collections.abc import Iterator

from app.services import secret_vault, wireless

_WIDTH_PREFIX = re.compile(r"^\s*([+-]?[0-9]+)")
_IDENTITY_FIELDS = {"node_id", "endpoint", "auto", "psk_saved"}


def _areas(domains: list[dict]) -> dict[int, dict[str, int]]:
    if not isinstance(domains, list):
        raise ValueError("wireless_domains must be a list.")
    areas = {}
    for index, domain in enumerate(domains):
        if not isinstance(domain, dict):
            raise ValueError("Each wireless domain must be an object.")
        if "area" in domain:
            areas[index] = wireless._validate_area(domain["area"])
    return areas


def _card_width(node: dict) -> float:
    name = node.get("name") or ""
    # Browser string length counts UTF-16 code units.
    units = len(name) + sum(ord(character) > 0xFFFF for character in name)
    hostname = min(max(units * 5.5 + 44, 152), 220)
    width = _WIDTH_PREFIX.match(str(node.get("width") or ""))
    saved = float(width[1]) if width else 0
    return max(saved + 48, hostname) if math.isfinite(saved) else hostname


def _contains(area: dict[str, int], left: int, top: int, half_width: float) -> bool:
    return (
        area["left"] - left <= half_width < area["left"] + area["width"] - left
        and area["top"] - top <= 29 < area["top"] + area["height"] - top
    )


def _members_by_node(domains: list[dict], node_ids: set[int]) -> dict[int, list[tuple[int, dict]]]:
    by_node: dict[int, list[tuple[int, dict]]] = {}
    for index, domain in enumerate(domains):
        for member in wireless._domain_members(domain):
            node_id, _ = wireless._member_identity(member)
            if node_id in node_ids:
                by_node.setdefault(node_id, []).append((index, member))
    return by_node


def _candidates(
    lab: dict, domains: list[dict], areas: dict[int, dict[str, int]], moved: set[int] | None,
) -> Iterator[tuple[int, dict, list[int], list[tuple[int, dict]]]]:
    if not areas or (moved is not None and not moved):
        return
    previous = lab.get("wireless_domains") or []
    nodes = lab.get("nodes") or {}
    changed: list[dict[str, int]] = []
    if moved is None:
        before_areas = {
            previous[index]["id"]: area for index, area in _areas(previous).items()
        }
        for index, area in areas.items():
            domain_id = domains[index].get("id")
            if not isinstance(domain_id, str):
                raise ValueError("Wireless domain id must be a valid identifier.")
            before = before_areas.pop(domain_id, None)
            if area != before:
                changed.append(area)
                if before is not None:
                    changed.append(before)
        changed.extend(before_areas.values())
        if not changed:
            return

    hits_by_node: dict[int, list[int]] = {}
    keys = nodes if moved is None else (str(node_id) for node_id in moved)
    for key in keys:
        node = nodes.get(key)
        if not isinstance(node, dict):
            continue
        left, top = node.get("left", 0), node.get("top", 0)
        if not wireless._is_int(left) or not wireless._is_int(top):
            continue
        half_width = _card_width(node) / 2
        if changed and not any(_contains(area, left, top, half_width) for area in changed):
            continue
        hits_by_node[int(key)] = [
            index for index, area in areas.items() if _contains(area, left, top, half_width)
        ]
    if not hits_by_node:
        return

    node_ids = set(hits_by_node)
    submitted = _members_by_node(domains, node_ids)
    stored = _members_by_node(previous, node_ids) if moved is None else {}
    for node_id, targets in sorted(hits_by_node.items()):
        assigned = submitted.get(node_id, [])
        if moved is None:
            original = stored.get(node_id, [])
            if len(original) != len(assigned) or any(
                domains[index].get("id") != previous[old_index].get("id")
                or member.keys() != old_member.keys()
                or any(type(value) is not type(old_member[key]) or value != old_member[key]
                       for key, value in member.items())
                for (index, member), (old_index, old_member) in zip(assigned, original)
            ):
                continue
        if not targets and not any(index in areas and member.get("auto") for index, member in assigned):
            continue
        if len(assigned) == 1 and targets == [assigned[0][0]]:
            continue
        yield node_id, nodes[str(node_id)], targets, assigned


def area_candidate_node_ids(lab: dict, domains: list[dict], *, moved: set[int] | None) -> set[int]:
    areas = _areas(domains)
    return {
        node_id
        for node_id, _, targets, assigned in _candidates(lab, domains, areas, moved)
        if len(targets) <= 1 and (not assigned or (
            len(assigned) == 1 and assigned[0][0] in areas and assigned[0][1].get("auto") is True
        ))
    }


def reconcile_areas(
    lab: dict, domains: list[dict], *, moved: set[int] | None, blocked: set[int],
) -> tuple[list[dict], list[dict]]:
    areas = _areas(domains)
    notices: dict[int, str] = {}
    changes: dict[int, tuple[int | None, int | None, dict]] = {}
    wired: dict[tuple[int, int], str] | None = None
    lab_id = str(lab.get("id") or "").strip()
    for node_id, node, targets, assigned in _candidates(lab, domains, areas, moved):
        if len(assigned) > 1:
            notices[node_id] = "This node has multiple wireless radios. Assign each radio manually."
            continue
        source, member = assigned[0] if assigned else (None, {})
        if assigned and (source not in areas or member.get("auto") is not True):
            notices[node_id] = "This radio is assigned manually. Use the wireless area editor to change its domain."
            continue
        try:
            endpoints = wireless._template_endpoints(node, include_hidden=True)
        except ValueError as exc:
            notices[node_id] = f"{exc} Check the node's wireless template before assigning it."
            continue
        if not endpoints and not member:
            continue
        if len(endpoints) > 1:
            notices[node_id] = "This node has multiple wireless radios. Assign each radio manually."
            continue
        if not endpoints or (member and member["endpoint"] != endpoints[0]["id"]):
            notices[node_id] = "The assigned wireless endpoint is unavailable. Check the node template and assignment."
            continue
        if len(targets) > 1:
            notices[node_id] = "Wireless areas overlap here. Choose a domain for this radio manually."
            continue
        if node_id in blocked:
            notices[node_id] = "This node is running or starting. Stop it before changing its wireless area membership."
            continue

        endpoint = endpoints[0]
        key = node_id, endpoint["id"]
        if wired is None:
            wired = wireless._wired_interfaces(lab)
        try:
            wireless._check_member_interface(key, node, endpoint, wired)
        except ValueError as exc:
            notices[node_id] = f"{exc} Free this interface or choose another radio."
            continue
        trigger, _ = wireless._seed_inputs(endpoint)
        if trigger or member.keys() - _IDENTITY_FIELDS:
            notices[node_id] = "This radio needs configuration. Configure its wireless inputs and assign it manually."
            continue
        if member:
            try:
                saved = member.get("psk_saved") or (lab_id and wireless.has_psk(lab_id, *key))
            except (secret_vault.SecretVaultError, OSError):
                notices[node_id] = "The saved wireless passphrase could not be checked. Check the secret vault before changing membership."
                continue
            if saved:
                notices[node_id] = "This radio has a saved wireless passphrase. Change its membership manually."
                continue
        target = targets[0] if targets else None
        changes[node_id] = (source, target, member or {"node_id": node_id, "endpoint": key[1], "auto": True})

    _exclude_incompatible_hosts(lab, lab_id, domains, changes, notices)
    rewrites: dict[int, list[dict]] = {}
    if moved is None:
        removed = {domain.get("id") for domain in lab.get("wireless_domains") or [] if "area" in domain}
        for index, domain in enumerate(domains):
            domain_id = domain.get("id")
            if index in areas or not isinstance(domain_id, str) or domain_id not in removed:
                continue
            members = wireless._domain_members(domain)
            for member in members:
                wireless._member_identity(member)
            if any("auto" in member for member in members):
                rewrites[index] = [{key: value for key, value in member.items() if key != "auto"}
                                   for member in members]
    for source, target, member in changes.values():
        if source is not None:
            if source not in rewrites:
                rewrites[source] = wireless._domain_members(domains[source]).copy()
            rewrites[source].remove(member)
        if target is not None:
            if target not in rewrites:
                rewrites[target] = wireless._domain_members(domains[target]).copy()
            rewrites[target].append(member)
    candidate = [dict(domain, members=rewrites[index]) if index in rewrites else domain
                 for index, domain in enumerate(domains)] if rewrites else domains
    return candidate, [{"node_id": node_id, "reason": reason} for node_id, reason in sorted(notices.items())]


def _exclude_incompatible_hosts(
    lab: dict, lab_id: str, domains: list[dict], changes: dict[int, tuple[int | None, int | None, dict]],
    notices: dict[int, str],
) -> None:
    arrivals: dict[int, list[int]] = {}
    for node_id, (_, target, _) in changes.items():
        if target is not None:
            arrivals.setdefault(target, []).append(node_id)
    if not arrivals:
        return
    nodes = lab["nodes"]
    hosts: dict[int, str | None] = {}

    def host(node_id: int) -> str | None:
        if node_id not in hosts:
            hosts[node_id] = wireless._member_host(lab_id, node_id, nodes[str(node_id)])
        return hosts[node_id]

    for incoming in arrivals.values():
        for node_id in incoming:
            if host(node_id) == "__auto__":
                notices[node_id] = "This node uses automatic placement. Choose a compute host before assigning its radio."
                del changes[node_id]

    # A refused transfer keeps its source membership and can prevent another arrival there.
    while True:
        rejected = set()
        for target, incoming in arrivals.items():
            remaining = [node_id for node_id in incoming if node_id in changes]
            if not remaining:
                continue
            existing_hosts = {
                host(node_id)
                for member in wireless._domain_members(domains[target])
                if (node_id := member["node_id"]) not in changes and isinstance(nodes.get(str(node_id)), dict)
            }
            if existing_hosts:
                rejected.update(node_id for node_id in remaining if existing_hosts != {host(node_id)})
            elif len({host(node_id) for node_id in remaining}) > 1:
                rejected.update(remaining)
        if not rejected:
            return
        for node_id in rejected:
            notices[node_id] = "A wireless domain cannot span multiple compute hosts. Use an area on the same compute host."
            del changes[node_id]
