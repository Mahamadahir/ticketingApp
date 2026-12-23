/* The triage form's Type select shows and hides what only a service request has (#372): the kind of request, its
   questions and sub-requests, and the Required by and Due boxes. Elements marked data-sr-only are hidden, and their
   fields disabled so a hidden box is never sent, unless the Type is Service request. The other way round, elements marked
   data-has-priority (Impact and Urgency, #423) are shown only for a type with a priority: not a service request (none) and
   not a major incident (always P1). The Triage box's Type pencil form uses the same markers. The server draws the same state on
   the first render and in every htmx redraw (the `sr` flag of the partials); this only makes the switch immediate. */
(function () {
  if (window.triageTypeBound) { syncAll(); return; }
  window.triageTypeBound = true;
  function sync(form) {
    var select = form.querySelector('select[name="ticket_type"]');
    if (!select) return;
    syncMajor(form);
    syncPriority(form, select.value);
    var isRequest = select.value === 'service_request';
    form.querySelectorAll('[data-sr-only]').forEach(function (box) {
      box.hidden = !isRequest;
      box.querySelectorAll('input, select, textarea').forEach(function (field) {
        field.disabled = !isRequest;
      });
    });
  }
  /* A major incident is always P1 (#420) and a service request has no priority (#423): Impact and Urgency are hidden and
     not sent. */
  function syncPriority(form, type) {
    var kind = form.querySelector('input[name="request_type_id"]');  /* the New request form: a chosen kind makes it a service request */
    var none = type === 'major_incident' || type === 'service_request' || !!(kind && kind.value);
    form.querySelectorAll('[data-has-priority]').forEach(function (box) {
      box.hidden = none;
      box.querySelectorAll('input, select, textarea').forEach(function (field) { field.disabled = none; });
    });
  }
  /* A major incident says why: a note. */
  function syncMajor(form) {
    var select = form.querySelector('select[name="ticket_type"]');
    if (!select) return;
    var major = select.value === 'major_incident';
    form.querySelectorAll('[data-major-only]').forEach(function (box) { box.hidden = !major; });
  }
  var FORMS = '#triage-form, form[data-type-form]';
  function syncAll() {
    document.querySelectorAll(FORMS).forEach(sync);
  }
  document.addEventListener('change', function (event) {
    var target = event.target;
    if (target && target.matches && target.matches('select[name="ticket_type"]') && target.form && target.form.matches(FORMS)) sync(target.form);
  });
  document.addEventListener('htmx:afterSettle', syncAll);
  syncAll();
})();
