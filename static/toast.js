/* Dark Triad · toast notifications
   Uso: window.toast(msg, type='info', duration=3000)
        type: 'info' | 'success' | 'error' | 'warn'
*/
(function () {
  let container = null;
  function ensure() {
    if (container) return container;
    container = document.createElement('div');
    container.className = 'toast-container';
    document.body.appendChild(container);
    return container;
  }

  window.toast = function (msg, type = 'info', duration = 3000) {
    const c = ensure();
    const el = document.createElement('div');
    el.className = 'toast ' + (type || 'info');
    el.textContent = msg;
    el.addEventListener('click', () => dismiss(el));
    c.appendChild(el);
    if (duration > 0) {
      setTimeout(() => dismiss(el), duration);
    }
    return el;
  };

  function dismiss(el) {
    if (!el || !el.parentNode) return;
    el.classList.add('fade-out');
    setTimeout(() => { el.remove(); }, 250);
  }
})();
