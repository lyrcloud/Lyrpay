import { useEffect, useRef, useState } from 'react';
import { api, ApiError, type Profile, type Statement } from '../lib/api';
import { currentUser, signOut } from '../lib/auth';
import { COUNTRIES, currencyName, currencyOf, flag, formatMoney, guessCountry } from '../lib/format';
import Admin from './Admin';
import Business from './Business';
import Cards from './Cards';
import Rewards from './Rewards';
import { forgetReferral, pendingReferral } from '../lib/referral';
import LiveMarkets, { Ticker } from './LiveMarkets';
import Logo, { GetAppButton, SiteFooter, WalletIcon } from './Logo';
import { AddBank, AddMoney, CardsAndBanks, Convert, CurrencySelect, LinkMethod, SendMoney, Withdraw } from './MoneyActions';
import { Activity, Connections, SendAbroad, TrackPayment } from './Panels';
import { QrScanner, RequestMoney, RequestPay, scanFromPath, type Scanned } from './Requests';
import Verify from './Verify';

type Tab = 'wallet' | 'cards' | 'rewards' | 'business' | 'markets' | 'connect' | 'admin';
const TABS: Tab[] = ['wallet', 'cards', 'rewards', 'business', 'markets', 'connect', 'admin'];
const TAB_ICON: Record<Tab, React.ReactNode> = {
  wallet: <WalletIcon />, cards: '💳', rewards: '🎁', business: '🏢', markets: '📈', connect: '🔗', admin: '',
};
const TAB_LABEL: Record<Tab, string> = {
  wallet: 'Wallet', cards: 'Card', rewards: 'Rewards', business: 'Business', markets: 'Markets', connect: 'Connections', admin: '★ Admin',
};
type Action = 'add' | 'send' | 'request' | 'convert' | 'withdraw' | 'bank' | 'card' | 'abroad';
const MAIN_ACTIONS: Action[] = ['add', 'withdraw'];
const MORE_ACTIONS: Action[] = ['send', 'request', 'convert'];
const ACTION_ICON: Record<Action, string> = { add: '＋', send: '↗', request: '↙', convert: '⇄', withdraw: '↓', bank: '🏦', card: '💳', abroad: '🌍' };
const ACTION_LABEL: Record<Action, string> = { add: 'Add money', send: 'Send', request: 'Request', convert: 'Convert', withdraw: 'Withdraw', bank: 'Add a bank', card: 'Add a card', abroad: 'Send cash abroad' };
// A request or someone's code opened from a QR (lyrpay.com/r/… or /to/…), kept through sign-in by App
export const SCAN_KEY = 'lyrpay_scan';
const pendingScan = (): Scanned | null => {
  const fromPath = scanFromPath();
  if (fromPath) return fromPath;
  try {
    const saved = sessionStorage.getItem(SCAN_KEY);
    return saved ? scanFromPath(saved) : null;
  } catch {
    return null;
  }
};

export default function Dashboard({ onSignedOut }: { onSignedOut: () => void }) {
  const user = currentUser();
  const [profile, setProfile] = useState<Profile | null>(null);
  const [statement, setStatement] = useState<Statement>({ balances: {}, transactions: [] });
  const [rates, setRates] = useState<{ rates: Record<string, number>; updated: string }>({ rates: {}, updated: '' });
  const [cardPayments, setCardPayments] = useState(false);
  const [leastTopup, setLeastTopup] = useState(0);
  const [admin, setAdmin] = useState(false);
  // A gift card link (?gift=CODE) opens Rewards with the code filled in
  const [giftCode] = useState(() => new URLSearchParams(location.search).get('gift') ?? '');
  // The tab is kept in the address (lyrpay.com/#admin), so it can be bookmarked and survives a reload
  const [tab, setTabState] = useState<Tab>(() => (giftCode ? 'rewards' : TABS.find(t => `#${t}` === location.hash) ?? 'wallet'));
  const setTab = (next: Tab) => {
    setTabState(next);
    history.replaceState(null, '', next === 'wallet' ? location.pathname : `#${next}`);
  };
  const [opened] = useState(pendingScan);
  const [action, setAction] = useState<Action | null>(opened?.kind === 'payee' ? 'send' : null);
  const [scanning, setScanning] = useState(false);
  const [openRequest, setOpenRequest] = useState(opened?.kind === 'request' ? opened.id : '');
  const [sendTo, setSendTo] = useState(opened?.kind === 'payee' ? opened.to : '');
  const [incoming, setIncoming] = useState(0);
  const [requestsChanged, setRequestsChanged] = useState(0);
  useEffect(() => {
    if (!opened) return;
    try { sessionStorage.removeItem(SCAN_KEY); } catch { /* storage unavailable */ }
    history.replaceState(null, '', '/');
  }, []);
  useEffect(() => {
    api.requests().then(r => setIncoming(r.incoming.filter(x => x.status === 'open').length)).catch(() => {});
  }, [openRequest, action, requestsChanged]);
  const onScanned = (found: Scanned) => {
    setScanning(false);
    setTabState('wallet');
    if (found.kind === 'request') {
      setOpenRequest(found.id);
      scrollTo({ top: 0, behavior: 'smooth' });
    } else {
      setSendTo(found.to);
      openAction('send');
    }
  };
  // Each task opens as one sheet over the wallet; focus goes back to the button that opened it
  const opener = useRef<HTMLElement | null>(null);
  const openAction = (next: Action) => {
    if (!action) opener.current = document.activeElement as HTMLElement | null;
    setAction(next);
  };
  const closeAction = () => {
    setAction(null);
    opener.current?.focus();
  };
  useEffect(() => {
    if (!action) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') closeAction(); };
    const { overflow } = document.body.style;
    document.body.style.overflow = 'hidden';
    addEventListener('keydown', onKey);
    return () => { document.body.style.overflow = overflow; removeEventListener('keydown', onKey); };
  }, [action]);
  const scan = () => { setAction(null); setScanning(true); };
  // Done: close the sheet and say so at the top of the wallet
  const finished = (text: string) => {
    closeAction();
    setNotice(text);
    scrollTo({ top: 0, behavior: 'smooth' });
  };
  // A receipt email's "Track it" link (lyrpay.com/?tx=<id>) opens that line's details
  const [openTx] = useState(() => new URLSearchParams(location.search).get('tx') ?? '');
  // A receipt's "Track it live" link (lyrpay.com/?track=LP-...) opens that payment's live tracker
  const [trackNumber] = useState(() => new URLSearchParams(location.search).get('track') ?? '');
  const [notice, setNotice] = useState('');
  const [linkedCount, setLinkedCount] = useState(0); // a new card or bank reloads the list
  const [error, setError] = useState('');

  const home = profile?.currency || 'USD';
  const currencies = Object.keys(rates.rates).length ? Object.keys(rates.rates).sort() : [home];

  const leave = () => {
    signOut();
    onSignedOut();
  };

  useEffect(() => {
    api.config().then(c => { setCardPayments(c.cardPayments); setLeastTopup(Number(c.topupLeastUsd) || 0); }).catch(() => {});
    api.me().then(async ({ profile, admin, ...rest }) => {
      setStatement(rest);
      setAdmin(admin);
      if (rest.frozen) setError("Your account is on hold, so money can't move right now. Please contact Lyrpay support.");
      if (!admin) setTabState(t => (t === 'admin' ? 'wallet' : t));
      // Signed up through a friend's link: record the referral once
      const referral = pendingReferral();
      if (referral) {
        api.claimReferral(referral)
          .then(r => setNotice(`Welcome! You joined through ${r.referrer || 'a friend'}'s invite.`))
          .catch(() => {})
          .finally(forgetReferral);
      }
      // First visit: home country and currency from the browser
      if (!profile.country) {
        const country = guessCountry();
        profile = (await api.updateProfile({ country, currency: currencyOf(country) })).profile;
      }
      setProfile(profile);
    }).catch(err => (err instanceof ApiError && err.status === 401 ? leave() : setError(err.message)));

    // Back from Stripe Checkout, PayPal or dLocal (?topup=dlocal_<reference>)
    const params = new URLSearchParams(location.search);
    const topup = params.get('topup');
    // Back from adding a bank account (Plaid or Stripe)
    const payouts = params.get('payouts');
    if (payouts) {
      history.replaceState(null, '', '/');
      if (payouts === 'done') setNotice('Bank details received. Tap Withdraw to use your bank.');
      else setAction('withdraw');
    }
    // Back from saving a card or linking a bank at Stripe
    const linked = params.get('linked');
    if (linked) {
      history.replaceState(null, '', '/');
      setNotice(linked === 'card' ? 'Card saved. Add money with one tap.' : linked === 'bank' ? 'Bank linked. You can add money from it now.' : 'Nothing was saved.');
    }
    if (topup) {
      history.replaceState(null, '', '/');
      // PayPal returns with ?topup=paypal&token=<order id>
      const reference = topup === 'paypal' ? `paypal_${params.get('token') ?? ''}` : topup;
      if (topup === 'cancelled') setNotice('Payment cancelled. Nothing was charged.');
      else api.confirmTopup(reference).then(({ amount, currency, bonus, couponNote, pending, provider, ...result }) => {
        setStatement(result);
        if (pending && provider === 'dLocal') return setNotice(`We'll add ${formatMoney(amount, currency)} as soon as dLocal confirms your payment. Cash and bank payments can take up to 3 days.`);
        if (pending) return setNotice(`${formatMoney(amount, currency)} is on its way from your bank. It usually reaches your balance within 4 business days.`);
        const extra = Number(bonus) > 0 ? ` plus a ${formatMoney(bonus, currency)} promo bonus 🎉` : couponNote ? ` (${couponNote})` : '';
        setNotice(`${formatMoney(amount, currency)} added to your balance${extra}.`);
      }).catch(err => setError(err.message));
    }
    if (giftCode) history.replaceState(null, '', '/#rewards');
  }, []);

  useEffect(() => {
    api.rates(home).then(setRates).catch(() => {});
  }, [home]);

  const setHome = async (fields: Partial<Pick<Profile, 'currency' | 'country'>>) => {
    try {
      setProfile((await api.updateProfile(fields)).profile);
    } catch (err) {
      setError((err as Error).message);
    }
  };

  // Everything held, valued in the home currency at today's rates
  const total = Object.entries(statement.balances).reduce(
    // The home currency counts as is, so the total is right even before (or without) the rates
    (sum, [code, amount]) => sum + (code === home ? Number(amount) : rates.rates[code] ? Number(amount) / rates.rates[code] : 0), 0,
  );

  const shared = { currencies, balances: statement.balances, home, onStatement: setStatement, onNotice: setNotice };
  const inSheet = { ...shared, onNotice: finished };
  const linkedOne = (text: string) => { setLinkedCount(n => n + 1); finished(text); };

  return (
    <div className="shell">
      <header className="topbar">
        <Logo />
        <nav className="nav" aria-label="Sections">
          {TABS.filter(t => t !== 'admin' || admin).map(t => (
            <button key={t} aria-current={tab === t} onClick={() => setTab(t)} className={t === 'admin' ? 'nav-admin' : ''}>
              {TAB_ICON[t] && <span className="nav-icon" aria-hidden="true">{TAB_ICON[t]}</span>}{TAB_LABEL[t]}
            </button>
          ))}
        </nav>
        <GetAppButton compact />
        <div className="account">
          {user?.picture ? <img src={user.picture} alt="" className="avatar" /> : <span className="avatar">{(profile?.name || user?.name || '?')[0]?.toUpperCase()}</span>}
          <span className="account-name">{profile?.name || user?.email || user?.phone}</span>
          <button className="link" onClick={leave}>Sign out</button>
        </div>
      </header>
      <Ticker />

      <main className={`main${tab === 'admin' ? ' main-wide' : ''}`} key={tab}>
        {notice && <div className="toast" role="status">{notice}<button className="link" onClick={() => setNotice('')}>Dismiss</button></div>}
        {error && <div className="toast toast-error" role="alert">{error}<button className="link" onClick={() => setError('')}>Dismiss</button></div>}

        {tab === 'wallet' && (
          <div className="wallet-layout">
            {openRequest && (
              <RequestPay id={openRequest} balances={statement.balances} onStatement={setStatement} onNotice={setNotice}
                onChanged={() => setRequestsChanged(n => n + 1)} onClose={() => setOpenRequest('')} key={openRequest} />
            )}

            <section className="card hero hero-wallet glow" data-tilt>
              <div className="hero-summary">
                <div className="hero-head">
                  <span className="muted">Total balance</span>
                  <div className="home-pickers">
                    <select value={profile?.country ?? ''} onChange={e => setHome({ country: e.target.value, currency: currencyOf(e.target.value) })} aria-label="Country">
                      {COUNTRIES.map(c => <option key={c.code} value={c.code}>{flag(c.code)} {c.name}</option>)}
                    </select>
                    <CurrencySelect value={home} onChange={currency => setHome({ currency })} options={currencies} label="Home currency" />
                  </div>
                </div>
                <p className="total">{profile ? formatMoney(total, home) : '…'}</p>
                <div className="main-actions" role="group" aria-label="Add or withdraw money">
                  {MAIN_ACTIONS.map(a => (
                    <button key={a} type="button" className="main-action" onClick={() => openAction(a)}>
                      <span aria-hidden="true">{ACTION_ICON[a]}</span>{ACTION_LABEL[a]}
                    </button>
                  ))}
                </div>
                <div className="quick-actions" role="group" aria-label="More">
                  {MORE_ACTIONS.map(a => (
                    <button key={a} type="button" className="quick-action" onClick={() => openAction(a)}>
                      <span className="quick-icon" aria-hidden="true">{ACTION_ICON[a]}</span>
                      <span>{ACTION_LABEL[a]}</span>
                      {a === 'request' && incoming > 0 && <span className="quick-badge" aria-label={`${incoming} waiting`}>{incoming}</span>}
                    </button>
                  ))}
                  <button type="button" className="quick-action" onClick={scan}>
                    <span className="quick-icon" aria-hidden="true">⌗</span>
                    <span>Scan</span>
                  </button>
                </div>
              </div>
              <ul className="balances">
                {Object.entries(statement.balances).map(([code, amount]) => (
                  <li key={code} style={{ ['--hue' as string]: String([...code].reduce((h, c) => h * 31 + c.charCodeAt(0), 7) % 360) }}>
                    <span className="code">{code}</span>
                    <span className="muted">{currencyName(code)}</span>
                    <strong>{formatMoney(amount, code)}</strong>
                  </li>
                ))}
                {!Object.keys(statement.balances).length && <li className="muted balances-empty">Your balances in each currency will show here.</li>}
              </ul>
            </section>

            <Verify onNotice={setNotice} />

            <button type="button" className="card abroad" onClick={() => openAction('abroad')}>
              <span className="abroad-icon" aria-hidden="true">{ACTION_ICON.abroad}</span>
              <span className="abroad-text"><strong>Send cash abroad</strong><span className="muted">With Ria or Western Union, on their websites</span></span>
              <span aria-hidden="true">›</span>
            </button>

            <div className="wallet-row">
              <CardsAndBanks key={linkedCount} onAddCard={() => openAction('card')} onAddBank={() => openAction('bank')} onNotice={setNotice} />

              <section className="card activity-card">
                <h2>Activity</h2>
                <TrackPayment initial={trackNumber} />
                <Activity transactions={statement.transactions} openId={openTx} />
              </section>
            </div>
          </div>
        )}

        {tab === 'cards' && <Cards balances={statement.balances} />}
        {tab === 'rewards' && <Rewards {...shared} giftCode={giftCode} />}
        {tab === 'business' && <Business {...shared} country={profile?.country ?? ''} />}
        {tab === 'markets' && <section className="card"><LiveMarkets home={home} key={home} /></section>}
        {tab === 'admin' && admin && <Admin />}
        {tab === 'connect' && <section className="card"><h2>Connections</h2><Connections /></section>}
      </main>
      {action && tab === 'wallet' && (
        <div className="sheet-backdrop" onClick={closeAction}>
          <div className="sheet money-sheet" role="dialog" aria-modal="true" aria-label={ACTION_LABEL[action]} onClick={e => e.stopPropagation()}>
            <button className="sheet-close" onClick={closeAction} aria-label="Close">×</button>
            <h2>{ACTION_LABEL[action]}</h2>
            {action === 'add' && <AddMoney {...inSheet} cardPayments={cardPayments} leastUsd={leastTopup} rates={rates.rates} />}
            {action === 'withdraw' && <Withdraw {...inSheet} enabled={cardPayments} />}
            {action === 'card' && <LinkMethod kind="card" onDone={linkedOne} />}
            {action === 'abroad' && <SendAbroad />}
            {action === 'bank' && <AddBank {...inSheet} onNotice={linkedOne} />}
            {action === 'send' && <SendMoney {...inSheet} initialTo={sendTo} onScan={scan} key={sendTo} />}
            {action === 'request' && (
              <RequestMoney {...shared} onScan={scan}
                onOpenRequest={id => { closeAction(); setOpenRequest(id); scrollTo({ top: 0, behavior: 'smooth' }); }} />
            )}
            {action === 'convert' && <Convert {...inSheet} />}
          </div>
        </div>
      )}
      {scanning && <QrScanner onResult={onScanned} onClose={() => setScanning(false)} />}
      <SiteFooter />
    </div>
  );
}
