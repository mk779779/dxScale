import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useId,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import {
  ApiError,
  EXPECTED_WORKSPACE_HEADER,
  LOCAL_ADMIN,
  openLocalAdminSession,
  artifactBlob,
  boundedEvents,
  can,
  request,
  segment,
  streamEvents,
  terminalStatus,
  type ExecutionEvent,
} from "./api";
import {
  defaultLimits,
  versionLimits,
  immutableImage,
  type Limits,
} from "./forms";
import type {
  Agent,
  ApprovedSample,
  Artifact,
  Overview,
  Page,
  Run,
  Session,
  Version,
} from "./types";
type Route = { page: string; id?: string };
const pages = ["Overview", "Agents", "Runs", "Sessions", "Settings"];
const money = (value: unknown) =>
  value === null || value === undefined ? "Unknown" : `$${String(value)}`;
const date = (value: string | null | undefined) =>
  value ? new Date(value).toLocaleString() : "Unavailable";
const json = (value: unknown) => JSON.stringify(value, null, 2);
function readRoute(): Route {
  const [page = "overview", id] = location.hash.slice(1).split("/");
  let decoded: string | undefined;
  try {
    decoded = id ? decodeURIComponent(id) : undefined;
  } catch {
    decoded = undefined;
  }
  return {
    page: pages.some((x) => x.toLowerCase() === page) ? page : "overview",
    id: decoded,
  };
}
function go(page: string, id?: string) {
  location.hash = `${page}${id ? `/${encodeURIComponent(id)}` : ""}`;
}
function useData<T>(
  key: string,
  path: string,
  revision = 0,
  workspace?: string,
) {
  const scope = json([key, path, workspace]);
  const [state, setState] = useState<{
    scope: string;
    data?: T;
    error?: Error;
    loading: boolean;
  }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState((previous) => ({
      scope,
      data: previous?.scope === scope ? previous.data : undefined,
      loading: !!key,
    }));
    if (!key) return () => controller.abort();
    request<T>(key, path, {
      signal: controller.signal,
      headers: workspace
        ? { [EXPECTED_WORKSPACE_HEADER]: workspace }
        : undefined,
    })
      .then((data) => {
        if (!controller.signal.aborted)
          setState({ scope, data, loading: false });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        const inaccessible =
          error instanceof ApiError &&
          ([401, 403, 404, 405].includes(error.status) ||
            isWorkspaceMismatch(error));
        setState((previous) => ({
          scope,
          data:
            !inaccessible && previous?.scope === scope
              ? previous.data
              : undefined,
          error,
          loading: false,
        }));
      });
    return () => controller.abort();
  }, [key, path, revision, retry, scope, workspace]);
  const current = state?.scope === scope ? state : undefined;
  return {
    data: current?.data,
    error: current?.error,
    loading: current?.loading ?? !!key,
    retry: () => setRetry((x) => x + 1),
  };
}
function isWorkspaceMismatch(error: ApiError) {
  return error.status === 409 && error.code === "workspace_mismatch";
}
function needsWorkspaceCheck(error: unknown) {
  return (
    error instanceof ApiError &&
    (error.status === 401 || isWorkspaceMismatch(error))
  );
}
function Failure({ error, retry }: { error?: Error; retry?: () => void }) {
  return error ? (
    <div className="notice error" role="alert">
      <strong>
        {error instanceof ApiError && error.status === 403
          ? "Access restricted"
          : "Unable to complete request"}
      </strong>
      <p>{error.message}</p>
      {retry && <button onClick={retry}>Retry</button>}
    </div>
  ) : null;
}
function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="empty">
      <span className="empty-symbol">◇</span>
      <p>{children}</p>
    </div>
  );
}
function Loading() {
  return (
    <div className="loading" role="status">
      Loading platform data<span>···</span>
    </div>
  );
}
function Id({ value }: { value: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <span className="identifier">
      <code title={value}>{value}</code>
      <button
        className="copy"
        aria-label={`Copy ${value}`}
        onClick={() => {
          navigator.clipboard
            .writeText(value)
            .then(() => {
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            })
            .catch(() => setCopied(false));
        }}
      >
        {copied ? "✓" : "⧉"}
      </button>
    </span>
  );
}
function Status({ run }: { run: Run }) {
  return (
    <span className={`status ${run.status}`}>
      <i />
      {run.cancel_requested && !terminalStatus(run.status)
        ? "Cancellation requested"
        : run.status}
    </span>
  );
}
function Title({
  eyebrow,
  title,
  description,
  actions,
}: {
  eyebrow?: string;
  title: string;
  description?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="page-title">
      <div>
        {eyebrow && <div className="eyebrow">{eyebrow}</div>}
        <h1>{title}</h1>
        {description && <p>{description}</p>}
      </div>
      <div className="actions">{actions}</div>
    </div>
  );
}
function Link({
  page,
  id,
  children,
}: {
  page: string;
  id?: string;
  children: ReactNode;
}) {
  return (
    <a href={`#${page}${id ? `/${encodeURIComponent(id)}` : ""}`}>{children}</a>
  );
}
function RunTable({ runs }: { runs: Run[] }) {
  return !runs.length ? (
    <Empty>No runs yet. Launch a task when you’re ready.</Empty>
  ) : (
    <div className="table-scroll">
      <table>
        <thead>
          <tr>
            <th>Run / task</th>
            <th>Status</th>
            <th>Agent</th>
            <th>Created</th>
            <th>Cost</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr key={run.id}>
              <td>
                <Link page="runs" id={run.id}>
                  <span className="resource-name">
                    {run.task_preview || run.id}
                  </span>
                </Link>
                <Id value={run.id} />
              </td>
              <td>
                <Status run={run} />
              </td>
              <td>
                {run.agent_id ? (
                  <Link page="agents" id={run.agent_id}>
                    {run.agent_name || run.agent_id}
                  </Link>
                ) : (
                  <code>{run.agent_version_id}</code>
                )}
              </td>
              <td className="muted nowrap">{date(run.created_at)}</td>
              <td className="nowrap">
                {money(run.cost_usd)}
                {run.cost_status === "unknown" && (
                  <small>Reservation may be held</small>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
export function App() {
  const [key, setKey] = useState("");
  const [localAdmin] = useState(
    () =>
      document
        .querySelector('meta[name="dxscale-auth"]')
        ?.getAttribute("content") === "local-admin",
  );
  const [openingError, setOpeningError] = useState<Error>();
  const [openingWorkspace, setOpeningWorkspace] = useState(localAdmin);
  const enterWorkspace = () => {
    setOpeningError(undefined);
    setOpeningWorkspace(true);
    openLocalAdminSession()
      .then(() => setKey(LOCAL_ADMIN))
      .catch((error) => setOpeningError(error as Error))
      .finally(() => setOpeningWorkspace(false));
  };
  useEffect(() => {
    if (!localAdmin) return;
    let active = true;
    openLocalAdminSession()
      .then(() => {
        if (active) setKey(LOCAL_ADMIN);
      })
      .catch((error) => {
        if (active) setOpeningError(error as Error);
      })
      .finally(() => {
        if (active) setOpeningWorkspace(false);
      });
    return () => {
      active = false;
    };
  }, [localAdmin]);
  const [theme, setTheme] = useState("dark");
  const [route, setRoute] = useState(readRoute);
  const [revision, setRevision] = useState(0);
  const [workspaceCheck, setWorkspaceCheck] = useState(0);
  const workspaceChanged = useCallback(() => setRevision((x) => x + 1), []);
  const revalidateWorkspace = useCallback(
    () => setWorkspaceCheck((x) => x + 1),
    [],
  );
  const [modal, setModal] = useState<"deploy" | "launch" | null>(null);
  useEffect(() => {
    const changed = () => {
      const next = readRoute();
      setRoute(next);
      if (next.page === "overview") workspaceChanged();
    };
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, [workspaceChanged]);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  const overview = useData<Overview>(
    key,
    "/v1/console/overview",
    revision + workspaceCheck,
  );
  const disconnect = () => {
    setKey("");
    setModal(null);
    go("overview");
  };
  if (!key && localAdmin)
    return (
      <div className="connect-shell">
        <div className="wordmark">
          <span className="logo">◭</span> dxScale
        </div>
        <section className="panel">
          <h1>
            {openingWorkspace
              ? "Opening your workspace…"
              : "Workspace unavailable"}
          </h1>
          {openingWorkspace ? (
            <Loading />
          ) : (
            <>
              <Failure error={openingError} />
              <button className="primary" onClick={enterWorkspace}>
                Retry
              </button>
            </>
          )}
        </section>
      </div>
    );
  if (!key)
    return (
      <div className="connect-shell">
        <div className="wordmark">
          <span className="logo">◭</span> dxScale{" "}
          <span className="tag">CONSOLE</span>
        </div>
        <Connect onConnect={setKey} />
        <p className="connect-footer">
          Your infrastructure. Your agents. One control plane.
        </p>
        <button
          className="theme-corner"
          onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
        >
          {theme === "dark" ? "☀ Light" : "☾ Dark"}
        </button>
      </div>
    );
  const tenant = overview.data?.tenant;
  const roles = tenant?.roles || [];
  return (
    <div className="app">
      <header>
        <a className="wordmark" href="#overview">
          <span className="logo">◭</span> dxScale
        </a>
        <span className="slash">/</span>
        <span className="tenant-name">{tenant?.name || "Workspace"}</span>
        <span className="tag">PLATFORM</span>
        <div className="header-right">
          <span className="connection">
            <i />
            {overview.error ? "Connection issue" : "Connected"}
          </span>
          <button
            aria-label="Toggle color theme"
            onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
          >
            {theme === "dark" ? "☀" : "☾"}
          </button>
          {!localAdmin && <button onClick={disconnect}>Disconnect</button>}
        </div>
      </header>
      <nav aria-label="Primary navigation">
        {pages.map((page) => (
          <a
            key={page}
            className={route.page === page.toLowerCase() ? "active" : ""}
            href={`#${page.toLowerCase()}`}
          >
            {page}
          </a>
        ))}
      </nav>
      <main key={tenant?.id || "connecting"}>
        <div className="workspace-bar">
          <span>
            WORKSPACE{" "}
            <span className="muted">/ {tenant?.name || "Authenticating"}</span>
          </span>
          <span>{roles.join(" · ") || "Checking permissions"}</span>
        </div>
        {overview.error && (
          <Failure error={overview.error} retry={overview.retry} />
        )}
        {route.page === "overview" && (
          <>
            <Title
              title="Overview"
              description="Your agent infrastructure, at a glance."
              actions={
                <>
                  <button
                    disabled={!can(roles, "deployer")}
                    onClick={() => setModal("deploy")}
                  >
                    Deploy agent
                  </button>
                  <button
                    className="primary"
                    disabled={!can(roles, "runner")}
                    onClick={() => setModal("launch")}
                  >
                    ＋ Launch run
                  </button>
                </>
              }
            />
            {!overview.data && overview.loading && <Loading />}
            {tenant && (
              <SampleAgents
                apiKey={key}
                workspace={tenant.id}
                workspaceReady={!overview.loading && !overview.error}
                revalidateWorkspace={revalidateWorkspace}
                roles={roles}
                revision={revision}
                changed={workspaceChanged}
                openRun={(id) => {
                  workspaceChanged();
                  go("runs", id);
                }}
              />
            )}
            {overview.data && <OverviewView data={overview.data} />}
          </>
        )}
        {tenant &&
          route.page === "agents" &&
          (route.id ? (
            <AgentDetail
              key={route.id}
              apiKey={key}
              workspaceId={tenant.id}
              id={route.id}
              revision={revision}
              deploy={() => setModal("deploy")}
              allowed={can(roles, "deployer")}
              changed={workspaceChanged}
            />
          ) : (
            <Agents
              apiKey={key}
              revision={revision}
              deploy={() => setModal("deploy")}
              allowed={can(roles, "deployer")}
            />
          ))}
        {tenant &&
          route.page === "runs" &&
          (route.id ? (
            <RunDetail
              key={route.id}
              apiKey={key}
              id={route.id}
              allowed={can(roles, "runner")}
              settled={workspaceChanged}
            />
          ) : (
            <Runs
              apiKey={key}
              revision={revision}
              launch={() => setModal("launch")}
              allowed={can(roles, "runner")}
            />
          ))}
        {tenant &&
          route.page === "sessions" &&
          (route.id ? (
            <SessionDetail key={route.id} apiKey={key} id={route.id} />
          ) : (
            <Sessions apiKey={key} />
          ))}
        {route.page === "settings" && (
          <>
            <Title
              title="Settings"
              description="Workspace identity and platform access."
            />
            {tenant ? (
              <div className="panel settings">
                <h2>Tenant</h2>
                <dl>
                  <dt>Name</dt>
                  <dd>{tenant.name}</dd>
                  <dt>Tenant ID</dt>
                  <dd>
                    <Id value={tenant.id} />
                  </dd>
                  <dt>Roles</dt>
                  <dd>{tenant.roles.join(", ")}</dd>
                  <dt>Allowed tools</dt>
                  <dd>{tenant.allowed_tools.join(", ") || "None"}</dd>
                  <dt>Concurrent runs</dt>
                  <dd>
                    {tenant.active_runs} / {tenant.concurrency_limit}
                  </dd>
                </dl>
                <h2>Connection security</h2>
                {localAdmin ? (
                  <p>This workspace uses the local console session.</p>
                ) : (
                  <>
                    <p>
                      Your API key is held in memory for this connection.
                      Reloading or disconnecting clears it.
                    </p>
                    <button onClick={disconnect}>Disconnect workspace</button>
                  </>
                )}
              </div>
            ) : (
              <Loading />
            )}
          </>
        )}
        <footer>
          <span>dxScale Console</span>
          <span>Execution, with visibility.</span>
        </footer>
      </main>
      {modal && tenant && (
        <Modal
          key={tenant.id}
          title={modal === "deploy" ? "Deploy an agent" : "Launch a run"}
          close={() => setModal(null)}
        >
          {modal === "deploy" ? (
            <Deploy
              apiKey={key}
              initialAgent={route.page === "agents" ? route.id : undefined}
              tools={tenant.allowed_tools}
              complete={(id) => {
                workspaceChanged();
                setModal(null);
                go("agents", id);
              }}
            />
          ) : (
            <Launch
              apiKey={key}
              complete={(id) => {
                workspaceChanged();
                setModal(null);
                go("runs", id);
              }}
            />
          )}
        </Modal>
      )}
    </div>
  );
}
function Connect({ onConnect }: { onConnect: (key: string) => void }) {
  const [value, setValue] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error>();
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setPending(true);
    setError(undefined);
    try {
      await request(value.trim(), "/v1/console/overview");
      onConnect(value.trim());
      setValue("");
    } catch (e) {
      setError(e as Error);
    } finally {
      setPending(false);
    }
  };
  return (
    <form className="connect-card" onSubmit={submit}>
      <span className="eyebrow">DEVELOPER PLATFORM</span>
      <h1>Build. Run. Observe.</h1>
      <p>Connect your workspace to manage agents and follow every execution.</p>
      <label htmlFor="api-key">Tenant API key</label>
      <input
        id="api-key"
        name="tenant-key"
        type="password"
        autoComplete="off"
        spellCheck={false}
        placeholder="Enter your API key"
        required
        value={value}
        onChange={(e) => setValue(e.target.value)}
      />
      <p className="hint">
        Held only in memory. Cleared when you disconnect or reload.
      </p>
      <Failure error={error} />
      <button className="primary" disabled={pending || !value.trim()}>
        {pending ? "Connecting…" : "Connect workspace →"}
      </button>
      <div className="secure-note">
        <span>⌁</span> Same-origin connection · tenant-scoped access
      </div>
    </form>
  );
}
function SampleAgents({
  apiKey,
  workspace,
  workspaceReady,
  revalidateWorkspace,
  roles,
  revision,
  changed,
  openRun,
}: {
  apiKey: string;
  workspace: string;
  workspaceReady: boolean;
  revalidateWorkspace: () => void;
  roles: string[];
  revision: number;
  changed: () => void;
  openRun: (id: string) => void;
}) {
  const catalog = useData<{ items: ApprovedSample[] }>(
    apiKey,
    "/v1/console/samples",
    revision,
    workspace,
  );
  const [selected, setSelected] = useState("");
  const [drafts, setDrafts] = useState(() => new Map<string, string>());
  useEffect(() => {
    if (needsWorkspaceCheck(catalog.error)) revalidateWorkspace();
  }, [catalog.error, revalidateWorkspace]);
  const titleId = useId();
  const samples = catalog.data?.items ?? [];
  const sample = samples.find((item) => item.id === selected) ?? samples[0];
  const unavailable =
    catalog.error instanceof ApiError &&
    [404, 405].includes(catalog.error.status);
  return (
    <section className="panel samples" aria-labelledby={titleId}>
      <h2 id={titleId}>Sample agents</h2>
      {unavailable ? (
        <p role="alert">
          This engine does not provide a sample catalog. Ask your operator to
          update the self-hosted installation.
        </p>
      ) : (
        <Failure error={catalog.error} retry={catalog.retry} />
      )}
      {catalog.loading && !sample && <Loading />}
      {catalog.data && !samples.length && (
        <Empty>
          No approved samples are configured. Configure the provider-free
          LangGraph sample for this installation to get started.
        </Empty>
      )}
      {samples.length > 1 && (
        <label>
          Sample
          <select
            value={sample?.id}
            onChange={(e) => setSelected(e.target.value)}
          >
            {samples.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {sample && (
        <SampleAgent
          key={sample.id}
          apiKey={apiKey}
          workspace={workspace}
          revalidateWorkspace={revalidateWorkspace}
          sample={sample}
          task={drafts.get(sample.id) ?? sample.example_task}
          setTask={(task) =>
            setDrafts((previous) => new Map(previous).set(sample.id, task))
          }
          canDeploy={can(roles, "deployer")}
          canRun={can(roles, "runner")}
          catalogReady={workspaceReady && !catalog.loading && !catalog.error}
          changed={changed}
          openRun={openRun}
        />
      )}
    </section>
  );
}
function SampleAgent({
  apiKey,
  workspace,
  revalidateWorkspace,
  sample,
  task,
  setTask,
  canDeploy,
  canRun,
  catalogReady,
  changed,
  openRun,
}: {
  apiKey: string;
  workspace: string;
  revalidateWorkspace: () => void;
  sample: ApprovedSample;
  task: string;
  setTask: (task: string) => void;
  canDeploy: boolean;
  canRun: boolean;
  catalogReady: boolean;
  changed: () => void;
  openRun: (id: string) => void;
}) {
  const [deploying, setDeploying] = useState(false);
  const [deployError, setDeployError] = useState<Error>();
  const taskId = useId();
  const deployment = useRef<AbortController | undefined>(undefined);
  useLayoutEffect(() => () => deployment.current?.abort(), [apiKey, workspace]);
  const run = useRunSubmission(apiKey, openRun, {
    workspace,
    revalidateWorkspace,
  });
  const { agent_id: agentId, agent_version_id: version } = sample;
  const deploy = async () => {
    if (!canDeploy || !catalogReady || deployment.current) return;
    const controller = new AbortController();
    deployment.current = controller;
    setDeploying(true);
    setDeployError(undefined);
    try {
      await request(
        apiKey,
        `/v1/console/samples/${segment(sample.id)}/deploy`,
        {
          method: "POST",
          body: "{}",
          headers: { [EXPECTED_WORKSPACE_HEADER]: workspace },
          signal: controller.signal,
        },
      );
      if (!controller.signal.aborted) changed();
    } catch (error) {
      if (!controller.signal.aborted) {
        setDeployError(error as Error);
        if (needsWorkspaceCheck(error)) revalidateWorkspace();
      }
    } finally {
      deployment.current = undefined;
      if (!controller.signal.aborted) setDeploying(false);
    }
  };
  return (
    <div className="sample-agent">
      <h3>{sample.name}</h3>
      <p>{sample.description}</p>
      {!agentId || !version ? (
        <>
          <Failure error={deployError} />
          {deployError && (
            <p className="hint">
              {needsWorkspaceCheck(deployError)
                ? "Try deploying again once the workspace is verified."
                : "Verify that the sample image is approved for this installation, then deploy it again."}
            </p>
          )}
          <button
            className="primary"
            disabled={!canDeploy || !catalogReady || deploying}
            onClick={() => void deploy()}
          >
            {deploying ? "Deploying sample…" : "Deploy sample"}
          </button>
          {!canDeploy && (
            <p className="hint">A workspace deployer can deploy this sample.</p>
          )}
        </>
      ) : (
        <>
          <p className="sample-deployed" role="status">
            Deployed to this workspace ·{" "}
            <Link page="agents" id={agentId}>
              View deployed agent
            </Link>
          </p>
          <form
            className="sample-task"
            onSubmit={(e) => {
              e.preventDefault();
              if (!canRun || !catalogReady || !task.trim()) return;
              void run.submit({
                version,
                session: "",
                task,
                limits: sample.limits,
              });
            }}
          >
            <div className="sample-task-field">
              <label htmlFor={taskId}>Task</label>
              <textarea
                id={taskId}
                required
                rows={3}
                maxLength={1000000}
                value={task}
                spellCheck={false}
                onChange={(e) => setTask(e.target.value)}
              />
            </div>
            <Failure error={run.error} />
            {run.error && <SampleRunRecovery error={run.error} />}
            <button
              className="primary"
              disabled={!canRun || !catalogReady || !task.trim() || run.pending}
            >
              {run.pending ? "Starting sample run…" : "Run sample"}
            </button>
            {!canRun && (
              <p className="hint">A workspace runner can start a sample run.</p>
            )}
          </form>
        </>
      )}
    </div>
  );
}
function SampleRunRecovery({ error }: { error: Error }) {
  const code = error instanceof ApiError ? error.code : undefined;
  return (
    <p className="hint">
      {needsWorkspaceCheck(error) ? (
        "Send the task again once the workspace is verified."
      ) : code === "concurrency_limit" ? (
        "Wait for an active workspace run to finish, then run the sample again."
      ) : code === "budget_limit" ? (
        "The workspace needs enough budget for the sample run reservation."
      ) : (
        <>
          Check <Link page="runs">Runs</Link> for a saved submission, or send
          the same task again.
        </>
      )}
    </p>
  );
}
function OverviewView({ data }: { data: Overview }) {
  const { tenant, counts } = data;
  return (
    <>
      <div className="metrics">
        {(["Agents", "Versions", "Sessions", "Runs"] as const).map((label) => (
          <div className="metric" key={label}>
            <span>{label}</span>
            <strong>
              {counts[label.toLowerCase() as keyof typeof counts]}
            </strong>
            <small>Current workspace</small>
          </div>
        ))}
      </div>
      <div className="overview-grid">
        <section className="panel">
          <div className="panel-heading">
            <h2>Run activity</h2>
            <Link page="runs">View runs ↗</Link>
          </div>
          <div className="state-grid">
            {Object.entries(data.run_states).map(([state, count]) => (
              <div key={state}>
                <span className={`status ${state}`}>
                  <i />
                  {state}
                </span>
                <strong>{count}</strong>
              </div>
            ))}
          </div>
          <div className="capacity">
            <span>Active concurrency</span>
            <strong>
              {tenant.active_runs}{" "}
              <span className="muted">/ {tenant.concurrency_limit}</span>
            </strong>
          </div>
          <progress
            max={Math.max(tenant.concurrency_limit, 1)}
            value={tenant.active_runs}
          />
        </section>
        <section className="panel">
          <div className="panel-heading">
            <h2>Workspace budget</h2>
            <span className="tag">USD</span>
          </div>
          <div className="budget-row">
            <span>Recorded spend</span>
            <strong>{money(tenant.spent_usd)}</strong>
          </div>
          <div className="budget-row">
            <span>Held reservations</span>
            <strong>{money(tenant.reserved_usd)}</strong>
          </div>
          <div className="budget-row">
            <span>Budget limit</span>
            <strong>{money(tenant.budget_usd)}</strong>
          </div>
          <p className="hint">
            Reservations are separate from recorded spend. Unknown execution
            cost remains unknown.
          </p>
        </section>
      </div>
      <section className="panel flush">
        <div className="panel-heading">
          <h2>Recent runs</h2>
          <span className="muted">Newest by creation time</span>
        </div>
        <RunTable runs={data.recent_runs} />
      </section>
      <div className="notice">
        <strong>Live platform data</strong>
        <p>
          Historical trends and uptime metrics are unavailable. Counts reflect
          the current tenant.
        </p>
      </div>
    </>
  );
}
function Pager({
  next,
  back,
  advance,
}: {
  next: string | null | undefined;
  back: () => void;
  advance: () => void;
}) {
  return (
    <div className="pager">
      <span>25 per page · ID descending</span>
      <button onClick={back}>First page</button>
      <button disabled={!next} onClick={advance}>
        Next page →
      </button>
    </div>
  );
}
function Agents({
  apiKey,
  revision,
  deploy,
  allowed,
}: {
  apiKey: string;
  revision: number;
  deploy: () => void;
  allowed: boolean;
}) {
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState("");
  const data = useData<Page<Agent>>(
    apiKey,
    `/v1/agents?limit=25&q=${encodeURIComponent(query)}${cursor ? `&after=${segment(cursor)}` : ""}`,
    revision,
  );
  return (
    <>
      <Title
        title="Agents"
        description="Immutable deployments. Explicit capabilities."
        actions={
          <button className="primary" disabled={!allowed} onClick={deploy}>
            ＋ Deploy agent
          </button>
        }
      />
      <form
        className="filters"
        onSubmit={(e) => {
          e.preventDefault();
          setQuery(q);
          setCursor("");
        }}
      >
        <input
          aria-label="Search agents"
          placeholder="Search agents by name…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <button>Search</button>
      </form>
      <Failure error={data.error} retry={data.retry} />
      {data.loading && <Loading />}
      {data.data && (
        <>
          <div className="agent-grid">
            {data.data.items.map((agent) => (
              <a
                className="agent-card"
                key={agent.id}
                href={`#agents/${encodeURIComponent(agent.id)}`}
              >
                <span className="agent-icon">◈</span>
                <h2>
                  {agent.name}
                  <span>↗</span>
                </h2>
                <code>{agent.id}</code>
                <div>
                  {agent.version_count} version
                  {agent.version_count === 1 ? "" : "s"}{" "}
                  <span className="muted">· Registered agent</span>
                </div>
              </a>
            ))}
          </div>
          {!data.data.items.length && (
            <Empty>No agents match this workspace or search.</Empty>
          )}
          <Pager
            next={data.data.next_cursor}
            back={() => setCursor("")}
            advance={() => setCursor(data.data!.next_cursor!)}
          />
        </>
      )}
    </>
  );
}
function AgentDetail({
  apiKey,
  workspaceId,
  id,
  revision,
  deploy,
  allowed,
  changed,
}: {
  apiKey: string;
  workspaceId: string;
  id: string;
  revision: number;
  deploy: () => void;
  allowed: boolean;
  changed: () => void;
}) {
  const path = `/v1/agents/${segment(id)}`;
  const agent = useData<Agent>(apiKey, path, revision);
  const [cursor, setCursor] = useState("");
  const [action, setAction] = useState<"rename" | "delete" | null>(null);
  const [name, setName] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error>();
  const versions = useData<Page<Version>>(
    apiKey,
    `/v1/agents/${segment(id)}/versions?limit=25${cursor ? `&after=${segment(cursor)}` : ""}`,
    revision,
  );
  const startAction = (next: "rename" | "delete") => {
    setName(agent.data?.name ?? "");
    setError(undefined);
    setAction(next);
  };
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!action || !allowed || pending) return;
    setPending(true);
    setError(undefined);
    try {
      const options = { headers: { [EXPECTED_WORKSPACE_HEADER]: workspaceId } };
      if (action === "rename") {
        await request(apiKey, path, {
          ...options,
          method: "PATCH",
          body: JSON.stringify({ name }),
        });
      } else {
        await request(apiKey, path, { ...options, method: "DELETE" });
        go("agents");
      }
      setAction(null);
      changed();
    } catch (error) {
      setError(error as Error);
    } finally {
      setPending(false);
    }
  };
  return (
    <>
      <Link page="agents">← Agents</Link>
      <Title
        eyebrow="AGENT"
        title={agent.data?.name || "Agent details"}
        actions={
          <>
            <button disabled={!allowed || !agent.data} onClick={deploy}>
              Deploy version
            </button>
            {allowed && agent.data && (
              <>
                <button onClick={() => startAction("rename")}>Rename agent</button>
                <button onClick={() => startAction("delete")}>Delete agent</button>
              </>
            )}
          </>
        }
      />
      {action && (
        <Modal
          title={action === "rename" ? "Rename agent" : "Delete agent"}
          close={() => {
            if (!pending) setAction(null);
          }}
        >
          <form className="modal-body" onSubmit={save}>
            {action === "rename" ? (
              <label>
                Agent name
                <input
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  required
                  maxLength={200}
                  pattern={"[a-zA-Z0-9][a-zA-Z0-9_.\\-]*"}
                  disabled={pending}
                />
              </label>
            ) : (
              <p>Delete {agent.data?.name}? Past runs and reports stay available.</p>
            )}
            <Failure error={error} />
            <button type="submit" disabled={pending}>
              {action === "rename" ? "Save name" : "Delete agent"}
            </button>
          </form>
        </Modal>
      )}
      <Id value={id} />
      <Failure error={agent.error} retry={agent.retry} />
      <h2 className="section-title">
        Versions{" "}
        <span className="muted">{agent.data?.version_count ?? ""}</span>
      </h2>
      <Failure error={versions.error} retry={versions.retry} />
      {versions.loading && <Loading />}
      {versions.data && (
        <>
          {versions.data.items.map((version) => (
            <section key={version.id} className="panel version">
              <div className="panel-heading">
                <Id value={version.id} />
                <span className="tag">IMMUTABLE</span>
              </div>
              <dl>
                <dt>Image</dt>
                <dd>
                  <code>{version.image}</code>
                </dd>
                <dt>Entrypoint</dt>
                <dd>
                  <code>{json(version.entrypoint)}</code>
                </dd>
                <dt>Allowed tools</dt>
                <dd>{version.allowed_tools.join(", ") || "None"}</dd>
                <dt>Capabilities</dt>
                <dd>{json(version.manifest.capabilities || [])}</dd>
                <dt>Limits</dt>
                <dd>
                  <pre>{json(version.manifest.limits || {})}</pre>
                </dd>
              </dl>
              <details>
                <summary>Full manifest</summary>
                <pre>{json(version.manifest)}</pre>
              </details>
            </section>
          ))}
          {!versions.data.items.length && <Empty>No published versions.</Empty>}
          <Pager
            next={versions.data.next_cursor}
            back={() => setCursor("")}
            advance={() => setCursor(versions.data!.next_cursor!)}
          />
        </>
      )}
      <h2 className="section-title">Related runs</h2>
      <RunList
        apiKey={apiKey}
        base={`agent_id=${segment(id)}`}
        revision={revision}
      />
    </>
  );
}
function Runs({
  apiKey,
  revision,
  launch,
  allowed,
}: {
  apiKey: string;
  revision: number;
  launch: () => void;
  allowed: boolean;
}) {
  const [status, setStatus] = useState("");
  const [agent, setAgent] = useState("");
  const [session, setSession] = useState("");
  const [query, setQuery] = useState("");
  return (
    <>
      <Title
        title="Runs"
        description="Follow every task from queue to result."
        actions={
          <button className="primary" disabled={!allowed} onClick={launch}>
            ＋ Launch run
          </button>
        }
      />
      <form
        className="filters"
        onSubmit={(e) => {
          e.preventDefault();
          setQuery(
            new URLSearchParams({
              ...(status ? { status } : {}),
              ...(agent ? { agent_id: agent } : {}),
              ...(session ? { session_id: session } : {}),
            }).toString(),
          );
        }}
      >
        <select
          aria-label="Run status"
          value={status}
          onChange={(e) => setStatus(e.target.value)}
        >
          <option value="">All statuses</option>
          {["queued", "running", "completed", "failed", "cancelled"].map(
            (s) => (
              <option key={s}>{s}</option>
            ),
          )}
        </select>
        <input
          aria-label="Filter agent ID"
          placeholder="Agent ID"
          value={agent}
          onChange={(e) => setAgent(e.target.value)}
        />
        <input
          aria-label="Filter session ID"
          placeholder="Session ID"
          value={session}
          onChange={(e) => setSession(e.target.value)}
        />
        <button>Apply filters</button>
      </form>
      <RunList key={query} apiKey={apiKey} base={query} revision={revision} />
    </>
  );
}
function RunList({
  apiKey,
  base,
  revision = 0,
}: {
  apiKey: string;
  base: string;
  revision?: number;
}) {
  const [cursor, setCursor] = useState("");
  const data = useData<Page<Run>>(
    apiKey,
    `/v1/runs?limit=25${base ? `&${base}` : ""}${cursor ? `&after=${segment(cursor)}` : ""}`,
    revision,
  );
  return (
    <>
      <Failure error={data.error} retry={data.retry} />
      {data.loading && <Loading />}
      {data.data && (
        <>
          <section className="panel flush">
            <RunTable runs={data.data.items} />
          </section>
          <Pager
            next={data.data.next_cursor}
            back={() => setCursor("")}
            advance={() => setCursor(data.data!.next_cursor!)}
          />
        </>
      )}
    </>
  );
}
function Sessions({ apiKey }: { apiKey: string }) {
  const [cursor, setCursor] = useState("");
  const data = useData<Page<Session>>(
    apiKey,
    `/v1/sessions?limit=25${cursor ? `&after=${segment(cursor)}` : ""}`,
  );
  return (
    <>
      <Title
        title="Sessions"
        description="Execution context across compatible runs."
      />
      <Failure error={data.error} retry={data.retry} />
      {data.loading && <Loading />}
      {data.data && (
        <>
          <div className="panel flush table-scroll">
            <table>
              <thead>
                <tr>
                  <th>Session</th>
                  <th>Agent version</th>
                  <th>Runs</th>
                </tr>
              </thead>
              <tbody>
                {data.data.items.map((s) => (
                  <tr key={s.id}>
                    <td>
                      <Link page="sessions" id={s.id}>
                        {s.id}
                      </Link>
                    </td>
                    <td>
                      <code>{s.agent_version_id || "Unassigned"}</code>
                    </td>
                    <td>{s.run_count}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!data.data.items.length && <Empty>No sessions yet.</Empty>}
          </div>
          <Pager
            next={data.data.next_cursor}
            back={() => setCursor("")}
            advance={() => setCursor(data.data!.next_cursor!)}
          />
        </>
      )}
    </>
  );
}
function SessionDetail({ apiKey, id }: { apiKey: string; id: string }) {
  const data = useData<Session>(apiKey, `/v1/sessions/${segment(id)}`);
  return (
    <>
      <Link page="sessions">← Sessions</Link>
      <Title eyebrow="SESSION" title="Session details" />
      <Id value={id} />
      <Failure error={data.error} retry={data.retry} />
      {data.data && (
        <div className="panel session-meta">
          <dl>
            <dt>Agent version</dt>
            <dd>
              <code>{data.data.agent_version_id || "Unassigned"}</code>
            </dd>
            <dt>Runs</dt>
            <dd>{data.data.run_count}</dd>
          </dl>
        </div>
      )}
      <h2 className="section-title">Associated runs</h2>
      <RunList apiKey={apiKey} base={`session_id=${segment(id)}`} />
    </>
  );
}
function RunDetail({
  apiKey,
  id,
  allowed,
  settled,
}: {
  apiKey: string;
  id: string;
  allowed: boolean;
  settled: () => void;
}) {
  const [run, setRun] = useState<Run>();
  const [readError, setReadError] = useState<Error>();
  const [readAttempt, setReadAttempt] = useState(0);
  const [tab, setTab] = useState("Output");
  const [events, setEvents] = useState<ExecutionEvent[]>([]);
  const [streamState, setStreamState] = useState("Connecting");
  const [q, setQ] = useState("");
  const [follow, setFollow] = useState(true);
  const [error, setError] = useState<Error>();
  const [cancelling, setCancelling] = useState(false);
  const bottom = useRef<HTMLDivElement>(null);
  const operationScope = useRef<AbortController | undefined>(undefined);
  const retryRead = useRef<(() => Promise<boolean>) | undefined>(undefined);
  const [downloading, setDownloading] = useState<string>();
  const artifacts = useData<Artifact[]>(
    run ? apiKey : "",
    `/v1/runs/${segment(id)}/artifacts`,
    run && terminalStatus(run.status) ? 1 : 0,
  );
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    operationScope.current = controller;
    let finished = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let activeRead: Promise<boolean> | undefined;
    const readLatest = () => {
      if (signal.aborted || finished) return Promise.resolve(finished);
      if (activeRead) return activeRead;
      clearTimeout(timer);
      activeRead = request<Run>(apiKey, `/v1/console/runs/${segment(id)}`, {
        signal,
      })
        .then((value) => {
          if (signal.aborted) return false;
          const terminal = terminalStatus(value.status);
          finished = terminal;
          setReadError(undefined);
          setRun((previous) => ({
            ...value,
            cancel_requested:
              value.cancel_requested ||
              (!terminal && !!previous?.cancel_requested),
          }));
          if (terminal) settled();
          return terminal;
        })
        .catch((error) => {
          if (signal.aborted) return false;
          if (
            error instanceof ApiError &&
            [401, 403, 404].includes(error.status)
          ) {
            controller.abort();
            operationScope.current = undefined;
            retryRead.current = undefined;
            setRun(undefined);
            setEvents([]);
            setStreamState("Connecting");
            setError(undefined);
            setCancelling(false);
            setDownloading(undefined);
          }
          setReadError(error as Error);
          return false;
        })
        .finally(() => {
          activeRead = undefined;
          if (!signal.aborted && !finished)
            timer = setTimeout(() => void readLatest(), 2500);
        });
      return activeRead;
    };
    retryRead.current = readLatest;
    void readLatest();
    void streamEvents(
      apiKey,
      id,
      signal,
      (event) => {
        if (!signal.aborted) setEvents((old) => boundedEvents(old, event));
      },
      (state) => {
        if (!signal.aborted) setStreamState(state);
      },
      readLatest,
    );
    return () => {
      controller.abort();
      clearTimeout(timer);
      operationScope.current = undefined;
      retryRead.current = undefined;
    };
  }, [apiKey, id, readAttempt, settled]);
  useEffect(() => {
    if (follow && tab === "Events")
      bottom.current?.scrollIntoView({ block: "nearest" });
  }, [events, follow, tab]);
  const cancel = async () => {
    const signal = operationScope.current?.signal;
    if (!signal || signal.aborted) return;
    setCancelling(true);
    setError(undefined);
    try {
      const acknowledgement = await request<Run>(
        apiKey,
        `/v1/runs/${segment(id)}/cancel`,
        { method: "POST", signal },
      );
      if (signal.aborted) return;
      setRun((previous) => {
        // Cancellation returns a partial public envelope. Keep console detail,
        // and do not regress a terminal state learned while the request was pending.
        if (!previous || terminalStatus(previous.status)) return previous;
        return {
          ...previous,
          cancel_requested: acknowledgement.cancel_requested,
        };
      });
      void retryRead.current?.();
    } catch (e) {
      if (!signal.aborted) setError(e as Error);
    } finally {
      if (!signal.aborted) setCancelling(false);
    }
  };
  const download = async (a: Artifact) => {
    const signal = operationScope.current?.signal;
    if (!signal || signal.aborted) return;
    setDownloading(a.id);
    setError(undefined);
    try {
      const blob = await artifactBlob(apiKey, id, a.id, signal);
      if (signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = a.filename.replace(/[\x00-\x1f/\\]/g, "_");
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      if (!signal.aborted) setError(e as Error);
    } finally {
      if (!signal.aborted) setDownloading(undefined);
    }
  };
  const current = run;
  return (
    <>
      <Link page="runs">← Runs</Link>
      <Title
        eyebrow="EXECUTION"
        title="Run details"
        actions={
          current &&
          !terminalStatus(current.status) && (
            <button
              disabled={!allowed || cancelling || current.cancel_requested}
              onClick={cancel}
            >
              {cancelling
                ? "Requesting…"
                : current.cancel_requested
                  ? "Cancellation requested"
                  : "Cancel run"}
            </button>
          )
        }
      />
      <Id value={id} />
      <Failure
        error={readError}
        retry={() => {
          if (retryRead.current) void retryRead.current();
          else {
            setReadError(undefined);
            setReadAttempt((attempt) => attempt + 1);
          }
        }}
      />
      <Failure error={error} />
      {!current && !readError && <Loading />}
      {current && (
        <>
          <div className="run-meta panel">
            <div>
              <span>Status</span>
              <div role="status" aria-label="Run status">
                <Status run={current} />
              </div>
            </div>
            <div>
              <span>Created</span>
              <strong>{date(current.created_at)}</strong>
            </div>
            <div>
              <span>Session</span>
              <Link page="sessions" id={current.session_id}>
                {current.session_id}
              </Link>
            </div>
            <div>
              <span>Cost</span>
              <strong>
                {money(current.result?.cost_usd ?? current.cost_usd)}
              </strong>
              {current.result?.budget_reservation === "held" && (
                <small>Reservation held</small>
              )}
            </div>
          </div>
          {current.status === "failed" && (
            <div className="notice error" role="alert">
              <strong>Run failed</strong>
              {typeof current.result?.error_code === "string" && (
                <code>{current.result.error_code}</code>
              )}
              <p>
                {current.result?.error_code === "invalid_task"
                  ? "Check the task format expected by this agent before submitting it again."
                  : "Inspect the execution events for the failure before submitting another run."}
              </p>
            </div>
          )}
          <div className="tabs" role="tablist" aria-label="Run views">
            {["Events", "Output", "Artifacts", "Configuration"].map((t) => (
              <button
                key={t}
                role="tab"
                aria-selected={t === tab}
                onClick={() => setTab(t)}
              >
                {t}
                {t === "Events" && <span>{events.length}</span>}
              </button>
            ))}
          </div>
          <section className="panel flush">
            {tab === "Events" && (
              <>
                <div className="event-toolbar">
                  <span className="connection">
                    <i />
                    {streamState}
                  </span>
                  <input
                    aria-label="Search events"
                    placeholder="Search events…"
                    value={q}
                    onChange={(e) => setQ(e.target.value)}
                  />
                  <button
                    aria-pressed={follow}
                    onClick={() => setFollow((x) => !x)}
                  >
                    {follow ? "↓ Following" : "Follow"}
                  </button>
                </div>
                <div
                  className="event-list"
                  aria-label="Durable execution events"
                >
                  {events
                    .filter((e) =>
                      json(e).toLowerCase().includes(q.toLowerCase()),
                    )
                    .map((e) => (
                      <div className="event" key={e.sequence}>
                        <span className="event-number">{e.sequence}</span>
                        <div>
                          <div className="event-label">
                            <strong>{e.type}</strong>
                            <time>
                              {e.timestamp || e.created_at
                                ? date(e.timestamp || e.created_at)
                                : "Timestamp unavailable"}
                            </time>
                          </div>
                          <pre>{json(e.payload)}</pre>
                        </div>
                      </div>
                    ))}
                  {!events.length && (
                    <Empty>No durable execution events received.</Empty>
                  )}
                  <div ref={bottom} />
                </div>
                <div className="event-footer">
                  Most recent 1,000 events retained · reconnect resumes after
                  the last sequence · durable events, not host stdout
                </div>
              </>
            )}
            {tab === "Output" && (
              <div className="output">
                <h2>Execution result</h2>
                {current.result ? (
                  <pre>{json(current.result)}</pre>
                ) : current.status === "queued" ? (
                  <p>Waiting for a worker to start this run.</p>
                ) : current.status === "running" ? (
                  <p>
                    The worker is executing this task. The result will appear
                    here.
                  </p>
                ) : (
                  <Empty>No result was saved for this run.</Empty>
                )}
              </div>
            )}
            {tab === "Artifacts" && (
              <div className="output">
                <h2>Report artifacts</h2>
                <Failure error={artifacts.error} retry={artifacts.retry} />
                {artifacts.loading && <Loading />}
                {artifacts.data?.map((a) => (
                  <div className="artifact" key={a.id}>
                    <div>
                      <strong>{a.filename}</strong>
                      <small>
                        {a.media_type} · {a.size_bytes.toLocaleString()} bytes
                      </small>
                    </div>
                    <button
                      disabled={!!downloading}
                      onClick={() => void download(a)}
                    >
                      {downloading === a.id ? "Downloading…" : "Download ↓"}
                    </button>
                  </div>
                ))}
                {artifacts.data?.length === 0 && (
                  <Empty>No report artifacts for this run.</Empty>
                )}
                <p className="hint">
                  Downloads use an authorized same-origin platform endpoint.
                  Redirects are rejected; your browser does not contact object
                  storage.
                </p>
              </div>
            )}
            {tab === "Configuration" && (
              <div className="output">
                <h2>Execution configuration</h2>
                <dl>
                  <dt>Agent version</dt>
                  <dd>
                    <Id value={current.agent_version_id} />
                  </dd>
                  <dt>Session</dt>
                  <dd>
                    <Link page="sessions" id={current.session_id}>
                      {current.session_id}
                    </Link>
                  </dd>
                  <dt>Task</dt>
                  <dd>
                    <pre>{current.task ?? "Unavailable"}</pre>
                  </dd>
                  <dt>Execution limits</dt>
                  <dd>
                    <pre>
                      {current.limits ? json(current.limits) : "Unavailable"}
                    </pre>
                  </dd>
                </dl>
                <p className="hint">
                  Version configuration is available in the agent’s immutable
                  version manifest.
                </p>
              </div>
            )}
          </section>
        </>
      )}
    </>
  );
}
function Modal({
  title,
  close,
  children,
}: {
  title: string;
  close: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    ref.current?.showModal();
    const previous = document.activeElement as HTMLElement;
    return () => previous?.focus();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div className="modal-heading">
        <h2 id={titleId}>{title}</h2>
        <button aria-label="Close dialog" onClick={close}>
          ✕
        </button>
      </div>
      {children}
    </dialog>
  );
}
function LimitsFields({
  value,
  setValue,
  ceiling,
}: {
  value: Limits;
  setValue: (v: Limits) => void;
  ceiling?: Limits;
}) {
  const labels: Record<keyof Limits, [string, number, number, number]> = {
    timeout_seconds: ["Timeout (seconds)", 1, 86400, 1],
    memory_mb: ["Memory (MB)", 128, 32768, 1],
    cpus: ["CPUs", 0.01, 16, 0.01],
    max_cost_usd: ["Maximum cost (USD)", 0.01, 10000, 0.01],
    pids_limit: ["Process limit", 16, 1024, 1],
  };
  return (
    <details className="limits">
      <summary>Execution limits</summary>
      <div className="form-grid">
        {(Object.keys(labels) as (keyof Limits)[]).map((k) => (
          <label key={k}>
            {labels[k][0]}
            <input
              type="number"
              required
              min={labels[k][1]}
              max={ceiling ? Math.min(ceiling[k], labels[k][2]) : labels[k][2]}
              step={labels[k][3]}
              value={value[k]}
              onChange={(e) =>
                setValue({ ...value, [k]: Number(e.target.value) })
              }
            />
          </label>
        ))}
      </div>
    </details>
  );
}
function useAgentOptions(apiKey: string) {
  const [cursor, setCursor] = useState("");
  const [items, setItems] = useState<Agent[]>([]);
  const data = useData<Page<Agent>>(
    apiKey,
    `/v1/agents?limit=25${cursor ? `&after=${segment(cursor)}` : ""}`,
  );
  useEffect(() => {
    if (data.data)
      setItems((old) => [
        ...old,
        ...data.data!.items.filter((a) => !old.some((b) => b.id === a.id)),
      ]);
  }, [data.data]);
  return { items, ...data, more: () => setCursor(data.data!.next_cursor!) };
}
function Deploy({
  apiKey,
  initialAgent,
  tools,
  complete,
}: {
  apiKey: string;
  initialAgent?: string;
  tools: string[];
  complete: (id: string) => void;
}) {
  const agents = useAgentOptions(apiKey);
  const [agent, setAgent] = useState(initialAgent || "");
  const [created, setCreated] = useState("");
  const [name, setName] = useState("");
  const [image, setImage] = useState("");
  const [entrypoint, setEntrypoint] = useState('["python", "-m", "agent"]');
  const [allowed, setAllowed] = useState<string[]>([]);
  const [history, setHistory] = useState(false);
  const [limits, setLimits] = useState(defaultLimits);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error>();
  const [manifest, setManifest] = useState("{}");
  const deployment = useRef<AbortController | undefined>(undefined);
  useLayoutEffect(() => () => deployment.current?.abort(), [apiKey]);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (deployment.current) return;
    const controller = new AbortController();
    deployment.current = controller;
    const { signal } = controller;
    setPending(true);
    setError(undefined);
    try {
      if (!immutableImage(image))
        throw new Error(
          "Image must use an immutable sha256 digest with 64 lowercase hexadecimal characters.",
        );
      const args = JSON.parse(entrypoint);
      if (
        !Array.isArray(args) ||
        !args.length ||
        args.some((x) => typeof x !== "string" || !x || x.includes("\0"))
      )
        throw new Error(
          "Entrypoint must be a nonempty JSON array of command arguments.",
        );
      const extra = JSON.parse(manifest);
      if (!extra || Array.isArray(extra) || typeof extra !== "object")
        throw new Error("Manifest must be a JSON object.");
      let id = created || agent;
      if (!id) {
        const value = await request<Agent>(apiKey, "/v1/agents", {
          method: "POST",
          body: json({ name }),
          signal,
        });
        if (signal.aborted) return;
        id = value.id;
        setCreated(id);
      }
      await request(apiKey, `/v1/agents/${segment(id)}/versions`, {
        method: "POST",
        signal,
        body: json({
          image,
          entrypoint: args,
          allowed_tools: allowed,
          limits,
          manifest: {
            ...extra,
            capabilities: history ? ["completed-turn-history-v1"] : [],
          },
        }),
      });
      if (!signal.aborted) complete(id);
    } catch (e) {
      if (!signal.aborted) setError(e as Error);
    } finally {
      deployment.current = undefined;
      if (!signal.aborted) setPending(false);
    }
  };
  return (
    <form className="modal-body" onSubmit={submit}>
      <p>
        Register an immutable image and execution manifest. The platform must
        already approve this image; no source build is performed.
      </p>
      <Failure error={error} />
      {error instanceof ApiError && (
        <p className="hint">
          If image approval fails, ask your platform administrator to approve
          the exact digest before retrying.
        </p>
      )}
      <label>
        Agent
        <select
          disabled={!!created || pending}
          value={agent}
          onChange={(e) => setAgent(e.target.value)}
        >
          <option value="">Create new agent</option>
          {initialAgent && !agents.items.some((a) => a.id === initialAgent) && (
            <option value={initialAgent}>{initialAgent}</option>
          )}
          {agents.items.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </label>
      {agents.data?.next_cursor && (
        <button type="button" onClick={agents.more}>
          Load more agents
        </button>
      )}
      <Failure error={agents.error} retry={agents.retry} />
      {!agent && (
        <label>
          Agent name
          <input
            required
            disabled={!!created}
            pattern={String.raw`[a-zA-Z0-9][a-zA-Z0-9_.\-]*`}
            maxLength={200}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="my-agent"
          />
        </label>
      )}
      {created && (
        <p className="hint">
          Agent created: {created}. Retrying publishes its version without
          creating another agent.
        </p>
      )}
      <label>
        Approved image digest
        <input
          required
          pattern={String.raw`[a-zA-Z0-9][a-zA-Z0-9._:\/\-]*@sha256:[a-f0-9]{64}`}
          maxLength={512}
          value={image}
          onChange={(e) => setImage(e.target.value)}
          placeholder="registry/image@sha256:…"
        />
      </label>
      <label>
        Entrypoint · JSON array
        <textarea
          required
          value={entrypoint}
          onChange={(e) => setEntrypoint(e.target.value)}
          spellCheck={false}
        />
      </label>
      <fieldset>
        <legend>Allowed tools</legend>
        {tools.length ? (
          tools.map((tool) => (
            <label className="check" key={tool}>
              <input
                type="checkbox"
                checked={allowed.includes(tool)}
                onChange={(e) =>
                  setAllowed(
                    e.target.checked
                      ? [...allowed, tool]
                      : allowed.filter((x) => x !== tool),
                  )
                }
              />
              {tool}
            </label>
          ))
        ) : (
          <p className="hint">No tools permitted by this tenant.</p>
        )}
      </fieldset>
      <label className="check">
        <input
          type="checkbox"
          checked={history}
          onChange={(e) => setHistory(e.target.checked)}
        />
        Completed turn history capability
      </label>
      <LimitsFields value={limits} setValue={setLimits} />
      <label>
        Additional manifest · JSON object
        <textarea
          value={manifest}
          onChange={(e) => setManifest(e.target.value)}
          spellCheck={false}
        />
      </label>
      <button className="primary" disabled={pending}>
        {pending ? "Registering…" : "Deploy immutable version"}
      </button>
    </form>
  );
}
function useRunSubmission(
  apiKey: string,
  complete: (id: string) => void,
  scope?: { workspace: string; revalidateWorkspace: () => void },
) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error>();
  const submitting = useRef<AbortController | undefined>(undefined);
  const attempt = useRef<
    { fingerprint: string; key: string; session?: string } | undefined
  >(undefined);
  useLayoutEffect(
    () => () => submitting.current?.abort(),
    [apiKey, scope?.workspace],
  );
  const submit = async ({
    version,
    session,
    task,
    limits,
  }: {
    version: string;
    session: string;
    task: string;
    limits: Limits;
  }) => {
    if (submitting.current) return;
    const controller = new AbortController();
    submitting.current = controller;
    const { signal } = controller;
    const workspaceHeaders = scope
      ? { [EXPECTED_WORKSPACE_HEADER]: scope.workspace }
      : undefined;
    setPending(true);
    setError(undefined);
    try {
      const fingerprint = json({ version, session, task, limits });
      if (attempt.current && attempt.current.fingerprint !== fingerprint)
        attempt.current = undefined;
      attempt.current ??= { fingerprint, key: crypto.randomUUID() };
      const current = attempt.current;
      if (!current.session) {
        if (session) {
          const existing = await request<Session>(
            apiKey,
            `/v1/sessions/${segment(session)}`,
            { signal, headers: workspaceHeaders },
          );
          if (
            existing.agent_version_id &&
            existing.agent_version_id !== version
          )
            throw new Error(
              "Session belongs to another agent version. Choose a compatible session or create a new one.",
            );
          current.session = session;
        } else {
          current.session = (
            await request<Session>(apiKey, "/v1/sessions", {
              method: "POST",
              body: "{}",
              headers: workspaceHeaders,
              signal,
            })
          ).id;
        }
      }
      if (signal.aborted) return;
      const result = await request<Run>(
        apiKey,
        `/v1/sessions/${segment(current.session)}/runs`,
        {
          method: "POST",
          headers: { ...workspaceHeaders, "Idempotency-Key": current.key },
          body: json({ agent_version_id: version, task, limits }),
          signal,
        },
      );
      if (signal.aborted) return;
      const runId = result.id || result.run_id;
      if (!runId)
        throw new Error(
          "The server supplied no run ID. Check Runs for the submission.",
        );
      complete(runId);
    } catch (e) {
      if (!signal.aborted) {
        setError(e as Error);
        if (needsWorkspaceCheck(e)) scope?.revalidateWorkspace();
      }
    } finally {
      submitting.current = undefined;
      if (!signal.aborted) setPending(false);
    }
  };
  return { submit, pending, error };
}
function Launch({
  apiKey,
  complete,
}: {
  apiKey: string;
  complete: (id: string) => void;
}) {
  const agents = useAgentOptions(apiKey);
  const [agent, setAgent] = useState("");
  const [version, setVersion] = useState("");
  const [vc, setVc] = useState("");
  const versions = useData<Page<Version>>(
    apiKey,
    agent
      ? `/v1/agents/${segment(agent)}/versions?limit=25${vc ? `&after=${segment(vc)}` : ""}`
      : "/v1/agents?limit=1",
  );
  const [session, setSession] = useState("");
  const [task, setTask] = useState("");
  const [limits, setLimits] = useState(defaultLimits);
  const { submit, pending, error } = useRunSubmission(apiKey, complete);
  return (
    <form
      className="modal-body"
      onSubmit={(e) => {
        e.preventDefault();
        void submit({ version, session, task, limits });
      }}
    >
      <p>
        Launch a real execution. This may use model credits and reserve part of
        your tenant budget.
      </p>
      <Failure error={error} />
      <label>
        Agent
        <select
          required
          value={agent}
          onChange={(e) => {
            setAgent(e.target.value);
            setVersion("");
            setVc("");
          }}
        >
          <option value="">Choose an agent</option>
          {agents.items.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </label>
      {agents.data?.next_cursor && (
        <button type="button" onClick={agents.more}>
          Load more agents
        </button>
      )}
      <Failure error={agents.error} retry={agents.retry} />
      <label>
        Immutable version
        <select
          required
          disabled={!agent || versions.loading}
          value={version}
          onChange={(e) => {
            setVersion(e.target.value);
            const selected = versions.data?.items.find(
              (v) => v.id === e.target.value,
            );
            if (selected) setLimits(versionLimits(selected.manifest));
          }}
        >
          <option value="">Choose a version</option>
          {agent &&
            versions.data?.items.map((v) => (
              <option key={v.id} value={v.id}>
                {v.id}
              </option>
            ))}
        </select>
      </label>
      {agent && versions.data?.next_cursor && (
        <button
          type="button"
          onClick={() => {
            setVc(versions.data!.next_cursor!);
            setVersion("");
          }}
        >
          Next versions
        </button>
      )}
      <Failure error={versions.error} retry={versions.retry} />
      <label>
        Existing session ID <span className="muted">· optional</span>
        <input
          value={session}
          onChange={(e) => setSession(e.target.value)}
          placeholder="Leave empty to create a new session"
          maxLength={128}
        />
      </label>
      <p className="hint">
        Existing sessions must be unassigned or bound to the chosen version.
        Compatibility is checked before submission.
      </p>
      <label>
        Task
        <textarea
          required
          maxLength={1000000}
          rows={5}
          value={task}
          onChange={(e) => setTask(e.target.value)}
          placeholder="Describe the task for your agent…"
        />
      </label>
      <LimitsFields
        value={limits}
        setValue={setLimits}
        ceiling={
          versions.data?.items.find((v) => v.id === version)
            ? versionLimits(
                versions.data.items.find((v) => v.id === version)!.manifest,
              )
            : undefined
        }
      />
      <p className="hint">
        Retries with the same task and configuration reuse the submission’s
        idempotency key.
      </p>
      <button
        className="primary"
        disabled={pending || !version || !task.trim()}
      >
        {pending ? "Launching…" : "Launch run →"}
      </button>
    </form>
  );
}
