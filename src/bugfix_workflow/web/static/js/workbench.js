function switchDetailTab(tab, el) {
  document.querySelectorAll('.dtab').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  ['Logs', 'Diff', 'Issue', 'Report'].forEach(name => {
    document.getElementById('panel' + name).style.display = name.toLowerCase() === tab ? 'block' : 'none';
  });
}


function resolveRunCommitBranch(r) {
  const explicit = r?.deliver_result?.branch_name || r?.options?.commit_branch || '';
  if (explicit === '__new__') return '自动新建独立分支';
  if (explicit) return explicit;
  if (!isGitRepo) return '直接工作区';
  return defaultCommitBranch || currentRepoBranch || '当前分支';
}

function renderWorkbench(r) {
  if (templateStudioOpen) return;
  document.getElementById('emptyWorkbench').style.display = 'none';
  document.getElementById('templateWorkbench').style.display = 'none';
  document.getElementById('activeWorkbench').style.display = 'block';

  const displayTitle = r.bug.issue_key ? `${r.bug.issue_key}：${r.bug.title}` : r.bug.title;
  document.getElementById('wbTitle').textContent = displayTitle;

  const branchDisplay = resolveRunCommitBranch(r);
  const metaParts = [
    `<span>运行 ID: <span class="mono">${escapeHtml(r.run_id)}</span></span>`,
    r.template_name ? `<span>流程模板: <strong>${escapeHtml(r.template_name)}</strong></span>` : '',
    `<span>提交分支: <span class="mono">${escapeHtml(branchDisplay)}</span></span>`,
    `<span>模式: ${r.options?.submit_mr ? '自动提 GitLab MR' : '仅本地校验 (Dry-Run)'}</span>`,
    `<span>变更文件: ${(r.changed_files || []).length} 个</span>`,
  ].filter(Boolean);
  const mInfo = getModelSourceInfo(r);
  if (mInfo.src) {
    const srcText = mInfo.src === 'client' ? '当前对话' : '新建对话';
    const mSuffix = (mInfo.label && !mInfo.label.startsWith('跟随')) ? ` (<span class="mono">${escapeHtml(mInfo.label)}</span>)` : '';
    metaParts.push(`<span>执行方式: <strong>${escapeHtml(srcText)}</strong>${mSuffix}</span>`);
  }
  document.getElementById('wbMeta').innerHTML = metaParts.join('');

  const activeStage = (r.stages || []).find(s => s.status === 'running' || s.status === 'retrying');
  let badgeHtml = renderStatusTag(r.status, true);
  if (r.status === 'running' && activeStage) {
    badgeHtml = `<span class="tag tag-lg tag-running"><span class="spinner"></span>处理中 · ${escapeHtml(activeStage.label)}</span>`;
  }
  const sourceBadge = renderModelSourceBadge(r, false);
  let mrBtn = '';
  if (r.deliver_result?.mr_url) {
    mrBtn = `<a class="btn btn-primary btn-sm" style="text-decoration:none;" href="${escapeHtml(r.deliver_result.mr_url)}" target="_blank">打开 GitLab MR</a>`;
  }
  document.getElementById('wbRightActions').innerHTML = sourceBadge + badgeHtml + mrBtn;

  renderPipeline(r);
  renderGuidanceBanner(r);
  renderLogs(r);
  renderDiff(r.diff_text || '');
  renderIssueTab(r);
  renderReport(r.report_markdown);
  if (drawerOpen && drawerScope === 'run') {
    const drawerEl = document.getElementById('nodeDrawer');
    const editingForm = drawerMode === 'add' || drawerDirty || (drawerEl && drawerEl.contains(document.activeElement) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName));
    if (!editingForm && selectedStageKey) {
      renderNodeDrawer();
    }
  }
}


async function dispatchRun(runId) {
  const btn = document.getElementById('btnDispatchNow');
  const sel = document.getElementById('dispatchModelSelect');
  const bsel = document.getElementById('dispatchBranchSelect');
  const chosenModel = sel ? sel.value : (document.getElementById('optModel')?.value || defaultAntigravityModel);
  const chosenBranch = bsel ? bsel.value : (document.getElementById('optCommitBranch')?.value || defaultCommitBranch);
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在派发...';
  }
  const res = await fetch(`/api/runs/${runId}/dispatch`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ model: chosenModel, commit_branch: chosenBranch }),
  });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || '派发失败', 'error');
    if (btn) {
      btn.disabled = false;
      btn.textContent = '新建对话执行';
    }
    return;
  }
  await selectRun(runId);
}

async function queueClientAutoClaim(runId) {
  const btn = document.getElementById('btnQueueClaim');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '加入中...';
  }
  const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/queue-claim`, { method: 'POST' });
  const data = await res.json();
  if (!res.ok) {
    showToast(data.detail || '加入队列失败', 'error');
    if (btn) {
      btn.disabled = false;
      btn.textContent = '▶ 加入监听队列';
    }
    return;
  }
  await selectRun(runId);
}

function canSendToCurrentConversation() {
  return Boolean(window.__AGY_MCP_APP__ && window.__AGY_MCP_APP__.canMessage());
}

function isDraftConversationView() {
  return Boolean(
    window.__AGY_MCP_APP__ &&
    window.__AGY_MCP_APP__.isDraftConversation &&
    window.__AGY_MCP_APP__.isDraftConversation()
  );
}

function canAttachToComposer() {
  return Boolean(window.__AGY_MCP_APP__ && window.__AGY_MCP_APP__.canUpdateContext());
}

function buildCurrentConvPrompt(r) {
  const base = (r && r.antigravity_prompt) || document.getElementById('promptText')?.textContent || '';
  const bsel = document.getElementById('dispatchBranchSelect');
  const chosenBranch = bsel ? bsel.value : '';
  if (chosenBranch && base) {
    return `${base}\n\n[补充参数] 目标修复分支请使用：${chosenBranch === '__new__' ? '新建独立分支 (--new-branch)' : chosenBranch}`;
  }
  return base;
}

function resolveInitialRunningStageKey(run) {
  if (!run || run.template_id === 'builtin_auto') return null;
  const stages = Array.isArray(run.stages) ? run.stages : [];
  const enabled = stages.filter(s => s && s.enabled !== false);
  const rulesStage = enabled.find(s => s.key === 'rules' && s.status !== 'done' && s.status !== 'skipped');
  if (rulesStage) return rulesStage.key;
  const firstPending = enabled.find(s => s.status !== 'done' && s.status !== 'skipped');
  return firstPending ? firstPending.key : null;
}

async function runInCurrentConversation(runId, newConversation = false) {
  if (!currentRun || currentRun.run_id !== runId) await refreshCurrentRun();
  const btn = document.getElementById(newConversation ? 'btnSendNewConv' : 'btnSendCurrentConv');
  const txt = buildCurrentConvPrompt(currentRun);
  if (!txt) return;
  const willNavigateRemount = Boolean(newConversation || isDraftConversationView());
  const stageKey = resolveInitialRunningStageKey(currentRun);
  const prevStatus = (currentRun && currentRun.status) || 'ready';
  const prevStage = stageKey
    ? (currentRun?.stages || []).find(s => s.key === stageKey)
    : null;
  const prevStageStatus = (prevStage && prevStage.status) || 'pending';
  const progressBody = {
    run_status: 'running',
    level: 'info',
    model_source: 'client',
    model_label: newConversation ? '跟随客户端默认' : '跟随客户端当前模型',
    message: newConversation
      ? '已在当前项目新开对话执行'
      : '已发送到当前对话执行',
  };
  if (stageKey) {
    progressBody.stage_key = stageKey;
    progressBody.stage_status = 'running';
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = newConversation ? '正在当前项目新开对话...' : '正在发送到当前对话...';
  }
  try {
    if (window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.rememberPendingRun === 'function') {
      window.__AGY_MCP_APP__.rememberPendingRun(runId);
    }
    if (willNavigateRemount) {
      // 草稿页首条消息发送或新开对话会触发宿主卸载并重建 iframe，提前落盘 running 状态避免丢失
      await fetch(`/api/runs/${encodeURIComponent(runId)}/progress`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(progressBody),
      }).catch(() => {});
      let res;
      let sendErr = null;
      try {
        res = await window.__AGY_MCP_APP__.sendMessage(txt, { newConversation, runId });
      } catch (err) {
        sendErr = err;
      }
      if (sendErr || (res && res.isError)) {
        const rollbackBody = {
          run_status: prevStatus,
          level: 'warning',
          message: '自动发送到对话失败，已恢复为待触发状态',
        };
        if (stageKey) {
          rollbackBody.stage_key = stageKey;
          rollbackBody.stage_status = prevStageStatus;
        }
        await fetch(`/api/runs/${encodeURIComponent(runId)}/progress`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(rollbackBody),
        }).catch(() => {});
        if (window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.ackPendingRun === 'function') {
          window.__AGY_MCP_APP__.ackPendingRun(runId);
        }
        if (sendErr) {
          showToast(sendErr.message || '发送到当前对话失败', 'error');
        } else {
          showToast('当前对话拒绝接收消息，请尝试使用「复制执行指令」。', 'error');
        }
      } else {
        await selectRun(runId);
        showToast(newConversation ? '已在当前项目新开对话执行。' : '已发送到当前对话开始执行。', 'success');
      }
      return;
    }

    const res = await window.__AGY_MCP_APP__.sendMessage(txt, { newConversation, runId });
    if (res && res.isError) {
      if (window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.ackPendingRun === 'function') {
        window.__AGY_MCP_APP__.ackPendingRun(runId);
      }
      showToast('当前对话拒绝接收消息，请尝试使用「复制执行指令」。', 'error');
    } else {
      await fetch(`/api/runs/${encodeURIComponent(runId)}/progress`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(progressBody),
      }).catch(() => {});
      await selectRun(runId);
      if (window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.ackPendingRun === 'function') {
        window.__AGY_MCP_APP__.ackPendingRun(runId);
      }
      showToast(newConversation ? '已在当前项目新开对话执行。' : '已发送到当前对话开始执行。', 'success');
    }
  } catch (err) {
    if (window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.ackPendingRun === 'function') {
      window.__AGY_MCP_APP__.ackPendingRun(runId);
    }
    showToast(err?.message || '发送到当前对话失败', 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = newConversation ? '新开对话执行' : '用当前对话执行';
    }
  }
}

async function attachRunToComposer(runId) {
  if (!currentRun || currentRun.run_id !== runId) await refreshCurrentRun();
  const txt = buildCurrentConvPrompt(currentRun);
  if (!txt) return;
  try {
    await window.__AGY_MCP_APP__.updateModelContext(txt);
    showToast('已附加到当前对话上下文，请在输入框补充说明后发送。', 'success');
  } catch (err) {
    showToast(err?.message || '附加上下文失败', 'error');
  }
}


function selectDecisionOption(optionId) {
  selectedDecisionOptionId = optionId;
  document.querySelectorAll('#guidanceBanner .decision-card').forEach(card => {
    card.classList.toggle('selected', card.dataset.optionId === optionId);
  });
}

async function submitRunDecision(runId) {
  const btn = document.getElementById('btnSubmitDecision');
  const noteEl = document.getElementById('decisionNoteInput');
  const userNote = noteEl ? noteEl.value.trim() : '';
  const optionId = selectedDecisionOptionId || '';
  if (!optionId && !userNote) {
    return showToast('请先选择一个修改方向，或在下方填写补充修改要求。', 'error');
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在恢复执行...';
  }
  try {
    const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/decision`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        option_id: optionId,
        user_note: userNote,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || '提交方向选择失败', 'error');
      if (btn) {
        btn.disabled = false;
        btn.textContent = '确认方向并继续修复';
      }
      return;
    }
    renderedDecisionKey = '';
    selectedDecisionOptionId = '';
    currentRun = data;
    renderWorkbench(currentRun);
    await loadRuns();
    await selectRun(runId);
  } catch (err) {
    showToast(err?.message || '提交方向选择失败', 'error');
    if (btn) {
      btn.disabled = false;
      btn.textContent = '确认方向并继续修复';
    }
  }
}

function renderGuidanceBanner(r) {
  const box = document.getElementById('guidanceBanner');
  if (r.status !== 'waiting_input') {
    renderedDecisionKey = '';
  }
  const canCurMsg = canSendToCurrentConversation();
  const canCurCtx = canAttachToComposer();
  const isDraftView = isDraftConversationView();
  const curConvBtns = [
    canCurMsg
      ? `<button class="btn btn-primary btn-sm" id="btnSendCurrentConv" onclick="runInCurrentConversation('${escapeHtml(r.run_id)}', false)">用当前对话执行</button>`
      : '',
    canCurMsg && !isDraftView
      ? `<button class="btn btn-sm" id="btnSendNewConv" onclick="runInCurrentConversation('${escapeHtml(r.run_id)}', true)">新开对话执行</button>`
      : '',
    canCurCtx
      ? `<button class="btn btn-sm" id="btnAttachCurrentConv" onclick="attachRunToComposer('${escapeHtml(r.run_id)}')">附加到输入框</button>`
      : '',
  ].filter(Boolean).join('');

  if (r.status === 'ready') {
    const isAutoClaim = Boolean(r.options?.auto_claim);
    const clientClaimCtrl = (isAutoClaim && clientAutoClaimActive)
      ? `<span class="tag tag-running"><span class="spinner"></span>等待自动监听接单...</span>`
      : (clientAutoClaimActive
          ? `<button class="btn btn-sm" id="btnQueueClaim" onclick="queueClientAutoClaim('${escapeHtml(r.run_id)}')">▶ 加入监听队列</button>`
          : '');
    if (antigravityConnected) {
      const projName = targetRepoName || '当前项目';
      const descLine = canCurMsg
        ? `任务已就绪，可直接发送到当前对话或新建 ${escapeHtml(projName)} 对话执行`
        : `任务已就绪，将在 ${escapeHtml(projName)} 新建独立对话执行`;
      box.innerHTML = `
        <div class="banner banner-ready">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
            <div>
              <strong>待执行</strong>
              <span style="font-size:12px; color:var(--ink-muted); margin-left:6px;">${descLine}</span>
            </div>
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              ${curConvBtns}
              ${clientClaimCtrl}
              <select id="dispatchBranchSelect" style="width:auto; min-width:0; max-width:100%;" title="目标提交分支"></select>
              <button class="btn ${canCurMsg ? 'btn-sm' : 'btn-primary btn-sm'}" id="btnDispatchNow" onclick="dispatchRun('${escapeHtml(r.run_id)}')">新建对话执行</button>
            </div>
          </div>
          <details style="margin-top:8px; font-size:12px; color:var(--ink-muted);">
            <summary style="cursor:pointer;">查看执行指令</summary>
            <div class="prompt-code mono" id="promptText">${escapeHtml(r.antigravity_prompt || '')}</div>
          </details>
        </div>
      `;
      const bsel = document.getElementById('dispatchBranchSelect');
      populateBranchSelect(bsel, r.options?.commit_branch || defaultCommitBranch, true);
    } else {
      const clientDescLine = canCurMsg
        ? '任务已就绪，点击右侧按钮发送到当前对话执行'
        : ((isAutoClaim && clientAutoClaimActive)
            ? '已加入自动监听队列，等待接单执行'
            : (clientAutoClaimActive
                ? '可加入自动监听队列，或复制指令手动执行'
                : '请复制执行指令到项目对话中发送'));
      box.innerHTML = `
        <div class="banner banner-ready">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
            <div>
              <strong>待执行</strong>
              <span style="font-size:12px; color:var(--ink-muted); margin-left:6px;">${clientDescLine}</span>
            </div>
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              ${curConvBtns}
              ${clientClaimCtrl}
              <button class="btn ${canCurMsg ? 'btn-sm' : 'btn-primary btn-sm'}" onclick="copyPrompt()">复制执行指令</button>
            </div>
          </div>
          <details style="margin-top:8px; font-size:12px; color:var(--ink-muted);">
            <summary style="cursor:pointer;">查看执行指令</summary>
            <div class="prompt-code mono" id="promptText">${escapeHtml(r.antigravity_prompt || '')}</div>
          </details>
        </div>
      `;
    }
  } else if (r.status === 'waiting_input') {
    const pd = r.pending_decision || {};
    const options = pd.options || [];
    const dKey = `${r.run_id}:${pd.created_at || ''}:${options.length}`;
    if (renderedDecisionKey === dKey && document.getElementById('btnSubmitDecision')) {
      return;
    }
    renderedDecisionKey = dKey;
    const defaultOpt = options.find(o => o.recommended) || options[0];
    if (!options.some(o => o.id === selectedDecisionOptionId)) {
      selectedDecisionOptionId = defaultOpt ? defaultOpt.id : '';
    }
    const cardsHtml = options.map(opt => {
      const isSel = opt.id === selectedDecisionOptionId;
      const riskCls = opt.risk_level === 'high' ? 'tag-failed' : (opt.risk_level === 'medium' ? 'tag-ready' : 'tag-completed');
      const riskText = opt.risk_level === 'high' ? '高风险' : (opt.risk_level === 'medium' ? '中风险' : '低风险');
      const filesHtml = (opt.target_files || []).map(f => `<span class="repo-chip mono" style="font-size:11px;">${escapeHtml(f)}</span>`).join('');
      const stepsHtml = (opt.steps || []).slice(0, 3).map(s => `<li>${escapeHtml(s)}</li>`).join('');
      return `
        <div class="decision-card ${isSel ? 'selected' : ''}" data-option-id="${escapeHtml(opt.id)}" onclick="selectDecisionOption('${escapeHtml(opt.id)}')">
          <div class="decision-card-head">
            <span>${escapeHtml(opt.title)}</span>
            <span style="display:inline-flex;gap:4px;align-items:center;flex-shrink:0;">
              ${opt.recommended ? '<span class="tag tag-running">推荐</span>' : ''}
              <span class="tag ${riskCls}">${riskText}</span>
            </span>
          </div>
          <div style="font-size:12px;color:var(--ink);line-height:1.45;">${escapeHtml(opt.summary || '')}</div>
          ${opt.pros_cons ? `<div style="font-size:11px;color:var(--ink-muted);margin-top:4px;">权衡：${escapeHtml(opt.pros_cons)}</div>` : ''}
          ${stepsHtml ? `<ul style="margin:6px 0 0 16px;padding:0;font-size:11px;color:var(--ink-muted);">${stepsHtml}</ul>` : ''}
          ${filesHtml ? `<div class="decision-files">${filesHtml}</div>` : ''}
        </div>
      `;
    }).join('');
    box.innerHTML = `
      <div class="banner banner-waiting-input">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <div>
            <strong>待你选择修改方向</strong>
            <span style="font-size:12px;color:var(--ink-muted);margin-left:6px;">${escapeHtml(pd.question || '模型定位了多个可行修改方向，请确认后继续执行')}</span>
          </div>
          <span class="tag tag-waiting_input">已暂停在「定位根因」</span>
        </div>
        ${r.plan?.root_cause ? `<div style="font-size:12px;color:var(--ink-muted);margin-top:6px;"><strong>根因分析：</strong>${escapeHtml(r.plan.root_cause)}</div>` : ''}
        ${cardsHtml ? `<div class="decision-grid">${cardsHtml}</div>` : ''}
        <div class="decision-note-row">
          <textarea id="decisionNoteInput" placeholder="可选：补充修改要求或约束条件（例如：优先保证兼容旧数据 / 不要改动公共组件）"></textarea>
          <button type="button" class="btn btn-primary" id="btnSubmitDecision" onclick="submitRunDecision('${escapeHtml(r.run_id)}')">确认方向并继续修复</button>
        </div>
      </div>
    `;
  } else if (r.status === 'running') {
    const active = (r.stages || []).find(s => s.status === 'running' || s.status === 'retrying');
    const curStage = active || (r.stages || []).find(s => s.key === r.current_node);
    const lastEv = (r.events || []).slice(-1)[0];
    const convNote = r.antigravity_conversation_id
      ? ` <span class="mono" style="font-size:11px; color:var(--ink-muted);">(会话 ${escapeHtml(r.antigravity_conversation_id.slice(0, 8))})</span>`
      : '';
    box.innerHTML = `
      <div class="banner banner-running">
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <span class="spinner"></span>
          <strong>执行中：${escapeHtml(curStage ? curStage.label : r.current_node)}</strong>${convNote}
        </div>
        <div style="font-size:12px; margin-top:4px;">${escapeHtml(lastEv ? lastEv.message : '正在执行...')}</div>
      </div>
    `;
  } else if (r.status === 'completed') {
    const d = r.deliver_result;
    const info = d?.mr_url
      ? `已创建 GitLab MR：<a href="${escapeHtml(d.mr_url)}" target="_blank">${escapeHtml(d.mr_url)}</a>`
      : (d?.commit_sha ? `已完成本地提交 (${escapeHtml(d.commit_sha)})` : '任务已完成');
    const waitingManual = (r.stages || []).find(
      s => s.enabled !== false && s.trigger_mode === 'manual' && (s.status === 'waiting' || s.status === 'pending')
    );
    if (waitingManual) {
      box.innerHTML = `
        <div class="banner banner-ready" style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
          <div>
            <strong>待手动执行</strong>
            <span style="font-size:12px; color:var(--ink-muted); margin-left:6px;">前置步骤已完成（${info}），等待你手动点击执行「${escapeHtml(waitingManual.label)}」</span>
          </div>
          <button type="button" class="btn btn-primary btn-sm" onclick="confirmAndExecuteManualNode('${escapeHtml(waitingManual.key)}')">▶ 手动执行「${escapeHtml(waitingManual.label)}」</button>
        </div>
      `;
    } else {
      box.innerHTML = `<div class="banner banner-completed"><strong>已完成</strong> · ${info}</div>`;
    }
  } else if (r.status === 'handoff' || r.status === 'failed') {
    const retryCurBtn = canCurMsg
      ? `<button class="btn btn-primary btn-sm" id="btnSendCurrentConv" onclick="runInCurrentConversation('${escapeHtml(r.run_id)}', false)">用当前对话重试</button>`
      : '';
    const retryNewBtn = canCurMsg
      ? `<button class="btn btn-sm" id="btnSendNewConv" onclick="runInCurrentConversation('${escapeHtml(r.run_id)}', true)">新开对话重试</button>`
      : '';
    const retryBtn = antigravityConnected
      ? `<button class="btn btn-sm" onclick="dispatchRun('${escapeHtml(r.run_id)}')">新建对话重试</button>`
      : '';
    box.innerHTML = `
      <div class="banner banner-failed" style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
        <div><strong>${r.status === 'handoff' ? '需要人工介入' : '执行失败'}</strong> · ${escapeHtml(r.error || '请查看下方执行日志与完整报告')}</div>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">${retryCurBtn}${retryNewBtn}${retryBtn}</div>
      </div>
    `;
  } else {
    box.innerHTML = '';
  }
}

function copyPrompt() {
  const txt = document.getElementById('promptText')?.textContent || '';
  if (!txt) return;
  navigator.clipboard.writeText(txt);
  showToast('已复制指令，请直接粘贴发送到 Antigravity 对话框。', 'success');
}

function renderLogs(r) {
  const box = document.getElementById('logList');
  const events = r.events || [];
  if (!events.length) {
    box.innerHTML = '<div style="padding:14px; color:var(--ink-muted);">暂无执行日志</div>';
    return;
  }
  box.innerHTML = events.map(ev => {
    const ts = (ev.timestamp || '').slice(11, 19) || '--:--:--';
    let color = 'var(--ink)';
    if (ev.level === 'success') color = 'var(--green)';
    else if (ev.level === 'warning') color = 'var(--amber)';
    else if (ev.level === 'error') color = 'var(--red)';
    return `
      <div class="log-row">
        <span class="mono" style="color:var(--ink-muted);">${escapeHtml(ts)}</span>
        <span class="log-node mono">${escapeHtml(ev.node)}</span>
        <span style="color:${color};">${escapeHtml(ev.message)}</span>
      </div>
    `;
  }).join('');
}


function renderIssueTab(r) {
  const box = document.getElementById('issueBody');
  const atts = (r.attachments || []).map(name => {
    const url = `/api/runs/${encodeURIComponent(r.run_id)}/attachments/${encodeURIComponent(name)}`;
    return `
      <div class="att-card" role="button" tabindex="0" data-lightbox-url="${escapeHtml(url)}" onclick="openImageLightboxFromCard(this)" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openImageLightboxFromCard(this);}" title="点击放大">
        <img src="${escapeHtml(url)}" alt="${escapeHtml(name)}" />
        <div class="mono">${escapeHtml(name)}</div>
      </div>
    `;
  }).join('');

  const comments = (r.bug.comments || []).length
    ? `<h4>评论记录</h4><ul>${r.bug.comments.map(c => `<li>${escapeHtml(c)}</li>`).join('')}</ul>`
    : '';

  box.innerHTML = `
    <div style="margin-bottom:10px;">
      <strong>${escapeHtml(r.bug.title)}</strong>
      ${r.bug.issue_url ? `<div style="margin-top:4px;"><a href="${escapeHtml(r.bug.issue_url)}" target="_blank">在 Jira 中查看原单</a></div>` : ''}
    </div>
    <pre class="report-pre">${escapeHtml(r.bug.description || '(无文字描述)')}</pre>
    ${comments}
    <h4 style="margin:14px 0 6px;">附件截图 (${(r.attachments || []).length})</h4>
    ${atts ? `<div class="att-grid">${atts}</div>` : '<div style="color:var(--ink-muted);">无截图附件</div>'}
  `;
}
