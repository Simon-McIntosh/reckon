// Plan view — reading-first document with inline decisions and select-to-comment.
// No internal topbar/breadcrumb because the sidebar handles nav.
//
// Content source priority:
//   1. Fetch /<project>/<slug>.html and render the <article class="plan-doc">
//      body directly — this preserves all HTML formatting (tables, code, lists).
//   2. Fall back to GenericBody (data-driven from state sections[]) if no HTML.
//
// Interactive overlay: after rendering the HTML, locked decision values from
// state JSON are injected into .dec-choice[data-key] cells in the decisions
// table. Followups and the resolved-log always come from state JSON (below the
// HTML body).

const { useEffect, useLayoutEffect, useRef, useState } = React;

// Walk the rendered plan HTML for the first text node whose textContent
// contains `comment.quote`, and wrap that range in a <mark class="r-cm-anchor">
// + tiny <sup class="r-cm-badge">¶</sup>. No-op if the comment has no quote,
// no id, or has already been injected (looked up via [data-cm="<id>"]).
//
// Accepts an optional directRange (a cloned live Range from selection time) so
// that cross-element selections — which surroundContents cannot handle — work
// correctly via extractContents+insertNode.
//
// Module-level (not a hook) so the function identity is stable across renders.
function injectCommentMark(htmlRef, comment, directRange) {
  const root = htmlRef.current;
  if (!root || !comment || !comment.id) return;
  // Avoid double-injection
  if (root.querySelector(`[data-cm="${comment.id}"]`)) return;

  const attachBadge = (mark) => {
    const badge = document.createElement("sup");
    badge.className = "r-cm-badge";
    badge.dataset.cm = comment.id;
    badge.textContent = "¶";
    mark.after(badge);
  };

  // ── Fast path: inject using the preserved live Range ─────────────────────
  if (directRange) {
    try {
      const mark = document.createElement("mark");
      mark.className = "r-cm-anchor";
      mark.dataset.cm = comment.id;
      if (comment.body) mark.title = comment.body;
      // extractContents handles cross-element selections correctly
      mark.appendChild(directRange.extractContents());
      directRange.insertNode(mark);
      attachBadge(mark);
      return;
    } catch (_) { /* fall through to text-walk */ }
  }

  // ── Fallback: text-walk (used on page reload when Range is gone) ──────────
  if (!comment.quote) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    if (node.parentElement?.closest(".r-cm-anchor")) continue;
    const idx = node.textContent.indexOf(comment.quote);
    if (idx < 0) continue;
    try {
      const r = document.createRange();
      r.setStart(node, idx);
      r.setEnd(node, idx + comment.quote.length);
      const mark = document.createElement("mark");
      mark.className = "r-cm-anchor";
      mark.dataset.cm = comment.id;
      if (comment.body) mark.title = comment.body;
      mark.appendChild(r.extractContents()); // also handles cross-element
      r.insertNode(mark);
      attachBadge(mark);
    } catch (_) { /* skip silently — mark will still show in §Comments panel */ }
    break;
  }
}

// Comment list with inline Edit/Delete buttons — used in plan body and §Comments panel.
function ActionableCommentList({ sectionId, arr, onEdit, onDelete }) {
  if (!arr || arr.length === 0) return null;
  return (
    <div className="r-section-comments">
      {arr.map(c => (
        <div key={c.id} className="r-inline-comment">
          <div className="meta">{c.who} · {c.when}</div>
          {c.quote && <div className="quote">"{c.quote}"</div>}
          {/* Comment bodies are authored HTML (see reckon/_plan_html._inner_html). */}
          <div dangerouslySetInnerHTML={{ __html: c.body || "" }} />
          <div className="r-comment-actions">
            <button className="r-cr-edit" onClick={() => onEdit(c, sectionId)}>Edit</button>
            <button className="r-cr-del" onClick={() => onDelete(c.id)}>Delete</button>
          </div>
        </div>
      ))}
    </div>
  );
}

// One row per authored section, in document order, ticked from its
// declaration. A pure render of the payload: a row's look is chosen from its
// declaration, and nothing is filtered, sorted or inferred.
function PlanChecklist({ todos }) {
  if (!todos || todos.length === 0) return null;
  return (
    <nav className="r-plan-checklist" aria-label="Plan sections">
      <ol className="r-plan-checklist-list">
        {todos.map(todo => {
          const row = todo.declaration === "done" ? "done"
            : todo.declaration === "deferred" ? "deferred" : "open";
          return (
            <li key={todo.id} data-section={todo.id} data-state={row} className={`r-plan-todo is-${row}`}>
              <input className="r-plan-todo-box" type="checkbox" checked={row === "done"} readOnly tabIndex={-1} aria-label={row === "done" ? "done" : row} />
              <a
                className="r-plan-todo-link"
                href={todo.link}
                onClick={event => {
                  // The hash routes the SPA, so a bare href would leave the
                  // plan for an unrecognised route. Keep the href for copy and
                  // middle-click; scroll the section into view here instead.
                  event.preventDefault();
                  document.getElementById(todo.id)?.scrollIntoView({ block: "start" });
                }}
              >{todo.heading}</a>
              {row !== "done" && (
                <span className="r-plan-todo-state">{row === "deferred" ? "deferred" : "open"}</span>
              )}
              {row === "done" && todo.close && (
                <span className="r-plan-todo-close" dangerouslySetInnerHTML={{ __html: todo.close.body || "" }} />
              )}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

// A gate's evidence is authored either as a reference the surface can follow or
// as prose. Both travel in the same `href` slot, so the view has to tell them
// apart rather than link whatever it is handed.
//
// The recognised shape is the server's reference grammar — the same safe
// segments and `[project:]slug[#stage]` form that reckon/_schema.py reads link
// fields through — widened to the route and same-page anchor forms the docs
// corpus authors ([project:]slug[#stage], `/project/route#anchor`, `#anchor`).
// Every segment is drawn from the server's own segment class, and the value
// must carry no whitespace: a prose sentence is not a reference.
const GATE_REFERENCE_SEGMENT = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const GATE_PROJECT_SEGMENT = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

function gateEvidenceIsReference(value) {
  const text = String(value == null ? "" : value).trim();
  if (!text || /\s/.test(text)) return false;
  const hashAt = text.indexOf("#");
  if (hashAt !== -1 && text.indexOf("#", hashAt + 1) !== -1) return false;
  const target = hashAt === -1 ? text : text.slice(0, hashAt);
  const fragment = hashAt === -1 ? null : text.slice(hashAt + 1);
  if (fragment !== null && !GATE_REFERENCE_SEGMENT.test(fragment)) return false;
  if (target === "") return fragment !== null;
  let path = target;
  const colonAt = target.indexOf(":");
  if (colonAt !== -1) {
    if (!GATE_PROJECT_SEGMENT.test(target.slice(0, colonAt))) return false;
    path = target.slice(colonAt + 1);
  }
  const segments = path.replace(/^\/+/, "").split("/");
  return segments.length > 0 && segments.every(segment => GATE_REFERENCE_SEGMENT.test(segment));
}

function GateTable({ gates }) {
  if (!gates || gates.length === 0) return null;
  return (
    <section className="r-gates" aria-labelledby="gate-state-heading">
      <h2 id="gate-state-heading"><span className="sec">§</span>Evidence gates</h2>
      <table className="r-gates-table">
        <thead><tr><th>Measure</th><th>Status</th><th>Verdict</th><th>Evidence</th></tr></thead>
        <tbody>
          {gates.map(gate => (
            <tr key={gate.id} className={gate.passed ? "passed" : "closed"}>
              <td>{gate.measure || gate.id}</td>
              <td>{gate.status || "open"}</td>
              <td>{gate.verdict || "pending"}</td>
              <td>{!gate.evidence
                ? "Not recorded"
                : gateEvidenceIsReference(gate.evidence)
                  ? <a href={gate.evidence}>Evidence</a>
                  : <span className="r-gate-evidence-prose">{gate.evidence}</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function PlanInFlightBand({ runs, effortHours }) {
  if (!runs.length) return null;

  const durationSeconds = (value) => {
    if (typeof value === "number") return value;
    const match = String(value || "").trim().match(/^(\d+(?:\.\d+)?)\s*([smh])$/i);
    if (!match) return null;
    return Number(match[1]) * ({ s: 1, m: 60, h: 3600 })[match[2].toLowerCase()];
  };
  const durationLabel = (seconds) => {
    if (seconds == null) return "not reported";
    if (seconds >= 3600) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
    if (seconds >= 60) return `${Math.floor(seconds / 60)}m`;
    return `${Math.floor(seconds)}s`;
  };
  const copyRunCommand = (run) => {
    const command = `reckon crew observe --run ${run.run_id}`;
    navigator.clipboard?.writeText(command);
    if (window.flashSaved) window.flashSaved("run command copied");
  };
  const renderRun = (run) => {
    const elapsed = run.elapsed_seconds;
    const budget = durationSeconds(run.time_budget || run.budget_ceiling);
    const progress = budget && elapsed != null ? Math.min(100, Math.round((elapsed / budget) * 100)) : 0;
    const hasPlanEffort = effortHours !== null && effortHours !== undefined && Number.isFinite(Number(effortHours));
    const planEffort = hasPlanEffort ? `${Number(effortHours)} worker-hours` : "worker-hours not estimated";
    return (
      <li className="r-inflight-run" key={`${run.member || "member"}:${run.section || "plan"}:${run.created_at || run.elapsed_seconds || "active"}`}>
        <div className="r-inflight-identity" style={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", gap: "4px 10px" }}>
          <strong>{run.backend || run.harness || "harness"}</strong>
          <span>{run.role || "worker"} · {planEffort}</span>
          <span>@{run.member || "unassigned"}</span>
          <span>{run.section || "whole plan"}</span>
        </div>
        <div className="r-inflight-progress" style={{ display: "grid", gap: 4, color: "var(--muted)", fontFamily: "var(--mono)", fontSize: 10 }}>
          <span>{durationLabel(elapsed)} / {budget == null ? (run.time_budget || "budget not reported") : durationLabel(budget)}</span>
          <span className="r-inflight-track" aria-label={`${progress}% of time budget`} style={{ overflow: "hidden", height: 4, borderRadius: 2, background: "var(--border)" }}>
            <span style={{ display: "block", width: `${progress}%`, height: "100%", background: "var(--accent)" }} />
          </span>
        </div>
        <span className={`r-inflight-phase ${run.phase || "unreported"}`} style={{ color: run.phase === "working" ? "var(--accent)" : "var(--muted)", fontFamily: "var(--mono)", fontSize: 10, textTransform: "uppercase" }}>{run.phase || "phase not reported"}</span>
        <button className="btn ghost r-inflight-action" style={{ whiteSpace: "nowrap" }} onClick={() => copyRunCommand(run)}>Copy run command</button>
      </li>
    );
  };

  return (
    <aside className="r-inflight-band" role="status" aria-label="Work in flight" style={{ marginBottom: 18, padding: "12px 14px", border: "1px solid var(--border)", borderLeft: "3px solid var(--accent)", background: "var(--bg)", fontSize: 12 }}>
      <div className="r-inflight-heading" style={{ marginBottom: 8, color: "var(--muted)", fontSize: 10, fontWeight: 750, letterSpacing: ".12em", textTransform: "uppercase" }}>In flight</div>
      <ul className="r-inflight-runs" style={{ display: "grid", gap: 9, margin: 0, padding: 0, listStyle: "none" }}>
        {runs.map(run => (
          renderRun(run)
        ))}
      </ul>
    </aside>
  );
}

// A request that never got an answer and an answer the reader could not use
// point at different places: the first at the connection to the server, the
// second at the server or the document. The status names which one happened.
function readerFailureStatus(error) {
  if (error?.responseStatus) return error.responseStatus;
  if (error?.unanswered) return "no response — the request did not reach the server";
  return `unreadable response — ${error?.name || "Error"}: ${error?.message || String(error)}`;
}

// The server checks each document against the render contract (the check
// `reckon audit-doc` runs) and serves the verdict; the reader shows its errors.
function readerComplianceErrors(check) {
  return check && check.errors > 0
    ? (check.findings || []).filter(finding => finding.severity === "error")
    : [];
}

function ReaderComplianceFailure({ check }) {
  const errors = readerComplianceErrors(check);
  return (
    <div className="r-reader-compliance" role="alert" style={{ display: "grid", gap: 5, marginBottom: 12, padding: "11px 13px", border: "1px solid var(--border)", borderLeft: "3px solid var(--danger, #b42318)", background: "var(--bg)" }}>
      <details>
        <summary style={{ cursor: "pointer" }}>
          <strong>This document fails the render contract — {check.errors} error{check.errors === 1 ? "" : "s"}</strong>
        </summary>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18, fontSize: 12.5 }}>
          {errors.map((finding, index) => (
            <li key={`${finding.code}-${index}`}><code>{finding.code}</code> {finding.message}</li>
          ))}
        </ul>
      </details>
      {check.path && <span style={{ color: "var(--muted)", fontSize: 12 }}>Every finding, warnings included: <code>reckon audit-doc {check.path}</code></span>}
    </div>
  );
}

function ReaderSourceFailure({ source, status, missing, onRetry }) {
  return (
    <div className="r-reader-source-failure" role="alert" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 18, marginBottom: 12, padding: "11px 13px", border: "1px solid var(--border)", borderLeft: "3px solid var(--danger, #b42318)", background: "var(--bg)" }}>
      <div style={{ display: "grid", gap: 3 }}>
        <strong>Partial plan — {source} failed</strong>
        <span style={{ color: "var(--muted)", fontSize: 12 }}>Status: {status}. Missing: {missing.join(", ")}.</span>
      </div>
      <button className="btn ghost" onClick={onRetry}>Retry</button>
    </div>
  );
}

function metadataValueIsPresent(value) {
  const text = value === null || value === undefined ? "" : String(value).trim();
  return text !== "" && text !== "-" && text !== "—";
}

function readerAttachmentRows(groups) {
  return [
    ["research", "Resources", groups?.research || []],
    ["evidence", "Evidence", groups?.evidence || []],
  ].filter(([, , items]) => items.length > 0);
}

function ReaderAttachmentBars({ groups, selectedKey, onNav }) {
  const rows = readerAttachmentRows(groups);
  if (rows.length === 0) return null;
  return (
    <div className="r-reader-attachment-bars" aria-label="Plan attachments">
      {rows.map(([type, label, items]) => (
        <details key={type} className="r-reader-attachment-bar" data-attachment-type={type}>
          <summary>
            <span>{label}</span>
            <span className="r-reader-attachment-count">{items.length}</span>
          </summary>
          <div className="r-reader-attachment-entries">
            {items.map(item => {
              const key = item.nav_key || item.slug;
              return (
                <button
                  type="button"
                  key={key}
                  className={selectedKey === key ? "active" : ""}
                  aria-pressed={selectedKey === key}
                  onClick={() => onNav?.({ view: type, slug: item.slug || key })}
                >
                  <span className={`r-reading-kind ${type}`}>{type}</span>
                  <span className="r-reader-attachment-title">{item.title || item.slug}</span>
                  <span className="r-reader-attachment-date">{item.last || item.modified || ""}</span>
                  {item.summary && <span className="r-reader-attachment-summary">{item.summary}</span>}
                </button>
              );
            })}
          </div>
        </details>
      ))}
    </div>
  );
}

function ReaderDependencyPanel({ cone, slug, onNav }) {
  if (!cone?.focal) return null;
  return (
    <section
      className="r-reader-dependency-panel r-dependency-cone"
      id={`reader-dependencies-${slug}`}
      aria-label="Plan dependencies"
    >
      <div className="r-dependency-cone-columns">
        <div className="r-dependency-cone-column" data-cone-column="up">
          <h3>Depends on <span>{cone.prerequisites.length}</span></h3>
          {cone.prerequisites.map(plan => (
            <window.ReckonShell.plans.DependencyConeCard key={plan.nav_key || plan.slug} plan={plan} direction="up" onNav={onNav} />
          ))}
        </div>
        <div className="r-dependency-cone-column is-focal" data-cone-column="self">
          <h3>This plan</h3>
          <window.ReckonShell.plans.DependencyConeCard plan={cone.focal} direction="self" onNav={onNav} />
        </div>
        <div className="r-dependency-cone-column" data-cone-column="down">
          <h3>Blocks <span>{cone.dependents.length}</span></h3>
          {cone.dependents.map(plan => (
            <window.ReckonShell.plans.DependencyConeCard key={plan.nav_key || plan.slug} plan={plan} direction="down" onNav={onNav} />
          ))}
        </div>
      </div>
    </section>
  );
}

function readerProvenanceSignals(focusMode, htmlFailure, stateFailure) {
  return {
    focusMode: Boolean(focusMode),
    htmlFailure: Boolean(htmlFailure),
    stateFailure: Boolean(stateFailure),
  };
}

function readerKindFromHash(hash) {
  const readerHash = String(hash || "").match(/^#([^/]+)\//)?.[1];
  const route = window.ReckonShell.route.ARTIFACT_ROUTES.find(
    candidate => candidate.readerHash === readerHash
  );
  return route?.key || "plan";
}

function readerItem(state, requestedSlug, kind) {
  const canonicalKind = kind === "doc" ? "research" : kind;
  const prefixed = `${canonicalKind}:${requestedSlug}`;
  return state?.plans?.[requestedSlug]
    || state?.plans?.[prefixed]
    || (state?.inventory || []).find(item =>
      (item.type || "plan") === canonicalKind
      && (item.nav_key === requestedSlug || item.slug === requestedSlug)
    )
    || null;
}

function readerListPosition(list, selectedKey, selectedSlug) {
  const items = list || [];
  let index = items.findIndex(item => item.key === selectedKey);
  if (index < 0) index = items.findIndex(item => item.slug === selectedSlug);
  return { current: index < 0 ? 0 : index + 1, total: items.length };
}

function readerStepTarget(list, selectedKey, selectedSlug, direction) {
  const position = readerListPosition(list, selectedKey, selectedSlug);
  if (!position.current) return null;
  return list[position.current - 1 + direction] || null;
}

function readerFigureSource(item, project) {
  const href = item?.href || `/${project}/figures/${item?.slug || ""}`;
  // The reader's image URL carries the figure's revision, so a changed figure is
  // fetched again rather than served from an immutable cache entry. The format
  // matches the list row's thumbnail URL built in shell-plans.jsx.
  const revision = item?.revision;
  return revision ? `${href}?rev=${encodeURIComponent(revision)}` : href;
}

function readerFigurePath(item) {
  return `docs/figures/${item?.slug || ""}`;
}

// A figure whose response is lost on the way (a dropped tunnel, a reset
// connection) fails exactly like a missing one, and an <img> never asks again.
// Each failure mounts a fresh element after the next delay; past the last delay
// the reader says the image did not load and keeps offering a retry.
const FIGURE_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000];

function readerDownloadHref(item) {
  return typeof item?.download === "string" ? item.download : "";
}

function readerDownloadName(downloadHref) {
  const pathname = new URL(downloadHref, window.location.href).pathname;
  const encodedName = pathname.split("/").filter(Boolean).pop() || "artifact";
  try {
    return decodeURIComponent(encodedName);
  } catch (_) {
    return encodedName;
  }
}

// Fetches before saving so a failure is reported rather than saved: a document
// is printed to PDF on request, which takes seconds and can be refused.
async function saveReaderArtifact(downloadHref) {
  const name = readerDownloadName(downloadHref);
  const response = await fetch(downloadHref, { cache: "no-store" });
  if (!response.ok) {
    const detail = (await response.text().catch(() => "")).trim();
    throw new Error(detail || `HTTP ${response.status}`);
  }
  const objectUrl = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = name;
  link.hidden = true;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60000);
  return name;
}

// A plan's report items, fed only by the server's listing of them. The listing
// carries each item's retention class, a working item's expiry and the files
// beside its figure, so this view shows those values as given and derives none
// of them: a persist is followed by a fresh listing rather than a local guess.
const REPORT_FILTERS = ["retained", "working", "all"];
const REPORT_RETAINED_CLASSES = ["persisted", "cited"];

function reportItemInFilter(item, filter) {
  if (filter === "all") return true;
  if (filter === "working") return item?.class === "working";
  return REPORT_RETAINED_CLASSES.includes(item?.class);
}

function reportFileName(path) {
  const parts = String(path || "").split("/").filter(Boolean);
  return parts[parts.length - 1] || String(path || "");
}

function PlanReportItems({ project, plan }) {
  const [listing, setListing] = useState(null);
  const [filter, setFilter] = useState("retained");
  const [openItem, setOpenItem] = useState(null);
  const [ticks, setTicks] = useState({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = React.useCallback(async () => {
    if (!project || !plan) return;
    try {
      const response = await fetch(
        `/crew/${encodeURIComponent(project)}/reports?plan=${encodeURIComponent(plan)}`,
        { cache: "no-store" }
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setListing(await response.json());
      setError("");
    } catch (failure) {
      setError(`report items unavailable · ${failure.message}`);
    }
  }, [project, plan]);

  useEffect(() => { load(); }, [load]);

  const toggleData = (name, path) => setTicks(previous => {
    const chosen = new Set(previous[name] || []);
    if (chosen.has(path)) chosen.delete(path);
    else chosen.add(path);
    return { ...previous, [name]: [...chosen] };
  });

  const persist = async item => {
    if (!item.figure) {
      setError("this report item holds no figure to persist");
      return;
    }
    setBusy(true);
    try {
      const response = await fetch(`/crew/${encodeURIComponent(project)}/reports`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ figure: item.figure, data: ticks[item.name] || [], plan }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || payload.ok !== true) {
        throw new Error(payload.detail || payload.error || `HTTP ${response.status}`);
      }
      setOpenItem(null);
      setTicks(previous => ({ ...previous, [item.name]: [] }));
      await load();
      window.flashSaved?.(`${item.name} persisted`);
    } catch (failure) {
      setError(`persist refused · ${failure.message}`);
    } finally {
      setBusy(false);
    }
  };

  if (!listing) {
    return error
      ? <section className="r-report-items"><p className="r-report-error" role="status">{error}</p></section>
      : null;
  }
  const items = listing.items || [];
  const counts = listing.counts || {};
  const shown = items.filter(item => reportItemInFilter(item, filter));
  return (
    <section className="r-report-items" data-plan={plan} data-filter={filter}>
      <div className="r-report-items-head">
        <h2><span className="sec">§</span>Report items</h2>
        <span className="r-report-total" data-count="all">{counts.all ?? 0} in the reports store</span>
      </div>
      <div className="r-report-filters" role="group" aria-label="Report retention filter">
        {REPORT_FILTERS.map(name => (
          <button key={name} type="button"
            className={`r-report-filter ${filter === name ? "is-active" : ""}`}
            data-filter={name} aria-pressed={filter === name}
            onClick={() => setFilter(name)}>
            {name}
            <span className="r-report-count" data-count={name}>{counts[name] ?? 0}</span>
          </button>
        ))}
      </div>
      {error && <p className="r-report-error" role="status">{error}</p>}
      <ul className="r-report-list">
        {shown.map(item => {
          const selected = ticks[item.name] || [];
          const open = openItem === item.name;
          return (
            <li key={item.name} className="r-report-item" data-item={item.name}
              data-retention={item.class} data-expires={item.expires || ""}>
              <div className="r-report-row">
                <span className={`r-report-class is-${item.class}`}>{item.class}</span>
                <span className="r-report-name">{item.name}</span>
                {item.class === "working" && item.expires && (
                  <span className="r-report-expiry">expires {item.expires}</span>
                )}
                {item.class === "working" && item.figure && (
                  <button type="button" className="r-report-persist"
                    aria-expanded={open} disabled={busy}
                    onClick={() => setOpenItem(open ? null : item.name)}>
                    Persist
                  </button>
                )}
              </div>
              {open && (
                <div className="r-report-persist-panel">
                  <p>Keep the figure alone, or tick the data files to keep beside it.</p>
                  {(item.data || []).length > 0 ? (
                    <ul className="r-report-data">
                      {item.data.map(path => (
                        <li key={path}>
                          <label>
                            <input type="checkbox" className="r-report-data-file"
                              value={path} checked={selected.includes(path)}
                              onChange={() => toggleData(item.name, path)} />
                            {reportFileName(path)}
                          </label>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="r-report-no-data">No data files sit beside this figure.</p>
                  )}
                  <button type="button" className="r-report-persist-apply"
                    disabled={busy} onClick={() => persist(item)}>
                    {busy ? "Persisting…" : selected.length > 0 ? "Persist figure with data" : "Persist figure only"}
                  </button>
                </div>
              )}
            </li>
          );
        })}
      </ul>
      {shown.length === 0 && <p className="r-report-empty">No {filter} report items for this plan.</p>}
    </section>
  );
}

function Plan({ slug, onNav, attachmentGroups, focusMode = false, onToggleFocus }) {
  const M = window.STATE;
  if (!M) return null;
  if (!slug) {
    return (
      <div className="r-page r-reader-empty-state">
        <h2>Select a plan to read</h2>
        <p>Choose a plan from the list to open its document and related resources.</p>
      </div>
    );
  }
  const routeKind = readerKindFromHash(window.location.hash);
  const PG = readerItem(M, slug, routeKind);
  if (!PG) return <div className="r-page">Artifact "{slug}" not found.</div>;

  const P = {
    ...PG,
    sprint: metadataValueIsPresent(PG.sprint) ? PG.sprint : "",
  };
  const kind = PG.type === "doc" ? "research" : (PG.type || routeKind || "plan");
  const artifactRoute = window.ReckonShell.route.ARTIFACT_ROUTES.find(route => route.key === kind);
  const isPlan = kind === "plan";
  const isResearch = kind === "research";
  const isEvidence = kind === "evidence";
  const usesImageReader = artifactRoute?.reader === "image";
  const usesNaturalImageSize = artifactRoute?.initialSize === "natural";
  const refSlug = (ref) => String(ref || "").split("#", 1)[0].split(":").pop();
  const projectSource = M.project || document.querySelector('meta[name="docs-project"]')?.content || "";
  const project = metadataValueIsPresent(projectSource) ? projectSource : "";
  const downloadHref = readerDownloadHref(PG);
  const [saving, setSaving] = useState(false);
  const saveArtifact = async () => {
    setSaving(true);
    try {
      const name = await saveReaderArtifact(downloadHref);
      window.flashSaved?.(`${name} saved`);
    } catch (error) {
      window.flashSaved?.({ state: "failed", text: `save failed · ${error.message}` });
    } finally {
      setSaving(false);
    }
  };
  const [liveRuns, setLiveRuns] = useState([]);
  const [dependenciesOpen, setDependenciesOpen] = useState(false);
  const [figureZoom, setFigureZoom] = useState(1);
  const [figureNaturalWidth, setFigureNaturalWidth] = useState(0);
  const [figurePanning, setFigurePanning] = useState(false);
  const figureViewportRef = useRef(null);
  const figureDragRef = useRef(null);
  // Load state belongs to one figure: keyed by it, so a figure opened after a
  // failed one starts clean even if an error event lands before any effect runs.
  const figureKey = `${kind}:${PG.slug}`;
  const [figureLoadState, setFigureLoadState] = useState({ key: figureKey, attempt: 0, load: "loading" });
  const figureLoad = figureLoadState.key === figureKey
    ? figureLoadState
    : { key: figureKey, attempt: 0, load: "loading" };
  const figureRetryRef = useRef(null);
  const dependencyCone = isPlan
    ? window.ReckonShell.plans?.dependencyConeRows?.(M.inventory || [], slug)
    : null;

  useEffect(() => setDependenciesOpen(false), [kind, PG.slug]);

  useEffect(() => {
    setFigureZoom(1);
    setFigureNaturalWidth(0);
    setFigurePanning(false);
    figureDragRef.current = null;
    const viewport = figureViewportRef.current;
    if (viewport) viewport.scrollTo({ left: 0, top: 0 });
    return () => window.clearTimeout(figureRetryRef.current);
  }, [kind, PG.slug]);

  const figureFailed = () => {
    const wait = FIGURE_RETRY_DELAYS_MS[figureLoad.attempt];
    window.clearTimeout(figureRetryRef.current);
    if (wait === undefined) {
      setFigureLoadState({ ...figureLoad, load: "failed" });
      return;
    }
    setFigureLoadState({ ...figureLoad, load: "retrying" });
    figureRetryRef.current = window.setTimeout(() => {
      setFigureLoadState(current => (current.key === figureLoad.key
        ? { ...current, attempt: current.attempt + 1 }
        : current));
    }, wait);
  };
  const retryFigure = () => {
    window.clearTimeout(figureRetryRef.current);
    setFigureLoadState({ ...figureLoad, attempt: figureLoad.attempt + 1, load: "loading" });
  };

  const zoomFigureToNaturalSize = event => {
    if (figureZoom > 1) return;
    const image = event.currentTarget;
    const viewport = figureViewportRef.current;
    const fittedWidth = viewport?.clientWidth || image.clientWidth || 1;
    setFigureZoom(Math.max(1.05, image.naturalWidth / fittedWidth));
  };
  const zoomFigureBy = factor => {
    setFigureZoom(current => Math.max(1, Math.min(current * factor, 8)));
  };
  const resetFigureZoom = () => {
    setFigureZoom(1);
    setFigurePanning(false);
    figureDragRef.current = null;
    window.requestAnimationFrame(() => {
      figureViewportRef.current?.scrollTo({ left: 0, top: 0 });
    });
  };
  const beginFigurePan = event => {
    const viewport = figureViewportRef.current;
    if (!viewport || figureZoom <= 1) return;
    figureDragRef.current = {
      pointerId: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      left: viewport.scrollLeft,
      top: viewport.scrollTop,
    };
    setFigurePanning(true);
    try { viewport.setPointerCapture(event.pointerId); } catch (_) { /* Synthetic pointers remain usable in checks. */ }
    event.preventDefault();
  };
  const panFigure = event => {
    const viewport = figureViewportRef.current;
    const drag = figureDragRef.current;
    if (!viewport || !drag || drag.pointerId !== event.pointerId) return;
    viewport.scrollLeft = drag.left - (event.clientX - drag.x);
    viewport.scrollTop = drag.top - (event.clientY - drag.y);
    event.preventDefault();
  };
  const endFigurePan = event => {
    const viewport = figureViewportRef.current;
    const drag = figureDragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    figureDragRef.current = null;
    setFigurePanning(false);
    try { viewport?.releasePointerCapture(event.pointerId); } catch (_) { /* Pointer capture is optional. */ }
  };

  useEffect(() => {
    if (!project || !isPlan) { setLiveRuns([]); return; }
    // One request at a time: the next poll is scheduled only once this one
    // settles, so a slow answer stretches the cadence instead of stacking.
    return window.startPoll(
      `/crew/${encodeURIComponent(project)}`,
      payload => {
        if (Array.isArray(payload.runs)) {
          setLiveRuns(payload.runs.filter(run => run.plan === slug));
        }
      },
      3000,
    );
  }, [project, slug, isPlan]);

  const stored = window.reckon.planLoad(slug) || {};
  // The inventory is lightweight; full per-doc state (decisions, followups) is
  // fetched from /plan/<project>/<slug> when the doc opens.
  const [decs, setDecs] = useState([]);
  const [fullState, setFullState] = useState(null);
  const [stateFailure, setStateFailure] = useState(null);
  const [stateRetry, setStateRetry] = useState(0);
  const [complianceCheck, setComplianceCheck] = useState(null);
  const [showPrompt, setShowPrompt] = useState(false);
  const [, setReaderListRevision] = useState(0);
  const [readerSelectionKey, setReaderSelectionKey] = useState(null);
  const [composingAt, setComposingAt] = useState(null);
  const [reviewing, setReviewing] = useState(null); // { id, comment, x, y }

  // ── Fetch HTML plan body ────────────────────────────────────────────────
  const [planHtml, setPlanHtml] = useState(null);
  const [htmlReady, setHtmlReady] = useState(false);
  const [htmlFailure, setHtmlFailure] = useState(null);
  const provenanceSignals = readerProvenanceSignals(
    focusMode,
    htmlFailure,
    stateFailure,
  );
  const [htmlRetry, setHtmlRetry] = useState(0);
  const htmlRef = useRef(null);

  useEffect(() => {
    setHtmlReady(false);
    setPlanHtml(null);
    setHtmlFailure(null);
    if (!project) { setHtmlReady(true); return; }
    if (usesImageReader) { setHtmlReady(true); return; }

    // Use plan's href (may include subdir e.g. "curated/slug") if available
    const href = PG.href || slug;
    fetch(`/${project}/${href}.html`, { cache: "no-store" })
      .catch(cause => { throw { unanswered: true, cause }; })
      .then(r => {
        if (!r.ok) throw { responseStatus: `HTTP ${r.status}` };
        return r.text();
      })
      .then(html => {
        if (!html) { setHtmlReady(true); return; }
        const doc = new DOMParser().parseFromString(html, "text/html");
        // Accept both reckon-style (.plan-doc) and legacy project-style (main.page / main)
        const article = doc.querySelector(".plan-doc") || doc.querySelector("main.page") || doc.querySelector("main");
        if (!article) { setHtmlReady(true); return; }
        // Remove chrome that the SPA provides itself
        article.querySelector(".topbar")?.remove();
        article.querySelector("header.plan-header")?.remove();
        article.querySelector("nav.plan-nav")?.remove();
        // The decisions section is re-rendered interactively below from parsed
        // state; drop the static copy so it isn't shown twice. Followups /
        // questions / comments otherwise stay as authored HTML (passthrough is
        // their single render source — see the suppressed React panels below).
        article.querySelector('section[data-reckon="decisions"]')?.remove();
        // Gates are rendered from parsed state so status and verdict attributes
        // become visible text rather than remaining hidden HTML metadata.
        article.querySelector('section[data-reckon="gates"]')?.remove();
        // Decision-anchored comments are the one exception: they are rendered by
        // the interactive ActionableCommentList under the decision widgets (with
        // Edit/Delete). Strip them from the passthrough comments section so they
        // render once, not twice. All other comments render from passthrough.
        article
          .querySelectorAll('section[data-reckon="comments"] .r-comment[data-section="decisions"]')
          .forEach(el => el.remove());
        // Strip inline scripts — they target the standalone page, not the SPA
        article.querySelectorAll("script").forEach(s => s.remove());
        setPlanHtml(article.innerHTML);
        setHtmlReady(true);
      })
      .catch(error => {
        setHtmlFailure({ status: readerFailureStatus(error) });
        setHtmlReady(true);
      });
  }, [project, slug, usesImageReader, htmlRetry]);

  // ── Fetch full doc state (decisions, followups) ─────────────────────────
  useEffect(() => {
    setFullState(null);
    setDecs([]);
    setStateFailure(null);
    if (!project) return;
    if (usesImageReader) return;
    const stateRoot = { plan: "plans", research: "research", evidence: "evidence" }[kind];
    const statePath = `${stateRoot}/${PG.slug}`;
    fetch(`/plan/${project}/${statePath}`, { cache: "no-store" })
      .catch(cause => { throw { unanswered: true, cause }; })
      .then(r => {
        if (!r.ok) throw { responseStatus: `HTTP ${r.status}` };
        return r.json();
      })
      .then(rec => {
        if (!rec) return;
        setFullState(rec);
        // Load comments from server — canonical source, overrides stale localStorage
        if (rec.comments && typeof rec.comments === "object") {
          setComments(prev => {
            // Per section: keep the longer array (local may have unsaved additions)
            const merged = { ...rec.comments };
            for (const [sid, arr] of Object.entries(prev)) {
              if ((arr || []).length > (merged[sid] || []).length) merged[sid] = arr;
            }
            return merged;
          });
        }
        const overlay = (window.reckon.planLoad(slug) || {}).decisions || {};
        setDecs((rec.decisions || []).map(d => {
          const o = overlay[d.key];
          return o && o.choice
            ? { ...d, chosen: o.choice, choice: o.choice, rationale: o.rationale, when: o.when, by: o.by }
            : d;
        }));
      })
      .catch(error => setStateFailure({ status: readerFailureStatus(error) }));
  }, [project, slug, PG.type, usesImageReader, stateRetry]);

  // ── Fetch the document's render-contract verdict ────────────────────────
  useEffect(() => {
    setComplianceCheck(null);
    if (!project || usesImageReader) return;
    const stateRoot = { plan: "plans", research: "research", evidence: "evidence" }[kind];
    if (!stateRoot) return;
    let cancelled = false;
    fetch(`/_checks/${project}/${stateRoot}/${PG.slug}`, { cache: "no-store" })
      .then(r => (r.ok ? r.json() : null))
      .then(check => { if (!cancelled) setComplianceCheck(check); })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [project, slug, PG.type, usesImageReader, stateRetry]);

  // ── Comment / prompt wiring ─────────────────────────────────────────────
  useEffect(() => {
    const open = () => {
      // Don't generate a work prompt for a plan that has no work: finished /
      // reference / archived plans, or anything at 100%. Dispatching a fleet
      // against a done plan is the bug this guards.
      const NONACTIONABLE = ["shipped", "done", "archived", "superseded", "abandoned", "reference", "historical"];
      const impl = (fullState && fullState.impl != null) ? fullState.impl : (P.impl || 0);
      if ((P.type || "plan") !== "plan" || NONACTIONABLE.includes((P.status || "").toLowerCase()) || impl >= 1) {
        if (window.flashSaved) window.flashSaved(`ℹ ${slug} is ${P.status || "complete"} (${Math.round(impl * 100)}%) — no work to dispatch`);
        return;
      }
      // Open decisions are NOT a blocker. The prompt is built to carry them —
      // see prompts.js "Open decisions (surface, do not resolve)". Deferring a
      // decision to be resolved DURING the work (e.g. an I/O strategy decided
      // in the first task) is a valid state, so the prompt still generates.
      const openDecs = decs.filter(d => !d.chosen && !d.choice);
      if (openDecs.length > 0 && window.flashSaved) {
        window.flashSaved(`ℹ ${openDecs.length} open decision${openDecs.length === 1 ? "" : "s"} surfaced in the prompt (to resolve during the work)`);
      }
      setShowPrompt(true);
    };
    window.addEventListener("r-open-prompt", open);
    return () => window.removeEventListener("r-open-prompt", open);
  }, [decs]);

  const initialComments = (stored.comments) || P.comments || {};
  const [comments, setComments] = useState(initialComments);

  const articleRef = useRef(null);
  const [sel, clearSel] = window.reckon.useSelectionToComment(articleRef, slug);

  const author = window.STATE?.projects?.[0]?.owner || "user";
  const loadedPlanVersion = fullState?.version ?? P.version ?? "unavailable";
  const onUpdateDec = (key, choice, rationale) => {
    const now = new Date().toISOString().slice(0, 16).replace("T", " ");
    setDecs(arr => arr.map(x => x.key === key ? { ...x, chosen: choice || "", choice: choice || "", rationale, when: now, by: author } : x));
    // Dotted sub-keys so the server merges into the decision WITHOUT dropping
    // its authored title/context/choices.
    window.reckon.planSave(slug, {
      [`decisions.${key}.choice`]:    choice || "",
      [`decisions.${key}.rationale`]: rationale,
      [`decisions.${key}.when`]:      now,
      [`decisions.${key}.by`]:        author,
    });
    if (window.flashSaved) window.flashSaved(`${slug}.${key} → ${choice || "rationale saved"}`);
  };

  const addComment = (sectionId, body, quote, range = null) => {
    if (!body || !body.trim()) return;
    const now = new Date().toISOString().slice(0, 16).replace("T", " ");
    // If composing was opened in "edit" mode, replace the existing comment
    // with the same id in the matching section array.
    if (composingAt && composingAt.editing && composingAt.id) {
      const arr = comments[sectionId] || [];
      const replaced = arr.map(c => c.id === composingAt.id
        ? { ...c, body: body.trim(), when: now, ...(quote ? { quote } : {}) }
        : c
      );
      const next = { ...comments, [sectionId]: replaced };
      setComments(next);
      window.reckon.planSave(slug, { [`comments.${sectionId}`]: replaced });
      if (window.flashSaved) window.flashSaved(`${slug}.comments.${sectionId} updated`);
      return;
    }
    const c = { id: `c-${Date.now()}`, who: author, when: now, body: body.trim(), ...(quote ? { quote } : {}) };
    // Inject anchor immediately using the live range (before React re-renders)
    if (range && htmlRef.current) {
      injectCommentMark(htmlRef, c, range);
    }
    const next = { ...comments, [sectionId]: [...(comments[sectionId] || []), c] };
    setComments(next);
    window.reckon.planSave(slug, { [`comments.${sectionId}`]: next[sectionId] });
    if (window.flashSaved) window.flashSaved(`${slug}.comments.${sectionId} +1`);
  };

  // ── Shared comment action helpers ──────────────────────────────────────
  const deleteComment = (id) => {
    const next = {};
    for (const [sid, arr] of Object.entries(comments)) {
      const filtered = (arr || []).filter(c => c.id !== id);
      next[sid] = filtered;
      if ((arr || []).length !== filtered.length) {
        window.reckon.planSave(slug, { [`comments.${sid}`]: filtered });
      }
    }
    if (htmlRef.current) {
      htmlRef.current.querySelectorAll(`[data-cm="${id}"]`).forEach(el => {
        if (el.tagName === "MARK") {
          const p = el.parentNode;
          while (el.firstChild) p.insertBefore(el.firstChild, el);
          p.removeChild(el);
        } else { el.remove(); }
      });
    }
    setComments(next);
    setReviewing(null);
  };

  const editComment = (c, sectionId) => {
    setReviewing(null);
    setComposingAt({ ...c, sectionId, planSlug: slug, editing: true });
  };

  // Populate the plan HTML div imperatively so React never touches it after
  // initial set, preventing clobbering of injected comment marks.
  useLayoutEffect(() => {
    if (!htmlRef.current) return;
    if (!planHtml) { htmlRef.current.innerHTML = ""; return; }
    htmlRef.current.innerHTML = planHtml;
    Object.values(comments).flat().forEach(c => {
      if (c && c.quote) injectCommentMark(htmlRef, c);
    });
  }, [planHtml]); // comments intentionally NOT in deps; marks managed by effect below

  useLayoutEffect(() => {
    if (!htmlRef.current || !planHtml) return;
    const headings = Array.from(htmlRef.current.querySelectorAll("h2[id]"));
    (fullState?.sections || []).forEach(section => {
      const heading = headings.find(element => element.id === section.id);
      if (!heading || heading.querySelector("[data-section-attempts]")) return;
      const badge = document.createElement("span");
      badge.dataset.sectionAttempts = String(section.attempts);
      badge.style.cssText = "font-size: .68em; color: var(--muted); margin-left: .6em";
      badge.textContent = `· ${section.attempts} ${section.attempts === 1 ? "attempt" : "attempts"}`;
      heading.appendChild(badge);
    });
  }, [planHtml, fullState?.sections]);

  // Re-inject marks when comments change (new save, delete, reload).
  useLayoutEffect(() => {
    if (!htmlRef.current || !planHtml) return;
    Object.values(comments).flat().forEach(c => {
      if (c && c.quote) injectCommentMark(htmlRef, c);
    });
  }, [comments]);

  useEffect(() => {
    const updateReaderList = event => {
      if (event.detail?.kind === kind) setReaderListRevision(value => value + 1);
    };
    window.addEventListener("reckon:reader-list-published", updateReaderList);
    return () => window.removeEventListener("reckon:reader-list-published", updateReaderList);
  }, [kind]);

  const selectedKey = PG.nav_key || (kind === "plan" ? PG.slug : `${kind}:${PG.slug}`);
  const publishedList = window.ReckonShell.title?.readerListFor?.(kind) || [];
  const displayedKey = readerSelectionKey || selectedKey;
  const readerPosition = readerListPosition(publishedList, displayedKey, PG.slug);
  useEffect(() => setReaderSelectionKey(selectedKey), [kind, selectedKey]);
  const stepReader = (direction) => {
    const target = readerStepTarget(publishedList, displayedKey, PG.slug, direction);
    if (target) {
      ReactDOM.flushSync(() => {
        setReaderSelectionKey(target.key);
        onNav?.({ view: target.type || kind, slug: target.slug });
        // The shell route updates on the async hashchange event; fire it now so
        // the readout and the arrived route commit in the same render.
        window.dispatchEvent(new HashChangeEvent("hashchange"));
      });
    }
  };

  useEffect(() => {
    const handleReaderKey = event => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const editable = event.target?.matches?.("input, textarea, select, [contenteditable='true']")
        || document.activeElement?.matches?.("input, textarea, select, [contenteditable='true']");
      if (editable) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      stepReader(event.key === "ArrowRight" ? 1 : -1);
    };
    document.addEventListener("keydown", handleReaderKey, true);
    return () => document.removeEventListener("keydown", handleReaderKey, true);
  }, [kind, selectedKey, displayedKey, PG.slug, publishedList]);

  // Click-to-review: any click on an injected [data-cm] element opens
  // CommentReviewPopover anchored to that element's viewport rect.
  useEffect(() => {
    const el = articleRef.current;
    if (!el) return;
    const handleClick = (e) => {
      const target = e.target.closest("[data-cm]");
      if (!target) return;
      const id = target.dataset.cm;
      const all = Object.values(comments).flat();
      const c = all.find(x => x.id === id);
      if (!c) return;
      const rect = target.getBoundingClientRect();
      e.stopPropagation();
      setReviewing({ id, comment: c, x: rect.left, y: rect.bottom + 6 });
    };
    el.addEventListener("click", handleClick);
    return () => el.removeEventListener("click", handleClick);
  }, [comments]);

  // Settled once the authored body and the parsed state have each arrived or
  // failed; the PDF export prints the reader only after this.
  const readerReady = htmlReady
    && (usesImageReader || !project || fullState !== null || stateFailure !== null);

  return (
    <div className="r-page">
      <article className={`r-reading ${focusMode ? "is-focus-mode" : ""}`} ref={articleRef} data-focus-mode={provenanceSignals.focusMode ? "true" : "false"} data-reader-kind={kind} data-reader-ready={readerReady ? "true" : "false"}>
          <window.ReckonShell.title.ReaderChrome
            item={PG}
            state={M}
            project={project}
            focusMode={focusMode}
            position={readerPosition}
            dependencyCone={dependencyCone}
            dependenciesOpen={dependenciesOpen}
            onNav={onNav}
            onBack={() => onNav?.({ view: kind, slug: null })}
            onStep={stepReader}
            onToggleDependencies={() => setDependenciesOpen(open => !open)}
            onToggleFocus={onToggleFocus}
          />
          <div
            className="r-reader-save-bar"
            style={{ display: "flex", flex: "none", justifyContent: "flex-end", padding: "8px 22px", borderBottom: "1px solid var(--line)" }}
          >
            <button
              type="button"
              className="r-reader-save"
              data-download={downloadHref}
              disabled={!downloadHref || saving}
              aria-busy={saving}
              aria-label={downloadHref ? `Save ${readerDownloadName(downloadHref)}` : "Save unavailable"}
              title={downloadHref ? `Save ${readerDownloadName(downloadHref)}` : "No downloadable file available"}
              onClick={saveArtifact}
              style={{ padding: "5px 12px", border: "1px solid var(--line-2)", borderRadius: 5, background: "var(--bg)", color: "var(--ink-2)", fontFamily: "var(--mono)", fontSize: 11.5, cursor: !downloadHref ? "not-allowed" : saving ? "progress" : "pointer", opacity: downloadHref ? 1 : 0.45 }}
            >
              {saving ? "Saving…" : "Save"}
            </button>
          </div>
          <div className="r-reading-viewport">
            <div className="r-reading-content">
          {/* The on-screen title sits in the controls bar, which print drops,
              so a printed document carries its title here. */}
          <header className="r-print-heading">
            <h1>{PG.title || PG.slug}</h1>
          </header>
          {isPlan && dependenciesOpen && (
            <ReaderDependencyPanel cone={dependencyCone} slug={PG.slug} onNav={onNav} />
          )}
          {isPlan && <PlanInFlightBand runs={liveRuns} effortHours={P.effort_hours} />}
          {provenanceSignals.htmlFailure && (
            <ReaderSourceFailure
              source="authored plan HTML"
              status={htmlFailure.status}
              missing={["authored body", "authored followups", "authored comments"]}
              onRetry={() => setHtmlRetry(value => value + 1)}
            />
          )}
          {provenanceSignals.stateFailure && (
            <ReaderSourceFailure
              source="structured plan state"
              status={stateFailure.status}
              missing={["interactive decisions", "evidence gates", "structured followups", "loaded plan version"]}
              onRetry={() => setStateRetry(value => value + 1)}
            />
          )}
          {readerComplianceErrors(complianceCheck).length > 0 && (
            <ReaderComplianceFailure check={complianceCheck} />
          )}
          <ReaderAttachmentBars
            groups={attachmentGroups}
            selectedKey={slug}
            onNav={onNav}
          />
          {isResearch && (
            <div className="r-research-banner">
              <span className="r-type-tag research">research</span>
              {PG.source && <span>source&nbsp;<strong>{PG.source}</strong></span>}
              {PG.source_quality && <span>quality&nbsp;<strong>{PG.source_quality}</strong></span>}
              {PG.reviewed_at && <span>reviewed&nbsp;{PG.reviewed_at}</span>}
              {(PG.informs || []).length > 0 && (
                <span className="informs">informs&nbsp;
                  {PG.informs.map((s, i) => (
                    <React.Fragment key={s}>
                      {i > 0 && ", "}
                      <a href={`#plan/${refSlug(s)}`}>{s}</a>
                    </React.Fragment>
                  ))}
                </span>
              )}
            </div>
          )}
          {isEvidence && (
            <div className="r-research-banner">
              <span className="r-type-tag evidence">evidence</span>
              {PG.verdict && <span className="verdict">verdict&nbsp;<strong>{PG.verdict}</strong></span>}
              {(PG.evidence_for || []).length > 0 && (
                <span className="informs">evidence for&nbsp;
                  {PG.evidence_for.map((s, i) => (
                    <React.Fragment key={s}>
                      {i > 0 && ", "}
                      <a href={`#plan/${refSlug(s)}`}>{s}</a>
                    </React.Fragment>
                  ))}
                </span>
              )}
              {(PG.verifies || []).length > 0 && (
                <span className="informs">verifies&nbsp;{PG.verifies.join(", ")}</span>
              )}
              {PG.environment && <span>environment&nbsp;<code>{PG.environment}</code></span>}
              {(PG.commits || []).length > 0 && <span>commits&nbsp;{PG.commits.join(", ")}</span>}
              {(PG.artifacts || []).length > 0 && <span>artifacts&nbsp;{PG.artifacts.join(", ")}</span>}
            </div>
          )}
          {isPlan && !usesImageReader && <PlanChecklist todos={fullState?.todos || []} />}
          {isPlan && <PlanReportItems project={project} plan={PG.slug} />}
          {usesImageReader ? (
            <figure className="r-reader-figure">
              <div
                className={`r-reader-figure-viewport ${figurePanning ? "is-panning" : ""}`}
                data-zoomed={figureZoom > 1 ? "true" : "false"}
                ref={figureViewportRef}
                onPointerDown={beginFigurePan}
                onPointerMove={panFigure}
                onPointerUp={endFigurePan}
                onPointerCancel={endFigurePan}
              >
                <img src={readerFigureSource(PG, project)}
                  key={figureLoad.attempt}
                  alt={PG.title || PG.slug}
                  draggable={false}
                  style={{
                    width: usesNaturalImageSize && figureNaturalWidth
                      ? `${figureNaturalWidth * figureZoom}px`
                      : `${figureZoom * 100}%`,
                  }}
                  onLoad={event => {
                    setFigureNaturalWidth(event.currentTarget.naturalWidth);
                    setFigureLoadState({ ...figureLoad, load: "loaded" });
                  }}
                  onError={figureFailed}
                  onClick={zoomFigureToNaturalSize}
                />
              </div>
              {(figureLoad.load === "retrying" || figureLoad.load === "failed") && (
                <div className="r-reader-figure-load" role="status">
                  <span>{figureLoad.load === "failed" ? "Image did not load." : "Image did not load; trying again…"}</span>
                  <button type="button" onClick={retryFigure}>Retry</button>
                </div>
              )}
              <div className="r-reader-figure-tools" aria-label="Figure zoom controls">
                <button type="button" className="r-figure-zoom-out" aria-label="Zoom out" disabled={figureZoom <= 1} onClick={() => zoomFigureBy(0.8)}>−</button>
                <span>{Math.round(figureZoom * 100)}%</span>
                <button type="button" className="r-figure-zoom-in" aria-label="Zoom in" onClick={() => zoomFigureBy(1.25)}>+</button>
                <button type="button" className="r-figure-zoom-reset" disabled={figureZoom <= 1} onClick={resetFigureZoom}>Reset</button>
              </div>
              <figcaption>
                {metadataValueIsPresent(PG.caption) && <span className="r-reader-figure-caption">{PG.caption}</span>}
                <code>{readerFigurePath(PG)}</code>
              </figcaption>
            </figure>
          ) : !htmlReady ? (
            <div style={{ padding: 24, color: "var(--muted)", fontSize: 13 }}>Loading…</div>
          ) : planHtml ? (
            <>
              {/* Render HTML plan body — preserves all formatting from the authored doc */}
              <div ref={htmlRef} className="r-plan-html" />

              {/* Interactive decisions — rendered from the doc's parsed state */}
              {decs.length > 0 && (
                <section className="r-reader-decisions" aria-labelledby="decisions">
                  <h2 id="decisions"><span className="sec">§</span>Decisions</h2>
                  {decs.map(d => (
                    <window.Decision key={d.key} d={d} onUpdate={(choice, rat) => onUpdateDec(d.key, choice, rat)} />
                  ))}
                  <ActionableCommentList sectionId="decisions" arr={comments["decisions"] || []} onEdit={editComment} onDelete={deleteComment} />
                </section>
              )}

              {/* Comments on non-decisions body sections are NOT re-rendered here.
                  They survive in the passthrough HTML (section[data-reckon="comments"])
                  and render once, faithfully, as authored HTML — avoiding the
                  escaped-text double-render. Inline quote-marks (injectCommentMark)
                  still annotate the passthrough body from `comments` state.
                  Decisions keep their interactive ActionableCommentList above
                  because the decisions section is stripped from passthrough. */}
            </>
          ) : (
            /* Fallback: no HTML file — render from state JSON sections */
            <GenericBody PG={PG} decs={decs} onUpdateDec={onUpdateDec} comments={comments} />
          )}

          <GateTable gates={fullState?.gates || []} />

          {/* Followups are NOT re-rendered here. When the authored HTML body is
              present it carries section[data-reckon="followups"] through the
              passthrough, which renders the title, HTML body, plain-text prompt
              and outcome once. Re-rendering from fullState here would escape the
              body and duplicate the section. The GenericBody fallback (no HTML
              file) still renders followups from state for legacy docs. */}
          {!planHtml && (fullState?.followups || []).length > 0 && (
            <section className="r-reader-followups" aria-labelledby="log">
              <h2 id="log"><span className="sec">§</span>Followups</h2>
              <div className="followup-log">
                {fullState.followups.map(f => {
                  const done = !!(f.resolved_at || f.status === "resolved");
                  return (
                    <div className={`item ${done ? "done" : "open"}`} key={f.id}>
                      <div className="mark">{done ? "✓" : "○"}</div>
                      <div>
                        <div className="title">{f.title}</div>
                        <div className="meta">{f.written_by}{f.resolved_by ? ` → ${f.resolved_by}` : ""} · {f.written_at}{f.resolved_at ? ` → ${f.resolved_at}` : ""}</div>
                        {f.outcome && <div className="outcome" dangerouslySetInnerHTML={{ __html: f.outcome }} />}
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          )}
            </div>
          </div>
      </article>

      {sel && !composingAt && (
        <button
          className="r-float-btn"
          style={{ top: sel.top, left: sel.left }}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => { setComposingAt(sel); clearSel(); window.getSelection()?.removeAllRanges(); }}
          title="Add comment"
        >Comment</button>
      )}

      {composingAt && (
        <window.reckon.CommentPopover
          anchor={composingAt}
          onClose={() => setComposingAt(null)}
          onPost={(body) => { addComment(composingAt.sectionId, body, composingAt.quote, composingAt.range); setComposingAt(null); }}
        />
      )}

      {reviewing && (
        <window.reckon.CommentReviewPopover
          reviewing={reviewing}
          onClose={() => setReviewing(null)}
          onDelete={deleteComment}
          onEdit={(c) => {
            let sectionId = "_top";
            for (const [sid, arr] of Object.entries(comments)) {
              if ((arr || []).some(x => x.id === c.id)) { sectionId = sid; break; }
            }
            editComment(c, sectionId);
          }}
        />
      )}

      {showPrompt && (
        <window.reckon.PromptModal
          planSlug={slug}
          planVersion={loadedPlanVersion}
          initialPrompt={
            window.reckon.withHandoffProvenance(
              window.buildFleetPrompt
                ? window.buildFleetPrompt(
                  [Object.assign({}, P, {
                    decisions: decs,
                    followups: fullState?.followups || [],
                    comments,  // live state — always current; fullState snapshot can be stale
                  })],
                  window.STATE
                  // Single requested item → the builder emits fleet framing for
                  // this one plan; its dependencies are called out softly (never
                  // auto-dispatched). Same builder/format as the sprint surface.
                  )
                : "(prompts.js not loaded)",
              loadedPlanVersion
            )
          }
          onClose={() => setShowPrompt(false)}
        />
      )}
    </div>
  );
}

// ─── Locked decisions display (object-map format, no def array) ──────────
// Renders locked decision maps even when no form definition array is present.

function LockedDecisionsBlock({ lockedMap }) {
  const entries = Object.entries(lockedMap);
  if (entries.length === 0) return null;
  return (
    <>
      <h2 id="decisions-state"><span className="sec">§</span>Decisions (locked)</h2>
      <table className="decisions-tbl">
        <thead><tr><th>Key</th><th>Choice</th><th>Rationale</th><th>When</th></tr></thead>
        <tbody>
          {entries.map(([key, val]) => (
            <tr key={key}>
              <td><code>{key}</code></td>
              <td className="dec-choice chosen">{val.choice || "Not recorded"}</td>
              <td>{val.rationale || ""}</td>
              <td style={{ whiteSpace: "nowrap" }}>{val.by ? `${val.by} · ` : ""}{val.when || ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

// ─── Generic data-driven body (fallback when no HTML file) ───────────────

function GenericBody({ PG, decs, onUpdateDec, comments }) {
  return (
    <>
      <p style={{ color: "var(--muted)", fontSize: 14 }}>{PG.summary}</p>
      {(PG.sections || []).map(s => (
        <React.Fragment key={s.id}>
          <h2 id={s.id}><span className="sec">{s.sec}</span>{s.h}{Number.isInteger(s.attempts) && <span data-section-attempts={s.attempts}> · {s.attempts} {s.attempts === 1 ? "attempt" : "attempts"}</span>}</h2>
          <p>{s.body}</p>
          <window.reckon.SectionComments comments={comments[s.id]} />
        </React.Fragment>
      ))}

      {decs.length > 0 && (
        <>
          <h2 id="decisions"><span className="sec">§</span>Decisions</h2>
          {decs.map(d => (
            <window.Decision key={d.key} d={d} onUpdate={(choice, rat) => onUpdateDec(d.key, choice, rat)} />
          ))}
          <window.reckon.SectionComments comments={comments["decisions"]} />
        </>
      )}

      {(PG.followups_done || []).length > 0 && (
        <>
          <h2 id="log"><span className="sec">§</span>Log</h2>
          <div className="followup-log">
            {PG.followups_done.map(f => (
              <div className="item" key={f.id}>
                <div className="mark">✓</div>
                <div>
                  <div className="title">{f.title}</div>
                  <div className="meta">{f.written_by} → {f.resolved_by} · {f.written_at} → {f.resolved_at}</div>
                  <div className="outcome" dangerouslySetInnerHTML={{ __html: f.outcome || "" }} />
                </div>
              </div>
            ))}
          </div>
        </>
      )}
    </>
  );
}

window.Plan = Plan;
window.GenericBody = GenericBody;
window.readerFigureSource = readerFigureSource;
