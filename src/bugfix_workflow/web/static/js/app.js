document.getElementById('fileInput').addEventListener('change', e => addFiles(e.target.files));
const dz = document.getElementById('dropzone');
dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('dragover'); });
dz.addEventListener('dragleave', () => dz.classList.remove('dragover'));
dz.addEventListener('drop', e => { e.preventDefault(); dz.classList.remove('dragover'); addFiles(e.dataTransfer.files); });
document.addEventListener('paste', e => {
  const items = (e.clipboardData || {}).items || [];
  const imgs = [];
  for (const it of items) {
    if (it.type && it.type.startsWith('image/')) imgs.push(it.getAsFile());
  }
  if (imgs.length) addFiles(imgs);
});


window.addEventListener('resize', () => {
  if (pipelineZoomState.template === null) applyPipelineZoom('template');
  if (pipelineZoomState.run === null) applyPipelineZoom('run');
});


document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    if (document.getElementById('appConfirmModal')?.classList.contains('open')) resolveConfirmDialog(false);
    else if (document.getElementById('impactCheckModal')?.classList.contains('open')) closeImpactCheckModal();
    else if (document.getElementById('imgLightbox').classList.contains('open')) closeImageLightbox();
    else if (document.getElementById('createTemplateModal').classList.contains('open')) closeCreateTemplateModal();
    else if (drawerOpen) closeNodeDrawer();
  }
});


async function refreshWorkbenchData() {
  await Promise.allSettled([
    loadSettings(),
    loadBranches(),
    loadWorkflowTemplates(false),
    loadRuns(),
  ]);
}

window.addEventListener('agy-mcp-ready', async (ev) => {
  const ctx = ev && ev.detail && ev.detail.projectContext;
  const nextPid = (ctx && ctx.projectId) || '';
  const nextRepo = (ctx && ctx.repoPath) || '';
  const hasLoadedProject = Boolean(targetProjectId || targetRepoPath);
  const changed = hasLoadedProject && Boolean((nextPid && nextPid !== targetProjectId) || (nextRepo && nextRepo !== targetRepoPath));
  if (changed) {
    clearActiveRunSelection();
    await refreshWorkbenchData();
  } else {
    renderTargetProjectNote();
    syncActionLabels();
    if (currentRun) renderGuidanceBanner(currentRun);
    const pendingRunId = ev && ev.detail && ev.detail.pendingRunId;
    if (pendingRunId && !currentRunId) {
      selectRun(pendingRunId);
    }
  }
});

window.addEventListener('focus', async () => {
  if (!window.__AGY_MCP_APP__ || !window.__AGY_MCP_APP__.refreshProjectContext) return;
  if (activeViewMode === 'global') return;
  try {
    const ctx = await window.__AGY_MCP_APP__.refreshProjectContext();
    const nextPid = (ctx && ctx.projectId) || '';
    const nextRepo = (ctx && ctx.repoPath) || '';
    if ((nextPid && nextPid !== targetProjectId) || (nextRepo && nextRepo !== targetRepoPath)) {
      clearActiveRunSelection();
      await refreshWorkbenchData();
    } else if (templateStudioOpen && !drawerDirty) {
      await syncTemplateStudioIfUpdated(false);
    }
  } catch (_e) {}
});


function setBootSplashStatus(text) {
  const el = document.getElementById('bootSplashStatus');
  if (el) el.textContent = text;
}

function dismissBootSplash() {
  const splash = document.getElementById('appBootSplash');
  if (!splash || splash.dataset.dismissed === '1') return;
  splash.dataset.dismissed = '1';
  splash.classList.add('is-hidden');
  setTimeout(() => {
    if (splash.parentNode) splash.style.display = 'none';
  }, 300);
}

function notifyHostAppReady() {
  appBootReady = true;
  if (window.top && window.top !== window) {
    try {
      window.top.postMessage({ type: 'ha-bugfix:app-ready' }, '*');
    } catch (_e) {}
  }
}

window.addEventListener('message', (ev) => {
  if (ev && ev.data && ev.data.type === 'ha-bugfix:ping-ready' && appBootReady) {
    try {
      const target = ev.source || (window.top !== window ? window.top : null);
      if (target) target.postMessage({ type: 'ha-bugfix:app-ready' }, '*');
    } catch (_e) {}
  }
});

setExecutionMode('web');
(async function initWorkbench() {
  const splashSafetyTimer = setTimeout(() => {
    dismissBootSplash();
    notifyHostAppReady();
  }, 10000);
  try {
    setBootSplashStatus('正在同步工作区、分支、模板与任务...');
    await refreshWorkbenchData();
    const restoreRunId =
      currentRunId ||
      (window.__AGY_MCP_APP__ && window.__AGY_MCP_APP__.getPendingRunId && window.__AGY_MCP_APP__.getPendingRunId()) ||
      '';
    if (restoreRunId) {
      if (!currentRun || currentRun.run_id !== restoreRunId) {
        await selectRun(restoreRunId);
      } else {
        syncActiveRunItem(restoreRunId);
      }
      if (
        window.__AGY_MCP_APP__ &&
        typeof window.__AGY_MCP_APP__.getPendingRunId === 'function' &&
        window.__AGY_MCP_APP__.getPendingRunId() === restoreRunId &&
        typeof window.__AGY_MCP_APP__.ackPendingRun === 'function'
      ) {
        window.__AGY_MCP_APP__.ackPendingRun(restoreRunId);
      }
    }
  } catch (_err) {
    // Keep workbench usable even if an initial fetch fails.
  } finally {
    clearTimeout(splashSafetyTimer);
    dismissBootSplash();
    notifyHostAppReady();
  }
})();
setInterval(refreshAutoClaimStatus, 5000);
