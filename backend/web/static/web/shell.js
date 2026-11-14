/* Disclosure and drawer presentation only. Workspace authority stays in URLs. */
(function () {
  'use strict';
  var sidebar = document.getElementById('app-sidebar');
  if (!sidebar) return;
  var main = document.getElementById('app-main');
  var skip = document.querySelector('.skip-link');
  var toggle = document.getElementById('mobile-nav-toggle');
  var scrim = document.querySelector('.nav-scrim');
  var collapse = document.getElementById('nav-collapse');
  var mobile = window.matchMedia('(max-width: 800px)');
  var drawerOpen = false, active = null;
  var disclosures = Array.from(document.querySelectorAll('[data-disclosure]')).map(function (detail) {
    return {detail: detail, summary: detail.querySelector('summary'), panel: detail.querySelector('.disclosure-panel')};
  });

  function focus(node) { if (node) node.focus({preventScroll: true}); }
  function focusable(root) {
    return Array.from(root.querySelectorAll('a[href],button,input,select,textarea,summary,[tabindex]')).filter(function (el) {
      return !el.disabled && el.tabIndex >= 0 && !el.closest('[inert]') && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    });
  }
  function position(item) {
    var panel = item.panel, rect = item.summary.getBoundingClientRect(), gap = 12;
    panel.style.maxHeight = Math.max(0, window.innerHeight - gap * 2) + 'px';
    var box = panel.getBoundingClientRect();
    var left = item.detail.classList.contains('account-disclosure') ? rect.right - box.width : rect.left;
    panel.style.left = Math.max(gap, Math.min(left, window.innerWidth - box.width - gap)) + 'px';
    var top = rect.bottom + 8;
    if (top + box.height > window.innerHeight - gap) top = rect.top - box.height - 8;
    panel.style.top = Math.max(gap, Math.min(top, window.innerHeight - box.height - gap)) + 'px';
  }
  function close(restore) {
    if (!active) return;
    var item = active;
    active = null;
    item.detail.open = false;
    item.summary.setAttribute('aria-expanded', 'false');
    item.panel.hidden = true;
    item.detail.appendChild(item.panel);
    sidebar.removeAttribute('aria-owns');
    if (restore) focus(item.summary);
  }
  function open(item) {
    if (active === item) return;
    close(false);
    active = item;
    item.detail.open = true;
    item.summary.setAttribute('aria-expanded', 'true');
    item.panel.hidden = false;
    // Escape the sidebar's scroll container, including in collapsed/mobile layouts.
    document.body.appendChild(item.panel);
    if (drawerOpen && sidebar.contains(item.detail)) sidebar.setAttribute('aria-owns', item.panel.id);
    position(item);
    focus(focusable(item.panel)[0] || item.summary);
  }
  disclosures.forEach(function (item) {
    item.summary.setAttribute('aria-expanded', 'false');
    item.panel.hidden = true;
    item.summary.addEventListener('click', function (event) {
      event.preventDefault();
      if (active === item) close(true); else open(item);
    });
    item.summary.addEventListener('keydown', function (event) {
      if (event.key === 'ArrowDown') { event.preventDefault(); open(item); }
    });
    // Also respect programmatic/native details changes, including assistive input.
    item.detail.addEventListener('toggle', function () {
      if (item.detail.open && active !== item) open(item);
      else if (!item.detail.open && active === item) close(false);
    });
  });
  document.addEventListener('pointerdown', function (event) {
    if (active && !active.detail.contains(event.target) && !active.panel.contains(event.target)) close(false);
  });
  document.addEventListener('focusin', function (event) {
    if (active && !active.detail.contains(event.target) && !active.panel.contains(event.target)) close(false);
  });

  function drawer(opened, restore) {
    close(false);
    drawerOpen = opened && mobile.matches;
    document.body.classList.toggle('nav-open', drawerOpen);
    toggle.setAttribute('aria-expanded', String(drawerOpen));
    toggle.setAttribute('aria-label', drawerOpen ? 'Close navigation' : 'Open navigation');
    scrim.hidden = !drawerOpen;
    main.inert = drawerOpen;
    skip.inert = drawerOpen;
    sidebar.inert = mobile.matches && !drawerOpen;
    if (drawerOpen) {
      sidebar.setAttribute('role', 'dialog');
      sidebar.setAttribute('aria-modal', 'true');
      focus(sidebar.querySelector('[data-nav-close]'));
    } else {
      sidebar.removeAttribute('role');
      sidebar.removeAttribute('aria-modal');
      if (restore) focus(toggle);
    }
  }
  toggle.addEventListener('click', function () { drawer(!drawerOpen, drawerOpen); });
  scrim.addEventListener('click', function () { drawer(false, true); });
  sidebar.querySelector('[data-nav-close]').addEventListener('click', function () { drawer(false, true); });
  function breakpoint() {
    var summary = active && active.summary;
    var wasInside = sidebar.contains(document.activeElement) || (active && active.detail.closest('.side'));
    drawer(false, false);
    if (wasInside) focus(mobile.matches ? toggle : collapse);
    else if (summary) focus(summary);
  }
  if (mobile.addEventListener) mobile.addEventListener('change', breakpoint);
  else mobile.addListener(breakpoint);
  drawer(false, false);

  function collapsed(value) {
    document.body.classList.toggle('collapsed', value);
    collapse.setAttribute('aria-expanded', String(!value));
    var label = value ? 'Expand sidebar' : 'Collapse sidebar';
    collapse.setAttribute('aria-label', label);
    collapse.title = label;
    collapse.querySelector('.lbl').textContent = label;
  }
  try { collapsed(localStorage.getItem('jth-nav-collapsed') === '1'); } catch (_) { collapsed(false); }
  collapse.addEventListener('click', function () {
    close(false);
    var value = !document.body.classList.contains('collapsed');
    collapsed(value);
    try { localStorage.setItem('jth-nav-collapsed', value ? '1' : '0'); } catch (_) { /* Optional preference. */ }
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      if (active) { event.preventDefault(); close(true); }
      else if (drawerOpen) { event.preventDefault(); drawer(false, true); }
      return;
    }
    if (event.key !== 'Tab') return;
    if (active && active.panel.contains(document.activeElement)) {
      var items = focusable(active.panel);
      if (event.shiftKey && document.activeElement === items[0]) {
        event.preventDefault(); close(true); return;
      }
      if (!event.shiftKey && document.activeElement === items[items.length - 1]) {
        var summary = active.summary;
        close(false);
        var nextItems = focusable(drawerOpen ? sidebar : document);
        var index = nextItems.indexOf(summary);
        event.preventDefault();
        focus(nextItems[(index + 1) % nextItems.length]);
        return;
      }
    }
    if (drawerOpen && !active) {
      var nodes = focusable(sidebar), first = nodes[0], last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); focus(last); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); focus(first); }
    }
  });
  window.addEventListener('resize', function () { if (active) position(active); });
  window.addEventListener('scroll', function () { if (active) position(active); }, true);
})();
