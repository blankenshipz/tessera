/** Every place in the app. Parameters are identifiers only: a credential, a record or free
 * text cannot be put in navigation state. */
export type TabId = 'workspace' | 'inbox' | 'campaigns' | 'agents' | 'more';

export type Route =
  | { name: 'profiles' } | { name: 'profileEdit'; profileId?: string } | { name: 'unlock'; profileId: string }
  | { name: 'projects' } | { name: 'hub' } | { name: 'projectModules' }
  | { name: 'experiments' } | { name: 'experiment'; experimentId: string }
  | { name: 'campaignRun'; campaignId: string } | { name: 'campaignLogs'; campaignId: string } | { name: 'campaignOutputs'; campaignId: string }
  | { name: 'artifacts' } | { name: 'manifest'; manifestId: string } | { name: 'releasedArtifact'; manifestId?: string; artifactId?: string }
  | { name: 'plans' } | { name: 'plan'; taskId: string } | { name: 'decisions' }
  | { name: 'studies' } | { name: 'study'; studyId: string }
  | { name: 'threads' } | { name: 'thread'; threadId: string } | { name: 'workbench' }
  | { name: 'operations' } | { name: 'remoteWorkflow'; operationId: string } | { name: 'grant'; grantId: string }
  | { name: 'campaigns' } | { name: 'campaign'; campaignId: string } | { name: 'waveDigest'; label: string }
  | { name: 'delegations' } | { name: 'pendingCampaigns'; delegationId: string } | { name: 'authority' }
  | { name: 'agents' } | { name: 'agent'; agent: string } | { name: 'agentLog'; agent: string }
  | { name: 'health' } | { name: 'inbox' }
  | { name: 'admin' } | { name: 'modules' } | { name: 'experimentDefinitions' }
  | { name: 'mcpConnectors' } | { name: 'mcpConnector'; connectorId: string }
  | { name: 'trading' } | { name: 'tradingPreview' } | { name: 'tradingInspect' }
  | { name: 'tradingUniverse' } | { name: 'tradingSecurity'; securityId: string }
  | { name: 'tradingProposals' } | { name: 'archiveStatus' }
  | { name: 'more' } | { name: 'settings' } | { name: 'appearance' };

export type ModalRoute =
  | { name: 'campaignDecision'; campaignId: string; action: string }
  | { name: 'mcpToolApproval'; approvalId: string };
export type RouteName = Route['name'];

export const TABS: { id: TabId; title: string; root: Route }[] = [
  { id: 'workspace', title: 'Workspace', root: { name: 'projects' } },
  { id: 'inbox', title: 'Inbox', root: { name: 'inbox' } },
  { id: 'campaigns', title: 'Campaigns', root: { name: 'campaigns' } },
  { id: 'agents', title: 'Agents', root: { name: 'agents' } },
  { id: 'more', title: 'More', root: { name: 'more' } },
];

export const TITLES: Record<RouteName, string> = {
  profiles: 'Connections', profileEdit: 'Connection', unlock: 'Unlock', projects: 'Projects', hub: 'Workspace', projectModules: 'Domain modules',
  experiments: 'Experiments', experiment: 'Experiment', campaignRun: 'Run', campaignLogs: 'Run status and logs', campaignOutputs: 'Outputs',
  artifacts: 'Artifacts', manifest: 'Manifest', releasedArtifact: 'Released artifact', plans: 'Plans', plan: 'Plan', decisions: 'Decisions',
  studies: 'Research ledger', study: 'Study', threads: 'Conversation', thread: 'Thread', workbench: 'Coordinator',
  operations: 'Operations', remoteWorkflow: 'Remote workflow', grant: 'Execution grant',
  campaigns: 'Campaigns', campaign: 'Campaign', waveDigest: 'Wave digest', delegations: 'Approval delegations',
  pendingCampaigns: 'Pending campaigns', authority: 'Unattended authority', agents: 'Hosted agents', agent: 'Agent', agentLog: 'Agent log',
  health: 'Operator health', inbox: 'Inbox & involvement', admin: 'Administration', modules: 'Research modules', experimentDefinitions: 'Plans and gates',
  mcpConnectors: 'MCP connectors', mcpConnector: 'MCP connector',
  trading: 'Trading', tradingPreview: 'Dry-run preview', tradingInspect: 'Inspection and diagnostics', tradingUniverse: 'Universe', tradingSecurity: 'Security', tradingProposals: 'Trading proposals', archiveStatus: 'Vendor archive',
  more: 'More', settings: 'Settings', appearance: 'Appearance',
};
