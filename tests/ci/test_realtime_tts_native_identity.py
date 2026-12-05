"""Exercise the realtime overlay without installing vLLM-Omni."""

from __future__ import annotations

import hashlib
import json
import runpy
import unittest
from collections import OrderedDict, deque
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_OVERLAY = _ROOT / "deploy/engines/file-tts-customvoice/apply-realtime-correlation.py"
_CONTRACT = _ROOT / "packages/contracts/src/speechnexus_contracts/realtime_tts_engine.openapi.json"
_UNIT_ID_PATTERN = json.loads(_CONTRACT.read_bytes())["components"]["schemas"]["RealtimeTtsUnitId"][
    "pattern"
]
_SOURCE_PATH = "vllm_omni/entrypoints/openai/serving_speech.py"
_SHM_PATH = "vllm_omni/distributed/omni_connectors/connectors/shm_connector.py"
_CORE_PATH = "vllm_omni/engine/stage_engine_core_proc.py"
_POOL_PATH = "vllm_omni/engine/stage_pool.py"
_PLANE_PATH = "vllm_omni/worker_v2/omni_data_plane.py"
_RUNNER_PATH = "vllm_omni/worker_v2/omni_model_runner.py"
_SCHEDULER_PATH = "vllm_omni/core/sched/omni_scheduler_mixin.py"
_SOURCE = b"""\
def random_uuid():
    return 'synthetic-random'

class SpeechServing:
    async def create_speech(self, request, raw_request=None):
        request_id = f"speech-{random_uuid()}"
        return request_id
"""
_SHM_SOURCE = b"""\
class SharedMemoryConnector:
    def __init__(self):
        self._pending_keys: OrderedDict[str, None] = OrderedDict()
        self._pending_keys_lock = Lock()

    def put(self, from_stage, to_stage, put_key, data):
        try:
            return self._put(put_key, data)
        except Exception:
            return False, 0, None

    def cleanup(self, request_id):
        self._pending_keys.pop(request_id, None)
        return False

    def reap_consumed(self, *, max_keys=64):
        pass

    def cleanup_prefix(self, key_prefix):
        return 0
"""
_CORE_SOURCE = b"""\
class StageEngineCoreProc:
    def omni_release_request_resources(self, request_ids):
        adapter = self.scheduler.chunk_transfer_adapter
        if adapter is None:
            return
        for request_id in request_ids:
            adapter.release_shm_resources(request_id)
"""
_POOL_SOURCE = b"""\
from __future__ import annotations

class StagePool:
    def _llm_client(self, replica_id):
        return self.clients[replica_id]

    def is_replica_available(self, replica_id):
        return 0 <= replica_id < len(self.clients)

    async def submit_initial(self, request_id, request, replica_id, submit_kwargs):
        await self._llm_client(replica_id).add_request_async(request, **submit_kwargs)

    async def submit_update(self, request_id, request, replica_id, submit_kwargs):
        await self._llm_client(replica_id).add_request_async(request, **submit_kwargs)

    def release_bindings(self, request_ids):
        self.request_bindings.clear()
"""
_PLANE_SOURCE = b"""\
class OmniRunnerDataPlane:
    def register_request(self, request_data):
        req_id = request_data.req_id
        external_req_id = request_data.external_req_id
        with self._native_output_lock:
            self._native_requests[req_id] = request_data

    def _cleanup_finished_entries(self, finished_req_ids):
        for req_id in finished_req_ids:
            self._native_requests.pop(req_id)
            self.cleanup_finished_request(req_id)

    def cleanup_finished_request(self, req_id):
        pass
"""
_RUNNER_SOURCE = b"""\
from __future__ import annotations

class OmniGPUModelRunner(BaseRunner):
    def add_requests(self, scheduler_output):
        super().add_requests(scheduler_output)

    def finish_requests(self, scheduler_output):
        super().finish_requests(scheduler_output)
"""
_SCHEDULER_SOURCE = b'''\
from __future__ import annotations

class OmniSchedulerMixin:
    def add_request(self, request):
        """Preserve native request handling."""
        super().add_request(request)
'''
_UNIT = "rtt-" + "a" * 64


def _pin(source: bytes, path: str = _SOURCE_PATH) -> dict[str, Any]:
    return {
        "source_files": [
            {
                "file": path,
                "digest": "sha256:" + hashlib.sha256(source).hexdigest(),
                "size_bytes": len(source),
            }
        ]
    }


class NativeIdentityOverlayTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_one_original_pcm_sse_unit_id_reaches_native_dispatch(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_serving_source"]
        namespace: dict[str, Any] = {}
        exec(
            compile(patch(_SOURCE, _pin(_SOURCE), _UNIT_ID_PATTERN), _SOURCE_PATH, "exec"),
            namespace,
        )
        serving = namespace["SpeechServing"]()
        for response_format, sse, headers, expected in (
            ("pcm", True, [_UNIT], f"speech-{_UNIT}"),
            ("pcm", True, [], "speech-synthetic-random"),
            ("pcm", True, [_UNIT, _UNIT], "speech-synthetic-random"),
            ("pcm", True, [_UNIT.upper()], "speech-synthetic-random"),
            ("pcm", True, [_UNIT + "\n"], "speech-synthetic-random"),
            ("pcm", False, [_UNIT], "speech-synthetic-random"),
            ("wav", True, [_UNIT], "speech-synthetic-random"),
        ):
            with self.subTest(response_format=response_format, sse=sse, headers=headers):
                request = SimpleNamespace(
                    response_format=response_format, is_sse_stream=lambda sse=sse: sse
                )
                raw = SimpleNamespace(
                    headers=SimpleNamespace(getlist=lambda _, headers=headers: headers)
                )
                self.assertEqual(await serving.create_speech(request, raw), expected)

    def test_wrong_source_and_wrong_dispatch_anchor_stop_the_build(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_serving_source"]
        with self.assertRaisesRegex(ValueError, "differs from the pinned source"):
            patch(_SOURCE + b"\n", _pin(_SOURCE), _UNIT_ID_PATTERN)
        changed_method = _SOURCE.replace(b"create_speech", b"create_speech_batch")
        with self.assertRaisesRegex(ValueError, "no unique request-ID assignment"):
            patch(changed_method, _pin(changed_method), _UNIT_ID_PATTERN)

    async def test_stage_send_survives_logical_cleanup_but_rejects_changed_owner(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_stage_pool_source"]
        source = patch(_POOL_SOURCE, _pin(_POOL_SOURCE, _POOL_PATH)["source_files"])
        scope: dict[str, Any] = {}
        exec(compile(source, _POOL_PATH, "exec"), scope)

        sent: list[str] = []

        class Client:
            core_engine = b"original"

            async def add_request_async(self, request: SimpleNamespace) -> None:
                sent.append(request.request_id)

        pool = scope["StagePool"]()
        client = Client()
        pool.clients = [client]
        pool.stage_vllm_config = SimpleNamespace(
            parallel_config=SimpleNamespace(data_parallel_size=1)
        )
        pool._has_chunk_transfer_adapter = True
        original = f"speech-{_UNIT}-12345678"
        worker = SimpleNamespace(request_id="worker", external_req_id=original)
        pool.request_bindings = {original: 0}
        await pool.submit_initial(original, worker, 0, {})
        pool.release_bindings([original])
        route = pool._speechnexus_original_route(original)
        self.assertFalse(pool.request_bindings)
        self.assertEqual(sent, ["worker"])
        self.assertIsNotNone(route)
        self.assertIs(route[1](), client)

        pool.clients[0] = Client()
        self.assertIsNone(pool._speechnexus_original_route(original))
        pool.clients[0] = client
        client.core_engine = b"changed"
        self.assertIsNone(pool._speechnexus_original_route(original))
        client.core_engine = b"original"
        await pool.submit_update(original, worker, 0, {})
        self.assertIs(pool._speechnexus_original_route(original), route)
        worker.request_id = "different-worker"
        await pool.submit_update(original, worker, 0, {})
        self.assertIsNone(pool._speechnexus_original_route(original))


class NativeShmRetirementOverlayTest(unittest.TestCase):
    def test_reaper_retries_only_retired_keys_until_both_names_are_gone(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_shm_source"]
        retired = f"speech-{_UNIT}_0_0"
        live = f"speech-{_UNIT}_0_1"
        segment_names = {retired, live}
        lockfile = f"/dev/shm/shm_{retired}_lockfile.lock"
        lockfiles = {lockfile}
        blocked = {lockfile, retired}

        def unlink(name: str, names: set[str]) -> None:
            if name in blocked:
                raise PermissionError(name)
            if name not in names:
                raise FileNotFoundError(name)
            names.remove(name)

        def open_segment(name: str) -> SimpleNamespace:
            if name not in segment_names:
                raise FileNotFoundError(name)
            return SimpleNamespace(close=lambda: None, unlink=lambda: unlink(name, segment_names))

        def lstat(path: str) -> None:
            if path not in lockfiles and Path(path).name not in segment_names:
                raise FileNotFoundError(path)

        namespace: dict[str, Any] = {
            "OrderedDict": OrderedDict,
            "Lock": Lock,
            "shm_pkg": SimpleNamespace(SharedMemory=open_segment),
            "os": SimpleNamespace(lstat=lstat, unlink=lambda path: unlink(path, lockfiles)),
            "logger": SimpleNamespace(debug=lambda *args: None),
        }
        source = patch(_SHM_SOURCE, _pin(_SHM_SOURCE, _SHM_PATH)["source_files"])
        exec(compile(source, _SHM_PATH, "exec"), namespace)
        connector = namespace["SharedMemoryConnector"]()
        connector._pending_keys.update(dict.fromkeys((live, retired)))

        self.assertFalse(connector.cleanup(retired))
        connector.reap_consumed()
        self.assertEqual(segment_names, {retired, live})
        self.assertEqual(lockfiles, {lockfile})

        blocked.remove(retired)
        connector.reap_consumed()
        self.assertEqual(segment_names, {live})
        self.assertEqual(lockfiles, {lockfile})

        blocked.clear()
        connector.reap_consumed()
        self.assertEqual(segment_names, {live})
        self.assertEqual(lockfiles, set())
        self.assertEqual(list(connector._pending_keys), [live])

        failed = f"speech-{_UNIT}_1_0"
        failed_lock = f"/dev/shm/shm_{failed}_lockfile.lock"

        def fail_after_creating_names(key: str, payload: bytes) -> None:
            segment_names.add(key)
            lockfiles.add(failed_lock)
            blocked.add(failed_lock)
            raise OSError("controlled partial put")

        connector._put = fail_after_creating_names
        self.assertEqual(connector.put("1", "2", failed, b"synthetic"), (False, 0, None))
        self.assertFalse(connector.retire_chunk_prefix(f"speech-{_UNIT}_1_"))
        self.assertEqual(segment_names, {live})
        self.assertIn(failed_lock, lockfiles)
        blocked.clear()
        self.assertTrue(connector.retire_chunk_prefix(f"speech-{_UNIT}_1_"))
        self.assertEqual(lockfiles, set())

    def test_wrong_connector_source_and_missing_reaper_stop_the_build(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_shm_source"]
        with self.assertRaisesRegex(ValueError, "differs from the pinned source"):
            patch(_SHM_SOURCE + b"\n", _pin(_SHM_SOURCE, _SHM_PATH)["source_files"])
        changed_method = _SHM_SOURCE.replace(b"reap_consumed", b"reap")
        with self.assertRaisesRegex(ValueError, "no unique reap_consumed method"):
            patch(changed_method, _pin(changed_method, _SHM_PATH)["source_files"])

    def test_stage_release_routes_the_original_id_to_the_local_owner(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_stage_core_source"]

        class UniProcExecutor(SimpleNamespace):
            pass

        scope: dict[str, Any] = {"Any": Any, "UniProcExecutor": UniProcExecutor}
        source = patch(_CORE_SOURCE, _pin(_CORE_SOURCE, _CORE_PATH)["source_files"])
        exec(compile(source, _CORE_PATH, "exec"), scope)
        core = scope["StageEngineCoreProc"]()
        original_id = f"speech-{_UNIT}"
        legacy_releases: list[str] = []
        native_releases: list[str] = []
        legacy = SimpleNamespace(release_shm_resources=legacy_releases.append)
        plane = SimpleNamespace(release_shm_resources=native_releases.append)
        parallel = SimpleNamespace(tensor_parallel_size=1, pipeline_parallel_size=1)
        core.model_executor = UniProcExecutor(
            vllm_config=SimpleNamespace(parallel_config=parallel),
            driver_worker=SimpleNamespace(
                worker=SimpleNamespace(model_runner=SimpleNamespace(_omni_data_plane=plane))
            ),
        )
        core.scheduler = SimpleNamespace(chunk_transfer_adapter=legacy, _native_data_plane=False)
        core.omni_release_request_resources([original_id])
        self.assertEqual(legacy_releases, [original_id])
        self.assertEqual(native_releases, [])

        core.scheduler.chunk_transfer_adapter = None
        core.scheduler._native_data_plane = True
        core.omni_release_request_resources([original_id])
        self.assertEqual(native_releases, [original_id])

        parallel.tensor_parallel_size = 2
        core.omni_release_request_resources([original_id])
        self.assertEqual(native_releases, [original_id])

        parallel.tensor_parallel_size = 1
        worker = core.model_executor.driver_worker.worker.model_runner
        pending_audio = {"exact-worker"}
        worker.model_state = SimpleNamespace(
            _eager_state=SimpleNamespace(
                first_audio_sender=SimpleNamespace(
                    _speechnexus_first_audio_idle=lambda worker_id: worker_id not in pending_audio
                )
            )
        )
        plane._speechnexus_observe_transfer_retirement = lambda *_: True
        core.omni_observe_realtime_compute_retirement = lambda *_: True
        observe = core.omni_observe_realtime_transfer_retirement
        self.assertIs(observe(original_id, "exact-worker"), False)
        pending_audio.remove("exact-worker")
        pending_audio.add("other-worker")
        self.assertIs(observe(original_id, "exact-worker"), True)
        core.omni_observe_realtime_compute_retirement = lambda *_: False
        self.assertIs(observe(original_id, "exact-worker"), False)

    def test_native_sender_waits_for_owning_request_and_pending_delivery(self) -> None:
        patch = runpy.run_path(str(_OVERLAY))["patch_data_plane_source"]
        now = 10
        scope: dict[str, Any] = {
            "Any": Any,
            "time": SimpleNamespace(monotonic=lambda: now),
        }
        source = patch(_PLANE_SOURCE, _pin(_PLANE_SOURCE, _PLANE_PATH)["source_files"])
        exec(compile(source, _PLANE_PATH, "exec"), scope)
        plane = scope["OmniRunnerDataPlane"]()
        cleared_prefixes: list[str] = []
        can_retire = False

        def retire_prefix(prefix: str) -> bool:
            cleared_prefixes.append(prefix)
            return can_retire

        connector = SimpleNamespace(
            retire_chunk_prefix=retire_prefix,
            reap_consumed=lambda: None,
        )
        original_id = f"speech-{_UNIT}"
        internal_id = "worker-request"
        plane._speechnexus_shm_connector = lambda: connector
        plane._native_output_lock = Lock()
        plane._native_output_error = None
        plane._native_outputs_in_flight = {}
        plane._lock = Lock()
        plane._stop_event = SimpleNamespace(is_set=lambda: False)
        plane._save_work_available = SimpleNamespace(set=lambda: None)
        plane._native_requests = {}
        plane._pending_save_counts = {original_id: 1}
        plane._can_send = True
        plane._stage_id = 0
        request = SimpleNamespace(req_id=internal_id, external_req_id=original_id)
        plane.register_request(request)
        observe = plane._speechnexus_observe_transfer_retirement
        plane.release_shm_resources(original_id)
        plane.release_shm_resources("regular-speech-request")

        with plane._native_output_lock:
            plane._service_speechnexus_shm_releases()
        self.assertEqual(cleared_prefixes, [])
        now += 1
        plane._service_speechnexus_shm_releases()
        self.assertEqual(cleared_prefixes, [])

        plane._cleanup_finished_entries([internal_id])
        now += 1
        plane._service_speechnexus_shm_releases()
        self.assertEqual(cleared_prefixes, [])

        plane._pending_save_counts.clear()
        now += 1
        plane._service_speechnexus_shm_releases()
        self.assertEqual(cleared_prefixes, [f"{original_id}_0_"])
        self.assertIs(observe(original_id, internal_id), False)
        can_retire = True
        now += 1
        plane._service_speechnexus_shm_releases()
        self.assertIs(observe(original_id, internal_id), True)
        self.assertIsNone(observe(original_id, "unknown-worker"))
        plane.register_request(request)
        plane._cleanup_finished_entries([internal_id])
        self.assertIs(observe(original_id, internal_id), False)

    def test_worker_retirement_requires_native_finish_and_a_cuda_fence(self) -> None:
        overlay = runpy.run_path(str(_OVERLAY))
        worker_id = "request-in-native-scheduler"
        request_id = f"speech-{_UNIT}"
        active_slots: dict[str, int] = {}
        syncs: list[SimpleNamespace] = []

        class BaseRunner:
            def add_requests(self, scheduled: SimpleNamespace) -> None:
                for request in scheduled.scheduled_new_reqs:
                    active_slots[request.req_id] = 0

            def finish_requests(self, scheduled: SimpleNamespace) -> None:
                for finished in scheduled.finished_req_ids:
                    active_slots.pop(finished, None)

        def batch(
            *,
            new: tuple[SimpleNamespace, ...] = (),
            finished: tuple[str, ...] = (),
            cached: tuple[str, ...] = (),
        ) -> SimpleNamespace:
            return SimpleNamespace(
                scheduled_new_reqs=new,
                finished_req_ids=set(finished),
                scheduled_cached_reqs=SimpleNamespace(req_ids=cached),
                num_scheduled_tokens={},
            )

        class UniProcExecutor(SimpleNamespace):
            pass

        scope: dict[str, Any] = {
            "Any": Any,
            "BaseRunner": BaseRunner,
            "UniProcExecutor": UniProcExecutor,
            "torch": SimpleNamespace(cuda=SimpleNamespace(synchronize=syncs.append)),
        }
        for name, raw, path in (
            ("patch_stage_core_source", _CORE_SOURCE, _CORE_PATH),
            ("patch_model_runner_source", _RUNNER_SOURCE, _RUNNER_PATH),
        ):
            source = overlay[name](raw, _pin(raw, path)["source_files"])
            exec(compile(source, path, "exec"), scope)
        runner = scope["OmniGPUModelRunner"]()
        runner.device = SimpleNamespace(type="cuda")
        runner.model_config = SimpleNamespace(model_stage="code2wav", async_chunk=True)
        runner._omni_data_plane = object()
        runner.req_states = SimpleNamespace(req_id_to_index=active_slots)
        runner.model_state = SimpleNamespace(
            intermediate_buffer=SimpleNamespace(req_id_to_index={})
        )
        runner.model = SimpleNamespace(_decoder_state_cache={})
        runner.execute_model_state = None

        core = scope["StageEngineCoreProc"]()
        core.scheduler = SimpleNamespace(_native_data_plane=True)
        core.model_executor = UniProcExecutor(
            vllm_config=SimpleNamespace(
                parallel_config=SimpleNamespace(tensor_parallel_size=1, pipeline_parallel_size=1)
            ),
            driver_worker=SimpleNamespace(worker=SimpleNamespace(model_runner=runner)),
        )
        core.batch_queue = []
        observe = core.omni_observe_realtime_worker_retirement

        self.assertIsNone(observe(request_id, worker_id))
        runner.add_requests(
            batch(new=(SimpleNamespace(req_id=worker_id, external_req_id=request_id),))
        )
        # Code2Wav can free the temporary MRv2 slot after a nonterminal chunk.
        active_slots.clear()
        self.assertIs(observe(request_id, worker_id), False)

        runner.finish_requests(batch(finished=(worker_id,)))
        core.batch_queue = [(None, batch(finished=(worker_id,)), None)]
        self.assertIs(observe(request_id, worker_id), False)
        self.assertEqual(syncs, [])
        core.batch_queue = []
        self.assertIsNone(observe("speech-rtt-" + "b" * 64, worker_id))

        def failed_sync(device: SimpleNamespace) -> None:
            syncs.append(device)
            raise RuntimeError("controlled CUDA failure")

        scope["torch"].cuda.synchronize = failed_sync
        self.assertIsNone(observe(request_id, worker_id))

        def sync_with_late_slot(device: SimpleNamespace) -> None:
            syncs.append(device)
            active_slots[worker_id] = 0

        scope["torch"].cuda.synchronize = sync_with_late_slot
        self.assertIs(observe(request_id, worker_id), False)
        active_slots.clear()
        scope["torch"].cuda.synchronize = syncs.append
        self.assertIs(observe(request_id, worker_id), True)
        self.assertIs(observe(request_id, worker_id), True)
        self.assertEqual(syncs, [runner.device, runner.device, runner.device])

        runner.finish_requests(batch(cached=(worker_id,)))
        self.assertIsNone(observe(request_id, worker_id))


class NativeComputeRetirementOverlayTest(unittest.TestCase):
    def test_exact_kv_return_is_required_even_after_worker_retirement(self) -> None:
        request_id = f"speech-{_UNIT}"

        class NativeScheduler:
            def __init__(self) -> None:
                self.requests: dict[str, SimpleNamespace] = {}
                self.deferred_frees: deque[tuple[int, str]] = deque()
                self.kv_cache_manager = SimpleNamespace(
                    get_blocks=lambda _: SimpleNamespace(blocks=([],))
                )

            def add_request(self, request: SimpleNamespace) -> None:
                self.requests[request.request_id] = request

            def _free_blocks(self, request: SimpleNamespace) -> None:
                if request.defer:
                    self.deferred_frees.append((3, request.request_id))
                del self.requests[request.request_id]

            def _drain_deferred_frees(self) -> None:
                _, worker_id = self.deferred_frees.popleft()
                if worker_id == "pool-failure":
                    raise OSError("controlled block pool failure")

        class BaseCore:
            scheduler: NativeScheduler

            def add_request(self, request: SimpleNamespace, request_wave: int) -> None:
                self.scheduler.add_request(request)

        overlay = runpy.run_path(str(_OVERLAY))
        scope: dict[str, Any] = {"Any": Any, "BaseCore": BaseCore}
        for name, raw, path in (
            ("patch_scheduler_source", _SCHEDULER_SOURCE, _SCHEDULER_PATH),
            (
                "patch_stage_core_source",
                _CORE_SOURCE.replace(b"Proc:", b"Proc(BaseCore):"),
                _CORE_PATH,
            ),
        ):
            source = overlay[name](raw, _pin(raw, path)["source_files"])
            exec(compile(source, path, "exec"), scope)

        core = scope["StageEngineCoreProc"]()
        scheduler: NativeScheduler = type(
            "Scheduler",
            (scope["OmniSchedulerMixin"], NativeScheduler),
            {"_native_data_plane": True},
        )()
        core.scheduler = scheduler
        finished: set[str] = set()
        core._speechnexus_local_mrv2_runner = lambda: SimpleNamespace(
            _speechnexus_invalidate_worker_retirement=finished.discard
        )
        core.omni_observe_realtime_worker_retirement = lambda original, worker_id: (
            True if worker_id in finished else None
        )
        observe = core.omni_observe_realtime_compute_retirement
        for worker_id in ("pool-failure", "released"):
            req = SimpleNamespace(request_id=worker_id, external_req_id=request_id, defer=True)
            core.add_request(req)
            finished.add(worker_id)
            scheduler._free_blocks(req)
            self.assertNotIn(worker_id, scheduler.requests)
            self.assertIs(observe(request_id, worker_id), False)
        self.assertIsNone(observe("a-different-original", "released"))

        with self.assertRaisesRegex(OSError, "controlled block pool failure"):
            scheduler._drain_deferred_frees()
        scheduler._drain_deferred_frees()
        self.assertIs(observe(request_id, "pool-failure"), False)
        self.assertIs(observe(request_id, "released"), True)

        req.defer = False
        core.add_request(req)
        scheduler._free_blocks(req)
        self.assertIsNone(observe(request_id, "released"))
