/**
 * Low-resource SVG Orb renderer for Curie's 7 Presence states.
 *
 * Design invariants:
 *   - ZERO requestAnimationFrame loops (pure declarative SVG + CSS keyframes).
 *   - ZERO running animations in `idle` or `error` states.
 *   - ZERO animations when `reducedMotion === true` or OS prefers-reduced-motion.
 *   - Accessible: color is always paired with distinct ring geometry, state icon,
 *     and text/ARIA status.
 */

import { PRESENCE_STATE_META, PRESENCE_STATES } from './state.js';

export function shouldAnimateOrb(state, reducedMotion = false) {
  if (reducedMotion) return false;
  const meta = PRESENCE_STATE_META[state] || PRESENCE_STATE_META.idle;
  return Boolean(meta.animates);
}

export function renderOrbMarkup(state, { reducedMotion = false, size = 84 } = {}) {
  const safeState = PRESENCE_STATES.includes(state) ? state : 'idle';
  const meta = PRESENCE_STATE_META[safeState];
  const animate = shouldAnimateOrb(safeState, reducedMotion);
  const animClass = animate ? `orb-anim-${safeState}` : 'orb-static';

  const ringMarkup = {
    idle: `<circle cx="48" cy="48" r="34" fill="none" stroke="${meta.accent}" stroke-width="1.5" stroke-opacity="0.45" />`,
    listening: `
      <circle class="orb-ring-outer" cx="48" cy="48" r="40" fill="none" stroke="${meta.accent}" stroke-width="2" stroke-opacity="0.55" />
      <circle class="orb-ring-mid" cx="48" cy="48" r="33" fill="none" stroke="${meta.accent}" stroke-width="2" stroke-dasharray="10 6" />
    `,
    thinking: `
      <circle class="orb-ring-spin" cx="48" cy="48" r="36" fill="none" stroke="${meta.accent}" stroke-width="2.2" stroke-dasharray="28 14 8 14" stroke-linecap="round" />
    `,
    speaking: `
      <circle class="orb-ring-wave" cx="48" cy="48" r="38" fill="none" stroke="${meta.accent}" stroke-width="2" stroke-opacity="0.7" />
      <rect class="orb-bar-1" x="34" y="42" width="4" height="12" rx="2" fill="#e0f2fe" />
      <rect class="orb-bar-2" x="42" y="36" width="4" height="24" rx="2" fill="#e0f2fe" />
      <rect class="orb-bar-3" x="50" y="39" width="4" height="18" rx="2" fill="#e0f2fe" />
      <rect class="orb-bar-4" x="58" y="43" width="4" height="10" rx="2" fill="#e0f2fe" />
    `,
    tool_running: `
      <polygon class="orb-hex" points="48,10 81,29 81,67 48,86 15,67 15,29" fill="none" stroke="${meta.accent}" stroke-width="2" stroke-linejoin="round" />
    `,
    approval_needed: `
      <circle class="orb-ring-alert" cx="48" cy="48" r="37" fill="none" stroke="${meta.accent}" stroke-width="2.5" stroke-dasharray="6 4" />
      <text x="48" y="56" text-anchor="middle" font-size="24" font-weight="700" fill="#fff7ed">!</text>
    `,
    error: `
      <circle cx="48" cy="48" r="36" fill="none" stroke="${meta.accent}" stroke-width="2.5" />
      <path d="M37 37 L59 59 M59 37 L37 59" stroke="#fee2e2" stroke-width="3" stroke-linecap="round" />
    `,
  }[safeState];

  const centerGlyph =
    safeState === 'speaking' || safeState === 'approval_needed' || safeState === 'error'
      ? ''
      : `<circle cx="48" cy="48" r="14" fill="${meta.accent}" fill-opacity="0.92" />
         <circle cx="43" cy="43" r="4" fill="#ffffff" fill-opacity="0.55" />`;

  return `<svg
    class="curie-orb-svg ${animClass}"
    data-state="${safeState}"
    data-animated="${animate ? 'true' : 'false'}"
    width="${size}"
    height="${size}"
    viewBox="0 0 96 96"
    role="img"
    aria-label="Curie presence orb: ${meta.label}"
    xmlns="http://www.w3.org/2000/svg"
  >
    <defs>
      <radialGradient id="curieOrbCore-${safeState}" cx="40%" cy="35%" r="65%">
        <stop offset="0%" stop-color="${meta.accent}" stop-opacity="0.42" />
        <stop offset="70%" stop-color="#0f172a" stop-opacity="0.92" />
        <stop offset="100%" stop-color="#020617" stop-opacity="1" />
      </radialGradient>
    </defs>
    <circle cx="48" cy="48" r="28" fill="url(#curieOrbCore-${safeState})" stroke="${meta.accent}" stroke-opacity="0.6" stroke-width="1.5" />
    ${centerGlyph}
    ${ringMarkup}
  </svg>`;
}
