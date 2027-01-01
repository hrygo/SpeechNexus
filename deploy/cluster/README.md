# 最小同构集群装配

本目录承载最小同构集群的可执行装配。目标、切片与验收口径见
[最小同构集群实施规划](../plans/2026-11-20-minimal-isomorphic-cluster.md)；本文件只写实际操作。

**应用面、数据面和引擎运行在 MegaCube k3s 的 `speechnexus` 命名空间内。** 算力面的 Docker Compose
运行在 MegaCube 宿主机，通过集群 Service 的 ClusterIP 访问数据和引擎。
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

### MacBook Workbench 私网入口

在 MacBook 上单独部署 Workbench Web 时，Web 容器只在宿主机环回地址提供界面，通过 `host.docker.internal` 访问宿主机的 Caddy 代理。
代理监听 `127.0.0.1`，只转发 `/v1/*` 与 `/v2/workbench/*` 到 MegaCube 已审核的私网 HTTPS 入口。Caddy 使用该入口的专用 CA，
上游地址匹配证书 SAN。启用通道、地址和 CA 路径由这个工作台入口的 `Caddyfile` 声明。

目标使用带主机名的 Kubernetes Ingress 时，在 MacBook Caddy 的 `reverse_proxy` 块设置
`header_up Host <REALTIME_PUBLIC_ORIGIN 的主机名>`。上游 TLS 按私网入口的证书 SAN 和专用 CA 验证，
浏览器的 `Origin` 保持原值。实时验收从 MacBook 的 Workbench 入口启动双工，检查同一 WebSocket 上的转写和 PCM。

登录用户的 `~/Library/LaunchAgents/org.speechnexus.macbook-workbench-lan.plist` 通过 `ProgramArguments` 从固定的本地二进制和
配置运行 `caddy run --config`。`RunAtLoad` 在加载时运行代理，`KeepAlive` 在退出后重新启动代理。查看当前用户域的代理状态。

```sh
launchctl print "gui/$(id -u)/org.speechnexus.macbook-workbench-lan"
```

Workbench 容器使用 `unless-stopped`。完整的登录恢复还依赖 Docker 引擎启动。验收使用工作台公开地址读取 `/workbench` 和
`/v1/models`，再通过同一地址提交合成音频，取得 MegaCube 上真实引擎的非空转写。[Docker Desktop 登录启动设置](https://docs.docker.com/desktop/settings-and-maintenance/settings/#general)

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

**协调账本以集群内 PostgreSQL 为权威。** API 和派发器使用集群内协调库，写侧已通过端到端 Job 验收。
迁移隧道已撤除，Docker Desktop 的旧协调库及其卷已删除，清理记录见
[#1280](https://github.com/hrygo/SpeechNexus/issues/1280#issuecomment-7304700036)。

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
各记一行。`docker_image_id` 取正在运行的容器的 `.Image`，
`containerd_pod_image_id` 取活动 Pod 的 `status.*ContainerStatuses[].imageID`。
运行时或镜像格式变化会影响这些标识所对应的摘要层。已有清单中的
`docker_config` 和 `containerd_manifest` 仍可用。部署期核对批准摘要：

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

采用独立资格镜像的私网开发装配，在发布记录的 `versions.env` 以单行 JSON 写
`WORKLOAD_IMAGE_PINS`，例如
`{"application":{"Deployment/api-file":{"api":"speechnexus-python:approved-file","stage-recipes":"speechnexus-python:approved-file"}},"compute":{"gateway-file":"speechnexus-python:approved-gateway"}}`。
`image_parity` 核对生效的 Deployment、CronJob 等对象模板，再沿控制器 UID 核对活动 Pod，
并按 Docker 容器名核对算力面。未声明专用镜像的工作负载仍受下节的通用 tag 约束。
保留评审后的镜像清单和部署控制器实际挂载的批准模板投影。使用
`verify-image-inventory.py --inventory <发布清单> --templates <模板投影> --live --expect-context <上下文>`
或使用同一批现场观测生成的 `--host-facts` 执行两项宿主检查。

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

### 独立文件 ASR 与 Vivian 共享槽

文件转写 API 和结算 worker 使用 `SPEECHNEXUS_TRANSCRIPTION_GATEWAY_BASE_URL` 指定文件 ASR 网关。
沿用部署的组件凭据。专用 HTTP 入口需要为其确切 origin 设置
`SPEECHNEXUS_TRANSCRIPTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN`。
未配置专用地址的部署沿用公共执行网关。文件 ASR 同代就绪续期向专用网关读取
`/internal/v1/asr-readiness-observation`，并和原 Pod 的控制器观察配对。

同一 Vivian 实例承接同步 WAV 与实时 PCM 时，两个 API 使用已批准的同一 TTS 绑定和单槽，
并启用 `SPEECHNEXUS_SPEECH_SHARED_TTS_SLOT_ENABLED=true`。同步和实时 TTS 按原请求入队。
共享槽双工先准入 ASR，收到 `nexus.tts.start` 时再原子准入完整 TTS 操作。未获得 TTS 租约的取消
保留原排队证据。已获得租约的操作在停止确认后归还。变更前依照
[未发布迁移清单](../../docs/releases/unreleased.md#1-数据库迁移)安装 `0092`、`0093` 并重放授权。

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
#    常规版本切换只变这两处。首次采用逐宿主身份时运行 init-env.py，核对并带入
#    该宿主的 COMPUTE_NODE_ID 和 COMPUTE_GATEWAY_ID 后再同步。
compute_env=.runtime/cluster/compute.env   # 该宿主核对后的渲染文件

# 3. 同步整个算力面部署目录——不只 compute.env
rsync -a deploy/cluster/compute/ <算力面目录>/          # compose.yaml / 网关 ASR 配置
cp "$compute_env" <算力面目录>/compute.env            # 本宿主核对后的渲染文件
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
宿主 `image_parity` 从运行容器的 Compose 标签读取原 `-f` 和 `--env-file` 顺序，
只保留每个服务解析出的镜像引用。有效 Compose 引用与实跑引用分别核对
`versions.env` 默认值或具名 `WORKLOAD_IMAGE_PINS`。读取不到已运行服务的配置会点名失败。
启用或停用文件 TTS 时，应用、派发和网关的切换顺序见[同段发布的启停约束](#文件-tts-装配与切换)。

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
  `runtime_instance_heads.current_generation` 相同。控制器每准备一个代次都变一次，而这份文件
  不会自动跟着变——两次实测都栽在这里（写 1、账本 11 时每次 submit 都被判 `invalid_execution_request`）。
  这条不是约定而是告警：CronJob **`endpoint-generation-check`**（`*/5 * * * *`，`workers.yaml`）
  每 5 分钟读宿主上那份文件并对照账本，漂移就非零退出、打一行 JSON：

  ```json
  {"event": "endpoint_generation_drift",
   "file": "/home/huangzhonghui/speechnexus-cluster-compute/gateway-file-asr-endpoint.json",
   "instance_id": "instance-asr-1", "file_generation": 1, "ledger_generation": 11,
   "problems": ["target.instance_generation is 1, the ledger's current_generation for target.instance_id='instance-asr-1' is 11"],
   "repair": "verify the placement pins, render a credential-free input and derive authentication for the ledger generation. Verify the final descriptor with python3 deploy/cluster/render-endpoint.py --file … --check"}
  ```

  `endpoint_generation_ok` 表示两者一致。看告警：`kubectl -n speechnexus get jobs | grep endpoint-gen`、
  `kubectl -n speechnexus logs job/<名字>`。按 `repair` 生成新代次输入及凭据，再核对最终描述。判据链在
  `tests/ci/test_endpoint_generation_alarm.py`（调度、`--check --json`、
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

角色授权与双向核验由包内 CLI `speechnexus-reconcile-roles` / `speechnexus-verify-roles`（同源读取
`role_grants.json`）统一承载，宿主机包装 `deploy/cluster/provision-roles.py` 与
`deploy/cluster/app-plane/verify-roles.py` 委托同一实现：

- **发布前凭据物理隔离两阶段 Job（`migrate-job.yaml`）**：`initContainer: migrate-ddl` 仅挂载
  `migrate-credentials`（`SPEECHNEXUS_MIGRATION_DATABASE_URL`，每笔迁移事务设置
  `lock_timeout=3000ms` / `statement_timeout=30000ms`，捕获 SQLSTATE `55P03` 按 `1s/2s/4s`
  最多重试 3 次）；主容器 `reconcile-and-verify-roles` 仅挂载 `role-admin-credentials`
  （`SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL`），依次执行
  `speechnexus-reconcile-roles --schema speech --phase=expand --grants-only`（涵盖全部集群窄角色、
  Job 三角色 `sn_job_writer`/`sn_job_admission`/`sn_job_dispatch` 与零 `TEMP` 载体角色
  `sn_api_mux`/`sn_realtime_mux`/`sn_reconciler_mux`，前置校验受限角色零对象所有权，仅补增量 `GRANT`
  而不回收旧列读取权限）与免密码 `SAVEPOINT` + `SET LOCAL ROLE` 双向探针
  `speechnexus-verify-roles --schema speech --strict`。
- **连接池复用与独立回退**：集群 `api.yaml` 默认启用 `SPEECHNEXUS_DB_POOL_MODE=multiplexed`（通过
  `SPEECHNEXUS_API_MUX_DATABASE_URL` 将单副本物理连接封顶在 `<= 12`）；应急回退只需在 `api` 上覆盖
  `SPEECHNEXUS_DB_POOL_MODE=dedicated` 即可无损切回按角色独立连接池。
- **排空后 Contract 收尾**：待新 ReplicaSet 就绪且旧 ReplicaSet 归零后，执行
  `speechnexus-reconcile-roles --schema speech --phase=contract --grants-only && speechnexus-verify-roles --schema speech --strict`
  原子回收历史漂移或下线列权限（`--check` 只读审计以退出码 `0`/`2`/`1` 区分已收敛、存在漂移与安全阻断）。
  宿主机仍可追加 `verify-roles.py --login-check` 按 `.runtime/cluster/compose.env` 复核直连登录；工作台两个登录角色授权目标在 `workbench` 命名空间。

### 公开实时会话准入配置

公开 WSS 使用经评审的实时配方。工作台通过预创建会话连接，标准转写 SDK 可使用已配置的默认模型直接连接。`versions.env` 的
`REALTIME_ASR_ENABLED`、`REALTIME_TTS_ENABLED`
分别控制应用面和算力面的同一通道，默认均为 `false`。输入与渲染产物按目标部署私有配置管理。启用前须已有获准的引擎实例代次、
对应实时池、原生认证和主机可达的专用引擎 Service。文件 ASR、TTS 的 batch Service 仍服务对应文件配方。

- 协调库完成迁移后，用 `provision-roles.py --realtime-session-only` 配置 `sn_realtime_session`，从部署密钥来源向该命令
  提供 `SN_ADMIN_DSN` 和 `SPEECHNEXUS_REALTIME_SESSION_ROLE_PASSWORD`。专用回收身份按下节配置。授权重放追加
  `--grants-only`，同批重放 Gateway 的实时授权。应用配置渲染从私有 `compose.env` 的两份角色密码生成各自的 DSN，
  二者都连接正式 `postgres:5432`。API 和回收单元使用同一 `SPEECHNEXUS_REALTIME_DEPLOYMENT_ID`。
- 在应用面 `.runtime/cluster/private` 按已启用通道提供 `realtime-asr-recipe.json`、`realtime-tts-recipe.json`。
  公开 ASR 配方固定 `asr_review`，需要提交前预览时一并固定 `asr_preview` 和对应的资源预算。
  公开 TTS 配方固定单一 `tts_talker` 阶段和已获资格音色。ASR 的预览与复核阶段使用同一 Gateway 和宿主。
  受管实时 TTS 按[受管实时 PCM 取证](../../docs/operations/builtin-voice-qualification.md#受管实时-pcm-取证)
  完成迁移、角色授权重放、取证、音色审批和发布。正式启用前核对实时池与现役文件配方的共存容量。
- 单 Gateway 部署在 `compose.env` 设置 `SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL`，准备和 WSS 共用该受信 HTTPS 源。
  跨 Gateway 部署从私有目录的 `realtime-gateway-routes.json` 读取路由，`compose.env` 省略单 Gateway 地址。
  目录文件权限为 `0600` 或更严格。每条数组记录包含 `gateway_id`、`host_node_id`、唯一的私网 HTTPS `origin`
  和该 Gateway 的组件 `credential`。目录须覆盖已启用配方的全部原落点，API 启动时核对覆盖范围。
  正在收尾的会话仍需原落点，待租约结算后再移除对应记录。私有 CA 使用同目录的 `realtime-gateway-ca.pem`。
- 启用标准 SDK 的 `/v1/realtime?model=…` 时，在 `REALTIME_ASR_ENABLED=true` 的部署 `compose.env` 设置
  `SPEECHNEXUS_REALTIME_ASR_SDK_DEFAULTS`。值是单行 JSON，例如
  `{"model":"asr-quality","profile":{"id":"asr-manual","revision":"3"},"binding":{"id":"stream-asr","revision":"8"}}`。
  `model` 是 SDK 连接时填写的公开名称；`profile` 和 `binding` 引用已发布且与原实时配方匹配的版本。
  API 在默认工作空间内用这两个引用创建会话并走同一 PostgreSQL 准入。该配置仅进入 API。
- 在算力面的部署输入中将 `REALTIME_PRIVATE_DIR` 指向宿主机私有目录，并为启用通道设置
  `REALTIME_ASR_ENGINE_ADDRESS` 或 `REALTIME_TTS_ENGINE_ADDRESS`（私有 Service IP 与端口）。ASR 提供
  `gateway-realtime-asr-endpoint.json`，TTS 提供 `gateway-realtime-tts.json` 和 `gateway-realtime-tts-endpoint.json`。
  TTS 配置引用 `/etc/speechnexus/gateway-realtime-tts-endpoint.json`。`config-init` 使用生产加载器校验端点、凭据形状和运行范围，
  并按 Gateway UID 以 `0600` 写入配置卷。启用或替换通道后按发布顺序重新运行 `config-init`，再重建 Gateway。
- 配方包含 `asr_preview` 时，在 `REALTIME_ASR_ENABLED=true` 的算力面另设
  `REALTIME_ASR_PREVIEW_ENGINE_ADDRESS` 并提供 `gateway-realtime-asr-preview-endpoint.json`。
  该描述符使用预览阶段的目标代次和原生凭据，沿用 ASR 的 `vllm_api_key_v1` 格式。
  `init-env.py` 从该地址派生 Gateway 的私有文件路径和允许访问的引擎地址。
- `compose.env` 的 `REALTIME_PUBLIC_ORIGIN` 取浏览器可见的 HTTPS Origin。默认 `REALTIME_PUBLIC_INGRESS_MODE=kubernetes` 使用
  DNS 主机名与标准 443 端口。`REALTIME_PUBLIC_INGRESS_CLASS` 指定目标集群实际存在的 IngressClass，
  `REALTIME_PUBLIC_TLS_SECRET` 引用部署 PKI 证书的 Secret。复用集群外的既有 TLS 代理时，设置
  `REALTIME_PUBLIC_INGRESS_MODE=external`，填写该入口的实际 Origin，可用证书 SAN 中的 IP 和非标准端口。
- 两种入口均将精确的 `/v1/realtime` 直接路由到 API，其余使用 Workbench；代理传递原 `Origin` 与合法 `Host`，
  覆盖客户端的转发协议头，并向 API 发送唯一的 `X-Forwarded-Proto: https`。
  `SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS` 为 API 看到的实际直连代理 IP 的 JSON 数组。
  用同一代理跳点的访问日志取证，代理地址变化时同步更新该数组。防火墙将 API 的 `8000` 端口限制在部署内部。

`render-config.py --topology in-cluster --output-dir <私有输出目录>` 生成 API Secret、配方 Secret、独立回收 Secret 和 Deployment。
Kubernetes 模式还生成 `workbench-realtime.yaml`。外部 TLS 模式使用新的渲染目录，避免沿用之前生成的 Ingress 文件。
路由目录由 API 与回收进程的两个 Secret 共同引用，回收 Pod 只读挂载私有 CA 文件。先安装角色授权和配置，核验应用和回收就绪，
再切换 TLS 入口及验证握手。

复用 MegaCube 的私网 Caddy 时，在现有 MacBook 来源和路径匹配的 `handle` 内配置精确路由。将
`API_CLUSTER_IP` 和 `WORKBENCH_CLUSTER_IP` 替换为对应 Service 的现行 ClusterIP，并保留已有证书、监听地址和来源限制。

```caddyfile
handle @macbook_api {
    @realtime path /v1/realtime
    handle @realtime {
        reverse_proxy http://API_CLUSTER_IP:8000 {
            header_up X-Forwarded-Proto https
        }
    }
    handle {
        reverse_proxy http://WORKBENCH_CLUSTER_IP:8080
    }
}
```

私网 Gateway TLS 使用 `compute/compose.realtime-tls.yaml`。在已同步的 `compute/` 目录准备私有 `realtime-tls.env`，
在 `versions.env` 固定并从中取 `CONTROLLER_RUNTIME_DELIVERY_PROXY_IMAGE`，设置 `GATEWAY_REALTIME_TLS_BIND_IP` 为获准的宿主私网 IPv4，
`GATEWAY_REALTIME_TLS_CERT_FILE` 和 `GATEWAY_REALTIME_TLS_KEY_FILE` 为部署 PKI 的证书链与私钥路径。TLS 证书的 SAN 须匹配
该 Gateway 配置的 HTTPS 主机名，私钥只向 TLS 容器的执行身份开放读取。代理监听 `18444`，防火墙限制在获准部署网段。
代理接收实时准备、WebSocket、实时就绪和实时恢复。恢复使用 `/internal/v1/executions/realtime/{submit_intent_id}/recovery`
与 `/internal/v1/executions/realtime/{submit_intent_id}/abort-intents`。Gateway 校验组件凭据和原实时执行归属，
并且仅对该覆盖文件配置的本机代理接受 WebSocket scheme 证明。

```bash
docker compose --env-file compute.env --env-file realtime-tls.env \
  -f compose.yaml -f compose.realtime-tls.yaml config --quiet
docker compose --env-file compute.env --env-file realtime-tls.env \
  -f compose.yaml -f compose.realtime-tls.yaml up -d gateway gateway-realtime-tls
```

撤回入口前先让现有会话完成或关闭并核对其原租约，随后使用同一组 Compose 文件停止 `gateway-realtime-tls`，
用基础 `compose.yaml` 重建 Gateway 以撤销本机代理授权。回收进程继续按持久账本推进。

双工会话要求 ASR 和 TTS 均已启用，应用面私有目录的 `realtime-duplex-recipe.json` 用于安装经评审的配对审批。
所有配方与审批路径均为容器内绝对路径，目标为 API 进程用户拥有的普通文件，权限为 `0600` 或更严格。
配对审批固定一个已发布且通过生产验证的 `duplex` 预设版本，以及两份单能力文件中的 `recipe_digest`。
两份配方共用工作空间及其准入策略和配额策略。省略配对审批时，单能力入口仍可独立启用。

```json
{
  "protocol": "realtime_duplex_admission_v1",
  "profile": {"id": "<published-duplex-profile-id>", "revision": "<revision>"},
  "asr_recipe_digest": "sha256:<asr-recipe-digest>",
  "tts_recipe_digest": "sha256:<tts-recipe-digest>"
}
```

双工连接按固定预设和配方在一个事务中预留两路的全部阶段资源。ASR 与 TTS 可使用不同的已审核落点，各阶段的准备、WSS 和中止
请求发给原 Gateway。替换配对审批后，旧配置下已创建且尚未预留资源的会话须按当前审批重新创建。

### 受管实时引擎发布

`CONTROLLER_RELEASE_DIR` 包含经评审的完整 `approved-templates.json` 和其中引用的预热请求原件。渲染器保留该节点的全部模板，
确认启用通道使用原生鉴权和固定的预热正文。实时 CustomVoice 模板显式设置 `VLLM_USE_V2_MODEL_RUNNER=1`，
使受管退役查询使用 MRv2 runner。`--node-id` 使用[逐宿主控制器装配](#算力面控制器)声明的 `host_node_id`，
使模板 ConfigMap 与该宿主的 Deployment 一致。按目标节点启用的通道指定 `--lane`。

```bash
uv run --package speechnexus-node-controller python \
  deploy/cluster/compute/render-approved-realtime-templates.py \
  --release-dir "$CONTROLLER_RELEASE_DIR" --node-id "$controller_node_id" --lane asr --lane tts
```

控制器加载批准包后，用 [`speechnexus-manage-runtime-intent`](../../docs/operations/production-runtime-delivery.md#写入受管实时意图)
从已评审的配方记录原 prepare。目标代次已登记后按通道处理端点。`realtime_pool` 为 `asr-realtime` 或 `tts-realtime`，
`realtime_kind` 默认与池名相同。预览阶段使用 `realtime_pool=asr-realtime` 和 `realtime_kind=asr-preview-realtime`，
独立渲染 `engine-asr-preview-realtime` Service。Service 的选择器固定该阶段目标描述符中的实例与代次。
在同一命名空间装配第二个同类实例时，为 `--service-manifest` 传入该实例独有的 `--service-name`，并将该 Service 的 ClusterIP
用于对应宿主的网关端点。
`realtime_target_input` 是不含凭据的受控端点输入，含 `protocol`、`target`、`address`、`port` 和 `served_model`。
向账本命令提供目标部署的只读 `SPEECHNEXUS_DATABASE_URL`，代次由原实例当前账本派生，节点、Gateway、池和绑定版本须与该行一致。

```bash
uv run --all-packages python deploy/cluster/render-endpoint.py --file "$realtime_target_input"
python3 deploy/cluster/render-gateway-endpoint.py --kind "$realtime_kind" \
  --service-manifest --file "$realtime_target_input"
```

应用渲染的 ClusterIP Service 后，核对 EndpointSlice 中的就绪后端是对应节点上的原实例和代次，端口与批准的监听端口一致。
将 Service IP 和端口写入该通道的 `REALTIME_*_ENGINE_ADDRESS` 并渲染 `compute.env`。`realtime_compute_values` 指向该渲染文件。
从该文件的 `ENGINE_ALLOWED_ADDRESSES` 向凭据生成命令提供 `SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES`。
向同一命令从控制器密钥来源提供 `SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY`，只将生成的代次凭据交给 Gateway。
输出 `realtime_endpoint` 为对应通道的私有描述符，须使用尚未存在的文件路径。

```bash
python3 deploy/cluster/render-gateway-endpoint.py --kind "$realtime_kind" \
  --values "$realtime_compute_values" --file "$realtime_target_input"
uv run --all-packages python scripts/dev-env/provision-controlled-asr.py \
  --pool "$realtime_pool" --input "$realtime_target_input" --output "$realtime_endpoint"
uv run --all-packages python deploy/cluster/render-endpoint.py --check --file "$realtime_endpoint"
python3 deploy/cluster/render-gateway-endpoint.py --check --kind "$realtime_kind" \
  --values "$realtime_compute_values" --file "$realtime_endpoint"
```

按[发布步骤](#发布步骤可照抄)先运行 `config-init` 再重启 Gateway。切换代次前先关闭在途会话，按
[原停止意图结算](../../docs/operations/production-runtime-delivery.md#结算原停止意图)核对原代次的租约清理和基线预算归还。
端点账本校验确认路由身份。按[首次就绪](../../docs/operations/production-runtime-delivery.md#应用首次就绪收据)
安装原代次收据，并按[实时实例定时续证](../../docs/operations/production-runtime-delivery.md#实时实例定时续证)部署续证 CronJob。
实时准入仍使用目标代次的资格与容量证据，TTS 配方须绑定已获实时 PCM 资格的音色。

### 实时会话关闭回收（显式启用）

实时会话使用独立的 `realtime-session-cleanup` Deployment。进程每 5 秒扫描持久关闭账本和原执行期限，
消费 Gateway 写入的停止证据，并在原配方的全部租约与 attempt quota 释放后结算会话。重启从同一账本恢复。
通用 `lease-reconciler` CronJob 处理终态 Job 的未派发租约，实时回收单元使用 `sn_realtime_cleanup` 专用身份。

协调库迁移成功并重放 Gateway 授权后，从部署私有配置向进程环境提供 `SN_ADMIN_DSN` 和
`SPEECHNEXUS_REALTIME_CLEANUP_ROLE_PASSWORD`。首次启用执行以下命令。后续授权重放在同一入口追加
`--grants-only`，使用既有角色且无需读取角色口令。`sn_realtime_cleanup` 的权限由
`realtime_cleanup_grants` 生成，回收进程在启动时逐列核对有效权限。

```bash
uv run --all-packages python deploy/cluster/provision-roles.py --realtime-cleanup-only
```

由部署密钥来源提供 `SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL`，用该角色及其同一口令连接
集群内 `postgres:5432` 的正式协调库。`realtime_cleanup_env_file` 指向仓库外权限为 `0600` 的私有环境文件。
`realtime_deployment_id` 取实际实时准入使用的部署标识。部署清单沿用 `versions.env` 的 `PYTHON_IMAGE`。

```bash
kubectl -n speechnexus create secret generic realtime-session-cleanup-env \
  --from-env-file="$realtime_cleanup_env_file" --dry-run=client -o yaml \
  | kubectl -n speechnexus apply -f -
python3 deploy/cluster/app-plane/render-realtime-cleanup.py \
  --deployment-id "$realtime_deployment_id" --credentials-secret realtime-session-cleanup-env \
  | kubectl -n speechnexus apply -f -
kubectl -n speechnexus rollout status deployment/realtime-session-cleanup
kubectl -n speechnexus logs deployment/realtime-session-cleanup
```

`realtime_session_cleanup_pass` 表示进程已连接并扫描协调库。使用同一部署标识观察关闭或过期会话结算时，
还需核对原租约与 `admission_attempts.quota_state`。Gateway 负责实时原生停止取证。跨 Gateway 部署用上节渲染入口安装回收身份、
共享路由目录和 CA。回收读取原关闭记录，按原 Gateway 与宿主查询或提交中止，取证后才结算原租约。
回退时可将该 Deployment 缩容为 0，日后恢复副本会继续原账本。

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

以下命令只适用于迁移期间旧库仍存在的第 4 步。当前安装的旧协调库已删除，故障恢复应使用集群内协调库的恢复流程。
在第 4 步回退时，把读侧 DSN 改回隧道，集群内库与数据原地保留：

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

端点 `target.instance_generation` 取自 `runtime_instance_heads.current_generation`。从同一批准配方与原 prepare
核对节点、Gateway、池、实例和绑定版本。`file_asr_target_input` 是该目标的无凭据描述。使用协调库只读 DSN
写回该输入的代次，再按目标和监听端口生成原 ClusterIP Service 的清单。

```bash
uv run --all-packages python deploy/cluster/render-endpoint.py --file "$file_asr_target_input"
python3 deploy/cluster/render-gateway-endpoint.py --kind asr --service-manifest \
  --service-name "$file_asr_service" --file "$file_asr_target_input"
```

在同一 Service 上应用经过评审的选择器，保留现有 ClusterIP。核对 EndpointSlice 只向批准节点上对应代次的已就绪 Pod 路由。
从实际 Service 读取地址和端口，通过 `ENGINE_ADDRESS` 渲染 `compute.env`。凭据生成命令从控制器的密钥来源读取
`SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY`，其 `SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES` 使用本次渲染的允许集合。
`file_asr_endpoint` 是为新代次生成的私有描述路径，生成前该路径应未被占用。

```bash
python3 deploy/cluster/render-gateway-endpoint.py --kind asr --values "$compute_env" \
  --file "$file_asr_target_input"
uv run --all-packages python scripts/dev-env/provision-controlled-asr.py --pool asr-batch \
  --input "$file_asr_target_input" --output "$file_asr_endpoint"
uv run --all-packages python deploy/cluster/render-endpoint.py --file "$file_asr_endpoint" --check
python3 deploy/cluster/render-gateway-endpoint.py --kind asr --values "$compute_env" \
  --file "$file_asr_endpoint" --check
```

合法的账本 head 是端点代次写入的前置条件。漂移检查比较文件与账本。代次和地址核对通过后，将该描述交给
`config-init`，按[发布步骤](#发布步骤可照抄)重启 Gateway，从正式入口验证原生鉴权和非空转写。

### 引擎可达性演练与恢复

在算力宿主使用指向目标集群的 kubeconfig，选用单槽 ASR 的空闲维护窗口。演练期间引擎 Service
暂时没有匹配端点。演练给现有 selector 增加一个临时条件，清理只删除该条件，保留原有 selector、
Service 和引擎 Pod。开始前确认 Service selector 和引擎 Pod 都未使用该临时键。

先定义恢复命令。需要更换终端时，在指向同一集群的终端重新执行这一段即可重试恢复。

```bash
restore_hop=$(cat <<'SH'
kubectl -n speechnexus --request-timeout=10s patch service engine-asr-1 --type=merge \
  -p '{"spec":{"selector":{"speechnexus.io/engine-path-drill":null}}}'
SH
)
```

```bash
kubectl -n speechnexus get service engine-asr-1 -o jsonpath='{.spec.selector}{"\n"}'
kubectl -n speechnexus get pods -l speechnexus.io/engine-path-drill

stop_hop=$(cat <<'SH'
kubectl -n speechnexus --request-timeout=10s patch service engine-asr-1 --type=merge \
  -p '{"spec":{"selector":{"speechnexus.io/engine-path-drill":"isolated"}}}'
SH
)
python3 scripts/dev-env/check-engine-path.py --stop "$stop_hop" --start "$restore_hop"
```

脚本在尝试 `--stop` 后执行恢复，即使注入命令返回失败、未观察到不可达或 `/readyz` 返回异常。
如果恢复失败或脚本被强制终止，执行 `sh -c "$restore_hop"`，再用
`curl -fsS http://127.0.0.1:8010/engine-reachability` 确认 `observed_at_us` 推进且 `reachable=true`，
并核对临时 selector 键已移除。脚本在注入与恢复后均等待新的网关采样。
故障阶段和恢复阶段均通过才退出 0。这项检查覆盖可达性和控制面就绪。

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

`deploy/cluster/compute/render-controller.py` 渲染常驻 k3s 控制器，取代 `compose.yaml` 里的 `controller` 服务。每台算力宿主
在该宿主的私有 `compose.env` 成对声明 `COMPUTE_NODE_ID` 和 `COMPUTE_GATEWAY_ID`，`init-env.py` 将两者写入 `compute.env`。
Gateway、配置初始化和 binding 停用 worker 使用这组身份。兼容现有 MegaCube 的默认身份为 `node-megacube-1` 与 `gateway-megacube-1`。

控制器的 `--node-id` 必须与该宿主 `compute.env` 的 `COMPUTE_NODE_ID` 一致。`--node-name` 使用该物理宿主在目标集群的
Node `metadata.name`。Deployment 通过必需的节点亲和性匹配这个名称。控制器从 Downward API 读取 Pod 的 `spec.nodeName`，
把引擎 Pod 调度到同一节点，并核对名称后采信就绪和停止证据。目标节点丢失时，该控制器仍属于原节点。

`node-megacube-1` 沿用 `node-controller`、`controller-state` 及现有 ConfigMap、Secret 和 Service 名。其他节点的这些
资源名追加 `-<host_node_id>`，每台控制器使用独立 PVC、已批准模板、组件 Secret 和 HTTPS 证书。所有控制器使用命名空间
内的 `speechnexus-node-controller` ServiceAccount。逐宿主渲染适用 3–35 字符的 DNS 节点 ID。

- `SPEECHNEXUS_CONTROLLER_RUNTIME=k8s`：驱动改为经 API server 建引擎 Pod
- `hostNetwork: true` + `SPEECHNEXUS_CONTROLLER_HOST=127.0.0.1`：网关与桥都是以宿主
  `127.0.0.1:8022` 找控制器的，Pod 共享宿主网络命名空间才能保住这两条路径，同时仍只绑环回。
  代价是探针必须打到 `127.0.0.1`（打 Pod IP 永远连不上，会重启健康的控制器）
- 不挂容器守护进程 socket：选了 k8s 驱动之后，那条路径没有任何调用方

**切换顺序**：先停 compose 的 `controller` 服务，再 apply 本清单——两者都绑 8022，先起后停会
`address already in use` 并进入 `CrashLoopBackOff`。回退反过来：`kubectl -n speechnexus scale
deploy/node-controller --replicas=0`，再 `docker compose ... start controller`。

**既有实例的停止证据**

控制器校验 Pod 的实例、代次、模板和节点，先持久化 UID 与按 Pod 名过滤的列表快照 `resourceVersion`，
再向 Kubernetes 提交带该 UID 前置条件的删除请求。轮询遗漏终止状态时，控制器从已记录的版本重读 Pod 删除事件，
仅采信原 UID 的引擎退出码。原 Pod 从 API 消失后才确认资源释放。

事件历史过期或删除事件未提供退出码时，停止记录的退出码为空。Gateway 的 `verified-stop` 恢复
要求原实例身份、实际退出码和资源释放同时成立。这种情况下原未知执行继续隔离，按
[协调账本恢复手册](../../docs/operations/reconciliation-recovery.md)处理。
保存列表快照版本的停止检查点需要支持该格式的控制器读取。

控制器镜像经 `init-env.py` 从 `versions.env` 投影，GPU 预算取自同一宿主渲染后的 `compute.env`。组件凭据由 Secret 提供，
批准模板由 ConfigMap 提供。ASR 单独安装时，首次按下方命令创建 ConfigMap。已有安装升级时保留
当前 ConfigMap，启用 CustomVoice 时按下一节更新。

```bash
# 镜像必须先进入 k3s 的 containerd。二选一，都要求节点权限或一个内网 registry。
docker save speechnexus-node-controller:<sha> | sudo k3s ctr images import -
#   或者：docker push <registry>/speechnexus-node-controller:<sha>，再把清单里的
#   image 换成该地址

# 仅首次安装 ASR 时执行。控制器持有自己的节点组件凭据。
kubectl -n speechnexus create configmap controller-approved-templates \
  --from-file=approved-templates.json=deploy/cluster/compute/approved-templates.json
controller_component_token="$(openssl rand -hex 32)" &&
  printf '%s' "$controller_component_token" |
    kubectl -n speechnexus create secret generic controller-component-token --from-file=token=/dev/stdin
unset controller_component_token

python3 deploy/cluster/init-env.py
python3 deploy/cluster/compute/render-controller.py \
  --node-id "$controller_node_id" --node-name "$controller_node_name" \
  --compute-values .runtime/cluster/compute.env > "$controller_manifest"
kubectl apply -f "$controller_manifest"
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

### CustomVoice 凭据和预热文件

先确认目标节点的镜像摘要、镜像入口与实测启动参数、只读模型目录及 GPU 预算。用
`uv run python scripts/dev-env/verify-file-asr-artifacts.py --pin deploy/engines/file-tts-customvoice/artifact-pin.json --model-root "$SPEECHNEXUS_TTS_MODEL_ROOT"`
校验模型目录。按[制品交接](../../docs/operations/file-tts-binding-handoff.md#部署还必须固定的事实)
准备完整的 `approved-templates.json`，保留仍在使用的模板，并将 CustomVoice 的受保护预热请求配置为
`/v1/audio/speech`。在部署目录外准备合成的 `customvoice-warmup.json`，固定实际服务模型和内置音色。
模板中的 `body_path` 为 `/etc/speechnexus/customvoice-warmup.json`，`body_sha256` 使用发布文件的原始字节计算。

先部署支持该模板和预热的控制器镜像。在维护窗口结束旧配置下的未决 prepare，再从同一份批准的发布目录
更新模板和预热文件。`CONTROLLER_RELEASE_DIR` 指向仓库外的发布目录，`CONTROLLER_ENGINE_AUTH_ROOT_FILE`
指向受保护的私有文件。根密钥文件必须含 64 个小写十六进制字符，末尾无换行。它只通过控制器的 Secret
注入，执行网关使用独立交接的逐代派生凭据。

```bash
kubectl -n speechnexus create secret generic controller-engine-auth-root \
  --from-file="root-key=${CONTROLLER_ENGINE_AUTH_ROOT_FILE:?}" \
  --dry-run=client -o yaml | kubectl apply --server-side -f -
kubectl -n speechnexus create configmap controller-approved-templates \
  --from-file="approved-templates.json=${CONTROLLER_RELEASE_DIR:?}/approved-templates.json" \
  --from-file="customvoice-warmup.json=${CONTROLLER_RELEASE_DIR:?}/customvoice-warmup.json" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n speechnexus rollout restart deployment/node-controller
kubectl -n speechnexus rollout status deployment/node-controller
```

ASR 单独运行时不创建 `controller-engine-auth-root`。加载已批准的原生鉴权模板时，根密钥缺失或格式非法会拒绝
启动。缺少预热文件、摘要不符、鉴权失败或耗尽期限时，该代次不能进入 `ready`。控制器使用当前引擎 Pod 的
`status.podIP` 连接模板端口。验收时在正式控制器提交 prepare，以原意图 ID 查询
受组件凭据保护的 `GET /internal/v1/nodes/{node_id}/instance-intents/{intent_id}/qualification-observation`，确认 `ready`
和原生证据均与同一代次对应。还须在目标节点验证从控制器宿主网络到该 Pod 端口的实际可达性。
网关接入和权威资格另按[文件 TTS 默认装配](../../docs/operations/file-tts-runtime.md)执行。

恢复 ASR 单独运行时，先按原意图停止并确认 CustomVoice 代次释放，再用 ASR 批准模板更新同一个
ConfigMap，移除 `controller-engine-auth-root` 并重启控制器。只包含无鉴权模板的控制器启动时要求该密钥缺省。

### 受管意图的 HTTPS 投递与首次观察

受管节点使用 [原意图投递 worker](../../docs/operations/production-runtime-delivery.md)，其接收回执保留在原投递账本。
先用 `--mode service` 渲染并应用该宿主的 Service，取得对应 `runtime-delivery-controller` 的 ClusterIP。部署 PKI 签发
该 IP 的 SAN 证书，将证书和私钥投影为该宿主 `controller-runtime-delivery-tls` Secret 的 `tls.crt`、`tls.key`。
用 `--mode https` 和固定的 `--proxy-image` 渲染同一节点的完整装配。代理监听实际私网宿主地址的 `18443`，将 runtime intent
的 HTTP 请求转给同 Pod 的控制器。宿主防火墙须将此端口限制在获准部署网络。
轮换证书时重启代理并复核同一个 ClusterIP 的证书链与 IP SAN。

```bash
python3 deploy/cluster/compute/render-controller.py --mode service \
  --node-id "$controller_node_id" --node-name "$controller_node_name" > "$controller_service_manifest"
kubectl apply -f "$controller_service_manifest"

# 签发并安装该 Service IP 的证书后渲染 Deployment。
python3 deploy/cluster/compute/render-controller.py --mode https \
  --node-id "$controller_node_id" --node-name "$controller_node_name" \
  --compute-values .runtime/cluster/compute.env \
  --proxy-image "$CONTROLLER_RUNTIME_DELIVERY_PROXY_IMAGE" > "$controller_manifest"
kubectl apply -f "$controller_manifest"
```

Gateway 需要恢复原实例代次的停止证据时，控制器代理转发精确的 `verified-stop` GET。Gateway 的恢复配置固定该 Service 地址、
`18443`、签发 CA 和原执行绑定，并使用目标控制器的独立组件凭据。证据由控制器的原意图账本产生。

在算力宿主的私有目录放置 `gateway-recovery.json` 与 `node-ca.crt`，由 Gateway 的运行 UID 读取。
配置中的 `node.tls_ca_file` 固定为容器内的 `/etc/speechnexus-recovery/node-ca.crt`。从原执行与受管代次账本
取得该节点的绑定清单，按[恢复配置契约示例](../../docs/components/execution-gateway.md#默认进程的自动恢复配置与生命周期)生成配置。
私有 `recovery.env` 通过 `GATEWAY_RECOVERY_PRIVATE_DIR` 指向宿主的绝对目录，并由部署密钥来源提供
`SPEECHNEXUS_GATEWAY_RECOVERY_NODE_COMPONENT_TOKEN`。该凭据由目标控制器验证，与 Gateway 自身的组件凭据分别配发。

```bash
docker compose --env-file compute.env --env-file recovery.env \
  -f compose.yaml -f compose.gateway-recovery.yaml config --quiet
```

将同一组恢复参数用于[发布步骤](#发布步骤可照抄)中的 Gateway 重建。已启用实时私网入口时同时保留实时 TLS overlay。
用原 `submit_intent_id` 核对停止证据和执行终态。归还实例基线容量时再走原停止意图结算。

按节点为应用面创建包含 `database-url`、`controller-token` 的独立 Secret，DB 连接使用已安装
`runtime_delivery_grants` 的非 owner 角色。私有 CA 通过包含 `ca.crt` 的 ConfigMap 投影。使用
`deploy/cluster/app-plane/render-runtime-delivery.py` 显式生成 worker Deployment，传入
`--worker-node-id`、`--target-node-id`、`--database-schema`、`--credentials-secret`、
`--controller-address`（上述 ClusterIP）、`--controller-port 18443`，私有 CA 用 `--ca-config-map`。
真实验收以原 `(target_node_id,intent_id)` 核对已提交请求、投递回执、TLS 和节点认证。

原 prepare 投递后按[首次就绪与续证手册](../../docs/operations/production-runtime-delivery.md#应用首次就绪收据)
推进收据与预算，按[原停止意图结算](../../docs/operations/production-runtime-delivery.md#结算原停止意图)确认停止和资源释放。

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
权威 binding 就绪、声音资格及其有效期，再更新并重启 `job-dispatch`，最后更新并重启调用方的 `api`。应用配置渲染
产物分为 `private-config.yaml`、`dispatch-env.yaml` 和 `api-env.yaml`，更新 Secret 后相应 Deployment 才能加载
新环境变量。停用时先渲染关闭态并切换 `api`，让仍启用 TTS 的派发器结清已受理的 Job 和租约，随后切换派发器、
网关和控制器。现有 ASR readiness CronJob 只证明 ASR。TTS 资格与续期须有目标代次自己的权威证据。

## 已知单点

算力面容器直连集群 Service ClusterIP。当前装配的协调库与对象存储都是单副本 StatefulSet + `local-path` PVC，节点磁盘
故障即丢库/丢对象；引擎是单 Pod、单实例。本拓扑用于功能验证，不是高可用形态。

协调库本身是单副本 StatefulSet + `local-path` PVC：节点磁盘故障即丢库，备份策略不在本装配内。
