# Supplier Delivery Truth Checker (SDTC) — Design Contract

> **Scope:** Authoritative visual, spatial, color, typographic, and motion specification for SDTC.
> **Target Environment:** Real-world Indian MSME godowns, loading bays, and wholesale counters on Android Chrome (360×800+) and desktop projectors.

---

## 1. Design Philosophy: Voice-First Confirmation Mirror

- **Voice is the Primary Canvas:** A receiving clerk holding cartons or checking a tempo cannot type into dense ERP forms. Hands-free speech (`ContinuousVoiceEngine`) drives the workflow; the screen is a **calm, glanceable confirmation mirror** that proves the system heard the right numbers and protects the merchant's cash.
- **Zero-Friction Godown Legibility:** Every screen must read cleanly in both bright loading-bay glare (Light Theme) and dim warehouse corners (Dark Theme).
- **One Decision per Surface:** Keep the active viewport focused on the current truth check (counted vs. billed, damaged/shortage deduction, timestamped proof, WhatsApp share), rather than competing dashboard chrome.
- **100% Offline-Safe Assets:** Zero external font CDNs, zero external animation CDNs (`frontend/vendor/gsap.min.js` is vendored locally), and zero framework runtime overhead.

---

## 2. Meng To Spatial Rules

### Concentric Radii
Nested surfaces step down proportionally so borders stay visually parallel:
- **Outer Cards & Modals:** `18px` (`--radius-xl`)
- **Primary Sections / Panels:** `14px` (`--radius-lg`)
- **Inner Wells, Metric Tiles & Inputs:** `12px` (`--radius-md`)
- **Compact Controls & Badges:** `6px` (`--radius-sm`)
- **Voice Orb & Status/Math Pills:** `999px` (`--radius-full`)

### 8pt Spacing Scale
All layout padding, stack gaps, and card gutters snap to an 8pt rhythm (`4px`, `8px`, `12px`, `16px`, `24px`, `32px`), with `44×44px` minimum mobile touch targets on all interactive buttons and `100dvh` viewport sizing so Android Chrome's URL bar never clips bottom controls.

### Surface Separation & Elevation
- **1px Crisp Hairlines:** Use `1px solid` hairline borders (`rgba(15, 23, 42, 0.09)` in light mode, `rgba(255, 255, 255, 0.09)` in dark mode) to define card boundaries cleanly without heavy box clutter.
- **Subtle Physical Elevation:** Soft multi-stop shadows (`--shadow-xs` to `--shadow-lg`) separate floating modals and confirmation cards from the page canvas.
- **Zero Stacked `backdrop-filter` Traps:** Avoid layering `backdrop-filter: blur()` across overlapping mobile sheets, voice docks, and camera overlays so Android GPU compositing stays locked at 60fps.

---

## 3. Unified Color Tokens (Light & Dark)

### Brand Accent (Single Cobalt)
- **Light Accent:** `#2563EB` (`--accent`), hover `#1D4ED8` (`--accent-hover`), soft tint `rgba(37, 99, 235, 0.08)`
- **Dark Accent:** `#3B82F6` (`--accent`), hover `#60A5FA`, soft tint `rgba(59, 130, 246, 0.14)`

### 3-Tier Neutral Ink & Surfaces
| Tier | Light Mode | Dark Mode | Usage |
| :--- | :--- | :--- | :--- |
| **Page Canvas (`--bg`)** | `#FBFBFD` | `#0B0D12` | Primary app background |
| **Card Surface (`--surface`)** | `#FFFFFF` | `#131720` | Primary cards, modals, bubbles |
| **Raised Well (`--surface-2`)** | `#F1F5F9` | `#1A202E` | Inputs, nested tiles, secondary wells |
| **Ink 1 (`--text-primary`)** | `#0F172A` | `#F8FAFC` | Headings, quantities, rupee totals |
| **Ink 2 (`--text-secondary`)** | `#475569` | `#CBD5E1` | Labels, item descriptions, secondary copy |
| **Ink 3 (`--text-muted`)** | `#64748B` | `#94A3B8` | Hints, timestamps, subtle metadata |

### Semantic Math Pills ONLY
Semantic colors are reserved strictly for **verification and discrepancy math** (never decorative gradients or badges):
- **Verified / Matched:** `#059669` (`--positive`), `rgba(5, 150, 105, 0.10)` tint
- **Shortage / Warning:** `#D97706` (`--warning`), `rgba(217, 119, 6, 0.10)` tint
- **Damaged / Discrepancy Loss:** `#DC2626` (`--danger`), `rgba(220, 38, 38, 0.10)` tint

---

## 4. Typography & Tabular Numerals

- **Primary UI Sans (Offline Stack):** `Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`
- **Numeric / Code Mono (Offline Stack):** `JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, monospace`
- **Mandatory `tabular-nums`:** Every quantity equation (`8 × 12 = 96`), rupee deduction (`₹720.00`), invoice ID, and latency pill (`⚡ 460ms`) MUST apply `font-variant-numeric: tabular-nums` so numbers align vertically and never jitter during live updates or counter roll-ups.

---

## 5. GSAP + GENJUTSU Motion Grammar

All UI motion uses `frontend/vendor/gsap.min.js` (zero external CDN) and animates **GPU-composited properties only** (`transform` / `x`, `y`, `scale`, and `opacity`). Always respect `@media (prefers-reduced-motion: reduce)` by snapping immediately (`duration: 0`) when reduced motion is enabled.

### Core Timing & Curves
- **Micro-responses (taps, pill updates):** `180ms` (`0.18s`), `power2.out`
- **Standard state & view transitions:** `260ms–320ms` (`0.26s–0.32s`), `power3.out`
- **Spring card entrances & confirmation reveals:** `380ms–420ms` (`0.38s–0.42s`), `back.out(1.4)`

### Signature Motion Choreographies
1. **5 Voice Orb States (`#onb-orb-btn`, `#btn-copilot-orb`, `#onb-orb-ring`):**
   - `PAUSED`: Resting neutral scale (`1.0`), calm hairline ring (`opacity: 0.45`).
   - `ARMED`: Subtle Cobalt breathing pulse (`scale: 1.0 → 1.04`, `1.8s` yoyo `sine.inOut`) signaling hands-free readiness.
   - `CAPTURING`: Responsive live-RMS ring expansion (`scale: 1.04–1.18`, `180ms` `power2.out`) tracking voice energy.
   - `PROCESSING`: Tightened focus scale (`0.96`) with smooth ring sweep while ASR/NLU runs.
   - `SPEAKING`: Calm Cobalt wave cadence (`scale: 1.02–1.08`) while Neural TTS plays and mic echo-gate is active.
2. **Optimistic `0ms` Processing Handoff:**
   - The instant an utterance seals (`CAPTURING → PROCESSING`), immediately render an optimistic user/thinking state in `0ms` (`y: 8 → 0, opacity: 0 → 1, duration: 0.18, power2.out`) so the worker never sees a frozen screen.
3. **Spring Card Entrance + ₹ Discrepancy Counter Roll-Up:**
   - Reconciliation, Evidence, and Supplier Risk cards enter with `y: 14 → 0, scale: 0.98 → 1, opacity: 0 → 1` (`duration: 0.38, ease: "back.out(1.4)"`).
   - Discrepancy rupee totals (`₹720.00`) roll up smoothly from `0` to target over `0.42s` (`power3.out`) with `tabular-nums` locked so digits never shift width.
4. **Seamless View Transitions:**
   - **Onboarding → Copilot:** Cross-fade + slight upward settle (`y: 10 → 0, opacity: 0 → 1, duration: 0.32, power3.out`).
   - **Copilot → In-App Camera Viewfinder (`#inapp-camera-modal`):** Fast sheet reveal (`scale: 0.97 → 1, opacity: 0 → 1, duration: 0.24, power3.out`) and crisp exit (`duration: 0.18, power2.in`) as tracks stop.
