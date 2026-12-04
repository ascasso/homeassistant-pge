"""Give a fake coordinator the ``async_save_store`` method production code saves through.

Production code saves the import Store only through
``PGECoordinator.async_save_store``. A test with a ``SimpleNamespace`` or
``MagicMock`` coordinator binds that method to a fake save that keeps the
store-level signature ``(hass, entry_id, data, *, critical=True)``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any


def bind_save(
    coord: Any,
    save: Callable[..., Awaitable[Any]],
    *,
    hass: Any = None,
    entry_id: str = "entry1",
) -> Callable[..., Awaitable[Any]]:
    async def _save(*, critical: bool = True) -> Any:
        return await save(hass, entry_id, coord.import_store, critical=critical)

    coord.async_save_store = _save
    return _save
