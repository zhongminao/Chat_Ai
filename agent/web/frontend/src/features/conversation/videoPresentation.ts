export interface VideoAttachment { id: string; name: string }

// Durable events already carry video IDs. The legacy formatted attachment header
// gives us the display name; never use that text (or a path) as a media URL.
export function videoPresentation(content: string, ids: string[]): { content: string; videos: VideoAttachment[] } {
  const videos = new Map<string, VideoAttachment>();
  for (const id of ids) if (/^[a-f0-9]{32}$/.test(id)) videos.set(id, { id, name: '视频附件.mp4' });
  if (!videos.size) return { content, videos: [] };
  const lines = content.split('\n');
  let header = true;
  let removed = false;
  const kept = lines.filter(line => {
    if (header && !/^(?:附件：.+，路径：|文件夹附件：.+，目录路径：)/.test(line)) header = false;
    if (!header) return true;
    const match = /^附件：(.+)，路径：.*\/([a-f0-9]{32})\.mp4$/.exec(line);
    const video = match && videos.get(match[2]);
    if (!video || !match) return true;
    video.name = match[1];
    removed = true;
    return false;
  });
  if (removed && kept[0] === '') kept.shift();
  return { content: kept.join('\n'), videos: [...videos.values()] };
}
