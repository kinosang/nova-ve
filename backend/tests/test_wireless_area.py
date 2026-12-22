from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.services import wireless
from app.services.wireless_area import area_candidate_node_ids, reconcile_areas


AREA = {"left": 76, "top": 29, "width": 100, "height": 100}
RADIO = {"id": "radio0", "attachment": "ethernet", "interface_index": 0, "inputs": [], "seed": {"renderer": "none"}}
AUTO = {"node_id": 1, "endpoint": "radio0", "auto": True}


def _node(node_id=1, **fields):
    return {"id": node_id, "name": "Radio", "template": "radio", "left": 0, "top": 0, "ethernet": 1, **fields}


def _domain(domain_id="area", *, area=AREA, members=()):
    domain = {"id": domain_id, "name": domain_id, "members": list(members)}
    if area is not None:
        domain["area"] = area.copy() if isinstance(area, dict) else area
    return domain


def _lab(*nodes, domains=(), links=()):
    return {"id": "test-area", "nodes": {str(node["id"]): node for node in nodes},
            "wireless_domains": list(domains), "links": list(links)}


@pytest.fixture
def radios(monkeypatch):
    resolve = Mock(return_value=[RADIO])
    monkeypatch.setattr(wireless, "_template_endpoints", resolve)
    monkeypatch.setattr(wireless, "_member_host", Mock(return_value="local"))
    monkeypatch.setattr(wireless, "has_psk", Mock(return_value=False))
    return resolve


@pytest.mark.parametrize("area", [None, [], {"left": 0, "top": 0, "width": 1},
                                   {**AREA, "left": True}, {**AREA, "left": "0"},
                                   {**AREA, "top": 1.5}, {**AREA, "height": 0},
                                   {**AREA, "width": -1}, {**AREA, "extra": 1}])
def test_malformed_area_is_rejected_before_spatial_matching(area, radios):
    lab = _lab(_node())
    domains = [_domain()]
    domains[0]["area"] = area
    with pytest.raises(ValueError, match="Wireless area"):
        reconcile_areas(lab, domains, moved=None, blocked=set())
    with pytest.raises(ValueError, match="Wireless area"):
        wireless.validate_domains(lab, domains)
    radios.assert_not_called()


@pytest.mark.parametrize("auto", [False, 1, None, "true"])
def test_invalid_auto_marker_cannot_be_erased_by_area_removal(auto, radios):
    lab = _lab(_node(), domains=[_domain(members=[AUTO])])
    proposed = [_domain(area=None, members=[{**AUTO, "auto": auto}])]
    with pytest.raises(ValueError, match="auto"):
        reconcile_areas(lab, proposed, moved=None, blocked=set())
    with pytest.raises(ValueError, match="auto"):
        wireless.validate_domains(lab, proposed)
    radios.assert_not_called()


def test_validated_geometry_survives_sanitization_without_affecting_boot(radios):
    member = {"node_id": 1, "endpoint": "radio0", "psk_saved": True}
    old_domain = _domain(area=None, members=[member])
    area = {"left": -100, "top": -12, "width": 10, "height": 20}
    proposed = [_domain(area=area, members=[{**member, "auto": True}])]
    lab = _lab(_node(), domains=[old_domain])
    validated = wireless.validate_domains(lab, proposed)
    lab["wireless_domains"] = validated
    assert wireless.sanitize_domains(validated)[0] == {
        "id": "area", "name": "area", "mode": "fixed", "meters_per_unit": 0.1,
        "area": area, "members": [{**member, "auto": True}],
    }
    assert wireless.membership_changed_nodes([old_domain], validated) == set()
    resolved, = wireless.members(lab, 1)
    assert not {"area", "auto"} & resolved.keys()


@pytest.mark.parametrize(("node_fields", "matches"), [
    ({}, True), ({"left": 99, "top": 99}, True),
    ({"left": 100}, False), ({"top": 100}, False), ({"left": -1}, False),
    ({"top": -1}, False), ({"left": -48, "width": "200px"}, True),
    ({"left": -34, "name": "x" * 34}, True),
    ({"left": -34, "name": "😀" * 17}, True),
])
def test_created_area_uses_card_center_and_half_open_edges(node_fields, matches, radios):
    lab = _lab(_node(**node_fields))
    domains = [_domain()]
    candidate, notices = reconcile_areas(lab, domains, moved=None, blocked=set())
    assert candidate[0]["members"] == ([AUTO] if matches else [])
    assert notices == []
    assert domains[0]["members"] == []
    if not matches:
        radios.assert_not_called()


def test_layout_changes_only_moved_nodes_and_preserves_input_documents(radios):
    domains = [_domain(members=[AUTO]), _domain("next", area={**AREA, "left": 250})]
    lab = _lab(_node(left=200), _node(2, left=200), _node(3), domains=domains)
    before = deepcopy(lab)
    assert area_candidate_node_ids(lab, domains, moved={1, 3}) == {1, 3}
    radios.assert_not_called()
    candidate, notices = reconcile_areas(lab, domains, moved={1, 3}, blocked=set())
    assert candidate[0]["members"] == [{**AUTO, "node_id": 3}]
    assert candidate[1]["members"] == [AUTO]
    assert notices == []
    assert lab == before


def test_auto_member_leaves_after_move_outside_all_areas(radios):
    domains = [_domain(members=[AUTO])]
    lab = _lab(_node(left=-1), domains=domains)
    candidate, notices = reconcile_areas(lab, domains, moved={1}, blocked=set())
    assert candidate[0]["members"] == []
    assert notices == []


def test_manual_membership_and_explicit_unassignment_survive_resize(radios):
    manual = {"node_id": 2, "endpoint": "radio0"}
    original = [_domain(members=[AUTO]), _domain("manual", area=None, members=[manual])]
    proposed = [_domain(area={**AREA, "width": 150}), original[1]]
    lab = _lab(_node(), _node(2), domains=original)
    candidate, _ = reconcile_areas(lab, proposed, moved=None, blocked=set())
    assert candidate == proposed
    assert area_candidate_node_ids(lab, proposed, moved=None) == set()
    radios.assert_not_called()


def test_moving_area_reconciles_nodes_in_old_and_new_bounds_only(radios):
    original = [_domain(members=[AUTO]), _domain("unchanged", area={**AREA, "left": 450})]
    proposed = [_domain(area={**AREA, "left": 250}, members=[AUTO]), original[1]]
    lab = _lab(_node(), _node(2, left=200), _node(3, left=400), domains=original)
    candidate, notices = reconcile_areas(lab, proposed, moved=None, blocked=set())
    assert candidate[0]["members"] == [{**AUTO, "node_id": 2}]
    assert candidate[1]["members"] == []
    assert notices == []


def test_removing_area_keeps_members_and_only_removes_auto_markers(radios):
    with_saved_key = {**AUTO, "security": "wpa2", "psk_saved": True}
    domains = [_domain(members=[with_saved_key])]
    lab = _lab(_node(), domains=domains)
    proposed = [_domain(area=None, members=[with_saved_key])]
    candidate, notices = reconcile_areas(lab, proposed, moved=None, blocked={1})
    assert candidate == [_domain(area=None, members=[{"node_id": 1, "endpoint": "radio0", "security": "wpa2", "psk_saved": True}])]
    assert wireless.membership_changed_nodes(domains, candidate) == set()
    assert notices == []
    assert proposed[0]["members"] == [with_saved_key]
    radios.assert_not_called()


@pytest.mark.parametrize("remove_domain", [False, True])
def test_removing_an_overlap_enrolls_the_unassigned_radio_in_the_remaining_area(radios, remove_domain):
    lab = _lab(_node(), domains=[_domain(), _domain("second")])
    remaining = [_domain()] if remove_domain else [_domain(), _domain("second", area=None)]
    candidate, notices = reconcile_areas(lab, remaining, moved=None, blocked=set())
    assert candidate[0]["members"] == [AUTO]
    assert notices == []
    assert area_candidate_node_ids(lab, remaining, moved=None) == {1}


def test_wrong_member_fields_are_not_hidden_by_automation(radios):
    domains = [_domain(members=[AUTO])]
    lab = _lab(_node(), domains=domains)
    malformed = {**AUTO, "psk_saved": "true"}
    proposed = [_domain(area={**AREA, "left": 80}, members=[malformed])]
    candidate, _ = reconcile_areas(lab, proposed, moved=None, blocked=set())
    with pytest.raises(ValueError, match="psk_saved"):
        wireless.validate_domains(lab, candidate)


@pytest.mark.parametrize("cause", ["overlap", "running", "multiple", "wired link", "configure", "saved wireless passphrase"])
def test_conflicting_nodes_keep_existing_auto_membership(cause, radios, monkeypatch):
    original = [_domain(members=[AUTO])]
    domains = original + [_domain("next", area={**AREA, "left": 250})]
    node = _node(left=200)
    blocked = set()
    links = []
    if cause == "overlap":
        domains.append(_domain("overlap", area={**AREA, "left": 250}))
    elif cause == "running":
        blocked.add(1)
    elif cause == "multiple":
        radios.return_value = [RADIO, {**RADIO, "id": "radio1", "interface_index": 1}]
        node["ethernet"] = 2
    elif cause == "wired link":
        links.append({"id": "wire", "from": {"node_id": 1}, "to": {"network_id": 1}})
    elif cause == "configure":
        radios.return_value = [{**RADIO, "inputs": ["ssid", "channel"],
                                "seed": {"renderer": "files", "trigger": "ssid", "required_inputs": ["ssid", "channel"]}}]
    else:
        monkeypatch.setattr(wireless, "has_psk", Mock(return_value=True))
    lab = _lab(node, domains=domains, links=links)
    candidate, notices = reconcile_areas(lab, domains, moved={1}, blocked=blocked)
    assert candidate[0]["members"] == [AUTO]
    assert all(not domain["members"] for domain in candidate[1:])
    notice, = notices
    assert notice["node_id"] == 1
    assert cause in notice["reason"].lower()


def test_cross_host_match_leaves_layout_membership_untouched(radios, monkeypatch):
    existing = {"node_id": 2, "endpoint": "radio0"}
    domains = [_domain(members=[existing])]
    lab = _lab(_node(), _node(2), domains=domains)
    monkeypatch.setattr(wireless, "_member_host", Mock(side_effect=["remote", "local"]))
    candidate, notices = reconcile_areas(lab, domains, moved={1}, blocked=set())
    assert candidate[0]["members"] == [existing]
    notice, = notices
    assert notice["node_id"] == 1
    assert "compute host" in notice["reason"]


def test_batch_transfers_use_final_compute_hosts(radios, monkeypatch):
    other_member = {**AUTO, "node_id": 2}
    domains = [_domain(members=[AUTO]), _domain("other", area={**AREA, "left": 250}, members=[other_member])]
    lab = _lab(_node(left=200), _node(2), domains=domains)
    monkeypatch.setattr(wireless, "_member_host", Mock(side_effect=lambda _lab, node_id, _node: f"host-{node_id}"))
    candidate, notices = reconcile_areas(lab, domains, moved={1, 2}, blocked=set())
    assert candidate[0]["members"] == [other_member]
    assert candidate[1]["members"] == [AUTO]
    assert notices == []


def test_refused_transfer_keeps_source_host_for_other_arrivals(radios, monkeypatch):
    other_member = {**AUTO, "node_id": 2}
    existing = {"node_id": 3, "endpoint": "radio0"}
    domains = [
        _domain(members=[AUTO]),
        _domain("next", area={**AREA, "left": 250}, members=[other_member]),
        _domain("last", area={**AREA, "left": 450}, members=[existing]),
    ]
    lab = _lab(_node(left=200), _node(2, left=400), _node(3, left=400), domains=domains)
    monkeypatch.setattr(wireless, "_member_host", Mock(side_effect=lambda _lab, node_id, _node: f"host-{node_id}"))
    candidate, notices = reconcile_areas(lab, domains, moved={1, 2}, blocked=set())
    assert candidate == domains
    assert [notice["node_id"] for notice in notices] == [1, 2]
    assert all("compute host" in notice["reason"] for notice in notices)


def test_legacy_domains_and_unchanged_geometry_skip_endpoint_loading(radios):
    legacy = [_domain(area=None, members=[{"node_id": 1, "endpoint": "radio0"}])]
    lab = _lab(_node(), domains=legacy)
    assert reconcile_areas(lab, legacy, moved={1}, blocked=set()) == (legacy, [])
    domains = [_domain()]
    lab["wireless_domains"] = domains
    renamed = [{**domains[0], "name": "New name", "meters_per_unit": 0.25}]
    assert reconcile_areas(lab, renamed, moved=None, blocked=set()) == (renamed, [])
    radios.assert_not_called()
