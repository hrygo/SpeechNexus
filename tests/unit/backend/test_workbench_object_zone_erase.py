"""The object sweep must not report a prefix clean while a late write survives it."""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from minio import Minio

from speechnexus_backend.workbench.application.saved_assets import ObjectZoneUnavailableError
from speechnexus_backend.workbench.infrastructure import minio_object_zone
from speechnexus_backend.workbench.infrastructure.minio_object_zone import (
    MAX_ERASE_PASSES,
    MinioObjectZone,
)


class FakeMinio:
    """A listing that can be repopulated between passes, like a concurrent late writer."""

    def __init__(self, *, late_after_first_listing: str | None = None, keep: bool = False) -> None:
        self.objects: list[str] = []
        self.listings = 0
        self.removed: list[str] = []
        self.late = late_after_first_listing
        self.keep = keep

    def list_objects(
        self, bucket: str, prefix: str, recursive: bool = True, include_version: bool = False
    ) -> Any:
        assert recursive and include_version
        self.listings += 1
        if self.listings > 1 and self.keep:
            # A prefix that is repopulated forever: the sweep must stay bounded.
            self.objects.append(f"{prefix}late-{self.listings}")
        elif self.listings == 2 and self.late is not None:
            self.objects.append(self.late)
        return iter([SimpleNamespace(object_name=name, version_id="v1") for name in self.objects])

    def remove_object(self, bucket: str, name: str, version_id: str | None = None) -> None:
        assert version_id == "v1"
        self.objects.remove(name)
        self.removed.append(name)


def zone_with(client: FakeMinio) -> MinioObjectZone:
    zone = MinioObjectZone(
        "http://127.0.0.1:59000", "synthetic-bucket", "access", "secret-key", prefix="saved"
    )
    # The sweep is exercised against a listing double; no network call is made.
    zone._client = cast("Minio", client)
    return zone


async def test_sweep_repeats_until_a_pass_finds_nothing_left() -> None:
    late = "saved/project-demo/late"
    client = FakeMinio(late_after_first_listing=late)
    client.objects.append("saved/project-demo/early")
    zone = zone_with(client)

    erased = await zone.erase_prefix(prefix="project-demo/")

    # One pass would have listed only the early object and left the late one behind.
    assert erased == 2
    assert client.objects == []
    assert client.listings == 3


async def test_sweep_stays_bounded_when_a_prefix_keeps_being_repopulated() -> None:
    client = FakeMinio(keep=True)
    client.objects.append("saved/project-demo/early")
    zone = zone_with(client)

    with pytest.raises(ObjectZoneUnavailableError):
        await zone.erase_prefix(prefix="project-demo/")

    assert client.listings == MAX_ERASE_PASSES + 1
    assert len(client.removed) == MAX_ERASE_PASSES
    assert client.objects == [f"saved/project-demo/late-{MAX_ERASE_PASSES + 1}"]


async def test_sweep_leaves_extra_versions_for_a_retry_at_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(minio_object_zone, "MAX_ERASED_OBJECTS", 1)
    client = FakeMinio()
    client.objects.extend(["saved/project-demo/one", "saved/project-demo/two"])
    zone = zone_with(client)

    with pytest.raises(ObjectZoneUnavailableError):
        await zone.erase_prefix(prefix="project-demo/")

    assert client.objects == ["saved/project-demo/two"]
    assert await zone.erase_prefix(prefix="project-demo/") == 1
    assert await zone.erase_prefix(prefix="project-demo/") == 0


async def test_sweep_refuses_an_entry_outside_the_confirmed_prefix() -> None:
    client = FakeMinio()
    client.objects.append("saved/project-demo-other/copy")
    zone = zone_with(client)

    with pytest.raises(ObjectZoneUnavailableError):
        await zone.erase_prefix(prefix="project-demo/")

    assert client.removed == []
