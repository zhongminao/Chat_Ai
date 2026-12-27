import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { MessageList } from './MessageList';
import { conversationReducer, emptyConversation, type TextItem } from '../../state/conversation';
import type { AgentEvent } from '../../api/types';

describe('guidance delivery position', () => {
  const render = (guidance: TextItem['guidance'], busy = true) => renderToStaticMarkup(<MessageList
    items={[{ id: 'old', kind: 'text', role: 'assistant', content: 'original response' },
      { id: 'guide', kind: 'text', role: 'user', content: 'new direction', guidance }]}
    busy={busy} loading={false} assistantId="old" sessionId="test" images={[]} />);

  it('keeps queued guidance out of the transcript until delivery', () => {
    const html = render('queued');
    expect(html).not.toContain('new direction');
    expect(html.match(/run-indicator/g)).toHaveLength(1);
    expect(html).not.toContain('guidance-status');
  });

  it('moves the execution indicator after the user message only after delivery', () => {
    const html = render('applied');
    expect(html.indexOf('run-indicator')).toBeGreaterThan(html.indexOf('new direction'));
    expect(html).not.toContain('guidance-status');
  });

  it('leaves guidance in the queue card when waiting until the next run', () => {
    const html = render('queued', false);
    expect(html).not.toContain('new direction');
    expect(html).not.toContain('guidance-status');
    expect(html).not.toContain('run-indicator');
  });

  it('does not add guidance status to normal or undelivered messages', () => {
    for (const guidance of [undefined, 'undelivered'] as const) {
      const html = render(guidance, false);
      expect(html).toContain('class="message user"');
      expect(html).not.toContain('guidance-status');
      expect(html).toContain('new direction');
    }
  });
});

describe('context feedback', () => {
  it('keeps existing messages visible while reconnecting and catching up', () => {
    const html = renderToStaticMarkup(<MessageList
      items={[{ id: 'old', kind: 'text', role: 'assistant', content: 'previously received text' }]}
      busy loading assistantId="old" sessionId="test" images={[]} />);
    expect(html).toContain('previously received text');
    expect(html).not.toContain('加载会话');
    expect(html).toContain('aria-busy="true"');
  });

  it('renders progress and a quiet persistent completion marker', () => {
    for (const status of ['running', 'completed'] as const) {
      const html = renderToStaticMarkup(<MessageList items={[{ id: 'context:1', kind: 'context', status }]}
        busy={status === 'running'} loading={false} assistantId={null} sessionId="test" images={[]}
        />);
      expect(html).toContain(status === 'running' ? '正在自动压缩上下文' : '上下文已自动压缩');
      expect(html).toContain('context-marker');
      expect(html).not.toContain('正在执行');
    }
  });
});

describe('tool expansion', () => {
  it('renders command and MCP tools with readable titles and their primary target', () => {
    const html = renderToStaticMarkup(<MessageList items={[
      { id: 'tool:command', kind: 'tool', name: 'bash', status: 'completed',
        arguments: { command: 'npm run build', timeout: 30 }, result: 'built' },
      { id: 'tool:search', kind: 'tool', name: 'mcp_web_search', status: 'running',
        arguments: { query: 'robot control' } },
    ]} busy loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html).toContain('Run command');
    expect(html).toContain('command-source');
    expect(html).toContain('command-output');
    expect(html).toContain('npm run build');
    expect(html).toContain('timeout');
    expect(html).toContain('MCP · Search web');
    expect(html).toContain('robot control');
  });

  it('renders tool parameters and result underneath the clickable title in a details element', () => {
    const html = renderToStaticMarkup(<MessageList
      items={[{ id: 'tool:1', kind: 'tool', name: 'read_file', status: 'completed', arguments: { path: 'a' }, result: 'done' }]}
      busy={false} loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html).toMatch(/<details class="tool-card"><summary[^>]*>/);
    expect(html.match(/class="execution-steps"/g)).toHaveLength(1);
    expect(html.indexOf('Read file')).toBeLessThan(html.indexOf('调用参数'));
    expect(html.indexOf('调用参数')).toBeLessThan(html.indexOf('工具结果'));
  });

  it('groups adjacent tools into collapsed execution steps with the latest status', () => {
    const html = renderToStaticMarkup(<MessageList
      items={[
        { id: 'tool:1', kind: 'tool', name: 'read_file', status: 'completed', arguments: { path: 'a' }, result: 'one' },
        { id: 'tool:2', kind: 'tool', name: 'edit_file', status: 'completed', arguments: { path: 'a' }, result: 'two' },
        { id: 'tool:3', kind: 'tool', name: 'bash', status: 'running', arguments: { command: 'npm test' } },
      ]}
      busy loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html.match(/class="execution-steps"/g)).toHaveLength(1);
    expect(html.match(/class="tool-status-dot/g)).toHaveLength(3);
    expect(html.match(/class="tool-icon"/g)).toHaveLength(3);
    expect(html).toMatch(/class="tool-status completed"><span class="tool-status-dot completed"/);
    expect(html).toContain('执行步骤 · 3 个工具');
    expect(html).toContain('Run command · 执行中');
    expect(html).not.toMatch(/<details class="execution-steps" open/);
    expect(html.match(/class="tool-card"/g)).toHaveLength(3);
    expect(html).toContain('read_file');
    expect(html).toContain('edit_file');
    expect(html).toContain('bash');
  });

  it('shows that a collapsed report contains tools and renders their details inside it', () => {
    const html = renderToStaticMarkup(<MessageList items={[
      { id: 'report:4', kind: 'report', content: '报告正文', durationSeconds: 2, process: [
        { id: 'tool:1', kind: 'tool', name: 'bash', status: 'completed', arguments: { command: 'echo hello' }, result: 'tool-result-marker' },
      ] },
    ]} busy={false} loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html).toContain('执行步骤 · 1 个工具 · 用时 0 分 2 秒');
    expect(html).not.toMatch(/<details class="execution-details" open/);
    expect(html.match(/class="tool-card"/g)).toHaveLength(1);
    expect(html).toContain('echo hello');
    expect(html).toContain('tool-result-marker');
  });

  it('starts a new execution step after non-tool content', () => {
    const html = renderToStaticMarkup(<MessageList
      items={[
        { id: 'tool:1', kind: 'tool', name: 'read_file', status: 'completed' },
        { id: 'assistant:1', kind: 'text', role: 'assistant', content: '继续处理' },
        { id: 'tool:2', kind: 'tool', name: 'bash', status: 'completed' },
      ]}
      busy={false} loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html.match(/class="execution-steps"/g)).toHaveLength(2);
    expect(html.match(/class="tool-card"/g)).toHaveLength(2);
  });
});


describe('execution feedback', () => {
  it.each(['tool_call.generating', 'tool_call.delta'] as const)('ignores legacy %s as progress and waits for actual tool dispatch', (type) => {
    const seq = 1000 * 1e6;
    const forming = conversationReducer(emptyConversation(), { type: 'events', events: [
      { seq: 1, type: 'turn.started', prompt: 'start' },
      { seq: 2, time: seq, type: 'model.started', round: 0 },
      { seq: 3, time: seq * 2, type },
    ] });
    expect(forming.modelActivity).toEqual({ recovering: false, at: seq });
    const pending = conversationReducer(forming, { type: 'events', events: [
      { seq: 4, type: 'model.completed' }, { seq: 5, type: 'tool.requested', tool: 'bash', callId: 'one', arguments: {} },
    ] });
    const running = conversationReducer(pending, { type: 'events', events: [
      { seq: 6, type: 'tool.started', tool: 'bash', callId: 'one' },
    ] });
    const view = (state: typeof pending, waitingCallIds: string[] = []) => renderToStaticMarkup(<MessageList
      items={state.items} waitingCallIds={waitingCallIds} busy loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(view(pending)).not.toContain('正在执行工具…');
    expect(view(pending, ['one'])).toContain('等待审批…');
    expect(view(running)).toContain('正在执行工具…');
  });

  it('shows execution or approval text only while running', () => {
    for (const busy of [false, true]) {
      for (const waitingCallIds of [[], ['call-1']]) {
        const html = renderToStaticMarkup(<MessageList
          items={[{ id: 'user', kind: 'text', role: 'user', content: 'start' }]}
          busy={busy} loading={false} assistantId={null} sessionId="test" images={[]}
          waitingCallIds={waitingCallIds} />);
        expect(html.includes('run-indicator')).toBe(busy);
        if (busy) expect(html).toContain(waitingCallIds.length ? '等待审批…' : '正在执行…');
      }
    }
  });
});

it.each([false, true])('groups tools around a historical reasoning event (report: %s)', inReport => {
  const events: AgentEvent[] = [
    { seq: 1, type: 'turn.started', prompt: 'start' },
    { seq: 2, type: 'tool.requested', tool: 'bash', callId: 'one', arguments: {} },
    { seq: 3, type: 'reasoning.delta', text: 'historical reasoning' },
    { seq: 4, type: 'tool.requested', tool: 'bash', callId: 'two', arguments: {} },
  ];
  if (inReport) events.push({ seq: 5, type: 'report.submitted', content: 'done' });
  const { items } = conversationReducer(emptyConversation(), { type: 'events', events });
  const html = renderToStaticMarkup(<MessageList items={items} busy={!inReport} loading={false}
    assistantId={null} sessionId="test" images={[]} />);
  expect(html).not.toContain('historical reasoning');
  expect(html.match(/class="execution-steps"/g)).toHaveLength(1);
  expect(html.match(/class="tool-card"/g)).toHaveLength(2);
  if (!inReport) expect(html).toContain('正在执行…');
});


it('links replies and reports to the workspace of the displayed session', () => {
  const html = renderToStaticMarkup(<MessageList items={[
    { id: 'text:1', kind: 'text', role: 'assistant', content: '[notes](./notes.md)' },
    { id: 'report:2', kind: 'report', content: '[game](./snake.html)', process: [], durationSeconds: 1 },
  ]} busy={false} loading={false} assistantId={null} sessionId="child" images={[]} />);
  expect(html).toContain('href="/api/sessions/child/workspace/notes.md"');
  expect(html).toContain('href="/api/sessions/child/workspace/snake.html"');
});

describe('weak-network send feedback', () => {
  const pending = { id: 'a', content: '网络慢', images: [], files: [], retry: false };
  function render(props: Partial<Parameters<typeof MessageList>[0]> = {}) {
    return renderToStaticMarkup(<MessageList items={[]} busy={false} loading={false} assistantId={null}
      sessionId="test" images={[]} {...props} />);
  }

  it.each([undefined, 4])('shows neutral progress after the local bubble with or without a POST ACK (%s)', acceptedSeq => {
    const html = render({ outbox: [{ ...pending, acceptedSeq }], loading: true });
    expect(html).toContain('正在执行…');
    expect(html.indexOf('run-indicator')).toBeGreaterThan(html.indexOf('网络慢'));
    expect(html).not.toMatch(/正在思考|发送成功|已入队|重试发送|加载会话/);
  });

  it('shows the same feedback while creating a session for its first send', () => {
    expect(render({ sessionId: null, draftSending: true })).toContain('正在执行…');
    expect(render({ sessionId: null })).not.toContain('run-indicator');
  });

  it('stops showing progress on rejection, interruption, and retryable failures', () => {
    for (const fields of [{ retry: true }, { rejected: true }, { interrupted: true, retry: true }]) {
      const html = render({ outbox: [{ ...pending, ...fields }] });
      expect(html).toContain('网络慢');
      expect(html).not.toContain('run-indicator');
      expect(html.includes('aria-label="重试发送"')).toBe(Boolean(fields.retry));
    }
  });

  it('does not add progress to idle/history or queued guidance', () => {
    const queued: TextItem = { id: 'guide', kind: 'text', role: 'user', content: 'queue', guidance: 'queued' };
    expect(render({ items: [queued] })).not.toContain('run-indicator');
    const html = render({ loading: true });
    expect(html).toContain('加载会话');
    expect(html).not.toContain('run-indicator');
  });

  it('prefers the server action or model state to local sends and suppresses progress while stopping', () => {
    const props = { busy: true, modelStatus: '正在思考…', outbox: [pending] };
    const thinking = render(props);
    expect(thinking.match(/run-indicator/g)).toHaveLength(1);
    expect(thinking).toContain('正在思考…');
    expect(thinking).not.toContain('正在执行…');
    const approval = render({ ...props, waitingCallIds: ['one'] });
    expect(approval).toContain('等待审批…');
    expect(approval).not.toContain('正在思考…');
    expect(render({ ...props, stopping: true })).not.toContain('run-indicator');
  });
});

it('renders existing and live video attachments by their session IDs without exposing their paths', () => {
  const video = 'a'.repeat(32);
  const guidanceVideo = 'b'.repeat(32);
  const events: AgentEvent[] = [
    { seq: 1, type: 'turn.started', prompt: `附件：orbit.mp4，路径：/disk/attachments/${video}.mp4\n附件：notes.txt，路径：/disk/attachments/notes.txt\n\n请看视频`, videos: [video] },
    { seq: 2, type: 'guidance.applied', messageId: 'g', content: `附件：sample.mp4，路径：/disk/attachments/${guidanceVideo}.mp4`, videos: [guidanceVideo] },
  ];
  for (const state of [
    conversationReducer(emptyConversation(), { type: 'events', events }),
    conversationReducer(emptyConversation(), { type: 'history', page: { events, snapshot_seq: 2, min_seq: 1, has_more: false } }),
  ]) {
    const html = renderToStaticMarkup(<MessageList items={state.items} busy={false} loading={false}
      assistantId={null} sessionId="test/session" images={[]} />);
    expect(html).toContain('aria-label="播放视频：orbit.mp4"');
    expect(html).toContain('aria-label="播放视频：sample.mp4"');
    expect(html).toContain(`/api/sessions/test%2Fsession/files/${video}/video`);
    expect(html).toContain(`/api/sessions/test%2Fsession/files/${guidanceVideo}/video`);
    expect(html).toContain('请看视频');
    expect(html).toContain('notes.txt');
    expect(html).not.toContain(`/disk/attachments/${video}`);
    expect(html).not.toContain(`/disk/attachments/${guidanceVideo}`);
    expect(html).not.toContain('<video'); // Do not start loading media until the card approaches the viewport.
  }
});


describe('long user messages', () => {
  it('shows a bounded preview for pastes but leaves short messages unchanged', () => {
    const long = '示例'.repeat(400) + 'tail-marker';
    const html = renderToStaticMarkup(<MessageList items={[
      { id: 'long', kind: 'text', role: 'user', content: long },
      { id: 'short', kind: 'text', role: 'user', content: 'short-user' },
    ]} busy={false} loading={false} assistantId={null} sessionId="test" images={[]} />);
    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain('展开全文');
    expect(html).toContain('short-user');
    expect(html).not.toContain('tail-marker');
  });
});
