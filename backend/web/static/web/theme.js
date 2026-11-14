/* Apply the stored preference before paint; only appearance is stored here. */
(function () {
  'use strict';
  var root = document.documentElement;
  root.classList.add('js');
  var themeKey = 'jth-theme';
  var system = window.matchMedia('(prefers-color-scheme: dark)');
  function get() { try { return localStorage.getItem(themeKey); } catch (_) { return null; } }
  function valid(mode) { return ['light', 'dark', 'system'].indexOf(mode) >= 0 ? mode : 'system'; }
  var preference = valid(get());
  function mark() {
    document.querySelectorAll('[data-theme-set]').forEach(function (control) {
      control.checked = control.getAttribute('data-theme-set') === preference;
    });
  }
  function apply(mode, save) {
    preference = valid(mode);
    root.setAttribute('data-theme', preference === 'system' ? (system.matches ? 'dark' : 'light') : preference);
    root.setAttribute('data-theme-preference', preference);
    if (save) { try { localStorage.setItem(themeKey, preference); } catch (_) { /* Optional preference. */ } }
    mark();
  }
  apply(preference, false);
  function systemChanged() { if (preference === 'system') apply('system', false); }
  if (system.addEventListener) system.addEventListener('change', systemChanged);
  else system.addListener(systemChanged);
  window.addEventListener('storage', function (event) {
    if (event.key === themeKey || event.key === null) apply(get(), false);
  });
  document.addEventListener('DOMContentLoaded', function () {
    mark();
    document.querySelectorAll('[data-theme-set]').forEach(function (control) {
      control.addEventListener('change', function () {
        if (control.checked) apply(control.getAttribute('data-theme-set'), true);
      });
    });
    // Cmd/Ctrl+K focuses the search box.
    document.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        var s = document.getElementById("search-input");
        if (s) { e.preventDefault(); s.focus(); }
      }
    });

    // Kanban: dragging a card onto a column submits that card's hidden status form.
    // The Move select next to each card does the same thing without drag and drop.
    var dragged = null;
    document.querySelectorAll(".kc[draggable]").forEach(function (card) {
      card.addEventListener("dragstart", function (e) {
        dragged = card; card.classList.add("dragging");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", card.getAttribute("data-id"));
      });
      card.addEventListener("dragend", function () { card.classList.remove("dragging"); dragged = null; });
      var sel = card.querySelector("select");
      if (sel) sel.addEventListener("change", function () { if (sel.value) { sel.form.elements.status.value = sel.value; sel.form.submit(); } });
    });
    document.querySelectorAll(".col[data-status]").forEach(function (col) {
      col.addEventListener("dragover", function (e) { if (dragged) { e.preventDefault(); col.classList.add("over"); } });
      col.addEventListener("dragleave", function () { col.classList.remove("over"); });
      col.addEventListener("drop", function (e) {
        e.preventDefault(); col.classList.remove("over");
        if (!dragged) return;
        var form = dragged.querySelector("form");
        if (!form) return;
        var status = col.getAttribute("data-status");
        if (dragged.getAttribute("data-status") === status) return;
        form.querySelector("[name=status]").value = status;
        form.submit();
      });
    });
    var sort = document.getElementById("sort-select");
    if (sort) sort.addEventListener("change", function () { sort.form.submit(); });
  });
})();
