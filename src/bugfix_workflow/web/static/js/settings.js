function toggleSettings(forceState) {
  settingsOpen = typeof forceState === 'boolean' ? forceState : !settingsOpen;
  document.getElementById('settingsDrawer').style.display = settingsOpen ? 'block' : 'none';
}

function syncJiraAuthFields() {
  const isBasic = document.getElementById('setJiraAuthType').value === 'basic';
  document.getElementById('jiraUserWrap').style.display = isBasic ? 'block' : 'none';
  document.getElementById('jiraPassWrap').style.display = isBasic ? 'block' : 'none';
  document.getElementById('jiraTokenWrap').style.display = isBasic ? 'none' : 'block';
}

function syncGitlabFields() {
  const mode = document.getElementById('setGitlabMode').value;
  document.getElementById('gitlabTokenWrap').style.display = mode === 'push_options' ? 'none' : 'block';
}


function resolveModelLabelById(modelId) {
  const found = modelOptions.find(o => o.id === modelId);
  if (found && found.label) return found.label.replace('（推荐 / 默认）', '');
  return modelId || 'Gemini 4 Neon High';
}

function renderTargetProjectNote() {
  const note = document.getElementById('clientModelNote');
  const webPicker = document.getElementById('webModelPickerWrap');
  const projName = targetRepoName || '当前项目';
  if (webPicker) {
    webPicker.style.display = (antigravityConnected && !canSendToCurrentConversation()) ? 'block' : 'none';
  }
  if (!note) return;
  if (canSendToCurrentConversation()) {
    note.className = 'exec-target-bar ready';
    note.innerHTML = `<span class="dot ok"></span><span>目标对话：${escapeHtml(projName)}（当前对话）</span>`;
  } else if (isDraftConversationView()) {
    note.className = 'exec-target-bar';
    note.innerHTML = `<span class="dot warn"></span><span>当前为草稿页，发送首条消息后可自动执行</span>`;
  } else if (antigravityConnected) {
    note.className = 'exec-target-bar ready';
    note.innerHTML = `<span class="dot ok"></span><span>目标项目：${escapeHtml(projName)}（新建独立对话）</span>`;
  } else if (clientAutoClaimActive) {
    note.className = 'exec-target-bar ready';
    note.innerHTML = `<span class="dot ok"></span><span>自动监听已开启，创建后将自动接单</span>`;
  } else {
    note.className = 'exec-target-bar';
    note.innerHTML = `<span class="dot"></span><span>本地待触发模式（创建后可手动或切到项目对话执行）</span>`;
  }
}

function setExecutionMode(mode) {
  executionMode = mode === 'client' ? 'client' : 'web';
  renderTargetProjectNote();
  syncActionLabels();
}

function syncActionLabels() {
  const autoClaim = Boolean(document.getElementById('optAutoClaim')?.checked ?? true);
  const lblAuto = document.getElementById('lblAutoClaim');
  if (canSendToCurrentConversation()) {
    if (lblAuto) lblAuto.textContent = '创建后在当前对话自动执行';
    document.getElementById('btnDirectJira').textContent = autoClaim ? '拉取并执行' : '拉取单据';
    document.getElementById('btnManualSubmit').textContent = autoClaim ? '创建并执行' : '创建任务';
    return;
  }
  const autoWeb = antigravityConnected && executionMode === 'web' && autoClaim;
  const autoClient = executionMode === 'client' && clientAutoClaimActive && autoClaim;
  if (lblAuto) lblAuto.textContent = '创建后自动开始执行';
  if (autoWeb || autoClient) {
    document.getElementById('btnDirectJira').textContent = '拉取并执行';
    document.getElementById('btnManualSubmit').textContent = '创建并执行';
  } else {
    document.getElementById('btnDirectJira').textContent = '拉取单据';
    document.getElementById('btnManualSubmit').textContent = '创建任务';
  }
}

function renderWatcherStatus(watcher) {
  const prevActive = clientAutoClaimActive;
  clientAutoClaimActive = Boolean(watcher && watcher.active);
  clientAutoClaimModel = (watcher && watcher.model_label) || '';
  const dot = document.getElementById('dotWatcher');
  const lbl = document.getElementById('lblWatcher');
  if (dot && lbl) {
    dot.className = clientAutoClaimActive ? 'dot ok' : 'dot';
    lbl.textContent = clientAutoClaimActive
      ? `自动监听中${clientAutoClaimModel ? ' (' + clientAutoClaimModel + ')' : ''}`
      : '监听未开启';
  }
  renderTargetProjectNote();
  syncActionLabels();
  if (prevActive !== clientAutoClaimActive && currentRun && currentRun.status === 'ready') {
    renderGuidanceBanner(currentRun);
  }
}

async function refreshAutoClaimStatus() {
  try {
    const res = await fetch('/api/auto-claim/status');
    if (!res.ok) return;
    const data = await res.json();
    renderWatcherStatus(data);
  } catch (_err) {
    // Ignore transient offline error
  }
}

function renderTopStatus(cfg) {
  antigravityConnected = Boolean(cfg.antigravity_connected);
  const projName = cfg.active_project_name || cfg.target_repo_name || targetRepoName || '当前项目';
  const cBranch = cfg.target_commit_branch || defaultCommitBranch || currentRepoBranch || '';
  const bBranch = cfg.target_base_branch || defaultBaseBranch || '';
  document.title = `AutoFlow · ${projName}`;
  if (!isGitRepo) {
    document.getElementById('repoChip').textContent = `${projName} · 非 Git 仓库`;
  } else if (cBranch && bBranch) {
    document.getElementById('repoChip').textContent = `${projName} · 提交 ${cBranch} → MR ${bBranch}`;
  } else {
    document.getElementById('repoChip').textContent = `${projName}${cBranch ? ' · ' + cBranch : ''}`;
  }

  if (antigravityConnected) {
    document.getElementById('dotMode').className = 'dot ok';
    document.getElementById('lblMode').textContent = '对话已连接';
  } else if (cfg.gemini_configured) {
    document.getElementById('dotMode').className = 'dot ok';
    document.getElementById('lblMode').textContent = `模型: ${cfg.gemini_model}`;
  } else {
    document.getElementById('dotMode').className = 'dot warn';
    document.getElementById('lblMode').textContent = '手动触发模式';
  }

  renderWatcherStatus(cfg.auto_claim_watcher || {});
  syncActionLabels();

  document.getElementById('dotJira').className = cfg.jira_configured ? 'dot ok' : 'dot warn';
  document.getElementById('lblJira').textContent = cfg.jira_configured
    ? `Jira (${cfg.jira_auth_type === 'basic' ? '账号密码' : 'PAT'})`
    : 'Jira 未配置';

  document.getElementById('dotGitlab').className = 'dot ok';
  document.getElementById('lblGitlab').textContent = cfg.gitlab_use_api ? 'GitLab Token' : 'GitLab 本机凭据';
}

function populateModelSelect(selectEl, selectedValue) {
  if (!selectEl) return;
  const opts = modelOptions.length
    ? modelOptions
    : [{ id: 'gemini-4-neon-high', label: 'Gemini 4 Neon High（推荐 / 默认）' }];
  selectEl.innerHTML = opts
    .map(o => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.label)}</option>`)
    .join('');
  const target = selectedValue || defaultAntigravityModel;
  if ([...selectEl.options].some(o => o.value === target)) {
    selectEl.value = target;
  }
}

function populateBranchSelect(selectEl, selectedValue, allowNewOption = true) {
  if (!selectEl) return;
  if (!isGitRepo) {
    selectEl.innerHTML = '<option value="">当前目录非 Git 仓库（直接工作区执行）</option>';
    return;
  }
  const list = [...repoBranches];
  if (defaultCommitBranch && !list.includes(defaultCommitBranch)) list.unshift(defaultCommitBranch);
  if (selectedValue && selectedValue !== '__new__' && !list.includes(selectedValue)) list.unshift(selectedValue);
  const opts = list.map(b => {
    const tags = [];
    if (b === defaultCommitBranch) tags.push('默认');
    if (b === currentRepoBranch) tags.push('当前检出');
    const label = tags.length ? `${b} (${tags.join(' · ')})` : b;
    return `<option value="${escapeHtml(b)}">${escapeHtml(label)}</option>`;
  });
  if (allowNewOption) {
    opts.push('<option value="__new__">每次自动新建分支 (fix/单号)</option>');
  }
  selectEl.innerHTML = opts.join('');
  const target = selectedValue || defaultCommitBranch || list[0] || '';
  if (target && [...selectEl.options].some(o => o.value === target)) {
    selectEl.value = target;
  }
}

function renderGlobalProjectSwitcher() {
  const sel = document.getElementById('globalProjectSelect');
  if (!sel) return;
  const allowSwitch = (activeViewMode === 'global' || activeViewMode === 'standalone') && knownProjects.length > 1;
  if (!allowSwitch) {
    sel.style.display = 'none';
    return;
  }
  sel.innerHTML = knownProjects.map((p, idx) => {
    const label = p.project_name || p.repo_path || `项目 ${idx + 1}`;
    return `<option value="${idx}">${escapeHtml(label)}</option>`;
  }).join('');
  const activeIdx = knownProjects.findIndex(p =>
    (targetProjectId && p.project_id === targetProjectId) ||
    (targetRepoPath && p.repo_path === targetRepoPath)
  );
  if (activeIdx >= 0) sel.value = String(activeIdx);
  sel.style.display = 'inline-block';
}

async function switchGlobalProject(idxStr) {
  const p = knownProjects[Number(idxStr)];
  if (!p) return;
  const ctx = {
    projectId: p.project_id || '',
    projectName: p.project_name || '',
    repoPath: p.repo_path || '',
    viewMode: activeViewMode || 'global',
  };
  if (window.__AGY_MCP_APP__ && window.__AGY_MCP_APP__.setProjectOverride) {
    window.__AGY_MCP_APP__.setProjectOverride(ctx);
  } else {
    standaloneProjectOverride = ctx;
  }
  clearActiveRunSelection();
  await Promise.allSettled([
    loadSettings(),
    loadBranches(),
    loadWorkflowTemplates(false),
    loadRuns(),
  ]);
}

async function loadBranches() {
  try {
    const res = await fetch('/api/branches');
    if (!res.ok) return;
    const data = await res.json();
    repoBranches = data.branches || [];
    currentRepoBranch = data.current_branch || '';
    if (typeof data.is_git_repo === 'boolean') isGitRepo = data.is_git_repo;
    defaultCommitBranch = data.default_commit_branch || '';
    defaultBaseBranch = data.target_base_branch || '';
  } catch (_err) {
    // Keep fallback branch list if offline
  }
  const optEl = document.getElementById('optCommitBranch');
  const setEl = document.getElementById('setCommitBranch');
  populateBranchSelect(optEl, optEl?.value || defaultCommitBranch, true);
  populateBranchSelect(setEl, defaultCommitBranch, true);
}

async function loadSettings() {
  const res = await fetch('/api/settings');
  const cfg = await res.json();
  modelOptions = cfg.antigravity_model_options || [];
  defaultAntigravityModel = cfg.antigravity_model || 'gemini-4-neon-high';
  targetRepoName = cfg.active_project_name || cfg.target_repo_name || '当前项目';
  targetProjectId = cfg.active_project_id || cfg.antigravity_target_project_id || '';
  targetRepoPath = cfg.active_repo_path || cfg.target_repo_path || '';
  activeViewMode = cfg.active_view_mode || 'standalone';
  isDefaultProject = cfg.is_default_project !== false;
  isGitRepo = cfg.is_git_repo !== false;
  knownProjects = cfg.known_projects || [];
  currentJiraProjectKey = (cfg.jira_project_key || '').trim();
  defaultCommitBranch = cfg.target_commit_branch || '';
  defaultBaseBranch = cfg.target_base_branch || '';

  renderTopStatus(cfg);
  renderGlobalProjectSwitcher();
  populateModelSelect(document.getElementById('setAgModel'), defaultAntigravityModel);
  populateModelSelect(document.getElementById('optModel'), defaultAntigravityModel);
  document.getElementById('setTargetProjectId').value = targetProjectId;
  renderTargetProjectNote();
  populateBranchSelect(document.getElementById('optCommitBranch'), document.getElementById('optCommitBranch')?.value || defaultCommitBranch, true);
  populateBranchSelect(document.getElementById('setCommitBranch'), defaultCommitBranch, true);
  document.getElementById('setJiraAuthType').value = cfg.jira_auth_type || 'basic';
  document.getElementById('setJiraUrl').value = cfg.jira_base_url || '';
  document.getElementById('setJiraUsername').value = cfg.jira_username || '';
  document.getElementById('setJiraProject').value = currentJiraProjectKey;
  document.getElementById('setJiraFilter').value = cfg.jira_quick_filter_id ?? '';
  document.getElementById('setGitlabMode').value = cfg.gitlab_mr_mode || 'auto';
  document.getElementById('jiraPassHint').textContent = cfg.jira_has_password ? '(已保存)' : '';
  document.getElementById('jiraTokenHint').textContent = cfg.jira_has_token ? '(已保存)' : '';
  document.getElementById('gitlabTokenHint').textContent = cfg.gitlab_has_token ? '(已保存)' : '';

  const issueInput = document.getElementById('directIssueKey');
  const filterLbl = document.getElementById('jiraFilterLabel');
  const jiraBox = document.getElementById('jiraIssuesList');
  if (currentJiraProjectKey) {
    if (issueInput) issueInput.placeholder = `输入 Jira 单号，如 ${currentJiraProjectKey}-219`;
    if (filterLbl) filterLbl.textContent = `${currentJiraProjectKey} · 筛选 ${cfg.jira_quick_filter_id}`;
  } else {
    if (issueInput) issueInput.placeholder = '当前项目未绑定 Jira';
    if (filterLbl) filterLbl.textContent = `${targetRepoName} · 未绑定 Jira`;
    if (jiraBox) {
      jiraBox.innerHTML = `<div style="color:var(--ink-muted); font-size:12px; padding:4px 0;">当前项目未绑定 Jira</div>`;
    }
  }

  if (!initialTabApplied) {
    initialTabApplied = true;
    if (!currentJiraProjectKey) {
      const manualBtn = document.getElementById('segTabManual');
      if (manualBtn) switchInputTab('manual', manualBtn);
    }
  }

  syncJiraAuthFields();
  syncGitlabFields();
  if (!cfg.jira_configured && isDefaultProject) toggleSettings(true);
}

async function saveSettings(testJira) {
  const fb = document.getElementById('settingsFeedback');
  fb.style.color = 'var(--ink-muted)';
  fb.textContent = testJira ? '正在保存并测试连接...' : '正在保存...';
  const filterRaw = document.getElementById('setJiraFilter').value;
  const payload = {
    antigravity_model: document.getElementById('setAgModel').value,
    antigravity_target_project_id: document.getElementById('setTargetProjectId').value.trim(),
    target_commit_branch: document.getElementById('setCommitBranch').value,
    jira_base_url: document.getElementById('setJiraUrl').value.trim(),
    jira_auth_type: document.getElementById('setJiraAuthType').value,
    jira_username: document.getElementById('setJiraUsername').value.trim(),
    jira_password: document.getElementById('setJiraPassword').value,
    jira_token: document.getElementById('setJiraToken').value,
    jira_project_key: document.getElementById('setJiraProject').value.trim(),
    jira_quick_filter_id: filterRaw === '' ? null : Number(filterRaw),
    gitlab_mr_mode: document.getElementById('setGitlabMode').value,
    gitlab_private_token: document.getElementById('setGitlabToken').value,
    test_jira: testJira,
  };
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    fb.style.color = 'var(--red)';
    fb.textContent = data.detail || '保存失败';
    return;
  }
  document.getElementById('setJiraPassword').value = '';
  document.getElementById('setJiraToken').value = '';
  document.getElementById('setGitlabToken').value = '';
  await loadSettings();

  if (data.jira_test) {
    if (data.jira_test.ok) {
      const u = data.jira_test.user || {};
      fb.style.color = 'var(--green)';
      fb.textContent = `连接成功：${u.display_name || u.name || '已登录'}`;
      loadJiraIssues();
    } else {
      fb.style.color = 'var(--red)';
      fb.textContent = `已保存，但测试失败：${data.jira_test.error}`;
    }
  } else {
    fb.style.color = 'var(--green)';
    fb.textContent = '配置已保存';
    if (data.settings && data.settings.jira_configured) loadJiraIssues();
  }
}
