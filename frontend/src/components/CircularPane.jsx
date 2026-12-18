import { useLayoutEffect, useMemo, useRef } from 'react';
import { layoutCircular } from '../lib/circular.js';

// The circular's stored text in Literata, one block per paragraph, with every span of the chosen
// leaf lit as one continuous band. The first span is the trace line's target and is scrolled into
// view (instantly: no scroll animation). Pieces are raw slices, so offsets map exactly.

export default function CircularPane({ title, text, spans, scrollKey, note }) {
  const paneRef = useRef(null);
  const raw = text || '';
  const paragraphs = useMemo(() => layoutCircular(raw, spans || []), [raw, spans]);

  useLayoutEffect(() => {
    if (scrollKey == null) return;
    const pane = paneRef.current;
    const first = pane?.querySelector('[data-trace-to]');
    if (!pane || !first) return;
    const top = first.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop;
    pane.scrollTop = Math.max(0, top - pane.clientHeight / 3);
    // Under a tall account summary the lit wording can still sit below the window: bring the page down to it.
    const below = first.getBoundingClientRect().bottom + 96 - window.innerHeight;
    if (below > 0) window.scrollBy({ top: below, behavior: 'instant' });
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
          {paragraphs.map((paragraph) => (
            <p key={paragraph.start} data-start={paragraph.start}>
              {paragraph.pieces.map((piece) => {
                const slice = raw.slice(piece.start, piece.end);
                return piece.lit ? (
                  <mark key={piece.start} className="lit" data-start={piece.start} data-end={piece.end}
                    data-trace-to={piece.first ? '' : undefined}>{slice}</mark>
                ) : (
                  <span key={piece.start}>{slice}</span>
                );
              })}
            </p>
          ))}
        </div>
      </div>
    </section>
  );
}
