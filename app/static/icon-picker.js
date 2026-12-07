/* The icon picker's search box (#436, Admin > Request types). The box is rendered hidden: without this script every icon is
   listed and nothing is filtered. Typing hides the tiles whose name does not contain the text. Defined once; it listens on the
   document, so it keeps working after a boosted navigation swaps the page. */
(function () {
  if (window.iconPicker) { return; }
  window.iconPicker = true;

  function showBoxes() {
    var boxes = document.querySelectorAll("[data-icon-search]");
    for (var i = 0; i < boxes.length; i++) { boxes[i].hidden = false; }
  }
  function filter(box) {
    var picker = box.closest(".icon-picker");
    if (!picker) { return; }
    var text = box.value.trim().toLowerCase();
    var tiles = picker.querySelectorAll(".icon-tile");
    var shown = 0;
    for (var i = 0; i < tiles.length; i++) {
      var match = text === "" || (tiles[i].getAttribute("data-icon-name") || "").indexOf(text) !== -1;
      var cell = tiles[i].closest(".icon-cell") || tiles[i];
      cell.hidden = !match;
      if (match) { shown++; }
    }
    var none = picker.querySelector("[data-icon-none]");
    if (none) { none.hidden = shown !== 0; }
  }
  document.addEventListener("input", function (event) {
    if (event.target && event.target.matches && event.target.matches("[data-icon-search]")) { filter(event.target); }
  });
  // Enter in the search box must not submit the editor.
  document.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && event.target && event.target.matches && event.target.matches("[data-icon-search]")) { event.preventDefault(); }
  });
  showBoxes();
  document.addEventListener("DOMContentLoaded", showBoxes);
  document.addEventListener("htmx:load", showBoxes);
})();
