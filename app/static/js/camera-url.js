// Kamera formasi: IP, port, login, parol va kanaldan RTSP URL'ni jonli yig'ish.
// Qoida core/forms.py::build_rtsp_url bilan bir xil (JS o'chiq bo'lsa server yig'adi).
(function () {
  const box = document.getElementById("cam-builder");
  if (!box) return;
  const $ = (name) => box.querySelector(`[name="${name}"]`);
  const f = {
    brand: $("cam_brand"), ip: $("cam_ip"), port: $("cam_port"), login: $("cam_login"),
    password: $("cam_password"), channel: $("cam_channel"), stream: $("cam_stream"), path: $("cam_path"),
  };
  const out = $("rtsp_url");
  const copyBtn = document.getElementById("cam-url-copy");
  let lastAuto = "";

  const enc = (s) => encodeURIComponent(s);
  const row = (el) => el && el.closest("p");

  function build() {
    const ip = f.ip.value.trim();
    if (!ip) return "";
    const login = f.login.value.trim();
    const pass = f.password.value;
    const auth = login ? enc(login) + (pass ? ":" + enc(pass) : "") + "@" : "";
    const port = f.port.value.trim();
    const host = ip + (port ? ":" + port : "");
    const ch = parseInt(f.channel.value, 10) || 1;
    const sub = f.stream.value === "sub";
    let tail;
    if (f.brand.value === "hikvision") tail = `/Streaming/Channels/${ch}0${sub ? 2 : 1}`;
    else if (f.brand.value === "dahua") tail = `/cam/realmonitor?channel=${ch}&subtype=${sub ? 1 : 0}`;
    else {
      tail = f.path.value.trim();
      if (tail && !tail.startsWith("/")) tail = "/" + tail;
    }
    return `rtsp://${auth}${host}${tail}`;
  }

  function syncVisibility() {
    const custom = f.brand.value === "custom";
    row(f.path).hidden = !custom;
    row(f.channel).hidden = custom;
    row(f.stream).hidden = custom;
  }

  function update() {
    syncVisibility();
    const url = build();
    if (url) out.value = url;
    else if (out.value === lastAuto) out.value = ""; // IP o'chirilsa — avtomatik URL ham tozalanadi
    lastAuto = url;
  }

  Object.values(f).forEach((el) => el && ["input", "change"].forEach((ev) => el.addEventListener(ev, update)));
  syncVisibility();
  if (f.ip.value.trim()) update();

  copyBtn?.addEventListener("click", async () => {
    if (!out.value) return;
    try {
      await navigator.clipboard.writeText(out.value);
    } catch {
      out.select();
      document.execCommand("copy");
    }
    const t = copyBtn.textContent;
    copyBtn.textContent = "Nusxa olindi ✓";
    setTimeout(() => (copyBtn.textContent = t), 1500);
  });
})();
