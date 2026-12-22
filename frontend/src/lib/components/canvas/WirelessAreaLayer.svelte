<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { useSvelteFlow, ViewportPortal, type XYPosition } from '@xyflow/svelte';
  import type { WirelessArea, WirelessDomain } from '$lib/types';

  export let domains: WirelessDomain[];
  export let drawing: boolean;
  export let readOnly: boolean;
  export let onDraw: (area: WirelessArea) => void;
  export let onEdit: (domainId: string) => void;
  export let onChange: (domainId: string, area: WirelessArea) => void;
  export let onCancel: () => void;
  export let preview: WirelessArea | null = null;

  type Operation = { kind: 'draw' } | { kind: 'move' | 'resize'; id: string; original: WirelessArea };
  type Gesture = {
    operation: Operation;
    target: HTMLButtonElement;
    pointerId: number;
    origin: XYPosition;
    clientX: number;
    clientY: number;
    moved: boolean;
  };

  const MIN_SIZE = 24;
  const DRAG_THRESHOLD = 4;
  const { screenToFlowPosition, viewport } = useSvelteFlow();
  let drawSurface: HTMLButtonElement | undefined;
  let gesture: Gesture | null = null;
  let gesturePreview: WirelessArea | null = null;
  let ignorePointerClick = false;

  $: operation = gesture?.operation;
  $: draft = operation?.kind === 'draw' ? gesturePreview : preview;
  $: if (drawSurface) drawSurface.focus({ preventScroll: true });
  $: if (gesture && (readOnly || !isCurrent(gesture.operation, drawing, domains))) discardGesture();

  function sameArea(area: WirelessArea | undefined, other: WirelessArea) {
    return area !== undefined && area.left === other.left && area.top === other.top &&
      area.width === other.width && area.height === other.height;
  }

  function isCurrent(operation: Operation, drawing: boolean, domains: WirelessDomain[]) {
    return operation.kind === 'draw' ? drawing : !drawing &&
      sameArea(domains.find((domain) => domain.id === operation.id)?.area, operation.original);
  }

  function flowPoint(x: number, y: number) {
    return screenToFlowPosition({ x, y }, { snapToGrid: false });
  }

  function beginGesture(event: PointerEvent & { currentTarget: HTMLButtonElement }, operation: Operation) {
    if (readOnly || gesture || event.button !== 0) return;
    event.stopPropagation();
    const { currentTarget: target, pointerId, clientX, clientY } = event;
    target.setPointerCapture(pointerId);
    ignorePointerClick = false;
    gesture = { operation, target, pointerId, origin: flowPoint(clientX, clientY), clientX, clientY, moved: false };
  }

  function areaAt(active: Gesture, event: PointerEvent): WirelessArea | null {
    const { clientX, clientY } = event;
    active.moved ||= Math.max(Math.abs(clientX - active.clientX), Math.abs(clientY - active.clientY)) >= DRAG_THRESHOLD;
    if (!active.moved) return null;

    const { origin, operation } = active;
    const end = flowPoint(clientX, clientY);
    if (operation.kind === 'draw') {
      const x0 = Math.round(origin.x), y0 = Math.round(origin.y);
      const x1 = Math.round(end.x), y1 = Math.round(end.y);
      return {
        left: Math.min(x0, x1), top: Math.min(y0, y1),
        width: Math.abs(x1 - x0), height: Math.abs(y1 - y0)
      };
    }

    const { original } = operation;
    const dx = Math.round(end.x - origin.x), dy = Math.round(end.y - origin.y);
    return operation.kind === 'move'
      ? { ...original, left: original.left + dx, top: original.top + dy }
      : {
          ...original,
          width: Math.max(Math.min(MIN_SIZE, original.width), original.width + dx),
          height: Math.max(Math.min(MIN_SIZE, original.height), original.height + dy)
        };
  }

  function clearGesture() {
    const active = gesture;
    gesture = null;
    gesturePreview = null;
    if (active?.target.hasPointerCapture(active.pointerId)) {
      active.target.releasePointerCapture(active.pointerId);
    }
  }

  function discardGesture() {
    ignorePointerClick = true;
    clearGesture();
  }

  function movePointer(event: PointerEvent) {
    if (gesture?.pointerId === event.pointerId) gesturePreview = areaAt(gesture, event);
  }

  function finishPointer(event: PointerEvent) {
    const active = gesture;
    if (active?.pointerId !== event.pointerId) return;
    const area = areaAt(active, event);
    ignorePointerClick = active.moved;
    clearGesture();
    const { operation } = active;
    if (!area || readOnly || !isCurrent(operation, drawing, domains)) return;
    if (operation.kind === 'draw') {
      if (area.width >= MIN_SIZE && area.height >= MIN_SIZE) onDraw(area);
    } else if (!sameArea(area, operation.original)) {
      onChange(operation.id, area);
    }
  }

  function cancel() {
    discardGesture();
    if (drawing && !readOnly) onCancel();
  }

  function cancelPointer(event: PointerEvent) {
    if (gesture?.pointerId === event.pointerId) cancel();
  }

  function handleKey(event: KeyboardEvent) {
    if (event.key !== 'Escape' || (!gesture && (!drawing || readOnly))) return;
    event.preventDefault();
    event.stopPropagation();
    cancel();
  }

  function activateArea(event: MouseEvent, id: string) {
    if (!drawing && !readOnly && !gesture && (event.detail === 0 || !ignorePointerClick)) onEdit(id);
  }

  function placeDefault(event: MouseEvent & { currentTarget: HTMLButtonElement }) {
    if (!drawing || readOnly || gesture || event.detail !== 0) return;
    const bounds = event.currentTarget.getBoundingClientRect();
    const center = flowPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2);
    const width = Math.max(MIN_SIZE, Math.round(Math.min(320, bounds.width * 0.66) / $viewport.zoom));
    const height = Math.max(MIN_SIZE, Math.round(Math.min(200, bounds.height * 0.66) / $viewport.zoom));
    onDraw({ left: Math.round(center.x - width / 2), top: Math.round(center.y - height / 2), width, height });
  }
</script>

<svelte:window
  on:pointermove={movePointer}
  on:pointerup|capture={finishPointer}
  on:pointercancel={cancelPointer}
  on:lostpointercapture={cancelPointer}
  on:blur={() => { if (gesture) cancel(); }}
  on:keydown|capture={handleKey}
/>

<ViewportPortal>
  <div class="area-layer" style:--inverse-zoom={1 / $viewport.zoom}>
    {#each domains as domain (domain.id)}
      {#if domain.area}
        {@const editing = operation?.kind !== 'draw' && operation?.id === domain.id}
        {@const area = (editing && gesturePreview) || domain.area}
        <div
          class="area"
          class:preview={editing && gesturePreview !== null}
          data-wireless-area={domain.id}
          style:left="{area.left}px"
          style:top="{area.top}px"
          style:width="{area.width}px"
          style:height="{area.height}px"
        >
          {#if readOnly || drawing}
            <span class="area-title">{domain.name}</span>
          {:else}
            <button
              type="button"
              class="area-title nopan nodrag"
              aria-label="Edit wireless area {domain.name}"
              title="Edit wireless area or drag to move"
              on:pointerdown={(event) => beginGesture(event, { kind: 'move', id: domain.id, original: area })}
              on:click|stopPropagation={(event) => activateArea(event, domain.id)}
            >{domain.name}</button>
            <button
              type="button"
              class="area-resize nopan nodrag"
              aria-label="Resize wireless area {domain.name}"
              title="Drag to resize or click to edit size"
              on:pointerdown={(event) => beginGesture(event, { kind: 'resize', id: domain.id, original: area })}
              on:click|stopPropagation={(event) => activateArea(event, domain.id)}
            ></button>
          {/if}
        </div>
      {/if}
    {/each}
    {#if draft}
      <div
        class="area preview"
        data-testid="wireless-area-preview"
        aria-hidden="true"
        style:left="{draft.left}px"
        style:top="{draft.top}px"
        style:width="{draft.width}px"
        style:height="{draft.height}px"
      ></div>
    {/if}
  </div>
</ViewportPortal>

{#if drawing && !readOnly}
  <button
    type="button"
    class="draw-surface nopan nodrag"
    data-testid="wireless-area-draw-surface"
    aria-label="Draw wireless area: drag, or press Enter to place or Escape to cancel"
    bind:this={drawSurface}
    on:pointerdown={(event) => beginGesture(event, { kind: 'draw' })}
    on:click|stopPropagation={placeDefault}
  >
    <span class="draw-hint">Drag to draw · Enter to place · Esc to cancel</span>
  </button>
{/if}

<style>
  .area-layer {
    --area-ink: color-mix(in srgb, var(--accent) 75%, var(--card-canvas-name-fg));
    position: absolute;
    inset: 0;
    pointer-events: none;
  }

  .area {
    position: absolute;
    outline: calc(1.5px * var(--inverse-zoom)) dotted var(--area-ink);
    background: color-mix(in srgb, var(--accent) 6%, transparent);
    border-radius: calc(4px * var(--inverse-zoom));
  }

  .area.preview {
    outline-style: dashed;
    background: color-mix(in srgb, var(--accent) 12%, transparent);
  }

  .area-title,
  .area-resize {
    position: absolute;
    transform: scale(var(--inverse-zoom));
    user-select: none;
  }

  .area-title,
  .draw-hint {
    border: 1px solid var(--card-canvas-border);
    border-radius: 4px;
    background: var(--card-canvas-bg);
    color: var(--card-canvas-name-fg);
    padding: 4px 8px;
    font-size: 12px;
    line-height: 1.4;
  }

  .area-title {
    bottom: 100%;
    left: 0;
    margin-bottom: calc(3px * var(--inverse-zoom));
    transform-origin: bottom left;
    display: inline-flex;
    align-items: center;
    min-height: 28px;
    width: max-content;
    max-width: min(16rem, 70vw);
    overflow-wrap: anywhere;
    text-align: left;
    border-color: var(--area-ink);
  }

  button.area-title,
  .area-resize {
    pointer-events: auto;
    touch-action: none;
  }

  button.area-title {
    cursor: grab;
  }

  button.area-title:active {
    cursor: grabbing;
  }

  button.area-title:hover,
  .area-resize:hover {
    background: var(--card-canvas-bg-hover);
  }

  .area-resize {
    top: 100%;
    left: 100%;
    transform-origin: top left;
    width: 28px;
    height: 28px;
    border-radius: 4px;
    cursor: nwse-resize;
  }

  .area-resize::after {
    content: '';
    position: absolute;
    inset: 2px auto auto 2px;
    width: 10px;
    height: 10px;
    border-right: 2px solid var(--area-ink);
    border-bottom: 2px solid var(--area-ink);
  }

  .area-title:focus-visible,
  .area-resize:focus-visible,
  .draw-surface:focus-visible .draw-hint {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .draw-surface {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    /* A sibling above the flow renderer, below its floating panels. */
    z-index: 4;
    background: transparent;
    cursor: crosshair;
    touch-action: none;
    outline: none;
  }

  .draw-hint {
    position: absolute;
    top: 3rem;
    left: 50%;
    transform: translateX(-50%);
    width: max-content;
    max-width: calc(100% - 2rem);
    pointer-events: none;
  }
</style>
