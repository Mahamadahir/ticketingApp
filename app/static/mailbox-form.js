/* The portal's mailbox forms (#309, #310, #311): the people pickers and the warning (the app's first modal, docs/ui.md "Modal"). Two forms
   use it: forwarding (the warning shows only when the copy is turned off) and giving access (data-warn="access": it ALWAYS shows).
   "Whose mailbox?" (#311) shows a second picker for the owner when "Someone else's" is chosen; the warning then names them.
   Without this script the form still posts: the server refuses until confirm_no_copy=1 / confirm_access=1 and shows the same
   warning as a block on the page. Choosing a person needs the search, which needs scripts. */
(function () {
  "use strict";
  var form = document.getElementById("mb-form");
  if (!form) { return; }

  // ---- The people pickers (the other person "mb", the mailbox owner "mo"): a result button stores the object id and name;
  // "Choose someone else" shows the search again. Each picker's elements share its prefix.
  function picker(prefix) {
    var oid = document.getElementById(prefix + "-oid");
    if (!oid) { return null; }
    return {
      oid: oid,
      nameField: document.getElementById(prefix + "-name"),
      chosen: document.getElementById(prefix + "-chosen"),
      chosenName: document.getElementById(prefix + "-chosen-name"),
      search: document.getElementById(prefix + "-search"),
      results: document.getElementById(prefix + "-results"),
      query: document.getElementById(prefix + "-q"),
      change: document.getElementById(prefix + "-change"),
      box: document.getElementById(prefix + "-picker")
    };
  }
  var target = picker("mb");  // null when the people are chips (#397)
  var owner = picker("mo");

  // ---- The people (#397): each person chosen is a chip holding their own hidden fields, at most data-max of them. The search stays
  // open so another can be added; a chip's Remove button takes one away. Without scripts a person cannot be chosen at all.
  var chips = document.getElementById("mb-chips");
  var chipBox = document.getElementById("mb-picker");
  var maxPeople = chipBox ? parseInt(chipBox.getAttribute("data-max"), 10) || 10 : 10;
  function chipNames() {
    return chips ? Array.prototype.map.call(chips.querySelectorAll("input[name=target_name]"), function (i) { return i.value; }) : [];
  }
  function chipIds() {
    return chips ? Array.prototype.map.call(chips.querySelectorAll("input[name=target_object_id]"), function (i) { return i.value; }) : [];
  }
  function joinNames(names) {
    if (names.length <= 1) { return names[0] || ""; }
    return names.slice(0, -1).join(", ") + " and " + names[names.length - 1];
  }
  function addChip(oid, name) {
    if (!chips || !oid || chipIds().indexOf(oid) !== -1 || chipIds().length >= maxPeople) { return; }
    var item = document.createElement("li");
    item.className = "mb-chip";
    var a = document.createElement("input"); a.type = "hidden"; a.name = "target_object_id"; a.value = oid;
    var b = document.createElement("input"); b.type = "hidden"; b.name = "target_name"; b.value = name;
    var label = document.createElement("span"); label.textContent = name;
    var remove = document.createElement("button"); remove.type = "button"; remove.className = "mb-chip-x";
    remove.setAttribute("aria-label", "Remove " + name); remove.textContent = "\u00d7";
    item.appendChild(a); item.appendChild(b); item.appendChild(label); item.appendChild(remove);
    chips.appendChild(item);
    var hint = document.getElementById("mb-chips-full");
    if (hint) { hint.hidden = chipIds().length < maxPeople; }
  }

  form.addEventListener("click", function (event) {
    var gone = event.target.closest ? event.target.closest(".mb-chip-x") : null;
    if (gone) {
      var li = gone.closest("li");
      if (li) { li.parentNode.removeChild(li); }
      var full = document.getElementById("mb-chips-full");
      if (full) { full.hidden = chipIds().length < maxPeople; }
      return;
    }
    var button = event.target.closest ? event.target.closest(".mb-person") : null;
    if (!button) { return; }
    if (chipBox && chipBox.contains(button)) {
      addChip(button.getAttribute("data-oid"), button.getAttribute("data-name"));
      var results = document.getElementById("mb-results");
      if (results) { results.innerHTML = ""; }
      var q = document.getElementById("mb-q");
      if (q) { q.value = ""; q.focus(); }
      return;
    }
    var which = [target, owner].filter(function (p) { return p && p.box && p.box.contains(button); })[0];
    if (!which) { return; }
    which.oid.value = button.getAttribute("data-oid");
    which.nameField.value = button.getAttribute("data-name");
    which.chosenName.textContent = button.getAttribute("data-detail") || button.getAttribute("data-name");
    which.chosen.hidden = false;
    which.search.hidden = true;
    which.results.innerHTML = "";
    var next = document.getElementById("mb-keep-copy") || document.getElementById("mb-full-access");
    if (next) { next.focus(); }
  });

  [target, owner].forEach(function (p) {
    if (!p) { return; }
    if (p.change) {
      p.change.addEventListener("click", function () {
        p.oid.value = "";
        p.nameField.value = "";
        p.chosen.hidden = true;
        p.search.hidden = false;
        p.query.value = "";
        p.results.innerHTML = "";
        p.query.focus();
      });
    }
    // Enter in the search box must not send the whole form.
    if (p.query) {
      p.query.addEventListener("keydown", function (event) {
        if (event.key === "Enter") { event.preventDefault(); }
      });
    }
  });

  var chipQuery = document.getElementById("mb-q");
  if (chips && chipQuery) {
    chipQuery.addEventListener("keydown", function (event) {
      if (event.key === "Enter") { event.preventDefault(); }
    });
  }

  // ---- Whose mailbox: "Someone else's" shows the owner's picker. The other-person picker ("Forward to", "Give access to") stays:
  // left blank, the mail or the access goes to the person asking, else to the person chosen (#325).
  var access = form.getAttribute("data-warn") === "access";
  var ownerBlock = document.getElementById("mb-owner-block");
  var otherHint = document.getElementById("mb-other-target-hint");
  var whoseRadios = form.querySelectorAll("input[name=whose]");
  function isOther() {
    var checked = form.querySelector("input[name=whose]:checked");
    return !!checked && checked.value === "other";
  }
  function showWhose() {
    var other = isOther();
    if (ownerBlock) { ownerBlock.hidden = !other; }
    if (otherHint) { otherHint.hidden = !other; }
    var mine = document.getElementById("mb-mine-line");
    if (mine) { mine.hidden = other; }
  }
  Array.prototype.forEach.call(whoseRadios, function (radio) { radio.addEventListener("change", showWhose); });
  showWhose();

  // ---- The keep-a-copy warning.
  var dialog = document.getElementById("mb-dialog");
  var keepCopy = document.getElementById("mb-keep-copy");
  var confirmField = document.getElementById("mb-confirm-field");
  if (!dialog || typeof dialog.showModal !== "function" || !confirmField || (!access && !keepCopy)) { return; }

  var text = document.getElementById("mb-dialog-text");
  var countdown = document.getElementById("mb-countdown");
  var cancel = document.getElementById("mb-dialog-cancel");
  var confirm = document.getElementById("mb-dialog-confirm");
  var WAIT_SECONDS = 5;
  var timer = null;

  function stopTimer() {
    if (timer !== null) { window.clearInterval(timer); timer = null; }
  }

  function endText() {
    var date = form.elements.end_date.value;
    var time = form.elements.end_time.value;
    var parsed = new Date(date + "T" + time + ":00");
    if (isNaN(parsed.getTime())) { return date + " " + time; }
    return parsed.toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" }) + " at " + time;
  }

  var action = access ? "give access" : "turn off your copy";

  function waitText(left) {
    return "You can " + action + " in " + left + (left === 1 ? " second." : " seconds.");
  }

  // The same words as the server's (app/portal_mailbox.py: access_warning, copy_off_warning).
  function warningText(name) {
    var other = isOther();
    var ownerName = owner && owner.nameField.value ? owner.nameField.value : "the mailbox owner";
    if (!access) {
      if (other) {
        return ownerName + "'s mail will not be kept. Mail sent to " + ownerName + " will go only to " + name +
          ". Nothing will arrive in their own mailbox until " + endText() + ", if the request is approved.";
      }
      return "Your mail will not be kept. Mail sent to you will go only to " + name +
        ". Nothing will arrive in your own mailbox until " + endText() + ".";
    }
    var parts = [];
    if (other) {
      var grantee = chipIds().length ? joinNames(chipNames()) : "You";
      if (form.elements.full_access.checked) { parts.push(grantee + " will be able to read all mail already in " + ownerName + "'s mailbox."); }
      if (form.elements.send_as.checked) { parts.push(grantee + " will be able to send email that appears to come from " + ownerName + "."); }
      return parts.join(" ") + " This lasts until " + endText() + ", if the request is approved.";
    }
    if (form.elements.full_access.checked) { parts.push(name + " will be able to read all mail already in your mailbox."); }
    if (form.elements.send_as.checked) { parts.push(name + " will be able to send email that appears to come from you."); }
    return parts.join(" ") + " This lasts until " + endText() + ".";
  }

  form.addEventListener("submit", function (event) {
    if (confirmField.value === "1") { return; }
    if (!access && keepCopy.checked) { return; }
    // Nothing chosen is the server's refusal to word, not a warning about nothing.
    if (access && !form.elements.full_access.checked && !form.elements.send_as.checked) { return; }
    // Likewise no person or no end yet: the server says so first, and the warning comes once the rest is in order.
    var chosenOid = isOther() ? (owner ? owner.oid.value : "") : (chips ? chipIds().join(",") : (target ? target.oid.value : ""));
    if (access && (!chosenOid || !form.elements.end_date.value)) { return; }
    if (!access && isOther() && !chosenOid) { return; }
    if (event.submitter && /^confirm_/.test(event.submitter.name)) { return; }
    event.preventDefault();
    var name = (chips ? joinNames(chipNames()) : (target && target.nameField.value)) || (isOther() ? (form.getAttribute("data-me") || "you") : "the person you chose");
    text.textContent = warningText(name);
    var left = WAIT_SECONDS;
    confirm.disabled = true;
    countdown.textContent = waitText(left);
    dialog.showModal();
    cancel.focus();
    stopTimer();
    timer = window.setInterval(function () {
      left -= 1;
      if (left > 0) {
        countdown.textContent = waitText(left);
      } else {
        stopTimer();
        confirm.disabled = false;
        countdown.textContent = "You can now " + action + ".";
      }
    }, 1000);
  });

  cancel.addEventListener("click", function () { dialog.close(); });
  // Escape closes a modal dialog by itself; either way the countdown stops and the send button gets focus back.
  dialog.addEventListener("close", function () {
    stopTimer();
    confirm.disabled = true;
  });
  confirm.addEventListener("click", function () {
    if (confirm.disabled) { return; }
    confirmField.value = "1";
    stopTimer();
    dialog.close();
    form.submit();
  });
})();
