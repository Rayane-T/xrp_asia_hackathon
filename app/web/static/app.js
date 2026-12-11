// Refreshes every element that has data-refresh="<url>" every two seconds.
// No third-party script: the Content-Security-Policy allows only this file.
function refresh() {
  document.querySelectorAll("[data-refresh]").forEach(function (el) {
    fetch(el.dataset.refresh, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) { if (html !== null) { el.innerHTML = html; } })
      .catch(function () {});
  });
}
refresh();
setInterval(refresh, 2000);

// Simulation form: the level choices follow the chosen hazard (levels come from rules.yaml).
document.querySelectorAll("form[data-levels]").forEach(function (form) {
  var levels = JSON.parse(form.dataset.levels);
  var hazard = form.querySelector("[data-hazard]");
  function fill() {
    form.querySelectorAll("[data-level]").forEach(function (select) {
      select.textContent = "";
      select.appendChild(new Option("none", ""));
      (levels[hazard.value] || []).forEach(function (pair) { select.appendChild(new Option(pair[1], pair[0])); });
    });
  }
  hazard.addEventListener("change", fill);
});

// The animated scene of the Live tab: the disaster over Osaka Bay, moving between two readings
// of the play, and under it the ledger's steps as they are recorded. It reads plain figures
// from /live.json every two seconds and draws them on a canvas; the coast is a schematic.
(function () {
  var canvas = document.querySelector("canvas[data-scene]");
  if (!canvas || !canvas.getContext) { return; }
  var ctx = canvas.getContext("2d"), W = 1100, H = 470, MAP = 390;
  var KY = MAP / 0.38, KX = KY * 0.824;
  var COLORS = { typhoon: "#ffcf5a", earthquake: "#ff8a5c", flood: "#5cb8ff", heatwave: "#ffa23c" };
  var STATE = { partial: "#e0a030", quiet: "#6f8296" };
  var INK = "#e6edf5", DIM = "#8aa1b8", PANEL = "rgba(11,20,36,0.9)", OK = "#3ddc97";
  // Two schematic maps, each 0.38 degree of latitude high: Osaka Bay and Tokyo Bay.
  var VIEWS = {
    osaka: { lon0: 134.72, lat0: 34.80, land: [
      [[134.72, 34.705], [134.99, 34.645], [135.07, 34.635], [135.13, 34.645], [135.19, 34.675], [135.26, 34.70],
        [135.34, 34.715], [135.40, 34.70], [135.43, 34.688], [135.405, 34.665], [135.43, 34.64], [135.45, 34.60],
        [135.44, 34.575], [135.42, 34.54], [135.39, 34.51], [135.36, 34.48], [135.33, 34.45], [135.30, 34.42],
        [136.03, 34.42], [136.03, 34.80], [134.72, 34.80]],
      [[135.02, 34.61], [135.05, 34.57], [135.035, 34.50], [134.99, 34.42], [134.84, 34.42], [134.90, 34.52], [134.96, 34.585]],
      [[135.215, 34.445], [135.265, 34.445], [135.265, 34.42], [135.215, 34.42]]],
      sea: ["Osaka Bay", 135.2, 34.56],
      names: [["Awaji", 134.94, 34.47], ["Kobe", 135.19, 34.71], ["Sakai", 135.50, 34.555], ["Kansai airport (station)", 135.24, 34.452], ["OSAKA", 135.60, 34.50]] },
    tokyo: { lon0: 139.084, lat0: 35.83, land: [
      [[139.084, 35.45], [139.66, 35.45], [139.70, 35.50], [139.745, 35.525], [139.80, 35.545], [139.775, 35.585], [139.765, 35.625],
        [139.80, 35.645], [139.86, 35.64], [139.93, 35.665], [140.02, 35.655], [140.10, 35.60], [140.08, 35.52],
        [139.98, 35.45], [140.39, 35.45], [140.39, 35.83], [139.084, 35.83]]],
      sea: ["Tokyo Bay", 139.90, 35.54],
      names: [["Yokohama", 139.60, 35.47], ["Haneda airport (station)", 139.70, 35.565], ["Chiba", 140.16, 35.61], ["TOKYO", 139.62, 35.70], ["Kawasaki", 139.62, 35.535]] }
  };
  // Two inland maps for the replays abroad: a ward and the rivers around it.
  VIEWS.paris = { lon0: 1.624, lat0: 49.040, land: [[[1.5, 48.6], [3.0, 48.6], [3.0, 49.1], [1.5, 49.1]]],
    rivers: [[[1.95, 48.98], [2.05, 48.95], [2.12, 48.92], [2.17, 48.90], [2.21, 48.87], [2.22, 48.83], [2.25, 48.845], [2.29, 48.86], [2.33, 48.86],
      [2.36, 48.852], [2.39, 48.835], [2.42, 48.82], [2.46, 48.80], [2.50, 48.77], [2.47, 48.72], [2.52, 48.68]],
      [[2.42, 48.82], [2.50, 48.83], [2.58, 48.86], [2.68, 48.87], [2.80, 48.88], [2.92, 48.87]]],
    sea: ["the Seine", 2.10, 48.945],
    names: [["PARIS", 2.30, 48.895], ["Orly airport (station)", 2.36, 48.725], ["Versailles", 2.13, 48.80], ["Saint-Denis", 2.36, 48.94], ["Marne", 2.72, 48.895]] };
  VIEWS.sylhet = { lon0: 91.136, lat0: 25.080, land: [[[91.0, 24.6], [92.5, 24.6], [92.5, 25.1], [91.0, 25.1]]],
    rivers: [[[92.44, 24.99], [92.25, 24.97], [92.08, 24.93], [91.95, 24.905], [91.87, 24.885], [91.76, 24.90], [91.62, 24.95], [91.50, 25.02], [91.40, 25.06], [91.25, 25.03], [91.14, 24.98]],
      [[92.44, 24.86], [92.20, 24.80], [91.98, 24.73], [91.75, 24.68], [91.50, 24.72], [91.30, 24.80], [91.14, 24.86]],
      [[91.76, 24.90], [91.72, 24.82], [91.75, 24.68]]],
    sea: ["Surma", 91.56, 25.00],
    names: [["SYLHET", 91.99, 24.86], ["Sunamganj", 91.40, 25.035], ["Osmani airport", 91.87, 24.96], ["Kushiyara", 91.52, 24.75], ["Meghalaya hills, India", 92.05, 25.055]] };
  var view = VIEWS.osaka, city = "osaka";
  var TRACK = [[0, 900], [0.25, 700], [0.5, 300], [0.75, 220], [1, 110]];   // distance of the eye from the wards, by progress
  var STORM = 330, GALE = 520;
  var EPICENTRE = [135.27, 34.555];
  var NODES = ["Two signals agree", "Agents sign", "Attestation on XRPL", "Escrows created", "Released to survivors"];
  var data = null, key = "", since = 0, progress = 0, counted = 0, coins = [], reduced = false;
  try { reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch (e) {}

  function X(lon) { return (lon - view.lon0) * KX; }
  function Y(lat) { return (view.lat0 - lat) * KY; }
  function shape(points) {
    ctx.beginPath();
    points.forEach(function (p, i) { if (i) { ctx.lineTo(X(p[0]), Y(p[1])); } else { ctx.moveTo(X(p[0]), Y(p[1])); } });
    ctx.closePath();
  }
  function colour() { return (data && COLORS[data.hazard]) || "#5d6672"; }
  function rgba(hex, a) {
    var n = parseInt(hex.slice(1), 16);
    return "rgba(" + (n >> 16) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }
  function wards() { return data ? data.wards.filter(function (w) { return w.city === city; }) : []; }
  function centre() {
    var list = wards(), x = 632, y = 155;
    if (list.length) {
      x = list.reduce(function (s, w) { return s + X(w.lon); }, 0) / list.length;
      y = list.reduce(function (s, w) { return s + Y(w.lat); }, 0) / list.length;
    }
    return [x, y];
  }
  function along(p) {
    for (var i = 1; i < TRACK.length; i++) {
      if (p <= TRACK[i][0]) {
        var a = TRACK[i - 1], b = TRACK[i];
        return a[1] + (b[1] - a[1]) * (p - a[0]) / (b[0] - a[0]);
      }
    }
    return TRACK[TRACK.length - 1][1];
  }

  function poll() {
    fetch(canvas.dataset.scene, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (json) {
        if (!json) { return; }
        var k = json.hazard + "|" + json.at + "|" + json.step + "|" + json.ledger.disaster;
        if (k !== key) {
          if (!data || json.hazard !== data.hazard || json.step < data.step) { progress = (json.step - 1) / json.steps; counted = 0; }
          key = k; since = performance.now();
        }
        if (!json.ledger.created) { counted = 0; }
        data = json;
      })
      .catch(function () {});
  }

  function base() {
    var sea = ctx.createLinearGradient(0, 0, 0, MAP); sea.addColorStop(0, "#081425"); sea.addColorStop(1, "#050b16");
    ctx.fillStyle = sea; ctx.fillRect(-20, -20, W + 40, MAP + 40);
    ctx.fillStyle = "#1b2c33"; ctx.strokeStyle = "#4a6876"; ctx.lineWidth = 1.2;
    view.land.forEach(function (s) { shape(s); ctx.fill(); ctx.stroke(); });
    var swollen = data && data.hazard === "flood" ? 1 + 5 * Math.min(1, progress) : 1;
    (view.rivers || []).forEach(function (line) {             // rivers, wider as a flood goes on
      ctx.strokeStyle = swollen > 1 ? "rgba(40,120,220,0.75)" : "#0c2038"; ctx.lineWidth = 4 * swollen; ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.beginPath(); line.forEach(function (p, i) { if (i) { ctx.lineTo(X(p[0]), Y(p[1])); } else { ctx.moveTo(X(p[0]), Y(p[1])); } }); ctx.stroke();
    });
    ctx.lineCap = "butt";
    ctx.fillStyle = "#5d7896"; ctx.font = "italic 13px system-ui, sans-serif"; ctx.textAlign = "center";
    ctx.fillText(view.sea[0], X(view.sea[1]), Y(view.sea[2]));
    ctx.fillStyle = DIM; ctx.font = "12px system-ui, sans-serif";
    view.names.forEach(function (n) { ctx.fillText(n[0], X(n[1]), Y(n[2])); });
  }

  // The wind as the first animation drew it: short streaks carried by the wind field, turning
  // counter-clockwise around the eye and coloured by their speed.
  var trail = document.createElement("canvas"), tx = trail.getContext("2d"), grains = [];
  trail.width = W; trail.height = MAP;
  for (var g = 0; g < 900; g++) { grains.push({ x: Math.random() * W, y: Math.random() * MAP, life: Math.random() * 3 }); }
  function windAt(x, y, ex, ey) {
    var dx = x - ex, dy = y - ey, r = Math.max(8, Math.sqrt(dx * dx + dy * dy)), peak = 80;
    var speed = 46 * (r < peak ? r / peak : Math.pow(peak / r, 0.62));
    var u = (dy / r) * 0.95 - (dx / r) * 0.3, v = (-dx / r) * 0.95 - (dy / r) * 0.3;
    return [u * speed, v * speed, speed];
  }
  function windColour(s) { return s < 14 ? "#3fa7b5" : s < 24 ? "#7fd68a" : s < 32 ? "#e8d26a" : "#ff8fc0"; }
  function typhoon(t, p, dt) {
    var c = centre(), d = along(p), x = c[0] - 0.75 * d, y = c[1] + 0.66 * d, buckets = {};
    var shield = ctx.createRadialGradient(x, y, 0, x, y, 460);       // the cloud shield, with the eye dark in its middle
    shield.addColorStop(0, "rgba(5,11,22,0.9)"); shield.addColorStop(0.035, "rgba(5,11,22,0.75)"); shield.addColorStop(0.1, "rgba(205,218,228,0.34)");
    shield.addColorStop(0.45, "rgba(190,205,216,0.16)"); shield.addColorStop(1, "rgba(190,205,216,0)");
    ctx.fillStyle = shield; ctx.fillRect(0, 0, W, MAP);
    tx.globalCompositeOperation = "destination-out"; tx.fillStyle = "rgba(0,0,0," + Math.min(0.5, dt * 3.2) + ")"; tx.fillRect(0, 0, W, MAP);
    tx.globalCompositeOperation = "source-over"; tx.lineWidth = 1.6; tx.lineCap = "round";
    grains.forEach(function (q) {
      var w = windAt(q.x, q.y, x, y), nx = q.x + w[0] * 3.6 * dt, ny = q.y + w[1] * 3.6 * dt, col = windColour(w[2]);
      (buckets[col] || (buckets[col] = [])).push(q.x, q.y, nx, ny);
      q.x = nx; q.y = ny; q.life -= dt;
      if (q.life < 0 || nx < -20 || nx > W + 20 || ny < -20 || ny > MAP + 20) { q.x = Math.random() * W; q.y = Math.random() * MAP; q.life = 1.5 + Math.random() * 3; }
    });
    Object.keys(buckets).forEach(function (col) {
      var b = buckets[col]; tx.strokeStyle = col; tx.beginPath();
      for (var i = 0; i < b.length; i += 4) { tx.moveTo(b[i], b[i + 1]); tx.lineTo(b[i + 2], b[i + 3]); }
      tx.stroke();
    });
    ctx.globalAlpha = 0.9; ctx.drawImage(trail, 0, 0); ctx.globalAlpha = 1;
    ctx.setLineDash([10, 8]); ctx.lineWidth = 2; ctx.strokeStyle = "#ffcf5a";
    ctx.beginPath(); ctx.arc(x, y, STORM, 0, 7); ctx.stroke();
    ctx.lineWidth = 1.5; ctx.strokeStyle = "rgba(143,199,255,0.6)"; ctx.beginPath(); ctx.arc(x, y, GALE, 0, 7); ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = "600 13px system-ui, sans-serif"; ctx.textAlign = "center";
    if (y - STORM > 82) { ctx.fillStyle = "#ffcf5a"; ctx.fillText("storm area, 25 m/s or more", x, y - STORM - 8); }
    if (y - GALE > 82) { ctx.fillStyle = "#8fc7ff"; ctx.fillText("gale area, 15 m/s", x, y - GALE - 8); }
    ctx.fillStyle = "#ffcf5a"; ctx.beginPath(); ctx.arc(x, y, 4, 0, 7); ctx.fill();
  }

  function earthquake(t, p, strong) {
    var far0 = data.wards.some(function (w) { return w.city !== city; }) ? 1.6 : 0;
    var from = data.epicentre || EPICENTRE, x = X(from[0]), y = Y(from[1]), hue = COLORS.earthquake, age = (t - since) / 1000;
    var c = centre(), reach = Math.sqrt((c[0] - x) * (c[0] - x) + (c[1] - y) * (c[1] - y)), far = x < 0 || x > W || y < 0 || y > MAP;
    for (var i = 0; i < 6; i++) {                           // the waves, from where the earthquake started
      var phase = (t / 1000 * 110 + i * 95) % 570, r = far ? reach - 330 + phase : phase;
      ctx.strokeStyle = rgba(hue, Math.max(0, (0.25 + 0.6 * p) * (1 - phase / 570))); ctx.lineWidth = 1 + 5 * p;
      if (r > 0) { ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.stroke(); }
    }
    if (age < 2.5) {                                      // the shock of this reading
      ctx.strokeStyle = rgba(hue, 0.9 * (1 - age / 2.5)); ctx.lineWidth = 3 + 9 * p;
      ctx.beginPath(); ctx.arc(x, y, far ? reach - 330 + age * 240 : age * 240, 0, 7); ctx.stroke();
    }
    ctx.fillStyle = hue; ctx.font = "600 12px system-ui, sans-serif";
    if (far) {
      ctx.textAlign = "right"; ctx.fillText((data.epicentre_label || "epicentre off this map") + "  \u2197", W - 16, 94);
      return;
    }
    ctx.beginPath();
    for (var k = 0; k < 10; k++) {
      var rr = k % 2 ? 6 : 14, a = k * 0.6283 - 1.5708;
      ctx.lineTo(x + rr * Math.cos(a), y + rr * Math.sin(a));
    }
    ctx.closePath(); ctx.fill();
    ctx.textAlign = "center"; ctx.fillText("epicentre", x, y + 30);
  }

  function flood(t, p) {
    ctx.fillStyle = "rgba(70,95,125," + 0.3 * p + ")"; ctx.fillRect(0, 0, W, MAP);
    wards().forEach(function (w) {
      var wet = w.state === "quiet" ? 0.35 : 1, r = (14 + 58 * p) * wet + 3 * Math.sin(t / 600 + X(w.lon));
      ctx.fillStyle = "rgba(40,140,255," + (0.3 * p + 0.08) + ")"; ctx.beginPath(); ctx.arc(X(w.lon) - 6, Y(w.lat), r, 0, 7); ctx.fill();
    });
    ctx.strokeStyle = "rgba(170,210,255," + (0.3 + 0.45 * p) + ")"; ctx.lineWidth = 1.3; ctx.beginPath();
    for (var i = 0, n = 50 + 380 * p; i < n; i++) {
      var x = (i * 97.31 + t * 0.09) % (W + 60) - 30, y = (i * 53.77 + t * (0.5 + (i % 7) * 0.03)) % MAP;
      ctx.moveTo(x, y); ctx.lineTo(x - 4, y + 13);
    }
    ctx.stroke();
  }

  function heatwave(t, p) {
    var c = centre(), g = ctx.createRadialGradient(c[0], c[1], 20, c[0], c[1], 520);
    g.addColorStop(0, "rgba(214,48,20," + 0.62 * p + ")"); g.addColorStop(0.5, "rgba(240,140,30," + 0.38 * p + ")"); g.addColorStop(1, "rgba(250,200,80,0)");
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, MAP);
    ctx.strokeStyle = "rgba(255,225,170," + 0.55 * p + ")"; ctx.lineWidth = 1.5;
    for (var row = 0; row < 7; row++) {                   // the air shimmering over the city
      var y0 = c[1] - 105 + row * 35 - (t / 60) % 35;
      ctx.beginPath();
      for (var x = c[0] - 190; x <= c[0] + 190; x += 8) { ctx.lineTo(x, y0 + 5 * Math.sin(x / 22 + t / 400 + row)); }
      ctx.stroke();
    }
    var sx = 300, sy = 78;
    ctx.fillStyle = "rgba(255,196,40,0.95)"; ctx.beginPath(); ctx.arc(sx, sy, 22 + 8 * p, 0, 7); ctx.fill();
    ctx.strokeStyle = "rgba(255,170,30,0.8)"; ctx.lineWidth = 3;
    for (var k = 0; k < 12; k++) {
      var a = k * 0.5236 + t / 2500, r0 = 30 + 8 * p, r1 = r0 + 10 + 10 * p;
      ctx.beginPath(); ctx.moveTo(sx + r0 * Math.cos(a), sy + r0 * Math.sin(a)); ctx.lineTo(sx + r1 * Math.cos(a), sy + r1 * Math.sin(a)); ctx.stroke();
    }
  }

  function places(t) {
    var list = wards().slice().sort(function (a, b) { return b.lat - a.lat; }), hue = colour();
    list.forEach(function (w, i) {
      var x = X(w.lon), y = Y(w.lat), lx = 712, ly = 116 + i * 34;
      ctx.strokeStyle = "rgba(200,215,230,0.5)"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(lx - 8, ly - 4); ctx.stroke();
      if (w.state === "paid") {
        for (var k = 0; k < 2; k++) {
          var q = ((t / 2000) + k * 0.5) % 1;
          ctx.strokeStyle = rgba(hue, 0.9 * (1 - q)); ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(x, y, 7 + 22 * q, 0, 7); ctx.stroke();
        }
      }
      ctx.fillStyle = w.state === "paid" ? hue : w.state === "running" ? "#0b1424" : STATE[w.state] || STATE.quiet;
      ctx.strokeStyle = w.state === "running" ? hue : "#0b1424"; ctx.lineWidth = w.state === "running" ? 3 : 2;
      ctx.beginPath(); ctx.arc(x, y, 7, 0, 7); ctx.fill(); ctx.stroke();
      var text = w.name + (w.figures ? "   " + w.figures : "");
      ctx.font = "600 13px system-ui, sans-serif"; ctx.textAlign = "left";
      var width = ctx.measureText(text).width + 14;
      ctx.fillStyle = PANEL; ctx.fillRect(lx - 7, ly - 17, width, 24);
      ctx.fillStyle = w.state === "paid" ? hue : INK; ctx.fillText(w.name, lx, ly);
      ctx.fillStyle = DIM; ctx.font = "12px system-ui, sans-serif";
      ctx.fillText(w.figures || "", lx + ctx.measureText(w.name + "    ").width + 6, ly);
    });
    var far = data ? data.wards.filter(function (w) { return w.city !== city && w.figures; }) : [], seen = {};
    far = far.filter(function (w) { var k = w.city + w.state; if (seen[k]) { return false; } seen[k] = 1; return true; });
    far.forEach(function (w, i) {                            // wards of another city: off this map
      var text = w.city.charAt(0).toUpperCase() + w.city.slice(1) + (w.city === "tokyo" ? " · " + w.name : " wards") + (w.state === "paid" ? ": paid" : w.state === "running" ? ": already followed" : w.state === "partial" ? ": one signal" : ": not hit") + (w.figures ? "  " + w.figures : "");
      ctx.font = "12px system-ui, sans-serif"; ctx.textAlign = "left";
      var lx = W - 22 - ctx.measureText(text).width, ly = MAP - 16 - i * 30;
      ctx.fillStyle = PANEL; ctx.fillRect(lx - 20, ly - 17, ctx.measureText(text).width + 30, 24);
      ctx.fillStyle = w.state === "paid" || w.state === "running" ? hue : STATE[w.state] || STATE.quiet; ctx.beginPath(); ctx.arc(lx - 9, ly - 5, 5, 0, 7); ctx.fill();
      ctx.fillStyle = INK; ctx.fillText(text, lx, ly);
    });
  }

  function header(p) {
    var hue = colour();
    ctx.fillStyle = "rgba(8,16,30,0.92)"; ctx.fillRect(0, 0, W, 72);
    ctx.textAlign = "left"; ctx.font = "600 14px system-ui, sans-serif";
    if (!data || !data.hazard) {
      ctx.fillStyle = DIM; ctx.fillText(data && data.playing ? "Starting: " + data.playing + "…" : "No disaster in progress. Play one with the buttons above.", 16, 24);
      return;
    }
    var name = data.title || data.hazard.charAt(0).toUpperCase() + data.hazard.slice(1), w = ctx.measureText(name).width + 20;
    ctx.fillStyle = hue; ctx.fillRect(14, 9, w, 22); ctx.fillStyle = "#0b1424"; ctx.fillText(name, 24, 25);
    ctx.fillStyle = INK; ctx.fillText("Reading " + data.step + " of " + data.steps, 24 + w, 25);
    ctx.font = "13px system-ui, sans-serif"; ctx.fillStyle = "#c3d2e6";
    var label = (data.playing && data.playing !== data.hazard ? "(" + data.playing + " is starting) " : "") + (data.label || ""), room = W - 32;
    while (label.length > 8 && ctx.measureText(label).width > room) { label = label.slice(0, -4) + "…"; }
    ctx.fillText(label, 16, 49);
    if (data.simulated) { ctx.textAlign = "right"; ctx.fillStyle = "#ffcf5a"; ctx.fillText((data.playing ? "playing · " : "") + (data.title ? "replay of real records" : "simulated data"), W - 16, 25); }
    ctx.fillStyle = "#24364d"; ctx.fillRect(16, 61, W - 32, 3);    // the play's time bar, one tick per reading
    ctx.fillStyle = hue; ctx.fillRect(16, 61, (W - 32) * Math.min(p, 1), 3);
    for (var i = 1; i <= data.steps && data.steps <= 60; i++) {
      var x = 16 + (W - 32) * i / data.steps;
      ctx.fillStyle = i <= data.step ? hue : "#4a6076"; ctx.fillRect(x - 1, 57, 2, 11);
    }
    ctx.beginPath(); ctx.arc(16 + (W - 32) * Math.min(p, 1), 62.5, 5, 0, 7); ctx.fillStyle = hue; ctx.fill();
  }

  function ledger(t, dt) {
    var L = data ? data.ledger : { signers: 0, created: 0, released: 0 }, any = wards().some(function (w) { return w.state === "paid"; });
    var done = [any || !!L.disaster, L.signers >= 2 || !!L.attested, !!L.attested, L.created > 0, L.released > 0];
    if (counted < L.created) {
      var before = Math.floor(counted);
      counted = Math.min(L.created, counted + Math.max(L.created / 2.5, 4) * dt);
      var paid = wards().filter(function (w) { return w.state === "paid"; });
      for (var n = before; n < Math.floor(counted) && paid.length && coins.length < 80; n++) {
        var to = paid[n % paid.length];
        coins.push({ from: [775, 425], to: [X(to.lon), Y(to.lat)], born: t + (n - before) * 40 });
      }
    } else { counted = L.created; }
    var notes = [any ? "in this reading" : L.disaster ? "instruments read" : "not yet",
      L.signers >= 2 || (L.disaster && !L.attested) ? L.signers + " of 3 signed, 2 needed" : L.attested ? "quorum reached" : any ? "being asked" : "waiting",
      L.attested ? L.disaster : L.disaster ? "being written" : "waiting",
      L.created ? Math.floor(counted) + " escrows" + (counted >= L.created ? " · " + Math.round(L.amount).toLocaleString("en") + " RLUSD" : "") : "waiting",
      L.released ? L.released + " of " + L.created + " claimed" : L.created ? "0 of " + L.created + " claimed" : "waiting"];
    ctx.fillStyle = "#0b1424"; ctx.fillRect(0, MAP, W, H - MAP);
    ctx.fillStyle = "#24364d"; ctx.fillRect(0, MAP, W, 1);
    for (var i = 0; i < 5; i++) {
      var x = 130 + i * 215, y = 425;
      if (i) { ctx.fillStyle = done[i] ? OK : "#24364d"; ctx.fillRect(x - 215 + 13, y - 1, 189, 2); }
    }
    for (i = 0; i < 5; i++) {
      x = 130 + i * 215; y = 425;
      ctx.beginPath(); ctx.arc(x, y, 12, 0, 7);
      ctx.fillStyle = done[i] ? OK : "#0b1424"; ctx.fill(); ctx.strokeStyle = done[i] ? OK : "#4a6076"; ctx.lineWidth = 2; ctx.stroke();
      ctx.fillStyle = done[i] ? "#0b1424" : DIM; ctx.font = "600 12px system-ui, sans-serif"; ctx.textAlign = "center";
      ctx.fillText(done[i] ? "✓" : String(i + 1), x, y + 4);
      ctx.fillStyle = done[i] ? INK : DIM; ctx.font = (done[i] ? "600 " : "") + "13px system-ui, sans-serif";
      ctx.fillText(NODES[i], x, y - 20);
      ctx.fillStyle = DIM; ctx.font = "12px system-ui, sans-serif"; ctx.fillText(notes[i], x, y + 30);
    }
    ctx.textAlign = "left"; ctx.fillStyle = DIM; ctx.font = "600 11px system-ui, sans-serif"; ctx.fillText("XRPL", 10, 429);
    coins = coins.filter(function (c) { return t - c.born < 1100; });
    coins.forEach(function (c) {                              // one dot per escrow, from the ledger to its ward
      var q = (t - c.born) / 1100;
      if (q < 0) { return; }
      var e = q * q * (3 - 2 * q), x = c.from[0] + (c.to[0] - c.from[0]) * e, y = c.from[1] + (c.to[1] - c.from[1]) * e - 40 * Math.sin(Math.PI * e);
      ctx.fillStyle = "rgba(61,220,151," + (1 - q * 0.4) + ")"; ctx.beginPath(); ctx.arc(x, y, 4, 0, 7); ctx.fill();
    });
  }

  var last = performance.now();
  function frame(t) {
    var dt = Math.min(0.1, (t - last) / 1000); last = t;
    var scale = canvas.clientWidth ? Math.max(1, Math.min(2, (window.devicePixelRatio || 1))) : 1;
    if (canvas.width !== W * scale) { canvas.width = W * scale; canvas.height = H * scale; }
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    city = data && VIEWS[data.focus] ? data.focus : "osaka"; view = VIEWS[city];
    var target = 0, strong = false;
    if (data && data.hazard) {
      var final = data.step >= data.steps;                    // between two readings the scene keeps moving toward the next one
      target = (data.step + (final ? 0 : 0.8 * Math.min(1, (t - since) / 7000))) / data.steps;
      if (!data.at) { target = 1; }
      strong = wards().some(function (w) { return w.state === "paid"; });
    }
    progress += (target - progress) * Math.min(1, dt * 1.6);
    var clock = reduced ? 0 : t;
    ctx.save();
    ctx.beginPath(); ctx.rect(0, 0, W, MAP); ctx.clip();
    if (data && data.hazard === "earthquake" && strong && !reduced && t - since < 1800) {
      var k = 7 * (1 - (t - since) / 1800);
      ctx.translate(k * Math.sin(t / 23), k * Math.cos(t / 31));
    }
    base();
    if (data && data.hazard === "typhoon") { typhoon(clock, progress, reduced ? 0 : dt); }
    if (data && data.hazard === "earthquake") { earthquake(reduced ? since + 900 : t, progress, strong); }
    if (data && data.hazard === "flood") { flood(clock, progress); }
    if (data && data.hazard === "heatwave") { heatwave(clock, progress); }
    places(clock);
    ctx.restore();
    header(progress);
    ledger(t, dt);
    window.requestAnimationFrame(frame);
  }
  poll(); setInterval(poll, 2000);
  window.requestAnimationFrame(frame);
})();
