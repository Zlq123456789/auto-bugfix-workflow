function closeImpactCheckModal() {
  const modal = document.getElementById('impactCheckModal');
  if (modal) modal.classList.remove('open');
}

async function openTemplateImpactCheck() {
  if (!editingTemplateDraft) return;
  const modal = document.getElementById('impactCheckModal');
  const body = document.getElementById('impactCheckBody');
  const badge = document.getElementById('impactRiskBadge');
  const applyBtn = document.getElementById('btnApplyImpactCleanup');
  const convBtn = document.getElementById('btnSendImpactToConv');
  if (!modal || !body) return;

  if (badge) badge.innerHTML = '';
  if (applyBtn) applyBtn.style.display = 'none';
  if (convBtn) convBtn.style.display = canSendToCurrentConversation() ? 'inline-flex' : 'none';
  body.innerHTML = '<div style="padding:18px;text-align:center;color:var(--ink-muted);font-size:13px;">正在分析模板依赖与节点残留引用...</div>';
  modal.classList.add('open');

  try {
    const res = await fetch(`/api/workflow-templates/${encodeURIComponent(editingTemplateDraft.id)}/analyze-impact`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        stages: editingTemplateDraft.stages || [],
        removed_stages: getRemovedNodesForTemplate(editingTemplateDraft.id),
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      body.innerHTML = `<div class="impact-banner risk-high">${escapeHtml(data.detail || '流程影响分析失败')}</div>`;
      return;
    }
    lastImpactReport = data;
    renderImpactCheckModal(data);
  } catch (err) {
    body.innerHTML = `<div class="impact-banner risk-high">${escapeHtml(err?.message || '流程影响分析请求失败')}</div>`;
  }
}

function clearImpactRemovedHistory() {
  if (!editingTemplateDraft) return;
  clearRemovedNodesForTemplate(editingTemplateDraft.id);
  renderTemplateStudio();
  openTemplateImpactCheck();
}

function renderImpactCheckModal(report) {
  const body = document.getElementById('impactCheckBody');
  const badge = document.getElementById('impactRiskBadge');
  const applyBtn = document.getElementById('btnApplyImpactCleanup');
  const convBtn = document.getElementById('btnSendImpactToConv');
  if (!body || !editingTemplateDraft) return;

  const isBuiltin = Boolean(editingTemplateDraft.is_builtin);
  const risk = report.risk_level || 'ok';
  const riskLabelMap = { high: '存在阻断性影响', warning: '建议清理调整', ok: '状态一致' };
  if (badge) {
    badge.innerHTML = `<span class="sev-pill ${escapeHtml(risk)}">${escapeHtml(riskLabelMap[risk] || risk)}</span>`;
  }

  const rewrites = report.node_rewrites || [];
  if (applyBtn) {
    applyBtn.style.display = (!isBuiltin && rewrites.length > 0) ? 'inline-flex' : 'none';
  }
  if (convBtn) {
    convBtn.style.display = canSendToCurrentConversation() ? 'inline-flex' : 'none';
  }

  const stages = editingTemplateDraft.stages || [];
  const stageLabelByKey = Object.fromEntries(stages.map(s => [s.key, s.label || s.key]));
  const parts = [];

  parts.push(`
    <div class="impact-banner risk-${escapeHtml(risk)}">
      <div style="font-weight:600;color:var(--ink);">${escapeHtml(report.summary || '')}</div>
      ${report.prompt_sync_note ? `<div style="font-size:12px;color:var(--ink-muted);">${escapeHtml(report.prompt_sync_note)}</div>` : ''}
      <div style="font-size:12px;color:var(--ink-muted);padding-top:4px;border-top:1px dashed var(--border);">
        应用方式：${!isBuiltin && rewrites.length > 0 ? '勾选下方清理项点击「一键清理残留并保存模板」立即应用；' : ''}${canSendToCurrentConversation() ? '或点击「发给 AI 深度优化并自动应用」，由当前对话 AI 优化节点并自动写回模板、刷新流程图。' : '如需语义重构各步骤，可复制下方建议手动保存。'}
      </div>
    </div>
  `);

  const missingList = report.removed_or_missing || [];
  const localRemoved = getRemovedNodesForTemplate(editingTemplateDraft.id);
  if (missingList.length) {
    parts.push(`
      <div style="display:flex;flex-direction:column;gap:6px;">
        <div class="impact-sec-title">
          <span>已删除或缺失的关键节点 (${missingList.length})</span>
          ${localRemoved.length ? `<button type="button" class="btn-icon" style="font-size:11px;color:var(--blue);" onclick="clearImpactRemovedHistory()">清空已删记录</button>` : ''}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          ${missingList.map(m => `<span class="term-chip">${escapeHtml(m.label || m.key)} · ${escapeHtml(m.reason || '')}</span>`).join('')}
        </div>
      </div>
    `);
  }

  const impacts = report.impacts || [];
  const sevText = { high: '高影响', warning: '需注意', info: '提示' };
  parts.push(`
    <div style="display:flex;flex-direction:column;gap:8px;">
      <div class="impact-sec-title"><span>对整体流程的影响 (${impacts.length})</span></div>
      ${impacts.length ? impacts.map(item => `
        <div class="impact-item">
          <div class="impact-item-head">
            <span class="sev-pill ${escapeHtml(item.severity || 'info')}">${escapeHtml(sevText[item.severity] || '提示')}</span>
            <span>${escapeHtml(item.title || '')}</span>
          </div>
          <div style="color:var(--ink-muted);">${escapeHtml(item.detail || '')}</div>
          ${(item.affected_stage_keys || []).length ? `
            <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:2px;">
              ${item.affected_stage_keys.map(k => `<span class="term-chip">受影响: ${escapeHtml(stageLabelByKey[k] || k)}</span>`).join('')}
            </div>
          ` : ''}
        </div>
      `).join('') : '<div style="font-size:12px;color:var(--ink-muted);padding:6px 2px;">未发现阻断性依赖或顺序冲突。</div>'}
    </div>
  `);

  parts.push(`
    <div style="display:flex;flex-direction:column;gap:8px;">
      <div class="impact-sec-title"><span>其他节点中的残留引用清理建议 (${rewrites.length})</span></div>
      ${rewrites.length ? rewrites.map((rw, idx) => `
        <div class="rewrite-card" data-rewrite-key="${escapeHtml(rw.stage_key)}" data-rewrite-idx="${idx}">
          <div class="rewrite-card-head">
            <label class="check-item" style="font-weight:600;color:var(--ink);">
              <input type="checkbox" class="impact-rw-chk" data-key="${escapeHtml(rw.stage_key)}" checked ${isBuiltin ? 'disabled' : ''} />
              <span>${escapeHtml(rw.stage_label || rw.stage_key)}</span>
            </label>
            <div style="display:flex;gap:4px;flex-wrap:wrap;">
              ${(rw.matched_terms || []).map(t => `<span class="term-chip">${escapeHtml(t)}</span>`).join('')}
            </div>
          </div>
          ${(rw.reasons || []).length ? `<div style="font-size:11.5px;color:var(--ink-muted);">${escapeHtml(rw.reasons.join('；'))}</div>` : ''}
          ${rw.original_description !== rw.suggested_description ? `
            <div>
              <label>节点摘要（修改前 → 清理后）</label>
              <div class="rewrite-diff-old" style="margin-bottom:4px;">原摘要：${escapeHtml(rw.original_description || '（空）')}</div>
              <input type="text" class="impact-rw-desc" data-key="${escapeHtml(rw.stage_key)}" value="${escapeHtml(rw.suggested_description || '')}" ${isBuiltin ? 'disabled' : ''} />
            </div>
          ` : ''}
          ${rw.original_instruction !== rw.suggested_instruction ? `
            <div>
              <label>步骤说明（修改前 → 清理后）</label>
              <div class="rewrite-diff-old" style="margin-bottom:4px;">原说明：${escapeHtml(rw.original_instruction || '（空）')}</div>
              <textarea class="impact-rw-inst" data-key="${escapeHtml(rw.stage_key)}" style="min-height:68px;" ${isBuiltin ? 'disabled' : ''}>${escapeHtml(rw.suggested_instruction || '')}</textarea>
            </div>
          ` : ''}
          ${JSON.stringify(rw.original_params || {}) !== JSON.stringify(rw.suggested_params || {}) ? `
            <div>
              <label>执行参数（清理前 → 清理后）</label>
              <div class="rewrite-diff-old" style="margin-bottom:4px;">原参数：${escapeHtml(JSON.stringify(rw.original_params || {}))}</div>
              <div class="rewrite-diff-old" style="border-style:solid;color:var(--ink);">清理后：${escapeHtml(JSON.stringify(rw.suggested_params || {}))}</div>
            </div>
          ` : ''}
        </div>
      `).join('') : '<div style="font-size:12px;color:var(--ink-muted);padding:6px 2px;">其他节点的摘要、说明和参数中均未发现残留引用。</div>'}
    </div>
  `);

  body.innerHTML = parts.join('');
}

async function applyImpactCleanups() {
  if (!editingTemplateDraft || editingTemplateDraft.is_builtin || !lastImpactReport) return;
  const rewrites = lastImpactReport.node_rewrites || [];
  const rewriteByKey = new Map(rewrites.map(r => [r.stage_key, r]));
  const checkedKeys = new Set(
    Array.from(document.querySelectorAll('#impactCheckBody .impact-rw-chk:checked'))
      .map(el => el.dataset.key)
      .filter(Boolean)
  );
  if (!checkedKeys.size) {
    showToast('请至少勾选 1 个需要清理的节点', 'info');
    return;
  }

  const btn = document.getElementById('btnApplyImpactCleanup');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在保存清理...';
  }
  try {
    const nextStages = (editingTemplateDraft.stages || []).map(st => {
      if (!checkedKeys.has(st.key)) return st;
      const rw = rewriteByKey.get(st.key);
      const descInput = Array.from(document.querySelectorAll('#impactCheckBody .impact-rw-desc'))
        .find(el => el.dataset.key === st.key);
      const instInput = Array.from(document.querySelectorAll('#impactCheckBody .impact-rw-inst'))
        .find(el => el.dataset.key === st.key);
      const nextDesc = descInput ? descInput.value.trim() : (rw ? rw.suggested_description : st.description);
      const nextInst = instInput ? instInput.value.trim() : (rw ? rw.suggested_instruction : st.instruction);
      const nextParams = rw && rw.suggested_params ? rw.suggested_params : (st.params || {});
      return {
        ...st,
        description: nextDesc || summarizeNodeDescription(st.action_type || 'ai_task', nextInst, nextParams),
        instruction: nextInst,
        params: nextParams,
      };
    });

    const ok = await persistEditingTemplateStages(nextStages, '已清理残留引用并保存模板');
    if (ok) {
      clearRemovedNodesForTemplate(editingTemplateDraft.id);
      renderTemplateStudio();
      if (drawerOpen && drawerScope === 'template' && selectedStageKey) {
        renderNodeDrawer();
      }
      closeImpactCheckModal();
      showToast(`已清理 ${checkedKeys.size} 个节点的残留引用并保存模板`, 'success');
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '一键清理残留并保存模板';
    }
  }
}

async function sendImpactCheckToConversation() {
  if (!editingTemplateDraft || !canSendToCurrentConversation()) return;
  const tpl = editingTemplateDraft;
  const removed = getRemovedNodesForTemplate(tpl.id);
  const stagesText = (tpl.stages || []).map((s, i) => (
    `${i + 1}. [${s.key}] ${s.label} (${s.enabled === false ? '已禁用' : '已启用'}): 摘要=${s.description || '-'} | 说明=${s.instruction || '-'}`
  )).join('\n');
  const removedText = removed.length
    ? removed.map(r => `- [${r.key}] ${r.label}: ${r.instruction || r.description || ''}`).join('\n')
    : '（未记录具体删除节点，请结合当前剩余节点检查一致性）';
  const impactsText = (lastImpactReport?.impacts || [])
    .map(it => `- [${it.severity}] ${it.title}: ${it.detail}`)
    .join('\n') || '无';
  const repoArg = targetRepoPath ? ` --repo "${targetRepoPath}"` : '';

  const msg = (
    `请帮我深度检查 AutoFlow 流程模板「${tpl.name}」(template_id=${tpl.id}) 删除/调整节点后对整体流程的影响，并直接把优化后的节点写回模板：\n` +
    `【已删除节点】\n${removedText}\n\n` +
    `【当前剩余节点】\n${stagesText}\n\n` +
    `【静态预检结果】\n${impactsText}\n\n` +
    `【执行与自动应用要求】\n` +
    `1. 检查是否存在隐藏依赖断裂、步骤顺序问题，以及其他节点摘要/说明中仍隐含体现被删节点的地方；\n` +
    `2. 生成清理并优化后的完整节点数组，每个节点包含 key, label, description, instruction, action_type, trigger_mode, enabled；\n` +
    `3. 优先直接调用 MCP 工具 \`update_workflow_template(template_id="${tpl.id}", stages=[...], repo_path="${targetRepoPath || ''}", project_id="${targetProjectId || ''}")\` 写回模板；\n` +
    `4. 如果当前会话尚未加载 \`update_workflow_template\` 工具，请直接执行命令写回模板：\n` +
    `\`~/.gemini/config/plugins/ha-auto-bugfix/skills/ha-auto-bugfix/scripts/bugfix_ops.sh template-update --template-id "${tpl.id}"${repoArg} --stages-json '<JSON数组>'\`\n` +
    `5. 写回成功后在对话中简要列出更新后的节点清单，右侧 AutoFlow 流程图会自动刷新生效。`
  );
  try {
    const res = await window.__AGY_MCP_APP__.sendMessage(msg);
    if (res && res.isError) {
      showToast('当前对话拒绝接收消息', 'error');
    } else {
      closeImpactCheckModal();
      showToast('已发送到当前对话，AI 优化写回后右侧流程图将自动刷新', 'success', 4500);
    }
  } catch (err) {
    showToast(err?.message || '发送到当前对话失败', 'error');
  }
}
