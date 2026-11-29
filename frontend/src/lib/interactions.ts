/**
 * Page-wide touches that match lyrcloud.com: a ripple on every button press, a soft spotlight that follows the
 * pointer across cards, a scroll progress bar, a top bar that firms up once the page scrolls, cards that rise
 * into view and a back-to-top button. Added later: a pill that slides between tabs, buttons that lean toward the
 * pointer, a gently tilting balance card, sparkles from main buttons, numbers that pop when they change, Alt + number
 * shortcuts for the sections and wheel scrolling for tab bars. Everything is delegated from the document, so it
 * works on whatever React renders later, and nothing here changes React's own nodes except short-lived ripple spans.
 */
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const finePointer = matchMedia('(hover: hover) and (pointer: fine)').matches;

const RIPPLE = '.button, .nav button, .tabs button, .chips button, .segmented button, .market-tabs button, .admin-nav button, .app-dl-btn, .dl-button';
const SPOT = '.card, .kpi, .feature, .fx, .providers li';
const REVEAL = '.feature, .dl-feature, .clock, .providers li, .kpi, .badges li, .perks li, .main .card:not(.hero-wallet)';

function ripple(event: PointerEvent) {
  if (reduced || event.button !== 0) return;
  const target = (event.target as Element | null)?.closest<HTMLElement>(RIPPLE);
  if (!target || (target as HTMLButtonElement).disabled) return;
  const rect = target.getBoundingClientRect();
  const dot = document.createElement('span');
  dot.className = 'ripple';
  dot.setAttribute('aria-hidden', 'true');
  dot.style.left = `${event.clientX - rect.left}px`;
  dot.style.top = `${event.clientY - rect.top}px`;
  target.appendChild(dot);
  setTimeout(() => dot.remove(), 650);
}

let spotFrame = 0;
function spotlight(event: PointerEvent) {
  if (spotFrame) return;
  spotFrame = requestAnimationFrame(() => {
    spotFrame = 0;
    const el = (event.target as Element | null)?.closest<HTMLElement>(SPOT);
    if (!el) return;
    const rect = el.getBoundingClientRect();
    el.style.setProperty('--mx', `${event.clientX - rect.left}px`);
    el.style.setProperty('--my', `${event.clientY - rect.top}px`);
  });
}

function scrollEffects() {
  const progress = document.createElement('div');
  progress.className = 'scroll-progress';
  progress.setAttribute('aria-hidden', 'true');
  const toTop = document.createElement('button');
  toTop.className = 'to-top';
  toTop.type = 'button';
  toTop.title = 'Back to top';
  toTop.setAttribute('aria-label', 'Back to top');
  toTop.textContent = '↑';
  toTop.addEventListener('click', () => window.scrollTo({ top: 0, behavior: reduced ? 'auto' : 'smooth' }));
  document.body.append(progress, toTop);

  let frame = 0;
  const update = () => {
    frame = 0;
    const max = document.documentElement.scrollHeight - innerHeight;
    const y = scrollY;
    progress.style.setProperty('--progress', String(max > 0 ? Math.min(1, y / max) : 0));
    document.body.classList.toggle('is-scrolled', y > 8);
    toTop.classList.toggle('show', y > innerHeight * 1.2);
  };
  const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
  addEventListener('scroll', schedule, { passive: true });
  addEventListener('resize', schedule, { passive: true });
  // Content height changes as React renders, so recompute when the page grows or shrinks
  new ResizeObserver(schedule).observe(document.body);
  update();
}

function revealOnScroll() {
  if (reduced || !('IntersectionObserver' in window)) return;
  const seen = new WeakSet<Element>();
  const io = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add('revealed');
      io.unobserve(entry.target);
      const el = entry.target as HTMLElement;
      setTimeout(() => { el.classList.remove('will-reveal', 'revealed'); el.style.transitionDelay = ''; }, 900);
    }
  }, { rootMargin: '0px 0px -40px 0px' });

  const scan = () => {
    let index = 0;
    for (const el of document.querySelectorAll<HTMLElement>(REVEAL)) {
      if (seen.has(el)) continue;
      seen.add(el);
      if (el.closest('.sheet, .drawer, .lyrbot')) continue;
      // Only what starts below the fold rises in; what is already on screen stays put
      if (el.getBoundingClientRect().top < innerHeight) continue;
      el.style.transitionDelay = `${(index++ % 4) * 60}ms`;
      el.classList.add('will-reveal');
      io.observe(el);
    }
  };
  let pending = 0;
  new MutationObserver(() => {
    if (!pending) pending = requestAnimationFrame(() => { pending = 0; scan(); });
  }).observe(document.getElementById('root') ?? document.body, { childList: true, subtree: true });
  scan();
}

/**
 * A glossy pill that slides to the open tab in every tab bar. It is the bar's ::before, placed with CSS variables,
 * so React's own buttons are never touched.
 */
const GLIDER = '.nav, .tabs, .admin-nav, .market-tabs';
const ACTIVE = ":scope > button[aria-current='true'], :scope > button[aria-selected='true']";
function gliders() {
  const lastActive = new WeakMap<HTMLElement, HTMLElement>();
  const place = (bar: HTMLElement) => {
    const active = bar.querySelector<HTMLElement>(ACTIVE);
    bar.classList.add('has-glider');
    if (!active || !active.offsetWidth) { bar.style.setProperty('--go', '0'); return; }
    bar.style.setProperty('--gx', `${active.offsetLeft}px`);
    bar.style.setProperty('--gy', `${active.offsetTop}px`);
    bar.style.setProperty('--gw', `${active.offsetWidth}px`);
    bar.style.setProperty('--gh', `${active.offsetHeight}px`);
    bar.style.setProperty('--go', '1');
    // Slide only once it has been placed, so a new page doesn't sweep in from the left edge
    if (!bar.classList.contains('glider-ready')) requestAnimationFrame(() => requestAnimationFrame(() => bar.classList.add('glider-ready')));
    // Keep the open section in view in a bar that scrolls sideways (phones), only when it changes, so the bar never
    // jumps back while someone is scrolling it
    const changed = lastActive.get(bar) !== active;
    lastActive.set(bar, active);
    if (changed && bar.scrollWidth > bar.clientWidth + 4) {
      const left = active.offsetLeft - (bar.clientWidth - active.offsetWidth) / 2;
      bar.scrollTo({ left, behavior: reduced ? 'auto' : 'smooth' });
    }
  };
  let frame = 0;
  const all = () => { frame = 0; document.querySelectorAll<HTMLElement>(GLIDER).forEach(place); };
  const schedule = () => { if (!frame) frame = requestAnimationFrame(all); };
  new MutationObserver(schedule).observe(document.getElementById('root') ?? document.body, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['aria-current', 'aria-selected'],
  });
  addEventListener('resize', schedule, { passive: true });
  // Web fonts change the tab widths once they arrive
  document.fonts?.ready.then(schedule);
  schedule();
}

/** Main buttons lean a few pixels toward the pointer */
const MAGNET = '.button.primary, .quick-action, .app-dl-btn';
function magnet(event: PointerEvent) {
  const el = (event.target as Element | null)?.closest<HTMLElement>(MAGNET);
  if (!el || (el as HTMLButtonElement).disabled) return;
  const rect = el.getBoundingClientRect();
  const dx = (event.clientX - rect.left) / rect.width - 0.5;
  const dy = (event.clientY - rect.top) / rect.height - 0.5;
  el.style.setProperty('--mag-x', `${(dx * 6).toFixed(1)}px`);
  el.style.setProperty('--mag-y', `${(dy * 4).toFixed(1)}px`);
}
function magnetOut(event: PointerEvent) {
  const el = (event.target as Element | null)?.closest<HTMLElement>(MAGNET);
  if (!el || el.contains(event.relatedTarget as Node | null)) return;
  el.style.removeProperty('--mag-x');
  el.style.removeProperty('--mag-y');
}

/** Cards marked data-tilt turn gently toward the pointer, like a card held in the hand */
let tiltFrame = 0;
function tilt(event: PointerEvent) {
  if (tiltFrame) return;
  tiltFrame = requestAnimationFrame(() => {
    tiltFrame = 0;
    const el = (event.target as Element | null)?.closest<HTMLElement>('[data-tilt]');
    if (!el) return;
    // Not while the pointer is on a control inside the card, so menus and buttons stay still
    if ((event.target as Element).closest('select, input, button')) { el.style.transform = ''; return; }
    const rect = el.getBoundingClientRect();
    const x = (event.clientX - rect.left) / rect.width - 0.5;
    const y = (event.clientY - rect.top) / rect.height - 0.5;
    el.style.transform = `perspective(1200px) rotateX(${(-y * 3).toFixed(2)}deg) rotateY(${(x * 4).toFixed(2)}deg)`;
  });
}
function tiltOut(event: PointerEvent) {
  const el = (event.target as Element | null)?.closest<HTMLElement>('[data-tilt]');
  if (el && !el.contains(event.relatedTarget as Node | null)) el.style.transform = '';
}

/** A burst of sparkles from a pressed main button */
const SPARKLE_COLOURS = ['#38bdf8', '#0ea5e9', '#7c3aed', '#a78bfa', '#34d399', '#fbbf24'];
function sparkle(event: MouseEvent) {
  if (reduced || !event.isTrusted || event.detail === 0) return;
  const el = (event.target as Element | null)?.closest<HTMLElement>('.button.primary, .quick-action');
  if (!el || (el as HTMLButtonElement).disabled) return;
  for (let i = 0; i < 12; i++) {
    const dot = document.createElement('span');
    dot.className = 'sparkle';
    dot.setAttribute('aria-hidden', 'true');
    dot.style.left = `${event.clientX}px`;
    dot.style.top = `${event.clientY}px`;
    dot.style.background = SPARKLE_COLOURS[i % SPARKLE_COLOURS.length];
    document.body.appendChild(dot);
    const angle = (Math.PI * 2 * i) / 12 + Math.random() * 0.4;
    const distance = 26 + Math.random() * 30;
    dot.animate(
      [
        { transform: 'translate(0, 0) scale(1)', opacity: 1 },
        { transform: `translate(${Math.cos(angle) * distance}px, ${Math.sin(angle) * distance - 10}px) scale(0.2)`, opacity: 0 },
      ],
      { duration: 550 + Math.random() * 200, easing: 'cubic-bezier(0.2, 0.7, 0.3, 1)' },
    ).onfinish = () => dot.remove();
  }
}

/** Balances and totals pop when their value changes */
const POP = '.total, .kpi strong, .mycard-balance strong, .hero-wallet .balances strong, .quick-result, .coin-price';
function valuePops() {
  if (reduced) return;
  const popped = new Set<HTMLElement>();
  let frame = 0;
  new MutationObserver(records => {
    for (const record of records) {
      if (record.type !== 'characterData') continue;
      const el = record.target.parentElement?.closest<HTMLElement>(POP);
      if (el) popped.add(el);
    }
    if (popped.size && !frame) frame = requestAnimationFrame(() => {
      frame = 0;
      for (const el of popped) {
        el.classList.remove('value-pop');
        void el.offsetWidth;
        el.classList.add('value-pop');
        setTimeout(() => el.classList.remove('value-pop'), 600);
      }
      popped.clear();
    });
  }).observe(document.getElementById('root') ?? document.body, { characterData: true, subtree: true });
}

/**
 * Keyboard: Alt + 1…9 opens a section of the top menu (holding Alt shows the numbers), and the arrow keys move
 * between tabs in a tab bar.
 */
function keyboard() {
  const sections = () => [...document.querySelectorAll<HTMLButtonElement>('.nav > button')];
  const number = () => sections().forEach((b, i) => { if (i < 9) b.dataset.key = String(i + 1); });
  new MutationObserver(number).observe(document.getElementById('root') ?? document.body, { childList: true, subtree: true });
  number();
  addEventListener('keydown', event => {
    if (event.key === 'Alt') document.body.classList.add('show-keys');
    if (event.altKey && !event.ctrlKey && !event.metaKey && /^Digit[1-9]$/.test(event.code)) {
      const target = sections()[Number(event.code.slice(5)) - 1];
      if (target) { event.preventDefault(); target.click(); target.focus({ preventScroll: true }); }
      return;
    }
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const current = (event.target as Element | null)?.closest<HTMLButtonElement>('[role="tablist"] > button, .admin-nav > button, .nav > button');
    if (!current?.parentElement) return;
    const buttons = [...current.parentElement.querySelectorAll<HTMLButtonElement>(':scope > button:not(:disabled)')];
    const next = buttons[(buttons.indexOf(current) + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length];
    if (next) { event.preventDefault(); next.focus(); next.click(); }
  });
  addEventListener('keyup', event => { if (event.key === 'Alt') document.body.classList.remove('show-keys'); });
  addEventListener('blur', () => document.body.classList.remove('show-keys'));
}

/** A mouse wheel scrolls a tab bar that overflows sideways */
function wheelScroll(event: WheelEvent) {
  const bar = (event.target as Element | null)?.closest<HTMLElement>('.nav, .admin-nav, .tabs');
  if (!bar || Math.abs(event.deltaY) <= Math.abs(event.deltaX) || bar.scrollWidth <= bar.clientWidth + 2) return;
  event.preventDefault();
  bar.scrollLeft += event.deltaY;
}

function start() {
  document.addEventListener('pointerdown', ripple, { passive: true });
  document.addEventListener('click', sparkle, { passive: true });
  if (finePointer) {
    document.addEventListener('pointermove', spotlight, { passive: true });
    if (!reduced) {
      document.addEventListener('pointermove', magnet, { passive: true });
      document.addEventListener('pointerout', magnetOut, { passive: true });
      document.addEventListener('pointermove', tilt, { passive: true });
      document.addEventListener('pointerout', tiltOut, { passive: true });
    }
    document.addEventListener('wheel', wheelScroll, { passive: false });
  }
  scrollEffects();
  revealOnScroll();
  gliders();
  valuePops();
  keyboard();
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
else start();
