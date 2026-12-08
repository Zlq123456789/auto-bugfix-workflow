function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}


function closeNodeDrawer() {
  drawerOpen = false;
  drawerDirty = false;
  document.getElementById('drawerBackdrop').classList.remove('open');
  document.getElementById('nodeDrawer').classList.remove('open');
}

function openImageLightbox(url) {
  document.getElementById('lightboxImg').src = url;
  document.getElementById('imgLightbox').classList.add('open');
}

function closeImageLightbox() {
  document.getElementById('imgLightbox').classList.remove('open');
  document.getElementById('lightboxImg').src = '';
}


function resolveConfirmDialog(confirmed) {
  const modal = document.getElementById('appConfirmModal');
  if (modal) modal.classList.remove('open');
  const resolver = confirmDialogResolver;
  confirmDialogResolver = null;
  if (resolver) resolver(Boolean(confirmed));
}

function showConfirmDialog({
  title = '请确认',
  message = '',
  confirmText = '确定',
  cancelText = '取消',
  danger = false,
} = {}) {
  if (confirmDialogResolver) {
    confirmDialogResolver(false);
    confirmDialogResolver = null;
  }
  const modal = document.getElementById('appConfirmModal');
  const titleEl = document.getElementById('confirmModalTitle');
  const msgEl = document.getElementById('confirmModalMessage');
  const cancelBtn = document.getElementById('confirmModalCancelBtn');
  const okBtn = document.getElementById('confirmModalOkBtn');
  if (!modal || !okBtn) return Promise.resolve(false);

  if (titleEl) titleEl.textContent = title;
  if (msgEl) msgEl.textContent = message;
  if (cancelBtn) cancelBtn.textContent = cancelText;
  okBtn.textContent = confirmText;
  okBtn.classList.toggle('btn-danger', Boolean(danger));
  okBtn.classList.toggle('btn-primary', !danger);

  modal.classList.add('open');
  setTimeout(() => okBtn.focus(), 20);

  return new Promise(resolve => {
    confirmDialogResolver = resolve;
  });
}

function showToast(message, type = 'info', durationMs = 3200) {
  const text = String(message || '').trim();
  if (!text) return;
  const host = document.getElementById('appToastHost');
  if (!host) return;
  const el = document.createElement('div');
  el.className = `app-toast is-${type === 'error' || type === 'success' ? type : 'info'}`;
  el.textContent = text;
  const remove = () => {
    if (el.parentNode) el.parentNode.removeChild(el);
  };
  el.addEventListener('click', remove);
  host.appendChild(el);
  setTimeout(remove, durationMs);
}


function copyTextValue(text, msg = '已复制到剪贴板') {
  if (!text) return;
  navigator.clipboard.writeText(text);
  showToast(msg, 'success');
}
