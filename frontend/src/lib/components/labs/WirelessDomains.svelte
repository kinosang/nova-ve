<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';
  import {
    AlertTriangle,
    CheckCircle2,
    MousePointerClick,
    Pencil,
    Plus,
    Radio,
    RefreshCw,
    Trash2,
    Wifi,
    WifiOff,
    X,
  } from 'lucide-svelte';
  import { getWireless, putWireless, WirelessApiError } from '$lib/services/labApi';
  import { labState } from '$lib/stores/labState';
  import type {
    WirelessDomain,
    WirelessDomainMember,
    WirelessEndpoint,
    WirelessEndpointStatus,
    WirelessMode,
    WirelessSecurity,
  } from '$lib/types';

  export let labId: string;
  export let readOnly = false;
  export let readOnlyReason = 'The canvas is locked. Unlock it to change wireless domains.';
  export let focusNodeId: number | null = null;
  export let focusEndpointId: string | null = null;
  export let nowSec: () => number = () => Date.now() / 1000;
  export let pollIntervalMs = 5000;
  export let tickIntervalMs = 5000;
  export let onClose: () => void = () => {};
  export let onSelectNodes: (nodeIds: number[]) => void = () => {};
  export let onReloadLab: (() => Promise<void>) | null = null;

  const dispatch = createEventDispatcher<{ close: void }>();

  const STALE_SAMPLE_SECONDS = 60;
  const SSID_MAX_BYTES = 32;
  const CONTROL_CHARS_RE = /[\x00-\x1f\x7f]/;
  const WPA2_PSK_RE = /^[\x20-\x7e]{8,63}$/;

  const inputClass =
    'w-full rounded-lg border border-gray-700 bg-gray-950 px-2.5 py-1.5 text-xs text-gray-100 placeholder:text-gray-500 focus:border-blue-500 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50';
  const labelClass = 'mb-1 block text-[10px] font-medium uppercase tracking-[0.06em] text-gray-400';
  const buttonClass =
    'inline-flex items-center gap-1.5 rounded-lg border border-gray-700 bg-gray-950/80 px-2.5 py-1.5 text-xs text-gray-200 transition hover:border-blue-500/60 hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:cursor-not-allowed disabled:opacity-40';
  const primaryButtonClass =
    'inline-flex items-center gap-1.5 rounded-lg border border-blue-500/50 bg-blue-500/20 px-3 py-1.5 text-xs font-medium text-[color:var(--fg-on-accent-soft)] transition hover:bg-blue-500/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:cursor-not-allowed disabled:opacity-40';

  type ViewMode = 'browse' | 'create';
  type MemberFormMode =
    | { kind: 'add'; domainId: string; baseRevision: number | null }
    | { kind: 'edit'; domainId: string; nodeId: number; endpoint: string; baseRevision: number | null };

  interface DomainSettingsDraft {
    baseRevision: number | null;
    baseline: { name: string; mode: WirelessMode; scale: number };
    name: string;
    mode: WirelessMode;
    scale: number | null;
    dirty: boolean;
  }

  let destroyed = false;
  let polling = false;
  let pollTimer: ReturnType<typeof setInterval> | undefined;
  let clockTimer: ReturnType<typeof setInterval> | undefined;
  let currentTimeSec = nowSec();
  let activeLabId = labId;

  let viewMode: ViewMode = 'browse';
  let memberFormMode: MemberFormMode | null = null;
  let confirmDeleteDomainId: string | null = null;
  let saving = false;
  let refreshing = false;

  let permissionDenied = false;
  let permissionMessage = '';
  let actionError = '';
  let conflictError: { message: string; serverRevision: number | null } | null = null;

  // Create domain form state
  let createName = '';
  let createMode: WirelessMode = 'fixed';
  let createScale: number | null = 0.1;
  let createBaseRevision: number | null = null;

  // Per-domain settings drafts keyed by domain id
  let settingsDrafts: Record<string, DomainSettingsDraft> = {};

  // Add/edit member form state
  let memberChoice = '';
  let memberSsid = '';
  let memberChannel: number | null = null;
  let memberSecurity: '' | WirelessSecurity = '';
  let memberPsk = '';
  let memberClearPsk = false;
  let memberPskSaved = false;

  let lastFocusRequestKey = '';

  $: if (labId !== activeLabId) {
    activeLabId = labId;
    viewMode = 'browse';
    memberFormMode = null;
    confirmDeleteDomainId = null;
    saving = false;
    refreshing = false;
    permissionDenied = false;
    permissionMessage = '';
    actionError = '';
    conflictError = null;
    createBaseRevision = null;
    settingsDrafts = {};
  }

  $: domains = $labState.wirelessDomains;
  $: availableMap = $labState.wirelessAvailable;
  $: statusMap = $labState.wirelessStatus;
  $: nodesMap = $labState.nodes;
  $: wirelessRevision = $labState.wirelessRevision ?? $labState.revision;
  $: wirelessTargetRevision = $labState.wirelessSyncTargetRevision;
  $: labIdentity = $labState.meta?.id ?? null;

  $: if (statusMap) {
    currentTimeSec = nowSec();
  }

  $: selectedDomainId = $labState.selectedWirelessDomainId ?? domains[0]?.id ?? null;
  $: selectedDomain = domains.find((d) => d.id === selectedDomainId) ?? null;

  $: activeSettingsDraft = selectedDomain ? settingsDrafts[selectedDomain.id] ?? null : null;
  $: draftName = activeSettingsDraft ? activeSettingsDraft.name : (selectedDomain?.name ?? '');
  $: draftMode = activeSettingsDraft ? activeSettingsDraft.mode : (selectedDomain?.mode ?? 'fixed');
  $: draftScale = activeSettingsDraft
    ? activeSettingsDraft.scale
    : (selectedDomain?.meters_per_unit ?? 0.1);
  $: domainSettingsDirty = Boolean(activeSettingsDraft?.dirty);

  $: hasAnySettingsDirty = Object.values(settingsDrafts).some((draft) => draft.dirty);
  $: hasDirtyDraft = viewMode === 'create' || memberFormMode !== null || hasAnySettingsDirty;

  $: effectiveReadOnly = readOnly || permissionDenied;
  $: mutationsDisabled = effectiveReadOnly || saving;

  $: totalAvailableEndpoints = Object.values(availableMap).reduce(
    (sum, list) => sum + (Array.isArray(list) ? list.length : 0),
    0
  );

  $: assignedMemberKeys = new Set(
    domains.flatMap((domain) =>
      domain.members.map((member) => `${member.node_id}:${member.endpoint}`)
    )
  );

  $: assignedEthernetByNode = (() => {
    const map = new Map<number, Set<number>>();
    for (const domain of domains) {
      for (const member of domain.members) {
        const ep = findEndpoint(availableMap, member.node_id, member.endpoint);
        if (ep && typeof ep.interface_index === 'number') {
          let set = map.get(member.node_id);
          if (!set) {
            set = new Set();
            map.set(member.node_id, set);
          }
          set.add(ep.interface_index);
        }
      }
    }
    return map;
  })();

  $: unassignedOptions = (() => {
    const options: Array<{ value: string; label: string; nodeId: number; endpoint: WirelessEndpoint }> = [];
    const nodeIds = Object.keys(availableMap).sort((a, b) => Number(a) - Number(b));
    for (const rawNodeId of nodeIds) {
      const nodeId = Number(rawNodeId);
      const endpoints = availableMap[rawNodeId] ?? [];
      const nodeName = nodesMap[rawNodeId]?.name || `Node ${nodeId}`;
      const usedIfaces = assignedEthernetByNode.get(nodeId);
      for (const ep of endpoints) {
        const key = `${nodeId}:${ep.id}`;
        if (assignedMemberKeys.has(key)) continue;
        if (typeof ep.interface_index === 'number' && usedIfaces?.has(ep.interface_index)) continue;
        const nicPart = typeof ep.interface_index === 'number' ? `, NIC ${ep.interface_index}` : '';
        const freqPart = typeof ep.frequency === 'number' ? `, ${ep.frequency} MHz` : '';
        options.push({
          value: key,
          nodeId,
          endpoint: ep,
          label: `${nodeName} · ${ep.id} (${ep.transport}${nicPart}${freqPart})`,
        });
      }
    }
    return options;
  })();

  $: activeMemberEndpoint = (() => {
    if (!memberFormMode) return null;
    if (memberFormMode.kind === 'edit') {
      return findEndpoint(availableMap, memberFormMode.nodeId, memberFormMode.endpoint);
    }
    const separator = memberChoice.indexOf(':');
    if (separator <= 0) return null;
    return findEndpoint(availableMap, Number(memberChoice.slice(0, separator)), memberChoice.slice(separator + 1));
  })();
  $: memberInputs = activeMemberEndpoint?.inputs ?? [];
  $: memberRequiredInputs = activeMemberEndpoint?.required_inputs ?? [];
  $: memberTrigger = activeMemberEndpoint?.seed_trigger;
  $: memberSeedRequested = memberTrigger === 'ssid' && Boolean(memberSsid);
  $: memberNeedsPsk = memberSeedRequested && memberSecurity === 'wpa2' &&
    memberRequiredInputs.includes('psk') &&
    (!memberPskSaved || memberClearPsk);

  $: memberDomainMissing =
    memberFormMode !== null && !domains.some((d) => d.id === memberFormMode?.domainId);

  $: remoteConflictRevision = (() => {
    if (wirelessRevision === null) return null;
    if (viewMode === 'create' && createBaseRevision !== null && wirelessRevision !== createBaseRevision) {
      return wirelessRevision;
    }
    if (
      memberFormMode !== null &&
      memberFormMode.baseRevision !== null &&
      wirelessRevision !== memberFormMode.baseRevision
    ) {
      return wirelessRevision;
    }
    if (
      selectedDomain &&
      activeSettingsDraft?.dirty &&
      activeSettingsDraft.baseRevision !== null &&
      wirelessRevision !== activeSettingsDraft.baseRevision
    ) {
      return wirelessRevision;
    }
    for (const draft of Object.values(settingsDrafts)) {
      if (draft.dirty && draft.baseRevision !== null && wirelessRevision !== draft.baseRevision) {
        return wirelessRevision;
      }
    }
    return null;
  })();

  $: if (confirmDeleteDomainId && confirmDeleteDomainId !== selectedDomain?.id) {
    confirmDeleteDomainId = null;
  }

  $: {
    const reqKey = focusNodeId === null ? '' : `${focusNodeId}:${focusEndpointId ?? ''}`;
    if (reqKey && reqKey !== lastFocusRequestKey) {
      lastFocusRequestKey = reqKey;
      const matched = domains.find((domain) =>
        domain.members.some(
          (member) =>
            member.node_id === focusNodeId &&
            (focusEndpointId ? member.endpoint === focusEndpointId : true)
        )
      );
      if (matched) {
        labState.setSelectedWirelessDomainId(matched.id);
      }
    } else if (!reqKey) {
      lastFocusRequestKey = '';
    }
  }

  $: pendingDistanceNodes = (() => {
    if (!selectedDomain || selectedDomain.mode !== 'distance') return [];
    const pending = new Set($labState.pendingLayoutNodeIds);
    return selectedDomain.members
      .filter((member) => pending.has(member.node_id))
      .map((member) => nodesMap[String(member.node_id)]?.name || `Node ${member.node_id}`);
  })();

  function isSameLabContext(expectedLabId: string, expectedIdentity: string | null): boolean {
    if (destroyed || labId !== expectedLabId) return false;
    const storeState = $labState;
    if (storeState.labId && storeState.labId !== expectedLabId) return false;
    if (expectedIdentity && storeState.meta?.id && storeState.meta.id !== expectedIdentity) {
      return false;
    }
    return true;
  }

  function updateSelectedDomainDraft(patch: {
    name?: string;
    mode?: WirelessMode;
    scale?: number | null;
  }) {
    if (!selectedDomain) return;
    const domain = selectedDomain;
    const existing = settingsDrafts[domain.id] ?? {
      baseRevision: wirelessRevision,
      baseline: {
        name: domain.name,
        mode: domain.mode,
        scale: domain.meters_per_unit,
      },
      name: domain.name,
      mode: domain.mode,
      scale: domain.meters_per_unit,
      dirty: false,
    };
    const next: DomainSettingsDraft = {
      ...existing,
      ...patch,
      dirty: false,
    };
    next.dirty =
      next.name !== next.baseline.name ||
      next.mode !== next.baseline.mode ||
      (next.mode === 'distance' && next.scale !== next.baseline.scale);
    if (!next.dirty) {
      const { [domain.id]: _removed, ...rest } = settingsDrafts;
      settingsDrafts = rest;
    } else {
      settingsDrafts = { ...settingsDrafts, [domain.id]: next };
    }
  }

  function findEndpoint(available: Record<string, WirelessEndpoint[]>, nodeId: number, endpointId: string): WirelessEndpoint | null {
    return available[String(nodeId)]?.find((ep) => ep.id === endpointId) ?? null;
  }

  function isNodeRunning(nodeId: number): boolean {
    const node = nodesMap[String(nodeId)];
    if (!node) return false;
    return node.status === 2 || node.transientStatus === 'starting';
  }

  function nodeDisplayName(nodeId: number): string {
    return nodesMap[String(nodeId)]?.name || `Node ${nodeId}`;
  }

  function slugifyDomainId(name: string): string {
    const base = name
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, '-')
      .replace(/^[^a-z0-9]+|[-_.]+$/g, '')
      .slice(0, 56);
    const candidate = base || 'domain';
    const existing = new Set(domains.map((d) => d.id));
    if (!existing.has(candidate)) return candidate;
    let index = 2;
    while (existing.has(`${candidate}-${index}`)) {
      index += 1;
    }
    return `${candidate}-${index}`;
  }

  function selectDomain(domainId: string) {
    labState.setSelectedWirelessDomainId(domainId);
    memberFormMode = null;
    confirmDeleteDomainId = null;
    actionError = '';
  }

  function handleListKeyDown(event: KeyboardEvent) {
    if (domains.length === 0) return;
    const currentIndex = Math.max(
      0,
      domains.findIndex((d) => d.id === selectedDomainId)
    );
    let nextIndex = -1;
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') {
      nextIndex = Math.min(domains.length - 1, currentIndex + 1);
    } else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') {
      nextIndex = Math.max(0, currentIndex - 1);
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = domains.length - 1;
    }
    if (nextIndex >= 0) {
      event.preventDefault();
      const target = domains[nextIndex];
      selectDomain(target.id);
      const el = document.querySelector<HTMLElement>(
        `[data-testid="wireless-domain-option-${target.id}"]`
      );
      el?.focus();
    }
  }

  function openCreateDomain() {
    if (mutationsDisabled) return;
    actionError = '';
    conflictError = null;
    createName = '';
    createMode = 'fixed';
    createScale = 0.1;
    createBaseRevision = wirelessRevision;
    viewMode = 'create';
    memberFormMode = null;
    confirmDeleteDomainId = null;
  }

  function cancelCreateDomain() {
    viewMode = 'browse';
    createBaseRevision = null;
    actionError = '';
  }

  function resetMemberEndpointFields() {
    memberSsid = '';
    memberChannel = null;
    memberSecurity = '';
    memberPsk = '';
    memberClearPsk = false;
    memberPskSaved = false;
    actionError = '';
  }

  function openAddMember() {
    if (mutationsDisabled || !selectedDomain || unassignedOptions.length === 0) return;
    actionError = '';
    conflictError = null;
    const preferred =
      focusNodeId !== null
        ? unassignedOptions.find(
            (opt) =>
              opt.nodeId === focusNodeId &&
              (focusEndpointId ? opt.endpoint.id === focusEndpointId : true)
          )
        : undefined;
    memberChoice = (preferred ?? unassignedOptions[0])?.value ?? '';
    resetMemberEndpointFields();
    memberFormMode = {
      kind: 'add',
      domainId: selectedDomain.id,
      baseRevision: wirelessRevision,
    };
  }

  function openEditMember(member: WirelessDomainMember) {
    if (mutationsDisabled || !selectedDomain || isNodeRunning(member.node_id)) return;
    actionError = '';
    conflictError = null;
    memberChoice = `${member.node_id}:${member.endpoint}`;
    memberSsid = member.ssid ?? '';
    memberChannel = typeof member.channel === 'number' ? member.channel : null;
    memberSecurity = member.security ?? '';
    memberPsk = '';
    memberClearPsk = false;
    memberPskSaved = Boolean(member.psk_saved);
    memberFormMode = {
      kind: 'edit',
      domainId: selectedDomain.id,
      nodeId: member.node_id,
      endpoint: member.endpoint,
      baseRevision: wirelessRevision,
    };
  }

  function cancelMemberForm() {
    memberFormMode = null;
    actionError = '';
    if (memberDomainMissing) {
      conflictError = null;
    }
  }

  function parsePositiveFinite(value: number | null | string): number | null {
    if (value === null || value === '') return null;
    const num = typeof value === 'number' ? value : Number(value);
    if (!Number.isFinite(num) || num <= 0) return null;
    return num;
  }

  function parseChannelValue(value: number | null | string): number | null | 'invalid' {
    if (value === null || value === undefined || value === '') return null;
    const num = typeof value === 'number' ? value : Number(String(value).trim());
    if (!Number.isInteger(num) || num < 1 || num > 233) return 'invalid';
    return num;
  }

  function buildMemberFromForm(nodeId: number, endpoint: string): WirelessDomainMember | string {
    const ep = findEndpoint(availableMap, nodeId, endpoint);
    if (!ep) return 'This radio endpoint is no longer available. Choose another endpoint or reload latest.';
    const { inputs, seed_trigger: trigger, required_inputs: required } = ep;
    const member: WirelessDomainMember = { node_id: nodeId, endpoint };

    if (inputs.includes('ssid') && memberSsid) {
      if (CONTROL_CHARS_RE.test(memberSsid)) {
        return 'Wireless SSID cannot contain control characters.';
      }
      if (new TextEncoder().encode(memberSsid).length > SSID_MAX_BYTES) {
        return `Wireless SSID must be at most ${SSID_MAX_BYTES} bytes.`;
      }
      member.ssid = memberSsid;
    }

    if (inputs.includes('channel')) {
      const parsedChannel = parseChannelValue(memberChannel);
      if (parsedChannel === 'invalid') {
        return 'Channel must be a whole number between 1 and 233.';
      }
      if (parsedChannel !== null) member.channel = parsedChannel;
    }

    if (inputs.includes('security') && memberSecurity) member.security = memberSecurity;

    const seedRequested = trigger === 'ssid' && Boolean(member.ssid);
    if (seedRequested) {
      if (required.includes('channel') && member.channel === undefined) return 'This profile requires a channel (1–233).';
      if (required.includes('security') && !member.security) {
        return 'This profile requires an explicit security mode (Open or WPA2-PSK).';
      }
      if (required.includes('psk') && member.security !== 'wpa2') {
        return 'This profile requires WPA2-PSK security.';
      }
    }

    if (inputs.includes('psk')) {
      if (member.security === 'wpa2' && memberPsk) {
        if (!WPA2_PSK_RE.test(memberPsk) || memberPsk !== memberPsk.trim()) {
          return 'WPA2 passphrase must be 8–63 printable ASCII characters without leading or trailing whitespace.';
        }
        member.psk = memberPsk;
      } else if (
        seedRequested && member.security === 'wpa2' && required.includes('psk') &&
        (memberClearPsk || !memberPskSaved)
      ) {
        return 'WPA2-PSK requires a passphrase (8–63 printable ASCII characters).';
      } else if (memberClearPsk) {
        member.clear_psk = true;
      } else if (memberPskSaved && member.security !== 'open') {
        member.psk_saved = true;
      }
    } else if (memberPskSaved) {
      member.psk_saved = true;
    }

    return member;
  }

  async function persistDomains(
    nextDomains: WirelessDomain[],
    expectedRevision: number | null,
    options: { selectId?: string; onSuccess?: () => void } = {}
  ) {
    const requestLabId = labId;
    const requestLabIdentity = labIdentity;
    saving = true;
    actionError = '';
    conflictError = null;
    try {
      const snapshot = await putWireless(requestLabId, nextDomains, {
        ifMatch: expectedRevision,
        labIdentity: requestLabIdentity,
      });
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      labState.setWirelessSnapshot(snapshot, { markSyncTarget: true });
      if (options.selectId) {
        labState.setSelectedWirelessDomainId(options.selectId);
      }
      options.onSuccess?.();
    } catch (err) {
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      if (err instanceof WirelessApiError) {
        if (err.statusCode === 412) {
          conflictError = {
            message: err.message,
            serverRevision: err.serverRevision,
          };
          return;
        }
        if (err.statusCode === 403) {
          if (err.reason === 'session_required') {
            actionError = err.message;
          } else {
            permissionDenied = true;
            permissionMessage = err.message;
          }
          return;
        }
        actionError = err.message;
        return;
      }
      actionError = err instanceof Error ? err.message : 'Unable to save wireless domains.';
    } finally {
      if (isSameLabContext(requestLabId, requestLabIdentity)) {
        saving = false;
      }
    }
  }

  async function submitCreateDomain() {
    if (mutationsDisabled) return;
    const trimmedName = createName.trim();
    if (!trimmedName) {
      actionError = 'Domain name is required.';
      return;
    }
    const parsedScale = createMode === 'distance' ? parsePositiveFinite(createScale) : 0.1;
    if (parsedScale === null) {
      actionError = 'Meters per unit must be a positive number.';
      return;
    }
    const newDomain: WirelessDomain = {
      id: slugifyDomainId(trimmedName),
      name: trimmedName,
      mode: createMode,
      meters_per_unit: parsedScale,
      members: [],
    };
    await persistDomains([...domains, newDomain], createBaseRevision ?? wirelessRevision, {
      selectId: newDomain.id,
      onSuccess: () => {
        viewMode = 'browse';
        createBaseRevision = null;
      },
    });
  }

  async function saveDomainSettings() {
    if (mutationsDisabled || !selectedDomain) return;
    const targetDomainId = selectedDomain.id;
    const draft = settingsDrafts[targetDomainId];
    const targetName = (draft ? draft.name : selectedDomain.name).trim();
    const targetMode = draft ? draft.mode : selectedDomain.mode;
    const rawScale = draft ? draft.scale : selectedDomain.meters_per_unit;
    if (!targetName) {
      actionError = 'Domain name is required.';
      return;
    }
    const parsedScale =
      targetMode === 'distance' ? parsePositiveFinite(rawScale) : selectedDomain.meters_per_unit;
    if (parsedScale === null) {
      actionError = 'Meters per unit must be a positive number.';
      return;
    }
    const nextDomains = domains.map((domain) =>
      domain.id === targetDomainId
        ? {
            ...domain,
            name: targetName,
            mode: targetMode,
            meters_per_unit: parsedScale,
          }
        : domain
    );
    await persistDomains(nextDomains, draft?.baseRevision ?? wirelessRevision, {
      onSuccess: () => {
        const { [targetDomainId]: _cleared, ...rest } = settingsDrafts;
        settingsDrafts = rest;
      },
    });
  }

  function discardDomainSettings() {
    if (!selectedDomain) return;
    const { [selectedDomain.id]: _cleared, ...rest } = settingsDrafts;
    settingsDrafts = rest;
    actionError = '';
    if (remoteConflictRevision === null && !memberDomainMissing) {
      conflictError = null;
    }
  }

  async function submitMemberForm() {
    if (mutationsDisabled || !memberFormMode) return;
    const targetDomain = domains.find((d) => d.id === memberFormMode?.domainId);
    if (!targetDomain) {
      actionError = 'The domain you were editing no longer exists. Reload latest to continue.';
      return;
    }

    let nodeId: number;
    let endpoint: string;
    if (memberFormMode.kind === 'add') {
      const separator = memberChoice.indexOf(':');
      if (separator <= 0) {
        actionError = 'Choose a radio endpoint to add.';
        return;
      }
      nodeId = Number(memberChoice.slice(0, separator));
      endpoint = memberChoice.slice(separator + 1);
    } else {
      nodeId = memberFormMode.nodeId;
      endpoint = memberFormMode.endpoint;
    }

    const built = buildMemberFromForm(nodeId, endpoint);
    if (typeof built === 'string') {
      actionError = built;
      return;
    }

    const activeForm = memberFormMode;
    const nextDomains = domains.map((domain) => {
      if (domain.id !== targetDomain.id) return domain;
      if (activeForm.kind === 'add') {
        return { ...domain, members: [...domain.members, built] };
      }
      return {
        ...domain,
        members: domain.members.map((member) => {
          if (member.node_id !== nodeId || member.endpoint !== endpoint) return member;
          return member.auto &&
            built.ssid === member.ssid && built.channel === member.channel &&
            built.security === member.security && !built.psk && !built.clear_psk
            ? { ...built, auto: true }
            : built;
        }),
      };
    });

    await persistDomains(nextDomains, activeForm.baseRevision ?? wirelessRevision, {
      selectId: targetDomain.id,
      onSuccess: () => {
        memberFormMode = null;
      },
    });
  }

  async function removeMember(member: WirelessDomainMember) {
    if (mutationsDisabled || !selectedDomain || isNodeRunning(member.node_id)) return;
    const targetDomainId = selectedDomain.id;
    const nextDomains = domains.map((domain) =>
      domain.id === targetDomainId
        ? {
            ...domain,
            members: domain.members.filter(
              (entry) => !(entry.node_id === member.node_id && entry.endpoint === member.endpoint)
            ),
          }
        : domain
    );
    await persistDomains(nextDomains, wirelessRevision);
  }

  async function deleteSelectedDomain() {
    if (mutationsDisabled || !selectedDomain || selectedDomain.members.length > 0) return;
    if (confirmDeleteDomainId !== selectedDomain.id) return;
    const deletedId = selectedDomain.id;
    const nextDomains = domains.filter((domain) => domain.id !== deletedId);
    await persistDomains(nextDomains, wirelessRevision, {
      onSuccess: () => {
        confirmDeleteDomainId = null;
        const { [deletedId]: _cleared, ...rest } = settingsDrafts;
        settingsDrafts = rest;
      },
    });
  }

  async function refreshStatusOnly() {
    if (refreshing || saving || !labId) return;
    const requestLabId = labId;
    const requestLabIdentity = labIdentity;
    refreshing = true;
    actionError = '';
    try {
      const snapshot = await getWireless(requestLabId);
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      currentTimeSec = nowSec();
      if (hasDirtyDraft) {
        labState.setWirelessObservation(snapshot.status, snapshot.available);
        if (typeof snapshot.revision === 'number') {
          labState.setWirelessSnapshot({ revision: snapshot.revision });
        }
      } else {
        labState.setWirelessSnapshot(snapshot);
      }
    } catch (err) {
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      if (err instanceof WirelessApiError && err.statusCode === 403 && err.reason !== 'session_required') {
        permissionDenied = true;
        permissionMessage = err.message;
        return;
      }
      actionError = err instanceof Error ? err.message : 'Unable to refresh wireless status.';
    } finally {
      if (isSameLabContext(requestLabId, requestLabIdentity)) {
        refreshing = false;
      }
    }
  }

  async function reloadLatest() {
    const requestLabId = labId;
    const requestLabIdentity = labIdentity;
    refreshing = true;
    actionError = '';
    try {
      const preservedId = selectedDomainId;
      if (onReloadLab) {
        await onReloadLab();
      } else {
        const snapshot = await getWireless(requestLabId);
        if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
        labState.setWirelessSnapshot(snapshot);
      }
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      currentTimeSec = nowSec();
      if (preservedId && $labState.wirelessDomains.some((d) => d.id === preservedId)) {
        labState.setSelectedWirelessDomainId(preservedId);
      }
      conflictError = null;
      viewMode = 'browse';
      createBaseRevision = null;
      memberFormMode = null;
      confirmDeleteDomainId = null;
      settingsDrafts = {};
    } catch (err) {
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      actionError = err instanceof Error ? err.message : 'Unable to reload wireless domains.';
    } finally {
      if (isSameLabContext(requestLabId, requestLabIdentity)) {
        refreshing = false;
      }
    }
  }

  async function pollWirelessStatus() {
    if (
      destroyed ||
      polling ||
      saving ||
      refreshing ||
      !labId ||
      (typeof document !== 'undefined' && document.visibilityState === 'hidden')
    ) {
      return;
    }
    const requestLabId = labId;
    const requestLabIdentity = labIdentity;
    polling = true;
    try {
      const snapshot = await getWireless(requestLabId);
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      currentTimeSec = nowSec();
      if (hasDirtyDraft) {
        labState.setWirelessObservation(snapshot.status, snapshot.available);
        if (typeof snapshot.revision === 'number') {
          labState.setWirelessSnapshot({ revision: snapshot.revision });
        }
      } else {
        labState.setWirelessSnapshot(snapshot);
      }
    } catch (err) {
      if (!isSameLabContext(requestLabId, requestLabIdentity)) return;
      if (err instanceof WirelessApiError && err.statusCode === 403 && err.reason !== 'session_required') {
        permissionDenied = true;
        permissionMessage = err.message;
      }
    } finally {
      polling = false;
    }
  }

  onMount(() => {
    if (pollIntervalMs > 0) {
      pollTimer = setInterval(() => {
        void pollWirelessStatus();
      }, pollIntervalMs);
    }
    if (tickIntervalMs > 0) {
      clockTimer = setInterval(() => {
        currentTimeSec = nowSec();
      }, tickIntervalMs);
    }
  });

  onDestroy(() => {
    destroyed = true;
    if (pollTimer !== undefined) clearInterval(pollTimer);
    if (clockTimer !== undefined) clearInterval(clockTimer);
  });

  function formatFrameTime(epochSeconds: number, nowSeconds: number): string {
    const delta = Math.max(0, Math.round(nowSeconds - epochSeconds));
    if (delta < 5) return 'just now';
    if (delta < 60) return `${delta}s ago`;
    const mins = Math.round(delta / 60);
    if (mins < 60) return `${mins}m ago`;
    return new Date(epochSeconds * 1000).toLocaleTimeString([], {
      hour: '2-digit',
      minute: '2-digit',
    });
  }

  function isSampleStale(status: WirelessEndpointStatus, nowSeconds: number): boolean {
    return (
      typeof status.last_frame_at === 'number' &&
      nowSeconds - status.last_frame_at > STALE_SAMPLE_SECONDS
    );
  }

  interface DescribedStatus {
    tone: 'error' | 'disconnected' | 'ready' | 'active' | 'stale' | 'unknown';
    label: string;
    signalLine: string | null;
    metaLine: string | null;
    unsyncedLine: string | null;
  }

  function describeStatus(
    status: WirelessEndpointStatus | undefined,
    expectedSyncRev: number | null,
    nowSeconds: number
  ): DescribedStatus {
    if (!status) {
      return {
        tone: 'unknown',
        label: 'Unknown',
        signalLine: null,
        metaLine: 'No runtime status reported yet.',
        unsyncedLine: null,
      };
    }

    const unsyncedLine =
      typeof status.revision === 'number' &&
      typeof expectedSyncRev === 'number' &&
      status.revision < expectedSyncRev
        ? `Unsynced (applied rev ${status.revision}, expected rev ${expectedSyncRev})`
        : null;

    if (status.error) {
      return {
        tone: 'error',
        label: 'Sync error',
        signalLine: status.error,
        metaLine:
          typeof status.revision === 'number'
            ? `Applied rev ${status.revision}`
            : null,
        unsyncedLine,
      };
    }

    if (!status.transport) {
      return {
        tone: 'disconnected',
        label: 'Disconnected',
        signalLine: null,
        metaLine: 'Radio transport offline.',
        unsyncedLine,
      };
    }

    if (!status.frames) {
      return {
        tone: 'ready',
        label: 'Transport ready',
        signalLine: null,
        metaLine: '0 frames · waiting for traffic',
        unsyncedLine,
      };
    }

    const stale = isSampleStale(status, nowSeconds);
    const isGuest = status.signal_source === 'guest';
    const guestAssociated = isGuest && status.associated === true;

    let label = 'Frames received';
    if (stale) {
      label = 'Stale sample';
    } else if (guestAssociated) {
      label = 'Associated (guest)';
    }

    let signalLine: string | null = null;
    if (typeof status.signal_dbm === 'number') {
      if (isGuest) {
        signalLine = stale
          ? `Last guest RSSI: ${status.signal_dbm} dBm (stale)`
          : `Guest RSSI: ${status.signal_dbm} dBm`;
      } else {
        const source = status.signal_source ?? 'vwifi';
        signalLine = `Estimated RSSI: ${status.signal_dbm} dBm (${source})`;
      }
    }

    const timePart =
      typeof status.last_frame_at === 'number'
        ? ` · ${formatFrameTime(status.last_frame_at, nowSeconds)}`
        : '';
    const revPart = typeof status.revision === 'number' ? ` · rev ${status.revision}` : '';
    return {
      tone: stale ? 'stale' : 'active',
      label,
      signalLine,
      metaLine: `${status.frames} frame${status.frames === 1 ? '' : 's'}${timePart}${revPart}`,
      unsyncedLine,
    };
  }

  function statusBadgeClass(tone: DescribedStatus['tone']): string {
    switch (tone) {
      case 'error':
        return 'border-red-500/40 bg-red-500/15 text-red-200';
      case 'active':
        return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200';
      case 'stale':
        return 'border-amber-500/40 bg-amber-500/15 text-amber-200';
      case 'ready':
        return 'border-blue-500/40 bg-blue-500/15 text-blue-200';
      case 'disconnected':
        return 'border-gray-700 bg-gray-900 text-gray-400';
      default:
        return 'border-gray-700 bg-gray-950 text-gray-400';
    }
  }

  function domainSummary(
    domain: WirelessDomain,
    currentStatus: Record<string, WirelessEndpointStatus>,
    nowSeconds: number
  ): string {
    let errors = 0;
    let recentTraffic = 0;
    for (const member of domain.members) {
      const s = currentStatus[`${member.node_id}:${member.endpoint}`];
      if (s?.error) errors += 1;
      else if (s?.transport && s.frames > 0 && typeof s.last_frame_at === 'number' && !isSampleStale(s, nowSeconds)) {
        recentTraffic += 1;
      }
    }
    if (errors > 0) return `${errors} error`;
    if (recentTraffic > 0) return `${recentTraffic} with recent traffic`;
    return domain.mode === 'distance' ? 'Distance' : 'Fixed';
  }

  function handleClose() {
    onClose();
    dispatch('close');
  }
</script>

<aside
  aria-label="Wireless domains"
  data-testid="wireless-domains-panel"
  class="flex h-full w-full flex-col overflow-hidden rounded-2xl border border-gray-800 bg-gray-900/95 text-gray-200 shadow-2xl sm:w-[25rem]"
>
  <header class="flex shrink-0 items-center justify-between gap-2 border-b border-gray-800 px-4 py-3">
    <div class="flex items-center gap-2">
      <Wifi class="h-4 w-4 text-blue-400" aria-hidden="true" />
      <h2 class="text-sm font-semibold text-gray-100">Wireless domains</h2>
    </div>
    <div class="flex items-center gap-1.5">
      <button
        type="button"
        class={buttonClass}
        data-testid="wireless-refresh"
        aria-label="Refresh wireless status"
        title="Refresh wireless status"
        disabled={refreshing || saving}
        on:click={refreshStatusOnly}
      >
        <RefreshCw class={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} aria-hidden="true" />
      </button>
      <button
        type="button"
        class={primaryButtonClass}
        data-testid="wireless-new-domain"
        disabled={mutationsDisabled}
        on:click={openCreateDomain}
      >
        <Plus class="h-3.5 w-3.5" aria-hidden="true" />
        New domain
      </button>
      <button
        type="button"
        class={buttonClass}
        data-testid="wireless-close"
        aria-label="Close wireless domains"
        on:click={handleClose}
      >
        <X class="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  </header>

  <div class="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3">
    {#if effectiveReadOnly}
      <div
        role="status"
        data-testid="wireless-readonly-banner"
        class="rounded-xl border border-gray-700 bg-gray-950/70 px-3 py-2 text-xs text-gray-300"
      >
        {readOnly ? readOnlyReason : permissionMessage}
      </div>
    {/if}

    {#if conflictError || remoteConflictRevision !== null || memberDomainMissing}
      {@const targetRev = conflictError?.serverRevision ?? remoteConflictRevision}
      <div
        role="alert"
        data-testid="wireless-conflict-banner"
        class="flex items-start justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-100"
      >
        <div>
          <div class="font-medium">
            Lab changed elsewhere{targetRev !== null ? ` (revision ${targetRev})` : ''}.
          </div>
          <div class="mt-0.5 text-amber-200/80">
            {#if memberDomainMissing}
              The domain you were editing was removed in another session. Reload latest before saving.
            {:else}
              {conflictError?.message ?? 'Reload the latest domains before saving.'}
            {/if}
          </div>
        </div>
        <button
          type="button"
          data-testid="wireless-reload-latest"
          class="shrink-0 rounded-lg border border-amber-400/50 bg-amber-500/20 px-2.5 py-1 text-[11px] font-medium text-amber-100 hover:bg-amber-500/30"
          disabled={refreshing}
          on:click={reloadLatest}
        >
          Reload latest
        </button>
      </div>
    {/if}

    {#if actionError}
      <div
        role="alert"
        data-testid="wireless-error-banner"
        class="rounded-xl border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-200"
      >
        {actionError}
      </div>
    {/if}

    {#if pendingDistanceNodes.length > 0}
      <div
        role="status"
        data-testid="wireless-pending-layout"
        class={`rounded-xl border px-3 py-2 text-xs ${
          $labState.layoutSaveError
            ? 'border-red-500/40 bg-red-500/10 text-red-200'
            : 'border-amber-500/40 bg-amber-500/10 text-amber-100'
        }`}
      >
        {#if $labState.layoutSaveError}
          Node positions failed to save — propagation uses the last saved layout.
        {:else}
          Node positions are saving — propagation updates after layout saves ({pendingDistanceNodes.join(', ')}).
        {/if}
      </div>
    {/if}

    {#if totalAvailableEndpoints === 0}
      <div
        data-testid="wireless-no-radios"
        class="rounded-xl border border-gray-800 bg-gray-950/60 px-3 py-2.5 text-xs text-gray-400"
      >
        No nodes in this lab expose wireless endpoints.
      </div>
    {/if}

    {#if viewMode === 'create'}
      <form
        class="space-y-3 rounded-xl border border-gray-800 bg-gray-950/70 p-3"
        on:submit|preventDefault={submitCreateDomain}
      >
        <div class="text-xs font-semibold text-gray-100">Create wireless domain</div>
        <div>
          <label for="wireless-create-name" class={labelClass}>Domain name</label>
          <input
            id="wireless-create-name"
            data-testid="wireless-create-name"
            type="text"
            class={inputClass}
            placeholder="e.g. Floor 1"
            bind:value={createName}
            disabled={mutationsDisabled}
            required
          />
        </div>
        <div class="grid grid-cols-2 gap-2">
          <div>
            <label for="wireless-create-mode" class={labelClass}>Propagation</label>
            <select
              id="wireless-create-mode"
              data-testid="wireless-create-mode"
              class={inputClass}
              bind:value={createMode}
              disabled={mutationsDisabled}
            >
              <option value="fixed">Fixed signal</option>
              <option value="distance">Distance attenuation</option>
            </select>
          </div>
          {#if createMode === 'distance'}
            <div>
              <label for="wireless-create-scale" class={labelClass}>Meters per unit</label>
              <input
                id="wireless-create-scale"
                data-testid="wireless-create-scale"
                type="number"
                step="any"
                min="0.0001"
                class={inputClass}
                bind:value={createScale}
                disabled={mutationsDisabled}
              />
            </div>
          {/if}
        </div>
        <div class="flex justify-end gap-2">
          <button type="button" class={buttonClass} on:click={cancelCreateDomain}>Cancel</button>
          <button
            type="submit"
            class={primaryButtonClass}
            data-testid="wireless-create-submit"
            disabled={mutationsDisabled}
          >
            {saving ? 'Saving…' : 'Create domain'}
          </button>
        </div>
      </form>
    {:else if domains.length === 0}
      <div class="rounded-xl border border-dashed border-gray-800 bg-gray-950/40 px-3 py-5 text-center text-xs text-gray-400">
        No wireless domains configured.
      </div>
    {:else}
      <div
        role="listbox"
        tabindex="0"
        aria-label="Wireless domains list"
        data-testid="wireless-domain-list"
        class="space-y-1 rounded-xl border border-gray-800 bg-gray-950/60 p-1.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"
        on:keydown={handleListKeyDown}
      >
        {#each domains as domain (domain.id)}
          {@const selected = domain.id === selectedDomain?.id}
          <button
            type="button"
            role="option"
            aria-selected={selected}
            data-testid={`wireless-domain-option-${domain.id}`}
            class={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 ${
              selected
                ? 'border border-blue-500/50 bg-blue-500/15 text-[color:var(--fg-on-accent-soft)]'
                : 'border border-transparent text-gray-300 hover:bg-gray-900 hover:text-white'
            }`}
            on:click={() => selectDomain(domain.id)}
          >
            <span class="min-w-0 truncate font-medium">{domain.name}</span>
            <span class="flex shrink-0 items-center gap-1.5 text-[10px] text-gray-400">
              <span>{domain.members.length}</span>
              <span class="rounded border border-gray-700 px-1.5 py-0.5 uppercase tracking-wide">
                {domainSummary(domain, statusMap, currentTimeSec)}
              </span>
            </span>
          </button>
        {/each}
      </div>

      {#if selectedDomain}
        <section class="space-y-3 rounded-xl border border-gray-800 bg-gray-950/60 p-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="text-[10px] font-semibold uppercase tracking-[0.06em] text-gray-400">
              Domain settings
            </div>
            <div class="flex items-center gap-1.5">
              <button
                type="button"
                class={buttonClass}
                data-testid="wireless-select-members"
                disabled={selectedDomain.members.length === 0}
                on:click={() =>
                  selectedDomain &&
                  onSelectNodes(
                    Array.from(new Set(selectedDomain.members.map((m) => m.node_id)))
                  )}
              >
                <MousePointerClick class="h-3.5 w-3.5" aria-hidden="true" />
                Select on canvas
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-red-500/40 px-2 py-1.5 text-xs text-red-200 transition hover:bg-red-500/10 disabled:cursor-not-allowed disabled:opacity-40"
                data-testid="wireless-delete-domain"
                aria-label={`Delete ${selectedDomain.name}`}
                title={selectedDomain.members.length > 0
                  ? 'Remove all members before deleting'
                  : 'Delete domain'}
                disabled={mutationsDisabled || selectedDomain.members.length > 0}
                on:click={() => (confirmDeleteDomainId = selectedDomain.id)}
              >
                <Trash2 class="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          </div>

          {#if confirmDeleteDomainId === selectedDomain.id}
            <div class="flex items-center justify-between gap-2 rounded-lg border border-red-500/40 bg-red-500/10 px-2.5 py-2 text-xs text-red-100">
              <span>Delete domain "{selectedDomain.name}"?</span>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class={buttonClass}
                  on:click={() => (confirmDeleteDomainId = null)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  data-testid="wireless-confirm-delete-domain"
                  class="rounded-lg border border-red-400/50 bg-red-500/25 px-2.5 py-1 text-xs font-medium text-red-100 hover:bg-red-500/35"
                  disabled={saving}
                  on:click={deleteSelectedDomain}
                >
                  Delete
                </button>
              </div>
            </div>
          {/if}

          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div class="sm:col-span-2">
              <label for="wireless-domain-name" class={labelClass}>Domain name</label>
              <input
                id="wireless-domain-name"
                data-testid="wireless-domain-name"
                type="text"
                class={inputClass}
                value={draftName}
                on:input={(event) =>
                  updateSelectedDomainDraft({ name: event.currentTarget.value })}
                disabled={mutationsDisabled}
              />
            </div>
            <div>
              <label for="wireless-domain-mode" class={labelClass}>Propagation</label>
              <select
                id="wireless-domain-mode"
                data-testid="wireless-domain-mode"
                class={inputClass}
                value={draftMode}
                on:change={(event) =>
                  updateSelectedDomainDraft({ mode: event.currentTarget.value as WirelessMode })}
                disabled={mutationsDisabled}
              >
                <option value="fixed">Fixed signal</option>
                <option value="distance">Distance attenuation</option>
              </select>
            </div>
            {#if draftMode === 'distance'}
              <div>
                <label for="wireless-domain-scale" class={labelClass}>Meters per unit</label>
                <input
                  id="wireless-domain-scale"
                  data-testid="wireless-domain-scale"
                  type="number"
                  step="any"
                  min="0.0001"
                  class={inputClass}
                  value={draftScale ?? ''}
                  on:input={(event) => {
                    const raw = event.currentTarget.value;
                    updateSelectedDomainDraft({ scale: raw === '' ? null : Number(raw) });
                  }}
                  disabled={mutationsDisabled}
                />
              </div>
            {/if}
          </div>

          {#if domainSettingsDirty}
            <div class="flex justify-end gap-2 pt-1">
              <button
                type="button"
                class={buttonClass}
                disabled={saving}
                on:click={discardDomainSettings}
              >
                Discard
              </button>
              <button
                type="button"
                class={primaryButtonClass}
                data-testid="wireless-save-settings"
                disabled={mutationsDisabled}
                on:click={saveDomainSettings}
              >
                {saving ? 'Saving…' : 'Save settings'}
              </button>
            </div>
          {/if}
        </section>

        <section class="space-y-2.5">
          <div class="flex items-center justify-between gap-2">
            <h3 class="text-[10px] font-semibold uppercase tracking-[0.06em] text-gray-400">
              Members ({selectedDomain.members.length})
            </h3>
            {#if memberFormMode === null}
              <button
                type="button"
                class={buttonClass}
                data-testid="wireless-add-member-open"
                disabled={mutationsDisabled || unassignedOptions.length === 0}
                on:click={openAddMember}
              >
                <Plus class="h-3.5 w-3.5" aria-hidden="true" />
                Add radio
              </button>
            {/if}
          </div>

          {#if memberFormMode !== null}
            <form
              class="space-y-2.5 rounded-xl border border-gray-800 bg-gray-950/80 p-3"
              on:submit|preventDefault={submitMemberForm}
            >
              <div class="text-xs font-medium text-gray-100">
                {memberFormMode.kind === 'add'
                  ? 'Add radio to domain'
                  : `Edit ${nodeDisplayName(memberFormMode.nodeId)} · ${memberFormMode.endpoint}`}
              </div>

              {#if memberFormMode.kind === 'add'}
                <div>
                  <label for="wireless-member-endpoint" class={labelClass}>Radio endpoint</label>
                  <select
                    id="wireless-member-endpoint"
                    data-testid="wireless-member-endpoint"
                    class={inputClass}
                    bind:value={memberChoice}
                    on:change={resetMemberEndpointFields}
                    disabled={mutationsDisabled}
                  >
                    {#each unassignedOptions as option (option.value)}
                      <option value={option.value}>{option.label}</option>
                    {/each}
                  </select>
                </div>
              {/if}

              {#if activeMemberEndpoint}
                <div class="break-all text-[11px] text-gray-400">
                  Profile: <span class="font-mono text-gray-200">{activeMemberEndpoint.profile}</span>
                </div>

                {#if memberInputs.length > 0}
                  <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {#if memberInputs.includes('ssid')}
                      <div>
                        <label for="wireless-member-ssid" class={labelClass}>SSID</label>
                        <input
                          id="wireless-member-ssid"
                          data-testid="wireless-member-ssid"
                          type="text"
                          class={inputClass}
                          bind:value={memberSsid}
                          disabled={mutationsDisabled}
                        />
                      </div>
                    {/if}
                    {#if memberInputs.includes('channel')}
                      {@const required = memberSeedRequested && memberRequiredInputs.includes('channel')}
                      <div>
                        <label for="wireless-member-channel" class={labelClass}>Channel{required ? ' *' : ''}</label>
                        <input
                          id="wireless-member-channel"
                          data-testid="wireless-member-channel"
                          type="number"
                          min="1"
                          max="233"
                          class={inputClass}
                          aria-required={required}
                          bind:value={memberChannel}
                          disabled={mutationsDisabled}
                        />
                      </div>
                    {/if}
                    {#if memberInputs.includes('security')}
                      {@const required = memberSeedRequested && memberRequiredInputs.includes('security')}
                      <div>
                        <label for="wireless-member-security" class={labelClass}>Security{required ? ' *' : ''}</label>
                        <select
                          id="wireless-member-security"
                          data-testid="wireless-member-security"
                          class={inputClass}
                          aria-required={required}
                          bind:value={memberSecurity}
                          disabled={mutationsDisabled}
                        >
                          <option value="">{required ? 'Select security…' : 'Unspecified'}</option>
                          <option value="open">Open (unencrypted)</option>
                          <option value="wpa2">WPA2-PSK</option>
                        </select>
                      </div>
                    {/if}
                  </div>
                {/if}

                {#if memberInputs.includes('psk')}
                  {#if memberSecurity === 'wpa2'}
                    <div>
                      <label for="wireless-member-psk" class={labelClass}>Pre-shared key (8–63 ASCII)</label>
                      <input
                        id="wireless-member-psk"
                        data-testid="wireless-member-psk"
                        type="password"
                        autocomplete="new-password"
                        class={inputClass}
                        aria-required={memberNeedsPsk}
                        placeholder={memberPskSaved ? 'Saved (leave blank to keep)' : undefined}
                        bind:value={memberPsk}
                        disabled={mutationsDisabled}
                      />
                    </div>
                  {/if}
                  {#if memberPskSaved && !memberPsk && memberSecurity !== 'open'}
                    <label class="flex items-center gap-1.5 text-[11px] text-gray-300">
                      <input
                        type="checkbox"
                        data-testid="wireless-member-clear-psk"
                        bind:checked={memberClearPsk}
                        disabled={mutationsDisabled}
                      />
                      Clear saved key
                    </label>
                  {/if}
                {/if}

                <p class="text-[11px] text-gray-400" data-testid="wireless-member-seed-preview">
                  {#if memberSeedRequested}
                    Guest configuration requested
                  {:else}
                    Radio only{memberTrigger === 'ssid' ? ' · Set SSID to configure the guest' : ''}
                  {/if}
                </p>
              {/if}

              <div class="flex justify-end gap-2 pt-1">
                <button type="button" class={buttonClass} on:click={cancelMemberForm}>Cancel</button>
                <button
                  type="submit"
                  class={primaryButtonClass}
                  data-testid="wireless-member-submit"
                  disabled={mutationsDisabled || memberDomainMissing}
                >
                  {saving ? 'Saving…' : 'Save member'}
                </button>
              </div>
            </form>
          {:else if selectedDomain.members.length === 0}
            <div class="rounded-xl border border-dashed border-gray-800 px-3 py-4 text-center text-xs text-gray-400">
              No radios in this domain yet.
            </div>
          {:else}
            <ul class="space-y-2">
              {#each selectedDomain.members as member (`${member.node_id}:${member.endpoint}`)}
                {@const ep = findEndpoint(availableMap, member.node_id, member.endpoint)}
                {@const running = isNodeRunning(member.node_id)}
                {@const statusKey = `${member.node_id}:${member.endpoint}`}
                {@const described = describeStatus(statusMap[statusKey], wirelessTargetRevision, currentTimeSec)}
                {@const radioOnly = ep && (ep.seed_trigger === null || !member.ssid)}
                {@const ssid = ep?.inputs.includes('ssid') ? member.ssid : undefined}
                {@const channel = ep?.inputs.includes('channel') ? member.channel : undefined}
                {@const security = ep?.inputs.includes('security') ? member.security : undefined}
                <li
                  data-testid={`wireless-member-row-${member.node_id}-${member.endpoint}`}
                  class="space-y-2 rounded-xl border border-gray-800 bg-gray-950/70 p-2.5 text-xs"
                >
                  <div class="flex items-start justify-between gap-2">
                    <div class="min-w-0">
                      <div class="flex items-center gap-1.5 font-medium text-gray-100">
                        <Radio class="h-3.5 w-3.5 shrink-0 text-blue-400" aria-hidden="true" />
                        <span class="truncate">{nodeDisplayName(member.node_id)}</span>
                        <span class="font-mono text-[11px] text-gray-400">{member.endpoint}</span>
                      </div>
                      <div class="mt-0.5 text-[11px] text-gray-400">
                        {#if ep}
                          {ep.transport}
                          {#if typeof ep.interface_index === 'number'}
                            · NIC {ep.interface_index}
                          {/if}
                          {#if typeof ep.frequency === 'number'}
                            · {ep.frequency} MHz
                          {/if}
                          <div class="break-all font-mono">{ep.profile}</div>
                        {:else}
                          Unavailable endpoint
                        {/if}
                      </div>
                    </div>
                    <div class="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        class={buttonClass}
                        data-testid={`wireless-member-edit-${member.node_id}-${member.endpoint}`}
                        aria-label={`Edit ${nodeDisplayName(member.node_id)} ${member.endpoint}`}
                        disabled={mutationsDisabled || running}
                        on:click={() => openEditMember(member)}
                      >
                        <Pencil class="h-3 w-3" aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        class="inline-flex items-center rounded-lg border border-red-500/30 px-2 py-1.5 text-xs text-red-200 transition hover:bg-red-500/10 disabled:cursor-not-allowed disabled:opacity-40"
                        data-testid={`wireless-member-remove-${member.node_id}-${member.endpoint}`}
                        aria-label={`Remove ${nodeDisplayName(member.node_id)} ${member.endpoint}`}
                        disabled={mutationsDisabled || running}
                        on:click={() => removeMember(member)}
                      >
                        <Trash2 class="h-3 w-3" aria-hidden="true" />
                      </button>
                    </div>
                  </div>

                  {#if radioOnly || ssid || channel !== undefined || security || member.psk_saved}
                    <div class="flex flex-wrap gap-1.5 text-[10px] text-gray-300">
                      {#if radioOnly}
                        <span class="rounded border border-gray-700 px-1.5 py-0.5 text-gray-400">Radio only</span>
                      {/if}
                      {#if ssid}
                        <span class="rounded border border-gray-700 px-1.5 py-0.5">SSID: {ssid}</span>
                      {/if}
                      {#if channel !== undefined}
                        <span class="rounded border border-gray-700 px-1.5 py-0.5">Ch {channel}</span>
                      {/if}
                      {#if security}
                        <span class="rounded border border-gray-700 px-1.5 py-0.5 uppercase">{security}</span>
                      {/if}
                      {#if member.psk_saved}
                        <span class="rounded border border-emerald-500/30 px-1.5 py-0.5 text-emerald-200">PSK saved</span>
                      {/if}
                    </div>
                  {/if}

                  <div
                    data-testid={`wireless-member-status-${member.node_id}-${member.endpoint}`}
                    class="space-y-1 border-t border-gray-800/80 pt-2 text-[11px]"
                  >
                    <div class="flex flex-wrap items-center gap-1.5">
                      <span
                        class={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${statusBadgeClass(described.tone)}`}
                      >
                        {#if described.tone === 'error'}
                          <AlertTriangle class="h-2.5 w-2.5" aria-hidden="true" />
                        {:else if described.tone === 'active'}
                          <CheckCircle2 class="h-2.5 w-2.5" aria-hidden="true" />
                        {:else if described.tone === 'disconnected'}
                          <WifiOff class="h-2.5 w-2.5" aria-hidden="true" />
                        {:else}
                          <Wifi class="h-2.5 w-2.5" aria-hidden="true" />
                        {/if}
                        {described.label}
                      </span>
                      {#if described.signalLine}
                        <span class={described.tone === 'error' ? 'text-red-200' : 'text-gray-200'}>
                          {described.signalLine}
                        </span>
                      {/if}
                    </div>
                    {#if described.metaLine}
                      <div class="text-gray-400">{described.metaLine}</div>
                    {/if}
                    {#if described.unsyncedLine}
                      <div class="text-amber-300">{described.unsyncedLine}</div>
                    {/if}
                  </div>

                  {#if running}
                    <div class="text-[11px] text-gray-500">
                      Stop node to edit radio settings or remove.
                    </div>
                  {/if}
                </li>
              {/each}
            </ul>
          {/if}
        </section>
      {/if}
    {/if}
  </div>
</aside>
