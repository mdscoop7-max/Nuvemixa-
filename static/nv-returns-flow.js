/* Retourbeheer: bevestigingsvenster bij gevoelige handelingen en dubbel verzenden voorkomen. */
(function () {
  document.addEventListener('submit', function (ev) {
    var form = ev.target;
    if (!form.closest || !form.closest('.rf-layout')) return;
    var btn = ev.submitter || form.querySelector('[data-confirm]');
    var question = btn && btn.getAttribute('data-confirm');
    if (question && !window.confirm(question)) { ev.preventDefault(); return; }
    if (form.dataset.sent) { ev.preventDefault(); return; }
    form.dataset.sent = '1';
    setTimeout(function () { form.querySelectorAll('button[type=submit]').forEach(function (b) { b.disabled = true; }); }, 0);
  }, true);
})();
