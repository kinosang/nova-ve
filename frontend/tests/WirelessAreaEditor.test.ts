// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import WirelessAreaEditor from '$lib/components/canvas/WirelessAreaEditor.svelte';
import { labState } from '$lib/stores/labState';
import type { Link, NodeData, WirelessArea, WirelessDomain, WirelessEndpoint } from '$lib/types';

const bounds: WirelessArea = { left: 20, top: 0, width: 150, height: 100 };
const west: WirelessDomain = {
  id: 'west', name: 'West', area: bounds, mode: 'distance', meters_per_unit: 2, members: [],
};
const east: WirelessDomain = {
  id: 'east', name: 'East', mode: 'fixed', meters_per_unit: 0.1, members: [],
};

function device(id: number, name: string, overrides: Partial<NodeData> = {}): NodeData {
  return {
    id, name, type: 'qemu', template: 'router', image: 'router', console: 'telnet', status: 0,
    delay: 0, cpu: 1, ram: 256, ethernet: 2, left: 0, top: 0, icon: '', interfaces: [], ...overrides,
  };
}

function radio(id: string, overrides: Partial<WirelessEndpoint> = {}): WirelessEndpoint {
  return {
    id, profile: 'lab-radio', profile_digest: 'fixture', transport: 'vwifi-ath9k',
    attachment: 'vwifi-ath9k', receive: 'guest', inputs: [], seed_trigger: null, required_inputs: [],
    ...overrides,
  };
}

function seed(
  nodes: NodeData[], wirelessAvailable: Record<string, WirelessEndpoint[]>,
  wirelessDomains: WirelessDomain[] = [], links: Link[] = [],
) {
  labState.applySnapshot({
    nodes: Object.fromEntries(nodes.map((node) => [node.id, node])),
    networks: {}, topology: [], links, wirelessAvailable, wirelessDomains,
  });
}

function showEditor(domainId: string | null = null) {
  const onSave = vi.fn<(domains: WirelessDomain[], id: string) => void>();
  const onPreview = vi.fn<(area: WirelessArea) => void>();
  const onCancel = vi.fn();
  const onAdvanced = vi.fn();
  render(WirelessAreaEditor, {
    area: bounds, domainId, saving: false, error: '', onSave, onPreview, onCancel, onAdvanced,
  });
  return { onSave, onPreview, onCancel, onAdvanced };
}

function choice(name: string) {
  return screen.getByRole<HTMLSelectElement>('combobox', { name: `${name} domain` });
}

afterEach(() => {
  cleanup();
  labState.reset();
});

describe('WirelessAreaEditor', () => {
  it('creates a uniquely named area without explicitly adding its default automatic radio', async () => {
    const first = { ...east, id: 'wireless-area-1', name: 'Wireless area 1' };
    seed([device(1, 'Router')], { '1': [radio('radio0')] }, [first]);
    const { onSave } = showEditor();

    expect(within(choice('Router radio0')).queryByRole('option', { name: 'Unassigned' })).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Create area' }));

    expect(onSave).toHaveBeenCalledWith([
      first,
      {
        id: 'wireless-area-2', name: 'Wireless area 2', area: bounds,
        mode: 'fixed', meters_per_unit: 0.1, members: [],
      },
    ], 'wireless-area-2');
  });

  it.each(['west', 'east'])('can put a device’s radios in the same domain or split them into %s', async (target) => {
    seed([device(1, 'Router')], { '1': [radio('radio0'), radio('radio1')] }, [west, east]);
    const { onSave } = showEditor('west');

    await fireEvent.change(choice('Router radio0'), { target: { value: 'west' } });
    await fireEvent.change(choice('Router radio1'), { target: { value: target } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));

    expect(onSave.mock.calls[0]?.[0].map((domain) => domain.members)).toEqual(target === 'west'
      ? [[{ node_id: 1, endpoint: 'radio0' }, { node_id: 1, endpoint: 'radio1' }], []]
      : [[{ node_id: 1, endpoint: 'radio0' }], [{ node_id: 1, endpoint: 'radio1' }]]);
  });

  it('moves only the selected endpoint and retains its saved credentials and radio settings', async () => {
    const configured = {
      node_id: 1, endpoint: 'radio0', ssid: 'campus', channel: 6, security: 'wpa2', psk_saved: true,
    } as const;
    const other = { node_id: 1, endpoint: 'radio1' };
    seed([device(1, 'Router')], { '1': [radio('radio0'), radio('radio1')] }, [
      { ...west, members: [configured, other] }, east,
    ]);
    const { onSave } = showEditor('west');

    expect(within(choice('Router radio0')).queryByRole('option', { name: 'Unassigned' })).toBeNull();
    await fireEvent.change(choice('Router radio0'), { target: { value: 'east' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));

    expect(onSave).toHaveBeenCalledWith([
      { ...west, members: [other] }, { ...east, members: [configured] },
    ], 'west');
  });

  it('allows an existing automatic member to be explicitly unassigned', async () => {
    seed([device(1, 'Router')], { '1': [radio('radio0')] }, [
      { ...west, members: [{ node_id: 1, endpoint: 'radio0', auto: true }] }, east,
    ]);
    const { onSave } = showEditor('west');
    const select = choice('Router radio0');
    const opt = within(select).getByRole<HTMLOptionElement>('option', { name: 'Unassigned' });

    await fireEvent.change(select, { target: { value: opt.value } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));

    expect(onSave).toHaveBeenCalledWith([west, east], 'west');
  });

  it('offers a manual assignment when area frames overlap', async () => {
    const overlap = { ...east, area: bounds };
    const pinned = { node_id: 1, endpoint: 'radio0' };
    seed([device(1, 'Router')], { '1': [radio('radio0')] }, [west, overlap]);
    const { onSave } = showEditor('west');

    expect(screen.getByText(/areas overlap/i)).toBeTruthy();
    await fireEvent.change(choice('Router radio0'), { target: { value: 'east' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));

    expect(onSave).toHaveBeenCalledWith([west, { ...overlap, members: [pinned] }], 'west');
  });

  it('offers no assignment mutation for running, starting, wired or configuration-required endpoints', async () => {
    const blockedMember = { node_id: 1, endpoint: 'radio0', auto: true };
    const unchanged = { ...west, members: [blockedMember] };
    seed([
      device(1, 'Running', { status: 2 }), device(2, 'Starting', { transientStatus: 'starting' }),
      device(3, 'Wired'), device(4, 'Seeded'),
    ], {
      '1': [radio('radio0')], '2': [radio('radio0')],
      '3': [radio('radio0', { transport: 'ethernet', attachment: 'ethernet', interface_index: 0 })],
      '4': [radio('radio0', { inputs: ['ssid', 'security'], seed_trigger: 'ssid', required_inputs: ['security'] })],
    }, [unchanged, east], [{ id: 'wire', from: { node_id: 3, interface_index: 0 }, to: { network_id: 8 } }]);
    const { onSave, onAdvanced } = showEditor('west');

    for (const name of ['Running', 'Starting', 'Wired', 'Seeded']) {
      expect(choice(`${name} radio0`).disabled).toBe(true);
    }
    await fireEvent.click(screen.getByRole('button', { name: 'Advanced settings' }));
    expect(onAdvanced).toHaveBeenCalledWith('west');
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));
    expect(onSave).toHaveBeenCalledWith([unchanged, east], 'west');
  });

  it('previews valid geometry from the keyboard form and commits nothing on Escape', async () => {
    seed([device(1, 'In frame'), device(2, 'On edge', { left: 94 })], {
      '1': [radio('radio0')], '2': [radio('radio0')],
    }, [west]);
    const { onCancel, onPreview, onSave } = showEditor('west');
    await fireEvent.click(screen.getByText('Geometry'));
    const width = screen.getByRole('spinbutton', { name: 'Width' });

    expect(screen.queryByRole('combobox', { name: 'On edge radio0 domain' })).toBeNull();
    expect(onPreview).not.toHaveBeenCalled();
    await fireEvent.input(width, { target: { value: '0' } });
    expect(onPreview).not.toHaveBeenCalled();
    await fireEvent.input(width, { target: { value: '151' } });
    expect(onPreview).toHaveBeenCalledWith({ ...bounds, width: 151 });
    expect(choice('On edge radio0').disabled).toBe(false);

    await fireEvent.keyDown(width, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledOnce();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('commits staged integer geometry and rejects zero dimensions', async () => {
    seed([device(1, 'Router')], { '1': [radio('radio0')] }, [west, east]);
    const { onSave, onPreview } = showEditor('west');
    await fireEvent.click(screen.getByText('Geometry'));
    const width = screen.getByRole('spinbutton', { name: 'Width' });
    const left = screen.getByRole('spinbutton', { name: 'Left' });
    const save = screen.getByRole('button', { name: 'Save area' });

    await fireEvent.input(width, { target: { value: '0' } });
    await fireEvent.input(left, { target: { value: '-10' } });
    await fireEvent.click(save);
    expect(onSave).not.toHaveBeenCalled();
    expect(onPreview).not.toHaveBeenCalled();

    await fireEvent.input(width, { target: { value: '150' } });
    await fireEvent.click(save);
    expect(onSave).toHaveBeenCalledWith([{ ...west, area: { ...bounds, left: -10 } }, east], 'west');
    expect(onPreview).toHaveBeenCalledWith({ ...bounds, left: -10 });
  });

  it('pins an automatic member without removing the other endpoint from its domain', async () => {
    const peer = { node_id: 2, endpoint: 'radio1' };
    seed([device(1, 'Router'), device(2, 'Peer')], {
      '1': [radio('radio0')], '2': [radio('radio1')],
    }, [{ ...west, members: [{ node_id: 1, endpoint: 'radio0', auto: true }, peer] }]);
    const { onSave } = showEditor('west');

    await fireEvent.change(choice('Router radio0'), { target: { value: 'west' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save area' }));

    expect(onSave).toHaveBeenCalledWith([
      { ...west, members: [{ node_id: 1, endpoint: 'radio0' }, peer] },
    ], 'west');
  });

  it('removes the frame without dropping memberships, settings or other domains', async () => {
    const automatic = { node_id: 1, endpoint: 'radio0', auto: true };
    const manual = { node_id: 2, endpoint: 'radio0', ssid: 'guest' };
    seed([device(1, 'Router'), device(2, 'Guest', { status: 2 })], {
      '1': [radio('radio0')], '2': [radio('radio0')],
    }, [{ ...west, members: [automatic, manual] }, east]);
    const { onSave } = showEditor('west');

    await fireEvent.click(screen.getByRole('button', { name: 'Remove frame' }));

    expect(onSave).toHaveBeenCalledWith([
      { id: 'west', name: 'West', mode: 'distance', meters_per_unit: 2, members: [
        { node_id: 1, endpoint: 'radio0' }, manual,
      ] },
      east,
    ], 'west');
  });
});
