/**
 * Luvio — User Guide in-page navigation helper
 * Plain ES2018, zero dependencies. Handles smooth anchor scrolling and active
 * section highlight inside the shared Studio .content-scroll container.
 */
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    const view = document.getElementById("view-guide");
    if (!view) return;

    const scroller = document.querySelector(".content-scroll") || window;
    const tocLinks = Array.from(view.querySelectorAll(".guide-toc-link"));
    const sections = Array.from(view.querySelectorAll(".guide-section[id]"));

    function setActive(id) {
      tocLinks.forEach(function (link) {
        link.classList.toggle("is-active", link.getAttribute("href") === "#" + id);
      });
    }

    tocLinks.forEach(function (link) {
      link.addEventListener("click", function (e) {
        const href = link.getAttribute("href") || "";
        if (!href.startsWith("#")) return;
        const target = view.querySelector(href);
        if (!target) return;
        e.preventDefault();
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        setActive(href.slice(1));
      });
    });

    if ("IntersectionObserver" in window && sections.length > 0) {
      const visibleMap = new Map();
      const observer = new IntersectionObserver(
        function (entries) {
          if (view.hidden) return;
          entries.forEach(function (entry) {
            visibleMap.set(entry.target.id, entry.intersectionRatio);
          });
          let bestId = null;
          let bestRatio = 0;
          sections.forEach(function (sec) {
            const ratio = visibleMap.get(sec.id) || 0;
            if (ratio > bestRatio) {
              bestRatio = ratio;
              bestId = sec.id;
            }
          });
          if (bestId) setActive(bestId);
        },
        {
          root: scroller === window ? null : scroller,
          rootMargin: "-10% 0px -60% 0px",
          threshold: [0, 0.2, 0.5],
        }
      );
      sections.forEach(function (sec) {
        observer.observe(sec);
      });
    }
  });
})();
