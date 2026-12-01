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
