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
  const reviewing = current.review.length > 0;
  const done = reviewing ? current.reviewed === current.review.length : current.labelled === current.total;
  // The places to step through: the review queue after AI labelling, otherwise all of them.
  const order = reviewing ? current.review : Array.from({ length: current.total }, (_, i) => i);
  return (
    <div className="page corpus-page">
      <p className="eyebrow">Corpus · scan {current.scan}</p>
      <h1>Label findings</h1>
      <p className="muted lead">
        {reviewing
          ? "An AI labelled every place. Check its doubts and a spot check of the rest: do you agree? "
          : "Is each flagged place a real problem? "}
        Your labels stay in <code>local/corpus/labels.yaml</code> and give each check a measured precision.
      </p>
      <Progress
        done={reviewing ? current.reviewed : current.labelled}
        total={reviewing ? current.review.length : current.total}
        what={reviewing ? "checked by you" : "labelled"}
        finished={done}
      />
      {index !== null && index < current.total ? (
        <ItemCard key={index} index={index} onSaved={setLive} go={go} order={order} />
      ) : (
        <div className="card empty">
          {reviewing ? "You've checked every place in the review queue." : "Every place in the sample has a label."} See
          the table below, or run <code>shipshape corpus report</code>.
        </div>
      )}
      <CheckTable status={current} />
    </div>
  );
}

function Progress({ done, total, what, finished }: { done: number; total: number; what: string; finished: boolean }) {
  return (
    <>
      <div className="corpus-progress" aria-label={`${done} of ${total} ${what}`}>
        <span style={{ width: `${(100 * done) / Math.max(total, 1)}%` }} />
      </div>
      <p className="muted small">
        {done} of {total} {what}
        {finished ? " — all done." : "."}
      </p>
    </>
  );
}

const VERDICT_NAME: Record<Verdict, string> = Object.fromEntries(VERDICTS.map((v) => [v.key, v.label])) as Record<
  Verdict,
  string
>;

function ItemCard({
  index,
  order,
  onSaved,
  go,
}: {
  index: number;
  order: number[];
  onSaved: (status: CorpusStatus) => void;
  go: (index: number) => void;
}) {
  const position = order.indexOf(index);
  const previous = position > 0 ? order[position - 1] : position < 0 ? order.filter((i) => i < index).pop() : undefined;
  const following = position >= 0 ? order[position + 1] : order.find((i) => i > index);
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
      const status = await api.label(index, verdict, note);
      onSaved(status);
      go(following ?? status.next_index ?? status.total);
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
      } else if (event.key === "ArrowLeft" && previous !== undefined) go(previous);
      else if (event.key === "ArrowRight" && following !== undefined) go(following);
      else if (event.key === "/") {
        event.preventDefault();
        noteRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [previous, following, go]);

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
          {position >= 0 ? `${position + 1} / ${order.length}` : `#${index + 1}`}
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
      {data.ai_verdict && (
        <div className="corpus-ai">
          <span className="chip neutral">AI: {VERDICT_NAME[data.ai_verdict]}</span>
          <span>{data.ai_reason || "No reason given."}</span>
        </div>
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
            className={`btn${data.verdict === v.key && data.labeller === "person" ? " primary" : ""}`}
            disabled={saving}
            onClick={() => void save(v.key)}
          >
            {v.label} <kbd>{v.hint}</kbd>
          </button>
        ))}
        <span className="corpus-nav">
          <button
            className="btn ghost small"
            disabled={previous === undefined}
            onClick={() => previous !== undefined && go(previous)}
          >
            ← Back
          </button>
          <button
            className="btn ghost small"
            disabled={following === undefined}
            onClick={() => following !== undefined && go(following)}
          >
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
