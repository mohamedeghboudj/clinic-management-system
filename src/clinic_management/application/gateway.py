"""Apply current record visibility to receipt reads and metadata subscriptions."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from time import sleep
from uuid import UUID

from clinic_management.application.contracts.health import ComponentHealth
from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.domain.access.principal import Principal

type Visible = Callable[[Principal, str, UUID], bool]


@dataclass(frozen=True)
class ConnectedGateway:
    """Bind M1 storage to current operation, resource and field authorization."""

    ready: Callable[[], ComponentHealth]
    lookup: Callable[[Principal, UUID], CommandReceipt | None]
    visible: Visible
    watermark: Callable[[UUID], int]
    read_batch: Callable[[UUID, int], list[tuple[int, ChangeHint]]]

    def command_status(self, principal: Principal, key: UUID) -> CommandReceipt | None:
        """Hide missing and currently inaccessible command results equally."""
        receipt = self.lookup(principal, key)
        if receipt and self.visible(principal, receipt.operation, receipt.resource_id):
            return receipt
        return None

    def poll(self, principal: Principal, after: int) -> tuple[int, list[ChangeHint]]:
        """Advance the cursor past all rows while returning only authorized hints."""
        items = self.read_batch(principal.clinic_id, after)
        hints = [
            hint for _, hint in items if self.visible(principal, hint.event_type, hint.entity_id)
        ]
        return (items[-1][0] if items else after), hints

    def changes(self, principal: Principal) -> Iterator[ChangeHint]:
        """Yield authorized changes for synchronous consumers until the iterator closes."""
        cursor = self.watermark(principal.clinic_id)
        while True:
            cursor, hints = self.poll(principal, cursor)
            yield from hints
            sleep(0.25)
