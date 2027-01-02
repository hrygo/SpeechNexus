import {
  useCallback,
  useId,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import {
  WorkbenchResponseError,
  type Contracts,
  type WorkbenchClient,
} from "../manuscripts/workbench-client";

export type KnowledgeScope = Contracts["GroundedAssistantTurn"]["knowledge_scopes"][number];

const SCOPE_LABELS: Record<KnowledgeScope, string> = {
  project_transcripts: "项目转写校对稿",
  sealed_meetings: "已封存会议纪要",
  pronunciation_lexicon: "企业发音词典规范",
};

const CITATION_SOURCE_LABELS: Record<
  Contracts["GroundedAssistantTurn"]["citations"][number]["source_kind"],
  string
> = {
  transcript: "转写稿溯源",
  meeting: "封存纪要溯源",
  lexicon: "发音词典溯源",
};

let keyCounter = 0;

function makeKey(prefix: string): string {
  const random =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replaceAll("-", "")
      : `${Date.now()}-${++keyCounter}`;
  return `${prefix}-${random}`.slice(0, 64);
}

export interface IntranetAssistantPageProps {
  workbench: WorkbenchClient;
  projectId: string;
  voiceId: string;
  voiceRevision: string;
  scopes: readonly KnowledgeScope[];
  turns: readonly Contracts["GroundedAssistantTurn"][];
  onTurnAdded: (turn: Contracts["GroundedAssistantTurn"]) => void;
  onTurnUpdated: (turn: Contracts["GroundedAssistantTurn"]) => void;
  onHandoffToDubbing?: (detail: Contracts["DubbingScriptDetail"]) => void;
  children?: ReactNode;
}

/**
 * Screen 17: Intranet Voice Assistant Stage.
 * Enforces strict intranet isolation banner, dual-source grounded citations,
 * IME-safe input composer, VAD resonance / barge-in cancel, and 1-click handoff to Dubbing Studio (11).
 */
export function IntranetAssistantPage({
  workbench,
  projectId,
  voiceId,
  voiceRevision,
  scopes,
  turns,
  onTurnAdded,
  onTurnUpdated,
  onHandoffToDubbing,
  children,
}: IntranetAssistantPageProps) {
  const [prompt, setPrompt] = useState("");
  const [vadState, setVadState] = useState<"idle" | "listening" | "speaking">("idle");
  const [busy, setBusy] = useState(false);
  const [handoffTurnId, setHandoffTurnId] = useState<string | null>(null);
  const [statusText, setStatusText] = useState<string | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);
  const lastCompositionEndRef = useRef<number | null>(null);
  const promptInputId = useId();

  const activeTurn = turns.find(
    (entry) => entry.turn.status === "queued" || entry.turn.status === "running",
  );
  const canSubmit =
    !busy &&
    projectId.trim().length > 0 &&
    voiceId.trim().length > 0 &&
    voiceRevision.trim().length > 0 &&
    prompt.trim().length > 0;
  const canBargeIn = !busy && activeTurn !== undefined;

  const submitGroundedQuestion = useCallback(async () => {
    // Second-layer application guard: blocks submission even when DOM disabled attribute is removed.
    if (!canSubmit) return;
    setBusy(true);
    setErrorText(null);
    setStatusText(null);
    setVadState("speaking");
    try {
      const created = await workbench.createGroundedAssistantTurn(
        projectId.trim(),
        {
          input_text: prompt.trim(),
          voice: { id: voiceId.trim(), revision: voiceRevision.trim() },
          ...(scopes.length > 0 ? { knowledge_scopes: [...scopes] } : {}),
        },
        makeKey("grounded-turn"),
      );
      onTurnAdded(created);
      setPrompt("");
      setStatusText(
        `已提交内网溯源问答（回合 ${created.turn.id}），命中 ${created.citations.length} 条本地引用。`,
      );
    } catch (error) {
      setVadState("idle");
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `提交内网问答失败（${error.status} · ${error.code}）：${error.message}`
          : "内网智能助手服务暂未启用或不可达；绝不回退公有云。",
      );
    } finally {
      setBusy(false);
    }
  }, [canSubmit, onTurnAdded, projectId, prompt, scopes, voiceId, voiceRevision, workbench]);

  const handleBargeIn = useCallback(async () => {
    // Second-layer application guard.
    if (!canBargeIn || !activeTurn) return;
    setBusy(true);
    setErrorText(null);
    try {
      const cancelled = await workbench.cancelAssistantTurn(
        activeTurn.turn.id,
        makeKey("barge-in"),
      );
      onTurnUpdated({ ...activeTurn, turn: cancelled });
      setVadState("listening");
      setStatusText(`已通过 VAD 打断（Barge-in）中止在途回合 ${cancelled.id}。`);
    } catch (error) {
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `打断请求被拒绝（${error.status} · ${error.code}）：${error.message}`
          : "中止在途问答失败。",
      );
    } finally {
      setBusy(false);
    }
  }, [activeTurn, canBargeIn, onTurnUpdated, workbench]);

  const handleHandoff = useCallback(
    async (entry: Contracts["GroundedAssistantTurn"]) => {
      const readyForHandoff =
        entry.turn.status === "succeeded" &&
        typeof entry.turn.output_text === "string" &&
        entry.turn.output_text.trim().length > 0 &&
        handoffTurnId === null;
      // Second-layer application guard.
      if (!readyForHandoff) return;
      setHandoffTurnId(entry.turn.id);
      setErrorText(null);
      try {
        const detail = await workbench.handoffAssistantTurnToDubbing(
          entry.turn.id,
          {
            title: `内网助手草稿 · ${entry.turn.id}`,
            default_model: "tts-quality",
            model_binding: { id: "tts-quality", revision: "1" },
          },
          makeKey("handoff"),
        );
        setStatusText(`已将回合 ${entry.turn.id} 转交至配音台脚本 ${detail.script.id}。`);
        onHandoffToDubbing?.(detail);
      } catch (error) {
        setErrorText(
          error instanceof WorkbenchResponseError
            ? `转交配音台失败（${error.status} · ${error.code}）：${error.message}`
            : "转交配音台失败，请确认脚本服务状态。",
        );
      } finally {
        setHandoffTurnId(null);
      }
    },
    [handoffTurnId, onHandoffToDubbing, workbench],
  );

  function handleFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void submitGroundedQuestion();
  }

  function handlePromptKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey) return;
    event.preventDefault();
    if (event.nativeEvent.isComposing) return;
    if (
      lastCompositionEndRef.current !== null &&
      Math.abs(event.timeStamp - lastCompositionEndRef.current) < 50
    ) {
      return;
    }
    void submitGroundedQuestion();
  }

  return (
    <div className="wb-page-stack">
      <div className="wb-isolation-banner" role="note" aria-label="严格内网隔离声明">
        <strong>严格内网隔离 · 仅使用服务端配置模型 · 零公网回退</strong>
        <span>
          问答上下文严格限定于本部署的转写稿、封存纪要与发音词典；客户端不能指定任意外部端点。
        </span>
      </div>

      <section className="wb-panel" aria-label="内网双源溯源智能问答对话流">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">双源溯源智能语音问答</h2>
            <p className="wb-section-subtitle">
              所有回答均标注本部署内网来源引用，并支持将定稿回复一键转交至「配音台（11）」精修。
            </p>
          </div>
          <div className="wb-vad-cluster" role="group" aria-label="VAD 共振状态与打断控制">
            <span className="wb-vad-orb" data-vad={vadState} aria-hidden="true" />
            <span className="wb-mono-meta">
              VAD：
              {vadState === "speaking" ? "播报中" : vadState === "listening" ? "待命拾音" : "静默"}
            </span>
            <button
              type="button"
              className="wb-secondary-btn"
              disabled={!canBargeIn}
              onClick={() => void handleBargeIn()}
            >
              语音打断（Barge-in）
            </button>
          </div>
        </div>

        <div className="wb-chat-feed" role="log" aria-live="polite" aria-label="内网问答历史记录">
          {turns.length === 0 ? (
            <p className="wb-empty-hint">
              尚无溯源问答回合；在右侧确认目标项目、固定音色与知识源范围后，在下方输入问题显式发起。
            </p>
          ) : (
            turns.map((entry) => {
              const canHandoff =
                entry.turn.status === "succeeded" &&
                typeof entry.turn.output_text === "string" &&
                entry.turn.output_text.trim().length > 0 &&
                handoffTurnId === null;
              return (
                <article key={entry.turn.id} className="wb-chat-turn">
                  <div className="wb-work-head">
                    <strong>提问：{entry.turn.input_text}</strong>
                    <span className="wb-tag-pill">{entry.turn.status}</span>
                  </div>
                  <p className="wb-chat-answer">
                    {entry.turn.output_text ?? "回合已入队或正在内网推理中…"}
                  </p>
                  {entry.citations.length > 0 ? (
                    <div className="wb-citation-list" role="group" aria-label="本回合内网溯源引用">
                      {entry.citations.map((cite) => (
                        <div
                          key={`${cite.source_kind}-${cite.resource_id}-${cite.timestamp_ms ?? "na"}`}
                          className="wb-citation-chip"
                        >
                          <span className="wb-tag-pill">
                            {CITATION_SOURCE_LABELS[cite.source_kind]}
                          </span>
                          <strong>{cite.title}</strong>
                          <span className="wb-empty-hint">{cite.snippet}</span>
                        </div>
                      ))}
                    </div>
                  ) : null}
                  <div className="wb-action-group">
                    <button
                      type="button"
                      className="wb-voice-btn"
                      disabled={!canHandoff}
                      onClick={() => void handleHandoff(entry)}
                    >
                      转交配音台（11）
                    </button>
                  </div>
                </article>
              );
            })
          )}
        </div>

        <form className="wb-chat-composer" onSubmit={handleFormSubmit}>
          <label className="wb-field-label" htmlFor={promptInputId}>
            内网语音问答输入（Enter 提交，Shift+Enter 换行）
            <textarea
              id={promptInputId}
              rows={2}
              className="wb-field-textarea"
              placeholder="例如：汇总本季度评审会议中已确认的显存预算决议，并生成一段 60 秒晨会播报稿…"
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
              onCompositionEnd={(event) => {
                lastCompositionEndRef.current = event.timeStamp;
              }}
              onKeyDown={handlePromptKeyDown}
            />
          </label>
          <div className="wb-action-group">
            <button
              type="submit"
              className="wb-primary-btn"
              disabled={!canSubmit}
              onClick={(event) => {
                event?.preventDefault?.();
                void submitGroundedQuestion();
              }}
            >
              提交内网溯源问答
            </button>
          </div>
        </form>

        {statusText ? (
          <p role="status" className="wb-status-box">
            {statusText}
          </p>
        ) : null}
        {errorText ? (
          <p role="alert" className="wb-error-box">
            {errorText}
          </p>
        ) : null}
      </section>

      <section className="wb-panel" aria-label="生产助手会话与恢复控制">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">内网助手持久会话与原键恢复</h2>
            <p className="wb-section-subtitle">
              未启用内网 LLM 时保持诚实不可用态；已提交回合保留原键恢复与显式取消。
            </p>
          </div>
        </div>
        {children}
      </section>
    </div>
  );
}

export interface IntranetAssistantInspectorProps {
  projectId: string;
  onProjectIdChange: (next: string) => void;
  voiceId: string;
  onVoiceIdChange: (next: string) => void;
  voiceRevision: string;
  onVoiceRevisionChange: (next: string) => void;
  scopes: readonly KnowledgeScope[];
  onToggleScope: (scope: KnowledgeScope) => void;
}

export function IntranetAssistantInspector({
  projectId,
  onProjectIdChange,
  voiceId,
  onVoiceIdChange,
  voiceRevision,
  onVoiceRevisionChange,
  scopes,
  onToggleScope,
}: IntranetAssistantInspectorProps) {
  const projectInputId = useId();
  const voiceInputId = useId();
  const revisionInputId = useId();

  return (
    <section className="wb-inspector-section" aria-label="内网知识源范围与隔离配置">
      <h3 className="wb-inspector-heading">严格内网隔离边界与知识源</h3>
      <p className="wb-empty-hint">
        助手仅消费服务端配置的内网模型与本部署音频资产，客户端无法指定外部端点。
      </p>

      <label className="wb-field-label" htmlFor={projectInputId}>
        目标项目编号
        <input
          id={projectInputId}
          type="text"
          className="wb-field-input"
          placeholder="例如 project-demo"
          value={projectId}
          onChange={(event) => onProjectIdChange(event.target.value)}
        />
      </label>

      <label className="wb-field-label" htmlFor={voiceInputId}>
        固定播报音色编号
        <input
          id={voiceInputId}
          type="text"
          className="wb-field-input"
          placeholder="例如 voice-broadcast-cn"
          value={voiceId}
          onChange={(event) => onVoiceIdChange(event.target.value)}
        />
      </label>

      <label className="wb-field-label" htmlFor={revisionInputId}>
        音色不可变版本
        <input
          id={revisionInputId}
          type="text"
          className="wb-field-input"
          placeholder="例如 1"
          value={voiceRevision}
          onChange={(event) => onVoiceRevisionChange(event.target.value)}
        />
      </label>

      <fieldset className="wb-scope-fieldset">
        <legend className="wb-card-title">限定本部署知识源范围</legend>
        {(["project_transcripts", "sealed_meetings", "pronunciation_lexicon"] as const).map(
          (scope) => (
            <label key={scope} className="wb-checkbox-row">
              <input
                type="checkbox"
                checked={scopes.includes(scope)}
                onChange={() => onToggleScope(scope)}
              />
              <span>{SCOPE_LABELS[scope]}</span>
            </label>
          ),
        )}
      </fieldset>
    </section>
  );
}
