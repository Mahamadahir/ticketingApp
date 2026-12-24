/* Call user (#250): clicking the Teams link or a work phone number records that a call was started (POST beside the link, which
   opens whether or not the record is made). Loaded by ticket_detail.html; the links arrive later by htmx, so one delegated
   listener, bound once. A middle click opens the link too, and counts. The server makes a double click one record. */
(function () {
  if (window.callLogBound) { return; }
  window.callLogBound = true;
  function record(event) {
    if (event.type === "auxclick" && event.button !== 1) { return; }
    var link = event.target && event.target.closest ? event.target.closest("a[data-call-log]") : null;
    if (link && navigator.sendBeacon) { navigator.sendBeacon(link.getAttribute("data-call-log")); }
  }
  document.addEventListener("click", record);
  document.addEventListener("auxclick", record);
})();
