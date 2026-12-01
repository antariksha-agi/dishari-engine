import { useEffect, useState } from 'react';
import { api, MOCK_MODE } from './api.js';
import { errorText } from './lib/messages.js';
import { AddScheme } from './components/AddScheme.jsx';
import { CheckEligibility } from './components/CheckEligibility.jsx';
import { CompassMark, ErrorNote, Spinner } from './components/common.jsx';

const TABS = [
  { id: 'check', label: 'Check eligibility' },
  { id: 'add', label: 'Add scheme' },
];

export default function App() {
  const [tab, setTab] = useState('check');
  const [registry, setRegistry] = useState(null);
  const [registryError, setRegistryError] = useState(null);
  const [schemesVersion, setSchemesVersion] = useState(0);

  useEffect(() => {
    api
      .registry()
      .then(setRegistry)
      .catch((e) => setRegistryError(errorText(e, 'load')));
  }, []);

  function onTabKey(e) {
    const i = TABS.findIndex((t) => t.id === tab);
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      const next = TABS[(i + (e.key === 'ArrowRight' ? 1 : TABS.length - 1)) % TABS.length];
      setTab(next.id);
      document.getElementById(`tab-${next.id}`)?.focus();
    }
  }

  return (
    <div className="shell">
      <header className="header">
        <div className="brand">
          <CompassMark />
          <div>
            <p className="wordmark">Dishari</p>
            <p className="tagline">Every verdict, with the rule it came from</p>
          </div>
        </div>
        {MOCK_MODE && (
          <span className="mock-badge" title="Using built-in sample data. No real service is contacted.">
            Mock mode
          </span>
        )}
      </header>

      <nav className="tabs" role="tablist" aria-label="Sections" onKeyDown={onTabKey}>
        {TABS.map((t) => (
          <button
            key={t.id}
            id={`tab-${t.id}`}
            role="tab"
            type="button"
            aria-selected={tab === t.id}
            aria-controls={`panel-${t.id}`}
            tabIndex={tab === t.id ? 0 : -1}
            className={`tab${tab === t.id ? ' is-on' : ''}`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
          </button>
        ))}
      </nav>

      <main>
        {registryError && <ErrorNote error={registryError} />}
        {!registry && !registryError && (
          <div className="card">
            <Spinner label="Loading…" />
          </div>
        )}
        {registry && (
          <>
            <div id="panel-check" role="tabpanel" aria-labelledby="tab-check" hidden={tab !== 'check'}>
              <CheckEligibility registry={registry} schemesVersion={schemesVersion} />
            </div>
            <div id="panel-add" role="tabpanel" aria-labelledby="tab-add" hidden={tab !== 'add'}>
              <AddScheme registry={registry} onCompiled={() => setSchemesVersion((v) => v + 1)} />
            </div>
          </>
        )}
      </main>

      <footer className="page-footer">
        Dishari gives screening results from published scheme rules. Your answers are not stored in
        this browser.
      </footer>
    </div>
  );
}
