// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { WirelessDomain } from '$lib/types';
import WirelessAreaLayer from '$lib/components/canvas/WirelessAreaLayer.svelte';
import SlotStub from './mocks/SlotStub.svelte';

vi.mock('@xyflow/svelte', () => ({
  get ViewportPortal() { return SlotStub; },
  useSvelteFlow: () => ({
    viewport,
    screenToFlowPosition: ({ x, y }: { x: number; y: number }) => ({
      x: (x - 40) / 2,
      y: (y - 60) / 2
    })
  })
}));

const viewport = writable({ x: 40, y: 60, zoom: 2 });
const domain: WirelessDomain = {
  id: 'west',
  name: 'West wing',
  mode: 'fixed',
  meters_per_unit: 1,
  members: [],
  area: { left: 20, top: 30, width: 100, height: 80 }
};

afterEach(cleanup);

function pointer(element: HTMLElement, type: string, x: number, y: number) {
  const event = new MouseEvent(type, { bubbles: true, button: 0, clientX: x, clientY: y });
  Object.defineProperty(event, 'pointerId', { value: 1 });
  return fireEvent(element, event);
}

function captureTarget(element: HTMLElement) {
  Object.assign(element, { setPointerCapture: vi.fn(), hasPointerCapture: () => false });
  return element;
}

function showLayer(drawing: boolean, readOnly = false) {
  const onDraw = vi.fn(), onEdit = vi.fn(), onChange = vi.fn(), onCancel = vi.fn();
  render(WirelessAreaLayer, {
    domains: [domain], drawing, readOnly, onDraw, onEdit, onChange, onCancel
  });
  return { onDraw, onEdit, onChange, onCancel };
}

describe('WirelessAreaLayer', () => {
  it('submits a reversed drag once in world coordinates at 2× zoom', async () => {
    const { onDraw } = showLayer(true);
    const pane = captureTarget(screen.getByTestId('wireless-area-draw-surface'));

    await pointer(pane, 'pointerdown', 340, 340);
    await pointer(pane, 'pointermove', 180, 140);
    expect(onDraw).not.toHaveBeenCalled();
    await pointer(pane, 'pointerup', 180, 140);

    expect(onDraw.mock.calls).toEqual([[{ left: 70, top: 40, width: 80, height: 100 }]]);
  });

  it('focuses the drawing surface for keyboard placement centered in the pane', async () => {
    const { onDraw } = showLayer(true);
    const pane = screen.getByRole('button', { name: /^Draw wireless area/ });
    vi.spyOn(pane, 'getBoundingClientRect').mockReturnValue(new DOMRect(40, 60, 800, 500));

    expect(pane).toHaveFocus();
    await fireEvent.click(pane);

    expect(onDraw.mock.calls).toEqual([[{ left: 120, top: 75, width: 160, height: 100 }]]);
  });

  it('keeps drawing available after a drag too narrow to create an area', async () => {
    const { onDraw, onCancel } = showLayer(true);
    const pane = captureTarget(screen.getByTestId('wireless-area-draw-surface'));

    await pointer(pane, 'pointerdown', 120, 140);
    await pointer(pane, 'pointerup', 130, 260);

    expect(onDraw).not.toHaveBeenCalled();
    expect(onCancel).not.toHaveBeenCalled();
  });

  it.each(['Escape', 'pointercancel'])('discards a preview on %s without submitting', async (cause) => {
    const { onDraw, onCancel } = showLayer(true);
    const pane = captureTarget(screen.getByTestId('wireless-area-draw-surface'));

    await pointer(pane, 'pointerdown', 120, 140);
    await pointer(pane, 'pointermove', 280, 260);
    if (cause === 'Escape') await fireEvent.keyDown(window, { key: cause });
    else await pointer(pane, cause, 280, 260);
    await pointer(pane, 'pointerup', 280, 260);

    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onDraw).not.toHaveBeenCalled();
  });

  it('moves the box without opening its editor after dragging its title', async () => {
    const { onChange, onEdit } = showLayer(false);
    const title = captureTarget(screen.getByRole('button', { name: 'Edit wireless area West wing' }));

    await pointer(title, 'pointerdown', 80, 100);
    await pointer(title, 'pointermove', 120, 80);
    expect(onChange).not.toHaveBeenCalled();
    await pointer(title, 'pointerup', 140, 80);
    await fireEvent.click(title, { detail: 1 });

    expect(onChange.mock.calls).toEqual([['west', { left: 50, top: 20, width: 100, height: 80 }]]);
    expect(onEdit).not.toHaveBeenCalled();
  });

  it('shrinks without flipping over the fixed upper-left corner', async () => {
    const { onChange } = showLayer(false);
    const handle = captureTarget(screen.getByRole('button', { name: 'Resize wireless area West wing' }));

    await pointer(handle, 'pointerdown', 280, 280);
    await pointer(handle, 'pointerup', 20, 240);

    expect(onChange.mock.calls).toEqual([['west', { left: 20, top: 30, width: 24, height: 60 }]]);
  });

  it('opens the editor when the native title button is activated without a pointer', async () => {
    const { onEdit } = showLayer(false);
    await fireEvent.click(screen.getByRole('button', { name: 'Edit wireless area West wing' }));

    expect(onEdit.mock.calls).toEqual([['west']]);
  });

  it('shows the inspector draft in world coordinates without adding edit controls', () => {
    render(WirelessAreaLayer, {
      domains: [],
      drawing: false,
      readOnly: true,
      preview: { left: -80, top: 100, width: 200, height: 140 },
      onDraw: vi.fn(),
      onEdit: vi.fn(),
      onChange: vi.fn(),
      onCancel: vi.fn()
    });

    expect(screen.getByTestId('wireless-area-preview')).toHaveStyle({
      left: '-80px', top: '100px', width: '200px', height: '140px'
    });
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('renders an area without editable controls or a drawing surface in a locked view', () => {
    showLayer(true, true);

    expect(screen.getByText('West wing')).toBeVisible();
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByTestId('wireless-area-draw-surface')).toBeNull();
  });
});
