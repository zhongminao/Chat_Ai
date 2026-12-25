import type { HistoryPage, ImageAsset, FileAsset, Model, ModelGroup, SessionSummary, WatchResult, BackgroundProcess } from './types';
import type { AccessMode, Account, AccountIdentity, AccountInvite, ApprovalSnapshot, QuestionAnswer } from './types';

export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, init);
  if (!response.ok) {
    const text = await response.text();
    let detail = text;
    try { detail = JSON.parse(text).detail ?? text; } catch { /* Plain-text errors are valid. */ }
    throw new ApiError(String(detail), response.status);
  }
  return response.json() as Promise<T>;
}

const sessionPath = (id: string) => `/api/sessions/${encodeURIComponent(id)}`;
const post = (body?: unknown): RequestInit => ({
  method: 'POST',
  ...(body === undefined ? {} : {
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }),
});

// Authentication belongs to the same-origin proxy. Only user-initiated links follow its redirects.
function accountRequest(signal?: AbortSignal): RequestInit {
  const timeout = AbortSignal.timeout(15_000);
  return { cache: 'no-store', redirect: 'error', signal: signal ? AbortSignal.any([signal, timeout]) : timeout };
}

export const api = {
  searchArchives: (query: string, signal: AbortSignal) =>
    request<{ ids: string[] }>('/api/archives/search', { ...post({ query }), ...accountRequest(signal) }),
  account: (signal?: AbortSignal) => request<AccountIdentity>('/api/account', accountRequest(signal)),
  accounts: (signal?: AbortSignal) => request<{ accounts: Account[] }>('/api/accounts', accountRequest(signal)),
  inviteAccount: ({ subject, name, role }: AccountInvite) =>
    request<Account>('/api/accounts', { ...post({ subject, name, role }), ...accountRequest() }),
  setAccountActive: (id: string, active: boolean) => request<Account>(`/api/accounts/${encodeURIComponent(id)}`,
    { ...post({ active }), ...accountRequest(), method: 'PATCH' }),
  answerQuestion: (id: string, question: string, answer: QuestionAnswer) => request<{ accepted: boolean; answer: QuestionAnswer }>(
    `${sessionPath(id)}/questions/${encodeURIComponent(question)}/answer`, post(answer)),
  approvals: (id: string, signal?: AbortSignal) => request<ApprovalSnapshot>(`${sessionPath(id)}/approvals`, { signal }),
  decideApproval: (id: string, approval: string, approved: boolean) => request<ApprovalSnapshot>(
    `${sessionPath(id)}/approvals/${encodeURIComponent(approval)}`, post({ approved })),
  accessMode: (id: string, mode: AccessMode) => request<ApprovalSnapshot>(`${sessionPath(id)}/access`, post({ mode })),
  sessions: (signal?: AbortSignal) => request<{ sessions: SessionSummary[] }>('/api/sessions', { signal }),
  watch: (id: string, cursor?: number, timeout = 0, signal?: AbortSignal) => request<WatchResult>(
    `${sessionPath(id)}/watch?timeout=${timeout}${cursor === undefined ? '' : `&cursor=${cursor}`}`, { signal }),
  processes: (id: string, signal?: AbortSignal) => request<{ processes: BackgroundProcess[] }>(`${sessionPath(id)}/processes`, { signal }),
  stopProcess: (id: string, processId: string) => request<{ stopped: boolean }>(
    `${sessionPath(id)}/processes/${encodeURIComponent(processId)}/stop`, post()),
  models: (signal?: AbortSignal, refresh = false) => request<{ models: ModelGroup[]; defaultModel: Model }>(
    refresh ? '/api/models?refresh=true' : '/api/models', { signal, cache: 'no-store' }),
  createSession: () => request<{ id: string; model: Model }>('/api/sessions', post()),
  deleteSession: (id: string) => request<{ deleted: boolean }>(sessionPath(id), { method: 'DELETE' }),
  updateSession: (id: string, changes: { title?: string; pinned?: boolean; archived?: boolean }) => request<{ id: string; title?: string; pinned?: boolean; archived?: boolean; archivedAt?: number | null }>(
    sessionPath(id), { ...post(changes), method: 'PATCH' },
  ),
  send: (id: string, content: string, images: string[], files: string[], messageId: string) =>
    request<{ accepted: boolean; started_seq?: number; interrupted?: true }>(`${sessionPath(id)}/messages`, {
      ...post({ content, images, files, client_message_id: messageId }), signal: AbortSignal.timeout(15_000),
    }),
  resume: (id: string, runId: string, failedSeq: number) => request<{ accepted: boolean }>(`${sessionPath(id)}/resume`, {
    ...post({ run_id: runId, failed_seq: failedSeq }), signal: AbortSignal.timeout(15_000),
  }),
  guide: (id: string, messageId: string, runId: string, content: string, images: string[], files: string[]) =>
    request<{ accepted: boolean; queued_seq: number }>(`${sessionPath(id)}/guidance`, {
      ...post({ message_id: messageId, run_id: runId, content, images, files }), signal: AbortSignal.timeout(15_000),
    }),
  withdrawGuidance: (id: string, messageId: string) => request<{ withdrawn: boolean }>(
    `${sessionPath(id)}/guidance/${encodeURIComponent(messageId)}`, { method: 'DELETE', signal: AbortSignal.timeout(15_000) }),
  expediteGuidance: (id: string, messageId: string) => request<{ accepted: boolean; already_applied?: boolean }>(
    `${sessionPath(id)}/guidance/${encodeURIComponent(messageId)}/urgent`, { ...post(), signal: AbortSignal.timeout(15_000) }),
  uploadImage: (id: string, file: File) => {
    const body = new FormData(); body.append('file', file);
    return request<{ image: ImageAsset }>(`${sessionPath(id)}/images`, { method: 'POST', body });
  },
  uploadFile: (id: string, file: File) => {
    const body = new FormData(); body.append('file', file);
    return request<{ file: FileAsset }>(`${sessionPath(id)}/files`, { method: 'POST', body });
  },
  uploadFolder: (id: string, name: string, entries: { file: File; path: string }[]) => {
    const body = new FormData(); body.append('name', name);
    for (const entry of entries) {
      body.append('files', entry.file);
      body.append('paths', entry.path);
    }
    return request<{ file: FileAsset }>(`${sessionPath(id)}/files/folder`, { method: 'POST', body });
  },
  imageUrl: (id: string, image: string, preview = false) =>
    `${sessionPath(id)}/images/${encodeURIComponent(image)}/content${preview ? '?preview=true' : ''}`,
  videoUrl: (id: string, file: string) => `${sessionPath(id)}/files/${encodeURIComponent(file)}/video`,
  stop: (id: string) => request<{ stopped: boolean }>(`${sessionPath(id)}/control/stop`, post()),
  switchModel: (id: string, provider: string, model: string, reasoning_effort?: string) =>
    request<{ model: Model }>(`${sessionPath(id)}/model`, post({ provider, model, reasoning_effort })),
  history: (id: string, signal?: AbortSignal, before?: number, through?: number) => request<HistoryPage>(
    `${sessionPath(id)}/history${before === undefined ? "" : `?before=${before}&through=${through}`}`,
    { signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(20_000)]) : AbortSignal.timeout(20_000) }),
};
