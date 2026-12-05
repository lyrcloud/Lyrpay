import { useEffect, useRef, useState } from 'react';
import jsQR from 'jsqr';
import QRCode from 'qrcode';
import { api, type PayCode, type PayRequest, type Statement } from '../lib/api';
import { formatDate, formatMoney } from '../lib/format';
import { useCopy } from './Rewards';
import { CurrencySelect } from './MoneyActions';

/** What a scanned QR (or pasted link) points at: a request to pay, or someone to send money to */
export type Scanned = { kind: 'request'; id: string } | { kind: 'payee'; to: string };

const REQUEST_LINK = /(?:^|\/)r\/(req_[0-9a-f]{20})(?:[/?#]|$)/;
const CODE_LINK = /(?:^|\/)to\/([2-9a-hjkmnp-z]{8})(?:[/?#]|$)/;

export function readScan(text: string): Scanned | null {
  const raw = text.trim();
  const request = raw.match(REQUEST_LINK);
  if (request) return { kind: 'request', id: request[1] };
  const code = raw.match(CODE_LINK);
  if (code) return { kind: 'payee', to: `https://lyrpay.com/to/${code[1]}` };
  // Some QR apps share contacts as mailto: or tel:
  const plain = raw.replace(/^(mailto|tel):/i, '');
  if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(plain) || /^\+?[\d\s().-]{8,20}$/.test(plain)) return { kind: 'payee', to: plain };
  return null;
}

/** lyrpay.com/r/<id> or /to/<code> in the address bar (opened from a QR with the phone's own camera) */
export function scanFromPath(path = location.pathname): Scanned | null {
  return /^\/(r|to)\//.test(path) ? readScan(path) : null;
}

export function QrCode({ text, label }: { text: string; label: string }) {
  const [src, setSrc] = useState('');
  useEffect(() => {
    QRCode.toDataURL(text, { width: 560, margin: 1, errorCorrectionLevel: 'M', color: { dark: '#0f172a', light: '#ffffff' } })
      .then(setSrc).catch(() => setSrc(''));
  }, [text]);
  return <div className="qr-box">{src ? <img src={src} alt={label} width={220} height={220} /> : <span className="muted">…</span>}</div>;
}

type Detector = { detect(source: CanvasImageSource): Promise<{ rawValue: string }[]> };
const nativeDetector = (): Detector | null => {
  const Native = (window as unknown as { BarcodeDetector?: new (o: { formats: string[] }) => Detector }).BarcodeDetector;
  try {
    return Native ? new Native({ formats: ['qr_code'] }) : null;
  } catch {
    return null;
  }
};

async function decodeFrame(canvas: HTMLCanvasElement, detector: Detector | null): Promise<string | null> {
  if (detector) {
    try {
      const [found] = await detector.detect(canvas);
      if (found?.rawValue) return found.rawValue;
    } catch { /* fall through to jsQR */ }
  }
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  if (!ctx) return null;
  const image = ctx.getImageData(0, 0, canvas.width, canvas.height);
  return jsQR(image.data, image.width, image.height, { inversionAttempts: 'attemptBoth' })?.data ?? null;
}

/** Full-screen camera scanner; falls back to a photo of the code when the camera can't be opened */
export function QrScanner({ onResult, onClose }: { onResult: (found: Scanned) => void; onClose: () => void }) {
  const video = useRef<HTMLVideoElement>(null);
  const [error, setError] = useState('');
  const [unknown, setUnknown] = useState('');

  useEffect(() => {
    let stream: MediaStream | null = null;
    let stopped = false;
    const canvas = document.createElement('canvas');
    const detector = nativeDetector();
    const tick = async () => {
      if (stopped) return;
      const v = video.current;
      if (v && v.readyState >= 2 && v.videoWidth) {
        const scale = Math.min(1, 720 / Math.max(v.videoWidth, v.videoHeight));
        canvas.width = Math.round(v.videoWidth * scale);
        canvas.height = Math.round(v.videoHeight * scale);
        canvas.getContext('2d', { willReadFrequently: true })?.drawImage(v, 0, 0, canvas.width, canvas.height);
        const text = await decodeFrame(canvas, detector);
        if (text && !stopped) {
          const found = readScan(text);
          if (found) {
            stopped = true;
            navigator.vibrate?.(60);
            return onResult(found);
          }
          setUnknown(text.slice(0, 80));
        }
      }
      setTimeout(() => requestAnimationFrame(tick), 120);
    };
    if (!navigator.mediaDevices?.getUserMedia) setError("This browser can't open the camera. Choose a photo of the code instead.");
    else navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false })
      .then(s => {
        stream = s;
        if (stopped) return s.getTracks().forEach(t => t.stop());
        if (video.current) {
          video.current.srcObject = s;
          video.current.play().catch(() => {});
        }
        tick();
      })
      .catch(() => setError('Camera access was blocked. Allow it in your browser settings, or choose a photo of the code.'));
    return () => {
      stopped = true;
      stream?.getTracks().forEach(t => t.stop());
    };
  }, []);

  const fromPhoto = async (file: File | undefined) => {
    if (!file) return;
    const bitmap = await createImageBitmap(file).catch(() => null);
    if (!bitmap) return setError("That picture couldn't be opened.");
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, 1200 / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext('2d', { willReadFrequently: true })?.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const text = await decodeFrame(canvas, nativeDetector());
    const found = text ? readScan(text) : null;
    if (found) onResult(found);
    else setError(text ? "That QR code isn't a Lyrpay code." : 'No QR code found in that picture. Try a sharper one.');
  };

  return (
    <div className="scanner" role="dialog" aria-modal="true" aria-label="Scan a QR code">
      <div className="scanner-frame">
        <video ref={video} playsInline muted />
        <span className="scanner-target" aria-hidden="true" />
      </div>
      <p className="scanner-text">Point at a Lyrpay QR code to pay someone or pay their request.</p>
      {unknown && !error && <p className="scanner-text muted">That code isn't a Lyrpay code.</p>}
      {error && <p className="scanner-text scanner-error" role="alert">{error}</p>}
      <div className="scanner-actions">
        <label className="button">
          🖼 Choose a photo
          <input type="file" accept="image/*" hidden onChange={e => fromPhoto(e.target.files?.[0])} />
        </label>
        <button type="button" className="button primary" onClick={onClose}>Close</button>
      </div>
    </div>
  );
}

const STATUS_LABEL: Record<PayRequest['status'], string> = { open: 'Waiting', paid: 'Paid', declined: 'Declined', cancelled: 'Cancelled' };

function ShareLink({ link, title }: { link: string; title: string }) {
  const { copied, copy } = useCopy();
  const share = () => navigator.share?.({ title, text: title, url: link }).catch(() => {});
  return (
    <div className="share-row">
      <input readOnly value={link} aria-label="Link" onFocus={e => e.target.select()} />
      <button type="button" className="button" onClick={() => copy(link)}>{copied === link ? 'Copied ✓' : 'Copy'}</button>
      {'share' in navigator && <button type="button" className="button" onClick={share}>Share</button>}
    </div>
  );
}

type Props = {
  currencies: string[];
  balances: Record<string, string>;
  home: string;
  onStatement: (statement: Statement) => void;
  onNotice: (text: string) => void;
  onOpenRequest: (id: string) => void;
  onScan: () => void;
};

/** Request tab: ask for money (from someone, or anyone with a link or QR), your own "pay me" code, and every request */
export function RequestMoney({ currencies, home, onNotice, onOpenRequest, onScan }: Props) {
  const [mode, setMode] = useState<'ask' | 'code'>('ask');
  const [payer, setPayer] = useState('');
  const [amount, setAmount] = useState('');
  const [currency, setCurrency] = useState(home);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [made, setMade] = useState<PayRequest | null>(null);
  const [code, setCode] = useState<PayCode | null>(null);
  const [list, setList] = useState<{ incoming: PayRequest[]; outgoing: PayRequest[] } | null>(null);

  const load = () => api.requests().then(setList).catch(() => {});
  useEffect(() => { load(); }, []);
  useEffect(() => { setCurrency(c => (c && currencies.includes(c) ? c : home)); }, [home, currencies.length]);
  useEffect(() => {
    if (mode === 'code' && !code) api.payCode().then(setCode).catch(err => setError(err.message));
  }, [mode]);

  const ask = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const { request, notified } = await api.createRequest(amount, currency, note, payer.trim());
      setMade(request);
      onNotice(request.forAnyone
        ? `Request for ${formatMoney(request.amount, request.currency)} ready. Share the QR code or link.`
        : `Asked ${request.toName || payer} for ${formatMoney(request.amount, request.currency)}${notified ? ' and emailed them' : ''}.`);
      setAmount('');
      setNote('');
      setPayer('');
      load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const cancel = async (id: string) => {
    try {
      await api.cancelRequest(id);
      if (made?.id === id) setMade(null);
      load();
    } catch (err) {
      setError((err as Error).message);
    }
  };

  const incomingOpen = list?.incoming.filter(r => r.status === 'open') ?? [];

  return (
    <div className="requests">
      <div className="segmented" role="group" aria-label="Request money">
        <button type="button" aria-pressed={mode === 'ask'} onClick={() => setMode('ask')}>Request an amount</button>
        <button type="button" aria-pressed={mode === 'code'} onClick={() => setMode('code')}>My QR code</button>
      </div>

      {mode === 'ask' && !made && (
        <form className="form" onSubmit={ask}>
          <div className="amount-row">
            <input inputMode="decimal" placeholder="0.00" required value={amount} onChange={e => setAmount(e.target.value)} aria-label="Amount" />
            <CurrencySelect value={currency} onChange={setCurrency} options={currencies} />
          </div>
          <label>From (optional)
            <input value={payer} onChange={e => setPayer(e.target.value)} placeholder="Their email or mobile number" />
          </label>
          <p className="hint">Leave it empty to get a QR code and link anyone on Lyrpay can pay, once.</p>
          <label>What it's for (optional)<input maxLength={140} value={note} onChange={e => setNote(e.target.value)} placeholder="Dinner, rent, tickets…" /></label>
          {error && <p className="error" role="alert">{error}</p>}
          <button className="button primary" disabled={busy}>{busy ? 'Requesting…' : 'Request money'}</button>
        </form>
      )}

      {mode === 'ask' && made && (
        <div className="request-made">
          <p className="request-amount">{formatMoney(made.amount, made.currency)}</p>
          <p className="muted">{made.forAnyone ? 'Anyone on Lyrpay can scan this to pay you' : `Waiting for ${made.toName}`}{made.note ? ` · ${made.note}` : ''}</p>
          <QrCode text={made.link} label={`QR code to pay ${formatMoney(made.amount, made.currency)}`} />
          <ShareLink link={made.link} title={`Pay my Lyrpay request for ${formatMoney(made.amount, made.currency)}`} />
          <div className="button-row">
            <button type="button" className="button" onClick={() => setMade(null)}>New request</button>
            <button type="button" className="button" onClick={() => cancel(made.id)}>Cancel this request</button>
          </div>
        </div>
      )}

      {mode === 'code' && (
        <div className="request-made">
          {code ? (
            <>
              <p className="muted">Show this to get paid any amount. It always pays <strong>{code.name || 'you'}</strong>.</p>
              <QrCode text={code.link} label="Your Lyrpay QR code" />
              <p className="pay-code">{code.code.toUpperCase()}</p>
              <ShareLink link={code.link} title="Pay me on Lyrpay" />
            </>
          ) : error ? <p className="error" role="alert">{error}</p> : <p className="empty">Making your code…</p>}
        </div>
      )}

      <button type="button" className="button scan-button" onClick={onScan}>📷 Scan a QR code to pay</button>

      {!!incomingOpen.length && (
        <>
          <h3 className="requests-head">Asking you</h3>
          <ul className="request-list">
            {incomingOpen.map(r => (
              <li key={r.id}>
                <span><strong>{r.fromName}</strong> · {formatMoney(r.amount, r.currency)}{r.note && <span className="muted"> · {r.note}</span>}</span>
                <button type="button" className="button primary small" onClick={() => onOpenRequest(r.id)}>Review</button>
              </li>
            ))}
          </ul>
        </>
      )}

      {!!list?.outgoing.length && (
        <>
          <h3 className="requests-head">Your requests</h3>
          <ul className="request-list">
            {list.outgoing.map(r => (
              <li key={r.id}>
                <span>
                  <strong>{formatMoney(r.amount, r.currency)}</strong>
                  <span className="muted"> · {r.forAnyone ? (r.payerName ? `paid by ${r.payerName}` : 'link') : r.toName} · {formatDate(r.created)}</span>
                </span>
                <span className="request-side">
                  <span className={`pill pill-${r.status}`}>{STATUS_LABEL[r.status]}</span>
                  {r.status === 'open' && <button type="button" className="link" onClick={() => cancel(r.id)}>Cancel</button>}
                  {r.status === 'open' && <button type="button" className="link" onClick={() => { setMode('ask'); setMade(r); }}>QR</button>}
                </span>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

/** One request to pay, opened from a QR, a link, an email or the list */
export function RequestPay({ id, balances, onStatement, onNotice, onChanged, onClose }: {
  id: string; balances: Record<string, string>; onStatement: (s: Statement) => void; onNotice: (t: string) => void;
  onChanged?: () => void; onClose: () => void;
}) {
  const [request, setRequest] = useState<PayRequest | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.payRequestInfo(id).then(r => setRequest(r.request)).catch(err => setError(err.message));
  }, [id]);

  const act = async (what: 'pay' | 'decline') => {
    if (!request) return;
    setBusy(true);
    setError('');
    try {
      if (what === 'pay') {
        const { request: paid, ...result } = await api.payRequest(id);
        setRequest(paid);
        onStatement(result);
        onNotice(`Paid ${formatMoney(paid.amount, paid.currency)} to ${paid.fromName}.`);
      } else {
        setRequest((await api.declineRequest(id)).request);
        onNotice('Request declined.');
      }
      onChanged?.();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const held = request ? Number(balances[request.currency] ?? 0) : 0;
  const short = request ? held < Number(request.amount) : false;

  return (
    <section className="card request-pay glow" aria-live="polite">
      <div className="request-pay-head">
        <h2>Payment request</h2>
        <button type="button" className="link" onClick={onClose}>Close</button>
      </div>
      {!request && !error && <p className="empty">Loading…</p>}
      {request && (
        <>
          <p className="muted">{request.mine ? 'You asked for' : `${request.fromName} asks you for`}</p>
          <p className="request-amount">{formatMoney(request.amount, request.currency)}</p>
          {request.note && <p className="request-note">“{request.note}”</p>}
          {request.status !== 'open' && (
            <p className={`pill pill-${request.status}`}>{STATUS_LABEL[request.status]}{request.status === 'paid' ? (request.mine ? (request.payerName ? ` by ${request.payerName}` : '') : ' by you ✓') : ''}</p>
          )}
          {request.status === 'open' && !request.mine && (
            <>
              <p className="hint">Your {request.currency} balance: {formatMoney(balances[request.currency] ?? 0, request.currency)}
                {short && ' · not enough, add money or convert some first'}</p>
              <div className="button-row">
                <button type="button" className="button primary" disabled={busy || short} onClick={() => act('pay')}>
                  {busy ? 'Paying…' : `Pay ${formatMoney(request.amount, request.currency)}`}
                </button>
                {!request.forAnyone && <button type="button" className="button" disabled={busy} onClick={() => act('decline')}>Decline</button>}
              </div>
            </>
          )}
          {request.status === 'open' && request.mine && (
            <>
              <QrCode text={request.link} label="QR code for this request" />
              <ShareLink link={request.link} title={`Pay my Lyrpay request for ${formatMoney(request.amount, request.currency)}`} />
            </>
          )}
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}
