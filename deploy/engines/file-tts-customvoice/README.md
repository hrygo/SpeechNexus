# 文件 CustomVoice 固定输入

本目录保存固定制品、vLLM-Omni 镜像/源码及完整草稿注册定义；不保存模型、本机路径、
凭据、binding revision、容量 manifest 或资格回执。

离线校验复用现有命令，其名称为兼容 ASR 调用方保留：

```bash
uv run python scripts/dev-env/verify-file-asr-artifacts.py \
  --pin deploy/engines/file-tts-customvoice/artifact-pin.json \
  --model-root "$SPEECHNEXUS_TTS_MODEL_ROOT"
```

生成现有 `BindingDefaultsCreateRequest` 时，另加
`--emit-binding-request --binding-definition deploy/engines/file-tts-customvoice/binding-definition.json`，
以及注册方提供的 `--binding-id`、`--logical-model`、`--capacity-manifest-id`。
不传 `--vad-file`；工具不发 HTTP、不写数据库或分配身份。

详见[制品、参数与部署交接](../../../docs/operations/file-tts-binding-handoff.md)。
`runtime-pin.json` 是本次镜像只读核验的固定记录，离线模型校验不重新证明运行容器或依赖。

## 节点模板与变体槽位

[template.example.json](template.example.json) 给出该变体的节点模板形状，预热体为
[warmup-request.json](warmup-request.json)（其 sha256 写在模板的
`readiness.warmup.body_sha256`）。它与
[VoiceDesign 模板](../file-voice-design/template.example.json) 必须声明同一个
`variant_slot`（`tts-variant`）：同节点只能常驻一个 TTS 变体，两个变体同时装载时第二个
实例在 stage1 以 `CUDA error: out of memory` 失败。控制器在 prepare 时拒绝同槽位仍有
未 drain 实例的请求（HTTP 409 `intent_conflict`），槽位只在旧实例取得已核验 stop 后释放。

注意：样例中的 `<CUSTOMVOICE_MODEL_ROOT>`、`<SERVED_MODEL>`、`<NATIVE_SPEAKER_ID>` 与
`readiness.warmup.body_path` 由部署方按实际挂载替换；`command` 与镜像摘要沿用
[runtime-pin.json](runtime-pin.json) 固定的只读核验记录，部署前仍须核对实际 argv 与环境。

`command` 里的 `--omni` 是 vLLM-Omni 的分支开关，必须传，与 VoiceDesign、Base 两份模板一致：
不传时 `vllm-omni` 入口把参数交给上游 vLLM 的 `serve` 解析器，启动以
`unrecognized arguments` 退出（#1075）。CustomVoice 任务由 checkpoint 决定，argv 不传
`--task-type`。该镜像自报的参数面与两次实测（拒绝旧 argv、接受 `--omni`）记录在
`tests/fixtures/engine-cli/vllm-omni-sha256-5a12eac1/`，模板 argv 由
`tests/ci/test_engine_template_argv.py` 守住。

## 受管实时文本单元的原生身份

`Dockerfile.realtime` 从已核验的 vLLM-Omni 基础镜像构建受管实时 CustomVoice 派生镜像。
构建先核对语音入口、编排器、阶段客户端与核心、模型 runner、调度器、数据面、阶段间传输和首帧发送的源码摘要与字节数，
再定位入口和回收接线。
源码或接线不匹配时构建失败。用批准的基础镜像引用设置 `VLLM_OMNI_BASE`，用本次候选镜像名设置
`REALTIME_TTS_IMAGE`。从仓库根目录生成契约并构建。

```bash
make contracts-generate
docker build --file deploy/engines/file-tts-customvoice/Dockerfile.realtime \
  --build-arg "VLLM_OMNI_BASE=$VLLM_OMNI_BASE" --tag "$REALTIME_TTS_IMAGE" \
  --build-context realtime-tts-contracts=packages/contracts/src/speechnexus_contracts \
  deploy/engines/file-tts-customvoice
```

派生镜像只在 PCM SSE 请求带有唯一且符合原单元格式的 `X-Request-ID` 时，将该单元 ID 加上
`speech-` 前缀作为传给 `AsyncOmni.generate` 的外部请求 ID。其他请求沿用引擎的随机 ID。Gateway 先持久化原单元和发送许可，
再通过代次凭据发送此请求。原生 `generate` 为外部 ID 加后缀分配编排 ID，各阶段使用实际外发请求中的 worker ID。
派生镜像按自身摘要走实时引擎审批，模板、制品与资格报告固定同一摘要。

共享内存连接器按原分块键记录写入，包括已创建部分资源的失败写入。接到原生释放指令后删除该键的
POSIX 共享内存名和锁文件，删除失败时由保存线程重试，确认两者均已消失后才移除待清理记录。

固定的 CUDA Qwen3-TTS 配置使用 MRv2 和单进程执行器 `TP=PP=1`。Talker 的保存线程在数据面记录原请求终结、
原发送计数清零并收到编排释放指令后，确认对应分块键均已释放。数据面锁被占用时，保存线程继续发送，等待后续清扫周期。
Code2Wav 只有在原接收轮次和就绪发布退出、原暂存数据清除后才确认接收释放。取消会作废仍在途的读取，即使同一内部 ID 已重新注册。

阶段核心的私有工具调用 `omni_observe_realtime_worker_retirement` 接受原编排 ID 和该阶段 worker 内部的请求 ID。
Talker 与 Code2Wav 的 MRv2 runner 在原生准入后绑定这两个 ID，在原终结批次完成 runner 清理后记录终结。查询等原批次
离开阶段队列，核对原槽位、中间状态和解码缓存，并在实际设备完成 CUDA 同步后才返回 `true`。已绑定但仍在途时返回 `false`，
来源缺失、进程重启或设备同步失败时返回 `null`。每个 runner 保留最近 4096 个绑定，同一 worker ID 后续被调度时作废旧终结记录。

`omni_observe_realtime_compute_retirement` 进一步要求同一原请求的原生调度器已归还本地 KV 分配。
延迟归还按具体队列项跟踪，阶段查询在块池成功接收归还前返回 `false`。块池归还失败时，后续同批次号的归还无法解除该记录。
短期记录最多保留 4096 个绑定。原生 ID 被再次准入时，先作废原调度器和 worker 的记录。

`omni_observe_realtime_transfer_retirement` 对同一原编排 ID 和 worker ID 组合查询本地计算、该阶段的共享内存传输及首帧发送。
启用独立首帧发送时，发布线程处理完该 ID 的在途工作并放下锁页主机缓冲区后才确认；其他 ID 的在途工作可继续处理。

`AsyncOmni.speechnexus_observe_realtime_retirement` 在原生生成器退出后，用外部 ID 找到原编排 ID。
Talker 与 Code2Wav 在 `DP=1` 的分块流水线上各自记录外发时的阶段客户端、原生 Core 路由和 worker ID。
编排清理结束后，查询只读取两条原路由，对每条调用阶段核心的退役查询，并在回复后复核绑定。
已知仍在途时返回 `false`。客户端或 Core 路由变化、证据缺失、回复失效或超时时返回 `null`。
前端、编排器和每个阶段池分别保留最近 4096 个相关请求。一轮阶段查询仍在途时，新的查询返回 `null`。

受管引擎由单一 API 进程提供 [退役查询](../../../contracts/internal/realtime-tts-engine.openapi.yaml)，复用控制器为该代次签发的
`VLLM_API_KEY`。API 装配检查原生认证中间件实际使用该密钥，并确认语音入口与查询持有同一个引擎客户端。
Gateway 使用原准入的实例代次与绑定查询单元，核对回显 ID、响应类型和 `Cache-Control: no-store`。
租约结算依赖原关闭与全部已派发单元的可信证据。
