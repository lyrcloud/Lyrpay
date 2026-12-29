/** Stripe's own page for saving a card or linking a bank, shown inside Lyrpay. The details are typed into Stripe's frame,
 *  so they never reach Lyrpay. */
type EmbeddedPage = { mount(target: HTMLElement): void; destroy(): void };
type EmbeddingStripe = {
  createEmbeddedCheckoutPage?(options: { fetchClientSecret: () => Promise<string>; onComplete: () => void }): Promise<EmbeddedPage>;
};

// Goes with stripe_client.EMBEDDED_VERSION on the server
const SCRIPT = 'https://js.stripe.com/endive/stripe.js';
const WAIT_MS = 10000;

function load(): Promise<void> {
  if (window.Stripe) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = SCRIPT;
    script.onload = () => resolve();
    script.onerror = () => reject(new Error('Stripe did not load.'));
    setTimeout(() => reject(new Error('Stripe took too long to load.')), WAIT_MS);
    document.head.appendChild(script);
  });
}

/** Throws when it can't be shown here (blocked, offline, an older Stripe.js already on the page): use Stripe's full page */
export async function embedStripePage(key: string, clientSecret: () => Promise<string>, onComplete: () => void): Promise<EmbeddedPage> {
  if (!key) throw new Error('No publishable key.');
  await load();
  const stripe = window.Stripe?.(key) as unknown as EmbeddingStripe | undefined;
  if (!stripe?.createEmbeddedCheckoutPage) throw new Error("This Stripe.js can't show the page here.");
  return stripe.createEmbeddedCheckoutPage({ fetchClientSecret: clientSecret, onComplete });
}
