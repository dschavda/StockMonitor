import { useEffect, useMemo, useState } from "react";

type JsonRecord = Record<string, unknown>;
type ScanData = JsonRecord & { hits: JsonRecord[] };
type ScannerId = "scanner" | "daylongs" | "swinglongs" | "dayshorts" | "swingshorts";
type ViewId = ScannerId | "news" | "alerts" | "market" | "timemachine";
type View = {
  id: ViewId;
  label: string;
  title: string;
  description: string;
  kind: "scanner" | "reference" | "timemachine";
  endpoint?: string;
  status?: string;
  script?: string;
  commands?: string[];
};
type Column = "symbol" | "price" | "change" | "trend" | "setup" | "score" | "volume";

const VIEWS: View[] = [
  {
    id: "scanner",
    label: "Swing Scanner",
    title: "NSE Swing Scanner",
    description: "NIFTY 500 daily and weekly research results.",
    kind: "scanner",
    endpoint: "scanner",
  },
  {
    id: "daylongs",
    label: "DayLongs",
    title: "DayLongs",
    description: "NSE F&O long-side results from completed 5-minute and 15-minute candles.",
    kind: "scanner",
    endpoint: "daylongs",
  },
  {
    id: "swinglongs",
    label: "SwingLongs",
    title: "SwingLongs",
    description: "NSE F&O bullish swing results from completed daily candles with weekly trend context.",
    kind: "scanner",
    endpoint: "swinglongs",
  },
  {
    id: "dayshorts",
    label: "DayShorts",
    title: "DayShorts",
    description: "NSE F&O short-side results from completed 5-minute and 15-minute candles.",
    kind: "scanner",
    endpoint: "dayshorts",
  },
  {
    id: "swingshorts",
    label: "SwingShorts",
    title: "SwingShorts",
    description: "NSE F&O bearish swing results from completed daily candles with weekly trend context.",
    kind: "scanner",
    endpoint: "swingshorts",
  },
  {
    id: "news",
    label: "News",
    title: "News monitor",
    description: "Collects Yahoo Finance headlines and SEC filing updates for watched tickers.",
    kind: "reference",
    status: "Legacy US sources · not NSE adapted",
    script: "day-trader-skill/trader-news/news.py",
    commands: ["python day-trader-skill\\trader-news\\news.py --help"],
  },
  {
    id: "alerts",
    label: "Alerts",
    title: "Price alerts",
    description: "Checks saved price rules and delayed quotes using the original market calendar.",
    kind: "reference",
    status: "NYSE calendar · not NSE adapted",
    script: "day-trader-skill/trader-alerts/alerts.py",
    commands: ["python day-trader-skill\\trader-alerts\\alerts.py --help"],
  },
  {
    id: "market",
    label: "Market data",
    title: "NSE market data",
    description: "Shared standard-library module for the NSE universe, IST sessions, holidays, Yahoo history, and indicators.",
    kind: "reference",
    status: "NSE data library",
    script: "day-trader-skill/trader_market.py",
    commands: [
      "python day-trader-skill\\trader-scanner\\scan.py universe",
      "python day-trader-skill\\trader-scanner\\scan.py refresh-calendar",
    ],
  },
  {
    id: "timemachine",
    label: "Time Machine",
    title: "Time Machine",
    description: "Replay a planned NSE day trade against recent 5-minute sessions.",
    kind: "timemachine",
  },
];

const COLUMNS: { key: Column; label: string }[] = [
  { key: "symbol", label: "Symbol" },
  { key: "price", label: "Latest price" },
  { key: "change", label: "Daily change" },
  { key: "trend", label: "Trend" },
  { key: "setup", label: "Setup" },
  { key: "score", label: "Score" },
  { key: "volume", label: "Rel. volume" },
];

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isScanData(value: unknown): value is ScanData {
  return isRecord(value) && Array.isArray(value.hits) && value.hits.every(isRecord);
}

function asNumber(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value;
}

function asText(value: unknown): string {
  if (typeof value === "string" || typeof value === "number") return String(value);
  return "";
}

async function readApiResponse(response: Response): Promise<unknown> {
  const text = await response.text();
  try {
    return text ? JSON.parse(text) : {};
  } catch {
    if (!response.ok) throw new Error(text || `Request failed with HTTP ${response.status}.`);
    throw new Error("The API returned an invalid response.");
  }
}

function setupText(row: JsonRecord): string {
  const setups = row.setups;
  if (Array.isArray(setups)) {
    return setups.map(asText).filter(Boolean).join(", ");
  }
  return asText(row.setup) || asText(row.timeframe) || "—";
}

function columnValue(row: JsonRecord, key: Column): string | number | null {
  switch (key) {
    case "symbol":
      return asText(row.symbol);
    case "price":
      return asNumber(row.latest_price) ?? asNumber(row.close);
    case "change":
      return asNumber(row.daily_change_pct);
    case "trend": {
      const trend = [
        row.weekly_trend ? `W: ${asText(row.weekly_trend)}` : "",
        row.daily_trend ? `D: ${asText(row.daily_trend)}` : "",
      ].filter(Boolean);
      return trend.join(" · ") || asText(row.signal_bias) || asText(row.trend) || "—";
    }
    case "setup":
      return setupText(row);
    case "score":
      return asNumber(row.score);
    case "volume":
      return asNumber(row.relative_volume);
  }
}

function formatTimestamp(value: unknown): string {
  if (typeof value !== "string" || !value) return "Unavailable";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) + " IST";
}

function formatCell(value: string | number | null, key: Column): string {
  if (value === null || value === "") return "—";
  if (key === "price" && typeof value === "number") {
    return `₹${new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 }).format(value)}`;
  }
  if (key === "change" && typeof value === "number") {
    return `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
  }
  if (key === "volume" && typeof value === "number") return `${value.toFixed(2)}x`;
  if (key === "setup" && typeof value === "string") return value.replace(/_/g, " ");
  return String(value);
}

function columnLabel(key: Column, scanner: ScannerId): string {
  if ((scanner === "dayshorts" || scanner === "daylongs") && key === "trend") return "Signal bias";
  return COLUMNS.find((column) => column.key === key)?.label ?? key;
}

function commandFor(view: View): string {
  if (view.id === "scanner") return "python day-trader-skill\\trader-scanner\\scan.py daily";
  if (view.id === "daylongs") return "python day-trader-skill\\trader-scanner\\LongStocks.py day";
  if (view.id === "swinglongs") return "python day-trader-skill\\trader-scanner\\LongStocks.py swing";
  if (view.id === "dayshorts") return "python day-trader-skill\\trader-scanner\\shorts.py day";
  if (view.id === "swingshorts") return "python day-trader-skill\\trader-scanner\\shorts.py swing";
  return "";
}

function App() {
  const [activeId, setActiveId] = useState<ViewId>("scanner");
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [data, setData] = useState<ScanData | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState("");
  const [sortKey, setSortKey] = useState<Column>("score");
  const [sortDirection, setSortDirection] = useState(-1);
  const view = VIEWS.find((item) => item.id === activeId) ?? VIEWS[0];

  useEffect(() => {
    if (view.kind !== "scanner" || !view.endpoint) {
      setData(null);
      setError("");
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    setData(null);
    setError("");
    setLoading(true);

    async function fetchResults() {
      try {
        const response = await fetch(`/api/scans/${view.endpoint}`, {
          cache: "no-store",
          signal: controller.signal,
        });
        const body = await readApiResponse(response);
        if (!response.ok) {
          const detail = isRecord(body) ? asText(body.detail) : "";
          throw new Error(detail || `Request failed with HTTP ${response.status}.`);
        }
        if (!isScanData(body)) throw new Error("The API returned an invalid scan result.");
        if (
          (view.id === "dayshorts" || view.id === "swingshorts") &&
          body.universe_name !== "NSE F&O stock underlyings"
        ) {
          throw new Error("These results are not from the current NSE F&O universe; rerun the short scanner.");
        }
        setData(body);
      } catch (reason) {
        if (!controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : "Could not fetch saved scan results.");
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }

    void fetchResults();
    return () => controller.abort();
  }, [view, refreshVersion]);

  const rows = useMemo(() => {
    if (!data) return [];
    const query = search.trim().toLowerCase();
    const matches = data.hits.filter((row) => {
      if (!query) return true;
      return [
        asText(row.symbol),
        asText(row.company_name),
        ...COLUMNS.map(({ key }) => String(columnValue(row, key) ?? "")),
      ].join(" ").toLowerCase().includes(query);
    });
    matches.sort((left, right) => {
      const a = columnValue(left, sortKey);
      const b = columnValue(right, sortKey);
      if (a === null || a === "") return b === null || b === "" ? 0 : 1;
      if (b === null || b === "") return -1;
      const comparison = typeof a === "number" && typeof b === "number"
        ? a - b
        : String(a).localeCompare(String(b), undefined, { sensitivity: "base" });
      return comparison * sortDirection;
    });
    return matches;
  }, [data, search, sortKey, sortDirection]);

  function selectView(nextView: View) {
    setSearch("");
    if (nextView.id === activeId && nextView.kind === "scanner") {
      setRefreshVersion((version) => version + 1);
    } else {
      setActiveId(nextView.id);
    }
  }

  function sortBy(key: Column) {
    if (sortKey === key) setSortDirection((direction) => direction * -1);
    else {
      setSortKey(key);
      setSortDirection(key === "score" || key === "price" || key === "change" || key === "volume" ? -1 : 1);
    }
  }

  return (
    <div className="dashboard-shell">
      <aside className="sidebar">
        <button className="workspace-switcher" type="button" onClick={() => selectView(VIEWS[0])}>
          <span className="workspace-mark" aria-hidden="true">S</span>
          <span className="workspace-name"><small>Project</small><strong>StockMonitor</strong></span>
          <span className="workspace-chevron" aria-hidden="true">⌄</span>
        </button>
        <nav className="side-nav" aria-label="Trading tools">
          <section className="nav-group">
            <h2 className="nav-group-title">Market scanners</h2>
            {VIEWS.filter((item) => item.kind === "scanner").map((item) => (
              <button
                className="side-link"
                type="button"
                key={item.id}
                aria-current={item.id === activeId ? "page" : undefined}
                onClick={() => selectView(item)}
              >
                <span className="side-link-icon" aria-hidden="true">{item.id.includes("short") ? "↘" : item.id.includes("long") ? "↗" : "▦"}</span>
                {item.label}
              </button>
            ))}
          </section>
          <section className="nav-group">
            <h2 className="nav-group-title">Research tools</h2>
            {VIEWS.filter((item) => item.kind !== "scanner").map((item) => (
              <button
                className="side-link"
                type="button"
                key={item.id}
                aria-current={item.id === activeId ? "page" : undefined}
                onClick={() => selectView(item)}
              >
                <span className="side-link-icon" aria-hidden="true">{item.id === "market" ? "◎" : item.id === "news" ? "◷" : "⌁"}</span>
                {item.label}
              </button>
            ))}
          </section>
        </nav>
        <div className="sidebar-foot">NSE research workspace<br /><span>Yahoo data may be delayed</span></div>
      </aside>

      <div className="content-shell">
        <header className="content-topbar">
          <div className="breadcrumbs"><span>StockMonitor</span><span aria-hidden="true">/</span><strong>{view.label}</strong></div>
          <span className="market-chip"><span className="market-dot" /> NSE · INR · Asia/Kolkata</span>
        </header>

      <main className="content-main">
        <section className="hero">
          <div>
            <div className="eyebrow">{view.kind === "scanner" ? "NSE research results" : view.kind === "timemachine" ? "Trade replay" : "Tool reference"}</div>
            <h1>{view.title}</h1>
            <p className="subtitle">{view.description}</p>
          </div>
          {view.kind === "scanner" && (
            <button
              className="button"
              type="button"
              disabled={loading}
              onClick={() => setRefreshVersion((version) => version + 1)}
            >
              <span aria-hidden="true">↻</span>
              <span>{loading ? "Fetching saved results…" : "Fetch latest results"}</span>
            </button>
          )}
        </section>

        {view.kind === "scanner" ? (
          <ScannerPanel
            data={data}
            error={error}
            loading={loading}
            rows={rows}
            search={search}
            setSearch={setSearch}
            sortBy={sortBy}
            sortDirection={sortDirection}
            sortKey={sortKey}
            scanner={view.id as ScannerId}
            command={commandFor(view)}
          />
        ) : view.kind === "timemachine" ? (
          <TimeMachinePanel />
        ) : (
          <ReferencePanel view={view} />
        )}
      </main>

      <footer className="footer">
        <span><strong>Research only, not financial advice.</strong> Results are not recommendations or guarantees. Developed for learning purposes only. Dhaval Chavda</span>
        <span>Yahoo Finance data may be delayed or incomplete.</span>
      </footer>
      </div>
    </div>
  );
}

function ScannerPanel(props: {
  data: ScanData | null;
  error: string;
  loading: boolean;
  rows: JsonRecord[];
  search: string;
  setSearch: (value: string) => void;
  sortBy: (key: Column) => void;
  sortDirection: number;
  sortKey: Column;
  scanner: ScannerId;
  command: string;
}) {
  const { data, error, loading, rows, search, setSearch, sortBy, sortDirection, sortKey, scanner, command } = props;
  const hits = data?.hits.length ?? 0;
  const scanned = data?.scanned;
  const universe = data?.universe;
  const isIntraday = scanner === "daylongs" || scanner === "dayshorts";
  const isSwing = scanner === "scanner" || scanner === "swinglongs" || scanner === "swingshorts";
  const marketStatus = asText(data?.market_status);
  const signalSessionDate = asText(data?.signal_session_date);
  const beforeMarket = isIntraday && marketStatus === "Before NSE session";
  const freshness = isRecord(data?.freshness) ? data.freshness : null;
  const freshnessStatus = asText(freshness?.status);
  const freshnessTone = freshnessStatus === "fresh" ? "fresh" : "stale";
  const freshnessValue = freshnessStatus === "fresh"
    ? "FRESH"
    : freshness ? "STALE" : "NOT VERIFIED";
  const freshnessDetail = freshness
    ? scanner === "scanner"
      ? `Expected ${asText(freshness.expected_date) || "unknown"}; latest complete close ${asText(freshness.actual_date) || "unavailable"}; ${asText(freshness.stale_hit_count) || "0"} stale setup(s) excluded.`
      : `Expected ${asText(freshness.expected_date) || "unknown"}; actual ${asText(freshness.actual_date) || "no complete coverage"}; ${asText(freshness.stale_ticker_count) || "0"} ticker(s) stale or unavailable.`
    : "Saved scan has no per-ticker freshness check.";
  const scanCount = scanned === undefined
    ? "—"
    : `${String(scanned)}${universe === undefined ? "" : ` / ${String(universe)}`}`;

  return (
    <>
      <div className="notice ready fetch-note">
        {isIntraday && signalSessionDate
          ? `${beforeMarket ? "Before NSE open. " : ""}Results use completed intraday candles from ${signalSessionDate} IST; open candles are excluded. The button only fetches saved results; it does not run the scanner.`
          : "The button fetches the latest saved results; it does not run the scanner."}
        <code className="scan-command">{command}</code>
      </div>
      <section className="stats" aria-label="Scan summary">
        <Stat label="Matching stocks" value={String(hits)} />
        <Stat label="Scanned" value={scanCount} />
        <Stat
          label={isIntraday ? "Market status" : "Data as of"}
          value={isIntraday ? marketStatus || "Unavailable" : formatTimestamp(data?.as_of)}
        />
        {isSwing && (
          <Stat
            label="Daily data freshness"
            value={freshnessValue}
            sub={freshnessDetail}
            tone={freshnessTone}
            className="freshness-stat"
          />
        )}
        <Stat
          label="Last scan saved"
          value={data ? formatTimestamp(data.created_at) : loading ? "Fetching…" : "—"}
          sub={asText(data?.source)}
        />
      </section>
      <section className="panel" aria-label="Scanner results">
        <div className="toolbar">
          <label className="search-wrap">
            <span className="search-icon" aria-hidden="true">⌕</span>
            <input
              className="search"
              type="search"
              placeholder="Search symbol, company or setup…"
              autoComplete="off"
              value={search}
              onChange={(event) => setSearch(event.currentTarget.value)}
            />
          </label>
          <span className="result-count" aria-live="polite">
            {loading ? "Fetching saved results…" : `Showing ${rows.length} of ${hits} matches`}
          </span>
        </div>
        {error && <div className="error" role="alert">{error}</div>}
        <div className="table-wrap">
          <table className="scan-table">
            <thead>
              <tr>
                {COLUMNS.map(({ key }) => {
                  const active = sortKey === key;
                  return (
                    <th key={key} aria-sort={active ? (sortDirection > 0 ? "ascending" : "descending") : "none"}>
                      <button className="sort-button" type="button" onClick={() => sortBy(key)}>
                        {columnLabel(key, scanner)} <span className="sort-indicator">{active ? (sortDirection > 0 ? "▲" : "▼") : ""}</span>
                      </button>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {rows.length ? rows.map((row, index) => (
                <tr key={`${asText(row.symbol)}-${index}`}>
                  {COLUMNS.map(({ key }) => (
                    <td
                      key={key}
                      className={cellClass(row, key)}
                      title={key === "change" && row.daily_change_source === "quote"
                        ? `Yahoo quote at ${asText(row.latest_at)}`
                        : key === "change" && row.daily_change_source === "completed_candle"
                          ? `Completed-candle change through ${asText(row.close_date)}`
                          : undefined}
                    >
                      {formatCell(columnValue(row, key), key)}
                    </td>
                  ))}
                </tr>
              )) : (
                <tr>
                  <td className="empty" colSpan={COLUMNS.length}>
                    {loading ? "Fetching results…" : data ? "No matches for this search." : "No results loaded."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
      {data?.note && <p className="module-caption">{asText(data.note)}</p>}
    </>
  );
}

function cellClass(row: JsonRecord, key: Column): string {
  if (key === "change") {
    const change = asNumber(row.daily_change_pct);
    return change === null ? "neutral number" : change > 0 ? "positive number" : change < 0 ? "negative number" : "neutral number";
  }
  if (key === "price" || key === "score" || key === "volume") return "number";
  return key === "symbol" ? "symbol" : "";
}

function Stat(props: { label: string; value: string; sub?: string; tone?: "fresh" | "stale"; className?: string }) {
  return (
    <div className={`stat ${props.tone ? `stat-${props.tone}` : ""} ${props.className || ""}`}>
      <span className="stat-label">{props.label}</span>
      <span className="stat-value">{props.value}</span>
      {props.sub && <span className="stat-sub">{props.sub}</span>}
    </div>
  );
}

function TimeMachinePanel() {
  const [candidates, setCandidates] = useState<ScanData | null>(null);
  const [selectedSymbol, setSelectedSymbol] = useState("");
  const [date, setDate] = useState("");
  const [entry, setEntry] = useState("");
  const [entryTime, setEntryTime] = useState("");
  const [entryBar, setEntryBar] = useState<JsonRecord | null>(null);
  const [stop, setStop] = useState("");
  const [target, setTarget] = useState("");
  const [result, setResult] = useState<JsonRecord | null>(null);
  const [loadError, setLoadError] = useState("");
  const [runError, setRunError] = useState("");
  const [entryPriceError, setEntryPriceError] = useState("");
  const [loadingCandidates, setLoadingCandidates] = useState(true);
  const [loadingEntryPrice, setLoadingEntryPrice] = useState(false);
  const [running, setRunning] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    async function fetchCandidates() {
      try {
        const response = await fetch("/api/scans/daylongs", { cache: "no-store", signal: controller.signal });
        const body = await readApiResponse(response);
        if (!response.ok) {
          const detail = isRecord(body) ? asText(body.detail) : "";
          throw new Error(detail || `Request failed with HTTP ${response.status}.`);
        }
        if (!isScanData(body)) throw new Error("The DayLongs API returned invalid results.");
        setCandidates(body);
        setDate(asText(body.signal_session_date));
        const firstHit = body.hits[0];
        if (firstHit) {
          setSelectedSymbol(asText(firstHit.symbol));
        }
      } catch (reason) {
        if (!controller.signal.aborted) setLoadError(reason instanceof Error ? reason.message : "Could not load DayLongs candidates.");
      } finally {
        if (!controller.signal.aborted) setLoadingCandidates(false);
      }
    }
    void fetchCandidates();
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!selectedSymbol || !date || !entryTime) {
      setLoadingEntryPrice(false);
      setEntryPriceError("");
      setEntryBar(null);
      setEntry("");
      return;
    }
    const controller = new AbortController();
    setLoadingEntryPrice(true);
    setEntryPriceError("");
    setEntryBar(null);
    setEntry("");
    setStop("");
    setTarget("");
    setResult(null);
    const timer = window.setTimeout(async () => {
      try {
        const response = await fetch("/api/timemachine/entry-price", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({ symbol: selectedSymbol, date, entry_time: entryTime }),
        });
        const body = await readApiResponse(response);
        if (!response.ok) {
          const detail = isRecord(body) ? asText(body.detail) : "";
          throw new Error(detail || `Request failed with HTTP ${response.status}.`);
        }
        if (!isRecord(body) || asNumber(body.close) === null) {
          throw new Error("The API returned no historical candle price.");
        }
        setEntryBar(body);
        setEntry(String(body.close));
      } catch (reason) {
        if (!controller.signal.aborted) {
          setEntryPriceError(reason instanceof Error ? reason.message : "Could not load the historical entry candle.");
        }
      } finally {
        if (!controller.signal.aborted) setLoadingEntryPrice(false);
      }
    }, 350);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [selectedSymbol, date, entryTime]);

  const selected = candidates?.hits.find((hit) => asText(hit.symbol) === selectedSymbol);
  const history = result && isRecord(result.history) ? result.history : null;
  const mc = result && isRecord(result.mc) ? result.mc : null;
  const trades = Array.isArray(history?.trades) ? history.trades.filter(isRecord) : [];

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setRunning(true);
    setRunError("");
    setResult(null);
    try {
      const response = await fetch("/api/timemachine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol: selectedSymbol,
          date,
          entry: Number(entry),
          entry_time: entryTime,
          stop: Number(stop),
          target: Number(target),
        }),
      });
      const body = await readApiResponse(response);
      if (!response.ok) {
        const detail = isRecord(body) ? asText(body.detail) : "";
        throw new Error(detail || `Replay failed with HTTP ${response.status}.`);
      }
      if (!isRecord(body) || !isRecord(body.mc) || !isRecord(body.plan)) {
        throw new Error("The Time Machine API returned an invalid result.");
      }
      setResult(body);
    } catch (reason) {
      setRunError(reason instanceof Error ? reason.message : "Could not run the replay.");
    } finally {
      setRunning(false);
    }
  }

  function chooseSymbol(symbol: string) {
    setSelectedSymbol(symbol);
    setEntry("");
    setEntryBar(null);
    setResult(null);
  }

  return (
    <>
      <div className="notice ready fetch-note">
        The latest saved DayLongs price is shown separately. Select a session date and entry-bar close time to load that historical candle; its close prefills the replay entry. Changing the symbol, date, or time clears stop and target so you can set levels for the selected historical entry.
      </div>
      <div className="module-grid timemachine-grid">
        <section className="card">
          <div className="section-title">Replay a trade</div>
          {loadingCandidates ? <p>Loading DayLongs candidates…</p> : loadError ? <div className="error" role="alert">{loadError}</div> : (
            <form className="timemachine-form" onSubmit={submit}>
              <label>DayLongs symbol
                <select value={selectedSymbol} onChange={(event) => chooseSymbol(event.currentTarget.value)} required>
                  {candidates?.hits.map((hit, index) => {
                    const symbol = asText(hit.symbol);
                    return <option value={symbol} key={`${symbol}-${index}`}>{symbol} · {asText(hit.company_name)}</option>;
                  })}
                </select>
              </label>
              <label>Session date
                <input type="date" value={date} onChange={(event) => setDate(event.currentTarget.value)} required />
              </label>
              <label>Historical entry price (₹)
                <input
                  type="number"
                  min={asNumber(entryBar?.low) ?? undefined}
                  max={asNumber(entryBar?.high) ?? undefined}
                  step="0.01"
                  value={entry}
                  readOnly
                  disabled={!entryBar || loadingEntryPrice}
                  required
                />
              </label>
              <label>Entry bar close (IST)
                <input type="time" min="09:20" max="15:25" step="300" value={entryTime} onChange={(event) => setEntryTime(event.currentTarget.value)} required />
              </label>
              <label>Stop (₹)
                <input type="number" min="0.01" step="0.01" value={stop} onChange={(event) => setStop(event.currentTarget.value)} required />
              </label>
              <label>Target (₹)
                <input type="number" min="0.01" step="0.01" value={target} onChange={(event) => setTarget(event.currentTarget.value)} required />
              </label>
              {selected && <p className="timemachine-candidate">Latest saved DayLongs scan close: {formatCell(asNumber(selected.latest_price), "price")} at {asText(selected.bar_closed_at)} IST ({asText(candidates?.signal_session_date)}). Setups: {setupText(selected)}.</p>}
              {loadingEntryPrice && <p className="timemachine-candidate">Loading the selected historical candle…</p>}
              {entryPriceError && <p className="timemachine-candidate error" role="alert">{entryPriceError}</p>}
              {entryBar && <p className="timemachine-candidate">Historical candle {asText(entryBar.bar_start)}–{entryTime} IST: O {formatCell(asNumber(entryBar.open), "price")}, H {formatCell(asNumber(entryBar.high), "price")}, L {formatCell(asNumber(entryBar.low), "price")}, C {formatCell(asNumber(entryBar.close), "price")}.</p>}
              <button className="button timemachine-submit" type="submit" disabled={running || loadingEntryPrice || !selectedSymbol || !entryBar}>
                {running ? "Replaying 10,000 sessions…" : "Run Time Machine"}
              </button>
            </form>
          )}
        </section>
        <section className="card">
          <div className="section-title">About this replay</div>
          <p>Each run uses the selected entry, stop, target, and time with the same 15-minute opening-range rule used by the engine’s historical replay.</p>
          <p>Results use 10,000 simulated paths by default and the stock’s recent full sessions for context. Yahoo data can lag; this is a simulation, not a prediction.</p>
          {runError && <div className="error timemachine-error" role="alert">{runError}</div>}
        </section>
      </div>
      {result && mc && (
        <>
          <section className="stats" aria-label="Time Machine summary">
            <Stat label="Target first" value={`${((asNumber(mc.p_target) ?? 0) * 100).toFixed(1)}%`} />
            <Stat label="Stop first" value={`${((asNumber(mc.p_stop) ?? 0) * 100).toFixed(1)}%`} />
            <Stat label="Neither by close" value={`${((asNumber(mc.p_neither) ?? 0) * 100).toFixed(1)}%`} />
            <Stat label="Green at close" value={`${((asNumber(mc.p_green) ?? 0) * 100).toFixed(1)}%`} />
          </section>
          <section className="module-grid timemachine-grid">
            <div className="card">
              <div className="section-title">Replay outcomes</div>
              <p>Price at close: median ₹{asText(mc.median_close)}, 90% between ₹{asText(mc.p5_close)} and ₹{asText(mc.p95_close)}.</p>
              <p>Average R: {asText(mc.avg_R)} · {asText(mc.replays)} replays · seed {asText(mc.seed)}.</p>
              <p className="timemachine-verdict">{asText(result.verdict)}</p>
              {Array.isArray(result.verdict_notes) && result.verdict_notes.map((note, index) => <p key={index}>{asText(note)}</p>)}
              {Array.isArray(result.warnings) && result.warnings.map((warning, index) => <p key={`warning-${index}`}>Data note: {asText(warning)}</p>)}
            </div>
            <div className="card">
              <div className="section-title">Real session history</div>
              {asText(history?.note)
                ? <p>{asText(history?.note)}</p>
                : <p>{asText(history?.triggered)} triggered trades across {asText(history?.sessions)} sessions; {asText(history?.target)} targets, {asText(history?.stop)} stops, {asText(history?.close)} closed. Average R {asText(history?.avg_R)}.</p>}
              <p>{asText(result.note)}</p>
            </div>
          </section>
          {trades.length > 0 && (
            <section className="panel timemachine-history">
              <div className="section-title">Historical trades</div>
              <div className="table-wrap"><table className="scan-table">
                <thead><tr><th>Date</th><th>Entry time</th><th>Entry</th><th>Stop</th><th>Target</th><th>Outcome</th><th>R</th></tr></thead>
                <tbody>{trades.map((trade, index) => <tr key={`${asText(trade.date)}-${index}`}>
                  <td>{asText(trade.date)}</td><td>{asText(trade.time)}</td><td>{formatCell(asNumber(trade.entry), "price")}</td>
                  <td>{formatCell(asNumber(trade.stop), "price")}</td><td>{formatCell(asNumber(trade.target), "price")}</td>
                  <td>{asText(trade.outcome)}</td><td>{asText(trade.R)}</td>
                </tr>)}</tbody>
              </table></div>
            </section>
          )}
        </>
      )}
    </>
  );
}

function ReferencePanel({ view }: { view: View }) {
  return (
    <div className="module-grid">
      <section className="card">
        <div className="section-title">About this tool</div>
        <p>{view.description}</p>
        {view.status && <p><span className={`status ${view.status.includes("not") || view.status.includes("Legacy") ? "legacy" : "ready"}`}>{view.status}</span></p>}
      </section>
      <section className="card">
        <div className="section-title">Source and commands</div>
        {view.script && <p className="module-caption">{view.script}</p>}
        <div className="command-list">
          {(view.commands ?? []).map((command) => <code className="command" key={command}>{command}</code>)}
        </div>
        <p className="module-caption">Reference only; this tool is not connected to the live scanner API.</p>
      </section>
    </div>
  );
}

export default App;
