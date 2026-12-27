import { createContext, useContext } from 'react';
import Markdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { CodeBlock } from './CodeBlock';
import { MathBlock } from './MathBlock';
import { isMathBlockClosed, remarkBlockMath } from './mathBlocks';
import './content.css';

const SourceContext = createContext('');
const SessionContext = createContext<{ id: string | null; files: 'local' | 'pod' | 'none' }>({ id: null, files: 'local' });
const plugins = [remarkGfm, remarkBlockMath];

function workspaceHref(href: string | undefined, { id, files }: { id: string | null; files: 'local' | 'pod' | 'none' }) {
  if (!href?.startsWith('./') && !(files !== 'local' && href?.startsWith('/workspace/'))) return href;
  if (!id || files === 'none') return undefined;
  try {
    const segments = href.slice(href.startsWith('./') ? 2 : '/workspace/'.length).split('/').map(decodeURIComponent);
    if (segments.some(part => !part || part === '.' || part === '..' || /[/\\\x00-\x1f\x7f]/.test(part))) return undefined;
    const session = `/api/sessions/${encodeURIComponent(id)}`;
    return files === 'pod' ? `${session}/files/artifact?path=${encodeURIComponent(segments.join('/'))}`
      : `${session}/workspace/${segments.map(encodeURIComponent).join('/')}`;
  } catch {
    return undefined;
  }
}

const components: Components = {
  pre({ node, children, ...props }) {
    const original = useContext(SourceContext);
    const code = node?.children.find(child => child.type === 'element' && child.tagName === 'code');
    if (code?.type !== 'element') return <pre {...props}>{children}</pre>;
    const names = code.properties.className;
    const classes = Array.isArray(names) ? names.map(String) : [];
    const language = classes.find(name => name.startsWith('language-'))?.slice(9) ?? '';
    const text = code.children.map(child => child.type === 'text' ? child.value : '').join('');
    const dollars = classes.includes('math-display');
    // Code fences acquire a presentation newline; math nodes retain exact values.
    const source = !dollars && text.endsWith('\n') ? text.slice(0, -1) : text;
    if (language.toLowerCase() === 'math') {
      const start = node?.position?.start.offset;
      const end = node?.position?.end.offset;
      const raw = start === undefined || end === undefined ? '' : original.slice(start, end);
      return <MathBlock source={source} raw={raw} closed={isMathBlockClosed(raw, dollars ? 'dollars' : 'fence')} />;
    }
    return <CodeBlock code={source} language={language} />;
  },
  table({ node: _node, children, ...props }) {
    return <div className="markdown-table-scroll" tabIndex={0} role="region" aria-label="表格">
      <table {...props}>{children}</table>
    </div>;
  },
  a({ node: _node, children, href, ...props }) {
    const url = workspaceHref(href, useContext(SessionContext));
    return <a {...props} href={url} target="_blank" rel="noopener noreferrer">{children}</a>;
  },
  img({ node: _node, ...props }) {
    return <img {...props} loading="lazy" decoding="async" />;
  },
};

export function MarkdownContent({ content, sessionId = null, files = 'local' }: {
  content: string; sessionId?: string | null; files?: 'local' | 'pod' | 'none';
}) {
  return <SessionContext.Provider value={{ id: sessionId, files }}><SourceContext.Provider value={content}><div className="markdown-content">
    <Markdown skipHtml remarkPlugins={plugins} components={components}>{content}</Markdown>
  </div></SourceContext.Provider></SessionContext.Provider>;
}
