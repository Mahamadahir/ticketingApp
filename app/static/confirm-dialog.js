/* The confirmation dialog for choices that cannot be undone (#471, docs/ui.md "Modal").
   A form carries data-confirm-title, data-confirm-text and data-confirm-button; this opens
   the page's dialog.mb-dialog#cd-dialog (_confirm_dialog.html) instead of the browser's
   confirm(). Without scripts the form posts as it always did and the same warning shows
   beside the button (a noscript note). One listener on the document, so a form swapped in
   by htmx works too. */
(function () {
  if (window.confirmDialogReady) { return; }
  window.confirmDialogReady = true;

  var opener = null;

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.hasAttribute || !form.hasAttribute("data-confirm-text")) { return; }
    if (form.getAttribute("data-confirmed") === "1") { return; }
    var dialog = document.getElementById("cd-dialog");
    if (!dialog || typeof dialog.showModal !== "function") { return; }
    event.preventDefault();
    opener = event.submitter || form.querySelector("button[type=submit]");
    dialog.querySelector("#cd-dialog-title").textContent = form.getAttribute("data-confirm-title") || "";
    dialog.querySelector("#cd-dialog-text").textContent = form.getAttribute("data-confirm-text");
    dialog.querySelector("#cd-dialog-confirm").textContent = form.getAttribute("data-confirm-button") || "Confirm";
    dialog._form = form;
    dialog.showModal();
    dialog.querySelector("#cd-dialog-cancel").focus();
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("#cd-dialog button") : null;
    if (!button) { return; }
    var dialog = document.getElementById("cd-dialog");
    if (button.id === "cd-dialog-confirm" && dialog._form) {
      var form = dialog._form;
      dialog._form = null;
      form.setAttribute("data-confirmed", "1");
      dialog.close();
      form.submit();
    } else if (button.id === "cd-dialog-cancel") {
      dialog.close();
    }
  });

  // Escape and Cancel both land here: focus goes back to the button that opened the dialog.
  document.addEventListener("close", function (event) {
    if (event.target.id !== "cd-dialog") { return; }
    event.target._form = null;
    if (opener && document.contains(opener)) { opener.focus(); }
  }, true);
})();
