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
