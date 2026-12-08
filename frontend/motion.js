/* ============================================================
   SDTC Motion Engine — GSAP 3.12+ GPU-Only Choreography
   Gracefully degrades to no-op if GSAP is absent or
   prefers-reduced-motion is enabled.
   ============================================================ */
(function (global) {
  "use strict";

  const _orbTweens = new WeakMap();

  function _hasGsap() {
    return typeof global.gsap !== "undefined";
  }

  function _reducedMotion() {
    return Boolean(
      global.matchMedia &&
      global.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function _killOrbTweens(el) {
    if (!el || !_hasGsap()) return;
    const prev = _orbTweens.get(el);
    if (Array.isArray(prev)) {
      prev.forEach((tw) => {
        try { tw.kill(); } catch (_) {}
      });
    }
    _orbTweens.delete(el);
    global.gsap.killTweensOf(el);
  }

  function _formatInr(amount) {
    const num = Number(amount || 0);
    return `₹${num.toLocaleString("en-IN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  }

  const SDTCMotion = {
    setOrbState(orbEl, ringEl, state) {
      if (!orbEl && !ringEl) return;
      _killOrbTweens(orbEl);
      _killOrbTweens(ringEl);

      if (!_hasGsap() || _reducedMotion()) {
        if (orbEl) orbEl.style.transform = "";
        if (ringEl) {
          ringEl.style.transform = "";
          ringEl.style.opacity = "";
        }
        return;
      }

      const g = global.gsap;
      const orbList = [];
      const ringList = [];

      if (state === "ARMED") {
        if (orbEl) {
          orbList.push(
            g.fromTo(
              orbEl,
              { scale: 1, rotation: 0 },
              { scale: 1.08, duration: 2.2, ease: "sine.inOut", repeat: -1, yoyo: true }
            )
          );
        }
        if (ringEl) {
          ringList.push(
            g.fromTo(
              ringEl,
              { scale: 1, opacity: 0.45, rotation: 0 },
              { scale: 1.15, opacity: 0.85, duration: 2.2, ease: "sine.inOut", repeat: -1, yoyo: true }
            )
          );
        }
      } else if (state === "CAPTURING") {
        if (orbEl) {
          orbList.push(
            g.to(orbEl, { scale: 1.06, rotation: 0, duration: 0.18, ease: "power2.out" })
          );
        }
        // Only pulse opacity on ringEl so live RMS transform scaling stays conflict-free
        if (ringEl) {
          ringList.push(
            g.fromTo(
              ringEl,
              { opacity: 0.6 },
              { opacity: 0.95, duration: 0.45, ease: "sine.inOut", repeat: -1, yoyo: true }
            )
          );
        }
      } else if (state === "PROCESSING") {
        if (orbEl) {
          orbList.push(
            g.to(orbEl, { scale: 0.94, duration: 0.16, ease: "power2.out" })
          );
        }
        if (ringEl) {
          ringList.push(
            g.to(ringEl, { scale: 1.06, opacity: 0.95, duration: 0.18, ease: "power2.out" }),
            g.to(ringEl, { rotation: "+=360", duration: 1.1, ease: "none", repeat: -1 })
          );
        }
      } else if (state === "SPEAKING") {
        if (orbEl) {
          orbList.push(
            g.fromTo(
              orbEl,
              { scale: 1.01, rotation: 0 },
              { scale: 1.06, duration: 0.55, ease: "sine.inOut", repeat: -1, yoyo: true }
            )
          );
        }
        if (ringEl) {
          ringList.push(
            g.fromTo(
              ringEl,
              { scale: 1.04, opacity: 0.5, rotation: 0 },
              { scale: 1.16, opacity: 0.85, duration: 0.55, ease: "sine.inOut", repeat: -1, yoyo: true }
            )
          );
        }
      } else {
        // PAUSED
        if (orbEl) {
          orbList.push(
            g.to(orbEl, { scale: 1, rotation: 0, duration: 0.28, ease: "power2.out", clearProps: "transform" })
          );
        }
        if (ringEl) {
          ringList.push(
            g.to(ringEl, { scale: 1, rotation: 0, opacity: 0.45, duration: 0.28, ease: "power2.out", clearProps: "transform" })
          );
        }
      }

      if (orbEl && orbList.length) _orbTweens.set(orbEl, orbList);
      if (ringEl && ringList.length) _orbTweens.set(ringEl, ringList);
    },

    animateCardEntrance(cardEl) {
      if (!cardEl || !_hasGsap() || _reducedMotion()) return;
      const g = global.gsap;
      g.fromTo(
        cardEl,
        { y: 18, scale: 0.97, opacity: 0 },
        { y: 0, scale: 1, opacity: 1, duration: 0.38, ease: "power3.out", clearProps: "transform,opacity" }
      );
      const rows = cardEl.querySelectorAll(".receipt-row, .copilot-inline-meta, .copilot-inline-actions, .receipt-strip");
      if (rows.length > 0) {
        g.fromTo(
          rows,
          { y: 8, opacity: 0 },
          { y: 0, opacity: 1, duration: 0.28, stagger: 0.05, delay: 0.06, ease: "power2.out", clearProps: "transform,opacity" }
        );
      }
    },

    animateRupeeValue(el, targetAmount) {
      if (!el) return;
      const target = Number(targetAmount || 0);
      if (!_hasGsap() || _reducedMotion() || target <= 0) {
        el.textContent = _formatInr(target);
        return;
      }
      const proxy = { val: 0 };
      global.gsap.to(proxy, {
        val: target,
        duration: 0.55,
        ease: "power2.out",
        onUpdate: () => {
          el.textContent = _formatInr(proxy.val);
        },
        onComplete: () => {
          el.textContent = _formatInr(target);
        },
      });
    },

    transitionOnboardingToApp(onbEl, appEl) {
      if (!onbEl && !appEl) return;
      if (!_hasGsap() || _reducedMotion()) {
        onbEl?.classList.add("hidden");
        appEl?.classList.remove("hidden");
        return;
      }
      const g = global.gsap;
      const revealApp = () => {
        onbEl?.classList.add("hidden");
        if (onbEl) g.set(onbEl, { clearProps: "opacity,transform" });
        if (!appEl) return;
        appEl.classList.remove("hidden");
        g.fromTo(
          appEl,
          { scale: 0.98, opacity: 0 },
          { scale: 1, opacity: 1, duration: 0.32, ease: "power3.out", clearProps: "transform,opacity" }
        );
      };

      if (onbEl && !onbEl.classList.contains("hidden")) {
        g.to(onbEl, {
          opacity: 0,
          scale: 0.98,
          duration: 0.2,
          ease: "power2.in",
          onComplete: revealApp,
        });
      } else {
        revealApp();
      }
    },

    animateCameraModal(modalEl, open) {
      if (!modalEl) return;
      if (!_hasGsap() || _reducedMotion()) {
        modalEl.classList.toggle("hidden", !open);
        return;
      }
      const g = global.gsap;
      g.killTweensOf(modalEl);
      if (open) {
        modalEl.classList.remove("hidden");
        g.fromTo(
          modalEl,
          { opacity: 0, scale: 0.97 },
          { opacity: 1, scale: 1, duration: 0.24, ease: "power3.out", clearProps: "transform" }
        );
      } else {
        g.to(modalEl, {
          opacity: 0,
          scale: 0.98,
          duration: 0.18,
          ease: "power2.in",
          onComplete: () => {
            modalEl.classList.add("hidden");
            g.set(modalEl, { clearProps: "opacity,transform" });
          },
        });
      }
    },
  };

  global.SDTCMotion = SDTCMotion;
})(window);
