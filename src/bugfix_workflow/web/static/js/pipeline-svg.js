function splitLines2(text, fallback1 = '', fallback2 = '') {
  const clean = String(text || '').trim();
  if (!clean) return [fallback1, fallback2];
  const parts = clean.split('\n').map(s => s.trim()).filter(Boolean);
  if (parts.length >= 2) return [parts[0].slice(0, 26), parts[1].slice(0, 26)];
  const line = parts[0];
  if (line.length <= 24) return [line, fallback2];
  return [line.slice(0, 24), line.slice(24, 48)];
}

function formatStageNodeCard(st, idx, branchLine, useBugfixAlias = false) {
  const isManual = st.trigger_mode === 'manual';
  if (!isManual && useBugfixAlias && !st.is_custom && BUILTIN_NODE_NUMBERS[st.key] && st.label === DEFAULT_BUGFIX_LABELS[st.key]) {
    const title = BUILTIN_NODE_NUMBERS[st.key];
    let lines = splitLines2(st.description);
    if (st.key === 'sandbox') {
      lines = ['创建隔离 worktree', branchLine];
    }
    return { title, lines };
  }
  const badge = ACTION_TYPE_LABELS[st.action_type] || '流程节点';
  const title = `${idx + 1}. ${st.label}`.slice(0, 22);
  const line1 = isManual ? `[手动 · ${badge}]` : `[${badge}]`;
  const summarySrc = (st.key === 'sandbox' && branchLine) ? branchLine : (st.description || st.instruction || st.detail || '点击编辑或执行');
  const line2 = summarySrc.replace(/\s+/g, ' ').slice(0, 26);
  return { title, lines: [line1, line2] };
}


function getPipelineFlowEl(scope) {
  return document.getElementById(scope === 'template' ? 'tplPipelineFlow' : 'pipelineFlow');
}

function getPipelineZoomLabelEl(scope) {
  return document.getElementById(scope === 'template' ? 'tplZoomVal' : 'runZoomVal');
}

function computePipelineFitScale(flowEl, baseW, baseH = 0) {
  const containerW = flowEl?.clientWidth || flowEl?.parentElement?.clientWidth || 800;
  const containerH = flowEl?.clientHeight || 0;
  const availW = Math.max(240, containerW - 10);
  let ratio = availW / baseW;
  if (containerH > 120 && baseH > 0) {
    const availH = Math.max(160, containerH - 10);
    ratio = Math.min(ratio, availH / baseH);
  }
  return Math.min(1, Math.max(0.35, Math.round(ratio * 100) / 100));
}

function getCurrentPipelineScale(scope) {
  const flowEl = getPipelineFlowEl(scope);
  const svg = flowEl?.querySelector('svg.dag-svg');
  if (!svg) return 1;
  const baseW = Number(svg.dataset.baseW) || 700;
  const baseH = Number(svg.dataset.baseH) || 500;
  if (pipelineZoomState[scope] === null) {
    return computePipelineFitScale(flowEl, baseW, baseH);
  }
  return pipelineZoomState[scope];
}

function applyPipelineZoom(scope, anchorClientX = null, anchorClientY = null) {
  const flowEl = getPipelineFlowEl(scope);
  const svg = flowEl?.querySelector('svg.dag-svg');
  if (!flowEl || !svg) return;
  const baseW = Number(svg.dataset.baseW) || 700;
  const baseH = Number(svg.dataset.baseH) || 500;
  const svgRect = svg.getBoundingClientRect();
  const prevW = svgRect.width || baseW;
  const prevH = svgRect.height || baseH;

  const rawScale = pipelineZoomState[scope] === null
    ? computePipelineFitScale(flowEl, baseW, baseH)
    : pipelineZoomState[scope];
  const scale = Math.min(2.5, Math.max(0.35, rawScale));

  const nextW = Math.round(baseW * scale);
  const nextH = Math.round(baseH * scale);

  let ratioX = 0;
  let ratioY = 0;
  let offsetX = 0;
  let offsetY = 0;
  const hasAnchor = anchorClientX !== null && anchorClientY !== null && prevW > 0 && prevH > 0;
  if (hasAnchor) {
    const rect = flowEl.getBoundingClientRect();
    offsetX = anchorClientX - rect.left;
    offsetY = anchorClientY - rect.top;
    ratioX = (anchorClientX - svgRect.left) / prevW;
    ratioY = (anchorClientY - svgRect.top) / prevH;
  }

  svg.style.width = `${nextW}px`;
  svg.style.height = `${nextH}px`;

  if (hasAnchor) {
    flowEl.scrollLeft = Math.max(0, ratioX * nextW - offsetX);
    flowEl.scrollTop = Math.max(0, ratioY * nextH - offsetY);
  }

  const lbl = getPipelineZoomLabelEl(scope);
  if (lbl) lbl.textContent = `${Math.round(scale * 100)}%`;
}

function zoomPipeline(scope, delta, anchorClientX = null, anchorClientY = null) {
  const cur = getCurrentPipelineScale(scope);
  const next = Math.min(2.5, Math.max(0.35, Math.round((cur + delta) * 100) / 100));
  pipelineZoomState[scope] = next;
  applyPipelineZoom(scope, anchorClientX, anchorClientY);
}

function resetPipelineZoom(scope, mode = 'fit') {
  pipelineZoomState[scope] = mode === '100' ? 1 : null;
  applyPipelineZoom(scope);
  if (mode === 'fit') {
    const flowEl = getPipelineFlowEl(scope);
    if (flowEl) {
      flowEl.scrollLeft = 0;
      flowEl.scrollTop = 0;
    }
  }
}

function bindPipelineInteractions(flowEl, scope) {
  if (!flowEl || flowEl.dataset.zoomBound) return;
  flowEl.dataset.zoomBound = '1';

  flowEl.addEventListener('wheel', (e) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const step = Math.max(-0.2, Math.min(0.2, -e.deltaY * 0.004));
    if (Math.abs(step) < 0.005) return;
    zoomPipeline(scope, step, e.clientX, e.clientY);
  }, { passive: false });

  let dragging = false;
  let moved = false;
  let startX = 0;
  let startY = 0;
  let startLeft = 0;
  let startTop = 0;

  flowEl.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    if (e.target && e.target.closest && (e.target.closest('.dag-add-btn') || e.target.closest('.dag-run-btn'))) return;
    dragging = true;
    moved = false;
    startX = e.clientX;
    startY = e.clientY;
    startLeft = flowEl.scrollLeft;
    startTop = flowEl.scrollTop;
  });

  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const dx = e.clientX - startX;
    const dy = e.clientY - startY;
    if (!moved && (Math.abs(dx) > 4 || Math.abs(dy) > 4)) {
      moved = true;
      flowEl.classList.add('panning');
    }
    if (moved) {
      flowEl.scrollLeft = startLeft - dx;
      flowEl.scrollTop = startTop - dy;
    }
  });

  window.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    flowEl.classList.remove('panning');
    if (moved) {
      const swallowClick = (ev) => {
        ev.stopPropagation();
        ev.preventDefault();
      };
      flowEl.addEventListener('click', swallowClick, { capture: true, once: true });
      setTimeout(() => flowEl.removeEventListener('click', swallowClick, { capture: true }), 50);
    }
  });
}


function renderPipelineSvg(flowEl, detailEl, stages, opts = {}) {
  const scope = opts.scope || 'run';
  const isTemplateMode = scope === 'template';
  const useBugfixAlias = Boolean(opts.useBugfixAlias);
  const branchLine = opts.branchLine || '提交分支: 默认分支';
  const triggerTitle = opts.triggerTitle || (isTemplateMode ? '流程起点' : '任务触发');
  const triggerLines = opts.triggerLines || (isTemplateMode ? ['选择此模板创建任务后', '按以下节点顺序执行'] : ['Jira 单据拉取', '手动输入 + 截图']);
  const triggerDetail = opts.triggerDetail || '';
  const handoffStatus = opts.handoffStatus || 'pending';
  const retryOccurred = Boolean(opts.retryOccurred);
  const handoffDetail = opts.handoffDetail || '达到重试上限或异常中断时转交人工';

  const patchIdx = stages.findIndex(s => s.key === 'patch');
  const verifyIdx = stages.findIndex(s => s.key === 'verify');
  const hasLoopStructure = patchIdx >= 0 && verifyIdx > patchIdx;

  let col1Stages = [];
  let bottomStages = [];
  let col2Stages = [];

  if (hasLoopStructure) {
    col1Stages = stages.slice(0, patchIdx);
    bottomStages = stages.slice(patchIdx, verifyIdx);
    col2Stages = stages.slice(verifyIdx);
  } else {
    const splitAt = stages.length <= 4 ? stages.length : Math.ceil(stages.length / 2);
    col1Stages = stages.slice(0, splitAt);
    bottomStages = [];
    col2Stages = stages.slice(splitAt);
  }

  const nodes = [];
  const col1X = 16, col1W = 258, col1H = 82, col1Gap = 30;
  nodes.push({
    key: 'trigger', x: col1X, y: 20, w: col1W, h: col1H,
    title: triggerTitle,
    lines: triggerLines,
    status: isTemplateMode ? 'trigger' : 'done',
    detail: triggerDetail,
    isStage: false,
    canAddAfter: isTemplateMode && Boolean(opts.canEditTemplate),
  });

  let curY = 20 + col1H + col1Gap;
  col1Stages.forEach(st => {
    const idx = stages.indexOf(st);
    const card = formatStageNodeCard(st, idx, branchLine, useBugfixAlias);
    nodes.push({
      key: st.key, x: col1X, y: curY, w: col1W, h: col1H,
      title: card.title,
      lines: card.lines,
      status: st.enabled === false ? 'skipped' : (st.status || 'pending'),
      detail: st.detail || st.instruction || st.description || '',
      isStage: true,
      isCustom: Boolean(st.is_custom),
      triggerMode: st.trigger_mode === 'manual' ? 'manual' : 'auto',
      enabled: st.enabled !== false,
      canAddAfter: opts.canAddAfter !== false,
    });
    curY += col1H + col1Gap;
  });

  const bottomNodes = [];
  if (hasLoopStructure) {
    let bY = Math.max(580, curY);
    bottomStages.forEach((st, bIdx) => {
      const idx = stages.indexOf(st);
      const card = formatStageNodeCard(st, idx, branchLine, useBugfixAlias);
      const nodeObj = {
        key: st.key, x: 180, y: bY, w: 268, h: 78,
        title: card.title,
        lines: card.lines,
        status: st.enabled === false ? 'skipped' : (st.status || 'pending'),
        detail: st.detail || st.instruction || st.description || '',
        isStage: true,
        isCustom: Boolean(st.is_custom),
        triggerMode: st.trigger_mode === 'manual' ? 'manual' : 'auto',
        enabled: st.enabled !== false,
        canAddAfter: opts.canAddAfter !== false,
      };
      nodes.push(nodeObj);
      bottomNodes.push(nodeObj);
      bY += bIdx === 0 ? 108 : 112;
    });
  }

  const col2Nodes = [];
  const col2X = hasLoopStructure ? 468 : 370;
  const col2W = hasLoopStructure ? 244 : 268;
  let c2Y = hasLoopStructure ? 214 : 20;
  col2Stages.forEach((st, cIdx) => {
    const idx = stages.indexOf(st);
    const card = formatStageNodeCard(st, idx, branchLine, useBugfixAlias);
    let nodeObj;
    if (hasLoopStructure && cIdx === 0) {
      nodeObj = {
        key: st.key, x: 406, y: 20, w: 286, h: 88,
        title: card.title,
        lines: card.lines,
        status: st.enabled === false ? 'skipped' : (st.status || 'pending'),
        detail: st.detail || st.instruction || st.description || '',
        isStage: true,
        isCustom: Boolean(st.is_custom),
        triggerMode: st.trigger_mode === 'manual' ? 'manual' : 'auto',
        enabled: st.enabled !== false,
        canAddAfter: opts.canAddAfter !== false,
      };
    } else {
      const h = st.key === 'deliver' ? 92 : 84;
      nodeObj = {
        key: st.key, x: col2X, y: c2Y, w: col2W, h,
        title: card.title,
        lines: card.lines,
        status: st.enabled === false ? 'skipped' : (st.status || 'pending'),
        detail: st.detail || st.instruction || st.description || '',
        isStage: true,
        isCustom: Boolean(st.is_custom),
        triggerMode: st.trigger_mode === 'manual' ? 'manual' : 'auto',
        enabled: st.enabled !== false,
        canAddAfter: opts.canAddAfter !== false,
      };
      c2Y += h + (hasLoopStructure ? 38 : 30);
    }
    nodes.push(nodeObj);
    col2Nodes.push(nodeObj);
  });

  const showHandoff = hasLoopStructure;
  const handoffNode = showHandoff ? {
    key: 'handoff', x: 744, y: 214, w: 240, h: 88,
    title: '人工介入',
    lines: ['输出根因分析、改动记录', '与完整执行日志'],
    status: handoffStatus,
    detail: handoffDetail,
    isStage: false,
    canAddAfter: false,
  } : null;
  if (handoffNode) nodes.push(handoffNode);

  const tailStageKey = stages.length ? stages[stages.length - 1].key : '';
  lastDagNodes = nodes;

  function edgeCls(fromStatus, toStatus, kind = '') {
    if (toStatus === 'running' || toStatus === 'retrying') return 'dag-edge active-edge';
    if (kind === 'fail' && toStatus === 'failed') return 'dag-edge fail-edge';
    if (kind === 'retry' && retryOccurred) return 'dag-edge retry-edge';
    if (fromStatus === 'done' && (toStatus === 'done' || toStatus === 'waiting' || toStatus === 'skipped')) return 'dag-edge done-edge';
    return 'dag-edge';
  }

  function markerFor(cls) {
    if (cls.includes('active-edge')) return 'url(#arrow-blue)';
    if (cls.includes('done-edge')) return 'url(#arrow-green)';
    if (cls.includes('fail-edge')) return 'url(#arrow-red)';
    if (cls.includes('retry-edge')) return 'url(#arrow-amber)';
    return 'url(#arrow-gray)';
  }

  const edges = [];
  const col1WithTrigger = nodes.slice(0, 1 + col1Stages.length);
  for (let i = 0; i < col1WithTrigger.length - 1; i++) {
    const a = col1WithTrigger[i];
    const b = col1WithTrigger[i + 1];
    const cx = a.x + a.w / 2;
    edges.push({ d: `M ${cx} ${a.y + a.h} L ${cx} ${b.y - 2}`, cls: edgeCls(a.status, b.status) });
  }

  if (hasLoopStructure) {
    if (col1WithTrigger.length && bottomNodes.length) {
      const lastC1 = col1WithTrigger[col1WithTrigger.length - 1];
      const firstB = bottomNodes[0];
      edges.push({
        d: `M 228 ${lastC1.y + lastC1.h} L 228 ${firstB.y - 2}`,
        cls: edgeCls(lastC1.status, firstB.status),
      });
    }
    for (let i = 0; i < bottomNodes.length - 1; i++) {
      const a = bottomNodes[i];
      const b = bottomNodes[i + 1];
      const cx = a.x + a.w / 2;
      edges.push({ d: `M ${cx} ${a.y + a.h} L ${cx} ${b.y - 2}`, cls: edgeCls(a.status, b.status) });
    }

    if (bottomNodes.length && col2Nodes.length) {
      const firstB = bottomNodes[0];
      const lastB = bottomNodes[bottomNodes.length - 1];
      const vNode = col2Nodes[0];
      if (bottomNodes.length === 1) {
        edges.push({
          d: `M 426 ${firstB.y} L 426 ${vNode.y + vNode.h + 2}`,
          cls: edgeCls(lastB.status, vNode.status),
        });
      } else {
        edges.push({
          d: `M ${lastB.x + lastB.w} ${lastB.y + lastB.h / 2} L 460 ${lastB.y + lastB.h / 2} L 460 ${vNode.y + vNode.h + 24} L 426 ${vNode.y + vNode.h + 24} L 426 ${vNode.y + vNode.h + 2}`,
          cls: edgeCls(lastB.status, vNode.status),
        });
      }
      edges.push({
        d: `M ${vNode.x} ${vNode.y + 48} L 344 ${vNode.y + 48} L 344 ${firstB.y - 2}`,
        cls: edgeCls(vNode.status, firstB.status === 'retrying' ? 'retrying' : 'pending', 'retry'),
        pill: { x: 344, y: 162, w: 104, text: '失败且重试 < 3 次' },
      });
    }

    if (col2Nodes.length >= 2) {
      const vNode = col2Nodes[0];
      const nextC2 = col2Nodes[1];
      const c2Center = nextC2.x + nextC2.w / 2;
      edges.push({
        d: `M ${c2Center} ${vNode.y + vNode.h} L ${c2Center} ${nextC2.y - 2}`,
        cls: edgeCls(vNode.status, nextC2.status),
        pill: { x: c2Center, y: 162, w: 66, text: '全部通过' },
      });
      for (let i = 1; i < col2Nodes.length - 1; i++) {
        const a = col2Nodes[i];
        const b = col2Nodes[i + 1];
        const cx = a.x + a.w / 2;
        edges.push({
          d: `M ${cx} ${a.y + a.h} L ${cx} ${b.y - 2}`,
          cls: edgeCls(a.status, b.status),
        });
      }
    }

    if (col2Nodes.length >= 1 && handoffNode) {
      const vNode = col2Nodes[0];
      const hx = handoffNode.x + handoffNode.w / 2;
      edges.push({
        d: `M ${vNode.x + vNode.w - 36} ${vNode.y + vNode.h} L ${vNode.x + vNode.w - 36} 132 L ${hx} 132 L ${hx} ${handoffNode.y - 2}`,
        cls: edgeCls(vNode.status, handoffStatus, 'fail'),
        pill: { x: hx, y: 172, w: 112, text: '达到最大重试次数' },
      });
    }
  } else if (col1WithTrigger.length && col2Nodes.length) {
    const lastC1 = col1WithTrigger[col1WithTrigger.length - 1];
    const firstC2 = col2Nodes[0];
    const midX = col1X + col1W + 46;
    edges.push({
      d: `M ${lastC1.x + lastC1.w} ${lastC1.y + lastC1.h / 2} L ${midX} ${lastC1.y + lastC1.h / 2} L ${midX} ${firstC2.y + firstC2.h / 2} L ${firstC2.x - 2} ${firstC2.y + firstC2.h / 2}`,
      cls: edgeCls(lastC1.status, firstC2.status),
    });
    for (let i = 0; i < col2Nodes.length - 1; i++) {
      const a = col2Nodes[i];
      const b = col2Nodes[i + 1];
      const cx = a.x + a.w / 2;
      edges.push({
        d: `M ${cx} ${a.y + a.h} L ${cx} ${b.y - 2}`,
        cls: edgeCls(a.status, b.status),
      });
    }
  }

  const isEmptyAuto = stages.length === 0;
  const placeholderCard = isEmptyAuto ? {
    x: col1X, y: 20 + col1H + col1Gap, w: col1W, h: col1H,
    title: isTemplateMode ? '动态流程节点（按任务生成）' : '等待 AI 按对话生成流程',
    lines: isTemplateMode
      ? ['发起对话后由 AI 自动拆解步骤', '并实时写入当前任务流程图']
      : ['AI 分析任务后将自动写入步骤', '也可点击下方 + 手动添加节点'],
  } : null;

  const edgesSvg = (placeholderCard
    ? `<path d="M ${col1X + col1W / 2} ${20 + col1H} L ${col1X + col1W / 2} ${placeholderCard.y - 2}" class="dag-edge" marker-end="url(#arrow-gray)" />`
    : '') + edges.map(e => {
    const pillSvg = e.pill
      ? `<g>
           <rect x="${e.pill.x - e.pill.w / 2}" y="${e.pill.y - 11}" width="${e.pill.w}" height="22" rx="4" fill="#ffffff" stroke="#d0d7de" />
           <text x="${e.pill.x}" y="${e.pill.y + 4}" text-anchor="middle" font-size="10.5" fill="#59636e" font-weight="500">${escapeHtml(e.pill.text)}</text>
         </g>`
      : '';
    return `<path d="${e.d}" class="${e.cls}" marker-end="${markerFor(e.cls)}" />${pillSvg}`;
  }).join('');

  const nodesSvg = nodes.map(n => {
    const pal = DAG_PALETTE[n.status] || DAG_PALETTE.pending;
    const isWaitingChoice = !isTemplateMode && opts.runStatus === 'waiting_input' && n.status === 'waiting';
    const stText = n.key === 'trigger'
      ? (isTemplateMode ? '起点' : '已触发')
      : (isTemplateMode && n.isStage
          ? (n.enabled === false ? '已禁用' : (n.triggerMode === 'manual' ? '手动触发' : '已启用'))
          : (n.enabled === false
              ? '已禁用'
              : (isWaitingChoice
                  ? '待你选择'
                  : (n.triggerMode === 'manual' && n.status === 'waiting'
                      ? '待手动执行'
                      : (STAGE_STATUS_TEXT[n.status] || n.status)))));
    const isSelected = selectedStageKey === n.key && drawerMode === 'detail' && drawerScope === scope;
    const isTail = n.key === tailStageKey;
    const pillW = stText.length >= 5 ? 76 : (stText.length >= 4 ? 70 : 56);
    const pillX = n.x + n.w - pillW - 10;
    const pillY = n.y + 10;
    const borderStroke = isSelected ? '#0969da' : (n.isCustom && n.status === 'pending' ? '#6366f1' : pal.stroke);
    const strokeDash = n.enabled === false ? 'stroke-dasharray="4 3"' : '';
    const groupOpacity = n.enabled === false ? 'opacity="0.6"' : '';

    let iconSvg = '';
    if (n.status === 'running') {
      iconSvg = `<circle cx="${pillX + 10}" cy="${pillY + 9}" r="4.5" fill="none" stroke="#0969da" stroke-width="1.6" stroke-dasharray="16 8" class="dag-spinner" />`;
    }

    const showQuickRun = !isTemplateMode && n.isStage && n.enabled !== false && n.triggerMode === 'manual' && n.status !== 'running' && n.status !== 'retrying';
    const runBtnW = 62;
    const runBtnH = 18;
    const runBtnX = n.x + n.w - runBtnW - 10;
    const runBtnY = n.y + n.h - runBtnH - 6;
    const runBtnLabel = (n.status === 'done' || n.status === 'failed') ? '↻ 重跑' : '▶ 执行';
    const runBtnSvg = showQuickRun
      ? `<g class="dag-run-btn ${n.status === 'waiting' ? 'is-waiting' : ''}" onclick="event.stopPropagation(); confirmAndExecuteManualNode('${escapeHtml(n.key)}')">
           <title>手动点击执行「${escapeHtml(n.title)}」</title>
           <rect x="${runBtnX}" y="${runBtnY}" width="${runBtnW}" height="${runBtnH}" rx="4" />
           <text x="${runBtnX + runBtnW / 2}" y="${runBtnY + 12.5}" text-anchor="middle" font-size="10" font-weight="600">${runBtnLabel}</text>
         </g>`
      : '';
    const line2Text = showQuickRun ? String(n.lines[1] || '').slice(0, 15) : (n.lines[1] || '');

    const addBtnCx = n.x + n.w / 2;
    const addBtnCy = n.y + n.h + 2;
    const afterTarget = n.key === 'trigger' ? '__start__' : n.key;
    const addBtnSvg = n.canAddAfter
      ? `<rect x="${n.x}" y="${n.y + n.h - 2}" width="${n.w}" height="20" fill="transparent" />
         <g class="dag-add-btn" onclick="event.stopPropagation(); openAddNodeDrawer('${escapeHtml(afterTarget)}', '${scope}')">
           <title>在「${escapeHtml(n.title)}」后新增节点</title>
           <circle cx="${addBtnCx}" cy="${addBtnCy}" r="11" fill="#ffffff" stroke="#0969da" stroke-width="1.6" />
           <path d="M ${addBtnCx - 4.5} ${addBtnCy} L ${addBtnCx + 4.5} ${addBtnCy} M ${addBtnCx} ${addBtnCy - 4.5} L ${addBtnCx} ${addBtnCy + 4.5}" stroke="#0969da" stroke-width="1.8" stroke-linecap="round" />
         </g>`
      : '';

    return `
      <g class="dag-node ${isSelected ? 'selected' : ''} ${isTail ? 'tail-node' : ''}" ${groupOpacity} onclick="selectStage('${escapeHtml(n.key)}', '${scope}')">
        <rect class="dag-card" x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="6"
              fill="${pal.fill}" stroke="${borderStroke}" stroke-width="${isSelected ? 2.2 : 1.3}" ${strokeDash} />
        <rect x="${pillX}" y="${pillY}" width="${pillW}" height="18" rx="9" fill="${pal.pillBg}" />
        ${iconSvg}
        <text x="${n.status === 'running' ? pillX + pillW / 2 + 5 : pillX + pillW / 2}" y="${pillY + 12.5}"
              text-anchor="middle" font-size="10" font-weight="600" fill="${pal.pillText}">${escapeHtml(stText)}</text>
        <text x="${n.x + 12}" y="${n.y + 23}" font-size="12.5" font-weight="700" fill="#1f2328">${escapeHtml(n.title)}</text>
        <text x="${n.x + 12}" y="${n.y + 44}" font-size="11" fill="#59636e">${escapeHtml(n.lines[0] || '')}</text>
        <text x="${n.x + 12}" y="${n.y + 62}" font-size="11" fill="#59636e">${escapeHtml(line2Text)}</text>
        ${runBtnSvg}
        ${addBtnSvg}
      </g>
    `;
  }).join('') + (placeholderCard ? `
    <g class="dag-node" onclick="${opts.canAddAfter !== false ? `openAddNodeDrawer('__start__', '${scope}')` : ''}">
      <rect class="dag-card" x="${placeholderCard.x}" y="${placeholderCard.y}" width="${placeholderCard.w}" height="${placeholderCard.h}" rx="6"
            fill="#f8fafc" stroke="#94a3b8" stroke-width="1.3" stroke-dasharray="5 4" />
      <text x="${placeholderCard.x + 12}" y="${placeholderCard.y + 24}" font-size="12" font-weight="700" fill="#475569">${escapeHtml(placeholderCard.title)}</text>
      <text x="${placeholderCard.x + 12}" y="${placeholderCard.y + 46}" font-size="11" fill="#64748b">${escapeHtml(placeholderCard.lines[0])}</text>
      <text x="${placeholderCard.x + 12}" y="${placeholderCard.y + 64}" font-size="11" fill="#64748b">${escapeHtml(placeholderCard.lines[1])}</text>
    </g>
  ` : '');

  const minSvgH = hasLoopStructure ? 640 : 280;
  const maxBottom = Math.max(minSvgH, ...nodes.map(n => n.y + n.h), placeholderCard ? placeholderCard.y + placeholderCard.h : 0);
  const svgHeight = maxBottom + 38;
  const svgWidth = hasLoopStructure ? 1000 : (col2Nodes.length ? 700 : 340);
  const prevScrollLeft = flowEl.scrollLeft;
  const prevScrollTop = flowEl.scrollTop;

  flowEl.innerHTML = `
    <svg class="dag-svg" data-base-w="${svgWidth}" data-base-h="${svgHeight}" viewBox="0 0 ${svgWidth} ${svgHeight}" preserveAspectRatio="xMidYMid meet">
      <defs>
        <marker id="arrow-gray" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
        </marker>
        <marker id="arrow-green" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#4ac26b" />
        </marker>
        <marker id="arrow-blue" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#0969da" />
        </marker>
        <marker id="arrow-amber" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#d4a72c" />
        </marker>
        <marker id="arrow-red" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#cf222e" />
        </marker>
      </defs>
      ${edgesSvg}
      ${nodesSvg}
    </svg>
  `;

  bindPipelineInteractions(flowEl, scope);
  applyPipelineZoom(scope);
  flowEl.scrollLeft = prevScrollLeft;
  flowEl.scrollTop = prevScrollTop;

  const focus = nodes.find(n => n.key === selectedStageKey)
    || nodes.find(n => n.status === 'running' || n.status === 'retrying' || n.status === 'failed' || n.status === 'waiting')
    || nodes.filter(n => n.status === 'done' && n.key !== 'trigger').slice(-1)[0]
    || nodes.find(n => n.isStage)
    || nodes[0];

  if (detailEl) {
    if (focus) {
      const isWaitingChoice = !isTemplateMode && opts.runStatus === 'waiting_input' && focus.status === 'waiting';
      const stLabel = focus.key === 'trigger'
        ? (isTemplateMode ? '起点' : '已触发')
        : (isTemplateMode && focus.isStage
            ? (focus.enabled === false ? '已禁用' : '已启用')
            : (focus.enabled === false ? '已禁用' : (isWaitingChoice ? '待你选择' : (STAGE_STATUS_TEXT[focus.status] || focus.status))));
      detailEl.innerHTML = `<strong>${escapeHtml(focus.title)}</strong>（${escapeHtml(stLabel)}）：${escapeHtml(focus.detail || '暂无详细说明')}`;
    } else {
      detailEl.textContent = '';
    }
  }
}

function renderPipeline(r) {
  const stages = r.stages || [];
  const stageMap = Object.fromEntries(stages.map(s => [s.key, s]));
  const enabledStages = stages.filter(s => s.enabled !== false);
  const doneCount = enabledStages.filter(s => s.status === 'done').length;
  document.getElementById('wbProgressCount').textContent = (r.template_id === 'builtin_auto' && stages.length === 0)
    ? '待 AI 按对话自动生成流程'
    : `已完成 ${doneCount} / ${enabledStages.length} 步`;

  const rawBranchOpt = r.deliver_result?.branch_name || r.options?.commit_branch || defaultCommitBranch || currentRepoBranch || '';
  const branchLine = !isGitRepo
    ? '直接工作区执行'
    : (rawBranchOpt === '__new__'
        ? `新建分支: fix/${(r.bug?.issue_key || 'manual').slice(0, 14)}`
        : `提交分支: ${rawBranchOpt || '当前分支'}`.slice(0, 28));
  const handoffStatus = (r.status === 'handoff' || r.status === 'failed')
    ? 'failed'
    : (r.status === 'completed' ? 'skipped' : 'pending');
  const retryOccurred = Boolean(r.retry_count > 0 || stageMap.patch?.status === 'retrying');
  const jiraEntryLine = currentJiraProjectKey
    ? `Jira (${currentJiraProjectKey})`
    : 'Jira 单据拉取';

  renderPipelineSvg(
    document.getElementById('pipelineFlow'),
    document.getElementById('stageDetailBar'),
    stages,
    {
      scope: 'run',
      runStatus: r.status,
      useBugfixAlias: !r.template_id || r.template_id === 'builtin_bugfix',
      branchLine,
      triggerTitle: '任务触发',
      triggerLines: [jiraEntryLine, '手动输入 + 截图'],
      triggerDetail: r.bug?.source === 'jira' ? `来自 Jira 单号 ${r.bug.issue_key || ''}` : '来自手动描述与截图录入',
      handoffStatus,
      retryOccurred,
      handoffDetail: r.error || (handoffStatus === 'failed' ? '已达最大重试次数或异常中断，需人工介入' : '校验通过无需人工介入'),
      canAddAfter: true,
    },
  );
}

function selectStage(key, scope = 'run') {
  selectedStageKey = key;
  drawerScope = scope;
  drawerMode = 'detail';
  drawerDirty = false;
  drawerOpen = true;
  if (scope === 'template') {
    renderTemplateStudio();
    renderNodeDrawer();
  } else if (currentRun) {
    renderPipeline(currentRun);
    renderNodeDrawer();
  }
}
