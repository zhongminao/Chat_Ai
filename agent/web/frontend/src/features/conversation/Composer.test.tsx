import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { Composer } from './Composer';
import { writeTextDraft } from './textDraft';

afterEach(() => vi.unstubAllGlobals());

describe('composer draft restoration', () => {
  it('restores unsent text only for its session after switching back', () => {
    const store = new Map<string, string>();
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value); },
      removeItem: (key: string) => { store.delete(key); },
    });
    writeTextDraft('draft-session', '未发送的内容');
    const render = (sessionId: string) => renderToStaticMarkup(<Composer busy={false} ready connected readOnly={false}
      pending={null} accessMode="audit" accessDisabled={false} approvals={null}
      onAccessChange={() => {}} model={null} models={[]}
      modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}} sessionId={sessionId} images={[]}
      onUploaded={() => {}} onSend={async () => true}
      onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true} />);
    expect(render('draft-session')).toContain('未发送的内容</textarea>');
    expect(render('other-session')).not.toContain('未发送的内容');
    expect(render('draft-session')).toContain('未发送的内容</textarea>');
    writeTextDraft('draft-session', '');
  });
});

describe('attachment menu', () => {
  it('offers image, attachment and folder directly under the plus button', () => {
    const html = renderToStaticMarkup(<Composer busy={false} ready connected readOnly={false}
      pending={null} accessMode="audit" accessDisabled={false} approvals={null}
      onAccessChange={() => {}} model={null} models={[]}
      modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}} sessionId="test" images={[]}
      onUploaded={() => {}} onSend={async () => true}
      onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true} />);
    expect(html).toContain('aria-label="添加内容"');
    expect(html).toContain('图片</button>');
    expect(html).toContain('附件</button>');
    expect(html).toContain('文件夹</button>');
    expect(html).not.toContain('attachment-submenu');
  });

  it('only exposes the single-file option to enabled enterprise accounts', () => {
    const html = renderToStaticMarkup(<Composer busy={false} sandbox enterpriseFiles ready connected readOnly={false}
      pending={null} accessMode="audit" accessDisabled={false} approvals={null}
      onAccessChange={() => {}} model={null} models={[]}
      modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}} sessionId="test" images={[]}
      onUploaded={() => {}} onSend={async () => true}
      onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true} />);
    expect(html).toContain('附件</button>');
    expect(html).not.toContain('图片</button>');
    expect(html).not.toContain('文件夹</button>');
  });
});

describe('single composer action', () => {
  for (const busy of [false, true]) {
    it(busy ? 'has one enabled stop action while running with empty input' : 'has one disabled send action before any input', () => {
      const html = renderToStaticMarkup(<Composer busy={busy} ready connected readOnly={false}
        pending={null} accessMode="audit" accessDisabled={false} approvals={null}
        onAccessChange={() => {}} model={null} models={[]}
        modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}} sessionId="test" images={[]}
        onUploaded={() => {}} onSend={async () => true}
        onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true} />);
      expect(html.match(/class="send-button /g)).toHaveLength(1);
      const action = html.match(/<button type="submit"[^>]*>/)?.[0] ?? '';
      expect(action).toContain(busy ? '停止执行' : '发送消息');
      expect(action.includes('disabled')).toBe(!busy);
    });
  }
});

describe('editing while reconnecting', () => {
  it('allows typing while the session is opening without showing a connection notice', () => {
    const html = renderToStaticMarkup(<Composer busy={false} ready={false} connected={false} readOnly={false}
      pending={null} accessMode="audit" accessDisabled={false} approvals={null}
      onAccessChange={() => {}} model={null} models={[]}
      modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}} sessionId="pending-session" images={[]}
      onUploaded={() => {}} onSend={async () => true}
      onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true} />);
    expect(html).toMatch(/<textarea[^>]*aria-label="消息"[^>]*>/);
    expect(html.match(/<textarea[^>]*>/)?.[0]).not.toContain('disabled');
    expect(html).not.toContain('composer-notice');
  });
});


describe('compact composer status', () => {
  const render = (overrides = {}) => renderToStaticMarkup(<Composer busy={false} ready connected readOnly={false}
    pending={null} accessMode="full_access" accessDisabled={false} approvals={null} onAccessChange={() => {}}
    model={null} models={[]} modelsRefreshing={false} modelsError={null} onRefreshModels={async () => {}}
    sessionId="compact-test" images={[]} onUploaded={() => {}} onSend={async () => true}
    onGuide={() => true} guidance={[]} onWithdraw={() => {}} onExpedite={() => {}} onStop={async () => true} onModelChange={async () => true}
    contextUsage={{ usedTokens: 50, limitTokens: 100, estimated: false }} {...overrides} />);
  it('places the context ring before the model and send action without a permanent status row', () => {
    const html = render();
    expect(html.indexOf('class="context-meter"')).toBeLessThan(html.indexOf('class="model-picker"'));
    expect(html.indexOf('class="model-picker"')).toBeLessThan(html.indexOf('class="send-button'));
    expect(html).not.toContain('composer-notice');
    expect(html).not.toContain('connection-dot');
    expect(html).not.toContain('composer-hint');
  });
  it('keeps normal submission available while the live stream is unavailable', () => {
    writeTextDraft('compact-test', '保留草稿');
    try {
      const html = render({ ready: false, connected: false });
      expect(html).toContain('保留草稿</textarea>');
      expect(html.match(/<textarea[^>]*>/)?.[0]).not.toContain('disabled');
      expect(html.match(/<button type="submit"[^>]*>/)?.[0]).not.toContain('disabled');
      expect(html).not.toContain('composer-notice');
    } finally { writeTextDraft('compact-test', ''); }
  });
  it('does not show a notice while catching up with live events', () => {
    expect(render({ ready: false })).not.toContain('composer-notice');
  });
  it('still shows a stop request in progress', () => {
    expect(render({ pending: 'stop' })).toContain('<div class="composer-notice" role="status">正在停止…</div>');
  });
});
