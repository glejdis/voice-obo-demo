/* Sign-in with MSAL.js (authorization code + PKCE, full-page redirect). Two different users can be signed in at the same
   time, one per panel. The panel that started a sign-in is remembered across the round trip to Microsoft. */
const SLOT_KEY = 'voice-demo.slot-accounts';
const PENDING_KEY = 'voice-demo.pending-signin';
let msalApp;
let settings;

const readJson = (key, fallback) => JSON.parse(sessionStorage.getItem(key) || JSON.stringify(fallback));
const slotMap = () => readJson(SLOT_KEY, {});
const saveSlotMap = (map) => sessionStorage.setItem(SLOT_KEY, JSON.stringify(map));

const toIdentity = (account) => ({
  name: account.name || account.username,
  username: account.username,
  oid: account.idTokenClaims?.oid || account.localAccountId,
});

function accountOf(slot) {
  const homeAccountId = slotMap()[slot];
  return homeAccountId ? msalApp.getAccount({ homeAccountId }) : null;
}

/**
 * Starts MSAL and completes a sign-in that is coming back from Microsoft, if any.
 * Returns { slot, identity, hint, matchesHint } or { slot, error } for that sign-in, otherwise null.
 */
export async function initAuth(config) {
  settings = config;
  msalApp = new msal.PublicClientApplication({
    auth: {
      clientId: config.clientId,
      authority: `https://login.microsoftonline.com/${config.tenantId}`,
      redirectUri: `${location.origin}/`,
    },
    cache: { cacheLocation: 'sessionStorage' },
  });
  await msalApp.initialize();

  const pending = readJson(PENDING_KEY, null);
  let result;
  try {
    result = await msalApp.handleRedirectPromise();
  } catch (error) {
    sessionStorage.removeItem(PENDING_KEY);
    return pending ? { slot: pending.slot, error } : null;
  }
  if (!result || !pending) return null;
  sessionStorage.removeItem(PENDING_KEY);
  saveSlotMap({ ...slotMap(), [pending.slot]: result.account.homeAccountId });
  const identity = toIdentity(result.account);
  const matchesHint = !pending.hint || identity.username.toLowerCase() === pending.hint.toLowerCase();
  return { slot: pending.slot, identity, hint: pending.hint, matchesHint };
}

/** The identity already signed in for this panel (kept for the lifetime of the browser tab), or null. */
export function savedIdentity(slot) {
  const account = accountOf(slot);
  return account ? toIdentity(account) : null;
}

/** Sends the browser to the Microsoft sign-in page (the page unloads, so this does not return). */
export async function signIn(slot, hint) {
  sessionStorage.setItem(PENDING_KEY, JSON.stringify({ slot, hint }));
  await msalApp.loginRedirect({
    scopes: [settings.mcpScope],
    ...(hint ? { loginHint: hint } : { prompt: 'select_account' }),
  });
}

/** A fresh access token for the Foundry voice endpoint ('foundry') or for the document server ('mcp'). */
export async function getToken(slot, which) {
  const account = accountOf(slot);
  if (!account) throw new Error('Not signed in.');
  const scopes = [which === 'foundry' ? settings.foundryScope : settings.mcpScope];
  // A blank page as redirect target keeps the (rare) hidden-iframe fallback from loading this whole app.
  const result = await msalApp.acquireTokenSilent({ account, scopes, redirectUri: `${location.origin}/redirect.html` });
  return result.accessToken;
}

export async function signOut(slot) {
  const map = slotMap();
  const homeAccountId = map[slot];
  delete map[slot];
  saveSlotMap(map);
  // Keep the cached account when the other panel is signed in as the same person.
  if (homeAccountId && !Object.values(map).includes(homeAccountId)) {
    const account = msalApp.getAccount({ homeAccountId });
    if (account) await msalApp.clearCache({ account });
  }
}
