import { useEffect, useState } from 'react';
import AuthPage from './components/AuthPage';
import GetApp from './components/GetApp';
import Dashboard, { SCAN_KEY } from './components/Dashboard';
import PayPage from './components/PayPage';
import TrackPage from './components/TrackPage';
import { api, type CheckoutSummary } from './lib/api';
import { completeHostedSignIn, currentUser, signInWithGoogle, triggerMessage } from './lib/auth';
import { captureReferral } from './lib/referral';

captureReferral();

// A Lyr app's payment link (lyrpay.com/pay/lpp_…) is kept through sign-in, including Google's round trip
const PAY_KEY = 'lyrpay_pay';
const LINK_RETRY = 'lyrpay_link_retry';
const payFromPath = location.pathname.match(/^\/pay\/(lpp_[0-9a-f]{24})$/)?.[1];
try {
  if (payFromPath) sessionStorage.setItem(PAY_KEY, payFromPath);
} catch {
  // storage unavailable: the link still works when already signed in
}
// A receipt's tracking link (lyrpay.com/track/LP-…) is kept through sign-in the same way
const TRACK_KEY = 'lyrpay_track';
const trackFromPath = decodeURIComponent(location.pathname.match(/^\/track\/([A-Za-z0-9 -]{16,30})\/?$/)?.[1] ?? '');
try {
  if (trackFromPath) sessionStorage.setItem(TRACK_KEY, trackFromPath);
} catch {
  // storage unavailable: the link still works when already signed in
}
// A payment request or someone's pay code from a QR (lyrpay.com/r/req_… or /to/<code>), kept the same way; Dashboard opens it
if (/^\/(r\/req_[0-9a-f]{20}|to\/[2-9a-hjkmnp-z]{8})\/?$/.test(location.pathname)) {
  try {
    sessionStorage.setItem(SCAN_KEY, location.pathname);
  } catch {
    // storage unavailable: the link still works when already signed in
  }
}
const pendingTrack = () => {
  try {
    return trackFromPath || sessionStorage.getItem(TRACK_KEY) || '';
  } catch {
    return trackFromPath;
  }
};
const pendingPay = () => {
  try {
    return payFromPath ?? sessionStorage.getItem(PAY_KEY) ?? '';
  } catch {
    return payFromPath ?? '';
  }
};

export default function App() {
  const [signedIn, setSignedIn] = useState(() => !!currentUser());
  const [callbackError, setCallbackError] = useState('');
  const onCallback = location.pathname === '/auth/callback';
  const [payId, setPayId] = useState(pendingPay);
  const [paySummary, setPaySummary] = useState<CheckoutSummary | null>(null);
  const [track, setTrack] = useState(pendingTrack);
  const leaveTrack = () => {
    try { sessionStorage.removeItem(TRACK_KEY); } catch { /* storage unavailable */ }
    history.replaceState(null, '', '/');
    setTrack('');
  };
  useEffect(() => {
    if (payId && !signedIn) api.checkoutSummary(payId).then(setPaySummary).catch(() => setPaySummary(null));
  }, [payId, signedIn]);
  const leavePay = () => {
    try { sessionStorage.removeItem(PAY_KEY); } catch { /* storage unavailable */ }
    history.replaceState(null, '', '/');
    setPayId('');
  };

  // Back from Google through the account pool's Hosted UI
  useEffect(() => {
    if (!onCallback) return;
    const params = new URLSearchParams(location.search);
    const code = params.get('code');
    const done = () => history.replaceState(null, '', '/');
    if (!code) {
      const message = params.get('error_description') || '';
      // The first Google sign-in after the pool links it to an existing account can be turned away once; it works on the retry
      if (/already found an entry/i.test(message) && !sessionStorage.getItem(LINK_RETRY)) {
        sessionStorage.setItem(LINK_RETRY, '1');
        signInWithGoogle();
        return;
      }
      sessionStorage.removeItem(LINK_RETRY);
      setCallbackError(message ? triggerMessage(message) : 'Google sign-in was cancelled.');
      return done();
    }
    sessionStorage.removeItem(LINK_RETRY);
    completeHostedSignIn(code)
      .then(() => setSignedIn(true))
      .catch(err => setCallbackError(err.message))
      .finally(done);
  }, []);

  if (location.pathname === '/app') return <GetApp />;
  if (onCallback && !signedIn && !callbackError) return <p className="empty center-page">Signing you in…</p>;
  if (!signedIn) {
    return (
      <>
        {callbackError && <div className="toast toast-error page-toast" role="alert">{callbackError}</div>}
        <AuthPage onSignedIn={() => setSignedIn(true)} checkout={payId ? paySummary : null} />
      </>
    );
  }
  if (payId) return <PayPage id={payId} onDone={leavePay} />;
  if (track) return <TrackPage number={track} onDone={leaveTrack} />;
  return <Dashboard onSignedOut={() => setSignedIn(false)} />;
}
