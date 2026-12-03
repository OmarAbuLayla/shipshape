import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { highlightPython } from "../lib/highlight";
import { useLoad } from "../lib/hooks";
import type { CorpusItem, CorpusStatus, Verdict } from "../lib/types";

const VERDICTS: { key: Verdict; label: string; hint: string }[] = [
  { key: "y", label: "Real problem", hint: "y" },
  { key: "n", label: "False alarm", hint: "n" },
  { key: "i", label: "Intended", hint: "i" },
  { key: "?", label: "Can't tell", hint: "?" },
];

/** Label a fixed sample of corpus findings, one place at a time, to measure each check. */
export function CorpusPage() {
  const status = useLoad(() => api.corpus(), []);
  const [live, setLive] = useState<CorpusStatus | null>(null);
  const current = live ?? status.data;
  const [params, setParams] = useSearchParams();
  const asked = params.get("i");
  const index = asked !== null ? Number(asked) : (current?.next_index ?? null);
  const go = (i: number) => setParams({ i: String(i) });

  if (status.error) return <div className="page"><div className="form-error">{status.error}</div></div>;
  if (!current) return <div className="page"><div className="spinner" /></div>;
  if (!current.available) {
    return (
      <div className="page empty">
        No corpus sample on this computer. Run <code>shipshape corpus sample</code> first.
      </div>
    );
  }
  const done = current.labelled === current.total;
  return (
    <div className="page corpus-page">
      <p className="eyebrow">Corpus · scan {current.scan}</p>
      <h1>Label findings</h1>
      <p className="muted lead">
        Is each flagged place a real problem? Your labels stay in <code>local/corpus/labels.yaml</code> and give
        each check a measured precision.
      </p>
      <div className="corpus-progress" aria-label={`${current.labelled} of ${current.total} labelled`}>
        <span style={{ width: `${(100 * current.labelled) / Math.max(current.total, 1)}%` }} />
      </div>
      <p className="muted small">
        {current.labelled} of {current.total} labelled{done ? " — all done." : "."}
      </p>
      {index !== null && index < current.total ? (
        <ItemCard key={index} index={index} onSaved={setLive} go={go} total={current.total} />
      ) : (
        <div className="card empty">Every place in the sample has a label. See the table below, or run <code>shipshape corpus report</code>.</div>
      )}
      <CheckTable status={current} />
    </div>
  );
}

function ItemCard({
  index,
  total,
  onSaved,
  go,
}: {
  index: number;
  total: number;
  onSaved: (status: CorpusStatus) => void;
  go: (index: number) => void;
}) {
  const item = useLoad(() => api.corpusItem(index), [index]);
  const [typed, setTyped] = useState<string | null>(null); // null: keep the saved note
  const note = typed ?? item.data?.note ?? "";
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const noteRef = useRef<HTMLInputElement>(null);

  const save = async (verdict: Verdict) => {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      onSaved(await api.label(index, verdict, note));
      go(Math.min(index + 1, total));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSaving(false);
    }
  };
  const saveRef = useRef(save);
  useEffect(() => {
    saveRef.current = save;
  });

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement) {
        if (event.key === "Escape") (event.target as HTMLElement).blur();
        return;
      }
      const verdict = VERDICTS.find((v) => v.key === event.key.toLowerCase());
      if (verdict) {
        event.preventDefault();
        void saveRef.current(verdict.key);
      } else if (event.key === "ArrowLeft" && index > 0) go(index - 1);
      else if (event.key === "ArrowRight" && index + 1 < total) go(index + 1);
      else if (event.key === "/") {
        event.preventDefault();
        noteRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [index, total, go]);

  if (item.error) return <div className="form-error">{item.error}</div>;
  if (!item.data) return <div className="card"><div className="spinner" /></div>;
  const data: CorpusItem = item.data;
  const where = [data.path, data.cell ? `cell ${data.cell}` : null, data.start_line ? `line ${data.start_line}` : null]
    .filter(Boolean)
    .join(" · ");
  return (
    <section className="card corpus-item">
      <div className="corpus-meta">
        <span className="chip accent">{data.check_id}</span>
        <span className="muted small">
          {data.project}
          {data.category && ` · ${data.category}`}
        </span>
        <span className="muted small corpus-count">
          {index + 1} / {data.total}
        </span>
      </div>
      <h2>{data.title}</h2>
      <p>{data.message}</p>
      {data.evidence && <p className="muted small mono">{data.evidence}</p>}
      <p className="mono small corpus-where">{where}</p>
      {data.lines.length > 0 ? (
        <pre className="corpus-code">
          {data.lines.map((line) => (
            <span key={line.number} className={`ln${line.number === data.start_line ? " hit" : ""}`}>
              <span className="num">{line.number}</span>
              {highlightPython(line.text).map((token, k) =>
                token.kind === "plain" ? token.text : <span key={k} className={`tok-${token.kind}`}>{token.text}</span>,
              )}
              {"\n"}
            </span>
          ))}
        </pre>
      ) : (
        <p className="muted small">No code to show: this finding is about the project as a whole, or the file is not in the fetched code.</p>
      )}
      <input
        ref={noteRef}
        className="input"
        placeholder="Note (optional, press / to type)"
        value={note}
        maxLength={500}
        onChange={(event) => setTyped(event.target.value)}
      />
      <div className="corpus-actions">
        {VERDICTS.map((v) => (
          <button
            key={v.key}
            className={`btn${data.verdict === v.key ? " primary" : ""}`}
            disabled={saving}
            onClick={() => void save(v.key)}
          >
            {v.label} <kbd>{v.hint}</kbd>
          </button>
        ))}
        <span className="corpus-nav">
          <button className="btn ghost small" disabled={index === 0} onClick={() => go(index - 1)}>
            ← Back
          </button>
          <button className="btn ghost small" disabled={index + 1 >= total} onClick={() => go(index + 1)}>
            Skip →
          </button>
        </span>
      </div>
      {error && <div className="form-error">{error}</div>}
    </section>
  );
}

function CheckTable({ status }: { status: CorpusStatus }) {
  return (
    <section className="sec">
      <h2>Per check</h2>
      <table className="corpus-table">
        <thead>
          <tr>
            <th>Check</th>
            <th>Labelled</th>
            <th>Precision</th>
            <th>Verdict</th>
          </tr>
        </thead>
        <tbody>
          {status.checks.map((c) => (
            <tr key={c.check_id}>
              <td className="mono">{c.check_id}</td>
              <td>
                {c.labelled}/{c.sampled}
              </td>
              <td>{c.precision === null ? "" : `${Math.round(c.precision * 100)}%`}</td>
              <td className={c.verdict === "more labels" ? "muted" : ""}>{c.verdict}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
