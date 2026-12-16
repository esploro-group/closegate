"""Load the reconciliation policy once, alongside the matching spec."""

from __future__ import annotations

import hashlib
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from closegate_policy.migrations import migrate_dict
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from yaml.events import AliasEvent

Identifier = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S+$")]
Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
_MAX_BYTES = 1024 * 1024


def _usd_threshold(value: Decimal) -> Decimal:
    # USD uses cents. Bound the exponent even for zero before formatting the amount.
    if value > 10**15 or not -2 <= value.as_tuple().exponent <= 15:
        raise ValueError("expected USD up to 10^15 with at most two decimal places")
    return value


Threshold = Annotated[Amount, AfterValidator(_usd_threshold)]


class _Loader(yaml.SafeLoader):
    """Reject ambiguous mappings and preserve decimal literals without a float."""

    _depth = 0

    def compose_node(self, parent, index):
        if self.check_event(AliasEvent):
            raise ValueError("YAML aliases are not supported")
        if self._depth >= 32:
            raise ValueError("YAML nesting exceeds 32 levels")
        self._depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"duplicate YAML key in mapping at {node.start_mark}")
        return mapping


_Loader.add_constructor("tag:yaml.org,2002:float", _Loader.construct_scalar)


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Sensitivity(_Section):
    tier_override: Literal["T2", "T3"]
    reason: str | None = None


class _Entity(_Section):
    entity_id: Identifier
    name: str | None = None
    timezone: str | None = None
    cutoff_time: str | None = None
    calendar: str | None = None
    base_currency: str | None = None


class _Strategy(_Section):
    name: Literal["exact_match", "fuzzy_match", "multi_to_one"]
    auto_confirm: StrictBool
    auto_confirm_limit_usd: Threshold | None = None
    description: str = ""
    notes: str | None = None


class _Aging(_Section):
    threshold_business_days: int = Field(default=5, ge=0, strict=True)
    calendar: str | None = None
    on_aged: str | None = None


class _Route(_Section):
    auto: StrictBool | None = None
    audit_required: StrictBool | None = None
    require_distinct_actor: StrictBool | None = None
    tier_actor_kinds: list[str] | None = None
    require_two_humans: StrictBool | None = None
    require_actor_kinds: list[str] | None = None
    require_distinct_proposer_confirmer: StrictBool | None = None
    max_age_business_days: int | None = None
    require_distinct_humans: int | None = None
    require_audit_evidence: StrictBool | None = None


class PolicyFile(_Section):
    version: Literal["1.1"]
    materiality_threshold_usd: Threshold
    entity_materiality_overrides: dict[Identifier, Threshold] = Field(default_factory=dict)
    account_sensitivity: dict[Identifier, _Sensitivity] = Field(default_factory=dict)
    entities: list[_Entity] | None = None
    strategies: list[_Strategy] = Field(default_factory=list)
    aged_exception: _Aging = Field(default_factory=_Aging)
    description: str = ""
    override_policy: str = ""
    constraint_hard_rules: list[str] = Field(default_factory=list)
    reporting_framework: str = "GAAP"
    automation_tier_routes: dict[Literal["T0", "T1", "T2", "T3"], _Route] = {}
    tier_routes: dict[Literal["T0", "T1", "T2", "T3"], _Route] = {}
    fx_rates: dict[str, Amount] = Field(default_factory=dict)
    approval_envelope: dict[Literal["default_timeout_business_days", "on_expire"], int | str] = {}
    reconciliation: dict[
        Literal[
            "fuzzy_amount_tolerance_usd", "fuzzy_amount_tolerance_pct", "multi_sum_tolerance_usd"
        ],
        Amount,
    ] = {}
    ap_three_way: dict[
        Literal[
            "price_tolerance_absolute",
            "price_tolerance_pct",
            "quantity_tolerance_absolute",
            "allow_no_po",
        ],
        Amount | StrictBool,
    ] = {}


class LoadedPolicy(BaseModel):
    path: Path
    sha256: str
    policy: PolicyFile
    chart_accounts: dict[str, int]
    gl_entities: dict[str, str]
    known_entities: set[Identifier]


def _rows(path: Path) -> list[dict]:
    try:
        rows = json.loads(path.read_bytes())
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{path}: expected a list of records")
    return rows


def load_policy(path: Path | None, seed_dir: Path) -> LoadedPolicy | None:
    explicit = path is not None
    path = path.expanduser() if path is not None else Path("policy/policy.yaml")
    try:
        try:
            with path.open("rb") as stream:
                data = stream.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise ValueError("policy exceeds 1 MiB")
        except FileNotFoundError:
            if not explicit and not path.is_symlink():
                return None
            raise
        raw = yaml.load(data, Loader=_Loader)
        if not isinstance(raw, dict):
            raise ValueError("expected a YAML mapping")
        upgraded, _ = migrate_dict(raw)
        policy = PolicyFile.model_validate(upgraded)
        names = [s.name for s in policy.strategies]
        if len(names) != len(set(names)):
            raise ValueError("duplicate strategy name")

        chart = {
            row["code"]: index
            for index, row in enumerate(_rows(seed_dir / "chart_of_accounts.json"))
            if row.get("sensitivity") == "forced_human"
        }
        declared = {entity.entity_id for entity in policy.entities or []}
        if len(declared) != len(policy.entities or []):
            raise ValueError("duplicate entity_id")
        owners = {}
        known = set()
        if policy.entity_materiality_overrides:
            seen = set()
            for row in _rows(seed_dir / "gl_entries.json"):
                entry_id = row["entry_id"]
                if entry_id in seen:
                    raise ValueError(f"duplicate GL entry_id {entry_id}")
                seen.add(entry_id)
                if row.get("entity_id"):
                    owners[entry_id] = row["entity_id"]
            entities_path = seed_dir / "entities.json"
            known = {row["entity_id"] for row in _rows(entities_path)}
            if not entities_path.exists():
                known = declared if policy.entities is not None else set(owners.values())
            if policy.entities is not None:
                known &= declared
            unknown = policy.entity_materiality_overrides.keys() - known
            if unknown:
                raise ValueError(
                    f"entity_materiality_overrides: unknown entities {sorted(unknown)}"
                )

        result = LoadedPolicy(
            path=path,
            sha256=hashlib.sha256(data).hexdigest(),
            policy=policy,
            chart_accounts=chart,
            gl_entities=owners,
            known_entities=known,
        )
    except (OSError, ValueError, TypeError, KeyError, RecursionError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid policy {path}: {exc}") from exc
    logging.getLogger(__name__).warning(
        "%s overrides matching_spec.json for materiality and explicit auto-confirm flags. "
        "Sensitive accounts are additive. "
        "Matching tolerances still come from matching_spec.json.",
        path,
    )
    return result
