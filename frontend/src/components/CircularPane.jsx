import { useLayoutEffect, useMemo, useRef } from 'react';

// The circular's stored text in Literata, with every span of the chosen leaf lit. The first span
// is the trace line's target and is scrolled into view (instantly: no scroll animation).

function segments(text, spans) {
  const out = [];
  let cursor = 0;
  spans.forEach(([start, end], index) => {
    if (start < cursor) return; // overlapping spans: keep the earlier one
    if (start > cursor) out.push({ text: text.slice(cursor, start) });
    out.push({ text: text.slice(start, end), lit: true, first: index === 0 });
    cursor = end;
  });
  if (cursor < text.length) out.push({ text: text.slice(cursor) });
  return out;
}

export default function CircularPane({ title, text, spans, scrollKey, note }) {
  const paneRef = useRef(null);
  const parts = useMemo(() => segments(text || '', spans || []), [text, spans]);

  useLayoutEffect(() => {
    if (scrollKey == null) return;
    const pane = paneRef.current;
    const first = pane?.querySelector('[data-trace-to]');
    if (!pane || !first) return;
    const target = first.offsetTop - pane.clientHeight / 3;
    pane.scrollTop = Math.max(0, target);
  }, [scrollKey]);

  return (
    <section className="circular-pane" aria-label="Circular text">
      <div className="pane-head">
        <h2>{title}</h2>
        {spans && spans.length > 1 && (
          <p className="pane-note">This wording appears {spans.length} times in the circular.</p>
        )}
        {note && <p className="pane-note">{note}</p>}
      </div>
      <div className="circular-scroll" ref={paneRef} data-pane tabIndex={0} aria-label="Circular, scrollable">
        <div className="circular">
          {parts.map((part, index) => (part.lit ? (
            <mark key={index} className="lit" data-trace-to={part.first ? '' : undefined}>{part.text}</mark>
          ) : (
            <span key={index}>{part.text}</span>
          )))}
        </div>
      </div>
    </section>
  );
}
