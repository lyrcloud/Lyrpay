import { useEffect, useState } from 'react';
import { ApiError, api, type BankDetails, type MoneyRoute, type MoneyRoutes, type Payouts, type Statement, type TopUpMethod, type WiseAccountType, type WiseInfo } from '../lib/api';
import { useCopy } from './Rewards';
import { countryName, currencyName, formatMoney } from '../lib/format';
import { WalletIcon } from './Logo';

type Props = {
  currencies: string[];
  balances: Record<string, string>;
  home: string;
  onStatement: (statement: Statement) => void;
  onNotice: (text: string) => void;
};

export function CurrencySelect({ value, onChange, options, label = 'Currency' }: {
  value: string; onChange: (code: string) => void; options: string[]; label?: string;
}) {
  return (
    <select value={value} onChange={e => onChange(e.target.value)} aria-label={label}>
      {options.map(code => <option key={code} value={code}>{code} · {currencyName(code)}</option>)}
    </select>
  );
}

function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = (action: () => Promise<void>) => async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

const ICON: Record<MoneyRoute['kind'], React.ReactNode> = { bank: '🏦', card: '💳', wallet: <WalletIcon size={20} />, local: '📱', crypto: '🪙', paylater: '🗓️' };
const routeKey = (r: MoneyRoute) => `${r.id}|${r.currency}`;

/** Ways to add or withdraw, best first: the recommendation stands out, the rest fold away after the top three */
function RouteList({ routes, chosen, onChoose, label }: {
  routes: MoneyRoute[]; chosen: string; onChoose: (key: string) => void; label: string;
}) {
  const [all, setAll] = useState(false);
  const chosenAt = routes.findIndex(r => routeKey(r) === chosen);
  const shown = all ? routes : routes.slice(0, Math.max(3, chosenAt + 1));
  return (
    <div className="routes" role="radiogroup" aria-label={label}>
      {shown.map(r => {
        const key = routeKey(r);
        const on = key === chosen;
        return (
          <button key={key} type="button" role="radio" aria-checked={on} className={`route${r.recommended ? ' best' : ''}`}
            onClick={() => onChoose(key)}>
            <span className="route-icon" aria-hidden="true">{ICON[r.kind] ?? '•'}</span>
            <span className="route-main">
              <span className="route-title">
                {r.title}
                {r.recommended && <span className="route-badge">Best for you</span>}
              </span>
              <span className="route-meta">{r.speed} · {r.fee} · {r.provider}</span>
              {on && (r.why || r.detail) && <span className="route-why">{[r.why && `${r.why}.`, r.detail].filter(Boolean).join(' ')}</span>}
            </span>
          </button>
        );
      })}
      {routes.length > shown.length && (
        <button type="button" className="link align-start" onClick={() => setAll(true)}>
          More ways ({routes.length - shown.length})
        </button>
      )}
    </div>
  );
}

/** Ranked ways for the person, fetched a moment after the currency or amount stops changing */
function useRoutes(direction: 'add' | 'withdraw', currency: string, amount: string, home: string) {
  const [routes, setRoutes] = useState<MoneyRoutes | null>(null);
  const [chosen, setChosen] = useState('');
  useEffect(() => {
    if (!currency) return;
    const ask = setTimeout(() => api.moneyRoutes(direction, currency, Number(amount) ? amount : '')
      .then(found => {
        setRoutes(found);
        // Keep what the person picked if it's still offered; otherwise follow the recommendation
        setChosen(current => (found.routes.some(r => routeKey(r) === current) ? current : found.routes[0] ? routeKey(found.routes[0]) : ''));
      })
      .catch(() => setRoutes({ direction, country: '', home, currency, routes: [] })), 350);
    return () => clearTimeout(ask);
  }, [direction, currency, amount, home]);
  const route = routes?.routes.find(r => routeKey(r) === chosen) ?? null;
  return { routes, chosen, setChosen, route };
}

function checkoutMethod(route: MoneyRoute): TopUpMethod {
  return route.id === 'paypal' ? 'paypal' : route.id === 'dlocal' ? 'dlocal' : 'stripe';
}

/** The Stripe local method a route stands for (stripe_local:wechat_pay → wechat_pay), '' for cards and the rest */
function localMethod(route: MoneyRoute) {
  return route.id.startsWith('stripe_local:') ? route.id.slice('stripe_local:'.length) : '';
}

function continueText(route: MoneyRoute | null, busy: boolean) {
  if (!route) return 'Continue';
  if (route.id === 'wise_bank') return 'Show bank details';
  const where = route.id === 'card' ? 'card payment' : route.id === 'paypal' ? 'PayPal' : route.id === 'dlocal' ? 'dLocal' : route.title;
  return busy ? `Opening ${where}…` : `Continue to ${where}`;
}

export function AddMoney({ currencies, home, cardPayments, onStatement, onNotice }: Props & { cardPayments: boolean }) {
  const [amount, setAmount] = useState('');
  const [currency, setCurrency] = useState(home);
  const [promo, setPromo] = useState('');
  const [promoOpen, setPromoOpen] = useState(false);
  const [bonus, setBonus] = useState<{ text: string; ok: boolean } | null>(null);
  const [bank, setBank] = useState(false);
  const { busy, error, run } = useAction();
  const { routes, chosen, setChosen, route } = useRoutes('add', currency, amount, home);
  useEffect(() => setCurrency(home), [home]);
  const byBank = route?.id === 'wise_bank';

  // Shows the bonus a promo code adds, a moment after typing stops
  useEffect(() => {
    setBonus(null);
    if (!promo.trim() || !Number(amount)) return;
    const timer = setTimeout(() => {
      api.checkCoupon(promo, amount, currency)
        .then(r => setBonus({ ok: true, text: `+${formatMoney(r.bonus, r.currency)} bonus${r.description ? ` · ${r.description}` : ''}` }))
        .catch(err => setBonus({ ok: false, text: err.message }));
    }, 450);
    return () => clearTimeout(timer);
  }, [promo, amount, currency]);

  const submit = run(async () => {
    if (!route) return;
    if (byBank) {
      setBank(true);
      return;
    }
    const { url } = await api.topup(amount, currency, bonus?.ok ? promo : '', checkoutMethod(route), localMethod(route));
    location.href = url;
  });

  if (bank && route) {
    return <BankTransfer currency={route.currency} amount={amount} wanted={currency} onBack={() => setBank(false)}
      onStatement={onStatement} onNotice={onNotice} />;
  }

  const from = routes?.country ? countryName(routes.country) : '';
  const converted = route && !byBank && route.currency && route.currency !== currency;
  return (
    <form className="form" onSubmit={submit}>
      <div className="amount-row">
        <input inputMode="decimal" placeholder="0.00" required={!byBank} value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
        <CurrencySelect value={currency} onChange={setCurrency} options={currencies} />
      </div>
      {routes === null ? (
        <p className="empty">Finding the best ways to pay…</p>
      ) : routes.routes.length ? (
        <>
          <p className="hint">{from ? `Best ways to add money from ${from}` : 'Ways to add money'}, sorted for you.
            {!routes.country && ' Choose your country at the top of your wallet for local options.'}</p>
          <RouteList routes={routes.routes} chosen={chosen} onChoose={setChosen} label="Add money with" />
        </>
      ) : (
        <p className="empty">{cardPayments ? 'No way to add money is open right now. Try again soon.' : 'Card payments are being switched on. Check back soon.'}</p>
      )}
      {converted && (
        <p className="hint">This is charged in {route.currency} at today's mid-market rate. Your wallet gets the full amount in {currency}.</p>
      )}
      {!byBank && (promoOpen ? (
        <label>Promo code
          <input value={promo} onChange={e => setPromo(e.target.value.toUpperCase())} placeholder="e.g. WELCOME10" autoComplete="off" spellCheck={false} />
          {bonus && <span className={bonus.ok ? 'promo-ok' : 'promo-bad'}>{bonus.text}</span>}
        </label>
      ) : (
        <button type="button" className="link align-start" onClick={() => setPromoOpen(true)}>Have a promo code?</button>
      ))}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy || !route}>{continueText(route, busy)}</button>
    </form>
  );
}

/** Lyrpay's own bank details on Wise, in the currency the person sends, with their personal reference */
function BankTransfer({ currency, amount, wanted, onBack, onStatement, onNotice }: {
  currency: string; amount: string; wanted: string; onBack: () => void;
  onStatement: (statement: Statement) => void; onNotice: (text: string) => void;
}) {
  const [details, setDetails] = useState<BankDetails | null>(null);
  const [send, setSend] = useState(currency);
  const [option, setOption] = useState(0);
  const [loadError, setLoadError] = useState('');
  const { copied, copy } = useCopy();
  const { busy, error, run } = useAction();

  useEffect(() => {
    setLoadError('');
    api.bankDetails(send).then(found => { setDetails(found); setOption(0); }).catch(err => setLoadError(err.message));
  }, [send]);

  const check = run(async () => {
    const result = await api.checkBankTransfer();
    onStatement(result);
    onNotice(result.found
      ? 'Your bank transfer arrived and is on your balance.'
      : "Not here yet. We add it as soon as it reaches us, usually within 15 minutes of your bank sending it, and email you a receipt.");
  });

  if (loadError) {
    return (
      <div className="form">
        <p className="error" role="alert">{loadError}</p>
        <button type="button" className="link align-start" onClick={onBack}>← Other ways to pay</button>
      </div>
    );
  }
  if (!details) return <p className="empty">Loading bank details…</p>;
  const shownOption = details.options[option] ?? details.options[0];
  const sum = Number(amount) && send === wanted ? formatMoney(amount, send) : `${send}`;
  const row = (label: string, value: string, strong = false) => (
    <div className={`bank-row${strong ? ' strong' : ''}`} key={label}>
      <dt>{label}</dt>
      <dd>
        <span className="mono">{value}</span>
        <button type="button" className="copy" onClick={() => copy(value)} aria-label={`Copy ${label}`}>
          {copied === value ? 'Copied' : 'Copy'}
        </button>
      </dd>
    </div>
  );

  return (
    <form className="form" onSubmit={check}>
      <button type="button" className="link align-start" onClick={onBack}>← Other ways to pay</button>
      {details.test && <p className="hint"><span className="badge soon">Test mode</span> Wise sandbox: no real money moves.</p>}
      <label>Send in
        <CurrencySelect value={details.currency} onChange={setSend} options={details.currencies} label="Currency to send" />
      </label>
      {details.options.length > 1 && (
        <div className="segmented" role="group" aria-label="From">
          {details.options.map((o, i) => (
            <button key={o.type + i} type="button" aria-pressed={i === option} onClick={() => setOption(i)}>
              {o.type === 'LOCAL' ? `From a ${details.currency} bank` : 'From abroad (SWIFT)'}
            </button>
          ))}
        </div>
      )}
      <ol className="bank-steps">
        <li>Open your bank app and make a transfer of {sum} to the account below.</li>
        <li>Put your reference <strong className="mono">{details.reference}</strong> in the reference or description field. It's how we know the money is yours.</li>
        <li>We add it to your balance in {details.currency} as soon as it arrives. Lyrpay charges no fee; your bank may.</li>
      </ol>
      <dl className="bank-details">
        {row('Reference (required)', details.reference, true)}
        {shownOption?.rows.map(r => row(r.label, r.value))}
      </dl>
      {details.currency !== wanted && (
        <p className="hint">Your wallet gets {details.currency}. Convert it to {wanted} any time in Convert.</p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Checking…' : "I've sent it"}</button>
    </form>
  );
}

export function SendMoney({ balances, onStatement, onNotice, initialTo = '', onScan }: Props & { initialTo?: string; onScan?: () => void }) {
  const held = Object.keys(balances);
  const [to, setTo] = useState(initialTo);
  const [found, setFound] = useState<string | null>(null);
  const [amount, setAmount] = useState('');
  const [currency, setCurrency] = useState(held[0] ?? 'USD');
  const [note, setNote] = useState('');
  const { busy, error, run } = useAction();

  useEffect(() => {
    if (!held.includes(currency) && held[0]) setCurrency(held[0]);
  }, [held.join()]);

  const lookup = run(async () => setFound((await api.recipient(to)).name || to));
  // Scanned someone's QR: look them up straight away
  const [lookupError, setLookupError] = useState('');
  useEffect(() => {
    if (!initialTo) return;
    setTo(initialTo);
    setLookupError('');
    api.recipient(initialTo).then(r => setFound(r.name || initialTo)).catch(err => setLookupError(err.message));
  }, [initialTo]);

  const send = run(async () => {
    const result = await api.transfer(to, amount, currency, note);
    onStatement(result);
    onNotice(`Sent ${formatMoney(amount, currency)} to ${result.sentTo || to}.`);
    setTo('');
    setAmount('');
    setNote('');
    setFound(null);
  });

  if (!held.length) return <p className="empty">Add money first, then you can pay anyone on Lyrpay.</p>;

  return found === null ? (
    <form className="form" onSubmit={lookup}>
      <label>Email or mobile number
        <input required value={to} onChange={e => setTo(e.target.value)} placeholder="name@example.com or +44 7700 900123" />
      </label>
      {(error || lookupError) && <p className="error" role="alert">{error || lookupError}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Looking up…' : 'Continue'}</button>
      {onScan && <button type="button" className="button scan-button" onClick={onScan}>📷 Scan a QR code</button>}
    </form>
  ) : (
    <form className="form" onSubmit={send}>
      <p className="recipient">Paying <strong>{found}</strong> <button type="button" className="link" onClick={() => setFound(null)}>Change</button></p>
      <div className="amount-row">
        <input inputMode="decimal" placeholder="0.00" required value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
        <CurrencySelect value={currency} onChange={setCurrency} options={held} />
      </div>
      <p className="hint">Available: {formatMoney(balances[currency] ?? 0, currency)}</p>
      <label>Note (optional)<input maxLength={140} value={note} onChange={e => setNote(e.target.value)} /></label>
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Sending…' : 'Send now'}</button>
    </form>
  );
}

export function Convert({ currencies, balances, home, onStatement, onNotice }: Props) {
  const held = Object.keys(balances);
  const [source, setSource] = useState(held[0] ?? home);
  const [target, setTarget] = useState(home === (held[0] ?? home) ? (home === 'EUR' ? 'USD' : 'EUR') : home);
  const [amount, setAmount] = useState('');
  const [quote, setQuote] = useState<{ rate: string; receive: string; feeBps: number } | null>(null);
  const { busy, error, run } = useAction();

  useEffect(() => {
    setQuote(null);
    if (!Number(amount) || source === target) return;
    const timer = setTimeout(() => api.quote(source, target, amount).then(setQuote).catch(() => setQuote(null)), 350);
    return () => clearTimeout(timer);
  }, [source, target, amount]);

  const submit = run(async () => {
    const result = await api.convert(source, target, amount);
    onStatement(result);
    onNotice(`Converted ${formatMoney(amount, source)} to ${formatMoney(result.receive, target)}.`);
    setAmount('');
  });

  if (!held.length) return <p className="empty">Add money first, then convert it to any currency.</p>;

  return (
    <form className="form" onSubmit={submit}>
      <label>From
        <div className="amount-row">
          <input inputMode="decimal" placeholder="0.00" required value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
          <CurrencySelect value={source} onChange={setSource} options={held} label="From currency" />
        </div>
      </label>
      <p className="hint">Available: {formatMoney(balances[source] ?? 0, source)}</p>
      <label>To<CurrencySelect value={target} onChange={setTarget} options={currencies} label="To currency" /></label>
      {quote && (
        <p className="quote">
          You get <strong>{formatMoney(quote.receive, target)}</strong>
          <span>1 {source} = {Number(quote.rate).toPrecision(6)} {target} · includes {quote.feeBps / 100}% fee</span>
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy || source === target}>{busy ? 'Converting…' : 'Convert'}</button>
    </form>
  );
}

/** Wise form keys are dotted paths ("address.city"); Wise wants them nested when it refreshes the form */
function nest(flat: Record<string, string>) {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(flat)) {
    if (!value) continue;
    const parts = key.split('.');
    let node = out;
    for (const part of parts.slice(0, -1)) node = (node[part] ??= {}) as Record<string, unknown>;
    node[parts[parts.length - 1]] = value;
  }
  return out;
}

/** The bank details Wise needs for payouts in a currency, as Wise describes them: the form changes per country */
function WiseBankForm({ currency, onSaved, onCancel }: { currency: string; onSaved: (wise: WiseInfo) => void; onCancel?: () => void }) {
  const [types, setTypes] = useState<WiseAccountType[] | null>(null);
  const [type, setType] = useState('');
  const [values, setValues] = useState<Record<string, string>>({});
  const [loadError, setLoadError] = useState('');
  const { busy, error, run } = useAction();

  const load = (details?: unknown) => api.wiseRequirements(currency, details).then(r => {
    setTypes(r.types);
    setType(current => (r.types.some(t => t.type === current) ? current : r.types[0]?.type ?? ''));
  }).catch(err => setLoadError(err.message));

  useEffect(() => {
    setTypes(null);
    setValues({});
    setLoadError('');
    load();
  }, [currency]);

  const chosen = types?.find(t => t.type === type);
  const fields = chosen?.fields.flatMap(f => f.group) ?? [];

  const change = (key: string, value: string, refresh?: boolean) => {
    const next = { ...values, [key]: value };
    setValues(next);
    if (refresh) {
      const { accountHolderName, ...rest } = next;
      load({ type, accountHolderName, details: nest(rest) });
    }
  };

  const save = run(async () => {
    const picked: Record<string, string> = {};
    for (const field of fields) {
      const value = values[field.key] ?? (field.valuesAllowed?.length && field.required ? field.valuesAllowed[0].key : '');
      if (value) picked[field.key] = value;
    }
    onSaved((await api.wiseRecipient(currency, type, picked)).wise);
  });

  if (loadError) return <p className="error" role="alert">{loadError}</p>;
  if (!types) return <p className="empty">Loading Wise's form…</p>;
  if (!types.length) return <p className="empty">Wise can't pay out in {currency} yet.</p>;

  return (
    <form className="form" onSubmit={save}>
      <p className="hint">Your {currency} bank account. Wise keeps the details and pays it; Lyrpay only keeps a label.</p>
      {types.length > 1 && (
        <div className="segmented" role="group" aria-label="Kind of account">
          {types.map(t => (
            <button key={t.type} type="button" aria-pressed={t.type === type} onClick={() => setType(t.type)}>{t.title}</button>
          ))}
        </div>
      )}
      {fields.map(field => {
        const value = values[field.key] ?? '';
        const options = field.valuesAllowed ?? [];
        return (
          <label key={field.key}>{field.name}{field.required ? '' : ' (optional)'}
            {options.length ? (
              <select value={value || (field.required ? options[0].key : '')} required={field.required}
                onChange={e => change(field.key, e.target.value, field.refreshRequirementsOnChange)}>
                {!field.required && <option value="">—</option>}
                {options.map(o => <option key={o.key} value={o.key}>{o.name}</option>)}
              </select>
            ) : (
              <input type={field.type === 'date' ? 'date' : 'text'} value={value} required={field.required}
                placeholder={field.example ?? ''} pattern={field.validationRegexp ?? undefined}
                minLength={field.minLength ?? undefined} maxLength={field.maxLength ?? undefined} autoComplete="off"
                onChange={e => change(field.key, e.target.value)}
                onBlur={e => field.refreshRequirementsOnChange && change(field.key, e.target.value, true)} />
            )}
          </label>
        );
      })}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Saving with Wise…' : 'Save bank account'}</button>
      {onCancel && <button type="button" className="link" onClick={onCancel}>Cancel</button>}
    </form>
  );
}

/** Withdrawals through Wise: from any balance, to a bank account in that currency, after Wise's fee */
function WiseWithdraw({ balances, onStatement, onNotice, wise, onWise, start }: Props & {
  wise: WiseInfo; onWise: (wise: WiseInfo) => void; start?: string;
}) {
  const held = Object.keys(balances).filter(code => Number(balances[code]) > 0);
  const [currency, setCurrency] = useState((start && held.includes(start) ? start : '') || (held.find(c => wise.accounts[c]) ?? held[0] ?? 'EUR'));
  const [amount, setAmount] = useState('');
  const [editing, setEditing] = useState(false);
  const [quote, setQuote] = useState<{ text: string; ok: boolean } | null>(null);
  const { busy, error, run } = useAction();
  const account = wise.accounts[currency];

  useEffect(() => {
    setQuote(null);
    if (!account || !Number(amount)) return;
    const timer = setTimeout(() => api.wiseQuote(currency, amount)
      .then(q => setQuote({ ok: true, text: `${formatMoney(q.receive, currency)} arrives after Wise's ${formatMoney(q.fee, currency)} fee.${q.notice ? ` ${q.notice}` : ''}` }))
      .catch(err => setQuote({ ok: false, text: err.message })), 450);
    return () => clearTimeout(timer);
  }, [currency, amount, account]);

  const submit = run(async () => {
    const result = await api.withdraw(amount, currency, 'wise');
    onStatement(result);
    onNotice(`${formatMoney(result.withdrawn, result.currency)} is on its way to your bank through Wise. Most transfers arrive within 1–2 business days.`);
    setAmount('');
  });

  if (!held.length) return <p className="empty">Add money first, then withdraw it to your bank in any currency.</p>;
  const convertFirst = start && !held.includes(start) && (
    <p className="hint">You don't hold any {start} yet. Convert to {start} first to be paid in it, or withdraw from a currency you hold.</p>
  );
  const picker = <CurrencySelect value={currency} onChange={code => { setCurrency(code); setEditing(false); }} options={held} />;
  const testMode = wise.test && <p className="hint"><span className="badge soon">Test mode</span> Wise sandbox: no real money is sent.</p>;

  if (!account || editing) {
    return (
      <div className="form">
        {testMode}
        {convertFirst}
        <label>Withdraw in {picker}</label>
        <WiseBankForm currency={currency} onSaved={info => { onWise(info); setEditing(false); }}
          onCancel={account ? () => setEditing(false) : undefined} />
      </div>
    );
  }

  return (
    <form className="form" onSubmit={submit}>
      {testMode}
      {convertFirst}
      <div className="amount-row">
        <input inputMode="decimal" placeholder="0.00" required value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
        {picker}
      </div>
      <p className="hint">Available: {formatMoney(balances[currency] ?? 0, currency)}. To {account}, through Wise.</p>
      {quote && <p className={quote.ok ? 'hint' : 'error'}>{quote.text}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Withdrawing…' : 'Withdraw'}</button>
      <button type="button" className="link" disabled={busy} onClick={() => setEditing(true)}>Change {currency} bank account</button>
    </form>
  );
}

export function Withdraw(props: Props & { enabled: boolean }) {
  const [payouts, setPayouts] = useState<Payouts | null>(null);
  // Ranked for the balance the person holds most of, so the first suggestion is one they can use now
  const held = Object.keys(props.balances).filter(c => Number(props.balances[c]) > 0)
    .sort((a, b) => Number(props.balances[b]) - Number(props.balances[a]));
  const { routes, chosen, setChosen, route } = useRoutes('withdraw', held[0] ?? props.home, '', props.home);

  useEffect(() => {
    api.payouts().then(setPayouts).catch(() => setPayouts(null));
  }, [props.enabled]);

  const wise = payouts?.wise;
  if (!wise) return <MainWithdraw {...props} payouts={payouts} setPayouts={setPayouts} />;
  const list = routes?.routes ?? [];
  const viaWise = route ? route.id === 'wise_payout' : true;
  return (
    <>
      {list.length > 1 && <RouteList routes={list} chosen={chosen} onChoose={setChosen} label="Withdraw with" />}
      {viaWise
        ? <WiseWithdraw key={route?.currency ?? ''} {...props} wise={wise} start={route?.currency}
            onWise={info => setPayouts({ ...payouts, wise: info })} />
        : <MainWithdraw {...props} payouts={payouts} setPayouts={setPayouts} />}
    </>
  );
}

function MainWithdraw({ balances, onStatement, onNotice, enabled, payouts, setPayouts }: Props & {
  enabled: boolean; payouts: Payouts | null; setPayouts: (payouts: Payouts | null) => void;
}) {
  const [amount, setAmount] = useState('');
  const [instant, setInstant] = useState(false);
  const { busy, error, run } = useAction();

  const setUp = run(async () => {
    try {
      location.href = (await api.onboardPayouts()).url;
    } catch (err) {
      // 503: bank setup isn't switched on yet, so show it as coming soon rather than an error
      if (!(err instanceof ApiError && err.status === 503) || !payouts) throw err;
      setPayouts({ ...payouts, status: 'unavailable' });
    }
  });

  const plaid = payouts?.provider === 'plaid';

  const submit = run(async () => {
    const fast = instant && !!payouts?.instant;
    const result = await api.withdraw(amount, '', '', fast ? 'instant' : '');
    onStatement(result);
    const sum = formatMoney(result.withdrawn, result.currency);
    onNotice(result.instant === 'sent'
      ? `${formatMoney(Number(result.withdrawn) - Number(result.fee ?? 0), result.currency)} is arriving in your account within minutes (instant fee ${formatMoney(result.fee ?? 0, result.currency)}).`
      : result.instant === 'standard'
        ? `Instant payout wasn't available this time, so ${sum} is on its way by standard payout, with no fee.`
        : result.status === 'paid' || (result.sent && !plaid)
      ? `${sum} is on its way to your bank.`
      : plaid
        ? `${sum} is on its way to your bank. It usually arrives in 1–2 business days.`
        : `Your ${sum} withdrawal is processing. We'll finish it shortly; it won't be sent twice.`);
    setAmount('');
  });

  if (!enabled) return <p className="empty">Bank withdrawals are coming soon.</p>;
  if (!payouts) return <p className="empty">Loading…</p>;
  if (payouts.status === 'unavailable') return <p className="empty">Bank withdrawals are coming soon.</p>;
  const testMode = payouts.test && <p className="hint"><span className="badge soon">Test mode</span> Plaid sandbox: pick a test bank (user_good / pass_good). No real money is sent.</p>;

  if (payouts.status !== 'ready') {
    return (
      <form className="form" onSubmit={setUp}>
        {testMode}
        <p className="hint">
          {plaid
            ? 'To withdraw, add your US bank account. Plaid connects it securely; Lyrpay never sees your bank sign-in.'
            : payouts.status === 'none'
              ? 'To withdraw, add your bank account. Stripe checks your identity and keeps your bank details; Lyrpay never sees them.'
              : 'Stripe still needs a few details before you can withdraw.'}
        </p>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="button primary" disabled={busy}>
          {busy ? `Opening ${plaid ? 'Plaid' : 'Stripe'}…` : payouts.status === 'incomplete' ? 'Finish setup' : 'Add bank account'}
        </button>
      </form>
    );
  }

  const { currency } = payouts;
  const bps = payouts.instantFeeBps ?? 100;
  const value = Number(amount) || 0;
  // In whole cents, rounded up, as the server does
  const fee = Math.ceil(Math.round(value * 100) * bps / 10000) / 100;
  const fast = instant && !!payouts.instant;
  return (
    <form className="form" onSubmit={submit}>
      {testMode}
      <div className="amount-row">
        <input inputMode="decimal" placeholder="0.00" required value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
        <select value={currency} disabled aria-label="Currency"><option>{currency} · {currencyName(currency)}</option></select>
      </div>
      <p className="hint">
        Available: {formatMoney(balances[currency] ?? 0, currency)}. Withdrawals are paid in {currency}; convert other
        currencies first. {plaid
          ? `Sent to ${payouts.bank} by bank transfer (ACH) in 1–2 business days.`
          : fast ? '' : 'Stripe pays out to your bank in about 2 business days.'}
      </p>
      {payouts.instant && (
        <div className="speed-choice" role="radiogroup" aria-label="Withdrawal speed">
          <label><input type="radio" name="speed" checked={!instant} onChange={() => setInstant(false)} />
            {' '}Standard · free · about 2 business days</label>
          <label><input type="radio" name="speed" checked={instant} onChange={() => setInstant(true)} />
            {' '}Instant · {bps / 100}% fee · within minutes</label>
        </div>
      )}
      {fast && value > 0 && (
        <p className="hint">Instant fee {formatMoney(fee, currency)}. You'll receive {formatMoney(Math.max(value - fee, 0), currency)} in
          minutes. If Stripe can't pay it instantly, it goes by standard payout and no fee is taken.</p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="button primary" disabled={busy}>{busy ? 'Withdrawing…' : fast ? 'Withdraw instantly' : 'Withdraw'}</button>
      <button type="button" className="link" disabled={busy} onClick={setUp}>Change bank account</button>
    </form>
  );
}
