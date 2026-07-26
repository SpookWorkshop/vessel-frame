import { useState } from 'preact/hooks';
import { Router, Route, Link, useLocation } from 'wouter';
import { getToken, clearToken, restartSystem, waitForBackend } from './api';
import { AppContext } from './context';
import { AuthPage } from './pages/AuthPage';
import { PluginsPage } from './pages/PluginsPage';
import { NetworkPage } from './pages/NetworkPage';

const RESTART_PENDING_KEY = 'restart_pending';

export function App() {
  const [authed, setAuthed] = useState(!!getToken());
  const [restartState, setRestartState] = useState(null);
  const [restartPending, setRestartPending] = useState(
    () => localStorage.getItem(RESTART_PENDING_KEY) === '1'
  );

  function handleAuth() {
    setAuthed(true);
  }

  function handleAuthError() {
    clearToken();
    setAuthed(false);
  }

  // Store in local storage so refresh doesn't clear the banner.
  // Prompts the first time but user can defer
  function requireRestart() {
    if (!restartPending) setRestartState('confirm');
    setRestartPending(true);
    localStorage.setItem(RESTART_PENDING_KEY, '1');
  }

  async function handleRestartConfirm() {
    setRestartState('waiting');
    try {
      await restartSystem();
    } catch {
      setRestartState('failed');
      return;
    }
    if (await waitForBackend()) {
      localStorage.removeItem(RESTART_PENDING_KEY);
      window.location.reload();
    } else {
      setRestartState('failed');
    }
  }

  if (!authed) {
    return <AuthPage onAuth={handleAuth} />;
  }

  return (
    <AppContext.Provider value={{ onAuthError: handleAuthError, requireRestart }}>
      <Router base="/">
        <Header onLogout={handleAuthError} onRestart={() => setRestartState('confirm')} />
        {restartPending && <RestartBanner onRestart={() => setRestartState('confirm')} />}
        <main class="page-content">
          <Route path="/" component={PluginsPage} />
          <Route path="/network" component={NetworkPage} />
        </main>
      </Router>
      {restartState && (
        <RestartOverlay
          state={restartState}
          pending={restartPending}
          onConfirm={handleRestartConfirm}
          onDismiss={() => setRestartState(null)}
        />
      )}
    </AppContext.Provider>
  );
}

// -------------------------------------------------------
// Restart
// -------------------------------------------------------

function RestartBanner({ onRestart }) {
  return (
    <div class="restart-bar">
      <div class="restart-bar-inner">
        <span>Restart required for changes to take effect</span>
        <button onClick={onRestart}>Restart now</button>
      </div>
    </div>
  );
}

function RestartOverlay({ state, pending, onConfirm, onDismiss }) {
  return (
    <div class="restart-backdrop">
      <article class="restart-dialog">
        {state === 'confirm' && (
          <>
            <h3>Restart Vessel Frame?</h3>
            <p>
              The app will restart in order to apply the settings changes.
              It will be briefly unresponsive during this process.
            </p>
            <div class="restart-actions">
              <button class="secondary" onClick={onDismiss}>
                {pending ? 'Later' : 'Cancel'}
              </button>
              <button onClick={onConfirm}>Restart</button>
            </div>
          </>
        )}

        {state === 'waiting' && (
          <>
            <h3 aria-busy="true">Restarting…</h3>
            <p>Waiting for Vessel Frame to come back. This page will reload on its own.</p>
          </>
        )}

        {state === 'failed' && (
          <>
            <h3>Restart did not complete</h3>
            <p>
              An error ocurred during the process and Vessel Frame did not restart successfully.
            </p>
            <div class="restart-actions">
              <button class="secondary" onClick={onDismiss}>Dismiss</button>
              <button onClick={() => window.location.reload()}>Reload</button>
            </div>
          </>
        )}
      </article>
    </div>
  );
}

// -------------------------------------------------------
// Header / nav
// -------------------------------------------------------

function NavLink({ href, children }) {
  const [location] = useLocation();
  const active = location === href || (href !== '/' && location.startsWith(href));
  return (
    <Link href={href} class={active ? 'active' : ''}>{children}</Link>
  );
}

function Header({ onLogout, onRestart }) {
  return (
    <header class="site-header">
      <div class="header-inner">
        <span class="brand">Vessel<span>Frame</span></span>
        <nav class="site-nav">
          <NavLink href="/">Plugins</NavLink>
          <NavLink href="/network">Network</NavLink>
          <button class="logout-btn" onClick={onRestart}>Restart</button>
          <button class="logout-btn" onClick={onLogout}>Sign out</button>
        </nav>
      </div>
    </header>
  );
}
