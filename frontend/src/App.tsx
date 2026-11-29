import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FirstVisitGuide } from "./components/FirstVisitGuide";
import { NewRun, type CreateFailure } from "./components/NewRun";
import type { ApprovalSnapshot } from "./components/PatchReview";
import { RunDetail, type RunActions } from "./components/RunDetail";
import { RunList } from "./components/RunList";
import { OperatorDialog, TopBar, type Connection } from "./components/TopBar";
import { ErrorLine, Icon, Spinner } from "./components/ui";
import { usePoll, useHashRun, useMediaQuery, useNow, useTheme } from "./hooks";
import { createApi } from "./lib/api.js";
import { createAuthEpoch, obsoleteAuthError } from "./lib/authEpoch.js";
import { createCatalogGeneration } from "./lib/importState.js";
import { connectInvitation, isSecureCredentialOrigin, sessionScope, validSession } from "./lib/sessionState.js";
import { createPendingRegistry, submitCreate } from "./lib/createGuard.js";
import { formatDemoCost } from "./lib/demoLabels";
import { formatClock } from "./lib/format.js";
import { describeError, stateLabel, TERMINAL, WORKING } from "./lib/labels.js";
import type { DemoStats, Health, Run, RunEvent, Task, TokenStatus, SessionInfo } from "./types";

type Described = ReturnType<typeof describeError> & { network?: boolean };

const isAbort = (error: unknown) => error instanceof Error && error.name === "AbortError";
const describe = (error: any): Described => ({ ...describeError(error), network: Boolean(error?.network) });

function newKey() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function sessionStorageOrNull() {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

export function App() {
  const [theme, cycleTheme] = useTheme();
  const narrow = useMediaQuery("(max-width: 959px)");
  const now = useNow(5000);

  // Operator token: React state only. Never written to storage, URL or cookies.
  const [token, setToken] = useState("");
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [sessionNotice, setSessionNotice] = useState("");
  const loginEpoch = useRef(createAuthEpoch());
  const anonymousRequest = useMemo(() => createApi({getToken: () => ""}), []);
  const tokenRef = useRef("");
  const authEpoch = useRef(createAuthEpoch());
  const onUnauthorized = useRef<(error: Described, path: string) => void>(() => {});
  const [tokenStatus, setTokenStatus] = useState<TokenStatus>("none");
  const [operatorOpen, setOperatorOpen] = useState(false);
  const [operatorCheck, setOperatorCheck] = useState<{checking:boolean;error:string|null}>({checking:false,error:null});

  const [connection, setConnection] = useState<Connection>({ online: true, lastOk: null, checking: true });
  const request = useMemo(() => {
    const base = createApi({ getToken: () => tokenRef.current });
    return async (path: string, options?: Parameters<typeof base>[1]) => {
      const epoch = authEpoch.current.capture();
      try {
        const data = await authEpoch.current.guard(epoch, () => base(path, options));
        if (options?.signal?.aborted) throw obsoleteAuthError();
        setConnection({ online: true, lastOk: Date.now(), checking: false });
        return data;
      } catch (error: any) {
        if (!authEpoch.current.isCurrent(epoch) || options?.signal?.aborted) throw obsoleteAuthError();
        if (error?.network) setConnection((c) => ({ ...c, online: false, checking: false }));
        else if (!isAbort(error)) setConnection({ online: true, lastOk: Date.now(), checking: false });
        if (error?.status === 401 || error?.code === "operator_not_configured") onUnauthorized.current(describe(error), path);
        throw error;
      }
    };
  }, []);

  const [health, setHealth] = useState<Health | null>(null);
  const [demoStats, setDemoStats] = useState<DemoStats | null>(null);
  const refreshHealth = usePoll(async (signal) => {
    try {
      const state: Health = await request("/api/health", { signal });
      setHealth(state);
      if (state.public_demo && state.curated_demo) {
        const stats = await anonymousRequest("/api/demo/stats", { signal });
        if (!signal.aborted) setDemoStats(stats);
      } else setDemoStats(null);
    } catch {
      if (!signal.aborted) setDemoStats(null);
    }
  }, 20000, [request, anonymousRequest]);

  const [tasks, setTasks] = useState<Task[] | null>(null);
  const taskCatalogGeneration = useRef(createCatalogGeneration());
  const importedTaskId = useRef<string | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const refreshTasks = usePoll(async (signal) => {
    const epoch = authEpoch.current.capture();
    const catalogGeneration = taskCatalogGeneration.current.capture();
    try {
      const data = await request("/api/tasks", { signal });
      authEpoch.current.assertCurrent(epoch);
      if (!taskCatalogGeneration.current.isCurrent(catalogGeneration)) return;
      const incoming = data.tasks as Task[];
      const pinned = incoming.find((task) => task.id === importedTaskId.current);
      setTasks(pinned ? [pinned, ...incoming.filter((task) => task.id !== pinned.id)] : incoming);
      setTasksError(null);
    } catch (error) {
      if (!isAbort(error) && taskCatalogGeneration.current.isCurrent(catalogGeneration)) setTasksError(describe(error).message);
    }
  }, tasks ? 15000 : 5000, [request, token, Boolean(tasks)]);
  const importedTask = (task: Task, expectedCredentialEpoch: number) => {
    if (!tokenRef.current || !authEpoch.current.isCurrent(expectedCredentialEpoch)) return false;
    taskCatalogGeneration.current.advance();
    importedTaskId.current = task.id;
    setTasks((current) => [task, ...(current ?? []).filter((entry) => entry.id !== task.id)]);
    setTasksError(null);
    setTokenStatus("accepted");
    select(null);
    refreshTasks();
    return true;
  };

  const [runs, setRuns] = useState<Run[] | null>(null);
  const [runsError, setRunsError] = useState<Described | null>(null);
  const anyWorking = runs?.some((run) => WORKING.has(run.state)) ?? false;
  const refreshRuns = usePoll(async (signal) => {
    const epoch = authEpoch.current.capture();
    try {
      const data = await request("/api/runs", { signal });
      authEpoch.current.assertCurrent(epoch);
      setRuns(data.runs);
      setRunsError(null);
    } catch (error: any) {
      if (isAbort(error) || !authEpoch.current.isCurrent(epoch)) return;
      setRunsError(describe(error));
      if (error?.status === 401) setRuns(null);
    }
  }, anyWorking ? 2500 : 6000, [request, token]);

  // Selected run and its incrementally fetched events.
  const [selectedId, select] = useHashRun();
  const [focusKey, setFocusKey] = useState(0);
  const [detail, setDetail] = useState<{ id: string | null; run: Run | null; events: RunEvent[]; error: Described | null }>(
    { id: null, run: null, events: [], error: null });
  const cursor = useRef<{ id: string | null; after: number }>({ id: null, after: 0 });
  if (detail.id !== selectedId) {
    cursor.current = { id: selectedId, after: 0 };
    setDetail({ id: selectedId, run: null, events: [], error: null });
  }
  const detailDelay = !selectedId ? null
    : detail.error && [401, 404].includes(detail.error.status) ? null
    : !detail.run ? 4000
    : WORKING.has(detail.run.state) ? 1500
    : TERMINAL.has(detail.run.state) ? null : 6000;
  const refreshDetail = usePoll(async (signal) => {
    const id = selectedId;
    const epoch = authEpoch.current.capture();
    if (!id) return;
    try {
      // Run first, then events: a terminal run's events are then complete when polling stops.
      const run: Run = await request(`/api/runs/${id}`, { signal });
      const fresh: RunEvent[] = [];
      let after = cursor.current.id === id ? cursor.current.after : 0;
      for (;;) {
        const { events } = await request(`/api/runs/${id}/events?after=${after}`, { signal });
        fresh.push(...events);
        if (events.length) after = events[events.length - 1].id;
        if (events.length < 1000) break;
      }
      authEpoch.current.assertCurrent(epoch);
      if (signal.aborted || cursor.current.id !== id) return;
      cursor.current.after = after;
      setDetail((prev) => prev.id !== id ? prev : {
        id,
        run,
        events: fresh.length ? [...prev.events, ...fresh.filter((e) => !prev.events.some((p) => p.id === e.id))] : prev.events,
        error: null,
      });
    } catch (error) {
      if (isAbort(error) || !authEpoch.current.isCurrent(epoch)) return;
      const described = describe(error);
      const denied = described.status === 401 || described.code === "operator_not_configured";
      if (denied && cursor.current.id === id) cursor.current.after = 0;
      setDetail((prev) => prev.id !== id ? prev : denied
        ? { id, run: null, events: [], error: described }
        : { ...prev, error: described });
    }
  }, detailDelay, [request, selectedId, token]);

  // Announce state changes of the selected run to assistive technology.
  const [announcement, setAnnouncement] = useState("");
  const lastState = useRef<string | null>(null);
  useEffect(() => {
    const run = detail.run;
    const key = run ? `${run.id}:${run.state}` : null;
    if (run && lastState.current && lastState.current !== key && lastState.current.startsWith(run.id)) {
      setAnnouncement(`运行状态：${stateLabel(run)}`);
    }
    lastState.current = key;
  }, [detail.run]);

  const applyRun = useCallback((run: Run) => {
    setDetail((prev) => prev.id === run.id ? { ...prev, run } : prev);
  }, []);

  const actions: RunActions = useMemo(() => ({
    approve: async (snapshot: ApprovalSnapshot) => {
      const ticket = authEpoch.current.capture();
      try {
        const updated = await request(`/api/runs/${snapshot.runId}/approve`, {
          method: "POST", body: { proposal_digest: snapshot.digest, expected_version: snapshot.version },
        });
        authEpoch.current.assertCurrent(ticket); applyRun(updated);
      } catch (error) {
        throw describe(error);
      } finally {
        refreshDetail();
        refreshRuns();
      }
    },
    cancel: async (run: Run) => {
      const ticket = authEpoch.current.capture();
      try {
        const updated = await request(`/api/runs/${run.id}/cancel`, { method: "POST" });
        authEpoch.current.assertCurrent(ticket); applyRun(updated);
      } catch (error) {
        throw describe(error);
      } finally {
        refreshDetail();
        refreshRuns();
      }
    },
    resume: async (run: Run, version: number) => {
      const ticket = authEpoch.current.capture();
      try {
        const updated = await request(`/api/runs/${run.id}/resume`, { method: "POST", body: { expected_version: version } });
        authEpoch.current.assertCurrent(ticket); applyRun(updated);
      } catch (error) {
        throw describe(error);
      } finally {
        refreshDetail();
        refreshRuns();
      }
    },
    download: async (run: Run) => {
      const ticket = authEpoch.current.capture();
      let report;
      try {
        report = await request(`/api/runs/${run.id}/report`);
        authEpoch.current.assertCurrent(ticket);
      } catch (error) {
        throw describe(error);
      }
      const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `patchtrail-report-${run.id}.json`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
    downloadFiles: async (run: Run) => {
      const ticket = authEpoch.current.capture();
      try {
        const files = await request(`/api/runs/${run.id}/files.zip`, { responseType: "blob" });
        authEpoch.current.assertCurrent(ticket);
        const url = URL.createObjectURL(files);
        const anchor = document.createElement("a");
        anchor.href = url; anchor.download = `patchtrail-${run.id}-files.zip`;
        document.body.append(anchor); anchor.click(); anchor.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) { throw describe(error); }
    },
    downloadPatch: async (run: Run) => {
      const ticket = authEpoch.current.capture();
      try {
        const patch = await request(`/api/runs/${run.id}/patch.diff`, { responseType: "text" });
        authEpoch.current.assertCurrent(ticket);
        const url = URL.createObjectURL(new Blob([patch], { type: "text/x-diff;charset=utf-8" }));
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = `patchtrail-${run.id}.diff`;
        anchor.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) { throw describe(error); }
    },
  }), [request, applyRun, refreshDetail, refreshRuns]);

  // Idempotent creation; see lib/createGuard.js.
  const pendingScope = sessionScope(session);
  const pendingRegistry = useMemo(() => createPendingRegistry(sessionStorageOrNull()), []);
  const store = pendingRegistry.forScope(pendingScope);
  const [pendingRecord, setPendingRecord] = useState({scope: pendingScope, value: store.get()});
  const pending = pendingRecord.scope === pendingScope && (!token || session) ? pendingRecord.value : null;
  useEffect(() => { setPendingRecord({scope:pendingScope,value:store.get()}); }, [store,pendingScope]);
  const [creating, setCreating] = useState(false);
  const [createFailure, setCreateFailure] = useState<CreateFailure | null>(null);
  const start = async (selection: { task_id: string; mode: "demo" | "live" | "curated"; preflight_id?: string }) => {
    if (creating || tokenRef.current && !session) return;
    const ticket = authEpoch.current.capture();
    setCreating(true);
    setCreateFailure(null);
    try {
      const { run } = await submitCreate({ store, request, selection, newKey });
      authEpoch.current.assertCurrent(ticket);
      if (run.mode === "live" && tokenRef.current) setTokenStatus("accepted");
      setFocusKey((k) => k + 1);
      select(run.id);
      refreshRuns();
    } catch (error: any) {
      if (isAbort(error) || !authEpoch.current.isCurrent(ticket)) return;
      setCreateFailure({ ...describe(error), outcome: error?.createOutcome ?? "unknown" });
      if (error?.code === "sandbox_unavailable" || error?.code === "model_not_configured") refreshHealth();
    } finally {
      if (authEpoch.current.isCurrent(ticket)) {
        setPendingRecord({scope:pendingScope,value:store.get()});
        setCreating(false);
      }
    }
  };

  // Clear every cached run on a credential boundary. This also covers private-demo
  // deployments, where demo records require the same operator credential as live.
  const clearRunCaches = (error: Described | null = null) => {
    importedTaskId.current = null;
    taskCatalogGeneration.current.advance();
    cursor.current = { id: selectedId, after: 0 };
    setDetail({ id: selectedId, run: null, events: [], error });
    setRuns(null);
    setRunsError(null);
    setTasks((current) => current?.filter((task) => !task.private) ?? null);
  };
  const discardSession = async (value: string) => {
    if (!value) return;
    const isolated = createApi({getToken: () => value});
    await isolated("/api/session", {method:"DELETE",signal:AbortSignal.timeout(15000)});
  };
  const replaceToken = (value: string, identity: SessionInfo | null = null) => {
    if (value.trim() && !isSecureCredentialOrigin(window.location.origin)) {
      setSessionNotice("请通过HTTPS访问后再连接凭据。"); return;
    }
    loginEpoch.current.advance();
    const previous = tokenRef.current;
    if (previous && previous !== value.trim()) void discardSession(previous).catch(() => {});
    const ticket = authEpoch.current.advance();
    tokenRef.current = value.trim();
    setToken(tokenRef.current);
    setSession(identity);
    setTokenStatus(tokenRef.current ? identity ? "accepted" : "unverified" : "none");
    setOperatorCheck({checking:Boolean(tokenRef.current) && !identity,error:null});
    setCreating(false);
    setSessionNotice("");
    clearRunCaches();
    setCreateFailure(null);
    setOperatorOpen(false);
    refreshHealth();
    refreshRuns();
    refreshDetail();
    refreshTasks();
    if (tokenRef.current) void verifyOperator(ticket);
  };
  const verifyOperator = async (ticket = authEpoch.current.capture()) => {
    if (!tokenRef.current || !authEpoch.current.isCurrent(ticket)) return;
    setTokenStatus("unverified");
    setOperatorCheck({checking:true,error:null});
    try {
      const identity = await request("/api/session");
      if (!validSession(identity)) throw new Error("会话身份未确认，请重新连接。");
      authEpoch.current.assertCurrent(ticket);
      if (!tokenRef.current) return;
      setSession(identity);
      setTokenStatus("accepted");
      setOperatorCheck({checking:false,error:null});
    } catch (error) {
      if (isAbort(error) || !authEpoch.current.isCurrent(ticket)) return;
      setTokenStatus("unverified");
      setOperatorCheck({checking:false,error:describe(error).message});
    }
  };
  const connectMember = async (invitation: string, apiKey: string) => {
    const ticket = loginEpoch.current.advance();
    const result = await connectInvitation({
      request:(path,options) => anonymousRequest(path,{...options,signal:AbortSignal.timeout(20000)}),
      invitation,apiKey,epochs:loginEpoch.current,ticket,discard:discardSession,origin:window.location.origin,
    });
    if (!loginEpoch.current.isCurrent(ticket)) { void discardSession(result.session_token).catch(() => {}); throw obsoleteAuthError(); }
    replaceToken(result.session_token,{role:"member",member_id:result.member_id,expires_at:result.expires_at,model:result.model});
  };
  const disconnect = async () => {
    const previous = tokenRef.current;
    const previousRole = session?.role;
    loginEpoch.current.advance();
    authEpoch.current.advance();
    tokenRef.current = ""; setToken(""); setSession(null); setTokenStatus("none");
    setOperatorCheck({checking:false,error:null}); setCreating(false); setCreateFailure(null);
    clearRunCaches(); select(null); setOperatorOpen(false);
    setSessionNotice("本页已断开，正在结束服务器会话…");
    const ticket = authEpoch.current.capture();
    try {
      await discardSession(previous);
      if (authEpoch.current.isCurrent(ticket)) setSessionNotice(previousRole === "operator"
        ? "本页操作令牌已清除。已启动的操作者运行会继续；需要停止时，请重新连接并取消运行。"
        : "已退出。服务器不会再为此会话发起新模型请求；已发出的请求仍可能完成并计费。");
    } catch (error: any) {
      if (authEpoch.current.isCurrent(ticket)) setSessionNotice(error?.status === 401
        ? "会话已失效，本页凭据已清除。"
        : previousRole === "operator" ? "本页操作令牌已清除，已有操作者运行可能继续。请检查连接与运行记录。"
        : "本页凭据已清除，但服务器退出结果未确认；已有运行仍可能继续到会话到期。请检查连接与运行记录。");
    }
  };
  useEffect(() => {
    if (!session?.expires_at) return;
    const timer = window.setTimeout(() => { void disconnect(); }, Math.max(0, session.expires_at * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [session?.expires_at]);
  onUnauthorized.current = (error, path) => {
    if (tokenRef.current) {
      authEpoch.current.advance();
      tokenRef.current = "";
      setToken("");
      setSession(null);
      setCreating(false);
      setTokenStatus("rejected");
      setOperatorCheck({checking:false,error:error.message});
      clearRunCaches(error);
    } else if (health?.public_demo === false) {
      clearRunCaches(error);
    } else if (selectedId && path.startsWith(`/api/runs/${selectedId}`)) {
      // An anonymous live-detail denial must not erase a concurrent public list.
      cursor.current = { id: selectedId, after: 0 };
      setDetail({ id: selectedId, run: null, events: [], error });
    }
  };

  const chooseRun = (id: string) => {
    if (narrow) setFocusKey((k) => k + 1);
    select(id);
  };

  const mainRef = useRef<HTMLElement>(null);
  const view = narrow && selectedId ? "detail" : "list";

  return (
    <div className="app" data-view={view}>
      <a className="skip-link" href="#run-heading" onClick={(event) => { event.preventDefault(); mainRef.current?.focus(); }}>跳到运行详情</a>
      <TopBar health={health} connection={connection} tokenStatus={tokenStatus} onOperator={() => setOperatorOpen(true)} session={session}
        theme={theme} onTheme={cycleTheme} />
      {health?.design_harness && (
        <div className="banner banner-harness" role="note">
          <Icon name="alert" size={16} />
          <p><strong>设计测试环境，不是证据。</strong>假 runner：未启动容器、未执行代码；live 未配置模型密钥。<span className="mono-note">{health.design_harness}</span></p>
        </div>
      )}
      {!connection.online && (
        <div className="banner banner-offline" role="alert">
          <Icon name="wifi" size={16} />
          <p><strong>无法连接 PatchTrail 服务。</strong>页面显示上次同步的数据（{formatClock(connection.lastOk)}），正在自动重试。</p>
          <button type="button" className="button" onClick={() => { refreshHealth(); refreshRuns(); refreshDetail(); }}>立即重试</button>
        </div>
      )}
      {sessionNotice && <div className="banner" role="status"><Icon name="info" size={16}/><p>{sessionNotice}</p></div>}
      <div className="shell">
        <aside className="sidebar" aria-label="新建与最近运行">
          <NewRun tasks={tasks} tasksError={tasksError} health={health} online={connection.online} token={token}
            tokenStatus={tokenStatus} session={session} pending={pending} busy={creating} failure={createFailure} onStart={start}
            onOperator={() => setOperatorOpen(true)} request={request} credentialEpoch={authEpoch.current.capture()} isCredentialCurrent={(epoch) => authEpoch.current.isCurrent(epoch)} onImported={importedTask}
            operatorCheck={operatorCheck} onVerifyOperator={() => { void verifyOperator(); }} />
          {demoStats?.usage && demoStats.real_runs !== null && <section className="panel" aria-label="公开模型演示累计用量">
            <h2 className="panel-title">公开模型演示记录</h2>
            <p>{demoStats.real_runs} 次运行 · {demoStats.passed_runs} 次通过测试{demoStats.pass_rate != null && `（${(100 * demoStats.pass_rate).toFixed(1)}%）`}</p>
            <p className="small muted">{demoStats.usage.calls} 次模型请求 · 已确认用量估价 {formatDemoCost(demoStats.usage.estimated_yuan)}{demoStats.usage.unknown_calls > 0 && ` · ${demoStats.usage.unknown_calls} 次待核对`}</p>
          </section>}
          <RunList runs={runs && detail.run ? runs.map((run) => run.id === detail.run!.id && detail.run!.version > run.version ? detail.run! : run) : runs} error={runsError} tasks={tasks} selectedId={selectedId} onSelect={chooseRun}
            tokenStatus={tokenStatus} publicDemo={health?.public_demo} now={now} onOperator={() => setOperatorOpen(true)} />
        </aside>
        <main className="main" ref={mainRef} tabIndex={-1} aria-label="运行详情">
          <FirstVisitGuide onClose={() => mainRef.current?.focus({ preventScroll: true })} />
          {narrow && selectedId && (
            <button type="button" className="back-button" onClick={() => select(null)}>
              <Icon name="back" size={16} />全部运行
            </button>
          )}
          {!selectedId ? <Overview onDemo={() => { const demo = tasks?.find((task) => !task.private); if (demo) void start({task_id:demo.id,mode:"demo"}); }} demoDisabled={creating || Boolean(pending) || !tasks?.some((task) => !task.private) || !health?.container_available || health?.public_demo === false} onConnect={() => setOperatorOpen(true)} /> : detail.run ? (
            <RunDetail onScripted={(creating || pending || token) ? undefined : start} run={detail.run} events={detail.events} error={detail.error} tasks={tasks} health={health}
              now={now} actions={actions} focusKey={focusKey} />
          ) : detail.error ? (
            <DetailError error={detail.error} id={selectedId} onOperator={() => setOperatorOpen(true)} onRetry={refreshDetail} />
          ) : (
            <div className="detail-loading"><Spinner label="正在读取运行" /> 正在读取运行 <code>{selectedId.slice(0, 8)}</code>…</div>
          )}
        </main>
      </div>
      <footer className="footer">
        <span>PatchTrail {health ? `v${health.version}` : ""}</span>
        <span>脚本运行时检查、真实模型效果与人工验收分别记录；不代表通用修复准确率。</span>
        <span>API 契约 <code>/api/openapi.json</code></span>
      </footer>
      <div className="sr-only" role="status" aria-live="polite">{announcement}</div>
      <OperatorDialog open={operatorOpen} onClose={() => { loginEpoch.current.advance(); setOperatorOpen(false); }} token={token} tokenStatus={tokenStatus} health={health}
        session={session} onConnect={connectMember} onSave={replaceToken}
        onClear={() => { void disconnect(); }} />
    </div>
  );
}

function DetailError({ error, id, onOperator, onRetry }: { error: Described; id: string; onOperator: () => void; onRetry: () => void }) {
  if (error.status === 401) {
    return (
      <div className="detail-state">
        <Icon name="lock" size={28} />
        <h2>请连接后查看这次运行</h2>
        <p>真实运行的详情、事件和报告只属于创建它的成员或原操作者。会话凭据只保存在本页内存。</p>
        <button type="button" className="button button-primary" onClick={onOperator}>连接访问</button>
      </div>
    );
  }
  if (error.status === 404) {
    return (
      <div className="detail-state">
        <Icon name="search" size={28} />
        <h2>找不到运行 <code>{id.slice(0, 12)}</code></h2>
        <p>它可能属于另一个数据目录，或者链接有误。</p>
      </div>
    );
  }
  return (
    <div className="detail-state">
      <ErrorLine error={error} />
      <button type="button" className="button" onClick={onRetry}>重试</button>
    </div>
  );
}

function Overview({onDemo,demoDisabled,onConnect}: {onDemo:()=>void;demoDisabled:boolean;onConnect:()=>void}) {
  return (
    <div className="overview">
      <p className="eyebrow">小型 Python 项目 · 自带 DeepSeek Key</p>
      <h1>把失败测试，变成经过验证的修复文件。</h1>
      <p className="lede">上传源码、测试和问题描述，先免费检查能否复现，再让模型提出修复。你审阅后运行固定测试，通过即可下载改好的文件。</p>
      <div className="overview-actions">
        <button type="button" className="button button-primary" onClick={onDemo} disabled={demoDisabled}><Icon name="play" size={16}/>一键体验脚本演示</button>
        <button type="button" className="button" onClick={onConnect}><Icon name="lock" size={16}/>连接我的 Key</button>
      </div>
      <p className="small muted">公开演示使用预置动作与修复，不调用模型；测试仍由容器执行。</p>
      <ol className="flow">
        <li><span className="flow-n">1</span><div><strong>准备问题，先做预检</strong><p>选择源码与测试，填写期望行为。预检只运行固定测试，缺依赖或没有失败测试时不会调用模型。</p></div></li>
        <li><span className="flow-n">2</span><div><strong>确认调用，审阅修改</strong><p>使用你的 DeepSeek Key；只在单独确认后发送任务代码。模型提出补丁后暂停，等待你审阅。</p></div></li>
        <li><span className="flow-n">3</span><div><strong>验证通过，下载文件</strong><p>在新副本中验证准确的补丁。通过后下载修复文件，按原目录应用到对应版本。</p></div></li>
      </ol>
      <div className="boundaries">
        <h2>适合什么任务</h2>
        <p>带有可复现失败测试的小型 Python 项目，使用标准库或固定 pytest 环境。最多200个文本文件、2 MiB、3个可修改源码文件；不自动安装依赖或拉取远程仓库。</p>
        <ul>
          <li>成员的私有项目使用自己的模型账户。公开模型演示使用本站的每日预算。</li>
          <li>连接、导入和预检不调用模型。退出或过期后停止新模型请求，已发出的请求仍可能完成并计费。</li>
          <li>结果只覆盖选定的固定测试；脚本演示、真实模型效果和人工验收分别记录。</li>
        </ul>
      </div>
    </div>
  );
}
