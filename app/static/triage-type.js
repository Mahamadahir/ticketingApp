/* The triage form's Type select shows and hides what only a service request has (#372): the kind of request, its
   questions and sub-requests, and the Required by and Due boxes. Elements marked data-sr-only are hidden, and their
   fields disabled so a hidden box is never sent, unless the Type is Service request. The server draws the same state on
   the first render and in every htmx redraw (the `sr` flag of the partials); this only makes the switch immediate. */
(function () {
  if (window.triageTypeBound) { syncAll(); return; }
  window.triageTypeBound = true;
  function sync(form) {
    var select = form.querySelector('select[name="ticket_type"]');
    if (!select) return;
    syncMajor(form);
    var isRequest = select.value === 'service_request';
    form.querySelectorAll('[data-sr-only]').forEach(function (box) {
      box.hidden = !isRequest;
      box.querySelectorAll('input, select, textarea').forEach(function (field) {
        field.disabled = !isRequest;
      });
    });
  }
  /* A major incident is always P1 (#420): Impact and Urgency are hidden and not sent, and a note says why. */
  function syncMajor(form) {
    var select = form.querySelector('select[name="ticket_type"]');
    if (!select) return;
    var major = select.value === 'major_incident';
    form.querySelectorAll('[data-not-major]').forEach(function (box) {
      box.hidden = major;
      box.querySelectorAll('input, select, textarea').forEach(function (field) { field.disabled = major; });
    });
    form.querySelectorAll('[data-major-only]').forEach(function (box) { box.hidden = !major; });
  }
  function syncAll() {
    document.querySelectorAll('#triage-form').forEach(sync);
  }
  document.addEventListener('change', function (event) {
    var target = event.target;
    if (target && target.matches && target.matches('#triage-form select[name="ticket_type"]')) sync(target.form);
  });
  document.addEventListener('htmx:afterSettle', syncAll);
  syncAll();
})();
