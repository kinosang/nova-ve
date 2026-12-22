// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import WirelessDomains from './WirelessDomains.svelte';
import {
  createLayoutDebouncer,
  getWireless,
  putWireless,
  WirelessApiError,
} from '$lib/services/labApi';
import { labState } from '$lib/stores/labState';
import { createLabWsStores } from '$lib/stores/labWs';
import type { WsClient, WsMessage } from '$lib/services/wsClient';
import type { NodeData, WirelessDomain, WirelessDomainMember, WirelessEndpoint, WirelessEndpointStatus } from '$lib/types';

function makeNode(id: number, name: string, status: 0 | 2 = 0): NodeData {
  return {
    id,
    name,
    type: 'qemu',
    template: 'linux',
    image: 'linux-wireless-test',
    console: 'telnet',
    status,
    delay: 0,
    cpu: 1,
    ram: 1024,
    ethernet: 2,
    left: 100 + id * 40,
    top: 120,
    icon: 'Router.png',
    interfaces: [
      { index: 0, name: 'eth0', network_id: 0, planned_mac: null, port_position: null },
      { index: 1, name: 'eth1', network_id: 0, planned_mac: null, port_position: null },
    ],
  };
}

const filesAp = {
  id: 'radio0',
  transport: 'ethernet',
  profile: 'template:lab-radio@1',
  profile_digest: 'a'.repeat(64),
  attachment: 'ethernet',
  receive: 'fixed',
  interface_index: 0,
  frequency: 2412,
  inputs: ['ssid', 'channel', 'security', 'psk'],
  seed_trigger: 'ssid',
  required_inputs: ['channel', 'security'],
} satisfies WirelessEndpoint;

const securedAp = {
  ...filesAp,
  profile: 'template:secured-radio@1',
  profile_digest: 'b'.repeat(64),
  required_inputs: ['channel', 'security', 'psk'],
} satisfies WirelessEndpoint;

const channelAp = {
  ...filesAp,
  profile: 'image:channel-radio@1',
  profile_digest: 'c'.repeat(64),
  inputs: ['ssid', 'channel'],
  required_inputs: ['channel'],
} satisfies WirelessEndpoint;

const nativeRadio = {
  id: 'radio0',
  transport: 'vwifi-ath9k',
  profile: 'builtin:vwifi-ath9k@1',
  profile_digest: 'd'.repeat(64),
  attachment: 'vwifi-ath9k',
  receive: 'guest',
  inputs: [],
  seed_trigger: null,
  required_inputs: [],
} satisfies WirelessEndpoint;

function seedLab(options: {
  revision?: number;
  domains?: WirelessDomain[];
  available?: Record<string, WirelessEndpoint[]>;
  status?: Record<string, WirelessEndpointStatus>;
  nodes?: Record<string, NodeData>;
} = {}) {
  labState.reset();
  labState.setLabId('Shared/wireless-test.json');
  labState.applySnapshot({
    meta: {
      id: 'wireless-lab-1',
      name: 'Wireless Test',
      filename: 'Shared/wireless-test.json',
      path: '/Shared/wireless-test.json',
      owner: 'admin',
      author: 'Tester',
      description: '',
      version: '2',
      revision: options.revision ?? 1,
      grid: true,
      lock: false,
      wireless_domains: options.domains ?? [],
    },
    nodes: options.nodes ?? {
      '7': makeNode(7, 'AP1'),
      '8': makeNode(8, 'STA1'),
    },
    networks: {},
    topology: [],
    links: [],
    wirelessDomains: options.domains ?? [],
    wirelessAvailable: options.available ?? {
      '7': [filesAp],
      '8': [nativeRadio],
    },
    wirelessStatus: options.status ?? {},
  });
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeStubWsClient() {
  const listeners = new Map<string, Set<(msg: WsMessage) => void>>();
  const client: WsClient = {
    on(type: string, handler: (msg: WsMessage) => void) {
      let set = listeners.get(type);
      if (!set) {
        set = new Set();
        listeners.set(type, set);
      }
      set.add(handler);
      return () => set?.delete(handler);
    },
    connect: vi.fn(),
    close: vi.fn(),
    lastSeq: 0,
    abortController: new AbortController(),
    isOpen: true,
  };
  return {
    client,
    emit(type: string, payload: Record<string, unknown>, extra: Record<string, unknown> = {}) {
      const msg: WsMessage = { seq: 1, type, payload, ...extra };
      for (const handler of listeners.get(type) ?? []) {
        handler(msg);
      }
    },
  };
}

describe('WirelessDomains editor and contracts', () => {
  let fetchMock: Mock;

  beforeEach(() => {
    labState.reset();
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('shows no-radio notice when no nodes expose wireless endpoints', () => {
    seedLab({
      available: { '7': [], '8': [] },
      domains: [],
    });

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    expect(screen.getByTestId('wireless-no-radios')).toHaveTextContent(
      'No nodes in this lab expose wireless endpoints.'
    );
  });

  it('creates a distance-mode domain, adds a member radio, and sends PUT /wireless with If-Match and x-nova-lab-id', async () => {
    seedLab({ revision: 3, domains: [] });
    const createdDomain: WirelessDomain = {
      id: 'floor-1',
      name: 'Floor 1',
      mode: 'distance',
      meters_per_unit: 0.1,
      members: [],
    };
    const withMember: WirelessDomain = {
      ...createdDomain,
      members: [{ node_id: 7, endpoint: 'radio0' }],
    };

    fetchMock
      .mockResolvedValueOnce(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          revision: 4,
          data: {
            wireless_domains: [createdDomain],
            revision: 4,
            available: get(labState).wirelessAvailable,
            status: {},
          },
        })
      )
      .mockResolvedValueOnce(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          revision: 5,
          data: {
            wireless_domains: [withMember],
            revision: 5,
            available: get(labState).wirelessAvailable,
            status: { '7:radio0': { transport: true, frames: 0, revision: 5 } },
          },
        })
      );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.click(screen.getByTestId('wireless-new-domain'));
    await fireEvent.input(screen.getByTestId('wireless-create-name'), {
      target: { value: 'Floor 1' },
    });
    await fireEvent.change(screen.getByTestId('wireless-create-mode'), {
      target: { value: 'distance' },
    });
    await fireEvent.input(screen.getByTestId('wireless-create-scale'), {
      target: { value: '0.1' },
    });
    await fireEvent.click(screen.getByTestId('wireless-create-submit'));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [firstUrl, firstInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(firstUrl).toBe('/api/labs/Shared/wireless-test.json/wireless');
    expect(firstInit.method).toBe('PUT');
    expect((firstInit.headers as Record<string, string>)['If-Match']).toBe('3');
    expect((firstInit.headers as Record<string, string>)['x-nova-lab-id']).toBe('wireless-lab-1');

    await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
    await fireEvent.change(screen.getByTestId('wireless-member-endpoint'), {
      target: { value: '7:radio0' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const [, secondInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect((secondInit.headers as Record<string, string>)['If-Match']).toBe('4');
    const sentBody = JSON.parse(String(secondInit.body)) as { wireless_domains: WirelessDomain[] };
    const saved = sentBody.wireless_domains[0];
    expect(saved.members).toEqual([{ node_id: 7, endpoint: 'radio0' }]);
    expect(saved.mode).toBe('distance');
    expect(saved.meters_per_unit).toBe(0.1);
    expect(get(labState).revision).toBe(5);
  });

  it('switches a distance domain back to fixed mode without changing node coordinates', async () => {
    seedLab({
      revision: 6,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'distance',
          meters_per_unit: 0.25,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    fetchMock.mockResolvedValueOnce(
      jsonResponse(200, {
        code: 200,
        status: 'success',
        revision: 7,
        data: {
          wireless_domains: [
            {
              id: 'floor-1',
              name: 'Floor 1',
              mode: 'fixed',
              meters_per_unit: 0.25,
              members: [{ node_id: 7, endpoint: 'radio0' }],
            },
          ],
          revision: 7,
          available: get(labState).wirelessAvailable,
          status: { '7:radio0': { transport: true, frames: 2, revision: 7 } },
        },
      })
    );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.change(screen.getByTestId('wireless-domain-mode'), {
      target: { value: 'fixed' },
    });
    await fireEvent.click(screen.getByTestId('wireless-save-settings'));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(String(init.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].mode).toBe('fixed');
    expect(get(labState).nodes['7'].left).toBe(380);
    expect(get(labState).nodes['7'].top).toBe(120);
  });

  it('handles 412 revision conflict across two editors and reloads latest state', async () => {
    seedLab({
      revision: 1,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    const remoteDomains: WirelessDomain[] = [
      {
        id: 'floor-1',
        name: 'Floor 1',
        mode: 'distance',
        meters_per_unit: 0.5,
        members: [{ node_id: 7, endpoint: 'radio0' }],
      },
    ];

    fetchMock
      .mockResolvedValueOnce(
        jsonResponse(412, {
          code: 412,
          status: 'fail',
          reason: 'stale_revision',
          message: 'Lab changed elsewhere; reload and re-apply (stale revision).',
          revision: 2,
        })
      )
      .mockResolvedValueOnce(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          data: {
            wireless_domains: remoteDomains,
            revision: 2,
            available: get(labState).wirelessAvailable,
            status: { '7:radio0': { transport: true, frames: 1, revision: 2 } },
          },
        })
      );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.change(screen.getByTestId('wireless-domain-mode'), {
      target: { value: 'distance' },
    });
    await fireEvent.input(screen.getByTestId('wireless-domain-scale'), {
      target: { value: '0.2' },
    });
    await fireEvent.click(screen.getByTestId('wireless-save-settings'));

    const banner = await screen.findByTestId('wireless-conflict-banner');
    expect(banner).toHaveTextContent('revision 2');
    // Unsaved draft stays intact until the user chooses Reload latest.
    expect((screen.getByTestId('wireless-domain-scale') as HTMLInputElement).value).toBe('0.2');

    await fireEvent.click(screen.getByTestId('wireless-reload-latest'));
    await waitFor(() => expect(screen.queryByTestId('wireless-conflict-banner')).toBeNull());
    expect((screen.getByTestId('wireless-domain-scale') as HTMLInputElement).value).toBe('0.5');
    expect(get(labState).revision).toBe(2);
  });

  it('flags remote snapshot updates while editing without overwriting unsaved draft', async () => {
    seedLab({
      revision: 1,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [],
        },
      ],
    });

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.input(screen.getByTestId('wireless-domain-name'), {
      target: { value: 'Local Rename' },
    });

    labState.setWirelessSnapshot({
      wireless_domains: [
        {
          id: 'floor-1',
          name: 'Remote Rename',
          mode: 'distance',
          meters_per_unit: 0.3,
          members: [],
        },
      ],
      revision: 2,
      available: get(labState).wirelessAvailable,
      status: {},
    });
    await tick();

    expect(screen.getByTestId('wireless-conflict-banner')).toHaveTextContent('revision 2');
    expect((screen.getByTestId('wireless-domain-name') as HTMLInputElement).value).toBe(
      'Local Rename'
    );
  });

  it('enforces read-only mode and handles 403 permission refusals', async () => {
    seedLab({
      revision: 1,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    const first = render(WirelessDomains, {
      props: {
        labId: 'Shared/wireless-test.json',
        readOnly: true,
        readOnlyReason: 'Viewer access only.',
      },
    });

    expect(screen.getByTestId('wireless-readonly-banner')).toHaveTextContent('Viewer access only.');
    expect(screen.getByTestId('wireless-new-domain')).toBeDisabled();
    expect(screen.getByTestId('wireless-domain-mode')).toBeDisabled();
    expect(screen.getByTestId('wireless-select-members')).toBeEnabled();
    first.unmount();

    fetchMock.mockResolvedValueOnce(
      jsonResponse(403, {
        code: 403,
        status: 'fail',
        reason: 'session_required',
        message: 'Wireless PSK credentials are managed by a signed-in user.',
      })
    );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-member-edit-7-radio0'));
    await fireEvent.input(screen.getByTestId('wireless-member-ssid'), {
      target: { value: 'LabNet' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-channel'), {
      target: { value: '6' },
    });
    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'wpa2' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-psk'), {
      target: { value: 'Secret123' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    const errBanner = await screen.findByTestId('wireless-error-banner');
    expect(errBanner).toHaveTextContent('signed-in user');
  });

  it('surfaces unsaved layout positions and layout save failures for distance domains', async () => {
    seedLab({
      revision: 4,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'distance',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    expect(screen.queryByTestId('wireless-pending-layout')).toBeNull();

    labState.setLayoutPending([7], null);
    await tick();
    expect(screen.getByTestId('wireless-pending-layout')).toHaveTextContent(
      'Node positions are saving'
    );

    labState.setLayoutPending([7], 'Layout save failed');
    await tick();
    expect(screen.getByTestId('wireless-pending-layout')).toHaveTextContent(
      'Node positions failed to save'
    );
  });

  it('distinguishes disconnected, transport ready, estimated RSSI, guest RSSI, stale samples, sync errors, and unknown status', () => {
    const now = 1_700_000_200;
    seedLab({
      revision: 5,
      nodes: {
        '1': makeNode(1, 'N1'),
        '2': makeNode(2, 'N2'),
        '3': makeNode(3, 'N3'),
        '4': makeNode(4, 'N4'),
        '5': makeNode(5, 'N5'),
        '6': makeNode(6, 'N6'),
        '7': makeNode(7, 'N7'),
      },
      available: {
        '1': [nativeRadio],
        '2': [nativeRadio],
        '3': [nativeRadio],
        '4': [nativeRadio],
        '5': [nativeRadio],
        '6': [nativeRadio],
        '7': [nativeRadio],
      },
      domains: [
        {
          id: 'all-states',
          name: 'All states',
          mode: 'distance',
          meters_per_unit: 0.1,
          members: [
            { node_id: 1, endpoint: 'radio0' },
            { node_id: 2, endpoint: 'radio0' },
            { node_id: 3, endpoint: 'radio0' },
            { node_id: 4, endpoint: 'radio0' },
            { node_id: 5, endpoint: 'radio0' },
            { node_id: 6, endpoint: 'radio0' },
            { node_id: 7, endpoint: 'radio0' },
          ],
        },
      ],
      status: {
        '1:radio0': { transport: false, frames: 0, revision: 5 },
        '2:radio0': { transport: true, frames: 0, revision: 5 },
        '3:radio0': {
          transport: true,
          frames: 12,
          signal_dbm: -48,
          signal_source: 'vwifi',
          associated: true,
          last_frame_at: now - 5,
          revision: 5,
        },
        '4:radio0': {
          transport: true,
          frames: 20,
          signal_dbm: -42,
          signal_source: 'guest',
          last_frame_at: now - 3,
          revision: 5,
        },
        '5:radio0': {
          transport: true,
          frames: 8,
          signal_dbm: -65,
          signal_source: 'vwifi',
          last_frame_at: now - 180,
          revision: 5,
        },
        '6:radio0': {
          transport: true,
          frames: 1,
          error: 'Wireless medium control request timed out',
          revision: 3,
        },
      },
    });

    render(WirelessDomains, {
      props: {
        labId: 'Shared/wireless-test.json',
        nowSec: () => now,
      },
    });

    expect(screen.getByTestId('wireless-member-status-1-radio0')).toHaveTextContent('Disconnected');
    expect(screen.getByTestId('wireless-member-status-2-radio0')).toHaveTextContent('Transport ready');

    const estimated = screen.getByTestId('wireless-member-status-3-radio0');
    expect(estimated).toHaveTextContent('Estimated RSSI: -48 dBm (vwifi)');
    expect(estimated).not.toHaveTextContent('Associated');

    const guest = screen.getByTestId('wireless-member-status-4-radio0');
    expect(guest).toHaveTextContent('Frames received');
    expect(guest).toHaveTextContent('Guest RSSI: -42 dBm');
    expect(guest).not.toHaveTextContent('Associated');

    const stale = screen.getByTestId('wireless-member-status-5-radio0');
    expect(stale).toHaveTextContent('Stale sample');
    expect(stale).not.toHaveTextContent('Associated');

    const err = screen.getByTestId('wireless-member-status-6-radio0');
    expect(err).toHaveTextContent('Wireless medium control request timed out');
    expect(err).toHaveTextContent('Unsynced (applied rev 3, expected rev 5)');

    expect(screen.getByTestId('wireless-member-status-7-radio0')).toHaveTextContent('Unknown');
  });

  it('preserves selected domain across refresh, supports keyboard selection, and triggers multi-select on canvas', async () => {
    const domains: WirelessDomain[] = [
      { id: 'd1', name: 'Alpha', mode: 'fixed', meters_per_unit: 0.1, members: [] },
      {
        id: 'd2',
        name: 'Beta',
        mode: 'distance',
        meters_per_unit: 0.1,
        members: [
          { node_id: 7, endpoint: 'radio0' },
          { node_id: 8, endpoint: 'radio0' },
        ],
      },
    ];
    seedLab({ revision: 2, domains });
    const onSelectNodes = vi.fn();

    render(WirelessDomains, {
      props: { labId: 'Shared/wireless-test.json', onSelectNodes },
    });

    const listbox = screen.getByTestId('wireless-domain-list');
    const firstOption = screen.getByTestId('wireless-domain-option-d1');
    firstOption.focus();
    await fireEvent.keyDown(listbox, { key: 'ArrowDown' });

    expect(get(labState).selectedWirelessDomainId).toBe('d2');
    expect(screen.getByTestId('wireless-domain-option-d2')).toHaveAttribute('aria-selected', 'true');

    // A background snapshot refresh that retains d2 keeps d2 selected.
    labState.applySnapshot({
      nodes: get(labState).nodes,
      networks: {},
      topology: [],
      links: [],
      wirelessDomains: [
        domains[0],
        { ...domains[1], meters_per_unit: 0.2 },
      ],
    });
    await tick();
    expect(get(labState).selectedWirelessDomainId).toBe('d2');
    expect(screen.getByTestId('wireless-domain-option-d2')).toHaveAttribute('aria-selected', 'true');

    await fireEvent.click(screen.getByTestId('wireless-select-members'));
    expect(onSelectNodes).toHaveBeenCalledWith([7, 8]);
  });

  it('prevents deleting a non-empty domain and locks running member radio edits', async () => {
    seedLab({
      revision: 3,
      nodes: {
        '7': makeNode(7, 'AP1', 2),
        '8': makeNode(8, 'STA1', 0),
      },
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    expect(screen.getByTestId('wireless-delete-domain')).toBeDisabled();
    expect(screen.getByTestId('wireless-member-edit-7-radio0')).toBeDisabled();
    expect(screen.getByTestId('wireless-member-remove-7-radio0')).toBeDisabled();
    expect(within(screen.getByTestId('wireless-member-row-7-radio0')).getByText(/Stop node/i)).toBeVisible();
    // Mode remains editable even while member nodes are running.
    expect(screen.getByTestId('wireless-domain-mode')).toBeEnabled();
  });

  it('labWs forwards wireless_updated and layout_updated wireless_status events', () => {
    const stub = makeStubWsClient();
    const stores = createLabWsStores(stub.client);
    const events: unknown[] = [];
    const unsub = stores.onWirelessUpdate((ev) => events.push(ev));

    stub.emit('wireless_updated', {
      wireless_domains: [{ id: 'd1', name: 'D1', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
      revision: 4,
      status: { '7:radio0': { transport: true, frames: 3, revision: 4 } },
    });
    stub.emit('layout_updated', {
      node_ids: [7],
      network_ids: [],
      wireless_status: { '7:radio0': { transport: true, frames: 4, signal_dbm: -45, revision: 5 } },
    });
    unsub();

    expect(events).toHaveLength(2);
    expect(events[0]).toMatchObject({ revision: 4 });
    expect(events[1]).toMatchObject({
      wireless_status: { '7:radio0': { signal_dbm: -45, revision: 5 } },
    });
  });

  it('getWireless and putWireless map server errors to WirelessApiError', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(409, {
        code: 409,
        status: 'fail',
        reason: 'node_running',
        node_id: 7,
        message: "Stop node 'AP1' (7) before changing its wireless domain membership.",
      })
    );

    await expect(putWireless('Shared/wireless-test.json', [])).rejects.toMatchObject({
      name: 'WirelessApiError',
      statusCode: 409,
      reason: 'node_running',
      nodeId: 7,
    } satisfies Partial<WirelessApiError>);

    fetchMock.mockResolvedValueOnce(
      jsonResponse(200, {
        code: 200,
        status: 'success',
        data: { wireless_domains: [], revision: 1, available: {}, status: {} },
      })
    );
    const loaded = await getWireless('Shared/wireless-test.json');
    expect(loaded.revision).toBe(1);
  });

  it('validates SSID bytes, channel, security and WPA2 passphrase for a files profile', async () => {
    seedLab({
      revision: 2,
      domains: [{ id: 'floor-1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
      available: { '7': [securedAp] },
    });

    fetchMock.mockResolvedValue(
      jsonResponse(200, {
        code: 200,
        status: 'success',
        revision: 3,
        data: {
          wireless_domains: [
            {
              id: 'floor-1',
              name: 'Floor 1',
              mode: 'fixed',
              meters_per_unit: 0.1,
              members: [
                {
                  node_id: 7,
                  endpoint: 'radio0',
                  ssid: 'LabWifi',
                  channel: 36,
                  security: 'wpa2',
                  psk_saved: true,
                },
              ],
            },
          ],
          revision: 3,
          available: get(labState).wirelessAvailable,
          status: {},
        },
      })
    );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
    await fireEvent.change(screen.getByTestId('wireless-member-endpoint'), {
      target: { value: '7:radio0' },
    });

    await fireEvent.input(screen.getByTestId('wireless-member-ssid'), {
      target: { value: 'é'.repeat(17) },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('32 bytes');
    expect(fetchMock).not.toHaveBeenCalled();

    await fireEvent.input(screen.getByTestId('wireless-member-ssid'), {
      target: { value: 'LabWifi' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('requires a channel');

    await fireEvent.input(screen.getByTestId('wireless-member-channel'), {
      target: { value: '36' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('explicit security mode');

    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'open' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('requires WPA2-PSK security');
    expect(fetchMock).not.toHaveBeenCalled();

    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'wpa2' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-psk'), {
      target: { value: 'short7' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('8–63 printable ASCII');
    expect(fetchMock).not.toHaveBeenCalled();

    await fireEvent.input(screen.getByTestId('wireless-member-psk'), {
      target: { value: 'CorrectHorse1!' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const body = JSON.parse(String((fetchMock.mock.calls[0] as [string, RequestInit])[1].body)) as {
      wireless_domains: WirelessDomain[];
    };
    expect(body.wireless_domains[0].members[0]).toEqual({
      node_id: 7,
      endpoint: 'radio0',
      ssid: 'LabWifi',
      channel: 36,
      security: 'wpa2',
      psk: 'CorrectHorse1!',
    });
  });

  it('clears pending layout state on settled PUT /layout without false unsynced warnings after viewport-only revision bumps', async () => {
    vi.useFakeTimers();
    try {
      seedLab({
        revision: 5,
        domains: [
          {
            id: 'floor-1',
            name: 'Floor 1',
            mode: 'distance',
            meters_per_unit: 0.1,
            members: [{ node_id: 7, endpoint: 'radio0' }],
          },
        ],
        status: {
          '7:radio0': { transport: true, frames: 3, signal_dbm: -45, signal_source: 'vwifi', revision: 5 },
        },
      });

      const debouncer = createLayoutDebouncer('Shared/wireless-test.json', {
        delayMs: 200,
        versionProvider: () => get(labState).revision,
        request: async () => ({
          code: 200,
          revision: 6,
          data: {
            node_ids: [7],
            network_ids: [],
            wireless_status: {
              '7:radio0': { transport: true, frames: 4, signal_dbm: -52, signal_source: 'vwifi', revision: 6 },
            },
          },
        }),
        onApplied: (result) => {
          const payload = result as {
            revision?: number;
            data?: { wireless_status?: Record<string, WirelessEndpointStatus> };
          };
          labState.setLayoutPending(Array.from(debouncer.pendingPositionIds().nodeIds), null);
          if (typeof payload.revision === 'number') labState.setRevision(payload.revision);
          if (payload.data?.wireless_status) {
            labState.setWirelessStatus(payload.data.wireless_status, payload.revision);
          }
        },
      });

      render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

      debouncer.pushNodePosition(7, 250, 180);
      labState.setLayoutPending(Array.from(debouncer.pendingPositionIds().nodeIds), null);
      await tick();
      expect(screen.getByTestId('wireless-pending-layout')).toBeVisible();

      await vi.advanceTimersByTimeAsync(250);
      await tick();
      expect(screen.queryByTestId('wireless-pending-layout')).toBeNull();
      expect(screen.getByTestId('wireless-member-status-7-radio0')).toHaveTextContent('-52 dBm');

      // Viewport-only save bumps lab revision to 7 without changing wirelessSyncTargetRevision.
      labState.setRevision(7);
      await tick();
      expect(screen.getByTestId('wireless-member-status-7-radio0')).not.toHaveTextContent('Unsynced');
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps untouched drafts synced on remote rename, preserves drafts on failed reload, and scopes saves to original lab', async () => {
    seedLab({
      revision: 1,
      domains: [{ id: 'floor-1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
    });

    const onReloadLab = vi.fn().mockRejectedValueOnce(new Error('Reload failed'));
    const { rerender } = render(WirelessDomains, {
      props: { labId: 'Shared/wireless-test.json', onReloadLab },
    });

    // Untouched draft follows remote rename without raising false conflict.
    labState.setWirelessSnapshot({
      wireless_domains: [{ id: 'floor-1', name: 'Floor 1 Renamed', mode: 'distance', meters_per_unit: 0.2, members: [] }],
      revision: 2,
      available: get(labState).wirelessAvailable,
      status: {},
    });
    await tick();
    expect(screen.queryByTestId('wireless-conflict-banner')).toBeNull();
    expect((screen.getByTestId('wireless-domain-name') as HTMLInputElement).value).toBe('Floor 1 Renamed');

    // User edits draft, then remote update arrives and reload fails -> draft & conflict stay intact.
    await fireEvent.input(screen.getByTestId('wireless-domain-name'), {
      target: { value: 'My Unsaved Name' },
    });
    labState.setWirelessSnapshot({
      wireless_domains: [{ id: 'floor-1', name: 'Floor 1 Server', mode: 'distance', meters_per_unit: 0.2, members: [] }],
      revision: 3,
      available: get(labState).wirelessAvailable,
      status: {},
    });
    await tick();
    expect(screen.getByTestId('wireless-conflict-banner')).toBeVisible();
    await fireEvent.click(screen.getByTestId('wireless-reload-latest'));
    await waitFor(() => expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('Reload failed'));
    expect((screen.getByTestId('wireless-domain-name') as HTMLInputElement).value).toBe('My Unsaved Name');

    // Navigating away mid-save drops the stale response from the previous lab.
    const { promise: pendingSave, resolve: resolveSave } = Promise.withResolvers<Response>();
    fetchMock.mockImplementationOnce(() => pendingSave);
    await fireEvent.click(screen.getByTestId('wireless-save-settings'));
    labState.setLabId('other/lab.json');
    await rerender({ labId: 'other/lab.json' });
    resolveSave(
      jsonResponse(200, {
        code: 200,
        status: 'success',
        revision: 9,
        data: {
          wireless_domains: [{ id: 'stale', name: 'Stale', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
          revision: 9,
          available: {},
          status: {},
        },
      })
    );
    await tick();
    expect(get(labState).labId).toBe('other/lab.json');
    expect(get(labState).wirelessDomains).toEqual([]);
  });

  it('keeps member form bound when original domain is deleted, and periodically refreshes status and ages samples', async () => {
    vi.useFakeTimers();
    try {
      let now = 1_700_000_000;
      seedLab({
        revision: 1,
        domains: [
          { id: 'd1', name: 'D1', mode: 'fixed', meters_per_unit: 0.1, members: [] },
          {
            id: 'd2',
            name: 'D2',
            mode: 'fixed',
            meters_per_unit: 0.1,
            members: [{ node_id: 8, endpoint: 'radio0' }],
          },
        ],
        status: {
          '8:radio0': {
            transport: true,
            frames: 5,
            signal_dbm: -44,
            signal_source: 'vwifi',
            last_frame_at: now - 10,
            revision: 1,
          },
        },
      });

      fetchMock.mockResolvedValue(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          data: {
            wireless_domains: [
              { id: 'd1', name: 'D1', mode: 'fixed', meters_per_unit: 0.1, members: [] },
              {
                id: 'd2',
                name: 'D2',
                mode: 'fixed',
                meters_per_unit: 0.1,
                members: [{ node_id: 8, endpoint: 'radio0' }],
              },
            ],
            revision: 1,
            available: get(labState).wirelessAvailable,
            status: {
              '8:radio0': {
                transport: true,
                frames: 6,
                signal_dbm: -47,
                signal_source: 'vwifi',
                last_frame_at: 1_699_999_990,
                revision: 1,
              },
            },
          },
        })
      );

      render(WirelessDomains, {
        props: {
          labId: 'Shared/wireless-test.json',
          nowSec: () => now,
          pollIntervalMs: 5000,
          tickIntervalMs: 5000,
        },
      });

      await fireEvent.click(screen.getByTestId('wireless-domain-option-d2'));
      expect(screen.getByTestId('wireless-domain-option-d2')).toHaveTextContent('1 with recent traffic');

      // Advance time > 60s so periodic poll fetches updated frames AND sample ages into Stale sample.
      now += 80;
      await vi.advanceTimersByTimeAsync(5000);
      await tick();

      expect(fetchMock).toHaveBeenCalledWith(
        '/api/labs/Shared/wireless-test.json/wireless',
        expect.objectContaining({ method: 'GET' })
      );
      expect(screen.getByTestId('wireless-member-status-8-radio0')).toHaveTextContent('Stale sample');
      expect(screen.getByTestId('wireless-domain-option-d2')).not.toHaveTextContent('1 with recent traffic');

      // Open Add radio on d1, then another editor deletes d1 -> submit is blocked, never mutating d2.
      await fireEvent.click(screen.getByTestId('wireless-domain-option-d1'));
      await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
      labState.setWirelessSnapshot({
        wireless_domains: [
          {
            id: 'd2',
            name: 'D2',
            mode: 'fixed',
            meters_per_unit: 0.1,
            members: [{ node_id: 8, endpoint: 'radio0' }],
          },
        ],
        revision: 2,
        available: get(labState).wirelessAvailable,
        status: {},
      });
      await tick();

      expect(screen.getByTestId('wireless-conflict-banner')).toHaveTextContent('removed in another session');
      expect(screen.getByTestId('wireless-member-submit')).toBeDisabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('tracks wirelessRevision separately from unrelated lab revision bumps and preserves exact SSID bytes', async () => {
    seedLab({
      revision: 5,
      domains: [
        {
          id: 'floor-1',
          name: 'Floor 1',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0' }],
        },
      ],
    });

    // Unrelated network delete advances lab revision from 5 to 7 without refreshing wireless domains.
    labState.setRevision(7);
    expect(get(labState).revision).toBe(7);
    expect(get(labState).wirelessRevision).toBe(5);

    fetchMock.mockResolvedValueOnce(
      jsonResponse(200, {
        code: 200,
        status: 'success',
        revision: 8,
        data: {
          wireless_domains: [
            {
              id: 'floor-1',
              name: 'Floor 1',
              mode: 'fixed',
              meters_per_unit: 0.1,
              members: [
                {
                  node_id: 7,
                  endpoint: 'radio0',
                  ssid: ' Corp WiFi ',
                  channel: 11,
                  security: 'open',
                },
              ],
            },
          ],
          revision: 8,
          available: get(labState).wirelessAvailable,
          status: {},
        },
      })
    );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.click(screen.getByTestId('wireless-member-edit-7-radio0'));
    await fireEvent.input(screen.getByTestId('wireless-member-ssid'), {
      target: { value: ' Corp WiFi ' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-channel'), {
      target: { value: '11' },
    });
    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'open' },
    });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>)['If-Match']).toBe('5');
    const body = JSON.parse(String(init.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members[0].ssid).toBe(' Corp WiFi ');
  });

  it('isolates settings drafts per domain and does not rebase stale member drafts when discarding settings', async () => {
    seedLab({
      revision: 1,
      domains: [
        {
          id: 'd1',
          name: 'Alpha',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0', ssid: 'S1', channel: 1, security: 'wpa2', psk_saved: true }],
        },
        {
          id: 'd2',
          name: 'Beta',
          mode: 'distance',
          meters_per_unit: 0.2,
          members: [],
        },
      ],
    });

    fetchMock.mockResolvedValueOnce(
      jsonResponse(412, {
        code: 412,
        status: 'fail',
        reason: 'stale_revision',
        message: 'Lab changed elsewhere; reload and re-apply (stale revision).',
        revision: 2,
      })
    );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    // Edit Alpha's name, then switch to Beta: Beta keeps its own values.
    await fireEvent.input(screen.getByTestId('wireless-domain-name'), {
      target: { value: 'Alpha Edited' },
    });
    await fireEvent.click(screen.getByTestId('wireless-domain-option-d2'));
    expect((screen.getByTestId('wireless-domain-name') as HTMLInputElement).value).toBe('Beta');

    // Switch back to Alpha: Alpha's draft survived; open member edit at rev 1.
    await fireEvent.click(screen.getByTestId('wireless-domain-option-d1'));
    expect((screen.getByTestId('wireless-domain-name') as HTMLInputElement).value).toBe('Alpha Edited');
    await fireEvent.click(screen.getByTestId('wireless-member-edit-7-radio0'));
    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'open' },
    });

    // Remote member update arrives at rev 2; discard Alpha settings only.
    labState.setWirelessSnapshot({
      wireless_domains: [
        {
          id: 'd1',
          name: 'Alpha',
          mode: 'fixed',
          meters_per_unit: 0.1,
          members: [{ node_id: 7, endpoint: 'radio0', ssid: 'S1-new', channel: 6, security: 'wpa2', psk_saved: true }],
        },
        { id: 'd2', name: 'Beta', mode: 'distance', meters_per_unit: 0.2, members: [] },
      ],
      revision: 2,
      available: get(labState).wirelessAvailable,
      status: {},
    });
    await tick();

    await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(screen.getByTestId('wireless-conflict-banner')).toHaveTextContent('revision 2');

    // Submitting stale member form still sends base rev 1, not rebased rev 2.
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>)['If-Match']).toBe('1');
  });

  it('omits an assigned Ethernet NIC while offering a free NIC and a serial radio', async () => {
    seedLab({
      domains: [
        { id: 'd1', name: 'Existing', mode: 'fixed', meters_per_unit: 0.1, members: [{ node_id: 7, endpoint: 'radio0' }] },
        { id: 'd2', name: 'Target', mode: 'fixed', meters_per_unit: 0.1, members: [] },
      ],
      available: {
        '7': [
          filesAp,
          { ...filesAp, id: 'same-nic', transport: 'wasm', receive: 'guest' },
          { ...filesAp, id: 'free-nic', interface_index: 1 },
          { ...nativeRadio, id: 'serial', profile: 'template:serial-radio@1', transport: 'wasm', attachment: 'virtio-serial' },
        ],
      },
    });

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-domain-option-d2'));
    await fireEvent.click(screen.getByRole('button', { name: 'Add radio' }));

    const radio = screen.getByRole('combobox', { name: 'Radio endpoint' });
    expect(within(radio).getAllByRole('option').map((option) => (option as HTMLOptionElement).value)).toEqual(['7:free-nic', '7:serial']);
  });

  it('uses the serial AP profile capabilities to preview and save guest configuration', async () => {
    const available = {
      '7': [filesAp],
      '9': [{
        ...channelAp,
        profile: 'template:serial-radio@1',
        transport: 'wasm',
        attachment: 'virtio-serial',
        receive: 'guest',
        interface_index: undefined,
        frequency: undefined,
      }],
    } satisfies Record<string, WirelessEndpoint[]>;
    const domain = { id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [] } satisfies WirelessDomain;
    seedLab({
      revision: 3,
      nodes: { '7': makeNode(7, 'Secure AP'), '9': makeNode(9, 'Channel AP') },
      available,
      domains: [domain],
    });
    fetchMock.mockResolvedValue(jsonResponse(200, {
      code: 200,
      status: 'success',
      data: {
        wireless_domains: [{ ...domain, members: [{ node_id: 9, endpoint: 'radio0', ssid: 'Lab Guest', channel: 6 }] }],
        revision: 4,
        available,
        status: {},
      },
    }));

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
    await fireEvent.input(screen.getByLabelText('SSID'), { target: { value: 'Standalone' } });
    await fireEvent.input(screen.getByLabelText(/^Channel/), { target: { value: '36' } });
    expect(screen.getByTestId('wireless-member-seed-preview')).toHaveTextContent('Guest configuration requested');

    await fireEvent.change(screen.getByLabelText('Radio endpoint'), { target: { value: '9:radio0' } });
    expect(screen.getByLabelText('SSID')).toHaveValue('');
    expect(screen.queryByLabelText(/^Security/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/^Channel/)).toHaveValue(null);
    expect(screen.getByTestId('wireless-member-seed-preview')).toHaveTextContent('Radio only');
    await fireEvent.input(screen.getByLabelText('SSID'), { target: { value: 'Lab Guest' } });
    expect(screen.getByTestId('wireless-member-seed-preview')).toHaveTextContent('Guest configuration requested');

    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('requires a channel');
    expect(fetchMock).not.toHaveBeenCalled();
    await fireEvent.input(screen.getByLabelText(/^Channel/), { target: { value: '6' } });
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    const row = await screen.findByTestId('wireless-member-row-9-radio0');
    expect(row).toHaveTextContent('template:serial-radio@1');
    expect(row).toHaveTextContent('SSID: Lab Guest');
    const [, saveInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(String(saveInit.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members).toEqual([{ node_id: 9, endpoint: 'radio0', ssid: 'Lab Guest', channel: 6 }]);
  });

  it.each([
    ['template', false],
    ['template', true],
    ['image', false],
    ['image', true],
  ] as const)('requires a new or saved WPA2 key for a %s files profile (saved key: %s)', async (scope, saved) => {
    const available = {
      '7': [{ ...securedAp, profile: `${scope}:secured-radio@1` }],
    };
    const member = {
      node_id: 7, endpoint: 'radio0', ssid: 'LabWifi', channel: 36, security: 'wpa2',
      ...(saved ? { psk_saved: true } : {}),
    } satisfies WirelessDomainMember;
    const domain: WirelessDomain = {
      id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [member],
    };
    seedLab({ revision: 3, available, domains: [domain] });
    fetchMock.mockResolvedValue(jsonResponse(200, {
      code: 200,
      status: 'success',
      data: {
        wireless_domains: [{ ...domain, members: [{ ...member, psk_saved: true }] }],
        revision: 4,
        available,
        status: {},
      },
    }));

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    const edit = screen.getByRole('button', { name: 'Edit AP1 radio0' });
    edit.focus();
    expect(edit).toHaveFocus();
    await fireEvent.click(edit);
    const pskInput = screen.getByLabelText(/^Pre-shared key/);
    pskInput.focus();
    expect(pskInput).toHaveFocus();
    expect(pskInput).toHaveValue('');
    expect(pskInput).toHaveAttribute('aria-required', String(!saved));

    const submit = screen.getByRole('button', { name: 'Save member' });
    if (!saved) {
      await fireEvent.click(submit);
      expect(screen.getByTestId('wireless-error-banner')).toHaveTextContent('requires a passphrase');
      expect(fetchMock).not.toHaveBeenCalled();
      await fireEvent.input(pskInput, { target: { value: 'CorrectHorse1!' } });
    }
    await fireEvent.click(submit);

    expect(await screen.findByTestId('wireless-member-row-7-radio0')).toHaveTextContent('PSK saved');
    const [, saveInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(String(saveInit.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members).toEqual([
      saved ? member : { ...member, psk: 'CorrectHorse1!' },
    ]);
  });

  it('keeps the frame and automatic membership when saving an unchanged radio in advanced settings', async () => {
    const domain: WirelessDomain = {
      id: 'floor', name: 'Floor', mode: 'fixed', meters_per_unit: 0.1,
      area: { left: 400, top: 100, width: 200, height: 160 },
      members: [{ node_id: 8, endpoint: 'radio0', auto: true }],
    };
    seedLab({ revision: 3, domains: [domain] });
    fetchMock.mockResolvedValue(jsonResponse(200, {
      code: 200, status: 'success',
      data: { wireless_domains: [domain], revision: 4, available: { '8': [nativeRadio] }, status: {} },
    }));
    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-member-edit-8-radio0'));
    await fireEvent.click(screen.getByRole('button', { name: 'Save member' }));
    const [, submit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(String(submit.body)).wireless_domains).toEqual([domain]);
  });

  it('disables file rendering when clearing SSID while retaining channel, security and the saved key', async () => {
    const domain: WirelessDomain = {
      id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1,
      members: [{ node_id: 7, endpoint: 'radio0', ssid: 'LabWifi', channel: 36, security: 'wpa2', psk_saved: true }],
    };
    seedLab({ revision: 3, domains: [domain] });
    fetchMock.mockResolvedValue(jsonResponse(200, {
      code: 200,
      status: 'success',
      data: {
        wireless_domains: [{ ...domain, members: [{ node_id: 7, endpoint: 'radio0', channel: 36, security: 'wpa2', psk_saved: true }] }],
        revision: 4,
        available: get(labState).wirelessAvailable,
        status: {},
      },
    }));

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-member-edit-7-radio0'));
    await fireEvent.input(screen.getByLabelText('SSID'), { target: { value: '' } });
    expect(screen.getByTestId('wireless-member-seed-preview')).toHaveTextContent('Radio only');
    expect(screen.getByLabelText(/^Pre-shared key/)).toHaveAttribute('aria-required', 'false');
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    const row = await screen.findByTestId('wireless-member-row-7-radio0');
    expect(row).toHaveTextContent('Radio only');
    expect(row).toHaveTextContent('PSK saved');
    const [, saveInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(String(saveInit.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members).toEqual([
      { node_id: 7, endpoint: 'radio0', channel: 36, security: 'wpa2', psk_saved: true },
    ]);
  });

  it('adds a radio-only AP without sending seed fields or touching the other radio’s saved key', async () => {
    const available = {
      '7': [securedAp],
      '9': [nativeRadio],
    };
    const domain: WirelessDomain = {
      id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1,
      members: [{ node_id: 7, endpoint: 'radio0', ssid: 'LabWifi', channel: 36, security: 'wpa2', psk_saved: true }],
    };
    seedLab({
      revision: 3,
      nodes: { '7': makeNode(7, 'Standalone AP'), '9': makeNode(9, 'Radio-only AP') },
      available,
      domains: [domain],
    });
    fetchMock.mockResolvedValue(jsonResponse(200, {
      code: 200,
      status: 'success',
      data: {
        wireless_domains: [{ ...domain, members: [...domain.members, { node_id: 9, endpoint: 'radio0' }] }],
        revision: 4,
        available,
        status: {},
      },
    }));

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });
    await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
    expect(screen.getByTestId('wireless-member-seed-preview')).toHaveTextContent('Radio only');
    for (const label of [/^SSID/, /^Channel/, /^Security/, /^Pre-shared key/]) {
      expect(screen.queryByLabelText(label)).not.toBeInTheDocument();
    }
    await fireEvent.click(screen.getByTestId('wireless-member-submit'));

    const row = await screen.findByTestId('wireless-member-row-9-radio0');
    expect(row).toHaveTextContent('builtin:vwifi-ath9k@1');
    expect(row).toHaveTextContent('Radio only');
    const [, saveInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(String(saveInit.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members).toEqual([
      { node_id: 7, endpoint: 'radio0', ssid: 'LabWifi', channel: 36, security: 'wpa2', psk_saved: true },
      { node_id: 9, endpoint: 'radio0' },
    ]);
  });

  it('clears credentials when switching profiles and preserves the new draft on status refresh', async () => {
    seedLab({
      revision: 3,
      nodes: {
        '7': makeNode(7, 'AP1'),
        '9': makeNode(9, 'AP2'),
      },
      available: {
        '7': [securedAp],
        '9': [channelAp],
      },
      domains: [{ id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
    });

    fetchMock
      .mockResolvedValueOnce(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          data: {
            wireless_domains: [{ id: 'd1', name: 'Floor 1', mode: 'fixed', meters_per_unit: 0.1, members: [] }],
            revision: 3,
            available: get(labState).wirelessAvailable,
            status: { '9:radio0': { transport: true, frames: 2, revision: 3 } },
          },
        })
      )
      .mockResolvedValueOnce(
        jsonResponse(200, {
          code: 200,
          status: 'success',
          revision: 4,
          data: {
            wireless_domains: [
              {
                id: 'd1',
                name: 'Floor 1',
                mode: 'fixed',
                meters_per_unit: 0.1,
                members: [{ node_id: 9, endpoint: 'radio0', ssid: 'Workshop', channel: 6 }],
              },
            ],
            revision: 4,
            available: get(labState).wirelessAvailable,
            status: {},
          },
        })
      );

    render(WirelessDomains, { props: { labId: 'Shared/wireless-test.json' } });

    await fireEvent.click(screen.getByTestId('wireless-add-member-open'));
    await fireEvent.change(screen.getByTestId('wireless-member-endpoint'), {
      target: { value: '7:radio0' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-ssid'), {
      target: { value: 'SecretAP' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-channel'), {
      target: { value: '36' },
    });
    await fireEvent.change(screen.getByTestId('wireless-member-security'), {
      target: { value: 'wpa2' },
    });
    await fireEvent.input(screen.getByTestId('wireless-member-psk'), {
      target: { value: 'SecretPass123' },
    });

    await fireEvent.change(screen.getByTestId('wireless-member-endpoint'), {
      target: { value: '9:radio0' },
    });
    expect(screen.queryByLabelText(/^Pre-shared key/)).not.toBeInTheDocument();
    await fireEvent.input(screen.getByLabelText('SSID'), { target: { value: 'Workshop' } });
    await fireEvent.input(screen.getByLabelText(/^Channel/), { target: { value: '6' } });
    await fireEvent.click(screen.getByTestId('wireless-refresh'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(screen.getByLabelText('SSID')).toHaveValue('Workshop');
    expect(screen.getByLabelText(/^Channel/)).toHaveValue(6);

    await fireEvent.click(screen.getByTestId('wireless-member-submit'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const [, saveInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    const body = JSON.parse(String(saveInit.body)) as { wireless_domains: WirelessDomain[] };
    expect(body.wireless_domains[0].members).toEqual([
      { node_id: 9, endpoint: 'radio0', ssid: 'Workshop', channel: 6 },
    ]);
  });
});
