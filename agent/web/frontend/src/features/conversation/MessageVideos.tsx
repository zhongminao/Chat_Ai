import { useEffect, useId, useRef, useState } from 'react';
import { api } from '../../api/client';
import { Icon } from '../../ui/Icon';
import type { VideoAttachment } from './videoPresentation';
import './messageVideos.css';

function VideoCard({ video, sessionId }: { video: VideoAttachment; sessionId: string }) {
  const button = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [nearby, setNearby] = useState(false);
  const [frameReady, setFrameReady] = useState(false);
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState(false);
  const url = api.videoUrl(sessionId, video.id);

  useEffect(() => {
    if (!button.current || !('IntersectionObserver' in window)) { setNearby(true); return; }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        setNearby(true);
        observer.disconnect();
      }
    }, { rootMargin: '160px' });
    observer.observe(button.current);
    return () => observer.disconnect();
  }, []);

  return <div className="message-video-card">
    <button ref={button} type="button" className="message-video-thumbnail" aria-label={`播放视频：${video.name}`}
      aria-haspopup="dialog" onClick={() => {
        setFailed(false);
        dialog.current?.showModal();
        setOpen(true);
      }}>
      {nearby && <video src={`${url}#t=0.001`} preload="metadata" muted playsInline aria-hidden="true" tabIndex={-1}
        onLoadedData={() => setFrameReady(true)} onError={() => setFrameReady(false)} className={frameReady ? 'ready' : undefined} />}
      <span className="message-video-play"><Icon name="play" size={22} /></span>
    </button>
    <div className="image-name" title={video.name}>{video.name}</div>
    <dialog ref={dialog} className="message-video-dialog" aria-labelledby={titleId} onClose={() => setOpen(false)}>
      <div className="message-video-heading">
        <span id={titleId} title={video.name}>{video.name}</span>
        <button type="button" className="icon-button" aria-label="关闭视频" onClick={() => dialog.current?.close()}>
          <Icon name="close" />
        </button>
      </div>
      {open && <video src={url} controls autoPlay playsInline aria-label={video.name} onError={() => setFailed(true)} />}
      {failed && <p role="status" className="message-video-error">无法播放此视频。可以下载后用本地播放器打开。</p>}
      <div className="message-video-actions"><a href={url} download={video.name}>下载原视频</a></div>
    </dialog>
  </div>;
}

export function MessageVideos({ videos, sessionId }: { videos: VideoAttachment[]; sessionId: string }) {
  return <div className="message-videos">{videos.map(video => <VideoCard key={`${sessionId}:${video.id}`} sessionId={sessionId} video={video} />)}</div>;
}
