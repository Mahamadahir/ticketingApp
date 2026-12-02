/* The agent's Set up mailbox change card (#364, #397): one block for each change. This script does the things a page cannot: the people
   pickers (a result button stores the object id and name; the server fetches the person again), Add another and Remove, and Back on the
   check block. Nothing here decides anything: the server checks every row and asks for the confirmation itself (the check block's
   Confirm). Without this script the first block still posts; choosing a person needs the search, which needs scripts. */
(function () {
  "use strict";
  var form = document.getElementById("mb-form");
  var body = document.getElementById("mb-rows");
  if (!form || !body) { return; }
  var prototype = document.getElementById("mb-row-template");
  var addButton = document.getElementById("mb-add");
  var maxRows = parseInt(body.getAttribute("data-max"), 10) || 10;

  function rows() { return body.querySelectorAll("[data-row]"); }

  function parts(box) {
    return {
      oid: box.querySelector(".mb-oid"), name: box.querySelector(".mb-name"), chosen: box.querySelector(".mb-chosen"),
      chosenName: box.querySelector(".mb-chosen-name"), search: box.querySelector(".mb-search"),
      results: box.querySelector(".mb-results-box"), query: box.querySelector(".mb-q")
    };
  }

  form.addEventListener("click", function (event) {
    var target = event.target;
    if (!target.closest) { return; }
    var person = target.closest(".mb-person");
    if (person) {
      var box = person.closest("[data-picker]");
      if (!box) { return; }
      var p = parts(box);
      p.oid.value = person.getAttribute("data-oid") || "";
      p.name.value = person.getAttribute("data-name") || "";
      p.chosenName.textContent = person.getAttribute("data-detail") || person.getAttribute("data-name");
      p.chosen.hidden = false;
      p.search.hidden = true;
      p.results.innerHTML = "";
      return;
    }
    var change = target.closest(".mb-change");
    if (change) {
      var holder = change.closest("[data-picker]");
      if (!holder) { return; }
      var q = parts(holder);
      q.oid.value = "";
      q.name.value = "";
      q.chosen.hidden = true;
      q.search.hidden = false;
      q.query.value = "";
      q.results.innerHTML = "";
      q.query.focus();
      return;
    }
    var remove = target.closest(".mb-remove");
    if (remove) {
      var row = remove.closest("[data-row]");
      if (row && rows().length > 1) { row.parentNode.removeChild(row); renumber(); }
    }
  });

  // Enter in a search box must not send the whole form.
  form.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && event.target.classList && event.target.classList.contains("mb-q")) { event.preventDefault(); }
  });

  function renumber() {
    var list = rows();
    Array.prototype.forEach.call(list, function (row, index) {
      var number = row.querySelector(".mb-number");
      if (number) { number.textContent = String(index + 1); }
      var remove = row.querySelector(".mb-remove");
      if (remove) {
        remove.hidden = list.length === 1;
        remove.setAttribute("aria-label", "Remove change " + (index + 1));
      }
    });
    if (addButton) { addButton.disabled = list.length >= maxRows; }
  }

  // A new block starts as a copy of the last one's mailbox, kind and times, with nobody chosen to give it to yet.
  function copyFrom(previous, row) {
    ["kind", "keep_copy", "start_mode", "start_date", "start_time", "end_date", "end_time"].forEach(function (name) {
      var from = previous.querySelector("[name=" + name + "]");
      var to = row.querySelector("[name=" + name + "]");
      if (from && to && to.type !== "hidden") { to.value = from.value; }
    });
    var fromBox = previous.querySelector("[data-picker] .mb-oid[name=owner_object_id]");
    var toBox = row.querySelector("[data-picker] .mb-oid[name=owner_object_id]");
    if (fromBox && toBox && fromBox.value) {
      var source = parts(fromBox.closest("[data-picker]"));
      var target = parts(toBox.closest("[data-picker]"));
      target.oid.value = source.oid.value;
      target.name.value = source.name.value;
      target.chosenName.textContent = source.chosenName.textContent;
      target.chosen.hidden = false;
      target.search.hidden = true;
    }
  }

  if (addButton && prototype) {
    addButton.addEventListener("click", function () {
      var list = rows();
      if (list.length >= maxRows) { return; }
      var next = parseInt(body.getAttribute("data-next"), 10) || list.length;
      body.setAttribute("data-next", String(next + 1));
      var holder = document.createElement("div");
      holder.innerHTML = prototype.innerHTML.split("__I__").join(String(next));
      var row = holder.querySelector("[data-row]");
      if (!row) { return; }
      body.appendChild(row);
      if (list.length) { copyFrom(list[list.length - 1], row); }
      if (window.htmx) { window.htmx.process(row); }
      renumber();
      var first = row.querySelector(".mb-search:not([hidden]) .mb-q");
      if (first) { first.focus(); }
    });
  }
  renumber();

  // Back on the check block: hide it and take the person to the blocks, which are as they typed them.
  var back = document.getElementById("mb-back");
  var check = document.getElementById("mb-check");
  if (back && check) {
    back.addEventListener("click", function () {
      check.hidden = true;
      body.scrollIntoView();
    });
  }
})();
