import Icon from '../components/Icon.jsx';

// The step that arrives in the next stage. Each says what the step is for and where to go meanwhile.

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
