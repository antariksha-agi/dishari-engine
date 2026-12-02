import { useState } from 'react'
import './App.css'
function App() {
  const[schemeName,setSchemeName] = useState('')
  const[sourceText,setSourceText]=useState('')
  const[result, setResult]=useState(null)
  const[loading,setLoading]=useState(false)
  const[error, setError]=useState('')
  const handleCompile = async () => {
  setLoading(true)
  setError('')
  setResult(null)

  try {
    const response = await fetch(
      `${import.meta.env.VITE_API_URL}/compile`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          name: schemeName,
          source_text: sourceText
        })
      }
    )

    const data = await response.json()

    if (!response.ok) {
      throw new Error(data.error || 'Compilation failed')
    }

    setResult(data)

  } catch (err) {
    setError(err.message)
  } finally {
    setLoading(false)
  }
}
 return (
  <div className="app">

    <header>
      <h1>Dishari</h1>
      <p>Government Scheme Eligibility Assistant</p>
    </header>

    <main>
      <h2>Compile Government Scheme</h2>

      <input
        type="text"
        placeholder="Enter scheme name"
        value={schemeName}
        onChange={(e) => setSchemeName(e.target.value)}
      />

      <textarea
        placeholder="Paste government scheme eligibility text here..."
        value={sourceText}
        onChange={(e) => setSourceText(e.target.value)}
      />

      <button
        onClick={handleCompile}
        disabled={loading}
      >
        {loading ? 'Compiling...' : 'Compile Scheme'}
      </button>

      {error && <p>{error}</p>}

      {result && (
        <pre>{JSON.stringify(result, null, 2)}</pre>
      )}

    </main>
 </div>
 )

}
export default App
=======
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