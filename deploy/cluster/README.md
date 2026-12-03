# 最小同构集群装配

本目录承载「MegaCube 算力面 + 本机 k8s 应用面」的可执行装配。目标、切片与验收口径见
[最小同构集群实施规划](../plans/2026-11-20-minimal-isomorphic-cluster.md)；本文件只写实际操作。

当前形态（2026-11-28 实测）：**应用面、数据面、引擎全部在 MegaCube k3s 的 `speechnexus` 命名空间内，
算力面是本机 Docker Compose，两者之间没有任何隧道进程**——算力面直连集群 Service 的 ClusterIP。
迁移过程、回退步骤与判据留在 [#1280](https://github.com/hrygo/SpeechNexus/issues/1280)（父项 #338）；本文件
只写当前事实与操作。

## 拓扑与端口

| 单元 | 位置 | 本机/算力面如何访问 |
| --- | --- | --- |
| 协调库 PostgreSQL | MegaCube k3s `speechnexus`（PVC） | 集群内 `postgres:5432`；算力面 `10.43.106.203:5432`（Service ClusterIP） |
| 对象存储 MinIO | MegaCube k3s `speechnexus`（PVC） | 集群内 `minio:9000`；算力面 `10.43.247.156:9000`（Service ClusterIP） |
| Speech API | MegaCube k3s `speechnexus` | `api.speechnexus.svc:8000`（`hostNetwork` 之外的常规 Service） |
| 执行网关 | 宿主机 docker compose | `127.0.0.1:8010`（`network_mode: host`，集群侧 `hostNetwork` 单元经宿主环回可达） |
| 节点控制器 | MegaCube k3s | `127.0.0.1:8022`（`hostNetwork`） |
| 推理引擎 | MegaCube k3s | 集群内 `engine-asr-1:18190`；算力面 `10.43.25.107:18190`（Service ClusterIP，网关直拨；宿主 `127.0.0.1:18190` 没有监听者） |
| 派发 / 就绪 / 清收 | MegaCube k3s `speechnexus` | CronJob / Deployment，`hostNetwork` |

三个 ClusterIP 是**算力面配置里的量**，取值只有一个定义点：`deploy/cluster/versions.env` 的
`COORDINATION_DB_ADDRESS`（PG）与 `deploy/cluster/init-env.py` 渲染出的 `compute.env`；MinIO 的地址在
算力面网关私有配置 `deploy/cluster/compute/gateway-file-asr.json` 的 `objects.endpoint`。读当前值：

```bash
kubectl -n speechnexus get svc postgres minio engine-asr-1 \
  -o jsonpath='{range .items[*]}{.metadata.name} {.spec.clusterIP}{"\n"}{end}'
```

`bridge` 那份清单（`deploy/cluster/bridge/`）在本安装里**没有部署**：ClusterIP 直连取代了它承载的
`19100`/`15440` 两个方向，而 `18010`/`18020` 两个方向由 `hostNetwork` 单元的宿主环回直接满足；引擎方向（`18190`）不经宿主环回，网关与就绪单元都按 Service 名/ClusterIP 找它。
保留清单只是为了让「有独立网络命名空间的两宿主形态」仍可装配，不代表当前拓扑里存在这个 Pod。

## 身份

| 项 | 取值 |
| --- | --- |
| `node_id`（应用面） | `node-app-1` |
| `node_id`（算力面） | `node-megacube-1` |
| `gateway_id` | `gateway-megacube-1` |
| `instance_id` | `instance-asr-1`（代次由控制器账本决定，见下） |
| `pool_id` | `asr-batch` |
| 工作区 | `workspace-default` |

代次（`generation`）不写进任何清单：控制器每次 prepare 一个代次，账本里的
`runtime_instance_heads.current_generation` 才是权威。续租作业因此不带 `--generation`，
由 `speechnexus-register-engine` 自己去读；只有**第一次**登记（还没有 head）要显式给一个，
否则命令以 `generation_required` 拒绝并说明这一点。把代次写死在清单里，会在控制器换代之后
继续给旧代次续命，或者每次续租都被 `stale_instance_generation` 拒绝——两种都不会有人发现，
直到回执耗尽（[#1253](https://github.com/hrygo/SpeechNexus/issues/1253)）。

账本里的那个数**不等于**节点实际准备好的代次：控制器在自己的意图库里另记一套，两边没有任何人
把它们对齐。实测过一次两边分别读 1 和 11，而真正在服务的 Pod 是第 11 代——续租照旧成功、报告照旧
说 `valid` 且还剩 24 小时。因此两个就绪作业都带 `SPEECHNEXUS_CONTROLLER_API_URL` 与
`SPEECHNEXUS_CONTROLLER_API_TOKEN`（后者取自 `controller-component-token`，不复制第二份令牌），
先在签名或判定之前问节点「你准备好的是哪一代」：

- 两边不一致：续租以 `instance_generation_mismatch` 失败并同时报出两个数字与两条出路（把节点那代
  登记进账本，或按账本那代重新 prepare）；报告把该行降级为 `invalid`、`reason` 为
  `instance_generation_mismatch`，不再等 24 小时窗口自然到期。
- 节点问不到：续租以 `controller_unreachable`（或 `controller_refused`）失败，报告把该行降级为
  `invalid`。未知不算健康，跳过检查就会签名出与 #1282 一模一样的「绿而错」。
- 两个变量**都不设**时检查不执行，这是本地 compose 形态；集群里两个都设，缺一个直接报
  `controller_not_configured`，不留半套配置。

## 数据面放在哪里

结论：**协调库（PostgreSQL）与对象存储（MinIO）都在 MegaCube k3s 内自己的 PVC 上，与它们仲裁的执行
同一网络域；算力面按 ClusterIP 直连，不经过隧道。** 两个共享点决定了「哪些能单独搬」：

1. **协调状态只有一份。** 租约、账本、就绪收据都在同一个 PostgreSQL 里，执行网关与派发器读写的是同一批表。
   另起一个集群内 PG，就是第二个协调域：准入在一边通过、派发在另一边领不到，任何一侧单独搬都只会
   得到「Pod 起来了、业务不通」。所以搬库必须是一次性冻结迁移，不是新起一个空库让组件各自改 DSN。
2. **对象存储地址写在算力面网关的私有配置里。** `deploy/cluster/compute/gateway-file-asr.json` 的
   `objects.endpoint` 是 MinIO Service 的 ClusterIP（当前 `http://10.43.247.156:9000`），没有环境变量
   可以覆盖。换对象存储就得改这份文件——它属于算力面装配，不属于应用面清单，因此与协调库分两次做。

| 方案 | 成本 | 风险 | 判据 |
| --- | --- | --- | --- |
| 集群内 PVC（PG + MinIO） | 迁数据（dump/restore）、`provision-roles.py` 重建角色、改 `compute.env` 的 PG DSN、改上面那份网关配置、停本机旧应用面 | 网关重启窗口内执行链路不可用；迁错一步就要从 dump 回滚 | 搬完派发是**本地库**事务，才是 #1250 的 5 s 判据 |
| 隧道到既有实例 | 无迁移，改渲染出的 DSN 与 endpoint | 派发器跨隧道 claim，一轮 ≈115 s 撞 120 s 准入截止，把 **#1250 原样搬进集群** | 只适合不领 Job 的只读/续租单元 |

因此落地顺序是「先搬不领 Job 的读侧，再搬写侧」：`engine-readiness` 与 `engine-readiness-renew` 只读账本、
只重签一份收据，先把它们移到集群内协调库并验绿；派发器与 API 要等写侧同批切（#1280 第 5 步）。

## 数据面进集群（#1280 第 2–4 步，已执行）

四个状态由 `render-config.py --topology` 表达，一次只渲染该状态存在的对象：

| `--topology` | 协调库 DSN | 对象存储 / 引擎健康地址 | 渲染的对象 |
| --- | --- | --- | --- |
| `tunnel` | `127.0.0.1:15440` | `127.0.0.1:19100` / `engine-asr-1:18190` | 只有 `readiness-env` + `private-config` |
| `data-plane` | `postgres:5432`（集群内） | 同上（仍走隧道） | 再加 `postgres-credentials`、`migrate-credentials` |
| `in-cluster` | `postgres:5432` | `minio:9000` / `engine-asr-1:18190` | 全部应用面对象 |

`data-plane` 是切写之前的中间态，**故意不是** `in-cluster` 的子集：渲染写侧 Secret 会在旧库还在服务时
把第二个域装配出来。判据在 `tests/ci/test_render_config_topologies.py`：把两个开关合成一个，`data-plane`
的两条断言立刻红。

```bash
export KUBECONFIG=<指向 MegaCube k3s 的 kubeconfig>
# 目标集群的 kubeconfig 只在宿主 root 可读时，先渲染到目录，再把文件拷到宿主 apply。
python3 deploy/cluster/app-plane/render-config.py --topology data-plane --output-dir .runtime/cluster/data-plane
python3 deploy/cluster/app-plane/render-manifests.py --select postgres,migrate

# 第 2 步：新的协调库（StatefulSet/Service/新 PVC，不复用任何既有卷）
kubectl apply -f .runtime/cluster/data-plane/postgres-credentials.yaml
kubectl apply -f .runtime/cluster/app-plane/postgres.yaml
kubectl apply -f .runtime/cluster/data-plane/migrate-credentials.yaml
kubectl apply -f .runtime/cluster/app-plane/migrate-job.yaml
# 判据：迁移版本 = head（当前 0071_generation_adoptions），空库 speech 基表数 = 88
```

第 3 步是**唯一停机窗口**：停本机 `api`、`job-dispatch`、`admission-watch`、`artifact-retention`
（四个都持有协调库连接），`pg_dump` 后 restore 到集群内库，逐表计数与逐列投影合计相等才继续。
判据的取法不靠固定表清单：表清单与数值列都从 `information_schema` 派生，所以新增一张表或一个预留列
不会漏检。角色授权在恢复之后按 `provision-roles.py` + `scripts/dev-env/provision-job-roles.py`
一次装好（授权取自仓库的授权函数，不从 dump 回放 ACL），再用 `verify-roles.py` 逐身份核验。

第 4 步只切读：重新渲染 `data-plane` 的 `readiness-env`（DSN 变成 `postgres:5432`），apply 后
用 `kubectl create job --from=cronjob/engine-readiness-renew` 与 `... engine-readiness` 各跑一次，
判据是 `readiness.state=valid`、`instance_generation` 等于账本当前代次、`renewed=true`。

**写侧已切，隧道已撤。** 第 5 步（api/dispatch 等改 DSN、跑端到端 Job）与第 6 步（撤隧道、清理本机库）
在 #1280 里按评审推进；在此之前本机库是权威、只读保留，写侧单元保持停止状态，恢复命令见
[回退](#回退)。

## 镜像来源只有一个定义点

应用面的清单**不写任何镜像 tag**，每个 `image:` 都是 `${NAME}` 占位，值来自
`deploy/cluster/versions.env`——算力面 `compose.yaml` 的 `${PYTHON_IMAGE}` 也从同一个文件取值。
一个文件决定整套装配的版本，升级不再需要记住十几处位置（[#1238](https://github.com/hrygo/SpeechNexus/issues/1238)）。

```bash
python3 deploy/cluster/app-plane/render-manifests.py --check   # 只校验，不写文件
python3 deploy/cluster/app-plane/render-manifests.py           # 渲染到 .runtime/cluster/app-plane/
```

`--check` 的判据是「`image:` 必须是占位符」：把任意一处改回 `speechnexus-python:3a6a2683`，它退出码 1 并点名
文件与行号；恢复后退出码 0。行级替换只认清单里出现的占位符，所以 PostgreSQL 探针里的
`"$POSTGRES_USER"` 与 `web.yaml` 里的 `^WEB_(...)$` 不会被当成变量吃掉——整份 `envsubst` 会。

`--select engine-readiness,engine-readiness-renew` 只输出指定对象，用于按级上线；完整部序见下。

镜像的**批准摘要**是另一份人工维护的事实：`deploy/cluster/image-inventory.json` 按「镜像 × 运行时」
各记一行（`digest_kind` 说明取自哪一层——docker 报 config digest，containerd 报 manifest digest，
同一份字节两个值，#1244）。部署期核对，不等到 `prepare`：

```bash
# --live：本机 docker inspect + 集群 Pod 的 imageID；离线用 --observations <快照>
# --live 必须先声明 kubeconfig 应指向的上下文：它先读 `kubectl config current-context`，
# 不一致就拒绝且不做任何观测（零写入、零 inspect），因此不会拿另一个集群的对象作答。
python3 deploy/images/verify-image-inventory.py --live --expect-context <你的部署上下文>
# → ok: 6 approved digest(s) match what their runtime reports（退出 0）
# → mismatch: template template-asr-1.7b: image_digest sha256:61cc94fe… 是 docker 口径，
#   containerd 报的是 sha256:c8c5b698…（退出 1，点名模板、批准值与运行时实际报告值）
```

换镜像或升级 tag 时先更新 inventory 的那一行（`observed_from` 写清摘要取自哪个对象），再跑这条
命令；它同时核对模板 `image_digest`，所以「模板按构建机 docker id 填」这种错误在部署期就红，
而不是在 prepare 时以一个隔离码出现（#1273）。

## 两面同 tag 是装配判据

应用面清单的 `image:` 全是占位符，值来自 `deploy/cluster/versions.env`；算力面
`.runtime/cluster-compute.env` 的 `PYTHON_IMAGE` 与 `CONTROLLER_IMAGE` 由
`deploy/cluster/init-env.py` 从同一个 `versions.env` 生成。所以「两面同 tag」不是约定而是产物：
升级只改 `versions.env`，`cluster-compute.env` 由生成器写回——**不要手改它里面的 tag**。

两个反例（2026-11-28 实测）：应用面 `465c9f94`、算力面 `913d0e0a` 时，派发把网关回执判成
`unknown/outcome_unknown`，Job 停在 `running` 且容量不回；应用面 `465c9f94` 早于 #1287，
镜像里没有 `speechnexus-lease-reconciler`，`lease-reconciler` CronJob 每次
`StartError: executable file not found in $PATH`，过期租约的清收路径等于不存在。

判据（五条都要过）：

1. 两面镜像里 `speechnexus-lease-reconciler --help` 都能跑——回执契约与清收入口在同一提交里定义，
   所以它同时证明两面同源；
2. `grep -c '^PYTHON_IMAGE='` 在 `versions.env` 与 `.runtime/cluster-compute.env` 里都是 1，取值相同；
3. 改完重建 `config-init` + `gateway`（算力面）与相关 Deployment（应用面），两面的容器
   `docker ps` / `kubectl get pod` 里的镜像 tag 一致；
4. **运行态 tag 与 `versions.env` 一致，而不只是两面彼此一致**：`grep '^PYTHON_IMAGE=' deploy/cluster/versions.env`
   的 tag、`kubectl -n speechnexus get pods -o jsonpath` 里每个 python Pod 的镜像 tag、算力面
   `docker ps` 里 `gateway`/`binding-disable-worker` 的 tag 相同。
   `versions.env` 是唯一取值点：改 tag 只能「改 `versions.env` → `render-manifests.py` → apply」，
   `kubectl set image` 只是把运行态临时对齐，下次 apply 渲染结果时会被清单里的旧 tag 打回去。

5. **没有端口转发 / 隧道进程参与装配**：`ss -ltn` 里没有 `15440` / `19100` 监听，
   `ps aux | grep 'kubectl port-forward'` 为空，且算力面三个容器的 DSN 与对象存储端点都是
   ClusterIP。判据的实测做法：停掉任何手工转发后，一次真实语音转写与一次静音转写都应
   `200`（前者 `text` 非空，后者 `text: ""`），四个投影 `unreleased_leases=[]` /
   `held_slots=0` / `quarantined_slots=0` / `held_attempts=0`。

6. **批准摘要按运行时核对**：`python3 deploy/images/verify-image-inventory.py --live --expect-context <你的部署上下文>` 退出 0。
   它比的是各运行时**自己报告的**摘要（docker `.Id` / Pod `imageID`），所以「镜像在、但摘要不是
   批准的那份」与「模板抄了构建机的 docker 口径」都会点名失败（#1273/#1244）。

2026-11-28 实例：`versions.env` 写 `fed8a5f3-r1`，而 `job-dispatch`/`workbench-api`/`admission-watch`/
`artifact-retention` 与三个 CronJob 还停在 `089fb9f9-r1`——两面同 tag 判据 2 满足，判据 4 不满足。
统一到 `675a5821-r1` 后 `kubectl diff -f` 对 `api.yaml`、`workers.yaml`、`workbench.yaml` 均为空。

## 发布步骤（可照抄）

一次整面发布按这个顺序做完；漏掉第 3 步的目录同步会以「网关起不来」的形式失败（2026-12-01 现场：
`ValueError: invalid gateway file ASR configuration`，因为新代码拒绝一个没被声明允许的地址，而声明
停在部署目录的旧 `compose.yaml` 里）。

```bash
# 1. 构建并导入（构建上下文是仓库根；save 到文件，别用管道走 sudo，否则密码会吃掉镜像流）
sudo docker build -f deploy/images/python.Dockerfile -t speechnexus-python:<sha>-r1 .
sudo docker save -o /tmp/python-<sha>-r1.tar speechnexus-python:<sha>-r1
sudo k3s ctr images import /tmp/python-<sha>-r1.tar

# 2. 改唯一取值点
$EDITOR deploy/cluster/versions.env        # REPO_SHA 与 PYTHON_IMAGE 同批
#    算力面渲染文件由生成的值写回：PYTHON_IMAGE 改行 + ENGINE_ALLOWED_ADDRESSES 派生行，
#    其余逐行保留；写完 diff 一次，应当只有这两处。

# 3. 同步整个算力面部署目录——不只 compute.env
rsync -a deploy/cluster/compute/ <算力面目录>/          # compose.yaml / 网关 ASR 配置
cp .runtime/cluster-compute.env <算力面目录>/compute.env
#    部署目录里的文件是副本：不同步就只改了渲染值，而清单还停在上一版。

# 4. 应用面：渲染清单 → apply（CronJob 与 Deployment 一起换 tag）
python3 deploy/cluster/app-plane/render-manifests.py
kubectl apply -f .runtime/cluster/app-plane/workers.yaml
kubectl apply -f .runtime/cluster/app-plane/api.yaml
kubectl apply -f .runtime/cluster/app-plane/workbench.yaml

# 5. 算力面：先 config-init，再重启网关（网关读的是 gateway-config 卷里的副本）
cd <算力面目录>
docker compose -p speechnexus-cluster-compute --env-file compute.env -f compose.yaml \
  up -d --force-recreate --no-deps config-init
docker compose -p speechnexus-cluster-compute --env-file compute.env -f compose.yaml \
  up -d --force-recreate gateway binding-disable-worker

# 6. 发布后第一件事：核对网关手上的地址（不是核对文件）
curl -s http://127.0.0.1:8010/engine-reachability     # address 应为 ENGINE_ADDRESS 的主机部分
```

判据见上一节「两面同 tag 是装配判据」五条与 `verify-image-inventory.py --live`；镜像摘要两个口径
（containerd 与 docker）都要记进 `deploy/cluster/image-inventory.json`。

## 宿主重启无需人工动作

依据（2026-11-28 实测，`docker restart` 三个算力面容器后逐项复验）：

1. **算力面没有跨主机进程**。三个容器都是 `restart: unless-stopped`，Docker 守护进程启动后自行拉起；
   它们连的 PG / MinIO / 引擎都是集群 Service 的 ClusterIP，不依赖任何 `kubectl port-forward`、
   `ssh -L` 或 `socat` 进程。判据：`ss -ltn` 里没有 `15440`/`19100` 监听，
   `ps aux | grep kubectl` 里没有 port-forward，两个端点在容器内用真实读写验证——
   PG `SELECT 1` 与 MinIO `put/get/delete` 都只经 `10.43.106.203:5432` / `10.43.247.156:9000`。
2. **应用面全部是集群对象**。Deployment / StatefulSet / CronJob 由 k3s 的控制器按 `restartPolicy` 与
   调度恢复，`hostNetwork` 单元占用的宿主环回在与算力面同一台机器上，所以 `127.0.0.1:8010`（网关）与
   `127.0.0.1:8022`（控制器）在宿主重启后仍是同一地址。
3. **配置全部落盘**：`compute.env`、`gateway-file-asr.json`、`gateway-file-asr-endpoint.json`、
   `silero_vad.onnx` 都是宿主文件，重启不改内容；`versions.env` 与 `.runtime/cluster/app-plane/`
   渲染结果在仓库侧，apply 幂等。

已知限制（重启不会引入，但**会**让它们继续存在的两个手工前置）：

- **端点代次必须等于账本**：`gateway-file-asr-endpoint.json` 的 `target.instance_generation` 要与
  `runtime_instance_heads.current_generation` 相同（当前 11）。控制器每准备一个代次都变一次，而这份文件
  不会自动跟着变——两次实测都栽在这里（写 1、账本 11 时每次 submit 都被判 `invalid_execution_request`）。
  这条不是约定而是告警：CronJob **`endpoint-generation-check`**（`*/5 * * * *`，`workers.yaml`）
  每 5 分钟读宿主上那份文件并对照账本，漂移就非零退出、打一行 JSON：

  ```json
  {"event": "endpoint_generation_drift",
   "file": "/home/huangzhonghui/speechnexus-cluster-compute/gateway-file-asr-endpoint.json",
   "instance_id": "instance-asr-1", "file_generation": 1, "ledger_generation": 11,
   "problems": ["target.instance_generation is 1, the ledger's current_generation for target.instance_id='instance-asr-1' is 11"],
   "repair": "python3 deploy/cluster/render-endpoint.py --file … --check"}
  ```

  `endpoint_generation_ok` 表示两者一致。看告警：`kubectl -n speechnexus get jobs | grep endpoint-gen`、
  `kubectl -n speechnexus logs job/<名字>`。修法就是 `repair` 那一行（`render-endpoint.py` 从账本写回文件，
  方向永远是账本 → 文件）。判据链在 `tests/ci/test_endpoint_generation_alarm.py`（调度、`--check --json`、
  宿主路径、ConfigMap 来源）与 `tests/ci/test_endpoint_generation_guard.py`（两种代次、退出码、JSON 字段）。

  该文件在宿主上是 `uid 10001` / `0600`：`config-init` 以 root 读它，告警 Pod 以 10001 读它，
  其余身份读不到（里面带引擎 bearer token）。
- **运行态体检**：CronJob **`runtime-check`**（`*/7 * * * *`，`workers.yaml`）每 7 分钟跑
  `speechnexus-runtime-check`，逐项给结论并打一行 JSON，`problems` 非空即非零退出（失败的 Job 就是告警）。
  六项检查各自**调用**已有判据而不是另写一份：隔离槽位（`quarantined_leases` /
  `quarantined_attempt_count`）、未结超期租约（`lease_reconciliation_sql.candidate_rows`）、放弃判定
  （`abandoned_judgments` + `judged_at_us` 不变量）、两面同 tag（`init-env.render_compute`）、
  账本与节点代次（`controller_head.generation_disagreement`）、镜像清单（`verify-image-inventory.verify`）。
  其中「两面同 tag」与「镜像清单」依赖宿主事实（kubeconfig、docker、`.runtime/cluster/*.env`），
  集群内运行时如实报 `host_only` 而不是假装通过；在宿主上跑同一条命令（或把 `--capture-host-facts`
  的结果用 `--host-facts` 传进来）才给这两项结论。判据链：
  `tests/unit/backend/test_runtime_check.py`（每项一红一绿）、
  `tests/ci/test_runtime_check_assembly.py`（console script、CronJob 形状、Secret 覆盖、compose 单元）。
- **`SILERO_VAD_PATH`** 指向的 `silero_vad.onnx` 必须在宿主上存在（`compute.env` 里给出绝对路径），
  由 `config-init` 装进网关卷。宿主重启不影响它，但换机器时要先放好文件。

端点的代次告警以上面的 CronJob 为准，本节不再留「应该有人去看」的约定。

前置之外唯一需要人工判断的是「改 tag / 改端点 / 改配方」这类配置变更本身：它们改文件 + 重建容器，
不是自愈行为。

## 部序

### 一级：就绪报告与续租（已在集群内）

前置：`.runtime/cluster/compose.env` 已由 `init-env.py` 生成（含 `sn_*` 角色口令）；
`speechnexus-python:<sha>` 已进入 k3s containerd。**不需要任何隧道或端口转发**：算力面直连
`compute.env` 里的 ClusterIP（见上表），应用面单元用 `hostNetwork` 走宿主环回。

```bash
export KUBECONFIG=<指向 MegaCube k3s 的 kubeconfig>
python3 deploy/cluster/app-plane/render-config.py --topology data-plane
python3 deploy/cluster/app-plane/render-manifests.py --select engine-readiness,engine-readiness-renew
kubectl apply -f .runtime/cluster/data-plane/readiness-env.yaml
kubectl apply -f .runtime/cluster/app-plane/selected.yaml
```

`--topology data-plane` 渲染的 `readiness-env` 里，数据库是集群内 Service `postgres:5432`，对象存储仍是
`127.0.0.1:19100`，引擎健康地址**在所有拓扑都是 `http://engine-asr-1:18190/health`**。两个 CronJob 以
`hostNetwork: true` + `dnsPolicy: ClusterFirstWithHostNet` 运行：对象存储那一项要靠宿主环回（反向隧道），
而 Service DNS 在宿主网络命名空间里仍然可用，所以引擎这一项从来不需要回环，也不需要跳板。

这组地址只属于「应用面还没进集群、只跑两个 CronJob」的过渡形态。应用面进集群后生效的是
`--topology in-cluster` 渲染的 `readiness-env`：2026-11-29 核对为引擎 `http://engine-asr-1:18190/health`、
对象存储 `http://minio:9000`、数据库 `postgres:5432`，即三个地址全部走集群内 Service，不再依赖宿主环回。

对象存储的端点由算力面网关的端点文件决定（`deploy/cluster/compute/gateway-file-asr.json` 的
`objects.endpoint`，当前是 MinIO 的 ClusterIP），与协调库的 DSN 不在同一份文件里，改一处要同批重建网关。

### 二级：应用面其余单元（已执行）

2026-11-29 现场核对：`postgres`、`minio` 两个 StatefulSet，`api`、`workbench-api`、`job-dispatch`、
`admission-watch`、`artifact-retention`、`asset-inspector`、`node-controller` 七个 Deployment 与六个
CronJob（`engine-readiness`、`engine-readiness-renew`、`lease-reconciler`、`job-cancellation`、
`endpoint-generation-check`、`runtime-check`）全部就绪，应用面镜像统一为 `versions.env` 的 `PYTHON_IMAGE`
（`speechnexus-python:675a5821-r1`）。「哪一级已上线」不再靠人读本节：按部署态快照的产物判定
（[#1313](https://github.com/hrygo/SpeechNexus/issues/1313)）；快照落地前，本节记录的时点事实是参照。

完整应用面进集群要求数据面同批进集群。重放时仍然**不要对空的协调库 apply**：那会造出第二个域。
按下面的顺序，每级都过判据再进下一级（步骤与回退见 [#1280](https://github.com/hrygo/SpeechNexus/issues/1280)）：

```bash
python3 deploy/cluster/app-plane/render-config.py --topology in-cluster
kubectl apply -f .runtime/cluster/app-plane/postgres.yaml
kubectl apply -f .runtime/cluster/app-plane/minio.yaml
kubectl apply -f .runtime/cluster/app-plane/minio-init.yaml
kubectl apply -f .runtime/cluster/app-plane/migrate-job.yaml     # 一级：迁移成功
kubectl apply -f .runtime/cluster/app-plane/api.yaml             # 二级：api 1/1 且 /readyz 200
kubectl apply -f .runtime/cluster/app-plane/engine-service.yaml
kubectl apply -f .runtime/cluster/app-plane/workers.yaml         # 三级：派发、后台单元、两个 CronJob
```

角色授权在迁移之后执行，角色与最小授权取自 `deploy/cluster/provision-roles.py`（授权函数的唯一调用点；
不要在 k8s 侧另写一份授权 SQL，否则同一规则就有了两个定义点），`SN_ADMIN_DSN` 指向
`127.0.0.1:<本地转发端口>`；Job 三角色用 `scripts/dev-env/provision-job-roles.py`，三个 Job DSN 先写回
`compose.env`。两个脚本都拒绝在角色已存在时重跑，因此它们只用于初次装配。

最后用 `verify-roles.py` 逐身份核验：每个角色用自己的 DSN 登录，并查询一条它确实被授权的
关系。工作台两个角色此时还没有授权目标（授权目标在工作台命名空间），探针只报 `login only`。

## 验收

每一级都有自己的判据；**`kubectl get pods` 全绿不算**应用面可用。

```bash
# 一级：迁移 Job
kubectl -n speechnexus get job migrate -o jsonpath='{.status.succeeded}{"\n"}'   # 1
kubectl -n speechnexus logs job/migrate | tail -3

# 二级：API 自己说它依赖的东西都通
kubectl -n speechnexus get pod -l app=api -o jsonpath='{.items[0].status.containerStatuses[0].ready}{"\n"}'  # true
kubectl -n speechnexus exec deploy/api -- python -c \
  'import urllib.request as u; print(u.urlopen("http://127.0.0.1:8000/readyz").status)'             # 200

# 三级：派发器在领 Job（不是「Deployment 存在」）
kubectl -n speechnexus logs deploy/job-dispatch --tail=20 | grep -E 'claimed|dispatch'
#   一条 queued → running 的 5 s 判据：见 #1250 的验收命令

# 一级（就绪）：续租真的重签了收据
kubectl -n speechnexus create job --from=cronjob/engine-readiness-renew readiness-renew-proof
kubectl -n speechnexus logs job/readiness-renew-proof | head -30
#   → health_probe.status=200、readiness.renewed=true、readiness.state=valid、
#     instance_generation 等于账本当前代次（runtime_instance_heads.current_generation）

# 一级（就绪）：小时报的状态与窗口
kubectl -n speechnexus create job --from=cronjob/engine-readiness readiness-report-proof
kubectl -n speechnexus logs job/readiness-report-proof
#   → {"readiness_state":"valid","remaining_seconds":…,"observed_seconds_ago":…}
#   → {"summary":{"valid":1,"ready_instances":1,…}}
```

`instance_generation` 只来自账本：清单里不写 `--generation`，续租自己读
`runtime_instance_heads.current_generation`。写死会在控制器换代之后继续给旧代次续命，或者每次取租都被
`stale_instance_generation` 拒绝，两种都不会有人发现，直到回执耗尽（#1253）。

应用面已进集群，`--topology in-cluster` 渲染出的 `readiness-env` 让这两个 CronJob 直接读写集群内协调库。
判据因此不只 `state=valid`：还要看**收据落在哪一边**——本机旧库与集群库 `runtime_instance_intents` 里同一条
意图的 `readiness_document`（`verified_at_us`）只能有一边前进。两边都前进就是两个协调域，按事故处理。
（`--topology data-plane` 是读侧先搬、写侧未搬时的过渡形态，清单与判据相同，只换 DSN 来源。）

## 回退

一级（就绪两个 CronJob）：

```bash
kubectl -n speechnexus delete cronjob engine-readiness engine-readiness-renew
kubectl -n speechnexus delete secret readiness-env private-config      # 可选：只影响这两个单元
```

算力面不受影响。应用面其余单元仍在收活，但删掉续租后 15 min 内回执转 `unobserved`、准入开始
`503 engine_not_ready`（不是等到 24 h 声明 TTL）；恢复办法是把两个 CronJob 重新 apply 回去并跑一次
`kubectl create job --from=cronjob/engine-readiness-renew`。

二级（完整应用面进集群）的回退是逐步反向的，含算力面 `compute.env` 与网关重建的反向命令，见
[#1280](https://github.com/hrygo/SpeechNexus/issues/1280)；本切片不执行。

数据面（协调库进集群，第 4 步之后）的回退是把读侧 DSN 改回隧道，集群内库与数据原地保留：

```bash
python3 deploy/cluster/app-plane/render-config.py --topology tunnel
kubectl apply -f .runtime/cluster/data-plane/readiness-env.yaml   # 或按 --output-dir 渲染后 apply
kubectl -n speechnexus create job readiness-renew-rollback --from=cronjob/engine-readiness-renew
```

判据是续租日志回到 `state=valid` 且收据写在本机库（比对两库 `runtime_instance_intents.readiness_document`
的 `verified_at_us`：只有本机库那一行前进）。第 3 步失败时的回退更简单：集群内库丢弃重建，本机库自始至终
没有被写过，改回 DSN 即恢复。

被停的写侧单元（第 3 步的停机窗口）在同一命名空间里按原副本数恢复：

```bash
kubectl --context docker-desktop -n speechnexus scale \
  deploy/api deploy/job-dispatch deploy/admission-watch deploy/artifact-retention --replicas=1
```

停顿期间**只有一个写方向**：本机库冻结、集群内库只接收就绪收据。发现两侧都有写入时按「双协调域」
事故处理，不做自动合并。

删除整个命名空间是最后手段，会连同控制器状态一起删：

```bash
kubectl delete namespace speechnexus
```

## 就绪回执的续期与报警

就绪回执是可准入的依据，它由一次**真实健康探测**签出。有效期是声明（默认 24 h），但准入还看第二个
事实：**这份回执多久以前签的**。超过 15 min 没被重新探测，状态就是 `unobserved`，准入按
`503 engine_not_ready` 拒绝——回执只说明签字那一刻引擎在，不说明现在在。两个事实因此可以分辨：
窗口耗尽报 `expired`，没人看引擎报 `unobserved`。

| CronJob | 频率 | 作用 |
| --- | --- | --- |
| `engine-readiness-renew` | 每 5 min | 探测引擎健康并重签回执（刷新 `verified_at`） |
| `engine-readiness` | 每小时 | 报告回执状态；带 `--fail-on-expiring --warn-within-seconds 21600` |

续租周期必须短于新鲜度窗口（5 min × 3 = 15 min），否则一次漏跑就把实例打成 `unobserved`。
反过来说，**引擎停下之后 15 min 内平台一定停止承诺容量**，不再有「引擎已经没了、准入还在收活」
的窗口（#1263）。

报警信号有两个层次：`unobserved`/`expired` 自己就让准入 503（产品面可见），小时报的 Job
同时变 `Failed`，日志结尾 `error: readiness_unobserved` 或 `error: readiness_expiring`，条目里带
`observed_seconds_ago` 与 `remediation`。故意让它可以红，两条都实测过（`kubectl set env
cronjob/engine-readiness-renew SPEECHNEXUS_ENGINE_HEALTH_URL=…` 改坏地址再来一次，验完用
`… -` 删回）：

```bash
# 把健康地址指到一个不可达端口 → 续租失败并失败退出
# → error: engine_unreachable: health endpoint is unreachable from this operator host

# 指到一个有进程但不健康的口 → 同样红，报的是另一种原因
# → error: engine_unhealthy: health endpoint returned HTTP 404

# 把警戒窗口放大到超过剩余时间 → 立刻转 expiring 并失败
speechnexus-engine-readiness --warn-within-seconds 100000 --fail-on-expiring
# → error: readiness_expiring: 1 instance(s) inside the 100000 s warning window

# 停掉引擎、又不让续租跑 → 15 min 后准入转 refus「engine_not_ready: readiness_unobserved」
speechnexus-engine-readiness
# → {"readiness_state": "unobserved", "observed_seconds_ago": 1080, ...}
# → error: readiness_unobserved: instance-asr-1 g3 (observed_seconds_ago=1080)
```

续租失败时小时报仍会红，但那只是运维视角；真正挡住用户的准入侧在同一时刻已经拒绝，不需要
等人看日志。

## 引擎地址链

引擎是 Pod，两个消费者都按**稳定 Service 地址**找它，没有任何一跳依赖 Pod IP：

```
算力面网关（host 网络）──> ENGINE_ADDRESS = <引擎 Service ClusterIP>:18190
                              └─ Service engine-asr-1 ──> 当前代次的引擎 Pod
应用面就绪续租 / 小时报（集群内 Pod）──> http://engine-asr-1:18190/health
集群内其他单元 ──> engine-asr-1.speechnexus.svc:18190 ──> 引擎 Pod
```

`engine-service.yaml` 是稳定地址：它按 `speechnexus.io/instance-id` 选当前服务该实例的 Pod，
Pod 自己的就绪探针（`GET /health`，2 s）把正在预热或正在退场的代次挡在端点列表之外。**Pod IP 不进
任何清单**：每换代都变，写进去就是把易变值当常量（#1253）。

**宿主 `127.0.0.1:18190` 没有监听者，也不再需要**：端口转发跳板（`engine-shim`）已删除。它曾经只做
单跳转发（`127.0.0.1:18190 → ENGINE_ADDRESS`），是「引擎还在 docker 里、网关在宿主」那个形态的遗留；
网关改直拨 ClusterIP 之后它只剩回退演练的价值，删除后回退形态也不再依赖它（回退＝改
`ENGINE_ADDRESS` 一处）。

`18190` 本身不是跳板的端口，是**引擎自己的监听端口**：`engine-service.yaml` 把它暴露成 Service 端口，
`register-engine-job.yaml` 的注册作业读 `http://engine-asr-1:18190/health`。

两个消费者读的是**同一个定义点**，只是地址形态不同：

| 消费者 | 地址 | 为什么是这个形态 |
| --- | --- | --- |
| 算力面网关 | `ENGINE_ADDRESS=<Service ClusterIP>:18190` | 算力宿主与宿主网络容器都没有集群 DNS，只能直拨 ClusterIP |
| 应用面续租/小时报 | `http://engine-asr-1:18190/health` | 所有拓扑同一个值：两个 CronJob 都是 `hostNetwork` + `ClusterFirstWithHostNet`，Service DNS 在宿主网络命名空间里可用；曾经用宿主回环只因跳板在那儿 |

`ENGINE_ADDRESS` 是**每次安装的事实**，和 `COORDINATION_DB_ADDRESS` 同性质，写在 gitignore 的
`deploy/cluster/versions.env`；`init-env.py` 从那里渲染 `.runtime/cluster/compute.env`（渲染产物，
不是定义点）。取值一次即可：

```bash
kubectl -n speechnexus get svc engine-asr-1 -o jsonpath='{.spec.clusterIP}'
# versions.env 写 ENGINE_ADDRESS=<clusterIP>:18190，然后
python3 deploy/cluster/init-env.py
docker compose -p speechnexus-cluster-compute --env-file .runtime/cluster-compute.env \
  -f deploy/cluster/compute/compose.yaml up -d --force-recreate --no-deps gateway
```

**Pod 重建、换代、Pod IP 变化都不需要改这个值**：ClusterIP 不随 Pod 变。`versions.env` 没有这个
key 时（老安装）`init-env.py` 沿用 `compute.env` 里已有的值，所以升级不会让在跑的环境失去地址；
但从 docker 时代的容器地址（`172.17.0.6:18190`）升上来的环境要显式写一次——那是**另一个运行时**
的地址，沿用下来网关会以 `No route to host` 连不上（2026-11-29 在跳板时代现场复现，`tests/ci/
test_init_env_engine_address.py` 把「versions 优先」钉住）。

把 Pod IP 直接写进 `gateway-file-asr-endpoint.json` 或 `compute.env` 都是错的：那样每次重建都要手改
一处易变值。端点文件的地址由渲染器从 `ENGINE_ADDRESS` 派生（默认 `--mode direct`，即 ClusterIP），
不跟随 Pod IP；没有第二种模式可选（`--mode shim` 会明确报错并说明跳板已删）。

端点文件的 `address`/`port` 也不由人手写：`deploy/cluster/render-gateway-endpoint.py` 从同一份渲染值派生，
`--check` 是漂移检测（退出 1 并点名文件值与声明值）：

```bash
python3 deploy/cluster/render-gateway-endpoint.py \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json          # 写 address/port
python3 deploy/cluster/render-gateway-endpoint.py --check \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json          # 漂移检测
```

`--mode direct`（缺省也是唯一取值）取 `ENGINE_ADDRESS`（直拨 Service）；`--mode shim` 已被删除，
传入它以退出码 2 拒绝并说明跳板没了——不会静默写一个没人监听的地址对。网关启动时还要求端点地址落在
`SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES` 声明的集合里；未声明时只允许回环地址——所以把 Pod IP
写进端点文件会让网关**拒绝启动并点名该值与允许集合**，而不是悄悄换一条引擎路径。

### Service 重建后的必做步骤

网关按 ClusterIP 找引擎（网关在宿主网络，宿主与宿主网络容器都没有集群 DNS，`engine-asr-1` 这类
Service 名解析不了），所以 `svc/engine-asr-*` 一经重建就换地址，而**网关在启动时校验并缓存目标**。
重建后按这三步收尾，缺任一步都是「文档说新地址、运行态还在老地址」：

```bash
# 1. 重渲染端点文件（唯一生成点：versions.env 的 ENGINE_ADDRESS）
python3 deploy/cluster/render-gateway-endpoint.py \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json
# 2. 漂移检测（退出 1 = 文件仍指旧地址，别跳过）
python3 deploy/cluster/render-gateway-endpoint.py --check \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json
# 3. 重跑 config-init：网关读的是 gateway-config 卷里的副本，只重启网关仍读旧副本
cd .runtime/cluster && docker compose -p speechnexus-cluster-compute \
  --env-file compute.env -f compute/compose.yaml up -d --force-recreate --no-deps config-init
# 4. 重启网关（引擎 Pod 不动）
docker compose -p speechnexus-cluster-compute --env-file compute.env \
  -f compute/compose.yaml up -d --force-recreate --no-deps gateway
```

第 3 步是最容易漏的一步：`config-init` 把宿主目录里的端点文件 `install` 进 `gateway-config` 卷，
网关以只读方式挂 `/etc/speechnexus`。跳过它时端点文件已经是新地址、`--check` 也绿，而网关手上
仍是旧副本——这正是 `GET /engine-reachability` 的 `address` 要核对的原因（实测踩过一次：
只重启网关，事实仍报旧地址）。

确认网关手上是哪一个地址（一条命令，`address`/`port` 即当前配置，`last_error` 会点名旧地址）：

```bash
curl -s http://127.0.0.1:8010/engine-reachability
```

地址是否越界由网关启动校验判定：允许集合 `SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES` 也由 `init-env.py`
从同一个 `ENGINE_ADDRESS` 派生（`127.0.0.1,<ClusterIP>`），所以这里没有第二个需要手改的地方。
（允许集合里仍保留 `127.0.0.1`：它是回退演练时把网关指回宿主回环的形态，不是当前路径。）

端点里的 `target.instance_generation` **不由人手填**：它是账本事实
（`runtime_instance_heads.current_generation`），控制器换代就变，写死会在下一次换代后全程
`stale_instance_generation`，而只读侧仍报 `valid`（#1291）。换代或重建后按顺序做：

```bash
# ① 从账本写回端点文件（只改这一个字段，地址/端口/绑定版本原样保留）
SPEECHNEXUS_DATABASE_URL=... SPEECHNEXUS_DATABASE_SCHEMA=speech \
  python3 deploy/cluster/render-endpoint.py \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json
# ② 核对：文件与账本一致时退出 0，不一致时退出 1 并点名两个数字
python3 deploy/cluster/render-endpoint.py \
  --file .runtime/cluster/compute/gateway-file-asr-endpoint.json --check
```

`--check` 是漂移检测：账本有行才算数，账本没有该实例的 head 行时脚本拒绝写任何代次（缺行不是
"第 1 代"）。网关重启前后各跑一次即可；`readiness` 判据里的 `instance_generation` 与它读的是同一
个账本字段。

## 作业派发

派发器在应用面：`deploy/cluster/app-plane/workers.yaml` 的 `job-dispatch` Deployment，
配置来自 `render-config.py` 写出的 `dispatch-env` Secret。**只跑一个副本**——它持的是桶租约，
第二个持有者会把同一批到期 Job 拆成两半。

算力面 `compose.yaml` **不再有** `dispatch` 服务，也不提供这个回退：在那边认领要跨桥，慢的
不只是它自己。

| 派发器位置 | 一轮 claim 耗时 | 结果 |
| --- | --- | --- |
| 算力面（跨桥） | ≈115 s | 撞上 120 s 准入截止，Job 派发前就过期；长事务还把**其他** claim 串行化 |
| 应用面（本地库） | 0.15 s | `queued → succeeded` 约 10 s |

所以「派发器停了」的正确处置是让这个 Deployment 恢复（`kubectl -n speechnexus rollout restart
deploy/job-dispatch`，必要时 `scale --replicas=1`），不是把派发器搬回算力面。要临时在别处跑一份，
必须在数据库旁边、并且先 `scale --replicas=0` 停掉集群里这个——两个持有者会把同一批到期 Job
拆成两半，`job-dispatch` 用的是桶租约而不是进程内锁。

派发器与数据库的相对位置决定 claim 耗时，这也是「应用面整体进集群必须连数据面一起搬」的直接原因。

## 算力面控制器

`deploy/cluster/compute/controller-deployment.yaml` 把控制器作为常驻 k3s 工作负载运行，
取代 `compose.yaml` 里的 `controller` 服务。两者是同一组变量，区别只有三处，都是刻意的：

- `SPEECHNEXUS_CONTROLLER_RUNTIME=k8s`：驱动改为经 API server 建引擎 Pod
- `hostNetwork: true` + `SPEECHNEXUS_CONTROLLER_HOST=127.0.0.1`：网关与桥都是以宿主
  `127.0.0.1:8022` 找控制器的，Pod 共享宿主网络命名空间才能保住这两条路径，同时仍只绑环回。
  代价是探针必须打到 `127.0.0.1`（打 Pod IP 永远连不上，会重启健康的控制器）
- 不挂容器守护进程 socket：选了 k8s 驱动之后，那条路径没有任何调用方

**切换顺序**：先停 compose 的 `controller` 服务，再 apply 本清单——两者都绑 8022，先起后停会
`address already in use` 并进入 `CrashLoopBackOff`。回退反过来：`kubectl -n speechnexus scale
deploy/node-controller --replicas=0`，再 `docker compose ... start controller`。

**接管既有实例的边界**：控制器只对**自己创建过**的 Pod 能收干净。接管一个由别的控制器创建、
没有 prepare 记录的 Pod 时，`stop` 删得掉 Pod 但拿不到退出码，返回 `stop_evidence_unverified` 并进入
quarantine，此后该实例的新代 `prepare` 一律被 `gateway_drain_incomplete` 拒绝（#1261）。所以在
compose → 集群切换时，已经在跑的实例要么先由旧控制器停干净，要么换 instance id，不要让新控制器接管。

清单里只有 `${CONTROLLER_IMAGE}`，与 `compose.yaml` 同一约定，插值来自 `versions.env`。
`component token`、`approved-templates.json` 都由下面两步从既有来源生成，不写进清单：

```bash
# 镜像必须先进入 k3s 的 containerd。二选一，都要求节点权限或一个内网 registry。
docker save speechnexus-node-controller:<sha> | sudo k3s ctr images import -
#   或者：docker push <registry>/speechnexus-node-controller:<sha>，再把清单里的
#   image 换成该地址

# 顺序有约束：模板文件先于镜像升级会被旧控制器**整份拒绝**（文件模型是
# extra="forbid"，它不认识新字段），控制器随后以 CrashLoop 收场。先换镜像、等 rollout
# 成功，再 apply 模板；反过来只需重启一次 Pod，不会进循环。
# 两个输入取自既有来源，不在清单里复制
kubectl -n speechnexus create configmap controller-approved-templates \
  --from-file=approved-templates.json=deploy/cluster/compute/approved-templates.json \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n speechnexus create secret generic controller-component-token \
  --from-literal=token="$(grep '^COMPONENT_TOKEN=' .runtime/cluster/compute.env | cut -d= -f2-)" \
  --dry-run=client -o yaml | kubectl apply -f -

CONTROLLER_IMAGE=$(grep '^CONTROLLER_IMAGE=' deploy/cluster/versions.env | cut -d= -f2) \
CONTROLLER_ENGINE_GPU_MEMORY_MIB=$(grep '^SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_MIB=' \
  .runtime/cluster/compute.env | cut -d= -f2) \
CONTROLLER_ENGINE_GPU_TOTAL_MIB=$(grep '^SPEECHNEXUS_CONTROLLER_ENGINE_GPU_TOTAL_MIB=' \
  .runtime/cluster/compute.env | cut -d= -f2) \
CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION=$(grep '^SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION=' \
  .runtime/cluster/compute.env | cut -d= -f2) \
  envsubst < deploy/cluster/compute/controller-deployment.yaml | kubectl apply -f -
```

`ENGINE_GPU_MEMORY_UTILIZATION` 是引擎在一张卡上的份额，必须显式给：留空时驱动不追加任何参数，
vLLM 按整卡 92% 预留，卡上有别的服务就直接起不来。取值是模板声明的峰值除以卡的总显存
（本机 1.7B 模板 12 GiB / 121.66 GiB ≈ 0.099），不是留给引擎「自己看着办」。

也可以不给份额，改成声明两个数让控制器派生：`GPU_MEMORY_MIB`（额度，同时是 libvgpu 的硬上限）
与 `GPU_TOTAL_MIB`（卡的总量），派生结果向下取整，因此引擎永远不会超过额度。三者都留空时，
带 GPU 的模板会在 prepare 被点名拒绝（`gpu_budget_undeclared`），不会以「不限」的名义启动一台
按整卡 92% 抢显存的引擎。

投产前先停掉 compose 的控制器，否则同一个 `node_id` 上有两个写入者抢同一份意图：

```bash
docker compose -p speechnexus-cluster-compute --env-file .runtime/cluster-compute.env \
  -f deploy/cluster/compute/compose.yaml stop controller
```

回退就是反过来：起 compose 控制器、删掉这个 Deployment。意图存储是 SQLite 单文件，
两侧不共享，切换时在途意图的归属只认最后写入的那一侧。

### 文件 TTS 装配与切换

`deploy/cluster/versions.env` 的 `FILE_TTS_ENABLED` 默认关闭，只接受 `true` 或 `false`。关闭时集群维持
ASR，应用和派发均为 `asr`。启用时，算力网关加载 CustomVoice，应用加载同步 TTS 配方，应用与派发均为
`asr,tts`。关闭时，公开 API 继续读取已存在的 TTS Job，并接受已提交请求的同键重放。

从同一份[正式制品交接](../../docs/operations/file-tts-binding-handoff.md)取得应用的 `speech-recipe.json`、
算力网关的 `gateway-file-tts.json` 和带逐代凭据的 `gateway-file-tts-endpoint.json`。应用配方投到
`.runtime/cluster/private/speech-recipe.json`，两个网关文件放在算力宿主机的私有目录。若对象配置使用私有 CA，
该目录同时包含 `gateway-file-tts-ca.pem`，网关配置引用 `/etc/speechnexus/gateway-file-tts-ca.pem`。
TTS 网关使用受限对象存储身份，两个凭据键 `SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_ACCESS_KEY` 和
`SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_SECRET_KEY` 来自 `.runtime/cluster/compose.env`。结果暂存使用与派发器一致的
版本化 `speechnexus-results` 桶，ASR 与 TTS 共用[网关 worker 限制](../../docs/operations/file-tts-runtime.md#启用条件与责任)。

从受控目标描述生成 `engine-tts` ClusterIP Service。命令只输出清单，选择器固定受管节点、实例、TTS 池和代次。
同一命名空间追加另一个文件 TTS 实例时，使用该实例独有的 `--service-name`。
按发布窗口应用清单后，核对 EndpointSlice 只指向当前代次的 TTS Pod。Service 可保留 ClusterIP，换代时将选择器、
端点描述和逐代凭据随同一份已批准交接更新。

```bash
python3 deploy/cluster/render-gateway-endpoint.py --kind tts --service-manifest \
  --file "${TTS_RELEASE_DIR:?}/gateway-file-tts-endpoint.json"
kubectl -n speechnexus get service engine-tts -o jsonpath='{.spec.clusterIP}:{.spec.ports[0].port}'
kubectl -n speechnexus get endpointslice -l kubernetes.io/service-name=engine-tts
```

在 `versions.env` 声明 `FILE_TTS_ENABLED=true`、现有 `ENGINE_ADDRESS`、上一步取得的不同
`FILE_TTS_ENGINE_ADDRESS`，以及算力宿主机上 `FILE_TTS_PRIVATE_DIR` 的绝对路径。运行 `init-env.py` 后，
生成的 `.runtime/cluster/compute.env` 包含两条受控引擎地址。用 `render-gateway-endpoint.py --kind tts --file …`
设置 TTS 描述的网络跳点，并用相同命令加 `--check` 核对。网络渲染保留已批准的代次和原生凭据。发布前使用
`scripts/dev-env/check-tts-assembly.py --private-dir …` 核对汇总在一起的三份同版私有文件。

启用时按[发布清单](#发布步骤可照抄)先完成算力面 `config-init` 和网关切换，核验 TTS 跳点、控制器原生证据、
权威 binding 就绪、声音资格及其有效期，再更新并重启 `job-dispatch`，最后更新并重启调用方的 `api`。用 `render-config.py --output-dir` 生成
`private-config.yaml`、`dispatch-env.yaml` 和 `api-env.yaml`，按上述顺序逐项应用。更新 Secret 后重启对应
Deployment 以加载新环境变量。停用时先渲染关闭态并切换 `api`，让仍启用 TTS 的派发器结清已受理的 Job 和租约，随后切换派发器、
网关和控制器。现有 ASR readiness CronJob 只证明 ASR。TTS 资格与续期须有目标代次自己的权威证据。

## 已知单点

桥接 Pod 已不在本装配里，两台主机之间的链路只剩「算力面容器 → 集群 Service ClusterIP」这一条，没有
中间进程。剩下的单点都在集群内：协调库与对象存储都是单副本 StatefulSet + `local-path` PVC，节点磁盘
故障即丢库/丢对象；引擎是单 Pod、单实例。本拓扑用于功能验证，不是高可用形态。

协调库本身是单副本 StatefulSet + `local-path` PVC：节点磁盘故障即丢库，备份策略不在本装配内。