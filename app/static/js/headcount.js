// Hisobot: sinfdagi odam soni vaqt bo'yicha (SVG, kutubxonasiz).
(function () {
  "use strict";
  const box = document.getElementById("hc-chart");
  const src = document.getElementById("hc-data");
  if (!box || !src) return;
  const pts = JSON.parse(src.textContent);
  if (pts.length < 2) return;
  const NS = "http://www.w3.org/2000/svg";
  const H = 240, L = 34, R = 12, T = 10, B = 26;

  function el(tag, attrs, text) {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (text != null) e.textContent = text;
    return e;
  }

  function draw() {
    const W = Math.max(280, box.clientWidth);
    const maxV = Math.max(4, ...pts.map((p) => p.p));
    const step = [1, 2, 5, 10, 20, 50].find((s) => maxV / s <= 5) || 100;
    const top = Math.ceil(maxV / step) * step;
    const t0 = pts[0].t, t1 = pts[pts.length - 1].t;
    const x = (t) => L + (W - L - R) * (t - t0) / Math.max(1, t1 - t0);
    const y = (v) => T + (H - T - B) * (1 - v / top);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Sinfdagi odam soni vaqt boʻyicha" });
    for (let v = 0; v <= top; v += step) {
      svg.appendChild(el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: "var(--border)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end" }, v));
    }
    const n = Math.min(pts.length, W < 480 ? 3 : 5);
    for (let i = 0; i < n; i++) {
      const p = pts[Math.round(i * (pts.length - 1) / (n - 1))];
      const anchor = i === 0 ? "start" : i === n - 1 ? "end" : "middle";
      const lbl = t1 - t0 > 600 ? p.label.slice(0, 5) : p.label;
      svg.appendChild(el("text", { x: x(p.t), y: H - 6, "text-anchor": anchor }, lbl));
    }
    [["f", "var(--chart-2)"], ["p", "var(--chart-1)"]].forEach(([k, color]) => {
      const d = pts.map((p, i) => (i === 0 || p.gap ? "M" : "L") + x(p.t).toFixed(1) + " " + y(p[k]).toFixed(1)).join("");
      svg.appendChild(el("path", { d, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
    });
    const cross = el("line", { y1: T, y2: H - B, stroke: "var(--muted)", "stroke-width": 1, visibility: "hidden" });
    const dots = ["p", "f"].map((k) => el("circle", {
      r: 4, fill: k === "p" ? "var(--chart-1)" : "var(--chart-2)", stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden",
    }));
    svg.append(cross, ...dots);
    const tip = document.createElement("div");
    tip.className = "hc-tip";
    tip.hidden = true;
    svg.addEventListener("pointermove", (e) => {
      const r = svg.getBoundingClientRect();
      const mx = (e.clientX - r.left) * W / r.width;
      const p = pts.reduce((a, b) => (Math.abs(x(b.t) - mx) < Math.abs(x(a.t) - mx) ? b : a));
      const px = x(p.t);
      cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("visibility", "visible");
      [p.p, p.f].forEach((v, i) => {
        dots[i].setAttribute("cx", px); dots[i].setAttribute("cy", y(v)); dots[i].setAttribute("visibility", "visible");
      });
      tip.hidden = false;
      tip.textContent = `${p.label} · odam: ${p.p} · qaragan: ${p.f}`;
      const tw = tip.offsetWidth;
      tip.style.left = Math.min(Math.max(0, px * r.width / W - tw / 2), r.width - tw) + "px";
    });
    svg.addEventListener("pointerleave", () => {
      tip.hidden = true;
      [cross, ...dots].forEach((n2) => n2.setAttribute("visibility", "hidden"));
    });
    box.replaceChildren(svg, tip);
  }

  draw();
  let timer;
  window.addEventListener("resize", () => { clearTimeout(timer); timer = setTimeout(draw, 120); });
})();
