import { useCallback, useEffect, useMemo, useState } from 'react';
import { api, hasKey, onKeyCleared } from '../api.js';
import { Direction, Hash, ReviewBadge, commonDirection } from '../components/common.jsx';
import Icon from '../components/Icon.jsx';
import RuleTree from '../components/RuleTree.jsx';
import { groupIndian, longDate } from '../lib/format.js';
import { ruleRows } from '../lib/rule.js';
import { reasonWords } from '../lib/wording.js';

// Maker-checker: a second officer approves or rejects one exact revision. The officer is whoever
// the key in the header belongs to; the server refuses an author approving their own revision.

/** Direction for a refused decision, in the console's words; the server's line follows it. */
function decisionDirection(error) {
  const message = error.message || '';
  if (error.status === 409 && /author/i.test(message)) {
    return 'You wrote this revision, so you cannot approve it. A second officer must sign it with their own key.';
  }
  if (error.status === 409 && /already has/i.test(message)) return 'This revision already has a decision. Refresh the queue.';
  if (error.status === 409) return 'The verifier held this revision back, so it cannot be signed. Write a new revision first.';
  if (error.status === 401) return 'That key was not accepted. Paste your officer key again.';
  if (error.status === 403) return 'This key cannot sign rules. Use your own officer key, not the admin key.';
  if (error.status === 422) return 'The decision was refused. A rejection needs a reason.';
  if (error.status === 404) return 'This revision is no longer on the server. Refresh the queue.';
  if (error.status === 503) return 'Signing is switched off on this server: no officer keys are set. Tell the operator.';
  return commonDirection(error) || 'The decision was not recorded. Give the operator the line below.';
}

function madeBy(item, details) {
  if (item.method === 'officer' && item.author) return item.author;
  if (details?.author) return details.author;
  return 'The model (compiled draft)';
}

export default function SignoffScreen({ registry, revisions, loadRevision, onDecided, onOpenRule }) {
  const [queue, setQueue] = useState(null);
  const [queueError, setQueueError] = useState(null);
  const [chosen, setChosen] = useState(null);
  const [decided, setDecided] = useState({}); // `${id}@${version}` -> ReviewDecision
  const [loading, setLoading] = useState(false);

  const refresh = useCallback(() => {
    setLoading(true);
    setQueueError(null);
    api.reviewQueue().then(
      (list) => { setQueue(Array.isArray(list) ? list : []); setLoading(false); },
      (error) => { setQueueError(error); setLoading(false); },
    );
  }, []);

  useEffect(() => { refresh(); }, [refresh]);

  // Revisions decided in this tab stay listed, so their filled boxes stay on screen.
  const items = useMemo(() => {
    const list = [...(queue || [])];
    for (const decision of Object.values(decided)) {
      if (!list.some((item) => item.scheme_id === decision.scheme_id && item.version === decision.version)) {
        list.push({ ...decision.item, review_state: decision.decision });
      }
    }
    return list.sort((a, b) => a.scheme_id.localeCompare(b.scheme_id) || a.version - b.version);
  }, [queue, decided]);

  const current = chosen ? items.find((item) => `${item.scheme_id}@${item.version}` === chosen) : null;

  return (
    <div className="screen signoff-screen">
      <header className="page-head">
        <div>
          <h1>Sign-off</h1>
          <p className="lead">A second officer approves or rejects the exact revision. Nobody can approve a rule they wrote.</p>
        </div>
      </header>

      <section className="panel signoff-queue" aria-label="Revisions waiting for a second officer">
        <div className="section-head queue-head">
          <h2>Waiting for a second officer</h2>
          <button type="button" onClick={refresh} disabled={loading}>{loading ? 'Refreshing' : 'Refresh the queue'}</button>
        </div>
        {queueError && <Direction text={commonDirection(queueError) || 'The queue could not be loaded.'} error={queueError} />}
        {queue && items.length === 0 && (
          <p className="empty">Nothing is waiting. Every stored revision already has a decision, or was held back by the verifier.</p>
        )}
        {items.length > 0 && (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Scheme</th>
                  <th scope="col">Revision</th>
                  <th scope="col">Made by</th>
                  <th scope="col">Review</th>
                  <th scope="col"><span className="visually-hidden">Open</span></th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const key = `${item.scheme_id}@${item.version}`;
                  return (
                    <tr key={key} className={`clickable${chosen === key ? ' is-chosen' : ''}`} onClick={() => {
                      setChosen(key);
                      loadRevision(item.scheme_id, item.version);
                    }}>
                      <td>{item.name}</td>
                      <td><span className="rule-id">{item.scheme_id} v{item.version}</span></td>
                      <td>{madeBy(item, null)}</td>
                      <td><ReviewBadge state={decided[key]?.decision || item.review_state} /></td>
                      <td className="row-arrow">
                        <button type="button" className="link" onClick={(event) => {
                          event.stopPropagation();
                          setChosen(key);
                          loadRevision(item.scheme_id, item.version);
                        }}>Review<Icon name="right" /></button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {current && (
        <Decision
          key={chosen}
          item={current}
          entry={revisions[chosen]}
          registry={registry}
          decision={decided[chosen] || null}
          onDecision={(decision) => {
            setDecided((all) => ({ ...all, [chosen]: { ...decision, item: current } }));
            onDecided(current.scheme_id, current.version);
            refresh();
          }}
          onOpenRule={onOpenRule}
        />
      )}
    </div>
  );
}

function Decision({ item, entry, registry, decision, onDecision, onOpenRule }) {
  const [keyHeld, setKeyHeld] = useState(hasKey());
  const [reason, setReason] = useState('');
  const [rejecting, setRejecting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState(null);
  const [selectedPath, setSelectedPath] = useState(null);

  // The key lives outside React; poll lightly so the buttons follow the header field.
  useEffect(() => {
    const timer = setInterval(() => setKeyHeld(hasKey()), 500);
    const stop = onKeyCleared(() => setKeyHeld(false));
    return () => { clearInterval(timer); stop(); };
  }, []);

  const details = entry?.data || null;
  const rule = details?.envelope?.rule;
  const rows = useMemo(() => (rule ? ruleRows(rule) : []), [rule]);
  const compiledAt = typeof details?.envelope?.compiled_at === 'string' ? details.envelope.compiled_at : null;
  const records = Array.isArray(details?.attested_reasons) ? details.attested_reasons : [];
  const confirmed = records.filter((record) => record.attested);

  const decide = async (kind) => {
    setRefusal(null);
    if (kind === 'reject' && !reason.trim()) {
      setRefusal({ text: 'Write the reason for rejecting it. The author reads it before writing a new revision.' });
      return;
    }
    setBusy(true);
    try {
      const result = kind === 'approve'
        ? await api.approve(item.scheme_id, item.version)
        : await api.reject(item.scheme_id, item.version, reason.trim());
      onDecision(result);
    } catch (error) {
      setRefusal({ text: decisionDirection(error), error });
    } finally {
      setBusy(false);
    }
  };

  const final = Boolean(decision);
  return (
    <section className="signoff-detail" aria-label={`Decision on ${item.scheme_id} v${item.version}`}>
      <div className="revision-line">
        <h2>{item.name}</h2>
        <div className="revision-facts">
          <span className="rule-id">{item.scheme_id} v{item.version}</span>
          <ReviewBadge state={decision?.decision || item.review_state} />
          {details?.envelope?.source_hash && <span>Source <Hash value={details.envelope.source_hash} /></span>}
          <button type="button" className="link" onClick={() => onOpenRule(item.scheme_id, item.version)}>
            Read it against the circular<Icon name="right" />
          </button>
        </div>
      </div>

      <div className="signoff-layout">
        <div className="panel signoff-rule">
          <h3>What you are signing</h3>
          {entry?.loading && <p className="empty" role="status">Loading the rule.</p>}
          {entry?.error && <Direction text={commonDirection(entry.error) || 'The rule could not be loaded.'} error={entry.error} />}
          {rows.length > 0 && (
            <RuleTree rows={rows} registry={registry} details={details} selectedPath={selectedPath} onSelect={setSelectedPath} markedPaths={[]} />
          )}
          {confirmed.length > 0 && (
            <div className="findings">
              <h3>Points the author confirmed</h3>
              <ul>
                {confirmed.flatMap((record, index) => (record.attestations || []).map((att, inner) => (
                  <li key={`${index}.${inner}`}>
                    {reasonWords(record.reason, registry, rule).heading}. Confirmed by {att.attested_by}: {att.justification}
                  </li>
                )))}
              </ul>
              <p className="hint">{groupIndian(confirmed.length)} {confirmed.length === 1 ? 'point' : 'points'} rest on the author&apos;s word. Read each one before you sign.</p>
            </div>
          )}
        </div>

        <div className="signoff-boxes">
          <div className="sign-box">
            <p className="sign-label">Made by</p>
            <p className="sign-name">{madeBy(item, details)}</p>
            {compiledAt && <p className="sign-when">{longDate(compiledAt.slice(0, 10))}</p>}
          </div>

          <div className={`sign-box${final ? ` is-${decision.decision}` : ' is-open'}`}>
            <p className="sign-label">{decision?.decision === 'rejected' ? 'Rejected by' : 'Checked by'}</p>
            {final ? (
              <>
                <p className="sign-name">{decision.reviewer}</p>
                <p className="sign-when">{longDate(String(decision.decided_at).slice(0, 10))}</p>
                {decision.reason && <p className="sign-reason">Reason: {decision.reason}</p>}
              </>
            ) : (
              <p className="sign-name is-waiting">Waiting for a second officer</p>
            )}
          </div>

          {refusal && (
            <div className="sign-refusal" role="alert">
              <p>{refusal.text}</p>
              {refusal.error?.message && <p className="server-line">Server said: {refusal.error.message}</p>}
            </div>
          )}

          {!final && (
            <div className="sign-actions">
              {!keyHeld && <p className="hint"><Icon name="lock" size={14} /> Paste your officer key in the header to sign.</p>}
              {!rejecting ? (
                <div className="sign-buttons">
                  <button type="button" className="primary approve" disabled={!keyHeld || busy || !details} onClick={() => decide('approve')}>
                    <Icon name="check" />{busy ? 'Signing' : 'Approve this revision'}
                  </button>
                  <button type="button" disabled={!keyHeld || busy} onClick={() => setRejecting(true)}>Reject</button>
                </div>
              ) : (
                <div className="reject-form">
                  <label>
                    <span>Reason for rejecting</span>
                    <textarea rows={3} value={reason} onChange={(event) => setReason(event.target.value)} />
                  </label>
                  <div className="sign-buttons">
                    <button type="button" className="reject" disabled={!keyHeld || busy} onClick={() => decide('reject')}>
                      <Icon name="cross" />{busy ? 'Recording' : 'Reject this revision'}
                    </button>
                    <button type="button" className="link" onClick={() => { setRejecting(false); setRefusal(null); }}>Cancel</button>
                  </div>
                </div>
              )}
              <p className="hint">A decision is final. A correction needs a new revision.</p>
            </div>
          )}
          {decision?.decision === 'approved' && (
            <p className="sign-done" role="status"><Icon name="check" /> Signed off. This revision can now screen a book.</p>
          )}
        </div>
      </div>
    </section>
  );
}
