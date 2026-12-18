import { useEffect, useLayoutEffect, useRef } from 'react';

// The console's one animation: a line from the chosen rule leaf to the first lit span of the
// circular, drawn in with stroke-dashoffset over about 300 ms. Under prefers-reduced-motion it
// appears drawn. The ends are the elements marked data-trace-from and data-trace-to inside the
// container. When either end is scrolled out of its pane, the line is hidden.

const DRAW_MS = 300;
const GAP = 6;
const DOT_R = 3.5;
const MARGIN = 12;

function reducedMotion() {
  return typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
}

function visibleWithin(el, firstLine = false) {
  // For a lit span that wraps, land on its first line box, where the reader starts.
  const rect = (firstLine && el.getClientRects()[0]) || el.getBoundingClientRect();
  const pane = el.closest('[data-pane]');
  if (!pane) return rect;
  const box = pane.getBoundingClientRect();
  const middle = rect.top + rect.height / 2;
  return middle >= box.top && middle <= box.bottom ? rect : null;
}

function measure(container) {
  const from = container.querySelector('[data-trace-from]');
  const to = container.querySelector('[data-trace-to]');
  if (!from || !to) return null;
  const a = visibleWithin(from);
  const b = visibleWithin(to, true);
  if (!a || !b) return null;
  const origin = container.getBoundingClientRect();
  const x1 = a.right - origin.left;
  const y1 = a.top + Math.min(a.height / 2, 14) - origin.top;
  // Land in the margin beside the lit line, not on the band itself: a span can start mid-line, and
  // the line must never cross the words before it. The pane's padding (styles.css) leaves room.
  const block = to.closest('p')?.getBoundingClientRect() || b;
  const edge = Math.min(b.left, block.left) - MARGIN - origin.left;
  const x2 = edge - GAP;
  const y2 = b.top + b.height / 2 - origin.top;
  const bend = Math.max(24, (x2 - x1) / 2);
  return { d: `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`, dotX: edge, y2 };
}

export default function TraceLine({ containerRef, drawKey }) {
  const pathRef = useRef(null);
  const dotRef = useRef(null);
  const animating = useRef(false);

  const place = (animate) => {
    const container = containerRef.current;
    const path = pathRef.current;
    if (!container || !path) return;
    const dot = dotRef.current;
    const end = measure(container);
    if (!end) {
      path.style.visibility = 'hidden';
      dot.style.visibility = 'hidden';
      return;
    }
    path.setAttribute('d', end.d);
    path.style.visibility = 'visible';
    // The landing dot is placed, not animated.
    dot.setAttribute('cx', String(end.dotX));
    dot.setAttribute('cy', String(end.y2));
    dot.style.visibility = 'visible';
    const length = path.getTotalLength();
    path.style.strokeDasharray = `${length}`;
    if (!animate || reducedMotion()) {
      path.style.transition = 'none';
      path.style.strokeDashoffset = '0';
      return;
    }
    animating.current = true;
    path.style.transition = 'none';
    path.style.strokeDashoffset = `${length}`;
    path.getBoundingClientRect();
    path.style.transition = `stroke-dashoffset ${DRAW_MS}ms ease-out`;
    path.style.strokeDashoffset = '0';
    window.setTimeout(() => {
      animating.current = false;
      place(false);
    }, DRAW_MS + 20);
  };

  useLayoutEffect(() => {
    if (drawKey == null) {
      if (pathRef.current) pathRef.current.style.visibility = 'hidden';
      if (dotRef.current) dotRef.current.style.visibility = 'hidden';
      return;
    }
    place(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drawKey]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return undefined;
    const follow = () => {
      if (!animating.current && drawKey != null) place(false);
    };
    window.addEventListener('resize', follow);
    container.addEventListener('scroll', follow, true);
    window.addEventListener('scroll', follow, true);
    return () => {
      window.removeEventListener('resize', follow);
      container.removeEventListener('scroll', follow, true);
      window.removeEventListener('scroll', follow, true);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drawKey]);

  return (
    <svg className="trace-layer" aria-hidden="true" focusable="false">
      <path ref={pathRef} className="trace-line" fill="none" />
      <circle ref={dotRef} className="trace-dot" r={DOT_R} />
    </svg>
  );
}
