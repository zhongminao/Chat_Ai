import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { MarkdownContent } from './MarkdownContent';

describe('report image references', () => {
  it('renders a child-session image URL and hides local image-file metadata', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={
      '![四视图](/api/sessions/child/images/image/content)\n\n<!-- image_file: /private/local.png -->'
    } />);
    expect(html).toContain('src="/api/sessions/child/images/image/content"');
    expect(html).toContain('alt="四视图"');
    expect(html).not.toContain('image_file');
    expect(html).not.toContain('/private/local.png');
  });
});


describe('workspace links', () => {
  it('resolves ./ links and encodes each file path segment', () => {
    const html = renderToStaticMarkup(<MarkdownContent sessionId="child" content={
      '[下载](./snake.html) [报告](./docs/交接%20%231%3F.md) [百分号](./100%25.txt)'
    } />);
    expect(html).toContain('href="/api/sessions/child/workspace/snake.html"');
    expect(html).toContain('href="/api/sessions/child/workspace/docs/%E4%BA%A4%E6%8E%A5%20%231%3F.md"');
    expect(html).toContain('href="/api/sessions/child/workspace/100%25.txt"');
  });

  it('does not change absolute URLs and disables invalid workspace links', () => {
    const html = renderToStaticMarkup(<MarkdownContent sessionId="main" content={
      '[legacy](/home/test/workspace/snake.html) [web](https://example.com) [jump](#heading) '
      + '[parent](./../x) [encoded](./%2e%2e/x) [slash](./x%2Fy) [backslash](./x%5Cy) [empty](./)'
    } />);
    expect(html).toContain('href="/home/test/workspace/snake.html"');
    expect(html).toContain('href="https://example.com"');
    expect(html).toContain('href="#heading"');
    expect(html.match(/href=/g)).toHaveLength(3);
    expect(renderToStaticMarkup(<MarkdownContent content="[file](./test.txt)" />)).not.toContain('href=');
  });
});

describe('LaTeX blocks', () => {
  it.each(['$$\nE=mc^2\n$$', '```math\nE=mc^2\n```'])('sends %s to the display math renderer', content => {
    const html = renderToStaticMarkup(<MarkdownContent content={content} />);
    expect(html).toContain('class="math-source-block"');
    expect(html).not.toContain('尚未闭合');
  });

  it.each(['正文里的 $E=mc^2$', '```latex\nE=mc^2\n```'])('leaves %s as text or ordinary code', content => {
    const html = renderToStaticMarkup(<MarkdownContent content={content} />);
    expect(html).toContain('E=mc^2');
    expect(html).not.toContain('class="math-source-block"');
  });

  it('shows the source while a formula streamed to the client is not yet closed', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'$$\nE=mc^2'} />);
    expect(html).toContain('尚未闭合');
    expect(html).toContain('E=mc^2');
  });
});

it('routes enterprise workspace files only to the same-session artifact endpoint', () => {
  const content = '[报告](./doc/report%20one.txt) [绝对](</workspace/doc/x.txt>) [越界](./%2e%2e/secret)';
  const pod = renderToStaticMarkup(<MarkdownContent content={content} sessionId="abc" files="pod" />);
  expect(pod).toContain('href="/api/sessions/abc/files/artifact?path=doc%2Freport%20one.txt"');
  expect(pod).toContain('href="/api/sessions/abc/files/artifact?path=doc%2Fx.txt"');
  expect(pod).not.toContain('secret');
  const disabled = renderToStaticMarkup(<MarkdownContent content={content} sessionId="abc" files="none" />);
  expect(disabled).not.toContain('href=');
});
