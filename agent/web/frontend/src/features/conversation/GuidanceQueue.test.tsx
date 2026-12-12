import { expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { GuidanceQueue } from './GuidanceQueue';

const first = { messageId: 'first', content: 'earlier request' };
const second = { messageId: 'second', content: 'later correction', urgent: true };
const render = (busy: boolean, actions?: Map<string, { action: 'withdraw' }>) => renderToStaticMarkup(
  <GuidanceQueue items={[first, second]} disabled={false} busy={busy} actions={actions} onWithdraw={vi.fn()} onExpedite={vi.fn()} />,
);

it('keeps FIFO order and exposes withdrawal only on the non-urgent card', () => {
  const html = render(true);
  expect(html.indexOf('earlier request')).toBeLessThan(html.indexOf('later correction'));
  expect(html.match(/>撤回</g)).toHaveLength(1);
  expect(html.match(/>立即引导</g)).toHaveLength(1);
  expect(html).toContain('已请求立即引导');
});

it('offers withdrawal while idle and retains the row while awaiting confirmation', () => {
  const html = render(false, new Map([['first', { action: 'withdraw' }]]));
  expect(html).not.toContain('>立即引导<');
  expect(html).toContain('earlier request');
  expect(html).toContain('disabled=""');
  expect(html).toContain('撤回中…');
});
