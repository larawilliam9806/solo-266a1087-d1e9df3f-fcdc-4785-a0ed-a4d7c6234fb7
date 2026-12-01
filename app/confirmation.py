"""Plan confirmation snapshots and execution preflight checks.

A recovery plan is generated against a specific view of the tapes.  Before the
plan can run, the server must be able to prove that the request still matches
that view:

* the same ordered file selection,
* the same staging / mount limits,
* the same file metadata for the selected files,
* the same TAR version for every volume the plan actually uses.

Only the volumes used by the plan are pinned, so replacing an unrelated volume
(or generating another plan in a different browser tab) does not invalidate a
previously confirmed plan.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .catalog import Catalog
from .solver import PlanError, PlanItem, solve, validate_plan_against_items


class ConfirmationError(ValueError):
    """The submitted plan no longer matches what the server can execute."""

    def __init__(
        self,
        message: str,
        details: list[dict[str, Any]] | None = None,
        *,
        status: int = 409,
    ):
        super().__init__(message)
        self.details = details or []
        self.status = status


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def plan_digest(plan: dict[str, Any]) -> str:
    """Hash the executable part of a plan (confirmation metadata excluded)."""
    base = {key: value for key, value in plan.items() if key != "confirmation"}
    return hashlib.sha256(_canonical_json(base).encode("utf-8")).hexdigest()


def confirmation_digest(
    plan: dict[str, Any], confirmation: dict[str, Any]
) -> str:
    """Bind the plan and its confirmation snapshot together."""
    material = {
        "plan": {key: value for key, value in plan.items() if key != "confirmation"},
        "confirmation": {
            key: value
            for key, value in confirmation.items()
            if key != "plan_sha256"
        },
    }
    return hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest()


def used_volume_ids(plan: dict[str, Any]) -> set[str]:
    """Volumes the plan physically mounts or reads from."""
    volume_ids: set[str] = set()
    for step in plan.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "mount":
            volume_id = step.get("volume_id")
            if isinstance(volume_id, str):
                volume_ids.add(volume_id)
    for entry in plan.get("files") or []:
        if isinstance(entry, dict) and isinstance(entry.get("volume_id"), str):
            volume_ids.add(entry["volume_id"])
    return volume_ids


def _file_snapshot(item: Any) -> dict[str, Any]:
    return {
        "id": item.file_id,
        "name": item.name,
        "volume_id": item.volume_id,
        "size": item.size,
        "offset": item.offset,
        "sha256": item.sha256,
    }


_FILE_FIELD_LABELS = {
    "name": "名称",
    "volume_id": "所属卷",
    "size": "大小",
    "offset": "卷内偏移",
    "sha256": "校验和",
}


def build_confirmation(
    *,
    catalog: Catalog,
    selected: list[Any],
    plan: dict[str, Any],
    staging_limit: int,
    max_mounts: int,
) -> dict[str, Any]:
    """Snapshot the inputs and tape versions a plan was generated for."""
    used = used_volume_ids(plan)
    missing = sorted(used - set(catalog.volumes_by_id))
    if missing:
        raise ConfirmationError(f"方案引用了未知卷：{', '.join(missing)}")

    volumes = []
    for volume_id in sorted(used):
        volume = catalog.volumes_by_id[volume_id]
        volumes.append(
            {
                "id": volume.volume_id,
                "tar_sha256": volume.tar_sha256,
                "tar_size": volume.tar_size,
            }
        )

    snapshot = {
        "order": [item.file_id for item in selected],
        "staging_limit": staging_limit,
        "max_mounts": max_mounts,
        "files": [_file_snapshot(item) for item in selected],
        "volumes": volumes,
    }
    # Bind the snapshot itself and the executable plan together, so a client
    # cannot edit either half without the server noticing.
    snapshot["plan_sha256"] = confirmation_digest(plan, snapshot)
    return snapshot


def _reject(
    message: str,
    details: list[dict[str, Any]] | None = None,
    *,
    status: int = 409,
) -> None:
    raise ConfirmationError(message, details, status=status)


def validate_confirmed_execution(
    *,
    catalog: Catalog,
    order: list[str],
    plan: dict[str, Any],
    staging_limit: int,
    max_mounts: int,
    confirmation: dict[str, Any] | None,
) -> None:
    """Raise :class:`ConfirmationError` unless the plan may be executed now.

    This runs before anything is mounted.  Any mismatch means the user needs to
    generate a fresh plan instead of silently executing a different selection,
    order, limits or tape version.
    """
    if not isinstance(confirmation, dict):
        _reject("缺少方案确认信息，请重新生成恢复方案。", status=422)

    confirmed_order = confirmation.get("order")
    if not isinstance(confirmed_order, list) or [
        str(item) for item in confirmed_order
    ] != list(order):
        _reject(
            "所选文件或交付顺序与生成方案时不一致，请重新生成恢复方案。",
            [{"field": "order"}],
            status=422,
        )
    confirmed_staging = confirmation.get("staging_limit")
    confirmed_mounts = confirmation.get("max_mounts")
    try:
        confirmed_staging = int(confirmed_staging)
        confirmed_mounts = int(confirmed_mounts)
    except (TypeError, ValueError):
        _reject("方案确认记录中的上限无效，请重新生成恢复方案。")
    if confirmed_staging != staging_limit:
        _reject(
            "暂存字节上限与生成方案时不一致，请重新生成恢复方案。",
            [
                {
                    "field": "staging_limit",
                    "planned": confirmed_staging,
                    "requested": staging_limit,
                }
            ],
        )
    if confirmed_mounts != max_mounts:
        _reject(
            "挂载次数上限与生成方案时不一致，请重新生成恢复方案。",
            [
                {
                    "field": "max_mounts",
                    "planned": confirmed_mounts,
                    "requested": max_mounts,
                }
            ],
        )

    confirmed_files = confirmation.get("files")
    if not isinstance(confirmed_files, list) or len(confirmed_files) != len(order):
        _reject("方案确认记录中的文件列表无效，请重新生成恢复方案。")

    items: list[PlanItem] = []
    for index, file_id in enumerate(order):
        current = catalog.files_by_id.get(file_id)
        if current is None:
            _reject(f"文件 {file_id} 已不在当前卷清单中，请重新生成恢复方案。")
        snapshot = confirmed_files[index]
        if not isinstance(snapshot, dict) or str(snapshot.get("id")) != file_id:
            _reject(
                "方案确认记录中的文件与请求顺序不一致，请重新生成恢复方案。",
                [{"field": "files", "index": index}],
            )
        expected = {
            "name": current.name,
            "volume_id": current.volume_id,
            "size": current.size,
            "offset": current.offset,
            "sha256": current.sha256,
        }
        for field, actual in expected.items():
            claimed = snapshot.get(field)
            if field in ("size", "offset"):
                try:
                    claimed = int(claimed)
                except (TypeError, ValueError):
                    claimed = None
            if claimed != actual:
                label = _FILE_FIELD_LABELS.get(field, field)
                _reject(
                    f"文件 {file_id} 的{label}已发生变化，请重新生成恢复方案。",
                    [
                        {
                            "field": field,
                            "file_id": file_id,
                            "planned": snapshot.get(field),
                            "current": actual,
                        }
                    ],
                )

        items.append(
            PlanItem(
                index=index,
                file_id=current.file_id,
                name=current.name,
                volume_id=current.volume_id,
                volume_label=current.volume_label,
                offset=current.offset,
                size=current.size,
                sha256=current.sha256,
            )
        )

    plan_files = plan.get("files")
    if not isinstance(plan_files, list) or len(plan_files) != len(items):
        _reject("恢复方案与所选文件数量不一致，请重新生成恢复方案。")
    for index, item in enumerate(items):
        entry = plan_files[index]
        if not isinstance(entry, dict) or str(entry.get("id")) != item.file_id:
            _reject(
                "恢复方案的文件顺序与所选文件不一致，请重新生成恢复方案。",
                [{"field": "plan.files", "index": index}],
            )

    used_volumes = used_volume_ids(plan)
    confirmed_volumes = confirmation.get("volumes")
    if not isinstance(confirmed_volumes, list):
        _reject("方案确认记录中的卷版本无效，请重新生成恢复方案。")
    volume_snapshots: dict[str, dict[str, Any]] = {}
    for entry in confirmed_volumes:
        if not isinstance(entry, dict):
            _reject("方案确认记录中的卷版本无效，请重新生成恢复方案。")
        volume_id = str(entry.get("id"))
        if volume_id in volume_snapshots:
            _reject("方案确认记录中存在重复的卷版本，请重新生成恢复方案。")
        volume_snapshots[volume_id] = entry
    missing = sorted(used_volumes - set(volume_snapshots))
    if missing:
        _reject(
            "恢复方案引用了未确认版本的卷，请重新生成恢复方案。",
            [{"field": "volumes", "missing": missing}],
        )
    for volume_id in sorted(used_volumes):
        current = catalog.volumes_by_id.get(volume_id)
        if current is None:
            _reject(f"卷 {volume_id} 已不在当前卷清单中，请重新生成恢复方案。")
        snapshot = volume_snapshots[volume_id]
        if str(snapshot.get("tar_sha256")) != current.tar_sha256:
            _reject(
                f"卷 {volume_id} 的版本已变化，请重新生成恢复方案。",
                [
                    {
                        "field": "volumes",
                        "volume_id": volume_id,
                        "planned_sha256": snapshot.get("tar_sha256"),
                        "current_sha256": current.tar_sha256,
                    }
                ],
            )

    if str(confirmation.get("plan_sha256")) != confirmation_digest(
        plan, confirmation
    ):
        _reject(
            "恢复方案内容与生成时确认的记录不一致，请重新生成恢复方案。",
            [{"field": "plan"}],
        )

    try:
        validate_plan_against_items(plan, items, staging_limit)
    except (PlanError, IndexError, KeyError, TypeError, ValueError) as exc:
        _reject(
            f"恢复方案无法在当前磁带状态下执行：{exc}",
            [{"field": "plan"}],
        )

    steps = plan.get("steps") or []
    actual_mounts = sum(1 for step in steps if step.get("type") == "mount")
    actual_peak = max(
        (int(step.get("staging_after", 0)) for step in steps), default=0
    )
    if plan.get("mounts") != actual_mounts:
        _reject("恢复方案的挂载次数记录不一致，请重新生成恢复方案。")
    if plan.get("peak_staging") != actual_peak:
        _reject("恢复方案的峰值暂存记录不一致，请重新生成恢复方案。")
    if actual_mounts > max_mounts:
        _reject(
            f"恢复方案需要 {actual_mounts} 次挂载，超过上限 {max_mounts} 次，"
            "请重新生成恢复方案。"
        )
    if actual_peak > staging_limit:
        _reject(
            f"恢复方案峰值暂存 {actual_peak} 字节，超过上限 {staging_limit} 字节，"
            "请重新生成恢复方案。"
        )

    # The submitted steps must be exactly the plan this server recomputes for
    # this selection / order / staging limit.  Solving is deterministic, so any
    # difference means the page holds a plan computed for other inputs.
    try:
        replayed = solve(items, staging_limit)
    except PlanError as exc:
        _reject(f"无法按当前上限重新计算方案：{exc}", status=422)
    if not replayed.get("feasible"):
        _reject(
            "按当前暂存上限已不存在可行方案，请重新生成恢复方案。",
            [{"field": "staging_limit"}],
            status=422,
        )
    expected_plan = replayed["plan"]
    submitted = {key: value for key, value in plan.items() if key != "confirmation"}
    if submitted != expected_plan:
        _reject(
            "恢复方案与按当前选择、顺序和上限重新计算的结果不一致，"
            "请重新生成恢复方案。",
            [{"field": "plan", "field_name": "steps"}],
        )
