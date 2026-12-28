const avatars = Object.entries(import.meta.glob<string>('./avatars/pixel-*.svg', {
  eager: true, import: 'default', query: '?url&no-inline',
})).sort(([a], [b]) => a.localeCompare(b)).map(([, url]) => url);

export function guestAvatar(id: string): string {
  // The server issues random guest IDs; map them to the pool without storing any state.
  let hash = 0x811c9dc5;
  for (let i = 0; i < id.length; i++) hash = Math.imul(hash ^ id.charCodeAt(i), 0x01000193);
  return avatars[(hash >>> 0) % avatars.length];
}
