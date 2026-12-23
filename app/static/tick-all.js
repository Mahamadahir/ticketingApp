/* Tick all (#520): the box in the queue table's header ticks or clears every row's box on the page shown.
   It shows as indeterminate when only some are ticked, and follows a row ticked by hand. One listener
   on the document, so it keeps working after htmx swaps the results. Only the rows of the same form,
   never other pages. Without script the header box does nothing and the rows are ticked one by one. */
(function () {
  if (window.tickAllReady) { return; }
  window.tickAllReady = true;

  var ROWS = "input[type=checkbox][name=number]";

  function sync(master) {
    var form = master.form || master.closest("form");
    if (!form) { return; }
    var rows = form.querySelectorAll(ROWS);
    var ticked = 0;
    for (var i = 0; i < rows.length; i++) { if (rows[i].checked) { ticked++; } }
    master.checked = rows.length > 0 && ticked === rows.length;
    master.indeterminate = ticked > 0 && ticked < rows.length;
  }

  function syncAll() {
    var masters = document.querySelectorAll("input[data-tick-all]");
    for (var i = 0; i < masters.length; i++) { sync(masters[i]); }
  }

  document.addEventListener("change", function (event) {
    var box = event.target;
    if (!box || !box.matches) { return; }
    if (box.matches("input[data-tick-all]")) {
      var form = box.form || box.closest("form");
      if (!form) { return; }
      var rows = form.querySelectorAll(ROWS);
      for (var i = 0; i < rows.length; i++) { rows[i].checked = box.checked; }
      box.indeterminate = false;
    } else if (box.matches(ROWS)) {
      var owner = box.form || box.closest("form");
      var master = owner ? owner.querySelector("input[data-tick-all]") : null;
      if (master) { sync(master); }
    }
  });

  document.addEventListener("htmx:afterSwap", syncAll);
  document.addEventListener("htmx:historyRestore", syncAll);
  window.addEventListener("pageshow", syncAll);
})();
