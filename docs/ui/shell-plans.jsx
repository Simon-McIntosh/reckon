// Reckon shell plans module.
const { useCallback, useEffect, useMemo, useRef, useState } = React;

function readableFilterLabel(value) {
  return String(value || "")
    .replaceAll("-", " ")
    .replace(/\b\w/g, character => character.toUpperCase());
}

// The server stamps a page archived when it sits under a typed root's archive/
// directory or carries plan-archived. Archived pages of every type are hidden
// from listings until the reader asks to see them; a page opened by its own
// address is always shown.
function isArchivedItem(item) {
  const flag = item?.archived;
  return flag === "1" || flag === true || flag === "true";
}

const SHOW_ARCHIVED_EVENT = "reckon:show-archived";

function showArchivedStorageKey() {
  // The same project-scoped key the shell has always stored this preference under.
  return `reckon:${window.STATE?.project || "default"}:showArchived`;
}

// One preference for every listing: setting it in any control updates the
// rest, because each listing reads the same stored value and the event tells
// them it moved.
function useShowArchived() {
  const [show, setShow] = useState(() => {
    try { return localStorage.getItem(showArchivedStorageKey()) === "1"; } catch { return false; }
  });
  useEffect(() => {
    const onChange = (event) => setShow(Boolean(event.detail));
    window.addEventListener(SHOW_ARCHIVED_EVENT, onChange);
    return () => window.removeEventListener(SHOW_ARCHIVED_EVENT, onChange);
  }, []);
  const update = useCallback((next) => {
    const value = Boolean(next);
    try { localStorage.setItem(showArchivedStorageKey(), value ? "1" : "0"); } catch {}
    window.dispatchEvent(new CustomEvent(SHOW_ARCHIVED_EVENT, { detail: value }));
  }, []);
  return [show, update];
}

function ShowArchivedToggle() {
  const [show, setShow] = useShowArchived();
  return (
    <label className="r-list-filter r-show-archived" title="Archived pages stay hidden from lists until shown">
      <input type="checkbox" checked={show} onChange={event => setShow(event.target.checked)} />
      <span>Show archived</span>
    </label>
  );
}

function ListFilterControls({ filters, setFilters, onClearFilters }) {
  const M = window.STATE;
  const sprints = M.sprints || [];
  const northStars = M.north_stars || [];

  const select = (group, value) => {
    setFilters(f => {
      return { ...f, [group]: value ? [value] : [] };
    });
  };

  const anyActive = (filters.status?.length || 0) + (filters.sprint?.length || 0) + (northStars.length ? (filters.north_star?.length || 0) : 0) > 0;

  // Sprints that have plans in inventory
  const sprintsWithPlans = sprints.filter(s => M.inventory.some(p => p.type === "plan" && p.sprint === s.id));

  const ALWAYS = ["active", "blocked", "pending", "shipped"];
  const actionable = M.inventory.filter(p => (p.type || "plan") === "plan");
  const allStatuses = new Set([...ALWAYS, ...actionable.map(p => p.effective_status || p.status).filter(Boolean)]);
  const statusOrder = ["active", "blocked", "pending", "in-progress", "on-hold", "shipped", "done", "superseded", "abandoned", "draft", "historical"];
  const statusList = [...allStatuses].sort((a, b) => (statusOrder.indexOf(a) + 99) - (statusOrder.indexOf(b) + 99));

  return (
    <div className="r-list-filter-controls" aria-label="Plan filters">
      <label className="r-list-filter">
        <span>Status · total plans</span>
        <select aria-label="Filter plans by status" value={(filters.status || [])[0] || ""} onChange={event => select("status", event.target.value)}>
          <option value="">All · {actionable.length}</option>
          {statusList.map(status => {
            const count = actionable.filter(plan => (plan.effective_status || plan.status) === status).length;
            if (count === 0) return null;
            return <option key={status} value={status} data-count={count}>{readableFilterLabel(status)} · {count}</option>;
          })}
        </select>
      </label>
      {sprintsWithPlans.length > 0 && (
        <label className="r-list-filter">
          <span>Sprint · assigned plans</span>
          <select aria-label="Filter plans by sprint" value={(filters.sprint || [])[0] || ""} onChange={event => select("sprint", event.target.value)}>
            <option value="">All · {actionable.filter(plan => plan.sprint).length}</option>
            {sprintsWithPlans.map(sprint => {
              const count = actionable.filter(plan => plan.sprint === sprint.id).length;
              return <option key={sprint.id} value={sprint.id} data-count={count}>{sprint.id}{sprint.theme ? ` · ${sprint.theme}` : ""} · {count}</option>;
            })}
          </select>
        </label>
      )}
      <ShowArchivedToggle />
      {anyActive && <button type="button" className="r-list-filter-clear" onClick={onClearFilters} aria-label="Clear plan filters">×</button>}
    </div>
  );
}

// ─── Plans list column ──────────────────────────────────────────────────

// Default direction per sort key: "asc" = smallest/earliest/A/high-priority first.
const SORT_DIR_DEFAULTS = { edited: "desc", created: "desc" };

function sortItems(items, sortBy, dir, kind = "plan") {
  const arr = items.filter(item => (item.type || "plan") === kind);
  const m = dir === "asc" ? 1 : -1;
  if (sortBy === "created") {
    // created is a Unix timestamp (integer seconds) — numeric comparison for second precision
    arr.sort((a, b) => {
      if (!a.created && !b.created) return 0;
      if (!a.created) return 1;
      if (!b.created) return -1;
      return m * ((a.created || 0) - (b.created || 0));
    });
  } else {
    // Edited is the canonical cross-artifact stamp; last is retained for
    // older discovery payloads that predate it.
    arr.sort((a, b) => {
      const aEdited = a.edited || a.last;
      const bEdited = b.edited || b.last;
      if (!aEdited && !bEdited) return 0;
      if (!aEdited) return 1;
      if (!bEdited) return -1;
      return m * String(aEdited).localeCompare(String(bEdited));
    });
  }
  return arr;
}

const SORT_OPTIONS = [
  { value: "edited",   label: "Edited"   },
  { value: "created",  label: "Created"  },
];

function openGateCount(plan) {
  if (Number.isFinite(plan.open_gate_count)) return plan.open_gate_count;
  return (plan.gates || []).filter(gate =>
    String(gate.verdict || "").trim().toLowerCase() !== "passed"
  ).length;
}

function attachmentGroups(state, selectedKey, showArchived = true) {
  const relations = state?.attachment_relations || [];
  const selected = state?.plans?.[selectedKey];
  let planKey = selected?.type === "plan" ? selected.nav_key || selected.slug : null;
  if (!planKey) {
    const relation = relations.find(row => row.source === selectedKey);
    planKey = relation ? String(relation.target || "").split("#", 1)[0] : null;
  }
  const sources = new Set(relations
    .filter(row => String(row.target || "").split("#", 1)[0] === planKey)
    .map(row => row.source));
  const attachments = [...sources]
    .map(key => state?.plans?.[key])
    .filter(item => item && (showArchived || !isArchivedItem(item)));
  return {
    planKey,
    research: attachments.filter(item => item.type === "research"),
    evidence: attachments.filter(item => item.type === "evidence"),
  };
}

function readingQueue(state, filteredPlans, sortBy, sortDir, showArchived = true) {
  const queue = [];
  const seen = new Set();
  const append = (item) => {
    const key = item?.nav_key || item?.slug;
    if (!key || seen.has(key)) return;
    seen.add(key);
    queue.push(key);
  };
  sortItems(filteredPlans, sortBy, sortDir).forEach(plan => {
    append(plan);
    const groups = attachmentGroups(state, plan.nav_key || plan.slug, showArchived);
    groups.research.forEach(append);
    groups.evidence.forEach(append);
  });
  return queue;
}

function readingQueueStep(queue, selectedKey, direction) {
  const index = queue.indexOf(selectedKey);
  if (index < 0) return null;
  return queue[index + direction] || null;
}

function nextReadingMode(current, key, canRead) {
  if (!canRead) return false;
  if (key.toLowerCase() === "f") return !current;
  if (key === "Escape") return false;
  return current;
}

function paletteItems(currentState, projects, showArchived = true) {
  const rows = [];
  const seen = new Set();
  const appendState = (repository, state) => {
    const inventory = Array.isArray(state?.inventory)
      ? state.inventory
      : Array.isArray(state?.plans)
        ? state.plans
        : Object.values(state?.plans || {});
    inventory.forEach(item => {
      const navKey = item.nav_key || item.slug;
      if (!navKey) return;
      if (!showArchived && isArchivedItem(item)) return;
      const key = `${repository}:${navKey}`;
      if (seen.has(key)) return;
      seen.add(key);
      rows.push({
        ...item,
        nav_key: navKey,
        kind: item.type || "plan",
        label: item.title || item.slug,
        repository,
        status: item.effective_status || item.status || "unknown",
      });
    });
  };
  appendState(currentState?.project || "current", currentState);
  (projects || []).forEach(project => appendState(project.project, project.state));
  return rows;
}

function artifactRouteForKind(kind) {
  return window.ReckonShell.route.ARTIFACT_ROUTES.find(route => route.key === kind) || null;
}

function paletteKindLabel(kind) {
  return artifactRouteForKind(kind)?.label || ({ archive: "Archive" })[kind] || kind;
}

function artifactKindLabel(kind) {
  return artifactRouteForKind(kind)?.label || readableFilterLabel(kind);
}

function artifactStamp(value, numeric = false) {
  if (value === null || value === undefined || value === "") return "unknown";
  if (numeric || typeof value === "number") {
    const stamp = new Date(Number(value) * 1000);
    return Number.isNaN(stamp.getTime()) ? String(value) : stamp.toISOString().slice(0, 10);
  }
  return String(value).replace("T", " ").replace(/Z$/, "");
}

function artifactState(item, kind) {
  if (kind === "plan") return item.effective_status || item.status || "pending";
  if (kind === "research") return item.verdict || "neutral";
  if (kind === "evidence") return item.gate || item.verdict || "running";
  return "neutral";
}

function artifactIsDone(item, kind) {
  if (kind === "plan") return Number(item.impl || 0) >= 1;
  if (kind === "evidence") return ["pass", "passed"].includes(String(artifactState(item, kind)).toLowerCase());
  return false;
}

function artifactCaptionPresent(value) {
  const text = value === null || value === undefined ? "" : String(value).trim();
  return text !== "" && text !== "-" && text !== "—";
}

// The URL carries the figure's revision, so the server answers it immutable
// while the file's bytes still match and the browser fetches it once; a changed
// figure yields a new revision, hence a new URL, and is fetched again. Recorded
// once here and reused by the reader so both build the same URL for a row.
function artifactRevisionQuery(item) {
  const revision = item && item.revision;
  return revision ? "?rev=" + encodeURIComponent(revision) : "";
}

// A list row draws a figure from its thumbnail: the server downscales each one
// to a 200 px long edge and caches it, so a list of captures loads in a
// fraction of the bytes. A href that is not a project path — an inline data:
// capture, a href drawn as given.
function artifactImageSrc(item) {
  const href = (item && item.href) || "";
  if (href.startsWith("/") && !href.startsWith("//")) {
    return "/_thumb" + href + artifactRevisionQuery(item);
  }
  return href;
}

function artifactIndexRows(items, kind, sortBy, sortDir, status, hideDone, showArchived = true) {
  let rows = (items || []).filter(item => (item.type || "plan") === kind);
  if (!showArchived) rows = rows.filter(item => !isArchivedItem(item));
  if (kind === "plan" && status) {
    rows = rows.filter(item => artifactState(item, kind) === status);
  }
  const shippedSelected = kind === "plan" && status === "shipped";
  if (hideDone && !shippedSelected) {
    rows = rows.filter(item => !artifactIsDone(item, kind));
  }
  return sortItems(rows, sortBy, sortDir, kind);
}

function artifactKeyOf(item) {
  return item && (item.nav_key || item.slug);
}

// The artifact feed mounts only the rows within and near the viewport, so a
// long list — a figure index of a thousand-plus rows, each carrying a
// thumbnail — does not put every row in the page at once. A row's measured
// height is cached as it renders and every unmeasured row is charged the
// running average of the measured ones, so the feed keeps the scroll height the
// full list would have and the last row is reachable by scrolling.
const ARTIFACT_ROW_ESTIMATE = 66;
const ARTIFACT_ROW_OVERSCAN = 320;

function artifactRowOffsets(rows, heights, estimate = ARTIFACT_ROW_ESTIMATE) {
  const offsets = new Array(rows.length);
  let total = 0;
  for (let index = 0; index < rows.length; index += 1) {
    offsets[index] = total;
    const measured = heights[artifactKeyOf(rows[index])];
    total += Number.isFinite(measured) && measured > 0 ? measured : estimate;
  }
  return { offsets, total };
}

// The half-open row range to mount for a viewport at `scrollTop`: the rows whose
// span reaches the window, padded by `overscan`. Also returns the spacer heights
// that stand in for the rows above and below the window.
function artifactRowWindow(
  rows,
  heights,
  scrollTop,
  viewport,
  overscan = ARTIFACT_ROW_OVERSCAN,
  estimate = ARTIFACT_ROW_ESTIMATE,
) {
  if (rows.length === 0) return { start: 0, end: -1, top: 0, bottom: 0 };
  const { offsets, total } = artifactRowOffsets(rows, heights, estimate);
  const heightAt = index =>
    (index + 1 < offsets.length ? offsets[index + 1] : total) - offsets[index];
  const windowTop = Math.max(0, scrollTop - overscan);
  const windowBottom = scrollTop + viewport + overscan;
  let start = 0;
  while (start < rows.length - 1 && offsets[start] + heightAt(start) <= windowTop) {
    start += 1;
  }
  let end = rows.length - 1;
  while (end > start && offsets[end] > windowBottom) {
    end -= 1;
  }
  return {
    start,
    end,
    top: offsets[start],
    bottom: Math.max(0, total - (offsets[end] + heightAt(end))),
  };
}

// Recompute the arrival summary for a keep/pending split; used only when the
// state loader is absent (composed static documents) to mirror its contract.
function summarizeArrival(pending) {
  const list = Array.isArray(pending) ? pending : [];
  const byKind = {};
  for (const item of list) {
    const kind = item.type || "plan";
    byKind[kind] = (byKind[kind] || 0) + 1;
  }
  return {
    pending: list,
    byKind,
    total: list.length,
    receipt: list.length ? `${list.length} new` : "live",
  };
}

function ArtifactIndex({ kind, onSelect, filters, setFilters, sortBy, setSortBy, sortDir, toggleSortDir }) {
  const state = window.STATE || {};
  const inventory = state.inventory || [];
  const project = state.project || "project";
  const artifactRoute = artifactRouteForKind(kind);
  const label = artifactKindLabel(kind);
  const showsImages = artifactRoute?.reader === "image";
  const status = kind === "plan" ? (filters?.status || [])[0] || "" : "";
  const hideStorage = `reckon:${project}:showShipped`;
  const [hideDone, setHideDone] = React.useState(() => {
    try { return localStorage.getItem(hideStorage) !== "1"; } catch { return true; }
  });
  React.useEffect(() => {
    try { localStorage.setItem(hideStorage, hideDone ? "0" : "1"); } catch {}
  }, [hideDone, hideStorage]);
  const [showArchived] = useShowArchived();

  // The window is for the lists that carry a thumbnail per row: those are the
  // ones whose row count runs into the thousands and whose images cost the most
  // to mount. A document list keeps rendering in full.
  const windowsRows = showsImages;
  const feedRef = React.useRef(null);
  const [rowHeights, setRowHeights] = React.useState({});
  const [feedScroll, setFeedScroll] = React.useState({ top: 0, height: 0 });
  React.useEffect(() => {
    const feed = feedRef.current;
    if (!feed || !windowsRows) return undefined;
    const sync = () => setFeedScroll(current => (
      current.top === feed.scrollTop && current.height === feed.clientHeight
        ? current
        : { top: feed.scrollTop, height: feed.clientHeight }
    ));
    sync();
    feed.addEventListener("scroll", sync, { passive: true });
    let observer = null;
    if (typeof window.ResizeObserver === "function") {
      observer = new window.ResizeObserver(sync);
      observer.observe(feed);
    }
    return () => {
      feed.removeEventListener("scroll", sync);
      if (observer) observer.disconnect();
    };
  }, [windowsRows]);
  // Cache each mounted row's height for the offset model. Guarding on a real
  // change stops the measure-and-render loop once the heights settle.
  React.useLayoutEffect(() => {
    const feed = feedRef.current;
    if (!feed || !windowsRows) return;
    let changed = false;
    const measured = {};
    feed.querySelectorAll(":scope > .r-artifact-row").forEach(row => {
      const key = row.dataset.artifactSlug;
      const height = row.offsetHeight;
      if (!key || !height) return;
      measured[key] = height;
      if (rowHeights[key] !== height) changed = true;
    });
    if (changed) setRowHeights(current => ({ ...current, ...measured }));
  });

  const allKindRows = React.useMemo(
    () => inventory.filter(item => (item.type || "plan") === kind),
    [inventory, kind]
  );

  // Held arrivals: rows that were new to the state after this list opened stay
  // out of the rendered feed until the reader reveals them. The rendered order
  // is frozen per view definition, so an arriving payload or an in-place edit
  // can update a row's content without moving or re-sorting it underneath the
  // reader; the order rebuilds only when the view (kind, sort, filter,
  // hide-done) itself changes.
  const arrival = state.arrival || {};
  const pendingRows = React.useMemo(
    () => (arrival.pending || []).filter(item => (item.type || "plan") === kind),
    [arrival.pending, kind]
  );
  const pendingKeys = React.useMemo(
    () => new Set(pendingRows.map(artifactKeyOf).filter(Boolean)),
    [pendingRows]
  );
  const viewKey = `${kind}|${sortBy}|${sortDir}|${status}|${hideDone}|${showArchived}`;
  const [frozenOrder, setFrozenOrder] = React.useState({ viewKey: "", keys: [] });
  const [arrivingKeys, setArrivingKeys] = React.useState(() => new Set());
  React.useEffect(() => {
    setFrozenOrder({
      viewKey,
      keys: artifactIndexRows(inventory, kind, sortBy, sortDir, status, hideDone, showArchived)
        .filter(item => !pendingKeys.has(artifactKeyOf(item)))
        .map(artifactKeyOf),
    });
    setArrivingKeys(new Set());
  }, [viewKey]);
  const rows = React.useMemo(() => {
    const settledKeys =
      frozenOrder.viewKey === viewKey
        ? frozenOrder.keys
        : artifactIndexRows(inventory, kind, sortBy, sortDir, status, hideDone, showArchived)
            .filter(item => !pendingKeys.has(artifactKeyOf(item)))
            .map(artifactKeyOf);
    const byKey = new Map(inventory.map(item => [artifactKeyOf(item), item]));
    return settledKeys
      .filter(key => byKey.has(key) && !pendingKeys.has(key))
      .map(key => byKey.get(key));
  }, [inventory, kind, sortBy, sortDir, status, hideDone, showArchived, pendingKeys, frozenOrder, viewKey]);
  const rowWindow = React.useMemo(() => {
    if (!windowsRows) return { start: 0, end: rows.length - 1, top: 0, bottom: 0 };
    const measured = Object.values(rowHeights);
    const typical = measured.length
      ? measured.reduce((sum, value) => sum + value, 0) / measured.length
      : ARTIFACT_ROW_ESTIMATE;
    return artifactRowWindow(rows, rowHeights, feedScroll.top, feedScroll.height, ARTIFACT_ROW_OVERSCAN, typical);
  }, [windowsRows, rows, rowHeights, feedScroll]);
  const windowRows = rows.slice(rowWindow.start, rowWindow.end + 1);
  const revealPending = React.useCallback(() => {
    let revealed;
    if (typeof window.revealArrivals === "function") {
      revealed = window.revealArrivals(kind);
    } else if (window.STATE) {
      const kept = (window.STATE.arrival?.pending || []).filter(
        item => (item.type || "plan") !== kind
      );
      window.STATE.arrival = summarizeArrival(kept);
      revealed = pendingRows;
    } else {
      revealed = [];
    }
    setFrozenOrder({
      viewKey,
      keys: artifactIndexRows(inventory, kind, sortBy, sortDir, status, hideDone, showArchived)
        .map(artifactKeyOf),
    });
    setArrivingKeys(new Set(revealed.map(artifactKeyOf).filter(Boolean)));
    window.setTimeout(() => setArrivingKeys(new Set()), 3000);
  }, [inventory, kind, sortBy, sortDir, status, hideDone, showArchived, pendingRows, viewKey]);
  React.useLayoutEffect(() => {
    window.dispatchEvent(new CustomEvent("reckon:rendered-reader-list", {
      detail: { kind, items: rows },
    }));
  }, [kind, rows]);
  const statusChoices = ["active", "blocked", "pending", "shipped"];
  const left = allKindRows.filter(item => !artifactIsDone(item, kind)).length;
  const held = allKindRows.filter(item => artifactState(item, kind) === "blocked").length;
  const today = new Date().toISOString().slice(0, 10);
  const todayCount = allKindRows.filter(item => String(item.edited || item.last || "").startsWith(today)).length;
  const rowsWithoutHide = artifactIndexRows(inventory, kind, sortBy, sortDir, status, false, showArchived);
  const hiddenEverything = hideDone && rowsWithoutHide.length > 0 && rows.length === 0;

  const setStatus = next => {
    if (kind !== "plan") return;
    setFilters(current => ({ ...current, status: next ? [next] : [] }));
  };

  return (
    <section className="r-artifact-index" aria-label={`${label} index`}>
      {pendingRows.length > 0 && (
        <div className="r-arrival-banner" role="status">
          <span className="r-arrival-banner-text">
            {pendingRows.length} new {label.toLowerCase()} since you opened this list
          </span>
          <i aria-hidden="true">·</i>
          <button type="button" className="r-arrival-show" onClick={revealPending}>
            show
          </button>
        </div>
      )}
      <header className="r-artifact-index-head">
        <div className="r-artifact-index-title">
          <p>{label}</p>
          <h1>{allKindRows.length} in {project}</h1>
          <span className="r-artifact-index-figures">
            {kind === "plan" ? <>{left} left <i>·</i> {held} held</> : <>{todayCount} today</>}
          </span>
        </div>
        <div className="r-artifact-index-actions">
          <div className="r-sort-segments" aria-label={`Sort ${label.toLowerCase()} by`}>
            {SORT_OPTIONS.map(option => (
              <button type="button" key={option.value} className={sortBy === option.value ? "active" : ""} aria-pressed={sortBy === option.value} onClick={() => setSortBy(option.value)}>
                {option.label}
              </button>
            ))}
          </div>
          <button type="button" className="r-sort-dir" onClick={toggleSortDir} aria-label={sortDir === "asc" ? "Sort ascending" : "Sort descending"}>
            {sortDir === "asc" ? "↑" : "↓"}
          </button>
          <label className="r-hide-done">
            <input type="checkbox" checked={hideDone} onChange={event => setHideDone(event.target.checked)} />
            hide done
          </label>
          <ShowArchivedToggle />
        </div>
        {kind === "plan" && (
          <div className="r-feed-status-filters" aria-label="Filter plans by status">
            <button type="button" className={!status ? "active" : ""} aria-pressed={!status} data-count={allKindRows.length} onClick={() => setStatus("")}>All <span>{allKindRows.length}</span></button>
            {statusChoices.map(choice => {
              const count = allKindRows.filter(item => artifactState(item, kind) === choice).length;
              return <button type="button" key={choice} className={status === choice ? "active" : ""} aria-pressed={status === choice} data-count={count} onClick={() => setStatus(choice)}>{choice} <span>{count}</span></button>;
            })}
          </div>
        )}
      </header>

      <div className="r-artifact-feed" data-artifact-feed={kind} ref={feedRef}>
        {rows.length === 0 ? (
          <div className="r-artifact-empty" role="status">
            {hiddenEverything
              ? `Everything in ${label.toLowerCase()} is done for ${project}.`
              : `No ${label.toLowerCase()} in ${project}.`}
          </div>
        ) : <>
          {rowWindow.top > 0 && (
            <div className="r-artifact-spacer" style={{ height: `${rowWindow.top}px` }} aria-hidden="true" />
          )}
          {windowRows.map(item => {
          const navKey = item.nav_key || item.slug;
          const itemState = artifactState(item, kind);
          const percent = Math.round(Number(item.impl || 0) * 100);
          const hours = Number(item.effort_hours);
          const authored = item.workflow_status || item.status || "pending";
          const effective = item.effective_status || authored;
          const openGates = openGateCount(item);
          const gateLabel = `${openGates} open ${openGates === 1 ? "gate" : "gates"}`;
          return (
            <button type="button" key={navKey} className={`r-artifact-row r-artifact-row-${kind}${arrivingKeys.has(navKey) ? " is-arriving" : ""}`} data-artifact-slug={navKey} onClick={() => onSelect(navKey)}>
              <span className={`r-artifact-dot ${kind}-${itemState}`} aria-hidden="true"></span>
              {showsImages && <img className="r-artifact-thumb" src={artifactImageSrc(item)} alt="" width="50" height="34" loading="lazy" decoding="async" />}
              <span className="r-artifact-row-main">
                <span className="r-artifact-row-title">{item.title || item.slug}</span>
                <code>{item.slug}</code>
                {kind === "plan" && (
                  <span className="r-artifact-plan-progress">
                    <span className="r-artifact-progress" aria-label={`${percent} percent complete`} title={`${percent} percent complete`}><i style={{ width: `${percent}%` }}></i></span>
                    <span>{Number.isFinite(hours) ? `${hours}h` : (item.effort || "—")} · {item.sprint || "unassigned"}</span>
                  </span>
                )}
                {showsImages && <span className="r-artifact-dimensions">{item.dims || "dimensions unknown"}</span>}
                {showsImages && artifactCaptionPresent(item.caption) && (
                  <span
                    className="r-artifact-caption"
                    style={{ color: "var(--ink-2)", font: "12px/1.4 var(--sans)", minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                  >
                    {item.caption}
                  </span>
                )}
              </span>
              <span className="r-artifact-row-trailing">
                {item.check && item.check.errors > 0 && (
                  <span className="r-artifact-check" title={artifactCheckTitle(item.check)} style={{ color: "var(--danger, #b42318)", font: "600 11.5px/1.2 var(--sans)", whiteSpace: "nowrap" }}>
                    {item.check.errors} contract error{item.check.errors === 1 ? "" : "s"}
                  </span>
                )}
                <span className="r-artifact-stamps">
                  <span>created {artifactStamp(item.created, true)}</span>
                  <i aria-hidden="true">·</i>
                  <span>edited {artifactStamp(item.edited || item.last)}</span>
                </span>
                {kind === "plan" && authored !== effective ? (
                  <span
                    className="r-status-transition"
                    title={`Authored ${authored}; effective ${effective}; ${gateLabel}`}
                    aria-label={`${item.title || item.slug}: ${authored} to ${effective}, ${gateLabel}`}
                  >
                    <span>{authored}</span><span aria-label="to">→</span><span>{effective}</span><span>{gateLabel}</span>
                  </span>
                ) : kind === "plan"
                  ? <span className={`r-artifact-status-chip ${itemState}`}>{itemState}</span>
                  : <span className={`r-artifact-verdict r-artifact-verdict-${itemState}`}>{itemState}</span>}
              </span>
            </button>
          );
          })}
          {rowWindow.bottom > 0 && (
            <div className="r-artifact-spacer" style={{ height: `${rowWindow.bottom}px` }} aria-hidden="true" />
          )}
        </>}
      </div>
    </section>
  );
}

// A row's render-contract verdict is the server's; the title lists its errors.
function artifactCheckTitle(check) {
  return (check.findings || [])
    .filter(finding => finding.severity === "error")
    .map(finding => `${finding.code}: ${finding.message}`)
    .join("\n");
}

function selectPlanSection(event, onSelectPlan, slug, sectionId) {
  event.stopPropagation();
  onSelectPlan(slug);
  window.setTimeout(() => document.getElementById(sectionId)?.scrollIntoView({ block: "start" }), 0);
}

function ListCol({ route, onNav, onSelectPlan, items, sortBy, setSortBy, sortDir, toggleSortDir, filters, setFilters, onClearFilters, onClearContext, onSetContext }) {
  const sorted = React.useMemo(() => sortItems(items, sortBy, sortDir), [items, sortBy, sortDir]);
  const contextSlug = filters.context || null;

  const SortAscIcon = () => (
    <svg width="10" height="10" viewBox="0 0 10 10" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
      <path d="M5 9V1M2 4l3-3 3 3"/>
    </svg>
  );
  const SortDescIcon = () => (
    <svg width="10" height="10" viewBox="0 0 10 10" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
      <path d="M5 1v8M2 6l3 3 3-3"/>
    </svg>
  );
  const RelatedIcon = () => (
    <svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round">
      <circle cx="2.5" cy="6" r="1.4"/>
      <circle cx="9.5" cy="2.5" r="1.4"/>
      <circle cx="9.5" cy="9.5" r="1.4"/>
      <path d="M3.9 5.5L8.1 3M3.9 6.5L8.1 9"/>
    </svg>
  );

  return (
    <div className="r-list">
      <div className="r-sort-bar">
        <span className="r-sort-n">{sorted.length} shown</span>
        <div className="r-sort-segments" aria-label="Sort plans by">
          {SORT_OPTIONS.map(option => (
            <button type="button" key={option.value} className={sortBy === option.value ? "active" : ""} aria-pressed={sortBy === option.value} onClick={() => setSortBy(option.value)}>
              {option.label}
            </button>
          ))}
        </div>
        <button
          className={`r-sort-dir ${sortDir !== (SORT_DIR_DEFAULTS[sortBy] || "asc") ? "active" : ""}`}
          onClick={toggleSortDir}
          title={sortDir === "asc" ? "Ascending order" : "Descending order"}
          aria-label={sortDir === "asc" ? "Sort ascending" : "Sort descending"}
        >
          {sortDir === "asc" ? <SortAscIcon /> : <SortDescIcon />}
        </button>
        <button type="button" className="r-sort-more" aria-label="More plan list options" disabled>⋯</button>
        <ListFilterControls filters={filters} setFilters={setFilters} onClearFilters={onClearFilters} />
      </div>

      {/* Context / Related filter — explicit opt-in, not auto-applied */}
      {!contextSlug && route.view === "plan" && route.slug && (
        <button className="r-related-btn" onClick={() => onSetContext(route.slug)} title="Show only plans related to the current one">
          <RelatedIcon /> Related
        </button>
      )}
      {contextSlug && (
        <div className="r-context-chip">
          <RelatedIcon />
          <span className="r-context-label">Related to <code>{contextSlug}</code></span>
          <button className="r-context-x" onClick={onClearContext} title="Clear">×</button>
        </div>
      )}

      <div className="r-list-body">
        {items.length === 0 ? (
          <div className="r-list-empty">
            No plans match.
            {(filters?.status?.length || filters?.sprint?.length) && (
              <button className="r-clear-btn" onClick={onClearFilters}>Clear filters</button>
            )}
          </div>
        ) : sorted.map(p => {
        const navKey = p.nav_key || p.slug;
        const active = route.view === "plan" && route.slug === navKey;
        const isArchived = p.archived === "1" || p.archived === true || p.archived === "true";
        const isRead = p.read === "1" || p.read === true || p.read === "true";
        const authored = p.workflow_status || p.status || "pending";
        const effective = p.effective_status || authored;
        const gates = openGateCount(p);
        const edited = p.last || null;
        const identity = [p.roi, p.effort].filter(value => value && value !== "—");
        const editedValue = <>{edited && <span className="date" title={`Edited ${edited}`}>edited {edited}</span>}</>;
        // The served row states whether the plan's only open sections are
        // deferred; the card prints that answer rather than the impl figure it
        // would otherwise read as complete.
        const remainder = p.deferred_remainder || null;
        const implementationLabel = remainder ? remainder.label : `${Math.round((p.impl || 0) * 100)}%`;
        const metadata = [
          ...identity.map((value, index) => <span key={`identity-${value}-${index}`}>{value}</span>),
          <button key="implementation" className="r-compact-signal pct" title={remainder ? `${remainder.label}; open implementation` : `${Math.round((p.impl || 0) * 100)} percent complete; open implementation`} aria-label={`${p.title}: ${implementationLabel}`} onClick={(event) => selectPlanSection(event, onSelectPlan, navKey, "implementation")}>{implementationLabel}</button>,
          edited ? editedValue : null,
          authored !== effective ? (
            <button key="transition" className="r-status-transition" title={`Authored ${authored}; effective ${effective}; ${gates} open gates`} aria-label={`${p.title}: ${authored} to ${effective}, ${gates} open gates`} onClick={(event) => selectPlanSection(event, onSelectPlan, navKey, "gate-state-heading")}>
              <span>{authored}</span><span aria-hidden="true">→</span><span>{effective}</span><span>{gates} open {gates === 1 ? "gate" : "gates"}</span>
            </button>
          ) : null,
          (p.blockers || 0) > 0 ? <button key="blockers" className="sig blk" title={`${p.blockers} blockers; open blockers`} aria-label={`${p.title}: ${p.blockers} blockers`} onClick={(event) => selectPlanSection(event, onSelectPlan, navKey, "blockers")}>Blockers {p.blockers}</button> : null,
        ].filter(Boolean);
        return (
          <div
            key={navKey}
            className={`r-row ${active ? "active" : ""} ${isArchived ? "archived" : ""} ${isRead ? "read" : ""}`}
            onClick={() => onSelectPlan(navKey)}
          >
            <span className={`dot ${authored === effective ? effective : "transition"}`} title={authored === effective ? effective : `${authored} to ${effective}`}></span>
            <div>
              <div className="t" title={p.title}>{p.title}</div>
              <div className="meta">
                {metadata.map((item, index) => (
                  <React.Fragment key={`metadata-${index}`}>
                    {index > 0 && <span className="sp" aria-hidden="true">·</span>}
                    {item}
                  </React.Fragment>
                ))}
              </div>
            </div>
          </div>
        );
        })}
      </div>
    </div>
  );
}

// ─── Title bar ──────────────────────────────────────────────────────────

function dependencyRefSlug(reference) {
  return String(reference || "").split("#", 1)[0].split(":").pop();
}

function dependencyConeRows(inventory, focalSlug) {
  const plans = (inventory || []).filter(item => (item.type || "plan") === "plan");
  const focalRef = dependencyRefSlug(focalSlug);
  const focal = plans.find(item =>
    (item.nav_key || item.slug) === focalSlug || item.slug === focalRef
  );
  if (!focal) return { focal: null, prerequisites: [], dependents: [] };

  const bySlug = new Map();
  plans.forEach(item => {
    bySlug.set(item.slug, item);
    bySlug.set(item.nav_key || item.slug, item);
  });

  const seenPrerequisites = new Set();
  const prerequisites = (focal.depends_on || []).flatMap(reference => {
    const slug = dependencyRefSlug(reference);
    if (!slug || slug === focal.slug || seenPrerequisites.has(slug)) return [];
    seenPrerequisites.add(slug);
    return [bySlug.get(reference) || bySlug.get(slug) || {
      slug,
      nav_key: slug,
      title: slug,
      status: "unavailable",
      impl: 0,
    }];
  });

  const dependents = plans.filter(item =>
    item !== focal && (item.depends_on || []).some(reference =>
      dependencyRefSlug(reference) === focal.slug
    )
  );
  return { focal, prerequisites, dependents };
}

function dependencyConeLabel(cone) {
  if (cone.prerequisites.length === 0 && cone.dependents.length === 0) {
    return "standalone";
  }
  return `${cone.prerequisites.length} ↑ ${cone.dependents.length} ↓`;
}

function DependencyConeCard({ plan, direction, onNav }) {
  const slug = plan.nav_key || plan.slug;
  const status = plan.effective_status || plan.status || "pending";
  const hours = plan.effort_hours;
  const percent = Math.round(Number(plan.impl || 0) * 100);
  const hoursLabel = hours !== null && hours !== undefined && hours !== ""
    ? `${hours}h`
    : "hours —";
  return (
    <button
      type="button"
      className={`r-dependency-cone-card ${direction === "self" ? "is-focal" : "is-edge"}`}
      data-cone-slug={plan.slug}
      data-cone-edge-card={direction === "self" ? undefined : "true"}
      onClick={() => onNav?.({ view: "plan", slug })}
    >
      <span className="r-dependency-cone-title">{plan.title || plan.slug}</span>
      <code>{plan.slug}</code>
      <span className="r-dependency-cone-meta">
        <span className={`r-dependency-cone-status ${status}`}>{status}</span>
        <span>{hoursLabel}</span>
        <span>{percent}%</span>
      </span>
      <span className="r-dependency-cone-progress" aria-label={`${percent} percent complete`}>
        <i style={{ width: `${percent}%` }}></i>
      </span>
    </button>
  );
}

function PlanGraphStrip({ slug, onNav }) {
  const [openState, setOpenState] = React.useState({ slug, open: false });
  const cone = React.useMemo(
    () => dependencyConeRows(window.STATE?.inventory || [], slug),
    [window.STATE?.inventory, slug]
  );
  const open = openState.slug === slug && openState.open;
  if (!cone.focal) return null;
  const standalone = cone.prerequisites.length === 0 && cone.dependents.length === 0;

  return (
    <section className={`r-dependency-cone ${open ? "is-open" : "is-closed"} ${standalone ? "is-standalone" : ""}`}>
      <button
        type="button"
        className="r-dependency-cone-toggle"
        aria-expanded={open}
        aria-controls={`dependency-cone-${slug}`}
        onClick={() => setOpenState({ slug, open: !open })}
        title={open ? "Close dependency cone" : "Open dependency cone"}
      >
        <svg className="r-dependency-cone-caret" width="9" height="9" viewBox="0 0 9 9" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M2 3l2.5 3L7 3"/>
        </svg>
        <span>Dependency cone</span>
        <span className="r-dependency-cone-count">{dependencyConeLabel(cone)}</span>
      </button>
      {open && (
        <div className="r-dependency-cone-columns" id={`dependency-cone-${slug}`}>
          <div className="r-dependency-cone-column" data-cone-column="up">
            <h3>Prerequisites <span>{cone.prerequisites.length}</span></h3>
            {cone.prerequisites.map(plan => (
              <DependencyConeCard key={plan.nav_key || plan.slug} plan={plan} direction="up" onNav={onNav} />
            ))}
          </div>
          <div className="r-dependency-cone-column is-focal" data-cone-column="self">
            <h3>This plan</h3>
            <DependencyConeCard plan={cone.focal} direction="self" onNav={onNav} />
          </div>
          <div className="r-dependency-cone-column" data-cone-column="down">
            <h3>Dependents <span>{cone.dependents.length}</span></h3>
            {cone.dependents.map(plan => (
              <DependencyConeCard key={plan.nav_key || plan.slug} plan={plan} direction="down" onNav={onNav} />
            ))}
          </div>
        </div>
      )}
    </section>
  );
}

// Statuses surfaced in the lifecycle menu. Workflow group is the day-to-day
// active set; the second group covers paused / completed / abandoned states.

window.ReckonShell = window.ReckonShell || {};
window.ReckonShell.plans = { readableFilterLabel, isArchivedItem, useShowArchived, ShowArchivedToggle, ListFilterControls, SORT_DIR_DEFAULTS, sortItems, SORT_OPTIONS, openGateCount, attachmentGroups, readingQueue, readingQueueStep, nextReadingMode, paletteItems, paletteKindLabel, artifactKindLabel, artifactStamp, artifactState, artifactIsDone, artifactImageSrc, artifactIndexRows, ArtifactIndex, selectPlanSection, ListCol, dependencyRefSlug, dependencyConeRows, dependencyConeLabel, DependencyConeCard, PlanGraphStrip };
