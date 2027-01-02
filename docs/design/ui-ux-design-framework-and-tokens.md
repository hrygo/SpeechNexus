# SpeechNexus UI/UX 设计框架与设计 Token 系统

> **落地与目标边界说明**：
> - **已落地实现（`web/shared`）**：明亮企业浅色画布、结构蓝 + 温润声学琥珀双强调色、三档模型标识色、深色自适应伴随主题、三层设计 Token 注册表（`web/shared/src/tokens/tokens.json`、`web/shared/src/tokens/index.ts`、`web/shared/src/ui/styles.css`）、`AppShell` / `BrandMark` / `CapabilityCard` 共享组件、独立静态品牌 SVG 与 6 条 CI 静态门禁。
> - **目标规范边界**：交互骨架、12 项高可视化声学/遥测公共组件及双端 15 屏详细设计见[企业级双端 UI 详细设计规范](speechnexus-ui-detailed-design.md)；目标设计不表示对应页面或后端能力已经接入，实际状态以代码、机器契约与[交付矩阵](../plans/delivery-tracking.md)为准。
> - **注册表格式边界**：`tokens.json` 使用 `$type` / `$value` 保存 CSS 字符串，而非完整 DTCG 交换格式；校验器不支持 `$ref`、`$extends` 或花括号别名，不能直接当作通用 DTCG 制品导入。

---

## 1. 概述与核心定位

SpeechNexus 是企业级自部署语音服务底座与智能语音工作台；各部署单元的平台要求见[部署单元规划](../architecture/deployment-units.md)。产品包含两大独立 Web 入口：
- **平台管理中心（`AdminUI`，`/admin`）**：面向服务与模型维护者，聚焦「运行事实管理与可观测性」，提供集群节点拓扑、黄金信号与 SLO 监控、三档模型组合绑定、工作区预算治理、场景预设词典及任务对账恢复。
- **智能语音工作台（`/workbench`）**：面向最终业务使用者，聚焦「企业级声学创作与会议协作」，提供录音转写多轨校对、分段式广播级配音、音色设计与克隆工坊、共享音色库不可变版本管理、实时会议悬浮字幕、会议助手与受控内网语音问答助手。

---

## 2. 核心视觉与交互设计基线

### 2.1 明亮企业浅色主调与双强调色声学语言
- **明亮冷灰白默认画布（Bright Enterprise Light）**：默认采用低疲劳冷灰白画布（`#f5f8fc`）承载纯白功能卡片（`#ffffff`）与 `1px` 细边框（`#dde4ec`），替代沉重阴影与纯暗压抑底色，适合长时间语音听审与运维巡检。
- **双强调色职责分流**：
  - **结构蓝（`#003584` / `#0c59a8`）**：承担品牌主色、品质档模型、管理端导航、结构化数据表格与键盘焦点定位；
  - **温润声学琥珀（`#d97706` / `#f59e0b`，浅色小号文字配 `#92400e`）**：承担音色设计、音色克隆、分段配音主操作与 TTS 声波高亮。
- **高对比度深色自适应伴随主题（Slate Dark）**：系统深色偏好在根元素未指定 `data-theme="light"` 时自动生效，`:root[data-theme="dark"]` 支持显式切换；所有亮/暗主题与强对比度模式均须通过真实浏览器 21 对语义对比度（≥ 4.5:1）、像素级渐变/毛玻璃采样与焦点环对比度（≥ 3.0:1）校验。
- **深曜石高对比悬浮字幕带**：实时会议字幕预览采用 `.nexus-caption-glass`（`rgba(15, 23, 42, 0.95)` 配纯白终稿与暖琥珀实时流），确保在任意桌面内容上方维持 > 14:1 可读性。

### 2.2 标高层次与微材质
- **清晰扁平标高**：以表层色阶与 `1px` 细边框建立 4 级视觉秩序：
  - `Level 0 (Canvas)`：`--bg-page`（`#f5f8fc`）底层工作区基底；
  - `Level 1 (Pedestal / Recessed)`：`--bg-surface`（`#eef4fb`）与 `--bg-surface-recessed`（`#f1f5f9`）表头、控制槽与次级面板；
  - `Level 2 (Surface)`：`--bg-surface-raised`（`#ffffff`）数据卡片、分段编辑器与右侧检查器；
  - `Level 3 (Glass / Overlay)`：`--bg-surface-glass` 与 `.nexus-caption-glass`，并严格提供 `@media (prefers-reduced-transparency)` 降级回退。

### 2.3 人机工效与跨平台快捷键
- **高密度图形优先**：优先用内联 SVG 声波、14 柱 VU 电平表、多说话人 DAW 时间轴、显存环形标尺与 SLO 趋势微图表达状态，避免纯文字墙与机械垂直拉伸空洞。
- **跨平台实体键帽**：统一使用 `Ctrl K`（全局检索）、`Alt I`（详情面板开关）、`Ctrl Enter`（提交生成/合成）、`Space`（播放/暂停或按住说话）、`J / L`（回退/快进 3 秒），不依赖特定操作系统符号。
- **自适应折叠与常驻传输坞**：标准桌面工作站以 `1440×1024` 为基准，`< 1280px` 收起右侧检查器，`< 1024px` 左侧导航折叠为图标轨；工作台底部固定 `48px` 声波试听与倍速传输坞。

### 2.4 声学原生交互范式
- **多阶转写文本流**：实时流区分定稿词（`--karaoke-stable`）、推测修订词（`--karaoke-speculative`）与低置信度复核词（琥珀标记）。
- **同步双态声波**：未播放轨道采用低对比度底色（`--waveform-unplayed`），已播轨道注入对应端主强调色（`--waveform-played`），支持区间裁剪与非破坏性 A/B 盲测试听对比。

---

## 3. SpeechNexus 品牌特点与架构边界融合

### 3.1 品牌核心理念：SpeechNexus · 声枢（Acoustic Hub）
“Nexus（声枢）”象征模型与引擎的交汇点、标准与增强协议的枢纽、机器智能与声学工程的连结。品牌体系定名为 **SpeechNexus（中文品牌名：声枢）**，配定中文标语“**自部署的语音服务与创作中枢**”与英文标语“*Self-Hosted Speech Engine & Studio*”。

图形标志（`BrandMark`）采用 **声波轨道环（Acoustic Orbital Ring）**：在 `36×36` 深岩蓝圆角方框（Squircle）内，以 `-35°` 开口谐振环包裹 5 柱对称圆角脉冲声波，并在右上轨道豁口处布置拓扑卫星节点。矢量品牌资产由以下文件统一承载：
- `web/shared/src/assets/brand-mark.svg`：主品牌声枢徽标（结构蓝至温润声学琥珀双强调轨道）；
- `web/shared/src/assets/brand-banner.svg`：横版品牌字标与 Slogan 组合头图；
- `web/admin/public/favicon.svg` 与 `web/workbench/public/favicon.svg`：两个入口分别匹配结构蓝与结构蓝/琥珀双强调色的独立站点图标。

应用外壳实际使用 `web/shared/src/ui/brand-mark.tsx` 绘制可随入口主题变化的徽标；上述 SVG 是独立静态资产并由 `web/shared/design-token-exceptions.json` 以 SHA-256 哈希钉扎，修改品牌图形时须同步核对组件、静态资产与校验哈希。

SpeechNexus 采用 **“同根双面，结构与声学分色”** 的双端主题映射：

| 产品面 | 定位与意向 | 主题识别 | 强调色 Token | 界面氛围 |
| :--- | :--- | :--- | :--- | :--- |
| **AdminUI** | **企业级舰队与可观测性中心** | `data-tone="admin"` | **结构蓝**<br>Light: `--nexus-color-structural-primary` (`#003584`)<br>Dark: `--nexus-color-structural-dark` (`#93c5fd`) | 冷静严谨、高密度拓扑与黄金信号遥测、清晰安全边界 |
| **语音工作台** | **企业级智能声学工坊** | `data-tone="workbench"` | **温润声学琥珀（辅以结构蓝骨架）**<br>Light: `--nexus-color-voice-primary` (`#d97706`) / 文本 `--nexus-color-voice-text` (`#92400e`)<br>Dark: `--nexus-color-voice-dark` (`#fcd34d`) | 明亮专注、高可视声波与多轨校对、温暖直观的创作反馈 |

### 3.2 架构红线与设计真实性约束（硬性规则）
SpeechNexus 的架构原则在 UI/UX 层面必须得到 100% 忠实表达，绝不允许通过视觉包装掩盖系统真实状态：

1. **三态真实性原则（Strict Tri-State Honesty）**：
   - 界面功能与卡片必须显式标识三种受控状态：
     - `ready`（基础就绪）：运行时、接口及底层实现已联通并可复现运行；
     - `contract`（契约已交付）：公共/内部协议已冻结并通过验证，后端路由或引擎尚未对接；
     - `planned`（后续阶段）：规划演进能力，当前不加载虚假交互。
   - **严禁伪造状态**：不得使用随机数或静态写死指标冒充真实 GPU 占用、实时并发或延迟遥测。
2. **共享部署无假私有原则（Shared Deployment Transparency）**：
   - 首期无多租户、无角色权限、无登录体系，所有数据在当前部署内共享。
   - 界面常驻「共享部署」说明，严禁出现 `仅自己可见`、`私有空间`、`个人专属`、`仅管理员可见`、`仅管理员可操作` 等误导性文案。
3. **内容不出网保障原则（Air-Gapped & On-Premises Assurance）**：
   - 前端静态资源 100% 本地化，零外部字体、脚本或样式表请求；
   - 明确提示工作台内网 LLM 默认关闭且仅由服务端配置合规内网端点，禁止客户端指定任意公网 URL。

当前 `CapabilityCard` 只展示调用方传入的状态，不自行验证实现或部署。Admin 诊断页将服务端 `available`、`unavailable`、`disabled` 分别映射为 `ready`、`contract`、`planned`：这里的 `contract` 与 `planned` 也可能表示当前部署依赖不可用或能力未启用，并非自动证明契约交付阶段或产品排期；无法识别的服务端状态同样以 `planned` 样式展示并在描述中标明未知。当前共享 `AppShell` 静态展示「本地离线 · 音频不出网」，尚未依据部署出站证据动态判断，因此该标签不能替代部署网络隔离实测。

---

## 4. 三层设计 Token 规范

生效的完整声明以 `web/shared/src/tokens/tokens.json`、`web/shared/src/tokens/index.ts` 与 `web/shared/src/ui/styles.css` 为唯一事实来源。

### 4.1 第一层：基础图元 Token（`--nexus-color-*` 与度量原语）

- **色彩原语（全小写色值，与 `tokens.json` 的 `color.primitive` 逐字节对应）**：
  - `neutral`：`white` (`#ffffff`)、`canvas` (`#f5f8fc`)、`recessed` (`#f1f5f9`)、`pedestal` (`#eef4fb`)、`subtle` (`#eef2f7`)、`border` (`#dde4ec`)、`border-strong` (`#c5d0de`)、`muted` (`#5b6573`)、`slate` (`#33415c`)、`ink` (`#111827`)，以及深色伴随色 `dark-canvas` (`#0b1120`)、`dark-surface` (`#111827`)、`dark-raised` (`#1e293b`)、`dark-overlay` (`#273549`)、`dark-muted` (`#94a3b8`)、`dark-slate` (`#cbd5e1`)、`dark-ink` (`#f8fafc`)。
  - `structural`：`hover` (`#002766`)、`primary` (`#003584`)、`secondary` (`#0c59a8`)、`soft` (`#dce8f5`)、`dark` (`#93c5fd`)、`dark-accent` (`#60a5fa`)。
  - `voice`：`text` (`#92400e`)、`primary` (`#d97706`)、`border` (`#f59e0b`)、`soft` (`#fef3c7`)、`dark` (`#fcd34d`)。
  - `tier`：`fast` (`#116e7c`)、`fast-soft` (`#e6f4f6`)、`fast-dark` (`#67e8f9`)、`reference` (`#4b3fcf`)、`reference-soft` (`#eeecfd`)、`reference-dark` (`#c4b5fd`)。
  - `semantic`：`green` (`#1f7a4d`)、`green-soft` (`#e8f5ee`)、`green-dark` (`#6ee7b7`)、`amber` (`#b45309`)、`amber-text` (`#92400e`)、`amber-soft` (`#fef3c7`)、`amber-dark` (`#fbbf24`)、`red` (`#c00000`)、`red-soft` (`#fdecec`)、`red-dark` (`#fca5a5`)、`caption-glass` (`rgba(15, 23, 42, 0.95)`)。
- **排版与尺寸原语**：
  - 字体族 `--nexus-font-sans`、`--nexus-font-mono` 均为本地系统字体回退列表（`web/` 不引入外网字体）。
  - 字号 `--nexus-text-xs`（`0.75rem`）至 `--nexus-text-hero`（`clamp(2.3rem, 6.2vw, 4.8rem)`）；
  - 圆角 `--nexus-radius-xs`（`4px`）至 `--nexus-radius-full`（`9999px`）；
  - 间距 `--nexus-space-1`（`4px`）至 `--nexus-space-16`（`64px`）。

### 4.2 第二层：通用设计语义与全局运行时语义 Token

- **27 项设计规范语义别名（`color.design` / `NEXUS_TOKENS.design`）**：`--nexus-primary`、`--nexus-secondary`、`--nexus-hover`、`--nexus-voice`、`--nexus-voice-bg`、`--nexus-voice-border`、`--nexus-tier-fast`、`--nexus-tier-fast-bg`、`--nexus-tier-ref`、`--nexus-tier-ref-bg`、`--nexus-canvas`、`--nexus-recessed`、`--nexus-surface`、`--nexus-pedestal`、`--nexus-soft-chip`、`--nexus-border`、`--nexus-subtle`、`--nexus-ink`、`--nexus-slate`、`--nexus-muted`、`--nexus-caption-glass`、`--nexus-green`、`--nexus-green-bg`、`--nexus-amber`、`--nexus-amber-bg`、`--nexus-red`、`--nexus-red-bg`。
- **全局运行时语义槽位（`color.semantic` / `NEXUS_TOKENS.semantics`）**：`--bg-page` / `--page`、`--bg-surface` / `--surface`、`--bg-surface-recessed`、`--bg-surface-raised` / `--surface-strong`、`--bg-surface-overlay`、`--bg-surface-glass`、`--text-primary` / `--ink`、`--text-secondary` / `--muted`、`--text-muted` / `--muted-subtle`、`--text-inverse`、`--border-subtle` / `--line`、`--border-strong` / `--line-strong`、`--border-highlight` / `--specular-line`、`--accent-primary` / `--accent`、`--accent-text`、`--accent-soft`、`--accent-voice`、`--warning`、`--danger` 及 `--status-{ready,contract,planned}-{text,bg,border}`。
- 系统深色偏好仅在根元素未指定 `data-theme="light"` 时生效，`:root[data-theme="dark"]` 显式启用深色；两个入口 HTML 的 `<meta name="theme-color">` 分别对应 `#f5f8fc`（light）与 `#0b1120`（dark）。

### 4.3 第三层：领域与双端特异 Token（`color.domain`）

- **AdminUI（`.app-shell[data-tone="admin"]`）**：默认浅色使用 `--nexus-primary`（`#003584`）与 `--nexus-soft-chip`（`#dce8f5`），深色使用 `--nexus-color-structural-dark-accent` / `--nexus-color-structural-dark`；运维指标语义绑定 `--metric-healthy`、`--metric-busy`、`--metric-danger`、`--telemetry-grid-line`。
- **工作台（`.app-shell[data-tone="workbench"]`）**：默认浅色将 `--accent` 绑定为高对比深琥珀 `--nexus-amber`（`#b45309`，确保子页面按钮描边与焦点环在浅底上 ≥ 4.75:1）、`--accent-voice` 绑定 `--nexus-voice`（`#d97706`）、`--accent-soft` 绑定 `--nexus-voice-bg`（`#fef3c7`）、文本强调色 `--status-pill-ready-text` 绑定 `--nexus-color-voice-text`（`#92400e`，确保 14px 文本在 `#fef3c7` 上达 6.37:1）；深色切换至 `--nexus-color-voice-border` / `--nexus-color-voice-dark`。声学与多说话人语义统一绑定 `--waveform-*`、`--karaoke-*` 与 `--speaker-1` 至 `--speaker-4`。

---

## 5. 前端工程落地与无障碍门禁

1. **单源依赖与样式约束**：
   - 核心基础样式与设计 Token 统一定义在 `web/shared/src/ui/styles.css`，类型化常量定义在 `web/shared/src/tokens/index.ts`，结构化注册表定义在 `web/shared/src/tokens/tokens.json`。
   - `web/admin` 与 `web/workbench` 通过 `@speechnexus/shared` 消费共享外壳与语义 Token，不得在业务组件或样式中硬编码颜色字面量或外部资源 URL。
2. **辅助功能与降噪支持**：
   - 页面提供跳过导航链接（`.skip-link`）与高对比 `:focus-visible` 焦点环；
   - 支持 `@media (prefers-contrast: more)`、`@media (prefers-reduced-transparency: reduce)` 与 `@media (prefers-reduced-motion: reduce)`；
   - 渲染态无障碍检查（`pnpm test:a11y`）通过 Playwright + axe-core + 21 对语义对比度探针 + 像素级 `rasterContrast` 在真实 Chromium 中覆盖双入口、亮/暗主题、高对比度与强制色彩模式。

---

## 6. CI 自动化门禁（`validate-design-tokens.mjs`）

SpeechNexus 通过 `scripts/dev-env/validate-design-tokens.mjs` 与回归测试 `tests/ci/design-tokens.test.mjs` 强制守护设计 Token 与架构边界。本地 `pnpm lint` 与 GitHub Actions `guards` 作业均无条件运行该检查。

### 6.1 六大静态拦截规则

| 规则项 | 拦截目标与检测模式 | 违规后果与修复建议 |
| :--- | :--- | :--- |
| **规则 1：Token 注册与引用闭包** | 校验 `tokens.json` 结构、原语值与 `styles.css` 逐字一致性、CSS 变量引用闭包、同规则别名环及 `tokens/index.ts` 注册完整性。 | 任何漂移、未注册引用或别名环直接阻断；原语色值须保持与 Prettier 格式化结果一致的小写形式。 |
| **规则 2：受控色彩字面量** | 扫描 `web/` 下脚本、CSS、HTML 与 SVG 的颜色字面量；仅豁免 `styles.css` 自定义属性声明及 `web/shared/design-token-exceptions.json` 经 SHA-256 钉扎的静态资产。 | 未获例外的硬编码颜色阻断；修改品牌 SVG 或入口 HTML `theme-color` 后须同步更新钉扎哈希。 |
| **规则 3：架构边界文案守卫** | 在非测试脚本和 CSS 中拦截 `仅自己可见`、`私有空间`、`个人专属`、`仅管理员可见`、`仅管理员可操作`。 | 命中阻断；统一表述为「当前部署共享」。 |
| **规则 4：能力三态字面量检查** | 检查非测试源码中的 `state` / `statusState` 字面量，仅允许 `ready` \| `contract` \| `planned`。 | 非法状态值阻断；真实能力状态仍须结合实现与运行事实核验。 |
| **规则 5：禁止随机遥测调用** | 在扫描范围内的非测试脚本与 CSS 中拦截 `Math.random()`。 | 命中阻断；未接入真实读源前展示确定的契约占位。 |
| **规则 6：内网零外链静态检查** | 扫描 `web/` 下脚本、HTML、CSS 和 SVG 中的外部 HTTP(S) URL，仅豁免 W3C SVG / XLink 命名空间与 `localhost` / `127.0.0.1`。 | 命中的外部资源链接阻断；部署级出站隔离另行核验。 |

### 6.2 本地验证命令

```bash
# Token 回归测试与静态边界校验
pnpm test:tokens
pnpm lint:tokens

# 完整 Web 静态、单测、构建与无障碍对比度检查
pnpm format:check
pnpm lint
pnpm typecheck
pnpm test
pnpm build
pnpm test:a11y
```
