const SLICES = [
  { key: "negative", label: "Negative", color: "#FF6347" },
  { key: "neutral", label: "Neutral", color: "#FFD700" },
  { key: "positive", label: "Positive", color: "#32CD32" },
];

const RADIUS = 100;

function point(angle) {
  return [RADIUS + RADIUS * Math.sin(angle), RADIUS - RADIUS * Math.cos(angle)];
}

export function SentimentPie({ counts }) {
  const total = SLICES.reduce((sum, s) => sum + (counts[s.key] || 0), 0);
  if (!total) return null;

  let angle = 0;
  const paths = SLICES.filter((s) => counts[s.key] > 0).map((s) => {
    const fraction = counts[s.key] / total;
    if (fraction === 1) {
      return <circle key={s.key} cx={RADIUS} cy={RADIUS} r={RADIUS} fill={s.color} />;
    }
    const [x1, y1] = point(angle);
    angle += fraction * 2 * Math.PI;
    const [x2, y2] = point(angle);
    const largeArc = fraction > 0.5 ? 1 : 0;
    return (
      <path
        key={s.key}
        d={`M${RADIUS},${RADIUS} L${x1},${y1} A${RADIUS},${RADIUS} 0 ${largeArc} 1 ${x2},${y2} Z`}
        fill={s.color}
      />
    );
  });

  return (
    <div className="sentiment-pie">
      <svg viewBox={`0 0 ${RADIUS * 2} ${RADIUS * 2}`} role="img" aria-label="Sentiment distribution">
        {paths}
      </svg>
      <ul className="sentiment-legend">
        {SLICES.map((s) => (
          <li key={s.key}>
            <span className="legend-swatch" style={{ backgroundColor: s.color }} />
            {s.label}: {counts[s.key] || 0} ({(((counts[s.key] || 0) / total) * 100).toFixed(1)}%)
          </li>
        ))}
      </ul>
    </div>
  );
}
