/**
 * Page-wide touches that match lyrcloud.com: a ripple on every button press, a soft spotlight that follows the
 * pointer across cards, a scroll progress bar, a top bar that firms up once the page scrolls, cards that rise
 * into view and a back-to-top button. Everything is delegated from the document, so it works on whatever React
 * renders later, and nothing here changes React's own nodes except short-lived ripple spans.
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

function start() {
  document.addEventListener('pointerdown', ripple, { passive: true });
  if (finePointer) document.addEventListener('pointermove', spotlight, { passive: true });
  scrollEffects();
  revealOnScroll();
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
else start();
