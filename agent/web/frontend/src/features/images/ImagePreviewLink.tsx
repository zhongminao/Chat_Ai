import { useRef, useState, type ReactNode } from 'react';
import { Icon } from '../../ui/Icon';
import './imagePreview.css';

export function ImagePreviewLink({ url, label, filename, className, children }: {
  url: string; label: string; filename: string; className?: string; children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState(false);

  return <>
    <a className={className} href={url} target="_blank" rel="noopener noreferrer" aria-label={`预览图片：${label}`}
      aria-haspopup="dialog" onClick={event => {
        const target = dialog.current;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || !target?.showModal) return;
        event.preventDefault();
        if (target.open) return;
        setFailed(false);
        target.showModal();
        closeButton.current?.focus();
        setOpen(true);
      }}>{children}</a>
    <dialog ref={dialog} className="image-preview-dialog" aria-label={`图片预览：${label}`}
      onClose={() => setOpen(false)}>
      <div className="image-preview-heading">
        <span title={label}>{label}</span>
        <button ref={closeButton} type="button" className="icon-button" aria-label="关闭图片预览"
          onClick={() => dialog.current?.close()}><Icon name="close" /></button>
      </div>
      {open && (failed
        ? <p className="image-preview-error" role="status">图片加载失败，可打开原图或下载查看。</p>
        : <img className="image-preview-original" src={url} alt={label} onError={() => setFailed(true)} />)}
      <div className="image-preview-actions">
        <a href={url} target="_blank" rel="noopener noreferrer">新标签页打开原图</a>
        <a href={url} download={filename}>下载</a>
      </div>
    </dialog>
  </>;
}
