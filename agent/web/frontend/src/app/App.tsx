import { useState } from 'react';
import { useTabTitle } from './useTabTitle';
import { useSessions } from '../features/sessions/useSessions';
import { SessionSidebar } from '../features/sessions/SessionSidebar';
import { useNewConversation } from '../features/conversation/useNewConversation';
import { useConversation } from '../features/conversation/useConversation';
import { MessageList } from '../features/conversation/MessageList';
import { Composer } from '../features/conversation/Composer';
import { Icon } from '../ui/Icon';
import { WatchStatus } from '../features/watch/WatchStatus';
import { useBackgroundProcesses } from '../features/watch/useBackgroundProcesses';
import { AgentTabs } from '../features/sessions/AgentTabs';
import { useApprovals } from '../features/approvals/useApprovals';
import { ApprovalPanel } from '../features/approvals/ApprovalPanel';
import { AccountGate } from '../features/accounts/AccountGate';
import { EnterpriseAccount } from '../features/accounts/EnterpriseAccount';
import type { EnterpriseIdentity } from '../api/types';

export function App() {
  return <AccountGate>{account => account.mode === 'local'
    ? <Workspace /> : <Workspace account={account} key={account.id} />}</AccountGate>;
}

function Workspace({ account }: { account?: EnterpriseIdentity }) {
  const sessions = useSessions();
  const historyOnly = Boolean(account && account.execution_enabled !== true);
  const approvals = useApprovals(historyOnly ? null : sessions.selected);
  const conversation = useConversation(sessions.selected, sessions.sessions, () => { void sessions.refresh(); });
  const newConversation = useNewConversation(id => { sessions.select(id); void sessions.refresh(); }, conversation.sendTo, sessions.defaultModel, sessions.models, Boolean(account));
  const isDraft = sessions.selected === null;
  const draftSending = isDraft && newConversation.sending;
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const openSidebar = () => { setSidebarOpen(true); setSidebarCollapsed(false); };
  const closeSidebar = () => { setSidebarOpen(false); setSidebarCollapsed(true); };
  const current = sessions.sessions.find(item => item.id === sessions.selected);
  const mainId = current?.parent_session_id ?? sessions.selected;
  const hasChildAgents = Boolean(mainId && sessions.sessions.some(item => item.parent_session_id === mainId));
  const processes = useBackgroundProcesses(mainId);
  const hasHeader = hasChildAgents || processes.items.length > 0;
  const readOnly = Boolean(current?.parent_session_id || conversation.session?.parent_session_id);
  const error = sessions.error || (isDraft ? newConversation.error : conversation.error || approvals.error);
  const waitingCallIds = (approvals.snapshot?.pending ?? []).filter(item => item.sessionId === sessions.selected).map(item => item.callId);
  const waitingQuestion = conversation.items.some(item => item.kind === 'question' && item.status === 'pending');
  useTabTitle({
    selected: sessions.selected, title: current?.title, loading: sessions.loading,
    connected: conversation.connected, ready: conversation.ready, busy: conversation.busy,
    sending: draftSending, waitingApproval: waitingCallIds.length > 0, waitingQuestion,
    error, history: conversation.history, live: conversation.live,
  });

  return <div className={`app-layout${sidebarCollapsed ? ' sidebar-collapsed' : ''}`}>
    <SessionSidebar sessions={sessions.sessions.map(session => session.empty && conversation.hasOutbox(session.id)
      ? { ...session, empty: false } : session)} selected={sessions.selected} loading={sessions.loading}
      deleting={sessions.deleting} busy={conversation.busy} open={sidebarOpen}
      updating={sessions.updating} onUpdate={sessions.update} readThrough={conversation.readThrough} syncedThrough={conversation.confirmed}
      activeBusy={conversation.ready ? conversation.busy : undefined}
      onClose={closeSidebar} onSelect={id => { sessions.select(id); setSidebarOpen(false); }}
      footer={account && <EnterpriseAccount account={account} />}
      onCreate={historyOnly ? undefined : () => { sessions.select(null); setSidebarOpen(false); }} onDelete={id => { void sessions.remove(id).then(removed => { if (removed) conversation.clearOutbox(id); }); }} />
    <main className={`workspace${hasHeader ? "" : " no-agent-header"}`}>
      <div className="workspace-top">
        <header className="workspace-header" hidden={!hasHeader}>
          <button className="icon-button sidebar-open" aria-label="打开会话列表" aria-controls="session-sidebar" onClick={openSidebar}><Icon name="menu" /></button>
          <AgentTabs sessions={sessions.sessions} selected={sessions.selected} onSelect={sessions.select}>
            <WatchStatus key={mainId} sessionId={mainId} processes={processes.items} onStop={processes.stop}
              onChange={() => { void sessions.refresh(); }} onSelect={sessions.select} />
          </AgentTabs>
        </header>
        {!hasHeader && <button className="icon-button sidebar-open sidebar-open-no-header" aria-label="打开会话列表" aria-controls="session-sidebar"
          onClick={openSidebar}><Icon name="menu" /></button>}
        {error && <div className="error-banner" role="alert"><span>{error}</span>
          {!isDraft && conversation.error && !conversation.ready && <button onClick={conversation.retryHistory}>重新打开会话</button>}
          {sessions.error && <button onClick={sessions.retry}>重试</button>}
          {sessions.error && sessions.selected && <button className="icon-button" aria-label="关闭错误提示" onClick={sessions.clearError}><Icon name="close" size={16} /></button>}
        </div>}
      </div>
      <MessageList key={`messages:${sessions.selected ?? 'empty'}`} items={conversation.items} outbox={historyOnly ? undefined : conversation.outbox} onRetry={historyOnly ? undefined : conversation.retryMessage}
        busy={conversation.busy && (conversation.execution !== null || conversation.outbox.length === 0)} assistantId={conversation.assistantId}
        waitingCallIds={waitingCallIds} hasMore={conversation.hasMore} loadingMore={conversation.loadingMore}
        historyError={conversation.historyError} onLoadMore={() => { void conversation.loadMore(); }} revision={conversation.revision}
        sessionId={sessions.selected} images={conversation.images} canAnswer={!historyOnly && conversation.ready && conversation.connected}
        loading={sessions.loading || Boolean(sessions.selected && !conversation.ready && !conversation.error && !conversation.items.length)}
        historyOnly={historyOnly}
        footer={historyOnly ? <p className="account-preview" role="status">企业预览：暂不支持执行 Agent 或发送消息。</p> :
          <Composer key={`composer:${sessions.selected ?? 'empty'}`} ready={isDraft ? !sessions.loading : conversation.ready} connected={isDraft || conversation.connected}
            connectionFailed={!isDraft && conversation.connectionFailed}
            accessMode={isDraft ? newConversation.accessMode : approvals.snapshot?.mode ?? 'audit'}
            accessDisabled={isDraft ? draftSending : !approvals.snapshot || approvals.pending || Boolean(approvals.snapshot.pending.length)}
            onAccessChange={isDraft ? newConversation.setAccessMode : approvals.setMode}
            approvals={<ApprovalPanel requests={approvals.snapshot?.pending ?? []} sessionId={sessions.selected}
              disabled={approvals.pending} onDecide={approvals.decide} onStop={approvals.stop} />}
            contextUsage={conversation.contextUsage} readOnly={readOnly} sandbox={Boolean(account)}
            busy={!isDraft && conversation.busy} pending={isDraft ? draftSending ? 'send' : null : conversation.pending} model={isDraft ? newConversation.model : conversation.model} models={sessions.models}
            modelsRefreshing={sessions.modelsRefreshing} modelsError={sessions.modelsError} onRefreshModels={sessions.refreshModels}
            sessionId={sessions.selected} images={conversation.images} onUploaded={conversation.registerImage}
            guidance={conversation.guidance} guidanceActions={conversation.guidanceActions} runId={conversation.runId}
            guidanceOutbox={conversation.guidanceOutbox} onRetryGuidance={conversation.retryMessage}
            onDiscardRejected={conversation.discardRejected} onSendRejected={conversation.sendRejected}
            waitingForTool={conversation.items.some(item => item.kind === 'tool' && item.status === 'running' || item.kind === 'question' && item.status === 'pending')}
            onWithdraw={conversation.withdrawGuidance} onExpedite={conversation.expediteGuidance}
            onSend={isDraft ? newConversation.send : conversation.send} onGuide={conversation.guide} onStop={conversation.stop} onModelChange={isDraft ? newConversation.selectModel : conversation.switchModel} />
        } />
    </main>
  </div>;
}
