function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}


function closeNodeDrawer() {
  drawerOpen = false;
  drawerDirty = false;
  document.getElementById('drawerBackdrop').classList.remove('open');
  document.getElementById('nodeDrawer').classList.remove('open');
}

let lightboxLoadSeq = 0;

function openImageLightbox(url, preferredSrc = '') {
  if (!url && !preferredSrc) return;
  const img = document.getElementById('lightboxImg');
  const box = document.getElementById('imgLightbox');
  if (!img || !box) return;

  const seq = ++lightboxLoadSeq;
  box.classList.add('open');

  if (typeof preferredSrc === 'string' && (preferredSrc.startsWith('blob:') || preferredSrc.startsWith('data:'))) {
    img.src = preferredSrc;
    return;
  }

  if (typeof url === 'string' && url.startsWith('/api/') && window.__HA_BUGFIX_MCP_BRIDGE__) {
    img.removeAttribute('src');
    const resolver =
      window.__AGY_MCP_APP__ && typeof window.__AGY_MCP_APP__.resolveImageUrl === 'function'
        ? window.__AGY_MCP_APP__.resolveImageUrl(url)
        : fetch(url)
            .then(r => (r.ok ? r.blob() : null))
            .then(b => (b ? URL.createObjectURL(b) : ''));
    Promise.resolve(resolver)
      .then(resolved => {
        if (seq === lightboxLoadSeq && box.classList.contains('open') && resolved) {
          img.src = resolved;
        }
      })
      .catch(() => {});
    return;
  }

  img.src = url || preferredSrc;
}

function openImageLightboxFromCard(cardEl) {
  const apiUrl = (cardEl && cardEl.dataset && cardEl.dataset.lightboxUrl) || '';
  const thumbImg = cardEl && cardEl.querySelector ? cardEl.querySelector('img') : null;
  const thumbSrc = thumbImg ? (thumbImg.getAttribute('src') || '') : '';
  const readySrc = (thumbSrc.startsWith('blob:') || thumbSrc.startsWith('data:')) ? thumbSrc : '';
  openImageLightbox(apiUrl || thumbSrc, readySrc);
}

function closeImageLightbox() {
  lightboxLoadSeq += 1;
  const box = document.getElementById('imgLightbox');
  if (box) box.classList.remove('open');
  const img = document.getElementById('lightboxImg');
  if (img) img.removeAttribute('src');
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
