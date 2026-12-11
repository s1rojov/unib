// «Darsdagi diqqat»: katak va ustunlar ustida maslahat (data-tip). Kutubxonasiz.
(function () {
  "use strict";
  const tip = document.getElementById("att-tip");
  if (!tip) return;

  function show(el) {
    tip.textContent = el.dataset.tip;
    tip.hidden = false;
    const r = el.getBoundingClientRect();
    const w = tip.offsetWidth;
    const left = Math.min(window.innerWidth - w - 8, Math.max(8, r.left + r.width / 2 - w / 2));
    tip.style.left = left + window.scrollX + "px";
    tip.style.top = r.top + window.scrollY - tip.offsetHeight - 8 + "px";
  }

  function hide() { tip.hidden = true; }

  document.addEventListener("mouseover", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el) show(el); else hide();
  });
  document.addEventListener("focusin", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el) show(el);
  });
  document.addEventListener("focusout", hide);
  window.addEventListener("scroll", hide, { passive: true });

  const focus = document.getElementById("focus");
  if (focus) focus.scrollIntoView({ block: "center" });
})();
