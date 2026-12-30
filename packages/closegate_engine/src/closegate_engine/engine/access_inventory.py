"""Read access-inventory/1 files without registering external identities."""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from closegate_engine.domain.errors import AccessReviewError

Name = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S(.*\S)?$")]


class ExternalIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Name
    kind: Name
    tenant: Name
    roles: list[Name]
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None
    revoked_at: AwareDatetime | None


class _Inventory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal["access-inventory/1"] = Field(alias="schema")
    identities: list[ExternalIdentity]


def validate_system(system: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", system):
        raise AccessReviewError("Use a system name with lowercase letters, digits, dots, _ or -.")


def read_inventories(includes: list[str]) -> dict[str, list[ExternalIdentity]]:
    inventories = {}
    for spec in includes:
        system, _, filename = spec.partition("=")
        if not system or not filename:
            raise AccessReviewError("--include expects SYSTEM=FILE")
        validate_system(system)
        if system == "closegate" or system in inventories:
            raise AccessReviewError(f"Duplicate or reserved system: {system}")
        try:
            data = _Inventory.model_validate_json(Path(filename).read_bytes())
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            field = ".".join(map(str, error["loc"])) or "JSON"
            raise AccessReviewError(f"{filename}: {field}: {error['msg']}") from exc
        except OSError as exc:
            raise AccessReviewError(f"Cannot read {filename}: {exc.strerror}") from exc
        if len({entry.id for entry in data.identities}) != len(data.identities):
            raise AccessReviewError(f"{filename}: duplicate identity id")
        inventories[system] = data.identities
    return inventories
