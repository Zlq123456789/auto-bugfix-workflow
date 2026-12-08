function switchInputTab(tab, el) {
  document.querySelectorAll('.seg-btn').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('tabJira').style.display = tab === 'jira' ? 'block' : 'none';
  document.getElementById('tabManual').style.display = tab === 'manual' ? 'block' : 'none';
  const manualBar = document.getElementById('manualSubmitBar');
  if (manualBar) manualBar.style.display = tab === 'manual' ? 'block' : 'none';
}


async function loadJiraIssues() {
  const box = document.getElementById('jiraIssuesList');
  box.innerHTML = '<div style="color:var(--ink-muted);font-size:12px;">正在从 Jira 拉取...</div>';
  const res = await fetch('/api/jira/issues');
  if (!res.ok) {
    const err = await res.json();
    box.innerHTML = `<div style="color:var(--red);font-size:12px;">${escapeHtml(err.detail || '加载失败')}</div>`;
    return;
  }
  const data = await res.json();
  if (!data.issues.length) {
    box.innerHTML = '<div style="color:var(--ink-muted);font-size:12px;">当前筛选下暂无待处理问题</div>';
    return;
  }
  box.innerHTML = data.issues.map(i => `
    <div class="jira-row">
      <div style="min-width:0;">
        <div style="font-weight:600;font-size:12px;">${escapeHtml(i.key)} <span style="font-weight:400;color:var(--ink-muted);">· ${escapeHtml(i.status)}</span></div>
        <div style="font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(i.summary)}</div>
      </div>
      <button class="btn btn-sm btn-primary" onclick="startJiraRun('${escapeHtml(i.key)}')">${(antigravityConnected || canSendToCurrentConversation()) ? '执行' : '拉取'}</button>
    </div>
  `).join('');
}

function addFiles(files) {
  for (const f of files) {
    if (f.type && f.type.startsWith('image/')) pastedFiles.push(f);
  }
  renderThumbs();
}

function renderThumbs() {
  const box = document.getElementById('thumbs');
  box.innerHTML = '';
  pastedFiles.forEach((f, idx) => {
    const div = document.createElement('div');
    div.className = 'thumb';
    const img = document.createElement('img');
    img.src = URL.createObjectURL(f);
    const btn = document.createElement('button');
    btn.textContent = '×';
    btn.onclick = () => { pastedFiles.splice(idx, 1); renderThumbs(); };
    div.appendChild(img);
    div.appendChild(btn);
    box.appendChild(div);
  });
}


function getSelectedTaskTemplateId() {
  const sel = document.getElementById('optTemplateId');
  return (sel && sel.value) || selectedTaskTemplateId || defaultTemplateId || 'builtin_bugfix';
}

function renderTaskTemplateSelector() {
  const sel = document.getElementById('optTemplateId');
  if (!sel) return;
  if (!workflowTemplates.length) {
    sel.innerHTML = '<option value="builtin_bugfix">Bug 修复流程 (默认)</option>';
    return;
  }
  sel.innerHTML = workflowTemplates.map(t => {
    const tags = [];
    if (t.id === defaultTemplateId || t.is_default) tags.push('默认');
    tags.push(t.is_builtin ? '内置' : '自定义');
    const stepTag = t.id === 'builtin_auto' ? '自动规划' : `${(t.stages || []).length}步`;
    return `<option value="${escapeHtml(t.id)}">${escapeHtml(t.name)} (${tags.join(' · ')} · ${stepTag})</option>`;
  }).join('');
  const targetId = (selectedTaskTemplateId && workflowTemplates.some(t => t.id === selectedTaskTemplateId))
    ? selectedTaskTemplateId
    : (defaultTemplateId && workflowTemplates.some(t => t.id === defaultTemplateId) ? defaultTemplateId : workflowTemplates[0].id);
  selectedTaskTemplateId = targetId;
  sel.value = targetId;
}

function onTaskTemplateSelectChange(tplId) {
  selectedTaskTemplateId = tplId || defaultTemplateId;
  renderTaskTemplateSelector();
  openTemplateWorkspace(selectedTaskTemplateId);
}

async function loadWorkflowTemplates(preserveSelection = true) {
  try {
    const res = await fetch('/api/workflow-templates');
    if (!res.ok) return;
    const data = await res.json();
    workflowTemplates = data.templates || [];
    defaultTemplateId = data.default_template_id || 'builtin_bugfix';
    if (!preserveSelection || !workflowTemplates.some(t => t.id === selectedTaskTemplateId)) {
      selectedTaskTemplateId = defaultTemplateId;
    }
    renderTaskTemplateSelector();
    if (templateStudioOpen) {
      if (!editingTemplateId || !workflowTemplates.some(t => t.id === editingTemplateId)) {
        editingTemplateId = defaultTemplateId;
      }
      renderTemplateStudio();
    } else if (
      !currentRun &&
      !currentRunId &&
      !(window.__AGY_MCP_APP__ && window.__AGY_MCP_APP__.getPendingRunId && window.__AGY_MCP_APP__.getPendingRunId()) &&
      workflowTemplates.length
    ) {
      openTemplateWorkspace(selectedTaskTemplateId);
    }
  } catch (_err) {
    // Ignore transient offline error
  }
}

async function startJiraRun(issueKey) {
  if (!issueKey || !issueKey.trim()) return showToast('请输入 Jira 单号', 'error');
  const inAuxPane = canSendToCurrentConversation();
  const shouldAutoSend = inAuxPane && Boolean(document.getElementById('optAutoClaim').checked);
  const res = await fetch('/api/runs/jira', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      issue_key: issueKey.trim(),
      submit_mr: document.getElementById('optSubmitMr').checked,
      run_typecheck: document.getElementById('optTypecheck').checked,
      post_jira_comment: document.getElementById('optJiraComment').checked,
      auto_claim: inAuxPane ? false : document.getElementById('optAutoClaim').checked,
      confirm_plan: Boolean(document.getElementById('optConfirmPlan')?.checked),
      commit_branch: document.getElementById('optCommitBranch').value,
      model: inAuxPane ? '' : document.getElementById('optModel').value,
      execution_mode: inAuxPane ? 'client' : executionMode,
      template_id: getSelectedTaskTemplateId(),
    })
  });
  const rec = await res.json();
  if (!res.ok) return showToast(rec.detail || '拉取失败', 'error');
  await loadRuns();
  await selectRun(rec.run_id);
  if (shouldAutoSend) {
    await runInCurrentConversation(rec.run_id, false);
  }
}

async function startManualRun() {
  const title = document.getElementById('manualTitle').value.trim();
  if (!title) return showToast('请填写任务标题', 'error');
  const inAuxPane = canSendToCurrentConversation();
  const shouldAutoSend = inAuxPane && Boolean(document.getElementById('optAutoClaim').checked);
  const fd = new FormData();
  fd.append('title', title);
  fd.append('description', document.getElementById('manualDesc').value);
  fd.append('submit_mr', document.getElementById('optSubmitMr').checked);
  fd.append('run_typecheck', document.getElementById('optTypecheck').checked);
  fd.append('auto_claim', inAuxPane ? 'false' : String(document.getElementById('optAutoClaim').checked));
  fd.append('confirm_plan', String(Boolean(document.getElementById('optConfirmPlan')?.checked)));
  fd.append('commit_branch', document.getElementById('optCommitBranch').value);
  fd.append('model', inAuxPane ? '' : document.getElementById('optModel').value);
  fd.append('execution_mode', inAuxPane ? 'client' : executionMode);
  fd.append('template_id', getSelectedTaskTemplateId());
  for (const f of pastedFiles) fd.append('images', f);
  const res = await fetch('/api/runs/manual', { method: 'POST', body: fd });
  const rec = await res.json();
  if (!res.ok) return showToast(rec.detail || '创建失败', 'error');
  pastedFiles = [];
  renderThumbs();
  document.getElementById('manualTitle').value = '';
  document.getElementById('manualDesc').value = '';
  await loadRuns();
  await selectRun(rec.run_id);
  if (shouldAutoSend) {
    await runInCurrentConversation(rec.run_id, false);
  }
}

function getModelSourceInfo(r) {
  const opts = r.options || {};
  let src = opts.model_source || '';
  if (!src) {
    if (r.antigravity_conversation_id || opts.model) src = 'web';
    else if (r.status === 'completed') src = 'client';
  }
  const label = opts.model_label || opts.model || (src === 'client' ? '跟随客户端当前模型' : '');
  return { src, label };
}

function renderModelSourceBadge(r, compact = false) {
  if (compact) return '';
  const { src, label } = getModelSourceInfo(r);
  if (!src || !label || label.startsWith('跟随')) return '';
  return `<span class="source-pill source-client">${escapeHtml(label)}</span>`;
}

function renderStatusTag(status, large = false) {
  const meta = RUN_STATUS_META[status] || { label: status, cls: 'tag-queued', spinner: false };
  const spinHtml = meta.spinner ? '<span class="spinner"></span>' : '';
  return `<span class="tag ${large ? 'tag-lg ' : ''}${meta.cls}">${spinHtml}${escapeHtml(meta.label)}</span>`;
}

function clearActiveRunSelection() {
  if (activeEs) { activeEs.close(); activeEs = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  currentRunId = null;
  currentRun = null;
  renderedDecisionKey = '';
  selectedDecisionOptionId = '';
  initialTabApplied = false;
  closeNodeDrawer();
  document.getElementById('activeWorkbench').style.display = 'none';
  if (!templateStudioOpen) {
    if (workflowTemplates.length) {
      openTemplateWorkspace(selectedTaskTemplateId || defaultTemplateId);
    } else {
      document.getElementById('emptyWorkbench').style.display = 'block';
    }
  }
  syncActiveRunItem(null);
}

async function deleteRunItem(event, runId) {
  event.stopPropagation();
  const res = await fetch(`/api/runs/${runId}`, { method: 'DELETE' });
  if (!res.ok) return;
  if (currentRunId === runId) {
    clearActiveRunSelection();
  }
  await loadRuns();
}

async function loadRuns() {
  const res = await fetch('/api/runs?summary=1');
  const data = await res.json();
  const box = document.getElementById('runsList');
  if (currentRunId && !data.runs.some(r => r.run_id === currentRunId)) {
    clearActiveRunSelection();
  }
  if (!data.runs.length) {
    const projLabel = targetRepoName ? `（${escapeHtml(targetRepoName)}）` : '';
    box.innerHTML = `<div class="empty-state" style="padding:20px;">当前项目${projLabel}暂无任务记录</div>`;
    return;
  }
  box.innerHTML = data.runs.map(r => {
    const title = r.bug.issue_key ? `${r.bug.issue_key} · ${r.bug.title}` : r.bug.title;
    const activeStage = (r.stages || []).find(s => s.status === 'running' || s.status === 'retrying' || s.status === 'waiting');
    const subText = r.status === 'waiting_input'
      ? '待你选择修改方向...'
      : (activeStage ? `正在${activeStage.label}...` : `${r.run_id} · ${r.changed_files?.length || 0} 个变更`);
    return `
      <div class="run-item ${r.run_id === currentRunId ? 'active' : ''}" data-run-id="${escapeHtml(r.run_id)}" onclick="selectRun('${escapeHtml(r.run_id)}')">
        <div style="min-width:0; flex:1;">
          <div class="run-item-title">${escapeHtml(title)}</div>
          <div class="run-item-sub mono">${escapeHtml(subText)} ${renderModelSourceBadge(r, true)}</div>
        </div>
        ${renderStatusTag(r.status)}
        <button class="btn-icon" title="删除记录" onclick="deleteRunItem(event, '${escapeHtml(r.run_id)}')">×</button>
      </div>
    `;
  }).join('');
}

function syncActiveRunItem(runId) {
  document.querySelectorAll('#runsList .run-item').forEach(el => {
    el.classList.toggle('active', el.dataset.runId === runId);
  });
}

async function selectRun(runId) {
  const seq = ++selectRunSeq;
  if (currentRunId !== runId || templateStudioOpen) {
    closeNodeDrawer();
  }
  if (currentRunId !== runId) {
    renderedDecisionKey = '';
    selectedDecisionOptionId = '';
  }
  templateStudioOpen = false;
  stopTemplateStudioSync();
  document.getElementById('templateWorkbench').style.display = 'none';
  currentRunId = runId;
  selectedStageKey = null;
  if (activeEs) { activeEs.close(); activeEs = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }

  syncActiveRunItem(runId);
  const ok = await refreshCurrentRun();
  if (seq !== selectRunSeq || currentRunId !== runId || !ok) return;
  if (!document.querySelector('#runsList .run-item')) {
    await loadRuns();
    if (seq !== selectRunSeq || currentRunId !== runId) return;
  }

  if (
    currentRun &&
    currentRun.run_id === runId &&
    window.__AGY_MCP_APP__ &&
    typeof window.__AGY_MCP_APP__.getPendingRunId === 'function' &&
    window.__AGY_MCP_APP__.getPendingRunId() === runId &&
    typeof window.__AGY_MCP_APP__.ackPendingRun === 'function'
  ) {
    window.__AGY_MCP_APP__.ackPendingRun(runId);
  }

  if (activeEs) { activeEs.close(); activeEs = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }

  activeEs = new EventSource(`/api/runs/${runId}/events`);
  activeEs.onmessage = () => refreshCurrentRun();
  activeEs.addEventListener('done', async () => {
    if (activeEs) { activeEs.close(); activeEs = null; }
    await refreshCurrentRun();
    await loadRuns();
  });

  let lastSig = currentRun ? `${currentRun.status}:${currentRun.current_node}` : '';
  pollTimer = setInterval(async () => {
    if (!currentRunId) return;
    await refreshCurrentRun();
    const nextSig = currentRun ? `${currentRun.status}:${currentRun.current_node}` : '';
    if (nextSig !== lastSig) {
      lastSig = nextSig;
      await loadRuns();
    }
    if (currentRun && !['queued', 'ready', 'running'].includes(currentRun.status)) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }, 2000);
}

async function refreshCurrentRun() {
  if (!currentRunId) return false;
  const targetId = currentRunId;
  const res = await fetch(`/api/runs/${targetId}`);
  if (res.status === 404) {
    if (
      window.__AGY_MCP_APP__ &&
      typeof window.__AGY_MCP_APP__.getPendingRunId === 'function' &&
      window.__AGY_MCP_APP__.getPendingRunId() === targetId &&
      typeof window.__AGY_MCP_APP__.ackPendingRun === 'function'
    ) {
      window.__AGY_MCP_APP__.ackPendingRun(targetId);
    }
    if (currentRunId === targetId) {
      clearActiveRunSelection();
    }
    return false;
  }
  if (!res.ok) return false;
  const runData = await res.json();
  if (currentRunId !== targetId) return false;
  currentRun = runData;
  renderWorkbench(currentRun);
  return true;
}
