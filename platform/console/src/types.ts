import type { Limits } from "./forms";

export type Page<T> = { items: T[]; next_cursor: string | null };
export type ApprovedSample = {
  id: string;
  name: string;
  description: string;
  example_task: string;
  limits: Limits;
  agent_id: string | null;
  agent_version_id: string | null;
};
export type Agent = { id: string; name: string; version_count: number };
export type Version = {
  id: string;
  agent_id: string;
  image: string;
  entrypoint: string[];
  allowed_tools: string[];
  manifest: Record<string, unknown>;
};
export type Session = {
  id: string;
  agent_version_id: string | null;
  run_count: number;
};
export type Run = {
  id: string;
  run_id?: string;
  agent_id?: string;
  agent_name?: string;
  agent_version_id: string;
  session_id: string;
  status: string;
  cancel_requested: boolean;
  created_at: string | null;
  finished_at?: string | null;
  task_preview?: string;
  task?: string;
  limits?: Record<string, unknown>;
  cost_usd?: string | null;
  cost_status?: string;
  result?: Record<string, unknown> | null;
};
export type Overview = {
  tenant: {
    id: string;
    name: string;
    roles: string[];
    active_runs: number;
    concurrency_limit: number;
    budget_usd: string;
    reserved_usd: string;
    spent_usd: string;
    allowed_tools: string[];
  };
  counts: { agents: number; versions: number; sessions: number; runs: number };
  run_states: Record<string, number>;
  recent_runs: Run[];
};
export type Artifact = {
  id: string;
  filename: string;
  media_type: string;
  size_bytes: number;
};
