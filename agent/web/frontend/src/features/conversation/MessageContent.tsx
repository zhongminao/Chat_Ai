import { memo, useId, useState } from 'react';
import { MarkdownContent } from './content/MarkdownContent';
import { useStreamingText } from './content/useStreamingText';

export const MessageContent = memo(function MessageContent({ content, role, sessionId, files, onExpand, streaming = false }: {
  content: string; role: 'user' | 'assistant'; sessionId: string | null; files?: 'local' | 'pod' | 'none'; streaming?: boolean; onExpand?: () => void;
}) {
  const shown = useStreamingText(content, role === 'assistant' && streaming);
  return role === 'assistant'
    ? <MarkdownContent content={shown} sessionId={sessionId} files={files} />
    : <UserMessageContent content={content} onExpand={onExpand} />;
});

export function UserMessageContent({ content, onExpand }: { content: string; onExpand?: () => void }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  // Keep the preview readable even for unbroken input or pasted blank lines.
  const lines = content.split('\n', 9);
  const long = lines.length > 8 || content.length > 600;
  const prefix = !long || open ? '' : lines.slice(0, 8).join('\n').slice(0, 600).replace(/[\uD800-\uDBFF]$/u, '').trimEnd();
  return <>
    <div id={id} className={`message-content${long && !open ? ' message-preview' : ''}`}>{long && !open ? `${prefix}…` : content}</div>
    {long && <button type="button" className="message-disclosure" aria-expanded={open} aria-controls={id}
      onClick={() => { if (!open) onExpand?.(); setOpen(!open); }}>{open ? '收起' : '展开全文'}</button>}
  </>;
}
