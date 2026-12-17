const TEXT = {
  circular: {
    title: 'Circular',
    body: 'Pasting and compiling a circular arrives in the next stage. For now, open a stored rule on the Rule step.',
  },
  signoff: {
    title: 'Sign-off',
    body: 'Signing a revision off arrives in the next stage. Signed-off rules are already listed on the Book step.',
  },
  report: {
    title: 'Report',
    body: 'The printable exception report arrives in the next stage. The flagged accounts are on the Book step.',
  },
};

export default function Placeholder({ step }) {
  const text = TEXT[step];
  return (
    <div className="screen placeholder">
      <h1>{text.title}</h1>
      <p className="empty">{text.body}</p>
    </div>
  );
}
