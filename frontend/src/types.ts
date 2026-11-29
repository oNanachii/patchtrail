/** Shapes from patchtrail/api.py (public_run, list_tasks, health). Optional fields are newer or conditional. */

export type RunState =
  | "queued"
  | "diagnosing"
  | "awaiting_approval"
  | "verifying"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "interrupted";

export interface DemoUsage {
  calls: number;
  confirmed_calls: number;
  unknown_calls: number;
  pending_calls?: number;
  total_tokens: number;
  estimated_yuan: number;
}

export interface DemoStats {
  real_runs: number | null;
  passed_runs: number | null;
  pass_rate: number | null;
  usage: DemoUsage | null;
}

export interface Health {
  status: string;
  version: string;
  model_configured: boolean;
  model: string;
  operator_configured: boolean;
  container_available: boolean;
  pytest_configured?: boolean;
  byok_available?: boolean;
  session_ttl_seconds?: number;
  run_limits?: Record<string,number>;
  member_limits?: {active_runs:number; total_runs:number; snapshots:number};
  public_demo: boolean;
  demo_mode?: string;
  curated_demo?: {available: boolean; reason: string | null};
  scope?: string;
  runtime_code_hash?: string;
  /** Only scripts/design_harness.py sets this. */
  design_harness?: string;
}

export interface Task {
  id: string;
  title: string;
  description: string;
  editable_files: string[];
  check_id: string;
  tags: string[];
  source_hash: string;
  private?: boolean;
  project_id?: string;
  snapshot_id?: string;
  check_profile?: string;
  test_paths?: string[];
}

export interface Proposal {
  digest: string;
  path?: string;
  diff: string;
  old_sha256?: string;
  new_sha256?: string;
  base_workspace_hash: string;
  source_hash: string;
  task_id?: string;
  explanation?: string;
  schema_version?: number;
  files?: { path: string; old_sha256: string; new_sha256: string; diff?: string }[];
}

export interface CheckResultData {
  exit_code: number | null;
  output: string;
  duration_ms: number;
  timed_out: boolean;
  truncated: boolean;
  runner: string;
  passed?: boolean;
  tests_run?: number;
  complete?: boolean;
  framework?: string;
  test_outcomes?: { name: string; state: string }[];
}

export interface Run {
  id: string;
  task_id: string;
  mode: "demo" | "live";
  state: RunState;
  version: number;
  limits: Record<string, number>;
  checkpoint: {
    calls?: number;
    steps?: number;
    usage?: Record<string, number>;
    elapsed_ms?: number;
    last_tool?: string;
    unconfirmed_model_request?: boolean;
  };
  proposal: Proposal | null;
  result: (CheckResultData | { error: string }) | null;
  stop_reason: string | null;
  created_at: string;
  updated_at: string;
  public_demo_kind?: "curated" | "curated_fallback";
  public_demo_usage?: DemoUsage | null;
  can_control?: boolean;
  fallback_reason?: string;
  scripted_alternative?: {task_id: string; mode: "demo"};
  provider_label?: string;
  configured_model?: string | null;
  observed_models?: string[];
  private?: boolean;
}

export interface RunEvent {
  id: number;
  run_id?: string;
  kind: string;
  payload: any;
  call_id: string | null;
  created_at: string;
}

export type TokenStatus = "none" | "unverified" | "accepted" | "rejected";

export interface SessionInfo {
  role: "member" | "operator";
  member_id?: string;
  expires_at?: number;
  model: string;
}

export interface Preflight {
  preflight_id: string; task_id: string; source_hash: string; check_profile: string;
  status: "ready" | "already_passed" | "environment_missing" | "timed_out" | "unconfirmed";
  eligible: boolean; check: Partial<CheckResultData> & {error?: string}; expires_at: number;
}
