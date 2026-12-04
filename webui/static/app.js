import { initAuth, signIn, signOut, savedIdentity, getToken } from './auth.js';
import { Player, Mic, audioContext, toBase64 } from './audio.js';

// Sample questions, grouped by the document folder that holds the answer: only users who may read it get one.
const SAMPLE_GROUPS = [
  {
    label: 'Finance',
    title: 'The answer is in finance-docs: only users who can read that folder get it.',
    questions: ['What is the projected Q3 revenue?', 'What is the executive bonus pool?'],
  },
  {
    label: 'HR',
    title: 'The answer is in hr-docs: only users who can read that folder get it.',
    questions: [
      'What is the pay band for senior engineers?',
      'How long does a performance improvement plan last?',
      'When does the salary review close?',
    ],
  },
  {
    label: 'Everyone',
    title: 'The answer is in public-docs (or needs no document): every signed-in user gets it.',
    questions: ['How many training days does every employee get per year?', 'When is the summer shutdown?', 'Who am I talking as?'],
  },
];
const THINKING_TIMEOUT_MS = 90000;
const HISTORY_LIMIT = 100;
const EXPIRED = ['interaction_required', 'consent_required', 'login_required', 'no_tokens_found', 'invalid_grant'];

const banner = document.getElementById('banner');
const headphones = document.getElementById('headphones');
const panels = [];
let micOwner = null; // only one panel listens to the microphone at a time

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function showBanner(message) {
  banner.textContent = message;
  banner.hidden = !message;
}

function describeError(error) {
  switch (error?.errorCode) {
    case 'user_cancelled':
      return 'Sign-in was cancelled.';
    case 'interaction_in_progress':
      return 'A sign-in is already in progress. Reload this page and try again.';
    default:
      if (EXPIRED.includes(error?.errorCode)) return 'Your sign-in has expired. Sign in again.';
      return error?.errorMessage || error?.message || String(error);
  }
}

class Panel {
  constructor(slot, root, hint) {
    this.slot = slot;
    this.historyKey = `voice-demo.history.${slot}`;
    this.history = [];
    this.identity = null;
    this.ws = null;
    this.ready = null;
    this.phase = 'idle';
    this.silent = false;
    this.mic = null;
    this.thinkingTimer = null;
    this.player = new Player();
    this.player.onDrain = () => this.refreshStatus();

    root.replaceChildren(document.getElementById('panel-template').content.cloneNode(true));
    const q = (selector) => root.querySelector(selector);
    this.ui = {
      label: q('.slot-label'), signin: q('.signin'), hint: q('.hint'), signinBtn: q('.btn-signin'),
      identity: q('.identity'), avatar: q('.avatar'), name: q('.name'), upn: q('.upn'), signoutBtn: q('.btn-signout'),
      notice: q('.notice'), access: q('.access'), accessBody: q('.access-body'), refreshBtn: q('.btn-refresh'),
      log: q('.log'), dot: q('.dot'), statusText: q('.status-text'),
      composer: q('.composer'), msg: q('.msg'), sendBtn: q('.btn-send'), micBtn: q('.btn-mic'), stopBtn: q('.btn-stop'),
    };
    this.ui.label.textContent = `User ${slot}`;
    this.ui.hint.value = hint;
    this.ui.signin.addEventListener('submit', (event) => {
      event.preventDefault();
      this.signIn();
    });
    this.ui.signoutBtn.addEventListener('click', () => this.signOut());
    this.ui.refreshBtn.addEventListener('click', () => this.refreshAccess());
    this.ui.composer.addEventListener('submit', (event) => {
      event.preventDefault();
      const text = this.ui.msg.value;
      this.ui.msg.value = '';
      this.send(text);
    });
    this.ui.micBtn.addEventListener('click', () => this.toggleMic());
    this.ui.stopBtn.addEventListener('click', () => this.stopAgent());
  }

  get busy() {
    return this.phase === 'thinking' || this.phase === 'speaking';
  }

  // ---- display ------------------------------------------------------------------------------
  note(text, kind = 'error') {
    this.ui.notice.textContent = text;
    this.ui.notice.className = `notice ${kind}`;
    this.ui.notice.hidden = !text;
  }

  append(kind, text, spoken = false) {
    this.record({ kind, text, spoken });
  }

  addTool(event) {
    this.record({ kind: 'tool', event });
  }

  /** Draws one conversation entry. */
  show(entry) {
    if (entry.kind === 'tool') {
      const { event } = entry;
      const details = make('details', `tool${event.ok ? '' : ' failed'}`);
      const summary = make('summary');
      summary.append(make('span', 'tool-name', event.name), make('span', 'tool-summary', event.summary));
      details.append(summary, make('pre', 'tool-raw', JSON.stringify({ arguments: event.arguments, result: event.result }, null, 2)));
      this.ui.log.append(details);
    } else {
      this.ui.log.append(make('div', `bubble ${entry.kind}`, (entry.spoken ? '🎤 ' : '') + entry.text));
    }
    this.ui.log.scrollTop = this.ui.log.scrollHeight;
  }

  /** Shows an entry and keeps it for this browser tab: signing in the other user reloads the page. */
  record(entry) {
    this.history = [...this.history, entry].slice(-HISTORY_LIMIT);
    sessionStorage.setItem(this.historyKey, JSON.stringify(this.history));
    this.show(entry);
  }

  loadHistory() {
    try {
      this.history = JSON.parse(sessionStorage.getItem(this.historyKey) || '[]');
    } catch {
      this.history = [];
    }
    this.history.forEach((entry) => this.show(entry));
  }

  clearHistory() {
    this.history = [];
    sessionStorage.removeItem(this.historyKey);
    this.ui.log.replaceChildren();
  }

  renderAccess(data) {
    const body = this.ui.accessBody;
    body.replaceChildren();
    if (data.error) {
      body.append(make('span', 'access-error', data.error));
      return;
    }
    for (const source of data.sources) {
      const chip = make('span', 'chip ok', `✓ ${source.source} (${source.documents.length})`);
      chip.title = source.documents.join('\n');
      body.append(chip);
    }
    if (data.restrictedSources) body.append(make('span', 'chip no', `✗ ${data.restrictedSources} restricted`));
    if (!data.sources.length && !data.restrictedSources) body.append(make('span', 'chip no', 'no documents'));
    const id = data.user.objectId ? ` · ${data.user.objectId.slice(0, 8)}…` : '';
    body.append(make('div', 'access-sees', `The document server sees: ${data.user.name}${id}`));
  }

  setStatus(kind, text) {
    this.ui.dot.className = `dot ${kind}`;
    this.ui.statusText.textContent = text;
  }

  refreshStatus() {
    const playing = this.player.active > 0;
    this.ui.stopBtn.hidden = !(this.busy || playing);
    let status;
    if (!this.identity) status = ['off', 'Signed out'];
    else if (this.phase === 'listening') status = ['live', 'Listening…'];
    else if (this.phase === 'thinking') status = ['busy', 'Thinking…'];
    else if (this.phase === 'speaking' || playing) status = ['live', this.silent ? 'Answering…' : 'Speaking…'];
    else if (this.ws && this.ws.readyState === WebSocket.OPEN) status = ['ready', this.mic ? 'Listening: just talk' : 'Ready'];
    else status = ['off', 'Not connected (reconnects when you send)'];
    this.setStatus(...status);
  }

  setPhase(phase) {
    this.phase = phase;
    clearTimeout(this.thinkingTimer);
    if (phase === 'thinking') {
      this.thinkingTimer = setTimeout(() => {
        this.append('error', 'No answer arrived in time. Try again.');
        this.setPhase('idle');
      }, THINKING_TIMEOUT_MS);
    }
    this.ui.sendBtn.disabled = !this.identity || this.busy;
    this.refreshStatus();
  }

  setIdentity(identity) {
    this.identity = identity;
    this.ui.signin.hidden = true;
    this.ui.identity.hidden = false;
    this.ui.avatar.textContent = identity.name.split(/\s+/).map((part) => part[0]).slice(0, 2).join('').toUpperCase();
    this.ui.name.textContent = identity.name;
    this.ui.upn.textContent = identity.username;
    this.ui.access.hidden = false;
    this.ui.msg.disabled = false;
    this.ui.micBtn.disabled = false;
    this.setPhase('idle');
    this.ui.msg.focus();
  }

  clearIdentity() {
    this.identity = null;
    this.ui.signin.hidden = false;
    this.ui.identity.hidden = true;
    this.ui.access.hidden = true;
    this.ui.msg.disabled = true;
    this.ui.micBtn.disabled = true;
    this.clearHistory();
    this.setPhase('idle');
  }

  // ---- sign-in ------------------------------------------------------------------------------
  restore() {
    const identity = savedIdentity(this.slot);
    if (!identity) {
      this.clearHistory();
      return;
    }
    this.loadHistory();
    this.setIdentity(identity);
    this.refreshAccess();
    this.connect().catch((error) => this.connectFailed(error));
  }

  async signIn() {
    const hint = this.ui.hint.value.trim();
    this.ui.signinBtn.disabled = true;
    this.ui.signinBtn.textContent = 'Opening Microsoft…';
    this.note('');
    try {
      await signIn(this.slot, hint); // the page moves on to Microsoft's sign-in
    } catch (error) {
      this.note(describeError(error));
      this.resetSignInButton();
    }
  }

  resetSignInButton() {
    this.ui.signinBtn.disabled = false;
    this.ui.signinBtn.textContent = 'Sign in';
  }

  /** Shows the result of a sign-in that just came back from Microsoft. */
  applyOutcome(outcome) {
    if (outcome.error) {
      this.note(describeError(outcome.error));
    } else if (!outcome.matchesHint) {
      this.note(`You signed in as ${outcome.identity.username}, not ${outcome.hint}. Sign out and use a private window if you need the other account.`, 'warn');
    }
  }

  async signOut() {
    this.stopMic();
    this.disconnect();
    await signOut(this.slot);
    this.clearIdentity();
    this.note('');
    checkSameUser();
  }

  authFailed(error) {
    this.note(describeError(error));
    if (EXPIRED.includes(error?.errorCode)) this.signOut();
  }

  connectFailed(error) {
    if (!error.shown) this.note(describeError(error));
  }

  async refreshAccess() {
    if (!this.identity) return;
    this.ui.accessBody.replaceChildren(make('span', 'muted', 'Checking with the document server…'));
    try {
      const token = await getToken(this.slot, 'mcp');
      const response = await fetch('/api/access', { method: 'POST', headers: { Authorization: `Bearer ${token}` } });
      this.renderAccess(await response.json());
    } catch (error) {
      this.renderAccess({ error: describeError(error) });
      if (EXPIRED.includes(error?.errorCode)) this.authFailed(error);
    }
  }

  // ---- voice session ------------------------------------------------------------------------
  connect() {
    if (this.ready && this.ws && this.ws.readyState <= WebSocket.OPEN) return this.ready;
    this.ready = this.open();
    return this.ready;
  }

  async open() {
    this.setStatus('busy', 'Connecting to the voice agent…');
    let tokens;
    try {
      tokens = await Promise.all([getToken(this.slot, 'foundry'), getToken(this.slot, 'mcp')]);
    } catch (error) {
      this.authFailed(error);
      error.shown = true;
      throw error;
    }
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
      this.ws = ws;
      let settled = false;
      const settle = (done, value) => {
        if (!settled) {
          settled = true;
          done(value);
        }
      };
      ws.onopen = () => ws.send(JSON.stringify({ type: 'start', foundryToken: tokens[0], mcpToken: tokens[1] }));
      ws.onmessage = (message) => {
        const event = JSON.parse(message.data);
        this.onEvent(event);
        if (event.type === 'status' && event.state === 'ready') settle(resolve);
        if (event.type === 'error' && event.fatal) settle(reject, Object.assign(new Error(event.message), { shown: true }));
      };
      ws.onclose = () => {
        settle(reject, new Error('The voice session closed. Try again.'));
        this.onClosed(ws);
      };
    });
  }

  onClosed(ws) {
    if (ws !== this.ws) return;
    this.ws = null;
    this.stopMic();
    this.player.flush();
    this.setPhase('idle');
  }

  disconnect() {
    const ws = this.ws;
    this.ws = null;
    this.ready = null;
    if (ws) ws.close();
    this.player.flush();
  }

  onEvent(event) {
    switch (event.type) {
      case 'status':
        if (event.state === 'closed') this.append('error', event.detail);
        this.refreshStatus();
        break;
      case 'phase':
        this.setPhase(event.phase);
        break;
      case 'user_text':
        this.append('user', event.text, true);
        break;
      case 'agent_text':
        this.append('agent', event.text);
        break;
      case 'audio':
        if (!this.silent) this.player.enqueue(event.data);
        break;
      case 'flush':
        this.player.flush();
        break;
      case 'tool':
        this.addTool(event);
        break;
      case 'error':
        this.append('error', event.message);
        if (event.fatal) this.setPhase('idle');
        break;
    }
  }

  async send(text, { silent = false } = {}) {
    text = text.trim();
    if (!text || !this.identity || this.busy) return;
    audioContext(); // created inside the click or key press, so the browser lets it play
    this.silent = silent;
    this.note('');
    this.append('user', text);
    try {
      await this.connect();
    } catch (error) {
      if (!error.shown) this.append('error', describeError(error));
      return;
    }
    if (this.ws?.readyState !== WebSocket.OPEN) {
      this.append('error', 'The voice session closed. Try again.');
      return;
    }
    this.ws.send(JSON.stringify({ type: 'text', text }));
    this.setPhase('thinking');
  }

  stopAgent() {
    this.player.flush();
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: 'cancel' }));
    this.setPhase('idle');
  }

  // ---- microphone ---------------------------------------------------------------------------
  sendAudio(buffer) {
    if (this.ws?.readyState !== WebSocket.OPEN) return;
    if (!headphones.checked && this.player.isPlaying()) return; // do not let the agent hear itself
    this.ws.send(JSON.stringify({ type: 'audio', data: toBase64(buffer) }));
  }

  async toggleMic() {
    if (this.mic) {
      this.stopMic();
      return;
    }
    if (!this.identity) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      this.append('error', 'This browser cannot use the microphone on this page.');
      return;
    }
    if (micOwner && micOwner !== this) micOwner.stopMic();
    this.silent = false;
    this.note('');
    this.ui.micBtn.disabled = true;
    try {
      audioContext();
      await this.connect();
      const mic = new Mic((buffer) => this.sendAudio(buffer));
      await mic.start();
      this.mic = mic;
      micOwner = this;
      this.ui.micBtn.textContent = '🎤 Listening: click to stop';
      this.ui.micBtn.classList.add('on');
      this.refreshStatus();
    } catch (error) {
      if (error.name === 'NotAllowedError' || error.name === 'NotFoundError') {
        this.append('error', 'No microphone available, or access was blocked. Allow it in the address bar and try again.');
      } else if (!error.shown) {
        this.append('error', describeError(error));
      }
    } finally {
      this.ui.micBtn.disabled = !this.identity;
    }
  }

  stopMic() {
    if (!this.mic) return;
    this.mic.stop();
    this.mic = null;
    if (micOwner === this) micOwner = null;
    this.ui.micBtn.textContent = '🎤 Talk';
    this.ui.micBtn.classList.remove('on');
    this.refreshStatus();
  }
}

function checkSameUser() {
  const ids = panels.map((panel) => panel.identity?.oid).filter(Boolean);
  const same = ids.length === 2 && ids[0] === ids[1];
  showBanner(same ? 'Both panels are signed in as the same person. Sign one out and sign in a different user to compare.' : '');
}

function askBoth(text) {
  text = text.trim();
  if (!text) return;
  const signedIn = panels.filter((panel) => panel.identity);
  if (!signedIn.length) {
    showBanner('Sign in at least one user first.');
    return;
  }
  for (const panel of signedIn) {
    if (panel.busy) panel.note('Still answering: ask again in a moment.', 'warn');
    else panel.send(text, { silent: true });
  }
}

async function main() {
  const config = await (await fetch('/api/config')).json();
  const outcome = await initAuth(config); // completes a sign-in that is coming back from Microsoft
  ['1', '2'].forEach((slot, index) => {
    panels.push(new Panel(slot, document.getElementById(`panel-${slot}`), config.users[index] || ''));
  });

  const chips = document.getElementById('chips');
  for (const group of SAMPLE_GROUPS) {
    const row = make('div', 'chip-group');
    row.setAttribute('role', 'group');
    row.setAttribute('aria-label', `${group.label} questions`);
    const list = make('div', 'chip-list'); // wrapped chips line up under the first one
    for (const question of group.questions) {
      const chip = make('button', undefined, question);
      chip.type = 'button';
      chip.title = group.title;
      chip.addEventListener('click', () => askBoth(question));
      list.append(chip);
    }
    row.append(make('span', 'chip-label', group.label), list);
    chips.append(row);
  }
  const askAll = document.getElementById('askall');
  const askInput = document.getElementById('askall-input');
  askAll.addEventListener('submit', (event) => {
    event.preventDefault();
    const text = askInput.value;
    askInput.value = '';
    askBoth(text);
  });

  panels.forEach((panel) => panel.restore());
  if (outcome) panels.find((panel) => panel.slot === outcome.slot)?.applyOutcome(outcome);
  checkSameUser();
  // Coming back with the browser's Back button from the Microsoft page restores this page as it was.
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) panels.forEach((panel) => panel.resetSignInButton());
  });
}

main().catch((error) => showBanner(`The page could not start: ${error.message}`));
