function openTemplateWorkspace(tplId) {
  closeNodeDrawer();
  templateStudioOpen = true;
  const targetId = tplId && workflowTemplates.some(t => t.id === tplId)
    ? tplId
    : (editingTemplateId && workflowTemplates.some(t => t.id === editingTemplateId)
        ? editingTemplateId
        : (selectedTaskTemplateId || defaultTemplateId || 'builtin_bugfix'));
  editingTemplateId = targetId;
  const found = workflowTemplates.find(t => t.id === targetId) || workflowTemplates[0] || null;
  editingTemplateDraft = found ? JSON.parse(JSON.stringify(found)) : null;

  document.getElementById('emptyWorkbench').style.display = 'none';
  document.getElementById('activeWorkbench').style.display = 'none';
  document.getElementById('templateWorkbench').style.display = 'block';
  renderTemplateStudio();
  startTemplateStudioSync();
}

function stopTemplateStudioSync() {
  if (templatePollTimer) {
    clearInterval(templatePollTimer);
    templatePollTimer = null;
  }
}

function startTemplateStudioSync() {
  stopTemplateStudioSync();
  templatePollTimer = setInterval(() => {
    syncTemplateStudioIfUpdated(false);
  }, 2500);
}

async function syncTemplateStudioIfUpdated(forceNotify = false) {
  if (!templateStudioOpen || drawerDirty || !editingTemplateId) {
    if (forceNotify && drawerDirty) {
      showToast('右侧节点编辑有未保存修改，请先保存后再刷新', 'info');
    }
    return;
  }
  try {
    const res = await fetch('/api/workflow-templates');
    if (!res.ok) return;
    const data = await res.json();
    const nextTemplates = data.templates || [];
    const nextDefaultId = data.default_template_id || defaultTemplateId;
    const latest = nextTemplates.find(t => t.id === editingTemplateId) || null;
    if (!latest) return;

    const prevUpdated = (editingTemplateDraft && editingTemplateDraft.updated_at) || '';
    const prevStagesJson = JSON.stringify((editingTemplateDraft && editingTemplateDraft.stages) || []);
    const nextStagesJson = JSON.stringify(latest.stages || []);
    const prevMeta = `${editingTemplateDraft?.name || ''}\n${editingTemplateDraft?.description || ''}`;
    const nextMeta = `${latest.name || ''}\n${latest.description || ''}`;

    workflowTemplates = nextTemplates;
    defaultTemplateId = nextDefaultId;

    if (latest.updated_at !== prevUpdated || nextStagesJson !== prevStagesJson || nextMeta !== prevMeta) {
      editingTemplateDraft = JSON.parse(JSON.stringify(latest));
      clearRemovedNodesForTemplate(editingTemplateId);
      if (selectedStageKey && !(latest.stages || []).some(s => s.key === selectedStageKey)) {
        selectedStageKey = (latest.stages && latest.stages[0]?.key) || null;
      }
      renderTaskTemplateSelector();
      renderTemplateStudio();
      if (drawerOpen && drawerScope === 'template') {
        if (selectedStageKey) renderNodeDrawer();
        else closeNodeDrawer();
      }
      showToast('流程模板已同步更新', 'success');
    } else if (forceNotify) {
      showToast('当前模板已是最新', 'info');
    }
  } catch (_err) {
    if (forceNotify) showToast('刷新模板失败', 'error');
  }
}

function closeTemplateWorkspace() {
  closeNodeDrawer();
  templateStudioOpen = false;
  stopTemplateStudioSync();
  document.getElementById('templateWorkbench').style.display = 'none';
  if (currentRun) {
    renderWorkbench(currentRun);
  } else {
    document.getElementById('emptyWorkbench').style.display = 'block';
  }
}

function selectTemplateForEdit(tplId) {
  closeNodeDrawer();
  editingTemplateId = tplId;
  selectedTaskTemplateId = tplId;
  renderTaskTemplateSelector();
  const found = workflowTemplates.find(t => t.id === tplId) || null;
  editingTemplateDraft = found ? JSON.parse(JSON.stringify(found)) : null;
  selectedStageKey = null;
  renderTemplateStudio();
}

function renderTemplateStudio() {
  const sel = document.getElementById('tplEditorSelect');
  if (sel && workflowTemplates.length) {
    sel.innerHTML = workflowTemplates.map(t => {
      const tags = [];
      if (t.id === defaultTemplateId || t.is_default) tags.push('默认');
      tags.push(t.is_builtin ? '内置' : '自定义');
      return `<option value="${escapeHtml(t.id)}">${escapeHtml(t.name)} (${tags.join(' · ')})</option>`;
    }).join('');
    if (editingTemplateId && workflowTemplates.some(t => t.id === editingTemplateId)) {
      sel.value = editingTemplateId;
    }
  }
  const tpl = editingTemplateDraft || workflowTemplates.find(t => t.id === editingTemplateId);
  if (!tpl) return;
  editingTemplateDraft = JSON.parse(JSON.stringify(tpl));

  const isBuiltin = Boolean(tpl.is_builtin);
  const isDef = tpl.id === defaultTemplateId || Boolean(tpl.is_default);
  document.getElementById('tplEditorBadges').innerHTML = [
    `<span class="tpl-badge ${isBuiltin ? 'builtin' : ''}">${isBuiltin ? '内置只读' : '自定义'}</span>`,
    isDef ? '<span class="tpl-badge default">当前默认</span>' : '',
  ].filter(Boolean).join('');

  const fieldsWrap = document.getElementById('tplStudioFields');
  const noticeEl = document.getElementById('tplStudioNotice');
  const nameEl = document.getElementById('tplEditorName');
  const descEl = document.getElementById('tplEditorDesc');
  if (nameEl) { nameEl.value = tpl.name || ''; nameEl.disabled = isBuiltin; }
  if (descEl) { descEl.value = tpl.description || ''; descEl.disabled = isBuiltin; }
  if (fieldsWrap) fieldsWrap.style.display = isBuiltin ? 'none' : 'grid';
  if (noticeEl) {
    if (isBuiltin) {
      noticeEl.style.display = 'flex';
      noticeEl.innerHTML = `<span>${escapeHtml(tpl.description || tpl.name)}</span><span>内置模板只读，可「另存为」后修改节点</span>`;
    } else {
      noticeEl.style.display = 'none';
    }
  }

  document.getElementById('btnTplSaveMeta').style.display = isBuiltin ? 'none' : 'inline-flex';
  document.getElementById('btnTplDelete').style.display = isBuiltin ? 'none' : 'inline-flex';
  document.getElementById('btnTplSetDefault').style.display = isDef ? 'none' : 'inline-flex';
  document.getElementById('btnTplAddNode').style.display = isBuiltin ? 'none' : 'inline-flex';
  const stages = tpl.stages || [];
  const impactBtn = document.getElementById('btnTplImpactCheck');
  if (impactBtn) {
    impactBtn.style.display = stages.length > 0 ? 'inline-flex' : 'none';
    const removedCnt = isBuiltin ? 0 : getRemovedNodesForTemplate(tpl.id).length;
    impactBtn.textContent = removedCnt > 0 ? `检查流程影响 (${removedCnt})` : '检查流程影响';
    impactBtn.classList.toggle('btn-impact-hint', removedCnt > 0);
  }
  const closeTplBtn = document.getElementById('btnTplClose');
  if (closeTplBtn) closeTplBtn.style.display = currentRun ? 'inline-flex' : 'none';

  document.getElementById('tplStageCount').textContent = (tpl.id === 'builtin_auto' && stages.length === 0)
    ? '动态规划模板（发起对话后按任务自动生成步骤）'
    : `共 ${stages.length} 步（已启用 ${stages.filter(s => s.enabled !== false).length} 步）`;
  renderPipelineSvg(
    document.getElementById('tplPipelineFlow'),
    document.getElementById('tplStageDetailBar'),
    stages,
    {
      scope: 'template',
      useBugfixAlias: tpl.id === 'builtin_bugfix',
      branchLine: `提交分支: ${defaultCommitBranch || currentRepoBranch || '默认分支'}`,
      triggerTitle: '流程起点',
      triggerLines: tpl.id === 'builtin_auto'
        ? [`模板: ${tpl.name.slice(0, 18)}`, '按对话任务自动规划']
        : [`模板: ${tpl.name.slice(0, 18)}`, `共 ${stages.length} 个步骤`],
      triggerDetail: tpl.description || `包含 ${stages.length} 个阶段步骤`,
      canAddAfter: !isBuiltin,
      canEditTemplate: !isBuiltin,
    },
  );
}

async function saveTemplateMeta() {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return;
  const name = document.getElementById('tplEditorName')?.value?.trim() || '';
  const description = document.getElementById('tplEditorDesc')?.value?.trim() || '';
  if (!name) return showToast('模板名称不能为空', 'error');
  const res = await fetch(`/api/workflow-templates/${encodeURIComponent(editingTemplateDraft.id)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, description, stages: editingTemplateDraft.stages }),
  });
  const data = await res.json();
  if (!res.ok) return showToast(data.detail || '保存模板失败', 'error');
  workflowTemplates = data.templates || workflowTemplates;
  defaultTemplateId = data.default_template_id || defaultTemplateId;
  editingTemplateDraft = JSON.parse(JSON.stringify(data.template));
  renderTaskTemplateSelector();
  renderTemplateStudio();
  const fb = document.getElementById('tplStudioFeedback');
  if (fb) {
    fb.style.color = 'var(--green)';
    fb.textContent = '已保存模板信息';
    setTimeout(() => { if (fb) fb.textContent = ''; }, 3000);
  }
}

async function setTemplateAsDefault(tplId) {
  if (!tplId) return;
  const res = await fetch(`/api/workflow-templates/${encodeURIComponent(tplId)}/default`, { method: 'POST' });
  const data = await res.json();
  if (!res.ok) return showToast(data.detail || '设置默认模板失败', 'error');
  workflowTemplates = data.templates || workflowTemplates;
  defaultTemplateId = data.default_template_id || tplId;
  selectedTaskTemplateId = defaultTemplateId;
  const found = workflowTemplates.find(t => t.id === editingTemplateId);
  if (found) editingTemplateDraft = JSON.parse(JSON.stringify(found));
  renderTaskTemplateSelector();
  if (templateStudioOpen) renderTemplateStudio();
  const fb = document.getElementById('tplStudioFeedback');
  if (fb) {
    fb.style.color = 'var(--green)';
    fb.textContent = '已设为本项目默认模板';
    setTimeout(() => { if (fb) fb.textContent = ''; }, 3000);
  }
}

async function deleteEditingTemplate() {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin) return;
  const okConfirm = await showConfirmDialog({
    title: '删除流程模板',
    message: `确定删除自定义模板「${editingTemplateDraft.name}」吗？`,
    confirmText: '删除模板',
    danger: true,
  });
  if (!okConfirm) return;
  const res = await fetch(`/api/workflow-templates/${encodeURIComponent(editingTemplateDraft.id)}`, { method: 'DELETE' });
  const data = await res.json();
  if (!res.ok) return showToast(data.detail || '删除模板失败', 'error');
  workflowTemplates = data.templates || [];
  defaultTemplateId = data.default_template_id || 'builtin_bugfix';
  editingTemplateId = defaultTemplateId;
  selectedTaskTemplateId = defaultTemplateId;
  const found = workflowTemplates.find(t => t.id === editingTemplateId) || workflowTemplates[0] || null;
  editingTemplateDraft = found ? JSON.parse(JSON.stringify(found)) : null;
  renderTaskTemplateSelector();
  renderTemplateStudio();
  showToast('已删除自定义模板', 'success');
}


function useTemplateForNewTask() {
  if (editingTemplateId) {
    selectedTaskTemplateId = editingTemplateId;
    renderTaskTemplateSelector();
  }
  if (!currentJiraProjectKey || document.getElementById('tabManual')?.style.display !== 'none') {
    const manualBtn = document.getElementById('segTabManual');
    if (manualBtn) switchInputTab('manual', manualBtn);
    document.getElementById('manualTitle')?.focus();
  } else {
    document.getElementById('directIssueKey')?.focus();
  }
}

function openCreateTemplateModal(defaultBaseId = '') {
  const baseSel = document.getElementById('newTplBase');
  const nameInput = document.getElementById('newTplName');
  const descInput = document.getElementById('newTplDesc');
  const defChk = document.getElementById('newTplSetDefault');
  const fb = document.getElementById('newTplFeedback');
  if (fb) fb.textContent = '';
  if (nameInput) nameInput.value = '';
  if (descInput) descInput.value = '';
  if (defChk) defChk.checked = false;

  const options = [];
  if (currentRun) {
    options.push({ value: '__run__', label: `当前任务流程图 (${(currentRun.stages || []).length} 节点)` });
  }
  options.push({ value: 'blank', label: '空白起步（从 1 个起始节点开始编排）' });
  workflowTemplates.forEach(t => {
    options.push({
      value: t.id,
      label: `${t.is_builtin ? '内置' : '已有'}：${t.name} (${(t.stages || []).length} 节点)`,
    });
  });
  if (baseSel) {
    baseSel.innerHTML = options.map(o => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join('');
    if (defaultBaseId && options.some(o => o.value === defaultBaseId)) {
      baseSel.value = defaultBaseId;
      const srcTpl = workflowTemplates.find(t => t.id === defaultBaseId);
      if (srcTpl && nameInput) nameInput.value = `${srcTpl.name} - 副本`;
    } else if (defaultBaseId === '__run__' && currentRun && nameInput) {
      nameInput.value = `${currentRun.bug?.title?.slice(0, 16) || '任务'}流程模板`;
    }
  }

  document.getElementById('createTemplateModal').classList.add('open');
  setTimeout(() => nameInput && nameInput.focus(), 40);
}

function closeCreateTemplateModal() {
  document.getElementById('createTemplateModal').classList.remove('open');
}

async function submitCreateTemplate() {
  const name = document.getElementById('newTplName')?.value?.trim() || '';
  const description = document.getElementById('newTplDesc')?.value?.trim() || '';
  const baseVal = document.getElementById('newTplBase')?.value || 'blank';
  const setDefault = Boolean(document.getElementById('newTplSetDefault')?.checked);
  const fb = document.getElementById('newTplFeedback');
  if (!name) {
    if (fb) { fb.style.color = 'var(--red)'; fb.textContent = '请先填写模板名称'; }
    return;
  }
  const payload = { name, description, set_default: setDefault };
  if (baseVal === '__run__' && currentRunId) {
    payload.run_id = currentRunId;
  } else {
    payload.base_template_id = baseVal;
  }

  const btn = document.getElementById('btnConfirmCreateTpl');
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/api/workflow-templates', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      if (fb) { fb.style.color = 'var(--red)'; fb.textContent = data.detail || '创建模板失败'; }
      return;
    }
    workflowTemplates = data.templates || [];
    defaultTemplateId = data.default_template_id || defaultTemplateId;
    selectedTaskTemplateId = data.template.id;
    renderTaskTemplateSelector();
    closeCreateTemplateModal();
    openTemplateWorkspace(data.template.id);
  } finally {
    if (btn) btn.disabled = false;
  }
}
