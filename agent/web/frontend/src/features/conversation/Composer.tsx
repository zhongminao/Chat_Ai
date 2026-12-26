import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import type { AccessMode, ContextUsage, ImageAsset, Model, ModelGroup, PendingGuidance } from '../../api/types';
import { Icon } from '../../ui/Icon';
import { ModelPicker } from '../models/ModelPicker';
import { useImageDraft } from '../images/useImageDraft';
import { useFileDraft } from './useFileDraft';
import { droppedAttachments, selectedFolder } from './folderEntries';
import { ImageAttachments } from '../images/ImageAttachments';
import { ContextMeter } from './ContextMeter';
import { GuidanceQueue } from './GuidanceQueue';
import type { GuidanceAction } from './useConversation';
import type { OutboxEntry } from './messageOutbox';
import { clearTextDraftIfUnchanged, readTextDraft, writeTextDraft } from './textDraft';

interface Props {
  contextUsage?: ContextUsage | null;
  accessMode: AccessMode; accessDisabled: boolean; approvals: ReactNode;
  onAccessChange: (mode: AccessMode) => void;
  ready: boolean; connected: boolean; busy: boolean;
  readOnly: boolean; sandbox?: boolean; enterpriseFiles?: boolean; textOnly?: boolean;
  pending: 'send' | 'stop' | 'model' | 'resume' | null;
  model: Model | null; models: ModelGroup[];
  modelsRefreshing: boolean; modelsError: string | null; onRefreshModels: () => Promise<void>;
  sessionId: string | null; images: ImageAsset[];
  onUploaded: (image: ImageAsset) => void;
  onSend: (text: string, images: string[], files: string[]) => boolean | Promise<boolean>;
  onGuide: (text: string, images: string[], files: string[]) => boolean;
  guidance: PendingGuidance[];
  waitingForTool?: boolean;
  runId?: string | null;
  guidanceActions?: ReadonlyMap<string, { action: GuidanceAction }>;
  guidanceOutbox?: OutboxEntry[];
  onRetryGuidance?: (id: string) => void;
  onDiscardRejected?: (id: string) => void;
  onSendRejected?: (id: string) => void;
  onWithdraw: (id: string, edit?: boolean) => void | Promise<boolean | undefined>;
  onExpedite: (id: string) => void;
  onStop: () => Promise<boolean>;
  onModelChange: (provider: string, model: string, effort?: string) => Promise<boolean>;
}

export function Composer(props: Props) {
  const [text, setText] = useState(() => props.sandbox ? '' : readTextDraft(props.sessionId));
  const [editNotice, setEditNotice] = useState<string | null>(null);
  const [recalling, setRecalling] = useState(false);
  const editLock = useRef(false);
  function updateText(value: string) {
    setEditNotice(null);
    if (!props.sandbox) writeTextDraft(props.sessionId, value);
    setText(value);
  }
  const textarea = useRef<HTMLTextAreaElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const closeOutside = (event: PointerEvent) => {
      if (!menu.current?.contains(event.target as Node)) menu.current?.removeAttribute('open');
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') menu.current?.removeAttribute('open');
    };
    document.addEventListener('pointerdown', closeOutside);
    document.addEventListener('keydown', closeOnEscape);
    return () => {
      document.removeEventListener('pointerdown', closeOutside);
      document.removeEventListener('keydown', closeOnEscape);
    };
  }, []);
  const draft = useImageDraft(props.sessionId, props.onUploaded);
  const fileDraft = useFileDraft(props.sessionId);
  const draftImages = props.sessionId === null ? draft.localImages : props.images;
  const textRef = useRef(text); textRef.current = text;
  useLayoutEffect(() => {
    const element = textarea.current;
    if (element) { element.style.height = 'auto'; element.style.height = `${Math.min(element.scrollHeight, 220)}px`; }
  }, [text]);
  const filesEnabled = !props.sandbox || props.enterpriseFiles;
  const canEditFiles = filesEnabled && !props.readOnly && props.ready && props.connected && !props.pending && !recalling && !draft.uploading && !fileDraft.uploading;
  const canEditImages = !props.sandbox && canEditFiles;
  const hasInput = Boolean(text.trim() || ((!props.sandbox && draft.ids.length) || (filesEnabled && fileDraft.files.length)));
  const stopAction = props.busy && !hasInput;
  const disabled = props.readOnly || recalling || Boolean(props.pending) || (props.sessionId === null && !props.ready) ||
    (props.busy && (!props.ready || !props.connected)) ||
    (!stopAction && (draft.uploading || fileDraft.uploading || !hasInput));
  async function send() {
    const content = text;
    const images = props.sandbox ? [] : [...draft.ids];
    const files = filesEnabled ? [...fileDraft.files] : [];
    if (await (props.busy ? props.onGuide : props.onSend)(content, images, files.map(file => file.id))) {
      if ((props.sandbox || clearTextDraftIfUnchanged(props.sessionId, content)) && textRef.current === content) setText('');
      draft.remove(images); fileDraft.remove(files.map(file => file.id));
      textarea.current?.focus();
    }
  }

  async function submit() {
    if (disabled || editLock.current) return;
    if (stopAction) { await props.onStop(); return; }
    await send();
  }

  async function editGuidance(item: PendingGuidance) {
    if (editLock.current || !props.ready || !props.connected || props.readOnly) return;
    if (textRef.current.length || (filesEnabled && (draft.ids.length || fileDraft.files.length || draft.uploading || fileDraft.uploading))) {
      setEditNotice('输入栏已有内容，请先处理后再修改引导。');
      return;
    }
    editLock.current = true; setRecalling(true); setEditNotice(null);
    let restored = false;
    try {
      if (await props.onWithdraw(item.messageId, true)) {
        updateText(item.draft?.content ?? item.content);
        if (!props.sandbox) draft.restore(item.images?.map(image => image.id) ?? []);
        if (filesEnabled) fileDraft.restore(item.draft?.files ?? []);
        restored = true;
      }
    } finally {
      editLock.current = false; setRecalling(false);
      if (restored) textarea.current?.focus();
    }
  }

  return <div className="composer-wrap">
    {props.approvals}
    <GuidanceQueue items={props.guidance} actions={props.guidanceActions} busy={props.busy} waitingForTool={props.waitingForTool}
      canExpedite={props.busy && !props.pending} runId={props.runId} local={props.guidanceOutbox}
      disabled={props.readOnly || !props.ready || !props.connected || recalling}
      onWithdraw={props.onWithdraw} onEdit={item => { void editGuidance(item); }} onExpedite={props.onExpedite}
      onRetry={props.onRetryGuidance} onDiscardRejected={props.onDiscardRejected} onSendRejected={props.onSendRejected} />
    <form className="composer" onSubmit={event => { event.preventDefault(); void submit(); }}
      onDragOver={event => { if (event.dataTransfer.types.includes('Files')) event.preventDefault(); }}
      onDrop={event => {
        event.preventDefault();
        if (canEditFiles) {
          // Capture DataTransferItemList synchronously; the browser clears it after the drop event.
          const items = event.dataTransfer.items;
          void droppedAttachments(items).then(({ files, folders }) => {
            if (!props.sandbox) void draft.upload(files.filter(file => file.type.startsWith('image/')));
            void (async () => {
              await fileDraft.upload(props.sandbox ? files : files.filter(file => !file.type.startsWith('image/')));
              if (!props.sandbox) for (const folder of folders) await fileDraft.upload(folder);
            })();
          });
        }
      }}>
      {!props.sandbox && <ImageAttachments sessionId={props.sessionId}
        images={draft.ids.map(id => draftImages.find(image => image.id === id)).filter((image): image is ImageAsset => Boolean(image))}
        previewUrls={props.sessionId === null ? new Map(draft.localImages.map(image => [image.id, image.previewUrl])) : undefined}
        disabled={!canEditImages} onRemove={id => draft.remove([id])} />}
      {filesEnabled && fileDraft.files.length > 0 && <div className="file-attachments">{fileDraft.files.map(file =>
        <span className="file-chip" key={file.id} title={file.path}><Icon name="attachment" size={16} />
          <span className="file-chip-name">{file.name}</span>
          <button type="button" className="icon-button" aria-label={`移除附件 ${file.name}`} disabled={!canEditFiles}
            onClick={() => fileDraft.remove([file.id])}><Icon name="close" size={14} /></button>
        </span>)}</div>}
      {(draft.uploading || fileDraft.uploading) && <div className="image-draft-status" role="status">正在上传附件…</div>}
      {(draft.error || fileDraft.error) && <div className="image-draft-status image-draft-error" role="alert">{draft.error || fileDraft.error}</div>}
      <textarea ref={textarea} rows={2} aria-label="消息" placeholder={props.readOnly ? '子助手 会话仅供查看' : '输入消息…'} value={text}
        onPaste={event => {
          const files = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'));
          if (files.length && canEditImages) { event.preventDefault(); void draft.upload(files); }
        }}
        disabled={props.readOnly} readOnly={recalling} onChange={event => { if (!editLock.current) updateText(event.target.value); }} onKeyDown={event => {
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
            event.preventDefault(); if (hasInput) void submit();
          }
        }} />
      <input ref={imageInput} type="file" accept="image/png,image/jpeg,image/webp" multiple hidden
        disabled={!canEditImages} onChange={event => {
          void draft.upload(Array.from(event.target.files ?? [])); event.target.value = '';
        }} />
      <input ref={fileInput} type="file" multiple hidden disabled={!canEditFiles} onChange={event => {
        void fileDraft.upload(Array.from(event.target.files ?? [])); event.target.value = '';
      }} />
      <input ref={element => { folderInput.current = element; element?.setAttribute('webkitdirectory', ''); }}
        type="file" multiple hidden disabled={props.sandbox || !canEditFiles} onChange={event => {
          try {
            void fileDraft.upload(selectedFolder(Array.from(event.target.files ?? [])));
          } catch (reason) {
            fileDraft.reportError(reason);
          } finally {
            event.target.value = '';
          }
        }} />
      <div className="composer-actions"><div className="composer-left-actions">
        {filesEnabled && <details className="attachment-menu" ref={menu}>
          <summary className="icon-button image-upload-button" aria-label="添加内容" title="添加内容"><Icon name="plus" /></summary>
          <div className="attachment-options">
            {!props.sandbox && <button type="button" disabled={!canEditImages || draft.ids.length >= 8}
              onClick={() => { menu.current?.removeAttribute('open'); imageInput.current?.click(); }}><Icon name="image" size={16} />图片</button>}
            <button type="button" disabled={!canEditFiles}
              onClick={() => { menu.current?.removeAttribute('open'); fileInput.current?.click(); }}><Icon name="attachment" size={16} />附件</button>
            {!props.sandbox && <button type="button" disabled={!canEditFiles}
              onClick={() => { menu.current?.removeAttribute('open'); folderInput.current?.click(); }}><Icon name="folder" size={16} />文件夹</button>}
          </div>
        </details>}
        {props.textOnly ? <span className="muted text-only-label">仅文本对话</span> : <select className={`access-picker ${props.accessMode}`} aria-label="访问模式" value={props.accessMode}
          disabled={props.accessDisabled} onChange={event => props.onAccessChange(event.target.value as AccessMode)}>
          <option value="audit">审计</option><option value="full_access">完全访问</option>
        </select>}
        </div><div className="composer-right-actions">
        <ContextMeter usage={props.contextUsage} />
        <ModelPicker groups={props.models} model={props.model}
        refreshing={props.modelsRefreshing} error={props.modelsError} onRefresh={props.onRefreshModels}
        disabled={props.readOnly || !props.ready || !props.connected || props.busy || (props.pending !== null && props.pending !== 'model')} onChange={props.onModelChange} />
        <button type="submit" className={`send-button ${stopAction ? 'stop-button' : ''}`} disabled={disabled}
          aria-label={stopAction ? '停止执行' : props.busy ? '发送引导消息' : '发送消息'}
          title={stopAction ? '停止执行' : props.busy ? '发送到引导队列，模型将在下一次读取输入时处理' : '发送消息'}>
          {stopAction ? <span className="stop-square" /> : <Icon name="arrow" size={20} />}
        </button>
        </div>
      </div>
    </form>
    {editNotice && <div className="composer-notice" role="status">{editNotice}</div>}
    {props.pending === 'stop' && <div className="composer-notice" role="status">正在停止…</div>}
  </div>;
}
