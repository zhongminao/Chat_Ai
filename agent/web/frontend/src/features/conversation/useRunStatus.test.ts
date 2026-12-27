import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useRunStatus } from './useRunStatus';

const hooks = vi.hoisted(() => ({
  state: undefined as unknown,
  deps: undefined as unknown[] | undefined,
  effect: undefined as (() => void | (() => void)) | undefined,
  cleanup: undefined as (() => void) | undefined,
}));
vi.mock('react', () => ({
  useState(initial: unknown) {
    hooks.state ??= initial;
    return [hooks.state, (value: unknown) => { hooks.state = value; }];
  },
  useEffect(effect: () => void | (() => void), deps: unknown[]) {
    if (deps.every((value, index) => Object.is(value, hooks.deps?.[index]))) return;
    hooks.deps = deps;
    hooks.effect = effect;
  },
}));

function render(label: string | null, immediate = false) {
  const result = useRunStatus(label, immediate);
  if (hooks.effect) {
    hooks.cleanup?.();
    hooks.cleanup = hooks.effect() || undefined;
    hooks.effect = undefined;
  }
  return result;
}

beforeEach(() => {
  hooks.state = hooks.deps = hooks.effect = hooks.cleanup = undefined;
  vi.useFakeTimers();
});
afterEach(() => { hooks.cleanup?.(); vi.useRealTimers(); });

describe('run-label transitions', () => {
  const executing = '正在执行…';
  const thinking = '正在思考…';
  const tool = '正在执行工具…';

  it('shows the first label instantly and switches to the latest candidate after the dwell time', () => {
    expect(render(null)).toBeNull();
    expect(render(executing)).toBe(executing);
    vi.advanceTimersByTime(100);
    expect(render(thinking)).toBe(executing);
    vi.advanceTimersByTime(150);
    expect(render(tool)).toBe(executing);
    vi.advanceTimersByTime(149);
    expect(render(tool)).toBe(executing);
    vi.advanceTimersByTime(1);
    expect(render(tool)).toBe(tool);
    expect(render(thinking)).toBe(tool);
    vi.advanceTimersByTime(400);
    expect(render(thinking)).toBe(thinking);
  });

  it('clears immediately and cancels a change when a run ends or an action takes over', () => {
    expect(render(executing)).toBe(executing);
    expect(render(thinking)).toBe(executing);
    expect(render(null)).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
    expect(render(tool)).toBe(tool);
  });

  it('does not retain a preceding turn’s thinking label for a pending local send', () => {
    expect(render(thinking)).toBe(thinking);
    vi.advanceTimersByTime(100);
    expect(render(executing, true)).toBe(executing);
    expect(vi.getTimerCount()).toBe(0);
    expect(render(thinking)).toBe(executing);
    vi.advanceTimersByTime(400);
    expect(render(thinking)).toBe(thinking);
  });

  it('skips a brief tool state even when thinking has already been visible for a while', () => {
    expect(render(thinking)).toBe(thinking);
    vi.advanceTimersByTime(1_000);
    expect(render(tool)).toBe(thinking);
    vi.advanceTimersByTime(119);
    expect(render(thinking)).toBe(thinking);
    expect(vi.getTimerCount()).toBe(0);
    expect(render(tool)).toBe(thinking);
    vi.advanceTimersByTime(120);
    expect(render(tool)).toBe(tool);
  });
});
