/* The shared people picker (#497; the macro is templates/_people_picker.html, the search is GET /people/search). Any number of
   pickers on a page: each is a [data-pp] box holding a text field [data-pp-q], an optional hidden object id [data-pp-oid], a note
   [data-pp-chosen] and a results list [data-pp-results]. Nothing is found by a fixed id. htmx fetches the results as the person
   types (the field has hx-get and hx-params="none"; the typed text is added to the path below); a result button (.mb-person) puts
   the chosen address in the text field and the object id in the hidden field. Editing the field again forgets the choice. The
   server resolves the object id again, so nothing here is trusted. Without this script the field is a plain email field. Defined
   once; it listens on the document, so it keeps working after the page swaps <main> or <body>. */
(function () {
  "use strict";
  if (window.peoplePicker) { return; }
  window.peoplePicker = true;

  function box(element) { return element && element.closest ? element.closest("[data-pp]") : null; }
  function part(root, name) { return root.querySelector("[data-pp-" + name + "]"); }
  function isField(element) { return !!element && !!element.hasAttribute && element.hasAttribute("data-pp-q"); }

  function forget(root) {
    var oid = part(root, "oid");
    if (oid) { oid.value = ""; }
    var chosen = part(root, "chosen");
    chosen.hidden = true;
    chosen.textContent = "";
    root.removeAttribute("data-pp-picked");
  }

  // The typed text rides on the request path (the field's own name belongs to the form it is in, not to the search).
  document.addEventListener("htmx:configRequest", function (event) {
    var field = event.detail && event.detail.elt;
    if (!isField(field)) { return; }
    event.detail.path += (event.detail.path.indexOf("?") === -1 ? "?" : "&") + "q=" + encodeURIComponent(field.value);
  });

  // An answer that arrives after a choice (inside the 300 ms delay) must not bring the list back.
  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail && event.detail.target;
    var root = target && target.hasAttribute && target.hasAttribute("data-pp-results") ? box(target) : null;
    if (root && root.hasAttribute("data-pp-picked")) { event.detail.shouldSwap = false; }
  });

  document.addEventListener("input", function (event) {
    if (!isField(event.target)) { return; }
    var root = box(event.target);
    if (root) { forget(root); }
  });

  document.addEventListener("click", function (event) {
    var button = event.target && event.target.closest ? event.target.closest("[data-pp-results] .mb-person") : null;
    var root = box(button);
    if (!root) { return; }
    var address = button.getAttribute("data-mail") || button.getAttribute("data-address") || "";
    var field = part(root, "q");
    var oid = part(root, "oid");
    field.value = address;
    if (oid) { oid.value = button.getAttribute("data-oid") || ""; }
    var name = button.getAttribute("data-name") || "";
    var chosen = part(root, "chosen");
    chosen.textContent = "Chosen: " + (name && name !== address ? name + " (" + address + ")" : address);
    chosen.hidden = false;
    root.setAttribute("data-pp-picked", "1");
    part(root, "results").innerHTML = "";
    field.focus();
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || !isField(event.target)) { return; }
    var root = box(event.target);
    if (root) { part(root, "results").innerHTML = ""; }
  });
})();
