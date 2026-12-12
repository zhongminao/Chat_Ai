import type { PendingGuidance } from '../../api/types';
import { Icon } from '../../ui/Icon';
import type { OutboxEntry } from './messageOutbox';
import type { GuidanceAction } from './useConversation';

function summary(content: string, images = 0, files = 0) {
  return <div className="guidance-draft-content">
    <span className="guidance-draft-text" title={content}>{content || '附件消息'}</span>
    {images > 0 && <span className="guidance-draft-images"><Icon name="image" size={13} />{images} 张图片</span>}
    {files > 0 && <span className="guidance-draft-images"><Icon name="attachment" size={13} />{files} 个附件</span>}
  </div>;
}

export function GuidanceQueue({ items, actions, local = [], disabled, busy, runId, canExpedite = busy, waitingForTool,
  onWithdraw, onEdit, onExpedite, onRetry, onDiscardRejected, onSendRejected }: {
  items: PendingGuidance[]; actions?: ReadonlyMap<string, { action: GuidanceAction }>; local?: OutboxEntry[];
  disabled: boolean; busy: boolean; runId?: string | null; canExpedite?: boolean; waitingForTool?: boolean;
  onWithdraw: (id: string) => void; onEdit?: (item: PendingGuidance) => void; onExpedite: (id: string) => void;
  onRetry?: (id: string) => void; onDiscardRejected?: (id: string) => void; onSendRejected?: (id: string) => void;
}) {
  if (!items.length && !local.length) return null;
  return <div className="guidance-queue" aria-label="待处理引导">
    <ol className="guidance-queue-items">{items.map(item => {
      const action = actions?.get(item.messageId)?.action;
      return <li className="guidance-draft" key={item.messageId}>
        {summary(item.draft?.content ?? item.content, item.images?.length, item.draft?.files.length)}
        <div className="guidance-draft-actions">
          {item.urgent ? <span className="guidance-draft-images" role="status" title="等待当前步骤结束；若正在执行不可取消的工具，将等它返回">{!busy ? '等待下一轮交付' : waitingForTool ? '等待当前工具结束' : '已请求立即引导'}</span> : <>
            {canExpedite && (!item.runId || item.runId === runId) && <button type="button" className="icon-button guidance-draft-send" title="尽快让模型读取整批待处理引导"
              disabled={disabled || !!action} onClick={() => onExpedite(item.messageId)}>
              <Icon name="arrow" size={15} />{action === 'urgent' ? '确认中…' : '立即引导'}
            </button>}
            <button type="button" className="icon-button guidance-draft-send" title="撤回并放回输入栏"
              disabled={disabled || !!action} onClick={() => onEdit?.(item)}>{action === 'edit' ? '正在取回…' : '修改'}</button>
            <button type="button" className="icon-button guidance-draft-send guidance-draft-remove" title="撤回尚未交付的引导"
              disabled={disabled || !!action} onClick={() => onWithdraw(item.messageId)}>{action === 'withdraw' ? '撤回中…' : '撤回'}</button>
          </>}
        </div>
      </li>;
    })}{local.map(item => <li className="guidance-draft" key={item.id}>
      {summary(item.content, item.images.length, item.files.length)}
      <div className="guidance-draft-actions">
        {item.retry && <button type="button" className="icon-button guidance-draft-send" onClick={() => onRetry?.(item.id)}>重试引导</button>}
        {item.rejected && <>
          <span className="guidance-draft-images">未入队</span>
          <button type="button" className="icon-button guidance-draft-send" disabled={disabled || busy} onClick={() => onSendRejected?.(item.id)}>作为新消息发送</button>
          <button type="button" className="icon-button guidance-draft-send" onClick={() => onDiscardRejected?.(item.id)}>删除</button>
        </>}
      </div>
    </li>)}</ol>
  </div>;
}
