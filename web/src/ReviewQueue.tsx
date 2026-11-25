import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, decide, fetchReviewQueue, type Decision, type HeldMedia, type Identity } from "./api";

// Four states, each rendered differently so a moderator can always tell them apart:
//   loading  first load, nothing known yet
//   failed   the request failed; any items shown are from the last good load and marked out of date
//   ready    items.length === 0 is a genuinely empty queue, confirmed by a successful request
type QueueState =
  | { kind: "loading" }
  | { kind: "failed"; error: ApiError; stale: { items: HeldMedia[]; loadedAt: Date } | null }
  | { kind: "ready"; items: HeldMedia[]; loadedAt: Date };

type Props = {
  who: Identity;
  refreshMs?: number;
  load?: typeof fetchReviewQueue;
  act?: typeof decide;
};

export function ReviewQueue({ who, refreshMs = 15000, load = fetchReviewQueue, act = decide }: Props) {
  const [state, setState] = useState<QueueState>({ kind: "loading" });
  const [refreshing, setRefreshing] = useState(false);
  const [busy, setBusy] = useState<Record<string, Decision>>({});
  const [itemErrors, setItemErrors] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState<string | null>(null);
  const controller = useRef<AbortController | null>(null);

  const refresh = useCallback(async () => {
    controller.current?.abort();
    const mine = new AbortController();
    controller.current = mine;
    setRefreshing(true);
    try {
      const items = await load(who, mine.signal);
      if (!mine.signal.aborted) setState({ kind: "ready", items, loadedAt: new Date() });
    } catch (err) {
      if ((err as Error).name === "AbortError" || mine.signal.aborted) return;
      const error = err instanceof ApiError ? err : new ApiError(String(err), null);
      setState((prev) => ({
        kind: "failed",
        error,
        stale:
          prev.kind === "ready" ? { items: prev.items, loadedAt: prev.loadedAt } : prev.kind === "failed" ? prev.stale : null,
      }));
    } finally {
      if (!mine.signal.aborted) setRefreshing(false);
    }
  }, [who, load]);

  // a new identity starts from scratch, so one workspace's queue is never shown under another's name
  useEffect(() => {
    setState({ kind: "loading" });
    setItemErrors({});
    setNotice(null);
    refresh();
    const timer = window.setInterval(refresh, refreshMs);
    return () => {
      window.clearInterval(timer);
      controller.current?.abort();
    };
  }, [refresh, refreshMs]);

  async function onDecide(item: HeldMedia, decision: Decision) {
    setBusy((b) => ({ ...b, [item.id]: decision }));
    setItemErrors((e) => {
      const { [item.id]: _, ...rest } = e;
      return rest;
    });
    try {
      await act(who, item.id, decision);
      setState((prev) => (prev.kind === "ready" ? { ...prev, items: prev.items.filter((m) => m.id !== item.id) } : prev));
      setNotice(`${decision === "approve" ? "Approved" : "Rejected"} ${shortId(item.id)}`);
      refresh();
    } catch (err) {
      setItemErrors((e) => ({ ...e, [item.id]: describeDecisionError(err, decision) }));
    } finally {
      setBusy(({ [item.id]: _, ...rest }) => rest);
    }
  }

  return (
    <section className="queue" aria-labelledby="queue-title">
      <div className="queue-head">
        <div>
          <h2 id="queue-title">Held for review</h2>
          <p className="muted">
            Media in <code>{who.workspaceId}</code> that screening could not publish or block on its own.
          </p>
        </div>
        <div className="queue-actions">
          {state.kind === "ready" && <span className="muted small">Updated {time(state.loadedAt)}</span>}
          <button type="button" className="btn" onClick={refresh} disabled={refreshing} id="refresh">
            {refreshing ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </div>

      {notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}

      {state.kind === "loading" && (
        <div className="panel" role="status" aria-live="polite" data-state="loading">
          <span className="spinner" aria-hidden="true" /> Loading the review queue…
        </div>
      )}

      {state.kind === "failed" && (
        <div className="panel panel-error" role="alert" data-state="failed">
          <strong>Couldn't load the review queue.</strong>
          <p>{describeLoadError(state.error)}</p>
          <p className="muted small">
            {state.stale
              ? `The list below is from ${time(state.stale.loadedAt)} and may be out of date.`
              : "Items may be waiting. This is not an empty queue."}
          </p>
          <button type="button" className="btn btn-primary" onClick={refresh} disabled={refreshing}>
            {refreshing ? "Retrying…" : "Retry"}
          </button>
        </div>
      )}

      {state.kind === "ready" && state.items.length === 0 && (
        <div className="panel panel-empty" data-state="empty">
          <strong>Nothing to review.</strong>
          <p className="muted">The queue loaded successfully and has no held media.</p>
        </div>
      )}

      {(state.kind === "ready" || (state.kind === "failed" && state.stale)) && (
        <ul className={`items${state.kind === "failed" ? " items-stale" : ""}`} data-state="items">
          {(state.kind === "ready" ? state.items : state.stale!.items).map((item) => (
            <li key={item.id} className="item">
              <div className="item-main">
                <code className="item-id" title={item.id}>
                  {shortId(item.id)}
                </code>
                <ul className="reasons" aria-label="Why it was held">
                  {item.reasons.length === 0 && <li className="reason">no reason recorded</li>}
                  {item.reasons.map((r) => (
                    <li key={r} className={`reason${r === "awaiting_provider" ? " reason-info" : ""}`} title={explain(r)}>
                      {r}
                    </li>
                  ))}
                </ul>
                {item.reasons.includes("awaiting_provider") && (
                  <p className="muted small">The provider was unavailable. This is re-screened automatically when it recovers.</p>
                )}
                {itemErrors[item.id] && (
                  <p className="item-error" role="alert">
                    {itemErrors[item.id]}
                  </p>
                )}
              </div>
              <div className="item-buttons">
                <button
                  type="button"
                  className="btn btn-approve"
                  disabled={!!busy[item.id] || state.kind === "failed"}
                  onClick={() => onDecide(item, "approve")}
                >
                  {busy[item.id] === "approve" ? "Approving…" : "Approve"}
                </button>
                <button
                  type="button"
                  className="btn btn-reject"
                  disabled={!!busy[item.id] || state.kind === "failed"}
                  onClick={() => onDecide(item, "reject")}
                >
                  {busy[item.id] === "reject" ? "Rejecting…" : "Reject"}
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function describeLoadError(error: ApiError): string {
  if (error.status === 403) return "Only workspace admins can see the review queue. Switch to an admin above.";
  if (error.status === null) return `${error.message}. Check that the API is running, then retry.`;
  return `The API answered ${error.status}${error.message ? `: ${error.message}` : ""}.`;
}

function describeDecisionError(err: unknown, decision: Decision): string {
  const status = err instanceof ApiError ? err.status : null;
  if (status === 403) return `Only admins can ${decision} media.`;
  if (status === 404) return "This item no longer exists in your workspace.";
  if (status === 409) return "Someone already decided this item. Refresh to see the current queue.";
  return `Couldn't ${decision}: ${(err as Error).message}. Try again.`;
}

const EXPLANATIONS: Record<string, string> = {
  awaiting_provider: "Held because the moderation provider could not be reached",
  screening_error: "Screening crashed before a decision was made",
  provider_malformed: "The provider answered with an unusable result",
  explicit_in_unverified_workspace: "Explicit content is only allowed in verified workspaces",
};

function explain(reason: string): string {
  if (EXPLANATIONS[reason]) return EXPLANATIONS[reason];
  if (reason.includes("needs_review")) return "Score between 0.5 and 0.8: needs a human decision";
  if (reason.includes("not_scored")) return "This label was not scored, so it cannot be treated as safe";
  return reason;
}

function shortId(id: string): string {
  return id.length > 12 ? `${id.slice(0, 8)}…` : id;
}

function time(d: Date): string {
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
