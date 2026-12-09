/* The shared attach control (_attach_control.html, #506): every chosen file is a row with an editable name (the extension stays
   fixed beside it), its size and a Remove button. More files chosen later are added to the list. The input's `files` is rebuilt
   with DataTransfer so exactly the rows shown are submitted, and a `file_names` field per row (same order) carries the names.
   Delegated on the document, no ids, so any number of controls on a page, and one in a card swapped in by htmx, all work.
   Without this script (or without DataTransfer) the native input works as before. */
(function () {
  if (window.attachControlReady || typeof DataTransfer === "undefined") return;
  window.attachControlReady = true;
  var busy = false; // true while this script dispatches its own change event, which it must not answer

  function sizeText(bytes) { return bytes >= 1024 ? (bytes / 1024).toFixed(1) + " KB" : bytes + " bytes"; }
  function parts(name) { var dot = name.lastIndexOf("."); return dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, ""]; }
  function rowsOf(box) { return Array.prototype.slice.call(box.querySelectorAll("[data-attach-row]")); }
  function clearAll(root) { // rows restored from the history cache have lost their File objects and the input is empty again
    Array.prototype.forEach.call(root.querySelectorAll("[data-attach]"), function (box) {
      rowsOf(box).forEach(function (row) { row.remove(); });
      box.querySelector("[data-attach-list]").hidden = true;
      var status = box.querySelector("[data-attach-status]");
      if (status) status.textContent = "";
    });
  }
  function same(a, b) { return a.name === b.name && a.size === b.size && a.lastModified === b.lastModified; }

  // Rebuilds the input's files from the rows, in order, and shows the list only when it has rows.
  function sync(box) {
    var input = box.querySelector("[data-attach-input]"), transfer = new DataTransfer(), rows = rowsOf(box);
    rows.forEach(function (row) { transfer.items.add(row._file); });
    input.files = transfer.files;
    box.querySelector("[data-attach-list]").hidden = !rows.length;
    var status = box.querySelector("[data-attach-status]");
    if (status) status.textContent = rows.length ? rows.length + (rows.length === 1 ? " file chosen" : " files chosen") : "No files chosen";
  }

  function fullName(row) {
    var stem = row.querySelector("[data-attach-stem]").value.trim();
    return stem ? stem + row._ext : row._file.name; // an emptied name goes back to the file's own
  }

  function addRow(box, file) {
    var split = parts(file.name), row = document.createElement("li"), field = document.createElement("input"),
        ext = document.createElement("span"), size = document.createElement("span"), remove = document.createElement("button"),
        hidden = document.createElement("input"), label = document.createElement("span"), template = box.querySelector("[data-attach-icon]");
    row.className = "tp-attach-row"; row.setAttribute("data-attach-row", ""); row._file = file; row._ext = split[1];
    label.className = "tp-attach-field";
    field.type = "text"; field.value = split[0]; field.className = "tp-attach-stem"; field.setAttribute("data-attach-stem", "");
    field.setAttribute("aria-label", "Name of " + file.name); field.autocomplete = "off"; field.maxLength = 200;
    ext.className = "tp-attach-ext"; ext.textContent = split[1]; ext.setAttribute("aria-hidden", "true");
    label.appendChild(field); label.appendChild(ext);
    size.className = "tp-attach-size"; size.textContent = sizeText(file.size);
    remove.type = "button"; remove.className = "icon-btn tp-attach-remove"; remove.setAttribute("data-attach-remove", "");
    remove.setAttribute("aria-label", "Remove " + file.name); remove.title = "Remove " + file.name;
    if (template) remove.innerHTML = template.innerHTML;
    hidden.type = "hidden"; hidden.name = "file_names"; hidden.value = file.name; hidden.setAttribute("data-attach-name", "");
    row.appendChild(label); row.appendChild(size); row.appendChild(remove); row.appendChild(hidden);
    box.querySelector("[data-attach-list]").appendChild(row);
  }

  function announce(box) {
    var input = box.querySelector("[data-attach-input]");
    busy = true; // lets what listens to the input (the New request form's had_files flag) see the list after a removal
    try { input.dispatchEvent(new Event("change", { bubbles: true })); } finally { busy = false; }
  }

  document.addEventListener("change", function (event) {
    var input = event.target;
    if (busy || !input.matches || !input.matches("[data-attach-input]")) return;
    var box = input.closest("[data-attach]"), have = rowsOf(box).map(function (row) { return row._file; });
    Array.prototype.forEach.call(input.files, function (file) { // the same file chosen twice appears once
      if (!have.some(function (known) { return same(known, file); })) { have.push(file); addRow(box, file); }
    });
    sync(box);
  });

  document.addEventListener("input", function (event) {
    var field = event.target;
    if (!field.matches || !field.matches("[data-attach-stem]")) return;
    var row = field.closest("[data-attach-row]");
    row.querySelector("[data-attach-name]").value = fullName(row);
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("[data-attach-remove]");
    if (!button) return;
    var row = button.closest("[data-attach-row]"), box = row.closest("[data-attach]"), rows = rowsOf(box), at = rows.indexOf(row);
    var next = rows[at + 1] || rows[at - 1];
    row.remove();
    sync(box);
    announce(box);
    // Focus goes to the next row (else the one before), and back to the file input, which is the button's own control, when none is left.
    (next ? next.querySelector("[data-attach-stem]") : box.querySelector("[data-attach-input]")).focus();
  });

  document.addEventListener("reset", function (event) { clearAll(event.target); }); // a form reset clears the input; the rows follow
  document.addEventListener("htmx:historyRestore", function () { clearAll(document); });
  window.addEventListener("pageshow", function (event) { if (event.persisted) clearAll(document); });
})();
