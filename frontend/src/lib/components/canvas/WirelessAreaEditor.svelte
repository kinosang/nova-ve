<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount } from 'svelte';
  import { Radio, Wifi } from 'lucide-svelte';
  import { labState, type LabEditorState } from '$lib/stores/labState';
  import type { NodeData, WirelessArea, WirelessDomain, WirelessDomainMember, WirelessEndpoint } from '$lib/types';

  export let area: WirelessArea;
  export let domainId: string | null;
  export let saving: boolean;
  export let error: string;
  export let onSave: (domains: WirelessDomain[], selectedId: string) => void;
  export let onCancel: () => void;
  export let onAdvanced: (id: string) => void;
  export let onPreview: ((area: WirelessArea) => void) | undefined = undefined;

  type Assignment = { domain: WirelessDomain; member: WirelessDomainMember };
  type RadioRow = {
    id: string;
    endpoint: WirelessEndpoint | undefined;
    key: string;
    assignment: Assignment | undefined;
    blocked: string;
  };
  type DeviceRow = { node: NodeData; inside: boolean; radios: RadioRow[]; overlap: boolean };
  type DraftArea = { [K in keyof WirelessArea]: number | undefined };

  const KEEP = ':';
  const UNASSIGNED = '';
  const fields = [
    ['left', 'Left'], ['top', 'Top'], ['width', 'Width'], ['height', 'Height'],
  ] as const;
  const inputClass = 'min-h-8 w-full min-w-0 rounded-lg border border-gray-700 bg-gray-950 px-2 py-1 text-xs text-gray-100 focus:border-sky-500 focus:outline-none disabled:opacity-50';
  const actionClass = 'min-h-8 rounded-lg px-2.5 py-1 text-xs font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500 disabled:cursor-not-allowed disabled:opacity-50';

  const stored = $labState.wirelessDomains.find((domain) => domain.id === domainId);
  let nextAreaNumber = 1;
  while ($labState.wirelessDomains.some((domain) =>
    domain.id === `wireless-area-${nextAreaNumber}` ||
    domain.name.toLowerCase() === `wireless area ${nextAreaNumber}`
  )) {
    nextAreaNumber += 1;
  }
  const selectedId = domainId ?? `wireless-area-${nextAreaNumber}`;
  let name = stored?.name ?? `Wireless area ${nextAreaNumber}`;
  let nameInput: HTMLInputElement;
  let draft: DraftArea = { ...area };
  let preview = area;
  let choices: Record<string, string> = {};
  let validation = '';

  onMount(() => {
    nameInput.focus({ preventScroll: true });
    const form = nameInput.form!;
    form.addEventListener('keydown', handleEscape);
    return () => form.removeEventListener('keydown', handleEscape);
  });

  $: domains = $labState.wirelessDomains;
  $: editedDomain = domains.find((domain) => domain.id === domainId);
  $: devices = listDevices($labState, preview, selectedId, choices);
  $: targets = editedDomain ? domains : [...domains, { id: selectedId, name }];
  $: frameChanged = !editedDomain?.area || fields.some(([key]) => preview[key] !== editedDomain?.area?.[key]);

  function memberKey(nodeId: number, endpoint: string): string {
    return `${nodeId}:${endpoint}`;
  }

  function contains(box: WirelessArea, node: NodeData): boolean {
    const savedWidth = node.width ? Number.parseInt(node.width, 10) : 0;
    const nameWidth = Math.min(Math.max(node.name.length * 5.5 + 44, 152), 220);
    const halfWidth = Math.max(Number.isFinite(savedWidth) ? savedWidth + 48 : 0, nameWidth) / 2;
    return box.left - node.left <= halfWidth && halfWidth < box.left + box.width - node.left &&
      box.top - node.top <= 29 && 29 < box.top + box.height - node.top;
  }

  function listDevices(
    state: LabEditorState, box: WirelessArea, selected: string, staged: Record<string, string>,
  ): DeviceRow[] {
    const assignments = new Map<string, Assignment>();
    const selectedMembers = new Map<number, WirelessDomainMember[]>();
    for (const domain of state.wirelessDomains) {
      for (const member of domain.members) {
        assignments.set(memberKey(member.node_id, member.endpoint), { domain, member });
        if (domain.id !== selected) continue;
        const members = selectedMembers.get(member.node_id);
        if (members) members.push(member);
        else selectedMembers.set(member.node_id, [member]);
      }
    }
    const occupied = new Set<string>();
    for (const { from, to } of state.links) {
      for (const end of [from, to]) {
        if (end.node_id !== undefined && end.interface_index !== undefined) {
          occupied.add(memberKey(end.node_id, String(end.interface_index)));
        }
      }
    }
    const rows: DeviceRow[] = [];
    for (const node of Object.values(state.nodes)) {
      const inside = contains(box, node);
      const available = state.wirelessAvailable[node.id] ?? [];
      const members = selectedMembers.get(node.id) ?? [];
      if (!inside && members.length === 0 && !available.some((ep) => memberKey(node.id, ep.id) in staged)) continue;
      if (available.length === 0 && members.length === 0) continue;
      const overlap = inside && state.wirelessDomains.some((domain) =>
        domain.id !== selected && domain.area && contains(domain.area, node)
      );
      const radios = available.map((endpoint): RadioRow => {
        const key = memberKey(node.id, endpoint.id);
        const assignment = assignments.get(key);
        let blocked = '';
        if (node.status === 2 || node.transientStatus) {
          blocked = 'Stop the device before changing its wireless assignment.';
        } else if (endpoint.attachment === 'ethernet' && endpoint.interface_index !== undefined &&
                   occupied.has(memberKey(node.id, String(endpoint.interface_index)))) {
          blocked = 'Disconnect the wired link from this interface first.';
        } else if (!assignment && (endpoint.seed_trigger || endpoint.required_inputs.length)) {
          blocked = domainId === null
            ? 'Create the area, then configure this radio in Advanced settings.'
            : 'Configure this radio in Advanced settings before assigning it.';
        }
        return { id: endpoint.id, endpoint, key, assignment, blocked };
      });
      for (const member of members) {
        const key = memberKey(node.id, member.endpoint);
        if (!radios.some((row) => row.key === key)) {
          radios.push({
            id: member.endpoint, endpoint: undefined, key, assignment: assignments.get(key),
            blocked: 'This endpoint is unavailable. Check the device’s wireless template.',
          });
        }
      }
      rows.push({ node, inside, radios, overlap });
    }
    return rows;
  }

  function defaultChoice(row: RadioRow): string {
    return row.assignment && !row.assignment.member.auto && !row.blocked ? row.assignment.domain.id : KEEP;
  }

  function choose(row: RadioRow, value: string) {
    const next = { ...choices };
    if (value === defaultChoice(row)) delete next[row.key];
    else next[row.key] = value;
    choices = next;
    validation = '';
  }

  function validGeometry(rect: DraftArea): rect is WirelessArea {
    return rect.left !== undefined && Number.isSafeInteger(rect.left) &&
      rect.top !== undefined && Number.isSafeInteger(rect.top) &&
      rect.width !== undefined && Number.isSafeInteger(rect.width) && rect.width > 0 &&
      rect.height !== undefined && Number.isSafeInteger(rect.height) && rect.height > 0;
  }

  function setGeometry(field: keyof WirelessArea, value: number) {
    draft = { ...draft, [field]: Number.isNaN(value) ? undefined : value };
    validation = '';
    const frame = draft;
    if (validGeometry(frame) && fields.some(([key]) => frame[key] !== preview[key])) {
      preview = frame;
      onPreview?.(preview);
    }
  }

  function submit() {
    if (saving) return;
    const trimmedName = name.trim();
    if (!trimmedName || /[\x00-\x1f\x7f]/.test(trimmedName)) {
      validation = 'Enter an area name without control characters.';
      nameInput.focus();
      return;
    }
    if (domains.some((domain) => domain.id !== domainId && domain.name.toLowerCase() === trimmedName.toLowerCase())) {
      validation = 'This name is already used by a wireless domain.';
      nameInput.focus();
      return;
    }
    const frame = draft;
    if (!validGeometry(frame)) {
      validation = 'Enter whole numbers in Geometry, with positive width and height.';
      return;
    }
    if (domainId !== null && !editedDomain) {
      validation = 'This wireless domain no longer exists. Reopen the editor to use the latest topology.';
      return;
    }
    const next: WirelessDomain[] = editedDomain ? domains.map((domain) =>
      domain.id === selectedId ? { ...domain, name: trimmedName, area: frame } : domain
    ) : [...domains, { id: selectedId, name: trimmedName, area: frame, mode: 'fixed', meters_per_unit: 0.1, members: [] }];
    const staged = Object.entries(choices);
    if (staged.length > 0) {
      const byId = new Map(next.map((domain, index) => [domain.id, index]));
      const rows = new Map(devices.flatMap(({ node, radios }) => radios.map((row) => [row.key, { node, row }] as const)));
      for (const [key, target] of staged) {
        const entry = rows.get(key);
        const targetIndex = byId.get(target);
        if (!entry || entry.row.blocked || (target !== UNASSIGNED && targetIndex === undefined) ||
            (target === UNASSIGNED && entry.row.assignment?.member.psk_saved)) {
          validation = 'A staged assignment is no longer available. Resolve the device restriction or cancel this edit.';
          return;
        }
        const source = entry.row.assignment;
        const sourceIndex = source ? byId.get(source.domain.id) : undefined;
        const member: WirelessDomainMember = source
          ? { ...source.member } : { node_id: entry.node.id, endpoint: entry.row.id };
        delete member.auto;
        if (source && sourceIndex !== undefined) {
          const domain = next[sourceIndex];
          next[sourceIndex] = {
            ...domain,
            members: sourceIndex === targetIndex
              ? domain.members.map((existing) => existing === source.member ? member : existing)
              : domain.members.filter((existing) => existing !== source.member),
          };
        }
        if (targetIndex !== undefined && targetIndex !== sourceIndex) {
          const domain = next[targetIndex];
          next[targetIndex] = { ...domain, members: [...domain.members, member] };
        }
      }
    }
    onSave(next, selectedId);
  }

  function removeFrame() {
    if (saving || !editedDomain) return;
    const { area: _area, members, ...domain } = editedDomain;
    const replacement = {
      ...domain,
      members: members.map((member) => {
        if (!member.auto) return member;
        const { auto: _auto, ...manual } = member;
        return manual;
      }),
    };
    onSave(domains.map((item) => item.id === selectedId ? replacement : item), selectedId);
  }

  function handleEscape(event: KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    if (!saving) onCancel();
  }
</script>

<section
  aria-label="Wireless area editor"
  aria-busy={saving}
  class="absolute right-3 top-3 z-30 flex max-h-[calc(100%_-_1.5rem)] w-[min(22rem,calc(100%_-_1.5rem))] flex-col overflow-hidden rounded-xl border border-gray-700 bg-gray-900 text-gray-100 shadow-xl"
>
  <header class="flex shrink-0 items-center gap-2 border-b border-gray-800 px-3 py-2.5">
    <Wifi class="h-4 w-4 shrink-0 text-sky-400" aria-hidden="true" />
    <h2 class="text-sm font-semibold">{domainId === null ? 'New wireless area' : 'Edit wireless area'}</h2>
  </header>
  <form class="flex min-h-0 flex-1 flex-col" on:submit|preventDefault={submit}>
    <div class="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain px-3 py-3">
      <label class="block space-y-1">
        <span class="block text-xs font-medium text-gray-200">Area name</span>
        <input
          class={inputClass}
          type="text"
          maxlength="128"
          bind:this={nameInput}
          bind:value={name}
          disabled={saving}
          on:input={() => validation = ''}
        />
      </label>

      <details>
        <summary class="cursor-pointer rounded text-xs font-medium text-gray-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500">
          Geometry
          <span class="ml-1 font-mono font-normal text-gray-400">{preview.width} × {preview.height}</span>
        </summary>
        <div class="mt-2 grid grid-cols-2 gap-2">
          {#each fields as [field, label] (field)}
            <label class="block space-y-1">
              <span class="block text-xs text-gray-300">{label}</span>
              <input
                class={inputClass}
                type="number"
                step="1"
                value={draft[field]}
                disabled={saving}
                on:input={(event) => setGeometry(field, event.currentTarget.valueAsNumber)}
              />
            </label>
          {/each}
        </div>
      </details>

      <div class="border-t border-gray-800 pt-3">
        <h3 class="text-xs font-semibold">Wireless radios</h3>
        {#if devices.length === 0}
          <p class="mt-1 text-xs text-gray-400">No wireless radios in this area.</p>
        {:else}
          <ul class="mt-1 divide-y divide-gray-800">
            {#each devices as device (device.node.id)}
              <li class="space-y-1.5 py-2">
                <div class="flex items-baseline justify-between gap-2">
                  <h4 class="break-words text-xs font-semibold [overflow-wrap:anywhere]">{device.node.name}</h4>
                  {#if !device.inside}
                    <span class="shrink-0 text-[11px] text-gray-400">Outside frame</span>
                  {/if}
                </div>
                {#if device.overlap}
                  <p class="text-[11px] text-amber-300">Wireless areas overlap here. Choose a domain manually.</p>
                {:else if device.radios.length > 1}
                  <p class="text-[11px] text-gray-400">Choose a domain for each radio.</p>
                {/if}
                {#each device.radios as row (row.key)}
                  {@const current = row.assignment}
                  <div class="space-y-1">
                    <div class="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] items-center gap-2">
                      <div class="flex min-w-0 gap-1.5">
                        <Radio class="mt-0.5 h-3.5 w-3.5 shrink-0 text-sky-400" aria-hidden="true" />
                        <div class="min-w-0">
                          <div class="text-xs leading-tight [overflow-wrap:anywhere]">{row.id}</div>
                          <div class="text-[11px] text-gray-400">{row.endpoint?.transport ?? 'Unavailable'}</div>
                        </div>
                      </div>
                      <select
                        class={inputClass}
                        aria-label={`${device.node.name} ${row.id} domain`}
                        value={row.blocked ? KEEP : choices[row.key] ?? defaultChoice(row)}
                        disabled={saving || Boolean(row.blocked)}
                        on:change={(event) => choose(row, event.currentTarget.value)}
                      >
                        {#if row.blocked}
                          <option value={KEEP}>{current?.domain.name ?? 'Unassigned'}</option>
                        {:else}
                          {#if current?.member.auto}
                            <option value={KEEP}>Automatic · {current.domain.name}</option>
                          {:else if !current}
                            <option value={KEEP}>{frameChanged && device.inside && device.radios.length === 1 && !device.overlap ? 'Follow area' : 'Unassigned'}</option>
                          {/if}
                          {#each targets as target (target.id)}
                            <option value={target.id}>{target.id === selectedId ? name.trim() || 'This area' : target.name}</option>
                          {/each}
                          {#if current && !current.member.psk_saved}
                            <option value={UNASSIGNED}>Unassigned</option>
                          {/if}
                        {/if}
                      </select>
                    </div>
                    {#if row.blocked}
                      <p class="text-[11px] text-amber-300">{row.blocked}</p>
                    {:else if current?.member.psk_saved}
                      <p class="text-[11px] text-gray-400">To unassign a radio with a saved passphrase, use Advanced settings.</p>
                    {/if}
                  </div>
                {/each}
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    </div>

    {#if validation || error}
      <p role="alert" class="shrink-0 border-t border-red-900 bg-red-950/40 px-3 py-2 text-xs text-red-200">{validation || error}</p>
    {/if}
    <footer class="shrink-0 space-y-1 border-t border-gray-800 px-3 py-2">
      <div class="flex flex-wrap justify-end gap-2">
        <button type="button" class={`${actionClass} text-gray-300 hover:bg-gray-800`} disabled={saving} on:click={onCancel}>Cancel</button>
        <button type="submit" class={`${actionClass} bg-sky-700 text-white hover:bg-sky-800`} disabled={saving}>
          {saving ? 'Saving…' : domainId === null ? 'Create area' : 'Save area'}
        </button>
      </div>
      {#if editedDomain}
        <div class="flex flex-wrap items-center justify-between gap-1">
          <button
            type="button"
            class={`${actionClass} text-red-300 hover:bg-red-950/60`}
            disabled={saving}
            title="Keep the wireless domain and its members"
            on:click={removeFrame}
          >Remove frame</button>
          <button
            type="button" class={`${actionClass} text-gray-300 hover:bg-gray-800`} disabled={saving}
            on:click={() => onAdvanced(selectedId)}
          >Advanced settings</button>
        </div>
      {/if}
    </footer>
  </form>
</section>
