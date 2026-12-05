import { useId } from 'react';

/** The Lyrpay mark: an L whose foot sends money up and away. Same drawing as public/favicon.svg. */
export function LogoMark({ size = 32 }: { size?: number }) {
  const id = useId();
  return (
    <svg className="logo-mark" viewBox="0 0 64 64" width={size} height={size} aria-hidden="true">
      <defs>
        <linearGradient id={`${id}bg`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#7c3aed" />
          <stop offset="0.55" stopColor="#0ea5e9" />
          <stop offset="1" stopColor="#38bdf8" />
        </linearGradient>
        <linearGradient id={`${id}shine`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#fff" stopOpacity="0.18" />
          <stop offset="1" stopColor="#fff" stopOpacity="0" />
        </linearGradient>
      </defs>
      <rect width="64" height="64" rx="18" fill={`url(#${id}bg)`} />
      <path d="M4 22C16 10 40 6 60 14V0H4z" fill={`url(#${id}shine)`} />
      <path d="M22 15v26a6 6 0 0 0 6 6h16" fill="none" stroke="#fff" strokeWidth="7" strokeLinecap="round" strokeLinejoin="round" />
      <path className="logo-arrow" d="M33 31l13-13M37 17.5h9.5V27" fill="none" stroke="#fff" strokeWidth="5" strokeLinecap="round" strokeLinejoin="round" opacity="0.92" />
    </svg>
  );
}

export default function Logo({ size = 32, large = false }: { size?: number; large?: boolean }) {
  return (
    <a href="/" className={`brand${large ? ' brand-large' : ''}`} aria-label="Lyrpay home">
      <LogoMark size={size} />
      <span className="wordmark">Lyr<span>pay</span></span>
    </a>
  );
}

/** The standard wallet icon (a billfold with its clasp), drawn in the text colour so it fits any button. */
export function WalletIcon({ size = 18 }: { size?: number }) {
  return (
    <svg className="wallet-icon" viewBox="0 0 24 24" width={size} height={size} aria-hidden="true" fill="none"
      stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1" />
      <path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4" />
    </svg>
  );
}

const IN_APP = typeof navigator !== 'undefined' && /LyrpayApp/.test(navigator.userAgent);

/** The Android app's download, near the top of every page (hidden inside the app itself). */
export function GetAppButton({ compact = false }: { compact?: boolean }) {
  if (IN_APP) return null;
  return (
    <a className={`app-dl-btn${compact ? ' compact' : ''}`} href="/app" title="Get the Lyrpay Android app">
      <span aria-hidden="true">📱</span><span className="get-app-label">Get the app</span>
    </a>
  );
}

/** A slim banner above the home page with the app download. */
export function AppBanner() {
  if (IN_APP) return null;
  return (
    <a className="app-banner" href="/app">
      <span aria-hidden="true">📱</span> <b>Lyrpay for Android</b> <span className="muted-on-color">Your wallet in your pocket, free.</span>
      <span className="app-banner-cta">Get the app →</span>
    </a>
  );
}

export function SiteFooter() {
  return (
    <footer className="site-footer">
      <span className="site-footer-brand"><LogoMark size={16} />© {new Date().getFullYear()} Lyrpay</span>
      <a href="/terms.html">Terms</a>
      <a href="/privacy.html">Privacy</a>
      <span>Powered by Lyrcloud</span>
    </footer>
  );
}
