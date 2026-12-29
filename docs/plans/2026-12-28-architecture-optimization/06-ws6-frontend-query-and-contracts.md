---
title: "分册 06（WS-6）：前端 TanStack Query 底座、实时音频隔离与校验器按需分包"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S4.4"
---

# 分册 06（WS-6）：前端 TanStack Query 底座、实时音频隔离与校验器按需分包

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S4.4](07-execution-playbook-and-rollback.md#s44)

## 1. 现状诊断与根因

`web/workbench/package.json` 与 `web/admin/package.json` 尚未引入 [整体技术方案](../../architecture/technical-blueprint.md) §8 规划的 TanStack Query，导致 `web/workbench/src/file-workflow/file-task-session.ts`（1,710 行）与 `web/workbench/src/books/RenderUnitPanel.tsx`（1,246 行）各自维护手写离线退避、SSE 续读与版本冲突恢复代码；同时 `packages/contracts/package.json` 虽已声明 33 个子路径 `exports`，但部分页面仍从根入口导入且同步解析大型 Ajv 运行时校验器。

## 2. 目标架构与契约设计

### 2.1 `web/shared` 统一查询缓存、单调水位守卫与两大超长模块重构拆分边界

- **精确版本锁定与规范五元组缓存键**：遵循 `pnpm-workspace.yaml` 既有精确版本锁定策略（适配 `pnpm 12` 锁文件年龄门禁），在 `catalog:` 精确锁定 `"@tanstack/react-query": 5.66.0`（不使用 `^` 浮动范围）并接入 `web/shared`、`web/workbench` 与 `web/admin`，在 `web/shared/src/query/queryKeys.ts` 统一缓存键元组 `[deploymentScope, workspaceId, resourceDomain, resourceId, pinnedRevision ?? "head"] as const`（其中 `deploymentScope` 为当前部署实例/API 源边界标识，`pinnedRevision` 为不可变历史修订号、未钉死时取可变最新头 `"head"`）。
- **持久 SSE 游标桥接器（`useDurableEventStream.ts`）**：在 `web/shared/src/query/useDurableEventStream.ts` 封装持久 SSE 游标桥接器（完整承接 `web/workbench/src/file-workflow/` 在 `#1373` 已落地的浏览器实测 SSE 续读基线：75 秒字节活性看门狗定时器、2/5/10 秒退避、`Last-Event-ID: <event_seq>` 续读、`online`/`visibilitychange` 唤醒及 `410 event_history_expired` 只读 GET 回源，不自动重发 `POST` 创建或修改命令）。
- **并发回源与 SSE 乱序防护**：统一经单调水位比较辅助函数写入任务快照——仅当输入数据的 `(revision, last_applied_event_seq)` 严格高于缓存当前水位时才更新缓存，阻止慢速 HTTP `GET` 响应回滚较新的 SSE 增量状态。
- **CAS 变更封装与两大千行模块拆分行数上限**：落地 `web/shared/src/query/useCasMutation.ts`（强制携带 `expected_revision` / `version`，对配额准入、音色发布、绑定切换与取消禁用未确认服务端版本的乐观更新）：将 `file-task-session.ts` 的查询与流续读抽离至 `web/workbench/src/file-workflow/useFileTaskQuery.ts` 与 `web/shared` 后使其收敛至 **`<= 500` 行**；将 `RenderUnitPanel.tsx` 的查询/CAS 逻辑与列表/详情视图分别拆至 `web/workbench/src/books/useRenderUnitQuery.ts`、`RenderUnitList.tsx`、`RenderUnitDetailCard.tsx`，使 `RenderUnitPanel.tsx` 收敛至 **`<= 600` 行**。

### 2.2 实时音频热路径物理隔离约束

麦克风采集、24 kHz PCM 环形缓冲、采样时钟推进、`playbackPeak` 计算与 [实时执行流契约](../../../contracts/internal/execution-stream.schema.json) `text_credit` 流控继续保持在独立的 `AudioWorklet` 与纯 TypeScript `RealtimeSessionController` 中，不进入 TanStack Query 缓存或 React 组件状态。

### 2.3 复用既有 33 个契约子路径并懒加载 Ajv 校验器

复用 `packages/contracts/package.json` 既有的 `./admin`、`./workbench`、`./realtime` 等 33 个子路径导出（补齐独立的 `./speech` 子路径并将消费端从根入口 `.` 迁至对应子路径），同时配合 `packages/contracts/scripts/generate-standalone-validators.mjs` 将大型 `*.validators.generated.mjs` 改为按路由/校验调用点动态 `import()` 分块加载（保持 `scripts/dev-env/scan-contract-imports.py` 与 `scripts/dev-env/validate-contract-consumers.mjs` 守卫通过）。

## 3. WS-6 验收判据与「注入即失败」反例

- **反例 1（断网、半开停滞与乱序回源防护）**：单测（`useDurableEventStream.test.ts`）与浏览器探针（`workbench-file-host-probe.mjs`）注入 3 秒断网、75 秒无字节半开 SSE 连接及延迟返回的旧序号 HTTP `GET` 响应，Workbench 文件流与有声书 `RenderUnitPanel` 页面以及 Admin 页面均保持最高事件水位不回退、自动恢复终态展示且 `POST` 创建请求计数为 `1`。
- **反例 2（双工音频播放不触发顶层组件重渲染）**：Chromium 双工探针（`workbench-realtime-duplex-probe.mjs`）连续播放 20+ 帧 24 kHz PCM 期间，断言工作台顶层 React 组件树不随音频帧到达触发重渲染，且 `AudioWorklet` 正常上报 `playbackPeak > 0`。
- **反例 3（根入口导入阻断与 Ajv 校验器按需分块校验）**：在 `web/` 任意源码注入 `from "@speechnexus/contracts"` 根入口导入时 `scan-contract-imports.py` 立即非零退出；构建产物分析断言 `*.validators.generated.mjs` 独立分块，未进入需运行时 schema 校验路由前首屏不加载该校验器 chunk。

[← 上一分册：WS-5 唤醒总线与版本化媒体管线](05-ws5-wakeup-admission-and-media.md) · [返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S4.4 实施规格](07-execution-playbook-and-rollback.md#s44) · [下一分册：14 刀 PR 实施与回退手册 →](07-execution-playbook-and-rollback.md)
