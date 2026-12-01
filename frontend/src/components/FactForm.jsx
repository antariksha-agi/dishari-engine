import { enumLabel, fieldMeta, stateOptions } from '../lib/phrases.js';

const UNIT_HINT = {
  rupees_per_year: 'Rupees per year',
  rupees: 'Rupees',
  percent: 'Percent',
  years: 'Years',
  acres: 'Acres',
};

function TriState({ id, value, onChange, label }) {
  const opts = [
    ['yes', 'Yes'],
    ['no', 'No'],
    ['', "Don't know"],
  ];
  return (
    <div className="tristate" role="radiogroup" aria-labelledby={`${id}-label`}>
      {opts.map(([v, text]) => (
        <button
          key={text}
          type="button"
          role="radio"
          aria-checked={value === v}
          className={`tristate-opt${value === v ? ' is-on' : ''}${v === '' ? ' is-unknown' : ''}`}
          onClick={() => onChange(v)}
          aria-label={`${label}: ${text}`}
        >
          {text}
        </button>
      ))}
    </div>
  );
}

function FieldInput({ field, meta, value, onChange, today }) {
  const id = `f-${field.replace(/\./g, '-')}`;
  const type = field === 'dob' ? 'date' : meta.type;

  if (type === 'boolean') {
    return <TriState id={id} value={value} onChange={onChange} label={meta.label} />;
  }
  if (field === 'state_of_residence') {
    return (
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Don't know</option>
        {stateOptions().map(([code, name]) => (
          <option key={code} value={code}>
            {name}
          </option>
        ))}
      </select>
    );
  }
  if (type === 'enum') {
    return (
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Don't know</option>
        {(meta.allowed_values ?? []).map((v) => (
          <option key={v} value={v}>
            {enumLabel(field, v)}
          </option>
        ))}
      </select>
    );
  }
  if (type === 'date') {
    return (
      <input id={id} type="date" value={value} max={today} onChange={(e) => onChange(e.target.value)} />
    );
  }
  if (type === 'integer' || type === 'decimal') {
    const rupees = meta.unit === 'rupees' || meta.unit === 'rupees_per_year';
    return (
      <div className={`num-wrap${rupees ? ' has-prefix' : ''}`}>
        {rupees && <span className="num-prefix">Rs.</span>}
        <input
          id={id}
          type="number"
          inputMode={type === 'integer' ? 'numeric' : 'decimal'}
          step={type === 'integer' ? 1 : 'any'}
          min={meta.minimum ?? 0}
          max={meta.maximum}
          value={value}
          placeholder="Leave blank if unknown"
          onChange={(e) => onChange(e.target.value)}
        />
      </div>
    );
  }
  return (
    <input
      id={id}
      type="text"
      value={value}
      placeholder="Leave blank if unknown"
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

export function FactForm({ fields, registry, values, onChange, today }) {
  return (
    <div className="fields">
      {fields.map((field) => {
        const meta = fieldMeta(registry, field);
        const id = `f-${field.replace(/\./g, '-')}`;
        const hint = field === 'dob' ? 'Used to work out age' : UNIT_HINT[meta.unit];
        return (
          <div className="field" key={field}>
            <label id={`${id}-label`} htmlFor={meta.type === 'boolean' ? undefined : id}>
              {meta.label}
              {hint && <span className="field-hint">{hint}</span>}
            </label>
            <FieldInput
              field={field}
              meta={meta}
              value={values[field] ?? ''}
              onChange={(v) => onChange(field, v)}
              today={today}
            />
          </div>
        );
      })}
    </div>
  );
}

/**
 * Turn form values into facts. Empty means unknown and is left out entirely:
 * never sent as zero, false or null. Returns { facts, problems }.
 */
export function buildFacts(fields, registry, values) {
  const facts = {};
  const problems = [];
  for (const field of fields) {
    const raw = values[field];
    if (raw === undefined || raw === '') continue;
    const meta = fieldMeta(registry, field);
    const type = field === 'dob' ? 'date' : meta.type;
    if (type === 'boolean') {
      facts[field] = raw === 'yes';
    } else if (type === 'integer') {
      const n = Number(raw);
      if (!Number.isInteger(n) || n < 0) problems.push(meta.label);
      else facts[field] = n;
    } else if (type === 'decimal') {
      const n = Number(raw);
      if (!Number.isFinite(n) || n < 0) problems.push(meta.label);
      else facts[field] = n;
    } else if (field === 'state_of_residence') {
      facts[field] = String(raw).trim().toUpperCase();
    } else {
      facts[field] = String(raw).trim();
    }
  }
  return { facts, problems };
}
