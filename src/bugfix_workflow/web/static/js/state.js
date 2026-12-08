const RUN_STATUS_META = {
  ready: { label: '待触发执行', cls: 'tag-ready', spinner: false },
  queued: { label: '排队等待', cls: 'tag-queued', spinner: false },
  running: { label: '处理中', cls: 'tag-running', spinner: true },
  waiting_input: { label: '待选择方向', cls: 'tag-waiting_input', spinner: false },
  completed: { label: '已完成', cls: 'tag-completed', spinner: false },
  handoff: { label: '需人工介入', cls: 'tag-handoff', spinner: false },
  failed: { label: '执行失败', cls: 'tag-failed', spinner: false },
};

const STAGE_STATUS_TEXT = {
  pending: '未开始',
  waiting: '待触发',
  running: '处理中...',
  retrying: '重试修复中...',
  done: '已完成',
  failed: '失败',
  skipped: '已跳过',
};

let pastedFiles = [];
let currentRunId = null;
let currentRun = null;
let selectRunSeq = 0;
let selectedStageKey = null;
let activeEs = null;
let pollTimer = null;
let settingsOpen = false;
let antigravityConnected = false;
let clientAutoClaimActive = false;
let clientAutoClaimModel = '';
let executionMode = 'web';
let targetRepoName = '';
let targetProjectId = '';
let targetRepoPath = '';
let activeViewMode = 'standalone';
let isDefaultProject = true;
let isGitRepo = true;
let currentJiraProjectKey = '';
let knownProjects = [];
let standaloneProjectOverride = null;
let initialTabApplied = false;
let modelOptions = [];
let defaultAntigravityModel = 'gemini-4-neon-high';
let repoBranches = [];
let currentRepoBranch = '';
let defaultCommitBranch = '';
let defaultBaseBranch = '';
let drawerOpen = false;
let drawerMode = 'detail';
let drawerScope = 'run';
let addAfterKey = 'deliver';
let drawerDirty = false;
let lastDagNodes = [];
let workflowTemplates = [];
let defaultTemplateId = 'builtin_bugfix';
let selectedTaskTemplateId = '';
let templateStudioOpen = false;
let editingTemplateId = '';
let editingTemplateDraft = null;
let templatePollTimer = null;
const DELETED_NODES_STORAGE_KEY = 'autoflow_deleted_nodes_v1';
let deletedTemplateNodesByTpl = (() => {
  try {
    const raw = localStorage.getItem(DELETED_NODES_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (_e) {
    return {};
  }
})();
let lastImpactReport = null;

(function initStandaloneFetchContext() {
  const origFetch = window.fetch.bind(window);
  const sp = new URLSearchParams(window.location.search || '');
  const qpPid = (sp.get('project_id') || sp.get('project') || '').trim();
  const qpRepo = (sp.get('repo_path') || sp.get('repo') || '').trim();
  const qpName = (sp.get('project_name') || '').trim();
  if (qpPid || qpRepo) {
    standaloneProjectOverride = { projectId: qpPid, repoPath: qpRepo, projectName: qpName };
  }
  window.fetch = function projectAwareFetch(input, init = {}) {
    const rawUrl = typeof input === 'string' ? input : (input && input.url) || '';
    if (!rawUrl.startsWith('/api/') || window.__AGY_MCP_APP__ || !standaloneProjectOverride) {
      return origFetch(input, init);
    }
    const headers = new Headers((init && init.headers) || {});
    if (!headers.has('x-bugfix-context')) {
      headers.set('x-bugfix-context', encodeURIComponent(JSON.stringify(standaloneProjectOverride)));
    }
    return origFetch(input, Object.assign({}, init, { headers }));
  };
})();

const DAG_PALETTE = {
  trigger: { fill: '#f6f8fa', stroke: '#94a3b8', pillBg: '#eaeef2', pillText: '#59636e' },
  done: { fill: '#f6fff8', stroke: '#4ac26b', pillBg: '#dafbe1', pillText: '#1a7f37' },
  running: { fill: '#eff8ff', stroke: '#0969da', pillBg: '#ddf4ff', pillText: '#0969da' },
  retrying: { fill: '#fffdf0', stroke: '#d4a72c', pillBg: '#fff8c5', pillText: '#9a6700' },
  waiting: { fill: '#fffdf0', stroke: '#d4a72c', pillBg: '#fff8c5', pillText: '#9a6700' },
  failed: { fill: '#fff5f5', stroke: '#cf222e', pillBg: '#ffebe9', pillText: '#cf222e' },
  skipped: { fill: '#f6f8fa', stroke: '#d0d7de', pillBg: '#eaeef2', pillText: '#59636e' },
  pending: { fill: '#ffffff', stroke: '#d0d7de', pillBg: '#f6f8fa', pillText: '#59636e' },
};

const ACTION_TYPE_LABELS = {
  ai_task: '任务步骤',
  git_push: 'Git 提交推送',
  git_merge: '分支合并',
  shell_cmd: 'Shell 命令',
};

const BUILTIN_NODE_NUMBERS = {
  intake: '1. 拉取单据',
  rules: '2. 读取规范',
  sandbox: '3. 隔离分支',
  locate: '4. 定位根因',
  patch: '5. 修改代码',
  verify: '6. 代码校验',
  review: '7. 变更复核',
  deliver: '8. 提交交付',
};

const DEFAULT_BUGFIX_LABELS = {
  intake: '拉取单据',
  rules: '读取规范',
  sandbox: '隔离分支',
  locate: '定位根因',
  patch: '编写修复',
  verify: '代码校验',
  review: 'Diff 自检',
  deliver: '提交交付',
};


const pipelineZoomState = { template: null, run: null };


let confirmDialogResolver = null;


let selectedDecisionOptionId = '';
let renderedDecisionKey = '';


let appBootReady = false;
