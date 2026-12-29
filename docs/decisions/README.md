# SpeechNexus 架构决策

ADR 记录架构决定及其理由；每项状态以该文 frontmatter 为准，`proposed` 尚未等同于已接受。[项目主设计](../speechnexus-product-architecture.md)与配套规范负责技术基线，资格报告负责实际验证结果。

- [0001：产品边界与首期身份范围](0001-product-boundaries-and-authentication-scope.md)（accepted，2026-10-22）。
- [0002：语音模型、推理引擎与加载策略](0002-speech-models-engines-and-loading.md)（accepted，2026-10-22；首选验证路径，未取得生产资格）。
- [0003：工作台 LLM 与业务内容的网络边界](0003-workbench-llm-network-boundary.md)（accepted，2026-10-22；仅本机 / 内网 LLM，内容不得出网；可选适配器已实现，具体部署的网络边界仍须验证）。
- [0004：集群就绪架构与单机 MVP 同构部署](0004-cluster-ready-architecture-and-single-node-mvp.md)（accepted，2026-10-22；架构层集群原生、MVP 单机同构部署，多节点运行与高可用待 P5 验证）。

- [0005：完整执行与数据生命周期契约](0005-complete-execution-and-data-lifecycle-contracts.md)（accepted，2026-10-23；明确执行及数据生命周期边界；运行时已有分段实现，完整恢复和部署资格另验）。
- [0006：集群协调与存储可移植性](0006-cluster-coordination-and-storage-portability.md)（accepted，2026-10-23；集群能力不降级，不采用 etcd；受控应用事务、PG 正式交付与 MySQL 关键协调验证；重构已有分段实现，完整集群资格另验）。
- [0007：遗留协调原型的退出与删除](0007-legacy-coordination-retirement.md)（accepted，2026-10-23；逐项迁移有效业务不变量后，退出旧 PG 必跑门禁并删除废弃原型；条件待验收）。
- [0008：控制器观察前的持久 runtime 意图](0008-runtime-intents-before-controller-observation.md)（accepted，2026-10-24；区分无观察协调快照与实际控制器响应，扩展同库 outbox；[生产事务](../components/production-runtime-intents.md)和[持久投递](../operations/production-runtime-delivery.md)已实现，完整生命周期资格另验）。

- [0009：工作台显式模型绑定与配置发现的 HTTP 版本迁移](0009-workbench-explicit-binding-http-version.md)（accepted，2026-10-25；保留严格 v1、新增 v2 显式绑定与状态配置发现，消费者按路径迁移）。
- [0010：私有音频回执与旧 JSON 消费者兼容](0010-private-audio-receipt-compatibility.md)（accepted，2026-10-25；独立音频读取视图、复用原回执及样本账本，先升级读取者再启用生产者）。
- [0011：分布式部署单元与平台边界](0011-distributed-deployment-and-platform-boundaries.md)（accepted，2026-10-26；按服务职责确定平台与节点绑定，分布式为目标、单节点为验证拓扑；跨平台与多机资格待验收）。

- [0012：公开 Job 面与执行装配的所有权](0012-public-job-surface.md)（accepted，2026-10-27；公开读模型独立于协调事实，状态只前进、终态不回头；公开路由与部分派发组件已实现，生产 planner 和完整异步链仍待接入、验收）。

- [0013：binding 生命周期管理 HTTP 与激活冲突提示](0013-binding-lifecycle-admin-http.md)
- [0014：开发环境同构与允许的差异边界](0014-development-environment-isomorphism.md)（accepted，2026-11-21；开发环境以生产单元集合为基线，只允许数据面实现与 GPU 有无两类差异；同构缺口须显式标注）。
- [0015：GPU 显存额度由部署配置声明](0015-gpu-memory-quota-by-configuration.md)（accepted，2026-11-21；额度来自配置而非硬件上报，经 libvgpu 注入执行，不按 NVML 记账调度）。（proposed，2026-10-29；补录已合入路由的契约选择及冲突提示，待非作者审查，不结算 #273 或投产 Gate）。

- [0016：可移植数据契约、受限数据库方言与实时预算](0016-database-portability-core.md)（proposed，2026-11-21；首发 PostgreSQL；同一应用产物、statement contract 和逻辑 schema，允许少量登记物理 DDL / 静态 SQL profile；无业务 adapter；实时使用持久 grant / 本地 credit）。
- [0017：全局架构收敛与运行时简化](0017-architecture-convergence-and-runtime-simplification.md)（proposed，2026-12-28；单载体角色多路复用连接池、Schema-Grant 同源编译、执行网关动态账本代次投影、K8s 节点控制器无状态化、常驻协调守护与非权威唤醒旁路；实施切片见[全局架构收敛总纲（1+7 文档群）](../plans/2026-12-28-architecture-optimization-blueprint.md)）。

[文档索引](../README.md)
