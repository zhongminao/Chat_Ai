import { expect, it } from 'vitest';
import { videoPresentation } from './videoPresentation';

it('only replaces leading file headers for recorded video IDs', () => {
  const id = 'be'.repeat(16);
  const other = 'da'.repeat(16);
  const header = `附件：片段.mp4，路径：/fs/attachments/${id}.mp4`;
  const unmatched = `附件：普通附件.mp4，路径：/fs/attachments/${other}.mp4`;
  expect(videoPresentation(`${header}\n${unmatched}\n\n帮我读片段\n${header}`, [id, id])).toEqual({
    content: `${unmatched}\n\n帮我读片段\n${header}`,
    videos: [{ id, name: '片段.mp4' }],
  });
  expect(videoPresentation(`${header}\n\n正文`, [id])).toEqual({ content: '正文', videos: [{ id, name: '片段.mp4' }] });
  expect(videoPresentation(header, [id])).toEqual({ content: '', videos: [{ id, name: '片段.mp4' }] });
  expect(videoPresentation(header, ['../../unsafe'])).toEqual({ content: header, videos: [] });
  expect(videoPresentation('仅正文', [id])).toEqual({ content: '仅正文', videos: [{ id, name: '视频附件.mp4' }] });
});
