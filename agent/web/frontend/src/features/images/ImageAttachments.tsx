import { api } from '../../api/client';
import type { ImageAsset } from '../../api/types';
import { Icon } from '../../ui/Icon';
import { imageLabel } from './imageLabel';
import { ImagePreviewLink } from './ImagePreviewLink';
import './images.css';

export interface ImageAttachmentProps {
  sessionId: string | null;
  images: ImageAsset[];
  previewUrls?: ReadonlyMap<string, string>;
  disabled?: boolean;
  onRemove?: (id: string) => void;
}

function ImageCard({ image, ...props }: Omit<ImageAttachmentProps, 'images'> & { image: ImageAsset }) {
  const localUrl = props.previewUrls?.get(image.id);
  const url = localUrl ?? (props.sessionId === null ? null : api.imageUrl(props.sessionId, image.id));
  const preview = localUrl ?? (props.sessionId === null ? null : api.imageUrl(props.sessionId, image.id, true));
  if (!url || !preview) return null;
  const label = imageLabel(image);
  return <div className="image-card">
    <ImagePreviewLink url={url} label={label} filename={image.filename}>
      <img src={preview} alt={label} loading="lazy" width={160} height={110} />
    </ImagePreviewLink>
    {props.onRemove && <button type="button" className="image-remove icon-button" aria-label={`移除图片：${image.name}`}
      disabled={props.disabled} onClick={() => props.onRemove?.(image.id)}><Icon name="close" size={14} /></button>}
    <div className="image-name" title={label}>{label}</div>
  </div>;
}

export function ImageAttachments({ images, ...props }: ImageAttachmentProps) {
  if (!images.length) return null;
  return <div className="image-attachments">{images.map(image => <ImageCard key={image.id} image={image} {...props} />)}</div>;
}
