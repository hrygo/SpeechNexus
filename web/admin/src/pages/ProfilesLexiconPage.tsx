import { useState } from "react";
import { PauseSplitVisualizer, type PauseSplitSegment } from "@speechnexus/shared";
import { ProfileHost } from "../profiles/ProfileHost";

const THRESHOLDS_MS = [250, 500, 800] as const;

const SAMPLE_SEGMENTS: readonly PauseSplitSegment[] = [
  {
    id: "seg-1",
    text: "各位同事下午好，开始本周语音平台例会。",
    startMs: 0,
    endMs: 2800,
    pauseAfterMs: 360,
  },
  {
    id: "seg-2",
    text: "首先核对生产推理节点的显存水位与健康探针。",
    startMs: 3160,
    endMs: 6400,
    pauseAfterMs: 640,
  },
  {
    id: "seg-3",
    text: "随后评审多音字发音词典修订的发布窗口。",
    startMs: 7040,
    endMs: 10200,
    pauseAfterMs: 920,
  },
  {
    id: "seg-4",
    text: "确认完毕后同步归档会议纪要与待办清单。",
    startMs: 11120,
    endMs: 14100,
    pauseAfterMs: 0,
  },
];

export function ProfilesLexiconPage() {
  const [thresholdMs, setThresholdMs] = useState<number>(500);

  return (
    <div className="admin-page-stack">
      <section className="admin-panel" aria-label="静音停顿切句阈值预览">
        <div className="admin-panel-header">
          <div>
            <h2 className="admin-section-title">静音停顿切句预览（非破坏性对比）</h2>
            <p className="admin-section-subtitle">
              用于评估不同 `vad_pause_threshold_ms` 参数对短句切分的影响；不修改任何已发布预设。
            </p>
          </div>
          <div className="admin-action-group" role="group" aria-label="候选静音停顿阈值">
            {THRESHOLDS_MS.map((value) => (
              <button
                key={value}
                type="button"
                className="admin-pill-btn"
                aria-pressed={thresholdMs === value}
                onClick={() => setThresholdMs(value)}
              >
                {value} ms
              </button>
            ))}
          </div>
        </div>

        <PauseSplitVisualizer thresholdMs={thresholdMs} segments={SAMPLE_SEGMENTS} />
      </section>

      <ProfileHost />
    </div>
  );
}

export function ProfilesInspector() {
  return (
    <>
      <section className="admin-inspector-section" aria-label="不可变修订发布治理">
        <h3 className="admin-inspector-heading">预设与发音词典治理规则</h3>
        <p className="admin-empty-hint">
          每次提交生成新的不可变草稿修订，需携带 `expected_latest_revision`
          防止并发覆盖；结果未知时仅允许使用原始 `Idempotency-Key` 重放核验。
        </p>
      </section>
      <section className="admin-inspector-section" aria-label="热同步范围说明">
        <h3 className="admin-inspector-heading">多节点热同步边界</h3>
        <p className="admin-empty-hint">
          发音词典与场景预设仅在发布并激活后进入公开目录；未发布草稿绝不影响在途实时流或批量任务。
        </p>
      </section>
    </>
  );
}
