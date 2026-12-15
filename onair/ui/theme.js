/* Theme before first paint: "light", "dark", or nothing (follow the computer's setting). */
(function () {
  try {
    var t = localStorage.getItem("onair.theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
  } catch (e) { /* storage blocked: follow the system */ }
})();
