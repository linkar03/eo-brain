// @vitest-environment happy-dom
// The drawing order of result layers, which the legend relies on. MapLibre needs WebGL: faked.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import Map from './Map';
import type { ResultLayer } from '../types';
import { cleanup, render } from '../test/fakes';

const style = vi.hoisted(() => ({ layers: [] as string[], load: () => {} }));

vi.mock('maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url', () => ({ default: '' }));
vi.mock('@mapbox/mapbox-gl-draw', () => ({ default: class {} }));
vi.mock('maplibre-gl', () => ({
  setWorkerUrl: () => {},
  NavigationControl: class {},
  Map: class {
    on(type: string, listener: () => void) { if (type === 'load') style.load = listener; }
    addControl() {}
    getContainer() { return document.createElement('div'); }
    addSource() {}
    getSource() { return undefined; }
    addLayer(layer: { id: string }) { style.layers.push(layer.id); }   // no beforeId: on top
    getLayer(id: string) { return style.layers.includes(id) ? {} : undefined; }
    setLayoutProperty() {}
    setPaintProperty() {}
    getStyle() { return { layers: style.layers.map(id => ({ id })), sources: {} }; }
    remove() {}
  },
}));

afterEach(cleanup);

const layer = (id: string): ResultLayer =>
  ({ id, tileUrl: '/t', bbox: [1, 2, 3, 4], algorithm: 'ndvi', createdAt: '', visible: true });
const map = (ids: string[]) => (
  <Map resultLayers={ids.map(layer)} selectedBBox={null} baseLayer="osm" onBBoxSelected={() => {}} onDrawState={() => {}} />
);

describe('Map', () => {
  it("draws the list's first layer on top, whether layers arrive together or one by one", () => {
    style.layers = [];
    const view = render(map(['b', 'a']));
    act(() => style.load());
    expect(style.layers).toEqual(['raster-layer-a', 'raster-layer-b']);
    view.rerender(map(['c', 'b', 'a']));
    expect(style.layers[style.layers.length - 1]).toBe('raster-layer-c');
  });
});
