import { useState } from 'preact/hooks';
import { Router, Route, Link, useLocation } from 'wouter';
import { getToken, clearToken, restartSystem, waitForBackend } from './api';
import { AppContext } from './context';
import { AuthPage } from './pages/AuthPage';
import { PluginsPage } from './pages/PluginsPage';
import { NetworkPage } from './pages/NetworkPage';

export function App() {
  const [authed, setAuthed] = useState(!!getToken());
  const [restartState, setRestartState] = useState(null);

  function handleAuth() {
    setAuthed(true);
  }

  function handleAuthError() {
    clearToken();
    setAuthed(false);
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
      window.location.reload();
    } else {
      setRestartState('failed');
    }
  }

  if (!authed) {
    return <AuthPage onAuth={handleAuth} />;
  }

  return (
    <AppContext.Provider value={{ onAuthError: handleAuthError }}>
      <Router base="/">
        <Header onLogout={handleAuthError} onRestart={() => setRestartState('confirm')} />
        <main class="page-content">
          <Route path="/" component={PluginsPage} />
          <Route path="/network" component={NetworkPage} />
        </main>
      </Router>
      {restartState && (
        <RestartOverlay
          state={restartState}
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

function RestartOverlay({ state, onConfirm, onDismiss }) {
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
              <button class="secondary" onClick={onDismiss}>Cancel</button>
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
