function branchSelectOptionsHtml(selectedVal, includeAutoFallback = false) {
  const list = repoBranches.length ? [...repoBranches] : (defaultCommitBranch ? [defaultCommitBranch] : []);
  if (defaultCommitBranch && !list.includes(defaultCommitBranch)) list.unshift(defaultCommitBranch);
  if (selectedVal && !list.includes(selectedVal)) list.unshift(selectedVal);
  const prefix = includeAutoFallback ? '<option value="">跟随当前任务提交分支</option>' : '';
  return prefix + list.map(b => `<option value="${escapeHtml(b)}" ${b === selectedVal ? 'selected' : ''}>${escapeHtml(b)}</option>`).join('');
}

function renderNodeParamFields(prefix, actionType, params = {}) {
  const wrap = document.getElementById(prefix + 'NodeParamsWrap');
  if (!wrap) return;
  const fallbackBranch = resolveRunCommitBranch(currentRun || {});
  if (actionType === 'git_push') {
    const br = params.branch || '';
    const mrTarget = params.mr_target || defaultBaseBranch || 'dev';
    wrap.innerHTML = `
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
        <div>
          <label>推送目标分支</label>
          <select id="${prefix}ParamBranch" onchange="markDrawerDirty()">${branchSelectOptionsHtml(br, true)}</select>
        </div>
        <div>
          <label>MR 目标分支（仅提 MR 时）</label>
          <select id="${prefix}ParamMrTarget" onchange="markDrawerDirty()">${branchSelectOptionsHtml(mrTarget, false)}</select>
        </div>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:6px;">
        <label class="check-item"><input type="checkbox" id="${prefix}ParamAutoCommit" ${params.auto_commit ? 'checked' : ''} onchange="markDrawerDirty()" /> 若主工作区有改动先自动提交</label>
        <label class="check-item"><input type="checkbox" id="${prefix}ParamCreateMr" ${params.create_mr ? 'checked' : ''} onchange="markDrawerDirty()" /> 推送时附带创建 GitLab MR</label>
      </div>
      <div style="margin-top:6px;">
        <label>Commit 信息（可选，留空用下方任务内容）</label>
        <input type="text" id="${prefix}ParamCommitMsg" value="${escapeHtml(params.commit_message || '')}" placeholder="例如：fix: 补充校验后提交" oninput="markDrawerDirty()" />
      </div>
    `;
  } else if (actionType === 'git_merge') {
    const src = params.source_branch || '';
    const tgt = params.target_branch || (repoBranches.find(b => b !== (fallbackBranch.startsWith('自动') ? defaultCommitBranch : fallbackBranch) && b !== 'master') || 'ha-test');
    const pushAfter = params.push_after_merge !== false;
    wrap.innerHTML = `
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
        <div>
          <label>源分支（被合并）</label>
          <select id="${prefix}ParamSourceBranch" onchange="markDrawerDirty()">${branchSelectOptionsHtml(src, true)}</select>
        </div>
        <div>
          <label>目标分支（合入到）</label>
          <select id="${prefix}ParamTargetBranch" onchange="markDrawerDirty()">${branchSelectOptionsHtml(tgt, false)}</select>
        </div>
      </div>
      <label class="check-item" style="margin-top:6px;"><input type="checkbox" id="${prefix}ParamPushAfterMerge" ${pushAfter ? 'checked' : ''} onchange="markDrawerDirty()" /> 合并成功后自动推送目标分支到 origin</label>
    `;
  } else if (actionType === 'shell_cmd') {
    wrap.innerHTML = `
      <div>
        <label>Shell 命令（在目标仓库根目录执行）</label>
        <input type="text" class="mono" id="${prefix}ParamCommand" value="${escapeHtml(params.command || '')}" placeholder="例如：pnpm lint 或 git status" oninput="markDrawerDirty()" />
      </div>
    `;
  } else {
    wrap.innerHTML = '';
  }
}

function markDrawerDirty() {
  drawerDirty = true;
}

function syncNodeParamFields(prefix) {
  markDrawerDirty();
  const actionType = document.getElementById(prefix + 'NodeActionType')?.value || 'ai_task';
  renderNodeParamFields(prefix, actionType, {});
}

function collectNodeParams(prefix, actionType) {
  if (actionType === 'git_push') {
    return {
      branch: document.getElementById(prefix + 'ParamBranch')?.value || '',
      mr_target: document.getElementById(prefix + 'ParamMrTarget')?.value || defaultBaseBranch || 'dev',
      auto_commit: Boolean(document.getElementById(prefix + 'ParamAutoCommit')?.checked),
      create_mr: Boolean(document.getElementById(prefix + 'ParamCreateMr')?.checked),
      commit_message: document.getElementById(prefix + 'ParamCommitMsg')?.value?.trim() || '',
    };
  }
  if (actionType === 'git_merge') {
    return {
      source_branch: document.getElementById(prefix + 'ParamSourceBranch')?.value || '',
      target_branch: document.getElementById(prefix + 'ParamTargetBranch')?.value || '',
      push_after_merge: Boolean(document.getElementById(prefix + 'ParamPushAfterMerge')?.checked),
    };
  }
  if (actionType === 'shell_cmd') {
    return {
      command: document.getElementById(prefix + 'ParamCommand')?.value?.trim() || '',
    };
  }
  return {};
}

function openAddNodeDrawer(afterKey, scope = 'run') {
  const targetScope = scope === 'template' ? 'template' : 'run';
  if (targetScope === 'run' && !currentRun) return;
  if (targetScope === 'template' && !editingTemplateDraft) return;
  if (targetScope === 'template' && editingTemplateDraft.is_builtin) {
    showToast('内置预设模板不可直接修改，请先点击「另存为新模板」或「+ 新建模板」后再增删节点。', 'info');
    return;
  }

  const stages = targetScope === 'template' ? (editingTemplateDraft.stages || []) : (currentRun.stages || []);
  drawerScope = targetScope;
  addAfterKey = afterKey || (stages.length ? stages[stages.length - 1].key : '__start__');
  drawerMode = 'add';
  drawerDirty = false;
  drawerOpen = true;

  const afterNode = lastDagNodes.find(n => n.key === addAfterKey);
  const afterTitle = addAfterKey === '__start__' ? '流程起点' : (afterNode ? afterNode.title : addAfterKey);

  document.getElementById('drawerHeader').innerHTML = `
    <div style="min-width:0;">
      <div class="drawer-title-row">
        <span>在「${escapeHtml(afterTitle)}」后新增节点</span>
      </div>
      <div class="drawer-time">${targetScope === 'template' ? '保存至当前自定义模板' : '配置节点名称、执行方式与具体内容'}</div>
    </div>
    <div class="drawer-nav">
      <button class="btn-icon" title="关闭 (Esc)" onclick="closeNodeDrawer()">×</button>
    </div>
  `;

  const actionButtonsHtml = targetScope === 'template'
    ? `
        <button type="button" class="btn btn-primary" id="btnAddNodeSave" onclick="submitNewNode(false)">添加到模板</button>
        <button type="button" class="btn" onclick="closeNodeDrawer()">取消</button>
      `
    : `
        <button type="button" class="btn" id="btnAddNodeSave" onclick="submitNewNode(false)">添加到流程图</button>
        <button type="button" class="btn btn-primary" id="btnAddNodeExec" onclick="submitNewNode(true)">添加并执行</button>
        <button type="button" class="btn" onclick="closeNodeDrawer()">取消</button>
      `;

  document.getElementById('drawerBody').innerHTML = `
    <div>
      <div class="drawer-sec-title">节点类型</div>
      <div class="preset-row">
        <button type="button" class="preset-chip" onclick="applyAddNodePreset('ai_task')">自定义步骤</button>
        <button type="button" class="preset-chip" onclick="applyAddNodePreset('git_push')">Git 推送</button>
        <button type="button" class="preset-chip" onclick="applyAddNodePreset('git_merge')">分支合并</button>
        <button type="button" class="preset-chip" onclick="applyAddNodePreset('shell_cmd')">Shell 命令</button>
      </div>
    </div>
    <div class="node-ctrl-box">
      <div>
        <label>节点名称 *</label>
        <input type="text" id="addNodeLabel" placeholder="例如：需求拆解 / 推送分支 / 代码评审" />
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
        <div>
          <label>执行方式</label>
          <select id="addNodeActionType" onchange="syncNodeParamFields('add')">
            <option value="ai_task">自定义任务步骤</option>
            <option value="git_push">Git 提交并推送分支</option>
            <option value="git_merge">Git 合并到目标分支</option>
            <option value="shell_cmd">执行 Shell 命令</option>
          </select>
        </div>
        <div>
          <label>触发方式</label>
          <select id="addNodeTriggerMode" onchange="markDrawerDirty()">
            <option value="auto">随流程自动执行</option>
            <option value="manual">需手动点击执行（人工门禁）</option>
          </select>
        </div>
      </div>
      <div id="addNodeParamsWrap"></div>
      <div>
        <label>步骤说明</label>
        <textarea id="addNodeInstruction" placeholder="描述该节点的执行要求或处理逻辑..."></textarea>
      </div>
      <div class="node-actions-row">
        ${actionButtonsHtml}
      </div>
      <div id="addNodeFb" style="font-size:12px;"></div>
    </div>
  `;

  applyAddNodePreset('ai_task');
  document.getElementById('drawerBackdrop').classList.add('open');
  document.getElementById('nodeDrawer').classList.add('open');
}

function applyAddNodePreset(kind) {
  const labelEl = document.getElementById('addNodeLabel');
  const typeEl = document.getElementById('addNodeActionType');
  const triggerEl = document.getElementById('addNodeTriggerMode');
  const instEl = document.getElementById('addNodeInstruction');
  if (!labelEl || !typeEl || !instEl) return;
  const br = resolveRunCommitBranch(currentRun || {});
  const cleanBr = br.startsWith('自动') ? defaultCommitBranch : br;
  typeEl.value = kind;
  if (triggerEl) {
    triggerEl.value = (kind === 'git_push' || kind === 'git_merge') ? 'manual' : 'auto';
  }
  if (kind === 'git_push') {
    labelEl.value = '推送 Git';
    instEl.value = '推送当前任务分支到 origin（若工作区有未提交改动可勾选自动提交）';
    renderNodeParamFields('add', 'git_push', { branch: '', mr_target: defaultBaseBranch || 'dev', auto_commit: false, create_mr: false });
  } else if (kind === 'git_merge') {
    const tgt = repoBranches.find(b => b !== cleanBr && b !== 'master' && !b.startsWith('fix/')) || 'ha-test';
    labelEl.value = `合并到 ${tgt}`;
    instEl.value = `将 ${cleanBr} 合并到 ${tgt} 并推送到远程`;
    renderNodeParamFields('add', 'git_merge', { source_branch: cleanBr, target_branch: tgt, push_after_merge: true });
  } else if (kind === 'shell_cmd') {
    labelEl.value = '运行校验命令';
    instEl.value = '在目标仓库执行指定命令并记录输出结果';
    renderNodeParamFields('add', 'shell_cmd', { command: 'git status --short' });
  } else {
    labelEl.value = '自定义步骤';
    instEl.value = '';
    renderNodeParamFields('add', 'ai_task', {});
  }
}

function summarizeNodeDescription(actionType, instruction, params) {
  const instLine = String(instruction || '').trim().split('\n')[0] || '';
  if (actionType === 'git_push') {
    const br = (params && params.branch) ? String(params.branch).trim() : '';
    return br ? `推送分支 ${br} 到 origin` : '推送当前任务分支到 origin';
  }
  if (actionType === 'git_merge') {
    const src = (params && params.source_branch) || defaultCommitBranch || '源分支';
    const tgt = (params && params.target_branch) || '目标分支';
    return `合并 ${src} → ${tgt}`;
  }
  if (actionType === 'shell_cmd') {
    const cmd = (params && params.command) || instLine;
    return cmd ? `命令: ${cmd.slice(0, 36)}` : '执行自定义命令';
  }
  return instLine ? instLine.slice(0, 44) : '自定义任务步骤';
}

async function persistEditingTemplateStages(nextStages, feedbackText = '模板节点已保存') {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return false;
  const res = await fetch(`/api/workflow-templates/${encodeURIComponent(editingTemplateDraft.id)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      name: document.getElementById('tplEditorName')?.value?.trim() || editingTemplateDraft.name,
      description: document.getElementById('tplEditorDesc')?.value?.trim() ?? editingTemplateDraft.description,
      stages: nextStages,
    }),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || '保存模板失败', 'error');
    return false;
  }
  workflowTemplates = data.templates || workflowTemplates;
  defaultTemplateId = data.default_template_id || defaultTemplateId;
  editingTemplateDraft = JSON.parse(JSON.stringify(data.template));
  renderTaskTemplateSelector();
  renderTemplateStudio();
  const fb = document.getElementById('tplStudioFeedback');
  if (fb) {
    fb.style.color = 'var(--green)';
    fb.textContent = feedbackText;
    setTimeout(() => { if (fb) fb.textContent = ''; }, 3000);
  }
  return true;
}

async function submitNewNode(runImmediately) {
  const label = document.getElementById('addNodeLabel')?.value?.trim() || '';
  const actionType = document.getElementById('addNodeActionType')?.value || 'ai_task';
  const triggerMode = document.getElementById('addNodeTriggerMode')?.value === 'manual' ? 'manual' : 'auto';
  const instruction = document.getElementById('addNodeInstruction')?.value?.trim() || '';
  const params = collectNodeParams('add', actionType);
  const fb = document.getElementById('addNodeFb');
  if (!label) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = '请先填写节点名称'; }
    return;
  }

  if (drawerScope === 'template') {
    if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return;
    const stages = [...(editingTemplateDraft.stages || [])];
    const existingKeys = new Set(stages.map(s => s.key));
    let newKey = `step_${Math.random().toString(16).slice(2, 8)}`;
    while (existingKeys.has(newKey)) newKey = `step_${Math.random().toString(16).slice(2, 8)}`;
    const newStage = {
      key: newKey,
      label,
      status: 'pending',
      detail: '',
      started_at: '',
      finished_at: '',
      description: summarizeNodeDescription(actionType, instruction, params),
      instruction,
      action_type: actionType,
      trigger_mode: triggerMode,
      params,
      enabled: true,
      is_custom: true,
      output_log: '',
    };
    let insertIdx = addAfterKey === '__start__' ? 0 : stages.length;
    if (addAfterKey && addAfterKey !== '__start__') {
      const hit = stages.findIndex(s => s.key === addAfterKey);
      if (hit >= 0) insertIdx = hit + 1;
    }
    stages.splice(insertIdx, 0, newStage);
    const ok = await persistEditingTemplateStages(stages, `已添加节点「${label}」`);
    if (!ok) return;
    selectedStageKey = newKey;
    drawerMode = 'detail';
    drawerDirty = false;
    renderNodeDrawer();
    return;
  }

  if (!currentRunId) return;
  const res = await fetch(`/api/runs/${currentRunId}/nodes`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      after_key: addAfterKey,
      label,
      instruction,
      action_type: actionType,
      trigger_mode: triggerMode,
      params,
      enabled: true,
    }),
  });
  const data = await res.json();
  if (!res.ok) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = data.detail || '添加失败'; }
    return;
  }

  currentRun = data.run;
  selectedStageKey = data.created_key;
  drawerMode = 'detail';
  drawerDirty = false;
  renderWorkbench(currentRun);
  await loadRuns();

  if (runImmediately) {
    await executeNode(data.created_key, false);
  }
}

async function saveNodeEdits(nodeKey) {
  const label = document.getElementById('editNodeLabel')?.value?.trim() || '';
  const actionType = document.getElementById('editNodeActionType')?.value || 'ai_task';
  const triggerMode = document.getElementById('editNodeTriggerMode')?.value === 'manual' ? 'manual' : 'auto';
  const instruction = document.getElementById('editNodeInstruction')?.value?.trim() || '';
  const enabled = Boolean(document.getElementById('editNodeEnabled')?.checked);
  const params = collectNodeParams('edit', actionType);
  const fb = document.getElementById('editNodeFb');
  if (!label) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = '节点名称不能为空'; }
    return false;
  }

  if (drawerScope === 'template') {
    if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return false;
    const stages = (editingTemplateDraft.stages || []).map(s => {
      if (s.key !== nodeKey) return s;
      return {
        ...s,
        label,
        action_type: actionType,
        trigger_mode: triggerMode,
        instruction,
        params,
        enabled,
        status: enabled ? 'pending' : 'skipped',
        description: summarizeNodeDescription(actionType, instruction, params),
      };
    });
    const ok = await persistEditingTemplateStages(stages, `已更新节点「${label}」`);
    if (!ok) return false;
    drawerDirty = false;
    renderNodeDrawer();
    const fbAfter = document.getElementById('editNodeFb');
    if (fbAfter) { fbAfter.style.color = 'var(--green)'; fbAfter.textContent = '已保存到模板'; }
    return true;
  }

  if (!currentRunId) return false;
  const res = await fetch(`/api/runs/${currentRunId}/nodes/${encodeURIComponent(nodeKey)}`, {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ label, action_type: actionType, trigger_mode: triggerMode, instruction, params, enabled }),
  });
  const data = await res.json();
  if (!res.ok) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = data.detail || '保存失败'; }
    return false;
  }
  currentRun = data;
  drawerDirty = false;
  renderWorkbench(currentRun);
  await loadRuns();
  const fbAfter = document.getElementById('editNodeFb');
  if (fbAfter) { fbAfter.style.color = 'var(--green)'; fbAfter.textContent = '已保存修改'; }
  return true;
}

async function moveTemplateNode(nodeKey, delta) {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return;
  const stages = [...(editingTemplateDraft.stages || [])];
  const idx = stages.findIndex(s => s.key === nodeKey);
  const targetIdx = idx + delta;
  if (idx < 0 || targetIdx < 0 || targetIdx >= stages.length) return;
  const [moved] = stages.splice(idx, 1);
  stages.splice(targetIdx, 0, moved);
  const ok = await persistEditingTemplateStages(stages, `已调整「${moved.label}」顺序`);
  if (ok) renderNodeDrawer();
}

function saveDeletedNodesCache() {
  try {
    localStorage.setItem(DELETED_NODES_STORAGE_KEY, JSON.stringify(deletedTemplateNodesByTpl));
  } catch (_e) {}
}

function getRemovedNodesForTemplate(tplId) {
  if (!tplId || !deletedTemplateNodesByTpl || !Array.isArray(deletedTemplateNodesByTpl[tplId])) return [];
  return deletedTemplateNodesByTpl[tplId];
}

function recordRemovedNodeForTemplate(tplId, stageObj) {
  if (!tplId || !stageObj || !stageObj.key) return;
  const list = getRemovedNodesForTemplate(tplId).filter(item => item.key !== stageObj.key);
  list.push({
    key: stageObj.key,
    label: stageObj.label || stageObj.key,
    description: stageObj.description || '',
    instruction: stageObj.instruction || '',
    action_type: stageObj.action_type || 'ai_task',
  });
  deletedTemplateNodesByTpl[tplId] = list.slice(-12);
  saveDeletedNodesCache();
}

function clearRemovedNodesForTemplate(tplId) {
  if (!tplId || !deletedTemplateNodesByTpl) return;
  delete deletedTemplateNodesByTpl[tplId];
  saveDeletedNodesCache();
}

async function deleteTemplateNode(nodeKey) {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return;
  const stages = editingTemplateDraft.stages || [];
  const idx = stages.findIndex(s => s.key === nodeKey);
  if (idx < 0) return;
  if (stages.length <= 1) {
    showToast('模板至少需要保留 1 个节点', 'error');
    return;
  }
  const target = stages[idx];
  const okConfirm = await showConfirmDialog({
    title: '删除节点',
    message: `确定从当前模板删除节点「${target?.label || nodeKey}」吗？`,
    confirmText: '删除节点',
    danger: true,
  });
  if (!okConfirm) return;
  const tplId = editingTemplateDraft.id;
  const nextStages = stages.filter(s => s.key !== nodeKey);
  const ok = await persistEditingTemplateStages(nextStages, '已删除节点，可点击「检查流程影响」排查其他节点残留引用');
  if (ok) {
    recordRemovedNodeForTemplate(tplId, target);
    drawerDirty = false;
    const nextStage = nextStages[Math.min(idx, nextStages.length - 1)] || null;
    selectedStageKey = nextStage?.key || null;
    renderTemplateStudio();
    if (selectedStageKey) renderNodeDrawer();
    else closeNodeDrawer();
    showToast('已删除节点，可点击「检查流程影响」检查并清理残留引用', 'info', 4200);
  }
}

async function deleteCustomNode(nodeKey) {
  if (!currentRunId) return;
  const target = (currentRun?.stages || []).find(s => s.key === nodeKey);
  const okConfirm = await showConfirmDialog({
    title: '删除自定义节点',
    message: `确定删除自定义节点「${target?.label || nodeKey}」吗？`,
    confirmText: '删除',
    danger: true,
  });
  if (!okConfirm) return;
  const res = await fetch(`/api/runs/${currentRunId}/nodes/${encodeURIComponent(nodeKey)}`, { method: 'DELETE' });
  const data = await res.json();
  if (!res.ok) return showToast(data.detail || '删除失败', 'error');
  currentRun = data;
  selectedStageKey = (currentRun.stages && currentRun.stages[currentRun.stages.length - 1]?.key) || 'deliver';
  drawerDirty = false;
  renderWorkbench(currentRun);
  await loadRuns();
  showToast('已删除自定义节点', 'success');
}

async function confirmAndExecuteManualNode(nodeKey) {
  if (!currentRunId || !currentRun) return;
  const stage = (currentRun.stages || []).find(s => s.key === nodeKey);
  if (!stage) return;
  const okConfirm = await showConfirmDialog({
    title: '手动执行节点',
    message: `确定现在执行节点「${stage.label}」吗？`,
    confirmText: '立即执行',
    danger: false,
  });
  if (!okConfirm) return;
  await executeNode(nodeKey, false);
}

async function executeNode(nodeKey, continueAfter = false) {
  if (!currentRunId) return;
  if (drawerDirty) {
    const savedOk = await saveNodeEdits(nodeKey);
    if (!savedOk) return;
  }
  const inAuxPane = canSendToCurrentConversation();
  const chosenModel = inAuxPane ? '' : (document.getElementById('optModel')?.value || defaultAntigravityModel);
  const res = await fetch(`/api/runs/${currentRunId}/nodes/${encodeURIComponent(nodeKey)}/execute`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      model: chosenModel,
      execution_mode: inAuxPane ? 'client' : executionMode,
      continue_after: continueAfter,
    }),
  });
  const data = await res.json();
  if (!res.ok) return showToast(data.detail || '节点执行失败', 'error');
  currentRun = data;
  drawerDirty = false;
  renderWorkbench(currentRun);
  await loadRuns();
  const st = (data.stages || []).find(s => s.key === nodeKey);
  if (inAuxPane && st && st.action_type === 'ai_task' && st.output_log) {
    try {
      const sendRes = await window.__AGY_MCP_APP__.sendMessage(st.output_log);
      if (!sendRes || !sendRes.isError) {
        await fetch(`/api/runs/${encodeURIComponent(currentRunId)}/progress`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            stage_key: nodeKey,
            stage_status: 'running',
            run_status: 'running',
            level: 'info',
            model_source: 'client',
            model_label: '跟随客户端当前模型',
            message: `已发送节点「${st.label}」到当前对话执行`,
          }),
        }).catch(() => {});
        await selectRun(currentRunId);
        return;
      }
    } catch (err) {
      showToast(err?.message || '发送到当前对话失败', 'error');
    }
  } else if (!inAuxPane && !antigravityConnected && st && st.action_type === 'ai_task') {
    showToast('当前全局视图无法直接触发执行，请在项目对话的「插件 -> AutoFlow」面板中执行，或开启自动监听。', 'info');
  }
  if (currentRun && ['queued', 'ready', 'running'].includes(currentRun.status) && !pollTimer) {
    selectRun(currentRunId);
  }
}

async function saveAsDefaultTemplate() {
  if (!currentRunId) return;
  const fb = document.getElementById('tplFeedback');
  const res = await fetch('/api/workflow-template', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ run_id: currentRunId }),
  });
  if (!res.ok) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = '保存模板失败'; }
    return;
  }
  await loadWorkflowTemplates(false);
  if (fb) { fb.style.color = 'var(--green)'; fb.textContent = '已存为默认流程（新任务将自动复用）'; }
  setTimeout(() => { if (fb) fb.textContent = ''; }, 3500);
}

async function resetDefaultTemplate() {
  const fb = document.getElementById('tplFeedback');
  const res = await fetch('/api/workflow-template', { method: 'DELETE' });
  if (!res.ok) return;
  await loadWorkflowTemplates(false);
  if (fb) { fb.style.color = 'var(--ink-muted)'; fb.textContent = '已恢复默认 Bug 修复流程模板'; }
  setTimeout(() => { if (fb) fb.textContent = ''; }, 3500);
}


function renderNodeDrawer() {
  const isTemplateScope = drawerScope === 'template';
  const r = isTemplateScope ? null : currentRun;
  const tpl = isTemplateScope ? editingTemplateDraft : null;
  if (isTemplateScope && (!tpl || !selectedStageKey || drawerMode === 'add')) return;
  if (!isTemplateScope && (!r || !selectedStageKey || drawerMode === 'add')) return;

  const stages = isTemplateScope ? (tpl.stages || []) : (r.stages || []);
  const stageObj = stages.find(s => s.key === selectedStageKey) || {};
  const stageIdx = stages.findIndex(s => s.key === selectedStageKey);
  const dagNode = lastDagNodes.find(n => n.key === selectedStageKey) || { title: selectedStageKey, status: stageObj.status || 'pending', detail: stageObj.detail || '', isStage: false };
  const isStageNode = dagNode.isStage !== false && selectedStageKey !== 'trigger' && selectedStageKey !== 'handoff';

  const order = lastDagNodes.map(n => n.key);
  const curIdx = order.indexOf(selectedStageKey);
  const prevKey = curIdx > 0 ? order[curIdx - 1] : null;
  const nextKey = curIdx >= 0 && curIdx < order.length - 1 ? order[curIdx + 1] : null;

  const stLabel = isTemplateScope && isStageNode
    ? (stageObj.enabled === false ? '已禁用' : '已启用')
    : (stageObj.enabled === false ? '已禁用' : (STAGE_STATUS_TEXT[dagNode.status] || dagNode.status));
  const pal = DAG_PALETTE[dagNode.status] || DAG_PALETTE.pending;
  const timeNote = isTemplateScope
    ? `模板：${tpl.name}${tpl.is_builtin ? '（内置预设只读）' : ''}`
    : ([
        stageObj.started_at ? `开始: ${stageObj.started_at.slice(11, 19)}` : '',
        stageObj.finished_at ? `完成: ${stageObj.finished_at.slice(11, 19)}` : '',
      ].filter(Boolean).join(' · ') || '暂无时间戳记录');

  document.getElementById('drawerHeader').innerHTML = `
    <div style="min-width:0;">
      <div class="drawer-title-row">
        <span>${escapeHtml(dagNode.title)}</span>
        <span class="tag" style="background:${pal.pillBg};color:${pal.pillText};border-color:${pal.stroke};">${escapeHtml(stLabel)}</span>
      </div>
      <div class="drawer-time mono">${escapeHtml(timeNote)}</div>
    </div>
    <div class="drawer-nav">
      <button class="btn btn-sm" ${prevKey ? '' : 'disabled'} onclick="selectStage('${prevKey || ''}', '${drawerScope}')">← 上一步</button>
      <button class="btn btn-sm" ${nextKey ? '' : 'disabled'} onclick="selectStage('${nextKey || ''}', '${drawerScope}')">下一步 →</button>
      <button class="btn-icon" title="关闭 (Esc)" onclick="closeNodeDrawer()">×</button>
    </div>
  `;

  const sections = [];
  sections.push(`
    <div>
      <div class="drawer-sec-title">节点摘要</div>
      <div style="padding:10px 12px;background:var(--surface-muted);border:1px solid var(--border-subtle);border-radius:var(--radius);font-size:13px;">
        ${escapeHtml(dagNode.detail || stageObj.detail || '暂无详细说明')}
      </div>
    </div>
  `);

  if (isStageNode) {
    const curActionType = stageObj.action_type || 'ai_task';
    const curTriggerMode = stageObj.trigger_mode === 'manual' ? 'manual' : 'auto';
    const isBuiltinTpl = isTemplateScope && Boolean(tpl.is_builtin);
    const actionRowHtml = isTemplateScope
      ? (isBuiltinTpl
          ? `<div class="node-actions-row">
               <button type="button" class="btn btn-sm btn-primary" onclick="openCreateTemplateModal('${escapeHtml(tpl.id)}')">另存为新模板后编辑</button>
             </div>`
          : `<div class="node-actions-row">
               <button type="button" class="btn btn-sm" ${stageIdx <= 0 ? 'disabled' : ''} onclick="moveTemplateNode('${escapeHtml(stageObj.key)}', -1)">↑ 上移</button>
               <button type="button" class="btn btn-sm" ${stageIdx >= stages.length - 1 ? 'disabled' : ''} onclick="moveTemplateNode('${escapeHtml(stageObj.key)}', 1)">↓ 下移</button>
               <button type="button" class="btn btn-sm" onclick="openAddNodeDrawer('${escapeHtml(stageObj.key)}', 'template')">+ 后方加节点</button>
               ${stages.length > 1 ? `<button type="button" class="btn btn-sm btn-danger" onclick="deleteTemplateNode('${escapeHtml(stageObj.key)}')">删除节点</button>` : ''}
             </div>`)
      : `<div class="node-actions-row">
           <button type="button" class="btn btn-primary btn-sm" onclick="executeNode('${escapeHtml(stageObj.key)}', false)">▶ 执行此节点</button>
           <button type="button" class="btn btn-sm" onclick="executeNode('${escapeHtml(stageObj.key)}', true)">▶ 从此向后执行</button>
           <button type="button" class="btn btn-sm" onclick="openAddNodeDrawer('${escapeHtml(stageObj.key)}', 'run')">+ 后方加节点</button>
           ${stageObj.is_custom ? `<button type="button" class="btn btn-sm btn-danger" onclick="deleteCustomNode('${escapeHtml(stageObj.key)}')">删除</button>` : ''}
         </div>`;
    sections.push(`
      <div>
        <div class="drawer-sec-title">${isTemplateScope ? '节点配置' : '节点控制与配置'}</div>
        <div class="node-ctrl-box">
          ${actionRowHtml}
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
            <div>
              <label>节点名称</label>
              <input type="text" id="editNodeLabel" value="${escapeHtml(stageObj.label || '')}" ${isBuiltinTpl ? 'disabled' : ''} oninput="markDrawerDirty()" />
            </div>
            <div>
              <label>执行方式</label>
              <select id="editNodeActionType" ${isBuiltinTpl ? 'disabled' : ''} onchange="syncNodeParamFields('edit')">
                <option value="ai_task" ${curActionType === 'ai_task' ? 'selected' : ''}>自定义任务步骤</option>
                <option value="git_push" ${curActionType === 'git_push' ? 'selected' : ''}>Git 提交并推送</option>
                <option value="git_merge" ${curActionType === 'git_merge' ? 'selected' : ''}>Git 合并到其他分支</option>
                <option value="shell_cmd" ${curActionType === 'shell_cmd' ? 'selected' : ''}>执行 Shell 命令</option>
              </select>
            </div>
          </div>
          <div>
            <label>触发方式</label>
            <select id="editNodeTriggerMode" ${isBuiltinTpl ? 'disabled' : ''} onchange="markDrawerDirty()">
              <option value="auto" ${curTriggerMode === 'auto' ? 'selected' : ''}>随流程自动执行</option>
              <option value="manual" ${curTriggerMode === 'manual' ? 'selected' : ''}>需手动点击执行（人工门禁）</option>
            </select>
          </div>
          <div id="editNodeParamsWrap"></div>
          <div>
            <label>步骤说明</label>
            <textarea id="editNodeInstruction" ${isBuiltinTpl ? 'disabled' : ''} oninput="markDrawerDirty()">${escapeHtml(stageObj.instruction || '')}</textarea>
          </div>
          <div class="node-actions-row">
            <label class="check-item" style="margin-right:auto;"><input type="checkbox" id="editNodeEnabled" ${stageObj.enabled !== false ? 'checked' : ''} ${isBuiltinTpl ? 'disabled' : ''} onchange="markDrawerDirty()" /> 启用此节点</label>
            <span id="editNodeFb" style="font-size:12px;"></span>
            ${isBuiltinTpl ? '' : `<button type="button" class="btn btn-sm btn-primary" onclick="saveNodeEdits('${escapeHtml(stageObj.key)}')">${isTemplateScope ? '保存到模板' : '保存节点修改'}</button>`}
          </div>
        </div>
      </div>
    `);
  }

  if (isTemplateScope) {
    document.getElementById('drawerBody').innerHTML = sections.join('');
    if (isStageNode) {
      renderNodeParamFields('edit', stageObj.action_type || 'ai_task', stageObj.params || {});
    }
    document.getElementById('drawerBackdrop').classList.add('open');
    document.getElementById('nodeDrawer').classList.add('open');
    return;
  }

  const attsHtml = (r.attachments || []).length
    ? `<div class="drawer-img-grid">${(r.attachments || []).map(name => {
        const url = `/api/runs/${encodeURIComponent(r.run_id)}/attachments/${encodeURIComponent(name)}`;
        return `
          <div class="drawer-img-card" data-lightbox-url="${escapeHtml(url)}" onclick="openImageLightboxFromCard(this)">
            <img src="${escapeHtml(url)}" alt="${escapeHtml(name)}" />
            <div class="mono" title="点击放大">${escapeHtml(name)}</div>
          </div>
        `;
      }).join('')}</div>`
    : '<div style="color:var(--ink-muted);font-size:12px;">无截图附件</div>';

  const nodeAliasMap = {
    trigger: ['intake'],
    intake: ['intake'],
    rules: ['rules', 'triage'],
    sandbox: ['sandbox'],
    locate: ['locate', 'locate_and_plan'],
    patch: ['patch'],
    verify: ['verify'],
    review: ['review', 'self_review'],
    deliver: ['deliver'],
    handoff: ['handoff', 'workflow'],
  };
  const matchedLogs = (r.events || []).filter(ev => (nodeAliasMap[selectedStageKey] || [selectedStageKey]).includes(ev.node));
  const logsHtml = matchedLogs.length
    ? `<div class="log-list">${matchedLogs.map(ev => {
        const ts = (ev.timestamp || '').slice(11, 19) || '--:--:--';
        return `<div class="log-row"><span class="mono" style="color:var(--ink-muted);">${escapeHtml(ts)}</span><span class="log-node mono">${escapeHtml(ev.node)}</span><span>${escapeHtml(ev.message)}</span></div>`;
      }).join('')}</div>`
    : '<div style="color:var(--ink-muted);font-size:12px;">该节点暂无单独日志事件</div>';

  if (stageObj.output_log) {
    sections.push(`
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <div class="drawer-sec-title" style="margin-bottom:0;">节点执行输出 / 指令</div>
          <button type="button" class="btn btn-sm" onclick="copyTextValue(document.getElementById('nodeOutputPre')?.textContent || '', '已复制节点输出内容')">复制</button>
        </div>
        <pre class="report-pre mono" id="nodeOutputPre">${escapeHtml(stageObj.output_log)}</pre>
      </div>
    `);
  }

  const mInfo = getModelSourceInfo(r);
  if (selectedStageKey === 'trigger' || selectedStageKey === 'intake') {
    const commentsHtml = (r.bug.comments || []).length
      ? `<ul style="margin:6px 0 0 18px;padding:0;">${r.bug.comments.map(c => `<li style="margin-bottom:4px;">${escapeHtml(c)}</li>`).join('')}</ul>`
      : '<span style="color:var(--ink-muted);">无评论</span>';
    sections.push(`
      <div>
        <div class="drawer-sec-title">单据基本信息</div>
        <div class="kv-grid">
          <div class="kv-label">来源</div><div class="kv-val">${r.bug.source === 'jira' ? 'Jira 问题单' : '手动录入'}</div>
          <div class="kv-label">单号 / ID</div><div class="kv-val mono">${escapeHtml(r.bug.issue_key || r.run_id)} ${r.bug.issue_url ? `· <a href="${escapeHtml(r.bug.issue_url)}" target="_blank">打开 Jira 原单</a>` : ''}</div>
          <div class="kv-label">标题</div><div class="kv-val"><strong>${escapeHtml(r.bug.title)}</strong></div>
          <div class="kv-label">提交分支</div><div class="kv-val mono">${escapeHtml(resolveRunCommitBranch(r))}</div>
          <div class="kv-label">执行方式</div><div class="kv-val">${mInfo.src === 'client' ? '当前对话' : '新建对话'}${mInfo.label && !mInfo.label.startsWith('跟随') ? ` · ${escapeHtml(mInfo.label)}` : ''}</div>
          <div class="kv-label">交付模式</div><div class="kv-val">${r.options?.submit_mr ? '自动推送并提 GitLab MR' : '仅本地校验 (Dry-Run)'}</div>
        </div>
      </div>
      <div>
        <div class="drawer-sec-title">问题描述与评论</div>
        <pre class="report-pre">${escapeHtml(r.bug.description || '(无文字描述)')}</pre>
        <div style="margin-top:8px;font-size:12px;">${commentsHtml}</div>
      </div>
      <div>
        <div class="drawer-sec-title">附件截图 (${(r.attachments || []).length} 张，点击放大)</div>
        ${attsHtml}
      </div>
    `);
  } else if (selectedStageKey === 'rules') {
    const tri = r.triage;
    const matchedRules = (tri?.matched_rules || []).join(', ') || '已读取目标仓库 GEMINI.md 及匹配 .cursor/rules/*.mdc';
    sections.push(`
      <div>
        <div class="drawer-sec-title">项目规范</div>
        <div class="kv-grid">
          <div class="kv-label">加载规范</div><div class="kv-val mono">${escapeHtml(matchedRules)}</div>
          <div class="kv-label">检索关键词</div><div class="kv-val">${escapeHtml((tri?.suspected_areas || []).join('、') || '见下方执行日志')}</div>
          <div class="kv-label">风险等级</div><div class="kv-val">${escapeHtml(tri?.risk_level || 'low')}</div>
        </div>
      </div>
      <div>
        <div class="drawer-sec-title">参考截图 (${(r.attachments || []).length} 张，点击放大)</div>
        ${attsHtml}
      </div>
    `);
  } else if (selectedStageKey === 'sandbox') {
    const isNewBranch = (r.options?.commit_branch || '') === '__new__' || (!r.options?.commit_branch && (r.deliver_result?.branch_name || '').startsWith('fix/'));
    const branchName = !isGitRepo
      ? '直接工作区（非 Git 仓库）'
      : (r.deliver_result?.branch_name || (isNewBranch ? `fix/${r.bug.issue_key || r.run_id}` : (r.options?.commit_branch || defaultCommitBranch || currentRepoBranch || '当前分支')));
    sections.push(`
      <div>
        <div class="drawer-sec-title">隔离 Worktree 环境</div>
        <div class="kv-grid">
          <div class="kv-label">提交分支</div><div class="kv-val mono">${escapeHtml(branchName)}</div>
          <div class="kv-label">分支策略</div><div class="kv-val">${!isGitRepo ? '非 Git 仓库，直接工作区执行' : (isNewBranch ? '自动新建独立分支' : '直接复用已有分支（不新建分支）')}</div>
          <div class="kv-label">MR 目标分支</div><div class="kv-val mono">${escapeHtml(defaultBaseBranch || '-')}</div>
          <div class="kv-label">工作区策略</div><div class="kv-val">${isGitRepo ? 'detached git worktree（不污染主开发目录）' : '直接工作区执行'}</div>
        </div>
      </div>
    `);
  } else if (selectedStageKey === 'locate') {
    const stepsList = (r.plan?.steps || []).length
      ? `<ul style="margin:6px 0 0 18px;padding:0;">${r.plan.steps.map(s => `<li>${escapeHtml(s)}</li>`).join('')}</ul>`
      : '';
    const filesList = (r.plan?.target_files?.length ? r.plan.target_files : (r.changed_files || [])).map(f => `<div class="mono">• ${escapeHtml(f)}</div>`).join('') || '暂无文件清单';
    const pd = r.pending_decision;
    let decisionHtml = '';
    if (pd && (pd.options || []).length) {
      const optsHtml = pd.options.map(opt => {
        const isChosen = pd.status === 'resolved' && pd.selected_option_id === opt.id;
        const riskLabel = opt.risk_level === 'high' ? '高风险' : (opt.risk_level === 'medium' ? '中风险' : '低风险');
        return `
          <div class="check-card" style="${isChosen ? 'border-color:var(--green);background:var(--green-bg);' : ''}">
            <div class="check-card-head">
              <span>${escapeHtml(opt.title)}${opt.recommended ? ' · 推荐' : ''}${isChosen ? ' · 已选定' : ''}</span>
              <span class="tag tag-queued">${riskLabel}</span>
            </div>
            <div style="font-size:12px;margin-bottom:4px;">${escapeHtml(opt.summary || '')}</div>
            ${opt.pros_cons ? `<div style="font-size:11px;color:var(--ink-muted);margin-bottom:4px;">权衡：${escapeHtml(opt.pros_cons)}</div>` : ''}
            ${(opt.target_files || []).length ? `<div class="mono" style="font-size:11px;color:var(--ink-muted);">文件：${escapeHtml(opt.target_files.join(', '))}</div>` : ''}
          </div>
        `;
      }).join('');
      const resolvedBanner = pd.status === 'resolved'
        ? `<div style="margin-bottom:8px;padding:8px 10px;border-radius:var(--radius);background:var(--green-bg);border:1px solid var(--green-border);font-size:12px;"><strong>已确认方向：</strong>${escapeHtml(pd.selected_title || pd.selected_option_id)}${pd.user_note ? ` · 补充要求：${escapeHtml(pd.user_note)}` : ''}</div>`
        : `<div style="margin-bottom:8px;padding:8px 10px;border-radius:var(--radius);background:var(--amber-bg);border:1px solid var(--amber-border);font-size:12px;"><strong>待选择：</strong>${escapeHtml(pd.question || '请在顶部引导面板选择修改方向后继续')}</div>`;
      decisionHtml = `
        <div>
          <div class="drawer-sec-title">候选修改方向 (${pd.options.length})</div>
          ${resolvedBanner}
          ${optsHtml}
        </div>
      `;
    }
    sections.push(`
      <div>
        <div class="drawer-sec-title">根因定位与涉及文件</div>
        <div class="kv-grid">
          <div class="kv-label">根因分析</div><div class="kv-val">${escapeHtml(r.plan?.root_cause || stageObj.detail || '见日志记录')}</div>
          <div class="kv-label">目标文件</div><div class="kv-val">${filesList}</div>
        </div>
        ${stepsList}
      </div>
      ${decisionHtml}
    `);
  } else if (selectedStageKey === 'patch' || selectedStageKey === 'review') {
    const filesHtml = (r.changed_files || []).map(f => `<span class="repo-chip mono">${escapeHtml(f)}</span>`).join(' ') || '<span style="color:var(--ink-muted);">暂无变更文件</span>';
    const rev = r.review_result;
    const revBox = selectedStageKey === 'review' && rev
      ? `<div class="kv-grid" style="margin-bottom:8px;">
           <div class="kv-label">复核结果</div><div class="kv-val">${rev.approved ? '通过' : '未通过'}</div>
           <div class="kv-label">MR 标题</div><div class="kv-val">${escapeHtml(rev.mr_title || '-')}</div>
         </div>`
      : '';
    sections.push(`
      <div>
        <div class="drawer-sec-title">变更文件 (${(r.changed_files || []).length})</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;">${filesHtml}</div>
        ${revBox}
        <div class="drawer-sec-title">代码改动 (Diff)</div>
        <div class="diff-box mono">${buildDiffHtml(r.diff_text || '')}</div>
      </div>
    `);
  } else if (selectedStageKey === 'verify') {
    const vr = r.verify_result;
    const checksHtml = (vr?.checks || []).length
      ? vr.checks.map(chk => `
          <div class="check-card">
            <div class="check-card-head">
              <span class="mono">${escapeHtml(chk.name)}</span>
              <span class="tag ${chk.passed ? 'tag-completed' : 'tag-failed'}">${chk.passed ? 'PASS' : 'FAIL (rc=' + chk.return_code + ')'}</span>
            </div>
            <div class="mono" style="font-size:11px;color:var(--ink-muted);margin-bottom:6px;word-break:break-all;">${escapeHtml(chk.command)}</div>
            <pre class="report-pre">${escapeHtml(chk.output_tail || '(无输出)')}</pre>
          </div>
        `).join('')
      : `<div style="padding:10px 12px;background:var(--surface-muted);border:1px solid var(--border-subtle);border-radius:var(--radius);font-size:12px;">${escapeHtml(vr?.summary || stageObj.detail || '暂无详细命令输出')}</div>`;
    sections.push(`
      <div>
        <div class="drawer-sec-title">校验检查项</div>
        ${checksHtml}
      </div>
    `);
  } else if (selectedStageKey === 'deliver') {
    const d = r.deliver_result;
    sections.push(`
      <div>
        <div class="drawer-sec-title">交付详情</div>
        <div class="kv-grid">
          <div class="kv-label">交付状态</div><div class="kv-val">${d?.mr_url ? '已推送并创建 GitLab MR' : (d?.committed ? '已完成本地提交（Dry-Run 未推送）' : '尚未交付')}</div>
          <div class="kv-label">提交分支</div><div class="kv-val mono">${escapeHtml(d?.branch_name || resolveRunCommitBranch(r))}</div>
          <div class="kv-label">MR 目标分支</div><div class="kv-val mono">${escapeHtml(defaultBaseBranch || 'dev')}</div>
          <div class="kv-label">Commit SHA</div><div class="kv-val mono">${escapeHtml(d?.commit_sha || '-')}</div>
          <div class="kv-label">Commit 信息</div><div class="kv-val">${escapeHtml(d?.commit_message || '-')}</div>
          <div class="kv-label">GitLab MR</div><div class="kv-val">${d?.mr_url ? `<a href="${escapeHtml(d.mr_url)}" target="_blank">${escapeHtml(d.mr_url)}</a>` : '未创建（Dry-Run 模式）'}</div>
          <div class="kv-label">Jira 回写</div><div class="kv-val">${d?.jira_commented ? '已回写评论' : '未回写'}</div>
        </div>
      </div>
    `);
  } else if (selectedStageKey === 'handoff') {
    sections.push(`
      <div>
        <div class="drawer-sec-title">人工介入信息</div>
        <pre class="report-pre">${escapeHtml(r.error || (dagNode.status === 'skipped' ? '校验与复核已通过，无需人工介入。' : '请查看完整报告与执行日志。'))}</pre>
      </div>
    `);
  }

  sections.push(`
    <div>
      <div class="drawer-sec-title">该节点相关日志 (${matchedLogs.length})</div>
      ${logsHtml}
    </div>
  `);

  document.getElementById('drawerBody').innerHTML = sections.join('');
  if (isStageNode) {
    renderNodeParamFields('edit', stageObj.action_type || 'ai_task', stageObj.params || {});
  }
  document.getElementById('drawerBackdrop').classList.add('open');
  document.getElementById('nodeDrawer').classList.add('open');
}
