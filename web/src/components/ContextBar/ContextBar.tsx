import { useState, useRef, useEffect } from "react";
import type { ContextBarFields, EffortLevel } from "../../hooks/useSettings";
import { authFetch } from "../../hooks/useAuth";
import styles from "./ContextBar.module.scss";

export interface ContextUsage {
  model: string;
  model_name?: string;
  input_tokens: number;
  output_tokens: number;
  cache_creation_input_tokens: number;
  cache_read_input_tokens: number;
  context_window: number;
  used_tokens: number;
  percentage: number;
  cost_usd?: number | null;
  cost_duration_ms?: number | null;
  cwd?: string;
  rate_limit_5h?: number | null;
  rate_limit_5h_resets_at?: string | null;
  rate_limit_7d?: number | null;
  rate_limit_7d_resets_at?: string | null;
  /** The session's effort level, when Claude Code reports it. */
  effort?: string | null;
  /** "bridge": straight from Claude Code, not estimated. */
  source?: string;
}

interface ContextBarProps {
  usage: ContextUsage | null;
  /** The session whose models the switcher lists. */
  sessionId?: string | null;
  alwaysShow?: boolean;
  onChangeModel?: (model: string) => void;
  effortLevel?: EffortLevel;
  onChangeEffort?: (level: EffortLevel) => void;
  fields: ContextBarFields;
}

interface AvailableModel {
  id: string;
  display_name: string;
}

// Shown until the session's own list arrives.  Claude Code's aliases always
// resolve to the current model of each family, so they never go stale.
const FALLBACK_MODELS: AvailableModel[] = [
  { id: "default", display_name: "Default" },
  { id: "opus", display_name: "Opus" },
  { id: "sonnet", display_name: "Sonnet" },
  { id: "haiku", display_name: "Haiku" },
];

// Per-session cache: a session's bridge reports the models its Claude Code
// offers (GET /api/models?session_id=…).
const _modelsCache = new Map<string, AvailableModel[]>();

async function fetchAvailableModels(sessionId: string | null | undefined): Promise<AvailableModel[]> {
  const key = sessionId ?? "";
  const cached = _modelsCache.get(key);
  if (cached) return cached;
  try {
    const resp = await authFetch(`/api/models${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const models: AvailableModel[] = Array.isArray(data.models) ? data.models : [];
    if (models.length === 0) return FALLBACK_MODELS;
    _modelsCache.set(key, models);
    return models;
  } catch {
    return FALLBACK_MODELS;
  }
}

/** Whether a dropdown entry (an alias like "opus[1m]" or a full id) is the running model. */
function isCurrentModel(entryId: string, modelId: string): boolean {
  if (!modelId) return false;
  if (entryId === modelId) return true;
  const family = entryId.split("[")[0];
  if (!["opus", "sonnet", "haiku", "fable"].includes(family)) return false;
  const oneM = entryId.includes("[1m]");
  return modelId.includes(`-${family}-`) && oneM === modelId.includes("[1m]");
}

function formatResetTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : d.toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
}

function formatTokenCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(0)}k`;
  return String(n);
}

function formatCost(usd: number): string {
  return `$${usd.toFixed(2)}`;
}

function formatDuration(ms: number): string {
  const totalSec = Math.floor(ms / 1000);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  if (hours > 0) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

function barColor(pct: number): string {
  if (pct < 50) return "var(--color-status-green)";
  if (pct < 80) return "var(--color-status-yellow)";
  return "var(--color-status-red)";
}

/** Short model display name — strip common prefixes. */
function modelLabel(model: string): string {
  return model.replace("claude-", "").replace(/-/g, " ");
}

/** Shorten a path to just the last directory name. */
function shortCwd(cwd: string): string {
  return cwd.split("/").filter(Boolean).pop() || cwd;
}

/** Model switcher widget with dropdown. */
function ModelSwitcher({
  usage,
  sessionId,
  onChangeModel,
}: {
  usage: ContextUsage | null;
  sessionId?: string | null;
  onChangeModel?: (model: string) => void;
}) {
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [models, setModels] = useState<AvailableModel[]>(_modelsCache.get(sessionId ?? "") ?? FALLBACK_MODELS);
  const dropdownRef = useRef<HTMLDivElement>(null);

  // Refetch when the dropdown opens too: a new Claude Code may offer new models.
  useEffect(() => {
    let cancelled = false;
    if (dropdownOpen) _modelsCache.delete(sessionId ?? "");
    fetchAvailableModels(sessionId).then((list) => {
      if (!cancelled) setModels(list);
    });
    return () => {
      cancelled = true;
    };
  }, [sessionId, dropdownOpen]);

  useEffect(() => {
    if (!dropdownOpen) return;
    const handleClick = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setDropdownOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, [dropdownOpen]);

  const currentModel = usage?.model || "";

  const handleModelSelect = async (model: string) => {
    setDropdownOpen(false);
    if (!onChangeModel || isCurrentModel(model, currentModel)) return;
    setSwitching(true);
    await onChangeModel(model);
    setSwitching(false);
  };

  return (
    <div className={styles.ModelContainer} ref={dropdownRef}>
      <button
        className={styles.ModelButton}
        onClick={() => onChangeModel && setDropdownOpen((o) => !o)}
        disabled={!onChangeModel || switching}
        title={onChangeModel ? "Switch model" : undefined}
      >
        <span className={styles.Model}>
          {switching ? "Switching..." : usage ? usage.model_name || modelLabel(usage.model) : "--"}
        </span>
        {onChangeModel && (
          <svg className={styles.ChevronIcon} viewBox="0 0 12 12" fill="currentColor">
            <path d="M2.5 4.5L6 8L9.5 4.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" fill="none" />
          </svg>
        )}
      </button>
      {dropdownOpen && (
        <div className={styles.Dropdown}>
          {models.map((m) => (
            <button
              key={m.id}
              className={`${styles.DropdownItem} ${isCurrentModel(m.id, currentModel) ? styles.DropdownItemActive : ""}`}
              onClick={() => handleModelSelect(m.id)}
            >
              {m.display_name}
              {isCurrentModel(m.id, currentModel) && (
                <svg className={styles.CheckIcon} viewBox="0 0 12 12" fill="currentColor">
                  <path d="M2 6L5 9L10 3" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" fill="none" />
                </svg>
              )}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// Claude Code's effort levels.  A model without one of them runs at the
// nearest it supports (Claude Code downgrades silently), so none is gated here.
const EFFORT_OPTIONS: { id: EffortLevel; label: string }[] = [
  { id: "low", label: "Low" },
  { id: "medium", label: "Medium" },
  { id: "high", label: "High" },
  { id: "xhigh", label: "XHigh" },
  { id: "max", label: "Max" },
];

/** Effort-level switcher widget with dropdown. */
function EffortSelector({
  effortLevel,
  onChangeEffort,
}: {
  effortLevel: EffortLevel;
  onChangeEffort?: (level: EffortLevel) => void;
}) {
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [switching, setSwitching] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!dropdownOpen) return;
    const handleClick = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setDropdownOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, [dropdownOpen]);

  const handleSelect = async (level: EffortLevel) => {
    setDropdownOpen(false);
    if (!onChangeEffort || level === effortLevel) return;
    setSwitching(true);
    await onChangeEffort(level);
    setSwitching(false);
  };

  const current = EFFORT_OPTIONS.find((o) => o.id === effortLevel) ?? EFFORT_OPTIONS[1];

  return (
    <div className={styles.ModelContainer} ref={dropdownRef}>
      <button
        className={styles.ModelButton}
        onClick={() => onChangeEffort && setDropdownOpen((o) => !o)}
        disabled={!onChangeEffort || switching}
        title={onChangeEffort ? "Change effort level" : undefined}
      >
        <span className={styles.Model}>
          {switching ? "Switching..." : `Effort: ${current.label}`}
        </span>
        {onChangeEffort && (
          <svg className={styles.ChevronIcon} viewBox="0 0 12 12" fill="currentColor">
            <path d="M2.5 4.5L6 8L9.5 4.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" fill="none" />
          </svg>
        )}
      </button>
      {dropdownOpen && (
        <div className={styles.Dropdown}>
          {EFFORT_OPTIONS.map((opt) => {
            const active = opt.id === effortLevel;
            return (
              <button
                key={opt.id}
                className={`${styles.DropdownItem} ${active ? styles.DropdownItemActive : ""}`}
                onClick={() => handleSelect(opt.id)}
              >
                {opt.label}
                {active && (
                  <svg className={styles.CheckIcon} viewBox="0 0 12 12" fill="currentColor">
                    <path d="M2 6L5 9L10 3" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" fill="none" />
                  </svg>
                )}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

/** Token usage text widget. */
function TokenUsage({ usage }: { usage: ContextUsage | null }) {
  const pct = usage ? Math.min(usage.percentage, 100) : 0;
  return (
    <span className={styles.Tokens}>
      {usage
        ? `${formatTokenCount(usage.used_tokens)} / ${formatTokenCount(usage.context_window)} (${pct.toFixed(1)}%)`
        : "-- / --"}
    </span>
  );
}

/** Cost display widget. */
function CostDisplay({ usage }: { usage: ContextUsage | null }) {
  if (!usage?.cost_usd) return <span className={styles.Tokens}>--</span>;
  return <span className={styles.Tokens}>{formatCost(usage.cost_usd)}</span>;
}

/** 5-hour rate limit widget. */
function RateLimit5h({ usage }: { usage: ContextUsage | null }) {
  if (usage?.rate_limit_5h == null) return <span className={styles.Tokens}>5h: --</span>;
  const resets = formatResetTime(usage.rate_limit_5h_resets_at);
  return (
    <span className={styles.Tokens} title={resets ? `5-hour limit resets ${resets}` : undefined}>
      5h: {Math.round(usage.rate_limit_5h)}%{resets && <span className={styles.Reset}> · {resets}</span>}
    </span>
  );
}

/** 7-day rate limit widget. */
function RateLimit7d({ usage }: { usage: ContextUsage | null }) {
  if (usage?.rate_limit_7d == null) return <span className={styles.Tokens}>7d: --</span>;
  const resets = formatResetTime(usage.rate_limit_7d_resets_at);
  return (
    <span className={styles.Tokens} title={resets ? `Weekly limit resets ${resets}` : undefined}>
      7d: {Math.round(usage.rate_limit_7d)}%{resets && <span className={styles.Reset}> · {resets}</span>}
    </span>
  );
}

/** Working directory widget. */
function WorkingDir({ usage }: { usage: ContextUsage | null }) {
  if (!usage?.cwd) return <span className={styles.Tokens}>--</span>;
  return <span className={styles.Tokens} title={usage.cwd}>{shortCwd(usage.cwd)}</span>;
}

/** Session duration widget. */
function Duration({ usage }: { usage: ContextUsage | null }) {
  if (!usage?.cost_duration_ms) return <span className={styles.Tokens}>--</span>;
  return <span className={styles.Tokens}>{formatDuration(usage.cost_duration_ms)}</span>;
}

/** Map field IDs to their rendered widgets. */
function renderField(
  fieldId: string,
  usage: ContextUsage | null,
  sessionId: string | null | undefined,
  onChangeModel?: (model: string) => void,
  effortLevel: EffortLevel = "medium",
  onChangeEffort?: (level: EffortLevel) => void,
) {
  switch (fieldId) {
    case "model":
      return <ModelSwitcher key="model" usage={usage} sessionId={sessionId} onChangeModel={onChangeModel} />;
    case "effort":
      return (
        <EffortSelector
          key="effort"
          effortLevel={effortLevel}
          onChangeEffort={onChangeEffort}
        />
      );
    case "contextUsage":
      return <TokenUsage key="contextUsage" usage={usage} />;
    case "cost":
      return <CostDisplay key="cost" usage={usage} />;
    case "rateLimit5h":
      return <RateLimit5h key="rateLimit5h" usage={usage} />;
    case "rateLimit7d":
      return <RateLimit7d key="rateLimit7d" usage={usage} />;
    case "workingDir":
      return <WorkingDir key="workingDir" usage={usage} />;
    case "duration":
      return <Duration key="duration" usage={usage} />;
    default:
      return null;
  }
}

export function ContextBar({
  usage,
  sessionId,
  alwaysShow,
  onChangeModel,
  effortLevel = "medium",
  onChangeEffort,
  fields,
}: ContextBarProps) {
  if (!usage && !alwaysShow) return null;

  // Group fields by position
  const left: string[] = [];
  const center: string[] = [];
  const right: string[] = [];

  for (const [fieldId, position] of Object.entries(fields)) {
    if (fieldId === "contextBar" || position === "hidden") continue;
    if (position === "left") left.push(fieldId);
    else if (position === "center") center.push(fieldId);
    else if (position === "right") right.push(fieldId);
  }

  const pct = usage ? Math.min(usage.percentage, 100) : 0;
  const showBar = fields.contextBar !== "hidden";

  return (
    <div data-component="ContextBar" className={styles.Root}>
      <div className={styles.Labels}>
        <div className={styles.FieldGroup}>
          {left.map((id) => renderField(id, usage, sessionId, onChangeModel, effortLevel, onChangeEffort))}
        </div>
        <div className={`${styles.FieldGroup} ${styles.FieldGroupCenter}`}>
          {center.map((id) => renderField(id, usage, sessionId, onChangeModel, effortLevel, onChangeEffort))}
        </div>
        <div className={styles.FieldGroup}>
          {right.map((id) => renderField(id, usage, sessionId, onChangeModel, effortLevel, onChangeEffort))}
        </div>
      </div>
      {showBar && (
        <div className={styles.Track}>
          <div
            className={styles.Fill}
            style={{
              width: `${pct}%`,
              backgroundColor: usage ? barColor(pct) : "var(--color-surface-tertiary)",
            }}
          />
        </div>
      )}
    </div>
  );
}
