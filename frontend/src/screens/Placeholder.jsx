import Icon from '../components/Icon.jsx';

// Steps that arrive in the next stage. Each says what the step is for and where to go meanwhile.

const TEXT = {
  circular: {
    title: 'Circular',
    lead: 'Paste a circular and compile it into a rule whose every condition quotes its source.',
    points: [
      ['Paste', 'The text exactly as it was approved in the source index.'],
      ['Compile', 'Each condition is tied to the sentence it was read from.'],
      ['Verify', 'Five checks run before anyone can sign the rule off.'],
    ],
    now: 'Compiling from this screen arrives in the next stage. Rules already stored can be read now.',
    go: ['rule', 'Open the stored rules'],
  },
  signoff: {
    title: 'Sign-off',
    lead: 'A second officer approves or rejects the exact revision. Nobody can approve a rule they wrote.',
    points: [
      ['Read', 'The rule and the circular side by side.'],
      ['Decide', 'Approve, or reject with a reason.'],
      ['Final', 'A decision cannot be changed. A correction needs a new revision.'],
    ],
    now: 'Signing from this screen arrives in the next stage. Signed-off rules can already screen a book.',
    go: ['book', 'Go to the Book step'],
  },
  report: {
    title: 'Report',
    lead: 'A printable exception report: every flagged account, with the condition and wording behind it.',
    points: [
      ['Counts', 'What was screened, under which revision, on which date.'],
      ['Accounts', 'Each flagged account with its verdict and clause.'],
      ['Trace', 'The sentence in the circular that each verdict rests on.'],
    ],
    now: 'The printable report arrives in the next stage. The flagged accounts are on the Book step.',
    go: ['book', 'See the flagged accounts'],
  },
};

export default function Placeholder({ step, reachable, onGo }) {
  const text = TEXT[step];
  const [target, label] = text.go;
  return (
    <div className="screen placeholder">
      <header className="page-head">
        <div>
          <h1>{text.title}</h1>
          <p className="lead">{text.lead}</p>
        </div>
      </header>
      <section className="panel">
        <dl className="points">
          {text.points.map(([term, detail]) => (
            <div key={term}>
              <dt>{term}</dt>
              <dd>{detail}</dd>
            </div>
          ))}
        </dl>
        <div className="placeholder-now">
          <p>{text.now}</p>
          <button type="button" className="primary" disabled={!reachable[target]} onClick={() => onGo(target)}>
            {label}<Icon name="right" />
          </button>
        </div>
      </section>
    </div>
  );
}
