"""Keep managed realtime requests identifiable through vLLM-Omni retirement."""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Sequence
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

_API_SERVER = "vllm_omni/entrypoints/openai/api_server.py"
_SERVING_SPEECH = "vllm_omni/entrypoints/openai/serving_speech.py"
_SHM_CONNECTOR = "vllm_omni/distributed/omni_connectors/connectors/shm_connector.py"
_TRANSFER_ADAPTER = "vllm_omni/distributed/omni_connectors/transfer_adapter/base.py"
_STAGE_CORE = "vllm_omni/engine/stage_engine_core_proc.py"
_STAGE_POOL = "vllm_omni/engine/stage_pool.py"
_ORCHESTRATOR = "vllm_omni/engine/orchestrator.py"
_ASYNC_OMNI = "vllm_omni/entrypoints/async_omni.py"
_ASYNC_OMNI_BASE = "vllm_omni/entrypoints/async_omni_base.py"
_OMNI_BASE = "vllm_omni/entrypoints/omni_base.py"
_ASYNC_OMNI_ENGINE = "vllm_omni/engine/async_omni_engine.py"
_OMNI_ENGINE_BASE = "vllm_omni/engine/omni_engine_base.py"
_STAGE_CORE_CLIENT = "vllm_omni/engine/stage_engine_core_client.py"
_DATA_PLANE = "vllm_omni/worker_v2/omni_data_plane.py"
_MODEL_RUNNER = "vllm_omni/worker_v2/omni_model_runner.py"
_FIRST_AUDIO = "vllm_omni/worker_v2/first_audio_sender.py"
_MODEL_STATE = "vllm_omni/worker_v2/model_states/omni_model_state.py"
_EAGER_MTP = "vllm_omni/worker_v2/model_states/eager_mtp.py"
_SCHEDULER_MIXIN = "vllm_omni/core/sched/omni_scheduler_mixin.py"
_VLLM_SCHEDULER = "vllm/v1/core/sched/scheduler.py"
_CONNECTOR_RUNTIME = "vllm_omni/distributed/omni_connectors/model_runner/omni_connector_runtime.py"
_STAGE_UTILS = "vllm_omni/entrypoints/stage_utils.py"
_PAYLOAD_TRANSPORT = (
    "vllm_omni/distributed/omni_connectors/model_runner/omni_connector_payload_transport.py"
)
# Additional inputs from runtime-pin.json's source_commit. The build checks
# the installed connector and the engine paths that can schedule retirement.
_RETIREMENT_SOURCES = [
    {
        "file": _SHM_CONNECTOR,
        "digest": "sha256:3023c3e53b250ab7e8457d8854aa7b51cacc020deec07332f05fde98f19cd6ac",
        "size_bytes": 14494,
    },
    {
        "file": _TRANSFER_ADAPTER,
        "digest": "sha256:0cd25f5395b16034b5203feb2c11866092bcf2759c2ecdfe3c9c6d7aa7f45ea5",
        "size_bytes": 7595,
    },
    {
        "file": _STAGE_CORE,
        "digest": "sha256:cd6656864558141a04a298f00e3c65ef4766836b6ffe50d55f127a80d00f629c",
        "size_bytes": 16042,
    },
    {
        "file": _STAGE_POOL,
        "digest": "sha256:5abb92051223427c07dcdb042631b584877522c1ed1a65e1e03e90e6a2869884",
        "size_bytes": 69701,
    },
    {
        "file": _ORCHESTRATOR,
        "digest": "sha256:337eb4ab03c0910accd073e4f4245e64a7e37bec46af7fb2d6b4d73cc64943ce",
        "size_bytes": 171681,
    },
    {
        "file": _ASYNC_OMNI,
        "digest": "sha256:6311ae33aca7a90ea87ade0062bf9a5735198381feaaa3ae3b2b96b7ec87e9bb",
        "size_bytes": 70585,
    },
    {
        "file": _ASYNC_OMNI_BASE,
        "digest": "sha256:8dba4db66f02ef242f4eff3e01f1ad100b75bec211760a93a4409502f0d58cef",
        "size_bytes": 25114,
    },
    {
        "file": _OMNI_BASE,
        "digest": "sha256:4a20422b3b3a78970004d8335d49e5af8d08d0666050ff8afad396d1a6c5f1ea",
        "size_bytes": 37174,
    },
    {
        "file": _ASYNC_OMNI_ENGINE,
        "digest": "sha256:e3a8449ed4471fbb06f90fc2bc55512a7322e2d36a7fd1a96886872567cbe4e4",
        "size_bytes": 29336,
    },
    {
        "file": _OMNI_ENGINE_BASE,
        "digest": "sha256:48d0490f84ddca72ff8a1e149184813d86d624a6e2edd9b86116432beeab6e02",
        "size_bytes": 46185,
    },
    {
        "file": _STAGE_CORE_CLIENT,
        "digest": "sha256:21f18514da2869cae0f470c815e49846555756417bfdff08d42d8eb63fecb75f",
        "size_bytes": 21962,
    },
    {
        "file": _DATA_PLANE,
        "digest": "sha256:9e9e9e9e28c6a9305192f3fc27d5ead9b67a5f87bee7b9465239bedd2d4926dc",
        "size_bytes": 29504,
    },
    {
        "file": _MODEL_RUNNER,
        "digest": "sha256:15e5b5a852997300098dca795ed23dfce590bfbe06676de8a59252965e9d27f7",
        "size_bytes": 42013,
    },
    {
        "file": _FIRST_AUDIO,
        "digest": "sha256:0426352c0d136d49a27ade08eb9ed611af5bf58b4517ee1c56afc3c1c37c8a6b",
        "size_bytes": 7375,
    },
    {
        "file": _MODEL_STATE,
        "digest": "sha256:a727bfddc4400f46f031258215761f25085c9444f08092bc5a79d4350c3dc705",
        "size_bytes": 77497,
    },
    {
        "file": _EAGER_MTP,
        "digest": "sha256:87a5a5b7437b585886654dedf3142ead3f57e502a9031f149eb2c4fd3f3af340",
        "size_bytes": 34934,
    },
    {
        "file": _PAYLOAD_TRANSPORT,
        "digest": "sha256:01037cec2bbfb619f97bbd074dc5628cd9967003486e06effed4e3ed2dd5712d",
        "size_bytes": 74877,
    },
    {
        "file": _CONNECTOR_RUNTIME,
        "digest": "sha256:b472101cd3023f190e707f551c5ebc01e0c45de58d7709c057667644773445f8",
        "size_bytes": 51412,
    },
    {
        "file": _STAGE_UTILS,
        "digest": "sha256:f376360bd06eb9a51cef9a0dfcbf72b4438b19f523598994577b68023cb40fdf",
        "size_bytes": 10667,
    },
    {
        "file": _SCHEDULER_MIXIN,
        "digest": "sha256:55c4576b0772c3d94a4b02c9c40d87f290a18d976e074e280e52bb46b788db05",
        "size_bytes": 66417,
    },
    {
        "file": "vllm_omni/core/sched/omni_ar_scheduler.py",
        "digest": "sha256:865dbf68d1a2297fb11ae873300839018dff8b816592091d1572c77fce22ac34",
        "size_bytes": 116923,
    },
    {
        "file": "vllm_omni/core/sched/omni_generation_scheduler.py",
        "digest": "sha256:a9eacffc617228fecd3408e539c575151370e1fcb83f47b1839542f534748417",
        "size_bytes": 58877,
    },
]
_VLLM_SOURCE_PINS: list[dict[str, Any]] = [
    {
        "file": "vllm/entrypoints/openai/api_server.py",
        "digest": "sha256:470ff555bdc19f8e17edf4ee7b6ec3f49ff5af0f773e2a7f91bab536e2239109",
        "size_bytes": 1854,
    },
    {
        "file": "vllm/entrypoints/launchers/app.py",
        "digest": "sha256:edb09bc78527440a037fd077b11e98971c7376a9380afe7e918c8c0d1ad88ec2",
        "size_bytes": 2161,
    },
    {
        "file": "vllm/entrypoints/serve/middleware/register.py",
        "digest": "sha256:cff2d2c00e16f45a942eb1c1ef591834cb58d34ec9eefb3269f9134c4b1087bf",
        "size_bytes": 2519,
    },
    {
        "file": "vllm/entrypoints/serve/middleware/authenticate.py",
        "digest": "sha256:ceb576aa3c053a5bcf145cfbe3f81def0f7213480c4aa1531fc4c00e32955225",
        "size_bytes": 2355,
    },
    {
        "file": _VLLM_SCHEDULER,
        "digest": "sha256:d9a39870286c424cef2fc0730e24092ee3df67e848608e2278944846bab804ae",
        "size_bytes": 161925,
    },
    {
        "file": "vllm/v1/engine/core_client.py",
        "digest": "sha256:386b528a69029507f80a2df4d6df2a4fa6ba2ba811501dc3449ceea58b5cd90a",
        "size_bytes": 85131,
    },
]
_ORIGINAL_ID = 'request_id = f"speech-{random_uuid()}"'
_MANAGED_CORRELATION = """\
        if (
            raw_request is not None
            and request.response_format == "pcm"
            and request.is_sse_stream()
        ):
            from re import fullmatch

            correlations = raw_request.headers.getlist("x-request-id")
            if len(correlations) == 1 and fullmatch(@UNIT_ID_PATTERN@, correlations[0]):
                request_id = f"speech-{correlations[0]}"
"""

_ATTACH_RETIREMENT_ROUTE = '''\

def _speechnexus_attach_retirement_route(app, engine_client, api_server_count):
    """Mount the read on the authenticated frontend that owns the TTS generator."""
    from re import fullmatch

    from vllm import envs
    from vllm.entrypoints.serve.middleware.authenticate import AuthenticationMiddleware

    key = envs.VLLM_API_KEY
    auth = [item for item in app.user_middleware if item.cls is AuthenticationMiddleware]
    serving = getattr(app.state, "openai_serving_speech", None)
    observe = getattr(engine_client, "speechnexus_observe_realtime_retirement", None)
    if (
        api_server_count != 1
        or app.root_path
        or not isinstance(key, str)
        or fullmatch(r"[0-9a-f]{64}", key) is None
        or len(auth) != 1
        or auth[0].args
        or auth[0].kwargs != {"tokens": [key]}
        or getattr(serving, "engine_client", None) is not engine_client
        or not callable(observe)
    ):
        return

    async def observe_unit_retirement(request_id: str, raw_request: Request) -> Response:
        if raw_request.query_params or not fullmatch(@UNIT_ID_PATTERN@, request_id):
            return Response(status_code=404)
        retired = await observe(f"speech-{request_id}")
        return JSONResponse(
            {"request_id": request_id, "retired": retired if type(retired) is bool else None},
            headers={"Cache-Control": @CACHE_CONTROL@},
        )

    app.add_api_route(
        @RETIREMENT_PATH@, observe_unit_retirement, methods=["GET"], include_in_schema=False
    )
'''

_SHM_CLEANUP = '''\
    def cleanup(self, request_id: str) -> bool:
        """Unlink an exact key. True counts a segment unlinked by this call."""
        with self._pending_keys_lock:
            return self._cleanup_key_locked(request_id)

    def _cleanup_key_locked(self, key: str) -> bool:
        # A put records None. Only a tracked key selected for cleanup may retry.
        if key in self._pending_keys:
            self._pending_keys[key] = True

        unlinked = False
        try:
            unlinked = self._unlink_segment(key)
            try:
                os.unlink(self._lockfile_path(key))
            except FileNotFoundError:
                pass
        except (OSError, ValueError) as exc:
            logger.debug("cleanup: SHM key %s remains unresolved: %s", key, exc)
            return unlinked

        self._pending_keys.pop(key, None)
        return unlinked

    @staticmethod
    def _unlink_segment(key: str) -> bool:
        try:
            segment = shm_pkg.SharedMemory(name=key)
        except FileNotFoundError:
            return False
        segment.close()
        try:
            segment.unlink()
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def _lockfile_path(key: str) -> str:
        return f"/dev/shm/shm_{key}_lockfile.lock"
'''

_SHM_REAP = '''\
    def reap_consumed(self, *, max_keys: int = 64) -> None:
        """Reap consumed names and retry exact keys already cleared for retirement."""
        with self._pending_keys_lock:
            for _ in range(min(max_keys, len(self._pending_keys))):
                key = next(iter(self._pending_keys))
                self._pending_keys.move_to_end(key)
                if self._pending_keys[key]:
                    self._cleanup_key_locked(key)
                elif self._path_missing(f"/dev/shm/{key}") and self._path_missing(
                    self._lockfile_path(key)
                ):
                    self._pending_keys.pop(key)

    @staticmethod
    def _path_missing(path: str) -> bool:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False
'''

_SHM_PUT_FAILURE = """\
            if isinstance(put_key, str) and put_key.startswith("speech-rtt-"):
                # A failed write may have created either POSIX name already.
                with self._pending_keys_lock:
                    self._pending_keys.setdefault(put_key, None)
"""

_SHM_PREFIX_CLEANUP = '''\
    def cleanup_prefix(self, key_prefix: str) -> int:
        unlinked, _ = self._retire_chunk_prefix(key_prefix)
        return unlinked

    def retire_chunk_prefix(self, key_prefix: str) -> bool:
        """Confirm all recorded attempts in a quiescent sender's exact namespace."""
        _, released = self._retire_chunk_prefix(key_prefix)
        return released

    def _retire_chunk_prefix(self, key_prefix: str) -> tuple[int, bool]:
        with self._pending_keys_lock:
            keys = [
                key for key in self._pending_keys
                if key.startswith(key_prefix) and key[len(key_prefix):].isdigit()
            ]
            unlinked = sum(self._cleanup_key_locked(key) for key in keys)
            return unlinked, all(key not in self._pending_keys for key in keys)
'''

_MRV2_RELEASE_TARGET = """\
            runner = self._speechnexus_local_mrv2_runner()
            adapter = getattr(runner, "_omni_data_plane", None)
            if adapter is None:
                return
"""

_MRV2_STAGE_COMPUTE_OBSERVATION = '''\

    def _speechnexus_local_mrv2_runner(self) -> Any:
        executor = self.model_executor
        native_plane = getattr(self.scheduler, "_native_data_plane", False)
        if not isinstance(executor, UniProcExecutor) or not native_plane:
            return None
        parallel = executor.vllm_config.parallel_config
        if parallel.tensor_parallel_size != 1 or parallel.pipeline_parallel_size != 1:
            return None
        worker = getattr(getattr(executor, "driver_worker", None), "worker", None)
        return getattr(worker, "model_runner", None)

    def add_request(self, request: Any, request_wave: int = 0) -> None:
        requests = getattr(self.scheduler, "requests", None)
        worker_id = request.request_id
        if requests is not None and isinstance(worker_id, str) and worker_id not in requests:
            # A newly admitted request cannot inherit a prior worker's terminal
            # observation, even if it finishes without ever taking a GPU slot.
            runner = self._speechnexus_local_mrv2_runner()
            invalidate = getattr(runner, "_speechnexus_invalidate_worker_retirement", None)
            if invalidate is not None:
                invalidate(worker_id)
        super().add_request(request, request_wave)

    def omni_observe_realtime_worker_retirement(
        self, request_id: str, worker_id: str
    ) -> bool | None:
        """Observe one admitted worker ID on this stage's existing utility channel."""
        runner = self._speechnexus_local_mrv2_runner()
        observe = getattr(runner, "_speechnexus_observe_worker_retirement", None)
        if observe is None:
            return None
        batch_pending = any(
            worker_id in scheduled.num_scheduled_tokens
            or worker_id in scheduled.finished_req_ids
            or worker_id in scheduled.scheduled_cached_reqs.req_ids
            or any(request.req_id == worker_id for request in scheduled.scheduled_new_reqs)
            for _, scheduled, _ in self.batch_queue or ()
        )
        return observe(request_id, worker_id, batch_pending=batch_pending)

    def omni_observe_realtime_compute_retirement(
        self, request_id: str, worker_id: str
    ) -> bool | None:
        """Observe this stage's local KV allocation and CUDA worker for the bound ID."""
        observe = getattr(self.scheduler, "_speechnexus_observe_kv_retirement", None)
        if observe is None:
            return None
        released = observe(request_id, worker_id)
        if released is not True:
            return released
        return self.omni_observe_realtime_worker_retirement(request_id, worker_id)

    def omni_observe_realtime_transfer_retirement(
        self, request_id: str, worker_id: str
    ) -> bool | None:
        """Observe local compute, inter-stage transfer and first-audio delivery work."""
        runner = self._speechnexus_local_mrv2_runner()
        plane = getattr(runner, "_omni_data_plane", None)
        observe = getattr(plane, "_speechnexus_observe_transfer_retirement", None)
        if observe is None:
            return None
        released = observe(request_id, worker_id)
        if released is not True:
            return released
        compute = self.omni_observe_realtime_compute_retirement(request_id, worker_id)
        if compute is not True:
            return compute

        eager = getattr(getattr(runner, "model_state", None), "_eager_state", None)
        if not hasattr(eager, "first_audio_sender"):
            return None
        sender = eager.first_audio_sender
        if sender is None:
            return True
        idle = getattr(sender, "_speechnexus_first_audio_idle", None)
        return idle(worker_id) if idle is not None else None
'''

_MRV2_INVALIDATE_KV_RETIREMENT = """\
        history = getattr(self, "_speechnexus_kv_retirements", None)
        if history is not None:
            history.pop(request.request_id, None)
"""

_MRV2_KV_RETIREMENT = """\

    def _free_blocks(self, request: Request) -> None:
        original_id = getattr(request, "external_req_id", None)
        if (
            not isinstance(original_id, str)
            or not original_id.startswith("speech-rtt-")
            or not getattr(self, "_native_data_plane", False)
        ):
            super()._free_blocks(request)
            return

        count = len(self.deferred_frees)
        super()._free_blocks(request)
        if not hasattr(self, "_speechnexus_kv_retirements"):
            self._speechnexus_kv_retirements: dict[str, tuple[str, Any]] = {}
        history = self._speechnexus_kv_retirements
        history.pop(request.request_id, None)
        added = len(self.deferred_frees) - count
        if added not in (0, 1):
            return
        # Retain the exact native queue entry. Several allocations can share a fence.
        entry = self.deferred_frees[-1] if added else None
        history[request.request_id] = (original_id, entry)
        if len(history) > 4096:
            history.pop(next(iter(history)))

    def _drain_deferred_frees(self) -> None:
        history = getattr(self, "_speechnexus_kv_retirements", None)
        if not history or not self.deferred_frees:
            super()._drain_deferred_frees()
            return
        before = {id(entry) for entry in self.deferred_frees}
        super()._drain_deferred_frees()
        if len(before) > len(self.deferred_frees):
            freed = before.difference(id(entry) for entry in self.deferred_frees)
            for worker_id, (original_id, entry) in history.items():
                if entry is not None and id(entry) in freed:
                    history[worker_id] = (original_id, None)

    def _speechnexus_observe_kv_retirement(
        self, request_id: str, worker_id: str
    ) -> bool | None:
        history = getattr(self, "_speechnexus_kv_retirements", {})
        record = history.get(worker_id)
        if record is None or record[0] != request_id:
            return None
        _, entry = record
        return (
            entry is None
            and worker_id not in self.requests
            and not any(self.kv_cache_manager.get_blocks(worker_id).blocks)
        )
"""

_MRV2_WORKER_RETIREMENT = '''\

    def _speechnexus_invalidate_worker_retirement(self, worker_id: str) -> None:
        history = getattr(self, "_speechnexus_worker_requests", None)
        if history is not None:
            history.pop(worker_id, None)

    def _speechnexus_register_worker_requests(self, scheduler_output: SchedulerOutput) -> None:
        if (
            getattr(self.device, "type", None) != "cuda"
            or not getattr(self.model_config, "async_chunk", False)
            or getattr(self.model_config, "model_stage", None) not in {"qwen3_tts", "code2wav"}
            or self._omni_data_plane is None
        ):
            return
        for request in scheduler_output.scheduled_new_reqs:
            external = getattr(request, "external_req_id", None)
            worker_id = request.req_id
            if (
                not isinstance(external, str)
                or not external.startswith("speech-rtt-")
                or worker_id not in self.req_states.req_id_to_index
            ):
                continue
            if not hasattr(self, "_speechnexus_worker_requests"):
                self._speechnexus_worker_requests: dict[str, tuple[str, bool, bool]] = {}
            history = self._speechnexus_worker_requests
            history.pop(worker_id, None)
            history[worker_id] = (external, False, False)
            if len(history) > 4096:
                history.pop(next(iter(history)))

    def _speechnexus_record_worker_finish(self, scheduler_output: SchedulerOutput) -> None:
        history = getattr(self, "_speechnexus_worker_requests", None)
        if not history:
            return
        # A native ID may be retired and rescheduled in the same batch.
        rescheduled = {request.req_id for request in scheduler_output.scheduled_new_reqs}
        rescheduled.update(scheduler_output.scheduled_cached_reqs.req_ids)
        rescheduled.update(scheduler_output.num_scheduled_tokens)
        for worker_id in rescheduled:
            record = history.get(worker_id)
            if record is not None and record[1]:
                # Later work must pass admission and finish before producing a new fence.
                history.pop(worker_id)
        for worker_id in scheduler_output.finished_req_ids:
            record = history.get(worker_id)
            if record is None or worker_id in rescheduled:
                continue
            request_id, finished, _ = record
            if not finished:
                history[worker_id] = (request_id, True, False)

    def _speechnexus_worker_state_absent(self, worker_id: str) -> bool:
        step = self.execute_model_state
        decoder_state = getattr(self.model, "_decoder_state_cache", None)
        if self.model_config.model_stage == "code2wav" and not isinstance(decoder_state, dict):
            return False
        return (
            worker_id not in self.req_states.req_id_to_index
            and worker_id not in self.model_state.intermediate_buffer.req_id_to_index
            and (decoder_state is None or worker_id not in decoder_state)
            and (step is None or worker_id not in step.input_batch.req_ids)
        )

    def _speechnexus_observe_worker_retirement(
        self, request_id: str, worker_id: str, *, batch_pending: bool
    ) -> bool | None:
        """Report this worker's retirement and CUDA fence for the exact bound ID."""
        history = getattr(self, "_speechnexus_worker_requests", {})
        record = history.get(worker_id)
        if record is None:
            return None
        bound_id, finished, fenced = record
        if bound_id != request_id:
            return None
        if not finished or batch_pending or not self._speechnexus_worker_state_absent(worker_id):
            return False
        if fenced:
            return True
        try:
            # Talker-MTP, first audio and output copies use distinct streams.
            torch.cuda.synchronize(self.device)
        except Exception:
            return None
        if history.get(worker_id) != record or not self._speechnexus_worker_state_absent(worker_id):
            return False
        history[worker_id] = (bound_id, True, True)
        return True
'''

_MRV2_SHM_RETIREMENT = '''\

    def release_shm_resources(self, request_id: str) -> None:
        """Pass the orchestrator's original request ID to the sender."""
        if (
            not request_id.startswith("speech-rtt-")
            or not self._can_send
            or self._speechnexus_shm_connector() is None
        ):
            return
        with self._lock:
            if not hasattr(self, "_speechnexus_shm_releases"):
                self._speechnexus_shm_releases: dict[str, object | None] = {}
            releases = self._speechnexus_shm_releases
            if request_id not in releases:
                releases[request_id] = object()
                if len(releases) > 4096:
                    releases.pop(next(iter(releases)))
        self._save_work_available.set()

    def _speechnexus_shm_connector(self) -> Any:
        from vllm_omni.distributed.omni_connectors.connectors.shm_connector import (
            SharedMemoryConnector,
        )

        if not self._async_chunk:
            return None
        connector = self._omni_connector
        if not isinstance(connector, SharedMemoryConnector):
            return None
        return connector

    def _service_speechnexus_shm_releases(self) -> None:
        if not getattr(self, "_can_send", False):
            return
        connector = self._speechnexus_shm_connector()
        if connector is None:
            return
        now = time.monotonic()
        if now < getattr(self, "_speechnexus_shm_next_reap_at", 0.0):
            return
        self._speechnexus_shm_next_reap_at = now + 0.1

        # The output owner can wait on this save thread for delivery. A
        # contended snapshot must leave the save thread free to send.
        releases = getattr(self, "_speechnexus_shm_releases", None)
        if releases and self._native_output_lock.acquire(blocking=False):
            try:
                with self._lock:
                    live = {state.external_req_id for state in self._native_requests.values()}
                    finished = set(getattr(self, "_speechnexus_transfer_finished", {}).values())
                    ready = next((
                        (request_id, ticket) for request_id, ticket in releases.items()
                        if ticket is not None
                        and request_id in finished
                        and request_id not in live
                        and not self._pending_save_counts.get(request_id, 0)
                    ), None)
                    if ready is not None:
                        request_id, ticket = ready
                        # Rotate unresolved tickets so a blocked key cannot starve its peers.
                        releases[request_id] = releases.pop(request_id)
            finally:
                self._native_output_lock.release()
            if ready is not None:
                prefix = f"{request_id}_{self._stage_id}_"
                if connector.retire_chunk_prefix(prefix):
                    with self._lock:
                        if releases.get(request_id) is ticket:
                            releases[request_id] = None
        connector.reap_consumed()

    def _speechnexus_observe_transfer_retirement(
        self, request_id: str, worker_id: str
    ) -> bool | None:
        if self._speechnexus_shm_connector() is None or self._stop_event.is_set():
            return None
        if not self._native_output_lock.acquire(blocking=False):
            return None
        try:
            with self._lock:
                finished = getattr(self, "_speechnexus_transfer_finished", {})
                if finished.get(worker_id) != request_id or self._native_output_error is not None:
                    return None
                if (
                    worker_id in self._native_requests
                    or worker_id in self._native_outputs_in_flight
                    or self._pending_save_counts.get(request_id, 0)
                    or self._pending_save_counts.get(worker_id, 0)
                ):
                    return False
                if self._stage_id == 0 and self._can_send:
                    releases = getattr(self, "_speechnexus_shm_releases", {})
                    return request_id in releases and releases[request_id] is None
                if self._stage_id == 1 and not self._can_send:
                    return (
                        worker_id not in self._pending_load_reqs
                        and worker_id not in getattr(self, "_speechnexus_recv_cohort", {})
                        and worker_id not in self._local_stage_payload_cache
                        and worker_id not in self._local_request_metadata
                    )
                return None
        finally:
            self._native_output_lock.release()

    def _poll_pending_requests_once(self, pending_ids: list[str]) -> bool:
        if self._stage_id != 1 or self._can_send or self._speechnexus_shm_connector() is None:
            return super()._poll_pending_requests_once(pending_ids)
        with self._lock:
            cohort = {req_id: True for req_id in pending_ids if req_id in self._pending_load_reqs}
            self._speechnexus_recv_cohort = cohort
        try:
            return super()._poll_pending_requests_once(list(cohort))
        finally:
            with self._lock:
                self._speechnexus_recv_cohort = {}

    def _clear_recv_delivery_state(self, req_id: str) -> None:
        # The caller holds the connector lock. Keep the cancelled poll visible
        # until its get and any cohort readiness publication have returned.
        cohort = getattr(self, "_speechnexus_recv_cohort", {})
        if req_id in cohort:
            cohort[req_id] = False
        super()._clear_recv_delivery_state(req_id)
'''

_MRV2_TRANSFER_FINISH = """\
        for req_id in finished_req_ids:
            state = self._native_requests.pop(req_id, None)
            self.cleanup_finished_request(req_id)
            if state is None or not state.external_req_id.startswith("speech-rtt-"):
                continue
            if not hasattr(self, "_speechnexus_transfer_finished"):
                self._speechnexus_transfer_finished: dict[str, str] = {}
            finished = self._speechnexus_transfer_finished
            finished.pop(req_id, None)
            finished[req_id] = state.external_req_id
            if len(finished) > 4096:
                finished.pop(next(iter(finished)))
"""

_MRV2_TRANSFER_ADMISSION = """\
            finished = getattr(self, "_speechnexus_transfer_finished", {})
            releases = getattr(self, "_speechnexus_shm_releases", None)
            if releases is not None:
                with self._lock:
                    if external_req_id in releases:
                        if releases[external_req_id] is None:
                            releases.pop(external_req_id)
                        else:
                            # An older save-loop snapshot cannot attest this admission.
                            releases[external_req_id] = object()
            finished.pop(req_id, None)
"""

_RECEIVE_SNAPSHOT = """\
        with self._lock:
            if self._async_chunk and self._speechnexus_recv_is_closed(req_id):
                return False
            chunk_id = self._get_req_chunk[req_id]
            request = self._pending_load_reqs.get(req_id)
            external_req_id = (
                getattr(request, "external_req_id", None) if self._async_chunk else None
            )
            if external_req_id is None:
                external_req_id = self._request_ids_mapping.get(req_id, req_id)
"""

_RECEIVE_FENCE = '''\

    def _speechnexus_recv_is_closed(self, req_id: str) -> bool:
        """Read under the connector lock, including cancelled in-flight cohorts."""
        cohort = getattr(self, "_speechnexus_recv_cohort", {})
        return req_id not in self._pending_load_reqs or cohort.get(req_id) is False
'''

_FIRST_AUDIO_INIT = """\
        self._speechnexus_audio_lock = threading.Lock()
        self._speechnexus_pending_audio: dict[str, int] = {}
"""

_FIRST_AUDIO_ENQUEUE = """\
        with self._speechnexus_audio_lock:
            pending = self._speechnexus_pending_audio
            for request_id in dict.fromkeys(request_ids):
                pending[request_id] = pending.get(request_id, 0) + 1
"""

_FIRST_AUDIO_DONE = '''\
            finally:
                # Drop the publisher's pinned host buffers before recording retirement.
                del item, copied, host, host_valid, sample_rate, delivery
                with self._speechnexus_audio_lock:
                    pending_audio = self._speechnexus_pending_audio
                    for request_id in dict.fromkeys(request_ids):
                        remaining = pending_audio[request_id] - 1
                        if remaining:
                            pending_audio[request_id] = remaining
                        else:
                            pending_audio.pop(request_id)

    def _speechnexus_first_audio_idle(self, worker_id: str) -> bool | None:
        """Observe completion of this sender's queued and active copies and sends."""
        with self._speechnexus_audio_lock:
            if not self._thread.is_alive():
                return None
            return worker_id not in self._speechnexus_pending_audio
'''

_ROUTE_RETIREMENT_METHOD = "_speechnexus_observe_realtime_stage_routes"

_STAGE_ROUTE_RETIREMENT = """\

    def _speechnexus_record_stage_route(
        self, request_id: str, request: Any, replica_id: int, client: Any
    ) -> None:
        if not request_id.startswith("speech-rtt-"):
            return
        from weakref import ref

        if not hasattr(self, "_speechnexus_stage_routes"):
            self._speechnexus_stage_routes: dict[str, tuple[int, Any, bytes, str] | None] = {}
        routes = self._speechnexus_stage_routes
        worker_id = getattr(request, "request_id", None)
        core_engine = getattr(client, "core_engine", None)
        parallel = getattr(self.stage_vllm_config, "parallel_config", None)
        route = None
        if (
            self._has_chunk_transfer_adapter
            and getattr(parallel, "data_parallel_size", None) == 1
            and getattr(request, "external_req_id", None) == request_id
            and isinstance(core_engine, bytes)
            and core_engine
            and isinstance(worker_id, str)
            and worker_id
        ):
            try:
                route = (replica_id, ref(client), core_engine, worker_id)
            except TypeError:
                pass
        if request_id in routes:
            previous = routes[request_id]
            if (
                route is not None and previous is not None
                and previous[0] == replica_id and previous[1]() is client
                and previous[2:] == route[2:]
            ):
                return
            # An ambiguous submit history cannot attest a single owner.
            route = None
        routes[request_id] = route
        if len(routes) > 4096:
            routes.pop(next(iter(routes)))

    def _speechnexus_original_route(
        self, request_id: str
    ) -> tuple[int, Any, bytes, str] | None:
        route = getattr(self, "_speechnexus_stage_routes", {}).get(request_id)
        if route is None:
            return None
        replica_id, client_ref, core_engine, _ = route
        client = client_ref()
        if (
            client is None
            or not self.is_replica_available(replica_id)
            or self.clients[replica_id] is not client
            or getattr(client, "core_engine", None) != core_engine
        ):
            return None
        return route
"""

_STAGE_ROUTE_SEND = """\
client = self._llm_client(replica_id)
self._speechnexus_record_stage_route(request_id, request, replica_id, client)
await client.add_request_async(request, **submit_kwargs)
"""

_ORCHESTRATOR_ROUTE_CLOSED = """\
            if req_state is not None and request_id.startswith("speech-rtt-"):
                if not hasattr(self, "_speechnexus_closed_routes"):
                    self._speechnexus_closed_routes: dict[str, object] = {}
                closed = self._speechnexus_closed_routes
                closed[request_id] = object()
                if len(closed) > 4096:
                    closed.pop(next(iter(closed)))
"""

_ORCHESTRATOR_ROUTE_QUERY = """\
        if msg.method == "@RETIREMENT_METHOD@":
            # Native utility futures are cleared by their replies. Keep one read
            # in flight even if the frontend's correlated RPC stops waiting.
            pending = getattr(self, "_speechnexus_route_reader", None)
            if pending is not None and not pending.done():
                await self._speechnexus_reply_route_status(msg, query=False)
            else:
                self._speechnexus_route_reader = asyncio.create_task(
                    self._speechnexus_reply_route_status(msg)
                )
            return
"""

_ORCHESTRATOR_ROUTE_SHUTDOWN = """\
        pending = getattr(self, "_speechnexus_route_reader", None)
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
"""

_ORCHESTRATOR_ROUTE_RETIREMENT = """\

    async def _speechnexus_reply_route_status(
        self, msg: CollectiveRPCRequestMessage, *, query: bool = True
    ) -> None:
        result = None
        if (
            query and msg.stage_ids is None and not msg.kwargs
            and len(msg.args) == 1 and isinstance(msg.args[0], str)
        ):
            result = await self._speechnexus_observe_stage_routes(msg.args[0])
        await self.rpc_async_queue.put(
            CollectiveRPCResultMessage(
                rpc_id=msg.rpc_id, method=msg.method, stage_ids=[], results=[result]
            )
        )

    async def _speechnexus_observe_stage_routes(self, request_id: str) -> bool | None:
        if request_id in self.request_states:
            return False
        closed = getattr(self, "_speechnexus_closed_routes", {})
        cut = closed.get(request_id)
        pools = tuple(self.stage_pools)
        if cut is None or not self.async_chunk or [pool.stage_id for pool in pools] != [0, 1]:
            return None
        routes = [pool._speechnexus_original_route(request_id) for pool in pools]
        if any(route is None for route in routes):
            return None

        async def ask(pool: StagePool, route: tuple[int, Any, bytes, str]) -> bool | None:
            if pool._speechnexus_original_route(request_id) is not route:
                return None
            _, client_ref, _, worker_id = route
            call = getattr(client_ref(), "call_utility_async", None)
            if call is None:
                return None
            try:
                result = await call(
                    "omni_observe_realtime_transfer_retirement", request_id, worker_id
                )
            except Exception:
                return None
            return result if type(result) is bool else None

        results = await asyncio.gather(
            *(ask(pool, route) for pool, route in zip(pools, routes, strict=True))
        )
        if (
            closed.get(request_id) is not cut
            or request_id in self.request_states
            or tuple(self.stage_pools) != pools
            or any(
                pool._speechnexus_original_route(request_id) is not route
                for pool, route in zip(pools, routes, strict=True)
            )
            or None in results
        ):
            return None
        return all(results)
"""

_ASYNC_OMNI_HANDOFF_START = """\
            if (
                isinstance(external_request_id, str)
                and external_request_id.startswith("speech-rtt-")
            ):
                if not hasattr(self, "_speechnexus_frontend_handoffs"):
                    self._speechnexus_frontend_handoffs: dict[str, tuple[str, bool] | None] = {}
                handoffs = self._speechnexus_frontend_handoffs
                handoffs[external_request_id] = (
                    None if external_request_id in handoffs else (request_id, False)
                )
                if len(handoffs) > 4096:
                    handoffs.pop(next(iter(handoffs)))
"""

_ASYNC_OMNI_HANDOFF_END = """\
            if handoffs is not None and handoffs.get(external_request_id) == (request_id, False):
                handoffs[external_request_id] = (request_id, True)
"""

_ASYNC_OMNI_OBSERVE_RETIREMENT = '''\

    async def speechnexus_observe_realtime_retirement(self, request_id: str) -> bool | None:
        """Read original-unit retirement after the native frontend has detached."""
        handoffs = getattr(self, "_speechnexus_frontend_handoffs", {})
        bound = handoffs.get(request_id)
        if bound is None:
            return None
        internal_id, closed = bound
        if not closed or internal_id in self.request_states:
            return False
        try:
            results = await self.collective_rpc(
                "@RETIREMENT_METHOD@", timeout=1.5, args=(internal_id,)
            )
        except Exception:
            return None
        if handoffs.get(request_id) is not bound or internal_id in self.request_states:
            return None
        if len(results) != 1 or type(results[0]) is not bool:
            return None
        return results[0]
'''

_MRV2_SAVE_TICK = """\
            service_shm = getattr(self, "_service_speechnexus_shm_releases", None)
            if service_shm is not None:
                service_shm()
"""


def _verified_source(raw: bytes, path: str, pins: list[dict[str, Any]]) -> str:
    pinned = [item for item in pins if item["file"] == path]
    if pinned != [
        {
            "file": path,
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    ]:
        raise ValueError(f"{path} differs from the pinned source")
    return raw.decode("utf-8")


def patch_serving_source(raw: bytes, pin: dict[str, Any], unit_id_pattern: str) -> bytes:
    source = _verified_source(raw, _SERVING_SPEECH, pin["source_files"])
    locations = [
        stmt.lineno
        for method in ast.walk(ast.parse(source))
        if isinstance(method, ast.AsyncFunctionDef) and method.name == "create_speech"
        for stmt in method.body
        if isinstance(stmt, ast.Assign) and ast.get_source_segment(source, stmt) == _ORIGINAL_ID
    ]
    if len(locations) != 1:
        raise ValueError("vLLM-Omni speech dispatch has no unique request-ID assignment")
    (line,) = locations
    lines = source.splitlines(keepends=True)
    lines[line:line] = [_MANAGED_CORRELATION.replace("@UNIT_ID_PATTERN@", repr(unit_id_pattern))]
    patched = "".join(lines)
    compile(patched, _SERVING_SPEECH, "exec")
    return patched.encode("utf-8")


def patch_api_server_source(raw: bytes, pin: dict[str, Any], contract: dict[str, Any]) -> bytes:
    source = _verified_source(raw, _API_SERVER, pin["source_files"])
    ((path, item),) = contract["paths"].items()
    operation = item["get"]
    if (
        not path.startswith("/v1/")
        or path.count("{request_id}") != 1
        or operation["operationId"] != "observeRealtimeTtsRetirement"
    ):
        raise ValueError("Realtime TTS retirement must use the authenticated unit route")
    unit_id_pattern = contract["components"]["schemas"]["RealtimeTtsUnitId"]["pattern"]
    cache_control = operation["responses"]["200"]["headers"]["Cache-Control"]["schema"]["const"]
    attachment = (
        _ATTACH_RETIREMENT_ROUTE.replace("@UNIT_ID_PATTERN@", repr(unit_id_pattern))
        .replace("@CACHE_CONTROL@", repr(cache_control))
        .replace("@RETIREMENT_PATH@", repr(path))
    )
    methods = [node for node in ast.parse(source).body if isinstance(node, ast.AsyncFunctionDef)]
    worker = _native_method(methods, "omni_run_server_worker")
    starts = [
        stmt
        for stmt in ast.walk(worker)
        if isinstance(stmt, ast.Expr)
        and ast.get_source_segment(source, stmt) == "await STORAGE_MANAGER.start()"
    ]
    if len(starts) != 1:
        raise ValueError("vLLM-Omni API server has no unique final route assembly")
    start = starts[0]
    lines = source.splitlines(keepends=True)
    assert worker.end_lineno is not None
    lines[worker.end_lineno : worker.end_lineno] = [attachment]
    line = start.lineno - 1
    lines[line:line] = [
        " " * start.col_offset
        + "_speechnexus_attach_retirement_route(app, engine_client, api_server_count)\n"
    ]
    return _render_module(lines, _API_SERVER)


def _native_methods(source: str, class_name: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    classes = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    if len(classes) != 1:
        raise ValueError(f"vLLM-Omni has no unique {class_name} class")
    (native,) = classes
    return [
        method
        for method in native.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _native_method(
    methods: Sequence[ast.FunctionDef | ast.AsyncFunctionDef], name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    matching = [method for method in methods if method.name == name]
    if len(matching) != 1:
        raise ValueError(f"vLLM-Omni has no unique {name} method")
    return matching[0]


def _render_module(lines: list[str], path: str) -> bytes:
    patched = "".join(lines)
    compile(patched, path, "exec")
    return patched.encode("utf-8")


def patch_shm_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _SHM_CONNECTOR, pins)
    methods = _native_methods(source, "SharedMemoryConnector")
    edits = []
    replacements = (
        ("cleanup", _SHM_CLEANUP),
        ("reap_consumed", _SHM_REAP),
        ("cleanup_prefix", _SHM_PREFIX_CLEANUP),
    )
    for name, replacement in replacements:
        method = _native_method(methods, name)
        assert method.end_lineno is not None
        edits.append((method.lineno - 1, method.end_lineno, replacement))
    put = _native_method(methods, "put")
    handlers = [
        handler
        for stmt in put.body
        if isinstance(stmt, ast.Try)
        for handler in stmt.handlers
        if isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
    ]
    if len(handlers) != 1:
        raise ValueError("vLLM-Omni has no unique shared-memory put failure boundary")
    failure_line = handlers[0].body[0].lineno - 1
    edits.append((failure_line, failure_line, _SHM_PUT_FAILURE))

    lines = source.splitlines(keepends=True)
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement]
    patched = "".join(lines)
    pending = "self._pending_keys: OrderedDict[str, None]"
    if patched.count(pending) != 1:
        raise ValueError("vLLM-Omni has no unique shared-memory key registry")
    patched = patched.replace(pending, "self._pending_keys: OrderedDict[str, bool | None]")
    compile(patched, _SHM_CONNECTOR, "exec")
    return patched.encode("utf-8")


def patch_stage_core_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _STAGE_CORE, pins)
    methods = _native_methods(source, "StageEngineCoreProc")
    method = _native_method(methods, "omni_release_request_resources")
    branches = [
        stmt
        for stmt in method.body
        if isinstance(stmt, ast.If)
        and ast.get_source_segment(source, stmt.test) == "adapter is None"
    ]
    if (
        len(branches) != 1
        or len(branches[0].body) != 1
        or not isinstance(branches[0].body[0], ast.Return)
    ):
        raise ValueError("vLLM-Omni has no unique stage release fallback")
    fallback = branches[0].body[0]
    lines = source.splitlines(keepends=True)
    assert method.end_lineno is not None
    lines[method.end_lineno : method.end_lineno] = [_MRV2_STAGE_COMPUTE_OBSERVATION]
    lines[fallback.lineno - 1 : fallback.lineno] = [_MRV2_RELEASE_TARGET]
    return _render_module(lines, _STAGE_CORE)


def patch_stage_pool_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _STAGE_POOL, pins)
    methods = _native_methods(source, "StagePool")
    edits = []
    for name in ("submit_initial", "submit_update"):
        method = _native_method(methods, name)
        calls = [
            stmt
            for stmt in ast.walk(method)
            if isinstance(stmt, ast.Expr)
            and ast.get_source_segment(source, stmt)
            == "await self._llm_client(replica_id).add_request_async(request, **submit_kwargs)"
        ]
        if len(calls) != 1:
            raise ValueError(f"vLLM-Omni has no unique original stage send in {name}")
        (call,) = calls
        assert call.end_lineno is not None
        indent = " " * call.col_offset
        send = "".join(indent + line for line in _STAGE_ROUTE_SEND.splitlines(keepends=True))
        edits.append((call.lineno - 1, call.end_lineno, send))
    release = _native_method(methods, "release_bindings")
    assert release.end_lineno is not None
    edits.append((release.end_lineno, release.end_lineno, _STAGE_ROUTE_RETIREMENT))
    lines = source.splitlines(keepends=True)
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement]
    return _render_module(lines, _STAGE_POOL)


def patch_orchestrator_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _ORCHESTRATOR, pins)
    methods = _native_methods(source, "OrchestratorBase")
    cleanup = _native_method(methods, "_cleanup_request_ids")
    loops = [
        stmt
        for stmt in cleanup.body
        if isinstance(stmt, ast.For)
        and ast.get_source_segment(source, stmt.target) == "request_id"
        and ast.get_source_segment(source, stmt.iter) == "cleanup_ids"
    ]
    dispatch = _native_method(methods, "_handle_collective_rpc")
    shutdown = _native_method(methods, "_shutdown_extensions")
    if len(loops) != 1 or not ast.get_docstring(dispatch) or len(shutdown.body) != 1:
        raise ValueError("vLLM-Omni orchestration retirement anchors changed")
    cleanup_end = loops[0].end_lineno
    dispatch_start = dispatch.body[0].end_lineno
    dispatch_end = dispatch.end_lineno
    shutdown_end = shutdown.end_lineno
    assert cleanup_end is not None and dispatch_start is not None
    assert dispatch_end is not None and shutdown_end is not None
    edits = (
        (cleanup_end, _ORCHESTRATOR_ROUTE_CLOSED),
        (
            dispatch_start,
            _ORCHESTRATOR_ROUTE_QUERY.replace("@RETIREMENT_METHOD@", _ROUTE_RETIREMENT_METHOD),
        ),
        (dispatch_end, _ORCHESTRATOR_ROUTE_RETIREMENT),
        (shutdown_end, _ORCHESTRATOR_ROUTE_SHUTDOWN),
    )
    lines = source.splitlines(keepends=True)
    for line, insertion in sorted(edits, reverse=True):
        lines[line:line] = [insertion]
    return _render_module(lines, _ORCHESTRATOR)


def patch_async_omni_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _ASYNC_OMNI, pins)
    methods = _native_methods(source, "AsyncOmni")
    generate = _native_method(methods, "generate")
    assert generate.end_lineno is not None
    observe = _ASYNC_OMNI_OBSERVE_RETIREMENT.replace(
        "@RETIREMENT_METHOD@", _ROUTE_RETIREMENT_METHOD
    )
    edits = [(generate.end_lineno, observe)]
    boundaries = (
        ("input_stream_task: asyncio.Task | None = None", "        handoffs = None\n"),
        ("self.request_states[request_id] = req_state", _ASYNC_OMNI_HANDOFF_START),
        ("self._log_summary_and_cleanup(request_id)", _ASYNC_OMNI_HANDOFF_END),
    )
    statements = (ast.AnnAssign, ast.Assign, ast.Expr)
    for anchor, insertion in boundaries:
        matches = [
            stmt
            for stmt in ast.walk(generate)
            if isinstance(stmt, statements) and ast.get_source_segment(source, stmt) == anchor
        ]
        if len(matches) != 1:
            raise ValueError(f"vLLM-Omni has no unique frontend turnover anchor {anchor}")
        line = matches[0].end_lineno
        assert line is not None
        edits.append((line, insertion))
    lines = source.splitlines(keepends=True)
    for line, insertion in sorted(edits, key=lambda item: item[0], reverse=True):
        lines[line:line] = [insertion]
    return _render_module(lines, _ASYNC_OMNI)


def patch_data_plane_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _DATA_PLANE, pins)
    methods = _native_methods(source, "OmniRunnerDataPlane")
    anchor = _native_method(methods, "_cleanup_finished_entries")
    added_methods = {
        "release_shm_resources",
        "_service_speechnexus_shm_releases",
        "_speechnexus_shm_connector",
        "_speechnexus_observe_transfer_retirement",
        "_poll_pending_requests_once",
        "_clear_recv_delivery_state",
    }
    if any(method.name in added_methods for method in methods):
        raise ValueError("vLLM-Omni already defines MRv2 shared-memory retirement")
    register = _native_method(methods, "register_request")
    locked = [
        stmt
        for stmt in register.body
        if isinstance(stmt, ast.With)
        and len(stmt.items) == 1
        and ast.get_source_segment(source, stmt.items[0].context_expr) == "self._native_output_lock"
    ]
    if len(locked) != 1:
        raise ValueError("vLLM-Omni has no unique native data-plane admission boundary")
    assert anchor.end_lineno is not None
    lines = source.splitlines(keepends=True)
    lines[anchor.body[0].lineno - 1 : anchor.end_lineno] = [
        _MRV2_TRANSFER_FINISH + _MRV2_SHM_RETIREMENT
    ]
    admit = locked[0].body[0].lineno - 1
    lines[admit:admit] = [_MRV2_TRANSFER_ADMISSION]
    return _render_module(lines, _DATA_PLANE)


def patch_payload_transport_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _PAYLOAD_TRANSPORT, pins)
    methods = _native_methods(source, "_OmniConnectorPayloadTransportMixin")
    method = _native_method(methods, "_save_loop")
    loops = [
        stmt
        for stmt in method.body
        if isinstance(stmt, ast.While)
        and ast.get_source_segment(source, stmt.test) == "not self._stop_event.is_set()"
    ]
    if len(loops) != 1:
        raise ValueError("vLLM-Omni has no unique native save loop")
    poll = _native_method(methods, "_poll_single_request")
    assert poll.end_lineno is not None
    poll_source = "".join(source.splitlines(keepends=True)[poll.lineno - 1 : poll.end_lineno])
    snapshot = (
        "        chunk_id = self._get_req_chunk[req_id]\n"
        "        external_req_id = self._request_ids_mapping.get(req_id, req_id)\n"
        "        request = self._pending_load_reqs.get(req_id)\n"
    )
    recv_guard = "request is not None and req_id not in self._pending_load_reqs"
    if poll_source.count(snapshot) != 1 or poll_source.count(recv_guard) != 2:
        raise ValueError("vLLM-Omni native receive snapshot or cancellation boundary changed")
    poll_source = poll_source.replace(snapshot, _RECEIVE_SNAPSHOT)
    poll_source = poll_source.replace(recv_guard, "self._speechnexus_recv_is_closed(req_id)")
    line = loops[0].body[0].lineno - 1
    lines = source.splitlines(keepends=True)
    lines[poll.lineno - 1 : poll.end_lineno] = [poll_source + _RECEIVE_FENCE]
    lines[line:line] = [_MRV2_SAVE_TICK]
    return _render_module(lines, _PAYLOAD_TRANSPORT)


def patch_model_runner_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _MODEL_RUNNER, pins)
    methods = _native_methods(source, "OmniGPUModelRunner")
    hooks = (
        ("add_requests", "_speechnexus_register_worker_requests", ""),
        ("finish_requests", "_speechnexus_record_worker_finish", _MRV2_WORKER_RETIREMENT),
    )
    edits: list[tuple[int, str]] = []
    for name, hook, methods_source in hooks:
        method = _native_method(methods, name)
        expected = f"super().{name}(scheduler_output)"
        statements = [
            stmt
            for stmt in method.body
            if any(
                isinstance(node, ast.Expr) and ast.get_source_segment(source, node) == expected
                for node in ast.walk(stmt)
            )
        ]
        if len(statements) != 1 or statements[0] is not method.body[-1]:
            raise ValueError(f"vLLM-Omni has no final native {name} call")
        assert statements[0].end_lineno is not None
        edits.append(
            (statements[0].end_lineno, f"        self.{hook}(scheduler_output)\n{methods_source}")
        )
    lines = source.splitlines(keepends=True)
    for line, insertion in sorted(edits, reverse=True):
        lines[line:line] = [insertion]
    return _render_module(lines, _MODEL_RUNNER)


def patch_first_audio_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _FIRST_AUDIO, pins)
    methods = _native_methods(source, "FirstAudioSender")
    init = _native_method(methods, "__init__")
    submit = _native_method(methods, "submit")
    if ast.get_source_segment(source, init.body[-1]) != "self._thread.start()":
        raise ValueError("vLLM-Omni has no first-audio sender startup anchor")
    put = [
        stmt
        for stmt in submit.body
        if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.get_source_segment(source, stmt.value.func) == "self._queue.put"
    ]
    run = _native_method(methods, "_run")
    loops = [stmt for stmt in run.body if isinstance(stmt, ast.While)]
    delivery = [stmt for loop in loops for stmt in loop.body if isinstance(stmt, ast.Try)]
    if len(put) != 1 or len(delivery) != 1 or delivery[0].finalbody:
        raise ValueError("vLLM-Omni first-audio queue or delivery boundary changed")

    enqueue = put[0]
    delivery_end = delivery[0].end_lineno
    assert enqueue.end_lineno is not None and delivery_end is not None
    lines = source.splitlines(keepends=True)
    edits = [
        (init.body[-1].lineno - 1, init.body[-1].lineno - 1, _FIRST_AUDIO_INIT),
        (
            enqueue.lineno - 1,
            enqueue.end_lineno,
            _FIRST_AUDIO_ENQUEUE
            + "".join("    " + line for line in lines[enqueue.lineno - 1 : enqueue.end_lineno]),
        ),
        (delivery_end, delivery_end, _FIRST_AUDIO_DONE),
    ]
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement]
    return _render_module(lines, _FIRST_AUDIO)


def patch_scheduler_source(raw: bytes, pins: list[dict[str, Any]]) -> bytes:
    source = _verified_source(raw, _SCHEDULER_MIXIN, pins)
    methods = _native_methods(source, "OmniSchedulerMixin")
    add_request = _native_method(methods, "add_request")
    if ast.get_docstring(add_request) is None:
        raise ValueError("vLLM-Omni has no scheduler admission anchor")
    assert add_request.end_lineno is not None
    doc_end = add_request.body[0].end_lineno
    assert doc_end is not None
    lines = source.splitlines(keepends=True)
    lines[add_request.end_lineno : add_request.end_lineno] = [_MRV2_KV_RETIREMENT]
    lines[doc_end:doc_end] = [_MRV2_INVALIDATE_KV_RETIREMENT]
    return _render_module(lines, _SCHEDULER_MIXIN)


def main() -> None:
    directory = Path(__file__).parent
    pin = json.loads((directory / "runtime-pin.json").read_bytes())
    contract = json.loads((directory / "realtime_tts_engine.openapi.json").read_bytes())
    installed = distribution("vllm-omni").locate_file("")
    if not isinstance(installed, Path):
        raise ValueError("vLLM-Omni overlay requires a filesystem installation")
    vllm = distribution("vllm")
    if vllm.version != pin["vllm_version"]:
        raise ValueError("vLLM version differs from the pinned runtime")
    for entry in _VLLM_SOURCE_PINS:
        relative = entry["file"]
        _verified_source(vllm.locate_file(relative).read_bytes(), relative, _VLLM_SOURCE_PINS)
    for relative in (
        _TRANSFER_ADAPTER,
        _CONNECTOR_RUNTIME,
        _STAGE_UTILS,
        _MODEL_STATE,
        _EAGER_MTP,
        _ASYNC_OMNI_BASE,
        _ASYNC_OMNI_ENGINE,
        _OMNI_BASE,
        _OMNI_ENGINE_BASE,
        _STAGE_CORE_CLIENT,
        "vllm_omni/core/sched/omni_ar_scheduler.py",
        "vllm_omni/core/sched/omni_generation_scheduler.py",
    ):
        _verified_source((installed / relative).read_bytes(), relative, _RETIREMENT_SOURCES)
    serving = installed / _SERVING_SPEECH
    server = installed / _API_SERVER
    unit_id_pattern = contract["components"]["schemas"]["RealtimeTtsUnitId"]["pattern"]
    patches = {
        server: patch_api_server_source(server.read_bytes(), pin, contract),
        serving: patch_serving_source(serving.read_bytes(), pin, unit_id_pattern),
    }
    for relative, patch in (
        (_SHM_CONNECTOR, patch_shm_source),
        (_STAGE_CORE, patch_stage_core_source),
        (_STAGE_POOL, patch_stage_pool_source),
        (_ORCHESTRATOR, patch_orchestrator_source),
        (_ASYNC_OMNI, patch_async_omni_source),
        (_DATA_PLANE, patch_data_plane_source),
        (_PAYLOAD_TRANSPORT, patch_payload_transport_source),
        (_MODEL_RUNNER, patch_model_runner_source),
        (_FIRST_AUDIO, patch_first_audio_source),
        (_SCHEDULER_MIXIN, patch_scheduler_source),
    ):
        path = installed / relative
        patches[path] = patch(path.read_bytes(), _RETIREMENT_SOURCES)
    for path, source in patches.items():
        path.write_bytes(source)


if __name__ == "__main__":
    main()
